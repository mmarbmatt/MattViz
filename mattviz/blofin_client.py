"""
BloFin connector for v14mm.

Synchronous REST client for BloFin USDT perpetual futures. The public surface is
kept close to the local BloFin client so strategy / CLI code can swap
clients without learning a new set of method names.

Credentials:
  BLOFIN_API_KEY       required for private trading/account endpoints
  BLOFIN_SECRET_KEY    required for private trading/account endpoints
  BLOFIN_PASSPHRASE    required for private trading/account endpoints
  BLOFIN_API_URL       optional; defaults to mainnet
  BLOFIN_DEMO=1        uses demo-trading base URL if API_URL is unset
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class BloFinAPIError(Exception):
    """Raised when BloFin rejects a request or private credentials are missing."""

    def __init__(self, code: str, msg: str, http_status: int = 200, raw: Any = None):
        super().__init__(f"BloFin API error {code}: {msg}")
        self.code = code
        self.msg = msg
        self.http_status = http_status
        self.raw = raw


def _short_error_text(text: Any, *, limit: int = 240) -> str:
    msg = str(text or "").replace("\n", " ").replace("\r", " ")
    msg = " ".join(msg.split())
    if len(msg) > limit:
        msg = msg[:limit].rstrip() + "..."
    return msg


@dataclass(frozen=True)
class BloFinCredentials:
    api_key: str = ""
    secret_key: str = ""
    passphrase: str = ""


@dataclass(frozen=True)
class BloFinConfig:
    base_url: str = ""
    api_key: str = ""
    secret_key: str = ""
    passphrase: str = ""
    rate_limit_per_s: float = 4.0
    trade_rate_limit_per_s: float = 2.7
    request_timeout_s: float = 5.0
    order_timeout_s: float = 1.25
    default_margin_mode: str = "cross"
    default_position_side: str = "net"
    product_type: str = "USDT-FUTURES"
    broker_id: str = ""


class _TokenBucketRateLimiter:
    def __init__(self, *, rate_per_s: float, capacity: float):
        self._rate_per_s = float(rate_per_s)
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> None:
        if self._rate_per_s <= 0:
            return
        tokens = float(tokens)
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                if elapsed > 0:
                    self._tokens = min(
                        self._capacity, self._tokens + elapsed * self._rate_per_s
                    )
                    self._last = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait_s = (tokens - self._tokens) / self._rate_per_s
            time.sleep(wait_s)


def get_blofin_credentials() -> BloFinCredentials:
    creds = BloFinCredentials(
        api_key=os.environ.get("BLOFIN_API_KEY", ""),
        secret_key=os.environ.get("BLOFIN_SECRET_KEY")
        or os.environ.get("BLOFIN_SECRET", ""),
        passphrase=os.environ.get("BLOFIN_PASSPHRASE")
        or os.environ.get("BLOFIN_API_PASSPHRASE", ""),
    )
    if not creds.api_key or not creds.secret_key or not creds.passphrase:
        logger.warning(
            "[BLOFIN] BLOFIN_API_KEY / BLOFIN_SECRET_KEY / BLOFIN_PASSPHRASE "
            "not fully set. Public endpoints will still work."
        )
    return creds


def _default_base_url() -> str:
    if os.environ.get("BLOFIN_API_URL"):
        return os.environ["BLOFIN_API_URL"].rstrip("/")
    if os.environ.get("BLOFIN_DEMO", "").strip().lower() in {"1", "true", "yes", "y"}:
        return "https://demo-trading-openapi.blofin.com"
    return "https://openapi.blofin.com"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(raw)
    except Exception:
        return float(default)


def _looks_like_cf_rate_limit(text: Any) -> bool:
    s = str(text or "").lower()
    return (
        "error 1015" in s
        or "you are being rate limited" in s
        or "cloudflare" in s and "rate limited" in s
    )


def _cooldown_file_path() -> str:
    return os.environ.get(
        "BLOFIN_RATE_LIMIT_COOLDOWN_FILE",
        "/tmp/v14mm_blofin_private_cooldown_until",
    )


def normalize_symbol(symbol: str, *, default_quote: str = "USDT") -> str:
    """Map BTC, BTCUSDT, BTC/USDT, BTC-USDT to BloFin's BTC-USDT form."""
    s = (symbol or "").strip().upper().replace("/", "-").replace("_", "-")
    if not s:
        raise ValueError("symbol must be non-empty")
    if "-" in s:
        base, quote = s.split("-", 1)
        return f"{base}-{quote or default_quote}"
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}-{quote}"
    return f"{s}-{default_quote}"


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _float_str(value: Any) -> str:
    return format(float(value), "f").rstrip("0").rstrip(".") or "0"


def _bool_str(value: Any) -> str:
    return "true" if bool(value) else "false"


def _side(value: str) -> str:
    v = (value or "").strip().lower()
    if v in {"buy", "b", "long"}:
        return "buy"
    if v in {"sell", "s", "short"}:
        return "sell"
    raise ValueError("side must be BUY or SELL")


def _order_type(value: str, effect: Optional[str] = None) -> str:
    typ = (value or "").strip().lower()
    eff = (effect or "").strip().lower()
    if eff in {"post_only", "post-only", "alo"}:
        return "post_only"
    if eff in {"ioc", "fok"}:
        return eff
    if typ in {"market", "limit", "post_only", "fok", "ioc"}:
        return typ
    raise ValueError("order_type must be MARKET, LIMIT, POST_ONLY, FOK, or IOC")


def _position_side(side: str, trade_side: str, default_position_side: str) -> str:
    """
    Translate the local Bitunix-style tradeSide into BloFin positionSide.

    BloFin one-way mode uses `net`. Hedge mode has no OPEN/CLOSE field; the
    target leg is carried by `positionSide`:
      OPEN  BUY  -> long       CLOSE SELL -> long
      OPEN  SELL -> short      CLOSE BUY  -> short
    """
    explicit = (default_position_side or "net").strip().lower()
    explicit = explicit.replace("-", "_")
    if explicit in {"net", "long", "short"}:
        return explicit
    if explicit not in {"hedge", "long_short", "long_short_mode"}:
        return "net"

    sd = _side(side)
    ts = (trade_side or "OPEN").strip().upper()
    if ts in {"CLOSE", "CLOSE_LONG", "REDUCE_LONG"}:
        return "long" if sd == "sell" else "short"
    if ts in {"CLOSE_SHORT", "REDUCE_SHORT"}:
        return "short"
    if ts in {"OPEN_LONG", "LONG"}:
        return "long"
    if ts in {"OPEN_SHORT", "SHORT"}:
        return "short"
    return "long" if sd == "buy" else "short"


class BloFinClient:
    """
    BloFin USDT perpetual futures REST client.

    Public endpoints work without credentials. Private account/trading methods
    require BLOFIN_API_KEY, BLOFIN_SECRET_KEY, and BLOFIN_PASSPHRASE.
    """

    def __init__(self, config: Optional[BloFinConfig] = None):
        if config is None:
            creds = get_blofin_credentials()
            config = BloFinConfig(
                base_url=_default_base_url(),
                api_key=creds.api_key,
                secret_key=creds.secret_key,
                passphrase=creds.passphrase,
            )
        self._cfg = config
        self._base = (config.base_url or _default_base_url()).rstrip("/")
        self._api_key = config.api_key
        self._secret_key = config.secret_key
        self._passphrase = config.passphrase
        self._rate_limit_cooldown_s: float = _env_float(
            "BLOFIN_RATE_LIMIT_COOLDOWN_S",
            300.0,
        )
        self._rate_limited_until: float = self._read_persisted_cooldown()
        rate_limit_per_s = _env_float("BLOFIN_RATE_LIMIT_PER_S", config.rate_limit_per_s)
        trade_rate_limit_per_s = _env_float(
            "BLOFIN_TRADE_RATE_LIMIT_PER_S",
            config.trade_rate_limit_per_s,
        )
        self._rl = _TokenBucketRateLimiter(
            rate_per_s=rate_limit_per_s,
            capacity=max(1.0, rate_limit_per_s),
        )
        self._trade_rl = _TokenBucketRateLimiter(
            rate_per_s=trade_rate_limit_per_s,
            capacity=1.0,
        )
        self._session = requests.Session() if requests is not None else None

    def _read_persisted_cooldown(self) -> float:
        try:
            with open(_cooldown_file_path(), "r", encoding="utf-8") as fh:
                return max(0.0, float((fh.read() or "0").strip() or "0"))
        except Exception:
            return 0.0

    def _persist_cooldown(self) -> None:
        try:
            with open(_cooldown_file_path(), "w", encoding="utf-8") as fh:
                fh.write(f"{float(self._rate_limited_until):.6f}")
        except Exception:
            logger.debug("blofin_cooldown_persist_failed", exc_info=True)

    def _arm_rate_limit_cooldown(self) -> None:
        self._rate_limited_until = max(
            self._rate_limited_until,
            time.time() + max(1.0, self._rate_limit_cooldown_s),
        )
        self._persist_cooldown()

    def _require_auth(self) -> None:
        if not self._api_key or not self._secret_key or not self._passphrase:
            raise BloFinAPIError(
                "AUTH",
                "private BloFin action requires BLOFIN_API_KEY, "
                "BLOFIN_SECRET_KEY, and BLOFIN_PASSPHRASE",
            )

    def _sign(
        self,
        *,
        path_with_query: str,
        method: str,
        timestamp: str,
        nonce: str,
        body_str: str,
    ) -> str:
        prehash = f"{path_with_query}{method.upper()}{timestamp}{nonce}{body_str}"
        digest = hmac.new(
            self._secret_key.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().encode("utf-8")
        return base64.b64encode(digest).decode("utf-8")

    def _auth_headers(self, path_with_query: str, method: str, body_str: str) -> Dict[str, str]:
        self._require_auth()
        timestamp = str(int(time.time() * 1000))
        nonce = str(uuid.uuid4())
        return {
            "ACCESS-KEY": self._api_key,
            "ACCESS-SIGN": self._sign(
                path_with_query=path_with_query,
                method=method,
                timestamp=timestamp,
                nonce=nonce,
                body_str=body_str,
            ),
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-NONCE": nonce,
            "ACCESS-PASSPHRASE": self._passphrase,
            "Content-Type": "application/json",
            "User-Agent": "blofin-client/1.0",
        }

    def _path_with_query(self, path: str, params: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        query = urllib.parse.urlencode(clean_params)
        return (f"{path}?{query}" if query else path), query

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Any] = None,
        public: bool = False,
        timeout_s: Optional[float] = None,
        trade: bool = False,
    ) -> Any:
        now = time.time()
        if not public and now < self._rate_limited_until:
            remaining = max(0.0, self._rate_limited_until - now)
            raise BloFinAPIError(
                "COOLDOWN",
                f"BloFin private REST cooldown active for {remaining:.1f}s after rate limit",
            )
        (self._trade_rl if trade else self._rl).acquire()
        path_with_query, query = self._path_with_query(path, params)
        body_str = _compact_json(body) if body is not None else ""
        headers = (
            {"Content-Type": "application/json", "User-Agent": "blofin-client/1.0"}
            if public
            else self._auth_headers(path_with_query, method, body_str)
        )
        timeout = float(timeout_s if timeout_s is not None else self._cfg.request_timeout_s)
        url = self._base + path_with_query
        method = method.upper()
        if self._session is not None:
            resp = self._session.request(
                method,
                url,
                data=body_str if body is not None else None,
                headers=headers,
                timeout=timeout,
            )
            return self._execute_response(resp)
        data = body_str.encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        return self._execute(req, timeout_s=timeout)

    def _execute_response(self, resp: Any) -> Any:
        status = int(getattr(resp, "status_code", 0) or 0)
        try:
            payload = resp.json()
        except Exception as exc:
            text = getattr(resp, "text", "")
            msg = _short_error_text(text)
            if status == 429 or _looks_like_cf_rate_limit(text):
                self._arm_rate_limit_cooldown()
                msg = "BloFin/Cloudflare rate limited this IP (HTTP 429 / error 1015)"
            raise BloFinAPIError(str(status), msg, status, raw=text) from exc
        return self._unwrap(payload, http_status=resp.status_code)

    def _execute(self, req: urllib.request.Request, *, timeout_s: float) -> Any:
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8")
                payload = json.loads(raw) if raw else {}
                return self._unwrap(payload, http_status=getattr(resp, "status", 200))
        except BloFinAPIError:
            raise
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            msg = _short_error_text(raw)
            if int(getattr(exc, "code", 0) or 0) == 429 or _looks_like_cf_rate_limit(raw):
                self._arm_rate_limit_cooldown()
                msg = "BloFin/Cloudflare rate limited this IP (HTTP 429 / error 1015)"
            raise BloFinAPIError(str(getattr(exc, "code", "HTTP")), msg, getattr(exc, "code", 0), raw) from exc
        except Exception as exc:
            raise BloFinAPIError("HTTP", str(exc), raw=exc) from exc

    def _unwrap(self, payload: Any, *, http_status: int = 200) -> Any:
        if http_status >= 400:
            msg = _short_error_text(payload)
            if http_status == 429 or _looks_like_cf_rate_limit(payload):
                self._arm_rate_limit_cooldown()
                msg = "BloFin/Cloudflare rate limited this IP (HTTP 429 / error 1015)"
            raise BloFinAPIError(str(http_status), msg, http_status, payload)
        if isinstance(payload, dict) and str(payload.get("code", "0")) != "0":
            raise BloFinAPIError(
                str(payload.get("code", "")),
                str(payload.get("msg", "")),
                http_status,
                payload,
            )
        return payload

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None, *, public: bool = False) -> Any:
        return self._request("GET", path, params=params, public=public)

    def _post(
        self,
        path: str,
        body: Optional[Any] = None,
        *,
        timeout_s: Optional[float] = None,
        trade: bool = True,
    ) -> Any:
        return self._request("POST", path, body=body, timeout_s=timeout_s, trade=trade)

    def _post_allow_row_errors(
        self,
        path: str,
        body: Optional[Any] = None,
        *,
        timeout_s: Optional[float] = None,
        trade: bool = True,
    ) -> Any:
        try:
            return self._post(path, body, timeout_s=timeout_s, trade=trade)
        except BloFinAPIError as exc:
            if isinstance(exc.raw, dict) and "data" in exc.raw:
                return exc.raw
            raise

    # Market data
    def get_tickers(self, symbols: Optional[str] = None) -> List[Dict[str, Any]]:
        wanted = None
        params: Dict[str, Any] = {}
        if symbols:
            wanted = {
                normalize_symbol(s) for s in symbols.replace(",", " ").split() if s.strip()
            }
            if len(wanted) == 1:
                params["instId"] = next(iter(wanted))
        data = self._get("/api/v1/market/tickers", params, public=True).get("data", [])
        out = []
        for row in data:
            sym = row.get("instId", "")
            if wanted and sym not in wanted:
                continue
            out.append(
                {
                    "symbol": sym,
                    "lastPrice": row.get("last"),
                    "markPrice": row.get("last"),
                    "mid": self._mid(row.get("bidPrice"), row.get("askPrice")) or row.get("last"),
                    "bidPrice": row.get("bidPrice"),
                    "askPrice": row.get("askPrice"),
                    "bidSize": row.get("bidSize"),
                    "askSize": row.get("askSize"),
                    "time": row.get("ts"),
                    "raw": row,
                }
            )
        return out

    def get_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        rows = self.get_tickers(normalize_symbol(symbol))
        return rows[0] if rows else None

    def get_depth(self, symbol: str, limit: Optional[str] = None) -> Dict[str, Any]:
        params = {"instId": normalize_symbol(symbol)}
        if limit:
            params["size"] = str(limit)
        payload = self._get("/api/v1/market/books", params, public=True).get("data", [])
        book = payload[0] if isinstance(payload, list) and payload else payload
        return {
            "symbol": params["instId"],
            "bids": book.get("bids", []) if isinstance(book, dict) else [],
            "asks": book.get("asks", []) if isinstance(book, dict) else [],
            "time": book.get("ts") if isinstance(book, dict) else None,
            "raw": book,
        }

    def get_trades(self, symbol: str, limit: Optional[str] = None) -> List[Dict[str, Any]]:
        params = {"instId": normalize_symbol(symbol), "limit": limit}
        return self._get("/api/v1/market/trades", params, public=True).get("data", [])

    def get_kline(
        self,
        symbol: str,
        interval: str = "1m",
        limit: Optional[int] = None,
        *,
        before: Optional[str] = None,
        after: Optional[str] = None,
    ) -> List[Any]:
        params = {
            "instId": normalize_symbol(symbol),
            "bar": interval,
            "limit": limit,
            "before": before,
            "after": after,
        }
        return self._get("/api/v1/market/candles", params, public=True).get("data", [])

    def get_funding_rate(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        params = {"instId": normalize_symbol(symbol)} if symbol else {}
        return self._get("/api/v1/market/funding-rate", params, public=True).get("data", [])

    def get_funding_rate_batch(self, symbols: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.get_funding_rate(symbols) if symbols and "," not in symbols else self.get_funding_rate()

    def get_funding_rate_history(
        self,
        symbol: str,
        *,
        before: Optional[str] = None,
        after: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        params = {
            "instId": normalize_symbol(symbol),
            "before": before,
            "after": after,
            "limit": limit,
        }
        return self._get("/api/v1/market/funding-rate-history", params, public=True).get("data", [])

    def get_trading_pairs(self, symbols: Optional[str] = None) -> List[Dict[str, Any]]:
        wanted = None
        params: Dict[str, Any] = {}
        if symbols:
            wanted = {
                normalize_symbol(s) for s in symbols.replace(",", " ").split() if s.strip()
            }
            if len(wanted) == 1:
                params["instId"] = next(iter(wanted))
        data = self._get("/api/v1/market/instruments", params, public=True).get("data", [])
        rows = []
        for asset in data:
            sym = asset.get("instId", "")
            if wanted and sym not in wanted:
                continue
            rows.append(
                {
                    "symbol": sym,
                    "base": asset.get("baseCurrency"),
                    "quote": asset.get("quoteCurrency"),
                    "qtyStep": asset.get("lotSize"),
                    "priceStep": asset.get("tickSize"),
                    "minQty": asset.get("minSize"),
                    "basePrecision": self._decimal_places(asset.get("lotSize")),
                    "quotePrecision": self._decimal_places(asset.get("tickSize")),
                    "minTradeVolume": asset.get("minSize"),
                    "maxLeverage": asset.get("maxLeverage"),
                    "contractValue": asset.get("contractValue"),
                    "state": asset.get("state"),
                    "raw": asset,
                }
            )
        return rows

    def get_leverage_margin_mode(
        self,
        symbol: str,
        margin_mode: str = "cross",
    ) -> List[Dict[str, Any]]:
        params = {
            "instId": ",".join(
                normalize_symbol(s) for s in symbol.replace(" ", "").split(",") if s
            ),
            "marginMode": margin_mode,
        }
        return self._get("/api/v1/account/batch-leverage-info", params).get("data", [])

    def get_margin_mode(self) -> Dict[str, Any]:
        return self._get("/api/v1/account/margin-mode").get("data", {})

    def change_margin_mode(self, margin_mode: str) -> Dict[str, Any]:
        return self._post(
            "/api/v1/account/set-margin-mode",
            {"marginMode": margin_mode.strip().lower()},
            trade=True,
        ).get("data", {})

    def get_position_mode(self) -> Dict[str, Any]:
        return self._get("/api/v1/account/position-mode").get("data", {})

    def change_position_mode(self, position_mode: str) -> Dict[str, Any]:
        mode = position_mode.strip().lower()
        if mode in {"one_way", "one-way", "net", "net_mode"}:
            mode = "net_mode"
        elif mode in {"hedge", "long_short", "long-short", "long_short_mode"}:
            mode = "long_short_mode"
        return self._post(
            "/api/v1/account/set-position-mode",
            {"positionMode": mode},
            trade=True,
        ).get("data", {})

    # Account / positions
    def get_account(self, margin_coin: str = "USDT") -> List[Dict[str, Any]]:
        payload = self._get(
            "/api/v1/account/balance",
            {"productType": self._cfg.product_type},
        ).get("data", {})
        rows = []
        wanted = (margin_coin or "").upper()
        for detail in payload.get("details", []) if isinstance(payload, dict) else []:
            if wanted and str(detail.get("currency", "")).upper() != wanted:
                continue
            rows.append(
                {
                    "marginCoin": detail.get("currency"),
                    "available": detail.get("available"),
                    "accountValue": detail.get("equity") or detail.get("equityUsd"),
                    "margin": detail.get("isolatedEquity"),
                    "frozen": detail.get("frozen"),
                    "orderFrozen": detail.get("orderFrozen"),
                    "balance": detail.get("balance"),
                    "raw": detail,
                }
            )
        if not rows and isinstance(payload, dict):
            rows.append(
                {
                    "marginCoin": margin_coin,
                    "available": "0",
                    "accountValue": payload.get("totalEquity"),
                    "margin": payload.get("isolatedEquity"),
                    "frozen": "0",
                    "raw": payload,
                }
            )
        return rows

    def get_pending_positions(
        self,
        symbol: Optional[str] = None,
        position_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params = {"instId": normalize_symbol(symbol)} if symbol else {}
        rows = self._get("/api/v1/account/positions", params).get("data", [])
        out = []
        for row in rows:
            if position_id and str(row.get("positionId", "")) != str(position_id):
                continue
            qty = Decimal(str(row.get("positions") or "0"))
            if qty == 0:
                continue
            side = str(row.get("positionSide") or "net").upper()
            if side == "NET":
                side = "LONG" if qty > 0 else "SHORT"
            out.append(
                {
                    "positionId": str(row.get("positionId") or row.get("instId") or ""),
                    "symbol": row.get("instId"),
                    "qty": _float_str(abs(qty)),
                    "side": side,
                    "avgOpenPrice": row.get("averagePrice"),
                    "entryValue": row.get("margin") or row.get("initialMargin"),
                    "unrealizedPNL": row.get("unrealizedPnl"),
                    "liqPrice": row.get("liquidationPrice"),
                    "leverage": row.get("leverage"),
                    "raw": row,
                }
            )
        return out

    def get_history_positions(
        self,
        symbol: Optional[str] = None,
        *,
        position_id: Optional[str] = None,
        state: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        after: Optional[str] = None,
        before: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> Dict[str, Any]:
        params = {
            "instId": normalize_symbol(symbol) if symbol else None,
            "positionId": position_id,
            "state": state,
            "begin": start_time,
            "end": end_time,
            "after": after,
            "before": before,
            "limit": limit,
        }
        rows = self._get("/api/v1/account/positions-history", params).get("data", [])
        return {"positionList": rows, "total": len(rows)}

    def get_pending_orders(self, symbol: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        params = {
            "instId": normalize_symbol(symbol) if symbol else None,
            "orderType": kwargs.get("order_type") or kwargs.get("orderType"),
            "state": kwargs.get("state"),
            "after": kwargs.get("after"),
            "before": kwargs.get("before"),
            "limit": kwargs.get("limit", 100),
        }
        data = self._get("/api/v1/trade/orders-pending", params).get("data", [])
        rows = []
        for order in data:
            rows.append(
                {
                    "orderId": str(order.get("orderId", "")),
                    "clientId": str(order.get("clientOrderId") or ""),
                    "symbol": order.get("instId"),
                    "side": str(order.get("side", "")).upper(),
                    "qty": order.get("size"),
                    "price": order.get("price"),
                    "status": order.get("state"),
                    "orderType": order.get("orderType"),
                    "reduceOnly": order.get("reduceOnly"),
                    "raw": order,
                }
            )
        return {"orderList": rows, "total": len(rows)}

    # Trading
    def place_order(
        self,
        symbol: str,
        side: str,
        qty: str,
        order_type: str,
        trade_side: str = "OPEN",
        *,
        price: Optional[str] = None,
        effect: Optional[str] = None,
        client_id: Optional[str] = None,
        reduce_only: Optional[bool] = None,
        margin_mode: Optional[str] = None,
        position_side: Optional[str] = None,
        broker_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        typ = _order_type(order_type, effect)
        body: Dict[str, Any] = {
            "instId": normalize_symbol(symbol),
            "marginMode": (margin_mode or self._cfg.default_margin_mode).strip().lower(),
            "positionSide": (
                position_side
                or _position_side(side, trade_side, self._cfg.default_position_side)
            ),
            "side": _side(side),
            "orderType": typ,
            "size": str(qty),
        }
        if typ != "market":
            if price is None:
                raise ValueError("price is required for non-market BloFin orders")
            body["price"] = str(price)
        if reduce_only is None and str(trade_side or "").strip().upper().startswith("CLOSE"):
            reduce_only = True
        if reduce_only is not None:
            body["reduceOnly"] = _bool_str(reduce_only)
        if client_id:
            body["clientOrderId"] = str(client_id)[:32]
        bid = broker_id if broker_id is not None else self._cfg.broker_id
        if bid:
            body["brokerId"] = str(bid)[:16]
        self._copy_optional_order_fields(body, kwargs)
        resp = self._post(
            "/api/v1/trade/order",
            body,
            timeout_s=self._cfg.order_timeout_s,
            trade=True,
        )
        return self._normalize_order_response(resp, client_id)

    def place_market_order(
        self,
        symbol: str,
        side: str,
        qty: str,
        trade_side: str = "OPEN",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        return self.place_order(symbol, side, qty, "MARKET", trade_side, **kwargs)

    def place_limit_order(
        self,
        symbol: str,
        side: str,
        qty: str,
        price: str,
        trade_side: str = "OPEN",
        effect: str = "GTC",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        return self.place_order(
            symbol,
            side,
            qty,
            "LIMIT",
            trade_side,
            price=price,
            effect=effect,
            **kwargs,
        )

    def batch_order(self, symbol: str, order_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        inst_id = normalize_symbol(symbol)
        body = []
        client_ids: List[str] = []
        for order in order_list:
            cid = str(order.get("clientId") or order.get("clientOrderId") or "")
            client_ids.append(cid)
            typ = _order_type(str(order.get("orderType", "LIMIT")), order.get("effect"))
            trade_side = str(order.get("tradeSide") or order.get("trade_side") or "OPEN")
            position_side = str(order.get("positionSide") or "").strip().lower()
            if not position_side:
                position_side = _position_side(
                    str(order.get("side", "")),
                    trade_side,
                    self._cfg.default_position_side,
                )
            reduce_only = order.get("reduceOnly")
            if reduce_only is None and trade_side.strip().upper().startswith("CLOSE"):
                reduce_only = True
            item: Dict[str, Any] = {
                "instId": normalize_symbol(str(order.get("symbol") or inst_id)),
                "marginMode": str(order.get("marginMode") or self._cfg.default_margin_mode).lower(),
                "positionSide": position_side,
                "side": _side(str(order.get("side", ""))),
                "orderType": typ,
                "size": str(order["qty"]),
                "reduceOnly": _bool_str(reduce_only),
            }
            if typ != "market":
                item["price"] = str(order["price"])
            if cid:
                item["clientOrderId"] = cid[:32]
            if self._cfg.broker_id:
                item["brokerId"] = self._cfg.broker_id[:16]
            self._copy_optional_order_fields(item, order)
            body.append(item)
        resp = self._post_allow_row_errors(
            "/api/v1/trade/batch-orders",
            body,
            timeout_s=self._cfg.order_timeout_s,
            trade=True,
        )
        return self._normalize_batch_response(resp, client_ids)

    def modify_order(
        self,
        qty: str,
        price: str,
        *,
        order_id: Optional[str] = None,
        client_id: Optional[str] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        effect: str = "GTC",
        reduce_only: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        if not symbol or not side:
            raise ValueError("BloFin modify_order requires symbol and side")
        if not order_id and not client_id:
            raise ValueError("order_id or client_id is required")
        try:
            cancel_resp = self.cancel_order(symbol, order_id=order_id, client_id=client_id)
        except BloFinAPIError as exc:
            if str(exc.code) != "102068":
                raise
            cancel_resp = {
                "successList": [],
                "failureList": [
                    {
                        "orderId": str(order_id or ""),
                        "clientId": str(client_id or ""),
                        "errorMsg": exc.msg,
                        "errorCode": exc.code,
                        "raw": exc.raw,
                    }
                ],
                "raw": exc.raw,
            }
        failures = cancel_resp.get("failureList", [])
        live_failures = [
            failure for failure in failures if not self._is_stale_cancel_failure(failure)
        ]
        if live_failures:
            first = live_failures[0]
            raise BloFinAPIError(
                str(first.get("errorCode", "")),
                str(first.get("errorMsg", "cancel failed")),
                raw=cancel_resp,
            )
        new_resp = self.place_limit_order(
            symbol,
            side,
            qty,
            price,
            trade_side=kwargs.pop("trade_side", kwargs.pop("tradeSide", "OPEN")),
            effect=effect,
            reduce_only=reduce_only,
            client_id=kwargs.get("new_client_id") or client_id,
            **kwargs,
        )
        new_resp["cancelRaw"] = cancel_resp
        return new_resp

    def bulk_modify_orders(self, symbol: str, modify_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        status_list = []
        for row in modify_list:
            try:
                trade_side = str(row.get("tradeSide") or row.get("trade_side") or "OPEN")
                reduce_only = row.get("reduceOnly")
                if reduce_only is None and trade_side.strip().upper().startswith("CLOSE"):
                    reduce_only = True
                resp = self.modify_order(
                    str(row["qty"]),
                    str(row["price"]),
                    order_id=row.get("orderId"),
                    client_id=row.get("clientId"),
                    symbol=row.get("symbol") or symbol,
                    side=row.get("side"),
                    effect=str(row.get("effect") or "GTC"),
                    reduce_only=bool(reduce_only),
                    trade_side=trade_side,
                    position_id=row.get("positionId") or row.get("position_id"),
                )
                status_list.append(
                    {"success": True, "orderId": resp.get("orderId", ""), "errorMsg": ""}
                )
            except Exception as exc:
                status_list.append({"success": False, "orderId": "", "errorMsg": str(exc)})
        return {"statusList": status_list}

    def cancel_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        client_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not order_id and not client_id:
            raise ValueError("order_id or client_id is required")
        body: Dict[str, Any] = {"instId": normalize_symbol(symbol)}
        if order_id:
            body["orderId"] = str(order_id)
        if client_id:
            body["clientOrderId"] = str(client_id)[:32]
        try:
            resp = self._post_allow_row_errors(
                "/api/v1/trade/cancel-order",
                body,
                timeout_s=self._cfg.order_timeout_s,
                trade=True,
            )
        except BloFinAPIError as exc:
            if str(exc.code) != "102068":
                raise
            return {
                "successList": [],
                "failureList": [
                    {
                        "orderId": str(order_id or ""),
                        "clientId": str(client_id or ""),
                        "errorMsg": exc.msg,
                        "errorCode": exc.code,
                        "raw": exc.raw,
                    }
                ],
                "raw": exc.raw,
            }
        data = resp.get("data", {})
        rows = data if isinstance(data, list) else [data]
        success, failure = [], []
        for row in rows:
            row = row or {}
            if str(row.get("code", "0")) == "0":
                success.append(self._success_from_row(row))
            else:
                failure.append(self._failure_from_row(row))
        return {"successList": success, "failureList": failure, "raw": resp}

    def cancel_orders(self, symbol: str, order_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        inst_id = normalize_symbol(symbol)
        body = []
        for row in order_list:
            item: Dict[str, Any] = {"instId": normalize_symbol(str(row.get("symbol") or inst_id))}
            if row.get("orderId"):
                item["orderId"] = str(row["orderId"])
            if row.get("clientId") or row.get("clientOrderId"):
                item["clientOrderId"] = str(row.get("clientId") or row.get("clientOrderId"))[:32]
            if "orderId" in item or "clientOrderId" in item:
                body.append(item)
        resp = self._post_allow_row_errors(
            "/api/v1/trade/cancel-batch-orders",
            body,
            timeout_s=self._cfg.order_timeout_s,
            trade=True,
        )
        success, failure = [], []
        data = resp.get("data", [])
        for row in (data if isinstance(data, list) else [data]):
            row = row or {}
            if str(row.get("code", "0")) == "0":
                success.append(self._success_from_row(row))
            else:
                failure.append(self._failure_from_row(row))
        return {"successList": success, "failureList": failure, "raw": resp}

    def cancel_all_orders(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        pending = self.get_pending_orders(symbol=symbol, limit=100).get("orderList", [])
        by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        for order in pending:
            by_symbol.setdefault(order["symbol"], []).append({"orderId": order.get("orderId")})
        success, failure = [], []
        for sym, rows in by_symbol.items():
            for start in range(0, len(rows), 20):
                resp = self.cancel_orders(sym, rows[start:start + 20])
                success.extend(resp.get("successList", []))
                failure.extend(resp.get("failureList", []))
        return {"successList": success, "failureList": failure}

    def close_position(
        self,
        symbol: str,
        *,
        margin_mode: Optional[str] = None,
        position_side: Optional[str] = None,
        client_id: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "instId": normalize_symbol(symbol),
            "marginMode": (margin_mode or self._cfg.default_margin_mode).strip().lower(),
            "positionSide": (position_side or self._cfg.default_position_side).strip().lower(),
        }
        if client_id:
            body["clientOrderId"] = str(client_id)[:32]
        bid = broker_id if broker_id is not None else self._cfg.broker_id
        if bid:
            body["brokerId"] = str(bid)[:16]
        resp = self._post(
            "/api/v1/trade/close-position",
            body,
            timeout_s=self._cfg.order_timeout_s,
            trade=True,
        )
        data = resp.get("data", {})
        return {
            "orderId": "",
            "clientId": str(data.get("clientOrderId") or client_id or ""),
            "symbol": data.get("instId") or body["instId"],
            "raw": resp,
        }

    def close_all_positions(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        success, failure = [], []
        for pos in self.get_pending_positions(symbol=symbol):
            try:
                resp = self.close_position(
                    pos["symbol"],
                    position_side="net" if self._cfg.default_position_side == "net" else pos["side"].lower(),
                )
                success.append(resp)
            except Exception as exc:
                failure.append(
                    {
                        "positionId": pos.get("positionId"),
                        "symbol": pos.get("symbol"),
                        "errorMsg": str(exc),
                        "errorCode": -1,
                    }
                )
        return {"successList": success, "failureList": failure}

    def flash_close_position(self, position_id: str, *, price: Optional[str] = None) -> Dict[str, Any]:
        positions = self.get_pending_positions(position_id=position_id)
        if not positions:
            positions = self.get_pending_positions(symbol=position_id)
        if not positions:
            raise BloFinAPIError("POSITION", f"no open position found for {position_id}")
        pos = positions[0]
        if price is not None:
            side = "SELL" if pos["side"] == "LONG" else "BUY"
            return self.place_limit_order(
                pos["symbol"],
                side,
                pos["qty"],
                str(price),
                reduce_only=True,
                position_side="net"
                if self._cfg.default_position_side == "net"
                else pos["side"].lower(),
            )
        return self.close_position(
            pos["symbol"],
            position_side="net" if self._cfg.default_position_side == "net" else pos["side"].lower(),
        )

    def update_leverage(self, leverage: int, symbol: str, is_cross: bool = True) -> Any:
        body = {
            "instId": normalize_symbol(symbol),
            "leverage": str(int(leverage)),
            "marginMode": "cross" if is_cross else "isolated",
        }
        default_side = self._cfg.default_position_side.strip().lower().replace("-", "_")
        if not is_cross and default_side in {"long", "short"}:
            body["positionSide"] = default_side
        return self._post("/api/v1/account/set-leverage", body, trade=True).get("data")

    def change_leverage(self, symbol: str, leverage: int, margin_coin: str = "USDT") -> Any:
        return self.update_leverage(int(leverage), symbol)

    def get_history_orders(
        self,
        symbol: Optional[str] = None,
        *,
        order_type: Optional[str] = None,
        state: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        after: Optional[str] = None,
        before: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> Dict[str, Any]:
        params = {
            "instId": normalize_symbol(symbol) if symbol else None,
            "orderType": order_type,
            "state": state,
            "begin": start_time,
            "end": end_time,
            "after": after,
            "before": before,
            "limit": limit,
        }
        rows = self._get("/api/v1/trade/orders-history", params).get("data", [])
        return {"orderList": rows, "total": len(rows)}

    def get_order_detail(
        self,
        symbol: str,
        *,
        order_id: Optional[str] = None,
        client_id: Optional[str] = None,
        algo_client_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not order_id and not client_id and not algo_client_id:
            raise ValueError("order_id, client_id, or algo_client_id is required")
        params = {
            "instId": normalize_symbol(symbol),
            "orderId": order_id,
            "clientOrderId": client_id,
            "algoClientOrderId": algo_client_id,
        }
        return self._get("/api/v1/trade/order-detail", params).get("data", {})

    def get_history_trades(
        self,
        symbol: Optional[str] = None,
        *,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        params = {
            "instId": normalize_symbol(symbol) if symbol else None,
            "orderId": kwargs.get("order_id") or kwargs.get("orderId"),
            "begin": start_time,
            "end": end_time,
            "after": kwargs.get("after"),
            "before": kwargs.get("before"),
            "limit": kwargs.get("limit", 100),
        }
        data = self._get("/api/v1/trade/fills-history", params).get("data", [])
        out = [
            {
                "symbol": row.get("instId"),
                "orderId": str(row.get("orderId", "")),
                "tradeId": str(row.get("tradeId", "")),
                "price": row.get("fillPrice"),
                "qty": row.get("fillSize"),
                "side": str(row.get("side", "")).upper(),
                "ctime": row.get("ts"),
                "fee": row.get("fee"),
                "pnl": row.get("fillPnl"),
                "raw": row,
            }
            for row in data
        ]
        return {"tradeList": out, "total": len(out)}

    def place_tp_sl_order(
        self,
        symbol: str,
        side: str,
        qty: str,
        *,
        tp_trigger_price: Optional[str] = None,
        sl_trigger_price: Optional[str] = None,
        tp_order_price: str = "-1",
        sl_order_price: str = "-1",
        trigger_price_type: str = "last",
        client_id: Optional[str] = None,
        margin_mode: Optional[str] = None,
        position_side: Optional[str] = None,
        reduce_only: bool = True,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "instId": normalize_symbol(symbol),
            "marginMode": (margin_mode or self._cfg.default_margin_mode).strip().lower(),
            "positionSide": (
                position_side
                or _position_side(side, "CLOSE", self._cfg.default_position_side)
            ).strip().lower(),
            "side": _side(side),
            "size": str(qty),
            "reduceOnly": _bool_str(reduce_only),
        }
        if client_id:
            body["clientOrderId"] = str(client_id)[:32]
        if tp_trigger_price is not None:
            body["tpTriggerPrice"] = str(tp_trigger_price)
            body["tpOrderPrice"] = str(tp_order_price)
            body["tpTriggerPriceType"] = trigger_price_type
        if sl_trigger_price is not None:
            body["slTriggerPrice"] = str(sl_trigger_price)
            body["slOrderPrice"] = str(sl_order_price)
            body["slTriggerPriceType"] = trigger_price_type
        resp = self._post("/api/v1/trade/order-tpsl", body, trade=True)
        return self._normalize_order_response(resp, client_id)

    def place_position_tp_sl(
        self,
        symbol: str,
        side: str,
        *,
        tp_trigger_price: Optional[str] = None,
        sl_trigger_price: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        return self.place_tp_sl_order(
            symbol,
            side,
            "-1",
            tp_trigger_price=tp_trigger_price,
            sl_trigger_price=sl_trigger_price,
            **kwargs,
        )

    def cancel_tp_sl_order(
        self,
        tp_sl_id: str,
        symbol: str,
        *,
        client_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body = {
            "instId": normalize_symbol(symbol),
            "tpslId": tp_sl_id,
            "clientOrderId": client_id,
        }
        resp = self._post("/api/v1/trade/cancel-tpsl", [body], trade=True)
        success, failure = [], []
        for row in resp.get("data", []):
            if str(row.get("code", "0")) == "0":
                success.append(self._success_from_row(row))
            else:
                failure.append(self._failure_from_row(row))
        return {"successList": success, "failureList": failure}

    def get_pending_tp_sl_orders(
        self,
        symbol: Optional[str] = None,
        *,
        tp_sl_id: Optional[str] = None,
        client_id: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> Dict[str, Any]:
        params = {
            "instId": normalize_symbol(symbol) if symbol else None,
            "tpslId": tp_sl_id,
            "clientOrderId": client_id,
            "limit": limit,
        }
        rows = self._get("/api/v1/trade/orders-tpsl-pending", params).get("data", [])
        return {"orderList": rows, "total": len(rows)}

    @staticmethod
    def _copy_optional_order_fields(body: Dict[str, Any], source: Dict[str, Any]) -> None:
        optional = (
            "tpTriggerPrice",
            "tpOrderPrice",
            "tpTriggerPriceType",
            "slTriggerPrice",
            "slOrderPrice",
            "slTriggerPriceType",
        )
        aliases = {
            "take_profit": "tpTriggerPrice",
            "take_profit_price": "tpOrderPrice",
            "stop_loss": "slTriggerPrice",
            "stop_loss_price": "slOrderPrice",
        }
        for key in optional:
            if source.get(key) not in (None, ""):
                body[key] = str(source[key])
        for src, dst in aliases.items():
            if source.get(src) not in (None, "") and dst not in body:
                body[dst] = str(source[src])

    @staticmethod
    def _normalize_order_response(resp: Any, client_id: Optional[str] = None) -> Dict[str, Any]:
        data = resp.get("data", [])
        rows = data if isinstance(data, list) else [data]
        if not rows:
            return {"raw": resp, "clientId": client_id or ""}
        row = rows[0] or {}
        if str(row.get("code", "0")) != "0":
            raise BloFinAPIError(str(row.get("code", "")), str(row.get("msg", "")), raw=resp)
        return {
            "orderId": str(row.get("orderId") or row.get("algoId") or row.get("tpslId") or ""),
            "clientId": str(row.get("clientOrderId") or client_id or ""),
            "raw": resp,
        }

    @staticmethod
    def _normalize_batch_response(resp: Any, client_ids: List[str]) -> Dict[str, Any]:
        success, failure = [], []
        data = resp.get("data", [])
        for idx, row in enumerate(data if isinstance(data, list) else [data]):
            cid = str(row.get("clientOrderId") or (client_ids[idx] if idx < len(client_ids) else ""))
            if str(row.get("code", "0")) != "0":
                failure.append(
                    {
                        "clientId": cid,
                        "errorMsg": row.get("msg", ""),
                        "errorCode": row.get("code", -1),
                    }
                )
                continue
            success.append({"orderId": str(row.get("orderId", "")), "clientId": cid})
        return {"successList": success, "failureList": failure, "raw": resp}

    @staticmethod
    def _success_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "orderId": str(row.get("orderId", "")),
            "clientId": str(row.get("clientOrderId") or ""),
            "raw": row,
        }

    @staticmethod
    def _failure_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "orderId": str(row.get("orderId", "")),
            "clientId": str(row.get("clientOrderId") or ""),
            "errorMsg": row.get("msg", ""),
            "errorCode": row.get("code", -1),
            "raw": row,
        }

    @staticmethod
    def _is_stale_cancel_failure(row: Dict[str, Any]) -> bool:
        code = str(row.get("errorCode", row.get("code", "")))
        msg = str(row.get("errorMsg", row.get("msg", ""))).lower()
        return code == "102068" or "filled, triggered, canceled or does not exist" in msg

    @staticmethod
    def _decimal_places(value: Any) -> int:
        if value in (None, ""):
            return 0
        dec = Decimal(str(value)).normalize()
        return max(0, -dec.as_tuple().exponent)

    @staticmethod
    def _mid(bid: Any, ask: Any) -> Optional[str]:
        try:
            return _float_str((float(bid) + float(ask)) / 2.0)
        except Exception:
            return None


BlofinClient = BloFinClient
