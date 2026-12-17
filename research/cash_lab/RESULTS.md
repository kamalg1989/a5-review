# A5 Cash-Parking & Breakout Fill Research Report (Tests E, A, B, C, D)

**Date:** 2026-12-17  
**Workspace:** `/root/a5lab/cash_lab/` on `ohm-lab` (read-only PostgreSQL `default_transaction_read_only = on`; zero edits outside `/root/a5lab/cash_lab/`).  
**Baseline:** `pos_trigger_mode = "breakout"` (live forever-buy: trigger = signal-day HIGH, fill when `high >= trigger`, limit = `trigger × 1.01`, carry 5, backfill), ₹15L floor, `pos_cash_annual_pct = 6.0%`, 3 offsets (`ph0/1/2`), `2012-01-01..2026-10-30` (`IS 2012-18`, `OOS 2019-26`).

---

## 0. Verification & Canary Proofs

1. **Zero DB Writes Verified (`a5lab`):**
   - `backtest_runs`: BEFORE = `3,212` | AFTER = `3,212` (exact match)
   - `backtest_trades`: BEFORE = `2,142,553` | AFTER = `2,142,553` (exact match)
2. **Pre-Patch Dip-Fill Canary (`pos_trigger_mode = None`, copied engine + Read-Only shim vs stored DB runs):**
   - `VAL2_LIVE2_FL` (`900310/11/12`, 3T/30): `ph0 = ₹28,114,192.19` (`6,403` trades), `ph1 = ₹23,411,691.98` (`6,411`), `ph2 = ₹27,228,549.48` (`6,412`) — **`+0.00` paise diff across all 3 offsets.**
   - `VAL2_OB1_FL` (`900307/08/09`, 6T/20): `ph0 = ₹35,056,087.98` (`8,433` trades), `ph1 = ₹30,211,335.92` (`8,441`), `ph2 = ₹31,946,691.63` (`8,328`) — **`+0.00` paise diff across all 3 offsets.**
3. **Post-Patch `C0` Breakout Canary (`pos_buy_delay_days = 0`, before vs after adding delay flag):**
   - `BRK_LIVE2_3T30` (`ph0/1/2`): `₹22,945,646.95`, `₹20,866,929.85`, `₹23,472,657.32` (`6,005 / 5,991 / 6,044` trades) — **`+0.00` paise diff.**
   - `BRK_OB1_3T30` (`ph0/1/2`): `₹20,254,483.40`, `₹20,509,706.74`, `₹22,003,056.74` (`5,962 / 5,975 / 5,993` trades) — **`+0.00` paise diff.**

---

## TEST E — OB1 vs LIVE2 on Breakout Fill (Re-Check of Dec 16 Decision)

All numbers are 3-offset means (`ph0/1/2`), with worst-offset MaxDD in parentheses (`W`). Stored dip-fill runs (`pos_trigger_mode = None`) shown underneath for direct fill-effect comparison.

| Config (₹15L) | 12+ CAGR / DD(W) / Cal | IS (12–18) CAGR / DD / Cal | OOS (19–26) CAGR / DD / Cal | 24–26 CAGR / DD |
|---|---:|---:|---:|---:|
| **`BRK_LIVE2_3T30`** (live) | `19.53 / 12.89 (13.0) / 1.52` | `15.75 / 12.89 / 1.22` | `22.96 / 11.86 / 1.95` | `8.52 / 11.86` |
| **`BRK_OB1_3T30`** | `18.98 / 12.66 (13.0) / 1.50` | `15.77 / 11.77 / 1.34` | `21.89 / 9.22 / 2.38` | `8.86 / 8.90` |
| **`BRK_LIVE2_6T20`** | `21.24 / 13.03 (13.6) / 1.63` | `18.00 / 12.70 / 1.42` | `24.16 / 12.98 / 1.86` | `8.02 / 12.98` |
| **`BRK_OB1_6T20`** | **`21.59 / 12.04 (12.7) / 1.80`** | **`18.38 / 12.04 / 1.53`** | **`24.46 / 9.49 / 2.58`** | **`9.99 / 9.22`** |
| *DIP `LIVE2_3T30` (stored)* | *`20.80 / 14.31 (15.4) / 1.46`* | *`16.95 / 14.10 / 1.21`* | *`24.30 / 12.46 / 1.96`* | *`8.74 / 12.46`* |
| *DIP `OB1_3T30` (stored)* | *`20.49 / 12.27 (12.7) / 1.67`* | *`16.93 / 12.27 / 1.38`* | *`23.72 / 9.99 / 2.38`* | *`9.23 / 9.99`* |
| *DIP `LIVE2_6T20` (stored)* | *`22.65 / 14.17 (14.7) / 1.60`* | *`18.91 / 14.17 / 1.34`* | *`26.05 / 12.96 / 2.01`* | *`8.27 / 12.96`* |
| *DIP `OB1_6T20` (stored)* | *`22.54 / 12.39 (12.6) / 1.82`* | *`19.50 / 12.39 / 1.57`* | *`25.27 / 9.91 / 2.55`* | *`9.13 / 9.86`* |

**Verdict (Test E):** Realistic **breakout fill** cuts CAGR by `~1.0–1.5 pp` across all four configs while trimming MaxDD by `~0.4–1.4 pp`. The Dec 16 choice **still holds on breakout**: **`OB1 6T/20`** dominates `LIVE2 6T/20` and `LIVE2 3T/30` on every metric (`+2.06 pp` CAGR and `-0.85 pp` DD vs live `LIVE2 3T/30`, OOS Calmar `2.58 vs 1.95`, 2024–26 `+9.99%/9.22%` vs `+8.52%/11.86%`). On `3T/30`, `OB1` beats `LIVE2` heavily on OOS DD (`9.22% vs 11.86%`) but trails slightly on full-period CAGR (`18.98% vs 19.53%`).

---

## TEST A — Idle-Cash Floor on Breakout Curves (2012–2026)

Engine-native daily `idle = (equity - stock_mv) / equity` (`3,676` sessions/offset).

### Book-Level Summary (3-Offset Mean & Worst Offset)

| System (Breakout) | p1 | **95% Floor (`p5`)** | **90% Floor (`p10`)** | p25 | Median | Mean | Longest Run `<p5` / `<p10` |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`BRK_LIVE2_3T30`** | `13.4%` | **`17.8%`** *(worst ph `17.0%`)* | **`21.6%`** *(worst ph `21.1%`)* | `29.1%` | `41.8%` | `43.0%` | `33–46d` / `63–93d` |
| **`BRK_OB1_3T30`** | `13.8%` | **`19.5%`** *(worst ph `18.3%`)* | **`23.5%`** *(worst ph `22.3%`)* | `32.0%` | `47.7%` | `47.2%` | `35–70d` / `42–87d` |
| **`BRK_OB1_6T20`** | `15.8%` | **`20.6%`** *(worst ph `19.8%`)* | **`25.1%`** *(worst ph `24.7%`)* | `32.5%` | `46.1%` | `46.9%` | `28–77d` / `49–94d` |

- **Per-tranche floors** are `3–6 pp` lower than the total book because individual tranches spike to ~88–94% invested (e.g., `LIVE2 3T/30` tranche `p5 = 12.2%–19.6%`, `p1 = 6.5%–12.4%`, max runs `<p10` up to `135d`).
- **Worst low-idle bull years (3-offset pooled `p5 / p10`):**
  - `LIVE2 3T/30`: **2017** (`13.6% / 14.4%`), **2021** (`13.8% / 16.9%`), **2018** (`14.2% / 22.0%`), **2019** (`15.6% / 16.9%`). Recent 2024–26: `22.0% / 24.8%` (2024), `36.5% / 37.9%` (2025), `43.9% / 45.3%` (2026).
  - `OB1 3T/30`: **2014** (`17.3% / 19.3%`), **2017** (`17.7% / 19.4%`), **2018** (`17.8% / 26.8%`). Recent 2024–26: `27.8% / 30.8%` (2024), `41.4% / 43.3%` (2025), `51.6% / 53.0%` (2026).

**Verdict (Test A):** Even though mean idle cash is `43%–47%`, the true structural floor held 90%–95% of the time is only **`18%–22%`** on `LIVE2 3T/30` (`20%–24%` on `OB1 3T/30`), and in bull markets (`2017`, `2021`) book idle cash stays below `20%` for `2–4` straight months.

---

## TEST B — Calendar Funding Simulation (LIQUIDCASE + Arbitrage Fund, No Order Delay)

FIFO lots, exact exit load (`0.25%` `<15d` base / `<30d` stress), Indian tax (`31.2%` LIQUIDCASE; `20.8%` `<1y` / `13.0%` `>=1y` ARB; full liquidation at end), `rb - 4` session funding check (`1.2×` tranche need).  
**Pre-registered PASS bar:** `shortfall_days == 0` (base) AND `<= 2/yr` (stress), AND net after-tax gain `>= ₹3,000/yr` on ₹15L in stress.

### `BRK_LIVE2_3T30` (3-Offset Mean, ₹15L Book)

| Target `F` | Base AT Yield | Base Gain (₹/yr) | Base ShortD (max ph) | Stress AT Yield | **Stress Gain (₹/yr)** | Stress ShortD/yr | Stress EL (₹/yr) | Redm/yr | **Gate** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `ALL_LIQ (0%)` | `4.01%` | `₹0` | `0 (0)` | `4.01%` | `₹0` | `0.00` | `₹0` | `0.0` | BASE |
| `p5 (17.8%)` | `4.52%` | `+₹3,240` | `3.3 (5)` | `4.37%` | **`+₹2,334`** | `0.22` | `₹0` | `4.2` | **FAIL** |
| `p10 (21.6%)` | `4.57%` | `+₹3,589` | `3.7 (5)` | `4.41%` | **`+₹2,585`** | `0.34` | `₹0` | `7.1` | **FAIL** |
| `F = 20%` | `4.55%` | `+₹3,466` | `3.3 (5)` | `4.40%` | **`+₹2,521`** | `0.29` | `₹0` | `5.8` | **FAIL** |
| `F = 30%` | `4.64%` | `+₹4,033` | `5.3 (7)` | `4.46%` | **`+₹2,896`** | `0.52` | `₹12` | `12.7` | **FAIL** |

### `BRK_OB1_3T30` (3-Offset Mean, ₹15L Book)

| Target `F` | Base AT Yield | Base Gain (₹/yr) | Base ShortD (max ph) | Stress AT Yield | **Stress Gain (₹/yr)** | Stress ShortD/yr | Stress EL (₹/yr) | Redm/yr | **Gate** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `ALL_LIQ (0%)` | `4.01%` | `₹0` | `0 (0)` | `4.01%` | `₹0` | `0.00` | `₹0` | `0.0` | BASE |
| `p5 (19.5%)` | `4.52%` | `+₹3,597` | `1.0 (1)` | `4.37%` | **`+₹2,532`** | `0.09` | `₹2` | `4.6` | **FAIL** |
| `p10 (23.5%)` | `4.58%` | `+₹3,992` | `1.3 (2)` | `4.40%` | **`+₹2,726`** | `0.20` | `₹7` | `7.4` | **FAIL** |
| `F = 20%` | `4.53%` | `+₹3,671` | `1.0 (1)` | `4.38%` | **`+₹2,578`** | `0.09` | `₹2` | `5.0` | **FAIL** |
| `F = 30%` | `4.63%` | `+₹4,404` | `3.7 (6)` | `4.42%` | **`+₹2,919`** | `0.40` | `₹21` | `11.2` | **FAIL** |

**Verdict (Test B) — `FAIL` on EVERY `F`:** Two independent reasons kill it:
1. **Math ceiling:** Under stress (`ARB 6.0%`), the maximum possible tax-rate edge (`13%` vs `31.2%`) is `1.09%/yr` only on the ARB slice (`20–30%` of ₹15L = `₹3.0L–₹4.5L`). After realistic STCG (`20.8%`) on redemptions, stress gain tops out at **`₹2,334–₹2,919/yr`** (below the ₹3,000/yr bar) for `4–13` manual redemptions/year.
2. **Shortfall risk:** Multi-tranche overlapping carry-window buys occasionally breach `1.2×` single-tranche `need` in low-idle bull markets (`1–7` shortfall days in base, violating `0` shortfall days).

---

## TEST C — Delayed A5 Buys (Engine Runs on Breakout, Sells Stay `D+1`)

**Pre-registered PASS bar:** `dCAGR >= -0.15 pp`, `dDD <= +0.50 pp`, `dIS_Cal >= -0.05`, `dOOS_Cal >= -0.05`.

### `BRK_LIVE2_3T30` (Live Config — 3-Offset Mean)

| Variant | 12+ CAGR / DD(W) / Cal | IS CAGR / DD / Cal | OOS CAGR / DD / Cal | 24–26 CAGR / DD | `dCAGR` | `dDD` | `dIS_Cal` | `dOOS_Cal` | **Gate** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `C0` (D+1 live) | `19.53 / 12.89 (13.0) / 1.52` | `15.75 / 12.89 / 1.22` | `22.96 / 11.86 / 1.95` | `8.52 / 11.86` | `0.00` | `0.00` | `0.000` | `0.000` | BASE |
| `C2a` (D+2, D HIGH) | `18.82 / 11.99 (12.7) / 1.57` | `15.35 / 11.99 / 1.28` | `21.95 / 11.09 / 1.99` | `8.00 / 11.09` | **`-0.71`** | `-0.91` | `+0.062` | `+0.046` | **FAIL** |
| `C2b` (D+2, D+1 HIGH) | `19.17 / 12.31 (12.7) / 1.56` | `15.70 / 12.31 / 1.28` | `22.30 / 10.96 / 2.06` | `8.04 / 10.96` | **`-0.36`** | `-0.58` | `+0.055` | `+0.109` | **FAIL** |
| `C3a` (D+3, D HIGH) | `17.95 / 11.62 (12.5) / 1.55` | `14.96 / 11.62 / 1.30` | `20.62 / 10.19 / 2.03` | `8.11 / 10.19` | **`-1.58`** | `-1.27` | `+0.075` | `+0.086` | **FAIL** |
| `C3b` (D+3, D+2 HIGH) | `18.80 / 12.68 (13.5) / 1.49` | `15.53 / 12.68 / 1.23` | `21.75 / 11.18 / 1.95` | `7.03 / 11.18` | **`-0.73`** | `-0.21` | `+0.006` | `+0.001` | **FAIL** |

### `BRK_OB1_3T30` (Secondary — 3-Offset Mean)

| Variant | 12+ CAGR / DD(W) / Cal | IS CAGR / DD / Cal | OOS CAGR / DD / Cal | 24–26 CAGR / DD | `dCAGR` | `dDD` | `dIS_Cal` | `dOOS_Cal` | **Gate** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `C0` (D+1 live) | `18.98 / 12.66 (13.0) / 1.50` | `15.77 / 11.77 / 1.34` | `21.89 / 9.22 / 2.38` | `8.86 / 8.90` | `0.00` | `0.00` | `0.000` | `0.000` | BASE |
| `C2a` (D+2, D HIGH) | `18.20 / 11.94 (12.8) / 1.53` | `15.16 / 11.31 / 1.35` | `20.93 / 8.99 / 2.33` | `8.05 / 8.86` | **`-0.78`** | `-0.72` | `+0.012` | `-0.051` | **FAIL** |
| **`C2b` (D+2, D+1 HIGH)** | **`18.90 / 11.72 (11.9) / 1.61`** | **`15.77 / 11.47 / 1.38`** | **`21.72 / 9.03 / 2.41`** | `8.10 / 8.75` | **`-0.08`** | **`-0.93`** | **`+0.035`** | **`+0.027`** | **PASS** |
| `C3a` (D+3, D HIGH) | `17.25 / 11.97 (12.6) / 1.45` | `14.66 / 11.02 / 1.34` | `19.56 / 9.08 / 2.20` | `8.02 / 9.06` | **`-1.73`** | `-0.69` | `-0.001` | `-0.184` | **FAIL** |
| `C3b` (D+3, D+2 HIGH) | `18.49 / 12.14 (13.1) / 1.53` | `15.50 / 11.94 / 1.30` | `21.19 / 9.49 / 2.25` | `7.57 / 9.30` | **`-0.49`** | `-0.52` | `-0.042` | `-0.129` | **FAIL** |

**Verdict (Test C):**
- **On `LIVE2 3T/30`: `FAIL` across all 4 variants.** Delaying buys costs `-0.36` to `-1.58 pp/yr` (`-₹5.4k` to `-₹23.7k/yr` on ₹15L), wiping out all arbitrage-fund tax savings.
- **On `OB1 3T/30`: only `C2b` (`D+2`) passed the equity gate (`-0.08 pp` CAGR, `-0.93 pp` DD),** while `D+3` (`C3a`/`C3b`) failed (`-1.73`/`-0.49 pp`). However, simulating `C2b` with **ALL-ARB** (redeeming at `D` close, holding cash free through the 5-day carry window `D+2..D+6`) yields only `+₹2,935/yr` (base) / `+₹547/yr` (stress) of cash gain before equity drag (`-₹1,200/yr`), producing **`+₹1,735/yr` net in base and `-₹653/yr` NET LOSS in stress**, with **`12–13` shortfall days/yr** (especially under `R+3` stress) and **`35.3` manual MF redemptions/yr**.

---

## TEST D — Frozen Option B Put Diagonal Re-Check on Breakout Curves (2020–2026)

100% real NSE F&O Bhavcopy (`1,696/1,697` days, zero BS, strict monthly OI + 100-pt + `vol>=100` + `OI>=10k`, `≤25%` idle lock, `6.0%` cash debit drag).  
**Pre-registered PASS bar:** `DD cut >= 1.00 pt`, `CAGR cost <= 0.30 pt`, `2023–26` not worse.

| System / Scenario (`2020–26` @ ₹15L) | 20–26 CAGR / DD(W) / Cal | 23–26 CAGR / DD / Cal | 24–26 CAGR / DD | `dDD` | `dCAGR` | PkIdle% | **Gate** |
|---|---:|---:|---:|---:|---:|---:|---|
| **`BRK_LIVE2_3T30` Base** | `24.44 / 11.86 (12.7) / 2.07` | `16.91 / 11.86 / 1.43` | `8.52 / 11.86` | `—` | `—` | `0%` | BASE |
| `BRK_LIVE2_3T30` + PD (`1.5%` slip) | **`24.62 / 10.69 (12.0) / 2.32`** | `16.93 / 10.69 / 1.59` | `9.70 / 10.69` | **`-1.18`** | **`+0.18`** | `23.8%` | **PASS** |
| `BRK_LIVE2_3T30` + PD (`3.0%` stress) | **`24.25 / 10.83 (12.1) / 2.25`** | `16.46 / 10.83 / 1.52` | `9.25 / 10.83` | **`-1.03`** | **`-0.19`** | `23.8%` | **PASS** |
| **`BRK_OB1_3T30` Base** | **`23.70 / 9.22 (9.8) / 2.58`** | `15.89 / 8.90 / 1.79` | `8.86 / 8.90` | `—` | `—` | `0%` | BASE |
| `BRK_OB1_3T30` + PD (`1.5%` slip) | `23.91 / 8.58 (9.0) / 2.80` | `15.84 / 8.32 / 1.91` | `9.84 / 8.32` | **`-0.64`** | `+0.21` | `23.6%` | **FAIL** |
| `BRK_OB1_3T30` + PD (`3.0%` stress) | `23.55 / 8.62 (9.1) / 2.74` | `15.41 / 8.37 / 1.85` | `9.42 / 8.37` | **`-0.60`** | `-0.15` | `23.6%` | **FAIL** |

**Verdict (Test D):**
- **On breakout `LIVE2 3T/30`: `PASS`** (even at 3.0% stress: cuts DD by `1.03–1.18 pts` down to `10.7%–10.8%` at near-zero CAGR cost).
- **On breakout `OB1 3T/30`: `FAIL`** on the `≥1.0 pt` DD bar (`0.60–0.64 pt` cut only) **because breakout `OB1` ALREADY sits at `9.22%` MaxDD natively** — you don't need options insurance if you move to OB1.

---

## FINAL COMPARISON TABLE — Cash Parking on ₹15L Book (After-Tax)

*Note: Neither Test B nor Test C passed on live `LIVE2 3T/30`. Closest rows are shown transparently alongside `OB1 C2b`.*

| Cash-Parking Plan (₹15L Book) | After-Tax Cash Yield (Base / Stress) | Net Gain vs All-LIQ (Base / Stress, ₹/yr) | Shortfall Risk (Base / Stress) | Manual Steps / yr | Pass Pre-Reg? |
|---|---|---:|---|---:|---|
| **(1) All-`LIQUIDCASE` (Today's Plan)** | `4.01% / 4.01%` (~₹25.9k/yr on 43% idle) | `₹0 / ₹0` *(baseline)* | **`0 d / 0 d`** | **`0`** *(auto sweep)* | **WINNER** |
| **(2) Test B Best (`LIVE2` `F=20%` ARB, no delay)** | `4.55% / 4.40%` | `+₹3,466 / +₹2,521` | `3.3 d (max 5) / 0.29 d/yr` | `5.8` redemptions | **FAIL** |
| *(Test B Best `OB1` `F=20%` ARB, no delay)* | *`4.53% / 4.38%`* | *`+₹3,671 / +₹2,578`* | *`1.0 d (max 1) / 0.09 d/yr`* | *`5.0` redemptions* | **FAIL** |
| **(3) Test C `LIVE2` (`C2b` D+2 + All-ARB)** | `4.49% / 4.16%` *(minus `-₹5,400` eq drag)* | **`-₹2,245 / -₹4,451`** | `13.5 d/yr / 13.9 d/yr` | `35.3` redemptions | **FAIL** |
| *(Test C only pass: `OB1 C2b` D+2 + All-ARB)* | *`4.42% / 4.09%` (minus `-₹1,200` eq drag)* | **`+₹1,735 / -₹653`** | *`12.2 d/yr / 13.2 d/yr`* | *`35.3` redemptions* | **PASS (eq) / FAIL (net)** |

---

## FINAL PLAIN-LANGUAGE VERDICT

**Winner: Option (1) — `All-LIQUIDCASE` (fix and turn on the automated `LIQUIDCASE` sweep; skip Arbitrage Funds and skip delayed buys).**

**Why, in plain English:**
1. **Arbitrage fund tax savings on ₹15L are too small to bother:** On a ₹15L book, the structural idle floor is only `~18%–22%` (`~₹2.7L–₹3.3L`). Even in the optimistic base case, splitting that slice into an Arbitrage Fund adds only `~₹3.5k/yr` (`₹290/month`), drops to `~₹2.5k/yr` under stress (failing the `₹3k/yr` bar), introduces `1–7` real funding shortfall days, and adds `5–13` manual MF redemptions/year.
2. **Delaying A5 buys to unlock 100% Arbitrage Fund destroys value:** On live `LIVE2 3T/30`, delaying buys by even 1 session (`C2b`) loses `-0.36 pp` (`-₹5,400/yr`), turning the net result **negative** (`-₹2,245/yr` base, `-₹4,451/yr` stress) with `35` manual redemptions/year and heavy carry-window funding friction. Even on `OB1 C2b` (`-0.08 pp`), holding cash through the 5-day carry window kills the ARB yield advantage (`-₹653/yr` net in stress).
3. **Bigger levers that actually move the needle (from Tests E & D):**
   - **Immediate #1:** Apply the `LIQUIDCASE` sweep patch on live `LIVE2` — zero risk, `0` manual steps, recovers ~`₹23k–₹26k/yr` pre-tax (`~₹16k–₹18k/yr` after-tax) vs leaving 26% cash idle at 0%.
   - **Next structural upgrade (Test E):** Moving from `LIVE2 3T/30` to **`OB1 6T/20`** still holds strongly under real live breakout fill (`+2.06 pp` CAGR `19.53% -> 21.59%`, MaxDD `12.89% -> 12.04%`, OOS DD `11.86% -> 9.49%`), AND eliminates any need for the Put Diagonal hedge (Test D showed `OB1` natively hits `9.22%` OOS DD so Put Diagonal only trims `0.64 pts` and fails its gate).
   - **If staying on `LIVE2 3T/30`:** The standalone Low-VIX Put Diagonal (`~8–9` manual trades/yr, `≤24%` idle lock) **passed** Test D even on breakout curves + 3.0% stress (`DD 11.86% -> 10.69–10.83%`, CAGR `+0.18` to `-0.19`), though upgrading to `OB1` gets you even lower DD (`9.22%`) with zero F&O / ITR-3 overhead.
