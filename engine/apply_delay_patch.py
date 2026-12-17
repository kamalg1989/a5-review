#!/usr/bin/env python3
"""
Apply default-off buy-delay patch (pos_buy_delay_days=0, pos_buy_delay_ref='signal')
ONLY to /root/a5lab/cash_lab/positional_engine_cashlab.py (never touches /root/a5lab/backend/).
When pos_buy_delay_days == 0 (default), EVERY code path is 100% unchanged!
"""
p = "/root/a5lab/cash_lab/positional_engine_cashlab.py"
src = open(p).read()

# 1. Read pos_buy_delay_days & pos_buy_delay_ref right after trig_ref_days
anchor1 = '    trig_ref_days = int(_pp.get("pos_trigger_ref_days") or 0) or None\n'
assert anchor1 in src, "anchor1 not found!"
patch1 = anchor1 + (
    '    buy_delay_days = int(_pp.get("pos_buy_delay_days") or 0)\n'
    '    buy_delay_ref = str(_pp.get("pos_buy_delay_ref") or "signal").lower()\n'
)

# 2. Shift buy placement day & carry window (and ref_high if buy_delay_ref=='prev') ONLY when buy_delay_days > 0
anchor2 = '''                fills = {r["symbol"]: r for r in await pool.fetch(
                    "SELECT symbol, open, low, close, high FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2",
                    cand, nxt)}
                # Sessions the resting order can fire in: the execution session,
                # plus pos_trigger_carry_days more if the order is left resting.
                trig_sessions = [(nxt, fills)]
                ref_close: dict = {}
                ref_high: dict = {}
                if trig_pct is not None:
                    _refrows = await pool.fetch(
                        "SELECT symbol, close, high FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", cand, day)
                    ref_close = {r["symbol"]: float(r["close"]) for r in _refrows}
                    ref_high = {r["symbol"]: float(r["high"]) for r in _refrows if r["high"] is not None}
                    if trig_ref_days:
                        ref_high = {r["symbol"]: float(r["h"]) for r in await pool.fetch(
                            "SELECT symbol, max(high) AS h FROM ohlcv_data WHERE symbol = ANY($1) "
                            "AND time::date BETWEEN $2 AND $3 GROUP BY symbol",
                            cand, days[max(0, i - trig_ref_days + 1)], day) if r["h"] is not None}
                    for _j in (range(0) if brk_mode == "watch"
                               else range(i + 2, min(i + 2 + trig_carry, len(days)))):
                        _d = days[_j]
                        trig_sessions.append((_d, {r["symbol"]: r for r in await pool.fetch(
                            "SELECT symbol, open, low, high FROM ohlcv_data "
                            "WHERE symbol = ANY($1) AND time::date=$2", cand, _d)}))'''
assert anchor2 in src, "anchor2 not found!"
patch2 = '''                _place_idx = i + 1 + buy_delay_days
                _place_day = days[_place_idx] if _place_idx < len(days) else None
                fills = ({r["symbol"]: r for r in await pool.fetch(
                    "SELECT symbol, open, low, close, high FROM ohlcv_data "
                    "WHERE symbol = ANY($1) AND time::date=$2",
                    cand, _place_day)} if _place_day is not None else {})
                # Sessions the resting order can fire in: the placement session,
                # plus pos_trigger_carry_days more if the order is left resting.
                trig_sessions = [(_place_day, fills)] if _place_day is not None else []
                ref_close: dict = {}
                ref_high: dict = {}
                if trig_pct is not None and _place_day is not None:
                    _ref_day = days[_place_idx - 1] if (buy_delay_days > 0 and buy_delay_ref == "prev") else day
                    _refrows = await pool.fetch(
                        "SELECT symbol, close, high FROM ohlcv_data "
                        "WHERE symbol = ANY($1) AND time::date=$2", cand, _ref_day)
                    ref_close = {r["symbol"]: float(r["close"]) for r in _refrows}
                    ref_high = {r["symbol"]: float(r["high"]) for r in _refrows if r["high"] is not None}
                    if trig_ref_days:
                        ref_high = {r["symbol"]: float(r["h"]) for r in await pool.fetch(
                            "SELECT symbol, max(high) AS h FROM ohlcv_data WHERE symbol = ANY($1) "
                            "AND time::date BETWEEN $2 AND $3 GROUP BY symbol",
                            cand, days[max(0, i - trig_ref_days + 1)], day) if r["h"] is not None}
                    for _j in (range(0) if brk_mode == "watch"
                               else range(_place_idx + 1, min(_place_idx + 1 + trig_carry, len(days)))):
                        _d = days[_j]
                        trig_sessions.append((_d, {r["symbol"]: r for r in await pool.fetch(
                            "SELECT symbol, open, low, high FROM ohlcv_data "
                            "WHERE symbol = ANY($1) AND time::date=$2", cand, _d)}))'''

src2 = src.replace(anchor1, patch1, 1).replace(anchor2, patch2, 1)
assert src2 != src
open(p, "w").write(src2)
print("Patched /root/a5lab/cash_lab/positional_engine_cashlab.py cleanly (default pos_buy_delay_days=0)!")
