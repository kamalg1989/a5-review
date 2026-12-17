#!/usr/bin/env python3
"""Fast exact float64 OHLCV + ATR cache via Postgres COPY (no disk sort, ~15s total!)."""
import subprocess, time
import numpy as np, pandas as pd

t0 = time.time()
print("1/2 Exporting ohlcv_data via read-only COPY...", flush=True)
p1 = subprocess.Popen(
    ["sudo", "-u", "postgres", "psql", "-d", "a5lab", "-c",
     "\\copy (SELECT symbol, (time::date - DATE '0001-01-01' + 1)::int, open, high, low, close, volume FROM ohlcv_data) TO STDOUT WITH CSV"],
    stdout=subprocess.PIPE
)
df = pd.read_csv(p1.stdout, header=None, names=["s", "d", "o", "h", "l", "c", "v"],
                 dtype={"s": str, "d": np.int32, "o": np.float64, "h": np.float64, "l": np.float64, "c": np.float64, "v": np.float64})
p1.wait()
print(f"Loaded {len(df):,} ohlcv rows in {time.time()-t0:.1f}s. Sorting in RAM...", flush=True)
df.sort_values(["s", "d"], kind="mergesort", inplace=True)
s_arr = df["s"].to_numpy()
chg = np.flatnonzero(s_arr[1:] != s_arr[:-1]) + 1
starts = np.concatenate(([0], chg)).astype(np.int32)
ends = np.concatenate((chg, [len(df)])).astype(np.int32)
syms = s_arr[starts].astype(object)
d_ord = df["d"].to_numpy(dtype=np.int32)
op = df["o"].to_numpy(dtype=np.float64)
hi = df["h"].to_numpy(dtype=np.float64)
lo = df["l"].to_numpy(dtype=np.float64)
cl = df["c"].to_numpy(dtype=np.float64)
vo = df["v"].to_numpy(dtype=np.float64)
del df, s_arr, chg

print(f"2/2 Exporting stock_indicators.atr_pct ({time.time()-t0:.1f}s)...", flush=True)
p2 = subprocess.Popen(
    ["sudo", "-u", "postgres", "psql", "-d", "a5lab", "-c",
     "\\copy (SELECT symbol, (indicator_date - DATE '0001-01-01' + 1)::int, atr_pct FROM stock_indicators WHERE atr_pct IS NOT NULL) TO STDOUT WITH CSV"],
    stdout=subprocess.PIPE
)
dfa = pd.read_csv(p2.stdout, header=None, names=["s", "d", "a"],
                  dtype={"s": str, "d": np.int32, "a": np.float64})
p2.wait()
dfa.sort_values(["s", "d"], kind="mergesort", inplace=True)
as_arr = dfa["s"].to_numpy()
achg = np.flatnonzero(as_arr[1:] != as_arr[:-1]) + 1
a_starts = np.concatenate(([0], achg)).astype(np.int32)
a_ends = np.concatenate((achg, [len(dfa)])).astype(np.int32)
a_syms = as_arr[a_starts].astype(object)
a_ord = dfa["d"].to_numpy(dtype=np.int32)
a_val = dfa["a"].to_numpy(dtype=np.float64)
del dfa, as_arr, achg

np.savez(
    "/root/a5lab/cash_lab/ohlcv_cache.npz",
    syms=syms, starts=starts, ends=ends, d_ord=d_ord, op=op, hi=hi, lo=lo, cl=cl, vo=vo,
    a_syms=a_syms, a_starts=a_starts, a_ends=a_ends, a_ord=a_ord, a_val=a_val,
)
print(f"DONE! Saved ohlcv_cache.npz ({len(syms)} syms, {len(d_ord):,} ohlcv, {len(a_ord):,} atr) in {time.time()-t0:.1f}s!", flush=True)
