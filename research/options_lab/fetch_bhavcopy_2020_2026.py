#!/usr/bin/env python3
"""
Download real official NSE F&O Bhavcopy archives (2020-01-01 .. 2026-10-30) directly from nsearchives.nseindia.com,
extract ONLY NIFTY OPTIDX/IDO option rows (DTE <= 95d), and store cleanly in SQLite:
  /root/a5lab/options_lab/nifty_bhavcopy_2020_2026.sqlite
Zero Black-Scholes! 100% real historical exchange Close, Settle, Volume, and OI.
"""
import concurrent.futures, csv, datetime as dt, io, json, sqlite3, time, urllib.request, zipfile

DB_PATH = "/root/a5lab/options_lab/nifty_bhavcopy_2020_2026.sqlite"
RAW = json.load(open("/root/a5lab/options_lab/opt_data_v2.json"))
# All trading days in VAL2_OB1_FL / LIVE2 from 2020-01-01 .. 2026-10-30
ALL_DAYS = sorted(d for d in RAW["ob1_fl"]["0"]["dates"] if "2020-01-01" <= d <= "2026-10-30")
NSEI = RAW["nsei"]

conn = sqlite3.connect(DB_PATH)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("""
CREATE TABLE IF NOT EXISTS nifty_opt (
    trade_date TEXT NOT NULL,
    expiry     TEXT NOT NULL,
    strike     INTEGER NOT NULL,
    opt_type   TEXT NOT NULL,
    open_px    REAL,
    high_px    REAL,
    low_px     REAL,
    close_px   REAL,
    settle_px  REAL,
    contracts  INTEGER,
    oi         INTEGER,
    PRIMARY KEY (trade_date, expiry, strike, opt_type)
)
""")
conn.execute("CREATE TABLE IF NOT EXISTS fetch_log (trade_date TEXT PRIMARY KEY, status TEXT, nrows INTEGER)")
conn.commit()

done = {r[0] for r in conn.execute("SELECT trade_date FROM fetch_log WHERE status='OK'").fetchall()}
todo = [d for d in ALL_DAYS if d not in done]
print(f"Total target trading days (2020-2026): {len(ALL_DAYS)} | Already cached: {len(done)} | To fetch: {len(todo)}", flush=True)

HDRS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://www.nseindia.com/",
}

def parse_old_date(s):
    # e.g. '27-Feb-2020' or '27-FEB-2020'
    return dt.datetime.strptime(s.strip().title(), "%d-%b-%Y").date().isoformat()

def fetch_one(d_str):
    d = dt.date.fromisoformat(d_str)
    spot = NSEI.get(d_str, [0, 0, 0, 0])[3]
    yr = d.strftime("%Y"); mon = d.strftime("%b").upper(); dd = d.strftime("%d")
    u_old = f"https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{yr}/{mon}/fo{dd}{mon}{yr}bhav.csv.zip"
    u_new = f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d.strftime('%Y%m%d')}_F_0000.csv.zip"
    # Before 2024-06-01 try OLD first then NEW; from 2024-06-01 try NEW first then OLD
    urls = [("OLD", u_old), ("NEW", u_new)] if d_str < "2024-06-01" else [("NEW", u_new), ("OLD", u_old)]

    for attempt in range(3):
        for fmt, u in urls:
            try:
                req = urllib.request.Request(u, headers=HDRS)
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw = resp.read()
                zf = zipfile.ZipFile(io.BytesIO(raw))
                with zf.open(zf.namelist()[0]) as f:
                    text = io.TextIOWrapper(f, encoding="utf-8", errors="ignore")
                    rdr = csv.DictReader(text)
                    rows = []
                    for r in rdr:
                        if fmt == "OLD":
                            if (r.get("INSTRUMENT") or "").strip() != "OPTIDX": continue
                            if (r.get("SYMBOL") or "").strip() != "NIFTY": continue
                            exp_iso = parse_old_date(r["EXPIRY_DT"])
                            dte = (dt.date.fromisoformat(exp_iso) - d).days
                            if dte < 0 or dte > 95: continue
                            strike = int(round(float(r["STRIKE_PR"])))
                            if spot > 0 and not (0.72 * spot <= strike <= 1.28 * spot): continue
                            ot = (r.get("OPTION_TYP") or "").strip()
                            if ot not in ("CE", "PE"): continue
                            rows.append((
                                d_str, exp_iso, strike, ot,
                                float(r.get("OPEN") or 0), float(r.get("HIGH") or 0),
                                float(r.get("LOW") or 0), float(r.get("CLOSE") or 0),
                                float(r.get("SETTLE_PR") or 0),
                                int(float(r.get("CONTRACTS") or 0)),
                                int(float(r.get("OPEN_INT") or 0)),
                            ))
                        else:
                            if (r.get("FinInstrmTp") or "").strip() != "IDO": continue
                            if (r.get("TckrSymb") or "").strip() != "NIFTY": continue
                            exp_iso = (r.get("XpryDt") or "")[:10]
                            dte = (dt.date.fromisoformat(exp_iso) - d).days
                            if dte < 0 or dte > 95: continue
                            strike = int(round(float(r["StrkPric"])))
                            if spot > 0 and not (0.72 * spot <= strike <= 1.28 * spot): continue
                            ot = (r.get("OptnTp") or "").strip()
                            if ot not in ("CE", "PE"): continue
                            rows.append((
                                d_str, exp_iso, strike, ot,
                                float(r.get("OpnPric") or 0), float(r.get("HghPric") or 0),
                                float(r.get("LwPric") or 0), float(r.get("ClsPric") or 0),
                                float(r.get("SttlmPric") or 0),
                                int(float(r.get("TtlTradgVol") or 0)),
                                int(float(r.get("OpnIntrst") or 0)),
                            ))
                    if rows:
                        return (d_str, "OK", rows)
            except Exception:
                pass
        time.sleep(0.4 * (attempt + 1))
    return (d_str, "MISS", [])

t0 = time.time()
ok_cnt = 0; miss_cnt = 0; total_rows = 0
batch_rows = []; batch_logs = []

with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
    for idx, (d_str, st, rows) in enumerate(ex.map(fetch_one, todo), 1):
        if st == "OK":
            ok_cnt += 1; total_rows += len(rows)
            batch_rows.extend(rows)
            batch_logs.append((d_str, "OK", len(rows)))
        else:
            miss_cnt += 1
            batch_logs.append((d_str, "MISS", 0))
        if len(batch_logs) >= 50 or idx == len(todo):
            conn.executemany("INSERT OR REPLACE INTO nifty_opt VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch_rows)
            conn.executemany("INSERT OR REPLACE INTO fetch_log VALUES (?,?,?)", batch_logs)
            conn.commit()
            batch_rows.clear(); batch_logs.clear()
            if idx % 200 == 0 or idx == len(todo):
                print(f"Progress {idx}/{len(todo)} | OK={ok_cnt}, MISS={miss_cnt}, rows={total_rows:,} | {time.time()-t0:.1f}s", flush=True)

conn.execute("CREATE INDEX IF NOT EXISTS idx_nifty_opt_date ON nifty_opt(trade_date)")
conn.commit()
tot_ok = conn.execute("SELECT COUNT(*) FROM fetch_log WHERE status='OK'").fetchone()[0]
tot_miss = conn.execute("SELECT COUNT(*) FROM fetch_log WHERE status='MISS'").fetchone()[0]
miss_sample = [r[0] for r in conn.execute("SELECT trade_date FROM fetch_log WHERE status='MISS' ORDER BY trade_date LIMIT 15").fetchall()]
print(f"DONE in {time.time()-t0:.1f}s! Cached OK days={tot_ok}/{len(ALL_DAYS)}, MISS={tot_miss}, sample misses={miss_sample}", flush=True)
conn.close()
