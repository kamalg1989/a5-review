#!/usr/bin/env python3
"""
Realistic NSE NIFTY Options Hedging & Pledged-LIQUIDCASE Collateral Overlay Lab
on top of real 3-offset VAL2_OB1_FL daily equity & idle cash curves (2012-2026, honest Rs 15L floor, ZERO Gold).

Pricing: Black-Scholes with real daily ^NSEI OHLC + real daily ^INDIAVIX OHLC + empirical NSE put/call volatility skew,
SEBI post-2024 option STT (0.10% sell) + NSE charges (0.035%) + Dhan Rs 20/order brokerage + generous 2% bid-ask slippage
(4% + heavy skew under Pessimistic Stress). Strict pledged-LIQUIDCASE-only collateral (0.85x idle cash).
"""
import datetime as dt, json, math, time
import numpy as np

t0 = time.time()
raw = json.load(open("/root/a5lab/options_lab/opt_data.json"))
nsei_map, vix_map = raw["nsei"], raw["vix"]
b200_map, b50_map = raw["b200"], raw["b50"]
ob1_fl = raw["ob1_fl"]

# Fast normal CDF using erf
SQRT2 = math.sqrt(2.0)
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / SQRT2))

def bs_price(S, K, T, r, sigma, is_call):
    if T <= 1e-6 or sigma <= 1e-6:
        return max(0.0, S - K) if is_call else max(0.0, K - S)
    sqT = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqT)
    d2 = d1 - sigma * sqT
    if is_call:
        return max(0.0, S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2))
    else:
        return max(0.0, K * math.exp(-r * T) * norm_cdf(-d2) - S * norm_cdf(-d1))

def skewed_iv(S, K, T, vix_pct, is_call, skew_put=0.35, wk_mult=1.05):
    atm = max(8.0, min(95.0, vix_pct)) / 100.0
    if T < 10.0 / 365.0:
        atm *= wk_mult
    m = math.log(max(K, 1.0) / max(S, 1.0))
    den = math.sqrt(max(T, 0.025))
    if m < 0:
        # Realistic NSE put skew (OTM puts pricier, especially in high-VIX regimes)
        iv = atm * (1.0 + skew_put * abs(m) / den)
    else:
        iv = atm * (1.0 + 0.08 * abs(m) / den)
    return max(0.07, min(1.50, iv))

def opt_px(S, K, dte_cal, vix_pct, is_call, skew_put=0.35, wk_mult=1.05):
    T = max(0.0, dte_cal) / 365.0
    iv = skewed_iv(S, K, T, vix_pct, is_call, skew_put=skew_put, wk_mult=wk_mult)
    return bs_price(S, K, T, 0.065, iv, is_call)

def leg_cost(prem_pts, qty, is_sell, slip_pct=0.02, min_slip_pts=0.50):
    # Slippage + Dhan brokerage (Rs 20/order) + SEBI 2024+ STT (0.10% on sell prem) + NSE/GST (0.04%)
    slip = max(prem_pts * slip_pct, min_slip_pts) * qty
    notional_prem = prem_pts * qty
    charges = 20.0 + notional_prem * (0.0014 if is_sell else 0.0004)
    return slip + charges

def round_strike(S, step=50.0):
    return round(S / step) * step

def strike_step(S):
    return 50.0 if S >= 10000 else 50.0

# Build aligned trading-day series for each offset ph in (0, 1, 2)
def build_series(ph):
    ob = ob1_fl[str(ph)]
    dates, eq, inv, nO, nH, nL, nC, vO, vH, vL, vC, b200, b50 = [], [], [], [], [], [], [], [], [], [], [], [], []
    last_n = [4800.0]*4; last_v = [24.0]*4
    for d, e, iv_val in zip(ob["dates"], ob["eq"], ob["inv"]):
        if d < "2011-12-20": continue
        if d in nsei_map: last_n = nsei_map[d]
        if d in vix_map: last_v = vix_map[d]
        dates.append(dt.date.fromisoformat(d))
        eq.append(e); inv.append(iv_val)
        nO.append(last_n[0]); nH.append(last_n[1]); nL.append(last_n[2]); nC.append(last_n[3])
        vO.append(last_v[0]); vH.append(last_v[1]); vL.append(last_v[2]); vC.append(last_v[3])
        b200.append(b200_map.get(d, 50.0)); b50.append(b50_map.get(d, 50.0))
    T = len(dates)
    nC_a = np.array(nC); vC_a = np.array(vC)
    n_sma50 = np.full(T, np.nan)
    v_low20 = np.full(T, np.nan)
    for i in range(49, T): n_sma50[i] = float(np.mean(nC_a[i-49:i+1]))
    for i in range(19, T): v_low20[i] = float(np.min(vC_a[i-19:i+1]))
    return dict(
        T=T, dates=dates, eq=np.array(eq), inv=np.array(inv),
        nO=np.array(nO), nH=np.array(nH), nL=np.array(nL), nC=nC_a,
        vO=np.array(vO), vH=np.array(vH), vL=np.array(vL), vC=vC_a,
        b200=np.array(b200), b50=np.array(b50), n_sma50=n_sma50, v_low20=v_low20
    )

SERIES = {ph: build_series(ph) for ph in (0, 1, 2)}

def eval_eq(dates, eq):
    def seg(d0, d1):
        idx = [i for i, d in enumerate(dates) if d0 <= d <= d1]
        if len(idx) < 20: return dict(cagr=0.0, dd=0.0, cal=0.0)
        s = eq[idx]
        yrs = (dates[idx[-1]] - dates[idx[0]]).days / 365.25
        cagr = ((s[-1] / s[0]) ** (1.0 / yrs) - 1.0) * 100.0
        pk = np.maximum.accumulate(s)
        dd = float(np.max(1.0 - s / pk)) * 100.0
        return dict(cagr=cagr, dd=dd, cal=cagr / max(dd, 0.01))
    a12 = seg(dt.date(2012, 1, 1), dates[-1])
    is_ = seg(dt.date(2012, 1, 1), dt.date(2018, 12, 31))
    oos = seg(dt.date(2019, 1, 1), dates[-1])
    l2y = seg(dt.date(2024, 1, 1), dates[-1])
    # Calendar years & worst day/month
    idx12 = [i for i, d in enumerate(dates) if d >= dt.date(2012, 1, 1)]
    s12 = eq[idx12]; d12 = [dates[i] for i in idx12]
    drets = s12[1:] / s12[:-1] - 1.0
    wday = float(np.min(drets)) * 100.0
    yrs = {}
    for yr in range(2012, 2027):
        yi = [k for k, d in enumerate(d12) if d.year == yr]
        if len(yi) >= 10:
            p0 = s12[yi[0] - 1] if yi[0] > 0 else s12[yi[0]]
            yrs[yr] = (s12[yi[-1]] / p0 - 1.0) * 100.0
    wy = min(yrs.values()) if yrs else 0.0
    return dict(a12=a12, IS=is_, OOS=oos, L2y=l2y, wday=wday, wy=wy, yrs=yrs)

# Simulate an options overlay strictly on top of VAL2_OB1_FL daily returns (compounding together!)
def sim_overlay(ser, mode="none", skew_put=0.35, slip_pct=0.02, wk_mult=1.05):
    T = ser["T"]; dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    nO, nH, nL, nC = ser["nO"], ser["nH"], ser["nL"], ser["nC"]
    vO, vH, vL, vC = ser["vO"], ser["vH"], ser["vL"], ser["vC"]
    b200, b50, n_sma50, v_low20 = ser["b200"], ser["b50"], ser["n_sma50"], ser["v_low20"]

    # Combined portfolio equity starts at ob_eq[0]; overlay P&L adds/subtracts to portfolio equity
    # Base OB1 daily return r_ob[i] applies to portfolio equity; overlay cash P&L accrues on top!
    eq = np.zeros(T, dtype=np.float64)
    eq[0] = ob_eq[0]
    overlay_pnl_daily = np.zeros(T, dtype=np.float64)
    n_trades = 0

    # Active multi-day positions: list of dicts
    # legs: [(K, is_call, sign (+1 buy / -1 sell), qty)]
    positions = []

    def val_pos(pos, S, vix_v, today):
        dte = (pos["exp"] - today).days
        val = 0.0
        for K, ic, sgn, qty in pos["legs"]:
            p = opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult)
            val += sgn * p * qty
        return val

    def close_pos(pos, S, vix_v, today):
        dte = (pos["exp"] - today).days
        val = 0.0; cost = 0.0
        for K, ic, sgn, qty in pos["legs"]:
            p = opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult)
            val += sgn * p * qty
            if dte > 0:
                cost += leg_cost(p, qty, is_sell=(sgn > 0), slip_pct=slip_pct)
            else:
                # Cash-settled expiry: tiny exercise STT on ITM long legs (0.125% of intrinsic)
                if sgn > 0 and p > 0: cost += p * qty * 0.00125
        return val - cost

    def open_pos(legs, S, vix_v, today, exp_date, tag, max_loss=0.0):
        nonlocal n_trades
        dte = (exp_date - today).days
        init_val = 0.0; cost = 0.0
        for K, ic, sgn, qty in legs:
            p = opt_px(S, K, dte, vix_v, ic, skew_put=skew_put, wk_mult=wk_mult)
            init_val += sgn * p * qty
            cost += leg_cost(p, qty, is_sell=(sgn < 0), slip_pct=slip_pct)
        n_trades += 1
        return dict(legs=legs, exp=exp_date, entry_val=init_val, prev_mtm=init_val,
                    entry_cost=cost, tag=tag, max_loss=max_loss, open_d=today)

    for i in range(1, T):
        d = dates[i]; dp = dates[i-1]
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        cur_eq = eq[i-1] * (1.0 + r_ob)
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        # Conservative pledgeable LIQUIDCASE collateral (85% of idle cash after SEBI 10% haircut + buffer)
        pledged_margin = cur_eq * idle_frac * 0.85
        inv_rupees = cur_eq * inv_frac

        S_o, S_h, S_l, S_c = nO[i], nH[i], nL[i], nC[i]
        V_o, V_h, V_l, V_c = vO[i], vH[i], vL[i], vC[i]
        day_pnl = 0.0

        # 1. Mark-to-market & exit existing multi-day option positions
        keep = []
        for pos in positions:
            dte = (pos["exp"] - d).days
            cur_mtm = val_pos(pos, S_c, V_c, d)
            do_close = (dte <= 0)
            # Strategy-specific early close / roll / profit-take rules
            if not do_close:
                if pos["tag"] in ("H1_PUT", "H2_PS", "H5_COLLAR") and dte <= 7:
                    do_close = True
                elif pos["tag"] == "H3_WARN_PS":
                    # Monetize if spread reaches 65% of max value OR warning clears after >=5d
                    if pos["entry_val"] > 0 and cur_mtm >= pos["max_loss"] * 0.65:
                        do_close = True
                    elif dte <= 5:
                        do_close = True
                elif pos["tag"] == "H4_LOWVIX":
                    # Monetize tail put on VIX spike > 22 or 2.5x profit, or roll at 10 DTE
                    if (V_c >= 22.0 and cur_mtm > pos["entry_val"] * 1.3) or (cur_mtm >= pos["entry_val"] * 2.5) or dte <= 10:
                        do_close = True
                elif pos["tag"].startswith("SELL_"):
                    # For weekly/biweekly credit spreads/ICs: take profit at 60% of credit, or stop at 1.5x credit loss
                    # Check worst intraday breach using S_l (puts) and S_h (calls) with V_h!
                    credit = -pos["entry_val"]  # positive
                    if credit > 0:
                        # Intraday stop check (conservative: if intraday MTM loss > 1.5x credit, exit at stop + slippage!)
                        mtm_lo = val_pos(pos, S_l, V_h, d)
                        mtm_hi = val_pos(pos, S_h, V_h, d)
                        worst_mtm = min(mtm_lo, mtm_hi, cur_mtm)
                        if (worst_mtm - pos["entry_val"]) <= -1.5 * credit:
                            # Stopped out intraday — cap loss at hard wing max_loss, else stop level
                            stop_mtm = max(pos["entry_val"] - pos["max_loss"], pos["entry_val"] - 1.65 * credit)
                            # Extra slippage on stop-out
                            day_pnl += (stop_mtm - pos["prev_mtm"]) - sum(leg_cost(max(5.0, abs(stop_mtm)/max(q,1)), q, sgn>0, slip_pct=slip_pct) for _,_,sgn,q in pos["legs"]) * 0.5
                            continue
                        elif (cur_mtm - pos["entry_val"]) >= 0.60 * credit:
                            do_close = True

            if do_close:
                net_close = close_pos(pos, S_c, V_c, d)
                day_pnl += (net_close - pos["prev_mtm"])
            else:
                day_pnl += (cur_mtm - pos["prev_mtm"])
                pos["prev_mtm"] = cur_mtm
                keep.append(pos)
        positions = keep

        # 2. Open new positions at close (strictly causal: uses today's close/VIX/breadth, risk begins next day!)
        has_hedge = any(p["tag"].startswith("H") for p in positions)
        has_sell = any(p["tag"].startswith("SELL_") for p in positions)
        st = strike_step(S_c)

        # --- PART A: CRASH HEDGES ---
        if mode in ("H1_ALWAYS_PUT_5", "H2_ALWAYS_PS_3_10", "H5_TACTICAL_COLLAR") and not has_hedge and inv_frac >= 0.35:
            exp_d = d + dt.timedelta(days=35)
            # Beta-matched notional = 1.0 * invested equity (qty = invested / S_c, rounded to lot size 25/50/75 min 25)
            qty = max(25, round((inv_rupees / S_c) / 25.0) * 25)
            if mode == "H1_ALWAYS_PUT_5":
                K = round_strike(S_c * 0.95, st)
                pos = open_pos([(K, False, +1, qty)], S_c, V_c, d, exp_d, "H1_PUT")
            elif mode == "H2_ALWAYS_PS_3_10":
                K1 = round_strike(S_c * 0.97, st); K2 = round_strike(S_c * 0.90, st)
                pos = open_pos([(K1, False, +1, qty), (K2, False, -1, qty)], S_c, V_c, d, exp_d, "H2_PS", max_loss=(K1-K2)*qty)
            elif mode == "H5_TACTICAL_COLLAR":
                Kp = round_strike(S_c * 0.96, st); Kc = round_strike(S_c * 1.05, st)
                # Collar only when invested >= 50%
                if inv_frac >= 0.50:
                    pos = open_pos([(Kp, False, +1, qty), (Kc, True, -1, qty)], S_c, V_c, d, exp_d, "H5_COLLAR")
                else:
                    pos = None
            if pos is not None:
                day_pnl -= pos["entry_cost"]
                positions.append(pos)

        if mode in ("H3_REGIME_PS_WARN", "C1_H3_PLUS_S2", "C3_H3_PLUS_S4") and not has_hedge:
            warn = (inv_frac >= 0.45) and (
                (b50[i] < 48.0) or
                (np.isfinite(n_sma50[i]) and S_c < n_sma50[i]) or
                (np.isfinite(v_low20[i]) and v_low20[i] > 0 and V_c > v_low20[i] * 1.18)
            )
            if warn:
                exp_d = d + dt.timedelta(days=30)
                qty = max(25, round((inv_rupees / S_c) / 25.0) * 25)
                K1 = round_strike(S_c * 0.98, st); K2 = round_strike(S_c * 0.91, st)
                pos = open_pos([(K1, False, +1, qty), (K2, False, -1, qty)], S_c, V_c, d, exp_d, "H3_WARN_PS", max_loss=(K1-K2)*qty)
                day_pnl -= pos["entry_cost"]
                positions.append(pos)

        if mode in ("H4_LOWVIX_CHEAP_PUT", "C2_H4_PLUS_S2") and not has_hedge:
            if inv_frac >= 0.50 and V_c < 14.0:
                exp_d = d + dt.timedelta(days=45)
                qty = max(25, round((inv_rupees / S_c) / 25.0) * 25)
                K = round_strike(S_c * 0.94, st)
                pos = open_pos([(K, False, +1, qty)], S_c, V_c, d, exp_d, "H4_LOWVIX")
                day_pnl -= pos["entry_cost"]
                positions.append(pos)

        # --- PART B: PLEDGED-LIQUIDCASE HEDGED OPTION-SELLING OVERLAYS ---
        # Enter weekly trades on Mondays/Thursdays (or whenever flat and >= 5 days to next Thursday)
        if mode in ("S1_WK_IRON_CONDOR", "S2_CRASH_SAFE_CALLS", "S3_WIDE_2SIGMA_IC", "C1_H3_PLUS_S2", "C2_H4_PLUS_S2"):
            # Open fresh 7-DTE weekly defined-risk spread whenever flat & weekday is Thu/Fri (next week's expiry)
            if (not has_sell) and d.weekday() in (3, 4) and pledged_margin >= 100_000.0:
                dte_w = 7
                exp_d = d + dt.timedelta(days=dte_w)
                sig_w = (max(10.0, V_c) / 100.0) * math.sqrt(dte_w / 365.0)
                # Strike multipliers
                if mode == "S3_WIDE_2SIGMA_IC":
                    m_short, m_wing, max_risk_pct = 2.0, 3.5, 0.010
                else:
                    m_short, m_wing, max_risk_pct = 1.5, 3.0, 0.0125

                # Decide legs: S2/C1/C2 avoids short puts when OB1 is heavily long equities (anti-wrong-way-risk!)
                call_only = (mode in ("S2_CRASH_SAFE_CALLS", "C1_H3_PLUS_S2", "C2_H4_PLUS_S2")) and (inv_frac >= 0.45 or b200[i] >= 55.0)
                Kc_s = round_strike(S_c * (1.0 + m_short * sig_w), st)
                Kc_w = max(Kc_s + st, round_strike(S_c * (1.0 + m_wing * sig_w), st))
                Kp_s = round_strike(S_c * (1.0 - m_short * sig_w), st)
                Kp_w = min(Kp_s - st, round_strike(S_c * (1.0 - m_wing * sig_w), st))
                width = max(Kc_w - Kc_s, Kp_s - Kp_w)

                # Hard cap qty by BOTH: (a) max overnight gap loss <= max_risk_pct * cur_eq, AND (b) SEBI hedged margin <= 50% of pledged LIQUIDCASE!
                max_qty_risk = (cur_eq * max_risk_pct) / max(width, 50.0)
                margin_per_qty = width + 0.03 * S_c  # realistic SEBI SPAN+exposure for hedged spread per unit
                max_qty_marg = (pledged_margin * 0.50) / max(margin_per_qty, 100.0)
                qty = int(min(max_qty_risk, max_qty_marg) // 25) * 25
                if qty >= 25:
                    if call_only:
                        legs = [(Kc_s, True, -1, qty), (Kc_w, True, +1, qty)]
                        ml = (Kc_w - Kc_s) * qty
                    else:
                        legs = [(Kc_s, True, -1, qty), (Kc_w, True, +1, qty), (Kp_s, False, -1, qty), (Kp_w, False, +1, qty)]
                        ml = width * qty
                    pos = open_pos(legs, S_c, V_c, d, exp_d, "SELL_WK", max_loss=ml)
                    # Only trade if net credit after costs is meaningfully positive
                    if -pos["entry_val"] > pos["entry_cost"] * 1.5:
                        day_pnl -= pos["entry_cost"]
                        positions.append(pos)

        # --- PART B4: INTRADAY-ONLY HEDGED NIFTY SHORT STRANGLE (ZERO OVERNIGHT GAP RISK!) ---
        if mode in ("S4_INTRADAY_STRANGLE", "C3_H3_PLUS_S4"):
            # Enter at Open (09:20), exit at Close (15:15) — modeled honestly from daily Open, High, Low, Close & VIX!
            # Trade only when pledged LIQUIDCASE >= 1.5L and VIX not in extreme meltdown (< 35)
            if pledged_margin >= 150_000.0 and 10.0 <= V_o <= 35.0:
                # Realistic 2-3 DTE intraday option theta decay: use 3 DTE -> 2 DTE (or 1 DTE on expiry day)
                dte_in = 1.0 if d.weekday() == 3 else (2.0 if d.weekday() == 2 else 3.0)
                sig_d = (V_o / 100.0) / math.sqrt(252.0)
                Kc_s = round_strike(S_o * (1.0 + 1.15 * sig_d), st)
                Kc_w = max(Kc_s + st, round_strike(S_o * (1.0 + 2.30 * sig_d), st))
                Kp_s = round_strike(S_o * (1.0 - 1.15 * sig_d), st)
                Kp_w = min(Kp_s - st, round_strike(S_o * (1.0 - 2.30 * sig_d), st))
                width = max(Kc_w - Kc_s, Kp_s - Kp_w)
                # Cap max intraday loss <= 0.65% of portfolio AND margin <= 45% of pledged LIQUIDCASE
                max_qty_risk = (cur_eq * 0.0065) / max(width, 50.0)
                max_qty_marg = (pledged_margin * 0.45) / max(width + 0.03 * S_o, 100.0)
                qty = int(min(max_qty_risk, max_qty_marg) // 25) * 25
                if qty >= 25:
                    legs = [(Kc_s, True, -1, qty), (Kc_w, True, +1, qty), (Kp_s, False, -1, qty), (Kp_w, False, +1, qty)]
                    # Open credit at Open (T = dte_in)
                    p_open = sum(sgn * opt_px(S_o, K, dte_in, V_o, ic, skew_put=skew_put, wk_mult=wk_mult) * q for K, ic, sgn, q in legs)
                    c_open = sum(leg_cost(opt_px(S_o, K, dte_in, V_o, ic, skew_put=skew_put, wk_mult=wk_mult), q, sgn < 0, slip_pct=slip_pct) for K, ic, sgn, q in legs)
                    credit = -p_open
                    if credit > c_open * 1.8:
                        # Check worst intraday excursion (High / Low with V_h) for realistic SL breach!
                        dte_end = max(0.05, dte_in - 0.85)  # 6 hours of intraday theta decay
                        v_close = sum(sgn * opt_px(S_c, K, dte_end, V_c, ic, skew_put=skew_put, wk_mult=wk_mult) * q for K, ic, sgn, q in legs)
                        v_hi = sum(sgn * opt_px(S_h, K, dte_in - 0.4, V_h, ic, skew_put=skew_put, wk_mult=wk_mult) * q for K, ic, sgn, q in legs)
                        v_lo = sum(sgn * opt_px(S_l, K, dte_in - 0.4, V_h, ic, skew_put=skew_put, wk_mult=wk_mult) * q for K, ic, sgn, q in legs)
                        c_close = sum(leg_cost(opt_px(S_c, K, dte_end, V_c, ic, skew_put=skew_put, wk_mult=wk_mult), q, sgn > 0, slip_pct=slip_pct) for K, ic, sgn, q in legs)
                        # If intraday breach > 1.25x credit loss, assume SL filled at 1.4x credit loss (capped at wing width)
                        worst_intra = min(v_hi, v_lo)
                        if (worst_intra - p_open) <= -1.25 * credit:
                            pnl_i = max(-width * qty, -1.40 * credit) - c_open - c_close
                        else:
                            pnl_i = (v_close - p_open) - c_open - c_close
                        day_pnl += pnl_i
                        n_trades += 1

        eq[i] = max(1000.0, cur_eq + day_pnl)
        overlay_pnl_daily[i] = day_pnl

    return eval_eq(dates, eq), eq, n_trades

MODES = [
    ("0_BASE_OB1_FL (No Options)", "none"),
    ("H1_ALWAYS_PUT_5 (Monthly)", "H1_ALWAYS_PUT_5"),
    ("H2_ALWAYS_PS_3_10 (Monthly)", "H2_ALWAYS_PS_3_10"),
    ("H3_REGIME_PS_WARN (-2/-9%)", "H3_REGIME_PS_WARN"),
    ("H4_LOWVIX_CHEAP_PUT (<14)", "H4_LOWVIX_CHEAP_PUT"),
    ("H5_TACTICAL_COLLAR (-4/+5)", "H5_TACTICAL_COLLAR"),
    ("S1_WK_IRON_CONDOR (1.5s)", "S1_WK_IRON_CONDOR"),
    ("S2_CRASH_SAFE_CALLS (AntiW)", "S2_CRASH_SAFE_CALLS"),
    ("S3_WIDE_2SIGMA_IC (2.0s)", "S3_WIDE_2SIGMA_IC"),
    ("S4_INTRADAY_STRANGLE (0Gap)", "S4_INTRADAY_STRANGLE"),
    ("C1_OB1 + H3_WARN + S2_SAFE", "C1_H3_PLUS_S2"),
    ("C2_OB1 + H4_VIX  + S2_SAFE", "C2_H4_PLUS_S2"),
    ("C3_OB1 + H3_WARN + S4_INTRA", "C3_H3_PLUS_S4"),
]

def run_suite(title, skew_put=0.35, slip_pct=0.02, wk_mult=1.05):
    print(f"\n=== {title} (skew_put={skew_put}, slip={slip_pct*100:.0f}%/leg, 3-Offset Mean on Real VAL2_OB1_FL, ZERO Gold) ===", flush=True)
    hdr = f"{'Strategy':<28} | {'12+ CAGR/DD(W)/Cal':<22} | {'ISCal':>5} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WDay':>6} | {'WY':>5} | {'Trd':>4}"
    print(hdr, flush=True); print("-" * len(hdr), flush=True)
    saved_eq0 = {}
    for label, m in MODES:
        sts = []; trds = []
        for ph in (0, 1, 2):
            st, eq, nt = sim_overlay(SERIES[ph], mode=m, skew_put=skew_put, slip_pct=slip_pct, wk_mult=wk_mult)
            sts.append(st); trds.append(nt)
            if ph == 0: saved_eq0[label] = eq
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts)
        wy = min(s["wy"] for s in sts)
        print(f"{label:<28} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {avg(lambda s: s['wday']):+6.2f} | {wy:5.1f} | {int(np.mean(trds)):4d}", flush=True)
    return saved_eq0

eq0_base = run_suite("BASELINE REALISTIC NSE OPTIONS MODEL", skew_put=0.35, slip_pct=0.02, wk_mult=1.05)
run_suite("PESSIMISTIC STRESS (2x SLIPPAGE 4%/leg + HEAVY SKEW 0.55)", skew_put=0.55, slip_pct=0.04, wk_mult=1.12)

# Crash-Episode Audit on ph0 across key episodes!
print("\n=== CRASH-EPISODE AUDIT (VAL2_OB1_FL ph0: Peak-to-Trough % During 6 Infamous Indian Shocks) ===", flush=True)
dates0 = SERIES[0]["dates"]
EPISODES = [
    ("Nov16 Demonet", dt.date(2016, 10, 28), dt.date(2016, 11, 22)),
    ("Feb18 Budget ", dt.date(2018, 1, 22),  dt.date(2018, 2, 7)),
    ("Late18 IL&FS ", dt.date(2018, 8, 27),  dt.date(2018, 12, 11)),
    ("Mar20 COVID  ", dt.date(2020, 2, 18),  dt.date(2020, 3, 25)),
    ("Jun24 Elect  ", dt.date(2024, 5, 31),  dt.date(2024, 6, 5)),
    ("24-25 Corr   ", dt.date(2024, 10, 15), dt.date(2025, 4, 8)),
]
print(f"{'Strategy':<28} | " + " | ".join(f"{e[0]:>13}" for e in EPISODES), flush=True)
print("-" * 124, flush=True)
for label, _ in MODES:
    eq = eq0_base[label]
    vals = []
    for _, d0, d1 in EPISODES:
        idx = [i for i, d in enumerate(dates0) if d0 <= d <= d1]
        if len(idx) >= 2:
            sub = eq[idx]
            pk = np.maximum.accumulate(sub)
            mdd = float(np.min(sub / pk - 1.0)) * 100.0
            vals.append(f"{mdd:+12.2f}%")
        else:
            vals.append(f"{'N/A':>13}")
    print(f"{label:<28} | " + " | ".join(vals), flush=True)

print(f"\nCompleted full Options Hedging Lab in {time.time()-t0:.1f}s!", flush=True)
