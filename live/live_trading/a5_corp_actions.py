#!/usr/bin/env python3
"""A5 corporate actions: splits and bonuses, handled automatically (2026-11-06).

WHY
  KMEW went ex-split 1:5 on 2026-11-06. Nothing in the system knew:
    - corp_actions_nse was harvested once (2026-09-04) and never refreshed
    - a5l_position kept 12 @ 3266 while the stock traded at ~620 (fake -81%)
    - ohlcv_data only ever APPENDS new bars, so the pre-split history stays
      unadjusted -> momentum/SMA200/ATR see a fake crash -> false exits.
  (Older splits look fine only because the whole history was re-downloaded
  from Dhan on 2026-06-29, which returns split-adjusted bars.)

WHAT (new module only -- zero edits to BAU / pipeline files)
  --refresh   pull NSE corporate actions [today-10, today+45] into corp_actions_nse
  --apply     for every SPLIT/BONUS with ex_date <= --date that is not yet in
              corp_action_applied:
                1. factor from the subject (split: oldFV/newFV, bonus a:b -> (a+b)/b)
                2. DATA  - only if the stored history is still unadjusted (gap test):
                   divide OHLC by factor, multiply volume, for every bar BEFORE
                   ex_date in ohlcv_data / ohlcv_weekly / ohlcv_15min, then recompute
                   that symbol's stock_indicators over its full history
                3. BOOK  - OPEN a5l_position rows bought before ex_date:
                   qty x factor, avg / factor (cost unchanged)
                4. record in corp_action_applied (idempotent), a5l_event, push alert
  --detect    backstop for anything the feed missed: a held A5 name whose LTP is
              < 0.6 x its last close with no known action -> push alert only, no trades
  --dry-run   print what would change, write nothing

Run order (systemd a5-corpact.timer, 08:45 IST, Mon-Fri):  --refresh --apply
Then 09:20 IST:  --detect
"""
import argparse, asyncio, datetime as dt, logging, math, os, re, sys

BASE = "/root/trade-execution-webhook"
BACKEND = BASE + "/custom-screener/backend"
MK_DSN = "postgresql://postgres:CHANGE_ME@localhost:5432/market_data"
TR_DSN = os.getenv("DATABASE_URL", "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("corpact")

SPLIT_RX = re.compile(r"from\s*r[se]\.?\s*([0-9]+(?:\.[0-9]+)?).*?to\s*r[se]\.?\s*([0-9]+(?:\.[0-9]+)?)", re.I | re.S)
BONUS_RX = re.compile(r"bonus\s*([0-9]+)\s*:\s*([0-9]+)", re.I)


def factor_of(kind, subject):
    """Price divisor / quantity multiplier, or None if it cannot be parsed."""
    s = subject or ""
    if kind == "SPLIT" or re.search(r"split|sub-?divi", s, re.I):
        m = SPLIT_RX.search(s)
        if m:
            old, new = float(m.group(1)), float(m.group(2))
            if old > 0 and new > 0 and old > new:
                return old / new
        return None
    if kind == "BONUS" or re.search(r"bonus", s, re.I):
        m = BONUS_RX.search(s)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > 0 and b > 0:
                return (a + b) / b
        return None
    return None


def push(title, body):
    try:
        sys.path.insert(0, BASE)
        import push_notify
        push_notify.notify_all(title, body, url="/")
    except Exception as e:
        log.warning("push failed: %s", e)


async def ensure_tables(tr):
    await tr.execute("""
        CREATE TABLE IF NOT EXISTS corp_action_applied (
            symbol text NOT NULL, ex_date date NOT NULL, kind text, factor double precision,
            data_done boolean DEFAULT false, data_note text,
            book_done boolean DEFAULT false, book_note text,
            applied_at timestamptz DEFAULT now(),
            PRIMARY KEY (symbol, ex_date))""")


# ---------------------------------------------------------------- refresh
def cmd_refresh(days_back=10, days_fwd=45, dry=False):
    import psycopg2, psycopg2.extras
    from nse import NSE
    today = dt.date.today()
    s = dt.datetime.combine(today - dt.timedelta(days=days_back), dt.time())
    e = dt.datetime.combine(today + dt.timedelta(days=days_fwd), dt.time())
    rows = None
    for attempt in (1, 2, 3):
        try:
            with NSE(download_folder="/root/fund/nsedl", server=True) as n:
                rows = n.actions(segment="equities", from_date=s, to_date=e)
            break
        except Exception as ex:
            log.warning("NSE actions attempt %d failed: %s", attempt, ex)
            import time; time.sleep(5 * attempt)
    if rows is None:
        push("A5 corp actions: NSE refresh FAILED", "Could not read NSE corporate actions. Splits/bonuses may be missed today.")
        log.error("refresh failed")
        return 1

    def pdate(x):
        x = (x or "").strip().split(" ")[0]
        for f in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                return dt.datetime.strptime(x, f).date()
            except ValueError:
                pass
        return None

    batch = []
    for r in rows:
        sym = (r.get("symbol") or "").strip().upper()
        ex = pdate(r.get("exDate"))
        subj = (r.get("subject") or "")[:400]
        if not sym or not ex:
            continue
        kind = "OTHER"
        if re.search(r"dividend", subj, re.I): kind = "DIVIDEND"
        elif re.search(r"split|sub-?divi", subj, re.I): kind = "SPLIT"
        elif re.search(r"bonus", subj, re.I): kind = "BONUS"
        elif re.search(r"right", subj, re.I): kind = "RIGHTS"
        fv = r.get("faceVal")
        try: fv = float(fv) if fv not in (None, "", "-") else None
        except Exception: fv = None
        batch.append((sym, r.get("isin") or None, ex, pdate(r.get("recDate")), subj,
                      r.get("series") or None, fv, None, None, kind, (r.get("comp") or "")[:200]))
    adj = [b for b in batch if b[9] in ("SPLIT", "BONUS")]
    log.info("refresh: %d NSE rows %s..%s, %d split/bonus", len(batch), s.date(), e.date(), len(adj))
    for b in adj:
        log.info("   %-12s ex %s  %s  factor=%s", b[0], b[2], b[4][:70], factor_of(b[9], b[4]))
    if dry:
        return 0
    con = psycopg2.connect(MK_DSN); con.autocommit = True
    with con.cursor() as cur:
        psycopg2.extras.execute_values(cur, """
            INSERT INTO corp_actions_nse(symbol,isin,ex_date,record_date,subject,series,face_value,
                 div_amount,div_pct,action_kind,company) VALUES %s
            ON CONFLICT (symbol,ex_date,subject) DO NOTHING""", batch)
    con.close()
    return 0


# ---------------------------------------------------------------- apply
async def gap_state(mk, sym, ex, factor, ltp=None):
    """'unadjusted' | 'adjusted' | 'unknown'. Compares the last close before ex_date
    with the first price on/after it (bar open, else live LTP)."""
    prev = await mk.fetchval("SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date < $2 "
                             "ORDER BY time DESC LIMIT 1", sym, ex)
    if prev is None:
        return "unknown", "no history before ex-date"
    nxt = await mk.fetchval("SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date >= $2 "
                            "ORDER BY time ASC LIMIT 1", sym, ex)
    after = float(nxt) if nxt is not None else ltp
    if after is None or after <= 0:
        # ex-date is today/pre-open and no live price: history before ex is by
        # definition pre-split, because Dhan only re-adjusts on a full re-download.
        if ex >= dt.date.today():
            return "unadjusted", "pre-open on ex-date, prev close %.2f" % float(prev)
        return "unknown", "no price on/after ex-date"
    implied = float(prev) / after
    note = "prev %.2f / after %.2f = %.3f (factor %.3f)" % (float(prev), after, implied, factor)
    if abs(implied / factor - 1) < 0.25:
        return "unadjusted", note
    if abs(implied - 1) < 0.25:
        return "adjusted", note
    return "unknown", note


async def recompute_indicators(sym):
    sys.path.insert(0, BACKEND)
    os.chdir(BACKEND)
    import asyncpg
    from app import config
    from compute.indicators import compute_indicators
    from compute.compute_stock_indicators import _load_series, _upsert_indicators
    con = await asyncpg.connect(host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
                                password=config.DB_PASSWORD, database=config.DB_NAME)
    try:
        df = await _load_series(con, sym)
        if df.empty:
            return 0
        ind = compute_indicators(df)
        # use indicator_date, not df["time"]: time is timestamptz (IST midnight =
        # previous day in UTC), so .date() on it dropped the latest session.
        frm = min(ind["indicator_date"]); to = max(ind["indicator_date"])
        return await _upsert_indicators(con, ind, frm, to)
    finally:
        await con.close()


async def cmd_apply(asof, dry, only=None, force=False):
    import asyncpg
    mk = await asyncpg.connect(MK_DSN)
    tr = await asyncpg.connect(TR_DSN)
    try:
        await ensure_tables(tr)
        acts = await mk.fetch(
            "SELECT symbol, ex_date, action_kind, subject FROM corp_actions_nse "
            "WHERE action_kind IN ('SPLIT','BONUS') AND ex_date <= $1 AND ex_date >= $1 - 90 "
            "AND (series IS NULL OR series='EQ') ORDER BY ex_date, symbol", asof)
        held = {r["symbol"] for r in await tr.fetch(
            "SELECT DISTINCT symbol FROM a5l_position WHERE status='OPEN'")}
        done = {(r["symbol"], r["ex_date"]): r for r in await tr.fetch(
            "SELECT * FROM corp_action_applied")}
        # combine actions with the same symbol+ex_date (rare, e.g. split+bonus)
        todo = {}
        for a in acts:
            if only and a["symbol"] != only:
                continue
            f = factor_of(a["action_kind"], a["subject"])
            k = (a["symbol"], a["ex_date"])
            if f is None:
                log.warning("%s ex %s: cannot parse factor from %r -- ALERT, skipped",
                            a["symbol"], a["ex_date"], a["subject"])
                if not dry and a["symbol"] in held:
                    push("A5: %s corp action needs manual check" % a["symbol"],
                         "Could not parse: %s (ex %s)" % (a["subject"], a["ex_date"]))
                continue
            prev = todo.get(k)
            todo[k] = (prev[0] * f if prev else f, a["action_kind"], a["subject"])
        n = 0
        for (sym, ex), (factor, kind, subj) in todo.items():
            rec = done.get((sym, ex))
            if rec and rec["data_done"] and rec["book_done"] and not force:
                continue
            has_bars = await mk.fetchval("SELECT count(*) FROM ohlcv_data WHERE symbol=$1", sym)
            if not has_bars:
                continue
            n += 1
            log.info("== %s  ex %s  %s  factor %.4f  (%s)", sym, ex, kind, factor, subj[:60])
            # ---- DATA
            data_done = bool(rec and rec["data_done"])
            data_note = rec["data_note"] if rec else None
            if not data_done:
                state, note = await gap_state(mk, sym, ex, factor)
                log.info("   history: %s -- %s", state, note)
                if state == "unadjusted":
                    nb = await mk.fetchval("SELECT count(*) FROM ohlcv_data WHERE symbol=$1 AND time::date < $2", sym, ex)
                    log.info("   would adjust %d daily bars before %s (OHLC / %.4f, volume x %.4f)", nb, ex, factor, factor)
                    if not dry:
                        async with mk.transaction():
                            await mk.execute(
                                "UPDATE ohlcv_data SET open=round(open/$3,2), high=round(high/$3,2), "
                                "low=round(low/$3,2), close=round(close/$3,2), "
                                "volume=round(volume*$3)::bigint, updated_at=now() "
                                "WHERE symbol=$1 AND time::date < $2", sym, ex, factor)
                            await mk.execute(
                                "UPDATE ohlcv_weekly SET open=round(open/$3,2), high=round(high/$3,2), "
                                "low=round(low/$3,2), close=round(close/$3,2), volume=round(volume*$3)::bigint "
                                "WHERE symbol=$1 AND week_end < $2", sym, ex, factor)
                            await mk.execute(
                                "UPDATE ohlcv_15min SET open=round(open/$3,2), high=round(high/$3,2), "
                                "low=round(low/$3,2), close=round(close/$3,2), volume=round(volume*$3)::bigint "
                                "WHERE symbol=$1 AND time::date < $2", sym, ex, factor)
                        rows = await recompute_indicators(sym)
                        log.info("   adjusted; indicators recomputed (%s rows)", rows)
                    data_done, data_note = True, "adjusted: " + note
                elif state == "adjusted":
                    data_done, data_note = True, "already adjusted: " + note
                else:
                    log.warning("   history state unknown -- left alone, will retry next run")
                    data_note = "unknown: " + note
            # ---- BOOK
            book_done = bool(rec and rec["book_done"])
            book_note = rec["book_note"] if rec else None
            if not book_done:
                pos = await tr.fetch("SELECT id, tranche, quantity, avg_price FROM a5l_position "
                                     "WHERE symbol=$1 AND status='OPEN' AND entry_date < $2", sym, ex)
                notes = []
                for p in pos:
                    nq = int(round(p["quantity"] * factor))
                    na = round(float(p["avg_price"]) / factor, 4)
                    notes.append("pos %d t%d %d @ %.4f -> %d @ %.4f" % (p["id"], p["tranche"], p["quantity"],
                                                                      float(p["avg_price"]), nq, na))
                    log.info("   book: %s", notes[-1])
                    if not dry:
                        await tr.execute("UPDATE a5l_position SET quantity=$2, avg_price=$3 WHERE id=$1",
                                         p["id"], nq, na)
                book_done, book_note = True, ("; ".join(notes) if notes else "no A5 position")
                if notes and not dry:
                    await tr.execute("INSERT INTO a5l_event(tranche,kind,detail) VALUES (NULL,'CORP_ACTION',$1)",
                                     "%s %s x%.4f ex %s: %s" % (sym, kind, factor, ex, "; ".join(notes)))
                    push("A5: %s %s applied" % (sym, kind.lower()),
                         "x%.2f from %s. %s" % (factor, ex, "; ".join(notes)))
            if not dry:
                await tr.execute("""
                    INSERT INTO corp_action_applied(symbol,ex_date,kind,factor,data_done,data_note,book_done,book_note)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                    ON CONFLICT (symbol,ex_date) DO UPDATE SET data_done=EXCLUDED.data_done,
                      data_note=EXCLUDED.data_note, book_done=EXCLUDED.book_done,
                      book_note=EXCLUDED.book_note, applied_at=now()""",
                    sym, ex, kind, factor, data_done, data_note, book_done, book_note)
        log.info("apply: %d action(s) %s", n, "previewed (dry run)" if dry else "processed")
    finally:
        await mk.close(); await tr.close()


# ---------------------------------------------------------------- detect
async def cmd_detect():
    import asyncpg
    sys.path.insert(0, BASE)
    from web_api import dhan_client
    mk = await asyncpg.connect(MK_DSN); tr = await asyncpg.connect(TR_DSN)
    try:
        syms = [r["symbol"] for r in await tr.fetch(
            "SELECT DISTINCT symbol FROM a5l_position WHERE status='OPEN' AND symbol<>'LIQUIDCASE'")]
        today = dt.date.today()
        known = {r["symbol"] for r in await mk.fetch(
            "SELECT symbol FROM corp_actions_nse WHERE ex_date BETWEEN $1::date - 3 AND $1::date "
            "AND action_kind IN ('SPLIT','BONUS')", today)}
        ids = {s: dhan_client.get_security_id(s) for s in syms}
        ltp = dhan_client.get_ltp([i for i in ids.values() if i])
        flagged = []
        for s in syms:
            px = ltp.get(str(ids.get(s)))
            prev = await mk.fetchval("SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date < $2 "
                                     "ORDER BY time DESC LIMIT 1", s, today)
            if px and prev and px < 0.6 * float(prev) and s not in known:
                flagged.append("%s %.2f vs prev %.2f" % (s, px, float(prev)))
        if flagged:
            msg = "; ".join(flagged)
            log.warning("detect: possible unannounced split/bonus: %s", msg)
            push("A5: price gap with no known corp action", msg + ". No trades taken -- check manually.")
        else:
            log.info("detect: %d held names, no unexplained gaps", len(syms))
    finally:
        await mk.close(); await tr.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--detect", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", type=lambda s: dt.datetime.strptime(s, "%Y-%m-%d").date())
    ap.add_argument("--symbol")
    ap.add_argument("--days-back", type=int, default=10)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    rc = 0
    if a.refresh:
        rc = cmd_refresh(a.days_back, 45, a.dry_run) or rc
    if a.apply:
        asyncio.run(cmd_apply(a.date or dt.date.today(), a.dry_run, a.symbol, a.force))
    if a.detect:
        asyncio.run(cmd_detect())
    return rc


if __name__ == "__main__":
    sys.exit(main())
