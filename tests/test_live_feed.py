import asyncio
import json

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from grid import market_api
from grid.live_feed import LiveHub, OrderBook, parse_trades


class FakeWs:
    def __init__(self, messages, then_close=False):
        self.messages = list(messages)
        self.sent = []
        self.then_close = then_close

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        if self.messages:
            return json.dumps(self.messages.pop(0))
        if self.then_close:
            raise ConnectionError("closed")
        await asyncio.sleep(3600)


def book(kind, u, seq, bids, asks, symbol="BTCUSDT"):
    return {"topic": f"orderbook.50.{symbol}", "type": kind, "ts": 1000 + u,
            "data": {"s": symbol, "u": u, "seq": seq, "b": bids, "a": asks}}


def trade(i, t, p="100", v="1", side="Buy", symbol="BTCUSDT"):
    return {"topic": f"publicTrade.{symbol}", "data": [{"s": symbol, "i": i, "T": t, "p": p, "v": v, "S": side}]}


def test_order_book_rejects_sequence_breaks_and_crossed_books():
    b = OrderBook("BTCUSDT")
    assert b.apply(book("snapshot", 1, 10, [["99", "1"]], [["101", "2"]]))
    assert b.apply(book("delta", 3, 11, [["100", "5"]], []))   # skipped update id is allowed
    assert b.top() == ([["100", "5"], ["99", "1"]], [["101", "2"]])
    assert not b.apply(book("delta", 3, 12, [], []))          # repeated update id
    assert not b.valid and not b.apply(book("delta", 4, 13, [], []))
    assert not b.apply(book("snapshot", 5, 14, [["102", "1"]], [["101", "1"]]))  # crossed


def test_parse_trades_validates_rows():
    assert parse_trades(trade("a", 5), "BTCUSDT") == [
        {"type": "trade", "symbol": "BTCUSDT", "id": "a", "t": 5, "p": "100", "v": "1", "side": "Buy"}]
    for bad in (trade("", 5), trade("a", 5, side="X"), trade("a", 5, v="0")):
        try:
            parse_trades(bad, "BTCUSDT")
        except ValueError:
            continue
        raise AssertionError(bad)


def test_hub_relays_trades_books_and_gaps_then_closes_upstream():
    sockets = []

    def connect(url):
        ws = FakeWs([{"op": "subscribe", "success": True},
                     trade("t1", 10),
                     book("snapshot", 1, 1, [["99", "1"]], [["101", "1"]]),
                     book("delta", 2, 1, [], [])], then_close=True)  # seq not increasing -> gap
        sockets.append(ws)
        return ws

    async def scenario():
        hub = LiveHub("wss://x", connect=connect, book_interval=0)
        sub = hub.subscribe(["BTCUSDT"])
        events = [await asyncio.wait_for(sub.queue.get(), 2) for _ in range(6)]
        await hub.unsubscribe(sub)
        return hub, events

    hub, events = asyncio.run(scenario())
    assert [e["type"] for e in events] == ["ready", "trade", "book", "gap", "gap", "gap"]
    assert events[2]["bids"] == [["99", "1"]] and events[3]["stream"] == "orderbook"
    assert {e["stream"] for e in events[4:]} == {"trades", "orderbook"}
    assert sockets[0].sent == [{"op": "subscribe", "args": ["publicTrade.BTCUSDT", "orderbook.50.BTCUSDT"]}]
    assert hub.tasks == {} and hub.subscribers == {}


def test_live_websocket_endpoint_requires_token_and_streams():
    def authenticate(token):
        if token != "t":
            raise HTTPException(401, "bad")

    hub = LiveHub("wss://x", connect=lambda url: FakeWs([{"op": "subscribe", "success": True}, trade("t1", 10)]),
                  book_interval=0)
    app = FastAPI()
    app.include_router(market_api.build_router(lambda: None, authenticate, live_hub=hub))
    client = TestClient(app)
    try:
        with client.websocket_connect("/market/v1/live?symbols=BTCUSDT") as ws:
            ws.receive_json()
        raise AssertionError("expected close")
    except Exception as exc:
        assert "4401" in repr(exc) or getattr(exc, "code", None) == 4401
    with client.websocket_connect("/market/v1/live?symbols=BTCUSDT", headers={"x-grid-token": "t"}) as ws:
        assert ws.receive_json()["type"] == "ready"
        assert ws.receive_json()["id"] == "t1"
