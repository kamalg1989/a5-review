#!/usr/bin/env python3
"""
Live NIFTY / SENSEX Option-Chain Snapshot Logger (Strictly Read-Only Market Data).
Supports:
  1) Live Dhan v2 API (/v2/optionchain/expirylist & /v2/optionchain) when DHAN_CLIENT_ID & DHAN_ACCESS_TOKEN are set
  2) Live NSE India Option Chain via `nse` package (zero credentials needed, default on research VPS)
Saves daily snapshots to /root/a5lab/options_lab/chain_logs/nifty_YYYYMMDD_HHMM.json
and prints live IV term structure, put/call skew, synthetic futures carry, and current P5/P6 reference strikes.
"""
import datetime as dt, json, math, os, sys, time, urllib.request
from pathlib import Path

OUT_DIR = Path("/root/a5lab/options_lab/chain_logs")
OUT_DIR.mkdir(parents=True, exist_ok=True)

def fetch_dhan_chain(underlying_scrip=13, underlying_seg="IDX_I", symbol="NIFTY", max_expiries=4):
    cid = os.environ.get("DHAN_CLIENT_ID", "").strip()
    tok = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()
    if not cid or not tok:
        return None
    headers = {"access-token": tok, "client-id": cid, "Content-Type": "application/json"}
    def post(path, payload):
        req = urllib.request.Request(f"https://api.dhan.co/v2/{path}", data=json.dumps(payload).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    exps = (post("optionchain/expirylist", {"UnderlyingScrip": underlying_scrip, "UnderlyingSeg": underlying_seg}).get("data") or [])
    now = dt.datetime.now()
    snap = {"ts": now.isoformat(), "source": "dhan_v2", "symbol": symbol, "expiries": {}}
    for es in exps[:max_expiries]:
        time.sleep(3.2)  # Dhan optionchain rate limit: 1 req / 3s
        res = post("optionchain", {"UnderlyingScrip": underlying_scrip, "UnderlyingSeg": underlying_seg, "Expiry": es}).get("data") or {}
        spot = float(res.get("last_price") or 0)
        dte = max(0, (dt.date.fromisoformat(es) - now.date()).days)
        oc = res.get("oc") or {}
        strikes = []
        for k_str, sides in sorted(oc.items(), key=lambda x: float(x[0])):
            K = float(k_str)
            if spot > 0 and abs(K / spot - 1.0) > 0.12: continue
            row = {"K": K}
            for s_key, out_key in (("pe", "PE"), ("ce", "CE")):
                leg = sides.get(s_key)
                if leg:
                    row[out_key] = {
                        "ltp": float(leg.get("last_price") or 0),
                        "bid": float(leg.get("top_bid_price") or 0),
                        "ask": float(leg.get("top_ask_price") or 0),
                        "iv": float(leg.get("implied_volatility") or 0),
                        "oi": int(leg.get("oi") or 0),
                        "vol": int(leg.get("volume") or 0),
                    }
            strikes.append(row)
        atm = min(strikes, key=lambda x: abs(x["K"] - spot)) if strikes else {"K": spot}
        ce_p = atm.get("CE", {}).get("ltp", 0.0); pe_p = atm.get("PE", {}).get("ltp", 0.0)
        syn_fwd = atm["K"] + ce_p - pe_p if (ce_p > 0 and pe_p > 0) else spot
        ann_carry = ((syn_fwd / spot - 1.0) * (365.0 / max(dte, 1)) * 100.0) if (dte > 0 and spot > 0) else 0.0
        snap["spot"] = spot
        snap["expiries"][es] = {
            "dte": dte, "atm_K": atm["K"],
            "atm_iv_pe": atm.get("PE", {}).get("iv", 0.0),
            "atm_iv_ce": atm.get("CE", {}).get("iv", 0.0),
            "syn_fwd": round(syn_fwd, 2), "ann_carry_pct": round(ann_carry, 2),
            "strikes": strikes,
        }
    return snap

def fetch_nse_nifty(max_expiries=4):
    from nse import NSE
    now = dt.datetime.now()
    snap = {"ts": now.isoformat(), "source": "nse_live", "symbol": "NIFTY", "expiries": {}}
    with NSE(download_folder=Path("/tmp")) as n:
        exps = n.optionChain("NIFTY")["records"]["expiryDates"]
        chosen = []
        for e in exps:
            if len(chosen) < 2: chosen.append(e)
            elif e.startswith(("23-", "24-", "25-", "26-", "27-", "28-", "29-", "30-", "31-")) and e not in chosen:
                chosen.append(e)
            if len(chosen) >= max_expiries: break
        for es in chosen:
            ed = dt.datetime.strptime(es, "%d-%b-%Y")
            recs = n.optionChain("NIFTY", expiry_date=ed)["records"]
            spot = float(recs["underlyingValue"])
            dte = max(0, (ed.date() - now.date()).days)
            strikes = []
            for r in sorted(recs["data"], key=lambda x: x["strikePrice"]):
                K = float(r["strikePrice"])
                if abs(K / spot - 1.0) > 0.12: continue
                row = {"K": K}
                for side in ("PE", "CE"):
                    leg = r.get(side)
                    if leg:
                        row[side] = {
                            "ltp": float(leg.get("lastPrice") or 0),
                            "bid": float(leg.get("buyPrice1") or 0),
                            "ask": float(leg.get("sellPrice1") or 0),
                            "iv": float(leg.get("impliedVolatility") or 0),
                            "oi": int(leg.get("openInterest") or 0),
                            "vol": int(leg.get("totalTradedVolume") or 0),
                        }
                strikes.append(row)
            atm = min(strikes, key=lambda x: abs(x["K"] - spot))
            ce_p = atm.get("CE", {}).get("ltp", 0.0); pe_p = atm.get("PE", {}).get("ltp", 0.0)
            syn_fwd = atm["K"] + ce_p - pe_p if (ce_p > 0 and pe_p > 0) else spot
            ann_carry = ((syn_fwd / spot - 1.0) * (365.0 / max(dte, 1)) * 100.0) if dte > 0 else 0.0
            snap["spot"] = spot
            snap["expiries"][es] = {
                "dte": dte, "atm_K": atm["K"],
                "atm_iv_pe": atm.get("PE", {}).get("iv", 0.0),
                "atm_iv_ce": atm.get("CE", {}).get("iv", 0.0),
                "syn_fwd": round(syn_fwd, 2), "ann_carry_pct": round(ann_carry, 2),
                "strikes": strikes,
            }
    return snap

if __name__ == "__main__":
    snap = fetch_dhan_chain() or fetch_nse_nifty(4)
    now = dt.datetime.now()
    fn = OUT_DIR / f"{snap['symbol'].lower()}_{now.strftime('%Y%m%d_%H%M')}.json"
    json.dump(snap, open(fn, "w"))
    print(f"Logged [{snap['source']}] {snap['symbol']} -> {fn} (Spot={snap.get('spot')})")
    for es, info in snap["expiries"].items():
        print(f"  {es:12s} DTE={info['dte']:2d}d | ATM IV PE={info['atm_iv_pe']:5.2f}% CE={info['atm_iv_ce']:5.2f}% | SynFwd={info['syn_fwd']:.1f} (Carry={info['ann_carry_pct']:+.2f}%/yr)")
