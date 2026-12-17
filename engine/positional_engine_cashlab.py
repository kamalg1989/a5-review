"""Positional momentum engine that PERSISTS to backtest_runs/backtest_trades.

positional.py is the standalone research script (prints RESULT lines). This is
the same strategy wired into the run pipeline so it appears in the normal UI —
run list, trade log, equity curve, realized/unrealized P&L columns — without
duplicating any of those surfaces. See sql/020 for the field mapping.

Strategy recap (cross-sectional momentum / rotation):
    universe   liquid, close > SMA200
    rank       pos_momentum column, highest first
    rebalance  every pos_rebalance_days sessions (NOT daily — daily re-ranking
               is what creates the turnover this strategy exists to avoid)
    hold       top pos_top_n; sell only when a name falls outside pos_buffer_n
               or loses its SMA200. The buffer is hysteresis: without it a name
               oscillating around rank N churns at every rebalance.
    size       equal weight, capital / top_n per position
    stop       pos_sl_mode, checked EVERY SESSION (see sql/021). 'none'
               reproduces the original rebalance-only behaviour.

A stopped-out slot deliberately stays in CASH until the next rebalance rather
than being refilled immediately: instant refill would re-buy from the same
ranking that just stopped a name out, quietly averaging into whatever is
falling, and would flatter the backtest relative to what a trader would do.
"""
from __future__ import annotations

import logging
from datetime import date

logger = logging.getLogger(__name__)

SLIPPAGE_PCT_DEFAULT = 0.10

# pos_sl_mode -> (indicator column, exit_reason). The four MA stops are one
# mechanism at four speeds; keeping them in a table rather than a branch chain
# means adding another line is a one-row change.
MA_STOPS = {
    "sma200": ("sma_200", "SL_SMA200"),
    "sma50": ("sma_50", "SL_SMA50"),
    "ema50": ("ema_50", "SL_EMA50"),
    "ema21": ("ema_21", "SL_EMA21"),
}
# 'atr_trail' (2026-08-18) = chandelier-style volatility trailing stop:
# exit when close <= peak_close * (1 - mult * atr_pct/100). Distinct from
# 'trail', which is a FIXED percentage and so demands the same give-back from
# a 2%-ATR largecap and a 6%-ATR midcap. Fills at T+1 open (see the async
# guard block) rather than the triggering close, matching the other guards.
VALID_SL_MODES = {"none", "fixed", "trail", "atr_trail", *MA_STOPS}


def _leg_cost(value: float, is_sell: bool, cfg: dict) -> float:
    """Same Dhan equity-delivery model as simulator._leg_costs."""
    c = value * cfg["stt_pct"] / 100 + value * cfg["exchange_charges_pct"] / 100
    c += cfg["dp_charge"] if is_sell else value * cfg["stamp_duty_pct"] / 100
    return c + cfg.get("brokerage_per_order", 0.0)


async def _build_cluster_maps(pool, start_date, end_date, min_turnover,
                               lookback_days, corr_threshold, cadence_sessions):
    """Point-in-time correlation-cluster assignment for HYP F (sector-
    construction research, 2026-09-22). symbols_meta.sector only classifies
    ~42% of the liquid universe (see HYP A / sector_of below), so that cap is
    structurally a lower bound. This clusters directly off trailing RETURN
    CORRELATION instead -- no metadata dependency, covers every liquid name
    with enough price history.

    Recomputed every `cadence_sessions` trading sessions (not once for the
    whole run, not every rebalance): correlation structure drifts across a
    15-year backtest, but a full-universe correlation matrix is too costly to
    rebuild at every rebalance. Each map is built from data ending AT its own
    asof date and is only ever looked up (via _cluster_lookup) for rebalance
    days ON OR AFTER that date -- no lookahead.

    Clustering is correlation-threshold union-find (corr >= corr_threshold ->
    same cluster), not hierarchical -- no scipy/sklearn dependency and the
    threshold is directly interpretable. A name with too little history to
    join any pair -- or that simply doesn't correlate >= threshold with
    anything -- lands in a cluster of size 1 and is treated as exempt, the
    same convention sector_of uses for a NULL sector: an unclustered name
    must never falsely constrain unrelated stocks.
    """
    import pandas as pd
    import numpy as np
    from datetime import timedelta

    all_dates = [r["d"] for r in await pool.fetch(
        "SELECT DISTINCT indicator_date AS d FROM stock_indicators "
        "WHERE indicator_date BETWEEN $1 AND $2 ORDER BY 1", start_date, end_date)]
    if not all_dates:
        return []

    asof_dates = all_dates[::max(1, cadence_sessions)]
    if asof_dates[-1] != all_dates[-1]:
        asof_dates.append(all_dates[-1])

    maps: list = []
    for asof in asof_dates:
        syms = [r["symbol"] for r in await pool.fetch(
            "SELECT symbol FROM stock_indicators WHERE indicator_date=$1 "
            "AND turnover_1m_avg_cr >= $2", asof, min_turnover)]
        if len(syms) < 10:
            continue
        win_start = asof - timedelta(days=int(lookback_days * 1.6) + 10)
        rows = await pool.fetch(
            "SELECT symbol, time::date AS d, close FROM ohlcv_data "
            "WHERE symbol = ANY($1) AND time::date BETWEEN $2 AND $3",
            syms, win_start, asof)
        if not rows:
            continue
        df = pd.DataFrame([dict(r) for r in rows])
        wide = df.pivot(index="d", columns="symbol", values="close").astype(float)
        wide = wide.tail(lookback_days)
        min_obs = max(10, int(lookback_days * 0.7))
        wide = wide.loc[:, wide.count() >= min_obs]
        if wide.shape[1] < 10:
            continue
        rets = wide.pct_change(fill_method=None)
        # De-mean against the day's cross-sectional average return before
        # correlating. Raw return correlation is dominated by common MARKET
        # BETA -- a 2024-07-04 smoke test on this exact function clustered
        # 544/580 eligible names into a single blob at a 0.6 raw-corr
        # threshold, which is a high-beta-vs-low-beta split, not a sector
        # proxy. Subtracting each day's equal-weighted universe return
        # isolates genuine CO-MOVEMENT (sector/theme) structure instead.
        resid = rets.sub(rets.mean(axis=1), axis=0)
        corr = resid.corr(min_periods=min_obs // 2)

        cols = list(corr.columns)
        n = len(cols)
        cvals = corr.to_numpy()
        iu = np.triu_indices(n, k=1)
        vals = cvals[iu]
        hit = np.where(vals >= corr_threshold)[0]

        parent = {s: s for s in cols}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for k in hit:
            a, b = cols[iu[0][k]], cols[iu[1][k]]
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        roots = {s: find(s) for s in cols}
        counts: dict = {}
        for r in roots.values():
            counts[r] = counts.get(r, 0) + 1
        cid: dict = {}
        next_id = 0
        cluster_of: dict = {}
        for s, r in roots.items():
            if counts[r] < 2:
                continue      # singleton, exempt (mirrors NULL-sector handling)
            if r not in cid:
                cid[r] = next_id
                next_id += 1
            cluster_of[s] = cid[r]

        maps.append((asof, cluster_of))

    return maps


def _cluster_lookup(cluster_maps, day):
    """Latest cluster map whose asof date is <= day. Empty before the first
    recompute date -- by construction, never a lookahead."""
    chosen = None
    for asof, m in cluster_maps:
        if asof <= day:
            chosen = m
        else:
            break
    return chosen or {}


# ---- 2026-12-16 OUTBOX opt-in helpers (pos_rank_mode='clenow_pead_hyb').
# Process-level cache so the 6 tranches of one run (run sequentially in one
# process by run_bt_v2) load closes / earnings once. Nothing here is touched
# unless pos_rank_mode='clenow_pead_hyb'.
_OB_HYB_CACHE: dict = {}
_OB_ETF_EXCL = ("NIFTYBEES", "JUNIORBEES", "GOLDBEES", "LIQUIDBEES", "LIQUIDCASE",
                "LTGILTBEES", "GILT5YBEES", "MON100", "SILVERBEES", "BANKBEES",
                "MIDSELIETF")


async def _ob_hyb_data(pool, start_date, end_date) -> dict:
    """Per-symbol (dates, log-close) arrays and PIT NP-YoY events.

    NP-YoY mirrors outbox_lab/build_cache.py exactly: quarterly filings only
    (period 75..105 days), ordered by broadcast_date then consolidated-first;
    YoY vs the first-seen filing for the same period_to month one year
    earlier; clipped [-200, 500]; loss->profit = +200. A value is visible from
    its broadcast_date (<= signal date) until the next filing replaces it."""
    from datetime import timedelta as _td
    import numpy as _np
    key = (start_date, end_date)
    if key in _OB_HYB_CACHE:
        return _OB_HYB_CACHE[key]
    rows = await pool.fetch(
        "SELECT o.symbol, array_agg(o.time::date ORDER BY o.time) AS d, "
        "       array_agg(o.close::float8 ORDER BY o.time) AS c "
        "FROM ohlcv_data o WHERE o.time::date BETWEEN $1 AND $2 "
        "  AND o.symbol IN (SELECT DISTINCT symbol FROM stock_indicators "
        "                   WHERE indicator_date BETWEEN $3 AND $2 "
        "                     AND turnover_1m_avg_cr >= 6.0) "
        "GROUP BY o.symbol", start_date - _td(days=200), end_date, start_date)
    closes = {}
    for r in rows:
        c = _np.asarray(r["c"], dtype=_np.float64)
        with _np.errstate(divide="ignore", invalid="ignore"):
            lc = _np.where(c > 0, _np.log(c), _np.nan)
        closes[r["symbol"]] = (list(r["d"]), lc)
    del rows
    erows = await pool.fetch(
        "SELECT symbol, broadcast_date, period_from, period_to, "
        "       revenue::float8 AS rev, net_profit::float8 AS np, consolidated "
        "FROM earnings_fundamentals "
        "WHERE broadcast_date IS NOT NULL AND period_from IS NOT NULL "
        "  AND period_to IS NOT NULL AND (period_to - period_from) BETWEEN 75 AND 105 "
        "ORDER BY symbol, broadcast_date, consolidated DESC NULLS LAST")
    earn: dict = {}
    hist: dict = {}
    for r in erows:
        sym = r["symbol"]
        h = hist.setdefault(sym, {})
        pt = r["period_to"]
        k_ = (pt.year, pt.month)
        prev = h.get((pt.year - 1, pt.month))
        npg = None
        if prev is not None:
            p_np = prev
            if r["np"] is not None and p_np is not None and abs(p_np) > 1e-6:
                if p_np > 0:
                    npg = max(-200.0, min(500.0, (r["np"] - p_np) / p_np * 100.0))
                elif r["np"] > 0:
                    npg = 200.0
        if k_ not in h:
            h[k_] = r["np"]
        ev = earn.setdefault(sym, ([], []))
        ev[0].append(r["broadcast_date"])
        ev[1].append(npg)
    del erows, hist
    out = {"closes": closes, "earn": earn}
    _OB_HYB_CACHE.clear()
    _OB_HYB_CACHE[key] = out
    logger.info("outbox hyb cache: %d close series, %d earnings symbols",
                len(closes), len(earn))
    return out


def _ob_safe_z(vals):
    """outbox sim_core.zscore_masked + safe_z: population z over finite values,
    clipped +/-3, non-finite -> 0; fewer than 5 finite -> all 0."""
    import numpy as _np
    v = _np.asarray(vals, dtype=_np.float64)
    fin = _np.isfinite(v)
    if int(fin.sum()) < 5:
        return _np.zeros(len(v))
    mu = float(v[fin].mean()); sd = float(v[fin].std())
    if sd < 1e-9:
        return _np.zeros(len(v))
    z = _np.clip((v - mu) / sd, -3.0, 3.0)
    z[~fin] = 0.0
    return z


def _ob_clenow(lc_win) -> float:
    """Annualised exp-regression slope x R^2 of log(close) over the window."""
    import math as _m
    import numpy as _np
    W = len(lc_win)
    x = _np.arange(W, dtype=_np.float64)
    xm = x - x.mean()
    sxx = float((xm * xm).sum())
    ym = lc_win - lc_win.mean()
    sxy = float((xm * ym).sum())
    syy = float((ym * ym).sum())
    slope = sxy / sxx
    r2 = (sxy * sxy) / (sxx * syy) if syy > 1e-12 else 0.0
    return (_m.exp(slope * 252.0) - 1.0) * r2


async def run_positional(run: dict, pool) -> None:
    run_id = run["id"]
    start_date, end_date = run["start_date"], run["end_date"]
    capital = float(run["capital"])
    momentum = run.get("pos_momentum") or "pct_chg_6m"
    if momentum not in ("pct_chg_3m", "pct_chg_6m", "pct_chg_1y", "composite_rs"):
        raise ValueError(f"unsupported pos_momentum {momentum!r}")
    # 2026-08-18 — composite multi-factor RS ranking (research: MULTIFACTOR_RS
    # _ENGINE.md). Opt-in ONLY: pos_momentum='composite_rs'. Every existing
    # value keeps the original single-column ORDER BY, so all prior POSITIONAL
    # runs reproduce byte-identically and nothing in BAU changes.
    #   score = z(12-1 mom) + z(6m) + z(3m) + z(6m/atr_pct), cross-sectionally
    #   z-scored WITHIN the rebalance day's own candidate set (never against a
    #   full-history distribution, which would leak future information).
    composite = momentum == "composite_rs"
    # Optional guards, all None/absent = inert (pre-existing behaviour).
    atr_max = (float(run["pos_atr_max_pct"])
               if run.get("pos_atr_max_pct") is not None else None)
    regime_ma = (int(run["pos_regime_ma_days"])
                 if run.get("pos_regime_ma_days") is not None else None)
    cash_annual = float(run.get("pos_cash_annual_pct") or 0.0)
    regime_entry_band = float(run.get("pos_regime_entry_band_pct") or 0.0)
    # screen_gpt signal ports (2026-08-18). All None/0 = inert, so every
    # pre-existing POSITIONAL run reproduces byte-identically.
    min_ifp = (float(run["pos_min_ifp_score"])
               if run.get("pos_min_ifp_score") is not None else None)
    min_close = (float(run["pos_min_close"])
                 if run.get("pos_min_close") is not None else None)
    # Volume-surge gate (2026-08-29). 21d avg traded value / 252d avg traded
    # value, from stock_volume_surge (helper table, same pattern as the ID /
    # trend-IR / residual-momentum joins below). None => inert, SQL unchanged.
    # Cross-market validated: improves Calmar in BOTH the US and NSE books.
    # NOTE rows with NULL vol_surge (<252 bars of history) are EXCLUDED when the
    # gate is on -- this deliberately matches the research harness, where the
    # comparison `vsurge >= x` is False for NaN.
    vol_surge_min = (float(run["pos_vol_surge_min"])
                     if run.get("pos_vol_surge_min") is not None else None)
    base_score_w = float(run.get("pos_base_range_score_w") or 0.0)
    # 2026-08-20 — PER-FACTOR COMPOSITE WEIGHTS. Diagnostics on 44,495 eligible
    # rows showed the "5-factor" composite carries only ~2.96 independent
    # signals: mom6 and mom_vadj correlate at 0.969 (mom_vadj = mom6/atr, and
    # atr is already gated <=5%, so the division barely reorders), while the
    # factors' information coefficients span 3x:
    #     mom12_1 IC +.0606 | mom_vadj +.0419 | mom6 +.0384
    #     mom3    IC +.0213 | neg_base +.0199 (52.2% hit rate -- a coin flip)
    # All default to 1.0, so every prior run reproduces byte-identically.
    w_mom12 = float(run["pos_w_mom12"]) if run.get("pos_w_mom12") is not None else 1.0
    w_mom6 = float(run["pos_w_mom6"]) if run.get("pos_w_mom6") is not None else 1.0
    w_mom3 = float(run["pos_w_mom3"]) if run.get("pos_w_mom3") is not None else 1.0
    w_vadj = float(run["pos_w_vadj"]) if run.get("pos_w_vadj") is not None else 1.0
    # which momentum leg gets volatility-adjusted. 'mom6' = existing behaviour
    # (and the source of the 0.969 duplication); 'mom12' vol-adjusts the
    # STRONGEST factor instead of a duplicate of the middling one.
    vadj_base = str(run.get("pos_vadj_base") or "mom6")
    # 2026-11-18 LARGE-CAP RALLY round (Kamal). All inert by default.
    #   pos_mom_all_atr   every momentum term divided by ATR% (risk-adjusted)
    #   pos_size_neutral  z-scores computed within turnover terciles (large/mid/small)
    #   pos_b200_top_n    breadth200 measured on the top-N names by turnover only
    _pp_lc = run.get("params") or {}
    if isinstance(_pp_lc, str):
        import json as _json_lc; _pp_lc = _json_lc.loads(_pp_lc)
    mom_all_atr = bool(_pp_lc.get("pos_mom_all_atr"))
    size_neutral = bool(_pp_lc.get("pos_size_neutral"))
    b200_top_n = int(_pp_lc.get("pos_b200_top_n") or 0) or None
    if vadj_base not in ("mom6", "mom12", "mom3"):
        raise ValueError(f"pos_vadj_base must be mom6|mom12|mom3, got {vadj_base!r}")
    # TREND INFORMATION RATIO — slope of the log-price regression divided by the
    # STANDARD ERROR OF ITS RESIDUALS. Measures how consistently a name advanced
    # rather than how far, so it is independent of raw momentum (magnitude),
    # mom_vadj (divides by total volatility) and base_range (width of a 20d box).
    # Lives in its own table so BAU is untouched. 0 = inert.
    trend_ir_w = float(run.get("pos_trend_ir_w") or 0.0)
    trend_ir_col = str(run.get("pos_trend_ir_col") or "126")
    if trend_ir_col not in ("126", "63", "sh252", "sh189", "sh378"):
        raise ValueError(f"pos_trend_ir_col must be 126, 63, sh252, sh189 or sh378, got {trend_ir_col!r}")
    # RESIDUAL MOMENTUM (Hanauer & Windmueller, "Enhanced Momentum Strategies"),
    # 2026-08-25. Momentum of single-factor-model RESIDUALS rather than of raw
    # returns: resmom_L = sum(resid over [t-L, t-22]) / std(resid same span),
    # residuals from a rolling 252d OLS of the name against NIFTYBEES. Stripping
    # the market component is meant to remove the beta/industry tilt that makes
    # raw momentum crash on reversals.
    # Higher = better, so the raw value is used WITHOUT negation (unlike ID).
    # 0 = inert, so every prior POSITIONAL run reproduces byte-identically.
    # NOTE the join key: this table's PK is (symbol, DATE) — *not*
    # `indicator_date` as in stock_information_discreteness and stock_trend_ir.
    # Copying either of those joins verbatim yields a 0% match, all-NULL values,
    # neutralisation at the cross-sectional mean, and a factor that silently
    # does nothing. Coverage is logged at the first rebalance for exactly that
    # reason (the table also only starts 2013-01-10 — see the log line).
    resmom_w = float(run.get("pos_resmom_score_w") or 0.0)
    resmom_col = str(run.get("pos_resmom_col") or "252")
    if resmom_col not in ("252", "126"):
        raise ValueError(f"pos_resmom_col must be 252 or 126, got {resmom_col!r}")
    # H4 — INFORMATION DISCRETENESS (Da, Gurun & Warachka 2014), 2026-08-19.
    #   ID = sign(PRET) * (%neg - %pos) over the formation window.
    #   ID < 0 = continuous information (many small up-days)  -> momentum persists
    #   ID > 0 = discrete information (few large jumps)       -> momentum reverses
    # Applied as a SCORE PENALTY: score -= w * z(ID). Harness found the benefit
    # scales with CONCENTRATION (dCalmar +0.21 at N=10, +0.11 at N=25, +0.01 at
    # N=30) because one jump-driven name reversing is a far larger share of a
    # small book. 126d beats 252d. 0 = inert, so every prior POSITIONAL run
    # reproduces byte-identically.
    id_score_w = float(run.get("pos_id_score_w") or 0.0)
    id_lookback = int(run.get("pos_id_lookback") or 126)
    if id_lookback not in (126, 252):
        raise ValueError(f"pos_id_lookback must be 126 or 252, got {id_lookback}")
    # H3 — BARROSO & SANTA-CLARA (2015) VOLATILITY TARGETING, 2026-08-19.
    #   sigma_hat = stdev(last N DAILY returns of the held book) * sqrt(252)
    #   exposure  = min(max_lev, vol_target / sigma_hat)
    # The estimator is the whole point: an earlier test of this used SIX MONTHLY
    # observations (~30% standard error on the vol estimate) and scaled exposure
    # by noise, costing 0.15 Calmar purely through estimator error. Uses DAILY
    # returns of the actual book. None = inert.
    vol_target = (float(run["pos_vol_target_pct"])
                  if run.get("pos_vol_target_pct") is not None else None)
    vol_lb_days = int(run.get("pos_vol_lb_days") or 126)
    vol_max_lev = float(run.get("pos_vol_max_lev") or 1.0)
    # 2026-08-19 — pos_atr_max_pct has always driven BOTH the entry filter and
    # the daily exit guard, so their contributions were never separable. The
    # daily guard produces 56% of all exits, which is far too large a mechanism
    # to leave unattributed. Setting this false keeps the entry filter and drops
    # the daily exit. Default true = existing behaviour, so every prior run
    # reproduces byte-identically.
    atr_daily_exit = run.get("pos_atr_daily_exit")
    atr_daily_exit = True if atr_daily_exit is None else bool(atr_daily_exit)
    # 2026-08-19 — ASYMMETRIC ATR CEILING. Post-exit forensics on run #823 show
    # the ceiling is right on the median name (-4.18% excess over the next 126
    # sessions) but wrong on winners: positions sold while UP went on to beat the
    # universe by +4.81%, and the 31 sold while up >50% by +14.01%. A stock
    # accelerating upward expands its ATR exactly like one breaking down, and the
    # rule cannot tell them apart. This exempts a position from the daily ATR
    # exit while it is up more than N% on entry. None = no exemption = unchanged.
    atr_exempt_gain = (float(run["pos_atr_exempt_gain_pct"])
                       if run.get("pos_atr_exempt_gain_pct") is not None else None)
    # 2026-08-19 — MIDDLE-GROUND EXIT ARCHITECTURES. The binary daily ATR exit is
    # a pure risk/return dial (+5-10 CAGR, +3-8 MaxDD, Calmar flat). These four
    # try to keep the drawdown shield while giving back less of the right tail.
    # All default to the existing behaviour.
    #   A persistence: require N consecutive breach sessions before exiting
    #   B relative:    exit on ATR expanding vs its OWN norm AND price below
    #                  trend, so upside expansion is not punished like downside
    #   C trim:        sell a fraction on breach instead of the whole position
    #   D structure:   winners ignore ATR entirely, exit on an N-day low instead
    atr_persist_days = int(run.get("pos_atr_persist_days") or 1)
    atr_rel_mult = (float(run["pos_atr_rel_mult"])
                    if run.get("pos_atr_rel_mult") is not None else None)
    atr_trim_pct = float(run.get("pos_atr_trim_pct") or 100.0)
    struct_low_days = (int(run["pos_struct_low_days"])
                       if run.get("pos_struct_low_days") is not None else None)
    # any of these needs the daily close series even with sl_mode='none'
    # ---- 2026-09-09 CIRCUIT / RED-BAR EXPERIMENTS. Read from params, not from
    # backtest_runs columns, so no migration is needed and every pre-existing
    # run is byte-identical: all three are None/False unless explicitly set.
    #   pos_circuit_entry_max  int   block a NEW entry if the name had >= N
    #                                upper-circuit sessions in the prior 20
    #   pos_lower_circuit_exit bool  sell at next open after a lower-circuit day
    #   pos_redbar_ret_pct     float sell at next open after a session whose
    #   pos_redbar_vol_mult    float return <= X% on volume >= Y x its 20-day mean
    # asyncpg hands jsonb back as a STRING unless a codec is registered, so
    # dict() on it raises. Parse defensively - this must never be the reason a
    # run dies, and it silently was on #31677-31680.
    _pp = run.get("params") or {}
    if isinstance(_pp, str):
        import json as _json
        try:
            _pp = _json.loads(_pp)
        except Exception:
            _pp = {}
    _pp = dict(_pp) if isinstance(_pp, dict) else {}
    circuit_entry_max = _pp.get("pos_circuit_entry_max")
    circuit_entry_max = int(circuit_entry_max) if circuit_entry_max else None
    # 2026-09-24 -- ATR-guard averaging window, in sessions (self-inclusive).
    # None/absent = 20, the existing hardcoded behaviour, so every pre-existing
    # run reproduces byte-identically. Added to empirically confirm which
    # window size (20 vs the 21 accidentally deployed in paper_books.py's
    # atr_rel_breach()) is the one that actually produced the validated A5
    # numbers, before fixing the live/paper guard.
    atr_window_days = int(_pp.get("pos_atr_window_days") or 20)
    lower_circuit_exit = bool(_pp.get("pos_lower_circuit_exit"))
    # 2026-09-12 DETECTOR FIX. The 2026-09-09 study detected a circuit ONLY as
    # open == high == close with high > low. GREENPOWER's parabolic run printed
    # 47 FROZEN bars (high == low) against 13 of that shape, so the original
    # test measured almost nothing and its null result says the detector was
    # wrong, not that the hypothesis is.
    #   pos_circuit_mode  'pattern' (old, default) | 'frozen' | 'any'
    #   pos_circuit_window   int, lookback sessions for the entry gate (20)
    #   pos_lower_circuit_exit_mode
    #       'next_open'      sell at the next open (old; optimistic - a stock
    #                        locked down today is often locked down tomorrow
    #                        with no bid)
    #       'next_tradeable' hold until the name is no longer locked down, then
    #                        sell at the next open. Slower, and honest.
    circuit_mode = str(_pp.get("pos_circuit_mode") or "pattern").lower()
    circuit_window = int(_pp.get("pos_circuit_window") or 20)
    lower_exit_mode = str(_pp.get("pos_lower_circuit_exit_mode")
                          or "next_open").lower()
    # 2026-12-03 EXIT LOCK (PASHUPATI). pos_exit_lock_mode='defer': a sell cannot
    # fill on a lower-locked session (high == low and close <= prev close less
    # pos_exit_lock_pct%); it fills at the first later unlocked open. Absent = inert.
    exit_lock = str(_pp.get("pos_exit_lock_mode") or "").lower() == "defer"
    _elp = _pp.get("pos_exit_lock_pct")
    exit_lock_pct = float(_elp) if _elp is not None else 2.0
    # 2026-12-03 TWO-SIDED IMPACT (pos_impact_coef) and EARLY EXIT
    # (pos_early_exit_days + pos_early_exit_ret_pct). Absent/None = inert.
    _v = _pp.get("pos_impact_coef")
    impact_coef = float(_v) if _v is not None else None
    _v = _pp.get("pos_early_exit_days")
    early_days = int(_v) if _v is not None else None
    _v = _pp.get("pos_early_exit_ret_pct")
    early_ret = float(_v) if _v is not None else None
    early_on = early_days is not None and early_ret is not None
    # 2026-12-16 DD4 OPT-IN (all inert by default):
    #  pos_early_exit_continuous: test the early-exit stop on EVERY session
    #    1..early_days after the entry fill (not only on session early_days).
    #  pos_early_doa_days + pos_early_doa_ret_pct: one-shot "dead on arrival"
    #    check on the close of session doa_days (exit next open if close <=
    #    ee_px*(1+doa_ret/100)).
    #  pos_max_per_sector: hard count cap per symbols_meta.sector among
    #    holdings + same-day adds (NULL sector exempt).
    early_cont = bool(_pp.get("pos_early_exit_continuous"))
    _v = _pp.get("pos_early_doa_days")
    doa_days = int(_v) if _v is not None else None
    _v = _pp.get("pos_early_doa_ret_pct")
    doa_ret = float(_v) if _v is not None else None
    doa_on = doa_days is not None and doa_ret is not None
    _v = _pp.get("pos_max_per_sector")
    max_per_sector_n = int(_v) if _v is not None else None
    dd4_stats = {"ee_cont": 0, "doa": 0, "sec_skip": 0}
    # 2026-12-15 VOL-ESTIMATOR MODE for H3 vol targeting (pos_vol_mode) and
    # BLOWOFF TRIM (pos_blowoff_ext_x + pos_blowoff_trim_pct). Absent = inert.
    vol_mode = str(_pp.get("pos_vol_mode") or "total").lower()
    _v = _pp.get("pos_blowoff_ext_x")
    blowoff_ext = float(_v) if _v is not None else None
    _v = _pp.get("pos_blowoff_trim_pct")
    blowoff_trim_pct = float(_v) if _v is not None else 50.0
    # 2026-12-15 R2 OPT-IN MECHANISMS. Every one is None/False when absent, and
    # every code path below is gated on that, so prior runs are byte-identical.
    # (1) DAILY ASYMMETRIC VOLATILITY BRAKE (needs pos_vol_target_pct).
    _v = _pp.get("pos_daily_vol_brake_mult")
    vbrake_mult = float(_v) if _v is not None else None
    _v = _pp.get("pos_daily_vol_brake_lb")
    vbrake_lb = int(_v) if _v is not None else 10
    _v = _pp.get("pos_daily_vol_brake_min_cut")
    vbrake_min_cut = float(_v) if _v is not None else 0.12
    _v = _pp.get("pos_daily_vol_brake_cd")
    vbrake_cd = int(_v) if _v is not None else 3
    # (2) ATR-FLOOR on inverse-vol sizing + RANK TILT (size_mode='inverse_vol').
    _v = _pp.get("pos_inv_vol_floor_atr")
    inv_vol_floor_atr = float(_v) if _v is not None else None
    _v = _pp.get("pos_rank_tilt")
    rank_tilt = float(_v) if _v is not None else None
    # (3) ASYMMETRIC RANK BUFFER + WINNER SHIELD (rebalance RANK_DROP test).
    _v = _pp.get("pos_loser_buffer_n")
    loser_buffer_n = int(_v) if _v is not None else None
    _v = _pp.get("pos_winner_buffer_n")
    winner_buffer_n = int(_v) if _v is not None else None
    _v = _pp.get("pos_winner_shield_gain_pct")
    winner_shield_gain = float(_v) if _v is not None else None
    # (4) PROBE ENTRY + DAY-N WINNER PYRAMID.
    _v = _pp.get("pos_probe_frac")
    probe_frac = float(_v) if _v is not None else None
    _v = _pp.get("pos_pyramid_days")
    pyr_days = int(_v) if _v is not None else 5
    _v = _pp.get("pos_pyramid_ret_pct")
    pyr_ret = float(_v) if _v is not None else 4.0
    _v = _pp.get("pos_pyramid_add_mult")
    pyr_add_mult = float(_v) if _v is not None else 0.50
    # (5) DIRECTIONAL BREADTH-SMILE (needs pos_b200_mid_cut).
    b200_dir_only = bool(_pp.get("pos_b200_dir_only"))
    _v = _pp.get("pos_b200_rise_cut")
    b200_rise_cut = float(_v) if _v is not None else 0.85
    # 2026-12-15 R5 OPT-IN MECHANISMS. All None/False when absent -> inert.
    # (A) calendar-day cash accrual, defensive ETF cash sleeve, curve dump.
    cash_cal_days = bool(_pp.get("pos_cash_cal_days"))
    cash_sleeve = _pp.get("pos_cash_sleeve") or None
    if cash_sleeve is not None:
        cash_sleeve = str(cash_sleeve).lower()
        if cash_sleeve not in ("gold8", "gold10", "allw", "allw_agg",
                               "allw_def", "allw_bal", "allw_trend",
                               "allw_df_bal", "allw_df_def", "gold_df"):
            raise ValueError(f"unknown pos_cash_sleeve {cash_sleeve!r}")
    save_curve = _pp.get("pos_save_curve") or None
    # 2026-12-16 DIAG (opt-in, inert by default): pos_save_diag = path prefix.
    # Dumps daily [date, mtm, invested_mv, n_hold] + per-rebalance gate funnel.
    save_diag = _pp.get("pos_save_diag") or None
    diag_daily: list = []
    diag_ev: list = []
    # 2026-12-16 OUTBOX OPT-IN MECHANISMS. All None/False/0 when absent -> inert.
    #  (a) pos_size_mode='vantharp_low' (column or params): weight ~ 1/risk_pct,
    #      risk_pct = clamp((close_t - min(low over pos_vt_low_days ending t))/close_t,
    #      3%, 20%); fallback clamp(atr_pct*2.5/100). Normalised like inverse_vol.
    #  (b) pos_stage2_backfill: Stage-2 rejects among the top_n candidates are
    #      replaced by the next Stage-2-passing names from ranks top_n+1..buffer_n.
    #  (c) pos_rank_mode='clenow_pead_hyb': outbox hybrid cross-sectional ranker.
    #  (d) pos_low_trail_days=N: after >= pos_low_trail_min_hold sessions held,
    #      exit at next open if close_t < min(low over the N sessions before t).
    _v = _pp.get("pos_vt_low_days")
    vt_low_days = int(_v) if _v is not None else 10
    stage2_backfill = bool(_pp.get("pos_stage2_backfill"))
    rank_mode = _pp.get("pos_rank_mode") or None
    if rank_mode is not None:
        rank_mode = str(rank_mode).lower()
        if rank_mode not in ("clenow_pead_hyb",):
            raise ValueError(f"unknown pos_rank_mode {rank_mode!r}")
    _v = _pp.get("pos_low_trail_days")
    low_trail_days = int(_v) if _v else 0
    _v = _pp.get("pos_low_trail_min_hold")
    low_trail_min_hold = int(_v) if _v is not None else 10
    ob_stats = {"bf": 0, "lt": 0, "vt_fb": 0, "vt_n": 0}
    # (B) own-curve EMA gate + holdings-breadth gate (rebalance exposure).
    _v = _pp.get("pos_own_ema_days")
    own_ema_days = int(_v) if _v is not None else None
    _v = _pp.get("pos_own_ema_cut")
    own_ema_cut = float(_v) if _v is not None else 0.50
    _v = _pp.get("pos_hold_breadth_min")
    hold_breadth_min = float(_v) if _v is not None else None
    _v = _pp.get("pos_hold_breadth_cut")
    hold_breadth_cut = float(_v) if _v is not None else 0.50
    # (C) second-stage winner pyramid (needs pos_probe_frac).
    _v = _pp.get("pos_pyramid2_days")
    pyr2_days = int(_v) if _v is not None else None
    _v = _pp.get("pos_pyramid2_ret_pct")
    pyr2_ret = float(_v) if _v is not None else 10.0
    _v = _pp.get("pos_pyramid2_add_mult")
    pyr2_add_mult = float(_v) if _v is not None else 0.35
    # 2026-12-15 R6 OPT-IN MECHANISMS. All None/False when absent -> inert.
    # (1) CPPI-LITE drawdown-cushion vol target (needs pos_vol_target_pct).
    _v = _pp.get("pos_cppi_floor_dd")
    cppi_floor_dd = float(_v) if _v is not None else None
    _v = _pp.get("pos_cppi_min_scale")
    cppi_min_scale = float(_v) if _v is not None else 0.35
    cppi_peak = [0.0]
    # (2) Minervini stage-2 entry gates (NEW buys only).
    entry_above_sma50 = bool(_pp.get("pos_entry_above_sma50"))
    entry_above_ema21 = bool(_pp.get("pos_entry_above_ema21"))
    # (3) holdings pairwise-correlation crash brake.
    _v = _pp.get("pos_corr_brake_thresh")
    corr_brake_thresh = float(_v) if _v is not None else None
    _v = _pp.get("pos_corr_brake_cut")
    corr_brake_cut = float(_v) if _v is not None else 0.55
    # 2026-12-15 R7 OPT-IN MECHANISMS. All None/False when absent -> inert.
    # (1) downside-fast sleeves: see _DF_SLEEVES / _sleeve_df.
    # (2) portfolio joint downside-vol guard on the ETF sleeve weights (pct).
    _v = _pp.get("pos_port_dvol_cap")
    port_dvol_cap = float(_v) if _v is not None else None
    port_rets: list = []       # daily total MtM returns (pos_port_dvol_cap)
    # (3) leverage (>1.0 exposure) only when no defensive regime brake fired.
    lev_calm_only = bool(_pp.get("pos_lev_calm_only"))
    # daily MtM equity is needed by any of these
    need_mtm = bool(cash_sleeve or save_curve or save_diag or own_ema_days
                    or cppi_floor_dd is not None or port_dvol_cap is not None)
    imp_stats ={"rupees": 0.0, "buy": [], "sell": [], "nodata": 0}
    # 2026-09-13 UNDERWATER CONDITION. The v2 circuit study measured WHY the
    # lower-circuit exit loses: 4 of 5 detectors cut positions that were on
    # average +3% to +6% -- a held winner having one bad day. It is a
    # winner-cutter, not a loss-stopper. This makes both the circuit exit and
    # the red-volume-bar exit fire ONLY when the position is below its entry,
    # which targets that mechanism instead of re-sweeping thresholds.
    circuit_exit_only_if_down = bool(_pp.get("pos_circuit_exit_only_if_down"))
    #   pos_max_extension_x  float  block a NEW entry when close / SMA200 at the
    #                              signal date is at or above this multiple.
    # Measured on #31681: the edge INVERTS above ~2.5x. Below it more extension
    # is better (2.0-2.5x is the single best bucket, +10.62% mean, n=70); at
    # 2.5-3.0x it turns -4.02% and at 3.0-4.0x -12.11% with a 12.5% win rate.
    # A5's ATR ceiling cannot see this: atr_pct is a smoothed ABSOLUTE range over
    # a compounding price, so a parabolic name prints a FALLING atr_pct (GREENPOWER
    # 4.23% -> 3.38% while going up 4.4x) and passes the <=5% filter with room.
    max_extension = _pp.get("pos_max_extension_x")
    max_extension = float(max_extension) if max_extension else None
    # 2026-11-06 RUNUP-CAP (claude/2026-11-06-RUNUP-CAP-preregistration.md):
    # block a NEW entry whose 1-month return (stock_indicators.pct_chg_1m) is
    # above this percent. Same placement as the extension gate. None = inert.
    max_runup_1m = _pp.get("pos_max_runup_1m_pct")
    # 2026-11-11 LARGE-CAP universe (Kamal: "A5 on Nifty 100 only"). Point-in-time
    # proxy: keep only the top-N symbols by 1-month average turnover on each
    # ranking day (index_membership is a current snapshot, so it would add
    # survivorship bias). None = inert, prior runs reproduce byte-identically.
    top_turnover_n = _pp.get("pos_top_turnover_n")
    top_turnover_n = int(top_turnover_n) if top_turnover_n else None
    # 2026-11-11 MULTIBAGGER round: exclude the top-N by turnover (small/mid only),
    # and a point-in-time quarterly YoY growth gate (a5_growth_pit). None = inert.
    excl_top_n = int(_pp.get("pos_exclude_top_turnover_n") or 0) or None
    g_rev = _pp.get("pos_growth_rev_min"); g_np = _pp.get("pos_growth_np_min")
    max_runup_1m = float(max_runup_1m) if max_runup_1m else None
    # 2026-11-21 MOMENTUM-MASTERS gates (claude/2026-11-21-MOMENTUM-MASTERS-GATES-
    # preregistration.md). All None = inert; prior runs reproduce byte-identically.
    #   G1 pos_gate_trend_template  SMA50>SMA150>SMA200, close>=1.30x52wL, >=0.75x52wH
    #   G2 pos_gate_rs_newhigh      RS line (close / NIFTYBEES) at 63-session high in last 5
    #   G3 pos_gate_tightening      10-session range < range of the 20 sessions before
    #   G4 pos_gate_updown_vol      50-session up-vol / down-vol >= 1.0
    #   G5 pos_gate_vol_dryup       10-session avg vol < 50-session avg vol
    #   D  pos_dist_days_mode       'resize' (new-entry gross x0.60 while ON) | 'block'
    # G gates block NEW entries only (same placement as the extension gate); the next
    # buyable name fills the slot. Names with too little history PASS. NIFTY close =
    # NIFTYBEES (no index series in market_data); NIFTY volume = summed volume of the
    # NIFTY50 index_membership constituents present on both days (pre-registered).
    mm_g = {k: bool(_pp.get(k)) for k in ("pos_gate_trend_template", "pos_gate_rs_newhigh",
            "pos_gate_tightening", "pos_gate_updown_vol", "pos_gate_vol_dryup")}
    mm_any_g = any(mm_g.values())
    mm_dist_mode = (str(_pp.get("pos_dist_days_mode") or "").lower() or None)
    # 2026-11-24 JR50 (OHM Pro market rule on A5): no NEW buys on a rebalance
    # day when JUNIORBEES close < SMA50 of its closes (both up to that day).
    jr50_block = bool(_pp.get("pos_jr50_block") or False)
    # 2026-12-08 A5 + new-A5 safety parts (lab only). Off unless set.
    absmom_gate = bool(_pp.get("pos_absmom_gate") or False)          # new buys need 1y > 6% and 6m > 3%
    trail_nx = float(_pp.get("pos_trail_nx_pct") or 0.0) or None     # close <= peak close*(1-x%) -> sell next open
    jr50_off: dict = {}
    if jr50_block:
        _jc = [(r["d"], float(r["close"])) for r in await pool.fetch(
            "SELECT time::date AS d, close FROM ohlcv_data WHERE symbol='JUNIORBEES' "
            "AND time::date <= $1 ORDER BY time", end_date)]
        for _k in range(49, len(_jc)):
            _m = sum(x[1] for x in _jc[_k - 49:_k + 1]) / 50.0
            jr50_off[_jc[_k][0]] = _jc[_k][1] < _m
    mm_nifty: dict = {}
    mm_dist: dict = {}
    mm_ready = [False]

    async def _mm_prep():
        if mm_ready[0]:
            return
        mm_ready[0] = True
        for r in await pool.fetch(
                "SELECT time::date AS d, close FROM ohlcv_data WHERE symbol='NIFTYBEES' "
                "AND time::date <= $1 ORDER BY time", end_date):
            mm_nifty[r["d"]] = float(r["close"])
        if not mm_dist_mode:
            return
        vol: dict = {}
        for r in await pool.fetch(
                "SELECT o.symbol, o.time::date AS d, o.volume AS v FROM ohlcv_data o "
                "JOIN index_membership m ON m.symbol=o.symbol AND m.index_name='NIFTY50' "
                "WHERE o.time::date <= $1", end_date):
            vol.setdefault(r["d"], {})[r["symbol"]] = float(r["v"] or 0)
        ds = sorted(mm_nifty)
        c = [mm_nifty[d] for d in ds]
        on = False; dist = []; day1 = None
        for t in range(1, len(ds)):
            a, b = vol.get(ds[t], {}), vol.get(ds[t - 1], {})
            com = a.keys() & b.keys()
            hv = sum(a[k] for k in com) > sum(b[k] for k in com)
            r_ = c[t] / c[t - 1] - 1
            if r_ <= -0.002 and hv:
                dist.append(t)
            if not on and sum(1 for x in dist if x > t - 25) >= 5:
                on = True; day1 = None
            elif on:
                lo = min(c[max(0, t - 24):t + 1])
                if c[t] <= lo:
                    day1 = None
                elif day1 is None and r_ > 0:
                    day1 = t
                if day1 is not None and t - day1 + 1 >= 4 and r_ >= 0.0125 and hv:
                    on = False; dist = []; day1 = None
            mm_dist[ds[t]] = on
        try:
            with open(f"/tmp/mmd_{run_id}.csv", "w") as _f:
                for d in ds[1:]:
                    _f.write(f"{d},{int(mm_dist[d])}\n")
        except Exception:
            pass

    async def _mm_gate(syms, day):
        """Return the subset of syms passing every switched-on G gate."""
        from datetime import timedelta as _mtd
        await _mm_prep()
        hist: dict = {}
        for r in await pool.fetch(
                "SELECT symbol, time::date AS d, high, low, close, volume FROM ohlcv_data "
                "WHERE symbol = ANY($1) AND time::date BETWEEN $2 AND $3 ORDER BY symbol, time",
                syms, day - _mtd(days=270), day):
            hist.setdefault(r["symbol"], []).append(
                (r["d"], float(r["high"] or 0), float(r["low"] or 0),
                 float(r["close"] or 0), float(r["volume"] or 0)))
        si = {}
        if mm_g["pos_gate_trend_template"]:
            si = {r["symbol"]: r for r in await pool.fetch(
                "SELECT symbol, close, sma_50, sma_200, price_52w_high, price_52w_low "
                "FROM stock_indicators WHERE indicator_date=$1 AND symbol = ANY($2)", day, syms)}
        out = []
        for x in syms:
            h = hist.get(x, [])
            D = [q[0] for q in h]; H = [q[1] for q in h]; L = [q[2] for q in h]
            C = [q[3] for q in h]; V = [q[4] for q in h]
            ok = True
            if ok and mm_g["pos_gate_trend_template"] and len(C) >= 150 and x in si:
                z = si[x]
                if None not in (z["sma_50"], z["sma_200"], z["price_52w_high"], z["price_52w_low"]):
                    s150 = sum(C[-150:]) / 150.0; cl = float(z["close"])
                    ok = (float(z["sma_50"]) > s150 > float(z["sma_200"])
                          and cl >= 1.30 * float(z["price_52w_low"])
                          and cl >= 0.75 * float(z["price_52w_high"]))
            if ok and mm_g["pos_gate_rs_newhigh"] and len(C) >= 67:
                rs = [C[k] / mm_nifty[D[k]] if mm_nifty.get(D[k]) else None for k in range(len(C))]
                hit = False
                for k in range(len(rs) - 5, len(rs)):
                    w = [y for y in rs[k - 62:k + 1] if y is not None]
                    if rs[k] is not None and w and rs[k] >= max(w):
                        hit = True; break
                ok = hit
            if ok and mm_g["pos_gate_tightening"] and len(C) >= 30:
                ok = (max(H[-10:]) - min(L[-10:])) < (max(H[-30:-10]) - min(L[-30:-10]))
            if ok and mm_g["pos_gate_updown_vol"] and len(C) >= 51:
                up = sum(V[k] for k in range(len(C) - 50, len(C)) if C[k] > C[k - 1])
                dn = sum(V[k] for k in range(len(C) - 50, len(C)) if C[k] < C[k - 1])
                ok = dn == 0 or up / dn >= 1.0
            if ok and mm_g["pos_gate_vol_dryup"] and len(C) >= 50:
                ok = sum(V[-10:]) / 10.0 < sum(V[-50:]) / 50.0
            if ok:
                out.append(x)
        return out
    #   pos_ext_mode  where the extension gate is applied. Default 'buy'.
    ext_mode = (_pp.get("pos_ext_mode") or "buy").lower()
    redbar_ret = _pp.get("pos_redbar_ret_pct")
    redbar_ret = float(redbar_ret) if redbar_ret is not None else None
    redbar_vol = float(_pp.get("pos_redbar_vol_mult") or 0) or None
    bars: dict = {}       # sym -> {date: (o,h,l,c,v)} lazy, only when needed

    # 2026-09-22 LOSS-SWAP (Kamal's proposal, discussed before testing). At
    # each rebalance, force out the single WORST-LOSING currently-held
    # position (by unrealized %, vs its own entry) even if it otherwise
    # survived rank/buffer -- but only if that worst position is actually
    # underwater. Its freed slot is refilled by the ordinary BUY-into-free-
    # slots step (next unheld name in `want`), so no separate buy path is
    # needed. None/False = inert, every prior run reproduces byte-identical.
    loser_swap = bool(_pp.get("pos_loser_swap"))
    need_series = (vol_target is not None or atr_exempt_gain is not None
                   or atr_rel_mult is not None or struct_low_days is not None
                   or loser_swap)
    # 2026-08-18 drawdown-reduction program (all opt-in / inert by default):
    #   A sector cap · B inverse-vol sizing · C factor-breadth scaling ·
    #   E2 relative-strength exit · E3 cash buffer.  (D = N/buffer, params only.)
    max_sector_pct = (float(run["pos_max_sector_pct"])
                      if run.get("pos_max_sector_pct") is not None else None)
    size_mode = str(run.get("pos_size_mode") or "equal")
    if size_mode not in ("equal", "inverse_vol", "vantharp_low"):
        raise ValueError(f"unknown pos_size_mode {size_mode!r}")
    breadth_scaling = bool(run.get("pos_breadth_scaling"))
    rs_exit_pct = (float(run["pos_rs_exit_pct"])
                   if run.get("pos_rs_exit_pct") is not None else None)
    cash_buffer_pct = float(run.get("pos_cash_buffer_pct") or 0.0)
    # ---- EXPOSURE TARGETING (2026-08-29) ----------------------------------
    # Diagnosed defect: this engine only ever fills EMPTY slots, so gross
    # exposure is a free variable. Positions are never re-sized as equity
    # compounds, and the breadth band scales NEW BUYS only -- it never trims
    # what is already held. Measured across the 21 rebalance phases: invested%
    # drifted 41%-105%, and invested% entering 2020-02 correlates -0.79 with
    # the COVID drawdown. A5's 16.9% headline drawdown was earned ~50-69%
    # invested, which nobody chose.
    # When set, the book is re-sized to base_capital (= running equity x the
    # exposure multiplier already computed above) at each rebalance, trimming
    # or topping up ACROSS EXISTING HOLDINGS. None = inert; with it unset the
    # trade sequence is byte-identical to before.
    target_exposure = (float(run["pos_target_exposure_pct"])
                       if run.get("pos_target_exposure_pct") is not None else None)
    # deadband, so a 1% drift does not churn the whole book every cycle
    exposure_tol = float(run.get("pos_exposure_tol_pct") or 5.0) / 100.0
    # Restrict TOP-UPS to holdings currently inside this rank. None = top up
    # every holding pro-rata (the original behaviour). Set to e.g. 10/15/30 to
    # reinforce only the leaders and let laggards drift down in weight instead
    # of being averaged up. Trims stay pro-rata across the whole book.
    topup_rank_max = (int(run["pos_topup_rank_max"])
                      if run.get("pos_topup_rank_max") is not None else None)
    # Counterpart to topup_rank_max: take TRIMS from the weakest holdings first
    # (rank position >= this) instead of pro-rata across the book. If the
    # laggards cannot absorb the whole reduction the remainder falls back to
    # pro-rata over everything, so the exposure target is always met.
    trim_rank_min = (int(run["pos_trim_rank_min"])
                     if run.get("pos_trim_rank_min") is not None else None)
    # ---- DEFERRED ENTRY-TECHNIQUE FILL (2026-08-29) ---------------------
    # Instead of buying every selected name at the next open, wait inside the
    # rebalance window for screen_gpt.py's entry technique to trigger: a
    # HH_HL / INSIDE_BAR / PIN_BAR / TREND_BAR bar, then a STOP-BUY above that
    # bar's high (stock_entry_patterns.entry_lvl). A name whose trigger never
    # fires simply is not bought and its slot stays empty for the cycle.
    # NOTE the patterns themselves are common (60% of all bars print one), so
    # the selectivity comes almost entirely from the breakout level, not the
    # pattern. None = inert.
    # Read from the DB column if present, else from params. The API's RunCreate
    # never exposed these two columns (the 2026-08-29 runs were inserted
    # directly), and the INSERT is 140+ positional parameters -- adding columns
    # there to run one experiment is a far bigger risk than reading params,
    # which is how every other opt-in knob here already works.
    entry_pattern = run.get("pos_entry_pattern") or _pp.get("pos_entry_pattern")
    entry_pattern = str(entry_pattern).strip() if entry_pattern else None
    entry_wait_days = int(run.get("pos_entry_wait_days")
                          or _pp.get("pos_entry_wait_days") or 0) or None
    # BACKFILL (2026-09-11, Kamal's proposal). When a deferred entry expires
    # without triggering, pull the NEXT-RANKED buyable name out of the buffer
    # and queue it under the SAME rule (it must clear its own previous-day
    # high, with a fresh window), walking down the buffer until one takes.
    #
    # Why this matters more than the wait window: without it, an unfilled name
    # leaves its slot in CASH, and that under-investment is where ~2/3 of the
    # measured drawdown benefit came from. Backfill keeps the book fully
    # invested, so the test becomes a clean question about SELECTION -- does
    # waiting for a breakout pick better names? -- with no exposure confound.
    # The cost is real and is what the test measures: a top-30 name that dipped
    # gets replaced by a rank-31+ name that broke out, weaker by construction.
    entry_backfill = bool(_pp.get("pos_entry_backfill") or False)
    # ---- TRIGGER-FILL REALISM (2026-09-17) ---------------------------------
    # This engine has always assumed a rebalance buy fills at the next open,
    # unconditionally. Live A5 does not work that way. It rests a Dhan forever
    # order whose trigger sits pos_trigger_fill_pct % BELOW the signal-day
    # close, and the broker fires it only when the session's price range
    # TOUCHES that trigger. A name that gaps up and never trades back down is
    # never bought at all.
    #
    # Pinned live on 2026-09-17 (plan #29, 27 orders, trigger = ref x 0.998):
    #   SETL    trig 421.70  low 401.45  ->  fired at the open, filled 406.50
    #   MBAPL   trig 159.50  low 158.86  ->  fired, filled 159.89
    #   TFCILTD trig 138.53  low 138.45  ->  fired LATE in the session, 138.59
    #   GLAND   trig 2806.8  low 2820.1  ->  never touched, never bought
    #   SYRMA   trig 1508.9  low 1513.5  ->  never touched, never bought
    # 25 of 27 filled. The two misses both gapped up and ran (+4.7%, +9.6%),
    # so the rule selects adversely against exactly the names momentum wants.
    #
    # pos_trigger_carry_days > 0 keeps the unfilled order resting for that many
    # further sessions instead of abandoning the name after one.
    #
    # None = inert: every prior run reproduces byte-identically.
    trig_pct = _pp.get("pos_trigger_fill_pct")
    trig_pct = float(trig_pct) if trig_pct is not None else None
    trig_carry = int(_pp.get("pos_trigger_carry_days") or 0)
    # RESEARCH (2026-09-30, Kamal). Anchor the trigger to the signal-day
    # HIGH instead of the close. "high" = exact prior-day high, no offset
    # applied on top (pos_trigger_fill_pct still controls the % haircut off
    # that anchor if non-zero). "close" (default) = unchanged behavior.
    trig_basis = (_pp.get("pos_trigger_basis") or "close").lower()
    # REALLOCATE A MISSED SLOT (2026-09-17). When the resting order never fires,
    # the slot otherwise sits in CASH for the whole 21-session cycle. With this
    # on, walk DOWN the buffer to the next-ranked buyable name and try it under
    # the same trigger rule, inheriting the missed name's allocation.
    #
    # The trade being measured: a top-30 name that gapped away is replaced by a
    # rank-31+ name, weaker by construction, but the book stays invested. The
    # 2026-09-11 deferred-entry work found that leaving the slot in cash was
    # where ~2/3 of that family's drawdown benefit came from -- i.e. most of a
    # "missed fill" effect is exposure, not selection. This separates them.
    trig_backfill = bool(_pp.get("pos_trigger_backfill") or False)
    # 2026-11-21 BREAKOUT-FILL (claude/2026-11-21-BREAKOUT-FILL-MAXHOLD-B20-preregistration.md).
    # 'breakout' = live forever-order semantics with trigger ABOVE the market: fires when
    # price rises to the trigger, limit = trigger x 1.01 (a5_exec SLIP_CAP). None = old model.
    brk_mode = (str(_pp.get("pos_trigger_mode") or "").lower() or None)
    brk_lim = 1.01
    brk_log: list = []

    def _brk_rec(t):
        try:
            with open(f"/tmp/brk_{run_id}.csv", "a") as _f:
                _f.write(f"{t[0]},{t[1]},{t[2]:.4f}\n")
        except Exception:
            pass
    # MAXHOLD: force-sell a holding held >= N sessions at a rebalance; block re-buy K sessions.
    max_hold = int(_pp.get("pos_max_hold_sessions") or 0) or None
    reentry_cool = int(_pp.get("pos_reentry_cooldown") or 0) or None
    mh_cool: dict = {}
    # B20: trigger reference = highest high of the last N sessions (incl. signal day).
    trig_ref_days = int(_pp.get("pos_trigger_ref_days") or 0) or None
    buy_delay_days = int(_pp.get("pos_buy_delay_days") or 0)
    buy_delay_ref = str(_pp.get("pos_buy_delay_ref") or "signal").lower()
    _dp_ov = _pp.get("pos_dp_charge_override")
    dp_charge_override = float(_dp_ov) if _dp_ov is not None else None
    qty0_backfill = bool(_pp.get("pos_qty0_backfill") or False)
    cost_stats = {
        "qty0_skips": 0, "qty0_backfills": 0,
        "qty0_by_yr": {}, "buys_by_yr": {}, "sells_by_yr": {},
        "dp_by_yr": {}, "charges_by_yr": {}, "slip_by_yr": {},
        "buy_vals_by_yr": {}, "orders_by_day": {},
    }
    # 2026-11-26 OHM-Pro lesson 1: skip a NEW buy whose stop (signal-day low) is more
    # than N% below the trigger (signal-day high), i.e. (high-low)/high > N%. None = inert.
    max_bar_range = _pp.get("pos_max_bar_range_pct")
    max_bar_range = float(max_bar_range) if max_bar_range else None
    # 2026-11-26 OHM-Pro lesson 2: C+A earnings gate. Block a NEW buy when latest-quarter
    # NP YoY (qg) or TTM NP YoY (ag) is known and < N. Missing passes. PIT from a5_ca_pit
    # (filings broadcast strictly before the signal day, <=185 days stale). None = inert.
    ca_min = _pp.get("pos_ca_min")
    ca_min = float(ca_min) if ca_min is not None else None
    recover_topup = bool(_pp.get("pos_b200_recover_topup") or False)
    daily_resize = bool(_pp.get("pos_b200_daily_resize") or False)
    rs_prev_in = [None]
    rt_prev_inband = [False]
    rt_events = []
    # CONSERVATIVE FILL PRICE (2026-09-18). _trigger_fill() books a fill at
    # EXACTLY the trigger whenever the session opens above it and later trades
    # down through it -- ~75% of all fills, and on those it books an average
    # 0.92% below that session's open. Live evidence from plan #29 says a real
    # fill lands slightly WORSE than the trigger:
    #     MBAPL +0.24%, ANANDRATHI +0.22%, AKUMS +0.08%,
    #     TFCILTD +0.04%, RADICO +0.005%   (n=5, median ~0.08%)
    # This adds a haircut, in percent, to trigger fills ONLY. Gap-through fills
    # (open <= trigger) already fill at the open and are left alone -- SETL
    # matched its open to the paisa. 0 / None = the optimistic assumption.
    trig_slip = float(_pp.get("pos_trigger_fill_slip_pct") or 0.0)
    # GAP-UP CHASE (2026-09-18). A miss means the order never touched
    # its trigger in any session checked. If enabled, chase it anyway ON
    # THE EXECUTION SESSION ONLY, provided that session confirms strength
    # by closing above the PRIOR session's high (the signal day's high).
    # Books the fill at the execution session's open. This is a hindsight
    # rule (uses that session's own close) -- an upper-bound research
    # test, not directly live-tradeable as written. False = inert.
    gapchase = bool(_pp.get("pos_gapchase_prevhigh") or False)
    # LIVE-EXECUTABLE VARIANT (2026-09-21). The hindsight version above
    # decides using the execution session's OWN close, which cannot be
    # known at that session's open -- not tradeable as specified. This
    # variant instead fills at the FOLLOWING session's open, so the
    # decision (today closed above prior-day high) is fully known before
    # the order is placed. Only meaningful when gapchase is also True.
    gapchase_next = bool(_pp.get("pos_gapchase_nextday") or False)
    trig_stats = {"filled": 0, "missed": 0, "late": 0, "backfilled": 0}
    sector_of: dict = {}
    if max_sector_pct or max_per_sector_n:
        sector_of = {r["symbol"]: r["sector"] for r in await pool.fetch(
            "SELECT symbol, sector FROM symbols_meta WHERE sector IS NOT NULL")}
        logger.info("run %s: sector cap %.0f%% (%d symbols classified)",
                    run_id, max_sector_pct, len(sector_of))
    # Opt-in compounding, reusing the existing shared columns so it means the
    # same thing here as in every other engine.
    compounding = bool(run.get("compounding_enabled"))
    comp_floor = float(run.get("compounding_min_capital") or capital)
    comp_ceiling = (float(run["compounding_max_capital"])
                    if run.get("compounding_max_capital") is not None else None)
    # 2026-09-08 Periodic capital contributions. None/0 = inert.
    # The deposit joins the sizing base on its due session and is deployed at
    # the next rebalance; until then it sits as idle cash and earns
    # pos_cash_annual_pct, exactly like any other uninvested rupee.
    contrib_amount = float(run.get("contrib_amount") or 0.0)
    contrib_freq = (str(run.get("contrib_freq") or "")).upper()
    _CONTRIB_MONTHS = {"MONTHLY": 1, "QUARTERLY": 3, "HALFYEARLY": 6, "YEARLY": 12}
    contrib_step = _CONTRIB_MONTHS.get(contrib_freq, 0)
    if contrib_amount <= 0 or contrib_step == 0:
        contrib_amount, contrib_step = 0.0, 0
    contrib_total = [0.0]
    contrib_events = []          # (date, amount) - the actual cashflow tape
    _contrib_due = None          # next due date, set on the first session

    rebalance_days = int(run.get("pos_rebalance_days") or 21)
    # 2026-08-31 TRANCHES: calendar phase offset in sessions. 0/None = inert,
    # every prior run reproduces byte-identically. Set by engine.py when a
    # run declares pos_tranches>1 so each sub-book rebalances on its own
    # staggered grid (validated in /root/rsx/vsim.py + fp before porting).
    phase_days = int(run.get("pos_phase_days") or 0) % rebalance_days
    rebal_avoid_days = (int(run["pos_rebal_avoid_days"])
                        if run.get("pos_rebal_avoid_days") is not None else None)
    exit_check_days = (int(run["pos_exit_check_days"])
                       if run.get("pos_exit_check_days") else None)
    rank_persist = (int(run["pos_rank_persist_days"])
                    if run.get("pos_rank_persist_days") else None)
    top_n = int(run.get("pos_top_n") or 10)
    buffer_n = max(int(run.get("pos_buffer_n") or 20), top_n)
    min_turnover = float(run.get("pos_min_turnover_cr") or 5.0)
    # ---- HYP F: CORRELATION-CLUSTER CAP (2026-09-22, sector-construction
    # research). See _build_cluster_maps for the full rationale. Carried in
    # params only (no backtest_runs columns, no migration), same pattern as
    # the other 2026-09 opt-in levers. None = inert, every prior run
    # reproduces byte-identically.
    max_cluster_pct = _pp.get("pos_max_cluster_pct")
    max_cluster_pct = float(max_cluster_pct) if max_cluster_pct else None
    # ---- HYP F2: CLUSTER-MOMENTUM TILT (2026-09-22, Kamal's proposal).
    # Independent of the cap above: instead of (or alongside) capping
    # concentration, SIZE MORE into clusters that have recently been
    # performing better. See the sizing block (search "cluster momentum
    # tilt") for the mechanism. pos_cluster_tilt_pct is the tilt strength as
    # a percent (50 -> weight *= 1 + 0.5*z, clipped to [0.5x, 2.0x], then
    # renormalised so the book's total deployed capital is unchanged --
    # pure redistribution, not leverage). None/0 = inert.
    cluster_tilt = _pp.get("pos_cluster_tilt_pct")
    cluster_tilt = float(cluster_tilt) / 100.0 if cluster_tilt else None
    cluster_maps: list = []
    if max_cluster_pct or cluster_tilt:
        cluster_lookback = int(_pp.get("pos_cluster_lookback_days") or 90)
        cluster_corr_thresh = float(_pp.get("pos_cluster_corr_threshold") or 0.6)
        cluster_cadence = int(_pp.get("pos_cluster_recompute_days") or 63)
        cluster_maps = await _build_cluster_maps(
            pool, start_date, end_date, min_turnover,
            cluster_lookback, cluster_corr_thresh, cluster_cadence)
        logger.info(
            "run %s: correlation clusters armed (cap=%s tilt=%s, %d recompute "
            "points, lookback=%dd, corr>=%.2f, cadence=%dd)",
            run_id, max_cluster_pct, cluster_tilt, len(cluster_maps),
            cluster_lookback, cluster_corr_thresh, cluster_cadence)
    # 2026-08-24 liquidity audit: adv_position_cap_pct is accepted by the API and
    # honoured by position_sizing.py / engine.py / weekly_engine.py, but THIS engine
    # never read it. Large-capital POSITIONAL runs (#1115 at Rs25L, #1116 at Rs1Cr)
    # therefore sized single positions up to ~22% of a day's turnover and reported
    # fills that could not be executed. None = inert, so every prior run reproduces
    # byte-identically; set it (e.g. 2.0) for any run above ~Rs10L capital.
    adv_cap_pct = (float(run["adv_position_cap_pct"])
                   if run.get("adv_position_cap_pct") is not None else None)
    sl_mode = (run.get("pos_sl_mode") or "none").lower()
    if sl_mode not in VALID_SL_MODES:
        raise ValueError(f"unsupported pos_sl_mode {sl_mode!r}")
    sl_pct = float(run.get("pos_sl_pct") or 0.0)
    if sl_mode in ("fixed", "trail") and sl_pct <= 0:
        raise ValueError(f"pos_sl_mode={sl_mode} requires pos_sl_pct > 0")
    sl_atr_mult = float(run.get("pos_sl_atr_mult") or 3.0)
    # 2026-08-20 Martin-port: the stop does not EXIST until the trade has been
    # up sl_arm_pct from entry (checked against PEAK, so once armed it stays
    # armed even if the gain is given back). 0/None = inert, prior runs
    # reproduce byte-identically.
    sl_arm = float(run.get("pos_sl_arm_pct") or 0.0)
    # 2026-08-20 Martin-port: equity-curve throttle. When the book's MtM equity
    # sits below its own running peak by dd_pct, NEW-entry gross exposure is
    # multiplied by cut (exits never throttled). None = inert.
    eq_throttle_dd = (float(run["pos_eq_throttle_dd_pct"])
                      if run.get("pos_eq_throttle_dd_pct") is not None else None)
    eq_throttle_cut = (float(run["pos_eq_throttle_cut"])
                       if run.get("pos_eq_throttle_cut") is not None else 0.5)
    # 'step' = original binary cut below the threshold. 'linear' = graduated:
    # multiplier ramps from 1.0 at zero drawdown down to `cut` at dd_pct or
    # deeper, and ramps back up automatically as equity recovers — sizing
    # follows the drawdown continuously in both directions.
    eq_throttle_mode = str(run.get("pos_eq_throttle_mode") or "step")
    # 2026-08-21 breadth-smile sizing (DD-attribution study, runs #1047 internals):
    # forward returns are STRONGEST at breadth extremes (washout <30%: +8.8%/63d,
    # 89% win; healthy >=60%: +7.5%) and weakest in the chop band. This trims
    # gross exposure ONLY inside [band_lo, band_hi) breadth — never at washout,
    # which is historically the single best forward-return state. None = inert.
    b200_mid_cut = (float(run["pos_b200_mid_cut"])
                    if run.get("pos_b200_mid_cut") is not None else None)
    b200_band_lo = float(run.get("pos_b200_band_lo") or 45.0)
    b200_band_hi = float(run.get("pos_b200_band_hi") or 60.0)
    # 2026-08-21 — GEORGE & HWANG (2004) 52-WEEK-HIGH factor. dist_52w_high_pct
    # is NEGATIVE below the high, so the raw value itself ranks "nearness to
    # the high" (closer to 0 = stronger). Weighted optional composite factor;
    # 0/None = inert, every prior run reproduces byte-identically.
    w_52wh = float(run.get("pos_w_52wh") or 0.0)
    # 2026-08-21 — EARNINGS ENTRY GATE: skip a BUY whose symbol has a results
    # broadcast scheduled within N calendar days after the fill date (the
    # gapped-through-stop failure mode a monthly book cannot exit fast enough
    # to dodge). Uses earnings_filings.broadcast_date. None = inert.
    earn_gate_days = (int(run["pos_earn_gate_days"])
                      if run.get("pos_earn_gate_days") is not None else None)

    # 2026-08-26 PARTIAL-COMPUTE-DAY GUARD. stock_indicators occasionally holds a
    # near-empty day -- every 31-Dec in the sample (17 rows in 2024, 22 in 2025,
    # 28 in 2021 ... against trailing means of 1,100-2,500) plus 2025-07-16. On
    # such a day the funnel returns <5 candidates, _score_composite() returns [],
    # `keep` is the empty set and EVERY holding is sold as RANK_DROP. Run #31077
    # liquidated all 30 positions on 2016-01-01 and sat in cash until 2016-02-02;
    # it did the same on 2026-01-01 (29 positions). A data-coverage hole must
    # never be read as "sell everything" -- least of all in the live book.
    # None = inert, so every prior run reproduces byte-identically.
    cov_guard_frac = (float(run["pos_cov_guard_frac"])
                      if run.get("pos_cov_guard_frac") is not None else None)
    # 2026-08-26 BUY-LEG CHARGES. The INSERT below writes realized_pnl as the
    # negative entry-leg cost, then close_out() OVERWRITES realized_pnl with the
    # trade result -- which carries only the sell leg. The ~0.118% buy-side STT +
    # exchange + stamp charge was therefore never deducted for a closed trade
    # (worth 0.28pp of CAGR over 15.6 years). True = charge it properly, carried
    # per share so partial exits pay their own share. None/False = the old
    # behaviour, kept so historical runs still reproduce.
    charge_buy_costs = bool(run.get("pos_charge_buy_costs"))

    cfg = {
        "slippage_pct": float(run["slippage_pct"]),
        "stt_pct": float(run["stt_pct"]),
        "stamp_duty_pct": float(run["stamp_duty_pct"]),
        "exchange_charges_pct": float(run["exchange_charges_pct"]),
        "dp_charge": (dp_charge_override if dp_charge_override is not None else float(run["dp_charge"])),
        "brokerage_per_order": float(run["brokerage_per_order"]),
    }
    slip = cfg["slippage_pct"]
    # exit_slippage_pct: same story as adv_position_cap_pct — supported by the other
    # engines, ignored here. Falls back to the symmetric slippage when unset.
    exit_slip = (float(run["exit_slippage_pct"])
                 if run.get("exit_slippage_pct") is not None else slip)

    days = [r["d"] for r in await pool.fetch(
        "SELECT DISTINCT time::date AS d FROM ohlcv_data "
        "WHERE time::date BETWEEN $1 AND $2 ORDER BY d", start_date, end_date)]
    await pool.execute("UPDATE backtest_runs SET progress_total_days=$1 WHERE id=$2",
                       len(days), run_id)
    # --- 2026-08-30 month-end / F&O-expiry avoidance (inert unless
    # pos_rebal_avoid_days is set). Hypothesis under test: rebalances landing in
    # the crowded month-end / expiry window pay worse execution. Anchors do NOT
    # drift - only the individual scheduled day shifts forward, so the average
    # cycle length stays at rebalance_days.
    rebal_shift = {}
    if rebal_avoid_days and days:
        from collections import defaultdict as _dd
        _bym = _dd(list)
        for _j, _d in enumerate(days):
            _bym[(_d.year, _d.month)].append(_j)
        _bad = set()
        for _k, _idx in _bym.items():
            _me = _idx[-1]
            _th = [j for j in _idx if days[j].weekday() == 3]
            _ex = _th[-1] if _th else _me
            for _c in (_me, _ex):
                for _o in range(-rebal_avoid_days, rebal_avoid_days + 1):
                    _bad.add(_c + _o)
        for _base in range(phase_days, len(days), rebalance_days):
            _t = _base
            _n = 0
            while _t in _bad and _n < 4 and _t + 1 < len(days):
                _t += 1
                _n += 1
            rebal_shift[_base] = _t if _t not in _bad else _base
        logger.info("run %s: rebal_avoid_days=%s shifted %d of %d scheduled rebalances",
                    run_id, rebal_avoid_days,
                    sum(1 for k, v in rebal_shift.items() if k != v), len(rebal_shift))
    rebal_days_set = set(rebal_shift.values()) if rebal_shift else None

    if not days:
        await pool.execute("UPDATE backtest_runs SET status='COMPLETED', completed_at=NOW() "
                           "WHERE id=$1", run_id)
        return

    if composite:
        # Pull the factor inputs for the day; ranking happens in Python because
        # the z-scores are cross-sectional over this same candidate set. LIMIT
        # is applied AFTER scoring, so it can't truncate the ranking basis.
        # ATR ceiling is now enforced DAILY on held names (see the async guards
        # in the day loop). Applying it at selection time as well keeps the
        # engine from buying a name it would liquidate the next session.
        atr_clause = ("AND atr_pct <= " + str(atr_max)) if atr_max is not None else ""
        # TASK A (2026-08-18) — screen_gpt hard gates, validated in harness:
        #   ifp_score >= 0.40  institutional-sponsorship regime. NOTE this gate
        #     lives in the REBALANCE query, so it is re-evaluated every
        #     rebalance and a holding whose IFP decays below it falls out of
        #     `ranked` and is sold as RANK_DROP. That continuous re-check is
        #     where the edge is: harness measured Calmar 0.94 re-checked
        #     monthly vs 0.80 entry-only (identical to no gate at all).
        #   close >= 20  removes the crash-prone penny tail WITHOUT raising the
        #     turnover floor (raising liquidity was measured strictly harmful:
        #     Calmar 0.66/0.57/0.51/0.42 at TO 8/15/25/50 — the illiquidity
        #     premium is real and must be preserved).
        # base_range_20d_pct is SELECTed for the score (Task B) but deliberately
        # NOT gated — as a binary filter it collapsed Calmar to 0.47.
        ifp_clause = ("AND ifp_score >= " + str(min_ifp)) if min_ifp is not None else ""
        close_clause = ("AND close >= " + str(min_close)) if min_close is not None else ""
        # H4: information discreteness lives in its own table so the BAU daily
        # compute job (which writes stock_indicators) is untouched. LEFT JOIN so
        # a missing ID can never drop a candidate from the universe; missing
        # values are neutralised at the cross-sectional mean during scoring.
        id_select = (f", d.id_{id_lookback} AS id_val" if id_score_w else "")
        id_join = ("LEFT JOIN stock_information_discreteness d "
                   "  ON d.symbol = s.symbol AND d.indicator_date = s.indicator_date"
                   if id_score_w else "")
        if trend_ir_col.startswith("sh"):
            # 2026-08-30 campaign: Sharpe-ratio momentum (mean/std of daily returns over N sessions,
            # annualised) from the additive table stock_sharpe_mom. Inert unless pos_trend_ir_col='shNNN'.
            tir_select = (f", t.{trend_ir_col} AS tir_val" if trend_ir_w else "")
            tir_join = ("LEFT JOIN stock_sharpe_mom t "
                        "  ON t.symbol = s.symbol AND t.indicator_date = s.indicator_date"
                        if trend_ir_w else "")
        else:
            tir_select = (f", t.trend_ir_{trend_ir_col} AS tir_val" if trend_ir_w else "")
            tir_join = ("LEFT JOIN stock_trend_ir t "
                        "  ON t.symbol = s.symbol AND t.indicator_date = s.indicator_date"
                        if trend_ir_w else "")
        # Residual momentum. LEFT JOIN so a missing value can never drop a
        # candidate. JOIN KEY IS r.date, NOT r.indicator_date — this table does
        # not follow the naming of the two above it.
        rm_select = (f", r.resmom_{resmom_col} AS resmom_val" if resmom_w else "")
        rm_join = ("LEFT JOIN stock_residual_momentum r "
                   "  ON r.symbol = s.symbol AND r.date = s.indicator_date"
                   if resmom_w else "")
        vs_join = ("LEFT JOIN stock_volume_surge v "
                   "  ON v.symbol = s.symbol AND v.indicator_date = s.indicator_date"
                   if vol_surge_min is not None else "")
        vs_clause = ("AND v.vol_surge >= " + str(vol_surge_min)
                     if vol_surge_min is not None else "")
        tt_clause = (("AND s.symbol IN (SELECT t.symbol FROM stock_indicators t "
                      "WHERE t.indicator_date = s.indicator_date AND t.turnover_1m_avg_cr IS NOT NULL "
                      "ORDER BY t.turnover_1m_avg_cr DESC LIMIT " + str(top_turnover_n) + ")")
                     if top_turnover_n else "")
        tt_clause += ((" AND s.symbol NOT IN (SELECT t.symbol FROM stock_indicators t "
                       "WHERE t.indicator_date = s.indicator_date AND t.turnover_1m_avg_cr IS NOT NULL "
                       "ORDER BY t.turnover_1m_avg_cr DESC LIMIT " + str(excl_top_n) + ")")
                      if excl_top_n else "")
        if g_rev is not None or g_np is not None:
            tt_clause += (" AND EXISTS (SELECT 1 FROM (SELECT g.rev_g, g.np_g, g.broadcast_date "
                          "FROM a5_growth_pit g WHERE g.symbol = s.symbol AND g.broadcast_date <= s.indicator_date "
                          "ORDER BY g.broadcast_date DESC LIMIT 1) x WHERE x.broadcast_date > s.indicator_date - 200"
                          + (" AND x.rev_g >= " + str(float(g_rev)) if g_rev is not None else "")
                          + (" AND x.np_g >= " + str(float(g_np)) if g_np is not None else "") + ")")
        rank_sql = f"""
            SELECT s.symbol, s.close, s.sma_200, s.atr_pct, s.base_range_20d_pct,
                   s.dist_52w_high_pct, s.turnover_1m_avg_cr,
                   s.pct_chg_1m, s.pct_chg_3m, s.pct_chg_6m, s.pct_chg_1y{id_select}{tir_select}{rm_select}
            FROM stock_indicators s
            {id_join}
            {tir_join}
            {rm_join}
            {vs_join}
            WHERE s.indicator_date = $1 AND s.turnover_1m_avg_cr >= $2
              AND s.close > s.sma_200 AND s.pct_chg_1y IS NOT NULL
              AND s.pct_chg_6m IS NOT NULL AND s.pct_chg_3m IS NOT NULL
              AND s.atr_pct IS NOT NULL AND s.atr_pct > 0
              {atr_clause.replace('atr_pct', 's.atr_pct')}
              {ifp_clause.replace('ifp_score', 's.ifp_score')}
              {close_clause.replace('close', 's.close')}
              {vs_clause}
              {tt_clause}
        """
    else:
        rank_sql = f"""
            SELECT symbol, close, sma_200, {momentum} AS mom
            FROM stock_indicators
            WHERE indicator_date = $1 AND turnover_1m_avg_cr >= $2
              AND close > sma_200 AND {momentum} IS NOT NULL
            ORDER BY {momentum} DESC LIMIT $3
        """

    def _score_composite(rows: list, limit: int) -> list:
        """z(mom12_1) + z(mom6) + z(mom3) + z(mom6/atr) over `rows`, best first.
        Returns dicts shaped like the non-composite path (symbol/close/mom)."""
        import statistics as _st
        recs = []
        for r in rows:
            try:
                m1 = float(r["pct_chg_1m"] or 0) / 100
                m12 = (1 + float(r["pct_chg_1y"]) / 100) / (1 + m1) - 1
                m6 = float(r["pct_chg_6m"]) / 100
                m3 = float(r["pct_chg_3m"]) / 100
                atr = float(r["atr_pct"])
                # TASK B — 5th factor: base tightness, INVERTED so a tighter
                # (smaller) 20-day range produces a POSITIVE z-score. Weighted
                # by base_score_w (default 1.0, 0 disables). Missing value ->
                # neutral (the cross-sectional mean), so a name is never
                # rewarded or punished for absent data.
                br = r["base_range_20d_pct"]
                vb = {"mom6": m6, "mom12": m12, "mom3": m3}[vadj_base]
                f = ([m12 / atr, m6 / atr, m3 / atr, vb / atr] if mom_all_atr
                     else [m12, m6, m3, vb / atr])
                if base_score_w:
                    f.append(-float(br) if br is not None else None)
                # H4 6th factor: NEGATED ID, so a CONTINUOUS-information name
                # (ID<0) scores positively. Negating the raw value before
                # z-scoring is identical to `score -= w*z(ID)` because z is
                # linear and the +/-3 clip is symmetric.
                if id_score_w:
                    idv = r["id_val"]
                    f.append(-float(idv) if idv is not None else None)
                if trend_ir_w:
                    tv = r["tir_val"]
                    f.append(float(tv) if tv is not None else None)
                # Residual momentum: higher = stronger residual trend, so the
                # value goes in as-is. Missing -> None -> neutralised at the
                # cross-sectional mean by the loop below, same as every other
                # optional factor.
                if resmom_w:
                    rv = r["resmom_val"]
                    f.append(float(rv) if rv is not None else None)
                if w_52wh:
                    dh = r["dist_52w_high_pct"]
                    f.append(float(dh) if dh is not None else None)
                try:
                    _to = float(r["turnover_1m_avg_cr"] or 0)
                except (KeyError, TypeError, ValueError):
                    _to = 0.0
                recs.append({"symbol": r["symbol"], "close": float(r["close"]),
                             "f": tuple(f), "to": _to})
            except (TypeError, ValueError, ZeroDivisionError):
                continue
        if len(recs) < 5:
            return []
        # Explicit per-factor weights: the 4 momentum factors always carry 1.0,
        # then any enabled optional factors in append order. Keeping weights in
        # a list (rather than indexing by position) means adding a factor can
        # never silently reweight an existing one.
        weights = [w_mom12, w_mom6, w_mom3, w_vadj]
        if base_score_w:
            weights.append(base_score_w)
        if id_score_w:
            weights.append(id_score_w)
        if trend_ir_w:
            weights.append(trend_ir_w)
        # MUST stay in the same position as the resmom append in the `f` tuple
        # above — the weights list is positional.
        if resmom_w:
            weights.append(resmom_w)
        if w_52wh:
            weights.append(w_52wh)
        n_factors = len(weights)
        # neutralise missing optional-factor values at the cross-sectional mean
        for i in range(4, n_factors):
            vals = [x["f"][i] for x in recs if x["f"][i] is not None]
            mu_i = _st.fmean(vals) if vals else 0.0
            for x in recs:
                if x["f"][i] is None:
                    x["f"] = x["f"][:i] + (mu_i,) + x["f"][i + 1:]
        scored = []
        stats_by_factor = []
        for i in range(n_factors):
            vals = [x["f"][i] for x in recs]
            mu = _st.fmean(vals)
            sd = _st.pstdev(vals) or 1.0
            stats_by_factor.append((mu, sd))
        if size_neutral:
            _ord = sorted(range(len(recs)), key=lambda k: -recs[k]["to"])
            for pos_, k in enumerate(_ord):
                recs[k]["bk"] = min(2, pos_ * 3 // max(1, len(recs)))
            bstats = {}
            for b_ in (0, 1, 2):
                grp = [x for x in recs if x["bk"] == b_]
                if len(grp) < 3:
                    continue
                bstats[b_] = [(_st.fmean([x["f"][i] for x in grp]),
                               _st.pstdev([x["f"][i] for x in grp]) or 1.0)
                              for i in range(n_factors)]
        for x in recs:
            s = 0.0
            _sbf = (bstats.get(x["bk"], stats_by_factor) if size_neutral else stats_by_factor)
            for i, (mu, sd) in enumerate(_sbf):
                z = max(-3.0, min(3.0, (x["f"][i] - mu) / sd))
                s += weights[i] * z
            scored.append({"symbol": x["symbol"], "close": x["close"], "mom": s})
        scored.sort(key=lambda z: -z["mom"])
        return scored[:limit]

    # ---- OUTBOX (c) clenow_pead_hyb ranker. Only referenced when
    # rank_mode == 'clenow_pead_hyb'. Eligibility = outbox base_mask & close>SMA50.
    hyb_sql = (
        "SELECT s.symbol, s.close, s.sma_200, s.sma_50, s.atr_pct, "
        "       s.base_range_20d_pct, s.dist_52w_high_pct, s.turnover_1m_avg_cr, "
        "       s.pct_chg_1m, s.pct_chg_3m, s.pct_chg_6m, s.pct_chg_1y, "
        "       s.updown_vol_ratio, d.id_252 AS id_val "
        "FROM stock_indicators s "
        "LEFT JOIN stock_information_discreteness d "
        "  ON d.symbol = s.symbol AND d.indicator_date = s.indicator_date "
        "WHERE s.indicator_date = $1 AND s.turnover_1m_avg_cr >= 6.0 "
        "  AND s.close >= 20 AND s.atr_pct > 0.5 AND s.atr_pct <= 5.0 "
        "  AND s.sma_200 > 0 AND s.close > s.sma_200 AND s.close / s.sma_200 < 2.5 "
        "  AND s.sma_50 IS NOT NULL AND s.close > s.sma_50 "
        "  AND s.symbol <> ALL($2::text[]) "
        "  AND NOT EXISTS (SELECT 1 FROM symbols_meta m "
        "                  WHERE m.symbol = s.symbol AND m.is_sme)")
    if rank_mode == "clenow_pead_hyb":
        _hs = hyb_sql
        hyb_sql = _hs.replace("$2::text[]", "ARRAY[" + ",".join(
            "'" + x + "'" for x in _OB_ETF_EXCL) + "]::text[]")
        hyb_data = await _ob_hyb_data(pool, start_date, end_date)
    else:
        hyb_data = None

    async def _score_hyb(rows: list, day, i_day: int, limit: int) -> list:
        """1.2 z(clenow90) + .8 z(m12_1) + .8 z(p6m) + .8 z(d52h) - .6 z(id)
        - .5 z(br20) + .5 z(np_yoy PIT) + .4 z(updown_vol_ratio). All inputs
        are known at the close of `day` (closes <= day, filings with
        broadcast_date <= day and within 180 days)."""
        import bisect as _bs
        import numpy as _np
        if not rows:
            return []
        _cl = hyb_data["closes"]; _ea = hyb_data["earn"]
        # oldest allowed first bar of the 90-bar window: tolerate up to 5
        # sessions of engine-calendar slack (engine calendar has a few more
        # dates than the NIFTYBEES calendar the outbox cache used)
        _oldest = days[max(0, i_day - 94)]
        n = len(rows)
        f = {k: _np.full(n, _np.nan) for k in
             ("cl", "m12", "p6", "dh", "id", "br", "np", "ud")}
        for k, r in enumerate(rows):
            sym = r["symbol"]
            def _fv(x):
                return float(x) if x is not None else _np.nan
            p1y = _fv(r["pct_chg_1y"]); p1m = _fv(r["pct_chg_1m"])
            f["m12"][k] = p1y - p1m
            f["p6"][k] = _fv(r["pct_chg_6m"])
            f["dh"][k] = _fv(r["dist_52w_high_pct"])
            f["id"][k] = _fv(r["id_val"])
            f["br"][k] = _fv(r["base_range_20d_pct"])
            f["ud"][k] = _fv(r["updown_vol_ratio"])
            cs = _cl.get(sym)
            if cs is not None:
                ds, lc = cs
                e = _bs.bisect_right(ds, day)
                if e >= 90 and ds[e - 90] >= _oldest:
                    w = lc[e - 90:e]
                    if _np.all(_np.isfinite(w)):
                        f["cl"][k] = _ob_clenow(w)
            ev = _ea.get(sym)
            if ev is not None:
                e = _bs.bisect_right(ev[0], day) - 1
                if e >= 0 and (day - ev[0][e]).days <= 180 and ev[1][e] is not None:
                    f["np"][k] = ev[1][e]
        sc = (1.2 * _ob_safe_z(f["cl"]) + 0.8 * _ob_safe_z(f["m12"])
              + 0.8 * _ob_safe_z(f["p6"]) + 0.8 * _ob_safe_z(f["dh"])
              - 0.6 * _ob_safe_z(f["id"]) - 0.5 * _ob_safe_z(f["br"])
              + 0.5 * _ob_safe_z(f["np"]) + 0.4 * _ob_safe_z(f["ud"]))
        order = sorted(range(n), key=lambda k: -sc[k])
        return [{"symbol": rows[k]["symbol"], "close": float(rows[k]["close"]),
                 "mom": float(sc[k])} for k in order[:limit]]

    # Regime shield: index proxy > its own N-day MA, evaluated per session.
    # Absent -> always risk-on, i.e. exactly the pre-existing behaviour.
    regime_on: dict = {}
    if regime_ma:
        prox = await pool.fetch(
            "SELECT d, level FROM index_proxy_daily WHERE proxy='SYNTH_EQW' ORDER BY d")
        lv = [(r["d"], float(r["level"])) for r in prox]
        run_sum, window, state, switches = 0.0, [], True, 0
        # HYSTERESIS (2026-08-18): exit the instant the proxy loses its MA, but
        # require entry_band above the MA to re-enter. Asymmetric on purpose —
        # the harness sweep showed widening the EXIT side is strictly harmful
        # (you eat more of the crash) while widening the ENTRY side kills the
        # whipsaw round-trips that made the daily shield lose money in run #773
        # (1,314 REGIME_OFF exits for +Rs.0.44L net). Band 0 = plain threshold,
        # reproducing prior runs exactly.
        for d_, v in lv:
            window.append(v); run_sum += v
            if len(window) > regime_ma:
                run_sum -= window.pop(0)
            if len(window) < regime_ma:
                regime_on[d_] = state
                continue
            ma = run_sum / regime_ma
            if state and v < ma:
                state = False; switches += 1
            elif (not state) and v > ma * (1 + regime_entry_band / 100.0):
                state = True; switches += 1
            regime_on[d_] = state
        logger.info("run %s: regime state machine — entry_band=%.1f%%, %d switches",
                    run_id, regime_entry_band, switches)
        logger.info("run %s: regime shield ma=%d over %d proxy days",
                    run_id, regime_ma, len(regime_on))

    # daily stock_indicators row counts, for the partial-compute-day guard
    cov_rows: dict = {}
    if cov_guard_frac is not None:
        cov_rows = {r["d"]: int(r["n"]) for r in await pool.fetch(
            "SELECT indicator_date AS d, count(*) AS n FROM stock_indicators "
            "WHERE indicator_date BETWEEN $1 AND $2 GROUP BY 1", start_date, end_date)}
        logger.info("run %s: coverage guard armed at %.2f over %d sessions",
                    run_id, cov_guard_frac, len(cov_rows))

    holdings: dict[str, dict] = {}

    # Guards the one-shot residual-momentum coverage log below. A factor whose
    # join misses is indistinguishable from an unset factor in the result table,
    # so the run states its own coverage instead of being assumed active.
    resmom_cov_logged = False

    # Per-symbol close+MA series, fetched ONCE when a name is first bought and
    # reused for every subsequent daily stop check. The naive alternative — one
    # query per day for the current holdings — is ~250 round trips per window
    # and dominated the runtime of the research sweep before it was cached.
    series: dict[str, dict] = {}
    ma_col = MA_STOPS[sl_mode][0] if sl_mode in MA_STOPS else None

    # Daily ATR series per held name, for the asynchronous ATR ceiling (2026-08-18).
    # Fetched once per symbol on purchase, same caching rationale as `series`.
    atr_series: dict[str, dict] = {}

    async def warm_atr(sym: str) -> None:
        # needed by the ATR ceiling AND the ATR trailing stop
        if sym in atr_series or (atr_max is None and sl_mode != "atr_trail"):
            return
        atr_series[sym] = {
            r["d"]: float(r["a"]) for r in await pool.fetch(
                "SELECT indicator_date AS d, atr_pct AS a FROM stock_indicators "
                "WHERE symbol=$1 AND indicator_date BETWEEN $2 AND $3 AND atr_pct IS NOT NULL",
                sym, start_date, end_date)}

    # Rolling daily returns of the held book, for H3 vol targeting. Appended
    # once per session; only ever READ at a rebalance from strictly past
    # sessions, so there is no look-ahead.
    book_daily_rets: list[float] = []
    eq_peak = [float(run["capital"])]   # equity-throttle running peak

    async def warm_series(sym: str) -> None:
        # several opt-in guards need the close series even with no stop configured
        if sym in series or (sl_mode == "none" and not need_series):
            return
        # Option B needs a trend reference. With sl_mode='none' ma_col is None,
        # which previously made the "below trend" test always False and silenced
        # the whole rule -- runs #891/#892 returned filter-only numbers exactly.
        # ema_21 stands in for SMA-20 (stock_indicators has no SMA-20 column).
        trend_col = ma_col or ("ema_21" if atr_rel_mult is not None else None)
        sel = f", si.{trend_col} AS ma" if trend_col else ", NULL::numeric AS ma"
        series[sym] = {
            r["d"]: (float(r["c"]), float(r["ma"]) if r["ma"] is not None else None)
            for r in await pool.fetch(
                f"SELECT o.time::date AS d, o.close AS c{sel} "
                "FROM ohlcv_data o LEFT JOIN stock_indicators si "
                "  ON si.symbol=o.symbol AND si.indicator_date=o.time::date "
                "WHERE o.symbol=$1 AND o.time::date BETWEEN $2 AND $3",
                sym, start_date, end_date)}

    async def warm_bars(sym: str) -> None:
        """Full OHLCV for the circuit / red-bar tests. Loaded per symbol on
        first use and only when one of those experiments is switched on, so a
        stock run pays nothing for code it does not execute."""
        if sym in bars:
            return
        bars[sym] = {
            r["d"]: (float(r["o"]), float(r["h"]), float(r["l"]),
                     float(r["c"]), float(r["v"] or 0))
            for r in await pool.fetch(
                "SELECT time::date AS d, open AS o, high AS h, low AS l, "
                "close AS c, volume AS v FROM ohlcv_data "
                "WHERE symbol=$1 AND time::date BETWEEN $2 AND $3",
                sym, start_date, end_date)}

    _bars_lo: dict = {}   # sym -> lowest cached day index
    _bars_hi: dict = {}   # sym -> highest cached day index

    async def warm_bars_many(syms, i: int) -> None:
        """Bounded, batched replacement for warm_bars().

        2026-09-12 OOM FIX. warm_bars() cached the FULL 2011-2026 OHLCV history
        for every symbol it touched. The circuit entry gate touches the whole
        buyable list at every rebalance, i.e. effectively the whole universe, so
        a single run reached 500-735 MB RSS and the kernel OOM-killed runs
        #31936/#31937/#31938 on this 2 GB box.

        Every consumer of `bars` only ever looks BACKWARDS a few dozen sessions
        (the entry gate `circuit_window`, the red-bar volume mean 20, the
        previous-close scan 5). So cache exactly that window and no more, and
        fetch the whole symbol list in ONE query instead of one query each.
        Memory per symbol drops ~60x and the query count drops ~60x.
        """
        span = max(circuit_window or 20, 21) + 10
        lo_i, hi_i = max(0, i - span), min(len(days) - 1, i + 1)
        need = [x for x in syms
                if not (x in bars and _bars_lo.get(x, 1) <= lo_i
                        and _bars_hi.get(x, -1) >= hi_i)]
        if not need:
            return
        fresh: dict = {}
        for r in await pool.fetch(
                "SELECT symbol, time::date AS d, open AS o, high AS h, low AS l, "
                "close AS c, volume AS v FROM ohlcv_data "
                "WHERE symbol = ANY($1) AND time::date BETWEEN $2 AND $3",
                need, days[lo_i], days[hi_i]):
            fresh.setdefault(r["symbol"], {})[r["d"]] = (
                float(r["o"]), float(r["h"]), float(r["l"]),
                float(r["c"]), float(r["v"] or 0))
        for x in need:
            bars[x] = fresh.get(x, {})      # REPLACES, so memory stays flat
            _bars_lo[x] = lo_i
            _bars_hi[x] = hi_i

    def _down(sym: str, px: float) -> bool:
        """Is the open position under water at this price? `entry` already
        includes buy slippage, so this is the honest mark."""
        h = holdings.get(sym)
        return bool(h) and px < float(h["entry"])

    def _bar_lock(sym: str, k: int) -> int:
        """+1 upper-locked, -1 lower-locked, 0 neither, per `circuit_mode`.

        'pattern' : open == high == close (up) / open == low == close (down),
                    with a real intraday range. The stock opened at the band
                    and never traded off it.
        'frozen'  : high == low -- one price all session, direction taken from
                    the previous close. This is the signature the 2026-09-09
                    study missed entirely.
        'any'     : either of the above.
        """
        b = bars.get(sym, {}).get(days[k])
        if not b:
            return 0
        o, h, l, c, _v = b
        if h > l:
            if circuit_mode in ("pattern", "any"):
                if o == h and c == h:
                    return 1
                if o == l and c == l:
                    return -1
            return 0
        if circuit_mode in ("frozen", "any"):
            prev = None
            for j in range(k - 1, max(-1, k - 6), -1):
                pb = bars.get(sym, {}).get(days[j])
                if pb:
                    prev = pb[3]
                    break
            if prev and prev > 0:
                if c > prev:
                    return 1
                if c < prev:
                    return -1
        return 0

    def _upper_locks(sym: str, upto_i: int, window: int = 20) -> int:
        """Upper-circuit sessions in the `window` sessions BEFORE days[upto_i].
        An upper circuit shows as open == high == close with a real intraday
        range (high > low): the stock opened at the band and never traded above
        or below it. high == low is a frozen/no-trade bar, counted separately."""
        n = 0
        _w = circuit_window or window
        for k in range(upto_i - 1, max(-1, upto_i - 1 - _w), -1):
            if _bar_lock(sym, k) == 1:
                n += 1
        return n

    # Running realized P&L, for opt-in compounding (see alloc below). Kept as a
    # one-element list so the nested close_out() can mutate it without nonlocal
    # gymnastics. Unused when compounding_enabled is false.
    pending = {}          # deferred pattern-entry candidates: sym -> dict
    # PREV_HIGH OHLC CACHE (2026-09-12 perf). The per-session self-join on
    # ohlcv_data below ran ~3,600 times a run and made PREV_HIGH runs 3-4x
    # slower than plain A5. A pending name can only live entry_wait_days
    # sessions, so its whole window is fetched ONCE, in one batched query,
    # and every later session is served from memory. Pure speed: the rows
    # handed to the fill loop are identical.
    _ph_cache: dict = {}   # sym -> {date: (open, high)}
    _ph_end: dict = {}     # sym -> last date currently cached
    reserve = []          # backfill queue: [(symbol, rank)] beyond the chosen slots
    realized_total = [0.0]
    # Accrued interest on idle cash, and the previous session's regime state
    # (for edge detection). Lists so nested scopes can mutate them.
    cash_credit = [0.0]
    prev_regime_on = [True]

    # tracks consecutive ATR-breach sessions per symbol (Option A persistence)
    atr_breach_run: dict[str, int] = {}
    # names queued for a lower-circuit exit that could not be sold yet because
    # the stock was still locked down (pos_lower_circuit_exit_mode)
    _lc_wait: set = set()

    async def _impact_pct(sym: str, when, value: float) -> float:
        """coef * daily_vol_pct * sqrt(value / ADV20), capped at 10. Reads only
        sessions strictly before `when`."""
        rows = await pool.fetch(
            "SELECT time::date AS d, high, low, close, volume FROM ohlcv_data "
            "WHERE symbol=$1 AND time::date < $2 ORDER BY time DESC LIMIT 20",
            sym, when)
        vol = None
        if rows:
            vol = await pool.fetchval(
                "SELECT atr_pct FROM stock_indicators "
                "WHERE symbol=$1 AND indicator_date=$2", sym, rows[0]["d"])
            if vol is None:            # ATR14 / close from the bars
                tr = [max(float(a["high"]), float(b["close"]))
                      - min(float(a["low"]), float(b["close"]))
                      for a, b in zip(rows[:14], rows[1:15])]
                if tr and float(rows[0]["close"]) > 0:
                    vol = sum(tr) / len(tr) / float(rows[0]["close"]) * 100.0
        if vol is None:
            imp_stats["nodata"] += 1
            return 0.0
        adv = sum(float(r["close"]) * float(r["volume"] or 0) for r in rows) / len(rows)
        if adv <= 0:
            return 10.0                # no traded value at all
        return min(10.0, impact_coef * float(vol) * (value / adv) ** 0.5)

    def _impact_book(side: str, pct: float, rupees: float) -> None:
        imp_stats[side].append(pct)
        imp_stats["rupees"] += rupees

    async def _impact_meta(db_id: int, key: str, pct: float) -> None:
        await pool.execute(
            "UPDATE backtest_trades SET meta = COALESCE(meta, '{}'::jsonb) || "
            "jsonb_build_object($2::text, $3::float8) WHERE id=$1",
            db_id, key, round(pct, 4))

    async def _impact_topup(h: dict, sym: str, add_qty: int, entry_px: float, when):
        """Impact on the added shares only: (new price, new charge, blended pct)."""
        pct = await _impact_pct(sym, when, entry_px * add_qty)
        px = round(entry_px * (1 + pct / 100), 2)
        _impact_book("buy", pct, (px - entry_px) * add_qty)
        cost = _leg_cost(px * add_qty, False, cfg) if charge_buy_costs else 0.0
        oq = h["qty"]
        return px, cost, (h.get("imp_buy", 0.0) * oq + pct * add_qty) / (oq + add_qty)

    async def _clone_trade_row(h: dict, qty: int) -> int:
        """Duplicate an open trade row with a smaller quantity, for partial
        exits. Returns the new row id so the sold slice can be closed normally."""
        return await pool.fetchval(
            """
            INSERT INTO backtest_trades
              (run_id, symbol, signal_date, entry_trigger_price, structural_sl,
               entry_fill_date, entry_fill_price, quantity, status, entry_type,
               risk_per_share)
            SELECT run_id, symbol, signal_date, entry_trigger_price, structural_sl,
                   entry_fill_date, entry_fill_price, $2, 'OPEN', entry_type,
                   risk_per_share
            FROM backtest_trades WHERE id = $1
            RETURNING id
            """, h["db_id"], qty)

    async def _split_topup(h: dict, add_qty: int, gross_px: float, entry_px: float,
                           when, add_cost: float, sym: str) -> None:
        """2026-11-06 MtM-correct mid-cycle top-up (RECOVER-TOPUP / DAILY-RESIZE only).
        path_stats marks every row as quantity x (close - entry_fill_price) from
        entry_fill_date, so blending extra shares into the existing row applies
        them retroactively and corrupts the equity path / MaxDD. Instead: close
        the existing row at the top-up price with NO costs (pure accounting
        split, exit_reason TOPUP_SPLIT) and open one new row dated `when` for
        old+new shares. Economics are identical; only the path is fixed."""
        oq = h["qty"]; nq = oq + add_qty
        P = float(gross_px)
        imp_blend = None
        if impact_coef is not None:
            entry_px, add_cost, imp_blend = await _impact_topup(
                h, sym, add_qty, entry_px, when)
        pnl = (P - h["entry"]) * oq - h.get("bc_ps", 0.0) * oq
        gross = (P - float(h["gross_entry"])) * oq
        new_id = await _clone_trade_row(h, nq)
        await pool.execute(
            "UPDATE backtest_trades SET status='CLOSED', exit_date=$2, exit_price=$3, "
            "exit_reason='TOPUP_SPLIT', realized_pnl=$4, holding_days=$5, gross_pnl=$6 "
            "WHERE id=$1", h["db_id"], when, round(P, 2), round(pnl, 2),
            (when - h["date"]).days, round(gross, 2))
        # held back from realized_total (which drives compounding sizing) until
        # the holding fully closes, so sizing is identical to the blended version
        h["split_pnl"] = h.get("split_pnl", 0.0) + pnl
        new_entry = round((P * oq + entry_px * add_qty) / nq, 4)
        await pool.execute(
            "UPDATE backtest_trades SET entry_fill_date=$2, entry_fill_price=$3 WHERE id=$1",
            new_id, when, new_entry)
        h["db_id"] = new_id
        h["entry"] = new_entry
        h["gross_entry"] = round(P, 4)
        h["bc_ps"] = add_cost / nq
        h["qty"] = nq
        if imp_blend is not None:
            h["imp_buy"] = imp_blend
            await _impact_meta(new_id, "impact_buy_pct", imp_blend)

    async def last_close_on_or_before(sym: str, when) -> float | None:
        """Last traded close at or before `when`. 2026-08-26: the sell paths all
        did `if f is None: continue` when a symbol had no bar on the fill date,
        which silently left the name in `holdings` FOREVER — it could never be
        rotated out and was marked to a stale price for the rest of the run.
        Run #31077 carried HEXAWARE from 2020-10-05 to the 2026-08-16 window end
        on a final close of 2020-10-30. Small here (Rs 6,632), but a name
        suspended mid-crash would be carried at its pre-halt price indefinitely.
        A delisted holding must be closed at the last price it actually traded."""
        v = await pool.fetchval(
            "SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date <= $2 "
            "ORDER BY time DESC LIMIT 1", sym, when)
        return float(v) if v is not None else None

    async def _lock_bar(sym: str, when):
        """(open, lower_locked) for the session, or None if there is no bar."""
        r = await pool.fetchrow(
            "SELECT open, high, low, close, (SELECT p.close FROM ohlcv_data p "
            "WHERE p.symbol=$1 AND p.time::date < $2 ORDER BY p.time DESC LIMIT 1) AS prev "
            "FROM ohlcv_data WHERE symbol=$1 AND time::date=$2", sym, when)
        if r is None:
            return None
        locked = (r["prev"] is not None and r["high"] == r["low"]
                  and float(r["close"]) <= float(r["prev"]) * (1 - exit_lock_pct / 100.0))
        return float(r["open"] or 0), locked

    def _queue_sell(h: dict, qty: int | None, when, reason: str) -> None:
        """Remember a blocked sell on the holding; qty None = full exit. The
        first request wins, except that a full exit supersedes a partial one."""
        lk = h.get("lock")
        if lk is None or (qty is None and lk["qty"] is not None):
            h["lock"] = {"qty": qty, "from": when, "reason": reason}

    async def close_out(sym: str, h: dict, when, exit_px: float, reason: str) -> None:
        """Single exit path for both stops and rotations, so a stopped trade is
        costed, R-scored and recorded exactly like any other."""
        lk = None
        if exit_lock:
            if reason != "DELISTED":
                bar = await _lock_bar(sym, when)
                if bar and bar[1]:
                    # Only full exits get here locked (partial sites check first).
                    # Put it back: still held, still occupying its slot.
                    holdings[sym] = h
                    _queue_sell(h, None, when, reason)
                    return
            lk = h.pop("lock", None)
        net = round(exit_px * (1 - exit_slip / 100), 2)
        _sell_slip_rs = (exit_px - net) * h["qty"]
        imp_sell = None
        if impact_coef is not None:
            imp_sell = await _impact_pct(sym, when, exit_px * h["qty"])
            _base = net
            net = round(_base * (1 - imp_sell / 100), 2)
            _impact_book("sell", imp_sell, (_base - net) * h["qty"])
        _sell_leg_c = _leg_cost(net * h["qty"], True, cfg)
        if save_diag:
            _sy = str(when.year)
            cost_stats["sells_by_yr"][_sy] = cost_stats["sells_by_yr"].get(_sy, 0) + 1
            cost_stats["dp_by_yr"][_sy] = cost_stats["dp_by_yr"].get(_sy, 0.0) + cfg["dp_charge"]
            cost_stats["charges_by_yr"][_sy] = cost_stats["charges_by_yr"].get(_sy, 0.0) + _sell_leg_c
            cost_stats["slip_by_yr"][_sy] = cost_stats["slip_by_yr"].get(_sy, 0.0) + _sell_slip_rs
            _od = when.isoformat()
            _oc = cost_stats["orders_by_day"].get(_od)
            if _oc is None: cost_stats["orders_by_day"][_od] = [0, 1]
            else: _oc[1] += 1
        pnl = (net - h["entry"]) * h["qty"] - _sell_leg_c
        # buy-leg charges, carried per share so a partial exit pays only its own
        # share and the remainder still owes the rest (2026-08-26 fix)
        pnl -= h.get("bc_ps", 0.0) * h["qty"]
        # gross_pnl is the FRICTIONLESS result — raw price to raw price, no
        # slippage and no charges — which is what the summary subtracts net from
        # to report cost drag. Omitting it (as an earlier version did) leaves
        # gross at 0 and makes the UI show a nonsensical negative cost equal to
        # the whole realized P&L.
        gross = (exit_px - float(h["gross_entry"])) * h["qty"]
        # r_multiple is NUMERIC(8,3) -> |value| must stay under 100000. With
        # pos_sl_mode='none' there is no real risk-per-share, so this ratio can
        # explode and overflow the column (observed: run #868 crashed here, and
        # stored values already range -2377..+7320). R-multiples are not
        # meaningful for a strategy without a defined stop; clamp so a junk
        # diagnostic can never abort an otherwise valid backtest.
        rmul = None
        if h["risk"] and h["qty"]:
            try:
                rmul = max(-99999.999, min(99999.999,
                                           pnl / (h["risk"] * h["qty"])))
                rmul = round(rmul, 3)
            except (ZeroDivisionError, OverflowError):
                rmul = None
        await pool.execute(
            """
            UPDATE backtest_trades SET status='CLOSED', exit_date=$2, exit_price=$3,
              exit_reason=$8, realized_pnl=$4, r_multiple=$5, holding_days=$6,
              gross_pnl=$7
            WHERE id=$1
            """,
            h["db_id"], when, net, round(pnl, 2), rmul, (when - h["date"]).days,
            round(gross, 2), reason)
        if imp_sell is not None:
            await _impact_meta(h["db_id"], "impact_sell_pct", imp_sell)
            # partial/split slices are cloned rows without meta
            await _impact_meta(h["db_id"], "impact_buy_pct", h.get("imp_buy", 0.0))
        if lk is not None:
            await pool.execute(
                "UPDATE backtest_trades SET meta = COALESCE(meta, '{}'::jsonb) || "
                "jsonb_build_object('lock_delay_days', $2::int) WHERE id=$1",
                h["db_id"], days.index(when) - days.index(lk["from"]))
        realized_total[0] += pnl
        if sym not in holdings:
            realized_total[0] += h.pop("split_pnl", 0.0)
        # 2026-09-12 MEMORY. series/atr_series/bars cache the FULL price history
        # of every symbol ever bought and were never released, so RSS grew with
        # the count of distinct names traded (~800 over 15 years) instead of the
        # ~30 actually held. On this 2 GB box that reached ~750 MB and the kernel
        # OOM-killed three runs. Every consumer of these caches reads holdings
        # only, so a closed name's history is dead weight; if it is bought again
        # the warmers refetch the identical rows. Peak memory now tracks the
        # book, not the run length.
        if sym not in holdings:
            series.pop(sym, None)
            atr_series.pop(sym, None)
            bars.pop(sym, None)
            _bars_lo.pop(sym, None)
            _bars_hi.pop(sym, None)

    rank_miss: dict = {}   # sym -> consecutive checks spent outside the buffer
    day_ix = ({d_: k_ for k_, d_ in enumerate(days)}
              if (early_on or probe_frac is not None) else {})
    lt_ix = ({d_: k_ for k_, d_ in enumerate(days)} if low_trail_days else {})
    last_brake_i = -10 ** 9   # (1) VOL BRAKE cooldown anchor

    def _cash_now() -> float:
        """Uninvested cash = equity at cost basis minus open cost basis. Adds
        back split_pnl, which _split_topup holds out of realized_total."""
        return (capital + contrib_total[0] + realized_total[0] + cash_credit[0]
                + sum(h_.get("split_pnl", 0.0) for h_ in holdings.values())
                - sum(h_["entry"] * h_["qty"] for h_ in holdings.values()))

    # ---- R5 (A) state. Sleeve ETF closes are loaded ONCE; SMA50 / vol21 at
    # index k use closes[0..k] only, and are always looked up at prev_day.
    _sl_px: dict = {}      # sym -> {date: close}
    _sl_ser: dict = {}     # sym -> (sorted dates, sma50 list, vol21 list)
    sleeve_prev_pos: dict = {}   # sym -> rupees held at prev_day close
    sleeve_last_w: dict = {}     # sym -> (weight, cap)
    _SLEEVE_SPEC = {
        "gold8":    {"GOLDBEES": (0.08, 0.40)},
        "gold10":   {"GOLDBEES": (0.10, 0.50)},
        "allw":     {"GOLDBEES": (0.08, 0.35), "LTGILTBEES": (0.06, 0.25),
                     "MON100": (0.10, 0.20)},
        "allw_agg": {"GOLDBEES": (0.11, 0.45), "LTGILTBEES": (0.08, 0.25),
                     "MON100": (0.14, 0.30)},
        # R6 (4) fast-brake sleeves: vol = max(vol10, vol21), see _sleeve_fb.
        "allw_def":   {"GOLDBEES": (0.06, 0.30), "LTGILTBEES": (0.05, 0.30),
                       "MON100": (0.07, 0.15)},
        "allw_bal":   {"GOLDBEES": (0.09, 0.45), "LTGILTBEES": (0.06, 0.25),
                       "MON100": (0.11, 0.25)},
        "allw_trend": {"GOLDBEES": (0.09, 0.45), "LTGILTBEES": (0.06, 0.25),
                       "MON100": (0.11, 0.25)},
        # R7 (1) downside-fast sleeves: (downside-vol target, cap), see _sleeve_df.
        "allw_df_bal": {"GOLDBEES": (0.065, 0.45), "LTGILTBEES": (0.045, 0.25),
                        "MON100": (0.080, 0.25)},
        "allw_df_def": {"GOLDBEES": (0.045, 0.35), "LTGILTBEES": (0.040, 0.30),
                        "MON100": (0.055, 0.20)},
        "gold_df":     {"GOLDBEES": (0.070, 0.50)},
    }
    _FB_SLEEVES = ("allw_def", "allw_bal", "allw_trend")
    _DF_SLEEVES = ("allw_df_bal", "allw_df_def", "gold_df")
    _sl_ser_df: dict = {}  # sym -> (dvol10 list, dvol21 list), same index as _sl_ser

    def _dsemi_ann(xs) -> float:
        """R7: annualized downside semi-deviation of a daily-return slice."""
        return ((sum(min(x, 0.0) ** 2 for x in xs) / len(xs)) ** 0.5
                * (252 ** 0.5)) if xs else 0.0
    _sl_ser_fb: dict = {}  # sym -> (vol10 list, sma100 list), same index as _sl_ser
    import bisect as _bisect
    if cash_sleeve and days:
        from datetime import timedelta as _sltd
        for _r in await pool.fetch(
                "SELECT symbol, time::date AS d, close FROM ohlcv_data "
                "WHERE symbol = ANY($1) AND time::date BETWEEN $2 AND $3 ORDER BY symbol, d",
                ["GOLDBEES", "LTGILTBEES", "MON100"],
                days[0] - _sltd(days=200), days[-1]):
            if _r["close"] is not None and float(_r["close"]) > 0:
                _sl_px.setdefault(_r["symbol"], {})[_r["d"]] = float(_r["close"])
        for _s, _m in _sl_px.items():
            _ds = sorted(_m)
            _cs = [_m[_d] for _d in _ds]
            _sma, _vol = [], []
            for _k in range(len(_cs)):
                _sma.append(sum(_cs[_k - 49:_k + 1]) / 50.0 if _k >= 49 else None)
                if _k >= 21:
                    _rr = [_cs[_j] / _cs[_j - 1] - 1.0 for _j in range(_k - 20, _k + 1)]
                    _mu = sum(_rr) / 21.0
                    _sd = (sum((x - _mu) ** 2 for x in _rr) / 20.0) ** 0.5
                    _vol.append(_sd * (252 ** 0.5))
                else:
                    _vol.append(None)
            _sl_ser[_s] = (_ds, _sma, _vol)
            if cash_sleeve in _FB_SLEEVES:
                _v10, _s100 = [], []
                for _k in range(len(_cs)):
                    _s100.append(sum(_cs[_k - 99:_k + 1]) / 100.0 if _k >= 99 else None)
                    if _k >= 10:
                        _rr = [_cs[_j] / _cs[_j - 1] - 1.0 for _j in range(_k - 9, _k + 1)]
                        _mu = sum(_rr) / 10.0
                        _sd = (sum((x - _mu) ** 2 for x in _rr) / 9.0) ** 0.5
                        _v10.append(_sd * (252 ** 0.5))
                    else:
                        _v10.append(None)
                _sl_ser_fb[_s] = (_v10, _s100)
            if cash_sleeve in _DF_SLEEVES:
                _d10, _d21 = [], []
                for _k in range(len(_cs)):
                    if _k >= 10:
                        _d10.append(_dsemi_ann([_cs[_j] / _cs[_j - 1] - 1.0
                                                for _j in range(_k - 9, _k + 1)]))
                    else:
                        _d10.append(None)
                    if _k >= 21:
                        _d21.append(_dsemi_ann([_cs[_j] / _cs[_j - 1] - 1.0
                                                for _j in range(_k - 20, _k + 1)]))
                    else:
                        _d21.append(None)
                _sl_ser_df[_s] = (_d10, _d21)
        logger.info("run %s: CASH SLEEVE %s loaded %s", run_id, cash_sleeve,
                    {s: len(m) for s, m in _sl_px.items()})

    def _sleeve_sig(sym: str, when):
        """(px, sma50, vol21) at the last bar <= when, or None."""
        ser = _sl_ser.get(sym)
        if not ser:
            return None
        k = _bisect.bisect_right(ser[0], when) - 1
        if k < 0 or ser[1][k] is None or ser[2][k] is None:
            return None
        return _sl_px[sym][ser[0][k]], ser[1][k], ser[2][k]

    def _sleeve_fb(sym: str, when):
        """R6 (4): (px, sma50, sma100|None, fb_vol) at the last bar <= when,
        fb_vol = max(vol10, vol21) (fallback vol21), or None."""
        ser = _sl_ser.get(sym)
        fb = _sl_ser_fb.get(sym)
        if not ser or not fb:
            return None
        k = _bisect.bisect_right(ser[0], when) - 1
        if k < 0 or ser[1][k] is None or ser[2][k] is None:
            return None
        v21 = ser[2][k]
        v10 = fb[0][k]
        fbv = max(v10, v21) if v10 is not None else v21
        return _sl_px[sym][ser[0][k]], ser[1][k], fb[1][k], fbv

    def _sleeve_df(sym: str, when):
        """R7 (1): (px, sma50, df_vol) at the last bar <= when, df_vol =
        max(dvol10, dvol21) (fallback dvol21) floored at 0.02, or None."""
        ser = _sl_ser.get(sym)
        dv = _sl_ser_df.get(sym)
        if not ser or not dv:
            return None
        k = _bisect.bisect_right(ser[0], when) - 1
        if k < 0 or ser[1][k] is None or dv[1][k] is None:
            return None
        d21 = dv[1][k]
        d10 = dv[0][k]
        dfv = max(d10, d21) if d10 is not None else d21
        return _sl_px[sym][ser[0][k]], ser[1][k], max(dfv, 0.02)

    _mtm_last_px: dict = {}    # sym -> last known close (MtM fallback)
    curve_rows: list = []      # [[iso_date, mtm_eq], ...] (pos_save_curve)
    own_mtm_hist: list = []    # rolling daily MtM equity (pos_own_ema_days)
    own_ema = [None]
    own_mtm = [None]

    async def _mtm_equity(when) -> float:
        """capital + contrib + realized (+ held-back split pnl) + cash_credit
        + open unrealized at `when` close (fallback: last close, then entry)."""
        unreal = 0.0
        if holdings:
            _cl = {r["symbol"]: float(r["close"]) for r in await pool.fetch(
                "SELECT symbol, close FROM ohlcv_data WHERE symbol = ANY($1) "
                "AND time::date=$2", list(holdings), when) if r["close"] is not None}
            for s_, h_ in holdings.items():
                c_ = _cl.get(s_)
                if c_ is not None and c_ > 0:
                    _mtm_last_px[s_] = c_
                else:
                    c_ = _mtm_last_px.get(s_) or h_["entry"]
                unreal += (c_ - h_["entry"]) * h_["qty"]
        return (capital + contrib_total[0] + realized_total[0] + cash_credit[0]
                + sum(h_.get("split_pnl", 0.0) for h_ in holdings.values()) + unreal)

    for i, day in enumerate(days):
        # ---- periodic contribution. Inert unless contrib_step > 0.
        if contrib_step:
            if _contrib_due is None:
                _y, _m = day.year, day.month + contrib_step
                _contrib_due = (_y + (_m - 1) // 12, (_m - 1) % 12 + 1)
            while (day.year, day.month) >= _contrib_due:
                contrib_total[0] += contrib_amount
                contrib_events.append((day, contrib_amount))
                _m = _contrib_due[1] + contrib_step
                _contrib_due = (_contrib_due[0] + (_m - 1) // 12, (_m - 1) % 12 + 1)
        if i % 25 == 0:
            await pool.execute("UPDATE backtest_runs SET progress_day=$1 WHERE id=$2",
                               i + 1, run_id)

        # ---- DAILY stop check. Runs on EVERY session, including rebalance days
        #      and before the rebalance itself, so a name that has already
        #      violated its stop is never carried into the rotation logic.
        if sl_mode != "none" and holdings:
            stopped: list[tuple[str, float, str]] = []
            for sym, h in holdings.items():
                row = series.get(sym, {}).get(day)
                if row is None:
                    continue
                px, ma = row
                h["peak"] = max(h.get("peak", px), px)
                if sl_arm > 0 and h["peak"] < h["entry"] * (1 + sl_arm / 100):
                    continue        # stop not armed yet (Martin-port, 2026-08-20)
                if sl_mode == "fixed" and px <= h["entry"] * (1 - sl_pct / 100):
                    stopped.append((sym, px, "SL_FIXED"))
                elif sl_mode == "trail" and px <= h["peak"] * (1 - sl_pct / 100):
                    stopped.append((sym, px, "SL_TRAIL"))
                elif ma_col and ma and px < ma:
                    stopped.append((sym, px, MA_STOPS[sl_mode][1]))
            for sym, px, reason in stopped:
                await close_out(sym, holdings.pop(sym), day, px, reason)

        # ================= DAILY ASYNCHRONOUS RISK GUARDS (2026-08-18) =========
        # Selection/ranking stays on the 21-session clock; RISK CONTROL runs
        # every session. Rationale (runs #772 vs harness): a regime break on
        # day 2 of a cycle previously sat unhedged for up to 19 sessions, which
        # is where the 39.5%-vs-20% drawdown gap came from.
        # Both guards decide on day T's close and FILL AT DAY T+1's OPEN —
        # never at T's close, which would be an unexecutable same-bar fill.
        nxt = days[i + 1] if i + 1 < len(days) else None
        force_rebalance = False

        # ---- EXIT LOCK retry: fill blocked sells at T+1 open if it is unlocked.
        if exit_lock and nxt is not None:
            for sym in [s for s, h in holdings.items() if h.get("lock")]:
                bar = await _lock_bar(sym, nxt)
                if not bar or bar[1] or bar[0] <= 0:
                    continue
                h = holdings[sym]
                lk = h["lock"]
                if lk["qty"] is None or lk["qty"] >= h["qty"]:
                    await close_out(sym, holdings.pop(sym), nxt, bar[0], lk["reason"])
                    continue
                part = dict(h)
                h.pop("lock")
                part["qty"] = lk["qty"]
                part["db_id"] = await _clone_trade_row(h, lk["qty"])
                await close_out(sym, part, nxt, bar[0], lk["reason"])
                h["qty"] -= lk["qty"]
                await pool.execute(
                    "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                    h["db_id"], h["qty"])

        if regime_ma and nxt is not None:
            today_on = regime_on.get(day, prev_regime_on[0])
            if prev_regime_on[0] and not today_on:
                # RISK-OFF transition -> liquidate the whole book at T+1 open.
                if holdings:
                    px = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                        "SELECT symbol, open FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2",
                        list(holdings), nxt)}
                    for sym in list(holdings):
                        if sym in px and px[sym] > 0:
                            await close_out(sym, holdings.pop(sym), nxt, px[sym],
                                            "REGIME_OFF")
                logger.info("run %s: REGIME OFF %s -> liquidated at %s open",
                            run_id, day, nxt)
            elif today_on and not prev_regime_on[0]:
                # RISK-ON transition -> re-enter immediately, do not wait for
                # the 21-session timer (spec 3.A).
                force_rebalance = True
                logger.info("run %s: REGIME ON %s -> forced re-entry", run_id, day)
            prev_regime_on[0] = today_on
            risk_off_today = not today_on
        else:
            risk_off_today = False

        # ---- daily ATR ceiling on held names (spec 3.B)
        if atr_max is not None and atr_daily_exit and holdings and nxt is not None:
            def _gain_pct(s: str) -> float | None:
                row = series.get(s, {}).get(day)
                ent = holdings[s].get("entry")
                if row and ent and ent > 0:
                    return (row[0] / ent - 1) * 100
                return None

            def _lookback(store: dict, s: str, n: int) -> list:
                """Last n available values for symbol s up to and including today."""
                out = []
                for k in range(i, max(-1, i - n), -1):
                    v = store.get(s, {}).get(days[k])
                    if v is not None:
                        out.append(v[0] if isinstance(v, tuple) else v)
                return out

            # ---- OPTION B: relative ATR expansion instead of a static ceiling.
            # Exits only when ATR is expanding against its OWN 20-session norm
            # AND price is below trend -- so a name expanding while it rallies is
            # left alone, which a static ceiling cannot distinguish.
            # NOTE ema_21 stands in for SMA-20 (stock_indicators has no SMA-20).
            if atr_rel_mult is not None:
                hot = []
                for s in holdings:
                    a_now = atr_series.get(s, {}).get(day)
                    hist = _lookback(atr_series, s, atr_window_days)
                    row = series.get(s, {}).get(day)
                    if not a_now or len(hist) < 10 or row is None:
                        continue
                    norm = sum(hist) / len(hist)
                    below_trend = row[1] is not None and row[0] < row[1]
                    if norm > 0 and (a_now / norm) > atr_rel_mult and below_trend:
                        hot.append(s)
            else:
                hot = [s for s in holdings
                       if (atr_series.get(s, {}).get(day) or 0) > atr_max]

            # ---- OPTION A: multi-session persistence. A single-day volatility
            # spike on a parabolic winner is noise; a structural breakdown
            # persists. Requires N consecutive breach sessions.
            if atr_persist_days > 1:
                survivors = []
                for s in hot:
                    n = atr_breach_run.get(s, 0) + 1
                    atr_breach_run[s] = n
                    if n >= atr_persist_days:
                        survivors.append(s)
                for s in list(atr_breach_run):
                    if s not in hot:
                        atr_breach_run.pop(s, None)
                hot = survivors

            # ---- OPTION D: structure shield. A position in profit ignores the
            # volatility test entirely and is invalidated by PRICE STRUCTURE
            # instead -- a close below the N-session low.
            if struct_low_days is not None:
                keep_hot, struct_hits = [], []
                for s in list(holdings):
                    g = _gain_pct(s)
                    row = series.get(s, {}).get(day)
                    if g is not None and g > 0:
                        lows = _lookback(series, s, struct_low_days + 1)
                        if row and len(lows) > struct_low_days and \
                                row[0] < min(lows[1:]):
                            struct_hits.append(s)
                        continue           # winners are exempt from the ATR test
                    if s in hot:
                        keep_hot.append(s)
                hot = keep_hot + [s for s in struct_hits if s not in keep_hot]

            if atr_exempt_gain is not None and hot:
                # spare the runners: a position already up this much is treated
                # as accelerating rather than breaking down
                keep_hot = []
                for s in hot:
                    row = series.get(s, {}).get(day)
                    ent = holdings[s].get("entry")
                    if row and ent and ent > 0:
                        if (row[0] / ent - 1) * 100 >= atr_exempt_gain:
                            continue
                    keep_hot.append(s)
                hot = keep_hot
            if hot:
                px = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", hot, nxt)}
                for sym in hot:
                    if sym not in px or px[sym] <= 0:
                        continue
                    # ---- OPTION C: partial trim. Sell only a fraction and keep
                    # the remainder exposed to the trend, re-evaluated at the
                    # next rebalance. The sold half is written as its OWN closed
                    # trade row so the MtM/equity reconstruction sees it; leaving
                    # it only in memory would silently understate realised P&L.
                    if atr_trim_pct < 100.0 and holdings[sym]["qty"] > 1:
                        h = holdings[sym]
                        sell_qty = int(h["qty"] * atr_trim_pct / 100.0)
                        if sell_qty >= 1:
                            if exit_lock and (h.get("lock") or (
                                    await _lock_bar(sym, nxt) or (0, False))[1]):
                                _queue_sell(h, sell_qty, nxt, "ATR_TRIM")
                                atr_breach_run.pop(sym, None)
                                continue
                            part = dict(h)
                            part["qty"] = sell_qty
                            part["db_id"] = await _clone_trade_row(h, sell_qty)
                            await close_out(sym, part, nxt, px[sym], "ATR_TRIM")
                            h["qty"] -= sell_qty
                            await pool.execute(
                                "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                                h["db_id"], h["qty"])
                            atr_breach_run.pop(sym, None)
                            continue
                    await close_out(sym, holdings.pop(sym), nxt, px[sym], "ATR_CEILING")

        # ---- 2026-12-15 BLOWOFF TRIM (opt-in, pos_blowoff_ext_x). Once per
        # holding: when close / SMA200 on day T is at or above the multiple,
        # sell pos_blowoff_trim_pct% at T+1 open. Same accounting as ATR_TRIM:
        # the sold slice is its own cloned closed row; close_out applies slip,
        # charges and (if pos_impact_coef is set) sell-side impact.
        if blowoff_ext is not None and holdings and nxt is not None:
            _cand = [s for s, h in holdings.items() if not h.get("blowoff_trimmed")]
            _bo = []
            if _cand:
                for r in await pool.fetch(
                        "SELECT symbol, close, sma_200 FROM stock_indicators "
                        "WHERE indicator_date=$1 AND symbol = ANY($2)", day, _cand):
                    if (r["close"] is not None and r["sma_200"] is not None
                            and float(r["sma_200"]) > 0
                            and float(r["close"]) / float(r["sma_200"]) >= blowoff_ext):
                        _bo.append(r["symbol"])
            if _bo:
                px = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", _bo, nxt)}
                for sym in _bo:
                    if sym not in holdings or px.get(sym, 0) <= 0:
                        continue           # no bar -> re-tested next session
                    h = holdings[sym]
                    sell_qty = int(h["qty"] * blowoff_trim_pct / 100.0)
                    if sell_qty < 1:
                        continue
                    h["blowoff_trimmed"] = True
                    if sell_qty >= h["qty"]:
                        await close_out(sym, holdings.pop(sym), nxt, px[sym], "BLOWOFF_TRIM")
                        atr_breach_run.pop(sym, None)
                        continue
                    if exit_lock and (h.get("lock") or (
                            await _lock_bar(sym, nxt) or (0, False))[1]):
                        _queue_sell(h, sell_qty, nxt, "BLOWOFF_TRIM")
                        continue
                    part = dict(h)
                    part["qty"] = sell_qty
                    part["db_id"] = await _clone_trade_row(h, sell_qty)
                    await close_out(sym, part, nxt, px[sym], "BLOWOFF_TRIM")
                    h["qty"] -= sell_qty
                    await pool.execute(
                        "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                        h["db_id"], h["qty"])

        # ---- 2026-09-09 LOWER-CIRCUIT / RED-VOLUME-BAR EXITS (opt-in).
        # Both fill at the NEXT session's open, never at the close that revealed
        # them. CAVEAT for the lower-circuit rule: a stock locked down today is
        # often locked down tomorrow too, and then there is no bid to sell into.
        # Filling at the next open therefore FLATTERS this rule; treat any
        # improvement it shows as an upper bound, not an expectation.
        if (lower_circuit_exit or redbar_ret is not None) and holdings and nxt is not None:
            flush = []
            await warm_bars_many(list(holdings), i)
            for sym in list(holdings):
                b = bars.get(sym, {}).get(day)
                if not b:
                    continue
                o, h, l, c, v = b
                if lower_circuit_exit:
                    _lk = _bar_lock(sym, i)
                    if lower_exit_mode == "next_tradeable":
                        # Queue on the locked session; only sell once the name
                        # actually trades again. This is what a real order can
                        # do -- there is no bid while it is locked down.
                        if _lk == -1:
                            _lc_wait.add(sym)
                            continue
                        if sym in _lc_wait:
                            _lc_wait.discard(sym)
                            if not circuit_exit_only_if_down or _down(sym, c):
                                flush.append((sym, "LOWER_CIRCUIT"))
                            continue
                    elif _lk == -1:
                        if not circuit_exit_only_if_down or _down(sym, c):
                            flush.append((sym, "LOWER_CIRCUIT"))
                        continue
                if redbar_ret is not None:
                    prev = None
                    for k in range(i - 1, max(-1, i - 6), -1):
                        pb = bars.get(sym, {}).get(days[k])
                        if pb:
                            prev = pb[3]
                            break
                    if not prev or prev <= 0:
                        continue
                    ret = (c / prev - 1) * 100
                    vols = []
                    for k in range(i - 1, max(-1, i - 21), -1):
                        pb = bars.get(sym, {}).get(days[k])
                        if pb and pb[4] > 0:
                            vols.append(pb[4])
                    vmean = sum(vols) / len(vols) if len(vols) >= 10 else None
                    if (ret <= redbar_ret and vmean and redbar_vol
                            and v >= redbar_vol * vmean
                            and (not circuit_exit_only_if_down or _down(sym, c))):
                        flush.append((sym, "RED_VOL_BAR"))
            if flush:
                _px = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2",
                    [f[0] for f in flush], nxt)}
                for sym, why in flush:
                    if sym in holdings and _px.get(sym, 0) > 0:
                        await close_out(sym, holdings.pop(sym), nxt, _px[sym], why)
                        atr_breach_run.pop(sym, None)

        # ---- ATR TRAILING STOP (2026-08-18). Chandelier-style: exit when the
        # close gives back mult x ATR% from the highest close since entry.
        # h["peak"] is maintained by the daily stop-check block above. Fills at
        # T+1 open, NOT the triggering close — a close-triggered rule cannot
        # actually be executed at the close that revealed it.
        if sl_mode == "atr_trail" and holdings and nxt is not None:
            hit = []
            for sym, h in holdings.items():
                row = series.get(sym, {}).get(day)
                a = atr_series.get(sym, {}).get(day)
                if row is None or not a:
                    continue
                px_close = row[0]
                if sl_arm > 0 and h.get("peak", px_close) < h["entry"] * (1 + sl_arm / 100):
                    continue        # stop not armed yet (Martin-port, 2026-08-20)
                if px_close <= h.get("peak", px_close) * (1 - sl_atr_mult * a / 100.0):
                    hit.append(sym)
            if hit:
                px = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", hit, nxt)}
                for sym in hit:
                    if sym in px and px[sym] > 0:
                        await close_out(sym, holdings.pop(sym), nxt, px[sym], "SL_ATR_TRAIL")

        # ---- TRAIL_NX (2026-12-08 lab): fixed % trailing stop on the close, filled at the T+1 open.
        if trail_nx and holdings and nxt is not None:
            _cl = {r["symbol"]: float(r["close"]) for r in await pool.fetch(
                "SELECT symbol, close FROM ohlcv_data WHERE symbol = ANY($1) AND time::date=$2",
                list(holdings), day)}
            _hit = []
            for sym, h in holdings.items():
                _c = _cl.get(sym)
                if not _c or _c <= 0:
                    continue
                h["tpk"] = max(h.get("tpk", float(h["entry"])), _c)
                if _c <= h["tpk"] * (1 - trail_nx / 100.0):
                    _hit.append(sym)
            if _hit:
                _po = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data WHERE symbol = ANY($1) AND time::date=$2", _hit, nxt)}
                for sym in _hit:
                    if sym in holdings and _po.get(sym, 0) > 0:
                        await close_out(sym, holdings.pop(sym), nxt, _po[sym], "TRAIL_NX")

        # ---- EARLY EXIT: tested once, on the close of the N-th session after
        # the entry fill; sells at the next open (close_out applies exit lock).
        if (early_on or doa_on) and holdings and nxt is not None:
            if not early_on:
                due = []
            elif early_cont:      # DD4: continuous window, sessions 1..N
                due = [s for s, h in holdings.items()
                       if "ee_day" in h and not h.get("ee_sell")
                       and 1 <= i - day_ix[h["ee_day"]] <= early_days]
            else:
                due = [s for s, h in holdings.items()
                       if "ee_day" in h and i - day_ix[h["ee_day"]] == early_days]
            doa_due = ([s for s, h in holdings.items()
                        if "ee_day" in h and not h.get("ee_sell")
                        and i - day_ix[h["ee_day"]] == doa_days] if doa_on else [])
            if due or doa_due:
                _due_set = set(due)
                _q = due if not doa_due else list(dict.fromkeys(due + doa_due))
                for r in await pool.fetch(
                        "SELECT symbol, close FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", _q, day):
                    h = holdings[r["symbol"]]
                    if (r["symbol"] in _due_set
                            and float(r["close"]) <= h["ee_px"] * (1 + early_ret / 100.0)):
                        h["ee_sell"] = True
                        if early_cont:
                            dd4_stats["ee_cont"] += 1
                    elif (doa_on and r["symbol"] in doa_due and r["close"] is not None
                          and float(r["close"]) <= h["ee_px"] * (1 + doa_ret / 100.0)):
                        h["ee_sell"] = True
                        dd4_stats["doa"] += 1
            sell = [s for s, h in holdings.items() if h.get("ee_sell")]
            if sell:
                px = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", sell, nxt)}
                for sym in sell:
                    if px.get(sym, 0) > 0:     # no bar -> retried next session
                        h = holdings.pop(sym)
                        h.pop("ee_sell")       # if locked, the lock queue owns it
                        await close_out(sym, h, nxt, px[sym], "EARLY_EXIT")
                        atr_breach_run.pop(sym, None)

        # ---- OUTBOX (d) STRUCTURAL N-DAY-LOW TRAIL (opt-in pos_low_trail_days).
        # Signal on day t's close: close_t < min(low over days[t-N .. t-1])
        # (today excluded), once held >= pos_low_trail_min_hold sessions since
        # the entry fill. Sells at the next open via close_out (exit lock applies).
        if low_trail_days and holdings and nxt is not None and i >= low_trail_days:
            _lt_c = [s for s, h in holdings.items()
                     if not h.get("lt_sell") and not h.get("lock")
                     and h["date"] in lt_ix and i - lt_ix[h["date"]] >= low_trail_min_hold]
            if _lt_c:
                for r in await pool.fetch(
                        "SELECT symbol, "
                        "  max(CASE WHEN time::date = $3 THEN close END)::float8 AS c, "
                        "  min(CASE WHEN time::date < $3 THEN low END)::float8 AS lo "
                        "FROM ohlcv_data WHERE symbol = ANY($1) "
                        "  AND time::date BETWEEN $2 AND $3 GROUP BY symbol",
                        _lt_c, days[i - low_trail_days], day):
                    if r["c"] is not None and r["lo"] is not None and r["c"] < r["lo"]:
                        holdings[r["symbol"]]["lt_sell"] = True
            _lt_s = [s for s, h in holdings.items() if h.get("lt_sell")]
            if _lt_s:
                px = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                    "SELECT symbol, open FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", _lt_s, nxt)}
                for sym in _lt_s:
                    if px.get(sym, 0) > 0:     # no bar -> retried next session
                        h = holdings.pop(sym)
                        h.pop("lt_sell")
                        ob_stats["lt"] += 1
                        await close_out(sym, h, nxt, px[sym], "LOW_TRAIL")
                        atr_breach_run.pop(sym, None)

        # ---- 2026-12-15 (4) DAY-N WINNER PYRAMID (opt-in, pos_probe_frac).
        # Tested once, on the close of the pyr_days-th session after the entry
        # fill (same ee_day/ee_px stamp as EARLY_EXIT). Up >= pyr_ret% -> add
        # probe_full_val * pyr_add_mult rupees at T+1 open through _split_topup
        # (slip, buy charges and, if set, impact on the added shares only).
        if probe_frac is not None and holdings and nxt is not None:
            _pdue = [s for s, h in holdings.items()
                     if not h.get("pyramided") and "ee_day" in h
                     and h["ee_day"] in day_ix
                     and i - day_ix[h["ee_day"]] == pyr_days]
            if _pdue:
                _pcl = {r["symbol"]: float(r["close"] or 0) for r in await pool.fetch(
                    "SELECT symbol, close FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", _pdue, day)}
                _pwin = []
                for s in _pdue:
                    h = holdings[s]
                    _c = _pcl.get(s, 0.0)
                    if _c > 0 and h["ee_px"] > 0 and (_c / h["ee_px"] - 1) * 100.0 >= pyr_ret:
                        h["pyramided"] = True
                        _pwin.append(s)
                if _pwin:
                    _ppo = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                        "SELECT symbol, open FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", _pwin, nxt)}
                    for s in _pwin:
                        h = holdings.get(s)
                        gross_px = _ppo.get(s, 0.0)
                        if h is None or h.get("lock") or gross_px <= 0:
                            continue
                        add_rs = min(max(_cash_now(), 0.0) * 0.95,
                                     h.get("probe_full_val", 0.0) * pyr_add_mult)
                        entry_px = round(gross_px * (1 + slip / 100), 2)
                        add_qty = int(add_rs / entry_px) if entry_px > 0 else 0
                        if add_qty < 1:
                            continue
                        add_cost = (_leg_cost(entry_px * add_qty, False, cfg)
                                    if charge_buy_costs else 0.0)
                        await _split_topup(h, add_qty, gross_px, entry_px, nxt, add_cost, s)

        # ---- 2026-12-15 R5 (C) SECOND-STAGE WINNER PYRAMID (opt-in,
        # pos_pyramid2_days, needs pos_probe_frac). Same ee_day/ee_px stamp and
        # identical accounting to Stage-1: tested once on the close of the
        # pyr2_days-th session after the entry fill, added at T+1 open.
        if (pyr2_days is not None and probe_frac is not None
                and holdings and nxt is not None):
            _p2due = [s for s, h in holdings.items()
                      if not h.get("pyramided2") and "ee_day" in h
                      and h["ee_day"] in day_ix
                      and i - day_ix[h["ee_day"]] == pyr2_days]
            if _p2due:
                _p2cl = {r["symbol"]: float(r["close"] or 0) for r in await pool.fetch(
                    "SELECT symbol, close FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2", _p2due, day)}
                _p2win = []
                for s in _p2due:
                    h = holdings[s]
                    _c = _p2cl.get(s, 0.0)
                    if _c > 0 and h["ee_px"] > 0 and (_c / h["ee_px"] - 1) * 100.0 >= pyr2_ret:
                        h["pyramided2"] = True
                        _p2win.append(s)
                if _p2win:
                    _p2po = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                        "SELECT symbol, open FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", _p2win, nxt)}
                    for s in _p2win:
                        h = holdings.get(s)
                        gross_px = _p2po.get(s, 0.0)
                        if h is None or h.get("lock") or gross_px <= 0:
                            continue
                        add_rs = min(max(_cash_now(), 0.0) * 0.95,
                                     h.get("probe_full_val", 0.0) * pyr2_add_mult)
                        entry_px = round(gross_px * (1 + slip / 100), 2)
                        add_qty = int(add_rs / entry_px) if entry_px > 0 else 0
                        if add_qty < 1:
                            continue
                        add_cost = (_leg_cost(entry_px * add_qty, False, cfg)
                                    if charge_buy_costs else 0.0)
                        await _split_topup(h, add_qty, gross_px, entry_px, nxt, add_cost, s)

        # ---- cash yield on uninvested capital (spec 3.A). Accrued daily on
        # (running equity - cost basis of open positions); with the book
        # liquidated in risk-off this is the whole account, which is the point.
        _mtm_pre = await _mtm_equity(day) if need_mtm else None
        _cc_before = cash_credit[0]
        if cash_annual > 0 and not cash_cal_days and not cash_sleeve:
            deployed = sum(h["entry"] * h["qty"] for h in holdings.values())
            idle = max(0.0, capital + contrib_total[0] + realized_total[0] + cash_credit[0] - deployed)
            cash_credit[0] += idle * (cash_annual / 100.0) / 365.0
        elif (cash_cal_days or cash_sleeve) and (cash_annual > 0 or cash_sleeve):
            # R5 (A): accrue for the calendar days since the previous session
            # (weekends/holidays), optionally routing idle cash through the
            # defensive ETF sleeve. Signals/weights use prev_day data only.
            deployed = sum(h["entry"] * h["qty"] for h in holdings.values())
            idle = max(0.0, capital + contrib_total[0] + realized_total[0] + cash_credit[0] - deployed)
            _pd = days[i - 1] if i > 0 else None
            cal_days = min(15, max(1, (day - _pd).days)) if _pd is not None else 1
            if not cash_sleeve or _pd is None:
                cash_credit[0] += idle * (cash_annual / 100.0) * cal_days / 365.0
            else:
                if _pd.weekday() == 4 or i == 1:
                    sleeve_last_w.clear()
                    for _s, (_tv, _cap) in (_SLEEVE_SPEC[cash_sleeve].items()
                                            if cash_sleeve in _FB_SLEEVES else ()):
                        # R6 (4) fast-brake sleeves (inert for legacy sleeves).
                        _sg = _sleeve_fb(_s, _pd)
                        if _sg is None:
                            continue
                        _px, _sma, _s100, _fbv = _sg
                        if _fbv is None or _fbv <= 0:
                            continue
                        if cash_sleeve == "allw_trend":
                            _a50 = _px > _sma
                            _a100 = _s100 is not None and _px > _s100
                            _tm = 1.0 if (_a50 and _a100) else 0.5 if (_a50 or _a100) else 0.0
                        else:
                            _tm = 1.0 if _px > _sma else 0.0
                        if _tm > 0:
                            sleeve_last_w[_s] = (_tm * min(1.0, _tv / _fbv), _cap)
                    for _s, (_dvt, _cap) in (_SLEEVE_SPEC[cash_sleeve].items()
                                             if cash_sleeve in _DF_SLEEVES else ()):
                        # R7 (1) downside-fast sleeves (inert for other sleeves).
                        _sg = _sleeve_df(_s, _pd)
                        if _sg is None:
                            continue
                        _px, _sma, _dfv = _sg
                        if _px > _sma:
                            sleeve_last_w[_s] = (min(1.0, _dvt / _dfv), _cap)
                    for _s, (_tv, _cap) in (_SLEEVE_SPEC[cash_sleeve].items()
                                            if cash_sleeve not in _FB_SLEEVES
                                            and cash_sleeve not in _DF_SLEEVES else ()):
                        _sg = _sleeve_sig(_s, _pd)
                        if _sg is None:
                            continue
                        _px, _sma, _v21 = _sg
                        if _px > _sma and _v21 > 0:
                            sleeve_last_w[_s] = (min(1.0, _tv / _v21), _cap)
                    _wsum = sum(w for w, _ in sleeve_last_w.values())
                    if _wsum > 1.0:
                        for _s in sleeve_last_w:
                            _w, _cap = sleeve_last_w[_s]
                            sleeve_last_w[_s] = (_w / _wsum, _cap)
                    # R7 (2) PORTFOLIO JOINT DOWNSIDE-VOL GUARD: scale the ETF
                    # weights down when the total MtM curve's downside vol (pct,
                    # max of 10d/21d) exceeds the cap; freed cash earns cash_annual.
                    if port_dvol_cap is not None and len(port_rets) >= 21:
                        _p_dvol = max(_dsemi_ann(port_rets[-10:]),
                                      _dsemi_ann(port_rets[-21:])) * 100.0
                        if _p_dvol > port_dvol_cap:
                            _pf = port_dvol_cap / _p_dvol
                            for _s in sleeve_last_w:
                                _w, _cap = sleeve_last_w[_s]
                                sleeve_last_w[_s] = (_w * _pf, _cap)
                tot_eq = _mtm_pre
                rem_idle = idle
                _tgt: dict = {}
                for _s, (_w, _cap) in sleeve_last_w.items():
                    _a = max(0.0, min(idle * _w, tot_eq * _cap, rem_idle))
                    _tgt[_s] = _a
                    rem_idle -= _a
                switch_cost = 0.00075 * sum(
                    abs(_tgt.get(_s, 0.0) - sleeve_prev_pos.get(_s, 0.0))
                    for _s in set(_tgt) | set(sleeve_prev_pos))
                etf_pnl = 0.0
                sleeve_prev_pos.clear()
                for _s, _a in _tgt.items():
                    _m = _sl_px.get(_s, {})
                    _p0, _p1 = _m.get(_pd), _m.get(day)
                    _r = (_p1 / _p0 - 1.0) if (_p0 and _p1) else 0.0
                    etf_pnl += _a * _r
                    if _a > 0:
                        sleeve_prev_pos[_s] = _a * (1.0 + _r)
                cash_pnl = rem_idle * (cash_annual / 100.0) * cal_days / 365.0
                cash_credit[0] += etf_pnl + cash_pnl - switch_cost

        # ---- R5 (A)/(B): today's MtM equity -> curve dump and own-curve EMA.
        if need_mtm:
            _mtm_eq = _mtm_pre + (cash_credit[0] - _cc_before)
            if port_dvol_cap is not None:
                _mtm_prev = own_mtm[0]
                if _mtm_prev is not None and _mtm_prev > 0:
                    port_rets.append(_mtm_eq / _mtm_prev - 1.0)
                    if len(port_rets) > 252:
                        del port_rets[:-252]
            own_mtm[0] = _mtm_eq
            if cppi_floor_dd is not None:
                cppi_peak[0] = max(cppi_peak[0], _mtm_eq)
            if save_curve:
                curve_rows.append([day.isoformat(), round(_mtm_eq, 2)])
            if save_diag:
                _inv_mv = sum((_mtm_last_px.get(s_) or h_["entry"]) * h_["qty"]
                              for s_, h_ in holdings.items())
                diag_daily.append([day.isoformat(), round(_mtm_eq, 2),
                                   round(_inv_mv, 2), len(holdings)])
            if own_ema_days:
                own_mtm_hist.append(_mtm_eq)
                if len(own_mtm_hist) > own_ema_days * 4:
                    del own_mtm_hist[:-own_ema_days * 4]
                _al = 2.0 / (own_ema_days + 1)
                own_ema[0] = (_mtm_eq if own_ema[0] is None
                              else _al * _mtm_eq + (1 - _al) * own_ema[0])

        # ---- H3: accumulate today's equal-weighted return of the held book.
        # Done for EVERY session (not just rebalances) so sigma_hat is estimated
        # from ~126 observations rather than the ~6 the flawed earlier version
        # had. A name with no quote today is skipped rather than treated as 0%,
        # which would bias the variance downward.
        if vol_target is not None and holdings and i > 0:
            prev = days[i - 1]
            rs = []
            for sym in holdings:
                s_ = series.get(sym)
                if not s_:
                    continue
                a_, b_ = s_.get(prev), s_.get(day)
                if a_ and b_ and a_[0] > 0:
                    rs.append(b_[0] / a_[0] - 1.0)
            if rs:
                book_daily_rets.append(sum(rs) / len(rs))

        # ---- 2026-12-15 (1) DAILY ASYMMETRIC VOLATILITY BRAKE (opt-in,
        # pos_daily_vol_brake_mult). Fast downside semi-deviation of the book's
        # own daily returns; when it exceeds vol_target * mult and the book is
        # overexposed vs min(max_lev, target/sigma_fast) by more than min_cut,
        # trim every holding pro-rata to keep_frac at T+1 open. Not on
        # rebalance days (the rebalance re-sizes anyway); cooldown vbrake_cd.
        if (vbrake_mult is not None and vol_target is not None
                and len(book_daily_rets) >= 60 and holdings and nxt is not None
                and not risk_off_today and (i - last_brake_i) >= vbrake_cd):
            _is_rebal_vb = force_rebalance or (
                (i in rebal_days_set) if rebal_days_set is not None
                else (i - phase_days) % rebalance_days == 0)
            _wvb = book_daily_rets[-vbrake_lb:] if vbrake_lb > 0 else []
            if not _is_rebal_vb and _wvb:
                sigma_fast = ((sum(min(x, 0.0) ** 2 for x in _wvb) / len(_wvb)) ** 0.5
                              * (252 ** 0.5) * 100.0)
                if sigma_fast > 0 and sigma_fast > vol_target * vbrake_mult:
                    _vcl = {r["symbol"]: float(r["close"] or 0) for r in await pool.fetch(
                        "SELECT symbol, close FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), day)}
                    open_val = 0.0
                    unreal = 0.0
                    for s, h in holdings.items():
                        _c = _vcl.get(s) or h["entry"]
                        open_val += _c * h["qty"]
                        unreal += (_c - h["entry"]) * h["qty"]
                    tot_eq = (capital + contrib_total[0] + realized_total[0] + cash_credit[0]
                              + sum(h.get("split_pnl", 0.0) for h in holdings.values())
                              + unreal)
                    cur_exp = open_val / tot_eq if tot_eq > 0 else 0.0
                    tgt_exp = min(vol_max_lev, vol_target / sigma_fast)
                    if cur_exp > 0 and cur_exp > tgt_exp + vbrake_min_cut:
                        keep_frac = max(0.15, tgt_exp / cur_exp)
                        _vpo = {r["symbol"]: float(r["open"] or 0) for r in await pool.fetch(
                            "SELECT symbol, open FROM ohlcv_data "
                            "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), nxt)}
                        for s, h in list(holdings.items()):
                            if _vpo.get(s, 0.0) <= 0:
                                continue
                            sell_qty = h["qty"] - int(h["qty"] * keep_frac)
                            if sell_qty < 1 or sell_qty >= h["qty"]:
                                continue
                            if exit_lock and (h.get("lock") or (
                                    await _lock_bar(s, nxt) or (0, False))[1]):
                                _queue_sell(h, sell_qty, nxt, "VOL_BRAKE_TRIM")
                                continue
                            part = dict(h)
                            part["qty"] = sell_qty
                            part["db_id"] = await _clone_trade_row(h, sell_qty)
                            await close_out(s, part, nxt, _vpo[s], "VOL_BRAKE_TRIM")
                            h["qty"] -= sell_qty
                            await pool.execute(
                                "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                                h["db_id"], h["qty"])
                        last_brake_i = i
                        logger.info("run %s: VOL BRAKE %s sigma_fast=%.1f cur_exp=%.2f "
                                    "tgt_exp=%.2f keep=%.2f", run_id, day, sigma_fast,
                                    cur_exp, tgt_exp, keep_frac)

        # ---- DEFERRED PATTERN ENTRY: try to fill anything still pending.
        # Runs every session, before the rebalance guard.
        if entry_pattern is not None and pending and i > 0:
            prev_day = days[i - 1]
            _prev_high_mode = entry_pattern.upper() == "PREV_HIGH"
            want_pat = None if (_prev_high_mode
                                or entry_pattern.lower() == "any") else [
                p.strip() for p in entry_pattern.split(",")]
            if _prev_high_mode:
                _miss = [_s for _s in pending
                         if _ph_end.get(_s) is None or day > _ph_end[_s]]
                if _miss:
                    _j1 = min(i + (entry_wait_days or rebalance_days) + 2,
                              len(days) - 1)
                    _lo, _hi = days[max(0, i - 1)], days[_j1]
                    for _rr in await pool.fetch(
                            "SELECT symbol, time::date AS d, open, high "
                            "FROM ohlcv_data "
                            "WHERE symbol = ANY($1) "
                            "AND time::date BETWEEN $2 AND $3",
                            _miss, _lo, _hi):
                        _ph_cache.setdefault(_rr["symbol"], {})[_rr["d"]] = (
                            float(_rr["open"] or 0), float(_rr["high"] or 0))
                    for _s in _miss:
                        _ph_cache.setdefault(_s, {})
                        _ph_end[_s] = _hi
                rows_p = []
                for _s in list(pending):
                    _c = _ph_cache.get(_s) or {}
                    _t, _y = _c.get(day), _c.get(prev_day)
                    if not _t or not _y:
                        continue
                    rows_p.append({"symbol": _s, "o_open": _t[0],
                                   "o_high": _t[1], "pattern": None,
                                   "entry_lvl": _y[1]})
            elif _prev_high_mode:
                # PREV_HIGH (2026-09-11): stop-buy above the PREVIOUS SESSION'S
                # HIGH, for every pending name -- no stock_entry_patterns join.
                # The 2026-08-29 study required a pattern bar; since 60% of bars
                # print one, that filtered almost nothing (2030 of 2032 trades
                # still filled) and merely paid a premium above the bar high.
                # This variant's selectivity comes ONLY from the wait window:
                # a name that cannot take out yesterday's high inside the window
                # is never bought and its slot stays empty for the cycle.
                rows_p = await pool.fetch(
                    "SELECT o.symbol, o.open AS o_open, o.high AS o_high, "
                    "       NULL::text AS pattern, pv.high AS entry_lvl "
                    "FROM ohlcv_data o "
                    "JOIN ohlcv_data pv "
                    "  ON pv.symbol = o.symbol AND pv.time::date = $2 "
                    "WHERE o.symbol = ANY($1) AND o.time::date = $3",
                    list(pending), prev_day, day)
            else:
                rows_p = await pool.fetch(
                    "SELECT o.symbol, o.open AS o_open, o.high AS o_high, "
                    "       p.pattern, p.entry_lvl "
                    "FROM ohlcv_data o "
                    "JOIN stock_entry_patterns p "
                    "  ON p.symbol = o.symbol AND p.signal_date = $2 "
                    "WHERE o.symbol = ANY($1) AND o.time::date = $3",
                    list(pending), prev_day, day)
            for rp in rows_p:
                sym = rp["symbol"]
                if sym not in pending or sym in holdings:
                    continue
                # HARD BOOK CAP (2026-09-11). The 2026-08-29 study had to discard
                # runs #31406/#31410/#31411 because pending fills pushed the book
                # to 60-90 concurrent positions against a top_n of 30, and the
                # BROKEN run posted the batch's best CAGR. Without this line a
                # deferred-entry result cannot be trusted at all.
                if len(holdings) >= top_n:
                    break
                if want_pat and rp["pattern"] not in want_pat:
                    continue
                lvl = float(rp["entry_lvl"] or 0)
                hi = float(rp["o_high"] or 0)
                op_ = float(rp["o_open"] or 0)
                if lvl <= 0 or hi < lvl:
                    continue          # breakout level never traded
                if _prev_high_mode and hi <= lvl:
                    continue          # must trade STRICTLY above yesterday's high
                gross = max(lvl, op_) if op_ > lvl else lvl
                pd_ = pending.pop(sym)
                entry = round(gross * (1 + slip / 100), 2)
                qty = int(pd_["alloc"] / entry) if entry > 0 else 0
                if qty <= 0:
                    continue
                imp = None
                if impact_coef is not None:
                    imp = await _impact_pct(sym, day, entry * qty)
                    _base = entry
                    entry = round(_base * (1 + imp / 100), 2)
                    qty = int(pd_["alloc"] / entry)
                    if qty <= 0:
                        continue
                    _impact_book("buy", imp, (entry - _base) * qty)
                risk = max(entry - pd_["sma"], 0.01)
                row = await pool.fetchrow(
                    """
                    INSERT INTO backtest_trades
                      (run_id, symbol, quant_rank, signal_date, entry_trigger_price,
                       structural_sl, risk_per_share, quantity, entry_type, status,
                       entry_fill_date, entry_fill_price, realized_pnl, gross_pnl)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'PATTERN_ENTRY','OPEN',$9,$10,$11,0)
                    RETURNING id
                    """,
                    run_id, sym, pd_["rank"], pd_["signal_day"], round(gross, 2),
                    round(pd_["sma"], 2), round(risk, 2), qty, day, entry,
                    round(-_leg_cost(entry * qty, False, cfg), 2))
                holdings[sym] = {"entry": entry, "gross_entry": gross, "qty": qty,
                                 "date": day, "risk": risk, "db_id": row["id"],
                                 "peak": entry,
                                 "bc_ps": (_leg_cost(entry * qty, False, cfg) / qty
                                           if charge_buy_costs and qty else 0.0)}
                if imp is not None:
                    holdings[sym]["imp_buy"] = imp
                    await _impact_meta(row["id"], "impact_buy_pct", imp)
                if early_on or probe_frac is not None:
                    holdings[sym].update(ee_day=day, ee_px=entry)
                if probe_frac is not None:
                    holdings[sym].update(probe_full_val=pd_.get("probe_full", pd_["alloc"]),
                                         pyramided=False)
                await warm_series(sym)
                await warm_atr(sym)
            # expire stale candidates; BACKFILL replaces each with the next
            # buffer name under the same breakout rule and a fresh window.
            for sym in [k for k, v in pending.items() if v["expires"] <= day]:
                _dead = pending.pop(sym, None)
                if not (entry_backfill and _dead and reserve):
                    continue
                if len(holdings) + len(pending) >= top_n:
                    continue          # book already full or fully spoken for
                while reserve:
                    _rep, _rep_rank = reserve.pop(0)
                    if _rep in holdings or _rep in pending:
                        continue
                    _k2 = min(i + (entry_wait_days or rebalance_days), len(days) - 1)
                    # The replacement inherits the dead candidate's allocation,
                    # so the book's sizing is unchanged -- only WHICH name fills
                    # the slot changes. That is the variable under test.
                    pending[_rep] = {"alloc": _dead["alloc"],
                                     **({"probe_full": _dead["probe_full"]}
                                        if "probe_full" in _dead else {}),
                                     "sma": float(sma_by_sym.get(_rep) or 0),
                                     "rank": _rep_rank,
                                     "signal_day": _dead["signal_day"],
                                     "expires": days[_k2]}
                    break

        # ---- 2026-11-06 BREADTH-RECOVERY TOP-UP (pos_b200_recover_topup).
        # Pre-registered: claude/2026-11-06-RECOVER-TOPUP-preregistration.md.
        # Prev session b200 in [band_lo, band_hi) and today >= band_hi -> top up
        # every holding pro-rata at T+1 open so the held set reaches full size
        # (equity * n_held / top_n). Skipped on scheduled rebalance days and
        # while risk-off. Ranking and exits untouched. False = inert.
        if recover_topup and b200_mid_cut is not None and nxt is not None:
            _b = await pool.fetchval(
                "SELECT AVG(CASE WHEN close > sma_200 THEN 100.0 ELSE 0 END) "
                "FROM stock_indicators WHERE indicator_date=$1 "
                "AND turnover_1m_avg_cr >= $2 AND sma_200 IS NOT NULL",
                day, min_turnover)
            if _b is not None:
                _b = float(_b)
                _is_rebal = (i - phase_days) % rebalance_days == 0
                if (_b >= b200_band_hi and rt_prev_inband[0] and holdings
                        and not risk_off_today and not _is_rebal):
                    _bc = capital
                    if compounding:
                        _bc = max(comp_floor, capital + contrib_total[0] + realized_total[0] + cash_credit[0])
                        if comp_ceiling is not None:
                            _bc = min(_bc, comp_ceiling)
                    if cash_buffer_pct:
                        _bc *= (1 - cash_buffer_pct / 100.0)
                    _tgt = _bc * len(holdings) / float(top_n)
                    _px = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                        "SELECT symbol, open FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), nxt)}
                    _mv = {s2: h2["qty"] * _px[s2] for s2, h2 in holdings.items()
                           if s2 in _px and _px[s2] > 0}
                    _cur = sum(_mv.values())
                    _added = 0.0
                    if _cur > 0 and _tgt > _cur * 1.05:
                        _short = _tgt - _cur
                        for s2 in _mv:
                            h2 = holdings[s2]
                            if h2.get("lock"):
                                continue    # sell still queued
                            add_qty = int((_short * (_mv[s2] / _cur))
                                          / max(_px[s2] * (1 + slip / 100), 0.01))
                            if add_qty < 1:
                                continue
                            gross_px = _px[s2]
                            entry_px = round(gross_px * (1 + slip / 100), 2)
                            add_cost = (_leg_cost(entry_px * add_qty, False, cfg)
                                        if charge_buy_costs else 0.0)
                            await _split_topup(h2, add_qty, gross_px, entry_px, nxt, add_cost, s2)
                            _added += entry_px * add_qty
                    rt_events.append((str(day), round(_b, 1), len(holdings), round(_cur), round(_tgt), round(_added)))
                    try:
                        with open(f"/tmp/rtopup_{run_id}.csv", "a") as _f:
                            _f.write(",".join(map(str, rt_events[-1])) + "\n")
                    except Exception:
                        pass
                rt_prev_inband[0] = b200_band_lo <= _b < b200_band_hi

        # ---- 2026-11-06 TWO-WAY DAILY RESIZE (pos_b200_daily_resize).
        # Pre-registered: claude/2026-11-06-DAILY-RESIZE-preregistration.md.
        # On any b200 band-state change (in [lo,hi) <-> out), resize the held
        # set pro-rata at T+1 open to equity * n_held/top_n * (mid_cut if in
        # band else 1.0). 5% deadband. Skipped on rebalance days / risk-off.
        if daily_resize and b200_mid_cut is not None and nxt is not None:
            _b2 = await pool.fetchval(
                "SELECT AVG(CASE WHEN close > sma_200 THEN 100.0 ELSE 0 END) "
                "FROM stock_indicators WHERE indicator_date=$1 "
                "AND turnover_1m_avg_cr >= $2 AND sma_200 IS NOT NULL",
                day, min_turnover)
            if _b2 is not None:
                _in2 = b200_band_lo <= float(_b2) < b200_band_hi
                _is_rebal2 = (i - phase_days) % rebalance_days == 0
                if (rs_prev_in[0] is not None and _in2 != rs_prev_in[0] and holdings
                        and not risk_off_today and not _is_rebal2):
                    _bc2 = capital
                    if compounding:
                        _bc2 = max(comp_floor, capital + contrib_total[0] + realized_total[0] + cash_credit[0])
                        if comp_ceiling is not None:
                            _bc2 = min(_bc2, comp_ceiling)
                    if cash_buffer_pct:
                        _bc2 *= (1 - cash_buffer_pct / 100.0)
                    _tgt2 = _bc2 * len(holdings) / float(top_n) * (b200_mid_cut if _in2 else 1.0)
                    _px2 = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                        "SELECT symbol, open FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), nxt)}
                    _mv2 = {s2: h2["qty"] * _px2[s2] for s2, h2 in holdings.items()
                            if s2 in _px2 and _px2[s2] > 0}
                    _cur2 = sum(_mv2.values())
                    _act = "none"
                    if _cur2 > 0 and _tgt2 > _cur2 * 1.05:
                        _act = "up"
                        _short2 = _tgt2 - _cur2
                        for s2 in _mv2:
                            h2 = holdings[s2]
                            if h2.get("lock"):
                                continue    # sell still queued
                            add_qty = int((_short2 * (_mv2[s2] / _cur2))
                                          / max(_px2[s2] * (1 + slip / 100), 0.01))
                            if add_qty < 1:
                                continue
                            gross_px = _px2[s2]
                            entry_px = round(gross_px * (1 + slip / 100), 2)
                            add_cost = (_leg_cost(entry_px * add_qty, False, cfg)
                                        if charge_buy_costs else 0.0)
                            await _split_topup(h2, add_qty, gross_px, entry_px, nxt, add_cost, s2)
                    elif _cur2 > 0 and _tgt2 < _cur2 * 0.95:
                        _act = "down"
                        _frac2 = 1.0 - _tgt2 / _cur2
                        for s2, h2 in list(holdings.items()):
                            if s2 not in _mv2:
                                continue
                            sell_qty = int(h2["qty"] * _frac2)
                            if sell_qty < 1:
                                continue
                            if sell_qty >= h2["qty"]:
                                await close_out(s2, holdings.pop(s2), nxt, _px2[s2], "B200_TRIM")
                                continue
                            if exit_lock and (h2.get("lock") or (
                                    await _lock_bar(s2, nxt) or (0, False))[1]):
                                _queue_sell(h2, sell_qty, nxt, "B200_TRIM")
                                continue
                            part = dict(h2)
                            part["qty"] = sell_qty
                            part["db_id"] = await _clone_trade_row(h2, sell_qty)
                            await close_out(s2, part, nxt, _px2[s2], "B200_TRIM")
                            h2["qty"] -= sell_qty
                            await pool.execute(
                                "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                                h2["db_id"], h2["qty"])
                    try:
                        with open(f"/tmp/rsize_{run_id}.csv", "a") as _f:
                            _f.write(f"{day},{float(_b2):.1f},{_act},{round(_cur2)},{round(_tgt2)}\n")
                    except Exception:
                        pass
                rs_prev_in[0] = _in2

        # ---- selection cadence: scheduled every rebalance_days, OR forced by
        # a risk-on transition. Frozen entirely while risk-off.
        if risk_off_today or nxt is None:
            continue
        if cov_guard_frac is not None:
            _hist = [cov_rows.get(days[k]) for k in range(max(i - 20, 0), i)]
            _hist = [x for x in _hist if x]
            _today = cov_rows.get(day)
            if _today is not None and _hist and _today < cov_guard_frac * (sum(_hist) / len(_hist)):
                logger.warning("run %s: %s has %d indicator rows vs %.0f trailing mean "
                               "- REBALANCE SKIPPED, book carried unchanged",
                               run_id, day, _today, sum(_hist) / len(_hist))
                if save_diag:
                    diag_ev.append(dict(d=day.isoformat(), t="cov", held=len(holdings),
                                        sched=((i - phase_days) % rebalance_days == 0)))
                continue
        if not force_rebalance:
            if rebal_days_set is not None:
                if i not in rebal_days_set:
                    continue
            elif exit_check_days is not None:
                # 2026-08-30 DECOUPLED CADENCE. The rebalance cycle was doing two
                # jobs at once: refreshing the ranking (buys) and firing rank-drop
                # exits. The frequency sweep showed the EXIT job is what sets the
                # optimum at 21 - the ranking signal itself does not decay to 126
                # sessions. This lets exits run on their own faster grid while buys
                # stay on the slower, cheaper one.
                if (i - phase_days) % rebalance_days != 0 and (i - phase_days) % exit_check_days != 0:
                    continue
            elif (i - phase_days) % rebalance_days != 0:
                continue
        buy_today = (force_rebalance or exit_check_days is None
                     or rebal_days_set is not None or (i - phase_days) % rebalance_days == 0)

        # composite path takes no LIMIT param — ranking must see the whole
        # candidate set before the top-buffer_n slice is taken in Python.
        if rank_mode == "clenow_pead_hyb":
            # OUTBOX (c): own eligibility set; composite_rs SQL is not used.
            raw = await pool.fetch(hyb_sql, day)
        else:
            raw = (await pool.fetch(rank_sql, day, min_turnover) if composite
                   else await pool.fetch(rank_sql, day, min_turnover, buffer_n))
        # 2026-09-10 EXTENSION PLACEMENT EXPERIMENT (pos_ext_mode).
        #   'buy'         default. Filter at the BUY step - the validated
        #                 placement: 21/21 phases, Calmar 20/21, +0.370pp CAGR.
        #   'pool'        (B) drop extended names from the candidate pool BEFORE
        #                 ranking, but NEVER a name currently held. The rank
        #                 ladder and the cross-sectional z-scores change; the
        #                 RANK_DROP exit is untouched.
        #   'pool_strict' (C) same, with no exemption. An extended HOLDING then
        #                 leaves the ranking entirely, its rank becomes infinite,
        #                 and the buffer test SELLS it. That converts an entry
        #                 filter into a FORCED EXIT - a materially different
        #                 strategy, tested because expecting it to be harmful is
        #                 not the same as measuring it.
        if max_extension is not None and ext_mode in ("pool", "pool_strict") and raw:
            _keep_rows = []
            for _r in raw:
                _s200 = _r["sma_200"]
                _over = (_s200 is not None and float(_s200) > 0
                         and float(_r["close"]) / float(_s200) >= max_extension)
                if _over and not (ext_mode == "pool" and _r["symbol"] in holdings):
                    continue
                _keep_rows.append(_r)
            raw = _keep_rows
        # One-shot proof that the residual-momentum join actually matched. 0%
        # here means every value is NULL, every name is neutralised to the same
        # cross-sectional mean, and the factor is doing nothing whatever the
        # weight says. stock_residual_momentum starts 2013-01-10, so a run
        # beginning earlier is legitimately uncovered at its first rebalance —
        # the count is logged rather than asserted for that reason.
        if resmom_w and composite and raw and not resmom_cov_logged:
            _hit = sum(1 for _r in raw if _r["resmom_val"] is not None)
            logger.info("run %s: resmom_%s w=%.2f — first rebalance %s: "
                        "%d/%d candidates carry a value (%.1f%% coverage)",
                        run_id, resmom_col, resmom_w, day, _hit, len(raw),
                        100.0 * _hit / len(raw))
            resmom_cov_logged = True
        # ATR as-of this rebalance, for inverse-vol sizing (HYP B). The
        # composite SELECT already carries atr_pct; the single-column path
        # does not, so fetch it only when actually needed.
        atr_at_rebal: dict = {}
        if size_mode in ("inverse_vol", "vantharp_low"):
            if composite:
                atr_at_rebal = {r["symbol"]: float(r["atr_pct"]) for r in raw
                                if r["atr_pct"] is not None}
            else:
                atr_at_rebal = {r["symbol"]: float(r["a"]) for r in await pool.fetch(
                    "SELECT symbol, atr_pct AS a FROM stock_indicators "
                    "WHERE indicator_date=$1 AND atr_pct IS NOT NULL", day)}
        sma_by_sym = {r["symbol"]: r["sma_200"] for r in raw}
        if rank_mode == "clenow_pead_hyb":
            ranked = await _score_hyb(raw, day, i, buffer_n)
        elif composite:
            ranked = _score_composite(raw, buffer_n)
        else:
            ranked = raw
        # Regime shield: when risk-off, hold NOTHING new and let the drop
        # logic below liquidate the book (keep set is empty), parking in cash.
        # Regime is now handled by the DAILY guard above (which liquidates on
        # the transition and `continue`s past this block while risk-off), so
        # reaching here already implies risk-on. The old rebalance-day-only
        # check that used to live here is gone — it was the 19-session lag.
        keep = {r["symbol"] for r in ranked}
        # single lookup per rebalance, shared by HYP F (cap) and HYP F2 (tilt)
        clus_of = _cluster_lookup(cluster_maps, day) if cluster_maps else {}
        if rank_persist:
            for _s in list(rank_miss):
                if _s not in holdings:
                    rank_miss.pop(_s, None)
            _spared = set()
            for _s in holdings:
                if _s in keep:
                    rank_miss.pop(_s, None)
                else:
                    rank_miss[_s] = rank_miss.get(_s, 0) + 1
                    if rank_miss[_s] < rank_persist:
                        _spared.add(_s)
            keep |= _spared

        # ---- 2026-12-15 (3) ASYMMETRIC RANK BUFFER + WINNER SHIELD (opt-in).
        # Modifies only the buffer test that feeds RANK_DROP; RS-exit,
        # LOSS-SWAP and MAX-HOLD below still apply on top.
        #   losers  (gain < 0):     must rank < pos_loser_buffer_n to stay
        #   winners (gain >= 15%):  may stay while rank < pos_winner_buffer_n
        #   shield  (gain >= X%):   stays while close > sma_50 on `day`
        if holdings and (loser_buffer_n is not None or winner_buffer_n is not None
                         or winner_shield_gain is not None):
            _rk0 = {r["symbol"]: n for n, r in enumerate(ranked)}
            if winner_buffer_n is not None and winner_buffer_n > len(ranked):
                # ranked is cut at buffer_n; widen it to see deeper ranks
                _wide = ((await _score_hyb(raw, day, i, winner_buffer_n))
                         if rank_mode == "clenow_pead_hyb"
                         else _score_composite(raw, winner_buffer_n) if composite
                         else await pool.fetch(rank_sql, day, min_turnover, winner_buffer_n))
                for n, r in enumerate(_wide):
                    _rk0.setdefault(r["symbol"], n)
            _bcl = {r["symbol"]: float(r["close"] or 0) for r in await pool.fetch(
                "SELECT symbol, close FROM ohlcv_data "
                "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), day)}
            _s50 = {}
            if winner_shield_gain is not None:
                _s50 = {r["symbol"]: (float(r["close"]) > float(r["sma_50"]))
                        for r in await pool.fetch(
                            "SELECT symbol, close, sma_50 FROM stock_indicators "
                            "WHERE indicator_date=$1 AND symbol = ANY($2) "
                            "AND close IS NOT NULL AND sma_50 IS NOT NULL",
                            day, list(holdings))}
            for _s, _h in holdings.items():
                _c = _bcl.get(_s, 0.0)
                if _c <= 0 or not _h["entry"] or _h["entry"] <= 0:
                    continue
                gain_pct = (_c / _h["entry"] - 1) * 100.0   # h["entry"] = cost basis
                _r = _rk0.get(_s, 10 ** 9)
                if loser_buffer_n is not None and gain_pct < 0 and _r >= loser_buffer_n:
                    keep.discard(_s)
                if winner_buffer_n is not None and gain_pct >= 15.0 and _r < winner_buffer_n:
                    keep.add(_s)
                if (winner_shield_gain is not None and gain_pct >= winner_shield_gain
                        and _s50.get(_s)):
                    keep.add(_s)

        # ---- HYP C: internal FACTOR BREADTH scaling (2026-08-18). Macro
        # index trend missed the 2025 momentum-factor crash entirely; this
        # measures the factor's OWN health — % of the liquid universe with a
        # positive 3-month return — and scales gross exposure 100/50/0.
        exposure = 1.0
        # R7 (3) defensive-brake flags for pos_lev_calm_only (set below).
        in_b200_chop = corr_fired = hb_fired = ema_fired = False
        if breadth_scaling:
            br = await pool.fetchval(
                "SELECT AVG(CASE WHEN pct_chg_3m > 0 THEN 1.0 ELSE 0.0 END) "
                "FROM stock_indicators WHERE indicator_date=$1 "
                "AND turnover_1m_avg_cr >= $2 AND pct_chg_3m IS NOT NULL",
                day, min_turnover)
            br = float(br or 1.0) * 100
            exposure = 1.0 if br >= 50 else (0.5 if br >= 35 else 0.0)

        # ---- Martin-port (2026-08-20): EQUITY-CURVE THROTTLE. MtM equity vs
        # its own running peak; below peak by dd_pct -> scale NEW-entry gross
        # exposure by cut. Mirrors weekly_equity_throttle_mode='dd_peak'.
        if eq_throttle_dd is not None:
            mtm = capital + contrib_total[0] + realized_total[0] + cash_credit[0]
            for _s, _h in holdings.items():
                _row = series.get(_s, {}).get(day)
                if _row is not None:
                    mtm += (_row[0] - _h["entry"]) * _h["qty"]
            eq_peak[0] = max(eq_peak[0], mtm)
            dd_now = (eq_peak[0] - mtm) / eq_peak[0] * 100.0 if eq_peak[0] > 0 else 0.0
            if eq_throttle_mode == "linear":
                frac = min(dd_now / eq_throttle_dd, 1.0)
                exposure *= 1.0 - (1.0 - eq_throttle_cut) * frac
            elif dd_now >= eq_throttle_dd:
                exposure *= eq_throttle_cut

        # ---- breadth-smile sizing: trim only the mid-band chop zone
        if b200_mid_cut is not None:
            _b200_sql = (
                "SELECT AVG(CASE WHEN close > sma_200 THEN 100.0 ELSE 0 END) "
                "FROM stock_indicators WHERE indicator_date=$1 "
                "AND turnover_1m_avg_cr >= $2 AND sma_200 IS NOT NULL"
                + ((" AND symbol IN (SELECT t.symbol FROM stock_indicators t WHERE t.indicator_date=$1 "
                    "AND t.turnover_1m_avg_cr IS NOT NULL ORDER BY t.turnover_1m_avg_cr DESC LIMIT "
                    + str(b200_top_n) + ")") if b200_top_n else ""))
            br200 = await pool.fetchval(_b200_sql, day, min_turnover)
            if br200 is not None and b200_band_lo <= float(br200) < b200_band_hi:
                _cut200 = b200_mid_cut
                # 2026-12-15 (5) DIRECTIONAL BREADTH-SMILE (opt-in): in-band but
                # breadth RISING vs ~10 sessions ago -> the milder rise_cut.
                if b200_dir_only:
                    br200_prev = await pool.fetchval(
                        _b200_sql, days[max(0, i - 10)], min_turnover)
                    if br200_prev is not None and float(br200) > float(br200_prev):
                        _cut200 = b200_rise_cut
                exposure *= _cut200
                in_b200_chop = True
        if mm_dist_mode == "resize":
            await _mm_prep()
            if mm_dist.get(day):
                exposure *= 0.60

        # ---- HYP E3: permanent / volatility-triggered cash buffer
        if cash_buffer_pct:
            exposure *= (1 - cash_buffer_pct / 100.0)

        # ---- H3: BARROSO VOLATILITY TARGETING. Scale gross exposure by the
        # ratio of the target vol to the book's OWN recently realised vol.
        # Requires >=60 daily observations before it engages, so the first few
        # months run unscaled rather than on a meaningless estimate.
        if vol_target is not None and len(book_daily_rets) >= 60:
            import statistics as _vst
            w_ = book_daily_rets[-vol_lb_days:]
            if vol_mode == "total":
                sd_ = _vst.stdev(w_) if len(w_) > 1 else 0.0
            else:
                def _dsemi(xs):
                    return (sum(min(x, 0.0) ** 2 for x in xs) / len(xs)) ** 0.5 if xs else 0.0
                f_ = book_daily_rets[-10:]
                if vol_mode == "downside":
                    sd_ = _dsemi(w_)
                elif vol_mode == "fast_brake":
                    sd_ = _vst.stdev(w_) if len(w_) > 1 else 0.0
                    if len(book_daily_rets) >= 10:
                        sd_ = max(_vst.stdev(f_), sd_)
                elif vol_mode == "downside_fast":
                    sd_ = max(_dsemi(f_), _dsemi(w_))
                else:
                    raise ValueError(f"unknown pos_vol_mode {vol_mode!r}")
            sigma_ann = sd_ * (252 ** 0.5) * 100.0
            eff_vt, eff_max_lev = vol_target, vol_max_lev
            # ---- R6 (1) CPPI-LITE: shrink the vol target with the tranche's
            # MtM drawdown from its own peak; leverage only near highs.
            if cppi_floor_dd is not None and cppi_floor_dd > 0 and own_mtm[0] is not None:
                _mtm_now = own_mtm[0]
                dd_now = ((cppi_peak[0] - _mtm_now) / cppi_peak[0] * 100.0
                          if cppi_peak[0] > 0 else 0.0)
                cushion_scale = max(cppi_min_scale, 1.0 - dd_now / cppi_floor_dd)
                eff_vt = vol_target * cushion_scale
                if dd_now > 2.0:
                    eff_max_lev = min(vol_max_lev, 1.0)
            if sigma_ann > 0:
                exposure *= min(eff_max_lev, eff_vt / sigma_ann)

        # ---- R6 (3) HOLDINGS PAIRWISE-CORRELATION CRASH BRAKE (opt-in,
        # pos_corr_brake_thresh): mean off-diagonal 21d return correlation.
        if corr_brake_thresh is not None and len(holdings) >= 6:
            import numpy as _cnp
            _cr_rows = await pool.fetch(
                "SELECT symbol, d, close FROM ("
                " SELECT symbol, time::date AS d, close, row_number() OVER "
                " (PARTITION BY symbol ORDER BY time DESC) AS rn FROM ohlcv_data "
                " WHERE symbol = ANY($1) AND time::date <= $2::date "
                " AND time::date >= $2::date - 60) q WHERE rn <= 22 ORDER BY symbol, d",
                list(holdings.keys()), day)
            _cr_px: dict = {}
            for r in _cr_rows:
                _cr_px.setdefault(r["symbol"], {})[r["d"]] = (
                    float(r["close"]) if r["close"] is not None and float(r["close"]) > 0
                    else None)
            _cr_days = sorted({d_ for m_ in _cr_px.values() for d_ in m_})[-22:]
            _cr_mat = []
            for _s, _m in _cr_px.items():
                _c = [_m.get(d_) for d_ in _cr_days]
                _rt = [(_c[j] / _c[j - 1] - 1.0) if (_c[j] and _c[j - 1]) else _cnp.nan
                       for j in range(1, len(_c))]
                if len(_rt) == 21 and sum(1 for x in _c if x) >= 18:
                    _cr_mat.append(_rt)
            if len(_cr_mat) >= 2:
                _a = _cnp.array(_cr_mat, dtype=float)
                # fill missing returns with 0 (symbol flat) for corrcoef safety
                _a = _cnp.where(_cnp.isnan(_a), 0.0, _a)
                _keep = _a.std(axis=1) > 0
                _a = _a[_keep]
                if _a.shape[0] >= 2:
                    with _cnp.errstate(invalid="ignore", divide="ignore"):
                        _cm = _cnp.corrcoef(_a)
                    _iu = _cnp.triu_indices(_cm.shape[0], k=1)
                    _off = _cm[_iu]
                    _off = _off[_cnp.isfinite(_off)]
                    if _off.size:
                        avg_corr = float(_off.mean())
                        if avg_corr >= corr_brake_thresh:
                            exposure *= corr_brake_cut
                            corr_fired = True

        # ---- 2026-12-15 R5 (B) OWN-CURVE EMA GATE (opt-in, pos_own_ema_days):
        # tranche MtM below the EMA of its own MtM -> exposure * own_ema_cut.
        if (own_ema_days and i >= own_ema_days and own_ema[0] is not None
                and own_mtm[0] is not None and own_mtm[0] < own_ema[0]):
            exposure *= own_ema_cut
            ema_fired = True
        # ---- R5 (B) HOLDINGS-BREADTH GATE (opt-in, pos_hold_breadth_min):
        # fraction of current holdings closing above their ema_21 today.
        if hold_breadth_min is not None and len(holdings) >= 5:
            _hb = await pool.fetch(
                "SELECT symbol, close, ema_21 FROM stock_indicators "
                "WHERE indicator_date=$1 AND symbol = ANY($2)", day, list(holdings))
            _hbv = [r for r in _hb if r["close"] is not None and r["ema_21"] is not None]
            if _hbv:
                _hfrac = sum(1 for r in _hbv
                             if float(r["close"]) > float(r["ema_21"])) / len(_hbv)
                if _hfrac < hold_breadth_min:
                    exposure *= hold_breadth_cut
                    hb_fired = True
        # ---- R7 (3) SMART CALM-MARKET LEVERAGE GATE (opt-in, pos_lev_calm_only):
        # no leverage (>1.0) on a rebalance day where any regime brake fired.
        if (lev_calm_only and vol_max_lev > 1.0 and exposure > 1.0
                and (in_b200_chop or corr_fired or hb_fired or ema_fired)):
            exposure = min(exposure, 1.0)

        # ---- HYP A: SECTOR CAP. Walk the ranking in order and skip a name
        # whose sector is already at its cap, taking the next-best from a
        # different sector instead (spec 2.A). NULL-sector names are exempt
        # (each treated as its own bucket) rather than lumped into one giant
        # pseudo-sector, which would falsely constrain unrelated stocks —
        # sector data covers only ~42% of the liquid universe, so this test
        # is a LOWER BOUND on the mechanism's true effect.
        if max_sector_pct or max_cluster_pct:
            per_pos_pct = 100.0 / top_n
            max_per_sector = (max(1, int(max_sector_pct // per_pos_pct))
                              if max_sector_pct else None)
            max_per_cluster = (max(1, int(max_cluster_pct // per_pos_pct))
                               if max_cluster_pct else None)
            sec_count: dict = {}
            clus_count: dict = {}
            for s in holdings:            # existing book counts toward both caps
                sec = sector_of.get(s)
                if sec: sec_count[sec] = sec_count.get(sec, 0) + 1
                cl = clus_of.get(s)
                if cl is not None: clus_count[cl] = clus_count.get(cl, 0) + 1
            want = []
            for r in ranked:
                s = r["symbol"]
                if len(want) >= top_n: break
                sec = sector_of.get(s)
                if sec and sec_count.get(sec, 0) >= max_per_sector:
                    continue
                cl = clus_of.get(s)
                if cl is not None and clus_count.get(cl, 0) >= max_per_cluster:
                    continue
                if sec: sec_count[sec] = sec_count.get(sec, 0) + 1
                if cl is not None: clus_count[cl] = clus_count.get(cl, 0) + 1
                want.append(s)
        else:
            want = [r["symbol"] for r in ranked][:top_n]

        # ---- HYP E2: RELATIVE-STRENGTH EXIT. Drop a holding whose composite
        # score sits below the median of the CURRENTLY HELD book, rather than
        # waiting for a full fall out of the buffer. Only meaningful with the
        # composite ranker (single-column ranking has no comparable score).
        if rs_exit_pct and composite and holdings:
            score_of = {r["symbol"]: r["mom"] for r in ranked}
            held_scores = sorted(score_of[s] for s in holdings if s in score_of)
            if len(held_scores) >= 4:
                cut = held_scores[int(len(held_scores) * rs_exit_pct / 100.0)]
                keep -= {s for s in holdings
                         if s in score_of and score_of[s] < cut}

        # ---- LOSS-SWAP: pick the single worst-losing survivor (2026-09-22)
        loser_swap_syms: set = set()
        if loser_swap and holdings:
            worst_sym, worst_gain = None, None
            for _s, _h in holdings.items():
                if _s not in keep:
                    continue  # already leaving this cycle as RANK_DROP
                _row = series.get(_s, {}).get(day)
                if _row is None:
                    continue
                _g = _row[0] / _h["entry"] - 1.0
                if worst_gain is None or _g < worst_gain:
                    worst_sym, worst_gain = _s, _g
            if worst_sym is not None and worst_gain < 0:
                keep.discard(worst_sym)
                loser_swap_syms.add(worst_sym)

        # ---- SELL anything that fell outside the buffer (or lost its SMA200,
        #      which removes it from the ranked set by construction) — or was
        #      picked by LOSS-SWAP above.
        maxhold_syms: set = set()
        if max_hold:
            _didx = {d_: k_ for k_, d_ in enumerate(days)}
            for _s, _h in holdings.items():
                if _s in keep and i - _didx.get(_h["date"], i) >= max_hold:
                    maxhold_syms.add(_s)
            for _s in maxhold_syms:
                keep.discard(_s)
                if reentry_cool:
                    mh_cool[_s] = i
            if maxhold_syms:
                try:
                    with open(f"/tmp/mxh_{run_id}.csv", "a") as _f:
                        for _s in maxhold_syms:
                            _f.write(f"{day},F,{_s}\n")
                except Exception:
                    pass
        drop = [s for s in holdings if s not in keep]
        if drop:
            px = {r["symbol"]: r for r in await pool.fetch(
                "SELECT symbol, open FROM ohlcv_data WHERE symbol = ANY($1) AND time::date=$2",
                drop, nxt)}
            for sym in drop:
                f = px.get(sym)
                if f is None:
                    stale = await last_close_on_or_before(sym, nxt)
                    if stale is None or stale <= 0:
                        continue            # never traded at all — nothing to mark
                    await close_out(sym, holdings.pop(sym), nxt, stale, "DELISTED")
                    logger.info("run %s: %s has no bar on %s — closed at its last "
                                "traded close %.2f rather than carried forever",
                                run_id, sym, nxt, stale)
                    continue
                _reason = ("LOSS_SWAP" if sym in loser_swap_syms
                           else "MAX_HOLD" if sym in maxhold_syms else "RANK_DROP")
                await close_out(sym, holdings.pop(sym), nxt, float(f["open"]),
                                _reason)

        # ---- BUY into free slots from the top of the ranking
        slots = top_n - len(holdings)
        _dg = None
        if save_diag:
            _dg = dict(d=day.isoformat(), t="rb", slots=slots, held=len(holdings),
                       buy=bool(buy_today), exp=round(float(exposure), 4),
                       cf=corr_fired, hb=hb_fired, ch=in_b200_chop, n_want=len(want))
            diag_ev.append(_dg)
        if slots > 0 and buy_today:
            buyable_syms = [s for s in want if s not in holdings]
            if _dg is not None:
                _dg["n0"] = len(buyable_syms)
            # OUTBOX (b): append ranks top_n+1..buffer_n as back-fill
            # candidates; they run through every gate below, and after the
            # Stage-2 gate only as many survive as Stage-2 rejected.
            bf_extra: set = set()
            if stage2_backfill and (entry_above_sma50 or entry_above_ema21):
                _ws = set(want)
                for r in ranked[:buffer_n]:
                    _s = r["symbol"]
                    if _s not in _ws and _s not in holdings:
                        bf_extra.add(_s)
                        buyable_syms.append(_s)
            if reentry_cool and mh_cool:
                buyable_syms = [s for s in buyable_syms
                                if not (s in mh_cool and i - mh_cool[s] < reentry_cool)]
            if earn_gate_days and buyable_syms and nxt is not None:
                from datetime import timedelta as _etd
                blocked_rows = await pool.fetch(
                    "SELECT DISTINCT symbol FROM earnings_filings "
                    "WHERE symbol = ANY($1) AND broadcast_date >= $2 "
                    "AND broadcast_date <= $3",
                    buyable_syms, nxt, nxt + _etd(days=earn_gate_days))
                blocked = {r["symbol"] for r in blocked_rows}
                buyable_syms = [s for s in buyable_syms if s not in blocked]
            if max_extension is not None and ext_mode == "buy" and buyable_syms:
                _ext = {r["symbol"]: (float(r["close"]) / float(r["sma_200"]))
                        for r in await pool.fetch(
                            "SELECT symbol, close, sma_200 FROM stock_indicators "
                            "WHERE indicator_date=$1 AND symbol = ANY($2) "
                            "AND sma_200 IS NOT NULL AND sma_200 > 0", day, buyable_syms)}
                buyable_syms = [x for x in buyable_syms
                                if _ext.get(x, 0.0) < max_extension]
            if max_runup_1m is not None and buyable_syms:
                _ru = {r["symbol"]: float(r["pct_chg_1m"]) for r in await pool.fetch(
                    "SELECT symbol, pct_chg_1m FROM stock_indicators "
                    "WHERE indicator_date=$1 AND symbol = ANY($2) "
                    "AND pct_chg_1m IS NOT NULL", day, buyable_syms)}
                _blk = [x for x in buyable_syms if _ru.get(x, 0.0) > max_runup_1m]
                if _blk:
                    try:
                        with open(f"/tmp/runup_{run_id}.csv", "a") as _f:
                            for x in _blk:
                                _f.write(f"{day},{x},{_ru[x]:.1f}\n")
                    except Exception:
                        pass
                buyable_syms = [x for x in buyable_syms if _ru.get(x, 0.0) <= max_runup_1m]
            if absmom_gate and buyable_syms:
                _am = {r["symbol"] for r in await pool.fetch(
                    "SELECT symbol FROM stock_indicators WHERE indicator_date=$1 AND symbol = ANY($2) "
                    "AND pct_chg_1y > 6 AND pct_chg_6m > 3", day, buyable_syms)}
                buyable_syms = [x for x in buyable_syms if x in _am]
            # ---- R6 (2) MINERVINI STAGE-2 ENTRY GATES (NEW buys only).
            if (entry_above_sma50 or entry_above_ema21) and buyable_syms:
                _st2 = {r["symbol"]: r for r in await pool.fetch(
                    "SELECT symbol, close, sma_50, ema_21 FROM stock_indicators "
                    "WHERE indicator_date=$1 AND symbol = ANY($2)", day, buyable_syms)}
                def _st2_bad(x):
                    r = _st2.get(x)
                    if r is None or r["close"] is None:
                        return False
                    c_ = float(r["close"])
                    if (entry_above_sma50 and r["sma_50"] is not None
                            and c_ <= float(r["sma_50"])):
                        return True
                    if (entry_above_ema21 and r["ema_21"] is not None
                            and c_ <= float(r["ema_21"])):
                        return True
                    return False
                if bf_extra:
                    _core = [x for x in buyable_syms if x not in bf_extra]
                    _ext = [x for x in buyable_syms if x in bf_extra]
                    if _dg is not None:
                        _dg["pre_st2"] = len(_core)
                    _core_ok = [x for x in _core if not _st2_bad(x)]
                    _n_rej = len(_core) - len(_core_ok)
                    _fill = [x for x in _ext if not _st2_bad(x)][:_n_rej]
                    ob_stats["bf"] += len(_fill)
                    buyable_syms = _core_ok + _fill
                    if _dg is not None:
                        _dg["st2"] = len(_core_ok)
                        _dg["bf"] = len(_fill)
                    bf_extra = set()
                else:
                    if _dg is not None:
                        _dg["pre_st2"] = len(buyable_syms)
                    buyable_syms = [x for x in buyable_syms if not _st2_bad(x)]
                    if _dg is not None:
                        _dg["st2"] = len(buyable_syms)
            if bf_extra:
                # Stage-2 block did not run (empty list) -> drop unused extras
                buyable_syms = [x for x in buyable_syms if x not in bf_extra]
            if jr50_block and buyable_syms and jr50_off.get(day):
                try:
                    with open(f"/tmp/jr50_{run_id}.csv", "a") as _f:
                        _f.write(f"{day},{len(buyable_syms[:slots])}\n")
                except Exception:
                    pass
                buyable_syms = []
            if max_bar_range is not None and buyable_syms:
                _rg = {r["symbol"]: (float(r["high"]) - float(r["low"])) / float(r["high"]) * 100.0
                       for r in await pool.fetch(
                           "SELECT symbol, high, low FROM ohlcv_data WHERE symbol = ANY($1) "
                           "AND time::date=$2 AND high > 0", buyable_syms, day)}
                _blk = [x for x in buyable_syms[:slots] if _rg.get(x, 0.0) > max_bar_range]
                if _blk:
                    try:
                        with open(f"/tmp/rng_{run_id}.csv", "a") as _f:
                            for x in _blk:
                                _f.write(f"{day},{x},{_rg[x]:.1f}\n")
                    except Exception:
                        pass
                if _dg is not None:
                    _dg["pre_rng"] = len(buyable_syms)
                buyable_syms = [x for x in buyable_syms if _rg.get(x, 0.0) <= max_bar_range]
                if _dg is not None:
                    _dg["rng"] = len(buyable_syms)
            if ca_min is not None and buyable_syms:
                _ca = {r["symbol"]: (r["qg"], r["ag"]) for r in await pool.fetch(
                    "SELECT DISTINCT ON (symbol) symbol, qg, ag FROM a5_ca_pit "
                    "WHERE symbol = ANY($1) AND bd < $2 AND ($2 - bdl) <= 185 "
                    "ORDER BY symbol, (typ = 'Consolidated') DESC, bd DESC", buyable_syms, day)}
                def _ca_bad(x):
                    q_, a_ = _ca.get(x, (None, None))
                    return (q_ is not None and q_ < ca_min) or (a_ is not None and a_ < ca_min)
                _blk = [x for x in buyable_syms[:slots] if _ca_bad(x)]
                if _blk:
                    try:
                        with open(f"/tmp/ca_{run_id}.csv", "a") as _f:
                            for x in _blk:
                                _f.write(f"{day},{x},{_ca[x][0]},{_ca[x][1]}\n")
                    except Exception:
                        pass
                buyable_syms = [x for x in buyable_syms if not _ca_bad(x)]
            if mm_dist_mode == "block" and buyable_syms:
                await _mm_prep()
                if mm_dist.get(day):
                    try:
                        with open(f"/tmp/mmb_{run_id}.csv", "a") as _f:
                            _f.write(f"{day},{len(buyable_syms[:slots])}\n")
                    except Exception:
                        pass
                    buyable_syms = []
            if mm_any_g and buyable_syms:
                _mm_before = list(buyable_syms)
                _mm_pass = set(await _mm_gate(buyable_syms, day))
                buyable_syms = [x for x in buyable_syms if x in _mm_pass]
                try:
                    with open(f"/tmp/mmg_{run_id}.csv", "a") as _f:
                        for x in _mm_before[:slots]:
                            if x not in _mm_pass:
                                _f.write(f"{day},B,{x}\n")
                        for x in buyable_syms[:slots]:
                            if x not in _mm_before[:slots]:
                                _f.write(f"{day},R,{x}\n")
                except Exception:
                    pass
            if circuit_entry_max is not None and buyable_syms:
                # Momentum ranking loves a circuit run; the same band that lets
                # a name gap +5% locked also traps it -5% locked on the way out,
                # with no bid. Blocks NEW entries only - a name already held is
                # untouched, so this cannot cause a forced sale.
                await warm_bars_many(buyable_syms, i)
                buyable_syms = [_s for _s in buyable_syms
                                if _upper_locks(_s, i) < circuit_entry_max]
            if entry_pattern is not None:
                pending.clear()
                reserve.clear()
            if max_per_sector_n and buyable_syms:
                # DD4: hard per-sector count cap; existing book counts once,
                # then each accepted candidate (in rank order) counts.
                _scnt: dict = {}
                for _s in holdings:
                    _sc = sector_of.get(_s)
                    if _sc:
                        _scnt[_sc] = _scnt.get(_sc, 0) + 1
                _keep_b = []
                for _s in buyable_syms:
                    _sc = sector_of.get(_s)
                    if _sc and _scnt.get(_sc, 0) >= max_per_sector_n:
                        if len(_keep_b) < slots:
                            dd4_stats["sec_skip"] += 1
                        continue
                    if _sc:
                        _scnt[_sc] = _scnt.get(_sc, 0) + 1
                    _keep_b.append(_s)
                buyable_syms = _keep_b
            adds = buyable_syms[:slots]
            if _dg is not None:
                _dg["adds"] = len(adds)
            if max_hold and maxhold_syms and adds:
                try:
                    with open(f"/tmp/mxh_{run_id}.csv", "a") as _f:
                        for _s in adds:
                            _f.write(f"{day},R,{_s}\n")
                except Exception:
                    pass
            if adds:
                # Buffer names available to replace a slot whose order never
                # fires. Bars/closes must be fetched for these too, or the
                # replacement cannot be priced.
                _rank_of = {r["symbol"]: n + 1 for n, r in enumerate(ranked)}
                trig_reserve = []
                if trig_pct is not None and trig_backfill:
                    trig_reserve = [x for x in buyable_syms[slots:]
                                    if _rank_of.get(x, 10 ** 9) <= buffer_n]
                cand = list(dict.fromkeys(list(adds) + trig_reserve))
                _place_idx = i + 1 + buy_delay_days
                _place_day = days[_place_idx] if _place_idx < len(days) else None
                fills = ({r["symbol"]: r for r in await pool.fetch(
                    "SELECT symbol, open, low, close, high FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2",
                    cand, _place_day)} if _place_day is not None else {})
                # Sessions the resting order can fire in: the placement session,
                # plus pos_trigger_carry_days more if the order is left resting.
                trig_sessions = [(_place_day, fills)] if _place_day is not None else []
                ref_close: dict = {}
                ref_high: dict = {}
                if trig_pct is not None and _place_day is not None:
                    _ref_day = days[_place_idx - 1] if (buy_delay_days > 0 and buy_delay_ref == "prev") else day
                    _refrows = await pool.fetch(
                        "SELECT symbol, close, high FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", cand, _ref_day)
                    ref_close = {r["symbol"]: float(r["close"]) for r in _refrows}
                    ref_high = {r["symbol"]: float(r["high"]) for r in _refrows if r["high"] is not None}
                    if trig_ref_days:
                        ref_high = {r["symbol"]: float(r["h"]) for r in await pool.fetch(
                            "SELECT symbol, max(high) AS h FROM ohlcv_data WHERE symbol = ANY($1) "
                            "AND time::date BETWEEN $2 AND $3 GROUP BY symbol",
                            cand, days[max(0, i - trig_ref_days + 1)], day) if r["h"] is not None}
                    for _j in (range(0) if brk_mode == "watch"
                               else range(_place_idx + 1, min(_place_idx + 1 + trig_carry, len(days)))):
                        _d = days[_j]
                        trig_sessions.append((_d, {r["symbol"]: r for r in await pool.fetch(
                            "SELECT symbol, open, low, high FROM ohlcv_data "
                            "WHERE symbol = ANY($1) AND time::date=$2", cand, _d)}))
                    # 2026-11-21 WATCH60: bars for the rolling-breakout window (+75 sessions lookback)
                    wbars: dict = {}
                    if brk_mode == "watch":
                        _w_end = days[min(len(days) - 1, i + 2 + trig_carry)]
                        for r in await pool.fetch(
                                "SELECT symbol, time::date AS d, open, close, high, volume FROM ohlcv_data "
                                "WHERE symbol = ANY($1) AND time::date BETWEEN $2 AND $3 ORDER BY symbol, time",
                                cand, days[max(0, i - 75)], _w_end):
                            wbars.setdefault(r["symbol"], []).append(
                                (r["d"], float(r["open"] or 0), float(r["close"] or 0),
                                 float(r["high"] or 0), float(r["volume"] or 0)))
                    gapchase_next_day = None
                    gapchase_next_bars: dict = {}
                    if gapchase and gapchase_next and i + 2 < len(days):
                        gapchase_next_day = days[i + 2]
                        gapchase_next_bars = {r["symbol"]: r for r in await pool.fetch(
                            "SELECT symbol, open FROM ohlcv_data "
                            "WHERE symbol = ANY($1) AND time::date=$2", cand, gapchase_next_day)}

                def _trigger_fill(sym):
                    """(fill_price, fill_date) or (None, None) if it never fires.

                    Mirrors the broker: the order fires the first session whose
                    range touches the trigger. A gap straight through it fills at
                    that session's open; otherwise the fill is at the trigger."""
                    if brk_mode == "watch":
                        w = wbars.get(sym) or []
                        _first = days[i + 1] if i + 1 < len(days) else None
                        _last = days[min(len(days) - 1, i + 1 + trig_carry)]
                        for k in range(50, len(w) - 1):
                            dk = w[k][0]
                            if _first is None or dk < _first or dk > _last:
                                continue
                            hi20 = max(x[3] for x in w[k - 20:k])
                            av50 = sum(x[4] for x in w[k - 50:k]) / 50.0
                            if w[k][2] > hi20 and av50 > 0 and w[k][4] >= 1.5 * av50:
                                o1 = w[k + 1][1]
                                if o1 > 0:
                                    _brk_rec((sym, "watch", o1 / w[k][2]))
                                    return o1 * (1 + trig_slip / 100.0), w[k + 1][0]
                        _brk_rec((sym, "wmiss", 0))
                        return None, None
                    ref = (ref_high if trig_basis == "high" else ref_close).get(sym)
                    if not ref or ref <= 0:
                        return None, None
                    trg = ref * (1 - trig_pct / 100.0)
                    if brk_mode == "breakout":
                        lim = trg * brk_lim
                        for _d, _bars in trig_sessions:
                            b = _bars.get(sym)
                            if b is None:
                                continue
                            o = float(b["open"] or 0)
                            lo = float(b["low"] or 0)
                            hi = float(b["high"] or 0)
                            if o <= 0 or hi <= 0:
                                continue
                            if o >= trg:
                                if o <= lim:
                                    _brk_rec((sym, "open", o / trg)); return o, _d
                                if lo <= lim:
                                    _brk_rec((sym, "lim", lim / trg)); return lim, _d
                                _brk_rec((sym, "dead", 0)); return None, None
                            if hi >= trg:
                                _brk_rec((sym, "trig", 1.0))
                                return trg * (1 + trig_slip / 100.0), _d
                        _brk_rec((sym, "miss", 0))
                        return None, None
                    for _d, _bars in trig_sessions:
                        b = _bars.get(sym)
                        if b is None:
                            continue
                        o = float(b["open"] or 0)
                        lo = float(b["low"] or 0)
                        if o <= 0 or lo <= 0:
                            continue
                        if o <= trg:
                            return o, _d                       # gapped through
                        if lo <= trg:
                            # Traded down into the trigger intraday. The live
                            # order fires here and fills at or just above it.
                            return trg * (1 + trig_slip / 100.0), _d
                    if gapchase:
                        b0 = fills.get(sym)          # execution-session (nxt) bar
                        ph = ref_high.get(sym)
                        if b0 is not None and ph:
                            o0 = float(b0["open"] or 0)
                            c0 = float(b0["close"] or 0)
                            if o0 > 0 and c0 > 0 and c0 > ph:
                                # HAIRCUT (2026-09-21). A gap-chase fill is a market-style
                                # buy at that session's print open, not an assumed trigger
                                # price -- but Kamal asked to see it under the same
                                # conservative assumption used for arm E, so trig_slip is
                                # applied here too (chase-order slippage vs the print open).
                                if gapchase_next and gapchase_next_day is not None:
                                    nb = gapchase_next_bars.get(sym)
                                    on = float((nb or {}).get("open") or 0)
                                    if on > 0:
                                        return on * (1 + trig_slip / 100.0), gapchase_next_day
                                    return None, None   # next session has no bar -- stays a miss
                                return o0 * (1 + trig_slip / 100.0), nxt
                    return None, None
                # Average daily traded value at the SIGNAL date, used to cap each
                # position at adv_cap_pct% of it (turnover_1m_avg_cr is in Rs crore).
                adv_cr: dict = {}
                if adv_cap_pct is not None:
                    adv_cr = {r["symbol"]: float(r["t"]) for r in await pool.fetch(
                        "SELECT symbol, turnover_1m_avg_cr AS t FROM stock_indicators "
                        "WHERE symbol = ANY($1) AND indicator_date = $2 "
                        "AND turnover_1m_avg_cr IS NOT NULL",
                        cand, day)}
                # Equal weight across the FULL book. compounding_enabled (opt-in,
                # 2026-08-18) sizes off running equity = capital + realized P&L
                # instead of the original FIXED capital. Without it a 15-year
                # run never reinvests profit, which mechanically converts a
                # ~22%/yr strategy into ~11% CAGR (linear vs geometric growth)
                # — the exact gap seen between this engine and the research
                # harness in runs #768/#769. Default false = unchanged.
                base_capital = capital
                if compounding:
                    base_capital = max(comp_floor,
                                       capital + contrib_total[0] + realized_total[0] + cash_credit[0])
                    if comp_ceiling is not None:
                        base_capital = min(base_capital, comp_ceiling)
                base_capital *= exposure          # HYP C / E3 gross-exposure scaling
                # ---- HYP B: INVERSE-VOLATILITY (risk-parity) SIZING.
                # weight_i = (1/vol_i) / sum(1/vol_j) over the names being
                # bought, vol = atr_pct. Equal-weight (1/N) gives a 6%-ATR
                # midcap the same risk budget as a 2%-ATR largecap, which
                # concentrates portfolio variance in the wildest names.
                # Normalised across top_n slots so a partial fill doesn't
                # silently lever the book.
                inv_w = {}
                if size_mode == "inverse_vol":
                    atrs = {s: (atr_at_rebal.get(s) or 0) for s in adds}
                    # 2026-12-15 (2) ATR FLOOR: caps 1/atr for ultra-low-ATR names
                    inv = {s: (1.0 / (max(a, inv_vol_floor_atr)
                                      if inv_vol_floor_atr is not None else a))
                           for s, a in atrs.items() if a and a > 0}
                    # 2026-12-15 (2) RANK TILT: rank 0 -> 1+tilt, rank top_n-1 -> 1.0,
                    # applied before normalisation so total deployed is unchanged
                    if rank_tilt is not None and rank_tilt > 0:
                        _rix = {r["symbol"]: n for n, r in enumerate(ranked)}
                        _den = max(top_n - 1, 1)
                        inv = {s: v * (1.0 + rank_tilt * max(
                                   0.0, 1.0 - _rix.get(s, _den) / _den))
                               for s, v in inv.items()}
                    tot_inv = sum(inv.values())
                    if tot_inv > 0:
                        # scale so the FULL book (top_n slots) sums to 1.0
                        share = len(adds) / float(top_n)
                        inv_w = {s: (v / tot_inv) * share for s, v in inv.items()}
                elif size_mode == "vantharp_low":
                    # OUTBOX (a) structural stop-distance sizing, all inputs <= day.
                    _lo_from = days[max(0, i - vt_low_days + 1)]
                    _vt = {r["symbol"]: (r["c"], r["lo"]) for r in await pool.fetch(
                        "SELECT symbol, "
                        "  max(CASE WHEN time::date = $3 THEN close END)::float8 AS c, "
                        "  min(low)::float8 AS lo "
                        "FROM ohlcv_data WHERE symbol = ANY($1) "
                        "  AND time::date BETWEEN $2 AND $3 GROUP BY symbol",
                        list(adds), _lo_from, day)}
                    inv = {}
                    for s in adds:
                        _c, _lo = _vt.get(s, (None, None))
                        if _c is not None and _c > 0 and _lo is not None and _lo > 0:
                            _rp = max(0.03, min(0.20, (_c - _lo) / _c))
                        else:
                            _a = atr_at_rebal.get(s)
                            _rp = max(0.03, min(0.20, (float(_a) if _a else 3.0) * 2.5 / 100.0))
                            ob_stats["vt_fb"] += 1
                        ob_stats["vt_n"] += 1
                        inv[s] = 1.0 / _rp
                    if rank_tilt is not None and rank_tilt > 0:
                        _rix = {r["symbol"]: n for n, r in enumerate(ranked)}
                        _den = max(top_n - 1, 1)
                        inv = {s: v * (1.0 + rank_tilt * max(
                                   0.0, 1.0 - _rix.get(s, _den) / _den))
                               for s, v in inv.items()}
                    tot_inv = sum(inv.values())
                    if tot_inv > 0:
                        share = len(adds) / float(top_n)
                        inv_w = {s: (v / tot_inv) * share for s, v in inv.items()}
                alloc_equal = base_capital / top_n
                # ---- HYP F2: CLUSTER-MOMENTUM TILT. Cluster momentum = this
                # day's average pct_chg_3m across ALL raw candidates sharing a
                # cluster (not just the ones being bought), so the signal is
                # the cluster's own breadth, not the handful of names that
                # happened to get picked. z-scored across the clusters actually
                # represented in `adds`, converted to a per-symbol multiplier,
                # then renormalised to average 1.0 across the book so total
                # deployed capital is unchanged -- pure redistribution.
                # Composes with inverse-vol sizing (multiplies whichever base
                # weight was already chosen) and is independent of the HYP F
                # cap -- either, both, or neither can be on.
                tilt_w = {}
                if cluster_tilt and clus_of:
                    clmom: dict = {}
                    clcnt: dict = {}
                    for _r in raw:
                        _cl = clus_of.get(_r["symbol"])
                        if _cl is None:
                            continue
                        _v = _r["pct_chg_3m"]
                        if _v is None:
                            continue
                        clmom[_cl] = clmom.get(_cl, 0.0) + float(_v)
                        clcnt[_cl] = clcnt.get(_cl, 0) + 1
                    clavg = {c: clmom[c] / clcnt[c] for c in clmom if clcnt[c] >= 3}
                    present = [clavg[clus_of[s]] for s in adds
                               if clus_of.get(s) in clavg]
                    if len(present) >= 3:
                        import statistics as _tst
                        mu = _tst.mean(present)
                        sd = _tst.stdev(present) if len(present) > 1 else 0.0
                        if sd > 0:
                            raw_mult = {}
                            for s in adds:
                                _cl = clus_of.get(s)
                                if _cl is not None and _cl in clavg:
                                    z = (clavg[_cl] - mu) / sd
                                    raw_mult[s] = min(2.0, max(0.5, 1.0 + cluster_tilt * z))
                                else:
                                    raw_mult[s] = 1.0
                            m_avg = sum(raw_mult.values()) / len(raw_mult)
                            if m_avg > 0:
                                tilt_w = {s: v / m_avg for s, v in raw_mult.items()}
                if entry_pattern is not None and entry_backfill:
                    # everything ranked below the chosen slots, still inside the
                    # buffer, in rank order -- the queue backfill walks down.
                    _rk = {r["symbol"]: n + 1 for n, r in enumerate(ranked)}
                    reserve[:] = [(x, _rk.get(x, 10 ** 9))
                                  for x in buyable_syms[slots:]
                                  if _rk.get(x, 10 ** 9) <= buffer_n]
                # Work queue rather than a plain loop: a missed slot can append
                # its replacement, carrying the SAME allocation, so the book's
                # sizing is unchanged and only WHICH name fills differs.
                _work = [(x, None) for x in adds]
                _spare = list(trig_reserve)
                _wi = 0
                while _wi < len(_work):
                    sym, _inherited = _work[_wi]
                    _wi += 1
                    f = fills.get(sym)
                    if f is None or float(f["open"]) <= 0:
                        continue
                    base_alloc = (base_capital * inv_w[sym]) if sym in inv_w else alloc_equal
                    alloc = _inherited if _inherited is not None else (
                        base_alloc * tilt_w.get(sym, 1.0))
                    fill_day = nxt
                    trig_px = None
                    if trig_pct is not None:
                        trig_px, fill_day = _trigger_fill(sym)
                        if trig_px is None:
                            # The order rested and never fired. Without backfill
                            # the slot stays in cash for this cycle -- which is
                            # what happened to GLAND and SYRMA on 2026-09-17.
                            trig_stats["missed"] += 1
                            while trig_backfill and _spare:
                                _nxtsym = _spare.pop(0)
                                if _nxtsym in holdings or any(w[0] == _nxtsym for w in _work):
                                    continue
                                _work.append((_nxtsym, alloc))
                                trig_stats["backfilled"] += 1
                                break
                            continue
                        trig_stats["filled"] += 1
                        if fill_day != nxt:
                            trig_stats["late"] += 1
                    if adv_cap_pct is not None:
                        adv_value = adv_cr.get(sym)
                        if adv_value is None or adv_value <= 0:
                            continue      # no liquidity read -> cannot size safely
                        alloc = min(alloc, adv_value * 1e7 * adv_cap_pct / 100.0)
                    # (4) PROBE ENTRY: buy only probe_frac of the full target now;
                    # the remainder may be added by the day-N pyramid.
                    full_alloc_rs = alloc
                    if probe_frac is not None:
                        alloc = full_alloc_rs * probe_frac
                    # 2026-09-22 AMO/haircut parity. trig_px is None here only when
                    # trig_pct itself is None (unconditional open fill, e.g. AMO) --
                    # the "order rested and never fired" case already `continue`d
                    # above. Apply the same conservative trig_slip haircut so this
                    # path is comparable to the trigger/gapchase fills, which all
                    # already take it.
                    gross = (float(f["open"]) * (1 + trig_slip / 100.0)
                             if trig_px is None else float(trig_px))
                    entry = round(gross * (1 + slip / 100), 2)
                    _buy_entry_pre_imp = entry
                    qty = int(alloc / entry)
                    if qty <= 0:
                        cost_stats["qty0_skips"] += 1
                        _qy = str(fill_day.year)
                        cost_stats["qty0_by_yr"][_qy] = cost_stats["qty0_by_yr"].get(_qy, 0) + 1
                        if qty0_backfill:
                            while _spare:
                                _nxtsym = _spare.pop(0)
                                if _nxtsym in holdings or any(w[0] == _nxtsym for w in _work):
                                    continue
                                _work.append((_nxtsym, alloc))
                                cost_stats["qty0_backfills"] += 1
                                break
                        continue
                    sma = float(sma_by_sym.get(sym) or 0)
                    if entry_pattern is not None:
                        # queue it instead of buying; the daily block above fills
                        # it when the entry technique triggers within the window
                        _k = min(i + (entry_wait_days or rebalance_days), len(days) - 1)
                        pending[sym] = {"alloc": alloc, "sma": sma,
                                        "rank": (want.index(sym) + 1) if sym in want else _rank_of.get(sym, 0),
                                        "signal_day": day, "expires": days[_k]}
                        if probe_frac is not None:
                            pending[sym]["probe_full"] = full_alloc_rs
                        continue
                    imp = None
                    if impact_coef is not None:
                        imp = await _impact_pct(sym, fill_day, entry * qty)
                        _base = entry
                        entry = round(_base * (1 + imp / 100), 2)
                        qty = int(alloc / entry)
                        if qty <= 0:
                            cost_stats["qty0_skips"] += 1
                            _qy = str(fill_day.year)
                            cost_stats["qty0_by_yr"][_qy] = cost_stats["qty0_by_yr"].get(_qy, 0) + 1
                            if qty0_backfill:
                                while _spare:
                                    _nxtsym = _spare.pop(0)
                                    if _nxtsym in holdings or any(w[0] == _nxtsym for w in _work):
                                        continue
                                    _work.append((_nxtsym, alloc))
                                    cost_stats["qty0_backfills"] += 1
                                    break
                            continue
                        _impact_book("buy", imp, (entry - _base) * qty)
                    if save_diag:
                        _by = str(fill_day.year)
                        cost_stats["buys_by_yr"][_by] = cost_stats["buys_by_yr"].get(_by, 0) + 1
                        if charge_buy_costs:
                            cost_stats["charges_by_yr"][_by] = cost_stats["charges_by_yr"].get(_by, 0.0) + _leg_cost(entry * qty, False, cfg)
                        cost_stats["slip_by_yr"][_by] = cost_stats["slip_by_yr"].get(_by, 0.0) + (_buy_entry_pre_imp - gross) * qty
                        cost_stats["buy_vals_by_yr"].setdefault(_by, []).append(round(entry * qty, 2))
                        _od = fill_day.isoformat()
                        _oc = cost_stats["orders_by_day"].get(_od)
                        if _oc is None: cost_stats["orders_by_day"][_od] = [1, 0]
                        else: _oc[0] += 1
                    risk = max(entry - sma, 0.01)   # SMA200 is the invalidation level
                    row = await pool.fetchrow(
                        """
                        INSERT INTO backtest_trades
                          (run_id, symbol, quant_rank, signal_date, entry_trigger_price,
                           structural_sl, risk_per_share, quantity, entry_type, status,
                           entry_fill_date, entry_fill_price, realized_pnl, gross_pnl)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'MOMENTUM_RANK','OPEN',$9,$10,$11,0)
                        RETURNING id
                        """,
                        # signal_date is the day the RANKING was taken (day t close);
                        # entry_fill_date is the execution session (t+1 open). These
                        # used to both be `nxt`, which made the trade log unable to
                        # evidence the t -> t+1 discipline it actually follows.
                        run_id, sym, (want.index(sym) + 1) if sym in want
                        else _rank_of.get(sym, 0), day, round(gross, 2),
                        round(sma, 2), round(risk, 2), qty, fill_day, entry,
                        round(-_leg_cost(entry * qty, False, cfg), 2))
                    # gross_entry is the RAW open, kept separately from `entry`
                    # (which includes buy slippage) so the frictionless gross
                    # P&L can be computed at exit.
                    holdings[sym] = {"entry": entry, "gross_entry": gross, "qty": qty,
                                     "date": fill_day, "risk": risk, "db_id": row["id"],
                                     "peak": entry,
                                     "bc_ps": (_leg_cost(entry * qty, False, cfg) / qty
                                               if charge_buy_costs and qty else 0.0)}
                    if imp is not None:
                        holdings[sym]["imp_buy"] = imp
                        await _impact_meta(row["id"], "impact_buy_pct", imp)
                    if early_on or probe_frac is not None:
                        holdings[sym].update(ee_day=fill_day, ee_px=entry)
                    if probe_frac is not None:
                        holdings[sym].update(probe_full_val=full_alloc_rs, pyramided=False)
                    await warm_series(sym)
                    await warm_atr(sym)

        # ---- EXPOSURE TARGETING. Deliberately OUTSIDE `if slots > 0:` -- the
        # under-investment case is precisely when no slot is free, so a block
        # nested there would never fire when it is needed.
        if (target_exposure is not None and holdings and nxt is not None
                and buy_today):
            bc = capital
            if compounding:
                bc = max(comp_floor, capital + contrib_total[0] + realized_total[0] + cash_credit[0])
                if comp_ceiling is not None:
                    bc = min(bc, comp_ceiling)
            bc *= exposure
            tgt = bc * (target_exposure / 100.0)
            px_all = {r["symbol"]: float(r["open"]) for r in await pool.fetch(
                "SELECT symbol, open FROM ohlcv_data "
                "WHERE symbol = ANY($1) AND time::date=$2", list(holdings), nxt)}
            mv = {s2: h2["qty"] * px_all[s2] for s2, h2 in holdings.items()
                  if s2 in px_all and px_all[s2] > 0}
            cur = sum(mv.values())
            if cur > 0 and tgt > 0:
                ratio = tgt / cur
                if ratio < 1.0 - exposure_tol:
                    # ---- TRIM. Optionally take it from the laggards first.
                    rank_pos_t = {r["symbol"]: i for i, r in enumerate(ranked)}
                    order = list(mv)
                    frac = {s3: (1.0 - ratio) for s3 in order}
                    if trim_rank_min is not None:
                        weak = [s3 for s3 in order
                                if rank_pos_t.get(s3, 10**9) >= trim_rank_min]
                        weak_mv = sum(mv[s3] for s3 in weak)
                        excess = cur - tgt
                        if weak_mv > 0:
                            if excess <= weak_mv:
                                frac = {s3: (excess / weak_mv if s3 in weak else 0.0)
                                        for s3 in order}
                            else:
                                rest = [s3 for s3 in order if s3 not in weak]
                                rest_mv = sum(mv[s3] for s3 in rest)
                                rem = excess - weak_mv
                                fr = (rem / rest_mv) if rest_mv > 0 else 0.0
                                frac = {s3: (1.0 if s3 in weak else fr) for s3 in order}
                    for s2, h2 in list(holdings.items()):
                        if s2 not in mv:
                            continue
                        sell_qty = int(h2["qty"] * frac.get(s2, 0.0))
                        if sell_qty < 1:
                            continue
                        if sell_qty >= h2["qty"]:
                            await close_out(s2, holdings.pop(s2), nxt, px_all[s2],
                                            "EXPO_TRIM")
                            continue
                        if exit_lock and (h2.get("lock") or (
                                await _lock_bar(s2, nxt) or (0, False))[1]):
                            _queue_sell(h2, sell_qty, nxt, "EXPO_TRIM")
                            continue
                        part = dict(h2)
                        part["qty"] = sell_qty
                        part["db_id"] = await _clone_trade_row(h2, sell_qty)
                        await close_out(s2, part, nxt, px_all[s2], "EXPO_TRIM")
                        h2["qty"] -= sell_qty
                        await pool.execute(
                            "UPDATE backtest_trades SET quantity=$2 WHERE id=$1",
                            h2["db_id"], h2["qty"])
                elif ratio > 1.0 + exposure_tol:
                    # ---- TOP UP pro-rata. Extra shares are blended into the
                    # existing row at a weighted-average cost basis, which keeps
                    # aggregate realised P&L exact (close_out computes
                    # (net - entry) * qty - bc_ps * qty, all three blended here).
                    rank_pos = {r["symbol"]: i for i, r in enumerate(ranked)}
                    elig = [s3 for s3 in mv
                            if topup_rank_max is None
                            or rank_pos.get(s3, 10**9) < topup_rank_max]
                    base_mv = sum(mv[s3] for s3 in elig)
                    shortfall = tgt - cur
                    for s2 in elig:
                        if base_mv <= 0:
                            break
                        h2 = holdings[s2]
                        if h2.get("lock"):
                            continue    # sell still queued
                        add_qty = int((shortfall * (mv[s2] / base_mv))
                                      / max(px_all[s2] * (1 + slip / 100), 0.01))
                        if add_qty < 1:
                            continue
                        gross_px = px_all[s2]
                        entry_px = round(gross_px * (1 + slip / 100), 2)
                        imp_blend = add_cost = None
                        if impact_coef is not None:
                            entry_px, add_cost, imp_blend = await _impact_topup(
                                h2, s2, add_qty, entry_px, nxt)
                        oq = h2["qty"]; nq = oq + add_qty
                        h2["entry"] = round(
                            (h2["entry"] * oq + entry_px * add_qty) / nq, 4)
                        h2["gross_entry"] = round(
                            (float(h2["gross_entry"]) * oq + gross_px * add_qty) / nq, 4)
                        if add_cost is None:
                            add_cost = (_leg_cost(entry_px * add_qty, False, cfg)
                                        if charge_buy_costs else 0.0)
                        h2["bc_ps"] = (h2.get("bc_ps", 0.0) * oq + add_cost) / nq
                        h2["qty"] = nq
                        await pool.execute(
                            "UPDATE backtest_trades SET quantity=$2, entry_fill_price=$3 "
                            "WHERE id=$1", h2["db_id"], nq, h2["entry"])
                        if imp_blend is not None:
                            h2["imp_buy"] = imp_blend
                            await _impact_meta(h2["db_id"], "impact_buy_pct", imp_blend)

    # Positions still open at the window end stay OPEN — the summary endpoint
    # marks them to the last close as unrealized, exactly like the breakout book.
    # MtM path stats (CAGR/maxDD/w12m/Martin/underwater) onto the run row —
    # this engine never wrote them, so POSITIONAL rows showed em-dashes in the
    # run table (same gap fixed for weekly/index/daily on 2026-08-17/18).
    if impact_coef is not None:
        _b, _s = imp_stats["buy"], imp_stats["sell"]
        logger.info("IMPACT total_rupees=%.2f avg_buy_pct=%.4f avg_sell_pct=%.4f max_pct=%.4f",
                    imp_stats["rupees"], sum(_b) / max(len(_b), 1),
                    sum(_s) / max(len(_s), 1), max(_b + _s, default=0.0))
        if imp_stats["nodata"]:
            logger.warning("run %s: %d fills had no prior data for impact (charged 0)",
                           run_id, imp_stats["nodata"])
    # 2026-12-15 R5 (A) curve dump (opt-in, pos_save_curve = path prefix).
    if save_curve:
        import json as _cjson
        import os as _cos
        _cpath = f"{save_curve}_p{phase_days}.json"
        try:
            _cos.makedirs(_cos.path.dirname(_cpath) or ".", exist_ok=True)
            with open(_cpath, "w") as _cf:
                _cjson.dump(curve_rows, _cf)
            logger.info("run %s: wrote %d curve rows to %s", run_id, len(curve_rows), _cpath)
        except Exception as _ce:
            logger.warning("run %s: curve dump to %s failed: %s", run_id, _cpath, _ce)
    if save_diag:
        import json as _djson
        import os as _dos
        _dpath = f"{save_diag}_p{phase_days}.json"
        try:
            _dos.makedirs(_dos.path.dirname(_dpath) or ".", exist_ok=True)
            with open(_dpath, "w") as _df:
                cost_stats["impact_rs"] = round(float(imp_stats["rupees"]), 2)
                cost_stats["cfg"] = dict(cfg, slip=slip, exit_slip=exit_slip, qty0_backfill=qty0_backfill)
                _djson.dump(dict(daily=diag_daily, ev=diag_ev, top_n=top_n,
                                 rebalance_days=rebalance_days, phase=phase_days,
                                 cost_stats=cost_stats), _df)
        except Exception as _de:
            logger.warning("run %s: diag dump to %s failed: %s", run_id, _dpath, _de)
    if (stage2_backfill or low_trail_days or rank_mode is not None
            or size_mode == "vantharp_low"):
        logger.warning("run %s OUTBOX phase=%s rank=%s size=%s backfilled=%d "
                       "low_trail_exits=%d vt_sized=%d vt_atr_fallback=%d",
                       run_id, phase_days, rank_mode, size_mode, ob_stats["bf"],
                       ob_stats["lt"], ob_stats["vt_n"], ob_stats["vt_fb"])
    if early_cont or doa_on or max_per_sector_n:
        logger.warning("run %s DD4 phase=%s ee_cont_flags=%d doa_flags=%d sector_skips=%d",
                       run_id, phase_days, dd4_stats["ee_cont"], dd4_stats["doa"],
                       dd4_stats["sec_skip"])
    from backtest.path_stats import compute_and_store_mtm_stats
    await compute_and_store_mtm_stats(pool, run_id)
    await pool.execute("UPDATE backtest_runs SET status='COMPLETED', progress_day=$2, "
                       "completed_at=NOW() WHERE id=$1", run_id, len(days))
