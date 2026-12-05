import asyncio
from datetime import datetime, timezone

from grid.backtest.market_store import MemoryMarketStore, load_from_grid
from grid.backtest.research.runner import ResearchRunner
from grid.backtest.strategies.base import StrategyDefinition, DataRequirement


class NeedsMark:
    def run_context(self, context, checkpoint=None):
        return (context.coverage('candles', '1m').count, context.coverage('mark_price', '1m').count,
                sum(1 for _ in context.candles('1m')))


def ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


class FakeGridDb:
    """Answers the three queries load_from_grid issues, filtered by the window."""

    def __init__(self):
        self.queries = []

    async def fetch(self, sql, symbol, start, end, limit):
        self.queries.append(sql.split("FROM")[1].split()[0])
        minutes = [0, 60_000, 120_000]
        if "ohlcv_1m" in sql:
            rows = [dict(ts=ts(t), open=100, high=101, low=99, close=100, volume=1, turnover=100) for t in minutes]
        elif "candles_1m" in sql:
            rows = [dict(ts=ts(0), buy_volume=2, sell_volume=1, trade_count=3, close=100)]
        else:
            rows = [dict(ts=ts(t), open_interest=None, funding_rate=None, mark_price=100, index_price=None, extra={})
                    for t in minutes]
        return [r for r in rows if start <= r["ts"] <= end]


def definition():
    return StrategyDefinition('needs-mark', '1', (
        DataRequirement('candles', ('1m',)),
        DataRequirement('mark_price', ('1m',)),
    ), NeedsMark)


def test_runner_loads_window_from_grid_and_runs():
    db = FakeGridDb()
    result = asyncio.run(ResearchRunner(db).run(definition(), {'symbol': 'BTCUSDT', 'launchTime': '0'},
                                                start_ms=0, end_ms=60_000))
    assert result.output == (2, 2, 2)
    assert db.queries == ['ohlcv_1m', 'candles_1m', 'derivatives_metrics']


def test_runner_starts_at_instrument_launch_and_rejects_empty_window():
    seen = []

    async def load(symbol, start, end):
        seen.append((symbol, start, end))
        return await load_from_grid(FakeGridDb(), symbol, start, end)

    runner = ResearchRunner(load=load)
    result = asyncio.run(runner.run(definition(), {'symbol': 'BTCUSDT', 'launchTime': '60001'},
                                    start_ms=0, end_ms=120_000))
    assert seen == [('BTCUSDT', 60_000, 120_000)] and result.output == (2, 2, 2)
    try:
        asyncio.run(runner.run(definition(), {'symbol': 'BTCUSDT', 'launchTime': '0'}, start_ms=5, end_ms=1))
    except ValueError:
        pass
    else:
        raise AssertionError('expected ValueError')


def test_memory_store_rolls_up_and_flags_partial_buckets():
    from grid.backtest.market_store import Candle
    s = MemoryMarketStore().add_candles(
        Candle('X', '1m', t * 60_000, 1 + t, 2 + t, 0.5 + t, 1.5 + t, 1, 1) for t in range(7))
    five = list(s.iter_candles('X', '5m'))
    assert [(c.open_time, c.open, c.high, c.low, c.close, c.volume) for c in five] == [(0, 1, 6, 0.5, 5.5, 5)]
    assert s.coverage('X', 'candles', '5m', step_ms=300_000).count == 1
