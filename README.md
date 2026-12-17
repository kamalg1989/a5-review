# a5-review — NSE momentum strategy "A5", shared for independent review

This repo contains the complete A5 strategy: live trading code, the backtest engine,
exact run configs, and the research results behind every decision.
It was assembled for an outside reviewer (human or AI) to validate the work and
look for improvements. It contains **no credentials, no account data and no market data**.

Start here:
1. `SYSTEM.md` — what A5 is, how it runs live, headline results, known issues
2. `RESEARCH_LOG.md` — every test and its verdict
3. `research/cash_lab/RESULTS.md`, `RESULTS_6T20_COST.md`, `OB1_6T20_SPEC.md` — the latest validation (Dec 2026)

## Layout
```
SYSTEM.md, RESEARCH_LOG.md
live/                     live trading code (planner, executor, automation, sweep, corp actions)
  live_trading/           a5_live.py, a5_exec.py, a5_auto.py, a5_sweep.py, a5_corp_actions.py
  paper_trading/          paper_books.py  (strategy of record: ranking, breadth, ATR guard)
  web_api/                dhan_client.py  (broker client, env credentials)
  systemd/                timers and services
  market_data_setup/      daily data scripts
data_pipeline/compute/    indicator computation
engine/                   backtest engine used for Dec-2026 validation + runner + configs + jobs
engine_production/        engine as deployed on the live server
research/
  backtest_runs/          all ~3,200 stored backtest runs (params + metrics), parquet and csv.gz
  cash_lab/               Dec-2026 tests A–E, cost matrix, OB1 spec, summaries
  options_lab/            options overlay research (results + scripts)
  a5lab_results/          agent-lab result folders
  test_specs/             run specs used by the research lab
  agent_lab/              agent-lab notes
```

## Data
The engine reads a PostgreSQL DB (`a5lab`). Tables used: `ohlcv_data`, `stock_indicators`,
`stock_information_discreteness`, `symbols_meta`, `index_membership`, `index_proxy_daily`.
Market data is not redistributed here.

## Important
- Credentials in code are read from environment variables. Local DB DSNs use the placeholder `CHANGE_ME`.
- Nothing here is investment advice.
