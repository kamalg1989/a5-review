#!/usr/bin/env python3
"""
TEST D — Frozen Option B Put Diagonal Re-Check on BREAKOUT Curves (2020-2026, Real NSE F&O Bhavcopy).
Exact same frozen rules from /root/a5lab/options_lab/run_option_b_bhavcopy.py (ZERO rule changes!).
Tested on: Breakout LIVE2 3T/30 (BRK_LIVE2_3T30) AND Breakout OB1 3T/30 (BRK_OB1_3T30) @ Rs 15L, 1.5% & 3.0% slip.
Pre-registered Pass/Fail Gates: DD cut >= 1.00 pt, CAGR cost <= 0.30 pt, 2023-26 not worse.
"""
import glob, json, sys, time
import numpy as np
sys.path.insert(0, "/root/a5lab/options_lab")
import run_option_b_bhavcopy as ob

CURVES_DIR = "/root/a5lab/cash_lab/curves"

def load_breakout_series(tag):
    out = {}
    for ph in (0, 1, 2):
        dfiles = sorted(glob.glob(f"{CURVES_DIR}/{tag}_ph{ph}_diag_p*.json"),
                        key=lambda x: int(x.split("_p")[-1].replace(".json", "")))
        maps = [{r[0]: (float(r[1]), float(r[2])) for r in json.load(open(df))["daily"]} for df in dfiles]
        cd = sorted(d for d in set.intersection(*[set(m.keys()) for m in maps])
                    if "2020-01-01" <= d <= "2026-10-30")
        eq = np.array([sum(m[d][0] for m in maps) for d in cd], dtype=np.float64)
        inv = np.array([sum(m[d][1] for m in maps) for d in cd], dtype=np.float64)
        out[ph] = {"dates": cd, "eq": eq, "inv": inv}
    return out

def run_test_d():
    t0 = time.time()
    bhav_pe, exp_oi = ob.load_bhavcopy_pe()
    results = {}

    for tag in ("BRK_LIVE2_3T30", "BRK_OB1_3T30"):
        ser = load_breakout_series(tag)
        base_sts = [ob.eval_eq(ser[ph]["dates"], ser[ph]["eq"]) for ph in (0, 1, 2)]
        b_cagr = float(np.mean([s["all20"]["cagr"] for s in base_sts]))
        b_dd   = float(np.mean([s["all20"]["dd"] for s in base_sts]))
        b_wdd  = max(s["all20"]["dd"] for s in base_sts)
        b_cal  = float(np.mean([s["all20"]["cal"] for s in base_sts]))
        b23_c  = float(np.mean([s["s23_26"]["cagr"] for s in base_sts]))
        b23_dd = float(np.mean([s["s23_26"]["dd"] for s in base_sts]))
        b23_cl = float(np.mean([s["s23_26"]["cal"] for s in base_sts]))
        b24_c  = float(np.mean([s["s24_26"]["cagr"] for s in base_sts]))
        b24_dd = float(np.mean([s["s24_26"]["dd"] for s in base_sts]))
        b_wy   = min(s["wy"] for s in base_sts)

        print(f"\n==================== TEST D: FROZEN PUT DIAGONAL ON {tag} (REAL BHAVCOPY 2020-2026) ====================")
        hdr = f"{'Scenario':<34} | {'20-26 CAGR/DD(W)/Cal':<22} | {'23-26 CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WY(W)':>5} | {'Trd':>3} | {'PkIdl%':>6}"
        print(hdr); print("-" * len(hdr))
        print(f"{'0_BASE ' + tag:<34} | {b_cagr:5.2f}/{b_dd:5.2f}({b_wdd:4.1f})/{b_cal:4.2f} | {b23_c:5.2f}/{b23_dd:5.2f}/{b23_cl:4.2f} | {b24_c:5.2f}/{b24_dd:5.2f}  | {b_wy:5.1f} |   0 |   0.0%")

        tag_res = {"base": dict(cagr=b_cagr, dd=b_dd, wdd=b_wdd, cal=b_cal, c23=b23_c, d23=b23_dd, cl23=b23_cl, c24=b24_c, d24=b24_dd, wy=b_wy)}
        for lbl, slp, mslp in [("PD_REAL (1.5% slip)", 0.015, 0.50), ("PD_REAL (3.0% STRESS)", 0.030, 1.00)]:
            sts, logs, uts = [], [], []
            for ph in (0, 1, 2):
                st, eq, tl, mk, ut = ob.sim_put_diag_real(ser[ph], bhav_pe, exp_oi, norm_spot=True, slip_pct=slp, min_slip=mslp)
                sts.append(st); logs.append(tl); uts.append(ut)
            cagr = float(np.mean([s["all20"]["cagr"] for s in sts]))
            dd   = float(np.mean([s["all20"]["dd"] for s in sts]))
            wdd  = max(s["all20"]["dd"] for s in sts)
            cal  = float(np.mean([s["all20"]["cal"] for s in sts]))
            c23  = float(np.mean([s["s23_26"]["cagr"] for s in sts]))
            d23  = float(np.mean([s["s23_26"]["dd"] for s in sts]))
            cl23 = float(np.mean([s["s23_26"]["cal"] for s in sts]))
            c24  = float(np.mean([s["s24_26"]["cagr"] for s in sts]))
            d24  = float(np.mean([s["s24_26"]["dd"] for s in sts]))
            wy   = min(s["wy"] for s in sts)
            nt   = int(np.mean([len(x) for x in logs]))
            print(f"{lbl:<34} | {cagr:5.2f}/{dd:5.2f}({wdd:4.1f})/{cal:4.2f} | {c23:5.2f}/{d23:5.2f}/{cl23:4.2f} | {c24:5.2f}/{d24:5.2f}  | {wy:5.1f} | {nt:3d} | {np.mean(uts):5.1f}%")
            dd_cut = b_dd - dd; cagr_cost = b_cagr - cagr
            g1 = dd_cut >= 1.00; g2 = cagr_cost <= 0.30
            g3 = (cl23 >= b23_cl) and ((b23_c - c23 <= 0.30) or (b23_dd - d23 >= 1.00))
            tag_res[lbl] = dict(cagr=cagr, dd=dd, wdd=wdd, cal=cal, c23=c23, d23=d23, cl23=cl23, c24=c24, d24=d24, wy=wy,
                                nt=nt, pk_idle=round(float(np.mean(uts)), 1),
                                dd_cut=round(dd_cut, 2), cagr_cost=round(cagr_cost, 2),
                                g1=g1, g2=g2, g3=g3, passed=(g1 and g2 and g3))
            print(f"   Gates [{lbl}]: DD_cut={dd_cut:+.2f} ({'PASS' if g1 else 'FAIL'}), CAGR_cost={cagr_cost:+.2f} ({'PASS' if g2 else 'FAIL'}), 23-26 Cal {b23_cl:.2f}->{cl23:.2f} ({'PASS' if g3 else 'FAIL'}) => {'PASS' if (g1 and g2 and g3) else 'FAIL'}")
        results[tag] = tag_res

    json.dump(results, open("/root/a5lab/cash_lab/test_d_results.json", "w"), indent=2)
    print(f"\nSaved /root/a5lab/cash_lab/test_d_results.json in {time.time()-t0:.1f}s!")

if __name__ == "__main__":
    run_test_d()
