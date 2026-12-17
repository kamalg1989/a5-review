#!/usr/bin/env python3
"""
Audit Part 2 — Deep Verification for User's 15 Questions:
  1) Q1: Liquid 100-pt Bhavcopy check (2024-06-04, 2024-10-15, 2025-07-01, 2026-12-17 live)
         Measure exact BS vs Real call-spread bias -> re-test with REALITY-CALIBRATED call IV (skew_call=0.0, r=0.055)!
  2) Q2: Strict Open-Gap Fill Audit (no magical 1.75x stop fill inside overnight gaps!) + COVID & Jun-4-2024 trace
  3) Q4: Run P1, P5, P7, G3, X2 directly on real VAL2_LIVE2_FL (3T/30, 3 offsets) at Rs 15L!
  4) Q8 & Q14: Year-by-year 2012-2026 returns for Base, P1, P5, X2 (mean + worst offset)!
"""
import asyncio, asyncpg, csv, datetime as dt, glob, json, math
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

def opt_px_v(S, K, dte_cal, vix_pct, is_call, skew_put=0.42, skew_call=0.22, r=0.070, call_iv_mult=1.0):
    T = max(0.0, dte_cal) / 365.0
    v = max(8.0, min(95.0, vix_pct)); atm = v / 100.0; dte = T * 365.0
    if dte < 14.0:
        if v < 18.0: atm *= 0.94
        elif v > 24.0: atm *= 1.08
    elif dte > 40.0:
        if v < 18.0: atm *= 1.04
        elif v > 26.0: atm *= 0.90
    if is_call:
        atm *= call_iv_mult
    m = math.log(max(K, 1.0) / max(S, 1.0))
    den = math.sqrt(max(T, 0.015))
    dte_damp = 1.0 if dte <= 15.0 else max(0.55, 1.0 - 0.008 * (dte - 15.0))
    iv = atm * (1.0 + (skew_put if m < 0 else skew_call) * dte_damp * abs(m) / den)
    return bs_price(S, K, T, r, max(0.07, min(1.60, iv)), is_call)

def leg_cost(prem_pts, qty, is_sell, slip_pct=0.015, min_slip_pts=0.50):
    return max(prem_pts * slip_pct, min_slip_pts) * qty + 20.0 + prem_pts * qty * (0.0014 if is_sell else 0.0004)

def round_strike(S, step=50.0): return round(S / step) * step

# ===================== Q1: LIQUID 100-PT BHAVCOPY CHECK =====================
print("=== Q1: LIQUID 100-PT STRIKES — REAL BHAVCOPY vs OLD BS vs CONSERVATIVE BS (r=0.055, skew_call=0.0, call_iv_mult=0.88) ===")
for d_str, fp in [
    ("2024-06-04", "/tmp/BhavCopy_NSE_FO_0_0_0_20240604_F_0000.csv"),
    ("2024-10-15", "/tmp/BhavCopy_NSE_FO_0_0_0_20241015_F_0000.csv"),
    ("2025-07-01", "/tmp/BhavCopy_NSE_FO_0_0_0_20250701_F_0000.csv"),
]:
    S = RAW["nsei"][d_str][3]; V = RAW["vix"][d_str][3]; d_dt = dt.date.fromisoformat(d_str)
    rows = []
    with open(fp) as f:
        for r in csv.DictReader(f):
            if (r.get("TckrSymb") or "").strip() == "NIFTY" and (r.get("FinInstrmTp") or "").strip() == "IDO":
                dte = (dt.date.fromisoformat(r["XpryDt"][:10]) - d_dt).days
                if 7 <= dte <= 65:
                    rows.append((dte, float(r["StrkPric"]), r["OptnTp"].strip(), float(r["ClsPric"]), int(float(r.get("TtlTradgVol") or 0))))
    d14 = min(set(x[0] for x in rows), key=lambda x: abs(x - 14))
    by14 = {(k, tp): (p, vol) for dte, k, tp, p, vol in rows if dte == d14}
    sig14 = (V / 100.0) * math.sqrt(d14 / 365.0)
    Kc_s = round(S * (1.0 + 1.05 * sig14) / 100.0) * 100.0
    Kc_w = Kc_s + 500.0
    rc_s, v_s = by14.get((Kc_s, "CE"), (np.nan, 0))
    rc_w, v_w = by14.get((Kc_w, "CE"), (np.nan, 0))
    old_net = opt_px_v(S, Kc_s, d14, V, True) - opt_px_v(S, Kc_w, d14, V, True)
    con_net = opt_px_v(S, Kc_s, d14, V, True, skew_call=0.0, r=0.055, call_iv_mult=0.88) - opt_px_v(S, Kc_w, d14, V, True, skew_call=0.0, r=0.055, call_iv_mult=0.88)
    print(f"  {d_str} (S={S:.0f}, V={V:.1f}, {d14}d) {int(Kc_s)}/{int(Kc_w)} CE: REAL={rc_s:.1f}-{rc_w:.1f} (Net={rc_s-rc_w:.1f}, vol={v_s}/{v_w}) | OldBS={old_net:.1f} | ConsBS={con_net:.1f}")
# Also check 2026-12-17 live chain!
snap = json.load(open("/root/a5lab/options_lab/chain_logs/nifty_20261217_1103.json"))
S_l = snap["spot"]; V_l = 14.58; d12 = 12
old_l = opt_px_v(S_l, 26200, d12, V_l, True) - opt_px_v(S_l, 26700, d12, V_l, True)
con_l = opt_px_v(S_l, 26200, d12, V_l, True, skew_call=0.0, r=0.055, call_iv_mult=0.88) - opt_px_v(S_l, 26700, d12, V_l, True, skew_call=0.0, r=0.055, call_iv_mult=0.88)
print(f"  2026-12-17 LIVE (S={S_l:.0f}, V={V_l:.1f}, 12d) 26200/26700 CE: REAL Bid/Ask=47.2 | OldBS={old_l:.1f} | ConsBS={con_l:.1f}")

# ===================== LOAD REAL VAL2_LIVE2_FL (3T/30) =====================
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
        out[str(ph)] = {"dates": common_d, "eq": [eq_map[d] for d in common_d], "inv": [float(inv_arr[i]) for i in range(len(common_d))]}
    await conn.close()
    return out

LIVE2_RAW = asyncio.run(load_live2())

def build_ser(ob_dict):
    nsei, vix = RAW["nsei"], RAW["vix"]
    b50_m, g_m = RAW["b50"], RAW["gold_inr"]
    dates, eq, inv = [], [], []
    nO, nH, nL, nC = [], [], [], []
    vO, vH, vC = [], [], []
    b50, gC = [], []
    ln = [4800.0]*4; lv = [24.0]*4; lg = [27000.0]*4
    for d, e, iv_v in zip(ob_dict["dates"], ob_dict["eq"], ob_dict["inv"]):
        if d < "2011-12-20": continue
        if d in nsei: ln = nsei[d]
        if d in vix: lv = vix[d]
        if d in g_m: lg = g_m[d]
        dates.append(dt.date.fromisoformat(d))
        eq.append(e); inv.append(iv_v)
        nO.append(ln[0]); nH.append(ln[1]); nL.append(ln[2]); nC.append(ln[3])
        vO.append(lv[0]); vH.append(lv[1]); vC.append(lv[3])
        b50.append(b50_m.get(d, 50.0)); gC.append(lg[3])
    T = len(dates)
    gC_a = np.array(gC); b50_a = np.array(b50)
    g_sma60 = np.full(T, np.nan); g_sma120 = np.full(T, np.nan); g_sma200 = np.full(T, np.nan); g_rv60 = np.full(T, np.nan)
    b50_chg5 = np.full(T, np.nan)
    for i in range(1, T):
        if i >= 5: b50_chg5[i] = b50_a[i] - b50_a[i-5]
        if i >= 59:
            g_sma60[i] = float(np.mean(gC_a[i-59:i+1]))
            g_rv60[i] = float(np.std(np.diff(np.log(gC_a[i-59:i+1])), ddof=1) * math.sqrt(252.0))
        if i >= 119: g_sma120[i] = float(np.mean(gC_a[i-119:i+1]))
        if i >= 199: g_sma200[i] = float(np.mean(gC_a[i-199:i+1]))
    return dict(T=T, dates=dates, eq=np.array(eq), inv=np.array(inv),
                nO=np.array(nO), nH=np.array(nH), nL=np.array(nL), nC=np.array(nC),
                vO=np.array(vO), vH=np.array(vH), vC=np.array(vC),
                b50=b50_a, b50_chg5=b50_chg5, gC=gC_a, g_sma60=g_sma60, g_sma120=g_sma120, g_sma200=g_sma200, g_rv60=g_rv60)

SER_OB1 = {ph: build_ser(RAW["ob1_fl"][str(ph)]) for ph in (0, 1, 2)}
SER_L2  = {ph: build_ser(LIVE2_RAW[str(ph)]) for ph in (0, 1, 2)}

def eval_eq(dates, eq):
    def seg(d0, d1):
        idx = [i for i, d in enumerate(dates) if d0 <= d <= d1]
        s = eq[idx]; yrs = (dates[idx[-1]] - dates[idx[0]]).days / 365.25
        cagr = ((s[-1] / s[0]) ** (1.0 / yrs) - 1.0) * 100.0
        dd = float(np.max(1.0 - s / np.maximum.accumulate(s))) * 100.0
        return dict(cagr=cagr, dd=dd, cal=cagr / max(dd, 0.01))
    idx12 = [i for i, d in enumerate(dates) if d >= dt.date(2012, 1, 1)]
    s12 = eq[idx12]; d12 = [dates[i] for i in idx12]
    yrs = {}
    for yr in range(2012, 2027):
        yi = [k for k, d in enumerate(d12) if d.year == yr]
        if len(yi) >= 10:
            p0 = s12[yi[0] - 1] if yi[0] > 0 else s12[yi[0]]
            yrs[yr] = (s12[yi[-1]] / p0 - 1.0) * 100.0
    return dict(a12=seg(dt.date(2012,1,1), dates[-1]), IS=seg(dt.date(2012,1,1), dt.date(2018,12,31)),
                OOS=seg(dt.date(2019,1,1), dates[-1]), L2y=seg(dt.date(2024,1,1), dates[-1]),
                wy=min(yrs.values()), yrs=yrs)

def sim_audit(ser, cfg, fixed_cap=1_500_000.0, strict_open_gap=True, cons_call_bs=False,
              opt_slip=0.015, cash_drag=0.060, trace_dates=None):
    """
    strict_open_gap=True: if overnight Open MTM already breaches -1.6x credit, fill at ACTUAL OPEN MTM (not 1.75x credit)!
    cons_call_bs=True: uses Bhavcopy-calibrated conservative call IV (skew_call=0.0, r=0.055, call_iv_mult=0.88)!
    """
    T = ser["T"]; dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    nO, nH, nL, nC = ser["nO"], ser["nH"], ser["nL"], ser["nC"]
    vO, vH, vC = ser["vO"], ser["vH"], ser["vC"]
    b50, b50_chg5 = ser["b50"], ser["b50_chg5"]
    gC, g_sma60, g_sma120, g_sma200, g_rv60 = ser["gC"], ser["g_sma60"], ser["g_sma120"], ser["g_sma200"], ser["g_rv60"]

    skp = 0.42
    skc = 0.00 if cons_call_bs else 0.22
    r_eff = 0.055 if cons_call_bs else 0.070
    c_mult = 0.88 if cons_call_bs else 1.00

    eq = np.zeros(T, dtype=np.float64); eq[0] = fixed_cap
    positions = []; pos_g = 0.0; n_trades = 0; gap_fills = 0
    lot = 65; st = 50.0
    traces = []

    use_pure_call = cfg.get("pure_call", False)
    use_put_diag  = cfg.get("put_diag", False)
    use_collar    = cfg.get("collar_b50", False)
    use_comm      = cfg.get("comm", None)

    def px(S, K, dte, v, ic): return opt_px_v(S, K, dte, v, ic, skp, skc, r_eff, c_mult)
    def val_pos(pos, S, v, today):
        return sum(sgn * px(S, K, max(0,(ed-today).days), v, ic) * q for K, ic, sgn, q, ed in pos["legs"])
    def close_pos(pos, S, v, today):
        val = 0.0; cost = 0.0
        for K, ic, sgn, q, ed in pos["legs"]:
            dte = max(0, (ed - today).days)
            p = px(S, K, dte, v, ic)
            val += sgn * p * q
            if dte > 0: cost += leg_cost(p, q, sgn > 0, slip_pct=opt_slip)
            elif sgn > 0 and p > 0: cost += p * q * 0.00125
        return val - cost
    def open_pos(legs, S, v, today, tag, max_loss=0.0, margin_req=0.0, ref_scale=1.0):
        nonlocal n_trades
        iv = 0.0; cost = 0.0
        for K, ic, sgn, q, ed in legs:
            p = px(S, K, max(0,(ed-today).days), v, ic)
            iv += sgn * p * q; cost += leg_cost(p, q, sgn < 0, slip_pct=opt_slip)
        n_trades += 1
        return dict(legs=legs, min_exp=min(x[4] for x in legs), entry_val=iv, prev_mtm=iv,
                    entry_cost=cost, tag=tag, max_loss=max_loss, margin_req=margin_req, ref_scale=ref_scale)

    for i in range(1, T):
        d = dates[i]
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        pledged_margin = fixed_cap * idle_frac * 0.85
        idle_rupees = fixed_cap * idle_frac
        V_o, V_h, V_c = vO[i], vH[i], vC[i]
        day_pnl = 0.0

        keep = []; used_margin = 0.0
        for pos in positions:
            sc = pos["ref_scale"]
            S_o, S_h, S_l, S_c = nO[i]*sc, nH[i]*sc, nL[i]*sc, nC[i]*sc
            min_dte = (pos["min_exp"] - d).days
            cur_mtm = val_pos(pos, S_c, V_c, d)
            do_close = (min_dte <= 0); stopped = False
            tag = pos["tag"]
            if not do_close:
                if tag == "PUT_DIAG":
                    if min_dte <= 1: do_close = True
                    elif pos["entry_val"] > 0 and (cur_mtm >= pos["entry_val"]*2.2 or (V_c >= 22.0 and cur_mtm >= pos["entry_val"]*1.4)):
                        do_close = True
                elif tag == "SYNTH_COLLAR":
                    if b50[i] >= 55.0 or min_dte <= 4: do_close = True
                elif tag == "SELL_CALL":
                    credit = -pos["entry_val"]
                    if credit > 0:
                        open_mtm = val_pos(pos, S_o, max(V_o, V_c), d)
                        worst_mtm = min(val_pos(pos, S_l, V_h, d), val_pos(pos, S_h, V_h, d), open_mtm, cur_mtm)
                        if (worst_mtm - pos["entry_val"]) <= -1.6 * credit:
                            # STRICT OPEN-GAP CHECK: if Open ALREADY gapped past -1.6x credit, fill at OPEN MTM (not 1.75x)!
                            if strict_open_gap and (open_mtm - pos["entry_val"]) <= -1.6 * credit:
                                stop_mtm = max(pos["entry_val"] - pos["max_loss"], open_mtm)
                                gap_fills += 1
                                fill_why = f"OPEN_GAP_SL(loss={((stop_mtm-pos['entry_val'])/credit):.2f}x)"
                            else:
                                stop_mtm = max(pos["entry_val"] - pos["max_loss"], pos["entry_val"] - 1.75 * credit)
                                fill_why = f"INTRA_SL(loss={((stop_mtm-pos['entry_val'])/credit):.2f}x)"
                            c_ex = sum(leg_cost(max(5.0, abs(stop_mtm)/max(q,1)), q, sgn > 0, slip_pct=opt_slip) for _,_,sgn,q,_ in pos["legs"]) * 0.5
                            pnl_leg = (stop_mtm - pos["prev_mtm"]) - c_ex
                            day_pnl += pnl_leg
                            if trace_dates and (trace_dates[0] <= d <= trace_dates[1]):
                                traces.append(f"  {d} {tag} {fill_why} pnl={pnl_leg:+.0f} (NIFTY {nC[i-1]:.0f}->O:{nO[i]:.0f}/H:{nH[i]:.0f}/C:{nC[i]:.0f}, VIX {V_c:.1f})")
                            stopped = True
                        elif (cur_mtm - pos["entry_val"]) >= 0.65 * credit or min_dte <= 1:
                            do_close = True
            if stopped: continue
            elif do_close:
                pnl_leg = close_pos(pos, S_c, V_c, d) - pos["prev_mtm"]
                day_pnl += pnl_leg
                if trace_dates and (trace_dates[0] <= d <= trace_dates[1]):
                    traces.append(f"  {d} {tag} CLOSE(dte={min_dte}) pnl={pnl_leg:+.0f} (NIFTY C:{nC[i]:.0f}, VIX {V_c:.1f})")
            else:
                pnl_leg = cur_mtm - pos["prev_mtm"]
                day_pnl += pnl_leg
                if trace_dates and (trace_dates[0] <= d <= trace_dates[1]):
                    traces.append(f"  {d} {tag} HOLD(dte={min_dte}) mtm_chg={pnl_leg:+.0f} (NIFTY C:{nC[i]:.0f}, VIX {V_c:.1f})")
                pos["prev_mtm"] = cur_mtm; used_margin += pos["margin_req"]; keep.append(pos)
        positions = keep

        # Slow Gold ETF
        if use_comm == "etf_gold" and pos_g != 0.0:
            day_pnl += pos_g * (gC[i] / gC[i-1] - 1.0) - abs(pos_g) * (cash_drag / 252.0)

        free_margin = max(0.0, pledged_margin - used_margin)
        ref_sc = 25600.0 / nC[i]; S_c = 25600.0
        has_tag = lambda t: any(p["tag"] == t for p in positions)

        if use_put_diag and not has_tag("PUT_DIAG") and inv_frac >= 0.45 and V_c < 15.0:
            exp_l = d + dt.timedelta(days=56); exp_s = d + dt.timedelta(days=14)
            Kl = round_strike(S_c*0.98, st); Ks = round_strike(S_c*0.96, st)
            net_deb = max(1.0, px(S_c, Kl, 56, V_c, False) - px(S_c, Ks, 14, V_c, False))
            m_req = lot * (Kl - Ks + 0.03 * S_c)
            if (net_deb * lot <= fixed_cap * 0.020) and (free_margin >= m_req):
                pos = open_pos([(Kl, False, +1, lot, exp_l), (Ks, False, -1, lot, exp_s)],
                               S_c, V_c, d, "PUT_DIAG", max_loss=net_deb*lot, margin_req=m_req, ref_scale=ref_sc)
                day_pnl -= pos["entry_cost"]; positions.append(pos); free_margin -= m_req

        if use_collar and not has_tag("SYNTH_COLLAR"):
            b_down = (inv_frac >= 0.42) and ((b50[i] < 42.0) or (np.isfinite(b50_chg5[i]) and b50_chg5[i] <= -15.0 and b50[i] < 58.0))
            if b_down:
                exp_d = d + dt.timedelta(days=28)
                Kp1, Kp2 = round_strike(S_c*0.99, st), round_strike(S_c*0.94, st)
                Kc1, Kc2 = round_strike(S_c*1.025, st), round_strike(S_c*1.050, st)
                w_c = Kc2 - Kc1; m_req = lot * (w_c + 0.03 * S_c)
                if free_margin >= m_req:
                    pos = open_pos([(Kp1, False, +1, lot, exp_d), (Kp2, False, -1, lot, exp_d),
                                    (Kc1, True, -1, lot, exp_d), (Kc2, True, +1, lot, exp_d)],
                                   S_c, V_c, d, "SYNTH_COLLAR", max_loss=w_c*lot, margin_req=m_req, ref_scale=ref_sc)
                    day_pnl -= pos["entry_cost"]; positions.append(pos); free_margin -= m_req

        if use_pure_call and not has_tag("SELL_CALL") and V_c >= 12.5 and free_margin >= 65_000.0:
            dte_m = 14; exp_d = d + dt.timedelta(days=dte_m)
            sig_m = (max(10.0, V_c) / 100.0) * math.sqrt(dte_m / 365.0)
            Kc_s = round_strike(S_c * (1.0 + 1.05 * sig_m), st)
            max_w = max(300.0, math.floor((fixed_cap * 0.025) / lot / st) * st)
            w_pts = min(max(300.0, round_strike(S_c * 1.30 * sig_m, st)), max_w)
            Kc_w = Kc_s + w_pts
            m_req = (w_pts + 0.025 * S_c) * lot
            if (w_pts * lot <= fixed_cap * 0.029) and (m_req <= free_margin * 0.65):
                pos = open_pos([(Kc_s, True, -1, lot, exp_d), (Kc_w, True, +1, lot, exp_d)],
                               S_c, V_c, d, "SELL_CALL", max_loss=w_pts*lot, margin_req=m_req, ref_scale=ref_sc)
                if -pos["entry_val"] > pos["entry_cost"] * 2.0:
                    day_pnl -= pos["entry_cost"]; positions.append(pos); free_margin -= m_req

        if use_comm == "etf_gold" and (d.weekday() == 4 or i == 1) and np.isfinite(g_sma200[i]):
            sg = 1.0 if (gC[i] > g_sma60[i] and gC[i] > g_sma200[i]) else (0.5 if gC[i] > g_sma120[i] else 0.0)
            tgt_g = min(idle_rupees * 0.65, fixed_cap * 0.35 * sg)
            if ((tgt_g == 0.0) != (pos_g == 0.0)) or (pos_g != 0.0 and abs(tgt_g - pos_g)/max(abs(pos_g),1.0) > 0.35):
                day_pnl -= (20.0 + abs(tgt_g - pos_g) * 0.0013)
                n_trades += 1; pos_g = tgt_g

        eq[i] = max(1000.0, eq[i-1] * (1.0 + r_ob + day_pnl / fixed_cap))
    return eval_eq(dates, eq), n_trades, gap_fills, traces

# ===================== Q2: IMPACT OF STRICT OPEN-GAP FILLS + BHAVCOPY-CALIBRATED CALL IV =====================
print("\n=== Q1+Q2 SENSITIVITY ON OB1 (6T/20) @ Rs 15L: OLD BS vs OPEN-GAP FIX vs BHAVCOPY-DEFLATED CALL IV ===")
hdr = f"{'Model / Blueprint':<38} | {'12+ CAGR/DD(W)/Cal':<22} | {'ISCal':>5} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WY(W)':>5} | {'GapSL':>5}"
print(hdr); print("-" * len(hdr))
for m_lbl, g_fix, c_bs in [
    ("OldBS (as reported)", False, False),
    ("Strict Open-Gap Fill", True, False),
    ("Open-Gap + Bhavcopy Call IV (-35% cr)", True, True),
]:
    for b_lbl, cfg in [
        ("P1 Pure Call", dict(pure_call=True)),
        ("P5 PutDiag+Call", dict(put_diag=True, pure_call=True)),
        ("X2 P5+GOLDBEES", dict(put_diag=True, pure_call=True, comm="etf_gold")),
    ]:
        sts, gaps = [], []
        for ph in (0, 1, 2):
            st, nt, gf, _ = sim_audit(SER_OB1[ph], cfg, strict_open_gap=g_fix, cons_call_bs=c_bs)
            sts.append(st); gaps.append(gf)
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts); wy = min(s["wy"] for s in sts)
        print(f"{b_lbl+' | '+m_lbl:<38} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {wy:5.1f} | {int(np.mean(gaps)):5d}")

# Trace COVID & Jun-4-2024 on P5 (ph0)
print("\n=== Q2: EXACT TRACE OF P5 ON JUN-2024 ELECTION & MAR-2020 COVID (ph0, Strict Open-Gap) ===")
_, _, _, tr_jun = sim_audit(SER_OB1[0], dict(put_diag=True, pure_call=True), strict_open_gap=True, cons_call_bs=True, trace_dates=(dt.date(2024,5,31), dt.date(2024,6,7)))
print("Jun 2024 Election:"); print("\n".join(tr_jun[:15]))
_, _, _, tr_cov = sim_audit(SER_OB1[0], dict(put_diag=True, pure_call=True), strict_open_gap=True, cons_call_bs=True, trace_dates=(dt.date(2020,3,9), dt.date(2020,3,26)))
print("Mar 2020 COVID:"); print("\n".join(tr_cov[:18]))

# ===================== Q4: REAL VAL2_LIVE2_FL (3T/30) RESULTS @ Rs 15L =====================
print("\n=== Q4: LIVE2 (VAL2_LIVE2_FL 3T/30) @ Rs 15L — BOTH OLD BS AND BHAVCOPY-CONSERVATIVE + OPEN-GAP FIX ===")
for m_lbl, c_bs in [("Live-Cal BS (Open-Gap Fix)", False), ("Bhavcopy-Conservative Call IV + Open-Gap", True)]:
    print(f"\n--- VAL2_LIVE2_FL (3T/30) | {m_lbl} ---")
    print(hdr); print("-" * len(hdr))
    for b_lbl, cfg in [
        ("0_BASE LIVE2 (3T/30)", {}),
        ("P1 Pure Call 14D", dict(pure_call=True)),
        ("P5 PutDiag + Pure Call", dict(put_diag=True, pure_call=True)),
        ("P7 Collar + PutDiag + Call", dict(collar_b50=True, put_diag=True, pure_call=True)),
        ("G3 Slow GOLDBEES Only", dict(comm="etf_gold")),
        ("X2 P5 + Slow GOLDBEES", dict(put_diag=True, pure_call=True, comm="etf_gold")),
    ]:
        sts, gaps = [], []
        for ph in (0, 1, 2):
            st, nt, gf, _ = sim_audit(SER_L2[ph], cfg, strict_open_gap=True, cons_call_bs=c_bs)
            sts.append(st); gaps.append(gf)
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts); wy = min(s["wy"] for s in sts)
        print(f"{b_lbl:<38} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {wy:5.1f} | {int(np.mean(gaps)):5d}")

# ===================== Q8 & Q14: YEAR-BY-YEAR (2012-2026) ON OB1 & LIVE2 (BHAVCOPY-CONSERVATIVE + OPEN-GAP!) =====================
print("\n=== Q8 & Q14: YEAR-BY-YEAR CALENDAR RETURNS (2012-2026, 3-Offset Mean, Bhavcopy-Conservative + Open-Gap Fix @ Rs 15L) ===")
for sys_name, SER in [("OB1 (6T/20)", SER_OB1), ("LIVE2 (3T/30)", SER_L2)]:
    res_map = {}
    for b_lbl, cfg in [("Base", {}), ("P1", dict(pure_call=True)), ("P5", dict(put_diag=True, pure_call=True)), ("X2", dict(put_diag=True, pure_call=True, comm="etf_gold"))]:
        res_map[b_lbl] = [sim_audit(SER[ph], cfg, strict_open_gap=True, cons_call_bs=True)[0]["yrs"] for ph in (0, 1, 2)]
    print(f"\n--- {sys_name} Yearly % (Mean | Worst-Offset for P5) ---")
    print(f"{'Year':>4} | {'Base':>7} | {'P1':>7} | {'P1-B':>6} | {'P5':>7} | {'P5-B':>6} | {'P5_W':>7} | {'X2':>7} | {'X2-B':>6}")
    print("-" * 74)
    for yr in range(2012, 2027):
        b = np.mean([r[yr] for r in res_map["Base"]])
        p1 = np.mean([r[yr] for r in res_map["P1"]])
        p5 = np.mean([r[yr] for r in res_map["P5"]])
        p5w = min(r[yr] for r in res_map["P5"])
        x2 = np.mean([r[yr] for r in res_map["X2"]])
        print(f"{yr:4d} | {b:+6.1f}% | {p1:+6.1f}% | {p1-b:+5.1f}% | {p5:+6.1f}% | {p5-b:+5.1f}% | {p5w:+6.1f}% | {x2:+6.1f}% | {x2-b:+5.1f}%")
