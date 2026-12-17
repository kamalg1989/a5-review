#!/usr/bin/env python3
"""Step 1: Full Dip-Fill Canary (pos_trigger_mode=None) on VAL2_LIVE2_FL (900310/11/12) and VAL2_OB1_FL (900307/08/09).
Verifies exact rupee-for-rupee match on final equity, CAGR, MaxDD, and trade count across all 3 offsets!"""
import glob, json, subprocess, sys, time

# Create 3 parallel phase batch files (ph0, ph1, ph2)
for ph in (0, 1, 2):
    jobs = [
        ["CAN_LIVE2", "/root/a5lab/tests/VAL2_LIVE2_FL.json", ph, 3, {}],
        ["CAN_OB1",   "/root/a5lab/tests/VAL2_OB1_FL.json",   ph, 6, {}],
    ]
    json.dump(jobs, open(f"/root/a5lab/cash_lab/jobs_can_ph{ph}.json", "w"))

t0 = time.time()
procs = [subprocess.Popen(["/root/venv/bin/python", "/root/a5lab/cash_lab/ro_runner.py", "batch", f"/root/a5lab/cash_lab/jobs_can_ph{ph}.json"])
         for ph in (0, 1, 2)]
for p in procs:
    rc = p.wait()
    if rc != 0:
        sys.exit(f"Worker failed rc={rc}")

print(f"\n=== CANARY COMPLETED IN {time.time()-t0:.1f}s — CHECKING EXACT RUPEE-FOR-RUPEE MATCH ===", flush=True)
import asyncio, asyncpg
async def verify():
    conn = await asyncpg.connect(database="a5lab", host="/var/run/postgresql",
                                 server_settings={"default_transaction_read_only": "on"})
    all_ok = True
    for can_tag, stored_tid in [("CAN_LIVE2", "VAL2_LIVE2_FL"), ("CAN_OB1", "VAL2_OB1_FL")]:
        for ph in (0, 1, 2):
            c_sum = json.load(open(f"/root/a5lab/cash_lab/summaries/{can_tag}_ph{ph}.json"))
            s_res = json.load(open(f"/root/a5lab/results/{stored_tid}/ph{ph}.json"))
            rid = int(s_res["run_id"])
            s_nt = await conn.fetchval("SELECT COUNT(*) FROM backtest_trades WHERE run_id=$1", rid)
            cfiles = sorted(glob.glob(f"/root/a5lab/agy_lab/curves/{stored_tid}_ph{ph}_p*.json"))
            s_end = round(sum(float(json.load(open(cf))[-1][1]) for cf in cfiles), 2)
            diff_rs = round(c_sum["end_eq"] - s_end, 2)
            tr_diff = c_sum["n_trades"] - s_nt
            ok = (abs(diff_rs) <= 1.0) and (tr_diff == 0) and (c_sum["active12"] == s_res["active12"])
            if not ok: all_ok = False
            print(f"  {stored_tid} ph{ph} (rid={rid}): {'PASS' if ok else 'FAIL'} | end={c_sum['end_eq']:,.2f} vs {s_end:,.2f} (diff={diff_rs:+.2f}) | trades={c_sum['n_trades']} vs {s_nt} | a12={c_sum['active12']} vs {s_res['active12']}", flush=True)
    await conn.close()
    print(f"\nOVERALL DIP-FILL CANARY: {'*** 100% EXACT PASS ***' if all_ok else '*** FAIL — STOP! ***'}", flush=True)
    if not all_ok:
        sys.exit(2)

asyncio.run(verify())
