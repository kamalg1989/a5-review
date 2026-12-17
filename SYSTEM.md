# A5 — complete system description

A5 is a long-only, cross-sectional momentum strategy on NSE (India) cash equities.
It runs live with real money through the Dhan broker API, fully automated on a
Linux VPS. This file describes the strategy, the live implementation, the
backtest engine and the research status as of **2026-12-17**.

Everything here was read from code, configs or stored results. Where something
is unverified it says so.

---

## 1. Strategy in one page (live config "LIVE2 3T/30")

| Item | Rule |
|---|---|
| Universe | All NSE EQ stocks with 1-month average turnover >= Rs 6 cr, close >= Rs 20, close > SMA200, ATR% <= 5, IFP score >= 0.38. Excludes SME, GSM, ESM (live ignores ASM since 2026-10-19). ~2,700 symbols in the DB incl. delisted |
| Ranking | 7-factor composite (`composite_rs`): z-scores of 12-1M momentum, 6M, 3M, 6M/ATR, negative 20-day base range, negative information discreteness (FIP, id_126, weight 0.5), distance to 52-week high (weight 1.0). Missing values neutralised at the cross-sectional mean |
| Extension gate | No new buy if close / SMA200 >= 2.5 |
| Holdings | Top 30 per tranche; a holding is kept until it falls below rank 60 (buffer 60) |
| Cadence | Rebalance every 21 trading sessions per tranche |
| Tranches | 3 tranches, each 1/3 of capital, offset 0 / 7 / 14 sessions → a rebalance every ~7 sessions |
| Exposure | Breadth band: % of liquid universe above SMA200 (b200, turnover >= Rs 6 cr). If 45 <= b200 < 70, exposure x 0.40, else x 1.00 |
| Vol target (VLB21) | Tranche exposure also x min(1, 15% / realised vol), 21-day lookback on the tranche's current holdings, min 60 obs, cap 1.0x. Live since 2026-11-11 |
| Sizing | **Live: equal weight** (since 2026-09-22). **Backtest template: inverse_vol.** See known issues |
| Entry order | Forever (GTT) BUY, trigger = signal-day HIGH, limit = trigger x 1.01 ("breakout fill"). Unfilled after 5 sessions → reallocated to next-ranked name (Policy E) |
| Exits | (a) RANK_DROP at the tranche's rebalance; (b) daily ATR guard: atr_pct > 1.5 x its own 20-session mean AND close < EMA21 on 2 consecutive sessions → sell 100%. No stop loss (tested 5 times, always worse) |
| Idle cash | LIQUIDCASE liquid ETF (~6%/yr). Backtests credit 6.0%/yr on idle cash. Automated sweep built 2026-12-17, dry-run only so far |
| Risk ladder | Alerts at −10 / −15 / −20% from peak, kill file (halt) at −25% |

### Candidate replacing it: "OB1 6T/20" (decided, not live yet)
Differences vs LIVE2 (exact payload in `engine/configs/VAL2_OB1_FL.json`, spec in `research/cash_lab/OB1_6T20_SPEC.md`):
- 6 tranches, top 20 each, offsets round(21k/6) = 0,4,7,10,14,18
- vol mode `downside_fast`: exposure x min(1, 11% / sigma), sigma = max(10d, 21d downside semi-deviation) annualised
- Van Tharp sizing (`vantharp_low`, 10 days): weight ∝ 1 / risk, risk = (close − 10-day low) / close, clamped 3–20%
- entry gates: close > SMA50 and close > EMA21; rejected top-20 names backfilled from ranks 21–60
- early exit: if close <= entry × 0.92 on the 5th session after fill → sell next open
- everything else identical (breadth band, buffer 60, 21-session cycle, breakout fill, costs)

Plan: shadow-run OB1 6T/20 in the live planner for 2–3 weeks (plans only, no orders), then split the current 3 tranche books into 6 without trades.

---

## 2. Headline results (backtest, breakout fill, Rs 15L, 2012-01 → 2026-10, mean of 3 phase offsets)

| Config | CAGR | MaxDD (worst offset) | Calmar | IS 2012–18 Calmar | OOS 2019–26 Calmar | 2024–26 CAGR / DD |
|---|---|---|---|---|---|---|
| LIVE2 3T/30 (live) | 19.53 | 12.89 (13.0) | 1.52 | 1.22 | 1.95 | 8.52 / 11.86 |
| OB1 3T/30 | 18.98 | 12.66 (13.0) | 1.50 | 1.34 | 2.38 | 8.86 / 8.90 |
| LIVE2 6T/20 | 21.24 | 13.03 (13.6) | 1.63 | 1.42 | 1.86 | 8.02 / 12.98 |
| **OB1 6T/20** | **21.59** | **12.04 (12.7)** | **1.80** | **1.53** | **2.58** | **9.99 / 9.22** |

With DP charge Rs 20/sell and whole-share rounding, OB1 6T/20 keeps ~+2 pp CAGR and +0.3 Calmar over LIVE2 3T/30 at Rs 10L, 12.5L, 15L and 20L, also under 2x slippage (`research/cash_lab/RESULTS_6T20_COST.md`).

Pre-tax. Short-term capital gains (20%) apply to most A5 gains.

---

## 3. Live implementation (`live/`)

All on one VPS. Python 3, PostgreSQL/TimescaleDB, systemd timers. Broker: Dhan (TOTP login, CNC delivery, forever orders).

| File | Role |
|---|---|
| `live/live_trading/a5_live.py` | Planner. `--plan` (rebalance), `--realloc` (Policy E), `--guard` (ATR exits), `--cash-plan`, `--mark`, `--verify` (post-trade checks), `--reconcile`, `--status`. Writes plans to `a5l_plan` / `a5l_plan_item` |
| `live/live_trading/a5_exec.py` | The only code that calls Dhan's order API. Dry-run default, `--arm` to place. Rails: kill file, max 25% of tranche / Rs 1L per order, never sell more than the book owns |
| `live/live_trading/a5_auto.py` | Automation: `--step evening/preopen/postopen`. Envelope checks per plan kind (max value, max orders, daily cap), then approve → dry run → arm |
| `live/live_trading/a5_sweep.py` | LIQUIDCASE sweep (new, dry-run unless flag file `A5_SWEEP_ON` exists) |
| `live/live_trading/a5_corp_actions.py` | Split/bonus handling: adjusts price history, indicators and the A5 book |
| `live/paper_trading/paper_books.py` | Strategy of record: `rank_sql`, composite scoring, `breadth200`, `atr_rel_breach`, config `BOOKS["fwd_a5_t1"]`. Live planner imports it by path |
| `live/web_api/dhan_client.py` | Dhan REST client (credentials from env) |
| `live/systemd/` | Timers (IST): corp actions 06:45, pre-open fire 07:00, corp-action detect 09:25, post-open 09:35, sync 09:45 & 15:45, data pipeline 10:00, evening plan build 11:30, guard 19:40, surveillance flags 06:30 & 18:30 |
| `live/market_data_setup/scripts/` | Daily data: `update_ohlcv.py` (Dhan EOD history, full universe), `update_today.py` (same-day candle, NIFTY-500 only), `compute_information_discreteness.py`, `update_surveillance.py` |
| `data_pipeline/compute/` | Indicator computation (`compute_stock_indicators.py`, `indicators.py`, `ifp.py`, `breadth_precompute.py`) |

Book tables (DB `trading_platform`, not exported): `a5l_book` (per tranche), `a5l_position`, `a5l_plan`, `a5l_plan_item`, `a5l_order`, `a5l_equity`, `a5l_event`.

Order flow: evening run builds a PENDING plan from the latest complete session → 07:00 pre-open places forever orders → fills synced 09:45/15:45 → verify + reconcile. Any verify exception writes the kill file and blocks firing.

---

## 4. Backtest engine (`engine/`)

- `engine/positional_engine_cashlab.py` — the engine used for every Dec-2026 validation run (copy of the a5lab engine with added default-off flags: `pos_buy_delay_days`, `pos_dp_charge_override`, `pos_qty0_backfill`). With flags off it matches stored runs to the paisa.
- `engine/ro_runner.py` — read-only runner: Postgres opened with `default_transaction_read_only=on`, OHLCV/ATR served from `ohlcv_cache.npz`, inserts intercepted in memory, curves saved to JSON.
- `engine/configs/*.json` — exact run specs: template id (a row in `backtest_runs`) + overrides + phases.
- `engine/jobs/*.json` — job lists used by the run scripts (`[label, spec, phase, tranches, overrides]`).
- `engine/run_*.py` — scripts for each test (canary, baselines, tests A–D, cost matrix).
- `engine/backend_backtest/positional_engine_a5lab.py`, `path_stats.py` — engine as in the a5lab backend; `path_stats.build_mtm_curve` is the daily mark-to-market used for CAGR/MaxDD.
- `engine_production/backtest/positional_engine.py` — the engine on the live VPS (same lineage; older flag set).

Template **32415** = the A5 base row (all `pos_*` parameters). Its full parameter row is in `research/backtest_runs/backtest_runs.parquet` (id = 32415).

Cost model (template 32415): slippage 0.20%/side + square-root market impact (coef 1.0), STT 0.10% both sides, stamp 0.015% buy, exchange+SEBI 0.003%, brokerage 0, DP Rs 14.75 per sell, whole shares only, ADV cap 2%. Idle cash 6.0%/yr on calendar days. Survivorship: 244 of 395 delisted names recovered into the DB; 151 still missing.

Data tables the engine reads (DB `a5lab`, a copy of production): `ohlcv_data` (daily, split/bonus adjusted), `stock_indicators`, `stock_information_discreteness`, `symbols_meta`, `index_membership`, `index_proxy_daily`. Parquet export of exactly these: on the research VPS at `/root/a5-review/data/` (not in this repo).

---

## 5. Validation history (short)

See `RESEARCH_LOG.md` for every test and verdict. Key points:
- ~3,200 stored backtest runs (`research/backtest_runs/`), plus vectorised harness work not in this repo.
- Kept after testing: breadth band, extension gate, ATR guard, 3 tranches, VLB21, breakout fill as baseline, LIQUIDCASE parking, OB1 6T/20 (pending live).
- Rejected (all pre-registered, both halves): stop losses (5 times), stop + re-buy, trailing stops, sector caps/tilts, top-15, large-cap universe, JR50 pause, run-up cap, bar-range filter, earnings growth gate, Minervini-style gates (7), insider/pledge red flags, Gemini chart review, breadth thrust adds, top-ups, daily resize, max-hold, watchlist breakouts, crash guards, options overlays (call spreads, collars, put diagonal on OB1), arbitrage-fund parking, buy delays.
- Method rules used: pre-registered pass bars; disjoint IS 2011/12–18 vs OOS 2019–26; multiple phase offsets; same-day canary before/after any engine change; report invested % with any drawdown change.

---

## 6. Known issues and open questions (please check these)

1. **Live sizing ≠ backtest sizing.** Live `a5_live.py` uses equal weight (since 2026-09-22); the LIVE2 template uses `inverse_vol`. Effect never measured on the breakout-fill baseline.
2. **Fill model history.** Backtests before 2026-11-21 filled buys below the signal-day high (dip fill); live fills at/above it. Breakout fill costs ~1–1.7 pp CAGR. Stored `VAL2_*` runs are dip fill; `BRK_*` results are breakout.
3. **Rebalance SELL leak.** Live forever SELL with trigger = ref × 0.998: 18 fills median 0.67% / mean 1.28% worse than the next open. Mechanism not proven.
4. **Unfilled buys.** ~14% of live buys since 2026-11-12 cancelled unfilled (breakout never triggered); Policy E reallocates.
5. **Survivorship.** 151 of 395 delisted names still missing; estimated drag 0 to −1.7 pp CAGR.
6. **Fragile axes.** 21-session cadence and IFP 0.38 sit on narrow optima (neighbours much worse). Breadth band mechanism is unexplained after three campaigns; 2023–26 is its weakest window.
7. **Multiple testing.** Thousands of variants have been tried on the same 15 years. OOS 2019–26 has been looked at many times and is no longer blind.
8. **Monte Carlo.** Block bootstrap (21-day blocks) on an older config gave P(MaxDD > 30%) ≈ 10% over 15.6 years; the realised path was on the lucky side.
9. **Cash yield** is a flat 6%/yr in backtests; real liquid-fund yields varied.
10. **Data timing.** Same-day candles are only built for NIFTY-500 by default; the full universe needs a manual fill to plan the same evening. Earnings feed has been empty since ~Dec 2025 (A5 does not use it live).
11. **Live track record is short** (since 2026-09-11) and was interrupted (full liquidation 2026-10-23, restart 2026-11-04, several halts).
