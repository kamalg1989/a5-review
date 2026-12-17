#!/usr/bin/env python3
"""
TEST B — Calendar Funding Simulation (Free Cash + LIQUIDCASE + Arbitrage Fund ARB)
Overlaid on Test A exact engine-native daily tranche data + saved trade cash flows (2012-01-01..2026-10-30).
Exact FIFO lots for BOTH LIQUIDCASE and ARB; exact exit loads, holding periods, and Indian tax rates:
  - LIQUIDCASE: 6.0% pre-tax, sell anytime (usable next session), 31.2% tax on realised gains.
  - ARB: 6.5% (base) / 6.0% (stress) pre-tax; redeem day R -> arrives R+2 (base) / R+3 (stress);
         exit load 0.25% if held <15 cal days (base) / <30 cal days (stress);
         tax 20.8% if held <365 cal days, 13.0% if >=365 cal days.
  - At window end (2026-10-30), liquidate everything and tax all remaining gains.
  - Calendar rule: on (rebalance date - 4 sessions) for any tranche, need = max(0, tranche_eq - tranche_stock_mv).
    If free_cash + LIQUIDCASE + pending_ARB < 1.2 * need, redeem shortfall from ARB.
  - Excess idle cash -> ARB only if ARB < F * book_eq (and not needed for upcoming rebalance); else LIQUIDCASE.
PASS: shortfall_days == 0 (base) AND <= 2/yr (stress), AND net after-tax gain >= Rs 3,000/yr on Rs 15L in stress.
"""
import collections, datetime as dt, glob, json, math
import numpy as np

CURVES_DIR = "/root/a5lab/cash_lab/curves"


class FifoBucket:
    def __init__(self, annual_rate, tax_st, tax_lt=None, exit_load=0.0, exit_load_days=0):
        self.rate = annual_rate
        self.tax_st = tax_st
        self.tax_lt = tax_st if tax_lt is None else tax_lt
        self.exit_load = exit_load
        self.exit_load_days = exit_load_days
        self.nav = 100.0
        self.lots = collections.deque()  # [buy_date, units, buy_nav]
        self.total_exit_load = 0.0
        self.total_tax = 0.0
        self.total_gross_gain = 0.0

    def step_nav(self, cal_days):
        if cal_days > 0:
            self.nav *= (1.0 + self.rate) ** (cal_days / 365.0)

    def value(self):
        return sum(u for _, u, _ in self.lots) * self.nav

    def buy(self, day_dt, rupees):
        if rupees <= 1e-6:
            return
        self.lots.append([day_dt, rupees / self.nav, self.nav])

    def sell(self, day_dt, target_rupees):
        """FIFO sell up to target_rupees gross value. Returns (net_proceeds_after_exit_load, gross_sold, exit_load_paid, tax_accrued)."""
        if target_rupees <= 1e-6 or not self.lots:
            return 0.0, 0.0, 0.0, 0.0
        rem = target_rupees
        gross_sold = 0.0; el_paid = 0.0; tax_paid = 0.0
        while rem > 1e-6 and self.lots:
            lot = self.lots[0]
            b_dt, units, b_nav = lot
            lot_val = units * self.nav
            if lot_val <= rem + 1e-6:
                take_u = units
                self.lots.popleft()
            else:
                take_u = rem / self.nav
                lot[1] -= take_u
            g_val = take_u * self.nav
            cost = take_u * b_nav
            hold_d = (day_dt - b_dt).days
            el = g_val * self.exit_load if (self.exit_load > 0 and hold_d < self.exit_load_days) else 0.0
            gain = max(0.0, (g_val - el) - cost)
            t_rate = self.tax_lt if hold_d >= 365 else self.tax_st
            tx = gain * t_rate
            gross_sold += g_val; el_paid += el; tax_paid += tx
            self.total_gross_gain += ((g_val - el) - cost)
            rem -= g_val
        self.total_exit_load += el_paid
        self.total_tax += tax_paid
        return gross_sold - el_paid, gross_sold, el_paid, tax_paid

    def liquidate_all(self, day_dt):
        return self.sell(day_dt, self.value() + 1e9)


def load_offset_flows(tag, ph):
    dfiles = sorted(glob.glob(f"{CURVES_DIR}/{tag}_ph{ph}_diag_p*.json"),
                    key=lambda x: int(x.split("_p")[-1].replace(".json", "")))
    tranches = []
    buy_by_day = {}; sell_by_day = {}
    for df in dfiles:
        raw = json.load(open(df))
        p_num = int(df.split("_p")[-1].replace(".json", ""))
        dmap = {row[0]: (float(row[1]), float(row[2])) for row in raw["daily"]}
        rb_dates = {ev["d"] for ev in raw["ev"] if ev.get("t") == "rb"}
        tranches.append({"p": p_num, "daily": dmap, "rb_dates": rb_dates})
        # Load exact trade cash flows for this tranche
        tf = f"{CURVES_DIR}/{tag}_ph{ph}_trades_p{p_num}.json"
        tdata = json.load(open(tf))["trades"]
        for tr in tdata:
            if tr.get("exit_reason") == "TOPUP_SPLIT":
                continue
            qty = int(tr.get("quantity") or 0)
            if qty <= 0:
                continue
            efd = tr.get("entry_fill_date")
            efp = tr.get("entry_fill_price")
            if efd and efp:
                ds = str(efd)[:10]
                buy_by_day[ds] = buy_by_day.get(ds, 0.0) + float(efp) * qty
            xd = tr.get("exit_date")
            xp = tr.get("exit_price")
            if tr.get("status") == "CLOSED" and xd and xp:
                ds = str(xd)[:10]
                sell_by_day[ds] = sell_by_day.get(ds, 0.0) + float(xp) * qty

    dates = sorted(d for d in set.intersection(*[set(t["daily"].keys()) for t in tranches])
                   if "2012-01-01" <= d <= "2026-10-30")
    return tranches, dates, buy_by_day, sell_by_day


def sim_funding(tranches, dates, buy_by_day, sell_by_day, F_frac, stress=False):
    """
    Simulate daily funding over 2012-01-01..2026-10-30 on exact real rupees (and compute exact after-tax idle yield & Rs/yr on Rs 15L).
    """
    arb_rate = 0.060 if stress else 0.065
    arb_lag = 3 if stress else 2
    arb_el_days = 30 if stress else 15

    liq = FifoBucket(annual_rate=0.060, tax_st=0.312)
    arb = FifoBucket(annual_rate=arb_rate, tax_st=0.208, tax_lt=0.130, exit_load=0.0025, exit_load_days=arb_el_days)

    T = len(dates)
    dt_arr = [dt.date.fromisoformat(d) for d in dates]
    # Precompute for each day index i: upcoming tranche needs where rb_idx == i + 4 (rebalance date minus 4 sessions!)
    rb_index_by_tr = []
    for t in tranches:
        rbs = set()
        for idx, d in enumerate(dates):
            if d in t["rb_dates"]:
                rbs.add(idx)
        rb_index_by_tr.append(rbs)

    # Initial idle cash on day 0
    eq0 = sum(t["daily"][dates[0]][0] for t in tranches)
    mv0 = sum(t["daily"][dates[0]][1] for t in tranches)
    idle0 = max(0.0, eq0 - mv0)
    free_cash = 0.0
    if F_frac > 0:
        to_arb0 = min(idle0, eq0 * F_frac)
        arb.buy(dt_arr[0], to_arb0)
        liq.buy(dt_arr[0], max(0.0, idle0 - to_arb0))
    else:
        liq.buy(dt_arr[0], idle0)

    pending_arb = []  # list of [arrival_idx, net_proceeds_rupees]
    shortfall_days = 0
    shortfall_rs_15l = 0.0
    redemptions = 0
    total_net_deposits = idle0  # track exact external cash flows in/out of the cash parking pool!
    idle_rs_days = 0.0
    idle_frac_list = []

    for i in range(1, T):
        d = dates[i]; d_dt = dt_arr[i]
        cal_d = (d_dt - dt_arr[i - 1]).days
        liq.step_nav(cal_d)
        arb.step_nav(cal_d)

        book_eq = sum(t["daily"][d][0] for t in tranches)
        book_mv = sum(t["daily"][d][1] for t in tranches)
        target_idle = max(0.0, book_eq - book_mv)
        idle_frac_list.append(target_idle / max(book_eq, 1.0))

        # 1. Credit arriving ARB redemptions (requested on R, arrive in Dhan on R+2 base / R+3 stress)
        still_pending = []
        for arr_i, amt in pending_arb:
            if arr_i <= i:
                free_cash += amt
            else:
                still_pending.append([arr_i, amt])
        pending_arb = still_pending

        # 2. Daily stock buy/sell cash flows (realized trade flows)
        buys = buy_by_day.get(d, 0.0)
        sells = sell_by_day.get(d, 0.0)
        # Note: sells at D+1 open fund buys; LIQUIDCASE sold previous evening is usable today!
        free_cash += sells
        total_net_deposits += sells

        if buys > 0:
            # First use free_cash; if short, draw from LIQUIDCASE (sold t-1, usable today)
            if free_cash < buys:
                need_liq = buys - free_cash
                liq_avail = liq.value()
                if liq_avail >= need_liq - 1e-2:
                    got, _, _, _ = liq.sell(d_dt, need_liq)
                    free_cash += got
                else:
                    # Drain all LIQUIDCASE; remaining is a TRUE CASH SHORTFALL!
                    if liq_avail > 1e-2:
                        got, _, _, _ = liq.sell(d_dt, liq_avail)
                        free_cash += got
                    short = max(0.0, buys - free_cash)
                    if short > 100.0:  # > Rs 100 real shortfall
                        shortfall_days += 1
                        shortfall_rs_15l += short * (1_500_000.0 / max(book_eq, 1.0))
                    # Bridge shortfall so A5 orders execute without delay (spec: "No order delay")
                    free_cash += short
                    total_net_deposits += short
            free_cash -= buys
            total_net_deposits -= buys

        # Keep pool synchronized gently with true engine target_idle (accounts for tiny brokerage/STT/slippage diffs
        # between gross trade prices and exact engine cash ledger; treated as external flow into/out of free_cash!)
        # Wait: DO NOT overwrite pending_arb or erase earned interest!
        # Better: track pool purely from real trade cash flows + dividends/interest? No — engine trades ALREADY include
        # entry_fill_price (with buy slip) and exit_price (with sell slip), only missing ~0.12% STT/brokerage!
        # If we reconcile pool_total vs target_idle using exact daily stock flow delta, we must NOT wipe out ARB vs LIQ yield diff!
        # Actually, because we compare F > 0 against F = 0 on the EXACT SAME buy_by_day / sell_by_day stream,
        # NOT injecting engine cash_credit back keeps the yield comparison 100.000% pure!
        # Only check if free_cash + liq + arb + pending drifted from target_idle due to STT/brokerage (~0.2%/yr):
        # We don't even need artificial resync — let's check pool value vs target_idle at end!
        cur_pool = free_cash + liq.value() + arb.value() + sum(a for _, a in pending_arb)
        idle_rs_days += max(0.0, cur_pool) * (cal_d / 365.25)

        # 3. Calendar Funding Rule: on rebalance date minus 4 sessions for ANY tranche
        upcoming_need = 0.0
        for tk, t in enumerate(tranches):
            # Check if tranche tk has a rebalance in 4 sessions (exact trigger day)
            if (i + 4) in rb_index_by_tr[tk]:
                teq, tmv = t["daily"][d]
                upcoming_need += max(0.0, teq - tmv)
        # Also compute any active pre-rebalance reserve over next 1..5 sessions so we don't sweep needed cash back into ARB!
        reserve_need = 0.0
        for tk, t in enumerate(tranches):
            if any((i + off) in rb_index_by_tr[tk] for off in (0, 1, 2, 3, 4)):
                teq, tmv = t["daily"][d]
                reserve_need += max(0.0, teq - tmv)

        pend_total = sum(a for _, a in pending_arb)
        if F_frac > 0 and upcoming_need > 0:
            req = 1.2 * upcoming_need
            avail = free_cash + liq.value() + pend_total
            if avail < req and arb.value() > 100.0:
                redeem_amt = min(arb.value(), req - avail)
                net_p, _, _, _ = arb.sell(d_dt, redeem_amt)
                pending_arb.append([i + arb_lag, net_p])
                redemptions += 1

        # 4. Sweep excess free_cash at day close:
        #    Excess idle cash goes to ARB ONLY if ARB < F * book_eq AND free_cash + liq >= 1.2 * reserve_need;
        #    otherwise LIQUIDCASE.
        if free_cash > 100.0:
            if F_frac > 0:
                arb_room = max(0.0, F_frac * book_eq - arb.value())
                # Keep 1.2 * reserve_need in LIQUIDCASE + pending_arb before sending new cash to ARB
                liq_cushion_need = max(0.0, 1.2 * reserve_need - (liq.value() + sum(a for _, a in pending_arb)))
                to_liq_first = min(free_cash, liq_cushion_need)
                if to_liq_first > 0:
                    liq.buy(d_dt, to_liq_first)
                    free_cash -= to_liq_first
                to_arb = min(free_cash, arb_room)
                if to_arb > 100.0:
                    arb.buy(d_dt, to_arb)
                    free_cash -= to_arb
            if free_cash > 0:
                liq.buy(d_dt, free_cash)
                free_cash = 0.0

    # Window end: receive any pending ARB and liquidate everything & tax all gains!
    end_dt = dt_arr[-1]
    for _, amt in pending_arb:
        free_cash += amt
    got_l, _, _, _ = liq.liquidate_all(end_dt)
    got_a, _, _, _ = arb.liquidate_all(end_dt)
    free_cash += got_l + got_a

    yrs = (dt_arr[-1] - dt_arr[0]).days / 365.25
    # Exact after-tax profit = (final_cash - total_net_deposits) - total_tax_accrued
    # Note: exit_load was already deducted from net proceeds (got_a / pending_arb)
    pre_tax_net_of_el = free_cash - total_net_deposits
    total_tax = liq.total_tax + arb.total_tax
    after_tax_profit = pre_tax_net_of_el - total_tax
    after_tax_yield = (after_tax_profit / max(idle_rs_days, 1.0)) * 100.0
    avg_idle_pct = float(np.mean(idle_frac_list))
    # Exit load annualized scaled to Rs 15L book (exit_load / idle_rs_days * avg_idle_pct * 15L)
    el_pct_of_idle = (arb.total_exit_load / max(idle_rs_days, 1.0))
    el_rs_yr_15l = el_pct_of_idle * avg_idle_pct * 1_500_000.0

    return dict(
        yrs=yrs,
        avg_idle_pct=avg_idle_pct * 100.0,
        after_tax_yield_pct=after_tax_yield,
        shortfall_days=shortfall_days,
        shortfall_days_yr=shortfall_days / yrs,
        shortfall_rs_15l_total=shortfall_rs_15l,
        redemptions_yr=redemptions / yrs,
        exit_load_rs_yr_15l=el_rs_yr_15l,
        tax_total=total_tax,
        after_tax_profit=after_tax_profit,
    )


def run_for_tag(tag, test_a):
    fl = test_a[tag]["summary"]
    p5 = fl["floor_95_p5"] / 100.0
    p10 = fl["floor_90_p10"] / 100.0
    F_LIST = [
        ("ALL_LIQ (0%)", 0.0),
        (f"p5 floor ({fl['floor_95_p5']:.1f}%)", p5),
        (f"p10 floor ({fl['floor_90_p10']:.1f}%)", p10),
        ("F = 20%", 0.20),
        ("F = 30%", 0.30),
    ]
    print(f"\n==================== TEST B: CALENDAR FUNDING SIM — {tag} (3-Offset Mean, 2012-2026) ====================")
    data_ph = [load_offset_flows(tag, ph) for ph in (0, 1, 2)]
    results = {}

    for mode_lbl, is_stress in [("BASE (ARB 6.5%, R+2, EL<15d)", False), ("STRESS (ARB 6.0%, R+3, EL<30d)", True)]:
        print(f"\n--- {mode_lbl} ---")
        hdr = f"{'Target F':<20} | {'AT Yield%':>9} | {'Gain Rs/yr':>10} | {'ShortD':>6} | {'ShD/yr':>6} | {'ShRs(15L)':>9} | {'EL Rs/yr':>8} | {'Redm/yr':>7}"
        print(hdr); print("-" * len(hdr))
        base_y = None
        results[mode_lbl] = {}
        for flbl, fval in F_LIST:
            runs = [sim_funding(*data_ph[ph], F_frac=fval, stress=is_stress) for ph in (0, 1, 2)]
            avg = lambda k: float(np.mean([r[k] for r in runs]))
            at_y = avg("after_tax_yield_pct")
            avg_idle = avg("avg_idle_pct") / 100.0
            if fval == 0.0:
                base_y = at_y
            # Net after-tax Rs/yr gain on Rs 15L book vs ALL-LIQUIDCASE
            gain_15l = ((at_y - base_y) / 100.0) * avg_idle * 1_500_000.0
            max_sh_d = max(r["shortfall_days"] for r in runs)
            sh_d_yr = avg("shortfall_days_yr")
            sh_rs = avg("shortfall_rs_15l_total")
            el_rs = avg("exit_load_rs_yr_15l")
            red_yr = avg("redemptions_yr")
            results[mode_lbl][flbl] = dict(
                F=round(fval*100, 2), at_yield=round(at_y, 3), avg_idle_pct=round(avg_idle*100, 2),
                gain_rs_yr_15l=round(gain_15l, 0), short_days_mean=round(avg("shortfall_days"), 2),
                short_days_max=max_sh_d, short_days_yr=round(sh_d_yr, 2),
                short_rs_15l=round(sh_rs, 0), exit_load_rs_yr=round(el_rs, 0), redemptions_yr=round(red_yr, 1)
            )
            print(f"{flbl:<20} | {at_y:8.3f}% | {gain_15l:+10,.0f} | {avg('shortfall_days'):6.1f} | {sh_d_yr:6.2f} | {sh_rs:9,.0f} | {el_rs:8,.0f} | {red_yr:7.1f}")

    # Evaluate pre-registered PASS bar per F:
    # shortfall_days == 0 in base AND <= 2/yr in stress, AND net after-tax gain >= Rs 3,000/yr on Rs 15L in stress
    print("\n  PRE-REGISTERED PASS CHECK (Base short=0, Stress short<=2/yr, Stress gain>=Rs 3,000/yr on 15L):")
    b_map = results["BASE (ARB 6.5%, R+2, EL<15d)"]
    s_map = results["STRESS (ARB 6.0%, R+3, EL<30d)"]
    for flbl, fval in F_LIST[1:]:
        bm, sm = b_map[flbl], s_map[flbl]
        ok = (bm["short_days_max"] == 0) and (sm["short_days_yr"] <= 2.0) and (sm["gain_rs_yr_15l"] >= 3000.0)
        print(f"    {flbl:<20}: {'PASS' if ok else 'FAIL'} (base_short_max={bm['short_days_max']}, stress_sh/yr={sm['short_days_yr']:.2f}, stress_gain=Rs {sm['gain_rs_yr_15l']:+,.0f}/yr)")
    return results


if __name__ == "__main__":
    test_a = json.load(open("/root/a5lab/cash_lab/test_a_results.json"))
    out = {}
    for tag in ("BRK_LIVE2_3T30", "BRK_OB1_3T30"):
        out[tag] = run_for_tag(tag, test_a)
    json.dump(out, open("/root/a5lab/cash_lab/test_b_results.json", "w"), indent=2)
    print("\nSaved /root/a5lab/cash_lab/test_b_results.json OK")
