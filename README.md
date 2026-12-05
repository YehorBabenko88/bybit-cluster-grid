# Bybit Cluster Grid

Private distributed collector for Bybit linear futures/perpetual public trades.

## What a cluster means
For every time bucket (default 1 minute), executed public trades are grouped by exchange tick price.
Each price level stores aggressive Buy volume, aggressive Sell volume, total volume, delta and trade counts.
The candle POC is the price level with the largest executed volume.

This is executed trade flow, not resting order-book liquidity.

## Architecture
- **Coordinator** discovers active Bybit linear contracts and dynamically assigns symbols.
- **Workers** report CPU/RAM/disk headroom and consume their assigned publicTrade streams.
- If a node disappears or becomes overloaded, its capacity becomes zero and symbols are reassigned.
- **PostgreSQL** stores 1m OHLCV/POC plus price-level footprint data.
- Node count is dynamic; it is not hard-coded to five machines.

## Current milestone
Core coordinator, worker, resource scoring, Bybit discovery/WebSocket ingestion, footprint construction and PostgreSQL schema are implemented.
Next: Windows bootstrap/service installer, safe DB provisioning, batched WebSocket subscriptions, Telegram control, retention/partitioning, metrics and recovery tests.

## Security
Never commit .env, Telegram tokens or generated DB/grid passwords. Bootstrap generates local secrets.

## Data model
`candles_1m`: OHLC, aggressive buy/sell volume, delta, trade count, POC.
`footprint_1m`: one row per symbol/minute/price tick with buy/sell volume, delta and counts.

## Backtesting (`grid/backtest`, formerly Strattester)

Strategy backtests and research run inside Grid on Grid's own history. The
former Strattester repository is fully dissolved into Grid:

| Strattester part | Now |
|---|---|
| engine, research, strategies, result/state persistence, job worker | `grid/backtest/` (`engine`, `research`, `strategies`, `persistence`, `runtime`) |
| own Bybit client and SQLite/sharded market store | removed; history is read from Grid's `ohlcv_1m`, `candles_1m`, `derivatives_metrics` (`grid/backtest/market_store.py`) |
| mark/index/premium price, open interest, funding, long/short ratio downloads | `grid/derivatives_backfill.py`, run by the archive service |
| Windows service, installer, updater, Telegram, Tailscale, ops scripts | Grid's own installer, update manager and Telegram bot |

Run the worker with `POSTGRES_DSN=... python -m grid.backtest worker`; queue a
job with `python -m grid.backtest enqueue BTCUSDT legacy_grid 1.0`. Job state and
results live under `GRID_BACKTEST_ROOT` (default `./backtest`); results are
served by `/market/v1/research`. Strategy authoring: `docs/backtest-strategy-development.md`.

## Read API for other modules (`/market/v1`)

Other modules read Grid's data only through these endpoints. Each takes the
`x-grid-token` header (`GRID_SHARED_TOKEN`). None of them write.

| Endpoint | Returns |
|---|---|
| `GET /market/v1/instruments` | symbols, status, tick size |
| `GET /market/v1/candles?symbol=&timeframe=1m..1d&limit=≤1000` | OHLC, buy/sell volume, delta, trades, POC (higher timeframes rolled up from 1m; POC from the summed footprint via Math), `minutes` stored, `complete` (bucket closed in the stored data) |
| `GET /market/v1/footprint?symbol=&minutes=≤240` or `&start_ms=&end_ms=` (≤24h) | footprint rows of the latest minutes or of a window |
| `GET /market/v1/derivatives?symbol=&limit=≤1000` | mark/index price, open interest, funding, premium, long/short ratio |
| `GET /market/v1/overview?symbols=A,B` | last price, 24h change and turnover, open interest (all Trading symbols when omitted) |
| `WS /market/v1/live?symbols=A,B` (≤20) | live trades and sequence-checked order book relayed from Bybit; `gap` events on any continuity loss (`grid/live_feed.py`) |
| `GET /market/v1/nodes` | fleet nodes and their last telemetry |
| `GET /market/v1/research?symbol=&limit=≤200` | backtest results from `GRID_BACKTEST_ROOT/results/research_results.sqlite3`, read-only |
