#!/usr/bin/env python3
"""Step 2 Canary: verify post-patch engine with new flags OFF matches BRK_LIVE2_3T30 and BRK_OB1_6T20 to the paisa."""
import glob, json, subprocess, sys, time

BRK = {'pos_trigger_mode': 'breakout', 'pos_buy_delay_days': 0}
SPECS = [
    ('CAN_COST_L2_3T30', 'BRK_LIVE2_3T30', '/root/a5lab/tests/VAL2_LIVE2_FL.json', 3),
    ('CAN_COST_OB1_6T20', 'BRK_OB1_6T20', '/root/a5lab/tests/VAL2_OB1_FL.json', 6),
]

for ph in (0, 1, 2):
    jobs = [[tag, sp, ph, tr_n, BRK] for tag, _, sp, tr_n in SPECS]
    json.dump(jobs, open(f'/root/a5lab/cash_lab/jobs_cancost_ph{ph}.json', 'w'))

t0 = time.time()
procs = [subprocess.Popen(['/root/venv/bin/python', '/root/a5lab/cash_lab/ro_runner.py', 'batch', f'/root/a5lab/cash_lab/jobs_cancost_ph{ph}.json'])
         for ph in (0, 1, 2)]
for p in procs:
    if p.wait() != 0:
        sys.exit('Worker failed!')

print(f'Canary finished in {time.time()-t0:.1f}s')
ok = True
for tag, ref_tag, _, tr_n in SPECS:
    for ph in (0, 1, 2):
        s_new = json.load(open(f'/root/a5lab/cash_lab/summaries/{tag}_ph{ph}.json'))
        s_ref = json.load(open(f'/root/a5lab/cash_lab/summaries/{ref_tag}_ph{ph}.json'))
        diff_eq = abs(s_new['end_eq'] - s_ref['end_eq'])
        diff_tr = abs(s_new['n_trades'] - s_ref['n_trades'])
        # Check every daily curve point across all tranches!
        max_day_diff = 0.0
        for cf_new in sorted(glob.glob(f'/root/a5lab/cash_lab/curves/{tag}_ph{ph}_p*.json')):
            suf = cf_new.split(f'{tag}_ph{ph}')[1]
            cf_ref = f'/root/a5lab/cash_lab/curves/{ref_tag}_ph{ph}{suf}'
            a = json.load(open(cf_new)); b = json.load(open(cf_ref))
            assert len(a) == len(b)
            for (d1, v1), (d2, v2) in zip(a, b):
                assert d1 == d2
                max_day_diff = max(max_day_diff, abs(v1 - v2))
        print(f'{tag} ph{ph}: ref={s_ref["end_eq"]:,.2f} new={s_new["end_eq"]:,.2f} diff={diff_eq:.4f} max_day_diff={max_day_diff:.4f} trades={s_ref["n_trades"]}/{s_new["n_trades"]}')
        if diff_eq > 0.0001 or max_day_diff > 0.0001 or diff_tr != 0:
            ok = False

if not ok:
    sys.exit('CANARY MISMATCH!')
print('STEP 2 CANARY 100% PASS (0.00 PAISA DIFF ACROSS EVERY DAY & OFFSET)!')
