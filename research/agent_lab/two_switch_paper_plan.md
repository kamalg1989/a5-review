# Two-Switch Paper-Book Blueprint (plan / spec only — /root/ohm-a5 NOT edited)

Date: 2026-12-16. Author: Claude (a5lab). Status: **DRAFT for Kamal / Antigravity review.**
Evidence: `claude_next_verdict.md` (same folder).

The goal is to judge **equity alpha** and **gold allocation** separately, as two independent
switches, each with its own forward paper record. They never share a P&L line, so
neither can hide the other.

```
                  +----------------------------+
 Rs X paper  ---> | SWITCH 1: equity engine    | --> idle cash --> LIQUIDCASE (baseline)
                  | (clean DF11, 6 tranches)   |                    |
                  +----------------------------+                    v
                                                  SWITCH 2 (overlay ledger only):
                                                  "what if idle cash had followed the
                                                   Friday GOLDBEES rule instead"
```

---

## SWITCH 1 — Clean equity engine (LIQUIDCASE cash only)

### Config to paper-trade (winner of Task B: `AGY_EQ_CLEAN_DF11`)

Backtest of record: template 32415 + overrides in `/root/a5lab/tests/AGY_EQ_CLEAN_DF11.json`.
3-offset mean, 2012-26: **22.2% CAGR / 13.2% MaxDD / Calmar 1.69** vs LIVE2 21.1 / 14.3 / 1.48.
Average invested is about 55% of equity (LIVE2: about 61%).

| knob | LIVE2 (`a5_live.py` today) | Switch-1 book |
|---|---|---|
| tranches / stagger | 3 / sessions 0,7,14 | **6 / sessions 0,4,7,10,14,18** (each 1/6 of capital) |
| rebalance cadence | 21 sessions | 21 sessions (unchanged) |
| TOP_N / BUFFER_N | 30 / 60 | **20 / 60** |
| vol estimator | stdev of the last 21 equal-weight book returns | **downside_fast**: `sd = max(dsemi(last10), dsemi(last21))`, where `dsemi(x)=sqrt(mean(min(r,0)^2))` (no de-meaning) |
| vol target / max lev / min obs | 15% / 1.0 / 60 | **11%** / 1.0 / 60 |
| exposure multiplier | `min(1, 15/sigma)` × breadth-smile 0.40 | `min(1, 11/sigma)` × breadth-smile 0.40 (smile unchanged) |
| new-buy gates | earnings 0, extension 2.5x SMA200 | same **+ Stage-2: close > SMA50 AND close > EMA21** on the signal day (new buys only; held names untouched) |
| early exit | none | **EARLY_EXIT**: on the close of the 5th session after the entry fill, if close <= fill_px × 0.92, sell at the next open |
| daily ATR guard / exit lock | as today | as today (defer) |
| idle cash | LIQUIDCASE sweep | LIQUIDCASE sweep (unchanged) |

**Not in this book:** probe_frac, pyramids, CorrBrake, HoldBreadth, max_bar_range, the 52wh/ID
weight tweaks, any ETF sleeve, and leverage.

### Minimal diff (to apply later in a NEW file; LIVE2 code stays byte-identical)

Do not modify `a5_live.py`. Copy it to `live_trading/a5_paper_eq.py`, point it at its own
tables (`a5p_*` instead of `a5l_*`), and remove its order-execution entry points. Paper fills
come at the next open via the existing `pb.fill_open` path. Changes relative to `a5_live.py`:

```diff
-TRANCHES = (1, 2, 3)
-PHASE_OFFSET = {1: 0, 2: 7, 3: 14}
-VOL_TARGET, VOL_LB, VOL_MIN_OBS, VOL_MAX_LEV = 15.0, 21, 60, 1.0
-TOP_N = pb.TOP_N
+TRANCHES = (1, 2, 3, 4, 5, 6)
+PHASE_OFFSET = {1: 0, 2: 4, 3: 7, 4: 10, 5: 14, 6: 18}
+VOL_TARGET, VOL_LB, VOL_MIN_OBS, VOL_MAX_LEV = 11.0, 21, 60, 1.0
+VOL_FAST_LB = 10
+TOP_N = 20                      # BUFFER_N stays pb.BUFFER_N (60)
+EARLY_DAYS, EARLY_RET = 5, -8.0
+TABLE_PREFIX = "a5p_"           # paper tables; never a5l_*
@@ async def _vol_mult(...)
-    w = rets[-VOL_LB:]
-    sig = _st.stdev(w) * (252 ** 0.5) * 100.0 if len(w) > 1 else 0.0
+    dsemi = lambda xs: (sum(min(x, 0.0) ** 2 for x in xs) / len(xs)) ** 0.5
+    sig = max(dsemi(rets[-VOL_FAST_LB:]), dsemi(rets[-VOL_LB:])) * (252 ** 0.5) * 100.0
@@ async def cmd_plan(...)   # after the extension gate, before adds = buyable[:slots]
+    st2 = {r["symbol"]: r for r in await mk.fetch(
+        "SELECT symbol, close, sma_50, ema_21 FROM stock_indicators "
+        "WHERE indicator_date=$1 AND symbol = ANY($2)", d, [r["symbol"] for r in buyable])}
+    def _st2_ok(s):
+        r = st2.get(s)
+        if r is None or r["close"] is None: return True          # engine: missing row = pass
+        c = float(r["close"])
+        return not ((r["sma_50"] is not None and c <= float(r["sma_50"])) or
+                    (r["ema_21"] is not None and c <= float(r["ema_21"])))
+    buyable = [r for r in buyable if _st2_ok(r["symbol"])]
+    # IMPORTANT parity note: the engine picks buyable names from the TOP_N ranking
+    # only (want = ranked[:TOP_N]), not from the 60-deep buffer. Keep that:
+    buyable = [r for r in buyable if rank_of[r["symbol"]] < TOP_N]
+# NEW: cmd_early(mk, tr, as_of)  -- run daily after EOD, same rails as cmd_guard:
+#   for each OPEN position with exactly EARLY_DAYS sessions since entry_date:
+#       if close <= avg_price * (1 + EARLY_RET/100): queue SELL (reason EARLY_EXIT)
+#   fill at next open.
```

Also needed: a `--mark` equivalent that writes daily `equity, cash, invested_mv, n_open` per
tranche. This is the forward counterpart of the engine's `pos_save_diag`, and Switch 2 reads it.

**Parity issue to resolve first (it affects LIVE2 too):** the 32415 template sizes with
`pos_size_mode='inverse_vol'`, but `a5_live.py` sizes equal-weight (changed 2026-09-22). One of
the two is not the object that was validated. Before the paper book starts, rerun DF11 ph0 with
`pos_size_mode='equal'`, or confirm in the template history which one is meant.

### Forward checks (weekly, automatic)
1. **Shadow backtest parity:** each Friday, run the engine (with `pos_save_diag`) over
   [paper start, today] on the same capital. Paper equity must track it within ±1.5% cumulative
   and must hold the same symbols at least 90% of the time. A larger divergence is a bug, not luck.
2. Invested % stays in the backtest's 40–75% band. Two consecutive rebalances below 30% with
   breadth outside the chop band → investigate starvation.
3. Every coverage-guard skip is logged as an event, never silent.

---

## SWITCH 2 — Standalone Friday GOLDBEES cash sleeve (separate overlay ledger)

Script: **`/root/a5lab/agy_lab/gold_sleeve_paper.py`** (written, compiles, backtest mode run).

### Rule (identical to engine `pos_cash_sleeve="gold_df"`)
- **Signal:** close of the last session of each ISO week (normally Friday).
- **Trend filter:** GOLDBEES close > SMA50(close); otherwise the weight is 0.
- **Risk:** `dfv = max(dsemi10, dsemi21) * sqrt(252)`, floored at 0.02.
- **Weight:** `w = min(1, 0.07 / dfv)` applied to idle Switch-1 cash.
- **Cap:** GOLDBEES ≤ 50% of total book equity, and never more than idle cash.
- **Rest:** stays in LIQUIDCASE.
- **Execution:** at the next session's open. Units are then held until the next weekly signal.
- **Cost:** 7.5 bp per traded rupee. If equity buys need the cash mid-week, gold is sold first.

### Independence
- The overlay ledger only records "GOLDBEES units bought with idle cash vs leaving them in
  LIQUIDCASE". Switch 1's equity P&L never includes gold, and the gold ledger never includes equity.
- Forward mode, run once per session after EOD:
  `python gold_sleeve_paper.py forward --state agy_lab/paper/gold_sleeve.json --date YYYY-MM-DD --equity <S1 equity> --idle <S1 idle cash>`
  It appends one CSV row per day: `date, pending_w, units, gold_value, liquid_value, cum_overlay_vs_LIQUIDCASE, note`.
- Backtest mode (already run on the DF11/DF13 diag files, all 3 offsets):
  `python gold_sleeve_paper.py backtest <diag_prefix>...`

### Backtest evidence for the overlay (DF11, 3-offset means)
| | equity only | + gold sleeve |
|---|---|---|
| 2012-26 CAGR / DD / Calmar | 22.17 / 13.17 / 1.69 | 23.92 / 13.11 / 1.83 |
| IS 2011-18 CAGR / DD | 17.52 / 13.17 | 17.57 / 12.90 |
| OOS 2019-26 CAGR / DD | 24.77 / 9.89 | 29.27 / **12.78** |
| last 2y CAGR / DD | 6.90 / 7.94 | 16.16 / 11.52 |

Gold's value is **almost all post-2019, and mostly 2025** (+21.9pp that year). In-sample it adds
nothing (+0.05pp). It also raises the OOS MaxDD by about 3pp. This is a regime bet on gold, not
a structural edge, which is exactly why it gets its own switch.

---

## Promotion gates (both must hold before any live rupee moves)

Minimum forward window: **6 months and ≥ 6 rebalances per tranche** (≈ 126 sessions), on paper only.

**Switch 1 (equity) promotes to a live pilot (e.g. one tranche-equivalent, Rs 2.5L) if ALL hold:**
1. Shadow-backtest parity within ±1.5% cumulative and ≥ 90% symbol overlap (an engineering gate).
2. Paper max drawdown ≤ 1.25 × the backtest's worst rolling-6-month DD for DF11 (compute from
   the curve; about 12–13%).
3. Paper return ≥ LIVE2's return over the same window minus 3pp. It does not need to win; it
   must not be clearly worse. Report the side-by-side every week.
4. No unexplained skipped rebalances and no zero-buy rebalance with open slots, except the
   logged "all top-N already held" case.
5. Average invested % is between 40% and 75%.

**Switch 2 (gold) promotes only if:** its paper overlay is ≥ 0 after costs over the window **and**
the combined (S1+S2) drawdown ≤ S1 drawdown + 2pp. Otherwise idle cash stays in LIQUIDCASE.
Because the in-sample overlay was ~0, a flat forward result is grounds to *not* promote.

## Stop criteria (halt the paper book, write a post-mortem, do not promote)
- Switch 1 paper DD > 16% (worse than every one of the 3 backtest offsets: 12.2 / 13.8 / 13.5),
  or underperforming LIVE2 by > 6pp over any rolling 3 months.
- Parity break > 3% vs the shadow backtest that cannot be explained within 1 week.
- Two coverage-guard skips on scheduled rebalances in a quarter: fix the data pipeline first.
  Note the 2025-07-16 hole (205 rows vs 2396), which is not a year-end artefact.
- Switch 2: overlay < −3% of book equity cumulative, or GOLDBEES data stale for more than 2 sessions.

## Rollout order
1. Resolve the inverse_vol vs equal-weight parity question (above).
2. Build `a5_paper_eq.py` on `a5p_*` tables; dry-run it 2 weeks against the shadow backtest.
3. Start the Switch-1 paper book. Start the Switch-2 forward ledger on the same day, fed from S1's daily mark.
4. Review weekly; decide on promotion at the 6-month gate. Only then touch `a5_live.py`, as a separate reviewed change.
