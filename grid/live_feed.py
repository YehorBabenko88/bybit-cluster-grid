"""Passive downstream relay for collector-owned live trades and order book.

This module never connects to Bybit. Readiness follows an admitted collector
epoch, not the presence of UI subscribers. The collector adapter is responsible
for authentication, durable raw capture, decoding and validation.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal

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
    """Passive, process-local relay; only a collector adapter may call producer methods.

    The adapter must independently verify assignment, epoch, both subscription
    acknowledgements and durable raw/validation receipts before activation or
    publication. This class does not authenticate producers or own their lifecycle.
    An epoch is a strictly increasing positive integer for each managed symbol.
    """
    def __init__(self, *, max_symbols=60, max_clients=64):
        if type(max_symbols) is not int or not 1 <= max_symbols <= 60:
            raise ValueError("invalid live symbol limit")
        if type(max_clients) is not int or not 1 <= max_clients <= 64:
            raise ValueError("invalid live client limit")
        self.max_symbols = max_symbols
        self.max_clients = max_clients
        self.subscribers = {}
        self._clients = set()
        self._epochs = {}
        self._ready = set()

    def subscribe(self, symbols):
        symbols = tuple(dict.fromkeys(symbols))
        if not symbols:
            raise ValueError("live symbols required")
        if (len(self._clients) >= self.max_clients or
                len(set(self.subscribers) | set(symbols)) > self.max_symbols):
            raise OverflowError("live admission limit reached")
        sub = Subscriber(symbols)
        self._clients.add(sub)
        for symbol in symbols:
            self.subscribers.setdefault(symbol, set()).add(sub)
            if symbol in self._ready:
                sub.offer({"type": "ready", "symbol": symbol})
            else:
                for stream in ("trades", "orderbook"):
                    sub.offer({"type": "gap", "symbol": symbol, "stream": stream,
                               "reason": "collector_unavailable"})
        return sub

    async def unsubscribe(self, sub):
        self._clients.discard(sub)
        for symbol in sub.symbols:
            watchers = self.subscribers.get(symbol)
            if watchers is not None:
                watchers.discard(sub)
                if not watchers:
                    self.subscribers.pop(symbol, None)

    def _emit(self, symbol, event):
        for sub in tuple(self.subscribers.get(symbol, ())):
            sub.offer(event)

    def _gap(self, symbol, reason):
        for stream in ("trades", "orderbook"):
            self._emit(symbol, {"type": "gap", "symbol": symbol,
                                "stream": stream, "reason": reason})

    def activate(self, symbol, epoch):
        if type(symbol) is not str or not symbol or type(epoch) is not int or epoch <= 0:
            raise ValueError("invalid collector epoch")
        if epoch <= self._epochs.get(symbol, 0):
            return False
        if symbol not in self._epochs and len(self._epochs) >= self.max_symbols:
            raise OverflowError("collector epoch inventory limit")
        if symbol in self._ready:
            self._gap(symbol, "collector_epoch_changed")
        self._epochs[symbol] = epoch
        self._ready.add(symbol)
        self._emit(symbol, {"type": "ready", "symbol": symbol})
        return True

    def invalidate(self, symbol, epoch):
        if symbol not in self._ready or self._epochs.get(symbol) != epoch:
            return False
        self._ready.remove(symbol)
        self._gap(symbol, "collector_unavailable")
        return True

    def publish(self, symbol, epoch, event):
        if symbol not in self._ready or self._epochs.get(symbol) != epoch:
            return False
        if (type(event) is not dict or event.get("symbol") != symbol or
                event.get("type") not in ("trade", "book")):
            raise ValueError("invalid collector event")
        self._emit(symbol, event)
        return True
