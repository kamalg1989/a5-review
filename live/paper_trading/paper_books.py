#!/usr/bin/env python3
"""Multi-book paper trading — the three validated POSITIONAL presets, forward.

BOOKS (each seeded with Rs.4L, run in parallel against the same market data):
  recommended  = preset #909   composite_rs, static ATR<=5% persist-2 full exit
  aggressive   = preset #1062  + relATR 1.5x/trim-33 exit + breadth-smile 0.5
  combo        = preset #1079  + 52wk-high factor + 14d earnings gate + 6% cash yield

WHY: survivorship-free forward evidence, per book, so the presets can be
compared on data none of them was fitted to. Mirrors the engine mechanics
(see custom-screener/backend/backtest/positional_engine.py) — any drift
between this file and the engine is a bug in this file.

USAGE
  python3 paper_books.py --init                 # create tables, seed all books
  python3 paper_books.py --rebalance [--book b] # 21-session cadence (self-gated)
  python3 paper_books.py --mark      [--book b] # daily guards + mark-to-market
  python3 paper_books.py --status               # all books side by side

SAFETY: reads market_data read-only; writes only paper2_* tables in
trading_platform. Never places an order. The original #823 paper book
(paper_positional.py, paper_* tables) is untouched and keeps running.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import statistics as st
from datetime import date, timedelta

import asyncpg

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("paper2")

MARKET_DSN = os.getenv("MARKET_DSN",
                       "postgresql://postgres:CHANGE_ME@localhost:5432/market_data")
TRADE_DSN = os.getenv("DATABASE_URL",
                      "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")

TOP_N, BUFFER_N, REBALANCE_DAYS = 30, 60, 21
MIN_CLOSE, MIN_TURNOVER_CR, MAX_ATR_PCT = 20.0, 8.0, 5.0
# MIN_TURNOVER_CR stays the basis for breadth200() so the b200 smile is measured
# on ONE consistent universe across all books; the candidate filter is per-book
# via cfg['min_turnover_cr'] (2026-08-24 improvement campaign).
START_CAPITAL = 400_000.0
COST_PCT = 0.32              # per leg, matches the backtest friction model

# ---- the three validated configs (do not drift from the preset buttons) -----
try:
    from paper_trading.vol_target import vol_exposure_mult
except ImportError:  # running as a script from inside paper_trading/
    from vol_target import vol_exposure_mult

BOOKS = {
    "recommended": dict(min_ifp=0.38, w52=0.0, earn_gate_days=0,
                        rel_atr_mult=None, trim_pct=100.0,
                        smile_cut=None, cash_yield_pct=0.0),
    "aggressive":  dict(min_ifp=0.38, w52=0.0, earn_gate_days=0,
                        rel_atr_mult=1.5, trim_pct=33.0,
                        smile_cut=0.5, cash_yield_pct=0.0),
    "combo":       dict(min_ifp=0.38, w52=1.0, earn_gate_days=14,
                        rel_atr_mult=1.5, trim_pct=33.0,
                        smile_cut=0.5, cash_yield_pct=6.0),
    # 80/20 blend: combo equity sleeve + GOLDBEES 200-DMA long/flat sleeve.
    # Validated 2026-08-23: blend Calmar beats pure combo in every window.
    "etf_blend":   dict(min_ifp=0.38, w52=1.0, earn_gate_days=14,
                        rel_atr_mult=1.5, trim_pct=33.0,
                        smile_cut=0.5, cash_yield_pct=6.0,
                        etf=dict(symbol="GOLDBEES", pct=20.0, ma=200)),
    # 2026-08-24 improvement campaign (173 runs). Combo + two changes:
    #   min_turnover_cr 8 -> 6   and   id_score_w 0 -> 0.5 (frog-in-the-pan).
    # Backtest #30420 vs #2889 at Rs20L/15.6y: 25.19/22.90/Calmar 1.100 vs
    # 23.11/24.51/0.943; worst 12m -14.52% vs -17.58%; 493 vs 752 days underwater.
    # This book exists to FORWARD-test that, because the turnover half selects
    # less liquid names -- exactly where the 269 missing delisted stocks lived --
    # so part of the backtested gain may be survivorship bias. Live data has no
    # survivorship bias, which is the whole point of running it forward.
    "combo_v2":    dict(min_ifp=0.38, w52=1.0, earn_gate_days=14,
                        rel_atr_mult=1.5, trim_pct=33.0,
                        smile_cut=0.5, cash_yield_pct=6.0,
                        min_turnover_cr=6.0, id_score_w=0.5),
    # ---- A5, the frozen strategy of record (backtest run #31117) ----------
    # 2026-08-27 pre-live gate. Identical to combo_v2 except the four A5
    # parameters: full ATR exit, a 0.40 mid-band cut, and a 45-70 band measured
    # on the SAME Rs.6cr universe the validated run uses. Research expectation
    # 22.8% CAGR / 17.8% MaxDD / 1.27 Calmar (21-phase median).
    "a5":          dict(min_ifp=0.38, w52=1.0, earn_gate_days=14,
                        rel_atr_mult=1.5, trim_pct=100.0,
                        smile_cut=0.40, cash_yield_pct=6.0,
                        min_turnover_cr=6.0, id_score_w=0.5,
                        band_lo=45.0, band_hi=70.0,
                        breadth_turnover_cr=6.0,
                        start_capital=2_000_000.0,
                        # RED #6 fix (2026-08-28): route the daily_guard ATR-exit
                        # fill through fill_open() -- the last available bar per
                        # symbol -- instead of ohlcv_data WHERE time::date=today,
                        # which is always the partial NIFTY-500-only session and
                        # left ~21/30 A5 holdings permanently unfillable. Detection
                        # (prev/prev2, both complete sessions) is unchanged. Same
                        # mechanism already proven live on fwd_a5/fwd_a5e1/fwd_a5e1_a38.
                        fwd_fill=True),
    # ================= FORWARD PAPER TEST (2026-08-27) =====================
    # Three books, Rs.20L each, run side by side against the same market data so
    # the research conclusions can be settled on data none of them was fitted to.
    # Research expectation (21-phase mean, gate 0, 2011-2026):
    #     fwd_a5        23.15 CAGR / 20.75 MaxDD / 1.128 Calmar
    #     fwd_a5e1      22.09 / 18.22 / 1.217      (A5+E1, YELLOW)
    #     fwd_a5e1_a38  22.59 / 18.15 / 1.254      (A5+E1+A3.8, YELLOW)
    #
    # NOTE ON THE EARNINGS GATE: these books run earn_gate_days=0, NOT the 14 the
    # older `a5` book uses. The 14-day historical gate was found look-ahead
    # contaminated (claude/2026-08-27 forensics) and every research number above
    # is gate 0 = live reality. The forward books must match the research
    # definition to be comparable. The `a5` book keeps its own setting untouched.
    #
    # fwd_rec_span  = E1, the exposure recovery ramp: after the breadth band
    #                 releases, exposure ramps cut -> 1.0 over N sessions.
    # fwd_gap_pct   = A3.8, gap-down exit: leave a position when its open is
    #                 <= (1 - pct/100) x the prior close.
    # fwd_fill      = use the corrected next-open fill path (see fill_open).
    "fwd_a5":       dict(min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=2_000_000.0, fwd_fill=True),
    "fwd_a5e1":     dict(min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=2_000_000.0, fwd_fill=True,
                         fwd_rec_span=21),
    "fwd_a5e1_a38": dict(min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=2_000_000.0, fwd_fill=True,
                         fwd_rec_span=21, fwd_gap_pct=8.0),
    # ---- 2026-09-05 TRANCHE FORWARD TEST -----------------------------------
    # Three sub-books, byte-identical to fwd_a5 in every strategy parameter.
    # Only difference: capital and the first-rebalance offset.
    #   Rs.10,00,000 each = Rs.30L total. Chosen 2026-09-06 after measuring all
    #   three levels on the production engine at gate 0:
    #     3T @ Rs20L (Rs6.67L/book, #31609) 23.30/20.15/1.156  4.18% of positions <Rs10k
    #     3T @ Rs30L (Rs10L/book,  #31618) 23.37/20.17/1.159  0.47% <Rs10k  <-- chosen
    #     3T @ Rs45L (Rs15L/book,  #31616) 23.43/19.67/1.191  0.00% <Rs10k
    #   Rs30L keeps the entire worst-12m benefit (-10.59 vs -12.89 for a single
    #   book at the same capital) and costs only 0.032 Calmar vs Rs45L, while
    #   removing the sub-scale order problem that Rs6.67L/book creates.
    # fwd_start_after staggers only the FIRST rebalance; after that the existing
    # per-book 21-session gate in cmd_rebalance keeps them 7 sessions apart
    # permanently. Backtest reference: #31609 (3 tranches, gate 0, Rs.20L)
    # 23.30 / 20.15 / Calmar 1.156, worst-12m -10.51 vs single-book -12.91.
    "fwd_a5_t1":    dict(max_extension_x=2.5, min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=1_000_000.0, fwd_fill=True,
                         fwd_start_after=0),
    "fwd_a5_t2":    dict(max_extension_x=2.5, min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=1_000_000.0, fwd_fill=True,
                         fwd_start_after=7),
    "fwd_a5_t3":    dict(max_extension_x=2.5, min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=1_000_000.0, fwd_fill=True,
                         fwd_start_after=14),
    # ---- DD-20 volatility-target forward test (2026-09-07) ----------------
    # fwd_a5 + ex-ante portfolio volatility targeting at 20% annualised.
    # Evidence: DD-20 is the only mechanism to reduce A5 drawdown across 21
    # rebalance phases, BOTH walk-forward holdouts and the production engine,
    # while beating a matched-exposure cash ladder. Production #31658 vs the
    # #31656 control: MaxDD 21.57 -> 18.16, CAGR 22.76 -> 21.28, Calmar
    # 1.055 -> 1.172. Everything else about this book is fwd_a5, so the pair
    # isolates the one change.
    # NOTE the estimator differs from the backtest (ex-ante portfolio vol, not
    # the book's own realised return vol) — see paper_trading/vol_target.py.
    "fwd_a5_v20":   dict(min_ifp=0.38, w52=1.0, earn_gate_days=0,
                         rel_atr_mult=1.5, trim_pct=100.0,
                         smile_cut=0.40, cash_yield_pct=6.0,
                         min_turnover_cr=6.0, id_score_w=0.5,
                         band_lo=45.0, band_hi=70.0,
                         breadth_turnover_cr=6.0,
                         start_capital=2_000_000.0, fwd_fill=True,
                         vol_target_pct=20.0, vol_lb_days=126, vol_max_lev=1.0),
}

FWD_BOOKS = ("fwd_a5", "fwd_a5e1", "fwd_a5e1_a38", "fwd_a5_v20")
TRANCHE_BOOKS = ("fwd_a5_t1", "fwd_a5_t2", "fwd_a5_t3")
SMILE_LO, SMILE_HI = 45.0, 60.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper2_books (
    book          text PRIMARY KEY,
    start_capital numeric(16,2) NOT NULL,
    cash_credit   numeric(16,2) NOT NULL DEFAULT 0,
    created_at    timestamptz DEFAULT now()
);
CREATE TABLE IF NOT EXISTS paper2_rebalance (
    book          text NOT NULL,
    rebalance_date date NOT NULL,
    n_candidates  integer, n_held integer, n_bought integer, n_sold integer,
    exposure      numeric(6,3),
    capital       numeric(16,2),
    created_at    timestamptz DEFAULT now(),
    PRIMARY KEY (book, rebalance_date)
);
CREATE TABLE IF NOT EXISTS paper2_positions (
    id            serial PRIMARY KEY,
    book          text NOT NULL,
    symbol        text NOT NULL,
    signal_date   date,
    entry_date    date NOT NULL,
    entry_price   numeric(12,2) NOT NULL,
    quantity      integer NOT NULL,
    entry_rank    integer,
    entry_score   numeric(10,4),
    atr_pct_entry numeric(8,3),
    signal_price  numeric(12,2),
    fill_price_raw numeric(12,2),
    slippage_bps  numeric(10,2),
    exit_date     date,
    exit_price    numeric(12,2),
    exit_reason   text,
    realized_pnl  numeric(16,2),
    status        text NOT NULL DEFAULT 'OPEN'
);
CREATE INDEX IF NOT EXISTS idx_paper2_pos_bs ON paper2_positions(book, status);
CREATE TABLE IF NOT EXISTS paper2_equity (
    book          text NOT NULL,
    d             date NOT NULL,
    cash          numeric(16,2) NOT NULL,
    positions_mtm numeric(16,2) NOT NULL,
    equity        numeric(16,2) NOT NULL,
    n_open        integer,
    peak_equity   numeric(16,2),
    drawdown_pct  numeric(8,3),
    created_at    timestamptz DEFAULT now(),
    PRIMARY KEY (book, d)
);
"""


def rank_sql(cfg) -> str:
    turn = cfg.get("min_turnover_cr", MIN_TURNOVER_CR)
    id_w = cfg.get("id_score_w", 0.0)
    # LEFT JOIN so a missing ID can never drop a candidate; missing values are
    # neutralised at the cross-sectional mean in score_composite (mirrors
    # positional_engine.py).
    id_sel = ", d.id_126 AS id_val" if id_w else ""
    id_join = ("LEFT JOIN stock_information_discreteness d "
               "  ON d.symbol = s.symbol AND d.indicator_date = s.indicator_date"
               if id_w else "")
    # 2026-09-23. LEFT JOIN symbols_meta so a candidate is never dropped by a
    # missing meta row (NULL flags = clear, same convention sector_of uses).
    # Excludes: SME/lot-restricted board (is_sme -- the AIMTRON lot-size
    # rejection today, qty sized as if lot=1 on a 200-share SME lot),
    # and NSE's own GSM/Long-ASM/Short-ASM/ESM surveillance flags (the
    # STLNETWORK "illiquidity or GSM" RMS rejection today). Surveillance
    # flags come from market_data_setup/scripts/update_surveillance.py,
    # NSE's own daily Surveillance Indicator file -- not a self-built proxy.
    # Kamal, 2026-09-23: "can't we figure out illiquid/thin/volatile
    # ourselves instead of relying on Dhan?" This is that fix.
    # 2026-10-19, Kamal: live A5 ignores NSE ASM (long/short) surveillance in the
    # ranking. Opt-in via cfg['allow_asm'] so paper books keep the filter. GSM, ESM
    # and SME exclusions are unchanged.
    asm_clause = ('' if cfg.get('allow_asm') else
                  'AND NOT COALESCE(m.is_asm_long, false) AND NOT COALESCE(m.is_asm_short, false)')
    return f"""
        SELECT s.symbol, s.close, s.sma_200, s.atr_pct, s.base_range_20d_pct,
               s.dist_52w_high_pct,
               s.pct_chg_1m, s.pct_chg_3m, s.pct_chg_6m, s.pct_chg_1y{id_sel}
        FROM stock_indicators s
        {id_join}
        LEFT JOIN symbols_meta m ON m.symbol = s.symbol
        WHERE s.indicator_date = $1
          AND s.turnover_1m_avg_cr >= {turn}
          AND s.close > s.sma_200
          AND s.pct_chg_1y IS NOT NULL AND s.pct_chg_6m IS NOT NULL
          AND s.pct_chg_3m IS NOT NULL
          AND s.atr_pct IS NOT NULL AND s.atr_pct > 0 AND s.atr_pct <= {MAX_ATR_PCT}
          AND s.ifp_score >= {cfg['min_ifp']}
          AND s.close >= {MIN_CLOSE}
          AND NOT COALESCE(m.is_sme, false)
          AND NOT COALESCE(m.is_gsm, false)
          {asm_clause}
          AND NOT COALESCE(m.is_esm, false)
    """


def score_composite(rows: list, w52: float, id_w: float = 0.0) -> list:
    """Mirror of positional_engine._score_composite: z(12-1)+z(6m)+z(3m)+
    z(6m/atr) [+ w52*z(dist_52w_high)]. Cross-sectional within this day only;
    clipped +/-3; missing optional values neutralised at mean.

    2026-09-22: base_range factor DROPPED (production-sweep-110 confirmed
    removing it improves CAGR, MaxDD and Calmar simultaneously; reconfirmed
    2026-09-22 via paired 1T/3T backtests: run #32162 vs #32161 Calmar
    1.170 vs 1.096, #32165 vs #32157 Calmar 1.150 vs 1.052). Deployed to
    live/paper 2026-09-22 with Kamal's explicit approval after all four
    tests confirmed. Backtest side needs no change since
    pos_base_range_score_w already defaults to 0.0/inert per-run; this is
    the live/paper mirror, which had it hardcoded on, so it needed an
    explicit edit to match.
    """
    recs = []
    for r in rows:
        try:
            m1 = float(r["pct_chg_1m"] or 0) / 100
            m12 = (1 + float(r["pct_chg_1y"]) / 100) / (1 + m1) - 1
            m6 = float(r["pct_chg_6m"]) / 100
            m3 = float(r["pct_chg_3m"]) / 100
            atr = float(r["atr_pct"])
            f = [m12, m6, m3, m6 / atr]
            if w52:
                dh = r["dist_52w_high_pct"]
                f.append(float(dh) if dh is not None else None)
            if id_w:
                # NEGATED: a CONTINUOUS-information name (low/negative ID) must
                # score positively. Same convention as positional_engine.py.
                idv = r["id_val"]
                f.append(-float(idv) if idv is not None else None)
            recs.append({"symbol": r["symbol"], "close": float(r["close"]),
                         "sma_200": float(r["sma_200"]) if r["sma_200"] else None,
                         "atr": atr, "f": f})
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    if len(recs) < 5:
        return []
    nf = 4 + (1 if w52 else 0) + (1 if id_w else 0)
    weights = ([1.0, 1.0, 1.0, 1.0]
               + ([w52] if w52 else [])
               + ([id_w] if id_w else []))
    for i in range(4, nf):                     # neutralise optional factors
        vals = [x["f"][i] for x in recs if x["f"][i] is not None]
        mu_i = st.fmean(vals) if vals else 0.0
        for x in recs:
            if x["f"][i] is None:
                x["f"][i] = mu_i
    stats = []
    for i in range(nf):
        col = [x["f"][i] for x in recs]
        stats.append((st.fmean(col), st.pstdev(col) or 1.0))
    for x in recs:
        s = 0.0
        for i, (mu, sd) in enumerate(stats):
            z = max(-3.0, min(3.0, (x["f"][i] - mu) / sd))
            s += weights[i] * z
        x["score"] = s
    recs.sort(key=lambda z: -z["score"])
    return recs


async def latest_indicator_date(mk, on_or_before=None):
    if on_or_before:
        return await mk.fetchval(
            "SELECT max(indicator_date) FROM stock_indicators WHERE indicator_date <= $1",
            on_or_before)
    return await mk.fetchval("SELECT max(indicator_date) FROM stock_indicators")


async def latest_complete_indicator_date(mk, on_or_before=None, frac: float = 0.5):
    """The most recent session whose stock_indicators coverage is at least
    `frac` of its own trailing-20-session mean.

    2026-08-27 pre-live gate, RED #2. The nightly pipeline's same-day step
    (update_today.py) loads only the NIFTY-500, so max(indicator_date) is always
    a ~499-row session against a ~2,900 mean until the next morning's gap-fill.
    cmd_rebalance therefore hit the partial-compute guard EVERY evening and
    carried the book unchanged for ever. Stepping back one session is the fix;
    the guard below stays in place as a second line of defence.
    """
    rows = await mk.fetch(
        "SELECT indicator_date d, count(*) n FROM stock_indicators "
        "WHERE ($1::date IS NULL OR indicator_date <= $1) "
        "GROUP BY 1 ORDER BY 1 DESC LIMIT 40", on_or_before)
    rows = list(reversed([(r["d"], int(r["n"])) for r in rows]))
    for i in range(len(rows) - 1, -1, -1):
        hist = [n for _, n in rows[max(i - 20, 0):i]]
        if not hist or rows[i][1] >= frac * (sum(hist) / len(hist)):
            return rows[i][0]
    return rows[-1][0] if rows else None


async def breadth200(mk, d, turnover_cr: float | None = None) -> float | None:
    """% of the eligible universe above its 200DMA.

    2026-08-27 pre-live gate, RED #3. The threshold is now a parameter. It still
    DEFAULTS to the module constant, so every pre-existing book keeps the single
    shared Rs.8cr universe it was validated on; the A5 book passes its own
    Rs.6cr value so live breadth matches backtest run #31117 exactly.
    """
    turn = MIN_TURNOVER_CR if turnover_cr is None else turnover_cr
    v = await mk.fetchval(
        "SELECT AVG(CASE WHEN close > sma_200 THEN 100.0 ELSE 0 END) "
        "FROM stock_indicators WHERE indicator_date=$1 "
        "AND turnover_1m_avg_cr >= $2 AND sma_200 IS NOT NULL", d, turn)
    return float(v) if v is not None else None


async def fill_open(mk, sym: str, on_d):
    """Next-open fill price, resolved to the last session that actually has a bar.

    YELLOW #6. The original guard fill was
        SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2
    with `if op is None: continue`. `today` is always the partial NIFTY-500
    session, so roughly 21 of 30 holdings had no row and their exits were
    silently skipped for ever. This resolves the most recent available open at
    or before the date instead, and reports the date it actually filled on.

    Used ONLY by books carrying cfg['fwd_fill']; the six pre-existing books keep
    the original query so their live forward records stay continuous.
    """
    r = await mk.fetchrow(
        "SELECT open, time::date AS d FROM ohlcv_data WHERE symbol=$1 "
        "AND time::date <= $2 AND open IS NOT NULL ORDER BY time DESC LIMIT 1",
        sym, on_d)
    return (float(r["open"]), r["d"]) if r and r["open"] is not None else (None, None)


async def breadth_series(mk, upto, turnover_cr: float, n: int = 63):
    """[(date, b200)] for the n sessions ending at `upto`, oldest first."""
    rows = await mk.fetch(
        "SELECT indicator_date d, AVG(CASE WHEN close > sma_200 THEN 100.0 ELSE 0 END) b "
        "FROM stock_indicators WHERE indicator_date <= $1 "
        "AND turnover_1m_avg_cr >= $2 AND sma_200 IS NOT NULL "
        "GROUP BY 1 ORDER BY 1 DESC LIMIT $3", upto, turnover_cr, n)
    return list(reversed([(r["d"], float(r["b"])) for r in rows]))


async def e1_exposure(mk, cfg, d, book: str) -> float:
    """E1 exposure multiplier: the 45-70 band cut, plus a linear recovery ramp
    back to 1.0 over fwd_rec_span sessions after the band releases.

    Mirrors vsim.py's rec_span overlay exactly: while breadth is inside the band
    the multiplier is smile_cut; on the k-th session after release (k from 0) it
    is cut + (1-cut) * (k+1)/span, reaching 1.0 at k = span-1. Recomputed from
    breadth history every rebalance, so it holds no state and reads no future bar.
    """
    lo = cfg.get("band_lo", SMILE_LO)
    hi = cfg.get("band_hi", SMILE_HI)
    cut = cfg["smile_cut"]
    span = int(cfg["fwd_rec_span"])
    turn = cfg.get("breadth_turnover_cr") or MIN_TURNOVER_CR
    ser = await breadth_series(mk, d, turn, n=max(63, span * 3))
    if not ser:
        return 1.0
    cur, since = 1.0, None
    for _, b in ser:
        if lo <= b < hi:
            cur, since = cut, None
            continue
        if cur < 1.0:
            since = 0 if since is None else since + 1
            frac = (since + 1) / float(span)
            cur = 1.0 if frac >= 1.0 else cut + (1.0 - cut) * frac
            if cur >= 1.0:
                cur, since = 1.0, None
    log.info("[%s] E1 exposure %.3f (breadth %.2f%%, band %.0f-%.0f, span %d)",
             book, cur, ser[-1][1], lo, hi, span)
    return cur


async def fwd_gap_guard(mk, tr, book: str) -> int:
    """A3.8 - gap-down exit. Leave the whole position when its open on the last
    COMPLETED session is <= (1 - pct/100) x the close before it. Detection uses
    only completed sessions; the fill is the next available open, matching the
    research convention (detect on bar k, fill at k+1 open).
    """
    cfg = BOOKS[book]
    pct = cfg.get("fwd_gap_pct")
    if not pct:
        return 0
    dates = [r["d"] for r in await mk.fetch(
        "SELECT DISTINCT indicator_date AS d FROM stock_indicators "
        "ORDER BY indicator_date DESC LIMIT 3")]
    if len(dates) < 3:
        return 0
    today, prev, prev2 = dates[0], dates[1], dates[2]
    held = await tr.fetch(
        "SELECT * FROM paper2_positions WHERE book=$1 AND status='OPEN'", book)
    n = 0
    for h in held:
        sym = h["symbol"]
        o = await mk.fetchval(
            "SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2", sym, prev)
        c = await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date=$2", sym, prev2)
        if o is None or c is None or float(c) <= 0:
            continue
        if float(o) > float(c) * (1 - pct / 100.0):
            continue
        raw, fill_d = await fill_open(mk, sym, today)
        if raw is None:
            log.warning("[%s] A3.8 fired on %s but no open available - not filled", book, sym)
            continue
        px = raw * (1 - COST_PCT / 100)
        pnl = (px - float(h["entry_price"])) * h["quantity"]
        await tr.execute(
            "UPDATE paper2_positions SET status='CLOSED', exit_date=$2, exit_price=$3,"
            " exit_reason='A3.8_GAP', realized_pnl=$4 WHERE id=$1",
            h["id"], fill_d, px, pnl)
        n += 1
        log.info("[%s] A3.8 gap exit %s: open %.2f vs prior close %.2f (%.1f%%) "
                 "-> filled %.2f on %s, pnl Rs.%.0f",
                 book, sym, float(o), float(c), (float(o) / float(c) - 1) * 100, px, fill_d, pnl)
    return n


async def etf_state(mk, sym: str, on_d, ma: int = 200):
    """Close vs its own N-day SMA on the given session. None if too little data."""
    rows = await mk.fetch(
        "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date <= $2 "
        "ORDER BY time DESC LIMIT $3", sym, on_d, ma + 1)
    if len(rows) < ma:
        return None
    closes = [float(r["close"]) for r in rows]
    dma = st.fmean(closes[:ma])
    return {"close": closes[0], "dma": dma, "on": closes[0] > dma}


async def adjust_etf_sleeve(mk, tr, book: str, cfg, d, nxt, total_equity: float) -> None:
    """Set the ETF sleeve to target (pct of total equity if regime-on, else 0)
    by closing and reopening the position at the next session's open. Runs at
    each 21-session rebalance; daily regime flips are handled in daily_guard."""
    etf = cfg["etf"]
    sym = etf["symbol"]
    state = await etf_state(mk, sym, d, etf["ma"])
    target_val = total_equity * etf["pct"] / 100.0 if (state and state["on"]) else 0.0
    op = await mk.fetchval(
        "SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2", sym, nxt)
    if op is None:
        return
    cur = await tr.fetchrow(
        "SELECT * FROM paper2_positions WHERE book=$1 AND symbol=$2 AND status='OPEN'",
        book, sym)
    buy_px = float(op) * (1 + COST_PCT / 100)
    sell_px = float(op) * (1 - COST_PCT / 100)
    target_qty = int(target_val / buy_px) if target_val > 0 else 0
    cur_qty = cur["quantity"] if cur else 0
    if cur_qty and (target_qty == 0 or abs(target_qty - cur_qty) / cur_qty > 0.05):
        pnl = (sell_px - float(cur["entry_price"])) * cur_qty
        await tr.execute(
            "UPDATE paper2_positions SET status='CLOSED', exit_date=$1, exit_price=$2,"
            " exit_reason='ETF_REBALANCE', realized_pnl=$3 WHERE id=$4",
            nxt, sell_px, pnl, cur["id"])
        cur_qty = 0
        log.info("[%s] ETF sleeve closed %s (pnl %.0f)", book, sym, pnl)
    if target_qty > 0 and cur_qty == 0:
        await tr.execute(
            "INSERT INTO paper2_positions (book, symbol, signal_date, entry_date,"
            " entry_price, quantity, signal_price, fill_price_raw)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            book, sym, d, nxt, buy_px, target_qty,
            state["close"] if state else None, float(op))
        log.info("[%s] ETF sleeve: bought %d %s at %.2f (regime ON, dma %.1f)",
                 book, target_qty, sym, buy_px, state["dma"] if state else 0)


async def cmd_init(mk, tr) -> None:
    await tr.execute(SCHEMA)
    d = await latest_indicator_date(mk)
    for book in BOOKS:
        cap0 = BOOKS[book].get("start_capital", START_CAPITAL)
        await tr.execute(
            "INSERT INTO paper2_books (book, start_capital) VALUES ($1,$2) "
            "ON CONFLICT (book) DO NOTHING", book, cap0)
        await tr.execute(
            "INSERT INTO paper2_equity (book, d, cash, positions_mtm, equity, "
            "n_open, peak_equity, drawdown_pct) VALUES ($1,$2,$3,0,$3,0,$3,0) "
            "ON CONFLICT (book, d) DO NOTHING", book, d, cap0)
    log.info("paper2 tables ready; %d books seeded at Rs.%.0f", len(BOOKS), START_CAPITAL)


def book_start_capital(book: str) -> float:
    """Configured seed capital for a named book.

    2026-08-27 gate, RED #5. Every call site used to fall back to the module
    constant START_CAPITAL (Rs.4,00,000) when a row was missing. On the Rs.20L
    A5 book that silently sized the whole rebalance at Rs.4L - 28 positions and
    Rs.1,25,532 deployed instead of Rs.7.7L, with no error raised. Capital is
    now resolved from the book's own config and an unknown book is a hard
    failure, never a quiet 5x under-deployment.
    """
    cfg = BOOKS.get(book)
    if cfg is None:
        raise KeyError(
            f"cannot resolve start capital: {book!r} is not in BOOKS. "
            "Refusing to size a rebalance from the module default.")
    return float(cfg.get("start_capital", START_CAPITAL))


def assert_capital_consistent(book: str, stored: float | None) -> None:
    """Stored seed capital must agree with the config, or we stop.

    A book row seeded before its config gained `start_capital` would otherwise
    keep trading at the old size for ever while the config says otherwise.
    """
    want = book_start_capital(book)
    if stored is not None and abs(float(stored) - want) > 0.5:
        raise ValueError(
            f"[{book}] capital mismatch: paper2_books.start_capital="
            f"{float(stored):,.0f} but BOOKS[{book!r}]['start_capital']="
            f"{want:,.0f}. Refusing to trade on an ambiguous capital base; "
            "reconcile the book row or the config before rebalancing.")


async def book_cash(tr, book) -> tuple[float, float, float]:
    """(cash, realized, cash_credit) for a book."""
    row = await tr.fetchrow("SELECT * FROM paper2_books WHERE book=$1", book)
    credit = float(row["cash_credit"]) if row else 0.0
    start = float(row["start_capital"]) if row else book_start_capital(book)
    realized = float(await tr.fetchval(
        "SELECT COALESCE(sum(realized_pnl),0) FROM paper2_positions "
        "WHERE book=$1 AND status='CLOSED'", book))
    cost_basis = float(await tr.fetchval(
        "SELECT COALESCE(sum(entry_price*quantity),0) FROM paper2_positions "
        "WHERE book=$1 AND status='OPEN'", book))
    return start + realized + credit - cost_basis, realized, credit


async def cmd_rebalance(mk, tr, book: str, force=False, as_of=None) -> None:
    cfg = BOOKS[book]
    # RED #5 guard: refuse to trade if the stored and configured capital disagree
    assert_capital_consistent(book, await tr.fetchval(
        "SELECT start_capital FROM paper2_books WHERE book=$1", book))
    d = await latest_complete_indicator_date(mk, as_of)
    last = await tr.fetchval(
        "SELECT max(rebalance_date) FROM paper2_rebalance WHERE book=$1", book)
    if last and not force:
        sess = await mk.fetchval(
            "SELECT count(DISTINCT time::date) FROM ohlcv_data "
            "WHERE time::date > $1 AND time::date <= $2", last, d)
        if (sess or 0) < REBALANCE_DAYS:
            log.info("[%s] only %s sessions since %s (need %s) — skipping",
                     book, sess, last, REBALANCE_DAYS)
            return

    # 2026-09-05 TRANCHES: delay only the FIRST rebalance, so N sub-books land on
    # offset 21-session calendars. Once a book has rebalanced once, `last` is set
    # and the gate above owns the cadence, so this block can never fire again.
    # Key absent = 0 = inert: every pre-existing book is unaffected.
    _after = int(cfg.get("fwd_start_after") or 0)
    if last is None and _after > 0 and not force:
        seed = await tr.fetchval(
            "SELECT min(d) FROM paper2_equity WHERE book=$1", book)
        if seed is not None:
            sess0 = await mk.fetchval(
                "SELECT count(DISTINCT time::date) FROM ohlcv_data "
                "WHERE time::date > $1 AND time::date <= $2", seed, d)
            if (sess0 or 0) < _after:
                log.info("[%s] tranche start offset: %s of %s sessions since "
                         "seed %s — skipping", book, sess0, _after, seed)
                return

    if cfg.get("id_score_w"):
        id_max = await mk.fetchval(
            "SELECT max(indicator_date) FROM stock_information_discreteness")
        if id_max is None or id_max < d:
            log.error("[%s] ABORT: information-discreteness table is stale "
                      "(current through %s, need %s). Run "
                      "market_data_setup/scripts/compute_information_discreteness.py. "
                      "Proceeding would silently neutralise the frog-in-the-pan "
                      "factor and make this book identical to combo.", book, id_max, d)
            return

    # ---- PARTIAL-COMPUTE-DAY GUARD (2026-08-26). stock_indicators occasionally
    # holds a near-empty day: every 31-Dec in the historical sample carries 17-141
    # rows against a 1,100-2,500 trailing mean, plus 2025-07-16. On such a day the
    # funnel returns a handful of names, every holding outside that handful scores
    # rank >= BUFFER_N, and the WHOLE BOOK is sold as RANK_DROP. Run #31077 did
    # exactly that on 2016-01-01 (30 positions, 32 days in cash) and 2026-01-01
    # (29 positions). The `if not ranked` test below only catches the zero case;
    # 1-59 candidates is the dangerous one because it looks like a valid ranking.
    # A data-coverage hole must never be read as "sell everything".
    n_today = await mk.fetchval(
        "SELECT count(*) FROM stock_indicators WHERE indicator_date=$1", d)
    n_hist = await mk.fetchval(
        "SELECT avg(c) FROM (SELECT count(*) c FROM stock_indicators "
        "WHERE indicator_date < $1 GROUP BY indicator_date "
        "ORDER BY indicator_date DESC LIMIT 20) t", d)
    if n_hist and n_today is not None and n_today < 0.5 * float(n_hist):
        log.error("[%s] ABORT: %s has %d stock_indicators rows against a %.0f "
                  "20-session mean. The nightly compute is short or still running. "
                  "Rebalancing on this would sell the entire book as RANK_DROP. "
                  "Book carried unchanged; re-run after the compute completes.",
                  book, d, n_today, float(n_hist))
        return

    rows = await mk.fetch(rank_sql(cfg), d)
    ranked = score_composite(rows, cfg["w52"], cfg.get("id_score_w", 0.0))
    if not ranked:
        log.warning("[%s] no candidates on %s — aborting", book, d)
        return
    if len(ranked) < BUFFER_N:
        # second line of defence: even with healthy row counts, a genuine
        # market-wide washout can leave fewer names than the buffer. That is a
        # real signal, not a data fault, so we do NOT abort -- but it means the
        # rank>=BUFFER_N exit is being evaluated against an incomplete ladder, so
        # it is recorded rather than passing silently.
        log.warning("[%s] %s: only %d candidates for a %d-deep buffer — rank-drop "
                    "exits are evaluated against a short ladder", book, d, len(ranked), BUFFER_N)
    rank_of = {r["symbol"]: i for i, r in enumerate(ranked)}

    held = await tr.fetch(
        "SELECT * FROM paper2_positions WHERE book=$1 AND status='OPEN'", book)
    etf_sym = cfg.get("etf", {}).get("symbol") if cfg.get("etf") else None
    held = [h for h in held if h["symbol"] != etf_sym]
    sells = [h for h in held if rank_of.get(h["symbol"], 10**9) >= BUFFER_N]
    n_sold = 0
    for h in sells:
        px = await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date<=$2 "
            "ORDER BY time DESC LIMIT 1", h["symbol"], d)
        if px is None:
            continue
        px = float(px) * (1 - COST_PCT / 100)
        pnl = (px - float(h["entry_price"])) * h["quantity"]
        await tr.execute(
            "UPDATE paper2_positions SET status='CLOSED', exit_date=$1, exit_price=$2,"
            " exit_reason='RANK_DROP', realized_pnl=$3 WHERE id=$4",
            d, px, pnl, h["id"])
        n_sold += 1
    keep = [h["symbol"] for h in held if h["symbol"] not in {x["symbol"] for x in sells}]

    slots = TOP_N - len(keep)
    buyable = [r for r in ranked if r["symbol"] not in keep]

    # ---- EXTENSION GATE (adopted 2026-09-11). Block a NEW entry whose
    # close/SMA200 is at or above cfg["max_extension_x"]. Inert when unset.
    #
    # Placement matters and is not arbitrary: this filters `buyable` AFTER
    # ranking. Two alternatives were measured over 21 rebalance phases and both
    # lost -- filtering the candidate pool BEFORE ranking re-scores every other
    # name (score_composite z-scores cross-sectionally), and the strict variant
    # additionally force-sells an extended HOLDING via the rank>=BUFFER_N test.
    #   buy  20/21 phases, median Calmar +0.0245, CAGR +0.370pp   <-- this one
    #   pool 19/21, +0.0180, +0.270pp
    #   strict 17/21, +0.0196, +0.249pp
    # Rationale: ATR% is a smoothed ABSOLUTE range over a compounding price, so
    # a parabolic name prints a FALLING atr_pct and slips under the <=5% ceiling
    # (GREENPOWER 4.23% -> 3.38% while rising 4.4x, bought at 5.31x SMA200,
    # exited -55%). The edge INVERTS above 2.5x; below it more extension is
    # better, and 2.0-2.5x is A5's single best bucket, so do not cut earlier.
    _maxext = cfg.get("max_extension_x")
    if _maxext and buyable:
        _before = len(buyable)
        buyable = [r for r in buyable
                   if not (r["sma_200"] and float(r["sma_200"]) > 0
                           and float(r["close"]) / float(r["sma_200"]) >= float(_maxext))]
        if len(buyable) != _before:
            log.info("[%s] extension gate >=%.2fx blocked %d candidate(s)",
                     book, float(_maxext), _before - len(buyable))

    nxt = await mk.fetchval(
        "SELECT min(time::date) FROM ohlcv_data WHERE time::date > $1", d)
    if nxt is None:
        log.info("[%s] no session after %s yet — deferring fills", book, d)
        return

    # earnings gate (combo): skip buys reporting within N days of the fill
    if cfg["earn_gate_days"] and buyable:
        blocked = {r["symbol"] for r in await mk.fetch(
            "SELECT DISTINCT symbol FROM earnings_filings "
            "WHERE symbol = ANY($1) AND broadcast_date >= $2 AND broadcast_date <= $3",
            [r["symbol"] for r in buyable], nxt,
            nxt + timedelta(days=cfg["earn_gate_days"]))}
        if blocked:
            log.info("[%s] earnings gate blocks: %s", book, sorted(blocked))
        buyable = [r for r in buyable if r["symbol"] not in blocked]
    adds = buyable[:max(0, slots)]

    # breadth-smile: halve NEW-entry exposure only inside the chop band
    exposure = 1.0
    if cfg["smile_cut"] is not None:
        lo = cfg.get("band_lo", SMILE_LO)
        hi = cfg.get("band_hi", SMILE_HI)
        b = await breadth200(mk, d, cfg.get("breadth_turnover_cr"))
        if b is not None:
            log.info("[%s] breadth %.2f%% (turnover>=%.1fcr) band %.0f-%.0f",
                     book, b, cfg.get("breadth_turnover_cr") or MIN_TURNOVER_CR, lo, hi)
        if b is not None and lo <= b < hi:
            exposure = cfg["smile_cut"]
            log.info("[%s] breadth %.2f%% in chop band -> exposure %.2f", book, b, exposure)
    if cfg.get("fwd_rec_span"):
        # E1 supersedes the plain band cut: same cut inside the band, plus the
        # recovery ramp on the way out. Forward books only.
        exposure = await e1_exposure(mk, cfg, d, book)

    cash, _, _ = await book_cash(tr, book)
    eq = await tr.fetchrow(
        "SELECT equity FROM paper2_equity WHERE book=$1 ORDER BY d DESC LIMIT 1", book)
    if eq:
        total_equity = float(eq["equity"])
    else:
        total_equity = book_start_capital(book)
        log.warning("[%s] no paper2_equity row yet - sizing this rebalance from "
                    "the CONFIGURED start capital Rs.%.0f (not the module default)",
                    book, total_equity)
    capital = total_equity
    if cfg.get("etf"):
        # ETF sleeve first (its target comes off total equity), stocks get the rest
        await adjust_etf_sleeve(mk, tr, book, cfg, d, nxt, total_equity)
        cash, _, _ = await book_cash(tr, book)
        capital = total_equity * (1 - cfg["etf"]["pct"] / 100.0)
    # DD-20 volatility targeting. Inert unless the book sets vol_target_pct,
    # so every pre-existing book is byte-identical in behaviour. Applied on top
    # of the breadth band, exactly as vsim applies it on top of the same band.
    if cfg.get("vol_target_pct"):
        _inv = {r["symbol"]: 1.0 / r["atr"] for r in adds if r["atr"] > 0}
        for _s in keep:
            _inv.setdefault(_s, 0.0)
        # paper2_positions stores atr_pct_entry, NOT atr. Using the wrong key
        # silently gave every held name weight 0, so the vol estimate would have
        # been computed from the new buys alone instead of the whole book.
        _held_atr = {h["symbol"]: h for h in held}
        for _s in keep:
            _a = _held_atr.get(_s)
            _v = _a.get("atr_pct_entry") if _a is not None else None
            if _v and float(_v) > 0:
                _inv[_s] = 1.0 / float(_v)
        _w = {k: v for k, v in _inv.items() if v > 0}
        _mult = await vol_exposure_mult(mk, cfg, d, _w)
        if _mult < 1.0:
            log.info("[%s] vol target %.1f%% -> exposure %.3f x %.3f = %.3f",
                     book, cfg["vol_target_pct"], exposure, _mult, exposure * _mult)
        exposure *= _mult

    capital *= exposure

    inv = {r["symbol"]: 1.0 / r["atr"] for r in adds if r["atr"] > 0}
    tot = sum(inv.values()) or 1.0
    n_bought = 0
    for r in adds:
        w = (inv.get(r["symbol"], 0.0) / tot) * (len(adds) / max(TOP_N, 1))
        alloc = min(capital * w, max(cash, 0.0))
        op = await mk.fetchval(
            "SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2",
            r["symbol"], nxt)
        signal_px = float(r["close"])
        fill_raw = float(op if op is not None else r["close"])
        slip_bps = ((fill_raw / signal_px) - 1) * 10000 if signal_px > 0 else None
        px = fill_raw * (1 + COST_PCT / 100)
        qty = int(alloc / px)
        if qty < 1:
            continue
        await tr.execute(
            "INSERT INTO paper2_positions (book, symbol, signal_date, entry_date,"
            " entry_price, quantity, entry_rank, entry_score, atr_pct_entry,"
            " signal_price, fill_price_raw, slippage_bps)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            book, r["symbol"], d, nxt, px, qty, rank_of[r["symbol"]] + 1,
            r["score"], r["atr"], signal_px, fill_raw, slip_bps)
        cash -= px * qty
        n_bought += 1

    await tr.execute(
        "INSERT INTO paper2_rebalance (book, rebalance_date, n_candidates, n_held,"
        " n_bought, n_sold, exposure, capital) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)"
        " ON CONFLICT (book, rebalance_date) DO NOTHING",
        book, d, len(ranked), len(keep), n_bought, n_sold, exposure, capital)
    log.info("[%s] rebalance %s: %d cand, kept %d, sold %d, bought %d (exp %.2f)",
             book, d, len(ranked), len(keep), n_sold, n_bought, exposure)


def _corp_action_alert(symbol: str, alert_date, reason: str):
    """Best-effort push alert + once-per-symbol-per-day dedup, for a guard
    reading that _corp_action_suspect() thinks is a split/bonus artifact
    rather than real volatility. Sync (psycopg2 + push_notify), mirrors
    sl_danger_monitor.py's alert pattern exactly. Never raises -- a
    notification failure must never break the guard it's attached to.
    """
    try:
        import sys
        sys.path.insert(0, "/root/trade-execution-webhook")
        import psycopg2
        import push_notify
        trade_dsn = os.getenv("DATABASE_URL",
                               "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")
        with psycopg2.connect(trade_dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM corp_action_guard_alerts_sent WHERE symbol=%s AND alert_date=%s",
                (symbol, alert_date))
            if cur.fetchone():
                return  # already alerted for this symbol today
            push_notify.notify_all(
                "\u26a0\ufe0f %s: ATR guard skipped \u2014 check for split/bonus" % symbol,
                "%s. Guard held the position instead of exiting; verify manually." % reason,
                url="/")
            cur.execute(
                "INSERT INTO corp_action_guard_alerts_sent (symbol, alert_date, reason) "
                "VALUES (%s, %s, %s) ON CONFLICT (symbol, alert_date) DO NOTHING",
                (symbol, alert_date, reason))
    except Exception as e:
        log.warning("corp-action alert failed for %s: %s", symbol, e)


async def atr_rel_breach(mk, sym: str, prev, rel_mult: float) -> bool:
    """A5's daily relative-ATR exit test, as ONE reusable function.

    ATR% above `rel_mult` x its own trailing 20-session mean AND close below
    EMA21, on BOTH of the last two completed sessions (engine OPTION A+B,
    atr_persist_days=2). `prev` is the last completed session.

    2026-09-14 -- lifted verbatim out of daily_guard() so live_trading/a5_live.py
    can call the SAME test. Before this, A5's only between-rebalance exit existed
    in the backtest and in the paper books and NOT in the live planner, which
    emitted RANK_DROP and nothing else: the deployed object was not the validated
    object. A second definition of this rule that could drift is the thing most
    worth not building, which is why the live planner already reuses this
    module's ranking, breadth band and extension gate.

    2026-09-25 -- corporate-action guard. ohlcv_data is split/bonus-adjusted
    at ingestion (confirmed: ~90% of large historical drops in this data are
    real crashes, not unadjusted actions -- see project data audit), but a
    same-day discontinuity between the raw feed and stock_indicators can
    still slip through around an ex-date. A same-day close collapse
    (close/EMA21 < 0.6) or an ATR% spike >3x the prior session is that
    discontinuity's signature, not real volatility -- so a reading like that
    is skipped (no exit) and flagged via push_notify instead of trusted as a
    real breach. Documented 2026-09-09, never wired in until now.
    """
    rows = await mk.fetch(
        "SELECT indicator_date, atr_pct, close, ema_21 FROM stock_indicators "
        "WHERE symbol=$1 AND indicator_date <= $2 "
        "ORDER BY indicator_date DESC LIMIT 23", sym, prev)
    if len(rows) < 22:
        return False

    def _corp_action_suspect(idx):
        """True if this session's reading looks like a split/bonus artifact
        rather than genuine volatility: close cratered vs its own EMA21, or
        ATR% jumped >3x vs the prior session."""
        r0 = rows[idx]
        close, ema21 = r0["close"], r0["ema_21"]
        if close is not None and ema21 is not None and float(ema21) > 0:
            if float(close) / float(ema21) < 0.6:
                return True, "close/EMA21 = %.2f (< 0.6)" % (float(close) / float(ema21))
        if idx + 1 < len(rows):
            a0, a1 = r0["atr_pct"], rows[idx + 1]["atr_pct"]
            if a0 is not None and a1 is not None and float(a1) > 0:
                ratio = float(a0) / float(a1)
                if ratio > 3.0:
                    return True, "ATR%% jumped %.1fx vs prior session" % ratio
        return False, None

    def breach(idx):
        r0 = rows[idx]
        if r0["atr_pct"] is None or r0["close"] is None or r0["ema_21"] is None:
            return False
        suspect, reason = _corp_action_suspect(idx)
        if suspect:
            _corp_action_alert(sym, r0["indicator_date"], reason)
            return False
        hist = [float(x["atr_pct"]) for x in rows[idx:idx + 20]
                if x["atr_pct"] is not None]
        if len(hist) < 10:
            return False
        norm = st.fmean(hist)
        return (norm > 0 and float(r0["atr_pct"]) / norm > rel_mult
                and float(r0["close"]) < float(r0["ema_21"]))

    return breach(0) and breach(1)     # prev and prev2


async def daily_guard(mk, tr, book: str) -> int:
    """Volatility exit, detect on 2 consecutive completed sessions, fill today open.
      recommended: static ATR > 5% both sessions  -> exit 100%
      agg/combo:   ATR > 1.5x its own 20-session mean AND close < EMA21,
                   both sessions -> trim 33% (engine OPTION A+B+C)."""
    cfg = BOOKS[book]
    dates = [r["d"] for r in await mk.fetch(
        "SELECT DISTINCT indicator_date AS d FROM stock_indicators "
        "ORDER BY indicator_date DESC LIMIT 3")]
    if len(dates) < 3:
        return 0
    today, prev, prev2 = dates[0], dates[1], dates[2]
    held = await tr.fetch(
        "SELECT * FROM paper2_positions WHERE book=$1 AND status='OPEN'", book)
    etf_sym = None
    if cfg.get("etf"):
        etf = cfg["etf"]
        etf_sym = etf["symbol"]
        stp = await etf_state(mk, etf_sym, prev, etf["ma"])
        cur = next((h for h in held if h["symbol"] == etf_sym), None)
        op = await mk.fetchval(
            "SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2",
            etf_sym, today)
        if stp is not None and op is not None:
            if cur is not None and not stp["on"]:
                px = float(op) * (1 - COST_PCT / 100)
                pnl = (px - float(cur["entry_price"])) * cur["quantity"]
                await tr.execute(
                    "UPDATE paper2_positions SET status='CLOSED', exit_date=$1,"
                    " exit_price=$2, exit_reason='REGIME_OFF', realized_pnl=$3 WHERE id=$4",
                    today, px, pnl, cur["id"])
                log.info("[%s] REGIME_OFF: sold ETF %s at %.2f", book, etf_sym, px)
            elif cur is None and stp["on"]:
                eqr = await tr.fetchrow(
                    "SELECT equity FROM paper2_equity WHERE book=$1 ORDER BY d DESC LIMIT 1",
                    book)
                tv = (float(eqr["equity"]) if eqr else book_start_capital(book)) * etf["pct"] / 100.0
                buy_px = float(op) * (1 + COST_PCT / 100)
                qty = int(tv / buy_px)
                if qty >= 1:
                    await tr.execute(
                        "INSERT INTO paper2_positions (book, symbol, signal_date,"
                        " entry_date, entry_price, quantity, fill_price_raw)"
                        " VALUES ($1,$2,$3,$4,$5,$6,$7)",
                        book, etf_sym, prev, today, buy_px, qty, float(op))
                    log.info("[%s] REGIME_ON: bought %d %s at %.2f", book, qty, etf_sym, buy_px)
    n = 0
    for h in held:
        sym = h["symbol"]
        if etf_sym and sym == etf_sym:
            continue
        if cfg["rel_atr_mult"] is None:
            rows = await mk.fetch(
                "SELECT indicator_date, atr_pct FROM stock_indicators "
                "WHERE symbol=$1 AND indicator_date = ANY($2)", sym, [prev, prev2])
            atrs = {r["indicator_date"]: r["atr_pct"] for r in rows}
            a1, a2 = atrs.get(prev), atrs.get(prev2)
            if a1 is None or a2 is None:
                continue
            hit = float(a1) > MAX_ATR_PCT and float(a2) > MAX_ATR_PCT
            reason = "ATR_CEILING"
        else:
            hit = await atr_rel_breach(mk, sym, prev, cfg["rel_atr_mult"])
            reason = "ATR_TRIM" if cfg["trim_pct"] < 100 else "ATR_REL"
        if not hit:
            continue
        if cfg.get("fwd_fill"):
            op, _fill_d = await fill_open(mk, sym, today)   # YELLOW #6 corrected path
        else:
            op = await mk.fetchval(
                "SELECT open FROM ohlcv_data WHERE symbol=$1 AND time::date=$2", sym, today)
        if op is None:
            continue
        px = float(op) * (1 - COST_PCT / 100)
        if cfg["trim_pct"] < 100 and h["quantity"] > 1:
            sell_qty = max(1, int(h["quantity"] * cfg["trim_pct"] / 100.0))
            pnl = (px - float(h["entry_price"])) * sell_qty
            await tr.execute(
                "INSERT INTO paper2_positions (book, symbol, signal_date, entry_date,"
                " entry_price, quantity, entry_rank, entry_score, atr_pct_entry,"
                " exit_date, exit_price, exit_reason, realized_pnl, status)"
                " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,'CLOSED')",
                book, sym, h["signal_date"], h["entry_date"], h["entry_price"],
                sell_qty, h["entry_rank"], h["entry_score"], h["atr_pct_entry"],
                today, px, reason, pnl)
            await tr.execute(
                "UPDATE paper2_positions SET quantity = quantity - $2 WHERE id=$1",
                h["id"], sell_qty)
            log.info("[%s] %s %s: trimmed %d at %.2f", book, reason, sym, sell_qty, px)
        else:
            pnl = (px - float(h["entry_price"])) * h["quantity"]
            await tr.execute(
                "UPDATE paper2_positions SET status='CLOSED', exit_date=$1,"
                " exit_price=$2, exit_reason=$3, realized_pnl=$4 WHERE id=$5",
                today, px, reason, pnl, h["id"])
            log.info("[%s] %s exit %s at %.2f", book, reason, sym, px)
        n += 1
    return n


async def cmd_mark(mk, tr, book: str) -> None:
    cfg = BOOKS[book]
    await daily_guard(mk, tr, book)
    if cfg.get("fwd_gap_pct"):
        await fwd_gap_guard(mk, tr, book)
    ind_d = await latest_indicator_date(mk)
    mark_d = await mk.fetchval(
        "SELECT time::date FROM ohlcv_data WHERE time::date <= $1 "
        "GROUP BY time::date HAVING count(DISTINCT symbol) > 1500 "
        "ORDER BY 1 DESC LIMIT 1", ind_d) or ind_d
    # cash yield accrual (combo): one trading day per NEW mark date
    if cfg["cash_yield_pct"]:
        last_d = await tr.fetchval(
            "SELECT max(d) FROM paper2_equity WHERE book=$1", book)
        if last_d is None or mark_d > last_d:
            cash_now, _, _ = await book_cash(tr, book)
            if cash_now > 0:
                credit = cash_now * (cfg["cash_yield_pct"] / 100.0) / 252.0
                await tr.execute(
                    "UPDATE paper2_books SET cash_credit = cash_credit + $2 "
                    "WHERE book=$1", book, credit)
    open_pos = await tr.fetch(
        "SELECT * FROM paper2_positions WHERE book=$1 AND status='OPEN'", book)
    mtm = 0.0
    for p in open_pos:
        px = await mk.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date<=$2 "
            "ORDER BY time DESC LIMIT 1", p["symbol"], mark_d)
        mtm += float(px if px is not None else p["entry_price"]) * p["quantity"]
    cash, realized, credit = await book_cash(tr, book)
    equity = cash + mtm
    peak = float(await tr.fetchval(
        "SELECT COALESCE(max(peak_equity), $2) FROM paper2_equity WHERE book=$1",
        book, book_start_capital(book)))
    peak = max(peak, equity)
    dd = (equity / peak - 1) * 100 if peak > 0 else 0.0
    await tr.execute(
        "INSERT INTO paper2_equity (book, d, cash, positions_mtm, equity, n_open,"
        " peak_equity, drawdown_pct) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)"
        " ON CONFLICT (book, d) DO UPDATE SET cash=$3, positions_mtm=$4, equity=$5,"
        " n_open=$6, peak_equity=$7, drawdown_pct=$8",
        book, mark_d, cash, mtm, equity, len(open_pos), peak, dd)
    log.info("[%s] mark %s: equity Rs.%.0f (%d open, dd %.2f%%, credit %.0f)",
             book, mark_d, equity, len(open_pos), dd, credit)


async def cmd_status(tr) -> None:
    print(f"{'BOOK':<13}{'EQUITY':>12}{'RET%':>8}{'DD%':>8}{'OPEN':>6}{'CLOSED':>8}")
    for book in BOOKS:
        eq = await tr.fetchrow(
            "SELECT * FROM paper2_equity WHERE book=$1 ORDER BY d DESC LIMIT 1", book)
        n_closed = await tr.fetchval(
            "SELECT count(*) FROM paper2_positions WHERE book=$1 AND status='CLOSED'", book)
        if eq is None:
            print(f"{book:<13}{'—':>12}")
            continue
        ret = (float(eq["equity"]) / book_start_capital(book) - 1) * 100
        print(f"{book:<13}{float(eq['equity']):>12,.0f}{ret:>8.2f}"
              f"{float(eq['drawdown_pct']):>8.2f}{eq['n_open']:>6}{n_closed:>8}")


async def cmd_metrics(tr, books=None) -> None:
    """Monthly report card: CAGR, MaxDD, Calmar, exposure, turnover, A3.8 stats."""
    books = books or list(BOOKS)
    print(f"{'BOOK':<15}{'DAYS':>6}{'EQUITY':>13}{'RET%':>8}{'CAGR%':>8}"
          f"{'MaxDD%':>9}{'CALMAR':>8}{'EXPO%':>8}{'TURN/YR':>9}{'A3.8':>6}")
    for book in books:
        rows = await tr.fetch(
            "SELECT d, equity FROM paper2_equity WHERE book=$1 ORDER BY d", book)
        if len(rows) < 2:
            print(f"{book:<15}{'  (no equity history yet)':>60}")
            continue
        cap = book_start_capital(book)
        eq = [float(r["equity"]) for r in rows]
        days = (rows[-1]["d"] - rows[0]["d"]).days
        yrs = max(days / 365.25, 1e-9)
        ret = (eq[-1] / cap - 1) * 100
        cagr = ((eq[-1] / cap) ** (1 / yrs) - 1) * 100 if yrs > 0.08 else float("nan")
        peak, mdd = cap, 0.0
        for v in eq:
            peak = max(peak, v)
            mdd = max(mdd, (peak - v) / peak * 100)
        calmar = (cagr / mdd) if (mdd > 0 and cagr == cagr) else float("nan")
        expo = await tr.fetchval(
            "SELECT AVG(1 - cash / NULLIF(equity,0)) * 100 FROM paper2_equity "
            "WHERE book=$1 AND equity > 0", book)
        closed = await tr.fetchval(
            "SELECT count(*) FROM paper2_positions WHERE book=$1 AND status='CLOSED'", book)
        turn = (float(closed or 0) * 2) / yrs
        gap = await tr.fetchval(
            "SELECT count(*) FROM paper2_positions WHERE book=$1 AND exit_reason='A3.8_GAP'",
            book)
        print(f"{book:<15}{days:>6}{eq[-1]:>13,.0f}{ret:>8.2f}{cagr:>8.2f}"
              f"{mdd:>9.2f}{calmar:>8.3f}{float(expo or 0):>8.1f}{turn:>9.0f}{int(gap or 0):>6}")
    # A3.8 detail
    for book in books:
        if not BOOKS[book].get("fwd_gap_pct"):
            continue
        det = await tr.fetch(
            "SELECT symbol, exit_date, entry_price, exit_price, realized_pnl "
            "FROM paper2_positions WHERE book=$1 AND exit_reason='A3.8_GAP' "
            "ORDER BY exit_date DESC LIMIT 20", book)
        if not det:
            print(f"\n[{book}] A3.8: no gap exits yet")
            continue
        tot = await tr.fetchval(
            "SELECT COALESCE(sum(realized_pnl),0) FROM paper2_positions "
            "WHERE book=$1 AND exit_reason='A3.8_GAP'", book)
        print(f"\n[{book}] A3.8 gap exits: {len(det)} shown, realised Rs.{float(tot):,.0f}")
        for r in det:
            pct = (float(r["exit_price"]) / float(r["entry_price"]) - 1) * 100
            print(f"   {r['exit_date']}  {r['symbol']:<14}{pct:>8.2f}%  "
                  f"Rs.{float(r['realized_pnl']):>12,.0f}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--rebalance", action="store_true")
    ap.add_argument("--mark", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--metrics", action="store_true",
                    help="monthly report card: CAGR/MaxDD/Calmar/exposure/turnover/A3.8")
    ap.add_argument("--fwd", action="store_true",
                    help="restrict to the three forward-test books")
    ap.add_argument("--tranche", action="store_true",
                    help="restrict to the three tranche forward-test books")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--as-of", type=str, default=None)
    ap.add_argument("--book", choices=list(BOOKS), default=None)
    a = ap.parse_args()
    books = ([a.book] if a.book else list(TRANCHE_BOOKS) if a.tranche
             else list(FWD_BOOKS) if a.fwd else list(BOOKS))
    as_of = date.fromisoformat(a.as_of) if a.as_of else None

    mk = await asyncpg.connect(MARKET_DSN)
    tr = await asyncpg.connect(TRADE_DSN)
    try:
        if a.init:
            await cmd_init(mk, tr)
        if a.rebalance:
            for b in books:
                await cmd_rebalance(mk, tr, b, force=a.force, as_of=as_of)
                await cmd_mark(mk, tr, b)
        if a.mark and not a.rebalance:
            for b in books:
                await cmd_mark(mk, tr, b)
        if a.status:
            await cmd_status(tr)
        if a.metrics:
            await cmd_metrics(tr, books)
    finally:
        await mk.close()
        await tr.close()

if __name__ == "__main__":
    asyncio.run(main())
