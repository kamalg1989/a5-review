#!/bin/bash
# Daily market-data pipeline — replaces the old split cron(18:00)+systemd-timer(18:30)
# setup, which raced: compute assumed the OHLCV gap-fill would always finish within
# 30 minutes, and had no way to retry a day whose data simply wasn't published yet.
#
# Runs sequentially, in order, so each step only starts once the previous one has
# actually finished (no more fixed-time-buffer guessing):
#   1. update_ohlcv.py    - historical gap-fill, full ~2700-symbol universe.
#                            (Dhan's EOD historical API publishes a trading day's
#                            candle the NEXT morning, so this step fills in
#                            YESTERDAY and earlier, never "today".)
#   2. update_today.py     - NIFTY-500 same-day candle via intraday aggregation.
#                            Was previously dashboard-button-only / never scheduled,
#                            which is the only way "today" gets any data same-day.
#   3. compute_stock_indicators.py - self-healing trailing-window indicator +
#                            market_snapshot compute (see that script's docstring).
#                            Runs after 1-2 so it sees whatever they just wrote.
#   4. compute_information_discreteness.py - frog-in-the-pan (ID) feature table,
#                            incremental over the last 30 sessions.
#                            ADDED 2026-08-26. This table was populated once
#                            during the H4 research and never refreshed, which
#                            is why the combo_v2 paper book could never start:
#                            pos_id_score_w on a stale table means NULLs,
#                            neutralised at the cross-sectional mean, i.e. the
#                            factor silently does nothing. Without this step the
#                            same rot returns within a month.
#
# A failure in one step is logged but does not stop the rest of the chain — e.g. if
# Dhan's intraday API is briefly down, step 3 still runs and will complete
# yesterday's data; step 3's own self-healing window will pick up anything step 2
# missed on a later run once data is available.
set -uo pipefail

cd /root/trade-execution-webhook
LOG_DIR="market_data_setup/scripts"
PY="./venv/bin/python"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "=== daily_pipeline.sh starting ==="

log "--- Step 1/4: update_ohlcv.py (historical gap-fill) ---"
if $PY market_data_setup/scripts/update_ohlcv.py >> "$LOG_DIR/update.log" 2>&1; then
    log "Step 1 OK"
else
    log "⚠️  Step 1 (update_ohlcv.py) FAILED - check $LOG_DIR/update.log"
fi

log "--- Step 2/4: update_today.py (NIFTY-500 same-day candle) ---"
if $PY market_data_setup/scripts/update_today.py >> "$LOG_DIR/update.log" 2>&1; then
    log "Step 2 OK"
else
    log "⚠️  Step 2 (update_today.py) FAILED - check $LOG_DIR/update.log"
fi

log "--- Step 3/4: compute_stock_indicators.py (self-healing indicators + snapshot) ---"
cd custom-screener/backend
if /root/trade-execution-webhook/venv/bin/python -m compute.compute_stock_indicators >> "/root/trade-execution-webhook/$LOG_DIR/compute.log" 2>&1; then
    log "Step 3 OK"
else
    log "⚠️  Step 3 (compute_stock_indicators) FAILED - check $LOG_DIR/compute.log"
fi

log "--- Step 4/4: compute_information_discreteness.py (frog-in-the-pan, incremental) ---"
cd /root/trade-execution-webhook
if $PY market_data_setup/scripts/compute_information_discreteness.py >> "$LOG_DIR/compute_id.log" 2>&1; then
    log "Step 4 OK"
else
    log "⚠️  Step 4 (compute_information_discreteness) FAILED - check $LOG_DIR/compute_id.log"
fi

log "--- Step 5/5: breadth_precompute.py (breadth_daily refresh, last 15 days) ---"
cd /root/trade-execution-webhook/custom-screener/backend
if /root/trade-execution-webhook/venv/bin/python compute/breadth_precompute.py --recent 15 >> "/root/trade-execution-webhook//breadth.log" 2>&1; then
    log "Step 5 OK"
else
    log "WARNING Step 5 (breadth_precompute) FAILED - check /breadth.log"
fi
cd /root/trade-execution-webhook

log "=== daily_pipeline.sh finished ==="
