from __future__ import annotations

from grid.backtest.engine.executor import execute_strategy
from grid.backtest.market_store import load_from_grid


class ResearchRunner:
    """Run a strategy over Grid's stored history for one instrument.

    Grid's collectors and backfill own downloading history; the runner only
    loads the requested window (``load``) and executes the strategy on it.
    ``load(symbol, start_ms, end_ms)`` returns a market store and defaults to
    reading Grid's PostgreSQL through ``con``.
    """

    def __init__(self, con=None, *, load=None):
        if load is None:
            if con is None:
                raise ValueError("ResearchRunner needs a Grid connection or a loader")

            async def load(symbol, start_ms, end_ms):
                return await load_from_grid(con, symbol, start_ms, end_ms)
        self.load = load

    async def run(self, definition, instrument, *, start_ms: int | None = None, end_ms: int,
                  checkpoint=None):
        symbol = instrument["symbol"]
        launch = int(instrument.get("launchTime") or 0)
        launch = (launch // 60_000) * 60_000
        start = launch if start_ms is None else max(launch, int(start_ms))
        if end_ms < start:
            raise ValueError("end_ms precedes instrument availability")
        store = await self.load(symbol, start, end_ms)
        return execute_strategy(definition, store, symbol, checkpoint=checkpoint,
                                start_ms=start, end_ms=end_ms)
