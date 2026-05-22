"""ob_server.py — Real-time order book backend for MattViz.

Aggregates BTC/USDT order books from:
  SPOT: Binance, Coinbase, Kraken, Bitstamp
  PERP: Binance Futures, BloFin

Detects: large walls, spoofs, sweeps, OFI imbalance, depth imbalance, liquidations.

Runs in a background daemon thread; Flask SSE clients subscribe via threading.Queue.
Flask endpoint: GET /api/ob/stream  (text/event-stream)
"""
from __future__ import annotations

import asyncio
import json
import math
import queue as _queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

# ── Config ─────────────────────────────────────────────────────────────────────
SYMBOL_BINANCE    = "btcusdt"
SYMBOL_BLOFIN     = "BTC-USDT"

SWEEP_WINDOW_S    = 5.0
SWEEP_MIN_BTC     = 1.5
SWEEP_DOM_RATIO   = 3.0
OFI_WINDOW_S      = 30.0
OFI_THRESHOLD     = 0.65
DEPTH_IMB_THR     = 2.5
MAX_ANOMALIES     = 200
MAX_TRADES        = 2000
DEPTH_BROADCAST_S = 0.4
DEPTH_SEND        = 400
WALL_MIN_BTC      = 3.0
WALL_RATIO        = 4.0
WALL_NEIGHBORS    = 3
WALL_PERSIST_S    = 30.0
WALL_ALERT_CD     = 120.0

# ── Per-exchange local book ────────────────────────────────────────────────────
@dataclass
class ExchangeBook:
    bids:        dict = field(default_factory=dict)
    asks:        dict = field(default_factory=dict)
    connected:   bool = False
    last_update: float = 0.0


@dataclass
class MarketState:
    name:            str
    bids:            dict = field(default_factory=dict)
    asks:            dict = field(default_factory=dict)
    mid:             float = 0.0
    exchanges:       dict = field(default_factory=dict)
    trades:          deque = field(default_factory=lambda: deque(maxlen=MAX_TRADES))
    mm_history:      dict = field(default_factory=dict)
    mm_alerted:      dict = field(default_factory=dict)
    wall_candidates: dict = field(default_factory=dict)
    ofi_alerted:     float = 0.0
    imb_alerted:     float = 0.0
    sweep_alerted:   float = 0.0
    last_broadcast:  Optional[dict] = None


SPOT = MarketState("SPOT")
PERP = MarketState("PERP")

anomalies:    deque = deque(maxlen=MAX_ANOMALIES)
liquidations: deque = deque(maxlen=100)

# ── SSE subscriber registry ────────────────────────────────────────────────────
# Flask SSE threads register here; ob async thread pushes JSON strings into queues.
_subscribers:      list = []
_subscribers_lock: threading.Lock = threading.Lock()


def subscribe() -> _queue.Queue:
    q = _queue.Queue(maxsize=300)
    with _subscribers_lock:
        _subscribers.append(q)
    return q


def unsubscribe(q: _queue.Queue) -> None:
    with _subscribers_lock:
        try:
            _subscribers.remove(q)
        except ValueError:
            pass


def get_initial_state() -> list:
    """Return current book snapshots + recent anomalies for a newly connected client."""
    msgs = []
    for state in (SPOT, PERP):
        if state.last_broadcast:
            msgs.append(state.last_broadcast)
    for a in list(anomalies)[:50]:
        msgs.append({"type": "anomaly", "data": a})
    return msgs


def _put_broadcast(msg: dict) -> None:
    """Called from the asyncio thread; pushes JSON to every subscriber queue."""
    data = json.dumps(msg)
    with _subscribers_lock:
        for q in list(_subscribers):
            try:
                q.put_nowait(data)
            except _queue.Full:
                pass


# ── Book helpers ───────────────────────────────────────────────────────────────
def get_exchange_book(state: MarketState, name: str) -> ExchangeBook:
    if name not in state.exchanges:
        state.exchanges[name] = ExchangeBook()
    return state.exchanges[name]


def aggregate_book(state: MarketState) -> None:
    agg_bids: dict = {}
    agg_asks: dict = {}
    for eb in state.exchanges.values():
        for price, qty in eb.bids.items():
            agg_bids[price] = agg_bids.get(price, 0.0) + qty
        for price, qty in eb.asks.items():
            agg_asks[price] = agg_asks.get(price, 0.0) + qty
    state.bids = agg_bids
    state.asks = agg_asks


def server_grouping(price: float) -> float:
    """Base bin size sent to clients; client regroups to 10/50/100."""
    if price < 10:    return 0.01
    if price < 100:   return 0.1
    if price < 1000:  return 1.0
    if price < 10000: return 5.0
    return 10.0


# ── Anomaly helpers ────────────────────────────────────────────────────────────
def push_anomaly(market: str, kind: str, msg: str, severity: str = "warn",
                 price: float = 0.0, qty: float = 0.0) -> None:
    evt = {"ts": time.time(), "market": market, "kind": kind, "msg": msg,
           "severity": severity, "price": price, "qty": qty}
    anomalies.appendleft(evt)
    _put_broadcast({"type": "anomaly", "data": evt})


# ── Wall detection ─────────────────────────────────────────────────────────────
def detect_walls_local(state: MarketState, bid_bins: list, ask_bins: list,
                       grouping: float) -> dict:
    """
    Neighbor-ratio wall filter with 30s persistence timer before alerting.
    Returns enriched wall data for every level currently passing the ratio test.
    """
    walls: dict = {}
    now = time.time()
    active_keys: set = set()

    zone_w      = 10.0 * grouping
    ask_density = sum(d["_total"] for _, d in ask_bins[:10]) / zone_w if zone_w else 0.0
    bid_density = sum(d["_total"] for _, d in bid_bins[:10]) / zone_w if zone_w else 0.0

    for bins_list, is_ask in ((ask_bins, True), (bid_bins, False)):
        side   = "ASK" if is_ask else "BID"
        levels = [(p, d["_total"]) for p, d in bins_list]
        n      = len(levels)
        cum    = 0.0

        for i, (price, qty) in enumerate(levels):
            cum += qty
            if qty < WALL_MIN_BTC:
                continue
            nbr_qtys = [levels[j][1] for j in range(max(0, i - WALL_NEIGHBORS),
                                                     min(n, i + WALL_NEIGHBORS + 1)) if j != i]
            if not nbr_qtys:
                continue
            avg_nbr = sum(nbr_qtys) / len(nbr_qtys)
            if avg_nbr < 0.05:
                continue
            ratio = qty / avg_nbr
            if ratio < WALL_RATIO:
                continue

            proximity  = 1.0 + 4.0 / max(cum / max(qty, 0.01), 1.0)
            wall_score = round(ratio * proximity, 1)
            cand_key   = (state.name, side, round(price, -1))
            active_keys.add(cand_key)

            if cand_key not in state.wall_candidates:
                state.wall_candidates[cand_key] = now

            age       = now - state.wall_candidates[cand_key]
            confirmed = age >= WALL_PERSIST_S

            walls[price] = {
                "score": wall_score, "qty": round(qty, 2), "side": side,
                "age": round(age, 1), "confirmed": confirmed,
                "ratio": round(ratio, 1), "cum": round(cum, 2),
            }

            if not confirmed:
                continue
            if now - state.mm_alerted.get(cand_key, 0.0) < WALL_ALERT_CD:
                continue
            state.mm_alerted[cand_key] = now

            side_d  = ask_density if is_ask else bid_density
            other_d = bid_density if is_ask else ask_density
            pressure_msg = ""
            if other_d > 0:
                pr = side_d / other_d
                if pr > 1.4:
                    pressure_msg = (f", presión {side} ×{pr:.1f} "
                                    f"({side_d:.3f} vs {other_d:.3f} BTC/$)")
                elif pr < 1 / 1.4:
                    pressure_msg = f", contra-presión {'BID' if is_ask else 'ASK'} ×{1/pr:.1f}"

            push_anomaly(state.name, "WALL",
                f"Wall {side} {qty:.1f}BTC @ {price:,.0f} "
                f"(×{ratio:.1f} vecinos, {age:.0f}s persistida{pressure_msg})",
                severity="high", price=price, qty=qty)

    for k in [k for k in state.wall_candidates if k not in active_keys]:
        del state.wall_candidates[k]
    return walls


def detect_sweep(state: MarketState) -> None:
    now = time.time()
    if now - state.sweep_alerted < 3.0:
        return
    window = [t for t in state.trades if now - t["ts"] <= SWEEP_WINDOW_S]
    if len(window) < 3:
        return
    sell_vol = sum(t["qty"] for t in window if t["sell"])
    buy_vol  = sum(t["qty"] for t in window if not t["sell"])
    for vol, other, direction in ((sell_vol, buy_vol, "SELL"), (buy_vol, sell_vol, "BUY")):
        if vol >= SWEEP_MIN_BTC and (other == 0 or vol / other >= SWEEP_DOM_RATIO):
            state.sweep_alerted = now
            push_anomaly(state.name, "SWEEP",
                f"Sweep {direction} {vol:.3f}BTC en {SWEEP_WINDOW_S:.0f}s",
                severity="high", qty=vol)
            break


def detect_ofi(state: MarketState) -> None:
    now = time.time()
    if now - state.ofi_alerted < 10.0:
        return
    window = [t for t in state.trades if now - t["ts"] <= OFI_WINDOW_S]
    if len(window) < 10:
        return
    buy_vol  = sum(t["qty"] for t in window if not t["sell"])
    sell_vol = sum(t["qty"] for t in window if t["sell"])
    total    = buy_vol + sell_vol
    if total == 0:
        return
    ofi = (buy_vol - sell_vol) / total
    if abs(ofi) >= OFI_THRESHOLD:
        state.ofi_alerted = now
        push_anomaly(state.name, "OFI",
            f"OFI extremo {'COMPRA' if ofi > 0 else 'VENTA'} {ofi:+.2f} ({OFI_WINDOW_S:.0f}s)",
            severity="warn", qty=abs(ofi))


def detect_depth_imbalance(state: MarketState) -> None:
    now = time.time()
    if now - state.imb_alerted < 15.0:
        return
    if not state.bids or not state.asks:
        return
    bid_depth = sum(list(state.bids.values())[:10])
    ask_depth = sum(list(state.asks.values())[:10])
    if ask_depth == 0:
        return
    ratio = bid_depth / ask_depth
    if ratio >= DEPTH_IMB_THR:
        state.imb_alerted = now
        push_anomaly(state.name, "DEPTH",
            f"Bid depth {ratio:.1f}x ask (top-10)", severity="warn", qty=ratio)
    elif ratio <= 1 / DEPTH_IMB_THR:
        state.imb_alerted = now
        push_anomaly(state.name, "DEPTH",
            f"Ask depth {1/ratio:.1f}x bid (top-10)", severity="warn", qty=1/ratio)


# ── Book broadcaster ───────────────────────────────────────────────────────────
def broadcast_book(state: MarketState) -> None:
    aggregate_book(state)
    if not state.bids or not state.asks:
        return
    sorted_bids = sorted(state.bids.items(), reverse=True)
    sorted_asks = sorted(state.asks.items())
    if not sorted_bids or not sorted_asks:
        return
    state.mid  = (sorted_bids[0][0] + sorted_asks[0][0]) / 2
    state.bids = dict(sorted_bids)
    state.asks = dict(sorted_asks)

    detect_depth_imbalance(state)

    grouping = server_grouping(state.mid)
    bid_bins: dict = {}
    ask_bins: dict = {}

    for exch_name, eb in state.exchanges.items():
        if not eb.connected:
            continue
        for price, qty in eb.bids.items():
            if qty <= 0:
                continue
            bp = round(math.floor(price / grouping + 1e-10) * grouping, 8)
            if bp not in bid_bins:
                bid_bins[bp] = {"_total": 0.0}
            bid_bins[bp][exch_name] = bid_bins[bp].get(exch_name, 0.0) + qty
            bid_bins[bp]["_total"] += qty
        for price, qty in eb.asks.items():
            if qty <= 0:
                continue
            ap = round(math.ceil(price / grouping - 1e-10) * grouping, 8)
            if ap not in ask_bins:
                ask_bins[ap] = {"_total": 0.0}
            ask_bins[ap][exch_name] = ask_bins[ap].get(exch_name, 0.0) + qty
            ask_bins[ap]["_total"] += qty

    sorted_bid_bins = sorted(bid_bins.items(), reverse=True)
    sorted_ask_bins = sorted(ask_bins.items())
    best_bid_bin    = sorted_bid_bins[0][0] if sorted_bid_bins else 0
    sorted_ask_bins = [(p, d) for p, d in sorted_ask_bins if p > best_bid_bin]

    walls          = detect_walls_local(state, sorted_bid_bins, sorted_ask_bins, grouping)
    anomalous_bins = {str(p): w["score"] for p, w in walls.items()}
    walls_data     = {str(p): w for p, w in walls.items()}

    zone_w       = 10.0 * grouping
    ask_pressure = sum(d["_total"] for _, d in sorted_ask_bins[:10]) / zone_w if zone_w else 0.0
    bid_pressure = sum(d["_total"] for _, d in sorted_bid_bins[:10]) / zone_w if zone_w else 0.0
    sources      = sorted(name for name, eb in state.exchanges.items() if eb.connected)

    msg = {
        "type":         "book",
        "market":       state.name,
        "bids":         [[p, d] for p, d in sorted_bid_bins[:DEPTH_SEND]],
        "asks":         [[p, d] for p, d in sorted_ask_bins[:DEPTH_SEND]],
        "mid":          state.mid,
        "grouping":     grouping,
        "anomalous":    anomalous_bins,
        "walls":        walls_data,
        "ask_pressure": round(ask_pressure, 4),
        "bid_pressure": round(bid_pressure, 4),
        "sources":      sources,
    }
    state.last_broadcast = msg
    _put_broadcast(msg)


def _emit_ofi(state: MarketState) -> None:
    now = time.time()
    w   = [t for t in state.trades if now - t["ts"] <= OFI_WINDOW_S]
    if not w:
        return
    bv  = sum(t["qty"] for t in w if not t["sell"])
    sv  = sum(t["qty"] for t in w if t["sell"])
    tot = bv + sv
    ofi = (bv - sv) / tot if tot else 0.0
    _put_broadcast({"type": "ofi", "market": state.name,
        "ofi": round(ofi, 4), "buy_vol": round(bv, 4), "sell_vol": round(sv, 4)})


def on_trade(state: MarketState, data: dict) -> None:
    state.trades.appendleft({
        "ts":    data["T"] / 1000,
        "price": float(data["p"]),
        "qty":   float(data["q"]),
        "sell":  bool(data["m"]),
    })
    detect_sweep(state)
    detect_ofi(state)
    _emit_ofi(state)


def on_liquidation(data: dict) -> None:
    o    = data.get("o", {})
    qty  = float(o.get("q", 0))
    px   = float(o.get("ap", o.get("p", 0)))
    liq  = {"ts": time.time(), "side": o.get("S", "?"), "qty": qty,
             "price": float(o.get("p", 0)), "value": qty * px}
    liquidations.appendleft(liq)
    severity = "liq" if liq["value"] > 50_000 else "warn"
    push_anomaly("PERP", "LIQ",
        f"[Binance] Liq {liq['side']} {liq['qty']:.3f}BTC @ {liq['price']:,.1f} "
        f"(${liq['value']:,.0f})",
        severity=severity, price=liq["price"], qty=liq["qty"])
    _put_broadcast({"type": "liq", "data": liq})


# ── Exchange WebSocket feeds ───────────────────────────────────────────────────
async def _ws_stream(url: str, handler, label: str) -> None:
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(url, heartbeat=20) as ws:
                    print(f"  [WS] {label} conectado")
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            handler(json.loads(msg.data))
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                            break
        except Exception as e:
            print(f"  [WS] {label} error: {e} — reconectando en 3s")
        await asyncio.sleep(3)


async def binance_depth(state: MarketState, ws_url: str, snap_url: str, label: str) -> None:
    eb = get_exchange_book(state, "binance")
    while True:
        eb.connected = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(ws_url, heartbeat=20) as ws:
                    async with session.get(snap_url,
                            timeout=aiohttp.ClientTimeout(total=8)) as r:
                        snap = await r.json(content_type=None)
                    last_uid     = snap.get("lastUpdateId", 0)
                    eb.bids      = {float(p): float(q) for p, q in snap.get("bids", []) if float(q) > 0}
                    eb.asks      = {float(p): float(q) for p, q in snap.get("asks", []) if float(q) > 0}
                    eb.connected = True
                    last_reseed  = time.time()
                    print(f"  [Binance {label}] seeded ({len(eb.bids)} bids, {len(eb.asks)} asks)")

                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(msg.data)
                        u = d.get("u", 0)
                        if u and u <= last_uid:
                            continue
                        if u:
                            last_uid = u
                        for p, q in d.get("b", []):
                            price, qty = float(p), float(q)
                            if qty == 0.0: eb.bids.pop(price, None)
                            else:          eb.bids[price] = qty
                        for p, q in d.get("a", []):
                            price, qty = float(p), float(q)
                            if qty == 0.0: eb.asks.pop(price, None)
                            else:          eb.asks[price] = qty
                        eb.last_update = time.time()

                        if time.time() - last_reseed >= 30.0:
                            try:
                                async with session.get(snap_url,
                                        timeout=aiohttp.ClientTimeout(total=8)) as r2:
                                    snap2 = await r2.json(content_type=None)
                                for p, q in snap2.get("bids", []):
                                    price, qty = float(p), float(q)
                                    if qty > 0: eb.bids[price] = qty
                                for p, q in snap2.get("asks", []):
                                    price, qty = float(p), float(q)
                                    if qty > 0: eb.asks[price] = qty
                                last_reseed = time.time()
                            except Exception:
                                pass
        except Exception as e:
            print(f"  [Binance {label}] error: {e} — reconectando en 3s")
        eb.connected = False
        await asyncio.sleep(3)


async def coinbase_depth(state: MarketState, product: str = "BTC-USDT") -> None:
    eb = get_exchange_book(state, "coinbase")
    while True:
        eb.connected = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                        "wss://ws-feed.exchange.coinbase.com", heartbeat=20) as ws:
                    await ws.send_json({"type": "subscribe", "product_ids": [product],
                                        "channels": ["level2_batch"]})
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(msg.data)
                        t = d.get("type")
                        if t == "snapshot":
                            eb.bids = {float(p): float(q) for p, q in d.get("bids", []) if float(q) > 0}
                            eb.asks = {float(p): float(q) for p, q in d.get("asks", []) if float(q) > 0}
                            eb.connected = True
                            print(f"  [Coinbase] seeded ({len(eb.bids)} bids, {len(eb.asks)} asks)")
                        elif t == "l2update":
                            for side, p, q in d.get("changes", []):
                                price, qty = float(p), float(q)
                                book = eb.bids if side == "buy" else eb.asks
                                if qty == 0.0: book.pop(price, None)
                                else:          book[price] = qty
                            eb.last_update = time.time()
        except Exception as e:
            print(f"  [Coinbase] error: {e} — reconectando en 3s")
        eb.connected = False
        await asyncio.sleep(3)


async def kraken_depth(state: MarketState, pair: str = "XBT/USDT") -> None:
    eb = get_exchange_book(state, "kraken")
    while True:
        eb.connected = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect("wss://ws.kraken.com", heartbeat=20) as ws:
                    await ws.send_json({"event": "subscribe", "pair": [pair],
                                        "subscription": {"name": "book", "depth": 1000}})
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(msg.data)
                        if not isinstance(d, list) or len(d) < 2:
                            continue
                        for payload in [p for p in d[1:-2] if isinstance(p, dict)]:
                            if "as" in payload:
                                eb.asks = {float(l[0]): float(l[1])
                                           for l in payload["as"] if float(l[1]) > 0}
                            if "bs" in payload:
                                eb.bids = {float(l[0]): float(l[1])
                                           for l in payload["bs"] if float(l[1]) > 0}
                                eb.connected = True
                                print(f"  [Kraken] seeded ({len(eb.bids)} bids, {len(eb.asks)} asks)")
                            for attr, book in (("a", eb.asks), ("b", eb.bids)):
                                for l in payload.get(attr, []):
                                    price, qty = float(l[0]), float(l[1])
                                    if qty == 0.0: book.pop(price, None)
                                    else:          book[price] = qty
                        eb.last_update = time.time()
        except Exception as e:
            print(f"  [Kraken] error: {e} — reconectando en 3s")
        eb.connected = False
        await asyncio.sleep(3)


async def bitstamp_depth(state: MarketState, symbol: str = "btcusdt") -> None:
    eb       = get_exchange_book(state, "bitstamp")
    snap_url = f"https://www.bitstamp.net/api/v2/order_book/{symbol}/?group=2"
    while True:
        eb.connected = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(snap_url,
                        timeout=aiohttp.ClientTimeout(total=8)) as r:
                    snap = await r.json(content_type=None)
                eb.bids = {float(p): float(q) for p, q in snap.get("bids", []) if float(q) > 0}
                eb.asks = {float(p): float(q) for p, q in snap.get("asks", []) if float(q) > 0}
                async with session.ws_connect("wss://ws.bitstamp.net", heartbeat=20) as ws:
                    await ws.send_json({"event": "bts:subscribe",
                                        "data": {"channel": f"diff_order_book_{symbol}"}})
                    eb.connected = True
                    print(f"  [Bitstamp] seeded ({len(eb.bids)} bids, {len(eb.asks)} asks)")
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(msg.data)
                        if d.get("event") != "data":
                            continue
                        data = d.get("data", {})
                        for p, q in data.get("bids", []):
                            price, qty = float(p), float(q)
                            if qty == 0.0: eb.bids.pop(price, None)
                            else:          eb.bids[price] = qty
                        for p, q in data.get("asks", []):
                            price, qty = float(p), float(q)
                            if qty == 0.0: eb.asks.pop(price, None)
                            else:          eb.asks[price] = qty
                        eb.last_update = time.time()
        except Exception as e:
            print(f"  [Bitstamp] error: {e} — reconectando en 3s")
        eb.connected = False
        await asyncio.sleep(3)


async def blofin_depth(state: MarketState, inst_id: str = "BTC-USDT") -> None:
    """BloFin public WS full-book channel, aggregated into PERP."""
    eb = get_exchange_book(state, "blofin")
    while True:
        eb.connected = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                        "wss://openapi.blofin.com/ws/public", heartbeat=20) as ws:
                    await ws.send_json({
                        "op": "subscribe",
                        "args": [{"channel": "books", "instId": inst_id}],
                    })
                    print(f"  [BloFin] subscribing {inst_id} books")
                    last_ping = time.time()
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        if time.time() - last_ping >= 25.0:
                            await ws.send_json({"op": "ping"})
                            last_ping = time.time()
                        d = json.loads(msg.data)
                        if d.get("op") == "pong":
                            continue
                        action    = d.get("action")
                        data_list = d.get("data") or []
                        if not data_list:
                            continue
                        book = data_list[0]
                        if action == "snapshot":
                            eb.bids = {float(e[0]): float(e[1])
                                       for e in book.get("bids", []) if float(e[1]) > 0}
                            eb.asks = {float(e[0]): float(e[1])
                                       for e in book.get("asks", []) if float(e[1]) > 0}
                            eb.connected = True
                            print(f"  [BloFin] seeded ({len(eb.bids)} bids, {len(eb.asks)} asks)")
                        elif action == "update":
                            for e in book.get("bids", []):
                                price, qty = float(e[0]), float(e[1])
                                if qty == 0.0: eb.bids.pop(price, None)
                                else:          eb.bids[price] = qty
                            for e in book.get("asks", []):
                                price, qty = float(e[0]), float(e[1])
                                if qty == 0.0: eb.asks.pop(price, None)
                                else:          eb.asks[price] = qty
                            eb.last_update = time.time()
        except Exception as e:
            print(f"  [BloFin] error: {e} — reconectando en 3s")
        eb.connected = False
        await asyncio.sleep(3)


async def blofin_trades(state: MarketState, inst_id: str = "BTC-USDT") -> None:
    """BloFin public trades stream — feeds sweep and OFI detection for PERP."""
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                        "wss://openapi.blofin.com/ws/public", heartbeat=20) as ws:
                    await ws.send_json({
                        "op": "subscribe",
                        "args": [{"channel": "trades", "instId": inst_id}],
                    })
                    print(f"  [BloFin] subscribing {inst_id} trades")
                    last_ping = time.time()
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        if time.time() - last_ping >= 25.0:
                            await ws.send_json({"op": "ping"})
                            last_ping = time.time()
                        d = json.loads(msg.data)
                        if d.get("op") == "pong":
                            continue
                        for trade in d.get("data") or []:
                            price = float(trade.get("px") or 0)
                            size  = float(trade.get("sz") or 0)
                            side  = (trade.get("side") or "buy").lower()
                            ts_ms = int(trade.get("ts") or 0)
                            if not price or not size:
                                continue
                            state.trades.appendleft({
                                "ts":    ts_ms / 1000 if ts_ms else time.time(),
                                "price": price,
                                "qty":   size,
                                "sell":  side == "sell",
                            })
                        detect_sweep(state)
                        detect_ofi(state)
                        _emit_ofi(state)
        except Exception as e:
            print(f"  [BloFin trades] error: {e} — reconectando en 3s")
        await asyncio.sleep(3)


async def _market_broadcaster(state: MarketState) -> None:
    while True:
        await asyncio.sleep(DEPTH_BROADCAST_S)
        try:
            broadcast_book(state)
        except Exception as e:
            print(f"  [Broadcaster {state.name}] error: {e}")


# ── Entry point ────────────────────────────────────────────────────────────────
async def _run_all() -> None:
    await asyncio.gather(
        # SPOT: Binance + Coinbase + Kraken + Bitstamp
        binance_depth(SPOT,
            "wss://stream.binance.com:9443/ws/btcusdt@depth@100ms",
            "https://api.binance.com/api/v3/depth?symbol=BTCUSDT&limit=5000", "SPOT"),
        coinbase_depth(SPOT, "BTC-USDT"),
        kraken_depth(SPOT, "XBT/USDT"),
        bitstamp_depth(SPOT, "btcusdt"),
        _market_broadcaster(SPOT),
        _ws_stream("wss://stream.binance.com:9443/ws/btcusdt@aggTrade",
                   lambda d: on_trade(SPOT, d), "SPOT trades"),
        # PERP: Binance Futures + BloFin
        binance_depth(PERP,
            "wss://fstream.binance.com:443/ws/btcusdt@depth@100ms",
            "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000", "PERP"),
        blofin_depth(PERP, SYMBOL_BLOFIN),
        blofin_trades(PERP, SYMBOL_BLOFIN),
        _market_broadcaster(PERP),
        _ws_stream("wss://fstream.binance.com:443/ws/btcusdt@aggTrade",
                   lambda d: on_trade(PERP, d), "PERP trades"),
        _ws_stream("wss://fstream.binance.com:443/ws/btcusdt@forceOrder",
                   lambda d: on_liquidation(d), "PERP liquidaciones"),
    )


_started      = False
_started_lock = threading.Lock()


def start() -> None:
    """Launch the OB engine in a daemon thread. Safe to call multiple times."""
    global _started
    with _started_lock:
        if _started:
            return
        _started = True

    def _thread() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_run_all())
        except Exception as e:
            print(f"  [OB server] fatal: {e}")

    threading.Thread(target=_thread, daemon=True, name="ob-server").start()
    print("  [OB server] background thread started (SPOT: BNC/CBX/KRK/BIT | PERP: BNC/BFN)")
