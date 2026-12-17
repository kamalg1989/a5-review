#!/usr/bin/env python3
"""
Round 2 Derivatives Lab on Real 3-Offset VAL2_OB1_FL (Honest Rs 15L Floor, ZERO Gold):
  H6_FUT_HEDGE_50 / 80: Dynamic Tactical NIFTY Futures Beta-Hedge (ZERO theta decay, 0.04% round-trip cost!)
  H7_PUT_BACKSPREAD:    Zero-cost 1x2 Put Ratio Backspread (Sell 1x -2% Put, Buy 2x -5% Put, 45 DTE)
  H8_NEAR_PS_1_6:       Closer -1% / -6% Put Spread on warning (solves Midcap-vs-NIFTY basis risk!)
  S5_21D_SAFE_SPREAD:   Lower-churn 21-DTE 1.1s/2.5s Anti-Correlated Hedged Call/IC Overlay (2% max risk, pledged LIQUIDCASE only!)
  C4_FUT50 + S5_SAFE:   Combined Tactical Futures Hedge + Anti-Correlated 21-DTE Spreads
  C5_H8_PS + S5_SAFE:   Combined Near-ATM Basis Hedge + Anti-Correlated 21-DTE Spreads
"""
import datetime as dt, math, sys, time
import numpy as np
sys.path.insert(0, "/root/a5lab/options_lab")
import run_options_lab as ol

def sim_r2(ser, mode="none", skew_put=0.35, slip_pct=0.02, wk_mult=1.05):
    T = ser["T"]; dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    nO, nH, nL, nC = ser["nO"], ser["nH"], ser["nL"], ser["nC"]
    vO, vH, vL, vC = ser["vO"], ser["vH"], ser["vL"], ser["vC"]
    b200, b50, n_sma50, v_low20 = ser["b200"], ser["b50"], ser["n_sma50"], ser["v_low20"]

    eq = np.zeros(T, dtype=np.float64); eq[0] = ob_eq[0]
    positions = []
    fut_short_notional = 0.0  # rupees short NIFTY futures (carried overnight from prev close)
    n_trades = 0

    def val_pos(pos, S, vix_v, today):
        dte = (pos["exp"] - today).days
        return sum(sgn * ol.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult) * qty for K, ic, sgn, qty in pos["legs"])

    def close_pos(pos, S, vix_v, today):
        dte = (pos["exp"] - today).days
        val = 0.0; cost = 0.0
        for K, ic, sgn, qty in pos["legs"]:
            p = ol.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult)
            val += sgn * p * qty
            if dte > 0:
                cost += ol.leg_cost(p, qty, is_sell=(sgn > 0), slip_pct=slip_pct)
            elif sgn > 0 and p > 0:
                cost += p * qty * 0.00125
        return val - cost

    def open_pos(legs, S, vix_v, today, exp_date, tag, max_loss=0.0):
        nonlocal n_trades
        dte = (exp_date - today).days
        init_val = 0.0; cost = 0.0
        for K, ic, sgn, qty in legs:
            p = ol.opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult)
            init_val += sgn * p * qty
            cost += ol.leg_cost(p, qty, is_sell=(sgn < 0), slip_pct=slip_pct)
        n_trades += 1
        return dict(legs=legs, exp=exp_date, entry_val=init_val, prev_mtm=init_val,
                    entry_cost=cost, tag=tag, max_loss=max_loss)

    for i in range(1, T):
        d = dates[i]
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        cur_eq = eq[i-1] * (1.0 + r_ob)
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        pledged_margin = cur_eq * idle_frac * 0.85
        inv_rupees = cur_eq * inv_frac
        S_o, S_h, S_l, S_c = nO[i], nH[i], nL[i], nC[i]
        V_h, V_c = vH[i], vC[i]
        day_pnl = 0.0

        # 1. Tactical NIFTY Futures Short Hedge P&L (strictly causal: position set at i-1 close!)
        if fut_short_notional > 0:
            r_nifty = nC[i] / nC[i-1] - 1.0
            # Short futures profits when NIFTY falls, plus ~6%/yr futures carry (cost of carry ~0.015%/day against short? No, futures trade at ~+6% annualized premium so short futures EARNS the ~6% risk-free carry, offset slightly by dividend ~1.2% -> +4.8%/yr! Be conservative: assume 0% carry!)
            day_pnl += -fut_short_notional * r_nifty

        # 2. Mark & close option positions
        keep = []
        for pos in positions:
            dte = (pos["exp"] - d).days
            cur_mtm = val_pos(pos, S_c, V_c, d)
            do_close = (dte <= 0)
            if not do_close:
                if pos["tag"] == "H7_BACKSPREAD":
                    if dte <= 10 or (V_c >= 24.0 and cur_mtm > pos["entry_val"] + 0.015 * cur_eq):
                        do_close = True
                elif pos["tag"] == "H8_NEAR_PS":
                    if (pos["max_loss"] > 0 and cur_mtm >= pos["max_loss"] * 0.65) or dte <= 5:
                        do_close = True
                elif pos["tag"] == "SELL_21D":
                    credit = -pos["entry_val"]
                    if credit > 0:
                        worst_mtm = min(val_pos(pos, S_l, V_h, d), val_pos(pos, S_h, V_h, d), cur_mtm)
                        if (worst_mtm - pos["entry_val"]) <= -1.5 * credit:
                            stop_mtm = max(pos["entry_val"] - pos["max_loss"], pos["entry_val"] - 1.65 * credit)
                            day_pnl += (stop_mtm - pos["prev_mtm"]) - sum(ol.leg_cost(max(5.0, abs(stop_mtm)/max(q,1)), q, sgn>0, slip_pct=slip_pct) for _,_,sgn,q in pos["legs"]) * 0.5
                            continue
                        elif (cur_mtm - pos["entry_val"]) >= 0.55 * credit or dte <= 4:
                            do_close = True
            if do_close:
                day_pnl += (close_pos(pos, S_c, V_c, d) - pos["prev_mtm"])
            else:
                day_pnl += (cur_mtm - pos["prev_mtm"])
                pos["prev_mtm"] = cur_mtm
                keep.append(pos)
        positions = keep

        # 3. Update Tactical Futures Hedge target at today's close (for tomorrow!)
        if mode in ("H6_FUT_HEDGE_50", "H6_FUT_HEDGE_80", "H6_FUT_B50_CRASH", "C4_FUT50_PLUS_S5"):
            beta_frac = 0.80 if mode == "H6_FUT_HEDGE_80" else 0.50
            if mode == "H6_FUT_B50_CRASH":
                # Only hedge when market breadth deteriorates sharply (B50 < 40 OR NIFTY < SMA50 and B50 < 50)
                want_hedge = (inv_frac >= 0.35) and ((b50[i] < 40.0) or (np.isfinite(n_sma50[i]) and S_c < n_sma50[i] and b50[i] < 50.0))
                beta_frac = 0.75
            else:
                want_hedge = (inv_frac >= 0.35) and (np.isfinite(n_sma50[i]) and S_c < n_sma50[i])
            # Cap futures notional by available pledged LIQUIDCASE margin (13% NIFTY futures SPAN margin -> max 5x margin, safely capped at 3x!)
            max_notional_marg = pledged_margin * 3.0
            target_fut = min(inv_rupees * beta_frac, max_notional_marg) if want_hedge else 0.0
            # Only rebalance futures if change > 25% of target or state flips (avoid daily tiny churn!)
            if (target_fut == 0 and fut_short_notional > 0) or (target_fut > 0 and fut_short_notional == 0) or abs(target_fut - fut_short_notional) > 0.35 * max(target_fut, fut_short_notional, 1.0):
                delta = abs(target_fut - fut_short_notional)
                # Realistic NIFTY futures cost: 0.035% per side (0.07% under 2x stress!)
                fut_cost_rate = 0.00035 * (slip_pct / 0.02)
                day_pnl -= delta * fut_cost_rate + (20.0 if delta > 0 else 0.0)
                fut_short_notional = target_fut
                if delta > 0: n_trades += 1

        # 4. Option entries at close
        st = 50.0
        has_h = any(p["tag"].startswith("H") for p in positions)
        has_s = any(p["tag"].startswith("SELL_") for p in positions)

        if mode == "H7_PUT_BACKSPREAD" and not has_h and inv_frac >= 0.45 and V_c < 18.0:
            exp_d = d + dt.timedelta(days=45)
            qty = max(25, round((inv_rupees / S_c) / 25.0) * 25)
            K1 = ol.round_strike(S_c * 0.98, st); K2 = ol.round_strike(S_c * 0.94, st)
            # Sell 1x -2% Put, Buy 2x -6% Put (nearly zero cost, explodes in crashes!)
            legs = [(K1, False, -1, qty), (K2, False, +1, qty * 2)]
            pos = open_pos(legs, S_c, V_c, d, exp_d, "H7_BACKSPREAD")
            day_pnl -= pos["entry_cost"]
            positions.append(pos)

        if mode in ("H8_NEAR_PS_1_6", "C5_H8_PLUS_S5") and not has_h:
            warn = (inv_frac >= 0.45) and ((b50[i] < 45.0) or (np.isfinite(n_sma50[i]) and S_c < n_sma50[i]) or (np.isfinite(v_low20[i]) and v_low20[i] > 0 and V_c > v_low20[i] * 1.18))
            if warn:
                exp_d = d + dt.timedelta(days=28)
                qty = max(25, round((inv_rupees / S_c) / 25.0) * 25)
                K1 = ol.round_strike(S_c * 0.99, st); K2 = ol.round_strike(S_c * 0.94, st)
                pos = open_pos([(K1, False, +1, qty), (K2, False, -1, qty)], S_c, V_c, d, exp_d, "H8_NEAR_PS", max_loss=(K1-K2)*qty)
                day_pnl -= pos["entry_cost"]
                positions.append(pos)

        if mode in ("S5_21D_SAFE_SPREAD", "C4_FUT50_PLUS_S5", "C5_H8_PLUS_S5") and not has_s and pledged_margin >= 120_000.0:
            dte_m = 21
            exp_d = d + dt.timedelta(days=dte_m)
            sig_m = (max(10.0, V_c) / 100.0) * math.sqrt(dte_m / 365.0)
            call_only = (inv_frac >= 0.45 or b200[i] >= 55.0)
            Kc_s = ol.round_strike(S_c * (1.0 + 1.15 * sig_m), st)
            Kc_w = max(Kc_s + st, ol.round_strike(S_c * (1.0 + 2.40 * sig_m), st))
            Kp_s = ol.round_strike(S_c * (1.0 - 1.15 * sig_m), st)
            Kp_w = min(Kp_s - st, ol.round_strike(S_c * (1.0 - 2.40 * sig_m), st))
            width = max(Kc_w - Kc_s, Kp_s - Kp_w)
            max_qty_risk = (cur_eq * 0.020) / max(width, 50.0)
            max_qty_marg = (pledged_margin * 0.55) / max(width + 0.03 * S_c, 100.0)
            qty = int(min(max_qty_risk, max_qty_marg) // 25) * 25
            if qty >= 25:
                if call_only:
                    legs = [(Kc_s, True, -1, qty), (Kc_w, True, +1, qty)]; ml = (Kc_w - Kc_s) * qty
                else:
                    legs = [(Kc_s, True, -1, qty), (Kc_w, True, +1, qty), (Kp_s, False, -1, qty), (Kp_w, False, +1, qty)]; ml = width * qty
                pos = open_pos(legs, S_c, V_c, d, exp_d, "SELL_21D", max_loss=ml)
                if -pos["entry_val"] > pos["entry_cost"] * 2.0:
                    day_pnl -= pos["entry_cost"]
                    positions.append(pos)

        eq[i] = max(1000.0, cur_eq + day_pnl)
    return ol.eval_eq(dates, eq), eq, n_trades

MODES = [
    ("0_BASE_OB1_FL (No Hedge)", "none"),
    ("H6_FUT_HEDGE_50 (NIFTY<50)", "H6_FUT_HEDGE_50"),
    ("H6_FUT_HEDGE_80 (NIFTY<50)", "H6_FUT_HEDGE_80"),
    ("H6_FUT_B50_CRASH (B50<40)", "H6_FUT_B50_CRASH"),
    ("H7_PUT_BACKSPREAD (1x2)", "H7_PUT_BACKSPREAD"),
    ("H8_NEAR_PS_1_6 (-1/-6%)", "H8_NEAR_PS_1_6"),
    ("S5_21D_SAFE_SPREAD (2%R)", "S5_21D_SAFE_SPREAD"),
    ("C4_FUT50 + S5_SAFE", "C4_FUT50_PLUS_S5"),
    ("C5_H8_PS + S5_SAFE", "C5_H8_PLUS_S5"),
]

for title, sk, sl, wm in [("BASELINE MODEL", 0.35, 0.02, 1.05), ("PESSIMISTIC 2x STRESS", 0.55, 0.04, 1.12)]:
    print(f"\n=== ROUND 2 DERIVATIVES LAB — {title} (3-Offset Mean on Real VAL2_OB1_FL, ZERO Gold) ===", flush=True)
    hdr = f"{'Strategy':<28} | {'12+ CAGR/DD(W)/Cal':<22} | {'ISCal':>5} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WDay':>6} | {'WY':>5} | {'Trd':>4}"
    print(hdr, flush=True); print("-" * len(hdr), flush=True)
    eq0s = {}
    for label, m in MODES:
        sts, trds = [], []
        for ph in (0, 1, 2):
            st, eq, nt = sim_r2(ol.SERIES[ph], mode=m, skew_put=sk, slip_pct=sl, wk_mult=wm)
            sts.append(st); trds.append(nt)
            if ph == 0: eq0s[label] = eq
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts); wy = min(s["wy"] for s in sts)
        print(f"{label:<28} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {avg(lambda s: s['wday']):+6.2f} | {wy:5.1f} | {int(np.mean(trds)):4d}", flush=True)
    if title == "BASELINE MODEL":
        dates0 = ol.SERIES[0]["dates"]
        EPISODES = [("Nov16 Demonet", dt.date(2016,10,28), dt.date(2016,11,22)), ("Feb18 Budget ", dt.date(2018,1,22), dt.date(2018,2,7)), ("Late18 IL&FS ", dt.date(2018,8,27), dt.date(2018,12,11)), ("Mar20 COVID  ", dt.date(2020,2,18), dt.date(2020,3,25)), ("Jun24 Elect  ", dt.date(2024,5,31), dt.date(2024,6,5)), ("24-25 Corr   ", dt.date(2024,10,15), dt.date(2025,4,8))]
        print("\n=== ROUND 2 CRASH-EPISODE AUDIT (ph0) ===", flush=True)
        print(f"{'Strategy':<28} | " + " | ".join(f"{e[0]:>13}" for e in EPISODES), flush=True)
        print("-" * 124, flush=True)
        for label, _ in MODES:
            eq = eq0s[label]; vals = []
            for _, d0, d1 in EPISODES:
                idx = [i for i, d in enumerate(dates0) if d0 <= d <= d1]
                sub = eq[idx]; pk = np.maximum.accumulate(sub)
                vals.append(f"{float(np.min(sub/pk - 1.0))*100:+12.2f}%")
            print(f"{label:<28} | " + " | ".join(vals), flush=True)
