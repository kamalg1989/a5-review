#!/usr/bin/env python3
"""Lab backtest of A5 on the production engine copy (db a5lab). No LLM.
usage: run_bt.py <test_id> <phase_days>     (reads tests/<test_id>.json: {"template":32415,"overrides":{...},"end_date":"..."})
Writes results/<test_id>/ph<k>.json with full / IS(<2019) / OOS(>=2019) / last-2y metrics."""
import sys, json, asyncio, os, datetime as dt, math
sys.path.insert(0, "/root/a5lab/backend")
import asyncpg
from backtest.positional_engine import run_positional
from backtest.path_stats import build_mtm_curve
L = "/root/a5lab"
SKIP = {"id", "created_at", "completed_at", "progress_day", "progress_total_days", "error", "status"}

def metrics(days, eq, a=None, b=None):
    pts = [(d, e) for d, e in zip(days, eq) if (a is None or d >= a) and (b is None or d < b)]
    if len(pts) < 30: return None
    d0, e0 = pts[0]; d1, e1 = pts[-1]
    yrs = max((d1 - d0).days / 365.25, 1e-9)
    cagr = (e1 / e0) ** (1 / yrs) - 1
    peak, mdd = e0, 0.0
    for _, e in pts:
        peak = max(peak, e); mdd = max(mdd, 1 - e / peak)
    return dict(cagr=round(cagr * 100, 2), max_dd=round(mdd * 100, 2), calmar=round(cagr / mdd, 3) if mdd > 0 else None)

def yearly(days, eq):
    out, last = {}, {}
    for d, e in zip(days, eq): last[d.year] = e
    prev = eq[0]
    for y in sorted(last): out[y] = round((last[y] / prev - 1) * 100, 2); prev = last[y]
    return out

async def run_tranches(rid, pool):
    """Same tranche split as backtest/engine.py run_backtest (POSITIONAL branch), without importing the funnel/screen_gpt stack."""
    r = dict(await pool.fetchrow("SELECT * FROM backtest_runs WHERE id=$1", rid))
    tr = int(r.get("pos_tranches") or 1)
    if tr <= 1:
        await run_positional(r, pool); return
    rb = int(r.get("pos_rebalance_days") or 21)
    for k in range(tr):
        r2 = dict(r); r2["capital"] = float(r["capital"]) / tr
        if r.get("contrib_amount") is not None: r2["contrib_amount"] = float(r["contrib_amount"]) / tr
        for ck in ("compounding_min_capital", "compounding_max_capital"):
            if r2.get(ck) is not None: r2[ck] = float(r2[ck]) / tr
        r2["pos_phase_days"] = (int(r.get("pos_phase_days") or 0) + int(round(rb * k / tr))) % rb
        await run_positional(r2, pool)
        if k < tr - 1: await pool.execute("UPDATE backtest_runs SET status='RUNNING' WHERE id=$1", r["id"])

async def main(tid, phase):
    spec = json.load(open(f"{L}/tests/{tid}.json"))
    pool = await asyncpg.create_pool(database="a5lab", host="/var/run/postgresql", min_size=1, max_size=4)
    tpl = dict(await pool.fetchrow("SELECT * FROM backtest_runs WHERE id=$1", int(spec.get("template", 32415))))
    row = {k: v for k, v in tpl.items() if k not in SKIP}
    prm = row.get("params") or {}
    if isinstance(prm, str): prm = json.loads(prm)
    for k, v in spec.get("overrides", {}).items():
        if k in row and k != "params": row[k] = v
        prm[k] = v   # engine reads many knobs from params json; keep both in sync
    row["params"] = prm
    row["pos_phase_days"] = int(phase)
    if spec.get("end_date"): row["end_date"] = dt.date.fromisoformat(spec["end_date"])
    row["notes"] = f"A5LAB {tid} ph{phase}"; row["status"] = "RUNNING"
    if isinstance(row.get("params"), dict): row["params"] = json.dumps(row["params"])
    cols = list(row)
    types = {r["column_name"]: r["data_type"] for r in await pool.fetch(
        "select column_name,data_type from information_schema.columns where table_name='backtest_runs'")}
    vals = []
    for c in cols:
        v = row[c]
        if types.get(c) == "jsonb" and v is not None and not isinstance(v, str): v = json.dumps(v)
        vals.append(v)
    ph = ",".join(f"${i+1}" + ("::jsonb" if types.get(c) == "jsonb" else "") for i, c in enumerate(cols))
    rid = await pool.fetchval(f"INSERT INTO backtest_runs ({','.join(cols)}) VALUES ({ph}) RETURNING id", *vals)
    t0 = dt.datetime.now()
    await run_tranches(rid, pool)
    days, eq, _ = await build_mtm_curve(pool, rid)
    r = await pool.fetchrow("SELECT status,error,cagr_pct,max_dd_pct,max_uw_days,pf_worst_12m_pct FROM backtest_runs WHERE id=$1", rid)
    end = days[-1]
    out = dict(test=tid, phase=phase, run_id=rid, status=r["status"], error=r["error"], minutes=round((dt.datetime.now()-t0).seconds/60, 1),
               full=metrics(days, eq), IS=metrics(days, eq, b=dt.date(2019, 1, 1)), OOS=metrics(days, eq, a=dt.date(2019, 1, 1)),
               last2y=metrics(days, eq, a=end - dt.timedelta(days=730)), years=yearly(days, eq),
               engine=dict(cagr=r["cagr_pct"] and float(r["cagr_pct"]), max_dd=r["max_dd_pct"] and float(r["max_dd_pct"]),
                           max_uw_days=r["max_uw_days"], worst_12m=r["pf_worst_12m_pct"] and float(r["pf_worst_12m_pct"])))
    os.makedirs(f"{L}/results/{tid}", exist_ok=True)
    json.dump(out, open(f"{L}/results/{tid}/ph{phase}.json", "w"), indent=1, default=str)
    print(json.dumps(out["full"]))
asyncio.run(main(sys.argv[1], sys.argv[2]))
