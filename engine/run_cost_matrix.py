#!/usr/bin/env python3
"""Step 3: Run 4 configs x 4 capitals x 4 cost cases (OFF, DP0, NORM, STRS) x 3 offsets (ph0/1/2)."""
import asyncio, asyncpg, json, os, subprocess, sys, time

CONFIGS = [
    ('L2_3T30',  '/root/a5lab/tests/VAL2_LIVE2_FL.json',   3),
    ('OB1_3T30', '/root/a5lab/tests/VAL2_OB1_3T30.json',   3),
    ('L2_6T20',  '/root/a5lab/tests/VAL2_LIVE2_6T20.json', 6),
    ('OB1_6T20', '/root/a5lab/tests/VAL2_OB1_FL.json',     6),
]

CAPITALS = [
    ('10L',   1000000),
    ('12p5L', 1250000),
    ('15L',   1500000),
    ('20L',   2000000),
]

CASES = [
    ('OFF',  {'pos_trigger_mode': 'breakout', 'pos_buy_delay_days': 0}),
    ('DP0',  {'pos_trigger_mode': 'breakout', 'pos_buy_delay_days': 0, 'pos_dp_charge_override': 0.0,  'pos_qty0_backfill': False}),
    ('NORM', {'pos_trigger_mode': 'breakout', 'pos_buy_delay_days': 0, 'pos_dp_charge_override': 20.0, 'pos_qty0_backfill': True}),
    ('STRS', {'pos_trigger_mode': 'breakout', 'pos_buy_delay_days': 0, 'pos_dp_charge_override': 30.0, 'pos_qty0_backfill': True, 'slippage_pct': 0.40}),
]

async def log_db_counts(label):
    conn = await asyncpg.connect(database='a5lab', host='/var/run/postgresql')
    r1 = await conn.fetchval('SELECT count(*) FROM backtest_runs')
    r2 = await conn.fetchval('SELECT count(*) FROM backtest_trades')
    await conn.close()
    print(f'DB_COUNTS {label}: backtest_runs={r1} backtest_trades={r2}', flush=True)
    return {'backtest_runs': int(r1), 'backtest_trades': int(r2)}

before = asyncio.run(log_db_counts('BEFORE'))
json.dump({'before': before}, open('/root/a5lab/cash_lab/db_counts_cost.json', 'w'), indent=2)

# Order by (config, capital, case) so query_memo warms once per config!
for ph in (0, 1, 2):
    jobs = []
    for cname, sp, tr_n in CONFIGS:
        for cap_lbl, cap_val in CAPITALS:
            for case_lbl, case_ov in CASES:
                tag = f'C6_{cname}_{cap_lbl}_{case_lbl}'
                sfile = f'/root/a5lab/cash_lab/summaries/{tag}_ph{ph}.json'
                if os.path.exists(sfile):
                    continue
                ov = dict(case_ov)
                ov['capital'] = cap_val
                ov['compounding_min_capital'] = cap_val
                jobs.append([tag, sp, ph, tr_n, ov])
    json.dump(jobs, open(f'/root/a5lab/cash_lab/jobs_c6_ph{ph}.json', 'w'))
    print(f'Queued {len(jobs)} jobs for ph{ph}', flush=True)

t0 = time.time()
procs = [subprocess.Popen(['/root/venv/bin/python', '/root/a5lab/cash_lab/ro_runner.py', 'batch', f'/root/a5lab/cash_lab/jobs_c6_ph{ph}.json'])
         for ph in (0, 1, 2)]
for p in procs:
    rc = p.wait()
    if rc != 0:
        sys.exit(f'Worker failed rc={rc}')

after = asyncio.run(log_db_counts('AFTER'))
assert before == after, f'DB WRITE DETECTED! {before} != {after}'
json.dump({'before': before, 'after': after, 'zero_writes_verified': True},
          open('/root/a5lab/cash_lab/db_counts_cost.json', 'w'), indent=2)
print(f'ALL 64 x 3 RUNS COMPLETED IN {time.time()-t0:.1f}s | ZERO DB WRITES VERIFIED!', flush=True)
