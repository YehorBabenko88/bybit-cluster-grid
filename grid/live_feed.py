"""Live Bybit trades and order book relayed to other modules.

Grid is the only module connected to Bybit. Terminan's MetaScalp companion
needs tick-level trades and a sequence-checked order book for the symbols
on screen, so Grid subscribes on demand and relays them over the
``/market/v1/live`` WebSocket.

One upstream connection per symbol is shared by all clients watching it and
closed when the last client leaves. Events sent to clients (JSON):

- ``{"type":"ready","symbol":S}`` once Bybit acknowledged both topics;
- ``{"type":"trade","symbol":S,"id":..,"t":ms,"p":"..","v":"..","side":"Buy"|"Sell"}``;
- ``{"type":"book","symbol":S,"t":ms,"u":..,"seq":..,"bids":[[p,q],..],"asks":[..]}``:
  the full validated top of book after each update, at most every
  ``book_interval`` seconds per symbol;
- ``{"type":"gap","symbol":S,"stream":"trades"|"orderbook","reason":..}``
  whenever continuity is lost (reconnect, sequence break, slow client).

After a gap the client must discard derived state for that stream.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal

log = logging.getLogger(__name__)
DEPTH = 50
QUEUE_SIZE = 5000


@dataclass
class OrderBook:
    """Bybit snapshot/delta book with fail-closed sequence validation (from Meta)."""
    symbol: str
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    update_id: int | None = None
    sequence: int | None = None
    valid: bool = False

    def reset(self):
        self.bids.clear()
        self.asks.clear()
        self.update_id = self.sequence = None
        self.valid = False

    def apply(self, message):
        data = message.get("data") if isinstance(message, dict) else None
        if not isinstance(data, dict) or data.get("s") != self.symbol:
            self.reset()
            return False
        kind, uid, seq = message.get("type"), data.get("u"), data.get("seq")
        if type(uid) is not int or type(seq) is not int or uid < 0 or seq < 0:
            self.reset()
            return False
        if kind == "snapshot":
            self.reset()
        elif kind != "delta" or not self.valid or uid <= self.update_id or seq <= self.sequence:
            # Bybit may skip update ids; require strictly increasing ids and sequence.
            self.reset()
            return False
        try:
            for key, book in (("b", self.bids), ("a", self.asks)):
                for price_text, size_text in data.get(key, []):
                    price, size = Decimal(str(price_text)), Decimal(str(size_text))
                    if not price.is_finite() or not size.is_finite() or price <= 0 or size < 0:
                        raise ValueError("invalid level")
                    if size == 0:
                        book.pop(price, None)
                    else:
                        book[price] = size
        except (ValueError, TypeError, ArithmeticError):
            self.reset()
            return False
        self.update_id, self.sequence = uid, seq
        self.valid = bool(self.bids and self.asks and max(self.bids) < min(self.asks))
        if not self.valid:
            self.reset()
        return self.valid

    def top(self, depth=DEPTH):
        return ([[str(p), str(self.bids[p])] for p in sorted(self.bids, reverse=True)[:depth]],
                [[str(p), str(self.asks[p])] for p in sorted(self.asks)[:depth]])


def parse_trades(message, symbol):
    """publicTrade message -> trade events; malformed rows raise ValueError."""
    if message.get("topic") != f"publicTrade.{symbol}":
        return []
    out = []
    for row in message.get("data", []):
        if (row.get("s") != symbol or not isinstance(row.get("i"), str) or not row["i"]
                or type(row.get("T")) is not int or row["T"] <= 0 or row.get("S") not in ("Buy", "Sell")):
            raise ValueError("malformed publicTrade row")
        price, qty = Decimal(str(row["p"])), Decimal(str(row["v"]))
        if not price.is_finite() or not qty.is_finite() or price <= 0 or qty <= 0:
            raise ValueError("malformed publicTrade price/size")
        out.append({"type": "trade", "symbol": symbol, "id": row["i"], "t": row["T"],
                    "p": str(price), "v": str(qty), "side": row["S"]})
    return out


class Subscriber:
    def __init__(self, symbols):
        self.symbols = tuple(symbols)
        if 2 * len(self.symbols) > QUEUE_SIZE:
            raise OverflowError("subscriber gap set exceeds queue capacity")
        self.queue = asyncio.Queue(QUEUE_SIZE)

    def offer(self, event):
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # A slow client loses continuity explicitly instead of silently.
            while not self.queue.empty():
                self.queue.get_nowait()
            # The queue is shared by all symbols; the discarded events may
            # belong to any of them, including earlier continuity markers.
            for symbol in self.symbols:
                for stream in ("trades", "orderbook"):
                    self.queue.put_nowait({"type": "gap", "symbol": symbol,
                                           "stream": stream, "reason": "client_backlog"})


class LiveHub:
    def __init__(self, ws_url, *, connect=None, book_interval=0.1, max_symbols=60):
        self.ws_url = ws_url
        self.connect = connect
        self.book_interval = book_interval
        self.max_symbols = max_symbols
        self.subscribers = {}   # symbol -> set[Subscriber]
        self.tasks = {}

    def subscribe(self, symbols):
        symbols = tuple(dict.fromkeys(symbols))
        if len(set(self.subscribers) | set(symbols)) > self.max_symbols:
            raise OverflowError("live symbol limit reached")
        sub = Subscriber(symbols)
        for symbol in symbols:
            self.subscribers.setdefault(symbol, set()).add(sub)
            if symbol not in self.tasks:
                self.tasks[symbol] = asyncio.create_task(self._symbol_loop(symbol))
        return sub

    async def unsubscribe(self, sub):
        stopped = []
        for symbol in sub.symbols:
            watchers = self.subscribers.get(symbol, set())
            watchers.discard(sub)
            if not watchers:
                self.subscribers.pop(symbol, None)
                task = self.tasks.pop(symbol, None)
                if task:
                    task.cancel()
                    stopped.append(task)
        await asyncio.gather(*stopped, return_exceptions=True)

    def _emit(self, symbol, event):
        for sub in tuple(self.subscribers.get(symbol, ())):
            sub.offer(event)

    def _gap(self, symbol, reason, streams=("trades", "orderbook")):
        for stream in streams:
            self._emit(symbol, {"type": "gap", "symbol": symbol, "stream": stream, "reason": reason})

    async def _symbol_loop(self, symbol):
        delay = 1
        connect = self.connect
        if connect is None:
            import websockets
            connect = lambda url: websockets.connect(url, ping_interval=20, ping_timeout=20,
                                                     max_queue=10000, close_timeout=5)
        while True:
            try:
                async with connect(self.ws_url) as ws:
                    await self._stream(ws, symbol)
                    reason = "upstream_closed"
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = type(exc).__name__
                log.warning("live feed %s failed: %s", symbol, reason)
            self._gap(symbol, reason)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _stream(self, ws, symbol):
        topics = [f"publicTrade.{symbol}", f"orderbook.{DEPTH}.{symbol}"]
        await ws.send(json.dumps({"op": "subscribe", "args": topics}))
        book = OrderBook(symbol)
        last_book = 0.0
        pending_book = None
        acked = False
        while True:
            timeout = 45
            if pending_book is not None:
                timeout = max(0.0, last_book + self.book_interval - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except asyncio.TimeoutError:
                if pending_book is None:
                    raise
                raw = None
            if raw is not None:
                message = json.loads(raw)
                if message.get("op") == "subscribe":
                    if message.get("success") is not True:
                        raise RuntimeError("Bybit rejected live subscription")
                    if not acked:
                        acked = True
                        self._emit(symbol, {"type": "ready", "symbol": symbol})
                    continue
                topic = message.get("topic", "")
                if topic.startswith("publicTrade."):
                    for event in parse_trades(message, symbol):
                        self._emit(symbol, event)
                elif topic.startswith("orderbook."):
                    was_valid = book.valid
                    if book.apply(message):
                        bids, asks = book.top()
                        pending_book = {"type": "book", "symbol": symbol, "t": message.get("ts"),
                                        "u": book.update_id, "seq": book.sequence, "bids": bids, "asks": asks}
                    elif was_valid or message.get("type") == "snapshot":
                        pending_book = None
                        self._gap(symbol, "orderbook_sequence", ("orderbook",))
            if pending_book is not None and time.monotonic() - last_book >= self.book_interval:
                self._emit(symbol, pending_book)
                pending_book = None
                last_book = time.monotonic()
