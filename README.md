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

## Strattester (absorbed)
The strategy-testing service formerly in `YehorBabenko88/strattester` now lives
in [`strattester/`](strattester/) with its full Git history: backtest engine,
research, strategies, service runtime and Windows ops scripts. It still installs
as the `strattester` package (`pip install -e ./strattester`) and has its own
workflow `.github/workflows/strattester.yml`. Root `pytest` runs Grid tests only.
Strattester has its own Bybit market-data client (`strattester/strattester/marketdata`),
which duplicates Grid's collector. Moving it onto Grid's canonical data is the
next consolidation step.

## Read API for other modules (`/market/v1`)

Other modules read Grid's data only through these endpoints. Each takes the
`x-grid-token` header (`GRID_SHARED_TOKEN`). None of them write.

| Endpoint | Returns |
|---|---|
| `GET /market/v1/instruments` | symbols, status, tick size |
| `GET /market/v1/candles?symbol=&timeframe=1m..1d&limit=≤1000` | OHLC, buy/sell volume, delta, trades, POC (higher timeframes rolled up from 1m; POC from the summed footprint via Math), `minutes` stored, `complete` (bucket closed in the stored data) |
| `GET /market/v1/footprint?symbol=&minutes=≤240` | footprint rows of the latest minutes |
| `GET /market/v1/nodes` | fleet nodes and their last telemetry |
| `GET /market/v1/research?symbol=&limit=≤200` | Strattester results, read-only from `GRID_STRATTESTER_RESULTS_DB` |
