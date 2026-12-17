# OB1 6T/20 Small-Capital Cost Check (₹10L – ₹20L)

**Date:** 2026-12-17  
**Workspace:** `/root/a5lab/cash_lab/` on `ohm-lab` (read-only PostgreSQL `default_transaction_read_only = on`; zero edits outside `/root/a5lab/cash_lab/`).  
**Setup:** `pos_trigger_mode = "breakout"`, `pos_buy_delay_days = 0`, `ph0/1/2`, `2012-01-01..2026-10-30` (`IS 2012–18`, `OOS 2019–26`), `pos_cash_annual_pct = 6.0%`, `capital = compounding_min_capital` at `₹10L / ₹12.5L / ₹15L / ₹20L`.

---

## STEP 1 — What the Engine Charges Today (Code Audit, Template `32415`)

All line numbers refer to `/root/a5lab/cash_lab/positional_engine_cashlab.py` (copied verbatim from `backend/backtest/positional_engine.py`).

### 1. Per-Buy and Per-Sell Charges Today

| Charge Item | Buy | Sell | Type | Template `32415` Value | Code Lines |
|---|---|---|---|---|---|
| **Slippage** | Yes (`+slip%`) | Yes (`-exit_slip%`) | `%` of fill price | `0.20%` buy & `0.20%` sell (`exit_slippage_pct = None` falls back to `slippage_pct`) | `L1135, L1142–1146, L1842, L4042` |
| **Market Impact** | Yes (`+imp%`) | Yes (`-imp%`) | `%` (`1.0 × ATR% × sqrt(val/ADV20)`, cap `10%`) | `pos_impact_coef = 1.0` | `L1695–1719, L1844–1848, L4058–4065` |
| **STT** | Yes | Yes | `%` of trade value | `0.10%` | `L53, L1136` |
| **Stamp Duty** | Yes | No | `%` of trade value | `0.015%` | `L54, L1137` |
| **Exchange + SEBI** | Yes | Yes | `%` of trade value (bundled; no separate SEBI or GST field) | `0.0030%` *(real NSE+SEBI+18% GST ≈ `0.00362%`, diff ~₹0.06/₹10k)* | `L53, L1138` (`simulator.py:152`) |
| **Brokerage** | Yes | Yes | Flat ₹/order | `₹0.00` (Dhan delivery) | `L55, L1140` |
| **DP Charge** | No | **Yes (already in engine!)** | Flat ₹ per sell per stock | **`₹14.75`** (`₹12.50 + 18% GST`) | `L54, L1139, L1849` |
| **Buy-Leg Deduction** | Deducted via `bc_ps` on exit | — | `pos_charge_buy_costs = True` | Enabled (`True`) | `L1132, L1852, L4090–4091` |

Quoted core cost lines (`positional_engine_cashlab.py`):
```python
# Lines 51-55:
def _leg_cost(value: float, is_sell: bool, cfg: dict) -> float:
    """Same Dhan equity-delivery model as simulator._leg_costs."""
    c = value * cfg["stt_pct"] / 100 + value * cfg["exchange_charges_pct"] / 100
    c += cfg["dp_charge"] if is_sell else value * cfg["stamp_duty_pct"] / 100
    return c + cfg.get("brokerage_per_order", 0.0)

# Lines 1842, 1849, 1852 (sell path):
net = round(exit_px * (1 - exit_slip / 100), 2)
pnl = (net - h["entry"]) * h["qty"] - _leg_cost(net * h["qty"], True, cfg)
pnl -= h.get("bc_ps", 0.0) * h["qty"]

# Lines 4042-4045 & 4062-4064 (buy path):
entry = round(gross * (1 + slip / 100), 2)
qty = int(alloc / entry)
if qty <= 0:
    continue
```

### 2. Whole Shares, `1 Share > Slot`, and Minimum Order Value
- **Whole shares only?** **Yes, already enforced:** `qty = int(alloc / entry)` (`floor(slot / price)`) at lines `4043` and `4062` (after market impact).
- **What happens when `1 share > slot` (`qty <= 0`)?** Today's engine **silently skips the buy (`continue`), does NOT log it, and does NOT backfill the slot** (unlike missed breakout triggers at `L4013–4019`, which pop the next candidate from `_spare` inheriting `alloc`). The slot sits empty in cash for the 21-session cycle.
- **Minimum order value?** `backtest_runs.min_position_value = 0.00`, and `positional_engine_cashlab.py` has **zero references** to `min_position_value` (only `pos_min_close = ₹20.00` stock price floor and `qty <= 0`).

---

## STEP 2 — Patch, Canary & Zero-DB-Write Proofs

Added two default-off flags to `/root/a5lab/cash_lab/positional_engine_cashlab.py` plus pure read-only cost/skip/workload telemetry in `save_diag`:
1. `pos_dp_charge_override` (default `None` → keeps template `₹14.75`; set `20.0` normal, `30.0` stress, `0.0` for zero-DP reference).
2. `pos_qty0_backfill` (default `False` → keeps silent skip; when `True`, logs every `qty <= 0` skip and backfills from `_spare` inheriting `alloc`, identical to `trig_backfill`).
3. Stress case sets `slippage_pct = 0.40` (`2×` baseline `0.20%` on both buy and sell) + `pos_dp_charge_override = 30.0`.

- **Step 2 Canary (`flags OFF`, ₹15L breakout `C0` vs existing `cash_lab` curves):**
  - `LIVE2 3T/30` (`ph0/1/2`): `₹22,945,646.95`, `₹20,866,929.85`, `₹23,472,657.32` — **`0.0000` paisa max daily diff**, exact trades (`6005 / 5991 / 6044`).
  - `OB1 6T/20` (`ph0/1/2`): `₹29,660,870.95`, `₹28,134,403.17`, `₹28,665,525.74` — **`0.0000` paisa max daily diff**, exact trades (`8006 / 7937 / 7955`).
- **Zero DB Writes Verified (`a5lab`):** `backtest_runs` = `3,212 → 3,212`, `backtest_trades` = `2,142,553 → 2,142,553`.

---

## STEP 3 & 4 — Results Matrix (Normal & Stress, ₹10L – ₹20L)

Because today's engine (`OFF`) ALREADY charges `₹14.75` DP and whole-share flooring, `dOFF` shows the incremental change from turning on `₹20 DP + qty0 backfill` (or `₹30 DP + 2× slip + backfill`), while **`dDP0`** shows the **full** CAGR impact vs a `₹0 DP` baseline.  
Because equity compounds `~10–15×` by 2026, bracketed `[12–13]` values show **Year 1–2 starting-capital** figures (before compounding outgrows initial ₹10L–₹20L).

### Table 1 — Normal Costs (`DP ₹20` flat/sell, `slip 0.20%`, whole shares + `qty0` backfill)

| Cap | Config | CAGR / DD(W) / Cal | IS / OOS Cal | 24–26 CAGR/DD | `dOFF` / `dDP0` | Med / p10 Buy `[12–13]` | Skips/yr (%) `[12–13]` | Chg% (DP%) `[12–13]` | RB/mo / Ord/mo / MaxD |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **₹10L** | `L2_3T30` | `19.29 / 12.96 (13.0) / 1.49` | `1.18 / 1.95` | `8.5 / 11.8` | `-0.12 / -0.36` | `₹25k/6k [₹7k/4k]` | `5.0 (1.23%) [2.8%]` | `0.83% (0.26%) [0.97%]` | `2.9 / 67 / 56` |
| **₹10L** | `OB1_3T30` | `18.88 / 12.26 (12.9) / 1.54` | `1.34 / 2.43` | `8.9 / 8.8` | `-0.02 / -0.24` | `₹21k/5k [₹6k/2k]` | `5.3 (1.29%) [2.9%]` | `0.81% (0.25%) [0.89%]` | `2.9 / 67 / 59` |
| **₹10L** | `L2_6T20` | `20.94 / 12.93 (13.5) / 1.62` | `1.37 / 1.87` | `8.1 / 12.9` | `-0.18 / -0.45` | `₹20k/5k [₹5k/3k]` | `8.0 (1.48%) [4.7%]` | `0.86% (0.32%) [1.15%]` | `5.9 / 88 / 55` |
| **₹10L** | **`OB1_6T20`** | **`21.35 / 11.97 (12.7) / 1.79`** | **`1.50 / 2.61`** | **`10.1 / 9.1`** | `-0.15 / -0.44` | `₹18k/4k [₹4k/2k]` | `9.2 (1.69%) [5.4%]` | `0.85% (0.31%) [1.10%]` | `5.9 / 89 / 44` |
| **₹12.5L** | `L2_3T30` | `19.41 / 12.94 (13.0) / 1.50` | `1.20 / 1.94` | `8.5 / 11.9` | `-0.08 / -0.24` | `₹31k/8k [₹8k/4k]` | `3.5 (0.86%) [1.7%]` | `0.78% (0.20%) [0.87%]` | `2.9 / 67 / 56` |
| **₹12.5L** | `OB1_3T30` | `18.96 / 12.62 (13.0) / 1.50` | `1.34 / 2.39` | `8.9 / 8.9` | `-0.04 / -0.21` | `₹26k/6k [₹7k/3k]` | `3.9 (0.96%) [2.6%]` | `0.76% (0.20%) [0.79%]` | `2.9 / 67 / 59` |
| **₹12.5L** | `L2_6T20` | `21.03 / 13.00 (13.6) / 1.62` | `1.38 / 1.86` | `8.1 / 13.0` | `-0.15 / -0.37` | `₹25k/6k [₹6k/3k]` | `6.2 (1.15%) [4.2%]` | `0.80% (0.25%) [1.01%]` | `5.9 / 88 / 53` |
| **₹12.5L** | **`OB1_6T20`** | **`21.39 / 12.00 (12.7) / 1.79`** | **`1.50 / 2.59`** | **`10.0 / 9.2`** | `-0.18 / -0.38` | `₹22k/5k [₹5k/2k]` | `7.2 (1.31%) [4.6%]` | `0.79% (0.25%) [0.97%]` | `5.9 / 89 / 44` |
| **₹15L** | `L2_3T30` | `19.47 / 12.97 (13.0) / 1.50` | `1.21 / 1.94` | `8.5 / 11.9` | `-0.06 / -0.21` | `₹38k/10k [₹10k/5k]` | `2.6 (0.64%) [1.3%]` | `0.74% (0.17%) [0.81%]` | `2.9 / 67 / 56` |
| **₹15L** | `OB1_3T30` | `18.97 / 12.62 (13.0) / 1.50` | `1.35 / 2.37` | `8.9 / 8.9` | `-0.01 / -0.14` | `₹32k/8k [₹9k/4k]` | `3.3 (0.80%) [2.3%]` | `0.72% (0.17%) [0.73%]` | `2.9 / 67 / 59` |
| **₹15L** | `L2_6T20` | `21.14 / 13.04 (13.6) / 1.62` | `1.40 / 1.86` | `8.1 / 13.0` | `-0.10 / -0.29` | `₹31k/7k [₹8k/4k]` | `5.0 (0.93%) [3.5%]` | `0.76% (0.21%) [0.92%]` | `5.9 / 88 / 53` |
| **₹15L** | **`OB1_6T20`** | **`21.45 / 12.03 (12.7) / 1.79`** | **`1.51 / 2.56`** | **`10.0 / 9.2`** | `-0.14 / -0.31` | `₹27k/5k [₹6k/3k]` | `6.1 (1.12%) [4.2%]` | `0.75% (0.21%) [0.88%]` | `5.9 / 89 / 44` |
| **₹20L** | `L2_3T30` | `19.48 / 13.00 (13.0) / 1.50` | `1.21 / 1.93` | `8.4 / 12.0` | `-0.07 / -0.18` | `₹51k/13k [₹13k/7k]` | `1.7 (0.41%) [0.9%]` | `0.70% (0.13%) [0.72%]` | `2.9 / 67 / 56` |
| **₹20L** | `OB1_3T30` | `19.00 / 12.75 (13.2) / 1.49` | `1.34 / 2.36` | `8.8 / 8.9` | `-0.01 / -0.11` | `₹43k/10k [₹12k/5k]` | `2.2 (0.55%) [1.7%]` | `0.68% (0.12%) [0.65%]` | `2.9 / 67 / 59` |
| **₹20L** | `L2_6T20` | `21.19 / 13.09 (13.7) / 1.62` | `1.41 / 1.85` | `8.0 / 13.1` | `-0.06 / -0.19` | `₹42k/10k [₹10k/5k]` | `3.9 (0.73%) [2.6%]` | `0.71% (0.15%) [0.81%]` | `5.9 / 88 / 53` |
| **₹20L** | **`OB1_6T20`** | **`21.55 / 12.04 (12.7) / 1.79`** | **`1.53 / 2.56`** | **`9.9 / 9.3`** | `-0.06 / -0.20` | `₹37k/7k [₹9k/4k]` | `4.3 (0.80%) [3.1%]` | `0.70% (0.15%) [0.77%]` | `5.9 / 89 / 44` |

### Table 2 — Stress Costs (`slip ×2 = 0.40%` buy & sell + `DP ₹30` flat/sell, whole shares + `qty0` backfill)

| Cap | Config | CAGR / DD(W) / Cal | IS / OOS Cal | 24–26 CAGR/DD | `dOFF` / `dDP0` | Med / p10 Buy `[12–13]` | Skips/yr (%) `[12–13]` | Chg% (DP%) `[12–13]` | RB/mo / Ord/mo / MaxD |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **₹10L** | `L2_3T30` | `17.94 / 13.28 (13.6) / 1.35` | `1.05 / 1.77` | `7.3 / 12.2` | `-1.47 / -1.71` | `₹22k/6k [₹6k/4k]` | `5.2 (1.27%) [2.8%]` | `0.98% (0.41%) [1.23%]` | `2.9 / 67 / 56` |
| **₹10L** | `OB1_3T30` | `17.47 / 12.89 (13.5) / 1.36` | `1.21 / 2.18` | `7.7 / 9.3` | `-1.43 / -1.65` | `₹19k/5k [₹6k/2k]` | `5.9 (1.43%) [3.0%]` | `0.96% (0.40%) [1.13%]` | `2.9 / 67 / 58` |
| **₹10L** | `L2_6T20` | `19.57 / 13.53 (14.6) / 1.45` | `1.24 / 1.69` | `6.9 / 13.5` | `-1.55 / -1.82` | `₹18k/4k [₹5k/3k]` | `8.5 (1.58%) [4.7%]` | `1.05% (0.50%) [1.50%]` | `5.9 / 88 / 55` |
| **₹10L** | **`OB1_6T20`** | **`19.99 / 12.13 (12.9) / 1.65`** | **`1.37 / 2.42`** | **`8.9 / 9.5`** | `-1.51 / -1.80` | `₹16k/3k [₹4k/2k]` | `9.8 (1.79%) [5.5%]` | `1.03% (0.49%) [1.45%]` | `5.9 / 89 / 44` |
| **₹12.5L** | `L2_3T30` | `18.08 / 13.25 (13.5) / 1.36` | `1.08 / 1.76` | `7.3 / 12.3` | `-1.41 / -1.57` | `₹29k/8k [₹8k/4k]` | `3.7 (0.90%) [1.8%]` | `0.90% (0.32%) [1.07%]` | `2.9 / 67 / 56` |
| **₹12.5L** | `OB1_3T30` | `17.57 / 13.39 (13.5) / 1.31` | `1.18 / 2.15` | `7.7 / 9.3` | `-1.43 / -1.60` | `₹24k/6k [₹7k/3k]` | `4.3 (1.05%) [2.6%]` | `0.88% (0.32%) [0.99%]` | `2.9 / 67 / 58` |
| **₹12.5L** | `L2_6T20` | `19.69 / 13.63 (14.8) / 1.45` | `1.26 / 1.68` | `6.9 / 13.6` | `-1.49 / -1.71` | `₹23k/6k [₹6k/3k]` | `6.4 (1.18%) [4.2%]` | `0.95% (0.40%) [1.29%]` | `5.9 / 88 / 53` |
| **₹12.5L** | **`OB1_6T20`** | **`20.09 / 12.14 (12.8) / 1.66`** | **`1.38 / 2.41`** | **`8.9 / 9.5`** | `-1.48 / -1.68` | `₹20k/4k [₹5k/2k]` | `7.8 (1.43%) [4.6%]` | `0.93% (0.39%) [1.24%]` | `5.9 / 89 / 44` |
| **₹15L** | `L2_3T30` | `18.18 / 13.27 (13.5) / 1.37` | `1.09 / 1.76` | `7.2 / 12.3` | `-1.35 / -1.50` | `₹35k/9k [₹10k/5k]` | `2.8 (0.69%) [1.3%]` | `0.84% (0.27%) [0.97%]` | `2.9 / 67 / 56` |
| **₹15L** | `OB1_3T30` | `17.63 / 13.42 (13.6) / 1.31` | `1.19 / 2.14` | `7.7 / 9.4` | `-1.35 / -1.48` | `₹29k/7k [₹9k/3k]` | `3.4 (0.84%) [2.3%]` | `0.82% (0.26%) [0.89%]` | `2.9 / 67 / 58` |
| **₹15L** | `L2_6T20` | `19.81 / 13.65 (14.8) / 1.46` | `1.29 / 1.68` | `6.9 / 13.7` | `-1.43 / -1.62` | `₹28k/7k [₹7k/4k]` | `5.4 (1.01%) [3.6%]` | `0.88% (0.33%) [1.16%]` | `5.9 / 88 / 53` |
| **₹15L** | **`OB1_6T20`** | **`20.18 / 12.14 (12.8) / 1.67`** | **`1.40 / 2.39`** | **`8.8 / 9.6`** | `-1.41 / -1.58` | `₹25k/5k [₹6k/3k]` | `6.4 (1.17%) [4.2%]` | `0.87% (0.33%) [1.11%]` | `5.9 / 89 / 44` |
| **₹20L** | `L2_3T30` | `18.19 / 13.36 (13.7) / 1.36` | `1.09 / 1.75` | `7.2 / 12.4` | `-1.36 / -1.47` | `₹47k/13k [₹13k/7k]` | `1.8 (0.43%) [0.9%]` | `0.78% (0.20%) [0.85%]` | `2.9 / 67 / 56` |
| **₹20L** | `OB1_3T30` | `17.70 / 13.48 (13.7) / 1.31` | `1.20 / 2.13` | `7.7 / 9.4` | `-1.31 / -1.41` | `₹39k/10k [₹12k/5k]` | `2.5 (0.61%) [1.9%]` | `0.76% (0.20%) [0.78%]` | `2.9 / 67 / 58` |
| **₹20L** | `L2_6T20` | `19.91 / 13.69 (14.8) / 1.46` | `1.29 / 1.67` | `6.8 / 13.7` | `-1.34 / -1.47` | `₹38k/9k [₹10k/5k]` | `4.0 (0.75%) [2.6%]` | `0.80% (0.24%) [0.98%]` | `5.9 / 88 / 53` |
| **₹20L** | **`OB1_6T20`** | **`20.31 / 12.23 (12.8) / 1.66`** | **`1.41 / 2.37`** | **`8.8 / 9.7`** | `-1.30 / -1.44` | `₹34k/7k [₹9k/4k]` | `4.4 (0.81%) [3.0%]` | `0.79% (0.24%) [0.94%]` | `5.9 / 89 / 44` |

---

## PRE-REGISTERED PASS GATES (`OB1 6T/20` vs `LIVE2 3T/30`)

Gates: (1) `CAGR >= LIVE2`, (2) `Calmar >= LIVE2 + 0.15`, (3) `IS Cal` AND `OOS Cal >= LIVE2`, (4) `skipped buys <= 5.0%`.

| Capital | Case | `dCAGR` | `dCalmar` (`>= +0.15`) | IS / OOS Cal (`OB1` vs `LIVE2`) | Skips Full `[Yr 1–2]` | **Verdict** |
|---|---|---:|---:|---|---:|---|
| **₹10L** | Normal | `+2.06 pp` | `+0.299` | `1.50 vs 1.18` / `2.61 vs 1.95` | `1.69% [5.37%]` | **PASS** *(Yr 1–2 skips `>5%`)* |
| **₹10L** | Stress | `+2.05 pp` | `+0.301` | `1.37 vs 1.05` / `2.42 vs 1.77` | `1.79% [5.53%]` | **PASS** *(Yr 1–2 skips `>5%`)* |
| **₹12.5L** | Normal | **`+1.98 pp`** | **`+0.285`** | **`1.50 vs 1.20` / `2.59 vs 1.94`** | **`1.31% [4.62%]`** | **CLEAN PASS (all gates)** |
| **₹12.5L** | Stress | **`+2.01 pp`** | **`+0.294`** | **`1.38 vs 1.08` / `2.41 vs 1.76`** | **`1.43% [4.59%]`** | **CLEAN PASS (all gates)** |
| **₹15L** | Normal | `+1.98 pp` | `+0.284` | `1.51 vs 1.21` / `2.56 vs 1.94` | `1.12% [4.18%]` | **CLEAN PASS** |
| **₹15L** | Stress | `+2.00 pp` | `+0.296` | `1.40 vs 1.09` / `2.39 vs 1.76` | `1.17% [4.21%]` | **CLEAN PASS** |
| **₹20L** | Normal | `+2.07 pp` | `+0.295` | `1.53 vs 1.21` / `2.56 vs 1.93` | `0.80% [3.07%]` | **CLEAN PASS** |
| **₹20L** | Stress | `+2.12 pp` | `+0.301` | `1.41 vs 1.09` / `2.37 vs 1.75` | `0.81% [3.03%]` | **CLEAN PASS** |

*(Note: `OB1 3T/30` also beats `LIVE2 3T/30` on Calmar in both IS and OOS at every capital level in normal and stress, though it gives up `-0.4` to `-0.5 pp` CAGR vs `LIVE2 3T/30`, whereas `OB1 6T/20` beats `LIVE2 3T/30` by `+2.0 pp` CAGR AND `+0.29` Calmar.)*

---

## Why Small-Capital DP Charges Do NOT Kill `OB1 6T/20`

1. **Flat DP drag is tiny relative to the `OB1 6T/20` edge:** At `₹12.5L` (normal `DP ₹20`), `OB1 6T/20` pays `0.25%/yr` in DP (`0.79%/yr` total charges; `0.97%/yr` in Yr 1–2) vs `LIVE2 3T/30`'s `0.20%/yr` DP (`0.78%/yr` total; `0.87%/yr` Yr 1–2) — an extra DP cost of just **`+0.05%/yr`** (`+0.10%/yr` in Yr 1–2). Even under `₹30` DP + `2×` slippage stress, `OB1 6T/20` retains **`+2.01 pp` CAGR** and **`+0.294` Calmar** over `LIVE2 3T/30`.
2. **Workload is smoother, not spikier:** `OB1 6T/20` runs `5.9` rebalances/month and `89` orders/month vs `2.9` rebalances and `67` orders/month on `LIVE2 3T/30` (`+33%` order volume), **but** peak single-day orders are actually **lower** (`44` max vs `56` on `LIVE2 3T/30`) because exits/entries are spread across 6 staggered tranches.
3. **Only real small-capital friction is Year-1 slot size at ₹10L:** At `₹10L`, Year 1–2 median buy size on `OB1 6T/20` is `₹4k` (p10 `₹2k`) and `5.4%–5.5%` of early buys are skipped for `1 share > slot`. By `₹12.5L`, Year 1–2 skips drop to `4.6%` (`1.3%–1.4%` full period) and every gate passes cleanly.

---

## FINAL VERDICT (One Line Per Capital Level)

- **Lowest capital where `OB1 6T/20` passes:** **`₹10L`** on the full 2012–26 pre-registered gates (`1.69% / 1.79%` skips), and **`₹12.5L`** if you also require Year 1–2 starting-capital skips `<= 5%` (`4.62% / 4.59%`).
- **₹10L:** Run **`OB1 6T/20`** (passes every full-period gate by `+2.05 pp` CAGR / `+0.30` Calmar in both normal & stress; just expect `~5.4%` skipped high-priced stocks in Year 1–2 until equity grows past ₹12L — or `OB1 3T/30` if you strictly want `<3%` Year-1 skips and lower rebalance cadence).
- **₹12.5L:** Run **`OB1 6T/20`** — **clean PASS** on every pre-registered gate in both normal and stress (even on Year 1–2 skips at `4.6%`), beating `LIVE2 3T/30` by `+1.98–2.01 pp` CAGR and `+0.29` Calmar.
- **₹15L:** Run **`OB1 6T/20`** — clean PASS (`+1.98–2.00 pp` CAGR, `+0.28–0.30` Calmar, `1.1%` full / `4.2%` Yr 1–2 skips, `0.75%` total charges/yr).
- **₹20L:** Run **`OB1 6T/20`** — clean PASS (`+2.07–2.12 pp` CAGR, `+0.30` Calmar, `0.8%` full / `3.1%` Yr 1–2 skips, `0.70%` total charges/yr).
EOF"