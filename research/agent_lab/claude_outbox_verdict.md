# Claude — OUTBOX Verdict: 4 out-of-the-box mechanisms in the REAL a5lab engine

Date: 2026-12-16. All work was done in /root/a5lab. /root/ohm-a5 was not touched and no database was dropped.
Every equity number is **pure equity**: 100% LIQUIDCASE at 6% calendar-day cash, no Gold, Gilt or Nasdaq inside the engine.
All runs use Rs 15L (unless stated), two-sided impact 1.0, template 32415, and `run_bt_v2.py`.
The Gold overlay appears only in §6 and is kept strictly separate.

## TL;DR
| mechanism | verdict in the real engine |
|---|---|
| (a) Van Tharp `1/(close − 10d low)` sizing | **REAL WIN.** Biggest single contributor: about +0.75pp CAGR and −0.4pp DD on ph0. Survives 3 offsets. |
| (b) Stage-2 back-fill from ranks 21..60 | **Small real win.** About +0.45pp CAGR alone on ph0, DD flat. It stacks with (a). |
| (c) `clenow_pead_hyb` ranker | **BUSTED.** −2.4pp CAGR alone and −3.1pp on top of VT+BF. IS Calmar falls 1.39→1.07. Only last-2y improves. |
| (d) 20-day-low trailing stop | **BUSTED.** Another −3.2pp CAGR on top of (c). About 930 LOW_TRAIL exits per tranche, win rate 40%. |

**Winner: `OB1_DF11_VT10_BF`** (DF11 + VanTharp10 + Stage-2 back-fill). 3-offset mean **22.83 / 12.39 / Calmar 1.84**,
versus DF11 22.17 / 13.17 / 1.69 and LIVE2 21.10 / 14.31 / 1.48. It beats DF11 in **every** offset on CAGR, MaxDD, Calmar,
IS Calmar and last-2y CAGR. `OB2_DF13_VT10_BF` is the "more return" sibling: 23.79 / 13.17 / 1.81, beating DF13 in every offset.

## 1. Implementation (`backend/backtest/positional_engine.py`)
Backup: `positional_engine.py.bak-outbox-20261216`. The diff only adds code: each of the 10 replaced lines survives
unchanged as the default branch. All new parameters are inert when absent.

- **`pos_size_mode="vantharp_low"`** (it is a real column; params also work) and **`pos_vt_low_days`** (default 10).
  - Formula: `risk = clamp((close_t − min(low over the N sessions ending at t))/close_t, 3%, 20%)`.
  - Fallback: `clamp(atr_pct·2.5/100, 3%, 20%)`.
  - Weight ∝ 1/risk, normalised exactly like `inverse_vol` (adds sum to `len(adds)/top_n` of the book).
  - Rank-tilt and the ADV cap still apply after it. The ATR fallback fired 0 times.
  - Unknown `pos_size_mode` values now raise an error. The only values in the DB are equal, inverse_vol and NULL.
- **`pos_stage2_backfill`** (default False; it acts only when the SMA50/EMA21 gate is on).
  - Ranks top_n+1..buffer_n are appended as candidates and pass through **every** earlier gate (cool-down, extension, run-up, earnings).
  - After the Stage-2 gate, only as many extras survive as Stage-2 rejected among the core top-N, in rank order.
  - This is the narrow version: it replaces only Stage-2 rejects. It fills about 300 slots per tranche over 2011-26, about 0.3 per rebalance.
- **`pos_rank_mode="clenow_pead_hyb"`**: its own eligibility SQL plus a cross-sectional score, using the outbox `safe_z` (population z, ±3 clip, NaN→0, fewer than 5 values→0).
  - Eligibility: TURN ≥ 6, close ≥ 20, ATR in (0.5, 5], close > SMA200, close/SMA200 < 2.5, close > SMA50. Non-SME, ETFs excluded.
  - Clenow90 is computed from each symbol's own last 90 closes up to and including t.
  - NP-YoY replicates `build_cache.py`. It is strictly point-in-time (`broadcast_date ≤ t`) and uses the latest filing only if it is within 180 days.
  - Data loads once per process (about 20s) and is shared by the 6 tranches.
- **`pos_low_trail_days`** (default 0) and **`pos_low_trail_min_hold`** (default 10).
  - Signal: `close_t < min(low[t−N..t−1])` after at least min_hold sessions held.
  - Execution: sells at the t+1 open through `close_out`, so exit-lock defer applies. If there is no bar, it retries the next session.
- The engine logs one `OUTBOX` stats line per tranche (back-fills, LOW_TRAIL exits, VT-sized buys, fallbacks).

**Verification**
- `py_compile`: OK.
- **Inertness, exact:**
  - `OB_CANARY_DF11` ph0 reproduces AGY_EQ_CLEAN_DF11 ph0 bit for bit: all 6 tranche curves identical (3,923 days each), the same 8,131 trades and the same realized P&L (24,441,751.57).
  - `OB_CANARY_LIVE2` ph0 reproduces LIVE2 (21.61 / 13.19, OOS 24.95 / 13.19, L2y 6.81).
- Smoke and hand checks:
  - UFLEX LOW_TRAIL: signal 2011-08-05, close 201.45 < prior-20-session low 202.00, held 12 sessions, sold at the 2011-08-08 open.
- Ranker fidelity against the outbox cache (`agy_lab/ob_tools/hyb_fidelity.py`):
  - Top-20 overlap was 17–20/20 on 7 dates.
  - The exception is late 2025, at 14/20. The 180-day NP staleness rule you specified zeroes NP-YoY there, while the outbox cache forward-filled stale filings with no age limit.

## 2. STAGE 1 — ph0 screen (Rs 15L)
| metric | LIVE2 | DF11 | DF13 | **OB1** DF11+VT+BF | **OB2** DF13+VT+BF | OB3 OB2+HYB | OB4 OB3+L20 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2012-26 CAGR | 21.61 | 22.49 | 23.39 | **23.46** | **24.36** | 21.29 | 18.10 |
| MaxDD | 13.19 | 12.21 | 13.13 | **12.00** | 12.69 | 12.74 | 12.72 |
| Calmar | 1.64 | 1.84 | 1.78 | **1.96** | 1.92 | 1.67 | 1.42 |
| IS Calmar | 1.30 | 1.45 | 1.39 | **1.51** | 1.47 | 1.02 | 0.91 |
| OOS CAGR / DD | 24.95/13.19 | 25.17/10.27 | 26.33/11.79 | 26.58/9.75 | 27.76/11.21 | 23.68/12.20 | 20.75/12.72 |
| last-2y CAGR / DD | 6.81/10.18 | 7.14/8.13 | 7.24/9.49 | 8.37/7.84 | 8.64/9.08 | 8.85/9.00 | 9.03/7.56 |
| worst yr | −1.34 | −0.79 | −1.25 | −0.34 | −1.01 | −4.52 | −4.14 |
| min rolling-3y | 10.34 | 10.94 | 11.45 | 12.32 | 13.04 | 10.15 | 8.68 |

### Ablations (ph0): which mechanism earns what
| metric | DF11 | +VT only | +BF only | **+VT+BF (OB1)** | DF13 | DF13+HYB only |
|---|---:|---:|---:|---:|---:|---:|
| CAGR | 22.49 | 23.24 | 22.95 | 23.46 | 23.39 | 21.02 |
| MaxDD | 12.21 | 11.84 | 12.23 | 12.00 | 13.13 | 13.71 |
| Calmar | 1.84 | 1.96 | 1.88 | 1.96 | 1.78 | 1.53 |
| IS Calmar | 1.45 | 1.52 | 1.47 | 1.51 | 1.39 | 1.07 |
| OOS CAGR / DD | 25.17/10.27 | 26.33/9.90 | 25.72/10.34 | 26.58/9.75 | 26.33/11.79 | 23.49/11.28 |
| last-2y CAGR | 7.14 | 7.95 | 7.11 | 8.37 | 7.24 | 8.47 |

Trade stats on ph0, with TOPUP_SPLIT rows excluded:

| run | trades | avg hold (days) | win % |
|---|---:|---:|---:|
| DF11 | 8,131 | 72 | 48.6 |
| OB1 | 8,434 | 72 | 48.5 |
| HYB only | 9,221 | 64 | 42.9 |
| OB3 | 9,557 | 64 | 42.7 |
| OB4 | 10,671 | 51 | 39.9 |

OB4 has 5,631 LOW_TRAIL exits. The hybrid ranker's close>SMA50 eligibility plus its faster factors create more churn and a lower hit rate, and NSE delivery costs plus impact eat the claimed edge.

## 3. STAGE 2 — full 3-offset means (ph0/1/2), Rs 15L
| metric | LIVE2 | DF11 | DF13 | **OB1_DF11_VT10_BF** | OB2_DF13_VT10_BF |
|---|---:|---:|---:|---:|---:|
| 2012-26 CAGR | 21.10 | 22.17 | 23.12 | **22.83** | **23.79** |
| mean MaxDD | 14.31 | 13.17 | 13.96 | **12.39** | 13.17 |
| worst-offset DD | 15.38 | 13.82 | 14.69 | **12.62** | 13.47 |
| Calmar (mean) | 1.48 | 1.69 | 1.66 | **1.84** | 1.81 |
| IS 2011-18 CAGR / DD | 16.05/14.11 | 17.52/13.17 | 18.06/13.96 | 18.20/12.39 | 18.80/13.17 |
| IS Calmar | 1.15 | 1.33 | 1.30 | **1.47** | 1.43 |
| OOS 2019-26 CAGR / DD | 24.28/12.46 | 24.77/9.89 | 26.01/11.46 | 25.27/9.91 | 26.48/11.56 |
| OOS Calmar | 1.96 | 2.51 | 2.27 | 2.55 | 2.30 |
| last-2y CAGR / DD | 7.09/9.83 | 6.90/7.94 | 6.99/9.22 | 7.96/7.89 | 8.18/9.31 |
| worst calendar yr | −4.92 | −2.29 | −2.86 | −2.45 | −2.89 |
| min rolling-3y CAGR | 9.65 | 9.86 | 10.31 | **11.09** | **11.64** |
| sub 2012-15 CAGR/DD | 24.85/11.36 | 26.36/9.73 | 27.19/10.17 | 25.85/10.51 | 26.66/10.93 |
| sub 2015-19 | 12.03/14.11 | 13.90/13.17 | 14.36/13.96 | 15.63/12.39 | 16.19/13.17 |
| sub 2019-23 | 30.88/9.82 | 32.81/9.45 | 34.61/10.17 | 32.73/9.37 | 34.34/9.92 |
| sub 2023-26 | 17.62/12.46 | 16.81/9.84 | 17.54/11.46 | 17.88/9.86 | 18.70/11.56 |

Per offset, as (CAGR, DD, Calmar, IS Calmar, last-2y):

| offset | DF11 | OB1 | DF13 | OB2 |
|---|---|---|---|---|
| ph0 | 22.49, 12.21, 1.84, 1.45, 7.14 | 23.46, 12.00, 1.96, 1.51, 8.37 | 23.39, 13.13, 1.78, 1.39, 7.24 | 24.36, 12.69, 1.92, 1.47, 8.64 |
| ph1 | 21.53, 13.82, 1.56, 1.24, 6.21 | 22.31, 12.62, 1.77, 1.42, 7.24 | 22.40, 14.69, 1.53, 1.20, 6.17 | 23.19, 13.47, 1.72, 1.38, 7.33 |
| ph2 | 22.50, 13.47, 1.67, 1.31, 7.35 | 22.72, 12.55, 1.81, 1.48, 8.28 | 23.58, 14.07, 1.68, 1.30, 7.56 | 23.81, 13.34, 1.78, 1.44, 8.56 |

→ OB1 beats DF11, and OB2 beats DF13, in **3/3 offsets on every one of those five numbers**.

### Year-by-year (3-offset mean %, *2026 YTD to 2026-10-30)
| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26* |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| LIVE2 | 21.4 | 3.6 | 54.6 | 10.3 | 3.2 | 44.7 | −3.1 | 13.5 | 37.7 | 74.6 | 7.8 | 46.4 | 12.3 | 4.4 | 9.0 |
| DF11 | 16.5 | 6.0 | 63.2 | 9.6 | 9.1 | 45.1 | −1.7 | 16.4 | 39.6 | 80.0 | 6.6 | 45.2 | 10.8 | 4.4 | 8.3 |
| DF13 | 16.8 | 6.1 | 65.9 | 10.1 | 8.5 | 48.4 | −2.2 | 17.4 | 40.5 | 85.9 | 7.2 | 47.8 | 11.4 | 4.1 | 8.7 |
| **OB1** | 18.5 | 3.7 | 62.1 | 9.9 | 11.8 | 48.5 | −0.9 | 14.8 | 43.2 | 76.2 | 7.6 | 45.6 | 12.0 | 3.8 | 11.3 |
| OB2 | 18.7 | 4.0 | 64.4 | 10.5 | 11.2 | 52.2 | −1.4 | 15.5 | 44.1 | 81.3 | 8.4 | 48.2 | 12.7 | 3.4 | 12.1 |

ph0 only, for the busted variants:

| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26* |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| OB3 HYB | 24.4 | 6.9 | 57.3 | 3.6 | 7.6 | 47.8 | −4.5 | 13.2 | 35.2 | 73.1 | 3.4 | 49.4 | 9.9 | 4.0 | 13.2 |
| OB4 HYB+L20 | 19.4 | 2.4 | 49.8 | 1.1 | 8.5 | 39.0 | −4.1 | 7.7 | 34.6 | 68.3 | 1.2 | 46.6 | 3.8 | 2.5 | 14.0 |

Average invested %, 2012+, rebuilt from trades:

| run | ph0 | ph1 | ph2 |
|---|---:|---:|---:|
| DF11 | 55.0 | 54.6 | 55.0 |
| OB1 | 56.4 | 55.6 | 56.2 |
| OB2 | 60.5 | 59.6 | 60.5 |

OB1's gain does **not** come from more exposure: invested % is only about +1pp versus DF11.

## 4. Capital tiers (OB1, ph0)
| metric | Rs 10L as specified | **Rs 10L, floor = cap** | Rs 15L as specified | **Rs 15L, floor = cap** | Rs 20L |
|---|---:|---:|---:|---:|---:|
| 2012-26 CAGR | 24.83 | **22.98** | 23.46 | **23.21** | 23.19 |
| MaxDD | 15.77 | **12.00** | 12.00 | **12.01** | 12.01 |
| Calmar | 1.57 | 1.91 | 1.96 | 1.93 | 1.93 |
| IS CAGR / Calmar | 20.47/1.30 | 17.24/1.44 | 18.13/1.51 | 17.66/1.47 | 17.74/1.48 |
| OOS CAGR / DD | 26.66/9.69 | 26.63/9.63 | 26.58/9.75 | 26.61/9.74 | 26.48/9.78 |
| last-2y CAGR | 8.39 | 8.49 | 8.37 | 8.38 | 8.33 |

**Important finding: the template has a compounding-floor artefact.**
- Template 32415 carries `compounding_min_capital = 2,000,000`, and the engine sizes positions off `max(floor, equity)`.
- A Rs 10L book is therefore sized as if it held Rs 20L. It ran up to **128% invested (negative cash, i.e. leverage)** until it grew past 20L in mid-2014. That leverage, and its 2013 drawdown of 15.8%, explain the "24.83" figure, so the as-specified 10L run is **invalid**.
- Every Rs 15L run in this lab (LIVE2, DF11, DF13 and OB) was also oversized ×1.33 until about 2014-03. Vol targeting kept it at ≤95% invested, so there was no leverage.
- The cost is about +0.25pp of CAGR, all of it in-sample. The baselines carry it equally, so the comparisons above stay apples-to-apples.
- With an honest floor (= capital), OB1 is **flat across 10L/15L/20L: 23.0 / 23.2 / 23.2 CAGR at about 12.0 DD**. The 10L tier is about 0.2pp lower, consistent with integer-share rounding on Rs 8k slots.
- **Recommendation:** set `compounding_min_capital = capital` for any paper or live-parity sizing.

## 5. OPTIONAL Switch-2 — standalone GOLDBEES `gold_df` overlay on idle cash (SEPARATE, not part of the equity verdict)
Method: `gold_sleeve_paper.py backtest` on daily idle cash rebuilt from trades and curves (`ob_tools/mk_pseudo_diag.py`).
I validated it on DF11: it reproduced the engine-diag overlay (23.92 / 13.07 vs 23.92 / 13.11 before).

| 3-offset mean | 2012-26 CAGR/DD/Calmar | IS CAGR/DD | OOS CAGR/DD | last 2y CAGR/DD |
|---|---|---|---|---|
| DF11 equity only | 22.17/13.17/1.69 | 17.52/13.17 | 24.77/9.89 | 6.90/7.94 |
| DF11 + gold | 23.92/13.07/1.83 | 17.58/12.91 | 29.29/12.66 | 16.13/11.45 |
| **OB1 equity only** | 22.83/12.39/1.84 | 18.20/12.39 | 25.27/9.91 | 7.96/7.89 |
| **OB1 + gold** | 24.49/12.58/1.95 | 18.21/12.16 | 29.68/12.58 | 17.29/11.16 |
| OB2 equity only | 23.79/13.17/1.81 | 18.80/13.17 | 26.48/11.56 | 8.18/9.31 |
| OB2 + gold | 25.43/13.10/1.94 | 18.88/13.03 | 30.79/12.98 | 17.67/11.79 |

Gold is on during 58.6% of sessions. OB1's yearly uplift in pp:

| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| uplift | −0.4 | −1.4 | −5.5 | −3.8 | +4.8 | −2.8 | −0.8 | +5.5 | +2.2 | −2.9 | +0.2 | −0.4 | +2.9 | **+21.5** | +1.2 |

Same story as before. In-sample the overlay adds +0.01pp. It raises OOS MaxDD by about 2.7pp. **2025 alone delivers most of the gain.**
Gold remains a separate regime switch to judge on forward paper evidence. It is not evidence for the equity engine.

## 6. Brutal honesty
1. **Van Tharp sizing is genuine in the real engine.**
   - It is the only outbox claim that reproduced roughly at its advertised size: about +0.75pp CAGR alone, with lower DD and higher IS Calmar.
   - It holds in 3/3 offsets and in every sub-period except 2012-15, where CAGR is about −0.5pp and DD about +0.8pp versus DF11, though Calmar there is still above 2.4.
   - The gain is smaller than the outbox's "+1.2 to +3.2pp", which came from a simulator, not from this engine.
   - It is still one more knob picked after many trials, and only lookback 10 was tested here (no 15/20 plateau check in the engine).
2. **Stage-2 back-fill is a modest, mechanical fix.** About +0.45pp alone, DD neutral, about 0.3 extra fills per rebalance. It is logically clean (it only replaces gate rejects), so I trust it, but it is small.
3. **The `clenow_pead_hyb` ranker fails in production parity.**
   - It costs −2.4pp CAGR alone and −3.1pp on top of VT+BF. IS Calmar falls 1.39→1.07, and 2015 and 2018 are its worst years.
   - Its "PEAD" leg is structurally absent for half the backtest: `earnings_fundamentals` starts in 2018, so NP-YoY = 0 for all of 2011–2018. In 2025-26 data is sparse, with 11 filings in 2026, so the factor dies there too under the 180-day rule.
   - Its only real win is last-2y (+0.2 to +1.2pp), which is exactly the window most at risk of hindsight selection.
   - **Do not promote it.**
4. **The 20-day-low trail destroys value on NSE delivery costs.**
   - About 930 extra exits per tranche (5,631 on ph0), a 40% win rate, and −3.2pp CAGR on top of an already-worse base.
   - The outbox claim of "highest IS Calmar 1.62, −8.6pp DD" does not survive the engine: here IS Calmar is 0.91 and DD is unchanged.
   - It joins the busted list, next to the Donchian and EMA21 exits.
5. **Net: OB1 (DF11 + VT10 + back-fill) is the new best pure-equity candidate.** At 22.83 / 12.39 / 1.84 it beats LIVE2 by +1.7pp CAGR and −1.9pp mean DD (−2.8pp worst-offset). It beats DF11 by +0.7pp and −0.8pp, in every offset.
   - Last-2y is still weak (about 8%). Nothing here fixes the 2025 momentum drought; VT only softens it by about 1pp.
6. **Next step:** add OB1 to the two-switch paper plan beside DF11 and LIVE2 with `compounding_min_capital = capital`, and keep Gold as a separate switch. The inverse_vol vs equal-weight live-parity gap flagged earlier still applies, and VT sizing widens it, because live A5 would need the 10-day low at order time.

## 7. Files
- Engine: `backend/backtest/positional_engine.py`. Backup: `positional_engine.py.bak-outbox-20261216`.
- Specs:
  - `tests/OB1_DF11_VT10_BF.json`, `OB2_DF13_VT10_BF`, `OB3_HYB_DF13_VT10_BF`, `OB4_HYB_DF13_VT10_L20`
  - `OB_AB_DF11_VT10`, `OB_AB_DF11_BF`, `OB_AB_DF13_HYB`
  - `OB1_CAP10L`, `OB1_CAP20L`, `OB1_CAP10L_FL`, `OB1_CAP15L_FL`
  - `OB_CANARY_DF11`, `OB_CANARY_LIVE2`, `OB_SMOKE`
- Results: `results/OB*/ph*.json` and `agy_lab/curves/OB*`. Run ids are 900283–900300.
- Logs: `agy_lab/ob_logs/` (including `queue.log`).
- Gold overlay: `agy_lab/ob_gold_overlay.json`. Idle-cash rebuilds: `agy_lab/ob_diag/`.
- Tools in `agy_lab/ob_tools/`: `ob_report.py` (tables), `hyb_fidelity.py` (ranker vs outbox cache), `mk_pseudo_diag.py`, `run_queue.sh`.
