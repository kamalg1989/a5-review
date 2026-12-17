#!/usr/bin/env python3
"""market_data_setup/scripts/update_surveillance.py

Daily ingest of NSE's official Surveillance Indicator file into
symbols_meta (is_gsm / is_asm_long / is_asm_short / is_esm).

2026-09-23. Kamal: "can't we figure out illiquid/thin/volatile ourselves
instead of relying on Dhan?" -- found live plan #31 fired STLNETWORK
(Short-Term ASM) and AIMTRON (Long-Term ASM, on top of its separate SME
lot-size bug) into a real live plan today; a manual market order on
STLNETWORK was rejected by Dhan's RMS citing "illiquidity or GSM" only
AFTER the fact. paper_books.rank_sql (the live/paper candidate query,
shared by a5_live.py's --plan and the forward paper books) has never
joined symbols_meta at all -- same root cause as the SME gap found
earlier today.

Source: NSE's own daily "Surveillance Indicator" file -- NOT a scraped
guess. Confirmed live at:
    https://nsearchives.nseindia.com/content/cm/REG1_IND{DDMMYY}.csv
No session/cookie needed for the file itself (same as the existing
bhavcopy fetch in research/nse_bhavcopy.py), just a UA + Referer.
Columns include GSM, Long_Term_ASM, Short_Term_ASM, ESM, Pledge, and a
long list of price-volatility surveillance flags; "100" = clear, any
other value (blank/0/1/etc) = flagged. Verified against today's actual
failures before building this:
    STLNETWORK: Short_Term_ASM = 1   (matches today's Dhan RMS rejection)
    AIMTRON:    Long_Term_ASM  = 1   (separate from its SME lot-size bug)

This does NOT replace the SME fix or a real liquidity/volatility filter
of our own -- it's the authoritative regulatory layer (GSM/ASM/ESM),
sourced from NSE directly, same ingestion pattern as
update_symbols_meta.py and delisted.xlsx.

Run daily (recommended: before the 19:40 IST evening plan-generation
step, so tomorrow's candidates are screened against today's file).
Safe to re-run: always full-replaces today's flags for every symbol in
the file.
"""
import csv
import io
import logging
import sys
from datetime import date, timedelta

import asyncpg
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("update_surveillance")

MARKET_DSN = "postgresql://postgres:CHANGE_ME@localhost:5432/market_data"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/",
}

URL_TMPL = "https://nsearchives.nseindia.com/content/cm/REG1_IND{ddmmyy}.csv"

FLAG_COLS = {
    "GSM": "is_gsm",
    "Long_Term_Additional_Surveillance_Measure (Long Term ASM)": "is_asm_long",
    "Short_Term_Additional_Surveillance_Measure (Short Term ASM)": "is_asm_short",
    "ESM": "is_esm",
}


def fetch_csv(d: date):
    """Try d, then walk back up to 7 calendar days (weekends/holidays --
    NSE only publishes on trading days). Returns (actual_date, text) or
    None if nothing found."""
    for back in range(0, 8):
        dd = d - timedelta(days=back)
        url = URL_TMPL.format(ddmmyy=dd.strftime("%d%m%y"))
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code == 200 and r.text.strip().startswith("ScripCode"):
            return dd, r.text
        logger.info("no file for %s (%s) -> %s", dd, url, r.status_code)
    return None


def parse(text: str):
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for row in reader:
        sym = (row.get("Symbol") or "").strip()
        if not sym:
            continue
        vals = {}
        for col, dest in FLAG_COLS.items():
            raw = (row.get(col) or "").strip()
            vals[dest] = raw not in ("100", "")
        rows.append((sym, vals["is_gsm"], vals["is_asm_long"],
                      vals["is_asm_short"], vals["is_esm"]))
    return rows


async def main():
    found = fetch_csv(date.today())
    if not found:
        logger.error("could not fetch any recent Surveillance Indicator file -- aborting")
        return 1
    asof, text = found
    rows = parse(text)
    logger.info("parsed %d symbols from NSE file dated %s", len(rows), asof)

    flagged = [r for r in rows if any(r[1:])]
    logger.info("%d symbol(s) flagged: gsm=%d asm_long=%d asm_short=%d esm=%d",
                len(flagged),
                sum(r[1] for r in rows), sum(r[2] for r in rows),
                sum(r[3] for r in rows), sum(r[4] for r in rows))

    pool = await asyncpg.create_pool(MARKET_DSN, min_size=1, max_size=2)
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute(
                "UPDATE symbols_meta SET is_gsm=false, is_asm_long=false, "
                "is_asm_short=false, is_esm=false, surveillance_updated_at=$1",
                asof)
            await con.executemany(
                "UPDATE symbols_meta SET is_gsm=$2, is_asm_long=$3, "
                "is_asm_short=$4, is_esm=$5, surveillance_updated_at=$1 "
                "WHERE symbol=$6",
                [(asof, r[1], r[2], r[3], r[4], r[0]) for r in rows])
    await pool.close()
    logger.info("symbols_meta surveillance flags refreshed as of %s", asof)
    return 0


if __name__ == "__main__":
    import asyncio
    sys.exit(asyncio.run(main()) or 0)
