#!/usr/bin/env python3
"""A5 sell-order live test harness (DRAFT, review before use). Dry run unless --arm.

Question it answers: does the order type A5 uses for REBALANCE sells actually fill
at the open, and would a plain limit sell be accepted at 07:00 IST?

It trades ONLY a few units of LIQUIDCASE (~Rs 117 each, price barely moves, so a
"waits for a drop" order can be told apart from a "fills at the open" order):
  buy   (market hours)  buy 3 units, plain CNC limit, confirm the fill, save state
  run   (any time from 06:55 IST on the NEXT trading day) one process that
          07:00      A  forever SELL 1 unit, levels from a5_exec.price_levels (the code under test)
          07:00      B  plain CNC LIMIT SELL 1 unit at ref*(1-SLIP_CAP)  (accepted pre-open?)
          09:16:10   C  plain CNC LIMIT SELL 1 unit (fills immediately in market hours?)
          15:35      collect fills, cancel anything unfilled, print the verdict
Guards: dry run by default, kill file, max 3 units / Rs 1,000, refuses if A5's own
book holds any OPEN LIQUIDCASE, sells only units this harness bought and confirmed.
It never touches a5l_plan / a5l_order / a5l_position (read-only check only).
"""
import argparse, asyncio, inspect, json, os, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, "/root/trade-execution-webhook")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
IST = ZoneInfo("Asia/Kolkata")
SYMBOL = os.environ.get("A5T_SYMBOL", "LIQUIDCASE")
STATE = os.environ.get("A5T_STATE", "/root/a5_selltest_state.json")
KILL = "/root/trade-execution-webhook/live_trading/A5_HALT"
MARKET_DSN = os.environ.get("A5_MARKET_DSN", "postgresql://postgres:CHANGE_ME@localhost:5432/market_data")
TRADE_DSN = os.environ.get("A5_TRADE_DSN", "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")
UNITS = 3
MAX_VALUE = 1000.0


def now():
    return datetime.now(IST)


def wait_until(h, m, s=0):
    t = now().replace(hour=h, minute=m, second=s, microsecond=0)
    while now() < t:
        time.sleep(min(30, max(1, (t - now()).total_seconds())))


def market_open(n=None):
    n = n or now()
    mins = n.hour * 60 + n.minute
    return n.weekday() < 5 and 9 * 60 + 15 <= mins < 15 * 60 + 25


def _dhan():
    from web_api import dhan_client
    return dhan_client


def _ex():
    import a5_exec
    return a5_exec


async def ref_price():
    import asyncpg
    c = await asyncpg.connect(MARKET_DSN)
    try:
        return float(await c.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1", SYMBOL))
    finally:
        await c.close()


async def a5_owns():
    import asyncpg
    c = await asyncpg.connect(TRADE_DSN)
    try:
        return int(await c.fetchval(
            "SELECT count(*) FROM a5l_position WHERE symbol=$1 AND status='OPEN'", SYMBOL))
    finally:
        await c.close()


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, default=str)


def fills_for(dhan, oid):
    """(qty, avg, rows) for an order id, including a forever order's child orders."""
    oid = str(oid)
    ids = [oid]
    for o in dhan.get_orders() or []:
        if str(o.get("algoId") or "") == oid and str(o.get("orderId")) != oid:
            ids.append(str(o.get("orderId")))
    rows = [t for t in (dhan.get_trades() or []) if str(t.get("orderId") or "") in ids]
    q = sum(int(t.get("tradedQuantity") or t.get("filledQty") or t.get("quantity") or 0) for t in rows)
    n = sum(float(t.get("tradedPrice") or t.get("price") or 0) *
            int(t.get("tradedQuantity") or t.get("filledQty") or t.get("quantity") or 0) for t in rows)
    return q, (n / q if q else 0.0), rows


async def guard(arm, units):
    if os.path.exists(KILL):
        raise SystemExit("kill file present - refusing")
    if units > UNITS:
        raise SystemExit("refusing: more than %d units" % UNITS)
    if await a5_owns() > 0:
        raise SystemExit("refusing: A5's own book holds OPEN %s" % SYMBOL)
    ref = await ref_price()
    if ref * units > MAX_VALUE:
        raise SystemExit("refusing: Rs %.0f exceeds the Rs %.0f test cap" % (ref * units, MAX_VALUE))
    return ref


async def phase_buy(arm):
    ref = await guard(arm, UNITS)
    ex, dhan = _ex(), None
    lim = ex._tick_round(SYMBOL, ref * 1.005, "up")
    print("BUY %d %s plain CNC LIMIT %.2f (ref %.2f)%s" % (UNITS, SYMBOL, lim, ref, "" if arm else "  [dry run]"))
    if not arm:
        return 0
    if not market_open():
        raise SystemExit("buy needs market hours (09:15-15:25 IST, Mon-Fri)")
    dhan = _dhan()
    dhan.get_token(force_refresh=True)
    sid = dhan.get_security_id(SYMBOL)
    res = dhan.place_order(sid, UNITS, "BUY", order_type="LIMIT", price=lim, product_type="CNC")
    if not res.get("success"):
        raise SystemExit("BUY rejected: %s" % res.get("error"))
    oid = str(res.get("orderId"))
    q = 0
    for _ in range(60):
        q, avg, _r = fills_for(dhan, oid)
        if q >= UNITS:
            break
        time.sleep(5)
    st = {"symbol": SYMBOL, "units_bought": q, "buy_order": oid, "buy_avg": avg if q else None,
          "bought_at": now().isoformat()}
    save_state(st)
    print("bought %d/%d @ %s -> state saved %s" % (q, UNITS, st["buy_avg"], STATE))
    return 0 if q >= UNITS else 1


def place(dhan, ex, name, mech, sid, ref):
    rec = {"name": name, "mechanism": mech, "ref": ref, "placed_at": now().isoformat()}
    try:
        if mech == "FOREVER":
            trig, lim = ex.price_levels(SYMBOL, "SELL", ref)
            rec.update(trigger=trig, limit=lim)
            res = dhan.place_forever(sid, 1, "SELL", trig, lim, SYMBOL)
        else:
            lim = ex._tick_round(SYMBOL, ref * (1 - ex.SLIP_CAP), "down")
            rec.update(trigger=0.0, limit=lim)
            res = dhan.place_order(sid, 1, "SELL", order_type="LIMIT", price=lim, product_type="CNC")
    except Exception as e:
        res = {"success": False, "error": "%s: %s" % (type(e).__name__, e)}
    rec["ok"] = bool(res.get("success"))
    rec["order_id"] = str(res.get("orderId")) if res.get("success") else None
    rec["error"] = None if res.get("success") else str(res.get("error"))[:300]
    rec["raw"] = res.get("raw")
    rec["http"] = res.get("status")
    if mech == "PLAIN" and not rec["ok"] and not market_open():
        # Rejected before the open: retry the SAME unit as an AMO (queued for the open).
        rec["first_error"] = rec["error"]
        try:
            res2 = dhan.place_order(sid, 1, "SELL", order_type="LIMIT", price=rec["limit"],
                                    product_type="CNC", after_market=True, amo_time="OPEN")
        except Exception as e:
            res2 = {"success": False, "error": "%s: %s" % (type(e).__name__, e)}
        rec.update(amo=True, ok=bool(res2.get("success")),
                   order_id=str(res2.get("orderId")) if res2.get("success") else None,
                   error=None if res2.get("success") else str(res2.get("error"))[:300],
                   raw=res2.get("raw"), http=res2.get("status"))
        print("  %s AMO retry (after_market=True, amo_time=OPEN) -> %s" % (
            name, ("PLACED #%s" % rec["order_id"]) if rec["ok"] else ("REJECTED: %s" % rec["error"])))
    print("  %s %-7s trig %s lim %s -> %s" % (name, mech, rec.get("trigger"), rec.get("limit"),
          ("PLACED #%s" % rec["order_id"]) if rec["ok"] else ("REJECTED: %s" % rec["error"])))
    return rec


def collect(dhan, recs):
    out = []
    for r in recs:
        if not r["ok"]:
            out.append((r["name"], "REJECTED", "%s | http %s | raw %s" % (r["error"], r.get("http"), json.dumps(r.get("raw"), default=str)[:300])))
            continue
        q, avg, rows = fills_for(dhan, r["order_id"])
        r["fills"] = rows
        tstamps = sorted({"%s=%s" % (k, v) for t in rows for k, v in t.items() if "time" in k.lower()})
        if q:
            out.append((r["name"], "FILLED", "%d @ %.2f%s%s" % (q, avg, " (AMO)" if r.get("amo") else "",
                                                                 "  " + "; ".join(tstamps) if tstamps else "")))
        else:
            try:
                res = dhan.cancel_forever_order(r["order_id"]) if r["mechanism"] == "FOREVER" \
                    else dhan.cancel_order(r["order_id"])
            except Exception as e:
                res = {"success": False, "error": str(e)}
            out.append((r["name"], "NOT FILLED", ("AMO accepted, " if r.get("amo") else "") +
                        ("cancelled" if res.get("success") else "cancel failed: %s" % res.get("error"))))
    return out


def verdict(out):
    d = {n: (s, x) for n, s, x in out}
    L = []
    a = d.get("A")
    if a:
        L.append("A (forever sell, trigger below market): " + (
            "FILLED %s -> it crosses at the open; the sell leak is NOT this" % a[1] if a[0] == "FILLED" else
            "no fill all day -> behaves as a stop below the market: sell leak CONFIRMED" if a[0] == "NOT FILLED" else
            "REJECTED: %s -> INCONCLUSIVE (units bought yesterday are T1/unsettled; if the error says so, rerun with `run --arm --only-a` after settlement)" % a[1]))
    b = d.get("B")
    if b:
        L.append("B (plain limit at ~07:00): " + (
            "accepted and filled (%s)" % b[1] if b[0] == "FILLED" else
            "accepted but did not fill (%s)" % b[1] if b[0] == "NOT FILLED" else
            "REJECTED even as AMO: %s -> use the 09:15 timer" % b[1] if "AMO" in str(b[1]) else
            "REJECTED pre-open: %s -> use the 09:15 timer" % b[1]))
        if "AMO" in str(b[1]) and b[0] != "REJECTED":
            L.append("   -> plain limit is rejected before the open, but an AMO (after_market=True, amo_time=OPEN) is accepted: place sells as AMO at 07:00")
    c = d.get("C")
    if c:
        L.append("C (plain limit after 09:15): " + (
            "FILLED %s -> fix works in market hours" % c[1] if c[0] == "FILLED" else "%s: %s" % c))
    return L


async def run_all(arm, only_a=False):
    st = load_state()
    ref = await guard(arm, 3)
    ex = _ex()
    dhan = _dhan() if arm else None
    print("params: AMO-capable place_order = %s" % (
        [p for p in inspect.signature(dhan.place_order).parameters] if dhan else "n/a (dry run)"))
    print("plan: A forever SELL (a5_exec.price_levels), B plain limit @07:00, C plain limit @09:16:10, collect 15:35; ref %.2f" % ref)
    if not arm:
        print("A levels:", ex.price_levels(SYMBOL, "SELL", ref), " B/C limit:",
              ex._tick_round(SYMBOL, ref * (1 - ex.SLIP_CAP), "down"), "  [dry run - nothing placed]")
        return 0
    left = int(st.get("units_left", st.get("units_bought") or 0))
    if only_a:
        if not st.get("rerun_a") or left < 1:
            raise SystemExit("--only-a needs a previous run where A was rejected and >=1 unit left")
    elif int(st.get("units_bought") or 0) < 3:
        raise SystemExit("state shows fewer than 3 units bought - run the buy phase first")
    if st.get("sells_started"):
        raise SystemExit("sell test already started (state file) - refusing to run twice")
    st["sells_started"] = now().isoformat()
    save_state(st)
    wait_until(7, 0)
    dhan.get_token(force_refresh=True)
    sid = dhan.get_security_id(SYMBOL)
    recs = [place(dhan, ex, "A", "FOREVER", sid, ref)]
    if not only_a:
        recs.append(place(dhan, ex, "B", "PLAIN", sid, ref))
    st["orders"] = recs
    save_state(st)
    if not only_a:
        wait_until(9, 16, 10)
        recs.append(place(dhan, ex, "C", "PLAIN", sid, ref))
        save_state(st)
    wait_until(15, 35)
    out = collect(dhan, recs)
    st["result"] = out
    st["units_left"] = max(0, (left if only_a else int(st.get("units_bought") or 0)) - sum(1 for _n, s_, _x in out if s_ == "FILLED"))
    a_rej = any(n == "A" and s_ == "REJECTED" for n, s_, _x in out)
    st["rerun_a"] = a_rej
    if a_rej:
        st.pop("sells_started", None)     # allow a rerun of A once units are settled
    save_state(st)
    for n, s, x in out:
        print("  %s %-10s %s" % (n, s, x))
    for line in verdict(out):
        print(line)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["buy", "run"])
    ap.add_argument("--arm", action="store_true")
    ap.add_argument("--only-a", action="store_true", help="rerun only order A (after it was rejected, e.g. T1 units)")
    a = ap.parse_args()
    return asyncio.run(phase_buy(a.arm) if a.phase == "buy" else run_all(a.arm, a.only_a)) or 0


if __name__ == "__main__":
    sys.exit(main())
