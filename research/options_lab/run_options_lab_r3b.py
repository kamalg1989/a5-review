#!/usr/bin/env python3
"""
Round 3B — Dynamic Futures + Options Combinations (Hard Overnight Option Caps, Pledged LIQUIDCASE Only)
Built on opt_data_v2.json (6x-fixed Rs 15L book, live-calibrated NSE skew & carry).
Strict Rule: EVERY overnight futures position carries a hard OTM protective option (Call cap on shorts, Put floor on longs).
"""
import datetime as dt, math, sys, time
import numpy as np
sys.path.insert(0, "/root/a5lab/options_lab")
import run_options_lab_r3a as r3a

t0 = time.time()

def fut_cost(notional, is_sell, fut_slip=0.0003):
    # SEBI 2024+ Futures STT = 0.02% on sell, NSE/SEBI/GST/stamp ~0.004%, Dhan Rs 20
    stt = 0.0002 if is_sell else 0.0
    return 20.0 + notional * (fut_slip + stt + 0.00004)

def sim_r3b(ser, mode="none", skew_put=0.42, skew_call=0.22, opt_slip=0.015, fut_slip=0.0003, base_carry=0.045):
    T = ser["T"]; dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    nH, nL, nC = ser["nH"], ser["nL"], ser["nC"]
    vH, vC = ser["vH"], ser["vC"]
    b200, b50 = ser["b200"], ser["b50"]
    n_sma50, n_sma20 = ser["n_sma50"], ser["n_sma20"]
    b50_chg5 = ser["b50_chg5"]

    eq = np.zeros(T, dtype=np.float64); eq[0] = ob_eq[0]
    fut_notional = 0.0  # signed rupees: >0 long NIFTY fut, <0 short NIFTY fut (set at prev close)
    positions = []      # option legs: (K, is_call, sgn, qty, exp_d)
    n_trades = 0

    def val_pos(pos, S, vix_v, today):
        val = 0.0
        for K, ic, sgn, qty, exp_d in pos["legs"]:
            dte = max(0, (exp_d - today).days)
            val += sgn * r3a.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, skew_call=skew_call) * qty
        return val

    def close_pos(pos, S, vix_v, today):
        val = 0.0; cost = 0.0
        for K, ic, sgn, qty, exp_d in pos["legs"]:
            dte = max(0, (exp_d - today).days)
            p = r3a.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, skew_call=skew_call)
            val += sgn * p * qty
            if dte > 0:
                cost += r3a.leg_cost(p, qty, is_sell=(sgn > 0), slip_pct=opt_slip)
            elif sgn > 0 and p > 0:
                cost += p * qty * 0.00125
        return val - cost

    def open_pos(legs, S, vix_v, today, tag, max_loss=0.0):
        nonlocal n_trades
        init_val = 0.0; cost = 0.0
        for K, ic, sgn, qty, exp_d in legs:
            dte = max(0, (exp_d - today).days)
            p = r3a.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, skew_call=skew_call)
            init_val += sgn * p * qty
            cost += r3a.leg_cost(p, qty, is_sell=(sgn < 0), slip_pct=opt_slip)
        n_trades += 1
        return dict(legs=legs, min_exp=min(x[4] for x in legs), entry_val=init_val,
                    prev_mtm=init_val, entry_cost=cost, tag=tag, max_loss=max_loss)

    for i in range(1, T):
        d = dates[i]
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        cur_eq = eq[i-1] * (1.0 + r_ob)
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        pledged_margin = cur_eq * idle_frac * 0.85
        inv_rupees = cur_eq * inv_frac
        S_h, S_l, S_c = nH[i], nL[i], nC[i]
        V_h, V_c = vH[i], vC[i]
        day_pnl = 0.0

        # 1. Existing Futures MTM + honest carry
        if fut_notional != 0.0:
            r_n = nC[i] / nC[i-1] - 1.0
            # Realistic carry: short fut EARNS carry in normal markets (VIX<25), long fut PAYS carry!
            # In panic (VIX>=25), futures slip near spot -> 0% carry for shorts, still pay 2% for longs
            carry_rate = base_carry if (V_c < 25.0 or fut_notional > 0) else 0.0
            daily_carry = (carry_rate / 252.0) * (-fut_notional)  # short (<0) earns +, long (>0) pays -
            day_pnl += fut_notional * r_n + daily_carry

        # 2. Mark & close option hedges
        keep = []
        for pos in positions:
            min_dte = (pos["min_exp"] - d).days
            cur_mtm = val_pos(pos, S_c, V_c, d)
            do_close = (min_dte <= 2)
            tag = pos["tag"]
            if not do_close:
                if tag == "CAP_SHORT_FUT" and fut_notional >= 0:
                    do_close = True
                elif tag == "FLOOR_LONG_FUT" and fut_notional <= 0:
                    do_close = True
                elif tag == "OB_CALL_SPREAD":
                    credit = -pos["entry_val"]
                    if credit > 0 and ((cur_mtm - pos["entry_val"]) >= 0.65 * credit or (min(val_pos(pos, S_h, V_h, d), cur_mtm) - pos["entry_val"]) <= -1.6 * credit):
                        do_close = True
                elif tag == "SYNTH_COLLAR":
                    if b50[i] >= 55.0 or min_dte <= 4:
                        do_close = True
            if do_close:
                day_pnl += (close_pos(pos, S_c, V_c, d) - pos["prev_mtm"])
            else:
                day_pnl += (cur_mtm - pos["prev_mtm"])
                pos["prev_mtm"] = cur_mtm
                keep.append(pos)
        positions = keep

        # 3. Determine target futures position at close (strictly causal!)
        target_fut = 0.0
        st = 50.0
        lot = 25

        # Defensive breadth-collapse signal
        b_down = (inv_frac >= 0.42) and (
            (b50[i] < 42.0) or
            (np.isfinite(b50_chg5[i]) and b50_chg5[i] <= -15.0 and b50[i] < 58.0)
        )
        # Offensive calm-uptrend signal when A5 is light on equities
        n_up = np.isfinite(n_sma50[i]) and np.isfinite(n_sma20[i]) and (S_c > n_sma50[i]) and (S_c > n_sma20[i]) and (b50[i] >= 48.0) and (V_c < 20.0)

        if mode in ("B1_FUT_B50_MARRIED_CALL", "B2_FUT_B50_COLLAR", "B4_FUT_DUAL_REGIME", "B5_OB_CALL_PLUS_FUT", "B7_B1_ZERO_CARRY"):
            if b_down:
                # Hedge 0.80x of invested equity (capped by pledged LIQUIDCASE margin at 14% SPAN!)
                max_fut_m = pledged_margin / 0.14
                target_fut = -min(inv_rupees * 0.80, max_fut_m)

        if mode in ("B3_FUT_LONG_IDLE", "B4_FUT_DUAL_REGIME"):
            if (target_fut == 0.0) and n_up and (inv_frac < 0.55):
                # Deploy 0.45x of idle cash into Married-Put Long NIFTY Futures (strict hard -3.5% put floor!)
                max_fut_m = pledged_margin / 0.14
                target_fut = min(cur_eq * idle_frac * 0.50, max_fut_m * 0.60)

        # Hysteresis to prevent daily micro-churn: only rebalance futures if change > 25% of target or sign flip!
        need_rebal = False
        if (target_fut == 0.0) != (fut_notional == 0.0):
            need_rebal = True
        elif (target_fut * fut_notional) < 0:
            need_rebal = True
        elif target_fut != 0.0 and abs(target_fut - fut_notional) / max(abs(fut_notional), 1.0) > 0.30:
            need_rebal = True

        if need_rebal:
            delta = target_fut - fut_notional
            day_pnl -= fut_cost(abs(delta), is_sell=(delta < 0), fut_slip=fut_slip)
            n_trades += 1
            fut_notional = target_fut

        # 4. Pair EVERY open futures position with a hard overnight protective option!
        has_cap = any(p["tag"] == "CAP_SHORT_FUT" for p in positions)
        has_floor = any(p["tag"] == "FLOOR_LONG_FUT" for p in positions)

        if fut_notional < -100_000.0 and not has_cap:
            qty = max(lot, round((abs(fut_notional) / S_c) / lot) * lot)
            exp_d = d + dt.timedelta(days=28)
            Kc = r3a.round_strike(S_c * 1.035, st)  # Hard +3.5% upside cap!
            if mode == "B2_FUT_B50_COLLAR":
                Kp = r3a.round_strike(S_c * 0.935, st)  # Finance cap by selling -6.5% Put (caps crash profit at -6.5%, cuts cost!)
                legs = [(Kc, True, +1, qty, exp_d), (Kp, False, -1, qty, exp_d)]
            else:
                legs = [(Kc, True, +1, qty, exp_d)]
            pos = open_pos(legs, S_c, V_c, d, "CAP_SHORT_FUT")
            day_pnl -= pos["entry_cost"]
            positions.append(pos)

        if fut_notional > 100_000.0 and not has_floor:
            qty = max(lot, round((abs(fut_notional) / S_c) / lot) * lot)
            exp_d = d + dt.timedelta(days=28)
            Kp = r3a.round_strike(S_c * 0.965, st)  # Hard -3.5% downside floor!
            legs = [(Kp, False, +1, qty, exp_d)]
            pos = open_pos(legs, S_c, V_c, d, "FLOOR_LONG_FUT")
            day_pnl -= pos["entry_cost"]
            positions.append(pos)

        # B5: Sell OTM Call Spreads when breadth is frothy (B50 >= 70 & inv_frac >= 0.50) and not hedged!
        if mode == "B5_OB_CALL_PLUS_FUT" and fut_notional == 0.0 and not any(p["tag"] == "OB_CALL_SPREAD" for p in positions):
            if inv_frac >= 0.50 and b50[i] >= 68.0 and pledged_margin >= 150_000.0:
                exp_d = d + dt.timedelta(days=14)
                sig_m = (max(10.0, V_c) / 100.0) * math.sqrt(14.0 / 365.0)
                Kc_s = r3a.round_strike(S_c * (1.0 + 1.05 * sig_m), st)
                Kc_w = max(Kc_s + st, r3a.round_strike(S_c * (1.0 + 2.30 * sig_m), st))
                w = Kc_w - Kc_s
                qty = int(min((cur_eq * 0.025)/w, (pledged_margin * 0.50)/(w + 0.03*S_c)) // lot) * lot
                if qty >= lot:
                    pos = open_pos([(Kc_s, True, -1, qty, exp_d), (Kc_w, True, +1, qty, exp_d)], S_c, V_c, d, "OB_CALL_SPREAD", max_loss=w*qty)
                    if -pos["entry_val"] > pos["entry_cost"] * 2.0:
                        day_pnl -= pos["entry_cost"]
                        positions.append(pos)

        # B6: Synthetic Fractional Option Hedge (Buy -1% Put, Sell -6% Put, Sell +2.5% Call, Buy +5.5% Call = 100% defined risk, zero-cost-ish collar!)
        if mode == "B6_SYNTH_COLLAR_B50" and b_down and not any(p["tag"] == "SYNTH_COLLAR" for p in positions):
            exp_d = d + dt.timedelta(days=28)
            qty = max(lot, round((inv_rupees * 0.85 / S_c) / lot) * lot)
            Kp1 = r3a.round_strike(S_c * 0.99, st); Kp2 = r3a.round_strike(S_c * 0.93, st)
            Kc1 = r3a.round_strike(S_c * 1.025, st); Kc2 = r3a.round_strike(S_c * 1.055, st)
            w_c = Kc2 - Kc1
            if pledged_margin >= qty * (w_c + 0.03 * S_c):
                legs = [(Kp1, False, +1, qty, exp_d), (Kp2, False, -1, qty, exp_d),
                        (Kc1, True, -1, qty, exp_d), (Kc2, True, +1, qty, exp_d)]
                pos = open_pos(legs, S_c, V_c, d, "SYNTH_COLLAR", max_loss=w_c*qty)
                day_pnl -= pos["entry_cost"]
                positions.append(pos)

        eq[i] = max(1000.0, cur_eq + day_pnl)
    return r3a.eval_eq(dates, eq), eq, n_trades

MODES = [
    ("0_BASE_OB1_FL (15L Honest)", "none", 0.045),
    ("B1_FUT_B50 + Hard +3.5% C",  "B1_FUT_B50_MARRIED_CALL", 0.045),
    ("B7_B1_ZERO_CARRY (0% Crry)", "B7_B1_ZERO_CARRY", 0.000),
    ("B2_FUT_B50 + Collar",        "B2_FUT_B50_COLLAR", 0.045),
    ("B3_FUT_LONG_IDLE + -3.5%P",  "B3_FUT_LONG_IDLE", 0.045),
    ("B4_FUT_DUAL_REGIME (B1+B3)", "B4_FUT_DUAL_REGIME", 0.045),
    ("B5_OB_CALLS + B1_FUT",       "B5_OB_CALL_PLUS_FUT", 0.045),
    ("B6_SYNTH_COLLAR_B50 (Opt)",  "B6_SYNTH_COLLAR_B50", 0.045),
]

for title, skp, skc, osl, fsl, c_mult in [
    ("BASELINE LIVE-CALIBRATED (Carry 4.5%, Opt 1.5%, Fut 3bps)", 0.42, 0.22, 0.015, 0.0003, 1.0),
    ("PESSIMISTIC STRESS (Carry 0%, Opt 3.5%, Fut 6bps)",         0.60, 0.35, 0.035, 0.0006, 0.0),
]:
    print(f"\n=== ROUND 3B DYNAMIC FUTURES + OPTIONS — {title} ===", flush=True)
    hdr = f"{'Strategy':<28} | {'12+ CAGR/DD(W)/Cal':<22} | {'ISCal':>5} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WDay':>6} | {'WY':>5} | {'Trd':>4}"
    print(hdr, flush=True); print("-" * len(hdr), flush=True)
    eq0s = {}
    for label, m, c_base in MODES:
        sts, trds = [], []
        for ph in (0, 1, 2):
            st, eq, nt = sim_r3b(r3a.SERIES[ph], mode=m, skew_put=skp, skew_call=skc, opt_slip=osl, fut_slip=fsl, base_carry=c_base*c_mult)
            sts.append(st); trds.append(nt)
            if ph == 0: eq0s[label] = eq
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts); wy = min(s["wy"] for s in sts)
        print(f"{label:<28} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {avg(lambda s: s['wday']):+6.2f} | {wy:5.1f} | {int(np.mean(trds)):4d}", flush=True)
    if "BASELINE" in title:
        dates0 = r3a.SERIES[0]["dates"]
        EPS = [("Nov16 Demonet", dt.date(2016,10,28), dt.date(2016,11,22)),
               ("Feb18 Budget ", dt.date(2018,1,22),  dt.date(2018,2,7)),
               ("Late18 IL&FS ", dt.date(2018,8,27),  dt.date(2018,12,11)),
               ("Mar20 COVID  ", dt.date(2020,2,18),  dt.date(2020,3,25)),
               ("Jun24 Elect  ", dt.date(2024,5,31),  dt.date(2024,6,5)),
               ("24-25 Corr   ", dt.date(2024,10,15), dt.date(2025,4,8))]
        print("\n=== ROUND 3B CRASH-EPISODE AUDIT (ph0) ===", flush=True)
        print(f"{'Strategy':<28} | " + " | ".join(f"{e[0]:>13}" for e in EPS), flush=True)
        print("-" * 124, flush=True)
        for label, _, _ in MODES:
            eq = eq0s[label]; vals = []
            for _, d0, d1 in EPS:
                idx = [i for i, d in enumerate(dates0) if d0 <= d <= d1]
                sub = eq[idx]; pk = np.maximum.accumulate(sub)
                vals.append(f"{float(np.min(sub/pk - 1.0))*100:+12.2f}%")
            print(f"{label:<28} | " + " | ".join(vals), flush=True)

print(f"\nCompleted Round 3B in {time.time()-t0:.1f}s!", flush=True)
