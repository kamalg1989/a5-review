# Claude — DD4 Verdict: 4 Cheap Drawdown Levers, Head-to-Head, Plus the Equal-Weight LIVE2 Baseline

Date: 2026-12-16. All work is in /root/a5lab. /root/ohm-a5 was not touched and no databases were dropped.

**Settings for every run:** template 32415, `capital = compounding_min_capital = 1500000` (honest 15L floor),
`pos_impact_coef = 1.0`, `pos_cash_cal_days = True` (100% LIQUIDCASE 6% cal-day cash), `pos_exit_lock_mode = "defer"`.
There is **zero** Gold, Gilt or Nasdaq (`pos_cash_sleeve` is null in every spec). Metrics come from engine-native curves via
`agy_lab/run_bt_v2.py`. Raw tables: `agy_lab/claude_dd4_report_ph0.txt` (Stage 1) and `agy_lab/claude_dd4_report_3off.txt` (Stage 2).

## 0. Engine changes (opt-in, verified inert)
- Backup: `backend/backtest/positional_engine.py.bak-dd4-20261216`.
- `pos_early_exit_continuous` (default False): when True, the early-exit stop is tested on the close of
  **every** session 1..N after the entry fill, instead of only on session N. Same `ee_px`, same next-open sell, same
  exit lock.
- `pos_early_doa_days` + `pos_early_doa_ret_pct` (default None): a one-shot check on the close of session
  `doa_days`; the position exits at the next open if `close <= ee_px*(1+doa/100)`.
- `pos_max_per_sector` (default None): a hard count cap per `symbols_meta.sector` (the same source as
  `outbox_lab/build_cache.py`), applied per tranche. Current holdings count once, and each candidate accepted in rank order
  counts as it is taken. The cap runs after all entry gates, Stage-2 back-fill included, and immediately before
  `adds = buyable_syms[:slots]`. NULL-sector names are exempt.
- Each run logs a `DD4` line with flag counts (`ee_cont_flags`, `doa_flags`, `sector_skips`).
- **Inertness:** `py_compile` passes. `DD_INERT_OB1_FL` (an exact copy of the VAL2_OB1_FL spec, run after the patch)
  reproduced **all 6 tranche curve files byte-for-byte** against the original VAL2_OB1_FL ph0.
- `ob_tools/run_queue.sh` now honours `P=` (default 3, so its behaviour is unchanged). `ob_tools/slot_queue.sh` is new: a global
  3-slot limiter.

Run ids: DD0 900328/29/30 · DD1 900326/33/34 · DD3 900322/31/32 · DD2 900327 · DD4 900323 · DD5 900325 ·
INERT 900324 (ph0/1/2 order where three are listed).

## 1. Stage 1 — Phase-0 screen (ph0 only, base = VAL2_OB1_FL ph0)

| metric | OB1 base | DD1 VT9 | DD2 brakes | **DD3 cont10/−8** | DD4 cont12/−7 | DD5 cont10/−7+DOA+sec3 |
|---|---:|---:|---:|---:|---:|---:|
| 2012-26 CAGR | 23.21 | 21.74 | 22.42 | **21.95** | 21.80 | 19.63 |
| MaxDD | 12.01 | 11.03 | 11.85 | **11.07** | 11.65 | 12.23 |
| Calmar | 1.93 | 1.97 | 1.89 | **1.98** | 1.87 | 1.61 |
| IS Calmar | 1.47 | 1.51 | 1.44 | **1.55** | 1.49 | 1.33 |
| OOS CAGR / DD | 26.61 / 9.74 | 24.83 / **8.01** | 25.72 / 8.71 | 24.68 / 8.91 | 24.19 / 8.75 | 21.23 / 9.07 |
| last-2y CAGR / DD | 8.38 / 7.85 | 8.02 / 6.42 | 8.13 / 6.58 | 7.19 / 7.16 | 6.53 / 7.16 | 7.55 / 5.72 |
| worst cal. year | −0.32 | +0.31 | −0.08 | +0.32 | +0.38 | −3.03 |
| DD cut per 1pp CAGR | — | 0.67 | 0.20 | **0.75** | 0.26 | n/a (DD worse) |
| EARLY_EXIT trades | 707 | 707 | 705 | 2069 | 2854 | 3588 |

Stage-1 read:
- **DD2 (CorrBrake 0.45/×0.55 + HoldBreadth 0.40/×0.55, the Calmar King thresholds) fails.** It costs 0.8pp CAGR for
  0.16pp of DD and lowers Calmar. Without VT8 and probe sizing, the brakes mostly trim exposure in good tapes.
- **DD4 (12d/−7%) is worse than DD3 on every line.** The tighter, longer stop sells about 40% more names, and the extra
  exits are mostly whipsaws (2024–25 suffer most).
- **DD5 is harmful:** −3.6pp CAGR with higher DD. The DOA filter plus the sector cap removes the leaders of the big
  thematic years (2017 at 35.8 vs 50.0, 2020 at 34.1 vs 47.9, 2021 at 69.6 vs 89.3). Sector concentration *is* the momentum
  edge here. Sector data also covers only 796 of 3262 symbols, so the cap is partial and arbitrary.
- **Top 2 (2012+ Calmar, DD per 1pp CAGR, IS Calmar, OOS DD): DD3 and DD1.** Both went to Stage 2.

## 2. Stage 2 — full 3-offset means (ph0/1/2)

| metric | LIVE2_FL | **DD0 LIVE2 EQ** | DF11_FL | **OB1_FL** | OB1_VT15 | OB1_VT20 | LIVE2_6T20 | OB1_3T30 | **DD1 OB1 VT9** | **DD3 OB1 cont10/−8** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2012-26 CAGR | 20.80 | 21.25 | 21.89 | 22.54 | 22.58 | 22.36 | 22.65 | 20.49 | 21.14 | 21.49 |
| mean MaxDD | 14.31 | 14.60 | 13.16 | 12.39 | 12.23 | 12.36 | 14.17 | 12.27 | 11.48 | **11.40** |
| worst-offset DD | 15.39 | 16.21 | 13.81 | 12.61 | 12.56 | 12.70 | 14.66 | 12.71 | **11.83** | 11.88 |
| Calmar | 1.46 | 1.47 | 1.67 | 1.82 | 1.85 | 1.81 | 1.60 | 1.67 | 1.84 | **1.89** |
| IS CAGR | 15.51 | 15.31 | 17.01 | 17.71 | 18.15 | 17.89 | 17.17 | 15.51 | 16.75 | 17.37 |
| IS Calmar | 1.11 | 1.06 | 1.30 | 1.43 | 1.49 | 1.45 | 1.21 | 1.26 | 1.46 | **1.52** |
| OOS CAGR / DD | 24.30 / 12.46 | 25.39 / 12.63 | 24.78 / 9.88 | 25.27 / 9.91 | 24.84 / 9.52 | 24.72 / 9.63 | 26.05 / 12.96 | 23.72 / 9.99 | 23.60 / **8.39** | 23.61 / 9.61 |
| OOS Calmar | 1.96 | 2.02 | 2.51 | 2.55 | 2.62 | 2.57 | 2.01 | 2.38 | **2.82** | 2.48 |
| last-2y CAGR / DD | 7.09 / 9.84 | 8.26 / 9.65 | 6.91 / 7.93 | 7.95 / 7.91 | 7.80 / 7.71 | 7.29 / 7.90 | 6.65 / 10.36 | 7.93 / 7.40 | 7.69 / **6.35** | 6.87 / 7.56 |
| worst calendar yr | −4.92 | −5.46 | −2.24 | −2.38 | −1.50 | −1.48 | −2.06 | −5.33 | −2.00 | **−0.59** |
| min rolling-3y CAGR | 9.63 | 9.70 | 9.86 | 11.06 | 11.13 | 10.50 | 11.43 | 9.40 | 10.46 | 8.98 |

Lever deltas vs OB1_FL (3-offset means):

| lever | dCAGR | dDD | dWorstDD | dCalmar | dIS Calmar | dOOS DD | DD cut per 1pp CAGR |
|---|---:|---:|---:|---:|---:|---:|---:|
| DD1 VT 11→9 | −1.40 | −0.91 | −0.78 | +0.02 | +0.03 | −1.52 | 0.65 |
| **DD3 continuous 10d/−8%** | −1.05 | −0.99 | −0.73 | **+0.07** | **+0.09** | −0.30 | **0.94** |
| (ref) VT15 lookback | +0.04 | −0.16 | −0.05 | +0.03 | +0.06 | −0.39 | free |

Per-offset Calmar (ph0/ph1/ph2), with IS Calmar in parentheses:
- OB1: 1.93 / 1.74 / 1.79 (1.47 / 1.37 / 1.45)
- DD1: 1.97 / 1.79 / 1.77 (1.51 / 1.42 / 1.45). It beats OB1 in **2 of 3** offsets.
- DD3: 1.98 / 1.88 / 1.80 (1.55 / 1.53 / 1.49). It beats OB1 in **3 of 3** offsets on both Calmar and IS Calmar.

Mean calendar years (%):

| yr | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24 | 25 | 26* |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| LIVE2_FL | 18.3 | 3.7 | 52.8 | 10.3 | 3.1 | 44.7 | −3.0 | 13.5 | 37.8 | 74.6 | 7.9 | 46.4 | 12.4 | 4.4 | 9.0 |
| DD0 LIVE2 EQ | 18.4 | 1.9 | 52.6 | 9.5 | 3.5 | 47.1 | −3.8 | 13.0 | 42.2 | 76.6 | 7.8 | 48.6 | 11.9 | 4.8 | 10.7 |
| OB1_FL | 16.1 | 3.8 | 59.8 | 9.9 | 11.7 | 48.5 | −0.8 | 14.7 | 43.2 | 76.3 | 7.6 | 45.6 | 12.0 | 3.8 | 11.3 |
| DD1 VT9 | 16.0 | 3.8 | 55.0 | 9.3 | 12.3 | 42.8 | −0.4 | 13.7 | 41.5 | 68.0 | 7.0 | 42.6 | 11.4 | 4.1 | 10.4 |
| DD3 cont10 | 15.1 | 4.1 | 57.8 | 9.8 | 12.1 | 46.2 | −0.1 | 14.6 | 42.7 | 72.1 | 6.7 | 43.6 | **8.2** | **3.1** | 10.1 |

\*2026 is year-to-date through 2026-10-30.

Note: OB1_FL (`pos_vt_low_days = 10`) reads 22.54 / 12.39 / Cal 1.82 from `results/VAL2_OB1_FL`. That differs slightly
from the "VT10 22.83 / 1.84" line in the brief; every comparison here uses the on-disk VAL2_OB1_FL files.

## 3. DD0 — the equal-weight LIVE2 baseline (live `a5_live.py` sizing parity, point #6)
- Equal weight vs inverse_vol on LIVE2: CAGR 21.25 vs 20.80, mean DD 14.60 vs 14.31, **worst-offset DD 16.21 vs
  15.39**, Calmar 1.47 vs 1.46, IS Calmar 1.06 vs 1.11, worst year −5.46 vs −4.92.
- **The sizing mode is essentially irrelevant to Calmar** (about 0.01), but equal weight carries about 0.8pp more tail
  DD. The honest live expectation for the current LIVE2 book is therefore **about 21% CAGR, 14.6% mean DD, and up to
  about 16% DD at the worst offset**. Every earlier LIVE2-vs-OB1 comparison still holds: OB1 beats both LIVE2 variants on
  every risk line.

## 4. Honest verdict
1. **DD1 (VT 11→9) is a dial, not a lever.** It scales CAGR (×0.94) and DD (×0.93) almost proportionally, so Calmar
   gains +0.02, which is noise, and it wins only 2 of 3 offsets. It has the best OOS DD (8.39) and last-2y DD (6.35), but
   the same result is available by running OB1 on about 90% of the capital. It does not need a paper-book slot.
2. **DD3 (continuous early exit, sessions 1–10, −8%) is the only lever that improves risk-adjusted return**, not just its
   size. Calmar goes 1.82 → **1.89**, IS Calmar 1.43 → **1.52**, mean DD −1.0pp, worst year −2.4 → −0.6, and it wins
   **all 3 offsets on both Calmar and IS Calmar**. It gives up 1.05pp CAGR. That is 0.94pp of DD per 1pp of CAGR, the best
   ratio tested.
   **Caveats:**
   - The gain is modest (+0.07 Calmar). The OOS DD cut is small (−0.3pp).
   - It is weak in the recent regime: 2024 is 8.2 vs 12.0, last-2y CAGR is 6.9 vs 8.0, and the min rolling-3y CAGR is
     8.98 vs 11.06.
   - It roughly triples EARLY_EXIT trades (about 2,070 vs 710 per offset). The impact-1.0 costs are already included,
     but live it needs a **daily** close-vs-entry check on every position in its first 10 sessions.
3. **DD2 (brakes), DD4 (12d/−7%) and DD5 (DOA + sector cap 3) are rejected.** DD5 is actively harmful, because
   sector-cluster leadership is where this book earns its money.
4. **Paper-book recommendation:** keep **LIVE2 (equal weight = live parity)** as the control. If one cheap
   drawdown lever goes into the 6-month paper book, it should be **DD3: OB1 + `pos_early_exit_days=10`,
   `pos_early_exit_ret_pct=-8`, `pos_early_exit_continuous=True`**. It should be a variant of OB1, not a separate add-on
   to LIVE2, and it should be judged against plain OB1 on realised drawdown. I would **not** stack DD1 on top of it. If
   operations cannot support a daily early-exit check, plain OB1 (or the free VT15 lookback) is the fallback, and nothing
   material is lost: the edge of DD3 over OB1 is real but small.
