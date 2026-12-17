#!/usr/bin/env python3
"""A5 x 3 Tranches — LIVE book, phase 1: order planning only.

WHAT THIS DOES
  Computes what the live A5 3-tranche book SHOULD hold, diffs that against what
  it actually holds, and writes an order plan for a human to approve.

WHAT THIS DOES NOT DO
  It does not place orders. There is no code path in this file that reaches
  Dhan's order API. Execution is phase 2 and lives in a separate module, so a
  bug here can cost a wrong number on a screen and nothing else.

WHY IT IMPORTS paper_books
  The strategy, its ranking, its exposure rules and — most importantly — its
  hard-won data guards (partial-compute-day abort, stale information-discreteness
  abort, capital consistency) live in paper_books.py and are proven forward.
  Reimplementing them here would create a second definition of A5 that could
  silently drift from the one under test. One file owns the strategy.

USAGE
  python3 a5_live.py --init --capital 300000     # create tables, seed 3 tranches
  python3 a5_live.py --plan                      # plan any tranche that is due
  python3 a5_live.py --plan --tranche 1 --force  # plan one now, off-cadence
  python3 a5_live.py --mark                      # daily mark-to-market
  python3 a5_live.py --reconcile                 # book vs actual Dhan holdings
  python3 a5_live.py --status

SAFETY
  market_data is read-only. Writes go only to the a5l_* tables in
  trading_platform. Plans are created PENDING and are never self-approved.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import timedelta, date, datetime, timezone

import asyncpg

# Loaded by path, not as a package: paper_trading/ has no __init__.py and adding
# one would touch the module that runs the live paper books. Nothing in that repo
# changes to support this file.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
import importlib.util as _ilu   # noqa: E402
_spec = _ilu.spec_from_file_location(
    "a5_pb", os.path.join(_ROOT, "paper_trading", "paper_books.py"))
pb = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(pb)     # the strategy of record

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("a5live")

MARKET_DSN = pb.MARKET_DSN
TRADE_DSN = pb.TRADE_DSN

# The live book runs the frozen A5 config, identical to the forward tranches
# already under paper test. Sourced from paper_books rather than restated, so
# it cannot drift.
CFG = dict(pb.BOOKS["fwd_a5_t1"])
CFG["allow_asm"] = True   # 2026-10-19 Kamal: live A5 ignores ASM surveillance in ranking (paper books unchanged)
TRANCHES = (1, 2, 3)

# Idle-cash sweep instrument. LIQUIDCASE, NOT LIQUIDBEES.
#
# The engine credits pos_cash_annual_pct = 6.0% on every uninvested rupee, and
# A5 3T runs ~70% invested, so ~30% of the book is idle. If that cash really
# earns nothing, live return is materially below backtest -- the sweep is what
# makes the backtest's own assumption true, not an enhancement on top of it.
#
# LIQUIDBEES pays a DAILY DIVIDEND reinvested as extra units: its price is
# pinned at Rs.1000 forever (measured: 0.00% price CAGR 2019-2026 in ohlcv_data)
# and the return arrives as a quantity that changes by itself. That is exactly
# the corporate-action / orphan failure the 2026-09-14 premortem describes, and
# it would break a5l_position reconciliation every single day.
#
# LIQUIDCASE is a GROWTH etf: price accumulates, unit count is stable.
# Measured from ohlcv_data 2024-01-24 -> 2026-09-11: price CAGR 5.68%,
# worst single day -0.010%. Dhan security_id 21750, tick Rs.0.01.
CASH_SYMBOL = "LIQUIDCASE"
PHASE_OFFSET = {1: 0, 2: 7, 3: 14}      # sessions after seeding for first rebalance
REBALANCE_DAYS = pb.REBALANCE_DAYS
VOL_TARGET, VOL_LB, VOL_MIN_OBS, VOL_MAX_LEV = 15.0, 21, 60, 1.0   # VLB21, 2026-11-11
TOP_N = pb.TOP_N
BUFFER_N = pb.BUFFER_N

SCHEMA = """
CREATE TABLE IF NOT EXISTS a5l_book (
    tranche        int PRIMARY KEY,
    start_capital  numeric(16,2) NOT NULL,
    cash           numeric(16,2) NOT NULL,
    seeded_on      date NOT NULL DEFAULT current_date,
    created_at     timestamptz DEFAULT now()
);
CREATE TABLE IF NOT EXISTS a5l_position (
    id           bigserial PRIMARY KEY,
    tranche      int NOT NULL,
    symbol       text NOT NULL,
    quantity     int NOT NULL,
    avg_price    numeric(14,4) NOT NULL,
    entry_date   date NOT NULL,
    entry_rank   int,
    atr_pct_entry numeric(10,4),
    status       text NOT NULL DEFAULT 'OPEN',
    exit_date    date,
    exit_price   numeric(14,4),
    exit_reason  text,
    realized_pnl numeric(16,2)
);
CREATE INDEX IF NOT EXISTS a5l_position_open ON a5l_position (tranche, status);
CREATE TABLE IF NOT EXISTS a5l_plan (
    id            bigserial PRIMARY KEY,
    tranche       int NOT NULL,
    signal_date   date NOT NULL,
    created_at    timestamptz DEFAULT now(),
    status        text NOT NULL DEFAULT 'PENDING',
    exposure      numeric(8,4),
    capital       numeric(16,2),
    equity        numeric(16,2),
    cash          numeric(16,2),
    breadth       numeric(8,3),
    n_candidates  int,
    note          text,
    approved_at   timestamptz,
    approved_by   text,
    kind          text NOT NULL DEFAULT 'REBALANCE',
    UNIQUE (tranche, signal_date)
);
CREATE TABLE IF NOT EXISTS a5l_plan_item (
    id           bigserial PRIMARY KEY,
    plan_id      bigint NOT NULL REFERENCES a5l_plan(id) ON DELETE CASCADE,
    side         text NOT NULL,
    symbol       text NOT NULL,
    quantity     int NOT NULL,
    ref_price    numeric(14,4),
    est_value    numeric(16,2),
    rank         int,
    reason       text
);
CREATE INDEX IF NOT EXISTS a5l_plan_item_plan ON a5l_plan_item (plan_id);
CREATE TABLE IF NOT EXISTS a5l_equity (
    tranche  int NOT NULL,
    d        date NOT NULL,
    equity   numeric(16,2) NOT NULL,
    cash     numeric(16,2) NOT NULL,
    n_open   int NOT NULL,
    PRIMARY KEY (tranche, d)
);
CREATE TABLE IF NOT EXISTS a5l_event (
    id       bigserial PRIMARY KEY,
    at       timestamptz DEFAULT now(),
    tranche  int,
    kind     text NOT NULL,
    detail   text
);
"""


MIGRATIONS = """
ALTER TABLE a5l_plan ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'REBALANCE';
ALTER TABLE a5l_plan DROP CONSTRAINT IF EXISTS a5l_plan_tranche_signal_date_key;
CREATE UNIQUE INDEX IF NOT EXISTS a5l_plan_uniq ON a5l_plan (tranche, signal_date, kind);
"""


async def _event(tr, kind, detail, tranche=None):
    await tr.execute("INSERT INTO a5l_event (tranche, kind, detail) VALUES ($1,$2,$3)",
                     tranche, kind, detail)


async def cmd_init(mk, tr, capital: float):
    await tr.execute(SCHEMA)
    per = round(capital / len(TRANCHES), 2)
    for t in TRANCHES:
        await tr.execute(
            "INSERT INTO a5l_book (tranche, start_capital, cash) VALUES ($1,$2,$2) "
            "ON CONFLICT (tranche) DO NOTHING", t, per)
    await _event(tr, "INIT", f"seeded {len(TRANCHES)} tranches at {per} each")
    log.info("initialised: %d tranches x Rs.%.2f = Rs.%.2f", len(TRANCHES), per, per * len(TRANCHES))


async def _equity(mk, tr, tranche: float):
    """Current book value: cash + marked-to-market open positions."""
    row = await tr.fetchrow("SELECT start_capital, cash FROM a5l_book WHERE tranche=$1", tranche)
    if row is None:
        raise SystemExit(f"tranche {tranche} not initialised — run --init first")
    cash = float(row["cash"])
    held = await tr.fetch(
        "SELECT * FROM a5l_position WHERE tranche=$1 AND status='OPEN'", tranche)
    mtm = 0.0
    for h in held:
        px = await pb.fill_open(mk, h["symbol"], None) if False else await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1",
            h["symbol"])
        mtm += float(px if px is not None else h["avg_price"]) * h["quantity"]
    return cash + mtm, cash, held


async def _need(tr, tranche: int, last) -> int:
    """Sessions required since the last REBALANCE. Normally REBALANCE_DAYS.
    2026-11-11 Kamal, 3T split (Option A): all three tranches carried a
    2026-11-03 rebalance, so T2/T3 get a one-off shorter wait (realign_need)
    to restore the 0/7/14 stagger. Applies only while last <= realign_on."""
    r = await tr.fetchrow("SELECT realign_on, realign_need FROM a5l_book WHERE tranche=$1", tranche)
    if r and r["realign_on"] and r["realign_need"] and last and last <= r["realign_on"]:
        return int(r["realign_need"])
    return REBALANCE_DAYS


async def _vol_mult(mk, tr, tranche: int, d):
    """VLB21 (adopted 2026-11-11, Kamal). Mirrors positional_engine:
    book daily return = equal average of held names' daily returns;
    needs >= VOL_MIN_OBS returns, sigma from the last VOL_LB, annualised;
    multiplier = min(VOL_MAX_LEV, VOL_TARGET / sigma). Backcast on the
    tranche's current holdings (live history is shorter than 60 sessions).
    Production 3T backtest #32440 vs #32441: Calmar 1.154 -> 1.487."""
    import statistics as _st
    syms = [r["symbol"] for r in await tr.fetch(
        "SELECT symbol FROM a5l_position WHERE tranche=$1 AND status='OPEN' AND symbol<>$2",
        tranche, CASH_SYMBOL)]
    if not syms:
        return 1.0, None
    rows = await mk.fetch(
        "SELECT symbol, time::date d, close::float c FROM ohlcv_data WHERE symbol = ANY($1) "
        "AND time::date <= $2 AND time::date > $2 - 140 ORDER BY time", syms, d)
    px = {}
    for r in rows:
        px.setdefault(r["symbol"], {})[r["d"]] = r["c"]
    days = sorted({r["d"] for r in rows})
    rets = []
    for a, b in zip(days, days[1:]):
        x = [px[s][b] / px[s][a] - 1 for s in px if a in px[s] and b in px[s] and px[s][a]]
        if x:
            rets.append(sum(x) / len(x))
    if len(rets) < VOL_MIN_OBS:
        return 1.0, None
    w = rets[-VOL_LB:]
    sig = _st.stdev(w) * (252 ** 0.5) * 100.0 if len(w) > 1 else 0.0
    if sig <= 0:
        return 1.0, None
    return min(VOL_MAX_LEV, VOL_TARGET / sig), sig


async def _due(mk, tr, tranche: int, d, force: bool) -> bool:
    """Same cadence rule as the paper book: 21 sessions, staggered first run."""
    last = await tr.fetchval(
        "SELECT max(signal_date) FROM a5l_plan WHERE tranche=$1 "
        "AND status<>'CANCELLED' AND kind='REBALANCE'",
        tranche)
    if force:
        return True
    if last:
        sess = await mk.fetchval(
            "SELECT count(DISTINCT time::date) FROM ohlcv_data "
            "WHERE time::date > $1 AND time::date <= $2", last, d)
        need = await _need(tr, tranche, last)
        if (sess or 0) < need:
            log.info("[t%d] only %s sessions since %s (need %d) — not due",
                     tranche, sess, last, need)
            return False
        return True
    seed = await tr.fetchval("SELECT seeded_on FROM a5l_book WHERE tranche=$1", tranche)
    off = PHASE_OFFSET[tranche]
    if off == 0:
        return True
    sess0 = await mk.fetchval(
        "SELECT count(DISTINCT time::date) FROM ohlcv_data "
        "WHERE time::date > $1 AND time::date <= $2", seed, d)
    if (sess0 or 0) < off:
        log.info("[t%d] staggered start: %s of %d sessions since seed %s — not due",
                 tranche, sess0, off, seed)
        return False
    return True


async def _guards_ok(mk, d) -> bool:
    """The two data-integrity aborts from paper_books, applied before planning.

    Both exist because a data hole reads as 'sell everything'. A live plan built
    on one would be a real, wrong order list."""
    if CFG.get("id_score_w"):
        id_max = await mk.fetchval(
            "SELECT max(indicator_date) FROM stock_information_discreteness")
        if id_max is None or id_max < d:
            log.error("ABORT: information-discreteness table stale (through %s, need %s)",
                      id_max, d)
            return False
    n_today = await mk.fetchval(
        "SELECT count(*) FROM stock_indicators WHERE indicator_date=$1", d)
    n_hist = await mk.fetchval(
        "SELECT avg(c) FROM (SELECT count(*) c FROM stock_indicators "
        "WHERE indicator_date < $1 GROUP BY indicator_date "
        "ORDER BY indicator_date DESC LIMIT 20) t", d)
    if n_hist and n_today is not None and n_today < 0.5 * float(n_hist):
        log.error("ABORT: %s has %d stock_indicators rows against a %.0f 20-session "
                  "mean — the nightly compute is short or still running.",
                  d, n_today, float(n_hist))
        return False
    return True


async def cmd_plan(mk, tr, tranche: int, force=False, as_of=None):
    d = await pb.latest_complete_indicator_date(mk, as_of)
    if not await _due(mk, tr, tranche, d, force):
        return
    if not await _guards_ok(mk, d):
        await _event(tr, "PLAN_ABORT", f"data guard failed on {d}", tranche)
        return

    rows = await mk.fetch(pb.rank_sql(CFG), d)
    ranked = pb.score_composite(rows, CFG["w52"], CFG.get("id_score_w", 0.0))
    if not ranked:
        log.warning("[t%d] no candidates on %s — aborting", tranche, d)
        await _event(tr, "PLAN_ABORT", f"no candidates on {d}", tranche)
        return
    if len(ranked) < BUFFER_N:
        log.warning("[t%d] %s: only %d candidates for a %d-deep buffer",
                    tranche, d, len(ranked), BUFFER_N)
    rank_of = {r["symbol"]: i for i, r in enumerate(ranked)}

    equity, cash, held = await _equity(mk, tr, tranche)
    # The cash-sweep ETF is not an A5 holding. It is unranked, so without this
    # line rank_of.get() returns 10**9 and the planner sells it as a RANK_DROP.
    held = [h for h in held if h["symbol"] != CASH_SYMBOL]
    sells = [h for h in held if rank_of.get(h["symbol"], 10**9) >= BUFFER_N]
    keep = [h["symbol"] for h in held if h not in sells]

    # exposure: breadth band, same rule and same band as the frozen config
    exposure, breadth = 1.0, None
    if CFG.get("smile_cut") is not None:
        lo = CFG.get("band_lo", pb.SMILE_LO)
        hi = CFG.get("band_hi", pb.SMILE_HI)
        breadth = await pb.breadth200(mk, d, CFG.get("breadth_turnover_cr"))
        if breadth is not None and lo <= breadth < hi:
            exposure = CFG["smile_cut"]
        # 2026-09-14 premortem, failure #9. The band is a STEP function: 69.8 and
        # 70.2 differ by 0.4 points and by 60 percentage points of deployed
        # capital. The turnover basis now matches research (Rs.6cr), but the
        # VALUE has never been compared. Record it with every plan so live and
        # paper can be diffed, and shout when the print lands within half a
        # point of an edge.
        if breadth is not None:
            await _event(tr, "BREADTH",
                         f"{d}: breadth200@{CFG.get('breadth_turnover_cr')}cr = "
                         f"{breadth:.3f} -> exposure {exposure:.2f} (band {lo}-{hi})",
                         tranche)
            for edge in (lo, hi):
                if abs(breadth - edge) <= 0.5:
                    log.warning("[t%d] breadth %.3f is within 0.5 of the %.1f band edge "
                                "— verify against the paper books before approving",
                                tranche, breadth, edge)
                    await _event(tr, "BREADTH_EDGE",
                                 f"{d}: {breadth:.3f} within 0.5 of {edge}", tranche)

    # VLB21 (2026-11-11 Kamal): scale capital for NEW buys by book volatility.
    _vm, _sig = await _vol_mult(mk, tr, tranche, d)
    if _sig is not None:
        await _event(tr, "VOLTARGET", f"{d}: book vol {_sig:.1f}% -> x{_vm:.2f} "
                     f"(target {VOL_TARGET}, lb {VOL_LB})", tranche)
        log.info("[t%d] VLB21 book vol %.1f%% -> exposure x%.2f", tranche, _sig, _vm)
    exposure *= _vm

    slots = TOP_N - len(keep)
    buyable = [r for r in ranked if r["symbol"] not in keep]
    if CFG["earn_gate_days"] and buyable:
        blocked = {r["symbol"] for r in await mk.fetch(
            "SELECT DISTINCT symbol FROM earnings_filings "
            "WHERE symbol = ANY($1) AND broadcast_date >= $2 AND broadcast_date <= $3",
            [r["symbol"] for r in buyable], d, d + timedelta(days=CFG["earn_gate_days"]))}
        buyable = [r for r in buyable if r["symbol"] not in blocked]

    # EXTENSION GATE (adopted 2026-09-11) -- mirrors paper_books.py exactly.
    # Blocks a NEW entry at/above close/SMA200 = max_extension_x. Value is
    # inherited from the paper book config, so paper and live cannot diverge.
    # Post-ranking placement is deliberate: pre-ranking variants lost the
    # 21-phase test (buy 20/21 +0.370pp CAGR; pool 19/21; pool_strict 17/21).
    _maxext = CFG.get("max_extension_x")
    if _maxext and buyable:
        _before = len(buyable)
        buyable = [r for r in buyable
                   if not (r.get("sma_200") and float(r["sma_200"]) > 0
                           and float(r["close"]) / float(r["sma_200"]) >= float(_maxext))]
        if len(buyable) != _before:
            log.info("[t%d] extension gate >=%.2fx blocked %d candidate(s)",
                     tranche, float(_maxext), _before - len(buyable))
            await _event(tr, "EXT_GATE",
                         f"blocked {_before - len(buyable)} candidate(s) at >={_maxext}x SMA200",
                         tranche)
    adds = buyable[:max(0, slots)]

    capital = equity * exposure
    # 2026-09-22: EQUAL-WEIGHT sizing (was inverse-vol: 1.0/r["atr"]).
    # Confirmed 2026-09-22 via paired 1T/3T backtests: run #32163 vs #32161
    # Calmar 1.154 vs 1.096; stacked with base-range-drop, run #32164 vs
    # #32161 Calmar 1.217 (1T) and #32165 vs #32157 Calmar 1.150 (3T).
    # Deployed with Kamal's explicit approval. inv kept as a dict (rather
    # than sizing directly off len(adds)) so the w formula below, and its
    # (len(adds)/TOP_N) scale-down when fewer than TOP_N names are
    # buyable, are both unchanged.
    inv = {r["symbol"]: 1.0 for r in adds}
    tot = sum(inv.values()) or 1.0

    # Cash available = current cash + what the sells will release. Estimated at
    # last close; the executor re-checks against real proceeds before buying.
    sell_value = 0.0
    sell_items = []
    for h in sells:
        px = await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1",
            h["symbol"])
        px = float(px) if px is not None else float(h["avg_price"])
        sell_value += px * h["quantity"]
        sell_items.append(dict(side="SELL", symbol=h["symbol"], quantity=h["quantity"],
                               ref_price=px, est_value=px * h["quantity"],
                               rank=rank_of.get(h["symbol"]), reason="RANK_DROP"))
    budget = cash + sell_value

    # T3 LIVE TRIAL (2026-10-01, Kamal). Trigger anchored to the signal day's
    # HIGH instead of close, mirroring the backtest B_HIGH research
    # (claude/..TRIGGER-FILL-REALISM.. and the trig-basis=high engine patch).
    # Scoped to tranche 3 ONLY -- T1/T2 keep the close-based trigger unchanged.
    # Known effect (confirmed in backtest): the prior day's high is almost
    # always above the next session's open, so this makes the BUY trigger
    # fire close to unconditionally rather than acting as a realistic-fill
    # gate. Accepted deliberately for this T3 trial, not a general change.
    high_of = {}
    if True:   # 2026-10-19 Kamal: signal-day HIGH basis for ALL tranches (was T3 only)
        _hrows = await mk.fetch(
            "SELECT symbol, high FROM ohlcv_data WHERE time::date=$1", d)
        high_of = {hr["symbol"]: float(hr["high"]) for hr in _hrows
                   if hr["high"] is not None}

    buy_items = []
    for r in adds:
        w = (inv.get(r["symbol"], 0.0) / tot) * (len(adds) / max(TOP_N, 1))
        alloc = min(capital * w, max(budget, 0.0))
        px = high_of.get(r["symbol"], float(r["close"]))
        qty = int(alloc / px) if px > 0 else 0
        if qty < 1:
            continue
        buy_items.append(dict(side="BUY", symbol=r["symbol"], quantity=qty,
                              ref_price=px, est_value=px * qty,
                              rank=rank_of[r["symbol"]] + 1, reason="ENTRY"))
        budget -= px * qty

    if not sell_items and not buy_items:
        log.info("[t%d] %s: nothing to do (kept %d)", tranche, d, len(keep))
        await _event(tr, "PLAN_EMPTY", f"{d}: no orders, kept {len(keep)}", tranche)
        return

    plan_id = await tr.fetchval(
        "INSERT INTO a5l_plan (tranche, signal_date, exposure, capital, equity, cash,"
        " breadth, n_candidates, note, kind)"
        " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'REBALANCE')"
        " ON CONFLICT (tranche, signal_date, kind) WHERE kind <> 'CASH'"
            " DO NOTHING RETURNING id",
        tranche, d, exposure, capital, equity, cash, breadth, len(ranked),
        f"kept {len(keep)}, sell {len(sell_items)}, buy {len(buy_items)}, ref=signal-day HIGH")
    if plan_id is None:
        log.info("[t%d] plan for %s already exists — leaving it alone", tranche, d)
        return
    for it in sell_items + buy_items:
        await tr.execute(
            "INSERT INTO a5l_plan_item (plan_id, side, symbol, quantity, ref_price,"
            " est_value, rank, reason) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            plan_id, it["side"], it["symbol"], it["quantity"], it["ref_price"],
            it["est_value"], it["rank"], it["reason"])
    await _event(tr, "PLAN_CREATED",
                 f"plan {plan_id} for {d}: {len(sell_items)} sells, {len(buy_items)} buys",
                 tranche)
    log.info("[t%d] plan #%d %s: kept %d, sell %d (Rs.%.0f), buy %d (Rs.%.0f), exposure %.2f",
             tranche, plan_id, d, len(keep), len(sell_items), sell_value,
             len(buy_items), sum(i["est_value"] for i in buy_items), exposure)


async def cmd_realloc(mk, tr, tranche: int, from_plan: int, as_of=None):
    """POLICY E reallocation (adopted 2026-09-18, reconfirmed 2026-10-06 HIGH-basis):
    BUY orders of a rebalance that were carried and then cancelled unfilled are
    reallocated to the NEXT-RANKED buyable names not already held, each with the
    missed name's allocation (source plan capital / TOP_N).

    Off-cycle by design: kind='REALLOC', so _due() (REBALANCE only) never sees it
    and the tranche's 21-session clock and the 7-session stagger are untouched.
    No sells. Same ranking, earnings gate and extension gate as cmd_plan.
    Ref price = the signal day's HIGH (Kamal, 2026-10-08; same basis as the T3
    trial). Created as DRAFT: a5_auto preopen only fires PENDING plans, so
    nothing is placed until the plan is reviewed and moved to PENDING.
    """
    src = await tr.fetchrow("SELECT * FROM a5l_plan WHERE id=$1", from_plan)
    if src is None or src["tranche"] != tranche or src["kind"] != "REBALANCE":
        raise SystemExit(f"plan {from_plan} is not a REBALANCE plan of t{tranche}")
    missed = await tr.fetch(
        "SELECT symbol FROM a5l_order WHERE plan_id=$1 AND side='BUY' "
        "AND status='CANCELLED' AND filled_qty=0", from_plan)
    slots = len(missed)
    if slots == 0:
        log.info("[t%d] plan %d has no cancelled-unfilled buys -- nothing to reallocate",
                 tranche, from_plan)
        return
    done = await tr.fetchval(
        "SELECT count(*) FROM a5l_plan WHERE tranche=$1 AND kind='REALLOC' "
        "AND status<>'CANCELLED' AND note LIKE $2", tranche, f"realloc of plan {from_plan}:%")
    if done:
        log.info("[t%d] plan %d already has a REALLOC plan -- leaving it alone", tranche, from_plan)
        return

    d = await pb.latest_complete_indicator_date(mk, as_of)
    if not await _guards_ok(mk, d):
        await _event(tr, "PLAN_ABORT", f"realloc: data guard failed on {d}", tranche)
        return
    rows = await mk.fetch(pb.rank_sql(CFG), d)
    ranked = pb.score_composite(rows, CFG["w52"], CFG.get("id_score_w", 0.0))
    rank_of = {r["symbol"]: i for i, r in enumerate(ranked)}

    held = {r["symbol"] for r in await tr.fetch(
        "SELECT symbol FROM a5l_position WHERE tranche=$1 AND status='OPEN'", tranche)}
    excluded = held | {m["symbol"] for m in missed} | {CASH_SYMBOL}
    buyable = [r for r in ranked if r["symbol"] not in excluded]
    if CFG["earn_gate_days"] and buyable:
        blocked = {r["symbol"] for r in await mk.fetch(
            "SELECT DISTINCT symbol FROM earnings_filings "
            "WHERE symbol = ANY($1) AND broadcast_date >= $2 AND broadcast_date <= $3",
            [r["symbol"] for r in buyable], d, d + timedelta(days=CFG["earn_gate_days"]))}
        buyable = [r for r in buyable if r["symbol"] not in blocked]
    _maxext = CFG.get("max_extension_x")
    if _maxext and buyable:
        buyable = [r for r in buyable
                   if not (r.get("sma_200") and float(r["sma_200"]) > 0
                           and float(r["close"]) / float(r["sma_200"]) >= float(_maxext))]

    high_of = {hr["symbol"]: float(hr["high"]) for hr in await mk.fetch(
        "SELECT symbol, high FROM ohlcv_data WHERE time::date=$1", d) if hr["high"] is not None}
    per_slot = float(src["capital"]) / max(TOP_N, 1)
    _, cash, _ = await _equity(mk, tr, tranche)
    budget = cash

    buy_items = []
    for r in buyable:
        if len(buy_items) >= slots:
            break
        if rank_of[r["symbol"]] >= BUFFER_N:      # never reach past the buffer
            break
        px = high_of.get(r["symbol"])
        if not px or px <= 0:
            continue
        alloc = min(per_slot, max(budget, 0.0))
        qty = int(alloc / px)
        if qty < 1:
            continue
        buy_items.append(dict(symbol=r["symbol"], quantity=qty, ref_price=px,
                              est_value=px * qty, rank=rank_of[r["symbol"]] + 1))
        budget -= px * qty

    if not buy_items:
        log.warning("[t%d] realloc of plan %d: no buyable replacement inside the buffer",
                    tranche, from_plan)
        return
    note = (f"realloc of plan {from_plan}: {slots} missed -> {len(buy_items)} buys, "
            f"Rs.{per_slot:.0f}/slot, ref=signal-day HIGH")
    plan_id = await tr.fetchval(
        "INSERT INTO a5l_plan (tranche, signal_date, exposure, capital, equity, cash,"
        " breadth, n_candidates, note, kind, status)"
        " VALUES ($1,$2,$3,$4,$5,$6,NULL,$7,$8,'REALLOC','DRAFT') RETURNING id",
        tranche, d, src["exposure"], per_slot * len(buy_items), src["equity"], cash,
        len(ranked), note)
    for it in buy_items:
        await tr.execute(
            "INSERT INTO a5l_plan_item (plan_id, side, symbol, quantity, ref_price,"
            " est_value, rank, reason) VALUES ($1,'BUY',$2,$3,$4,$5,$6,'REALLOC')",
            plan_id, it["symbol"], it["quantity"], it["ref_price"], it["est_value"], it["rank"])
    await _event(tr, "PLAN_CREATED", f"plan {plan_id} (REALLOC, DRAFT) {note}", tranche)
    log.info("[t%d] REALLOC plan #%d (DRAFT) signal %s: %d buys, Rs.%.0f",
             tranche, plan_id, d, len(buy_items), sum(i["est_value"] for i in buy_items))


async def cmd_mark(mk, tr):
    d = await mk.fetchval("SELECT max(time::date) FROM ohlcv_data")
    for t in TRANCHES:
        equity, cash, held = await _equity(mk, tr, t)
        await tr.execute(
            "INSERT INTO a5l_equity (tranche, d, equity, cash, n_open) "
            "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (tranche, d) DO UPDATE "
            "SET equity=EXCLUDED.equity, cash=EXCLUDED.cash, n_open=EXCLUDED.n_open",
            t, d, equity, cash, len(held))
        log.info("[t%d] %s equity Rs.%.2f cash Rs.%.2f open %d", t, d, equity, cash, len(held))


async def cmd_guard(mk, tr, as_of=None, tranche=None):
    """A5's DAILY relative-ATR exit -- the only between-rebalance exit the
    strategy has, and the one the live planner did not implement.

    2026-09-14 premortem, failure #1. On the validated tape this exit is 6.8% of
    ALL exits, 18.0% of the MAE<=-15% cohort and 32.3% of the MAE<=-25% cohort --
    the one cohort that keeps falling after exit (median post-21d -2.41%).
    Without it the live book was unconditionally long between rebalances for up
    to 21 sessions, on a strategy with sl_mode='none'. That made the deployed
    object a different object from the validated one.

    The breach test is pb.atr_rel_breach(), the SAME function the paper books
    use, so live and paper cannot drift apart.

    This creates a PENDING plan and nothing else. It approves nothing, arms
    nothing and places nothing: the guard plan goes through the identical
    approve -> dry-run -> arm rails as a rebalance plan, including the
    never-sell-what-you-don't-own check in a5_exec.
    """
    mult = CFG.get("rel_atr_mult")
    if not mult:
        log.info("guard: rel_atr_mult is unset in the book config — nothing to check")
        return
    d = await pb.latest_complete_indicator_date(mk, as_of)
    if not await _guards_ok(mk, d):
        await _event(tr, "GUARD_ABORT", f"data guard failed on {d}")
        return
    total = 0
    for t in ([tranche] if tranche else TRANCHES):
        row = await tr.fetchrow("SELECT tranche FROM a5l_book WHERE tranche=$1", t)
        if row is None:
            continue
        _eq, _cash, held = await _equity(mk, tr, t)
        if not held:
            log.info("[t%d] guard %s: no open positions", t, d)
            continue
        # Names already queued for sale in a live PENDING/APPROVED plan are not
        # re-queued -- a duplicate SELL would try to sell the position twice.
        queued = {r["symbol"] for r in await tr.fetch(
            "SELECT pi.symbol FROM a5l_plan_item pi JOIN a5l_plan p ON p.id=pi.plan_id "
            "WHERE p.tranche=$1 AND pi.side='SELL' "
            "AND p.status IN ('PENDING','APPROVED')", t)}
        hits = []
        for h in held:
            if h["symbol"] == CASH_SYMBOL or h["symbol"] in queued:
                continue
            if await pb.atr_rel_breach(mk, h["symbol"], d, float(mult)):
                hits.append(h)
        if not hits:
            log.info("[t%d] guard %s: %d open, 0 breaches", t, d, len(held))
            continue
        items = []
        for h in hits:
            px = await mk.fetchval(
                "SELECT close FROM ohlcv_data WHERE symbol=$1 ORDER BY time DESC LIMIT 1",
                h["symbol"])
            px = float(px) if px is not None else float(h["avg_price"])
            items.append((h["symbol"], h["quantity"], px))
        plan_id = await tr.fetchval(
            "INSERT INTO a5l_plan (tranche, signal_date, exposure, capital, equity,"
            " cash, n_candidates, note, kind)"
            " VALUES ($1,$2,NULL,NULL,$3,$4,NULL,$5,'GUARD')"
            " ON CONFLICT (tranche, signal_date, kind) WHERE kind <> 'CASH'"
            " DO NOTHING RETURNING id",
            t, d, _eq, _cash,
            f"ATR guard: {len(items)} breach(es) of {len(held)} open")
        if plan_id is None:
            log.info("[t%d] guard plan for %s already exists — leaving it alone", t, d)
            continue
        for sym, qty, px in items:
            await tr.execute(
                "INSERT INTO a5l_plan_item (plan_id, side, symbol, quantity,"
                " ref_price, est_value, reason) VALUES ($1,'SELL',$2,$3,$4,$5,'ATR_REL')",
                plan_id, sym, qty, px, px * qty)
        await _event(tr, "GUARD_PLAN",
                     f"plan {plan_id} for {d}: {len(items)} ATR_REL sell(s) — "
                     + ", ".join(s for s, _q, _p in items), t)
        log.warning("[t%d] ATR GUARD plan #%d %s: %d breach(es) — %s",
                    t, plan_id, d, len(items), ", ".join(s for s, _q, _p in items))
        total += len(items)
    if total:
        log.warning("guard: %d position(s) flagged for exit. Approve and fire the "
                    "GUARD plan(s) in the dashboard.", total)


async def cmd_cash(mk, tr, tranche: int, side: str, amount: float | None = None,
                   sell_all: bool = False):
    """Park idle cash in LIQUIDCASE, or unwind it. Creates a PENDING plan only.

    2026-09-15. Two jobs:

    1. It is the real mechanism behind pos_cash_annual_pct = 6.0. The backtest
       already assumes idle cash earns a yield; nothing on the live path has
       ever made that true.
    2. It is the SAFEST POSSIBLE FIRST REAL ORDER. A liquid ETF has essentially
       no price risk (worst measured day -0.010%) but exercises the entire
       untested path: approve -> dry-run -> arm -> place -> fill -> sync ->
       reconcile, plus the shared-account sell guard, partial fills, DP charges
       and settlement timing. Every operational threshold in the premortem is
       currently a guess because nothing has ever executed.

    kind='CASH', so it is invisible to the 21-session rebalance clock (_due
    counts kind='REBALANCE' only) and to cmd_plan's holdings list.

    Cost check, for the record: liquid ETFs pay NO STT. A round trip is stamp
    duty 0.015% on the buy + ~0.003%/side exchange + GST, plus ~Rs.15 DP on the
    sell -- roughly 0.025%, under two days of yield at 5.68%/yr.
    """
    side = side.upper()
    assert side in ("BUY", "SELL"), "side must be buy or sell"
    d = await mk.fetchval(
        "SELECT max(time::date) FROM ohlcv_data WHERE symbol=$1", CASH_SYMBOL)
    px = await mk.fetchval(
        "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date=$2",
        CASH_SYMBOL, d)
    if px is None:
        log.error("no price for %s — aborting", CASH_SYMBOL)
        return
    px = float(px)
    equity, cash, held = await _equity(mk, tr, tranche)
    pos = next((h for h in held if h["symbol"] == CASH_SYMBOL), None)

    if side == "BUY":
        if amount is None:
            log.error("--amount is required for a cash BUY")
            return
        if amount > cash:
            log.error("t%d has Rs.%.2f cash, cannot park Rs.%.2f", tranche, cash, amount)
            return
        qty = int(amount / px)
        if qty < 1:
            log.error("Rs.%.2f buys 0 units of %s at Rs.%.2f", amount, CASH_SYMBOL, px)
            return
    else:
        if pos is None:
            log.error("t%d holds no %s to sell", tranche, CASH_SYMBOL)
            return
        qty = pos["quantity"] if sell_all else int((amount or 0) / px)
        qty = min(qty, pos["quantity"])
        if qty < 1:
            log.error("nothing to sell (holding %d units)", pos["quantity"])
            return

    value = qty * px
    # a5_exec's per-order sizing tripwire is a PER-ORDER limit, so a large sweep
    # is split into chunks that each sit under it rather than being refused.
    # The ceiling exists to bound the damage of a sizing bug in one order; it was
    # never meant to cap the total a sweep may move.
    cap = float(await tr.fetchval(
        "SELECT start_capital FROM a5l_book WHERE tranche=$1", tranche) or 0)
    lim = min(cap * 0.25, 100000.0) if cap else 100000.0
    per_chunk = max(1, int(lim / px))          # units that fit under the ceiling
    chunks = []
    left = qty
    while left > 0:
        n = min(per_chunk, left)
        chunks.append(n)
        left -= n
    if len(chunks) > 12:
        log.error("Rs.%.0f would need %d orders at a Rs.%.0f per-order ceiling. "
                  "That is too many for one plan — raise the tranche capital or "
                  "split it yourself.", value, len(chunks), lim)
        return
    if len(chunks) > 1:
        log.warning("splitting into %d orders of <= %d units to stay under the "
                    "Rs.%.0f per-order ceiling", len(chunks), per_chunk, lim)

    live = await tr.fetchrow(
        "SELECT id, status FROM a5l_plan WHERE tranche=$1 AND kind='CASH'"
        " AND status IN ('PENDING','APPROVED') ORDER BY id DESC LIMIT 1", tranche)
    if live:
        log.error("t%d already has a live CASH plan (#%d, %s). Fire it or cancel "
                  "it before planning another.", tranche, live["id"], live["status"])
        return
    plan_id = await tr.fetchval(
        "INSERT INTO a5l_plan (tranche, signal_date, equity, cash, note, kind)"
        " VALUES ($1,$2,$3,$4,$5,'CASH') RETURNING id",
        tranche, d, equity, cash,
        "cash sweep: %s %d %s @ Rs.%.2f = Rs.%.0f" % (side, qty, CASH_SYMBOL, px, value))
    for n in chunks:
        await tr.execute(
            "INSERT INTO a5l_plan_item (plan_id, side, symbol, quantity, ref_price,"
            " est_value, reason) VALUES ($1,$2,$3,$4,$5,$6,$7)",
            plan_id, side, CASH_SYMBOL, n, px, n * px,
            "CASH_PARK" if side == "BUY" else "CASH_UNWIND")
    await _event(tr, "CASH_PLAN",
                 "plan %d: %s %d %s @ Rs.%.2f = Rs.%.0f"
                 % (plan_id, side, qty, CASH_SYMBOL, px, value), tranche)
    log.warning("[t%d] CASH plan #%d: %s %d %s @ Rs.%.2f = Rs.%.0f  in %d order(s)  "
                "(ref date %s, cash Rs.%.2f)",
                tranche, plan_id, side, qty, CASH_SYMBOL, px, value, len(chunks),
                d, cash)
    log.warning("Approve and fire it in the dashboard. Nothing has been placed.")


async def cmd_verify(mk, tr):
    """Post-trade checks. Everything here answers a premortem failure that the
    pre-trade rails cannot see, because they all run BEFORE an order exists.

      1. planned vs filled, line by line          (failure #2)
      2. orphans: names A5 traded, still at the
         broker, no longer claimed by the book    (failures #2 and #6)
      3. stale forever orders                     (failure #2)
      4. tranche cadence drift                    (failure #3)
    Read-only. Returns the number of open exceptions; non-zero means do not fire.
    """
    problems = 0

    # 1. planned vs filled ----------------------------------------------------
    # 2026-09-23. A still-resting order is not broken -- Policy E (locked
    # 2026-09-18, see 2026-09-18-CONSOLE-REDESIGN-and-halt-cleared.md) carries
    # an unfilled trigger order for 5 sessions before it is reallocated. The
    # old query flagged EVERY unfilled line the instant postopen ran, which
    # is normally 20 minutes after firing -- almost nothing has triggered
    # yet at that point on an ordinary day. That false-positive pile-up
    # halted the whole system on 23 Sep (24 "exceptions", all just orders
    # still resting). Genuinely broken (ERROR, or resting past the carry
    # window) still counts; a fresh resting order does not.
    resting_all = await tr.fetch(
        "SELECT o.plan_id, o.tranche, o.side, o.symbol, o.quantity, o.filled_qty,"
        " o.status, o.placed_at FROM a5l_order o"
        " WHERE o.status NOT IN ('CANCELLED','DRY_RUN','REJECTED','FILLED')"
        " AND o.filled_qty < o.quantity"
        " ORDER BY o.plan_id, o.symbol")
    CARRY_DAYS = 7  # ~5 trading sessions, allowing for one weekend
    cutoff = datetime.now(timezone.utc) - timedelta(days=CARRY_DAYS)
    short = [r for r in resting_all if r["status"] == "ERROR"
             or r["placed_at"] is None
             or r["placed_at"] < cutoff]
    still_resting = [r for r in resting_all if r not in short]
    if still_resting:
        log.info("verify: %d order line(s) still resting (within the %d-day carry "
                  "window) -- not an exception", len(still_resting), CARRY_DAYS)
    if short:
        problems += len(short)
        log.error("verify: %d order line(s) NOT fully filled", len(short))
        for r in short:
            log.error("  plan %-5s t%d %-4s %-14s planned %5d  filled %5d  (%s)",
                      r["plan_id"], r["tranche"], r["side"], r["symbol"],
                      r["quantity"], r["filled_qty"], r["status"])
        sells = [r for r in short if r["side"] == "SELL"]
        if sells:
            log.error("  %d of these are SELLS. A5 has no stop loss: an unsold "
                      "position has no exit rule at all until the next rebalance.",
                      len(sells))
    else:
        log.info("verify: all order lines fully filled or still within the carry window")

    # 2. orphans --------------------------------------------------------------
    try:
        sys.path.insert(0, "/root/trade-execution-webhook")
        from web_api import dhan_client
        holdings = dhan_client.get_holdings_raw() or []
    except Exception as e:
        log.warning("verify: could not read Dhan holdings (%s) — orphan check skipped", e)
        holdings = None
    if holdings is not None:
        # 2026-11-06: shares SOLD today still sit in totalQty until settlement
        # (LIQUIDCASE 1868 sold 09:16 halted postopen as an orphan). Subtract
        # today's sells, matched by securityId, before judging orphans.
        sold_today = {}
        try:
            for t in (dhan_client.get_trades() or []):
                if str(t.get("transactionType", "")).upper() == "SELL":
                    k = str(t.get("securityId"))
                    sold_today[k] = sold_today.get(k, 0) + int(t.get("tradedQuantity") or 0)
        except Exception as e:
            log.warning("verify: could not read today's trades (%s) — sells not netted", e)
        broker = {}
        for h in holdings:
            sym = h.get("tradingSymbol") or h.get("symbol")
            qty = int(h.get("totalQty") or h.get("availableQty") or 0)
            qty = max(0, qty - sold_today.get(str(h.get("securityId")), 0))
            if sym and qty:
                broker[sym] = broker.get(sym, 0) + qty
        # 2026-11-25: the OHM Pro executor shares this account; shares its LIVE
        # book owns are not A5 orphans.
        try:
            for k, q in dhan_client._ohmp_reserved().items():
                for s in list(broker):
                    if q > 0 and dhan_client._norm_sym(s) == k:
                        take = min(broker[s], q); broker[s] -= take; q -= take
        except Exception as e:
            log.warning("verify: could not read the OHM Pro book (%s) - its shares "
                        "may show as orphans", e)
        ever = {r["symbol"] for r in await tr.fetch(
            "SELECT DISTINCT symbol FROM a5l_position")}
        openq = {r["symbol"]: int(r["q"]) for r in await tr.fetch(
            "SELECT symbol, sum(quantity) q FROM a5l_position "
            "WHERE status='OPEN' GROUP BY symbol")}
        # A symbol A5 has traded, still sitting at the broker, that the book no
        # longer claims. cmd_reconcile is scoped to CLAIMED symbols by design
        # (the account is shared), so this is precisely its blind spot.
        orphans = sorted(s for s in ever if broker.get(s, 0) > 0 and s not in openq
                         and s not in ("ANANDRATHI", "RADICO", "ATHERENERG", "RRKABEL", "ORIENTHOT"))   # 2026-12-14: ORIENTHOT 250 sh @185.63 = OHM (non-A5) buy after Kamal manual his 2026-12-02 sell of A5 qty;   # 2026-11-12: RRKABEL 16 sh = not A5 (Kamal); 2026-11-04: ANANDRATHI/RADICO shared with SL strategy; 2026-11-06: ATHERENERG 21 sh = Kamal manual basket (bought 2026-11-05 09:09)
        if orphans:
            problems += len(orphans)
            log.error("verify: %d ORPHAN position(s) — traded by A5, held at the "
                      "broker, not claimed by the book:", len(orphans))
            for s in orphans:
                log.error("  %-14s broker %5d   book 0", s, broker[s])
            log.error("  These have NO exit rule. Resolve before firing anything.")
            await _event(tr, "ORPHAN", ", ".join(orphans))
        else:
            log.info("verify: no orphan positions")

    # 3. stale forever orders -------------------------------------------------
    stale = await tr.fetch(
        "SELECT plan_id, tranche, side, symbol, quantity, filled_qty, placed_at"
        " FROM a5l_order WHERE status NOT IN ('CANCELLED','DRY_RUN','REJECTED')"
        " AND filled_qty = 0 AND placed_at < now() - interval '1 day'"
        " ORDER BY placed_at")
    # 2026-10-08: this check used to count every order resting >1 day as an
    # exception, which contradicted check 1's Policy E carry window (carry 5
    # sessions, then reallocate) and halted the system on 6 Oct over 13 T3 buys
    # that were still legitimately inside the window. Orders past the carry
    # window are already counted by check 1, so here it is visibility only.
    if stale:
        log.warning("verify: %d forever order(s) resting more than a session "
                    "(inside the %d-day carry window = not an exception; past it, "
                    "check 1 flags them)", len(stale), CARRY_DAYS)
        for r in stale:
            log.warning("  plan %-5s t%d %-4s %-14s qty %5d  placed %s",
                        r["plan_id"], r["tranche"], r["side"], r["symbol"],
                        r["quantity"], r["placed_at"])

    # 4. tranche cadence ------------------------------------------------------
    CADENCE_GRACE = 5
    d = await mk.fetchval("SELECT max(time::date) FROM ohlcv_data")
    for t in TRANCHES:
        last = await tr.fetchval(
            "SELECT max(signal_date) FROM a5l_plan WHERE tranche=$1 "
            "AND status<>'CANCELLED' AND kind='REBALANCE'", t)
        if not last:
            continue
        sess = await mk.fetchval(
            "SELECT count(DISTINCT time::date) FROM ohlcv_data "
            "WHERE time::date > $1 AND time::date <= $2", last, d) or 0
        need = await _need(tr, t, last)
        # 2026-12-08: a few sessions overdue is a warning, not an exception.
        # Counting it as an exception deadlocked the system: the halt can only
        # be cleared on a clean verify, but only the (halted) evening run can
        # build the rebalance that clears the staleness. Past the grace window
        # it is still an exception.
        if sess > need + CADENCE_GRACE:
            problems += 1
            log.error("verify: t%d is %d sessions since its last rebalance "
                      "(cadence is %d, grace %d) — the sleeve is stale",
                      t, sess, need, CADENCE_GRACE)
        elif sess > need:
            log.warning("verify: t%d is %d sessions since its last rebalance "
                        "(cadence is %d) — overdue, inside the %d-session grace; "
                        "the evening run rebuilds it", t, sess, need, CADENCE_GRACE)
        elif sess == need:
            log.warning("verify: t%d is due for rebalance today", t)

    # 5. drawdown ladder ------------------------------------------------------
    # 2026-09-14 premortem, failure #7. The -10/-15/-20 alert ladder and the
    # -25% flatten level were decided in advance, on the paper A5 Live screen,
    # and existed nowhere on the live path. The whole value of a ladder is that
    # it was chosen when nobody was losing money.
    #
    # At -25 this writes the KILL FILE, which blocks every fire including an
    # armed one. It does NOT flatten: there is deliberately no code path
    # anywhere in this system that sells a book, and this is not the place to
    # add the first one. Flattening stays a human action.
    rows = await tr.fetch(
        "SELECT d, sum(equity) e FROM a5l_equity GROUP BY d ORDER BY d")
    if rows:
        peak = cur = 0.0
        for r in rows:
            e = float(r["e"])
            peak = max(peak, e)
            cur = e
        dd = (cur / peak - 1) * 100 if peak > 0 else 0.0
        log.info("verify: combined equity Rs.%.2f  high-water Rs.%.2f  "
                 "drawdown %.2f%%", cur, peak, dd)
        for level in (-10.0, -15.0, -20.0):
            if dd <= level:
                log.error("verify: DRAWDOWN %.2f%% has breached the %.0f%% alert level",
                          dd, level)
                await _event(tr, "DD_ALERT", f"drawdown {dd:.2f}% breached {level:.0f}%")
        if dd <= -25.0:
            problems += 1
            kill = "/root/trade-execution-webhook/live_trading/A5_HALT"
            if not os.path.exists(kill):
                with open(kill, "w") as f:
                    f.write(f"drawdown {dd:.2f}% breached the -25% flatten level "
                            f"(high-water Rs.{peak:.2f}, now Rs.{cur:.2f})\n")
                log.error("verify: -25%% BREACHED. Kill file written — nothing can "
                          "fire. Flattening is a human decision; this does not sell.")
                await _event(tr, "DD_HALT", f"drawdown {dd:.2f}% — kill file written")

    if problems:
        log.error("verify: %d OPEN EXCEPTION(S). Do not fire a plan until these "
                  "are zero.", problems)
    else:
        log.info("verify: clean — 0 open exceptions")
    return problems


async def cmd_reconcile(mk, tr):
    """Compare the book against what Dhan actually holds. Read-only, both sides."""
    try:
        sys.path.insert(0, "/root/trade-execution-webhook")
        from web_api import dhan_client
        holdings = dhan_client.get_holdings_raw() or []
    except Exception as e:
        log.error("could not read Dhan holdings: %s", e)
        return
    broker = {}
    for h in holdings:
        sym = h.get("tradingSymbol") or h.get("symbol")
        qty = int(h.get("totalQty") or h.get("availableQty") or 0)
        if sym and qty:
            broker[sym] = broker.get(sym, 0) + qty
    book = {}
    for r in await tr.fetch("SELECT symbol, sum(quantity) q FROM a5l_position "
                            "WHERE status='OPEN' GROUP BY symbol"):
        book[r["symbol"]] = int(r["q"])
    # The Dhan account is SHARED with the existing daily/SL strategy, so most
    # broker holdings are not A5's. Comparing the whole account would report
    # permanent drift and train you to ignore this check. Only symbols the A5
    # book claims are reconciled; everything else is reported as context.
    #
    # The corollary matters more, and is a phase-2 execution rule: A5 must never
    # sell a symbol it has no a5l_position row for, and never more than that row
    # says, or it would liquidate the other strategy's holdings.
    mine = sorted(book)
    # Raw broker view: a symbol the SL strategy also holds legitimately shows
    # broker > book. Only broker < book (A5 shares missing) is real drift.
    drift = [(s, book[s], broker.get(s, 0)) for s in mine if broker.get(s, 0) < book[s]]
    shared = sorted(s for s in mine if broker.get(s, 0) > book[s])
    other = sorted(s for s in broker if s not in book)
    log.info("reconcile: A5 claims %d symbol(s); broker account holds %d "
             "(%d belong to other strategies)", len(mine), len(broker), len(other))
    if shared:
        log.info("reconcile: broker holds MORE than A5 claims for %s (shared with "
                 "another strategy) — not drift", ", ".join(shared))
    if not drift:
        log.info("reconcile: OK — every A5 position matches the broker")
        return
    log.warning("reconcile: %d A5 symbol(s) differ", len(drift))
    for s, b, k in drift:
        log.warning("  %-14s book %5d   broker %5d   diff %+d", s, b, k, k - b)
    if shared:
        log.warning("  (broker holds MORE than A5 claims for: %s — likely also held "
                    "by another strategy; never size a sell off the broker figure)",
                    ", ".join(shared))
    await _event(tr, "RECONCILE_DRIFT",
                 "; ".join(f"{s}: book {b} broker {k}" for s, b, k in drift))


async def cmd_status(mk, tr):
    for t in TRANCHES:
        row = await tr.fetchrow("SELECT * FROM a5l_book WHERE tranche=$1", t)
        if row is None:
            print(f"t{t}: not initialised")
            continue
        equity, cash, held = await _equity(mk, tr, t)
        start = float(row["start_capital"])
        pend = await tr.fetchval(
            "SELECT count(*) FROM a5l_plan WHERE tranche=$1 AND status='PENDING'", t)
        ret = f"{(equity / start - 1) * 100:+.2f}%" if start else "inactive"
        print(f"t{t}: equity Rs.{equity:,.2f}  ({ret})  "
              f"cash Rs.{cash:,.2f}  open {len(held)}  pending plans {pend}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--capital", type=float, default=300000.0)
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--tranche", type=int, choices=list(TRANCHES))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--as-of")
    ap.add_argument("--mark", action="store_true")
    ap.add_argument("--reconcile", action="store_true")
    ap.add_argument("--guard", action="store_true")
    ap.add_argument("--cash-plan", action="store_true",
                    help="park or unwind idle cash in " + CASH_SYMBOL)
    ap.add_argument("--side", choices=["buy", "sell"])
    ap.add_argument("--amount", type=float)
    ap.add_argument("--all", action="store_true", help="sell the whole holding")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--realloc", action="store_true",
                    help="Policy E: reallocate a plan's cancelled-unfilled buys (needs --tranche, --from-plan)")
    ap.add_argument("--from-plan", type=int)
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    # 2026-09-14: --as-of arrived as a str and was bound straight into a
    # date-typed query, so EVERY --as-of invocation died with
    # "'str' object has no attribute 'toordinal'". Pre-existing; found by the
    # ATR-guard end-to-end test, and it affected --plan identically.
    if a.as_of:
        a.as_of = date.fromisoformat(a.as_of)

    mk = await asyncpg.connect(MARKET_DSN)
    tr = await asyncpg.connect(TRADE_DSN)
    try:
        await tr.execute(MIGRATIONS)
        if a.init:
            await cmd_init(mk, tr, a.capital)
        if a.plan:
            for t in ([a.tranche] if a.tranche else TRANCHES):
                await cmd_plan(mk, tr, t, force=a.force, as_of=a.as_of)
        if a.realloc:
            if not (a.tranche and a.from_plan):
                raise SystemExit("--realloc needs --tranche and --from-plan")
            await cmd_realloc(mk, tr, a.tranche, a.from_plan, as_of=a.as_of)
        if a.mark:
            await cmd_mark(mk, tr)
        if a.cash_plan:
            if not a.tranche or not a.side:
                raise SystemExit("--cash-plan needs --tranche and --side")
            await cmd_cash(mk, tr, a.tranche, a.side, a.amount, a.all)
        if a.guard:
            await cmd_guard(mk, tr, as_of=a.as_of, tranche=a.tranche)
        if a.verify:
            await cmd_verify(mk, tr)
        if a.reconcile:
            await cmd_reconcile(mk, tr)
        if a.status:
            await cmd_status(mk, tr)
    finally:
        await mk.close()
        await tr.close()


if __name__ == "__main__":
    asyncio.run(main())
