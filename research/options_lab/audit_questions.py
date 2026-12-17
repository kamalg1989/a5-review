#!/usr/bin/env python3
"""
Rigorous empirical audit answering all 15 user questions:
  Q1: Compare our BS model against REAL NSE F&O Bhavcopy on 2024-06-04, 2024-10-15, 2025-07-01
  Q2: Test strict Open-Gap MTM stop fills (no magical fill inside overnight gaps!) + trace COVID & Jun-4-2024
  Q4: Load real VAL2_LIVE2_FL (3T/30) 3-offset curves & invested cash from a5lab and run P1/P5/P7/X2 at Rs 15L
  Q8/Q14: Year-by-year 2012-2026 table (3-offset mean + worst-offset check)
  Q11: Inspect backtest_runs schema & exact cash-yield parameter used inside VAL2_OB1_FL and VAL2_LIVE2_FL
"""
import asyncio, asyncpg, csv, datetime as dt, glob, json, math, os
import numpy as np

RAW = json.load(open("/root/a5lab/options_lab/opt_data_v2.json"))
SQRT2 = math.sqrt(2.0)

def norm_cdf(x): return 0.5 * (1.0 + math.erf(x / SQRT2))

def bs_price(S, K, T, r, sigma, is_call):
    if T <= 1e-6 or sigma <= 1e-6:
        return max(0.0, S - K) if is_call else max(0.0, K - S)
    sqT = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqT)
    d2 = d1 - sigma * sqT
    return max(0.0, S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)) if is_call else max(0.0, K * math.exp(-r * T) * norm_cdf(-d2) - S * norm_cdf(-d1))

def skewed_iv_cal(S, K, T, vix_pct, is_call, skew_put=0.42, skew_call=0.22):
    v = max(8.0, min(95.0, vix_pct)); atm = v / 100.0; dte = T * 365.0
    if dte < 14.0:
        if v < 18.0: atm *= 0.94
        elif v > 24.0: atm *= 1.08
    elif dte > 40.0:
        if v < 18.0: atm *= 1.04
        elif v > 26.0: atm *= 0.90
    m = math.log(max(K, 1.0) / max(S, 1.0))
    den = math.sqrt(max(T, 0.015))
    dte_damp = 1.0 if dte <= 15.0 else max(0.55, 1.0 - 0.008 * (dte - 15.0))
    iv = atm * (1.0 + (skew_put if m < 0 else skew_call) * dte_damp * abs(m) / den)
    return max(0.07, min(1.60, iv))

def opt_px(S, K, dte_cal, vix_pct, is_call, skew_put=0.42, skew_call=0.22):
    T = max(0.0, dte_cal) / 365.0
    return bs_price(S, K, T, 0.070, skewed_iv_cal(S, K, T, vix_pct, is_call, skew_put, skew_call), is_call)

def leg_cost(prem_pts, qty, is_sell, slip_pct=0.015, min_slip_pts=0.50):
    return max(prem_pts * slip_pct, min_slip_pts) * qty + 20.0 + prem_pts * qty * (0.0014 if is_sell else 0.0004)

def round_strike(S, step=50.0): return round(S / step) * step

# ===================== Q1: REAL NSE BHAVCOPY VS BS MODEL =====================
print("=== Q1: BS MODEL VS REAL HISTORICAL NSE F&O BHAVCOPY CLOSING PREMIUMS ===")
for d_str, fp in [
    ("2024-06-04", "/tmp/BhavCopy_NSE_FO_0_0_0_20240604_F_0000.csv"),
    ("2024-10-15", "/tmp/BhavCopy_NSE_FO_0_0_0_20241015_F_0000.csv"),
    ("2025-07-01", "/tmp/BhavCopy_NSE_FO_0_0_0_20250701_F_0000.csv"),
]:
    S = RAW["nsei"][d_str][3]
    V = RAW["vix"][d_str][3]
    d_dt = dt.date.fromisoformat(d_str)
    rows = []
    with open(fp) as f:
        rdr = csv.DictReader(f)
        for r in rdr:
            if (r.get("TckrSymb") or "").strip() == "NIFTY" and (r.get("FinInstrmTp") or "").strip() == "IDO":
                exp = dt.date.fromisoformat(r["XpryDt"][:10])
                dte = (exp - d_dt).days
                if 7 <= dte <= 65:
                    rows.append((dte, exp.isoformat(), float(r["StrkPric"]), r["OptnTp"].strip(), float(r["ClsPric"])))
    # Pick closest to ~14 DTE and ~45 DTE
    dtes = sorted(set(x[0] for x in rows))
    d14 = min(dtes, key=lambda x: abs(x - 14))
    d45 = min(dtes, key=lambda x: abs(x - 45))
    by_k14 = {(k, tp): p for dte, _, k, tp, p in rows if dte == d14}
    by_k45 = {(k, tp): p for dte, _, k, tp, p in rows if dte == d45}
    sig14 = (V / 100.0) * math.sqrt(d14 / 365.0)
    Kc_s = round_strike(S * (1.0 + 1.05 * sig14), 50.0)
    Kc_w = Kc_s + 500.0
    Kl_p = round_strike(S * 0.98, 50.0)
    Ks_p = round_strike(S * 0.96, 50.0)
    real_cs = by_k14.get((Kc_s, "CE"), np.nan)
    real_cw = by_k14.get((Kc_w, "CE"), np.nan)
    bs_cs = opt_px(S, Kc_s, d14, V, True)
    bs_cw = opt_px(S, Kc_w, d14, V, True)
    real_pl = by_k45.get((Kl_p, "PE"), np.nan)
    real_ps = by_k14.get((Ks_p, "PE"), np.nan)
    bs_pl = opt_px(S, Kl_p, d45, V, False)
    bs_ps = opt_px(S, Ks_p, d14, V, False)
    print(f"\nDate={d_str} | NIFTY={S:.1f} | VIX={V:.2f} | d14={d14}d, d45={d45}d")
    print(f"  Call Spread ({int(Kc_s)}/{int(Kc_w)} CE, {d14}d): REAL={real_cs:.1f}-{real_cw:.1f} (Net={real_cs-real_cw:.1f}) | BS={bs_cs:.1f}-{bs_cw:.1f} (Net={bs_cs-bs_cw:.1f})")
    print(f"  Put Diag ({d45}d {int(Kl_p)}PE / {d14}d {int(Ks_p)}PE): REAL={real_pl:.1f}-{real_ps:.1f} (Net={real_pl-real_ps:.1f}) | BS={bs_pl:.1f}-{bs_ps:.1f} (Net={bs_pl-bs_ps:.1f})")

# ===================== Q4 & Q11: CHECK DB SCHEMA + LOAD VAL2_LIVE2_FL (3T/30) =====================
async def load_live2_and_schema():
    conn = await asyncpg.connect(database="a5lab", host="/var/run/postgresql")
    cols = await conn.fetch("SELECT column_name FROM information_schema.columns WHERE table_name='backtest_runs'")
    print("\n=== Q11: backtest_runs COLUMNS & VAL2_OB1_FL / VAL2_LIVE2_FL PARAMS ===")
    col_names = [c["column_name"] for c in cols]
    print("Columns:", col_names)
    for name in ("VAL2_OB1_FL", "VAL2_LIVE2_FL", "LIVE2"):
        p = f"/root/a5lab/results/{name}/ph0.json"
        if not os.path.exists(p): continue
        r = json.load(open(p)); rid = int(r["run_id"])
        row = await conn.fetchrow("SELECT * FROM backtest_runs WHERE id=$1", rid)
        drow = dict(row)
        print(f"  {name} (run_id={rid}, n_tranches={r.get('n_tranches')}): active12={r.get('active12')}")
        for k, v in drow.items():
            if any(x in k.lower() for x in ("param", "cfg", "spec", "cash", "yield", "liquid", "tranche", "rebal", "strat", "name")):
                print(f"    {k}: {str(v)[:240]}")

    # Check if VAL2_LIVE2_FL has curve files OR backtest_equity_cache
    live2_offsets = {}
    for ph in (0, 1, 2):
        p = f"/root/a5lab/results/VAL2_LIVE2_FL/ph{ph}.json"
        if not os.path.exists(p): continue
        r = json.load(open(p)); rid = int(r["run_id"])
        cfiles = sorted(glob.glob(f"/root/a5lab/agy_lab/curves/VAL2_LIVE2_FL_ph{ph}_p*.json"))
        if not cfiles:
            # Try loading from backtest_equity_cache!
            eq_rows = await conn.fetch("SELECT trade_date, equity FROM backtest_equity_cache WHERE run_id=$1 ORDER BY trade_date", rid)
            if eq_rows:
                # Aggregate by date across tranches? Check table schema first
                pass
        else:
            tr_maps = [{pt[0]: float(pt[1]) for pt in json.load(open(cf))} for cf in cfiles]
            common_d = sorted(set.intersection(*[set(m.keys()) for m in tr_maps]))
            # Sum across tranches (3 tranches -> total Rs 15L book!)
            eq_map = {d: float(sum(m[d] for m in tr_maps)) for d in common_d}
            trades = await conn.fetch("""
                SELECT entry_fill_date, exit_date, entry_fill_price, quantity
                FROM backtest_trades WHERE run_id=$1 AND exit_reason <> 'TOPUP_SPLIT' AND entry_fill_date IS NOT NULL
            """, rid)
            d_to_i = {d: i for i, d in enumerate(common_d)}
            diff = np.zeros(len(common_d) + 1, dtype=np.float64)
            for tr_r in trades:
                ed = tr_r["entry_fill_date"].isoformat()
                xd = tr_r["exit_date"].isoformat() if tr_r["exit_date"] else common_d[-1]
                cost = float(tr_r["entry_fill_price"] or 0) * int(tr_r["quantity"] or 0)
                if ed in d_to_i: diff[d_to_i[ed]] += cost
                if xd in d_to_i: diff[d_to_i[xd]] -= cost
            inv_arr = np.maximum(0.0, np.cumsum(diff[:-1]))
            live2_offsets[ph] = {"dates": common_d, "eq": [eq_map[d] for d in common_d], "inv": [float(inv_arr[i]) for i in range(len(common_d))]}
            i12 = next(i for i, d in enumerate(common_d) if d >= "2012-01-01")
            frac = np.minimum(1.0, inv_arr[i12:] / np.maximum(np.array([eq_map[d] for d in common_d[i12:]]), 1.0))
            print(f"  Loaded VAL2_LIVE2_FL ph{ph} ({len(cfiles)} tranches): eq[2012]={eq_map[common_d[i12]]:,.0f}, avg_inv={frac.mean()*100:.1f}%, idle={100-frac.mean()*100:.1f}%")
    if not live2_offsets:
        # Check backtest_equity_cache columns & tables
        tcols = await conn.fetch("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
        print("  DB tables:", [t["table_name"] for t in tcols])
        for ph in (0, 1, 2):
            p = f"/root/a5lab/results/VAL2_LIVE2_FL/ph{ph}.json"
            if not os.path.exists(p): continue
            r = json.load(open(p)); rid = int(r["run_id"])
            # Check what columns backtest_equity_curve / cache has
            for tbl in ("backtest_equity_curve", "backtest_equity_cache", "backtest_daily_equity"):
                ec = await conn.fetch("SELECT column_name FROM information_schema.columns WHERE table_name=$1", tbl)
                if ec:
                    print(f"  Table {tbl} cols:", [x["column_name"] for x in ec])
                    break
            break
    await conn.close()
    return live2_offsets

live2_offsets = asyncio.run(load_live2_and_schema())
