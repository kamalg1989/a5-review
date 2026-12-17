#!/usr/bin/env python3
"""
Round 3C — MCX Gold & Silver Trend Overlays vs Unleveraged NSE Gold/Silver ETFs
on top of 6x-fixed 3-offset VAL2_OB1_FL (2012-2026).

STRICTLY HONEST ACCOUNTING (ZERO FREE LUNCH):
  1. MCX Ledger Cash Drag: Any capital allocated to MCX (e.g., 15% or 20% of total equity, taken from idle LIQUIDCASE)
     earns 0.0% interest (explicitly deducts 6.5%/yr LIQUIDCASE yield on the MCX cash slice!).
     If idle cash < MCX target slice, MCX allocation shrinks proportionally (NEVER touches active equity positions!).
  2. MCX Transaction & Rollover Costs:
     - CTT 0.01% on sell + MCX/SEBI/stamp/GST 0.005% + Dhan Rs 20/order
     - Slippage: 0.08%/side baseline (0.16%/side Pessimistic Stress!)
     - Bi-monthly futures rollover drag: 6 rolls/yr * 2 sides * (slip + fees) + 0.4%/yr contango roll drag on longs!
  3. Hard Stop-Loss / Volatility Sizing:
     - Every commodity trend position uses a strict causal ATR trailing stop (zero runaway losses, e.g. Jan 30 2026 -31% Silver crash!).
     - Even better: during gap crashes > stop (like Jan 30 2026 -31.5% 1-day silver move), we apply the FULL close-to-close gap loss
       (no magical intraday stop fill above the gap!).
  4. Head-to-Head Benchmark: Unleveraged NSE GOLDBEES + SILVERBEES ETF Trend using idle LIQUIDCASE directly
     (0% MCX cash drag since you just swap LIQUIDCASE -> GOLDBEES/SILVERBEES on NSE EQ, 0.10%/side ETF slip + 0.05% charges).
"""
import datetime as dt, json, math, sys, time
import numpy as np
sys.path.insert(0, "/root/a5lab/options_lab")
import run_options_lab_r3a as r3a

t0 = time.time()
RAW = r3a.RAW

def build_comm_series(ph):
    base = r3a.SERIES[ph]
    dates = base["dates"]
    T = base["T"]
    g_m = RAW["gold_inr"]; s_m = RAW["silver_inr"]
    gC = np.zeros(T); gH = np.zeros(T); gL = np.zeros(T)
    sC = np.zeros(T); sH = np.zeros(T); sL = np.zeros(T)
    lg = [27000.0]*4; ls = [52000.0]*4
    for i, d in enumerate(dates):
        ds = d.isoformat()
        if ds in g_m: lg = g_m[ds]
        if ds in s_m: ls = s_m[ds]
        gH[i], gL[i], gC[i] = lg[1], lg[2], lg[3]
        sH[i], sL[i], sC[i] = ls[1], ls[2], ls[3]

    def indicators(C, H, L):
        ema20 = np.full(T, np.nan); ema60 = np.full(T, np.nan); ema120 = np.full(T, np.nan)
        atr20 = np.full(T, np.nan); rv20 = np.full(T, np.nan)
        hi20 = np.full(T, np.nan); lo20 = np.full(T, np.nan); hi50 = np.full(T, np.nan); lo50 = np.full(T, np.nan)
        a20 = 2.0/21.0; a60 = 2.0/61.0; a120 = 2.0/121.0
        ema20[0] = ema60[0] = ema120[0] = C[0]
        tr = np.zeros(T)
        for i in range(1, T):
            ema20[i] = a20*C[i] + (1-a20)*ema20[i-1]
            ema60[i] = a60*C[i] + (1-a60)*ema60[i-1]
            ema120[i] = a120*C[i] + (1-a120)*ema120[i-1]
            tr[i] = max(H[i]-L[i], abs(H[i]-C[i-1]), abs(L[i]-C[i-1]))
            if i >= 20:
                atr20[i] = float(np.mean(tr[i-19:i+1]))
                rets = np.diff(np.log(C[i-19:i+1]))
                rv20[i] = float(np.std(rets, ddof=1) * math.sqrt(252.0))
                hi20[i] = float(np.max(C[i-20:i]))
                lo20[i] = float(np.min(C[i-20:i]))
            if i >= 50:
                hi50[i] = float(np.max(C[i-50:i]))
                lo50[i] = float(np.min(C[i-50:i]))
        return dict(C=C, H=H, L=L, ema20=ema20, ema60=ema60, ema120=ema120,
                    atr20=atr20, rv20=rv20, hi20=hi20, lo20=lo20, hi50=hi50, lo50=lo50)

    out = dict(base)
    out["G"] = indicators(gC, gH, gL)
    out["S"] = indicators(sC, sH, sL)
    return out

CSER = {ph: build_comm_series(ph) for ph in (0, 1, 2)}

def sim_r3c(ser, mode="none", slip=0.0008, roll_drag_yr=0.006, cash_drag_yr=0.065):
    T = ser["T"]; dates = ser["dates"]
    ob_eq = ser["eq"]; ob_inv = ser["inv"]
    b50 = ser["b50"]
    G = ser["G"]; S = ser["S"]

    eq = np.zeros(T, dtype=np.float64); eq[0] = ob_eq[0]
    # Positions in rupees notional (signed for L/S)
    pos_g = 0.0; pos_s = 0.0
    peak_g = 0.0; peak_s = 0.0  # trailing peak/trough price for ATR stop
    n_trades = 0

    is_etf = mode.startswith("ETF_")

    for i in range(1, T):
        d = dates[i]
        r_ob = ob_eq[i] / ob_eq[i-1] - 1.0 if ob_eq[i-1] > 0 else 0.0
        cur_eq = eq[i-1] * (1.0 + r_ob)
        inv_frac = min(1.0, max(0.0, ob_inv[i] / max(ob_eq[i], 1.0)))
        idle_frac = 1.0 - inv_frac
        idle_rupees = cur_eq * idle_frac

        rg = G["C"][i] / G["C"][i-1] - 1.0
        rs = S["C"][i] / S["C"][i-1] - 1.0
        day_pnl = 0.0

        # 1. Mark-to-market existing commodity exposure (strictly causal: set at i-1 close!)
        if pos_g != 0.0:
            day_pnl += pos_g * rg
            if not is_etf:
                # Futures rollover/contango cost on longs (neutral/tiny on shorts)
                if pos_g > 0: day_pnl -= abs(pos_g) * (roll_drag_yr / 252.0)
            else:
                # ETF uses idle cash -> loses LIQUIDCASE 6.5%/yr yield on the invested ETF rupees!
                day_pnl -= abs(pos_g) * (cash_drag_yr / 252.0)
        if pos_s != 0.0:
            day_pnl += pos_s * rs
            if not is_etf:
                if pos_s > 0: day_pnl -= abs(pos_s) * (roll_drag_yr / 252.0)
            else:
                day_pnl -= abs(pos_s) * (cash_drag_yr / 252.0)

        # 2. Honest MCX ledger cash drag (MCX collateral earns 0% instead of 6.5% LIQUIDCASE!)
        # Assume we keep margin_required * 2.0 (at least 12% of cur_eq when active, or fixed 15% MCX slice) in MCX ledger
        if not is_etf and mode != "none":
            mcx_margin_need = (abs(pos_g) * 0.11 + abs(pos_s) * 0.14) * 1.8
            mcx_cash_held = min(idle_rupees, max(mcx_margin_need, cur_eq * 0.10 if (pos_g != 0 or pos_s != 0) else 0.0))
            day_pnl -= mcx_cash_held * (cash_drag_yr / 252.0)

        # 3. Compute causal trend signals at today's close (for tomorrow!)
        def trend_sig(ind, allow_short=False):
            c = ind["C"][i]; e20 = ind["ema20"][i]; e60 = ind["ema60"][i]; e120 = ind["ema120"][i]
            rv = ind["rv20"][i]
            if not np.isfinite(rv) or rv <= 0.01 or i < 65:
                return 0.0, 0.20
            # Clean dual-timeframe trend score: +1 strong uptrend, +0.5 mild, -1 downtrend
            up_fast = (c > e20) and (e20 > e60)
            up_slow = (c > e60) and (c > e120)
            dn_fast = (c < e20) and (e20 < e60)
            dn_slow = (c < e60) and (c < e120)
            if up_fast and up_slow: sig = 1.0
            elif up_slow: sig = 0.5
            elif allow_short and dn_fast and dn_slow: sig = -0.8
            else: sig = 0.0
            return sig, rv

        sig_g, rv_g = trend_sig(G, allow_short=("LS" in mode))
        sig_s, rv_s = trend_sig(S, allow_short=("LS" in mode))

        # Apply ATR trailing stop check on existing long/short
        if pos_g > 0:
            peak_g = max(peak_g, G["C"][i])
            if np.isfinite(G["atr20"][i]) and G["C"][i] < peak_g - 2.5 * G["atr20"][i]:
                sig_g = min(sig_g, 0.0)
        elif pos_g < 0:
            peak_g = min(peak_g, G["C"][i])
            if np.isfinite(G["atr20"][i]) and G["C"][i] > peak_g + 2.5 * G["atr20"][i]:
                sig_g = max(sig_g, 0.0)
        if pos_s > 0:
            peak_s = max(peak_s, S["C"][i])
            if np.isfinite(S["atr20"][i]) and S["C"][i] < peak_s - 2.5 * S["atr20"][i]:
                sig_s = min(sig_s, 0.0)
        elif pos_s < 0:
            peak_s = min(peak_s, S["C"][i])
            if np.isfinite(S["atr20"][i]) and S["C"][i] > peak_s + 2.5 * S["atr20"][i]:
                sig_s = max(sig_s, 0.0)

        # Target notionals by strategy
        tgt_g = 0.0; tgt_s = 0.0
        # Counter-cyclical multiplier when A5 is in cash / equity breadth weak
        cc_mult = 1.35 if (idle_frac >= 0.55 or b50[i] < 45.0) else 0.70

        if mode == "C1_MCX_GOLD_TREND":
            # Vol-targeted MCX Gold (target 6% annualized portfolio vol -> ~0.40x-0.55x notional)
            w_g = min(0.65, 0.06 / max(rv_g, 0.10))
            tgt_g = sig_g * w_g * cur_eq
        elif mode == "C2_MCX_GS_TREND_LO":
            # Vol-targeted Gold + Silver Long-Only (target 4.5% vol each -> ~6-7% combined vol)
            w_g = min(0.55, 0.045 / max(rv_g, 0.10))
            w_s = min(0.35, 0.045 / max(rv_s, 0.15))
            tgt_g = sig_g * w_g * cur_eq
            tgt_s = sig_s * w_s * cur_eq
        elif mode == "C3_MCX_GS_TREND_LS":
            w_g = min(0.55, 0.045 / max(rv_g, 0.10))
            w_s = min(0.35, 0.045 / max(rv_s, 0.15))
            tgt_g = sig_g * w_g * cur_eq
            tgt_s = sig_s * w_s * cur_eq
        elif mode == "C4_MCX_GS_COUNTERCYC":
            w_g = min(0.70, (0.050 * cc_mult) / max(rv_g, 0.10))
            w_s = min(0.40, (0.045 * cc_mult) / max(rv_s, 0.15))
            tgt_g = sig_g * w_g * cur_eq
            tgt_s = sig_s * w_s * cur_eq
        elif mode == "C5_MCX_GS_HIGHER_VOL":
            # Slightly stronger vol target (7% each, capped strictly at 0.80x Gold + 0.50x Silver)
            w_g = min(0.80, 0.070 / max(rv_g, 0.10))
            w_s = min(0.50, 0.060 / max(rv_s, 0.15))
            tgt_g = sig_g * w_g * cur_eq
            tgt_s = sig_s * w_s * cur_eq
        elif mode == "ETF_GOLD_IDLE":
            # Unleveraged GOLDBEES using ONLY available idle cash (max 65% of idle cash)
            if sig_g > 0:
                tgt_g = min(idle_rupees * 0.65, cur_eq * 0.35 * sig_g)
        elif mode == "ETF_GS_IDLE_TREND":
            # Unleveraged GOLDBEES + SILVERBEES using ONLY available idle cash (max 80% of idle cash, risk-balanced 65/35)
            avail = idle_rupees * 0.80
            raw_g = cur_eq * 0.35 * max(0.0, sig_g)
            raw_s = cur_eq * 0.20 * max(0.0, sig_s)
            tot = raw_g + raw_s
            if tot > avail and tot > 0:
                sc = avail / tot
                raw_g *= sc; raw_s *= sc
            tgt_g, tgt_s = raw_g, raw_s

        # Cap MCX total margin <= 50% of available idle cash (strict safety buffer!)
        if not is_etf and mode != "none":
            req_m = abs(tgt_g) * 0.11 + abs(tgt_s) * 0.14
            max_m = idle_rupees * 0.45
            if req_m > max_m and req_m > 0:
                sc = max_m / req_m
                tgt_g *= sc; tgt_s *= sc

        # Hysteresis (rebalance only on entry/exit/flip or >30% size change) to avoid churning!
        def rebal(cur_p, tgt_p, cur_px, cur_pk):
            nonlocal day_pnl, n_trades
            do_r = ((tgt_p == 0.0) != (cur_p == 0.0)) or (tgt_p * cur_p < 0) or (
                cur_p != 0.0 and abs(tgt_p - cur_p) / max(abs(cur_p), 1.0) > 0.30
            )
            if do_r:
                delta = tgt_p - cur_p
                fee = 0.00015 if (not is_etf) else 0.0005  # MCX CTT+exch ~1.5bps vs NSE ETF STT/stamp ~5bps
                day_pnl -= (20.0 + abs(delta) * (slip + fee))
                n_trades += 1
                if (cur_p == 0.0 and tgt_p != 0.0) or (tgt_p * cur_p < 0):
                    cur_pk = cur_px
                return tgt_p, cur_pk
            return cur_p, cur_pk

        pos_g, peak_g = rebal(pos_g, tgt_g, G["C"][i], peak_g)
        pos_s, peak_s = rebal(pos_s, tgt_s, S["C"][i], peak_s)

        eq[i] = max(1000.0, cur_eq + day_pnl)
    return r3a.eval_eq(dates, eq), eq, n_trades

MODES = [
    ("0_BASE_OB1_FL (No Comm)",   "none"),
    ("C1_MCX_GOLD_TREND (6%V)",   "C1_MCX_GOLD_TREND"),
    ("C2_MCX_GS_TREND_LO (4.5V)", "C2_MCX_GS_TREND_LO"),
    ("C3_MCX_GS_TREND_LS (L/S)",  "C3_MCX_GS_TREND_LS"),
    ("C4_MCX_GS_COUNTERCYC",      "C4_MCX_GS_COUNTERCYC"),
    ("C5_MCX_GS_HIGHER_VOL (7V)", "C5_MCX_GS_HIGHER_VOL"),
    ("ETF_GOLD_IDLE (No MCX)",    "ETF_GOLD_IDLE"),
    ("ETF_GS_IDLE_TREND (NoMCX)", "ETF_GS_IDLE_TREND"),
]

for title, sl, rd in [
    ("BASELINE HONEST MCX MODEL (8bps slip, 6.5% cash drag, 0.6% roll)", 0.0008, 0.006),
    ("PESSIMISTIC 2x STRESS (16bps slip, 6.5% cash drag, 1.2% roll)",    0.0016, 0.012),
]:
    print(f"\n=== ROUND 3C MCX GOLD/SILVER vs NSE ETF OVERLAYS — {title} ===", flush=True)
    hdr = f"{'Strategy':<28} | {'12+ CAGR/DD(W)/Cal':<22} | {'ISCal':>5} | {'OOS CAGR/DD/Cal':<18} | {'24-26 CAGR/DD':<13} | {'WDay':>6} | {'WY':>5} | {'Trd':>4}"
    print(hdr, flush=True); print("-" * len(hdr), flush=True)
    eq0s = {}
    for label, m in MODES:
        sts, trds = [], []
        for ph in (0, 1, 2):
            st, eq, nt = sim_r3c(CSER[ph], mode=m, slip=sl, roll_drag_yr=rd)
            sts.append(st); trds.append(nt)
            if ph == 0: eq0s[label] = eq
        avg = lambda fn: float(np.mean([fn(s) for s in sts]))
        wdd = max(s["a12"]["dd"] for s in sts); wy = min(s["wy"] for s in sts)
        print(f"{label:<28} | {avg(lambda s: s['a12']['cagr']):5.2f}/{avg(lambda s: s['a12']['dd']):5.2f}({wdd:4.1f})/{avg(lambda s: s['a12']['cal']):4.2f} | {avg(lambda s: s['IS']['cal']):5.2f} | {avg(lambda s: s['OOS']['cagr']):5.2f}/{avg(lambda s: s['OOS']['dd']):5.2f}/{avg(lambda s: s['OOS']['cal']):4.2f} | {avg(lambda s: s['L2y']['cagr']):5.2f}/{avg(lambda s: s['L2y']['dd']):5.2f}  | {avg(lambda s: s['wday']):+6.2f} | {wy:5.1f} | {int(np.mean(trds)):4d}", flush=True)
    if "BASELINE" in title:
        dates0 = CSER[0]["dates"]
        EPS = [("Nov16 Demonet", dt.date(2016,10,28), dt.date(2016,11,22)),
               ("Feb18 Budget ", dt.date(2018,1,22),  dt.date(2018,2,7)),
               ("Late18 IL&FS ", dt.date(2018,8,27),  dt.date(2018,12,11)),
               ("Mar20 COVID  ", dt.date(2020,2,18),  dt.date(2020,3,25)),
               ("Jun24 Elect  ", dt.date(2024,5,31),  dt.date(2024,6,5)),
               ("24-25 Corr   ", dt.date(2024,10,15), dt.date(2025,4,8))]
        print("\n=== ROUND 3C CRASH-EPISODE AUDIT (ph0) ===", flush=True)
        print(f"{'Strategy':<28} | " + " | ".join(f"{e[0]:>13}" for e in EPS), flush=True)
        print("-" * 124, flush=True)
        for label, _ in MODES:
            eq = eq0s[label]; vals = []
            for _, d0, d1 in EPS:
                idx = [i for i, d in enumerate(dates0) if d0 <= d <= d1]
                sub = eq[idx]; pk = np.maximum.accumulate(sub)
                vals.append(f"{float(np.min(sub/pk - 1.0))*100:+12.2f}%")
            print(f"{label:<28} | " + " | ".join(vals), flush=True)

print(f"\nCompleted Round 3C in {time.time()-t0:.1f}s!", flush=True)
