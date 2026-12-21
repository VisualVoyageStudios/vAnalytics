"""
Voyager Sync Agent — runs on your own PC, reads your MetaTrader 5 history and
uploads it to your Voyager account. Keep this window open while you use the site.

Self-contained on purpose: the installer downloads just this one file.
"""
import json
import math
import os
import time
from datetime import datetime, timedelta

import requests
import MetaTrader5 as mt5
import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

API_URL    = os.getenv("VOYAGER_API_URL", "https://vanalytics.onrender.com").rstrip("/")
BATCH_SIZE = 500          # trades per upload request (the server accepts up to 5000)
HISTORY_DAYS = 3652       # ~10 years

# Only these websites may talk to the agent, and only via localhost.
# (Origins never contain a path, so "…github.io/vanalytics" would never have matched.)
ALLOWED_ORIGINS = [
    "https://voyageranalytics.netlify.app",
    "https://visualvoyagestudios.github.io",
    "https://vanalytics.visualvoyagerbsn.workers.dev",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
]
ALLOWED_HOSTS = {"127.0.0.1:5001", "localhost:5001"}

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voyager_agent_cache.json")

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def allow_private_network(request: Request, call_next):
    # Chrome asks permission before a public website may call localhost
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


def _error(message: str, status_code: int = 200):
    return JSONResponse({"status": "error", "message": message}, status_code=status_code)


def _check_caller(request: Request):
    """Reject anything that isn't the Voyager website calling us on localhost.
    Without this, any web page you visit could make the agent upload your trade
    history into *someone else's* Voyager account (by supplying their token)."""
    host   = (request.headers.get("host") or "").lower()
    origin = request.headers.get("origin")
    if host not in ALLOWED_HOSTS:
        return _error("Blocked: unexpected host header.", 403)
    if origin not in ALLOWED_ORIGINS:
        return _error("Blocked: this request did not come from the Voyager website.", 403)
    return None


@app.get("/status")
def status():
    return {"status": "running"}


# ═════════════════════════════════════════════════════════════════════
#  Pure logic (no MetaTrader needed — unit-tested separately)
# ═════════════════════════════════════════════════════════════════════

def build_sl_tp_map(orders):
    """position_id -> the stop loss / take profit the trade was OPENED with.
    The first non-zero value wins; later orders (trailing stops etc.) must not
    overwrite it, or planned risk:reward gets computed from the moved stop."""
    result = {}
    for o in sorted(orders or [], key=lambda o: (getattr(o, "time_setup", 0), getattr(o, "ticket", 0))):
        pos_id = getattr(o, "position_id", 0)
        if not pos_id:
            continue
        entry = result.setdefault(pos_id, {"sl": None, "tp": None})
        if entry["sl"] is None and getattr(o, "sl", 0):
            entry["sl"] = float(o.sl)
        if entry["tp"] is None and getattr(o, "tp", 0):
            entry["tp"] = float(o.tp)
    return result


def build_trades(deals, sl_tp_map, offset_seconds, C):
    """Turn MT5 deals into Voyager trades — one trade per CLOSING deal.

    Fixes over the old agent:
      * direction  — a closing deal is the OPPOSITE side of the position it closes
                     (closing a BUY position is a SELL deal), so BUY/SELL was flipped
      * open price — taken from the opening deal(s), volume-weighted for scale-ins
                     (it used the exit price, so realized R:R was always 0)
      * net profit — profit + commission + swap + fees, including the share of the
                     opening deal's costs that belongs to each (partial) close
      * time       — converted from broker server time to UTC
    `C` supplies the MT5 constants (pass the MetaTrader5 module, or a stand-in).
    """
    by_position = {}
    for d in deals or []:
        if d.type not in (C.DEAL_TYPE_BUY, C.DEAL_TYPE_SELL) or not d.symbol:
            continue                      # balance / credit / charge rows etc.
        by_position.setdefault(d.position_id, []).append(d)

    closing_entries = (C.DEAL_ENTRY_OUT, C.DEAL_ENTRY_OUT_BY, C.DEAL_ENTRY_INOUT)
    trades = []

    for position_id, ds in by_position.items():
        ins  = sorted([d for d in ds if d.entry == C.DEAL_ENTRY_IN], key=lambda d: (d.time, d.ticket))
        outs = sorted([d for d in ds if d.entry in closing_entries], key=lambda d: (d.time, d.ticket))
        if not outs:
            continue                      # position is still open

        in_volume = sum(d.volume for d in ins)
        in_costs  = sum(d.commission + d.fee + d.swap for d in ins)
        if in_volume > 0:
            open_price = sum(d.price * d.volume for d in ins) / in_volume
            direction  = "BUY" if ins[0].type == C.DEAL_TYPE_BUY else "SELL"
        else:
            open_price, direction = None, None     # opened before the history window

        sl_tp = (sl_tp_map or {}).get(position_id) or {"sl": None, "tp": None}

        for out in outs:
            side = direction or ("SELL" if out.type == C.DEAL_TYPE_BUY else "BUY")
            share = min(out.volume / in_volume, 1.0) if in_volume > 0 else 0.0
            net = out.profit + out.commission + out.swap + out.fee + in_costs * share

            trades.append({
                "ticket":      str(out.ticket),
                "symbol":      out.symbol,
                "order_type":  side,
                "lot_size":    out.volume,
                "open_price":  open_price if open_price is not None else out.price,
                "close_price": out.price,
                "profit":      round(net, 2),
                "time":        int(out.time - offset_seconds),     # broker time -> UTC
                "stop_loss":   sl_tp["sl"],
                "take_profit": sl_tp["tp"],
            })

    trades.sort(key=lambda t: t["time"])
    return trades


# ── Broker server time zone ──────────────────────────────────────────

_PROBE_SYMBOLS = ["BTCUSD", "BTCUSDm", "BTCUSDc", "ETHUSD", "EURUSD", "EURUSDm", "EURUSDc",
                  "GBPUSD", "USDJPY", "XAUUSD"]


def _load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(data):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def detect_live_offset(mt5_mod, probe_symbols, sleep=time.sleep, clock=time.time):
    """Broker 'server time' is just local time stamped as if it were UTC. To find the
    offset we compare a LIVE tick's timestamp with the real UTC clock. A tick only
    counts as live if its timestamp advances between two reads — a stale tick from a
    closed market would otherwise give a wildly wrong answer."""
    first = {}
    for s in probe_symbols:
        try:
            t = mt5_mod.symbol_info_tick(s)
        except Exception:
            t = None
        if t and getattr(t, "time", 0):
            first[s] = t.time
    if not first:
        return None

    sleep(2.0)
    for s, t1 in first.items():
        try:
            t = mt5_mod.symbol_info_tick(s)
        except Exception:
            continue
        if t and t.time > t1:
            raw = t.time - clock()
            offset = int(round(raw / 900.0)) * 900          # snap to 15-minute steps
            if -14 * 3600 <= offset <= 14 * 3600:
                return offset
    return None


def resolve_server_offset(mt5_mod, server_name, symbols_in_history):
    """Returns (offset_seconds, source) where source is env | detected | cache | unknown."""
    env = os.getenv("VOYAGER_SERVER_UTC_OFFSET_HOURS", "").strip()
    if env:
        try:
            return int(float(env) * 3600), "env"
        except ValueError:
            pass

    probes = []
    try:
        watch = [s.name for s in (mt5_mod.symbols_get() or []) if getattr(s, "visible", False)]
    except Exception:
        watch = []
    for s in _PROBE_SYMBOLS + list(symbols_in_history) + watch[:30]:
        if s not in probes:
            probes.append(s)

    offset = detect_live_offset(mt5_mod, probes)
    cache = _load_cache()
    if offset is not None:
        cache[server_name or "?"] = offset
        _save_cache(cache)
        return offset, "detected"
    if (server_name or "?") in cache:
        return cache[server_name or "?"], "cache"
    return 0, "unknown"


# ── Upload ───────────────────────────────────────────────────────────

def push_trades(token, trades, account_meta, warnings):
    imported = updated = skipped = 0
    headers = {"Authorization": f"Bearer {token}"}

    for i in range(0, len(trades), BATCH_SIZE):
        chunk = trades[i:i + BATCH_SIZE]
        try:
            res = requests.post(f"{API_URL}/trades/import", params=account_meta,
                                json=chunk, headers=headers, timeout=90)
        except requests.RequestException:
            return _error("Could not reach the Voyager server. Check your internet connection and try again.")

        if res.status_code == 401:
            return _error("Your Voyager session has expired. Sign in on the website again, then retry.")
        try:
            data = res.json()
        except ValueError:
            return _error(f"The Voyager server returned an unexpected response (status {res.status_code}). Try again in a moment.")
        if res.status_code >= 400:
            return _error(str(data.get("detail") or data.get("message") or f"Upload failed (status {res.status_code})."))

        imported += data.get("imported", 0)
        updated  += data.get("updated", 0)
        skipped  += data.get("skipped", 0)

    return {"status": "success", "imported": imported, "updated": updated,
            "skipped": skipped, "warnings": warnings}


# ═════════════════════════════════════════════════════════════════════
#  Endpoint
# ═════════════════════════════════════════════════════════════════════

@app.post("/sync")
def sync(request: Request, payload: dict):
    denied = _check_caller(request)
    if denied:
        return denied

    token = (payload or {}).get("token")
    if not token:
        return _error("No token provided")

    if not mt5.initialize():
        return _error("MetaTrader 5 is not open. Please open MT5 on your computer and try again.")

    try:
        account = mt5.account_info()
        if account is None:
            return _error("MetaTrader 5 is open but not logged in to an account.")

        from_date = datetime.now() - timedelta(days=HISTORY_DAYS)
        to_date   = datetime.now() + timedelta(days=1)      # +1 day: deals stamped in broker time can be 'ahead'

        deals = mt5.history_deals_get(from_date, to_date)
        if deals is None:
            return _error("No trade history found in MT5.")
        orders = mt5.history_orders_get(from_date, to_date) or []

        history_symbols = sorted({d.symbol for d in deals if d.symbol})[:10]
        offset, source = resolve_server_offset(mt5, account.server, history_symbols)
        trades = build_trades(deals, build_sl_tp_map(orders), offset, mt5)

        meta = {"login": str(account.login), "server": account.server or "", "broker": account.company or ""}
    except Exception as e:
        print(f"Sync failed while reading MT5: {type(e).__name__}: {e}")
        return _error("Could not read your MT5 history. Make sure MT5 is open and logged in.")
    finally:
        mt5.shutdown()                      # always release MT5, even after an error

    warnings = []
    if source == "cache":
        warnings.append("The market is closed, so your broker's time zone was taken from your last sync.")
    elif source == "unknown":
        warnings.append("The market is closed and your broker's time zone isn't known yet, so trade times "
                        "are left in broker time (session stats may be a few hours off). Sync once while the market is open.")

    if not trades:
        return {"status": "success", "imported": 0, "updated": 0, "skipped": 0, "warnings": warnings}

    return push_trades(token, trades, meta, warnings)


if __name__ == "__main__":
    print("Voyager Sync Agent running...")
    print("You can now use the Sync button on the Voyager Analytics website.")
    uvicorn.run(app, host="127.0.0.1", port=5001)
