#!/usr/bin/env python3
"""
TEST A — Idle-Cash Floor Analysis on Breakout Curves (2012-01-01..2026-10-30).
Uses exact engine-native pos_save_diag files ([date, mtm_eq, stock_mv, n_hold]) per tranche & offset.
idle = equity - market value of stocks, as % of equity.
Reports: per tranche and total book, per offset: p1, p5, p10, p25, median, by year,
longest consecutive run of days below p5 and p10, and 90%/95% floors.
"""
import datetime as dt, glob, json
import numpy as np

CURVES_DIR = "/root/a5lab/cash_lab/curves"

def load_diag_offset(tag, ph):
    dfiles = sorted(glob.glob(f"{CURVES_DIR}/{tag}_ph{ph}_diag_p*.json"),
                    key=lambda x: int(x.split("_p")[-1].replace(".json", "")))
    tranches = []
    for df in dfiles:
        raw = json.load(open(df))
        p_num = int(df.split("_p")[-1].replace(".json", ""))
        dmap = {row[0]: (float(row[1]), float(row[2]), int(row[3])) for row in raw["daily"]}
        rb_dates = sorted({ev["d"] for ev in raw["ev"] if ev.get("t") == "rb"})
        tranches.append({"p": p_num, "daily": dmap, "rb_dates": rb_dates})
    common_d = sorted(d for d in set.intersection(*[set(t["daily"].keys()) for t in tranches])
                      if "2012-01-01" <= d <= "2026-10-30")
    return tranches, common_d

def longest_below(arr, thresh):
    best = 0; cur = 0
    for x in arr:
        if x < thresh:
            cur += 1
            if cur > best: best = cur
        else:
            cur = 0
    return best

def pcts(arr):
    q = np.percentile(arr, [1, 5, 10, 25, 50])
    return dict(p1=round(float(q[0]), 2), p5=round(float(q[1]), 2), p10=round(float(q[2]), 2),
                p25=round(float(q[3]), 2), med=round(float(q[4]), 2), mean=round(float(np.mean(arr)), 2))

def analyze_tag(tag):
    print(f"\n==================== TEST A: IDLE-CASH FLOOR — {tag} (2012-01-01..2026-10-30) ====================")
    res = {"tag": tag, "offsets": {}}
    all_book_p5, all_book_p10, all_book_med, all_book_mean = [], [], [], []
    by_yr_agg = {}

    for ph in (0, 1, 2):
        tranches, dates = load_diag_offset(tag, ph)
        book_eq = np.array([sum(t["daily"][d][0] for t in tranches) for d in dates])
        book_mv = np.array([sum(t["daily"][d][1] for t in tranches) for d in dates])
        book_idle_pct = np.maximum(0.0, (book_eq - book_mv) / np.maximum(book_eq, 1.0)) * 100.0
        bp = pcts(book_idle_pct)
        run_p5 = longest_below(book_idle_pct, bp["p5"])
        run_p10 = longest_below(book_idle_pct, bp["p10"])
        all_book_p5.append(bp["p5"]); all_book_p10.append(bp["p10"])
        all_book_med.append(bp["med"]); all_book_mean.append(bp["mean"])

        tr_stats = []
        for t in tranches:
            teq = np.array([t["daily"][d][0] for d in dates])
            tmv = np.array([t["daily"][d][1] for d in dates])
            tidle = np.maximum(0.0, (teq - tmv) / np.maximum(teq, 1.0)) * 100.0
            tp = pcts(tidle)
            tp["p"] = t["p"]
            tp["run_p5"] = longest_below(tidle, tp["p5"])
            tp["run_p10"] = longest_below(tidle, tp["p10"])
            tr_stats.append(tp)

        # By calendar year
        yr_stats = {}
        for yr in range(2012, 2027):
            mask = [k for k, d in enumerate(dates) if d.startswith(f"{yr}-")]
            if mask:
                sub = book_idle_pct[mask]
                yr_stats[str(yr)] = pcts(sub)
                by_yr_agg.setdefault(yr, []).append(sub)

        res["offsets"][str(ph)] = {
            "n_days": len(dates),
            "book": {**bp, "run_p5": run_p5, "run_p10": run_p10},
            "tranches": tr_stats,
            "by_year": yr_stats,
        }
        print(f"  ph{ph} BOOK ({len(dates)}d): p1={bp['p1']:5.1f}% | p5={bp['p5']:5.1f}% | p10={bp['p10']:5.1f}% | p25={bp['p25']:5.1f}% | med={bp['med']:5.1f}% | mean={bp['mean']:5.1f}% | maxRun<p5={run_p5:3d}d, <p10={run_p10:3d}d")
        for tp in tr_stats:
            print(f"     tranche p{tp['p']:2d}: p1={tp['p1']:5.1f}% | p5={tp['p5']:5.1f}% | p10={tp['p10']:5.1f}% | p25={tp['p25']:5.1f}% | med={tp['med']:5.1f}% | maxRun<p5={tp['run_p5']:3d}d, <p10={tp['run_p10']:3d}d")

    floor_95 = round(float(np.mean(all_book_p5)), 2)
    floor_90 = round(float(np.mean(all_book_p10)), 2)
    res["summary"] = {
        "floor_95_p5": floor_95,
        "floor_90_p10": floor_90,
        "floor_95_worst_offset": round(float(min(all_book_p5)), 2),
        "floor_90_worst_offset": round(float(min(all_book_p10)), 2),
        "med_mean": round(float(np.mean(all_book_med)), 2),
        "mean_mean": round(float(np.mean(all_book_mean)), 2),
    }
    print(f"\n  >>> {tag} FLOORS (3-offset mean): 95% floor (p5) = {floor_95:.2f}% (worst ph={min(all_book_p5):.2f}%), 90% floor (p10) = {floor_90:.2f}% (worst ph={min(all_book_p10):.2f}%), median = {res['summary']['med_mean']:.2f}%, mean = {res['summary']['mean_mean']:.2f}%")
    print(f"\n  By Year (3-offset pooled Book Idle %):")
    print(f"  {'Year':>4} | {'p1':>6} | {'p5':>6} | {'p10':>6} | {'p25':>6} | {'med':>6} | {'mean':>6}")
    print("  " + "-" * 50)
    res["by_year_pooled"] = {}
    for yr in sorted(by_yr_agg):
        arr = np.concatenate(by_yr_agg[yr])
        yp = pcts(arr)
        res["by_year_pooled"][str(yr)] = yp
        print(f"  {yr:4d} | {yp['p1']:5.1f}% | {yp['p5']:5.1f}% | {yp['p10']:5.1f}% | {yp['p25']:5.1f}% | {yp['med']:5.1f}% | {yp['mean']:5.1f}%")
    return res

if __name__ == "__main__":
    out = {}
    for tag in ("BRK_LIVE2_3T30", "BRK_OB1_3T30"):
        out[tag] = analyze_tag(tag)
    json.dump(out, open("/root/a5lab/cash_lab/test_a_results.json", "w"), indent=2)
    print("\nSaved /root/a5lab/cash_lab/test_a_results.json OK")
