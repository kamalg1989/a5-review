#!/usr/bin/env python3
"""Precompute breadth_daily: % of NSE stocks above their 20/50/200-day SMA.

Source: ohlcv_data (closes only). Universe: every symbol with a bar that day,
minus SME-board names and ETF/fund/gilt/liquid instruments (symbols_meta).
A symbol counts toward the N-DMA denominator only once it has >= N bars.

Usage (run with the platform venv, from custom-screener/backend):
  python compute/breadth_precompute.py --full          # whole history (one-off)
  python compute/breadth_precompute.py --recent 15     # daily refresh, last 15 days

Partial-day guard: a date whose symbol count is < 70% of the median of the
previous 5 kept dates is skipped (same-day candle covers only ~500 symbols and
is completed later; --recent re-covers it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path

import numpy as np
import psycopg2
from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config  # noqa: E402

WIN = (20, 50, 200)
BATCH = 100
EPOCH = dt.date(1970, 1, 1)


def connect():
    con = psycopg2.connect(host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
                           password=config.DB_PASSWORD, dbname=config.DB_NAME)
    with con.cursor() as cur:
        cur.execute("SET TIME ZONE 'Asia/Kolkata'")
    con.commit()
    return con


def universe(con):
    with con.cursor() as cur:
        cur.execute("SELECT DISTINCT symbol FROM ohlcv_data")
        allsyms = {r[0] for r in cur.fetchall()}
        cur.execute("""SELECT symbol FROM symbols_meta
                       WHERE is_sme IS TRUE
                          OR symbol ILIKE '%%bees'
                          OR security_name ILIKE '%%etf%%'
                          OR security_name ILIKE '%%liquid%%'
                          OR security_name ILIKE '%%gilt%%'""")
        excl = {r[0] for r in cur.fetchall()}
    return sorted(allsyms - excl), len(excl & allsyms)


def compute(con, syms, start_date):
    d0 = (start_date - EPOCH).days
    d1 = (dt.date.today() - EPOCH).days + 1
    L = d1 - d0 + 1
    n_all = np.zeros(L, np.int64)
    nw = {w: np.zeros(L, np.int64) for w in WIN}
    aw = {w: np.zeros(L, np.int64) for w in WIN}
    for b in range(0, len(syms), BATCH):
        chunk = syms[b:b + BATCH]
        with con.cursor() as cur:
            cur.execute("""SELECT symbol, (time::date - DATE '1970-01-01')::int, close::float8
                           FROM ohlcv_data WHERE symbol = ANY(%s) AND time >= %s
                           ORDER BY symbol, time""", (chunk, start_date))
            rows = cur.fetchall()
        if not rows:
            continue
        sym = np.array([r[0] for r in rows])
        dn = np.array([r[1] for r in rows], dtype=np.int64)
        cl = np.array([r[2] for r in rows], dtype=np.float64)
        del rows
        cut = np.flatnonzero(sym[1:] != sym[:-1]) + 1
        for dseg, cseg in zip(np.split(dn, cut), np.split(cl, cut)):
            idx = dseg - d0
            n_all += np.bincount(idx, minlength=L)[:L]
            cs = np.concatenate(([0.0], np.cumsum(cseg)))
            for w in WIN:
                if len(cseg) < w:
                    continue
                sma = (cs[w:] - cs[:-w]) / w
                ii = idx[w - 1:]
                nw[w] += np.bincount(ii, minlength=L)[:L]
                aw[w] += np.bincount(ii[cseg[w - 1:] > sma], minlength=L)[:L]
        print(f"  batch {b // BATCH + 1}/{(len(syms) + BATCH - 1) // BATCH}", flush=True)
    return d0, n_all, nw, aw


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--full", action="store_true")
    g.add_argument("--recent", type=int, help="recompute and upsert the last N calendar days")
    a = ap.parse_args()
    t0 = time.time()
    con = connect()
    syms, nex = universe(con)
    print(f"universe {len(syms)} symbols ({nex} excluded SME/ETF/fund)", flush=True)

    if a.full:
        start = dt.date(2010, 1, 1)
        upsert_from = start
    else:
        upsert_from = dt.date.today() - dt.timedelta(days=a.recent)
        start = upsert_from - dt.timedelta(days=330)  # >200 bars of warm-up
    d0, n_all, nw, aw = compute(con, syms, start)

    out, skipped = [], []
    hist = []
    for i in np.flatnonzero(n_all > 0):
        day = EPOCH + dt.timedelta(days=int(d0 + i))
        n = int(n_all[i])
        ref = float(np.median(hist[-5:])) if len(hist) >= 5 else None
        if ref is not None and n < 0.7 * ref:
            if day >= upsert_from:
                skipped.append((day, n))
            continue
        hist.append(n)
        if day < upsert_from:
            continue
        row = [day, n]
        pcts = []
        for w in WIN:
            nn, aa = int(nw[w][i]), int(aw[w][i])
            row += [nn, aa]
            pcts.append(round(aa / nn * 100, 2) if nn else None)
        out.append(tuple(row + pcts))
    print(f"rows {len(out)}, skipped partial {len(skipped)} {skipped[-3:]}", flush=True)

    with con.cursor() as cur:
        execute_values(cur, """INSERT INTO breadth_daily
            (d,n,n20,a20,n50,a50,n200,a200,pct20,pct50,pct200) VALUES %s
            ON CONFLICT (d) DO UPDATE SET n=EXCLUDED.n,n20=EXCLUDED.n20,a20=EXCLUDED.a20,
              n50=EXCLUDED.n50,a50=EXCLUDED.a50,n200=EXCLUDED.n200,a200=EXCLUDED.a200,
              pct20=EXCLUDED.pct20,pct50=EXCLUDED.pct50,pct200=EXCLUDED.pct200,updated_at=now()""",
                       out, page_size=1000)
        if skipped:
            cur.execute("DELETE FROM breadth_daily WHERE d = ANY(%s)", ([s[0] for s in skipped],))
    con.commit()
    con.close()
    print(f"done in {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
