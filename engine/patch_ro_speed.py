#!/usr/bin/env python3
"""Add lossless RAM cache hits to ro_runner.py for warm_atr, vantharp_low, and memoize warm_series & large symbol-list stock_indicators queries."""
P = '/root/a5lab/cash_lab/ro_runner.py'
src = open(P).read()
if 'get_atr_range' in src:
    print('ALREADY SPEED-PATCHED')
    exit(0)

# 1. Add get_atr_range and get_vantharp_low to OhlcvCache
t1 = '''    def get_atr(self, sym, day):
        sp = self.atr_span.get(sym)
        if sp is None: return None
        a, b = sp
        o = day.toordinal()
        arr = self.a_ord[a:b]
        idx = int(np.searchsorted(arr, o))
        if idx < len(arr) and arr[idx] == o:
            return float(self.a_val[a + idx])
        return None'''

r1 = t1 + '''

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
        return out'''

assert src.count(t1) == 1
src = src.replace(t1, r1, 1)

# 2. Intercept warm_atr, vantharp_low, and memoize warm_series + larger symbol lists
t2 = '''        # Fast cache 3: SELECT symbol, close, min(low) ... or BETWEEN queries -> fallback to Postgres (or memoize small rebalance queries!)
        if "FROM STOCK_INDICATORS" in su or "FROM INDEX_PROXY_DAILY" in su or su.startswith("SELECT DISTINCT TIME::DATE AS D FROM OHLCV_DATA"):
            # Memoize ranking / coverage / ATR / proxy queries that don't have huge symbol lists
            if not (args and isinstance(args[0], list) and len(args[0]) > 40):
                key = ("fetch", sn, tuple(tuple(a) if isinstance(a, list) else a for a in args))
                if key in self._c.query_memo:
                    return self._c.query_memo[key]
                res = await self._pool.fetch(sql, *args)
                if len(self._c.query_memo) < 80_000:
                    self._c.query_memo[key] = res
                return res'''

r2 = '''        # Fast cache 2b: warm_atr from OhlcvCache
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
                return res'''

assert src.count(t2) == 1
src = src.replace(t2, r2, 1)
open(P, 'w').write(src)
print('RO_RUNNER SPEED-PATCHED SUCCESSFULLY')
