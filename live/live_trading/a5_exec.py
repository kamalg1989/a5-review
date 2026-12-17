#!/usr/bin/env python3
"""A5 LIVE — phase 2: the executor. This module places real orders with real money.

WHAT IT DOES
  Takes an APPROVED a5l_plan, turns each plan item into a Dhan forever order,
  records every order it places, captures fills, and updates a5l_position.

WHAT IT REFUSES TO DO
  - Fire a plan that is not status='APPROVED'. PENDING plans are ignored.
  - Sell a symbol with no a5l_position row, or more than that row's quantity.
    The Dhan account is SHARED with the daily/SL strategy; sizing a sell off the
    broker's holding figure would liquidate the other strategy's positions.
  - Do anything at all without --arm. Default is a dry run that prints the exact
    payloads and touches no API.
  - Run while the kill file exists.
  - Fire the same plan twice (idempotent on a5l_order.plan_item_id).

ORDER MECHANICS — why the trigger sits BELOW the reference price
  A5 is a REBALANCE, not a breakout. The backtest and the forward paper books
  both fill at the NEXT SESSION'S OPEN (paper_books.fill_open), with 0.32%/leg
  of friction. So the live order must also fill at the open.

  screen_gpt's entry flow places a forever BUY with the trigger ABOVE the entry
  price -- correct for a breakout, wrong here. A resting buy-above order fills
  only on names that keep rising and silently leaves the book under-deployed on
  the ones that dip, which is a systematic bias the backtest never modelled.

  Instead, mirroring sl_engine.place_exit_forever ("a forever SELL with a
  trigger just BELOW the latest close ... won't fill till open"):
      BUY  -> trigger = ref * (1 - EPS)   limit = ref * (1 + SLIP_CAP)
      SELL -> trigger = ref * (1 - EPS)   limit = ref * (1 - SLIP_CAP)
  The trigger is crossed immediately at the open, so the order behaves as
  market-on-open; the limit caps how far a gap can carry the fill against us.

USAGE
  python3 a5_exec.py --status
  python3 a5_exec.py --fire --plan 12              # DRY RUN, prints payloads
  python3 a5_exec.py --fire --plan 12 --arm        # places real orders
  python3 a5_exec.py --sync                        # poll fills, update positions
  python3 a5_exec.py --cancel --plan 12 --arm      # cancel this plan's resting orders
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import date

import asyncpg

sys.path.insert(0, "/root/trade-execution-webhook")

log = logging.getLogger("a5exec")

TRADE_DSN = os.environ.get(
    "A5_TRADE_DSN", "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")

# The kill file. While this exists, nothing fires. An operator can create it
# faster than they can find a UI.
KILL_FILE = "/root/trade-execution-webhook/live_trading/A5_HALT"

EPS = 0.002        # trigger offset below ref, so the order crosses at the open
SLIP_CAP = 0.010   # how far past ref a fill may go before the limit stops it

# A single order may never exceed this fraction of the tranche's capital. A
# sizing bug that tries to put the whole book into one name hits this first.
MAX_ORDER_FRAC = 0.25
# Nor may it exceed this absolute value, whatever the book says.
MAX_ORDER_ABS = 100000.0


SCHEMA = """
CREATE TABLE IF NOT EXISTS a5l_order (
    id            bigserial PRIMARY KEY,
    plan_id       bigint NOT NULL,
    plan_item_id  bigint NOT NULL UNIQUE,
    tranche       integer NOT NULL,
    side          text NOT NULL,
    symbol        text NOT NULL,
    security_id   text,
    quantity      integer NOT NULL,
    ref_price     numeric,
    trigger_price numeric,
    limit_price   numeric,
    dhan_order_id text,
    status        text NOT NULL DEFAULT 'NEW',
    placed_at     timestamptz,
    filled_qty    integer NOT NULL DEFAULT 0,
    avg_fill      numeric,
    filled_at     timestamptz,
    error         text,
    payload       jsonb,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS a5l_order_plan_idx ON a5l_order (plan_id);
CREATE INDEX IF NOT EXISTS a5l_order_status_idx ON a5l_order (status);
"""


async def _event(tr, kind, detail, tranche=None):
    await tr.execute(
        "INSERT INTO a5l_event (tranche, kind, detail) VALUES ($1,$2,$3)",
        tranche, kind, detail)


def halted():
    """Return the halt reason if the kill file exists, else None."""
    if os.path.exists(KILL_FILE):
        try:
            with open(KILL_FILE) as f:
                return f.read().strip() or "kill file present"
        except OSError:
            return "kill file present"
    return None


def _tick_round(symbol, price, mode):
    try:
        import tick_utils
        tick = tick_utils.get_tick_size(symbol) or 0.05
        return tick_utils.round_to_tick(price, tick, mode=mode)
    except Exception:
        return round(price, 2)


def price_levels(symbol, side, ref):
    """Trigger and limit for a forever order that should fill AT THE OPEN.

    Both sides set the trigger just below ref so the open crosses it straight
    away. The limit is the only real protection, and it points the way the
    risk does: above ref for a buy, below ref for a sell.
    """
    trigger = _tick_round(symbol, ref * (1 - EPS), "down")
    if side == "BUY":
        limit = _tick_round(symbol, ref * (1 + SLIP_CAP), "up")
        if limit <= trigger:
            limit = _tick_round(symbol, trigger * 1.002, "up")
    else:
        limit = _tick_round(symbol, ref * (1 - SLIP_CAP), "down")
        if limit >= trigger:
            limit = _tick_round(symbol, trigger * 0.998, "down")
    return trigger, limit


async def guard_sell(tr, tranche, symbol, qty):
    """The single most important check in this file.

    The Dhan account is shared with the daily/SL strategy. A5 may only ever sell
    what its OWN book says it owns. Never the broker's figure.
    """
    row = await tr.fetchrow(
        "SELECT coalesce(sum(quantity),0) AS q FROM a5l_position "
        "WHERE tranche=$1 AND symbol=$2 AND status='OPEN'", tranche, symbol)
    owned = int(row["q"]) if row else 0
    if owned <= 0:
        return False, ("REFUSED: a5l_position has no OPEN row for %s in t%d. "
                       "A5 does not own this; it belongs to another strategy "
                       "or the book is stale." % (symbol, tranche))
    if qty > owned:
        return False, ("REFUSED: sell %d of %s but the A5 book owns only %d "
                       "in t%d." % (qty, symbol, owned, tranche))
    return True, ""


async def guard_size(tr, tranche, symbol, value):
    cap = await tr.fetchval(
        "SELECT start_capital FROM a5l_book WHERE tranche=$1", tranche)
    cap = float(cap or 0)
    lim = min(cap * MAX_ORDER_FRAC, MAX_ORDER_ABS) if cap else MAX_ORDER_ABS
    if value > lim:
        return False, ("REFUSED: %s order value Rs.%.0f exceeds the per-order "
                       "ceiling Rs.%.0f (%.0f%% of tranche capital, hard cap "
                       "Rs.%.0f). Sizing-bug tripwire, not a strategy rule."
                       % (symbol, value, lim, MAX_ORDER_FRAC * 100, MAX_ORDER_ABS))
    return True, ""


# Set once per cmd_fire run; see the note at the placement site.
_token_primed = {"done": False}


async def cmd_fire(tr, plan_id, arm):
    why = halted()
    if why:
        print("HALTED — %s\nRemove %s to resume." % (why, KILL_FILE))
        await _event(tr, "FIRE_BLOCKED", "kill file: %s" % why)
        return 2

    plan = await tr.fetchrow("SELECT * FROM a5l_plan WHERE id=$1", plan_id)
    if not plan:
        print("no plan #%d" % plan_id)
        return 1
    if plan["status"] != "APPROVED":
        print("REFUSED: plan #%d is %s, not APPROVED. Approve it in the "
              "dashboard first." % (plan_id, plan["status"]))
        await _event(tr, "FIRE_REFUSED",
                     "plan %d status=%s" % (plan_id, plan["status"]), plan["tranche"])
        return 1

    # ---- ATOMIC CLAIM. 2026-09-16 incident, and the single most important
    # line in this file.
    #
    # The per-item idempotency check below ("already") is correct for SEQUENTIAL
    # invocations, and that is how it was tested. It does nothing against
    # CONCURRENT ones: five dashboard clicks on an unresponsive button produced
    # five /fire calls that each read `already` as empty before any of them had
    # committed an a5l_order row. All five passed the check. All five placed
    # real orders. 733 units intended, 3,665 bought, Rs.4.24 lakh committed, and
    # because ON CONFLICT(plan_item_id) DO UPDATE overwrote the same row each
    # time, the book recorded NONE of it.
    #
    # The fix is to let the database serialise it. Exactly one caller can move
    # the plan APPROVED -> FIRING; every other caller updates zero rows and is
    # refused before it reaches Dhan. A plan left in FIRING after a crash stays
    # blocked, which is the correct direction to fail.
    if arm:
        claimed = await tr.execute(
            "UPDATE a5l_plan SET status='FIRING' WHERE id=$1 AND status='APPROVED'",
            plan_id)
        if claimed.rsplit(" ", 1)[-1] == "0":
            print("REFUSED: plan #%d is already firing or has fired. One fire per "
                  "approval -- re-approve it if you really need to place again."
                  % plan_id)
            await _event(tr, "FIRE_REFUSED_RACE",
                         "concurrent/duplicate fire blocked for plan %d" % plan_id,
                         plan["tranche"])
            return 1

    book = await tr.fetchrow("SELECT * FROM a5l_book WHERE tranche=$1", plan["tranche"])
    if not book or not book["active"]:
        print("REFUSED: tranche %d is not active/funded." % plan["tranche"])
        return 1

    items = await tr.fetch(
        "SELECT * FROM a5l_plan_item WHERE plan_id=$1 ORDER BY side DESC, rank NULLS LAST",
        plan_id)
    if not items:
        print("plan #%d has no items" % plan_id)
        return 1

    # Only orders that actually REACHED Dhan block a re-fire. DRYRUN rows must
    # not, or the normal workflow -- dry-run first, then arm -- would place
    # nothing and look like it had succeeded. They are overwritten on arm.
    already = set(r["plan_item_id"] for r in await tr.fetch(
        "SELECT plan_item_id FROM a5l_order WHERE plan_id=$1 AND status <> 'DRYRUN'",
        plan_id))
    if already:
        print("NOTE: %d item(s) of this plan already have orders; they will be "
              "skipped (idempotent)." % len(already))

    mode = "LIVE — placing real orders" if arm else "DRY RUN — no API calls"
    print("\n=== plan #%d  tranche %d  signal %s  [%s] ===\n"
          % (plan_id, plan["tranche"], plan["signal_date"], mode))

    dhan = None
    if arm:
        from web_api import dhan_client as dhan

    ok_n = refused_n = err_n = 0
    for it in items:
        if it["id"] in already:
            continue
        side, sym, qty = it["side"], it["symbol"], int(it["quantity"])
        ref = float(it["ref_price"] or 0)
        if qty <= 0 or ref <= 0:
            print("  SKIP  %-4s %-14s qty=%s ref=%s" % (side, sym, qty, ref))
            continue

        if side == "SELL":
            ok, msg = await guard_sell(tr, plan["tranche"], sym, qty)
            if not ok:
                print("  " + msg)
                await _event(tr, "SELL_REFUSED", msg, plan["tranche"])
                refused_n += 1
                continue

        # CASH plans use a PLAIN LIMIT order, not a forever order.
        #
        # 2026-09-16, found on the first real order. A5's equity orders are
        # forever orders whose trigger sits just BELOW ref, so the OPENING TICK
        # crosses it and the order behaves as market-on-open -- matching the
        # backtest's fill_open convention. That only works if the order is
        # placed BEFORE the open. Placed intra-session with the price already
        # above the trigger, there is no crossing event and the order rests as
        # PENDING indefinitely (observed: dhan#23132609161382, BUY LIQUIDCASE
        # trigger 115.67 with the market at 115.94, never triggered).
        #
        # A cash sweep has none of the reasons that motivated forever orders:
        # no need to fill at a particular open, no selection bias to avoid (the
        # instrument does not dip), and no gap risk. A plain CNC LIMIT fills
        # immediately and needs no resting-order management at all.
        #
        # Equity plans are UNCHANGED and still use forever orders.
        is_cash = (plan["kind"] in ("CASH", "TRIM"))   # 2026-10-21: TRIM = intraday plain-limit sells
        if is_cash:
            trig = 0.0
            lim = _tick_round(sym, ref * (1 + SLIP_CAP) if side == "BUY"
                              else ref * (1 - SLIP_CAP),
                              "up" if side == "BUY" else "down")
        elif side == "BUY" and (plan["kind"] == "REALLOC" or "signal-day HIGH" in (plan["note"] or "")):
            # 2026-10-08, Kamal: Policy E replacement buys trigger AT the signal
            # day's HIGH (ref), not 0.2% below it -- a buy only on a move through
            # that high. Limit stays SLIP_CAP above ref.
            trig = _tick_round(sym, ref, "up")
            lim = _tick_round(sym, ref * (1 + SLIP_CAP), "up")
        else:
            trig, lim = price_levels(sym, side, ref)
        value = qty * ref
        ok, msg = await guard_size(tr, plan["tranche"], sym, value)
        if not ok:
            print("  " + msg)
            await _event(tr, "SIZE_REFUSED", msg, plan["tranche"])
            refused_n += 1
            continue

        sec_id = None
        if arm:
            # 2026-09-16. dhan_client._request() BLIND-RETRIES any method on a
            # DH-906/401 token error, including POST. If the first attempt
            # actually reached the exchange and only the RESPONSE was misread,
            # the retry places a SECOND real order while a5l_order records one.
            # Observed today on a DELETE: the cancel succeeded and was reported
            # as FAILED. On a place that shape is a duplicate order.
            #
            # Fixing the shared retry properly means touching code the daily/SL
            # strategy also uses, so instead we close the window: force a fresh
            # token BEFORE any placement, so no refresh can happen mid-call.
            if not _token_primed["done"]:
                dhan.get_token(force_refresh=True)
                _token_primed["done"] = True
                print("  [token refreshed before placing — no mid-call retry possible]")
            sec_id = dhan.get_security_id(sym)
            if not sec_id:
                m = "no Dhan security id for %s — skipped" % sym
                print("  ERROR " + m)
                await _event(tr, "ORDER_ERROR", m, plan["tranche"])
                err_n += 1
                continue

        payload = {"side": side, "symbol": sym, "securityId": sec_id,
                   "quantity": qty, "ref": ref, "trigger": trig, "limit": lim,
                   "productType": "CNC", "orderType": "LIMIT",
                   "mechanism": "PLAIN_LIMIT" if is_cash else "FOREVER",
                   "value": round(value, 2)}
        if is_cash:
            print("  %-4s %-14s qty %6d  ref %10.2f  LIMIT %9.2f  Rs.%11.0f  [plain limit]"
                  % (side, sym, qty, ref, lim, value))
        else:
            print("  %-4s %-14s qty %6d  ref %10.2f  trig %10.2f  lim %10.2f  Rs.%11.0f"
                  % (side, sym, qty, ref, trig, lim, value))

        oid = await tr.fetchval(
            "INSERT INTO a5l_order (plan_id, plan_item_id, tranche, side, symbol,"
            " security_id, quantity, ref_price, trigger_price, limit_price,"
            " status, payload) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)"
            " ON CONFLICT (plan_item_id) DO UPDATE SET"
            "   security_id=EXCLUDED.security_id, quantity=EXCLUDED.quantity,"
            "   ref_price=EXCLUDED.ref_price, trigger_price=EXCLUDED.trigger_price,"
            "   limit_price=EXCLUDED.limit_price, status=EXCLUDED.status,"
            "   payload=EXCLUDED.payload, error=NULL"
            " RETURNING id",
            plan_id, it["id"], plan["tranche"], side, sym, sec_id, qty, ref,
            trig, lim, "NEW" if arm else "DRYRUN", json.dumps(payload))

        if not arm:
            ok_n += 1
            continue

        try:
            # Explicit levels: what we recorded above is exactly what is placed.
            if is_cash:
                res = dhan.place_order(sec_id, qty, side, order_type="LIMIT",
                                       price=lim, product_type="CNC")
            else:
                res = dhan.place_forever(sec_id, qty, side, trig, lim, sym)
        except Exception as e:
            res = {"success": False, "error": "%s: %s" % (type(e).__name__, e)}

        if res.get("success"):
            await tr.execute(
                "UPDATE a5l_order SET status='PLACED', dhan_order_id=$1,"
                " placed_at=now() WHERE id=$2", str(res.get("orderId")), oid)
            print("        -> PLACED dhan#%s" % res.get("orderId"))
            ok_n += 1
        else:
            await tr.execute(
                "UPDATE a5l_order SET status='ERROR', error=$1 WHERE id=$2",
                str(res.get("error"))[:500], oid)
            print("        -> ERROR %s" % res.get("error"))
            err_n += 1

    if arm and ok_n:
        await tr.execute("UPDATE a5l_plan SET status='FIRED' WHERE id=$1", plan_id)
        await _event(tr, "PLAN_FIRED",
                     "plan %d: %d placed, %d refused, %d errored"
                     % (plan_id, ok_n, refused_n, err_n), plan["tranche"])

    print("\n  %d order(s) %s, %d refused by guards, %d errored."
          % (ok_n, "placed" if arm else "would be placed", refused_n, err_n))
    if not arm:
        print("  DRY RUN — nothing reached Dhan. Re-run with --arm to place.")
    return 0


async def cmd_sync(tr, arm):
    """Poll Dhan for fills on our resting orders and update the book."""
    rows = await tr.fetch(
        "SELECT * FROM a5l_order WHERE status IN ('PLACED','PARTIAL') ORDER BY id")
    if not rows:
        print("no resting orders to sync")
        return 0
    if not arm:
        print("DRY RUN — %d resting order(s) would be polled:" % len(rows))
        for r in rows:
            print("  %-4s %-14s qty %6d dhan#%s"
                  % (r["side"], r["symbol"], r["quantity"], r["dhan_order_id"]))
        return 0

    from web_api import dhan_client as dhan
    book = {}
    for t in dhan.get_trades() or []:
        oid = str(t.get("orderId") or "")
        if oid:
            book.setdefault(oid, []).append(t)

    # A forever order never fills under its OWN id. When it triggers, Dhan
    # spawns a CHILD order in the regular order book whose `algoId` is the
    # forever order's id, and the trade tape references that CHILD's orderId.
    # Matching /trades on the forever id alone therefore finds nothing.
    #
    # Found 2026-09-17 on plan #29: 24 of 27 orders filled for real at the open
    # and cmd_sync reported "no fills matched the trade tape", leaving the book
    # empty while the broker held 24 positions. The earlier `tradedQuantity`
    # fix was necessary but not sufficient -- the CASH plans it was found on
    # were plain limits, which do fill under their own id, so this second half
    # of the defect stayed hidden.
    child = {}
    for o in dhan.get_orders() or []:
        algo = str(o.get("algoId") or "")
        oid = str(o.get("orderId") or "")
        if algo and oid and algo != oid:
            child.setdefault(algo, []).append(oid)

    applied = 0
    for r in rows:
        own = str(r["dhan_order_id"] or "")
        ids, seen = [], set()
        for i in [own] + child.get(own, []):
            if i and i not in seen:
                seen.add(i)
                ids.append(i)
        fills = [f for i in ids for f in book.get(i, [])]
        if not fills:
            continue
        # Dhan's /trades payload names the filled size `tradedQuantity`.
        # This looked only for `filledQty`/`quantity`, got 0 on every fill, and
        # hit the `qty <= 0: continue` below -- so cmd_sync SILENTLY recorded
        # nothing, ever. The a5-sync timer inherited the same dead path.
        # Found 2026-09-16 when four real sell fills refused to post.
        def _fq(f):
            return int(f.get("tradedQuantity") or f.get("filledQty")
                       or f.get("quantity") or 0)

        qty = sum(_fq(f) for f in fills)
        if qty <= 0:
            print("  %-14s %-4s dhan#%s matched %d trade row(s) but no quantity "
                  "could be read — NOT applied, investigate"
                  % (r["symbol"], r["side"], r["dhan_order_id"], len(fills)))
            continue
        notional = sum(
            float(f.get("tradedPrice") or f.get("price") or 0) * _fq(f)
            for f in fills)
        avg = notional / qty if qty else 0.0
        status = "FILLED" if qty >= r["quantity"] else "PARTIAL"
        await tr.execute(
            "UPDATE a5l_order SET filled_qty=$1, avg_fill=$2, status=$3,"
            " filled_at=now() WHERE id=$4", qty, avg, status, r["id"])
        await _apply_fill(tr, r, qty, avg)
        print("  %-14s %-4s %d/%d @ %.2f -> %s"
              % (r["symbol"], r["side"], qty, r["quantity"], avg, status))
        applied += 1
    if applied == 0:
        print("polled %d resting order(s); no fills matched the trade tape."
              % len(rows))
    else:
        print("applied %d fill(s) of %d resting order(s)." % (applied, len(rows)))
    return 0


async def _apply_fill(tr, order, qty, avg):
    """Move a fill into a5l_position. Buys open/extend, sells reduce/close."""
    t, sym = order["tranche"], order["symbol"]
    if order["side"] == "BUY":
        existing = await tr.fetchrow(
            "SELECT * FROM a5l_position WHERE tranche=$1 AND symbol=$2 AND status='OPEN'",
            t, sym)
        if existing:
            nq = existing["quantity"] + qty
            navg = ((float(existing["avg_price"]) * existing["quantity"]) + avg * qty) / nq
            await tr.execute(
                "UPDATE a5l_position SET quantity=$1, avg_price=$2 WHERE id=$3",
                nq, navg, existing["id"])
        else:
            await tr.execute(
                "INSERT INTO a5l_position (tranche, symbol, quantity, avg_price,"
                " entry_date, status) VALUES ($1,$2,$3,$4,$5,'OPEN')",
                t, sym, qty, avg, date.today())
        await tr.execute(
            "UPDATE a5l_book SET cash = cash - $1 WHERE tranche=$2", qty * avg, t)
    else:
        pos = await tr.fetchrow(
            "SELECT * FROM a5l_position WHERE tranche=$1 AND symbol=$2 AND status='OPEN'",
            t, sym)
        if not pos:
            await _event(tr, "FILL_ORPHAN",
                         "SELL fill for %s with no OPEN position" % sym, t)
            return
        sell_qty = min(qty, pos["quantity"])
        pnl = (avg - float(pos["avg_price"])) * sell_qty
        remaining = pos["quantity"] - sell_qty
        if remaining > 0:
            await tr.execute(
                "UPDATE a5l_position SET quantity=$1, realized_pnl="
                "coalesce(realized_pnl,0)+$2 WHERE id=$3", remaining, pnl, pos["id"])
        else:
            await tr.execute(
                "UPDATE a5l_position SET status='CLOSED', exit_date=$1, exit_price=$2,"
                " exit_reason='REBALANCE', realized_pnl=coalesce(realized_pnl,0)+$3,"
                " quantity=0 WHERE id=$4", date.today(), avg, pnl, pos["id"])
        await tr.execute(
            "UPDATE a5l_book SET cash = cash + $1 WHERE tranche=$2", sell_qty * avg, t)


async def cmd_cancel(tr, plan_id, arm):
    rows = await tr.fetch(
        "SELECT * FROM a5l_order WHERE plan_id=$1 AND status IN ('PLACED','PARTIAL')",
        plan_id)
    if not rows:
        print("nothing resting for that plan")
        return 0
    if not arm:
        print("DRY RUN — would cancel %d resting order(s)" % len(rows))
        for r in rows:
            print("  %-4s %-14s dhan#%s" % (r["side"], r["symbol"], r["dhan_order_id"]))
        return 0
    from web_api import dhan_client as dhan
    for r in rows:
        try:
            # A plain limit order and a forever order are cancelled through
            # DIFFERENT Dhan endpoints. The mechanism is recorded in the order's
            # payload at placement time; orders written before 2026-09-16 have
            # no such key and are forever orders by definition.
            try:
                _pl = r["payload"]
                if isinstance(_pl, str):
                    _pl = json.loads(_pl)
                _mech = (_pl or {}).get("mechanism", "FOREVER")
            except Exception:
                _mech = "FOREVER"
            if _mech == "PLAIN_LIMIT":
                res = dhan.cancel_order(r["dhan_order_id"])
            else:
                res = dhan.cancel_forever_order(r["dhan_order_id"])
            if res.get("success"):
                await tr.execute(
                    "UPDATE a5l_order SET status='CANCELLED' WHERE id=$1", r["id"])
                print("  cancelled %s dhan#%s" % (r["symbol"], r["dhan_order_id"]))
            else:
                print("  FAILED %s: %s" % (r["symbol"], res.get("error")))
        except Exception as e:
            print("  FAILED %s: %s" % (r["symbol"], e))
    return 0


async def cmd_status(tr):
    why = halted()
    print("kill file : %s" % (("ACTIVE — " + why) if why else "clear"))
    books = await tr.fetch("SELECT * FROM a5l_book ORDER BY tranche")
    for b in books:
        flag = "active" if b["active"] else "INACTIVE"
        print("  t%d  capital Rs.%10.0f  cash Rs.%10.0f  [%s]"
              % (b["tranche"], float(b["start_capital"]), float(b["cash"]), flag))
    plans = await tr.fetch(
        "SELECT id, tranche, signal_date, status FROM a5l_plan ORDER BY id DESC LIMIT 5")
    print("\n  recent plans:")
    for p in plans:
        print("    #%d  t%d  %s  %s"
              % (p["id"], p["tranche"], p["signal_date"], p["status"]))
    orders = await tr.fetch(
        "SELECT status, count(*) n FROM a5l_order GROUP BY status ORDER BY status")
    print("\n  orders:")
    for o in orders:
        print("    %-10s %4d order(s)" % (o["status"], o["n"]))
    pos = await tr.fetch(
        "SELECT tranche, count(*) n FROM a5l_position WHERE status='OPEN' "
        "GROUP BY tranche ORDER BY tranche")
    print("\n  open positions:")
    for p in pos:
        print("    t%d  %d" % (p["tranche"], p["n"]))
    return 0


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fire", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--cancel", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--plan", type=int)
    ap.add_argument("--arm", action="store_true",
                    help="actually place/cancel orders. Without this everything is a dry run.")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    tr = await asyncpg.create_pool(TRADE_DSN, min_size=1, max_size=3)
    try:
        await tr.execute(SCHEMA)
        if a.status:
            return await cmd_status(tr)
        if a.fire:
            if not a.plan:
                print("--fire needs --plan N")
                return 1
            return await cmd_fire(tr, a.plan, a.arm)
        if a.sync:
            return await cmd_sync(tr, a.arm)
        if a.cancel:
            if not a.plan:
                print("--cancel needs --plan N")
                return 1
            return await cmd_cancel(tr, a.plan, a.arm)
        ap.print_help()
        return 0
    finally:
        await tr.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()) or 0)
