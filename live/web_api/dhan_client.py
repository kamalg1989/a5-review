"""
Dhan API v2 client for the web platform.
Token is TOTP-generated and cached to a file (23h reuse) to respect rate limits.
"""

import os
import json
import time
import logging
import requests

logger = logging.getLogger(__name__)

BASE = "https://api.dhan.co/v2"
TOKEN_CACHE_FILE = "/root/trade-execution-webhook/.dhan_token_cache.json"
SCRIP_MASTER = "/root/trade-execution-webhook/api-scrip-master.csv"

_SECURITY_MAP = None  # symbol -> securityId (NSE_EQ)


def _load_env():
    try:
        from dotenv import load_dotenv
        load_dotenv("/root/trade-execution-webhook/.env")
    except ImportError:
        pass


def get_token(force_refresh=False):
    """File-cached Dhan access token (23h TTL)."""
    _load_env()

    if not force_refresh and os.path.exists(TOKEN_CACHE_FILE):
        try:
            with open(TOKEN_CACHE_FILE) as f:
                cache = json.load(f)
            if time.time() - cache.get("generated_at", 0) < 23 * 3600:
                return cache.get("token")
        except Exception:
            pass

    import pyotp
    client_id = os.getenv("DHAN_CLIENT_ID")
    pin = os.getenv("DHAN_PIN")
    secret = os.getenv("DHAN_TOTP_SECRET")
    if not all([client_id, pin, secret]):
        logger.error("Missing Dhan credentials in .env")
        return None

    totp = pyotp.TOTP(secret).now()
    r = requests.post(
        "https://auth.dhan.co/app/generateAccessToken",
        params={"dhanClientId": client_id, "pin": pin, "totp": totp},
        timeout=15,
    )
    if r.status_code != 200:
        logger.error(f"Token generation failed: {r.status_code} {r.text[:200]}")
        return None
    token = r.json().get("accessToken")
    if token:
        try:
            with open(TOKEN_CACHE_FILE, "w") as f:
                json.dump({"token": token, "generated_at": time.time()}, f)
        except Exception:
            pass
    return token


def _headers():
    token = get_token()
    if not token:
        raise RuntimeError("No Dhan token available")
    return {"access-token": token, "Content-Type": "application/json"}


def _is_invalid_token(resp):
    if resp.status_code == 401:
        return True
    # Dhan returns HTTP 400 with errorCode DH-906 for an expired/superseded token
    if resp.status_code == 400:
        try:
            return resp.json().get("errorCode") == "DH-906" or "invalid token" in resp.text.lower()
        except Exception:
            return "invalid token" in resp.text.lower()
    return False


def _request(method, url, headers_extra=None, **kw):
    """Any Dhan call with automatic token-refresh retry on DH-906 / 401."""
    h = _headers()
    if headers_extra:
        h.update(headers_extra)
    r = requests.request(method, url, headers=h, timeout=20, **kw)
    if _is_invalid_token(r):
        logger.warning("Dhan token invalid/superseded — regenerating and retrying")
        h2 = {"access-token": get_token(force_refresh=True),
              "Content-Type": "application/json"}
        if headers_extra:
            h2.update(headers_extra)
        r = requests.request(method, url, headers=h2, timeout=20, **kw)
    return r


def _get(path):
    r = _request("GET", f"{BASE}{path}")
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# A5 OWNERSHIP CLAMP  (see sl_engine.py for the full rationale)
# ---------------------------------------------------------------------------
# The Dhan account is shared with A5 (live_trading/a5_live.py). Dhan reports one
# net quantity per symbol, so a symbol both strategies hold arrives here as the
# combined figure. The SL dashboard and its manual actions (place -8%, exit now,
# trail SL) size orders off these payloads, so an unclamped figure lets a manual
# click sell A5's shares.
#
# We subtract A5's open quantity here, at the client, so every consumer of this
# module sees only the SL strategy's own shares.
#
# Fail-open: if the A5 database cannot be read we subtract nothing and log an
# error, because hiding positions would be worse than showing too many.
_A5_RESERVED_CACHE = None
_A5_RESERVED_TS = 0.0
_A5_TTL = 60.0          # seconds; this module is long-lived inside the web API


def _norm_sym(s):
    return str(s or "").strip().upper().replace(".NS", "")


OHMP_BOOK = "/root/ohm_pro_web/data/live_book.json"


def _ohmp_reserved():
    """{normalised symbol: quantity} owned by the OHM Pro executor (LIVE book only;
    a SHADOW book owns nothing). Includes its LIQUIDCASE sweep (liq_qty). 2026-11-25."""
    out = {}
    try:
        import json
        with open(OHMP_BOOK) as fh:
            b = json.load(fh)
        if b.get("mode") != "LIVE":
            return out
        for s, p in (b.get("positions") or {}).items():
            q = int(p.get("qty") or 0)
            if q > 0:
                out[_norm_sym(s)] = out.get(_norm_sym(s), 0) + q
        lq = int(b.get("liq_qty") or 0)
        if lq > 0:
            out["LIQUIDCASE"] = out.get("LIQUIDCASE", 0) + lq
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error("OHMP clamp: could NOT read %s (%s)" % (OHMP_BOOK, e))
    return out


def _a5_reserved(include_ohmp=True):
    """{normalised symbol: quantity} owned by A5 plus (default) the OHM Pro LIVE book.
    include_ohmp=False = A5 only (the OHM Pro executor's own verify uses that)."""
    out = dict(_a5_db_reserved())
    if include_ohmp:
        for k, q in _ohmp_reserved().items():
            out[k] = out.get(k, 0) + q
    return out


def _a5_db_reserved():
    """{normalised symbol: quantity} currently owned by A5."""
    global _A5_RESERVED_CACHE, _A5_RESERVED_TS
    if _A5_RESERVED_CACHE is not None and (time.time() - _A5_RESERVED_TS) < _A5_TTL:
        return _A5_RESERVED_CACHE
    out = {}
    try:
        import psycopg2
        dsn = os.getenv("A5_DB_DSN",
                        "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")
        with psycopg2.connect(dsn) as c:
            with c.cursor() as cur:
                cur.execute("SELECT symbol, quantity FROM a5l_position "
                            "WHERE status='OPEN' AND quantity > 0")
                for sym, q in cur.fetchall():
                    k = _norm_sym(sym)
                    out[k] = out.get(k, 0) + int(q)
    except Exception as e:
        logger.error("A5 clamp: could NOT read a5l_position (%s) — showing "
                     "COMBINED quantity; SL actions may be sized off A5's shares "
                     "too. Fix before acting on the SL screen.", e)
        out = {}
    _A5_RESERVED_CACHE = out
    _A5_RESERVED_TS = time.time()
    return out


def _clamp_rows(rows, qty_keys):
    """Subtract A5's quantity from each row; drop rows that are entirely A5's."""
    reserved = _a5_reserved()
    if not reserved or not isinstance(rows, list):
        return rows
    kept = []
    for r in rows:
        if not isinstance(r, dict):
            kept.append(r)
            continue
        a5q = reserved.get(_norm_sym(r.get("tradingSymbol")), 0)
        if a5q <= 0:
            kept.append(r)
            continue
        base = 0
        for k in qty_keys:
            try:
                base = max(base, int(float(r.get(k) or 0)))
            except (TypeError, ValueError):
                pass
        if base - a5q <= 0:
            logger.info("A5 clamp: %s entirely A5-owned (%s) — hidden from SL views",
                        r.get("tradingSymbol"), base)
            continue
        for k in qty_keys:
            try:
                v = int(float(r.get(k) or 0))
            except (TypeError, ValueError):
                continue
            if v > 0:
                r[k] = max(0, v - a5q)
        logger.info("A5 clamp: %s Dhan %s, A5 owns %s", r.get("tradingSymbol"), base, a5q)
        kept.append(r)
    return kept


def get_holdings():
    """Delivery holdings: [{tradingSymbol, securityId, totalQty, avgCostPrice, lastTradedPrice, ...}]

    Quantities are clamped to EXCLUDE shares owned by A5 (see _clamp_rows)."""
    try:
        return _clamp_rows(_get("/holdings"), ("totalQty", "availableQty", "dpQty"))
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []  # no holdings
        raise


def get_holdings_raw():
    """Delivery holdings EXACTLY as Dhan reports them -- NOT clamped.

    For A5's own reconcile/orphan checks only. get_holdings() subtracts A5's
    shares (see _clamp_rows) so SL-engine callers can never size off them; A5
    comparing its book against that view reads zero for every name it owns
    (RECONCILE_DRIFT false alarm, 2026-09-18). SL-side callers must keep using
    get_holdings()."""
    try:
        return _get("/holdings")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []  # no holdings
        raise


def get_positions():
    """Intraday/derivative net positions

    Quantities are clamped to EXCLUDE shares owned by A5 (see _clamp_rows)."""
    try:
        return _clamp_rows(_get("/positions"), ("netQty",))
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []
        raise


def get_orders():
    """Today's order book"""
    try:
        return _get("/orders")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []
        raise


def get_trades():
    """Today's trade book"""
    try:
        return _get("/trades")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return []
        raise


def get_client_id():
    _load_env()
    return os.getenv("DHAN_CLIENT_ID")


def get_security_id(symbol):
    """Resolve NSE equity symbol -> Dhan securityId using local scrip master CSV."""
    global _SECURITY_MAP
    sym = symbol.replace(".NS", "").strip().upper()
    if _SECURITY_MAP is None:
        import csv
        _SECURITY_MAP = {}
        try:
            with open(SCRIP_MASTER, newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get("SEM_EXM_EXCH_ID") == "NSE" and row.get("SEM_SEGMENT") == "E":
                        _SECURITY_MAP[str(row["SEM_TRADING_SYMBOL"]).strip().upper()] = str(row["SEM_SMST_SECURITY_ID"]).strip()
        except Exception as e:
            logger.error(f"Failed to load scrip master: {e}")
            _SECURITY_MAP = {}
    return _SECURITY_MAP.get(sym)


def get_ltp(security_ids, segment="NSE_EQ"):
    """Last traded price for a list of Dhan securityIds.

    Returns {str(security_id): float}. Dhan caps the marketfeed request, so the
    list is chunked. Never raises: a failed chunk is simply absent from the
    result, and the caller falls back to the last stored close.
    """
    out = {}
    ids = []
    for sid in security_ids:
        try:
            ids.append(int(sid))
        except (TypeError, ValueError):
            continue
    if not ids:
        return out

    cid = get_client_id()
    for i in range(0, len(ids), 800):
        chunk = ids[i:i + 800]
        try:
            r = _request("POST", f"{BASE}/marketfeed/ltp",
                         json={segment: chunk},
                         headers_extra={"client-id": str(cid)})
            if r.status_code != 200:
                logger.warning("marketfeed/ltp HTTP %s: %s",
                               r.status_code, r.text[:200])
                continue
            data = (r.json() or {}).get("data", {}).get(segment, {}) or {}
            for k, v in data.items():
                lp = (v or {}).get("last_price")
                if lp is not None:
                    out[str(k)] = float(lp)
        except Exception as e:
            logger.warning("marketfeed/ltp chunk failed: %s", e)
    return out


def place_order(security_id, quantity, transaction_type, order_type="MARKET",
                price=0, trigger_price=0, product_type="CNC",
                after_market=False, amo_time="OPEN"):
    """Place an order. order_type: MARKET / LIMIT / STOP_LOSS / STOP_LOSS_MARKET.
    after_market=True places an AMO (queued for next session)."""
    payload = {
        "dhanClientId": get_client_id(),
        "transactionType": transaction_type,   # BUY / SELL
        "exchangeSegment": "NSE_EQ",
        "productType": product_type,           # CNC for delivery
        "orderType": order_type,
        "validity": "DAY",
        "securityId": str(security_id),
        "quantity": int(quantity),
        "price": float(price) if order_type in ("LIMIT", "STOP_LOSS") else 0,
        "triggerPrice": float(trigger_price) if order_type in ("STOP_LOSS", "STOP_LOSS_MARKET") else 0,
        "disclosedQuantity": 0,
        "afterMarketOrder": bool(after_market),
    }
    if after_market:
        payload["amoTime"] = amo_time  # OPEN / PRE_OPEN / OPEN_30 / OPEN_60
    r = _request("POST", f"{BASE}/orders", json=payload)
    body = r.json() if r.text else {}
    if r.status_code not in (200, 201):
        return {"success": False,
                "error": body.get("errorMessage") or body.get("message") or r.text[:200],
                "raw": body, "status": r.status_code}
    return {"success": True, "orderId": body.get("orderId"), "orderStatus": body.get("orderStatus"), "raw": body}


def is_market_closed_error(result) -> bool:
    msg = str(result.get("error", "")).lower()
    return "market is closed" in msg or "offline order" in msg or "amo" in msg


def place_forever_buy(security_id, quantity, entry, symbol):
    """
    Place a BUY *forever order* (GTT-style, rests until triggered) — mirrors the
    production entry_engine.place_order: LIMIT / CNC, trigger = entry (buy above),
    limit a touch higher, both rounded to tick. Persists across sessions like SLs.
    """
    import sys
    sys.path.insert(0, "/root/trade-execution-webhook")
    try:
        import tick_utils
        tick = tick_utils.get_tick_size(symbol) or 0.05
        trigger = tick_utils.round_to_tick(entry, tick, mode="down")
        price = tick_utils.round_to_tick(entry * 1.002, tick, mode="up")
        if price <= trigger:
            price = tick_utils.round_to_tick(trigger + tick, tick, mode="up")
    except Exception:
        tick = 0.05
        trigger = round(entry, 2)
        price = round(entry * 1.002, 2)

    payload = {
        "dhanClientId": get_client_id(),
        "correlationId": "WEBBUY" + str(int(time.time()))[-10:],
        "orderFlag": "SINGLE",
        "transactionType": "BUY",
        "exchangeSegment": "NSE_EQ",
        "productType": "CNC",
        "orderType": "LIMIT",
        "validity": "DAY",
        "securityId": str(security_id),
        "quantity": int(quantity),
        "price": price,
        "triggerPrice": trigger,
    }
    r = _request("POST", f"{BASE}/forever/orders", json=payload)
    body = r.json() if r.text else {}
    if r.status_code not in (200, 201):
        return {"success": False,
                "error": body.get("errorMessage") or body.get("message") or r.text[:200],
                "status": r.status_code}
    return {"success": True, "orderId": body.get("orderId"),
            "orderStatus": body.get("orderStatus"), "trigger": trigger, "price": price, "raw": body}


def get_forever_orders():
    """All forever orders (for duplicate-BUY detection)."""
    try:
        r = _request("GET", f"{BASE}/forever/orders")
        data = r.json() if r.status_code == 200 else []
        return data if isinstance(data, list) else []
    except Exception:
        return []


def has_open_forever_buy(symbol):
    """True if an active BUY forever order already exists for this symbol."""
    sym = symbol.replace(".NS", "").strip().upper()
    for o in get_forever_orders():
        if (str(o.get("tradingSymbol", "")).strip().upper() == sym
                and str(o.get("transactionType", "")).upper() == "BUY"
                and str(o.get("orderStatus", "")).upper() in ("PENDING", "CONFIRM", "TRIGGERED", "ACCEPTED")):
            return True
    return False


def modify_order(order_id, quantity, order_type, trigger_price=0, price=0):
    payload = {
        "dhanClientId": get_client_id(),
        "orderId": str(order_id),
        "orderType": order_type,
        "quantity": int(quantity),
        "price": float(price),
        "triggerPrice": float(trigger_price),
        "disclosedQuantity": 0,
        "validity": "DAY",
    }
    r = _request("PUT", f"{BASE}/orders/{order_id}", json=payload)
    body = r.json() if r.text else {}
    if r.status_code != 200:
        return {"success": False, "error": body.get("errorMessage") or r.text[:200]}
    return {"success": True, "orderId": order_id, "raw": body}


def cancel_order(order_id):
    r = _request("DELETE", f"{BASE}/orders/{order_id}")
    body = r.json() if r.text else {}
    if r.status_code != 200:
        return {"success": False, "error": body.get("errorMessage") or r.text[:200]}
    return {"success": True, "orderId": order_id, "raw": body}


# ---------------------------------------------------------------------------
# A5 live executor (2026-09-11). Explicit-level forever orders.
#
# place_forever_buy() above derives its own trigger/limit from `entry` -- right
# for screen_gpt's breakout entry, wrong for A5. A5 is a REBALANCE: the backtest
# and the forward paper books both fill at the next session's OPEN, so the
# caller computes levels that cross at the open and passes them in explicitly.
# Recording one price and placing another is how a book silently stops matching
# its own model, so these take the levels rather than inventing them.
# ---------------------------------------------------------------------------

def place_forever(security_id, quantity, side, trigger, price, symbol,
                  correlation_prefix="A5L"):
    """Place a forever (GTT-style) LIMIT/CNC order at EXPLICIT trigger and limit.

    side: "BUY" or "SELL". Levels must already be tick-rounded by the caller.
    """
    side = str(side).upper()
    if side not in ("BUY", "SELL"):
        return {"success": False, "error": "bad side " + repr(side)}
    payload = {
        "dhanClientId": get_client_id(),
        "correlationId": correlation_prefix + str(int(time.time()))[-9:],
        "orderFlag": "SINGLE",
        "transactionType": side,
        "exchangeSegment": "NSE_EQ",
        "productType": "CNC",
        "orderType": "LIMIT",
        "validity": "DAY",
        "securityId": str(security_id),
        "quantity": int(quantity),
        "price": float(price),
        "triggerPrice": float(trigger),
    }
    r = _request("POST", f"{BASE}/forever/orders", json=payload)
    body = r.json() if r.text else {}
    if r.status_code not in (200, 201):
        return {"success": False,
                "error": body.get("errorMessage") or body.get("message") or r.text[:200],
                "status": r.status_code}
    return {"success": True, "orderId": body.get("orderId"),
            "orderStatus": body.get("orderStatus"),
            "trigger": trigger, "price": price, "raw": body}


def cancel_forever_order(order_id):
    """Cancel one resting forever order (mirrors sl_engine.cancel_forever_order)."""
    r = _request("DELETE", f"{BASE}/forever/orders/{order_id}")
    body = r.json() if r.text else {}
    if r.status_code not in (200, 201, 202):
        return {"success": False,
                "error": body.get("errorMessage") or r.text[:200],
                "status": r.status_code}
    return {"success": True, "orderId": order_id, "raw": body}
