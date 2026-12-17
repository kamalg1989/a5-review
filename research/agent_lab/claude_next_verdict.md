# Claude — Next Verdict: Skip Audit, Equal-Exposure Clean Equity Test, Two-Switch Plan

Date: 2026-12-16. All work is in /root/a5lab. /root/ohm-a5 was only read, never changed. No databases dropped.
The cash-rate rerun was skipped as instructed.

## 0. What was changed / run
- **Engine (a5lab only):** added an opt-in diagnostic `pos_save_diag` (path prefix) to
  `backend/backtest/positional_engine.py`. Backup: `positional_engine.py.bak-diag-20261216`.
  It dumps daily `[date, mtm, invested_mv, n_hold]` and a gate funnel for each rebalance
  (slots, list size before/after Stage-2 and bar-range, adds, exposure multiplier,
  CorrBrake/HoldBreadth/chop flags, and coverage-guard skips with a "was scheduled" flag).
- **Inertness check:** diag re-runs of Calmar-King-liquid ph0 (17.92 / 8.90, OOS 19.33 / 6.18)
  and LIVE2 ph0 (21.61 / 13.19) reproduced the originals **exactly**.
- **Task B runs:** `AGY_EQ_CLEAN_DF11` and `AGY_EQ_CLEAN_DF13`, phases 0/1/2, run 3-wide via
  `run_bt_v2.py` (about 26 min each). Run ids 900275–900281. Specs are in `tests/`.
- **New scripts:** `agy_lab/audit_exposure.py` (rebuilds invested % from backtest_trades;
  matches the diag within 0.1pp), `agy_lab/claude_next_report.py` (aggregator),
  `agy_lab/gold_sleeve_paper.py` (Switch 2), and `agy_lab/gold_overlay_eqclean.json`.

## 1. TASK B — Equal-exposure, pure-liquid comparison (3-offset means, Rs 15L, impact 1.0, 6% cal-day cash, no ETFs)

| metric | LIVE2 | Calmar King liquid | **EQ_CLEAN_DF11** | EQ_CLEAN_DF13 |
|---|---:|---:|---:|---:|
| 2012-26 CAGR | 21.10 | 17.43 | **22.17** | 23.12 |
| mean MaxDD | 14.31 | 10.10 | **13.17** | 13.96 |
| worst-offset DD | 15.38 | 10.76 | **13.82** | 14.69 |
| Calmar (mean) | 1.48 | 1.74 | **1.69** | 1.66 |
| IS Calmar (2011-18) | 1.15 | 1.49 | **1.33** | 1.30 |
| OOS 2019-26 CAGR / DD | 24.28 / 12.46 | 18.52 / 6.14 | **24.77 / 9.89** | 26.01 / 11.46 |
| last 2y CAGR / DD | 7.09 / 9.83 | 5.76 / 4.26 | **6.90 / 7.94** | 6.99 / 9.22 |
| avg invested % (2012+) | 61.3 | 35.9 | **54.8** | 58.8 |
| mean rebalance exposure multiplier | 0.62 | 0.46 | 0.59 | 0.63 |
| worst calendar year (any offset) | −4.92 | −0.01 | **−2.29** | −2.86 |
| min rolling-3y CAGR | 9.65 | 7.62 | 9.86 | 10.31 |
| skipped scheduled tranche-rebalances (ph0/1/2) | 3 / 0 / 1 | 4 / 0 / 6 | 4 / 0 / 6 | 4 / 0 / 6 |
| per-offset CAGR/DD | 21.6/13.2, 20.2/14.4, 21.5/15.4 | 17.9/8.9, 16.9/10.8, 17.5/10.6 | 22.5/12.2, 21.5/13.8, 22.5/13.5 | 23.4/13.1, 22.4/14.7, 23.6/14.1 |

Mean calendar-year returns (%), 3 offsets:

| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26* |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| LIVE2 | 21.4 | 3.6 | 54.6 | 10.3 | 3.2 | 44.7 | −3.1 | 13.5 | 37.7 | 74.6 | 7.8 | 46.4 | 12.3 | 4.4 | 9.0 |
| CK liquid | 14.4 | 6.3 | 48.6 | 9.2 | 9.3 | 32.0 | 0.7 | 11.1 | 30.9 | 56.9 | 5.1 | 32.8 | 7.1 | 5.1 | 5.5 |
| DF11 | 16.5 | 6.0 | 63.2 | 9.6 | 9.1 | 45.1 | −1.7 | 16.4 | 39.6 | 80.0 | 6.6 | 45.2 | 10.8 | 4.4 | 8.3 |
| DF13 | 16.8 | 6.1 | 65.9 | 10.1 | 8.5 | 48.4 | −2.2 | 17.4 | 40.5 | 85.9 | 7.2 | 47.8 | 11.4 | 4.1 | 8.7 |

\*2026 is year-to-date, through 2026-10-30.

**Read:**
- At roughly equal exposure (55–59% vs 61%), the clean 4-knob book **beats LIVE2 on every
  risk line and on CAGR**, and in every individual offset. DF11 gets +1.1pp CAGR with 1.1pp
  lower mean DD and 1.6pp lower worst DD. Calmar goes from 1.48 to 1.69, and IS Calmar from
  1.15 to 1.33, so the gain is not only an OOS effect. The worst year improves from −4.9% to −2.3%.
- DF13 buys about +1pp more CAGR for about +0.8pp more DD. Its Calmar (1.66) is slightly below
  DF11's, and its worst-offset DD (14.7) nearly matches LIVE2. **DF11 is the pick**; DF13 is
  the "more return" alternative.
- Calmar King's higher Calmar (1.74) comes from sitting at 36% invested: its CAGR is 4.7pp
  lower. Under liquid-only cash, DF11 is the better equity engine at the same Calmar level.
- **Last-2y is weak for every equity config (about 7%), LIVE2 included.** That is the 2025
  momentum-factor drought, not a defect specific to this config. DF11 had the shallowest
  last-2y DD among the full-exposure books (7.9 vs 9.8).

## 2. TASK A — Skipped rebalance days and exposure starvation

### 2a. Coverage-guard aborts (the only "skip" mechanism)
- The guard (`pos_cov_guard_frac=0.5`) fires on **11 dates**: ten 31-Dec dates (indicator rows
  at 1–15% of normal) and **2025-07-16** (205 rows vs 2396). The guard logs a warning every time;
  none of these skips is silent.
- It only matters when a date falls on a tranche's own scheduled rebalance. That tranche then
  carries its book unchanged for 21 more sessions. Exact counts of scheduled hits:
  - LIVE2: 3 / 0 / 1 tranche-rebalances (ph0/1/2) out of about 522 per offset.
  - 6-tranche books (CK, DF11, DF13): 4 / 0 / 6 out of about 1046.
  The diag dump confirmed this mapping independently.
- Impact: below 0.6% of rebalances, each on 1/6 or 1/3 of capital. **Immaterial for results.**
  However, the 2025-07-16 hole is a genuine data-pipeline gap, not a holiday artefact, and should
  be back-filled in market_data.

### 2b. Zero-buy rebalances with open slots
- LIVE2 ph0: 3. CK ph0: 8. DF11: 8 / 9 / 10. DF13: 8 / 9 / 10. That is under 1% of rebalances.
- Cause: **all but 3 are benign.** Every unheld name in the top-N ranking was already held, and
  the open slots exist only because buffer-held names (rank 21–60) still occupy capacity. The
  Stage-2 gate alone emptied the candidate list 1–2 times per offset in the DF runs, and never in
  CK ph0. **No silent starvation.**

### 2c. Where the "36% invested" actually came from (sizing, not skipping)
Mean exposure multiplier per rebalance: **CK 0.461** vs DF11 0.587 vs LIVE2 0.618.

Invested % per year (ph0):

| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| LIVE2 | 70 | 72 | 71 | 52 | 51 | 73 | 61 | 74 | 49 | 73 | 47 | 60 | 63 | 50 | 48 |
| CK liquid | 42 | 38 | 53 | 31 | 31 | 46 | 31 | 40 | 34 | 53 | 26 | 40 | 33 | 24 | 23 |
| DF11 | 57 | 67 | 74 | 47 | 49 | 65 | 51 | 69 | 47 | 70 | 40 | 53 | 53 | 42 | 39 |
| DF13 | 59 | 71 | 77 | 50 | 52 | 69 | 55 | 74 | 49 | 75 | 45 | 56 | 59 | 46 | 43 |

CK's throttle stack, measured on its ph0 funnel (1046 rebalances):
- **Vol target 8%** instead of 11–15%. This is the largest single cut.
- **HoldBreadth** fired on 191 rebalances (18%), cutting exposure ×0.55 each time.
- **CorrBrake** fired on 27 rebalances, ×0.55.
- **probe_frac 0.65:** every entry starts at 65% size, and the pyramid only tops up winners.
- **max_bar_range ≤7%:** 205 slot-fills lost (about 0.2 per rebalance).

**Stage-2 SMA50+EMA21** removed about 810–950 slot-fills per 1046 rebalances, in every book that
uses it (about 0.85 of 20 slots, roughly 4% of the book). These slots stay empty until the next
rebalance, because the engine buys only from `want = top_n` and does not back-fill from rank
21–60. This drag is modest and the DF11 results are net of it. Untested idea: back-fill
Stage-2 rejects from the buffer.

The **breadth-smile chop cut (×0.40)** fires on about 41% of rebalances (428/1046). It is the
biggest throttle overall, but it comes from template 32415 and is shared by LIVE2 and every test,
so it is not part of the gap.

**Verdict for Task A:** the extra gates did not cause silent skips. CK's under-exposure was
deliberate sizing (VT8 + HoldBreadth + CorrBrake + probe), designed on the assumption that idle
cash would be in Gold. With liquid-only cash those throttles cost about 4.7pp CAGR, which is not
worth it.

## 3. Switch-2 evidence: GOLDBEES `gold_df` overlay on the DF11 idle cash (3-offset means)

| | 2012-26 | IS 2011-18 | OOS 2019-26 | last 2y |
|---|---|---|---|---|
| DF11 equity only | 22.17 / 13.17 / 1.69 | 17.52 / 13.17 | 24.77 / 9.89 | 6.90 / 7.94 |
| DF11 + gold sleeve | 23.92 / 13.11 / 1.83 | 17.57 / 12.90 | 29.27 / **12.78** | 16.16 / 11.52 |

- Overall, gold adds **+1.75pp CAGR** and lifts Calmar from 1.69 to 1.83. Gold is on during 59% of sessions.
- Almost all of that gain comes after 2019. In-sample it is +0.05pp. Year by year it is
  negative in 2013–15, 2017 and 2021, and **2025 alone contributes +21.9pp.** It also raises the
  OOS MaxDD by about 3pp.
- For comparison, the engine-native gold-only Calmar King run gained +2.7pp, but with about 64%
  idle cash; here idle cash is about 45%. The two are consistent.
- **Conclusion:** gold is a regime bet that has paid recently. It should be judged on its own
  switch, exactly as proposed.

## 4. Honest verdict
1. **The equity engine upgrade is real at equal exposure.** DF11 (6 tranches, top 20,
   downside_fast VT11, 5-day −8% early exit, Stage-2 entry, 1.0x, LIQUIDCASE) beats LIVE2 on
   CAGR, MaxDD, worst-offset DD, Calmar, IS Calmar, worst year and rolling-3y, in all 3 offsets.
   The margin is meaningful but not huge: about +1pp CAGR, about −1.5pp DD, Calmar +0.2.
2. **Caveats:**
   - The 4 knobs were chosen after many lab trials, so some selection bias remains. The
     IS-Calmar improvement and the consistency across offsets reduce that concern but do not
     remove it.
   - The knobs were not ablated one by one, and tranches 3→6 and top-N 30→20 changed at the
     same time.
   - Template 32415 sizes inverse_vol while live A5 sizes equal-weight. That parity gap affects
     the LIVE2 baseline too and must be settled before the paper book starts.
   - Last-2y performance is weak for every equity variant. Nothing here fixes the 2025 factor drought.
3. **Do not promote Calmar King as the equity engine.** Its Calmar edge disappears once idle
   cash is honestly liquid.
4. **Gold stays a separate switch,** to be decided on forward paper evidence. Its backtest edge
   is concentrated in 2019–26, and especially 2025.
5. **Next step:** follow `two_switch_paper_plan.md`. Paper-trade DF11 beside LIVE2 for at least
   6 months, run the gold ledger in parallel, and promote nothing live until the gates pass.

## 5. Files
- `agy_lab/claude_next_verdict.md` (this file) and `agy_lab/two_switch_paper_plan.md`
- `tests/AGY_EQ_CLEAN_DF11.json`, `tests/AGY_EQ_CLEAN_DF13.json`, `tests/DIAG_CK_LIQ.json`, `tests/DIAG_LIVE2_IMP.json`
- `results/AGY_EQ_CLEAN_DF1{1,3}/ph{0,1,2}.json`, `results/DIAG_*/ph0.json`
- `agy_lab/diag/*.json` (daily invested + rebalance funnels), `agy_lab/audit_old_invested.json`, `agy_lab/gold_overlay_eqclean.json`
- `agy_lab/audit_exposure.py`, `agy_lab/claude_next_report.py`, `agy_lab/gold_sleeve_paper.py`
- Engine backup: `backend/backtest/positional_engine.py.bak-diag-20261216`
