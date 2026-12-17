#!/usr/bin/env python3
"""Fetch real ^NSEI and ^INDIAVIX daily OHLC (2011-2026) and align with real a5lab VAL2_OB1_FL (3 offsets) curves & daily idle cash."""
import datetime as dt, glob, json, urllib.parse, urllib.request
import numpy as np

def fetch_yahoo(sym):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=15y&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read())["chart"]["result"][0]
    ts = d["timestamp"]
    q = d["indicators"]["quote"][0]
    out = {}
    for i, t in enumerate(ts):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if c is None or c <= 0: continue
        # Yahoo timestamps for NSE are 09:15 IST (03:45 UTC), so UTC date == IST trading date
        day = dt.datetime.utcfromtimestamp(t).date().isoformat()
        out[day] = [float(o or c), float(h or c), float(l or c), float(c)]
    return out

nsei = fetch_yahoo("^NSEI")
vix = fetch_yahoo("^INDIAVIX")
print(f"Fetched ^NSEI: {len(nsei)} days ({min(nsei)}..{max(nsei)}), ^INDIAVIX: {len(vix)} days ({min(vix)}..{max(vix)})")

# Load BREADTH_200 and BREADTH_50 from outbox_lab cache
ob_meta = json.load(open("/root/a5lab/outbox_lab/cache/meta.json"))
ob_npz = np.load("/root/a5lab/outbox_lab/cache/market.npz", allow_pickle=True)
b200_map = {d: float(v) for d, v in zip(ob_meta["dates"], ob_npz["BREADTH_200"])}
b50_map = {d: float(v) for d, v in zip(ob_meta["dates"], ob_npz["BREADTH_50"])}

# Rebuild daily combined equity AND daily invested/idle cash for VAL2_OB1_FL (ph0, ph1, ph2)
# Check if ob_diag exists or rebuild from VAL2_OB1_FL curves + OB1_DF11_VT10_BF invested fraction!
import asyncpg, asyncio
async def load_ob1_fl():
    conn = await asyncpg.connect(database="a5lab", host="/var/run/postgresql")
    offsets = {}
    for ph in (0, 1, 2):
        res = json.load(open(f"/root/a5lab/results/VAL2_OB1_FL/ph{ph}.json"))
        rid = int(res["run_id"])
        cfiles = sorted(glob.glob(f"/root/a5lab/agy_lab/curves/VAL2_OB1_FL_ph{ph}_p*.json"))
        # Combined MTM curve across all 6 tranches
        tr_maps = []
        for cf in cfiles:
            raw = json.load(open(cf))
            tr_maps.append({p[0]: float(p[1]) for p in raw})
        common_d = sorted(set.intersection(*[set(m.keys()) for m in tr_maps]))
        # Average across tranches (each tranche starts at 15L in backtest_equity_cache -> average = 15L book!)
        eq_map = {d: float(np.mean([m[d] for m in tr_maps])) for d in common_d}
        # Exact invested cost basis per day from backtest_trades for this run_id!
        trades = await conn.fetch("""
            SELECT entry_fill_date, exit_date, entry_fill_price, quantity
            FROM backtest_trades
            WHERE run_id = $1 AND exit_reason <> 'TOPUP_SPLIT' AND entry_fill_date IS NOT NULL
        """, rid)
        # Difference array over common_d index (6 tranches summed, so divide by 6!)
        d_to_i = {d: i for i, d in enumerate(common_d)}
        diff = np.zeros(len(common_d) + 1, dtype=np.float64)
        for tr_r in trades:
            ed = tr_r["entry_fill_date"].isoformat()
            xd = tr_r["exit_date"].isoformat() if tr_r["exit_date"] else common_d[-1]
            cost = float(tr_r["entry_fill_price"] or 0) * int(tr_r["quantity"] or 0) / 6.0
            if ed in d_to_i:
                diff[d_to_i[ed]] += cost
            # exit frees capital on exit_date
            if xd in d_to_i:
                diff[d_to_i[xd]] -= cost
        inv_arr = np.maximum(0.0, np.cumsum(diff[:-1]))
        inv_map = {d: float(inv_arr[i]) for i, d in enumerate(common_d)}
        offsets[str(ph)] = {"dates": common_d, "eq": [eq_map[d] for d in common_d], "inv": [inv_map[d] for d in common_d]}
        # Print avg invested % 2012+
        inv_pct = [min(1.0, inv_map[d] / max(eq_map[d], 1.0)) * 100 for d in common_d if d >= "2012-01-01"]
        print(f"VAL2_OB1_FL ph{ph} (run_id={rid}): {len(common_d)} days, avg invested={np.mean(inv_pct):.1f}%, idle cash={100-np.mean(inv_pct):.1f}%")
    await conn.close()
    return offsets

offsets = asyncio.run(load_ob1_fl())
json.dump({"nsei": nsei, "vix": vix, "b200": b200_map, "b50": b50_map, "ob1_fl": offsets},
          open("/root/a5lab/options_lab/opt_data.json", "w"))
print("Saved /root/a5lab/options_lab/opt_data.json OK")
