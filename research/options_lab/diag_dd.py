import json, datetime as dt, numpy as np

d = json.load(open("/root/a5lab/options_lab/opt_data_v2.json"))
ob = d["ob1_fl"]["0"]
dates = [dt.date.fromisoformat(x) for x in ob["dates"] if x >= "2012-01-01"]
idx0 = next(i for i, x in enumerate(ob["dates"]) if x >= "2012-01-01")
eq = np.array(ob["eq"][idx0:])
inv = np.array(ob["inv"][idx0:])
inv_f = np.minimum(1.0, inv / np.maximum(eq, 1.0))

def align(m, default=100.0):
    arr = []; last = default
    for dt_s in ob["dates"][idx0:]:
        if dt_s in m: last = m[dt_s][3] if isinstance(m[dt_s], list) else float(m[dt_s])
        arr.append(last)
    return np.array(arr)

nifty = align(d["nsei"], 4700.0)
mid50 = align(d["midcap50"], 2000.0)
vix = align(d["vix"], 24.0)
b200 = align(d["b200"], 50.0)
b50 = align(d["b50"], 50.0)
gold = align(d["gold_inr"], 27000.0)
silver = align(d["silver_inr"], 50000.0)

r_eq = np.diff(eq) / eq[:-1]
r_n = np.diff(nifty) / nifty[:-1]
r_m = np.diff(mid50) / mid50[:-1]
r_g = np.diff(gold) / gold[:-1]
r_s = np.diff(silver) / silver[:-1]
if_m = inv_f[1:]

def stats(mask, label):
    re, rn, rm, rg, rs = r_eq[mask], r_n[mask], r_m[mask], r_g[mask], r_s[mask]
    bn = np.cov(re, rn)[0,1] / max(np.var(rn), 1e-12)
    bm = np.cov(re, rm)[0,1] / max(np.var(rm), 1e-12)
    cn = np.corrcoef(re, rn)[0,1]
    cm = np.corrcoef(re, rm)[0,1]
    cg = np.corrcoef(re, rg)[0,1]
    cs = np.corrcoef(re, rs)[0,1]
    print(f"{label:24s} (n={mask.sum():4d}): Beta_N={bn:+.2f} (r={cn:+.2f}) | Beta_M50={bm:+.2f} (r={cm:+.2f}) | Corr_Gold={cg:+.2f} Corr_Silv={cs:+.2f} | AvgInv={if_m[mask].mean()*100:4.1f}%")

print("=== VAL2_OB1_FL (ph0) BETA & CROSS-ASSET CORRELATION ANATOMY (2012-2026) ===")
stats(np.ones(len(r_eq), dtype=bool), "All Days")
stats(r_n < -0.01, "NIFTY Down > 1%")
stats(r_n < -0.02, "NIFTY Crash > 2%")
stats(r_eq < -0.015, "A5 Down > 1.5%")
stats(if_m >= 0.50, "A5 Heavily Inv (>=50%)")
stats(if_m < 0.35, "A5 Mostly Cash (<35%)")
stats(vix[1:] < 14.0, "Low VIX (<14)")
stats(vix[1:] > 22.0, "High VIX (>22)")

print("\n=== ALL DRAWDOWN EPISODES > 6% ON VAL2_OB1_FL (ph0, 2012-2026) ===")
pk = np.maximum.accumulate(eq)
dd = eq / pk - 1.0
in_dd = False; start_i = 0; trough_i = 0; min_dd = 0.0
eps = []
for i in range(len(eq)):
    if dd[i] < 0 and not in_dd:
        in_dd = True; start_i = max(0, i-1); trough_i = i; min_dd = dd[i]
    elif in_dd:
        if dd[i] < min_dd:
            min_dd = dd[i]; trough_i = i
        if dd[i] == 0 or i == len(eq) - 1:
            if min_dd <= -0.06:
                eps.append((start_i, trough_i, i, min_dd))
            in_dd = False
print(f"{'Peak->Trough':28s} | {'A5 DD':>7s} | {'NIFTY':>7s} | {'Mid50':>7s} | {'Gold':>7s} | {'Silv':>7s} | {'VIX0->Pk':>10s} | {'B50_0->Tr':>10s} | {'Inv0':>5s}")
print("-" * 108)
for s, tr, rec, mdd in eps:
    rn_e = (nifty[tr]/nifty[s] - 1)*100
    rm_e = (mid50[tr]/mid50[s] - 1)*100
    rg_e = (gold[tr]/gold[s] - 1)*100
    rs_e = (silver[tr]/silver[s] - 1)*100
    v_pk = np.max(vix[s:tr+1])
    print(f"{str(dates[s])}->{str(dates[tr])} ({(dates[tr]-dates[s]).days:3d}d) | {mdd*100:+6.2f}% | {rn_e:+6.2f}% | {rm_e:+6.2f}% | {rg_e:+6.2f}% | {rs_e:+6.2f}% | {vix[s]:4.1f}->{v_pk:4.1f} | {b50[s]:4.0f}->{b50[tr]:4.0f} | {inv_f[s]*100:4.0f}%")
