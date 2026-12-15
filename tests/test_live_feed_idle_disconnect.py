"""Downstream WS lifecycle: an idle client disconnect must release the relay."""
import asyncio
import socket
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
import uvicorn
from websockets.asyncio.client import connect

from grid.market_api import build_router


class QuietHub:
    """Controlled empty queue; no exchange, PG or production data involved."""
    def __init__(self):
        self.subscribed = asyncio.Event()
        self.released = asyncio.Event()
        self.sub = None

    def subscribe(self, symbols):
        assert tuple(symbols) == ("BTCUSDT",)
        self.sub = SimpleNamespace(queue=asyncio.Queue())
        self.subscribed.set()
        return self.sub

    async def unsubscribe(self, sub):
        assert sub is self.sub
        self.released.set()


def test_idle_downstream_disconnect_releases_subscription():
    async def scenario():
        hub = QuietHub()
        def authenticate(token):
            if token != "local-test-token":
                raise HTTPException(401, "bad token")
        app = FastAPI()
        app.include_router(build_router(lambda: None, authenticate, live_hub=hub))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.01)
                async with connect(f"ws://127.0.0.1:{port}/market/v1/live?symbols=BTCUSDT",
                                   additional_headers={"x-grid-token": "local-test-token"}):
                    await hub.subscribed.wait()
                # No event is offered after disconnect. Cleanup must not
                # depend on later upstream traffic or server shutdown.
                try:
                    await asyncio.wait_for(hub.released.wait(), 1)
                except TimeoutError:
                    raise AssertionError("idle disconnect did not release subscription") from None
        finally:
            # Unblock the historical sender if it is still waiting, solely
            # for clean test teardown after the assertion has been evaluated.
            if hub.sub is not None and not hub.released.is_set():
                hub.sub.queue.put_nowait({"type": "test_teardown"})
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            sock.close()
    asyncio.run(scenario())
