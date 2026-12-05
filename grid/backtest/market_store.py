"""Market history for backtests, read from Grid's own PostgreSQL tables.

Strattester used to download Bybit history into its own SQLite store. Grid
already collects that history, so a backtest now loads the requested window
from Grid into a ``MemoryMarketStore`` and runs synchronously on it.

Sources (all written by Grid's collectors and backfill):

- ``candles``: ``ohlcv_1m`` (Bybit REST klines, one row per minute,
  including minutes without trades), rolled up to the requested timeframe.
- ``public_trade_aggregates``: ``candles_1m`` (Grid's trade aggregation:
  buy/sell volume, trade count). Minutes without trades have no row.
- ``mark_price``, ``index_price``, ``open_interest``, ``funding``,
  ``premium_index``, ``long_short_ratio``: ``derivatives_metrics``, filled by
  ``grid.derivatives_backfill`` (point values per timestamp).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from .coverage import Coverage, TimeRange

MINUTE_MS = 60_000
TIMEFRAME_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000,
                "12h": 43_200_000, "1d": 86_400_000}
MAX_ROWS = 2_000_000


@dataclass(frozen=True)
class Candle:
    symbol: str
    timeframe: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float | None = None
    complete: bool = True


def timeframe_ms(timeframe):
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    return TIMEFRAME_MS[timeframe]


def _in_range(t, start_ms, end_ms):
    return (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms)


def roll_up(minutes, timeframe):
    """1m candles (sorted) -> candles of ``timeframe``; partial buckets are incomplete."""
    step = timeframe_ms(timeframe)
    if step == MINUTE_MS:
        return list(minutes)
    out, bucket = [], []

    def flush():
        first, last = bucket[0], bucket[-1]
        turnovers = [c.turnover for c in bucket]
        out.append(Candle(first.symbol, timeframe, first.open_time // step * step, first.open,
                          max(c.high for c in bucket), min(c.low for c in bucket), last.close,
                          sum(c.volume for c in bucket),
                          None if None in turnovers else sum(turnovers),
                          len(bucket) == step // MINUTE_MS and all(c.complete for c in bucket)))

    for candle in minutes:
        if bucket and candle.open_time // step != bucket[0].open_time // step:
            flush()
            bucket = []
        bucket.append(candle)
    if bucket:
        flush()
    return out


class MemoryMarketStore:
    """The read interface the backtest engine uses (formerly SQLiteMarketStore)."""

    def __init__(self):
        self._candles = {}   # (symbol, timeframe) -> {open_time: Candle}
        self._rows = {}      # (symbol, dataset, timeframe) -> [dict] sorted by open_time

    def add_candles(self, candles):
        for candle in candles:
            self._candles.setdefault((candle.symbol, candle.timeframe), {})[candle.open_time] = candle
        return self

    def _sorted_candles(self, symbol, timeframe):
        rows = self._candles.get((symbol, timeframe))
        return None if rows is None else [rows[t] for t in sorted(rows)]

    def add_rows(self, symbol, dataset, rows, timeframe="1m"):
        merged = {int(r["open_time"]): dict(r, t=int(r["open_time"]))
                  for r in self._rows.get((symbol, dataset, timeframe), [])}
        merged.update({int(r["open_time"]): dict(r, t=int(r["open_time"])) for r in rows})
        self._rows[(symbol, dataset, timeframe)] = [merged[t] for t in sorted(merged)]
        return self

    def iter_candles(self, symbol, timeframe="1m", batch_size=None, start_ms=None, end_ms=None):
        candles = self._sorted_candles(symbol, timeframe)
        if candles is None and timeframe != "1m" and (symbol, "1m") in self._candles:
            candles = roll_up(self._sorted_candles(symbol, "1m"), timeframe)
        for candle in candles or ():
            if candle.complete and _in_range(candle.open_time, start_ms, end_ms):
                yield candle

    def iter_public_trade_aggregates(self, symbol, timeframe="1m", start_ms=None, end_ms=None):
        for row in self._rows.get((symbol, "public_trade_aggregates", timeframe), ()):
            if _in_range(row["open_time"], start_ms, end_ms):
                yield dict(row)

    def iter_rows(self, symbol, dataset, timeframe="1m", start_ms=None, end_ms=None):
        for row in self._rows.get((symbol, dataset, timeframe), ()):
            if _in_range(row["open_time"], start_ms, end_ms):
                yield dict(row)

    def coverage(self, symbol, dataset="candles", timeframe="1m", step_ms=MINUTE_MS,
                 start_ms=None, end_ms=None):
        if dataset == "candles":
            times = [c.open_time for c in self.iter_candles(symbol, timeframe, start_ms=start_ms, end_ms=end_ms)]
        else:
            if dataset == "public_trades":
                dataset = "public_trade_aggregates"
            times = [r["open_time"] for r in self.iter_rows(symbol, dataset, timeframe, start_ms, end_ms)]
        if not times:
            return Coverage(None, None, 0, ())
        gaps = tuple(TimeRange(a + step_ms, b - step_ms) for a, b in zip(times, times[1:]) if b - a > step_ms)
        return Coverage(times[0], times[-1], len(times), gaps)


def _ms(ts):
    return int(ts.timestamp() * 1000)


def _dt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _f(value):
    return None if value is None else float(value)


OHLCV_SQL = """
SELECT ts, open, high, low, close, volume, turnover FROM ohlcv_1m
WHERE symbol=$1 AND ts >= $2 AND ts <= $3 ORDER BY ts LIMIT $4
"""
TRADE_AGG_SQL = """
SELECT ts, buy_volume, sell_volume, trade_count, close FROM candles_1m
WHERE symbol=$1 AND ts >= $2 AND ts <= $3 ORDER BY ts LIMIT $4
"""
DERIVATIVES_SQL = """
SELECT ts, open_interest, funding_rate, mark_price, index_price, extra FROM derivatives_metrics
WHERE symbol=$1 AND ts >= $2 AND ts <= $3 ORDER BY ts LIMIT $4
"""


async def load_from_grid(con, symbol, start_ms, end_ms, store=None):
    """Load one symbol's window from Grid's tables into a MemoryMarketStore.

    ``con`` is an asyncpg connection or pool. The window is inclusive.
    """
    if end_ms < start_ms:
        raise ValueError("end_ms precedes start_ms")
    store = store or MemoryMarketStore()
    args = (symbol, _dt(start_ms), _dt(end_ms), MAX_ROWS)
    store.add_candles(
        Candle(symbol, "1m", _ms(r["ts"]), float(r["open"]), float(r["high"]), float(r["low"]),
               float(r["close"]), float(r["volume"]), _f(r["turnover"]))
        for r in await con.fetch(OHLCV_SQL, *args))
    aggregates = []
    for r in await con.fetch(TRADE_AGG_SQL, *args):
        buy, sell = float(r["buy_volume"]), float(r["sell_volume"])
        aggregates.append({"open_time": _ms(r["ts"]), "buy_volume": buy, "sell_volume": sell,
                           "delta": buy - sell, "turnover": None, "trade_count": int(r["trade_count"]),
                           "vwap": None, "max_trade": None})
    store.add_rows(symbol, "public_trade_aggregates", aggregates)
    series = {"mark_price": [], "index_price": [], "open_interest": [], "funding": [],
              "premium_index": [], "long_short_ratio": []}
    for r in await con.fetch(DERIVATIVES_SQL, *args):
        t = _ms(r["ts"])
        extra = r["extra"] if isinstance(r["extra"], dict) else json.loads(r["extra"] or "{}")
        if extra.get("premium_index") is not None:
            series["premium_index"].append({"open_time": t, "value": float(extra["premium_index"])})
        if extra.get("long_short_buy_ratio") is not None:
            buy, sell = float(extra["long_short_buy_ratio"]), float(extra.get("long_short_sell_ratio") or 0)
            series["long_short_ratio"].append({"open_time": t, "buy_ratio": buy, "sell_ratio": sell,
                                               "long_short_ratio": buy / sell if sell else None})
        for dataset, column in (("mark_price", "mark_price"), ("index_price", "index_price"),
                                ("open_interest", "open_interest"), ("funding", "funding_rate")):
            if r[column] is not None:
                series[dataset].append({"open_time": t, "value": float(r[column])})
    for dataset, rows in series.items():
        store.add_rows(symbol, dataset, rows)
    return store
