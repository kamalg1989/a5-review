#!/usr/bin/env python3
"""Step 2: Run all 4 Breakout Baselines (pos_trigger_mode='breakout', Rs 15L, ph0/1/2)
and print Test E (OB1 vs LIVE2 on breakout vs stored dip-fill side-by-side)."""
import json, subprocess, sys, time
import numpy as np

BRK = {"pos_trigger_mode": "breakout"}
CONFIGS = [
    ("BRK_LIVE2_3T30", "/root/a5lab/tests/VAL2_LIVE2_FL.json",   3, "VAL2_LIVE2_FL"),
    ("BRK_OB1_3T30",   "/root/a5lab/tests/VAL2_OB1_3T30.json",   3, "VAL2_OB1_3T30"),
    ("BRK_LIVE2_6T20", "/root/a5lab/tests/VAL2_LIVE2_6T20.json", 6, "VAL2_LIVE2_6T20"),
    ("BRK_OB1_6T20",   "/root/a5lab/tests/VAL2_OB1_FL.json",     6, "VAL2_OB1_FL"),
]

for ph in (0, 1, 2):
    jobs = [[tag, sp, ph, tr_n, BRK] for tag, sp, tr_n, _ in CONFIGS]
    json.dump(jobs, open(f"/root/a5lab/cash_lab/jobs_brk_ph{ph}.json", "w"))

t0 = time.time()
procs = [subprocess.Popen(["/root/venv/bin/python", "/root/a5lab/cash_lab/ro_runner.py", "batch", f"/root/a5lab/cash_lab/jobs_brk_ph{ph}.json"])
         for ph in (0, 1, 2)]
for p in procs:
    rc = p.wait()
    if rc != 0:
        sys.exit(f"Worker failed rc={rc}")

print(f"\n=== ALL 4 BREAKOUT BASELINES COMPLETED IN {time.time()-t0:.1f}s ===\n", flush=True)

# Print Test E comparison table (Breakout vs Stored Dip-Fill side-by-side)
def agg_summaries(paths, key_l24="l24_26"):
    rs = [json.load(open(p)) for p in paths]
    def avg(sec, k): return float(np.mean([r[sec][k] for r in rs]))
    wdd = max(r["active12"]["max_dd"] for r in rs)
    # Handle stored results where l24_26 may be computed from curves
    out = dict(
        c12=avg("active12", "cagr"), d12=avg("active12", "max_dd"), w12=wdd, cal12=avg("active12", "calmar"),
        cis=avg("IS", "cagr"), dis=avg("IS", "max_dd"), calis=avg("IS", "calmar"),
        coos=avg("OOS", "cagr"), doos=avg("OOS", "max_dd"), caloos=avg("OOS", "calmar"),
    )
    if key_l24 in rs[0] and rs[0][key_l24]:
        out["c24"] = avg(key_l24, "cagr"); out["d24"] = avg(key_l24, "max_dd")
    else:
        out["c24"] = avg("last2y", "cagr"); out["d24"] = avg("last2y", "max_dd")
    return out

hdr = f"{'Config':<22} | {'12+ CAGR/DD(W)/Cal':<22} | {'IS CAGR/DD/Cal':<18} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13}"
print("=== TEST E: BREAKOUT FILL vs STORED DIP-FILL (Rs 15L, 3-Offset Mean ph0/1/2) ===", flush=True)
print(hdr, flush=True); print("-" * len(hdr), flush=True)
for tag, _, _, stored_tid in CONFIGS:
    b = agg_summaries([f"/root/a5lab/cash_lab/summaries/{tag}_ph{ph}.json" for ph in (0, 1, 2)], "l24_26")
    print(f"{tag:<22} | {b['c12']:5.2f}/{b['d12']:5.2f}({b['w12']:4.1f})/{b['cal12']:4.2f} | {b['cis']:5.2f}/{b['dis']:5.2f}/{b['calis']:4.2f} | {b['coos']:5.2f}/{b['doos']:5.2f}/{b['caloos']:4.2f} | {b['c24']:5.2f}/{b['d24']:5.2f}", flush=True)
print("-" * len(hdr), flush=True)
# Compute exact 2024-01-01..end for stored dip-fill curves too (not just last2y!)
import datetime as dt, glob
sys.path.insert(0, "/root/a5lab/cash_lab")
import ro_runner
for _, _, _, stored_tid in CONFIGS:
    rs = []
    for ph in (0, 1, 2):
        cfiles = sorted(glob.glob(f"/root/a5lab/agy_lab/curves/{stored_tid}_ph{ph}_p*.json"))
        tr_maps = [{p[0]: float(p[1]) for p in json.load(open(cf))} for cf in cfiles]
        cd = sorted(set.intersection(*[set(m.keys()) for m in tr_maps]))
        ds = [dt.date.fromisoformat(d) for d in cd]
        eq = [sum(m[d] for m in tr_maps) for d in cd]
        rs.append(dict(
            active12=ro_runner.metrics(ds, eq, a=dt.date(2012,1,1)),
            IS=ro_runner.metrics(ds, eq, a=dt.date(2012,1,1), b=dt.date(2019,1,1)),
            OOS=ro_runner.metrics(ds, eq, a=dt.date(2019,1,1)),
            l24_26=ro_runner.metrics(ds, eq, a=dt.date(2024,1,1)),
        ))
    def avg(sec, k): return float(np.mean([r[sec][k] for r in rs]))
    wdd = max(r["active12"]["max_dd"] for r in rs)
    print(f"{'DIP_'+stored_tid.replace('VAL2_',''):<22} | {avg('active12','cagr'):5.2f}/{avg('active12','max_dd'):5.2f}({wdd:4.1f})/{avg('active12','calmar'):4.2f} | {avg('IS','cagr'):5.2f}/{avg('IS','max_dd'):5.2f}/{avg('IS','calmar'):4.2f} | {avg('OOS','cagr'):5.2f}/{avg('OOS','max_dd'):5.2f}/{avg('OOS','calmar'):4.2f} | {avg('l24_26','cagr'):5.2f}/{avg('l24_26','max_dd'):5.2f}", flush=True)
