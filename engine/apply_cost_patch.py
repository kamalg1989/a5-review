#!/usr/bin/env python3
"""Idempotent patch to positional_engine_cashlab.py adding:
- pos_dp_charge_override (default None -> inert)
- pos_qty0_backfill (default False -> inert)
- Pure instrumentation in save_diag (cost_stats + orders_by_day), zero effect on equity/trades.
"""
import sys

P = '/root/a5lab/cash_lab/positional_engine_cashlab.py'
src = open(P).read()
if 'pos_qty0_backfill' in src:
    print('ALREADY PATCHED')
    sys.exit(0)

# 1. Read new default-off flags + init cost_stats
t1 = '''    buy_delay_days = int(_pp.get("pos_buy_delay_days") or 0)
    buy_delay_ref = str(_pp.get("pos_buy_delay_ref") or "signal").lower()'''
r1 = '''    buy_delay_days = int(_pp.get("pos_buy_delay_days") or 0)
    buy_delay_ref = str(_pp.get("pos_buy_delay_ref") or "signal").lower()
    _dp_ov = _pp.get("pos_dp_charge_override")
    dp_charge_override = float(_dp_ov) if _dp_ov is not None else None
    qty0_backfill = bool(_pp.get("pos_qty0_backfill") or False)
    cost_stats = {
        "qty0_skips": 0, "qty0_backfills": 0,
        "qty0_by_yr": {}, "buys_by_yr": {}, "sells_by_yr": {},
        "dp_by_yr": {}, "charges_by_yr": {}, "slip_by_yr": {},
        "buy_vals_by_yr": {}, "orders_by_day": {},
    }'''
assert src.count(t1) == 1, f't1 count={src.count(t1)}'
src = src.replace(t1, r1, 1)

# 2. Apply dp_charge_override (inert when None)
t2 = '''        "dp_charge": float(run["dp_charge"]),'''
r2 = '''        "dp_charge": (dp_charge_override if dp_charge_override is not None else float(run["dp_charge"])),'''
assert src.count(t2) == 1, f't2 count={src.count(t2)}'
src = src.replace(t2, r2, 1)

# 3. Record sell cost_stats & orders_by_day in close_out (inert on pnl)
t3 = '''        net = round(exit_px * (1 - exit_slip / 100), 2)
        imp_sell = None
        if impact_coef is not None:
            imp_sell = await _impact_pct(sym, when, exit_px * h["qty"])
            _base = net
            net = round(_base * (1 - imp_sell / 100), 2)
            _impact_book("sell", imp_sell, (_base - net) * h["qty"])
        pnl = (net - h["entry"]) * h["qty"] - _leg_cost(net * h["qty"], True, cfg)'''
r3 = '''        net = round(exit_px * (1 - exit_slip / 100), 2)
        _sell_slip_rs = (exit_px - net) * h["qty"]
        imp_sell = None
        if impact_coef is not None:
            imp_sell = await _impact_pct(sym, when, exit_px * h["qty"])
            _base = net
            net = round(_base * (1 - imp_sell / 100), 2)
            _impact_book("sell", imp_sell, (_base - net) * h["qty"])
        _sell_leg_c = _leg_cost(net * h["qty"], True, cfg)
        if save_diag:
            _sy = str(when.year)
            cost_stats["sells_by_yr"][_sy] = cost_stats["sells_by_yr"].get(_sy, 0) + 1
            cost_stats["dp_by_yr"][_sy] = cost_stats["dp_by_yr"].get(_sy, 0.0) + cfg["dp_charge"]
            cost_stats["charges_by_yr"][_sy] = cost_stats["charges_by_yr"].get(_sy, 0.0) + _sell_leg_c
            cost_stats["slip_by_yr"][_sy] = cost_stats["slip_by_yr"].get(_sy, 0.0) + _sell_slip_rs
            _od = when.isoformat()
            _oc = cost_stats["orders_by_day"].get(_od)
            if _oc is None: cost_stats["orders_by_day"][_od] = [0, 1]
            else: _oc[1] += 1
        pnl = (net - h["entry"]) * h["qty"] - _sell_leg_c'''
assert src.count(t3) == 1, f't3 count={src.count(t3)}'
src = src.replace(t3, r3, 1)

# 4. Handle qty <= 0 logging + opt-in backfill (before AND after impact), plus buy cost_stats
t4 = '''                    entry = round(gross * (1 + slip / 100), 2)
                    qty = int(alloc / entry)
                    if qty <= 0:
                        continue
                    sma = float(sma_by_sym.get(sym) or 0)
                    if entry_pattern is not None:
                        # queue it instead of buying; the daily block above fills
                        # it when the entry technique triggers within the window
                        _k = min(i + (entry_wait_days or rebalance_days), len(days) - 1)
                        pending[sym] = {"alloc": alloc, "sma": sma,
                                        "rank": (want.index(sym) + 1) if sym in want else _rank_of.get(sym, 0),
                                        "signal_day": day, "expires": days[_k]}
                        if probe_frac is not None:
                            pending[sym]["probe_full"] = full_alloc_rs
                        continue
                    imp = None
                    if impact_coef is not None:
                        imp = await _impact_pct(sym, fill_day, entry * qty)
                        _base = entry
                        entry = round(_base * (1 + imp / 100), 2)
                        qty = int(alloc / entry)
                        if qty <= 0:
                            continue
                        _impact_book("buy", imp, (entry - _base) * qty)'''
r4 = '''                    entry = round(gross * (1 + slip / 100), 2)
                    _buy_entry_pre_imp = entry
                    qty = int(alloc / entry)
                    if qty <= 0:
                        cost_stats["qty0_skips"] += 1
                        _qy = str(fill_day.year)
                        cost_stats["qty0_by_yr"][_qy] = cost_stats["qty0_by_yr"].get(_qy, 0) + 1
                        if qty0_backfill:
                            while _spare:
                                _nxtsym = _spare.pop(0)
                                if _nxtsym in holdings or any(w[0] == _nxtsym for w in _work):
                                    continue
                                _work.append((_nxtsym, alloc))
                                cost_stats["qty0_backfills"] += 1
                                break
                        continue
                    sma = float(sma_by_sym.get(sym) or 0)
                    if entry_pattern is not None:
                        # queue it instead of buying; the daily block above fills
                        # it when the entry technique triggers within the window
                        _k = min(i + (entry_wait_days or rebalance_days), len(days) - 1)
                        pending[sym] = {"alloc": alloc, "sma": sma,
                                        "rank": (want.index(sym) + 1) if sym in want else _rank_of.get(sym, 0),
                                        "signal_day": day, "expires": days[_k]}
                        if probe_frac is not None:
                            pending[sym]["probe_full"] = full_alloc_rs
                        continue
                    imp = None
                    if impact_coef is not None:
                        imp = await _impact_pct(sym, fill_day, entry * qty)
                        _base = entry
                        entry = round(_base * (1 + imp / 100), 2)
                        qty = int(alloc / entry)
                        if qty <= 0:
                            cost_stats["qty0_skips"] += 1
                            _qy = str(fill_day.year)
                            cost_stats["qty0_by_yr"][_qy] = cost_stats["qty0_by_yr"].get(_qy, 0) + 1
                            if qty0_backfill:
                                while _spare:
                                    _nxtsym = _spare.pop(0)
                                    if _nxtsym in holdings or any(w[0] == _nxtsym for w in _work):
                                        continue
                                    _work.append((_nxtsym, alloc))
                                    cost_stats["qty0_backfills"] += 1
                                    break
                            continue
                        _impact_book("buy", imp, (entry - _base) * qty)
                    if save_diag:
                        _by = str(fill_day.year)
                        cost_stats["buys_by_yr"][_by] = cost_stats["buys_by_yr"].get(_by, 0) + 1
                        if charge_buy_costs:
                            cost_stats["charges_by_yr"][_by] = cost_stats["charges_by_yr"].get(_by, 0.0) + _leg_cost(entry * qty, False, cfg)
                        cost_stats["slip_by_yr"][_by] = cost_stats["slip_by_yr"].get(_by, 0.0) + (_buy_entry_pre_imp - gross) * qty
                        cost_stats["buy_vals_by_yr"].setdefault(_by, []).append(round(entry * qty, 2))
                        _od = fill_day.isoformat()
                        _oc = cost_stats["orders_by_day"].get(_od)
                        if _oc is None: cost_stats["orders_by_day"][_od] = [1, 0]
                        else: _oc[0] += 1'''
assert src.count(t4) == 1, f't4 count={src.count(t4)}'
src = src.replace(t4, r4, 1)

# 5. Save cost_stats & imp_stats in diag JSON
t5 = '''                _djson.dump(dict(daily=diag_daily, ev=diag_ev, top_n=top_n,
                                 rebalance_days=rebalance_days, phase=phase_days), _df)'''
r5 = '''                cost_stats["impact_rs"] = round(float(imp_stats["rupees"]), 2)
                cost_stats["cfg"] = dict(cfg, slip=slip, exit_slip=exit_slip, qty0_backfill=qty0_backfill)
                _djson.dump(dict(daily=diag_daily, ev=diag_ev, top_n=top_n,
                                 rebalance_days=rebalance_days, phase=phase_days,
                                 cost_stats=cost_stats), _df)'''
assert src.count(t5) == 1, f't5 count={src.count(t5)}'
src = src.replace(t5, r5, 1)

open(P, 'w').write(src)
print('PATCHED SUCCESSFULLY')
