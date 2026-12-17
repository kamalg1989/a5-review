#!/usr/bin/env python3
"""a5_sweep.py -- automatic LIQUIDCASE sweep for live A5 (2026-12-17, Kamal, Option A step 1).

Runs at the END of `a5_auto --step evening` (11:30 IST, market open), after
plans are built and verify is clean. Per active tranche (reads a5l_book, so it
works unchanged for 6 tranches):

  GATE    A REBALANCE plan is PENDING and this tranche's last unwind
          (CASH SELL since the previous rebalance) is not fully FILLED
          -> cancel the PENDING plan (it re-plans next evening), alert.
          Never fire a rebalance underfunded.
  UNWIND  Rebalance is due at the NEXT evening run (sessions == need-1, or
          overdue with no plan) -> sell only the LIQUIDCASE shortfall:
              need  = equity*exposure_est/TOP_N * slots_est
              have  = cash + est. sell proceeds - resting buys - 5% reserve
          Fills 11:30, the 15:45 sync puts it in book cash, so the next
          evening's cmd_plan (budget = cash + sells, LIQUIDCASE ignored) can use it.
  BUY     Otherwise, idle = cash - 5% reserve - resting buys - open plan buys.
          If >= Rs10k, park it in LIQUIDCASE.

Orders: a5_live.cmd_cash builds the CASH plan (chunked under the per-order cap),
a5_auto.fire_one fires it (envelope -> approve -> dry run -> arm, halts on
anything odd). Plain LIMIT, inside market hours only.

DRY RUN unless live_trading/A5_SWEEP_ON exists (or --live). Dry run writes nothing.
Fail-loud: every live action and every problem goes to Telegram.
"""
import argparse, asyncio, json, os, sys, urllib.parse, urllib.request
import datetime as dt

BASE = "/root/trade-execution-webhook"
sys.path.insert(0, BASE + "/live_trading")
sys.path.insert(0, BASE)
import asyncpg                       # noqa: E402
import a5_live as L                  # noqa: E402  (has a __main__ guard)
import a5_auto as A                  # noqa: E402  (has a __main__ guard)

pb = L.pb
LIQ = L.CASH_SYMBOL
ON_FLAG = BASE + "/live_trading/A5_SWEEP_ON"
HOLIDAYS = BASE + "/live_trading/nse_holidays.txt"   # one YYYY-MM-DD per line
RESERVE = 0.05          # free cash kept per tranche (Decision 5 floor)
MIN_TRADE = 10_000.0    # smallest sweep or unwind
EDGE = 3.0              # breadth this close to a band edge -> assume the higher exposure
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def log(msg):
    A.log("sweep | " + msg)


def tg(msg):
    tok, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        log("(telegram not configured) " + msg)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": "A5 SWEEP: " + msg}).encode()
        urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % tok,
                               data=data, timeout=10).read()
    except Exception as e:
        log("telegram failed: %s" % e)


def market_open_now():
    now = dt.datetime.now(IST)
    if now.weekday() > 4:
        return False, "weekend"
    try:
        hol = {l.strip() for l in open(HOLIDAYS) if l.strip() and not l.startswith("#")}
    except OSError:
        hol = set()
    if now.date().isoformat() in hol:
        return False, "NSE holiday (%s)" % HOLIDAYS
    m = now.hour * 60 + now.minute
    if not (9 * 60 + 20 <= m <= 15 * 60 + 10):
        return False, "outside 09:20-15:10 IST"
    return True, ""


async def exposure_est(mk, tr, t, d):
    """cmd_plan's exposure (breadth band x VLB21), one session early.
    Near a band edge, take the higher exposure (over-unwind is re-swept later)."""
    cfg = L.CFG
    exp = 1.0
    if cfg.get("smile_cut") is not None:
        lo = cfg.get("band_lo", pb.SMILE_LO)
        hi = cfg.get("band_hi", pb.SMILE_HI)
        b = await pb.breadth200(mk, d, cfg.get("breadth_turnover_cr"))
        if b is not None and lo <= b < hi:
            exp = cfg["smile_cut"]
            if b - lo < EDGE or hi - b <= EDGE:
                exp = 1.0
    vm, _ = await L._vol_mult(mk, tr, t, d)
    return exp * vm


async def state(mk, tr, t, d, rank_of):
    equity, cash, held = await L._equity(mk, tr, t)
    liq = next((h for h in held if h["symbol"] == LIQ), None)
    liq_qty = int(liq["quantity"]) if liq else 0
    liq_px = float(await mk.fetchval(
        "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1", LIQ))
    stocks = [h for h in held if h["symbol"] != LIQ]
    resting = await tr.fetch(
        "SELECT symbol, side, quantity, filled_qty, ref_price, plan_id FROM a5l_order"
        " WHERE tranche=$1 AND status IN ('NEW','PLACED')", t)
    resting_buys = sum((r["quantity"] - r["filled_qty"]) * float(r["ref_price"] or 0)
                       for r in resting if r["side"] == "BUY" and r["symbol"] != LIQ)
    cash_open = [r for r in resting if r["symbol"] == LIQ]
    open_plans = await tr.fetch(
        "SELECT id, kind, status FROM a5l_plan WHERE tranche=$1"
        " AND status IN ('DRAFT','PENDING','APPROVED','FIRING')", t)
    plan_buys = 0.0
    for p in open_plans:
        plan_buys += float(await tr.fetchval(
            "SELECT coalesce(sum(est_value),0) FROM a5l_plan_item WHERE plan_id=$1"
            " AND side='BUY'", p["id"]) or 0)
    last = await tr.fetchval(
        "SELECT max(signal_date) FROM a5l_plan WHERE tranche=$1"
        " AND status<>'CANCELLED' AND kind='REBALANCE'", t)
    sess = need = None
    if last:
        sess = await mk.fetchval(
            "SELECT count(DISTINCT time::date) FROM ohlcv_data"
            " WHERE time::date > $1 AND time::date <= $2", last, d)
        need = await L._need(tr, t, last)
    # est. sells at the coming rebalance (same buffer rule as cmd_plan, on d)
    sells = [h for h in stocks if rank_of.get(h["symbol"], 10**9) >= L.BUFFER_N]
    sell_val = 0.0
    for h in sells:
        px = await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1",
            h["symbol"])
        sell_val += float(px if px is not None else h["avg_price"]) * h["quantity"]
    n_kept = len(stocks) - len(sells)
    return dict(equity=equity, cash=cash, liq_qty=liq_qty, liq_px=liq_px,
                liq_val=liq_qty * liq_px, resting_buys=resting_buys, cash_open=cash_open,
                open_plans=open_plans, plan_buys=plan_buys, last=last, sess=sess,
                need=need, sell_val=sell_val, n_kept=n_kept, n_stocks=len(stocks))


async def unwind_unconfirmed(tr, t, last_before):
    """Orders of this tranche's CASH SELL plans since the previous rebalance
    signal that are not fully FILLED (or CANCELLED with zero fill)."""
    rows = await tr.fetch(
        "SELECT o.id, o.status, o.quantity, o.filled_qty FROM a5l_order o"
        " JOIN a5l_plan p ON p.id=o.plan_id"
        " WHERE p.tranche=$1 AND p.kind='CASH' AND o.side='SELL'"
        "   AND p.status<>'CANCELLED' AND ($2::date IS NULL OR p.signal_date >= $2)",
        t, last_before)
    return [r for r in rows if not (r["status"] == "FILLED" and r["filled_qty"] >= r["quantity"])
            and not (r["status"] == "CANCELLED" and r["filled_qty"] == 0)]


async def fire_cash(mk, tr, t, side, amount, live):
    """Build the CASH plan via a5_live.cmd_cash and fire it via a5_auto.fire_one."""
    if not live:
        return True
    before = await tr.fetchval("SELECT coalesce(max(id),0) FROM a5l_plan")
    await L.cmd_cash(mk, tr, t, side.lower(), amount, False)
    plan = await tr.fetchrow(
        "SELECT * FROM a5l_plan WHERE id>$1 AND tranche=$2 AND kind='CASH'"
        " AND status='PENDING' ORDER BY id DESC LIMIT 1", before, t)
    if plan is None:
        tg("t%d %s Rs%.0f: cmd_cash created no plan -- see /root/a5_auto.log" % (t, side, amount))
        return False
    ok = await A.fire_one(tr, plan)
    tg("t%d %s LIQUIDCASE Rs%.0f plan #%d -> %s" % (
        t, side, amount, plan["id"], "FIRED" if ok else "FAILED, A5 HALTED"))
    return ok


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="act (default: only if A5_SWEEP_ON exists)")
    ap.add_argument("--dry", action="store_true", help="force dry run")
    ap.add_argument("--tranche", type=int)
    a = ap.parse_args()
    live = (a.live or os.path.exists(ON_FLAG)) and not a.dry
    mode = "LIVE" if live else "DRY RUN"

    if os.path.exists(A.KILL):
        log("kill file present -- doing nothing")
        return 0
    if live:
        ok, why = market_open_now()
        if not ok:
            log("market not open (%s) -- no orders today" % why)
            return 0

    mk = await asyncpg.connect(L.MARKET_DSN)
    tr = await asyncpg.connect(L.TRADE_DSN)
    try:
        d = await pb.latest_complete_indicator_date(mk, None)
        rows = await mk.fetch(pb.rank_sql(L.CFG), d)
        ranked = pb.score_composite(rows, L.CFG["w52"], L.CFG.get("id_score_w", 0.0))
        rank_of = {r["symbol"]: i for i, r in enumerate(ranked)}
        log("=== %s  signal %s  reserve %.0f%%  min Rs%.0f ===" % (mode, d, RESERVE * 100, MIN_TRADE))
        books = await tr.fetch("SELECT tranche FROM a5l_book WHERE active AND start_capital>0"
                               " ORDER BY tranche")
        for b in books:
            t = b["tranche"]
            if a.tranche and t != a.tranche:
                continue
            s = await state(mk, tr, t, d, rank_of)
            reserve = RESERVE * s["equity"]
            log("t%d equity %.0f cash %.0f LIQ %d u (Rs%.0f) resting buys %.0f open plans %s"
                " | sessions %s/%s since %s"
                % (t, s["equity"], s["cash"], s["liq_qty"], s["liq_val"], s["resting_buys"],
                   [(p["id"], p["kind"], p["status"]) for p in s["open_plans"]] or "-",
                   s["sess"], s["need"], s["last"]))

            if s["cash_open"]:
                log("t%d: LIQUIDCASE order still open -- skip" % t)
                if live:
                    tg("t%d: a LIQUIDCASE order is still open from an earlier sweep; skipped" % t)
                continue

            pend_reb = [p for p in s["open_plans"] if p["kind"] == "REBALANCE"
                        and p["status"] == "PENDING"]
            # ---- GATE: never fire a rebalance whose unwind did not fill
            if pend_reb:
                prev = await tr.fetchval(
                    "SELECT max(signal_date) FROM a5l_plan WHERE tranche=$1 AND kind='REBALANCE'"
                    " AND status<>'CANCELLED' AND id<$2", t, pend_reb[0]["id"])
                bad = await unwind_unconfirmed(tr, t, prev)
                if bad:
                    msg = ("t%d: unwind not filled (%d order(s)) -> cancel PENDING rebalance "
                           "plan #%d, re-plans next evening" % (t, len(bad), pend_reb[0]["id"]))
                    log(msg)
                    if live:
                        await tr.execute("UPDATE a5l_plan SET status='CANCELLED' WHERE id=$1"
                                         " AND status='PENDING'", pend_reb[0]["id"])
                        await L._event(tr, "SWEEP_GATE", msg, t)
                        tg(msg)
                else:
                    log("t%d: rebalance plan #%d pending, unwind OK -- no sweep" % (t, pend_reb[0]["id"]))
                continue
            if s["open_plans"]:
                log("t%d: open plan(s) -- no sweep" % t)
                continue
            if s["last"] is None:
                log("t%d: no rebalance history -- no sweep" % t)
                continue

            due_window = s["sess"] >= s["need"] - 1
            if due_window:
                # ---- UNWIND only the shortfall
                exp = await exposure_est(mk, tr, t, d)
                slots = max(0, L.TOP_N - s["n_kept"])
                need_buys = s["equity"] * exp * slots / L.TOP_N
                have = s["cash"] + s["sell_val"] - s["resting_buys"] - reserve
                short = need_buys - have
                log("t%d: rebalance due next run. exposure~%.2f slots~%d need Rs%.0f have Rs%.0f"
                    " -> shortfall Rs%.0f" % (t, exp, slots, need_buys, have, short))
                if s["liq_qty"] == 0 or short < MIN_TRADE:
                    log("t%d: no unwind" % t)
                    continue
                amt = min(short, s["liq_val"])
                if amt >= s["liq_val"] - s["liq_px"]:
                    amt = s["liq_val"] + s["liq_px"]   # whole holding
                log("t%d: %s SELL LIQUIDCASE Rs%.0f (%d u)" % (
                    t, mode, amt, min(s["liq_qty"], int(amt / s["liq_px"]))))
                if not await fire_cash(mk, tr, t, "SELL", amt, live):
                    return 1
            else:
                # ---- SWEEP idle cash
                idle = s["cash"] - reserve - s["resting_buys"]
                if idle < MIN_TRADE:
                    log("t%d: idle Rs%.0f < min -- no sweep" % (t, idle))
                    continue
                log("t%d: %s BUY LIQUIDCASE Rs%.0f (%d u)" % (t, mode, idle, int(idle / s["liq_px"])))
                if not await fire_cash(mk, tr, t, "BUY", idle, live):
                    return 1
        return 0
    except Exception as e:
        log("ERROR %s: %s" % (type(e).__name__, e))
        if live:
            tg("crashed: %s: %s -- no further sweep orders" % (type(e).__name__, e))
        return 1
    finally:
        await mk.close()
        await tr.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()) or 0)
