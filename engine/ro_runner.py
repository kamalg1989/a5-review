#!/usr/bin/env python3
"""
High-speed, 100% lossless Read-Only in-memory runner for positional_engine_cashlab.py.
- Opens PostgreSQL with server_settings={'default_transaction_read_only': 'on'} (server-enforced read-only!)
- Serves hot ohlcv_data & stock_indicators.atr_pct queries from exact float64 ohlcv_cache.npz in microseconds.
- Memoizes immutable stock_indicators/index_proxy SELECTs across tranches inside the same worker process.
- Intercepts all INSERT/UPDATE on backtest_runs & backtest_trades in memory (ZERO DB writes!).
- Saves per-tranche curves, daily diag ([date, mtm_eq, stock_mv, n_hold] + rebalance events), and trades JSON to /root/a5lab/cash_lab/curves/.
"""
import asyncio, datetime as dt, glob, json, math, os, re, sys, time
import asyncpg, numpy as np

sys.path.insert(0, "/root/a5lab/backend")
sys.path.insert(0, "/root/a5lab/cash_lab")
import positional_engine_cashlab as pe

CASH_LAB = "/root/a5lab/cash_lab"
CURVES_DIR = f"{CASH_LAB}/curves"
os.makedirs(CURVES_DIR, exist_ok=True)
SKIP = {"id", "created_at", "completed_at", "progress_day", "progress_total_days", "error", "status"}

_CACHE_SINGLETON = None

class OhlcvCache:
    def __init__(self, path=f"{CASH_LAB}/ohlcv_cache.npz"):
        t0 = time.time()
        z = np.load(path, allow_pickle=True)
        self.d_ord = z["d_ord"]; self.op = z["op"]; self.hi = z["hi"]; self.lo = z["lo"]; self.cl = z["cl"]; self.vo = z["vo"]
        self.sym_span = {str(s): (int(a), int(b)) for s, a, b in zip(z["syms"], z["starts"], z["ends"])}
        self.a_ord = z["a_ord"]; self.a_val = z["a_val"]
        self.atr_span = {str(s): (int(a), int(b)) for s, a, b in zip(z["a_syms"], z["a_starts"], z["a_ends"])}
        # Memoized immutable DB SELECTs (shared across tranches in same worker)
        self.query_memo = {}
        print(f"Loaded OhlcvCache ({len(self.sym_span)} syms) in {time.time()-t0:.2f}s", flush=True)

    @staticmethod
    def _val(x):
        return None if math.isnan(x) else float(x)

    def get_bar(self, sym, day):
        sp = self.sym_span.get(sym)
        if sp is None: return None
        a, b = sp
        o = day.toordinal()
        arr = self.d_ord[a:b]
        idx = int(np.searchsorted(arr, o))
        if idx < len(arr) and arr[idx] == o:
            p = a + idx
            return (self._val(self.op[p]), self._val(self.hi[p]), self._val(self.lo[p]),
                    self._val(self.cl[p]), self._val(self.vo[p]), p, a)
        return None

    def get_last_close_le(self, sym, day):
        sp = self.sym_span.get(sym)
        if sp is None: return None
        a, b = sp
        o = day.toordinal()
        arr = self.d_ord[a:b]
        idx = int(np.searchsorted(arr, o, side="right")) - 1
        if idx >= 0:
            return self._val(self.cl[a + idx])
        return None

    def get_prev_close_lt(self, sym, day):
        sp = self.sym_span.get(sym)
        if sp is None: return None
        a, b = sp
        o = day.toordinal()
        arr = self.d_ord[a:b]
        idx = int(np.searchsorted(arr, o, side="left")) - 1
        if idx >= 0:
            return self._val(self.cl[a + idx])
        return None

    def get_last_n_lt(self, sym, day, limit=20):
        sp = self.sym_span.get(sym)
        if sp is None: return []
        a, b = sp
        o = day.toordinal()
        arr = self.d_ord[a:b]
        end_idx = int(np.searchsorted(arr, o, side="left"))
        if end_idx <= 0: return []
        start_idx = max(0, end_idx - limit)
        out = []
        for k in range(end_idx - 1, start_idx - 1, -1):
            p = a + k
            out.append({
                "d": dt.date.fromordinal(int(self.d_ord[p])),
                "high": self._val(self.hi[p]),
                "low": self._val(self.lo[p]),
                "close": self._val(self.cl[p]),
                "volume": self._val(self.vo[p]),
            })
        return out

    def get_atr(self, sym, day):
        sp = self.atr_span.get(sym)
        if sp is None: return None
        a, b = sp
        o = day.toordinal()
        arr = self.a_ord[a:b]
        idx = int(np.searchsorted(arr, o))
        if idx < len(arr) and arr[idx] == o:
            return float(self.a_val[a + idx])
        return None

    def get_atr_range(self, sym, d0, d1):
        sp = self.atr_span.get(sym)
        if sp is None: return []
        a, b = sp
        arr = self.a_ord[a:b]
        i0 = int(np.searchsorted(arr, d0.toordinal(), side='left'))
        i1 = int(np.searchsorted(arr, d1.toordinal(), side='right'))
        return [{'d': dt.date.fromordinal(int(arr[k])), 'a': float(self.a_val[a + k])} for k in range(i0, i1)]

    def get_vantharp_low(self, syms, d0, d1):
        o0, o1 = d0.toordinal(), d1.toordinal()
        out = []
        for sym in syms:
            sp = self.sym_span.get(sym)
            if sp is None: continue
            a, b = sp
            arr = self.d_ord[a:b]
            i0 = int(np.searchsorted(arr, o0, side='left'))
            i1 = int(np.searchsorted(arr, o1, side='right'))
            if i0 >= i1: continue
            los = self.lo[a + i0:a + i1]
            valid_lo = los[~np.isnan(los)]
            lo_min = float(valid_lo.min()) if len(valid_lo) else None
            c_val = None
            if arr[i1 - 1] == o1:
                cv = self.cl[a + i1 - 1]
                c_val = None if math.isnan(cv) else float(cv)
            out.append({'symbol': sym, 'c': c_val, 'lo': lo_min})
        return out

def get_cache():
    global _CACHE_SINGLETON
    if _CACHE_SINGLETON is None:
        _CACHE_SINGLETON = OhlcvCache()
    return _CACHE_SINGLETON


class ReadOnlyPool:
    def __init__(self, real_pool, cache: OhlcvCache):
        self._pool = real_pool
        self._c = cache
        self._next_id = 0
        self.trades = {}

    async def execute(self, sql, *args):
        s = sql.strip().upper()
        if s.startswith("UPDATE BACKTEST_TRADES"):
            tid = args[0]
            tr = self.trades.get(tid)
            if tr is not None:
                if "STATUS='CLOSED'" in s:
                    tr["status"] = "CLOSED"
                    tr["exit_date"] = args[1]
                    tr["exit_price"] = float(args[2]) if args[2] is not None else None
                    if "TOPUP_SPLIT" in s:
                        tr["exit_reason"] = "TOPUP_SPLIT"
                        tr["realized_pnl"] = float(args[3]) if len(args) > 3 and args[3] is not None else 0.0
                    else:
                        tr["exit_reason"] = args[3] if len(args) > 3 else None
                        tr["realized_pnl"] = float(args[4]) if len(args) > 4 and args[4] is not None else 0.0
                elif "SET ENTRY_FILL_DATE=$2" in s:
                    tr["entry_fill_date"] = args[1]; tr["entry_fill_price"] = float(args[2])
                elif "SET QUANTITY=$2, ENTRY_FILL_PRICE=$3" in s:
                    tr["quantity"] = int(args[1]); tr["entry_fill_price"] = float(args[2])
                elif "SET QUANTITY=$2" in s:
                    tr["quantity"] = int(args[1])
            return "UPDATE 1"
        if s.startswith("UPDATE BACKTEST_RUNS") or s.startswith("INSERT") or s.startswith("DELETE"):
            return "OK"
        raise RuntimeError(f"Unexpected execute in ReadOnlyPool: {sql[:120]}")

    async def fetchval(self, sql, *args):
        sn = " ".join(sql.split())
        su = sn.upper()
        if su.startswith("INSERT INTO BACKTEST_TRADES"):
            src = dict(self.trades.get(args[0], {}))
            self._next_id += 1
            src["id"] = self._next_id; src["quantity"] = int(args[1]); src["status"] = "OPEN"
            self.trades[self._next_id] = src
            return self._next_id
        if "FROM BACKTEST_TRADES" in su or "FROM BACKTEST_RUNS" in su:
            return 0
        # Fast cache: SELECT atr_pct FROM stock_indicators WHERE symbol=$1 AND indicator_date=$2
        if su == "SELECT ATR_PCT FROM STOCK_INDICATORS WHERE SYMBOL=$1 AND INDICATOR_DATE=$2":
            return self._c.get_atr(args[0], args[1])
        # Fast cache: SELECT close FROM ohlcv_data WHERE symbol=$1 AND time::date <= $2 ORDER BY time DESC LIMIT 1
        if su == "SELECT CLOSE FROM OHLCV_DATA WHERE SYMBOL=$1 AND TIME::DATE <= $2 ORDER BY TIME DESC LIMIT 1":
            return self._c.get_last_close_le(args[0], args[1])
        # Memoize small scalar breadth/regime SELECTs
        key = ("val", sn, tuple(tuple(a) if isinstance(a, list) else a for a in args))
        if key in self._c.query_memo:
            return self._c.query_memo[key]
        res = await self._pool.fetchval(sql, *args)
        if len(self._c.query_memo) < 80_000:
            self._c.query_memo[key] = res
        return res

    async def fetchrow(self, sql, *args):
        sn = " ".join(sql.split())
        su = sn.upper()
        if su.startswith("INSERT INTO BACKTEST_TRADES"):
            self._next_id += 1
            self.trades[self._next_id] = {
                "id": self._next_id, "symbol": args[1], "quant_rank": args[2],
                "signal_date": args[3],
                "entry_trigger_price": float(args[4]) if args[4] is not None else None,
                "quantity": int(args[7]), "status": "OPEN",
                "entry_fill_date": args[8],
                "entry_fill_price": float(args[9]) if args[9] is not None else None,
                "realized_pnl": float(args[10]) if len(args) > 10 and args[10] is not None else 0.0,
            }
            return {"id": self._next_id}
        if "FROM BACKTEST_RUNS" in su or "FROM BACKTEST_TRADES" in su:
            return None
        # Fast cache: _lock_bar
        if su.startswith("SELECT OPEN, HIGH, LOW, CLOSE, (SELECT P.CLOSE FROM OHLCV_DATA P WHERE P.SYMBOL=$1 AND P.TIME::DATE < $2 ORDER BY P.TIME DESC LIMIT 1) AS PREV FROM OHLCV_DATA WHERE SYMBOL=$1 AND TIME::DATE=$2"):
            b = self._c.get_bar(args[0], args[1])
            if b is None: return None
            prev = self._c.get_prev_close_lt(args[0], args[1])
            return {"open": b[0], "high": b[1], "low": b[2], "close": b[3], "prev": prev}
        return await self._pool.fetchrow(sql, *args)

    async def fetch(self, sql, *args):
        sn = " ".join(sql.split())
        su = sn.upper()
        if "FROM BACKTEST_RUNS" in su or "FROM BACKTEST_TRADES" in su:
            return []
        # Fast cache 1: SELECT symbol, <cols> FROM ohlcv_data WHERE symbol = ANY($1) AND time::date=$2
        if su.startswith("SELECT SYMBOL, ") and " FROM OHLCV_DATA WHERE SYMBOL = ANY($1) AND TIME::DATE=$2" in su and "JOIN" not in su:
            tail = su.split("FROM OHLCV_DATA WHERE SYMBOL = ANY($1) AND TIME::DATE=$2", 1)[1].strip()
            if tail == "":
                cols_part = sn[len("SELECT "):sn.upper().index(" FROM OHLCV_DATA")].strip()
                cols = [c.strip().lower() for c in cols_part.split(",")]
                if set(cols).issubset({"symbol", "open", "high", "low", "close", "volume"}):
                    syms, day = args[0], args[1]
                    out = []
                    for sym in syms:
                        b = self._c.get_bar(sym, day)
                        if b is None: continue
                        rec = {"symbol": sym}
                        if "open" in cols: rec["open"] = b[0]
                        if "high" in cols: rec["high"] = b[1]
                        if "low" in cols: rec["low"] = b[2]
                        if "close" in cols: rec["close"] = b[3]
                        if "volume" in cols: rec["volume"] = b[4]
                        out.append(rec)
                    return out
        # Fast cache 2: _impact_pct 20-day lookback
        if su == "SELECT TIME::DATE AS D, HIGH, LOW, CLOSE, VOLUME FROM OHLCV_DATA WHERE SYMBOL=$1 AND TIME::DATE < $2 ORDER BY TIME DESC LIMIT 20":
            return self._c.get_last_n_lt(args[0], args[1], 20)
        # Fast cache 2b: warm_atr from OhlcvCache
        if su == "SELECT INDICATOR_DATE AS D, ATR_PCT AS A FROM STOCK_INDICATORS WHERE SYMBOL= AND INDICATOR_DATE BETWEEN  AND  AND ATR_PCT IS NOT NULL":
            return self._c.get_atr_range(args[0], args[1], args[2])
        # Fast cache 2c: vantharp_low from OhlcvCache
        if su == "SELECT SYMBOL, MAX(CASE WHEN TIME::DATE =  THEN CLOSE END)::FLOAT8 AS C, MIN(LOW)::FLOAT8 AS LO FROM OHLCV_DATA WHERE SYMBOL = ANY() AND TIME::DATE BETWEEN  AND  GROUP BY SYMBOL":
            return self._c.get_vantharp_low(args[0], args[1], args[2])
        # Fast cache 3: memoize warm_series, stock_indicators, index_proxy_daily, distinct dates
        if ("STOCK_INDICATORS" in su or "FROM INDEX_PROXY_DAILY" in su
                or su.startswith("SELECT DISTINCT TIME::DATE AS D FROM OHLCV_DATA")):
            if not (args and isinstance(args[0], list) and len(args[0]) > 150):
                key = ("fetch", sn, tuple(tuple(a) if isinstance(a, list) else a for a in args))
                if key in self._c.query_memo:
                    return self._c.query_memo[key]
                res = await self._pool.fetch(sql, *args)
                if len(self._c.query_memo) < 250_000:
                    self._c.query_memo[key] = res
                return res
        return await self._pool.fetch(sql, *args)


def metrics(days, eq, a=None, b=None):
    pts = [(d, e) for d, e in zip(days, eq) if (a is None or d >= a) and (b is None or d < b)]
    if len(pts) < 30: return None
    d0, e0 = pts[0]; d1, e1 = pts[-1]
    yrs = max((d1 - d0).days / 365.25, 1e-9)
    cagr = (e1 / e0) ** (1 / yrs) - 1
    peak, mdd = e0, 0.0
    for _, e in pts:
        peak = max(peak, e)
        if peak > 0: mdd = max(mdd, 1 - e / peak)
    return dict(cagr=round(cagr * 100, 2), max_dd=round(mdd * 100, 2),
                calmar=round(cagr / mdd, 3) if mdd > 0 else None)


async def run_tranche_in_pool(real_pool, cache, tag, base_spec_path, phase_offset, tranche_k, extra_overrides=None):
    t0 = time.time()
    spec = json.load(open(base_spec_path))
    tpl_id = int(spec.get("template", 32415))
    tpl_key = ("tpl", tpl_id)
    if tpl_key not in cache.query_memo:
        cache.query_memo[tpl_key] = dict(await real_pool.fetchrow("SELECT * FROM backtest_runs WHERE id=$1", tpl_id))
    tpl = cache.query_memo[tpl_key]

    row = {k: v for k, v in tpl.items() if k not in SKIP}
    prm = row.get("params") or {}
    if isinstance(prm, str): prm = json.loads(prm)
    else: prm = dict(prm)

    prefix = f"{CURVES_DIR}/{tag}_ph{phase_offset}"
    diag_prefix = f"{CURVES_DIR}/{tag}_ph{phase_offset}_diag"
    ov = dict(spec.get("overrides", {}))
    if extra_overrides:
        ov.update(extra_overrides)
    ov["pos_save_curve"] = prefix
    ov["pos_save_diag"] = diag_prefix

    for k, v in ov.items():
        if k in row and k != "params":
            row[k] = v
        prm[k] = v

    tr = int(row.get("pos_tranches") or 1)
    rb = int(row.get("pos_rebalance_days") or 21)
    r2 = dict(row)
    r2["id"] = 999000 + tranche_k
    r2["capital"] = float(row["capital"]) / tr
    if row.get("contrib_amount") is not None:
        r2["contrib_amount"] = float(row["contrib_amount"]) / tr
    for ck in ("compounding_min_capital", "compounding_max_capital"):
        if r2.get(ck) is not None:
            r2[ck] = float(r2[ck]) / tr
    tr_phase = (int(phase_offset) + int(round(rb * tranche_k / tr))) % rb
    r2["pos_phase_days"] = tr_phase
    prm["pos_phase_days"] = tr_phase
    r2["params"] = json.dumps(prm)

    shim = ReadOnlyPool(real_pool, cache)
    await pe.run_positional(r2, shim)

    tr_list = list(shim.trades.values())
    tr_path = f"{CURVES_DIR}/{tag}_ph{phase_offset}_trades_p{tr_phase}.json"
    json.dump({"n_trades": len(tr_list), "trades": tr_list}, open(tr_path, "w"), default=str)
    pts = json.load(open(f"{prefix}_p{tr_phase}.json"))
    elapsed = time.time() - t0
    print(f"DONE {tag} ph{phase_offset} k={tranche_k} (p{tr_phase}): trades={len(tr_list)} end={pts[-1][1]:,.2f} ({elapsed:.1f}s)", flush=True)
    return dict(phase=tr_phase, n_trades=len(tr_list), end_eq=pts[-1][1], sec=round(elapsed, 1))


def summarize_offset(tag, phase_offset, tr_n):
    prefix = f"{CURVES_DIR}/{tag}_ph{phase_offset}"
    cfiles = sorted(glob.glob(f"{prefix}_p*.json"), key=lambda x: int(x.split("_p")[-1].replace(".json", "")))
    assert len(cfiles) == tr_n, f"Expected {tr_n} curve files for {tag} ph{phase_offset}, got {len(cfiles)}"
    tr_maps = [{p[0]: float(p[1]) for p in json.load(open(cf))} for cf in cfiles]
    common_d = sorted(set.intersection(*[set(m.keys()) for m in tr_maps]))
    days = [dt.date.fromisoformat(d) for d in common_d]
    eq = [sum(m[d] for m in tr_maps) for d in common_d]
    tfiles = sorted(glob.glob(f"{prefix}_trades_p*.json"))
    n_trades = sum(json.load(open(tf))["n_trades"] for tf in tfiles)
    out = dict(
        tag=tag, phase=phase_offset, n_tranches=tr_n, n_trades=n_trades,
        end_date=common_d[-1], end_eq=round(eq[-1], 2),
        full=metrics(days, eq),
        active12=metrics(days, eq, a=dt.date(2012, 1, 1)),
        IS=metrics(days, eq, a=dt.date(2012, 1, 1), b=dt.date(2019, 1, 1)),
        OOS=metrics(days, eq, a=dt.date(2019, 1, 1)),
        l24_26=metrics(days, eq, a=dt.date(2024, 1, 1)),
    )
    os.makedirs(f"{CASH_LAB}/summaries", exist_ok=True)
    json.dump(out, open(f"{CASH_LAB}/summaries/{tag}_ph{phase_offset}.json", "w"), indent=2)
    return out


async def run_batch(jobs):
    """Run a list of (tag, spec_path, phase_offset, tr_n, extra_overrides) sequentially in ONE process sharing OhlcvCache + query_memo."""
    cache = get_cache()
    real_pool = await asyncpg.create_pool(
        database="a5lab", host="/var/run/postgresql", min_size=1, max_size=2,
        server_settings={"default_transaction_read_only": "on"}
    )
    try:
        for tag, sp, ph, tr_n, ex in jobs:
            for k in range(tr_n):
                await run_tranche_in_pool(real_pool, cache, tag, sp, ph, k, ex)
            s = summarize_offset(tag, ph, tr_n)
            print(f"SUMMARY {tag} ph{ph}: trades={s['n_trades']} end={s['end_eq']:,.2f} active12={s['active12']} IS={s['IS']} OOS={s['OOS']}", flush=True)
    finally:
        await real_pool.close()


if __name__ == "__main__":
    # CLI: ro_runner.py batch <jobs_json_file>
    if sys.argv[1] == "batch":
        jobs = json.load(open(sys.argv[2]))
        asyncio.run(run_batch(jobs))
    else:
        tag = sys.argv[1]; sp = sys.argv[2]; ph = int(sys.argv[3]); tk = int(sys.argv[4])
        ex = json.loads(sys.argv[5]) if len(sys.argv) > 5 else None
        async def _one():
            cache = get_cache()
            rp = await asyncpg.create_pool(database="a5lab", host="/var/run/postgresql", min_size=1, max_size=2,
                                           server_settings={"default_transaction_read_only": "on"})
            try:
                await run_tranche_in_pool(rp, cache, tag, sp, ph, tk, ex)
            finally:
                await rp.close()
        asyncio.run(_one())
