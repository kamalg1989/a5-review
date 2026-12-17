#!/usr/bin/env python3
"""
TEST C — Delayed A5 Buys (Sells stay D+1; ONLY buys move to D+2 or D+3; carry 5 sessions from placement day).
Runs:
  1) C0 post-patch canary (pos_buy_delay_days=0) on LIVE2 3T/30 & OB1 3T/30 (ph0/1/2) -> MUST match pre-patch C0 to the rupee!
  2) C2a (D+2, trigger=signal HIGH), C2b (D+2, trigger=D+1 HIGH),
     C3a (D+3, trigger=signal HIGH), C3b (D+3, trigger=D+2 HIGH) on LIVE2 3T/30 & OB1 3T/30 (ph0/1/2).
  3) Evaluates pre-registered PASS bar:
     CAGR cost <= 0.15 pp (3-offset mean), MaxDD not worse by > 0.50 pp, Calmar not worse by > 0.05 in BOTH IS and OOS.
"""
import json, subprocess, sys, time
import numpy as np

SYSTEMS = [
    ("L2", "/root/a5lab/tests/VAL2_LIVE2_FL.json", "BRK_LIVE2_3T30"),
    ("OB1", "/root/a5lab/tests/VAL2_OB1_3T30.json", "BRK_OB1_3T30"),
]

VARIANTS = [
    ("C0",  {"pos_trigger_mode": "breakout", "pos_buy_delay_days": 0, "pos_buy_delay_ref": "signal"}),
    ("C2a", {"pos_trigger_mode": "breakout", "pos_buy_delay_days": 1, "pos_buy_delay_ref": "signal"}),
    ("C2b", {"pos_trigger_mode": "breakout", "pos_buy_delay_days": 1, "pos_buy_delay_ref": "prev"}),
    ("C3a", {"pos_trigger_mode": "breakout", "pos_buy_delay_days": 2, "pos_buy_delay_ref": "signal"}),
    ("C3b", {"pos_trigger_mode": "breakout", "pos_buy_delay_days": 2, "pos_buy_delay_ref": "prev"}),
]

# Run C0 canary FIRST, verify rupee-for-rupee match before proceeding? Or run all 5 in one shared-memo batch
# and assert C0 == pre-patch C0 to the exact rupee! (Same shared worker keeps query_memo 100% hot across all 5!)
# Let's check C0 FIRST in a quick dedicated 3-worker pass so if anything were off we STOP immediately!
t0 = time.time()
print("=== TEST C PHASE 1: C0 POST-PATCH CANARY (MUST MATCH PRE-PATCH BREAKOUT C0 TO THE RUPEE!) ===", flush=True)
for ph in (0, 1, 2):
    jobs = [[f"TC_{sname}_C0", sp, ph, 3, VARIANTS[0][1]] for sname, sp, _ in SYSTEMS]
    json.dump(jobs, open(f"/root/a5lab/cash_lab/jobs_tc_c0_ph{ph}.json", "w"))

procs = [subprocess.Popen(["/root/venv/bin/python", "/root/a5lab/cash_lab/ro_runner.py", "batch", f"/root/a5lab/cash_lab/jobs_tc_c0_ph{ph}.json"])
         for ph in (0, 1, 2)]
for p in procs:
    assert p.wait() == 0

all_ok = True
for sname, _, pre_tag in SYSTEMS:
    for ph in (0, 1, 2):
        pre = json.load(open(f"/root/a5lab/cash_lab/summaries/{pre_tag}_ph{ph}.json"))
        post = json.load(open(f"/root/a5lab/cash_lab/summaries/TC_{sname}_C0_ph{ph}.json"))
        diff_rs = round(post["end_eq"] - pre["end_eq"], 2)
        tr_diff = post["n_trades"] - pre["n_trades"]
        ok = (abs(diff_rs) <= 0.01) and (tr_diff == 0) and (post["active12"] == pre["active12"])
        if not ok: all_ok = False
        print(f"  C0 CANARY {pre_tag} ph{ph}: {'PASS' if ok else 'FAIL'} | end={post['end_eq']:,.2f} vs {pre['end_eq']:,.2f} (diff={diff_rs:+.2f}) | trades={post['n_trades']} vs {pre['n_trades']}", flush=True)

if not all_ok:
    sys.exit("STOP: C0 post-patch canary FAILED!")
print(f"C0 POST-PATCH CANARY PASSED 100% (0.00 paise diff) in {time.time()-t0:.1f}s!\n", flush=True)

print("=== TEST C PHASE 2: RUNNING C2a, C2b, C3a, C3b (3-OFFSETS x 2 SYSTEMS = 72 TRANCHES, SHARED MEMO) ===", flush=True)
t1 = time.time()
for ph in (0, 1, 2):
    jobs = []
    for sname, sp, _ in SYSTEMS:
        for vname, ov in VARIANTS[1:]:
            jobs.append([f"TC_{sname}_{vname}", sp, ph, 3, ov])
    json.dump(jobs, open(f"/root/a5lab/cash_lab/jobs_tc_run_ph{ph}.json", "w"))

procs = [subprocess.Popen(["/root/venv/bin/python", "/root/a5lab/cash_lab/ro_runner.py", "batch", f"/root/a5lab/cash_lab/jobs_tc_run_ph{ph}.json"])
         for ph in (0, 1, 2)]
for p in procs:
    assert p.wait() == 0

print(f"\n=== TEST C COMPLETED IN {time.time()-t1:.1f}s ===", flush=True)

results = {}
for sname, _, pre_tag in SYSTEMS:
    print(f"\n==================== TEST C RESULTS: {pre_tag} (3-Offset Mean, 2012-2026) ====================", flush=True)
    hdr = f"{'Var':<6} | {'12+ CAGR/DD(W)/Cal':<22} | {'IS CAGR/DD/Cal':<18} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'dCAGR':>6} | {'dDD':>5} | {'dISc':>6} | {'dOOSc':>6} | {'Gate':>4}"
    print(hdr, flush=True); print("-" * len(hdr), flush=True)
    sys_res = {}
    base_m = None
    for vname, _ in VARIANTS:
        rs = [json.load(open(f"/root/a5lab/cash_lab/summaries/TC_{sname}_{vname}_ph{ph}.json")) for ph in (0, 1, 2)]
        avg = lambda sec, k: float(np.mean([r[sec][k] for r in rs]))
        m = dict(
            c12=avg("active12","cagr"), d12=avg("active12","max_dd"), w12=max(r["active12"]["max_dd"] for r in rs), cal12=avg("active12","calmar"),
            cis=avg("IS","cagr"), dis=avg("IS","max_dd"), calis=avg("IS","calmar"),
            coos=avg("OOS","cagr"), doos=avg("OOS","max_dd"), caloos=avg("OOS","calmar"),
            c24=avg("l24_26","cagr"), d24=avg("l24_26","max_dd"),
            trades=int(np.mean([r["n_trades"] for r in rs])),
        )
        if vname == "C0":
            base_m = m
            gate = "BASE"
            dc = dd_d = dis_c = doos_c = 0.0
        else:
            dc = m["c12"] - base_m["c12"]
            dd_d = m["d12"] - base_m["d12"]
            dis_c = m["calis"] - base_m["calis"]
            doos_c = m["caloos"] - base_m["caloos"]
            ok = (dc >= -0.15) and (dd_d <= 0.50) and (dis_c >= -0.05) and (doos_c >= -0.05)
            gate = "PASS" if ok else "FAIL"
        m.update(dCAGR=round(dc, 2), dDD=round(dd_d, 2), dIScal=round(dis_c, 3), dOOScal=round(doos_c, 3), gate=gate)
        sys_res[vname] = m
        print(f"{vname:<6} | {m['c12']:5.2f}/{m['d12']:5.2f}({m['w12']:4.1f})/{m['cal12']:4.2f} | {m['cis']:5.2f}/{m['dis']:5.2f}/{m['calis']:4.2f} | {m['coos']:5.2f}/{m['doos']:5.2f}/{m['caloos']:4.2f} | {m['c24']:5.2f}/{m['d24']:5.2f}  | {dc:+6.2f} | {dd_d:+5.2f} | {dis_c:+6.3f} | {doos_c:+6.3f} | {gate:>4}", flush=True)
    results[pre_tag] = sys_res

json.dump(results, open("/root/a5lab/cash_lab/test_c_results.json", "w"), indent=2)
print("\nSaved /root/a5lab/cash_lab/test_c_results.json OK", flush=True)
