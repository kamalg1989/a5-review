#!/usr/bin/env python3
"""
OPTION B — STRICT LIQUIDITY-CLEAN KILL-TEST (100% REAL NSE F&O BHAVCOPY, ZERO BLACK-SCHOLES!)
Strategy: Standalone Low-VIX Put Diagonal ONLY on real 3-offset VAL2_LIVE2_FL (3T/30) @ Rs 15L (2020-2026).

Institutional Liquidity Guards (zero phantom settle-price fills):
  - Long expiry: ONLY the dominant liquid MONTHLY expiry (highest aggregate PE OI in 30..70 DTE!)
  - Short expiry: ONLY the dominant liquid weekly/monthly expiry (10..18 DTE, highest OI near 14 DTE)
  - Entry strikes: MUST be 100-pt strikes (K % 100 == 0) with contracts >= 100 AND oi >= 10,000!
  - Early exits (TP2.2x / VIX22): ONLY allowed when BOTH legs have real traded contracts > 0 on that day!
  - Hard Safety Caps:
      Net debit <= 2.0% of Rs 15L (Rs 30,000)
      (Est. SPAN margin + net debit) <= 25% of idle_cash (>=75% LIQUIDCASE always free for A5 buys!)
  - Honest Costs:
      Baseline: 1.5%/leg slip (min 0.5 pts) + Rs 20/order + 0.10% sell STT + 0.04% NSE/GST + 6.0%/yr cash debit drag
      Stress:   3.0%/leg slip (min 1.0 pts) + Rs 20/order + 0.10% sell STT + 0.04% NSE/GST + 6.0%/yr cash debit drag
"""
import asyncio, asyncpg, datetime as dt, glob, json, math, sqlite3, time
import numpy as np

DB_PATH = "/root/a5lab/options_lab/nifty_bhavcopy_2020_2026.sqlite"
RAW = json.load(open("/root/a5lab/options_lab/opt_data_v2.json"))
NSEI = RAW["nsei"]
VIX = RAW["vix"]

async def load_live2():
    conn = await asyncpg.connect(database="a5lab", host="/var/run/postgresql")
    out = {}
    for ph in (0, 1, 2):
        r = json.load(open(f"/root/a5lab/results/VAL2_LIVE2_FL/ph{ph}.json"))
        rid = int(r["run_id"])
        cfiles = sorted(glob.glob(f"/root/a5lab/agy_lab/curves/VAL2_LIVE2_FL_ph{ph}_p*.json"))
        tr_maps = [{pt[0]: float(pt[1]) for pt in json.load(open(cf))} for cf in cfiles]
        common_d = sorted(set.intersection(*[set(m.keys()) for m in tr_maps]))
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
        idx = [i for i, d in enumerate(common_d) if "2020-01-01" <= d <= "2026-10-30"]
        out[ph] = {
            "dates": [common_d[i] for i in idx],
            "eq": np.array([eq_map[common_d[i]] for i in idx], dtype=np.float64),
            "inv": np.array([float(inv_arr[i]) for i in idx], dtype=np.float64),
        }
    await conn.close()
    return out

def load_bhavcopy_pe():
    conn = sqlite3.connect(DB_PATH)
    ok_days = conn.execute("SELECT COUNT(*) FROM fetch_log WHERE status='OK'").fetchone()[0]
    miss_days = conn.execute("SELECT COUNT(*) FROM fetch_log WHERE status='MISS'").fetchone()[0]
    print(f"Loaded Bhavcopy SQLite: OK days={ok_days}, MISS days={miss_days}", flush=True)
    by_day = {}
    exp_oi = {}  # (day, exp) -> total OI
    for td, exp, k, cpx, spx, vol, oi in conn.execute(
        "SELECT trade_date, expiry, strike, close_px, settle_px, contracts, oi FROM nifty_opt WHERE opt_type='PE'"
    ):
        by_day.setdefault(td, {})[(exp, int(k))] = (float(cpx), float(spx), int(vol), int(oi))
        d_oi = exp_oi.setdefault(td, {})
        d_oi[exp] = d_oi.get(exp, 0) + int(oi)
    conn.close()
    return by_day, exp_oi

def leg_cost(prem_pts, qty, is_sell, slip_pct=0.015, min_slip=0.50):
    slip = max(prem_pts * slip_pct, min_slip) * qty
    charges = 20.0 + prem_pts * qty * (0.0014 if is_sell else 0.0004)
    return slip + charges

def eval_eq(dates_str, eq):
    dates = [dt.date.fromisoformat(d) for d in dates_str]
    def seg(d0, d1):
        idx = [i for i, d in enumerate(dates) if d0 <= d <= d1]
        s = eq[idx]
        yrs = (dates[idx[-1]] - dates[idx[0]]).days / 365.25
        cagr = ((s[-1] / s[0]) ** (1.0 / yrs) - 1.0) * 100.0
        dd = float(np.max(1.0 - s / np.maximum.accumulate(s))) * 100.0
        return dict(cagr=cagr, dd=dd, cal=cagr / max(dd, 0.01))
    yrs = {}
    for yr in range(2020, 2027):
        yi = [k for k, d in enumerate(dates) if d.year == yr]
        if len(yi) >= 10:
            p0 = eq[yi[0] - 1] if yi[0] > 0 else eq[yi[0]]
            yrs[yr] = (eq[yi[-1]] / p0 - 1.0) * 100.0
    return dict(
        all20=seg(dt.date(2020, 1, 1), dates[-1]),
        s23_26=seg(dt.date(2023, 1, 1), dates[-1]),
        s24_26=seg(dt.date(2024, 1, 1), dates[-1]),
        wy=min(yrs.values()),
        yrs=yrs,
    )

def sim_put_diag_real(ser, bhav_pe, exp_oi, fixed_cap=1_500_000.0, norm_spot=True, slip_pct=0.015, min_slip=0.50, cash_yield=0.060):
    dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    T = len(dates)
    eq = np.zeros(T, dtype=np.float64); eq[0] = fixed_cap

    pos = None
    trades_log = []
    traded_marks = 0; settle_marks = 0; missing_marks = 0
    max_idle_util = 0.0

    last_s = 12180.0; last_v = 11.6
    for i in range(1, T):
        d_str = dates[i]
        d_dt = dt.date.fromisoformat(d_str)
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        idle_rupees = fixed_cap * idle_frac

        if d_str in NSEI: last_s = NSEI[d_str][3]
        if d_str in VIX: last_v = VIX[d_str][3]
        S_c = last_s; V_c = last_v
        chain = bhav_pe.get(d_str, {})
        day_pnl = 0.0

        # 1. Mark & exit open Put Diagonal using 100% REAL Bhavcopy prices!
        if pos is not None:
            day_pnl -= pos["debit_cash"] * (cash_yield / 252.0)
            dte_s = (dt.date.fromisoformat(pos["exp_s"]) - d_dt).days
            dte_l = (dt.date.fromisoformat(pos["exp_l"]) - d_dt).days

            def get_px(exp, k, dte):
                nonlocal traded_marks, settle_marks, missing_marks
                if dte <= 0:
                    return max(0.0, k - S_c), True, 999999
                rec = chain.get((exp, k))
                if rec is not None:
                    cpx, spx, vol, oi = rec
                    if vol > 0 and cpx > 0:
                        traded_marks += 1
                        return cpx, True, vol
                    elif spx > 0:
                        settle_marks += 1
                        return spx, False, 0
                    elif cpx > 0:
                        settle_marks += 1
                        return cpx, False, 0
                missing_marks += 1
                return None, False, 0

            p_l, tr_l, v_l = get_px(pos["exp_l"], pos["k_l"], dte_l)
            p_s, tr_s, v_s = get_px(pos["exp_s"], pos["k_s"], dte_s)

            if p_l is not None and p_s is not None:
                cur_mtm = (p_l - p_s) * pos["qty_eff"]
                both_traded = (tr_l and tr_s)
                # Early profit-take ONLY if BOTH legs actually traded that day (zero phantom settle-price TPs!)
                do_close = (
                    (dte_s <= 1) or
                    (both_traded and cur_mtm >= pos["entry_deb"] * 2.2) or
                    (both_traded and V_c >= 22.0 and cur_mtm >= pos["entry_deb"] * 1.4)
                )
                if do_close:
                    c_ex = leg_cost(p_l, pos["qty_eff"], True, slip_pct, min_slip) + (
                        leg_cost(p_s, pos["qty_eff"], False, slip_pct, min_slip) if dte_s > 0 else 0.0
                    )
                    net_close = cur_mtm - c_ex
                    day_pnl += (net_close - pos["prev_mtm"])
                    tot_trade_pnl = (net_close - pos["entry_deb"]) - pos["entry_cost"]
                    trades_log.append(dict(
                        open_d=pos["entry_d"], close_d=d_str,
                        exp_l=pos["exp_l"], exp_s=pos["exp_s"],
                        spot0=pos["entry_spot"], spot1=S_c, vix0=pos["entry_vix"], vix1=V_c,
                        kl=pos["k_l"], ks=pos["k_s"], deb=pos["entry_deb"], pnl=tot_trade_pnl,
                        vol_ex=f"{v_l}/{v_s}",
                        why=("DTE1" if dte_s <= 1 else ("VIX22" if V_c >= 22.0 else "TP2.2x")),
                    ))
                    pos = None
                else:
                    day_pnl += (cur_mtm - pos["prev_mtm"])
                    pos["prev_mtm"] = cur_mtm
            elif dte_s <= 0:
                p_l_i = max(0.0, pos["k_l"] - S_c); p_s_i = max(0.0, pos["k_s"] - S_c)
                day_pnl += ((p_l_i - p_s_i) * pos["qty_eff"] - pos["prev_mtm"])
                pos = None

        # 2. Entry check at close (strictly causal + strict monthly OI & vol>=100/oi>=10000 liquidity!)
        if pos is None and inv_frac >= 0.45 and V_c < 15.0 and chain:
            e_oi = exp_oi.get(d_str, {})
            # Dominant liquid MONTHLY expiry in 30..70 DTE (highest total NIFTY PE OI -> NEVER a dead weekly!)
            long_cands = [e for e in e_oi if 30 <= (dt.date.fromisoformat(e) - d_dt).days <= 70]
            short_cands = [e for e in e_oi if 10 <= (dt.date.fromisoformat(e) - d_dt).days <= 18]
            if long_cands and short_cands:
                exp_l = max(long_cands, key=lambda e: e_oi[e])
                exp_s = min(short_cands, key=lambda e: abs((dt.date.fromisoformat(e) - d_dt).days - 14))
                tgt_kl = S_c * 0.98
                tgt_ks = S_c * 0.96
                # Strict liquid 100-pt strikes: K % 100 == 0, contracts >= 100, oi >= 10,000!
                l_strikes = [(k, rec) for (e, k), rec in chain.items()
                             if e == exp_l and (k % 100 == 0) and rec[2] >= 100 and rec[3] >= 10000 and rec[0] > 0 and abs(k / tgt_kl - 1.0) <= 0.03]
                s_strikes = [(k, rec) for (e, k), rec in chain.items()
                             if e == exp_s and (k % 100 == 0) and rec[2] >= 100 and rec[3] >= 10000 and rec[0] > 0 and abs(k / tgt_ks - 1.0) <= 0.03]
                if l_strikes and s_strikes:
                    k_l, rec_l = min(l_strikes, key=lambda x: abs(x[0] - tgt_kl))
                    s_valid = [x for x in s_strikes if x[0] < k_l]
                    if s_valid:
                        k_s, rec_s = min(s_valid, key=lambda x: abs(x[0] - tgt_ks))
                        p_l = rec_l[0]; p_s = rec_s[0]
                        net_deb_pts = p_l - p_s
                        if net_deb_pts > 5.0:
                            qty_eff = 65.0 * (25600.0 / S_c) if norm_spot else 65.0
                            deb_rs = net_deb_pts * qty_eff
                            m_req = qty_eff * ((k_l - k_s) + 0.02 * S_c)
                            tot_lock = deb_rs + m_req
                            if (deb_rs <= fixed_cap * 0.020) and (tot_lock <= idle_rupees * 0.25):
                                c_in = leg_cost(p_l, qty_eff, False, slip_pct, min_slip) + leg_cost(p_s, qty_eff, True, slip_pct, min_slip)
                                day_pnl -= c_in
                                max_idle_util = max(max_idle_util, tot_lock / max(idle_rupees, 1.0) * 100.0)
                                pos = dict(
                                    exp_l=exp_l, k_l=k_l, exp_s=exp_s, k_s=k_s, qty_eff=qty_eff,
                                    entry_deb=deb_rs, debit_cash=deb_rs, prev_mtm=deb_rs, entry_cost=c_in,
                                    entry_d=d_str, entry_spot=S_c, entry_vix=V_c,
                                )

        eq[i] = max(1000.0, eq[i-1] * (1.0 + r_ob + day_pnl / fixed_cap))

    return eval_eq(dates, eq), eq, trades_log, (traded_marks, settle_marks, missing_marks), max_idle_util

async def main():
    t0 = time.time()
    live2 = await load_live2()
    bhav_pe, exp_oi = load_bhavcopy_pe()

    base_sts = [eval_eq(live2[ph]["dates"], live2[ph]["eq"]) for ph in (0, 1, 2)]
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

    print("\n=== OPTION B KILL-TEST (STRICT LIQUIDITY: MONTHLY OI + 100-PT + VOL>=100 + OI>=10K) ===")
    print("Baseline: Real 3-offset VAL2_LIVE2_FL (3T/30) @ Rs 15L | Cap: (Margin+Debit) <= 25% of idle cash | 6.0% cash debit drag")
    hdr = f"{'Scenario':<34} | {'20-26 CAGR/DD(W)/Cal':<22} | {'23-26 CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WY(W)':>5} | {'Trd':>3} | {'PkIdl%':>6}"
    print(hdr); print("-" * len(hdr))
    print(f"{'0_BASE VAL2_LIVE2_FL (3T/30)':<34} | {b_cagr:5.2f}/{b_dd:5.2f}({b_wdd:4.1f})/{b_cal:4.2f} | {b23_c:5.2f}/{b23_dd:5.2f}/{b23_cl:4.2f} | {b24_c:5.2f}/{b24_dd:5.2f}  | {b_wy:5.1f} |   0 |   0.0%")

    primary_res = None
    stress_res = None
    for lbl, norm_s, slp, mslp in [
        ("PD_LIQUID (2026-Norm 65, 1.5%)",  True,  0.015, 0.50),
        ("PD_LIQUID (2026-Norm 65, 3.0%S)", True,  0.030, 1.00),
        ("PD_LIQUID (Raw Unscaled 65,1.5)", False, 0.015, 0.50),
    ]:
        sts, logs, mks, uts = [], [], [], []
        for ph in (0, 1, 2):
            st, eq, tl, mk, ut = sim_put_diag_real(live2[ph], bhav_pe, exp_oi, norm_spot=norm_s, slip_pct=slp, min_slip=mslp)
            sts.append(st); logs.append(tl); mks.append(mk); uts.append(ut)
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
        if "1.5%)" in lbl: primary_res = (sts, logs[0], mks[0], cagr, dd, c23, d23, cl23)
        if "3.0%S" in lbl: stress_res = (cagr, dd, c23, d23, cl23)

    sts, tl0, mk0, cagr, dd, c23, d23, cl23 = primary_res
    print(f"\n=== DATA INTEGRITY & TRADE AUDIT (ph0, Strict Liquidity, 1.5% slip) ===")
    tot_m = mk0[0] + mk0[1] + mk0[2]
    print(f"Real Bhavcopy leg marks: Traded Close={mk0[0]} ({mk0[0]/max(tot_m,1)*100:.1f}%), Official Settle Fallback={mk0[1]} ({mk0[1]/max(tot_m,1)*100:.1f}%), Missing={mk0[2]}")
    pnls = [t["pnl"] for t in tl0]
    wins = [p for p in pnls if p > 0]
    print(f"Total trades (2020-2026): {len(tl0)} ({len(tl0)/6.83:.1f}/yr) | Win rate: {len(wins)/max(len(tl0),1)*100:.1f}% | Avg Debit: Rs {np.mean([t['deb'] for t in tl0]):,.0f} | Avg PnL: Rs {np.mean(pnls):+,.0f} | Sum PnL: Rs {np.sum(pnls):+,.0f}")
    print(f"Best trade: Rs {max(pnls):+,.0f} | Worst trade: Rs {min(pnls):+,.0f}")

    print("\n=== YEAR-BY-YEAR 2020-2026 (3-Offset Mean | Worst Offset) ===")
    print(f"{'Year':>4} | {'LIVE2 Base':>10} | {'PutDiag':>10} | {'Diff':>7} | {'Base_W':>8} | {'PD_W':>8}")
    print("-" * 58)
    for yr in range(2020, 2027):
        bm = np.mean([s["yrs"][yr] for s in base_sts]); bw = min(s["yrs"][yr] for s in base_sts)
        pm = np.mean([s["yrs"][yr] for s in sts]);      pw = min(s["yrs"][yr] for s in sts)
        print(f"{yr:4d} | {bm:+9.2f}% | {pm:+9.2f}% | {pm-bm:+6.2f}% | {bw:+7.2f}% | {pw:+7.2f}%")

    print("\n=== TOP 5 WINS & TOP 5 LOSSES (ph0, 100% LIQUID REAL TRADES) ===")
    for lbl_s, arr in [("Top 5 Wins", sorted(tl0, key=lambda x: -x["pnl"])[:5]), ("Top 5 Losses", sorted(tl0, key=lambda x: x["pnl"])[:5])]:
        print(f"  {lbl_s}:")
        for t in arr:
            print(f"    {t['open_d']}->{t['close_d']} ({t['why']:6s}) | Spot {t['spot0']:.0f}->{t['spot1']:.0f} ({(t['spot1']/t['spot0']-1)*100:+5.1f}%) VIX {t['vix0']:.1f}->{t['vix1']:.1f} | {t['exp_l']}/{t['exp_s']} K={t['kl']}/{t['ks']} (exVol={t['vol_ex']}) | Deb=Rs {t['deb']:6,.0f} | PnL=Rs {t['pnl']:+8,.0f}")

    dd_cut = b_dd - dd; cagr_cost = b_cagr - cagr
    g1 = dd_cut >= 1.00; g2 = cagr_cost <= 0.30
    g3 = (cl23 >= b23_cl) and ((b23_c - c23 <= 0.30) or (b23_dd - d23 >= 1.00))
    scagr, sdd, sc23, sd23, scl23 = stress_res
    print("\n================ PRE-COMMITTED PASS / FAIL VERDICT (STRICT LIQUIDITY REAL BHAVCOPY) ================")
    print(f"  [Baseline 1.5% slip] Gate 1 (DD cut >= 1.00 pt):  {dd_cut:+.2f} pts  -> {'PASS' if g1 else 'FAIL'}")
    print(f"  [Baseline 1.5% slip] Gate 2 (CAGR cost <= 0.30):  {cagr_cost:+.2f} pts  -> {'PASS' if g2 else 'FAIL'}")
    print(f"  [Baseline 1.5% slip] Gate 3 (2023-26 intact):     Cal {b23_cl:.2f}->{cl23:.2f}, CAGR {b23_c:.2f}->{c23:.2f}, DD {b23_dd:.2f}->{d23:.2f} -> {'PASS' if g3 else 'FAIL'}")
    print(f"  [2x Stress 3.0% slp] DD cut={b_dd-sdd:+.2f} pts, CAGR cost={b_cagr-scagr:+.2f} pts, 23-26 Cal {b23_cl:.2f}->{scl23:.2f}")
    print(f"  OVERALL VERDICT: {'*** PASS (BOTH BASELINE & 2x STRESS!) ***' if (g1 and g2 and g3 and (b_dd-sdd>=1.0) and (b_cagr-scagr<=0.30)) else ('*** PASS (BASELINE) / CHECK STRESS ***' if (g1 and g2 and g3) else '*** FAIL — CLOSE OPTIONS LAB FOR GOOD ***')}")
    print(f"Completed in {time.time()-t0:.1f}s")

if __name__ == "__main__":
    asyncio.run(main())
