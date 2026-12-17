# `BRK_OB1_6T20` vs `BRK_LIVE2_3T30` — Full Parameter Diff & Engine Spec

**Source:** Merged payloads over template `backtest_runs.id = 32415` (`VAL2_OB1_FL.json` vs `VAL2_LIVE2_FL.json`, both with `pos_trigger_mode = "breakout"`).  
**Engine:** `/root/a5lab/cash_lab/positional_engine_cashlab.py` + `/root/a5lab/cash_lab/ro_runner.py` (read-only audit, no runs).

---

## 1. Full Payload Diff (All 11 Differing Parameters)

Every other column and `params` field (ranking `composite_rs`, `pos_rebalance_days=21`, `pos_buffer_n=60`, breadth band `45–70 / 0.40`, breakout trigger `high` / `0%` / `carry 5` / `1%` limit / `pos_trigger_backfill=True`, `pos_exit_lock_mode="defer"`, `pos_impact_coef=1.0`, `pos_cash_annual_pct=6.0`, `pos_cash_cal_days=True`, `pos_atr_max_pct=5.0`, `pos_min_ifp_score=0.38`, `pos_min_turnover_cr=6.0`, `adv_position_cap_pct=2.0`, costs, compounding) is **identical**.

| Engine Flag / Column | `BRK_LIVE2_3T30` (Live) | `BRK_OB1_6T20` | Where Set |
|---|---|---|---|
| `pos_tranches` | `3` | **`6`** | Column + `params` |
| `pos_top_n` | `30` | **`20`** | Column + `params` |
| `pos_vol_mode` | `None` *(defaults to `"total"`)* | **`"downside_fast"`** | `params` |
| `pos_vol_target_pct` | `15` | **`11.0`** | Column + `params` |
| `pos_size_mode` | `"inverse_vol"` | **`"vantharp_low"`** | Column + `params` |
| `pos_vt_low_days` | `None` *(unused)* | **`10`** | `params` |
| `pos_entry_above_sma50` | `None` (`False`) | **`True`** | `params` |
| `pos_entry_above_ema21` | `None` (`False`) | **`True`** | `params` |
| `pos_stage2_backfill` | `None` (`False`) | **`True`** | `params` |
| `pos_early_exit_days` | `None` *(off)* | **`5`** | `params` |
| `pos_early_exit_ret_pct` | `None` *(off)* | **`-8.0`** | `params` |

*(Trivial type-only diff: `pos_vol_max_lev` is `1` in LIVE2 vs `1.0` in OB1; both evaluate to `float 1.0`. `pos_cash_sleeve` is `None` in both.)*

---

## 2. One-Line Explanation of Every Mechanism

- **DF11 (`pos_vol_mode="downside_fast"`, `pos_vol_target_pct=11.0`, `L3323–3355`):** Scales tranche gross exposure by `min(1.0, 11.0 / sigma_ann)` where `sigma_ann = max(dsemi(last 10d), dsemi(last 21d)) × sqrt(252) × 100` and `dsemi(xs) = sqrt(mean(min(r, 0)^2))` over the tranche's own daily returns (fast 10d crash brake on downside vol only).
- **VLB21 (`pos_vol_lb_days=21`, `pos_vol_max_lev=1.0`, `L3323–3355`):** **ON in both** after `>= 60` daily return observations; LIVE2 targets `15.0%` using 21-session **total** sample stdev (`stdev(w_)`), whereas OB1 targets `11.0%` using `downside_fast` (`max` of 10d and 21d downside semi-deviation), both capped at `1.0×` leverage.
- **VT10 / Van Tharp Sizing (`pos_size_mode="vantharp_low"`, `pos_vt_low_days=10`, `L3907–3937`):** Sizes each new buy inversely to its 10-session low stop distance: `risk_pct = clamp((close_t - min(low over 10 sessions ending t)) / close_t, 0.03, 0.20)` (fallback `clamp(atr_pct * 2.5 / 100, 0.03, 0.20)`), weight `w_i = (1/risk_i) / sum(1/risk_j) * (len(adds) / top_n)` (replaces LIVE2's `1 / atr_pct` `inverse_vol`, normalized across `top_n` slots so partial buys never lever the book).
- **Stage-2 Entry Gates (`pos_entry_above_sma50=True`, `pos_entry_above_ema21=True`, `L3593–3608`):** OB1-only filter on new buys requiring signal-day `close > SMA50` AND `close > EMA21` (missing indicator passes; existing holdings unaffected).
- **Backfill Rule (`pos_stage2_backfill=True` + shared `pos_trigger_backfill=True`, `L3545–3622, L4013–4020`):** Two-stage backfill in OB1: (1) any top-20 candidate rejected by Stage-2 (`SMA50`/`EMA21`) is replaced 1-for-1 by the next Stage-2-passing stock from ranks `21..60` (`buffer_n`); (2) shared with LIVE2, any breakout order that doesn't fill within the 5-session carry window is replaced from the remaining `buffer_n` reserve inheriting the same rupee `alloc`.
- **Early Exit (`pos_early_exit_days=5`, `pos_early_exit_ret_pct=-8.0`, `L2460–2499`):** OB1-only fail-fast check evaluated **once** on the close of the 5th session after entry fill — if `close <= entry_px * 0.92`, exits at the next open (`EARLY_EXIT`, subject to exit-lock deferral).
- **Breadth Band (`pos_b200_band_lo=45.0`, `pos_b200_band_hi=70.0`, `pos_b200_mid_cut=0.40`, `L3290–3309`):** **Shared in both**; computes % of liquid universe (`turnover_1m_avg_cr >= 6.0 Cr`) with `close > SMA200` on rebalance day — if `45.0% <= breadth < 70.0%` (chop zone), multiplies tranche gross exposure by `0.40×` (outside `45–70%`, no cut; `pos_breadth_scaling=False`).
- **`top_n` / `buffer_n` (`L1037–1038`):** OB1 holds up to **`20` stocks per tranche** (`6 × 20 = 120` max slots across book) vs LIVE2's **`30` per tranche** (`3 × 30 = 90` max slots), both using a **`60`-rank exit buffer** (existing holdings stay until ranked `> 60`).
- **Tranche Count (`pos_tranches`):** **`6` independent tranches** in OB1 vs **`3`** in LIVE2, each running the same 21-session rebalance cycle (`pos_rebalance_days = 21`) on staggered sessions.
- **Cash Buffer (`pos_cash_buffer_pct=None`, `pos_cash_annual_pct=6.0`, `pos_cash_cal_days=True`, `L828, L3316`):** **No permanent cash buffer** in either config (`pos_cash_buffer_pct = 0%`; template's `itf_capital_pct = 95.0` is unused by `positional_engine`); uninvested cash earns `6.0%/yr` accrued on calendar days (`pos_cash_sleeve = None`).

---

## 3. Per-Tranche Capital Split & Stagger / Start-Date Offset Rule

- **Per-Tranche Capital Split (`ro_runner.py:276–283`):** Total book `capital` and `compounding_min_capital` are divided equally across `tr = pos_tranches`:
  - `tranche_capital = capital / tr`, `tranche_comp_floor = compounding_min_capital / tr`.
  - Equal-weight baseline slot (`base_capital / top_n` at `100%` exposure):
    - At **₹12.5L:** LIVE2 `3T/30` = `₹4,16,667 / tranche` → `₹13,889 / slot`; OB1 `6T/20` = `₹2,08,333 / tranche` → `₹10,417 / slot`.
    - At **₹15.0L:** LIVE2 `3T/30` = `₹5,00,000 / tranche` → `₹16,667 / slot`; OB1 `6T/20` = `₹2,50,000 / tranche` → `₹12,500 / slot`.
- **Stagger / Offset Rule (`ro_runner.py:284`, `positional_engine_cashlab.py:1021, 3092`):**
  - Tranche `k ∈ {0, ..., tr-1}` receives `pos_phase_days = (phase_offset + round(21 * k / tr)) % 21`.
  - Inside the engine, a tranche rebalances (and makes its very first entry) on trading-session index `i` (counting from `start_date`) whenever `(i - pos_phase_days) % 21 == 0` — i.e., tranche `k` starts on trading day `pos_phase_days` and repeats every 21 trading sessions.
  - Concrete `pos_phase_days` schedules (spacing between consecutive tranches):
    - **`LIVE2 3T/30` (every 7 sessions):** `ph0 → [0, 7, 14]`, `ph1 → [1, 8, 15]`, `ph2 → [2, 9, 16]`.
    - **`OB1 6T/20` (every 3–4 sessions):** `ph0 → [0, 4, 7, 10, 14, 18]`, `ph1 → [1, 5, 8, 11, 15, 19]`, `ph2 → [2, 6, 9, 12, 16, 20]`.
