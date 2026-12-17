# A5 research log — tests and verdicts (Aug–Dec 2026)

Numbers are CAGR / MaxDD / Calmar unless stated. "1T" = one book, "3T" = three staggered tranches.
Run ids refer to `research/backtest_runs/backtest_runs.parquet` (id column) unless marked otherwise.
Absolute numbers before 2026-11-21 use the old dip-fill model (~1–1.7 pp CAGR too high); relative verdicts stand.

## Foundations (Aug–Sep 2026)
- **Forensic validation** of run of record #31117 (A5 1T, Rs 20L): 22.37 / 16.89 / 1.325, Sharpe 1.52, PF 2.03, 2,002 closed trades, top-3 years = 58.8% of P&L. Costs ~11% of gross; after 20% STCG ~20% CAGR. Block-bootstrap MaxDD p50 22%, P(>30%) 9.9%. Cost break-even (Calmar 0.5) at 6–8x realistic costs. Verdict YELLOW: capacity not clean below Rs 15L; tail risk above realised.
- **Complexity test:** A5 vs plain 12-1 momentum top-30: Calmar 0.961 vs 0.527 (2011–18), 1.473 vs 0.983 (2019–26). A 200-DMA market filter on the plain version made it worse.
- **Factor redundancy:** 7 factors ≈ 4 independent signals (mom6 vs 6M/ATR ρ 0.96). Weight sweeps 0→2 found no change positive in all windows.
- **Breadth band** 45–70 / 0.40: permutation p = 0.027, survives random-stock and matched-cash controls; mechanism unexplained.
- **Rebalance frequency:** 5/10/21/42/63 sessions → peak at 21 (Calmar 1.219). Rank IC rises with horizon; 21 is the exit clock (whipsaw vs latency). Hysteresis rejected.
- **Tranching:** reduces phase-luck spread (Calmar spread 0.514 → 0.266); mean Calmar gain not significant (Holm p 0.57).
- **Extension gate** (no buy at close/SMA200 >= 2.5): 43/44 paired wins across windows and book structures; return gain, drawdown-neutral. Adopted 2026-09-11.
- **ATR guard** absence priced: −0.42 pp CAGR, 3/3 phases worse. Wired live 2026-09-14.
- **Survivorship:** 244/395 delisted recovered; direct effect on A5 trades ~0; headline drag 0 to −1.7 pp.
- **Idle cash:** 6% on idle cash is a large line item; LIQUIDCASE sweep justified (quote forward at ~4% after tax).

## Risk dials (Sep–Nov 2026)
- **VLB21** (vol target 15%, 21-day): 3T 23.51/20.38/1.154 → 20.28/13.64/1.487, 3/3 phases and both halves. 1T: 1.114 → 1.304, 7/7. Live 2026-11-11.
- **DD12 campaign** (target MaxDD <= 12%): live 18.80/12.78/1.478 misses; B20 (trigger at 20-day high) 16.63/11.43/1.457 qualifies; not adopted.
- **V20, cash buffer 7.7%**: weaker exchange rates than VLB21.
- **Leverage via vol target x1.25–1.5** (#31664): more CAGR, more DD, Calmar down. Parked.

## Rejected (pre-registered, failed)
| Test | Result |
|---|---|
| Fixed stops 5/8/10/15/20%, trailing 15/20/25% | all worse; SL10 19.5 vs 21.8 CAGR, Calmar 1.29 vs 1.41 |
| Stop + re-buy (4 triggers) | best 1.35 vs 1.41 |
| Recover top-up / daily resize | fails 2011–18 / 0.732 Calmar |
| Run-up cap (>60% 1M) | 1.105 vs 1.114; blocked names kept running |
| NODUP across tranches | 15y Calmar 1.36 → 1.02 |
| Win/lose exits, cooldown, rising rank, dip-buy limits | all fail |
| Sector cap/top/avoid/leader/prefer | PREFER best (1.52 vs 1.43) but worse 2011–18 |
| Breadth thrust exposure add | 0.90–1.17 vs 1.43 (C FRESH rebalance passed narrowly, not adopted) |
| Large-cap universe (top 100) | Calmar ~0.68 |
| Top-15 on live config | 1.39 vs 1.49 |
| Minervini/momentum-masters gates G1–G5, D1–D2 | all 7 fail; blocked names beat replacements |
| Max-hold 315 sessions | no effect |
| Watch-60 rolling breakout | 1.259 vs 1.478 |
| Brake-8 / liquidity >= Rs 20 cr | fail |
| JR50 (no buys while JUNIORBEES < SMA50) | 1.369 vs 1.478 |
| Bar-range filter, C+A >= 25% earnings gate | no effect / 1.040 vs 1.465 |
| Insider/pledge/SAST red flags (event study) | no edge |
| Gemini chart review of buys | flagged names outperformed |

## Fill model (2026-11-21)
Old trigger model filled 84% of entries below the signal-day high; live fills at/above it. New `pos_trigger_mode='breakout'` matches live. Corrected A5 1T: 21.90 / 19.08 / 1.158 (old 23.58 / 21.26 / 1.120). All later work uses breakout fill.

## Dec 2026 (this repo's `research/cash_lab`, `research/options_lab`)
- **OB1 grid** (dip fill, Rs 15L): OB1 6T/20 22.54/12.39 vs LIVE2 3T/30 20.80/14.31. Gain comes from 6T/20; OB1 sizing/entry adds ~−1.8 pp DD.
- **Breakout re-base (Test E):** OB1 6T/20 21.59/12.04/1.80 vs LIVE2 3T/30 19.53/12.89/1.52; both halves better.
- **Idle-cash floor (Test A):** idle cash p5 17.8%, p10 21.6%, median 41.8% (LIVE2).
- **Arbitrage-fund floor (Test B):** +Rs 2.3–2.9k/yr on Rs 15L under stress, some shortfall days → FAIL.
- **Delayed buys D+2/D+3 (Test C):** −0.36 to −1.58 pp CAGR on LIVE2 → FAIL.
- **Small-capital cost check:** OB1 6T/20 passes at Rs 10–20L with DP Rs 20–30 and whole shares (skips 1.3% of buys at Rs 12.5L).
- **Options overlays:** Black-Scholes call-spread gains were a pricing error (real NSE bhavcopy credit up to 50% lower) → call spreads/collars ~0 alpha. Low-VIX put diagonal on real 2020–26 prices: LIVE2 DD −1.2 pp at ~0 CAGR (pass), OB1 DD −0.6 pp (fail). Not adopted. Note: rules were shaped on the same window.
- **Live leaks (2026-12-16):** rebalance SELL triggers fill worse than the open; LIQUIDCASE sweep had stopped (fixed 2026-12-17, dry run).
