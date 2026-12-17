"""Post-run path statistics for WEEKLY_BREAKOUT / INDEX_TF runs.

WHY THIS EXISTS (2026-08-17 UI bug root cause): the run-history table renders
CAGR / maxDD / w12m / Martin from backtest_runs columns that only the
PORTFOLIO engine ever wrote (pf_*) — the daily engine writes cagr_pct/
max_dd_pct for its own path, and the weekly/index engines wrote NOTHING. So
every WEEKLY_BREAKOUT and INDEX_TF row showed em-dashes forever. The frontend
"mapping bug" was actually a missing producer.

Curves here are MARK-TO-MARKET (2026-08-17 risk audit V2): open positions are
marked at each Friday's close, not carried at cost until exit. The audit
measured realized-only MaxDD understating true drawdown by 12-25 points on
these books, so publishing realized-only numbers to the UI would embed a known
falsehood in the product surface.

Price source per strategy:
  WEEKLY_BREAKOUT -> ohlcv_weekly (symbol, week_end, close)
  INDEX_TF        -> index_proxy_daily (the traded proxy's own level series;
                     SYNTH_EQW has no ohlcv_weekly rows, and even for real
                     ETFs the proxy table is the series the engine traded)
"""
from __future__ import annotations

import logging
import math
from datetime import date

logger = logging.getLogger(__name__)


async def compute_and_store_mtm_stats(pool, run_id: int) -> None:
    """Compute MtM path stats and persist onto the run row. Never raises —
    a stats failure must not fail (or roll back) a completed backtest."""
    try:
        await _compute(pool, run_id)
    except Exception:
        logger.exception("path_stats failed for run %s (run itself unaffected)", run_id)


async def build_mtm_curve(pool, run_id):
    """DAILY mark-to-market equity for a run: (days, equity, run_row) or
    (None, None, None) when it can't be built. Shared by the stats writer below
    and the /backtest/blend endpoint, so a blended figure can never be computed
    off a different curve definition than the table shows.

    2026-08-26 — THIS USED TO BE A WEEKLY GRID AND IT WAS WRONG. The old version
    marked the book on `sorted({w for (_, w) in px})`, the union of every
    ohlcv_weekly.week_end value. That table carries a dense Friday bar for the
    whole universe PLUS stray Mon-Thu week_end rows holding 1-16 symbols each.
    On a 15-year POSITIONAL run 906 of 1,664 grid points were such rows, and 849
    of 1,664 (51%) priced fewer than half the run's traded symbols. At a sparse
    point every unpriced open position is silently marked AT COST, so equity
    collapses toward capital+realised and springs back at the next point —
    manufacturing 8-10% one-point drawdowns that "recover" in a day.

    The distortion is NOT uniform: it scales with how much unrealised P&L the
    book is carrying, so it penalises higher-returning configurations hardest
    and does not cancel in an A/B. Measured on the same runs, stored MaxDD vs
    true daily MaxDD: #31077 21.47 vs 20.85, #31095 22.27 vs 16.50,
    #31097 24.12 vs 16.03. It could and did invert a verdict.

    Now built on the actual NSE session grid from ohlcv_data, and it credits the
    idle-cash yield the POSITIONAL engine accrues internally (which the weekly
    version dropped for every non-INDEX_TF run).
    """
    run = await pool.fetchrow(
        "SELECT id, strategy, capital, start_date, end_date, itf_cash_annual_pct, "
        "pos_cash_annual_pct FROM backtest_runs WHERE id=$1", run_id)
    if run is None:
        return None, None, None
    capital = float(run["capital"])
    n_trades = await pool.fetchval(
        "SELECT count(*) FROM backtest_trades WHERE run_id=$1 AND entry_fill_date IS NOT NULL",
        run_id)
    if not n_trades:
        return None, None, None

    is_itf = (run["strategy"] or "") == "INDEX_TF"
    if is_itf:
        # the proxy series is the one this engine actually traded, and it is daily
        days = [r["d"] for r in await pool.fetch(
            "SELECT DISTINCT d FROM index_proxy_daily WHERE d BETWEEN $1 AND $2 ORDER BY d",
            run["start_date"], run["end_date"])]
        rows = await pool.fetch(
            """
            SELECT p.d,
                   SUM((p.level - t.entry_fill_price) * t.quantity) AS unreal,
                   SUM(t.entry_fill_price * t.quantity)             AS cost
            FROM backtest_trades t
            JOIN index_proxy_daily p
              ON p.proxy = t.symbol AND p.d >= t.entry_fill_date
             AND p.d <  COALESCE(t.exit_date, DATE '2100-01-01')
            WHERE t.run_id = $1 AND t.entry_fill_date IS NOT NULL
            GROUP BY 1
            """, run_id)
        cash_rate = (float(run["itf_cash_annual_pct"]) / 100.0
                     if run["itf_cash_annual_pct"] is not None else 0.06)
    else:
        # 2026-08-27 — DROP THIN SESSIONS FROM THE MARK GRID.
        # A handful of dates carry a bar for only a few dozen symbols
        # (2014-12-31: 51 of ~1,900; 2020-12-31: 66). On such a day every
        # unpriced open position falls out of the SUM below and is silently
        # marked AT COST, so equity gaps down and springs back the next
        # session — the same failure the weekly grid had, one order smaller.
        # Measured on the frozen research config those holes were up to 16.6%
        # in a single session and inflated reported volatility by ~26%.
        # A session is kept only if it prices at least half of the trailing
        # 20-session mean symbol count — the same rule the engine's
        # pos_cov_guard_frac uses to refuse to rebalance on such a day.
        _cnt = [(r["d"], int(r["n"])) for r in await pool.fetch(
            "SELECT time::date AS d, count(*) AS n FROM ohlcv_data "
            "WHERE time::date BETWEEN $1 AND $2 GROUP BY 1 ORDER BY 1",
            run["start_date"], run["end_date"])]
        days = []
        for _i, (_d, _n) in enumerate(_cnt):
            _h = [x for _, x in _cnt[max(_i - 20, 0):_i]]
            if _h and _n < 0.5 * (sum(_h) / len(_h)):
                continue
            days.append(_d)
        rows = await pool.fetch(
            """
            SELECT o.time::date AS d,
                   SUM((o.close - t.entry_fill_price) * t.quantity) AS unreal,
                   SUM(t.entry_fill_price * t.quantity)             AS cost
            FROM backtest_trades t
            JOIN ohlcv_data o
              ON o.symbol = t.symbol AND o.time::date >= t.entry_fill_date
             AND o.time::date <  COALESCE(t.exit_date, DATE '2100-01-01')
            WHERE t.run_id = $1 AND t.entry_fill_date IS NOT NULL
            GROUP BY 1
            """, run_id)
        cash_rate = (float(run["pos_cash_annual_pct"]) / 100.0
                     if run["pos_cash_annual_pct"] is not None else 0.0)
    if len(days) < 30:
        return None, None, None
    mtm = {r["d"]: (float(r["unreal"] or 0), float(r["cost"] or 0)) for r in rows}

    realized = {r["d"]: float(r["p"] or 0) for r in await pool.fetch(
        "SELECT exit_date AS d, SUM(realized_pnl) AS p FROM backtest_trades "
        "WHERE run_id=$1 AND status='CLOSED' AND exit_date IS NOT NULL GROUP BY 1", run_id)}

    equity: list[float] = []
    cum, cash_credit = 0.0, 0.0
    last = (0.0, 0.0)
    for d in days:
        cum += realized.get(d, 0.0)
        u, c = mtm.get(d, (None, None))
        if u is None:
            u, c = last          # exchange holiday inside a symbol's span: carry the mark
        else:
            last = (u, c)
        if cash_rate > 0:
            cash_credit += max(0.0, capital + cum + cash_credit - c) * cash_rate / 365.0
        equity.append(capital + cum + u + cash_credit)
    return days, equity, run


async def _compute(pool, run_id: int) -> None:
    days, equity, run = await build_mtm_curve(pool, run_id)
    weeks = days   # daily grid since 2026-08-26; name kept for the code below
    if weeks is None:
        return
    capital = float(run["capital"])

    yrs = (weeks[-1] - weeks[0]).days / 365.25
    if yrs <= 0 or equity[-1] <= 0:
        return
    cagr = ((equity[-1] / capital) ** (1 / yrs) - 1) * 100

    # NOTE: `weeks` is the union of per-symbol week_end dates, and ohlcv_weekly
    # week_ends differ across symbols on holiday-shortened weeks — so the grid
    # has SEVERAL points per calendar week, not one. Underwater duration must
    # therefore be measured as an actual DATE SPAN between the peak-loss date
    # and the recovery date, never as (number of grid points) x 7 days — the
    # step-count version inflated a 36.9-month spell to a nonsense 158 months
    # (caught validating the 2026-08-17 backfill against the audit's numbers).
    peak, max_dd = capital, 0.0
    sq_dd_sum = 0.0
    uw_start: date | None = None
    max_uw_span_days = 0
    for w, eq in zip(weeks, equity):
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100 if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        sq_dd_sum += dd * dd
        if dd > 0.5:                       # 2026-08-26: on the DAILY grid a 1bp
                                           # threshold made almost every session
                                           # "underwater". 0.5% of peak = materially
                                           # underwater, matching the research basis.
            if uw_start is None:
                uw_start = w
            max_uw_span_days = max(max_uw_span_days, (w - uw_start).days)
        else:
            uw_start = None
    ulcer = math.sqrt(sq_dd_sum / len(equity))
    martin = (cagr / ulcer) if ulcer > 0.01 else None

    # worst rolling 12-month return — date-based lookback (two-pointer), NOT
    # a fixed step count: the grid has several points per calendar week (see
    # note above), so "52 steps back" would be ~4 months, not 12.
    worst_12m = None
    j = 0
    for i in range(len(weeks)):
        while j < i and (weeks[i] - weeks[j]).days > 365:
            j += 1
        if j > 0 and (weeks[i] - weeks[j - 1]).days >= 365 and equity[j - 1] > 0:
            r = (equity[i] / equity[j - 1] - 1) * 100
            if worst_12m is None or r < worst_12m:
                worst_12m = r

    await pool.execute(
        """
        UPDATE backtest_runs SET
          cagr_pct=$2, max_dd_pct=$3, pf_worst_12m_pct=$4, pf_ulcer=$5,
          pf_martin=$6, max_uw_days=$7
        WHERE id=$1
        """,
        run_id, round(cagr, 2), round(max_dd, 2),
        round(worst_12m, 2) if worst_12m is not None else None,
        round(ulcer, 3), round(martin, 3) if martin is not None else None,
        max_uw_span_days,
    )
    logger.info("path_stats run %s: MtM CAGR %.2f%% maxDD %.2f%% w12m %s martin %s uw %dd",
                run_id, cagr, max_dd,
                f"{worst_12m:.1f}%" if worst_12m is not None else "-",
                f"{martin:.2f}" if martin is not None else "-", max_uw_span_days)
