"""viz7 - BloFin trading dashboard."""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from collections import defaultdict, deque
from functools import wraps
from typing import Any, Dict, Iterable, List, Optional, Tuple

import queue as _queue_mod

from flask import Flask, Response, jsonify, redirect, render_template, request, session, stream_with_context, url_for
from werkzeug.security import check_password_hash


THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ACTIVE_DIR = os.path.abspath(os.path.join(THIS_DIR, ".."))
ROOT_DIR = os.path.abspath(os.path.join(ACTIVE_DIR, ".."))
V14MM_DIR = os.path.join(ACTIVE_DIR, "v14mm")
V14MM_ENV_PATH = os.path.join(V14MM_DIR, ".env")
PNL_SERIES_MAX = 720

app = Flask(
    __name__,
    template_folder=os.path.join(THIS_DIR, "templates"),
    static_folder=os.path.join(THIS_DIR, "static"),
)


def _load_dotenv(path: str) -> None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except FileNotFoundError:
        pass


_load_dotenv(V14MM_ENV_PATH)
DEFAULT_SYMBOL = os.environ.get("VIZ7_SYMBOL", "ETH-USDT")
MARKET_CACHE_TTL_S = float(os.environ.get("VIZ7_MARKET_CACHE_TTL_S", "1.0"))
PRIVATE_CACHE_TTL_S = float(os.environ.get("VIZ7_PRIVATE_CACHE_TTL_S", "5.0"))
FILLS_CACHE_TTL_S = float(os.environ.get("VIZ7_FILLS_CACHE_TTL_S", "20.0"))
TRADES_CACHE_TTL_S = float(os.environ.get("VIZ7_TRADES_CACHE_TTL_S", "10.0"))
KLINE_CACHE_TTL_S = float(os.environ.get("VIZ7_KLINE_CACHE_TTL_S", "20.0"))
for _path in (ROOT_DIR, ACTIVE_DIR, V14MM_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from blofin_client import (  # type: ignore
        BloFinClient,
        BloFinConfig,
        get_blofin_credentials,
        normalize_symbol,
    )
except Exception:  # pragma: no cover
    BloFinClient = None  # type: ignore
    BloFinConfig = None  # type: ignore
    get_blofin_credentials = None  # type: ignore

    def normalize_symbol(symbol: str, *, default_quote: str = "USDT") -> str:
        s = (symbol or "").strip().upper().replace("/", "-").replace("_", "-")
        if not s:
            return "ETH-USDT"
        if "-" in s:
            return s
        for quote in ("USDT", "USDC", "USD"):
            if s.endswith(quote) and len(s) > len(quote):
                return f"{s[:-len(quote)]}-{quote}"
        return f"{s}-{default_quote}"


AUTH_HASH_PATHS = [
    os.path.join(THIS_DIR, ".viz7_auth_hash"),
    os.path.join(ROOT_DIR, "unactive", "viz3", ".viz3_auth_hash"),
]
SECRET_KEY_PATH = os.path.join(THIS_DIR, ".viz7_secret_key")
_PASSWORD_HASH: Optional[str] = None
_CLIENT: Optional[Any] = None
_PNL_SERIES: deque = deque(maxlen=PNL_SERIES_MAX)
_SCREENER_CACHE: Dict[str, Any] = {"ts": 0.0, "payload": None}
_REST_FILLS_CACHE: Dict[str, Any] = {"ts": 0.0, "symbol": "", "fills": [], "err": None}
_TTL_CACHE: Dict[str, Dict[str, Any]] = {}
_TTL_CACHE_LOCK = threading.RLock()


def _norm_symbol(value: Any, default: str = DEFAULT_SYMBOL) -> str:
    raw = str(value or "").strip()
    try:
        return normalize_symbol(raw or default)
    except Exception:
        return default


def _default_symbol() -> str:
    return _norm_symbol(request.args.get("symbol") or DEFAULT_SYMBOL)


def _cached_call(key: str, ttl_s: float, fn) -> Any:
    now = time.time()
    with _TTL_CACHE_LOCK:
        entry = _TTL_CACHE.get(key)
        if entry and now - float(entry.get("ts") or 0.0) < ttl_s:
            if entry.get("ok"):
                return entry.get("value")
            raise RuntimeError(str(entry.get("error") or "cached request failed"))
    try:
        value = fn()
    except Exception as exc:
        with _TTL_CACHE_LOCK:
            _TTL_CACHE[key] = {"ts": now, "ok": False, "error": str(exc)}
        raise
    with _TTL_CACHE_LOCK:
        _TTL_CACHE[key] = {"ts": now, "ok": True, "value": value}
    return value


def _secret_key() -> str:
    try:
        with open(SECRET_KEY_PATH, "r", encoding="utf-8") as f:
            key = f.read().strip()
            if key:
                return key
    except FileNotFoundError:
        pass
    key = os.urandom(32).hex()
    try:
        with open(SECRET_KEY_PATH, "w", encoding="utf-8") as f:
            f.write(key)
    except OSError:
        pass
    return key


app.secret_key = _secret_key()


def _password_hash() -> Optional[str]:
    for path in AUTH_HASH_PATHS:
        try:
            with open(path, "r", encoding="utf-8") as f:
                value = f.read().strip()
                if value:
                    return value
        except FileNotFoundError:
            pass
    return os.environ.get("VIZ_PASSWORD_HASH")


def _check_auth() -> bool:
    global _PASSWORD_HASH
    if _PASSWORD_HASH is None:
        _PASSWORD_HASH = _password_hash()
    return True if not _PASSWORD_HASH else bool(session.get("auth_ok"))


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _check_auth():
            return fn(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "unauthorized"}), 401
        return redirect(url_for("login", next=request.path))

    return wrapper


def _client() -> Any:
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    if BloFinClient is None or BloFinConfig is None or get_blofin_credentials is None:
        raise RuntimeError("active.v14mm.blofin_client is not importable")
    creds = get_blofin_credentials()
    _CLIENT = BloFinClient(
        BloFinConfig(
            api_key=creds.api_key,
            secret_key=creds.secret_key,
            passphrase=creds.passphrase,
            rate_limit_per_s=float(os.environ.get("VIZ7_BLOFIN_RATE_LIMIT_PER_S", "2.0")),
            trade_rate_limit_per_s=float(os.environ.get("VIZ7_BLOFIN_TRADE_RATE_LIMIT_PER_S", "1.0")),
            default_position_side="hedge",
            request_timeout_s=4.0,
            order_timeout_s=1.5,
        )
    )
    return _CLIENT


def _safe_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except Exception:
        return None
    return n if math.isfinite(n) else None


def _safe_int(value: Any) -> Optional[int]:
    n = _safe_float(value)
    return int(n) if n is not None else None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _norm_order(row: Dict[str, Any], source: str) -> Dict[str, Any]:
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    return {
        "order_id": str(row.get("order_id") or row.get("orderId") or raw.get("orderId") or ""),
        "client_id": str(row.get("client_id") or row.get("clientId") or raw.get("clientOrderId") or ""),
        "symbol": _norm_symbol(row.get("symbol") or raw.get("instId")),
        "side": str(row.get("side") or raw.get("side") or "").upper(),
        "price": _safe_float(row.get("price") or raw.get("price")),
        "size": _safe_float(row.get("size") or row.get("qty") or raw.get("size")),
        "status": row.get("status") or raw.get("state") or "OPEN",
        "type": row.get("orderType") or row.get("type") or raw.get("orderType"),
        "reduce_only": row.get("reduceOnly") or raw.get("reduceOnly"),
        "source": source,
    }


def _norm_fill(row: Dict[str, Any], source: str) -> Dict[str, Any]:
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    ts_ms = _safe_int(row.get("ts_ms") or row.get("ctime") or raw.get("ts"))
    if ts_ms is None:
        ts = _safe_float(row.get("ts"))
        ts_ms = int(ts * 1000) if ts else None
    return {
        "ts_ms": ts_ms,
        "order_id": str(row.get("order_id") or row.get("orderId") or raw.get("orderId") or ""),
        "trade_id": str(row.get("trade_id") or row.get("tradeId") or raw.get("tradeId") or ""),
        "symbol": _norm_symbol(row.get("symbol") or raw.get("instId")),
        "side": str(row.get("side") or raw.get("side") or "").upper(),
        "price": _safe_float(row.get("price") or raw.get("fillPrice")),
        "size": _safe_float(row.get("size") or row.get("qty") or raw.get("fillSize")),
        "fee": _safe_float(row.get("fee") or raw.get("fee")),
        "pnl": _safe_float(row.get("pnl") or raw.get("fillPnl")),
        "source": source,
    }


def _norm_position(row: Dict[str, Any], symbol: Optional[str], source: str) -> Dict[str, Any]:
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    side = str(row.get("side") or raw.get("positionSide") or "NET").upper()
    qty = _safe_float(row.get("qty") or row.get("qty_base") or raw.get("positions"))
    if qty is None:
        qty = _safe_float(row.get("net_position_base"))
    signed = qty or 0.0
    if side in {"SHORT", "SELL"}:
        signed = -abs(signed)
    elif side in {"LONG", "BUY"}:
        signed = abs(signed)
    return {
        "position_id": str(row.get("position_id") or row.get("positionId") or raw.get("positionId") or ""),
        "symbol": _norm_symbol(row.get("symbol") or raw.get("instId") or symbol),
        "side": "SHORT" if signed < 0 else "LONG" if signed > 0 else side,
        "qty": abs(signed),
        "signed_qty": signed,
        "entry_price": _safe_float(row.get("entry_price") or row.get("avgOpenPrice") or raw.get("averagePrice")),
        "mark_price": _safe_float(row.get("mark_price") or row.get("mid_price")),
        "liq_price": _safe_float(row.get("liqPrice") or raw.get("liquidationPrice")),
        "unrealized_pnl": _safe_float(row.get("unrealised_pnl") or row.get("unrealizedPNL") or raw.get("unrealizedPnl")),
        "leverage": _safe_float(row.get("leverage") or raw.get("leverage")),
        "margin": _safe_float(row.get("entryValue") or raw.get("margin") or raw.get("initialMargin")),
        "source": source,
    }


def _rest_positions(symbol: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        sym = _norm_symbol(symbol)
        rows = _cached_call(
            f"private:positions:{sym}",
            PRIVATE_CACHE_TTL_S,
            lambda: _client().get_pending_positions(symbol=sym),
        )
        return [_norm_position(row, sym, "rest") for row in rows], None
    except Exception as exc:
        return [], str(exc)


def _rest_orders(symbol: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        sym = _norm_symbol(symbol)
        payload = _cached_call(
            f"private:orders:{sym}",
            PRIVATE_CACHE_TTL_S,
            lambda: _client().get_pending_orders(symbol=sym, limit=100),
        )
        rows = payload.get("orderList", [])
        return [_norm_order(row, "rest") for row in rows], None
    except Exception as exc:
        return [], str(exc)


def _rest_fills(symbol: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        sym = _norm_symbol(symbol)
        payload = _cached_call(
            f"private:fills:{sym}",
            FILLS_CACHE_TTL_S,
            lambda: _client().get_history_trades(symbol=sym, limit=100),
        )
        rows = payload.get("tradeList", [])
        return [_norm_fill(row, "rest") for row in rows], None
    except Exception as exc:
        return [], str(exc)


def _cached_rest_fills(symbol: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    now = time.time()
    sym = _norm_symbol(symbol)
    if (
        _REST_FILLS_CACHE.get("symbol") == sym
        and now - float(_REST_FILLS_CACHE.get("ts") or 0.0) < FILLS_CACHE_TTL_S
    ):
        return list(_REST_FILLS_CACHE.get("fills") or []), _REST_FILLS_CACHE.get("err")
    fills, err = _rest_fills(sym)
    _REST_FILLS_CACHE.update({"ts": now, "symbol": sym, "fills": list(fills), "err": err})
    return fills, err


def _rest_market(symbol: str) -> Tuple[Dict[str, Any], Optional[str]]:
    try:
        sym = _norm_symbol(symbol)
        ticker = _cached_call(
            f"public:ticker:{sym}",
            MARKET_CACHE_TTL_S,
            lambda: _client().get_ticker(sym) or {},
        )
        bid = _safe_float(ticker.get("bidPrice"))
        ask = _safe_float(ticker.get("askPrice"))
        mid = _safe_float(ticker.get("mid") or ticker.get("lastPrice") or ticker.get("markPrice"))
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        return {
            "symbol": sym,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "spread_bps": ((ask - bid) / mid * 10000.0) if bid and ask and mid else None,
            "ts_ms": _safe_int(ticker.get("time")) or _now_ms(),
        }, None
    except Exception as exc:
        return {}, str(exc)


def _sum_pnl(positions: Iterable[Dict[str, Any]], fills: Iterable[Dict[str, Any]]) -> Dict[str, float]:
    upnl = sum((_safe_float(p.get("unrealized_pnl")) or 0.0) for p in positions)
    realized = sum((_safe_float(f.get("pnl")) or 0.0) for f in fills)
    fees = sum((_safe_float(f.get("fee")) or 0.0) for f in fills)
    return {
        "unrealized": upnl,
        "realized": realized,
        "fees": fees,
        "net": upnl + realized - abs(fees),
    }


def _dedupe(items: List[Dict[str, Any]], keys: Tuple[str, ...]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        ident = tuple(str(item.get(k) or "") for k in keys)
        if ident in seen:
            continue
        seen.add(ident)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Persistent fill ledger
#
# BloFin fill history is still mirrored into JSONL, then served from a deduped
# in-memory index so chart dots survive short REST outages and server restarts.
# ---------------------------------------------------------------------------

_LEDGER_DIR = os.path.join(THIS_DIR, ".viz7_ledger")
_LEDGER_FILLS_PATH = os.path.join(_LEDGER_DIR, "blofin_fills.jsonl")
_FILL_MAX_AGE_MS = int(30 * 86400 * 1000)
_FILL_STORE_MAX = 500000
_fill_store: Dict[str, Dict[str, Any]] = {}
_fill_index: Dict[str, List[Dict[str, Any]]] = {}
_fill_store_lock = threading.RLock()
_ledger_lock = threading.Lock()
_ledger_loaded = False


def _fill_key(fill: Dict[str, Any]) -> str:
    eid = fill.get("order_id") or fill.get("trade_id") or ""
    return "|".join(
        str(part or "")
        for part in (
            fill.get("exchange") or "blofin",
            eid,
            fill.get("ts_ms"),
            fill.get("side"),
            fill.get("price"),
            fill.get("size"),
        )
    )


def _append_jsonl(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, separators=(",", ":"), sort_keys=True))
        f.write("\n")


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except FileNotFoundError:
        return []
    except Exception as exc:
        app.logger.debug("viz7 ledger read failed: %s", exc)
    return out


def _ledger_symbol(row: Dict[str, Any]) -> str:
    return _norm_symbol(row.get("symbol") or row.get("product_id") or "ETH-USDT")


def _index_insert_fill(row: Dict[str, Any]) -> None:
    sym = _ledger_symbol(row)
    bucket = _fill_index.setdefault(sym, [])
    ts_ms = int(row.get("ts_ms") or 0)
    if not bucket:
        bucket.append(row)
    elif ts_ms >= int(bucket[0].get("ts_ms") or 0):
        bucket.insert(0, row)
    elif ts_ms <= int(bucket[-1].get("ts_ms") or 0):
        bucket.append(row)
    else:
        lo, hi = 0, len(bucket)
        while lo < hi:
            mid = (lo + hi) // 2
            if int(bucket[mid].get("ts_ms") or 0) < ts_ms:
                hi = mid
            else:
                lo = mid + 1
        bucket.insert(lo, row)


def _index_remove_fill(row: Dict[str, Any]) -> None:
    bucket = _fill_index.get(_ledger_symbol(row))
    if not bucket:
        return
    try:
        bucket.remove(row)
    except ValueError:
        pass


def _ledger_load_once() -> None:
    global _ledger_loaded
    if _ledger_loaded:
        return
    with _ledger_lock:
        if _ledger_loaded:
            return
        rows = _read_jsonl(_LEDGER_FILLS_PATH)
        loaded = 0
        with _fill_store_lock:
            for row in rows:
                row.setdefault("exchange", "blofin")
                row["symbol"] = _ledger_symbol(row)
                k = _fill_key(row)
                if not k or k in _fill_store:
                    continue
                _fill_store[k] = row
                loaded += 1
            for row in _fill_store.values():
                _index_insert_fill(row)
        _ledger_loaded = True
        if loaded:
            app.logger.info("viz7 ledger: hydrated %d BloFin fills", loaded)


def _warm_ledger_async() -> None:
    def _worker() -> None:
        try:
            _ledger_load_once()
        except Exception as exc:
            app.logger.warning("viz7 ledger warmup failed: %s", exc)

    threading.Thread(target=_worker, daemon=True).start()


def _ingest_fills(fills: List[Dict[str, Any]]) -> None:
    if not fills:
        return
    _ledger_load_once()
    cutoff_ms = _now_ms() - _FILL_MAX_AGE_MS
    new_rows: List[Dict[str, Any]] = []
    with _fill_store_lock:
        for fill in fills:
            if not isinstance(fill, dict):
                continue
            row = dict(fill)
            row.setdefault("exchange", "blofin")
            row["symbol"] = _ledger_symbol(row)
            if not row.get("ts_ms") or row.get("price") is None:
                continue
            k = _fill_key(row)
            if k and k not in _fill_store:
                _fill_store[k] = row
                _index_insert_fill(row)
                new_rows.append(row)
        if len(_fill_store) > _FILL_STORE_MAX:
            stale = [(k, v) for k, v in _fill_store.items() if int(v.get("ts_ms") or 0) < cutoff_ms]
            for k, v in stale:
                _index_remove_fill(v)
                del _fill_store[k]
    if new_rows:
        with _ledger_lock:
            for row in new_rows:
                try:
                    _append_jsonl(_LEDGER_FILLS_PATH, row)
                except Exception as exc:
                    app.logger.warning("viz7 ledger append failed: %s", exc)


def _query_fills(symbol: str, cutoff_ms: int, limit: int) -> List[Dict[str, Any]]:
    _ledger_load_once()
    sym = _norm_symbol(symbol)
    with _fill_store_lock:
        bucket = list(_fill_index.get(sym, []))
    out = []
    seen = set()
    for fill in bucket:
        ts_ms = int(fill.get("ts_ms") or 0)
        if ts_ms < cutoff_ms:
            break
        key = _fill_key(fill)
        if key in seen:
            continue
        seen.add(key)
        out.append(fill)
        if len(out) >= limit:
            break
    return out


def _ledger_counts() -> Dict[str, Any]:
    _ledger_load_once()
    with _fill_store_lock:
        total = len(_fill_store)
        by_symbol = {sym: len(rows) for sym, rows in _fill_index.items()}
    return {"path": _LEDGER_FILLS_PATH, "total": total, "by_symbol": by_symbol}


_warm_ledger_async()

# ── Order book engine ─────────────────────────────────────────────────────────
try:
    import ob_server as _ob
    _ob.start()
except Exception as _ob_exc:
    _ob = None  # type: ignore
    app.logger.warning("ob_server unavailable: %s", _ob_exc)


def _raw_volume(row: Dict[str, Any]) -> Optional[float]:
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    for key in ("volCurrency24h", "volCcy24h", "quoteVolume24h", "quoteVolume", "volUsd24h"):
        val = _safe_float(raw.get(key))
        if val is not None:
            return val
    last = _safe_float(row.get("lastPrice") or raw.get("last"))
    base_vol = None
    for key in ("vol24h", "volume24h", "baseVolume24h"):
        base_vol = _safe_float(raw.get(key))
        if base_vol is not None:
            break
    return last * base_vol if last is not None and base_vol is not None else None


def _instrument_map(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out = {}
    for row in rows:
        sym = row.get("symbol")
        if sym:
            out[str(sym)] = row
    return out


def _build_screener(refresh: bool = False) -> Dict[str, Any]:
    now = time.time()
    if not refresh and _SCREENER_CACHE["payload"] and now - _SCREENER_CACHE["ts"] < 20:
        return _SCREENER_CACHE["payload"]
    tickers = _client().get_tickers()
    instruments = _instrument_map(_client().get_trading_pairs())
    rows = []
    for ticker in tickers:
        sym = str(ticker.get("symbol") or "")
        inst = instruments.get(sym, {})
        bid = _safe_float(ticker.get("bidPrice"))
        ask = _safe_float(ticker.get("askPrice"))
        mid = _safe_float(ticker.get("mid") or ticker.get("lastPrice"))
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        if not sym or not bid or not ask or not mid or mid <= 0:
            continue
        spread_bps = (ask - bid) / mid * 10000.0
        tick = _safe_float(inst.get("priceStep"))
        tick_bps = (tick / mid * 10000.0) if tick and mid else None
        quote_vol = _raw_volume(ticker)
        min_qty = _safe_float(inst.get("minQty") or inst.get("minTradeVolume"))
        min_notional = min_qty * mid if min_qty is not None else None
        required = 3.0 + (tick_bps or 0.0)
        excess = spread_bps - required
        edge_pool = max(0.0, excess) * (quote_vol or 0.0) / 10000.0
        score = excess * math.log10(max((quote_vol or 0.0), 10.0)) - (tick_bps or 0.0) * 0.25
        rows.append(
            {
                "product_id": sym,
                "base": inst.get("base"),
                "quote": inst.get("quote"),
                "price": mid,
                "bid": bid,
                "ask": ask,
                "bid_size": _safe_float(ticker.get("bidSize")),
                "ask_size": _safe_float(ticker.get("askSize")),
                "spread_bps": spread_bps,
                "required_spread_bps": required,
                "excess_bps": excess,
                "tick_bps": tick_bps,
                "quote_volume_24h": quote_vol,
                "edge_pool_usdt": edge_pool,
                "min_notional": min_notional,
                "max_leverage": _safe_float(inst.get("maxLeverage")),
                "score": score,
                "profitable": excess > 0,
            }
        )
    rows.sort(key=lambda r: (_safe_float(r.get("score")) or -999999.0), reverse=True)
    payload = {
        "success": True,
        "ts_ms": _now_ms(),
        "assumptions": {"required_base_bps": 3.0, "required_spread_bps": 3.0},
        "rows": rows,
    }
    _SCREENER_CACHE.update({"ts": now, "payload": payload})
    return payload


def _blofin_bar(interval_s: int) -> str:
    if interval_s < 60:
        return "1m"
    mapping = {
        60: "1m",
        300: "5m",
        900: "15m",
        1800: "30m",
        3600: "1H",
        14400: "4H",
        21600: "6H",
        43200: "12H",
        86400: "1D",
    }
    return mapping.get(interval_s, "1m")


def _parse_kline_row(row: Any) -> Optional[Dict[str, Any]]:
    if isinstance(row, dict):
        ts = _safe_int(row.get("ts") or row.get("time") or row.get("timestamp"))
        open_px = _safe_float(row.get("open") or row.get("o"))
        high = _safe_float(row.get("high") or row.get("h"))
        low = _safe_float(row.get("low") or row.get("l"))
        close = _safe_float(row.get("close") or row.get("c"))
        volume = _safe_float(row.get("volume") or row.get("vol") or row.get("v"))
    elif isinstance(row, (list, tuple)) and len(row) >= 5:
        ts = _safe_int(row[0])
        open_px = _safe_float(row[1])
        high = _safe_float(row[2])
        low = _safe_float(row[3])
        close = _safe_float(row[4])
        volume = _safe_float(row[5]) if len(row) > 5 else None
    else:
        return None
    if ts is None or open_px is None or high is None or low is None or close is None:
        return None
    if ts > 10_000_000_000:
        ts = int(ts / 1000)
    return {"time": ts, "open": open_px, "high": high, "low": low, "close": close, "volume": volume}


def _connect_candles(candles: List[Dict[str, Any]], interval_s: int, window_sec: int) -> List[Dict[str, Any]]:
    clean = []
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        t = _safe_int(candle.get("time"))
        open_px = _safe_float(candle.get("open"))
        high = _safe_float(candle.get("high"))
        low = _safe_float(candle.get("low"))
        close = _safe_float(candle.get("close"))
        if t is None or open_px is None or high is None or low is None or close is None:
            continue
        clean.append(
            {
                "time": int(t // interval_s * interval_s),
                "open": open_px,
                "high": high,
                "low": low,
                "close": close,
                "volume": _safe_float(candle.get("volume")) or 0.0,
            }
        )
    if not clean:
        return []

    by_time: Dict[int, Dict[str, Any]] = {}
    for candle in sorted(clean, key=lambda c: c["time"]):
        t = candle["time"]
        existing = by_time.get(t)
        if existing is None:
            by_time[t] = candle
        else:
            existing["high"] = max(existing["high"], candle["high"])
            existing["low"] = min(existing["low"], candle["low"])
            existing["close"] = candle["close"]
            existing["volume"] = (existing.get("volume") or 0.0) + (candle.get("volume") or 0.0)

    now_bucket = int(time.time() // interval_s * interval_s)
    cutoff_bucket = int((int(time.time()) - window_sec) // interval_s * interval_s)
    start = max(min(by_time), cutoff_bucket)
    end = max(max(by_time), now_bucket)
    out = []
    last_close: Optional[float] = None
    t = start
    while t <= end:
        candle = by_time.get(t)
        if candle is None:
            if last_close is not None:
                candle = {"time": t, "open": last_close, "high": last_close, "low": last_close, "close": last_close, "volume": 0.0}
                out.append(candle)
        else:
            if last_close is not None and candle["open"] != last_close:
                candle = dict(candle)
                candle["open"] = last_close
                candle["high"] = max(candle["high"], last_close)
                candle["low"] = min(candle["low"], last_close)
            out.append(candle)
            last_close = candle["close"]
        t += interval_s
    return out


def _trade_time_ms(row: Dict[str, Any]) -> Optional[int]:
    ts = _safe_int(row.get("ts") or row.get("time") or row.get("timestamp"))
    if ts is None:
        return None
    return ts if ts > 10_000_000_000 else ts * 1000


def _trade_price_size(row: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    return (
        _safe_float(row.get("price") or row.get("px") or row.get("fillPrice")),
        _safe_float(row.get("size") or row.get("sz") or row.get("qty") or row.get("amount")),
    )


def _candles_from_trades(symbol: str, interval_s: int, window_sec: int) -> List[Dict[str, Any]]:
    sym = _norm_symbol(symbol)
    try:
        trades = _cached_call(
            f"public:trades:{sym}:500",
            TRADES_CACHE_TTL_S,
            lambda: _client().get_trades(sym, limit="500"),
        )
    except Exception:
        market, _err = _rest_market(sym)
        mid = _safe_float(market.get("mid"))
        if not mid:
            raise
        now_bucket = int(time.time() // interval_s * interval_s)
        return _connect_candles(
            [{"time": now_bucket, "open": mid, "high": mid, "low": mid, "close": mid, "volume": 0.0}],
            interval_s,
            window_sec,
        )
    cutoff_ms = _now_ms() - window_sec * 1000
    buckets: Dict[int, Dict[str, Any]] = {}
    for row in trades:
        if not isinstance(row, dict):
            continue
        ts_ms = _trade_time_ms(row)
        price, size = _trade_price_size(row)
        if ts_ms is None or ts_ms < cutoff_ms or price is None or price <= 0:
            continue
        bucket = int((ts_ms // 1000) // interval_s * interval_s)
        candle = buckets.get(bucket)
        if candle is None:
            buckets[bucket] = {
                "time": bucket,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": size or 0.0,
            }
        else:
            candle["high"] = max(candle["high"], price)
            candle["low"] = min(candle["low"], price)
            candle["close"] = price
            candle["volume"] = (candle.get("volume") or 0.0) + (size or 0.0)
    out = [buckets[k] for k in sorted(buckets)]
    if not out:
        market, _err = _rest_market(sym)
        mid = _safe_float(market.get("mid"))
        if mid:
            now_bucket = int(time.time() // interval_s * interval_s)
            out.append({"time": now_bucket, "open": mid, "high": mid, "low": mid, "close": mid, "volume": 0.0})
    return _connect_candles(out, interval_s, window_sec)


def _chart_candles(symbol: str, interval_s: int, window_sec: int) -> List[Dict[str, Any]]:
    sym = _norm_symbol(symbol)
    try:
        if interval_s < 60:
            return _candles_from_trades(sym, interval_s, window_sec)
        limit = max(10, min(300, int(math.ceil(window_sec / interval_s)) + 5))
        bar = _blofin_bar(interval_s)
        rows = _cached_call(
            f"public:kline:{sym}:{bar}:{limit}",
            KLINE_CACHE_TTL_S,
            lambda: _client().get_kline(sym, bar, limit=limit),
        )
        candles = []
        cutoff = int(time.time()) - window_sec
        for row in rows:
            candle = _parse_kline_row(row)
            if candle and candle["time"] >= cutoff:
                candles.append(candle)
        candles.sort(key=lambda c: c["time"])
        if candles:
            return _connect_candles(candles, interval_s, window_sec)
    except Exception:
        pass

    market, _err = _rest_market(sym)
    mid = _safe_float(market.get("mid"))
    if not mid:
        raise RuntimeError("no candle data and BloFin ticker unavailable")
    now_bucket = int(time.time() // interval_s * interval_s)
    return _connect_candles(
        [{"time": now_bucket, "open": mid, "high": mid, "low": mid, "close": mid, "volume": 0.0}],
        interval_s,
        window_sec,
    )


@app.route("/")
@require_auth
def index():
    return redirect(url_for("chart_page"))


@app.route("/chart")
@require_auth
def chart_page():
    return render_template("chart.html")


@app.route("/trading")
@require_auth
def trading_page():
    return render_template("trading.html")


@app.route("/screener")
@require_auth
def screener_page():
    return render_template("screener.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        global _PASSWORD_HASH
        if _PASSWORD_HASH is None:
            _PASSWORD_HASH = _password_hash()
        password = request.form.get("password", "")
        if not _PASSWORD_HASH or check_password_hash(_PASSWORD_HASH, password):
            session["auth_ok"] = True
            nxt = request.args.get("next") or url_for("chart_page")
            return redirect(nxt if nxt.startswith("/") and "://" not in nxt else url_for("chart_page"))
        return render_template("login.html", error="bad password")
    return render_template("login.html", error="")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/status")
@require_auth
def api_status():
    symbol = _default_symbol()
    return jsonify(
        {
            "success": True,
            "fill_ledger": _ledger_counts(),
            "product_id": symbol,
            "source": "blofin_client",
            "timestamp": time.time(),
            "cache_ttl_s": {
                "market": MARKET_CACHE_TTL_S,
                "private": PRIVATE_CACHE_TTL_S,
                "fills": FILLS_CACHE_TTL_S,
            },
        }
    )


@app.route("/api/trading")
@require_auth
def api_trading():
    symbol = _default_symbol()
    try:
        fills_window = int(request.args.get("fills_window") or request.args.get("window") or (4 * 3600))
    except Exception:
        fills_window = 4 * 3600
    fills_window = max(60, min(fills_window, 30 * 86400))
    try:
        fills_limit = int(request.args.get("fills_limit") or 5000)
    except Exception:
        fills_limit = 5000
    fills_limit = max(80, min(fills_limit, 20000))
    errors: Dict[str, str] = {}

    market, err = _rest_market(symbol)
    if err:
        errors["market_rest"] = err

    rest_orders, err = _rest_orders(symbol)
    if err:
        errors["orders_rest"] = err
    orders = _dedupe(rest_orders, ("order_id", "client_id", "price", "side"))
    orders.sort(key=lambda o: ((o.get("side") != "SELL"), -(o.get("price") or 0.0)))

    rest_fills, err = _cached_rest_fills(symbol)
    if err:
        errors["fills_rest"] = err
    _ingest_fills(rest_fills)
    cutoff_ms = _now_ms() - fills_window * 1000
    fills = _query_fills(symbol, cutoff_ms, fills_limit)

    positions, err = _rest_positions(symbol)
    if err:
        errors["positions_rest"] = err
    for pos in positions:
        if pos.get("mark_price") is None:
            pos["mark_price"] = market.get("mid")
        if pos.get("unrealized_pnl") is None and pos.get("entry_price") and pos.get("mark_price"):
            sign = -1.0 if pos.get("side") == "SHORT" else 1.0
            pos["unrealized_pnl"] = (pos["mark_price"] - pos["entry_price"]) * (pos.get("qty") or 0.0) * sign

    pnl = _sum_pnl(positions, fills)
    _PNL_SERIES.append({"ts_ms": _now_ms(), **pnl})

    return jsonify(
        {
            "success": True,
            "symbol": symbol,
            "source": "blofin_client",
            "market": market,
            "orders": orders,
            "fills": fills,
            "fills_source": "ledger",
            "fills_window": fills_window,
            "positions": positions,
            "pnl": pnl,
            "pnl_series": list(_PNL_SERIES),
            "bias": {},
            "errors": errors,
            "ts_ms": _now_ms(),
        }
    )


@app.route("/api/chart_candles")
@require_auth
def api_chart_candles():
    symbol = _default_symbol()
    try:
        interval_s = int(request.args.get("interval") or 60)
    except Exception:
        interval_s = 60
    supported = [5, 15, 30, 60, 300, 900, 1800, 3600, 14400, 86400]
    interval_s = min(supported, key=lambda value: abs(value - interval_s))
    try:
        window_sec = int(request.args.get("window") or 14400)
    except Exception:
        window_sec = 14400
    window_sec = max(60, min(window_sec, 7 * 86400))
    try:
        candles = _chart_candles(symbol, interval_s, window_sec)
        return jsonify(
            {
                "success": True,
                "symbol": symbol,
                "interval_s": interval_s,
                "window_sec": window_sec,
                "candles": candles,
                "ts_ms": _now_ms(),
            }
        )
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc), "symbol": symbol, "candles": [], "ts_ms": _now_ms()}), 500


@app.route("/api/chart_tick")
@require_auth
def api_chart_tick():
    symbol = _default_symbol()
    market, err = _rest_market(symbol)
    return jsonify(
        {
            "success": bool(market.get("mid")),
            "symbol": symbol,
            "source": "blofin_client",
            "error": err,
            "market": market,
            "ts_ms": _now_ms(),
        }
    )


@app.route("/api/screener")
@require_auth
def api_screener():
    try:
        return jsonify(_build_screener(refresh=request.args.get("refresh") == "1"))
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc), "rows": [], "ts_ms": _now_ms()}), 500


@app.route("/journal")
@require_auth
def journal_page():
    return render_template("journal.html")


@app.route("/api/journal")
@require_auth
def api_journal():
    try:
        window_days = int(request.args.get("days") or 0)
    except Exception:
        window_days = 0
    symbol_filter = (request.args.get("symbol") or "").strip().upper().replace("/", "-").replace("_", "-")

    _ledger_load_once()
    with _fill_store_lock:
        all_fills = list(_fill_store.values())

    cutoff_ms = (_now_ms() - window_days * 86400 * 1000) if window_days > 0 else 0

    # Step 1 — bucket qualifying fills by order_id so partial fills collapse into one trade
    order_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for f in all_fills:
        pnl = _safe_float(f.get("pnl"))
        if pnl is None or abs(pnl) < 1e-10:
            continue
        ts_ms = int(f.get("ts_ms") or 0)
        if cutoff_ms > 0 and ts_ms < cutoff_ms:
            continue
        sym = str(f.get("symbol") or "")
        if symbol_filter and sym.upper() != symbol_filter:
            continue
        oid = str(f.get("order_id") or "").strip() or str(f.get("trade_id") or "").strip()
        if not oid:
            oid = _fill_key(f) or f"anon_{id(f)}"
        order_buckets[oid].append(f)

    # Step 2 — collapse each bucket into a single trade record
    trades: List[Dict[str, Any]] = []
    for oid, fills in order_buckets.items():
        fills.sort(key=lambda x: int(x.get("ts_ms") or 0))
        total_size = sum(_safe_float(f.get("size")) or 0.0 for f in fills)
        if total_size > 0:
            wavg_price: Optional[float] = sum(
                (_safe_float(f.get("price")) or 0.0) * (_safe_float(f.get("size")) or 0.0)
                for f in fills
            ) / total_size
        else:
            wavg_price = _safe_float(fills[0].get("price"))
        gross_pnl = sum(_safe_float(f.get("pnl")) or 0.0 for f in fills)
        total_fee = sum(abs(_safe_float(f.get("fee")) or 0.0) for f in fills)
        net_pnl = gross_pnl - total_fee
        closing_side = str(fills[0].get("side") or "").upper()
        if closing_side == "SELL":
            position_side = "LONG"
        elif closing_side == "BUY":
            position_side = "SHORT"
        else:
            position_side = "UNKNOWN"
        trades.append({
            "ts_ms": int(fills[0].get("ts_ms") or 0),
            "order_id": oid,
            "symbol": str(fills[0].get("symbol") or ""),
            "side": closing_side,
            "position_side": position_side,
            "price": wavg_price,
            "size": total_size,
            "gross_pnl": gross_pnl,
            "fee": total_fee,
            "net_pnl": net_pnl,
            "fill_count": len(fills),
            "exchange": str(fills[0].get("exchange") or "blofin"),
        })

    trades.sort(key=lambda t: t["ts_ms"])
    n = len(trades)

    if n == 0:
        return jsonify({
            "success": True, "ts_ms": _now_ms(), "trade_count": 0,
            "period_start_ms": None, "period_end_ms": None, "period_days": 0,
            "simple": {"total_trades": 0}, "pro": {}, "daily_summary": [], "recent_trades": [],
        })

    wins = [t for t in trades if t["net_pnl"] > 0]
    losses = [t for t in trades if t["net_pnl"] < 0]
    n_wins, n_losses = len(wins), len(losses)
    gross_profit = sum(t["net_pnl"] for t in wins)
    gross_loss = abs(sum(t["net_pnl"] for t in losses))
    total_pnl = sum(t["net_pnl"] for t in trades)
    win_rate = n_wins / n
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else 999.0
    avg_win = gross_profit / n_wins if n_wins > 0 else 0.0
    avg_loss = gross_loss / n_losses if n_losses > 0 else 0.0

    streak = 0
    for t in reversed(trades):
        if t["net_pnl"] > 0:
            if streak >= 0:
                streak += 1
            else:
                break
        elif t["net_pnl"] < 0:
            if streak <= 0:
                streak -= 1
            else:
                break

    # Daily aggregation — used for summary array and Sharpe/Sortino inputs
    daily_agg: Dict[int, Dict[str, Any]] = defaultdict(
        lambda: {"pnl": 0.0, "n": 0, "wins": 0, "losses": 0}
    )
    for t in trades:
        day_key = t["ts_ms"] // (86400 * 1000)
        daily_agg[day_key]["pnl"] += t["net_pnl"]
        daily_agg[day_key]["n"] += 1
        if t["net_pnl"] > 0:
            daily_agg[day_key]["wins"] += 1
        elif t["net_pnl"] < 0:
            daily_agg[day_key]["losses"] += 1

    daily_returns = [v["pnl"] for v in daily_agg.values()]
    daily_summary = sorted(
        [
            {
                "date": time.strftime("%Y-%m-%d", time.gmtime(dk * 86400)),
                "day_ms": dk * 86400 * 1000,
                "pnl": round(v["pnl"], 4),
                "n_trades": v["n"],
                "wins": v["wins"],
                "losses": v["losses"],
            }
            for dk, v in daily_agg.items()
        ],
        key=lambda x: x["day_ms"],
    )

    daily_pnls = [d["pnl"] for d in daily_summary]
    best_day = max(daily_summary, key=lambda d: d["pnl"])
    worst_day = min(daily_summary, key=lambda d: d["pnl"])
    avg_daily_pnl = sum(daily_pnls) / len(daily_pnls)

    simple = {
        "total_trades": n,
        "win_rate": win_rate,
        "profit_factor": min(profit_factor, 999.0),
        "total_pnl": round(total_pnl, 4),
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(-gross_loss, 4),
        "avg_win": round(avg_win, 4),
        "avg_loss": round(-avg_loss, 4),
        "best_trade": round(max(t["net_pnl"] for t in trades), 4),
        "worst_trade": round(min(t["net_pnl"] for t in trades), 4),
        "avg_trade_pnl": round(total_pnl / n, 4),
        "current_streak": streak,
        "total_fees": round(sum(t["fee"] for t in trades), 4),
        "best_day": {"date": best_day["date"], "pnl": best_day["pnl"]},
        "worst_day": {"date": worst_day["date"], "pnl": worst_day["pnl"]},
        "avg_daily_pnl": round(avg_daily_pnl, 4),
    }

    # Equity curve + drawdown
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    equity_curve: List[Dict[str, Any]] = []
    for t in trades:
        equity += t["net_pnl"]
        if equity > peak:
            peak = equity
        dd = equity - peak
        if dd < max_dd:
            max_dd = dd
        equity_curve.append({"ts_ms": t["ts_ms"], "v": round(equity, 4)})

    max_dd_pct = (max_dd / peak * 100) if peak > 0 else 0.0
    calmar = round(total_pnl / abs(max_dd), 3) if max_dd < -1e-10 else None
    recovery_factor = round(total_pnl / abs(max_dd), 3) if max_dd < -1e-10 else None

    sharpe = sortino = None
    if len(daily_returns) > 1:
        mean_r = sum(daily_returns) / len(daily_returns)
        variance = sum((r - mean_r) ** 2 for r in daily_returns) / max(1, len(daily_returns) - 1)
        std_r = variance ** 0.5
        if std_r > 0:
            sharpe = round(mean_r / std_r * (252 ** 0.5), 3)
        down_sq = sum(r ** 2 for r in daily_returns if r < 0)
        if down_sq > 0:
            down_std = (down_sq / len(daily_returns)) ** 0.5
            if down_std > 0:
                sortino = round(mean_r / down_std * (252 ** 0.5), 3)

    kelly = None
    if avg_win > 0 and avg_loss > 0:
        kelly = round((win_rate - (1 - win_rate) / (avg_win / avg_loss)) * 100, 2)

    var_95 = None
    if len(daily_returns) >= 10:
        sorted_r = sorted(daily_returns)
        var_95 = round(sorted_r[max(0, int(len(sorted_r) * 0.05))], 4)

    avg_r = round(sum(t["net_pnl"] / avg_loss for t in trades) / n, 3) if avg_loss > 0 else None
    expectancy = round(win_rate * avg_win - (1 - win_rate) * avg_loss, 4)

    max_cw = max_cl = cw = cl = 0
    for t in trades:
        if t["net_pnl"] > 0:
            cw += 1; cl = 0; max_cw = max(max_cw, cw)
        elif t["net_pnl"] < 0:
            cl += 1; cw = 0; max_cl = max(max_cl, cl)

    sym_map: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0})
    for t in trades:
        s = t["symbol"]
        sym_map[s]["n"] += 1
        sym_map[s]["pnl"] += t["net_pnl"]
        if t["net_pnl"] > 0:
            sym_map[s]["wins"] += 1
    by_symbol = sorted(
        [{"symbol": s, "n": v["n"], "win_rate": round(v["wins"] / v["n"], 4),
          "pnl": round(v["pnl"], 4)} for s, v in sym_map.items()],
        key=lambda x: -x["pnl"],
    )[:20]

    def _side_stats(closing_side: str) -> Dict[str, Any]:
        st = [t for t in trades if t["side"] == closing_side]
        if not st:
            return {"n": 0, "pnl": 0.0, "win_rate": 0.0, "avg_pnl": 0.0}
        ns = len(st)
        pnl_s = sum(t["net_pnl"] for t in st)
        return {"n": ns, "pnl": round(pnl_s, 4),
                "win_rate": round(sum(1 for t in st if t["net_pnl"] > 0) / ns, 4),
                "avg_pnl": round(pnl_s / ns, 4)}

    hour_map: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "pnl": 0.0})
    for t in trades:
        h = (t["ts_ms"] // (3600 * 1000)) % 24
        hour_map[h]["n"] += 1
        hour_map[h]["pnl"] += t["net_pnl"]
    by_hour = [{"h": h, "n": hour_map[h]["n"], "pnl": round(hour_map[h]["pnl"], 4)} for h in range(24)]

    wd_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    wd_map: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "pnl": 0.0})
    for t in trades:
        wd = (t["ts_ms"] // (86400 * 1000) + 3) % 7
        wd_map[wd]["n"] += 1
        wd_map[wd]["pnl"] += t["net_pnl"]
    by_weekday = [{"day": wd_labels[d], "n": wd_map[d]["n"],
                   "pnl": round(wd_map[d]["pnl"], 4)} for d in range(7)]

    pro = {
        "sharpe_ratio": sharpe,
        "sortino_ratio": sortino,
        "max_drawdown_abs": round(max_dd, 4),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "calmar_ratio": calmar,
        "recovery_factor": recovery_factor,
        "kelly_criterion": kelly,
        "expectancy": expectancy,
        "var_95": var_95,
        "avg_r_multiple": avg_r,
        "consecutive_wins_max": max_cw,
        "consecutive_losses_max": max_cl,
        "by_symbol": by_symbol,
        "by_side": {"LONG": _side_stats("SELL"), "SHORT": _side_stats("BUY")},
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "equity_curve": equity_curve[-500:],
    }

    period_start_ms = trades[0]["ts_ms"]
    period_end_ms = trades[-1]["ts_ms"]

    recent = [
        {
            "ts_ms": t["ts_ms"],
            "order_id": t["order_id"],
            "symbol": t["symbol"],
            "side": t["side"],
            "position_side": t["position_side"],
            "price": t["price"],
            "size": t["size"],
            "gross_pnl": round(t["gross_pnl"], 4),
            "fee": round(t["fee"], 4),
            "net_pnl": round(t["net_pnl"], 4),
            "fill_count": t["fill_count"],
            "exchange": t["exchange"],
        }
        for t in reversed(trades[-100:])
    ]

    return jsonify({
        "success": True,
        "ts_ms": _now_ms(),
        "trade_count": n,
        "period_start_ms": period_start_ms,
        "period_end_ms": period_end_ms,
        "period_days": round((period_end_ms - period_start_ms) / (86400 * 1000), 1),
        "simple": simple,
        "pro": pro,
        "daily_summary": daily_summary,
        "recent_trades": recent,
    })


@app.route("/orderbook")
@require_auth
def orderbook_page():
    return render_template("orderbook.html")


@app.route("/api/ob/stream")
@require_auth
def ob_stream():
    if _ob is None:
        return jsonify({"success": False, "error": "ob_server not loaded"}), 503

    def generate():
        q = _ob.subscribe()
        try:
            for msg in _ob.get_initial_state():
                yield f"data: {json.dumps(msg)}\n\n"
            while True:
                try:
                    data = q.get(timeout=20)
                    yield f"data: {data}\n\n"
                except _queue_mod.Empty:
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            _ob.unsubscribe(q)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    port = int(os.environ.get("VIZ7_PORT", "5077"))
    app.run(host=os.environ.get("VIZ7_HOST", "127.0.0.1"), port=port, debug=False, threaded=True)
