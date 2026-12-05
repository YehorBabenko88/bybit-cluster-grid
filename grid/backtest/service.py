"""Backtest service: Strattester's job worker running on Grid's market history.

Jobs (``engine.jobs.Job`` with ``job_type='backtest'``, ``symbol``,
``strategy_id``, ``strategy_version``) are queued in the state store. The
worker claims them under a lease, loads the symbol's history from Grid's
PostgreSQL, runs the strategy and stores the result in the result store that
Grid's ``/market/v1/research`` endpoint serves.

Configuration (environment):

- ``POSTGRES_DSN``: Grid's database (market history; also the job state when
  ``GRID_BACKTEST_STATE`` is ``postgres``).
- ``GRID_BACKTEST_ROOT``: directory for the SQLite job state, the result store
  (``results/research_results.sqlite3``) and logs. Default ``./backtest``.
- ``GRID_BACKTEST_STATE``: ``sqlite`` (default) or ``postgres``.
- ``GRID_NODE_ID``: this node's id for job placement and fencing.

Run: ``python -m grid.backtest worker`` or enqueue with
``python -m grid.backtest enqueue SYMBOL STRATEGY_ID VERSION``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from .engine.executor import execute_strategy
from .engine.jobs import Job, JobState
from .engine.scheduler import Scheduler
from .market_store import load_from_grid
from .persistence.result_store import ResultStore
from .persistence.sqlite_state_store import SQLiteStateStore
from .runtime.lifecycle import Lifecycle
from .runtime.logging import build_logger
from .runtime.system_resources import snapshot
from .runtime.worker import WorkerRuntime
from .strategies.base import StrategyDefinition
from .strategies.builtin.legacy_grid import LegacyGridStrategy
from .strategies.registry import StrategyRegistry


def default_registry():
    registry = StrategyRegistry()
    registry.register(StrategyDefinition(LegacyGridStrategy.id, LegacyGridStrategy.version,
                                         LegacyGridStrategy.requirements, LegacyGridStrategy))
    return registry


def results_path(root):
    return Path(root) / "results" / "research_results.sqlite3"


class GridBacktestExecutor:
    """Runs one backtest job on Grid's stored history (called in worker threads)."""

    def __init__(self, dsn, registry, results, *, load=None, now_ms=None):
        self.dsn = dsn
        self.registry = registry
        self.results = Path(results)
        self.load = load or self._load
        self.now_ms = now_ms

    def _load(self, symbol, start_ms, end_ms):
        async def run():
            import asyncpg
            con = await asyncpg.connect(self.dsn)
            try:
                return await load_from_grid(con, symbol, start_ms, end_ms)
            finally:
                await con.close()
        return asyncio.run(run())

    def definition(self, job):
        for item in self.registry.discover():
            if item.id == job.strategy_id and item.version == job.strategy_version and item.enabled:
                return item
        raise LookupError(f"strategy {job.strategy_id}@{job.strategy_version} not registered")

    def __call__(self, job):
        import time
        definition = self.definition(job)
        end_ms = self.now_ms() if self.now_ms else int(time.time() * 1000) // 60_000 * 60_000 - 60_000
        store = self.load(job.symbol, 0, end_ms)
        result = execute_strategy(definition, store, job.symbol)
        results = ResultStore.open(self.results)
        try:
            results.put(job.id, job.symbol, result.strategy_id, result.strategy_version,
                        {"fingerprint": result.fingerprint, "output": result.output})
        finally:
            results.close()
        return result


def open_state(root, dsn=None, kind=None):
    kind = kind or os.environ.get("GRID_BACKTEST_STATE", "sqlite")
    if kind == "postgres":
        from .persistence.postgres_state_store import PostgresStateStore
        return PostgresStateStore.connect(dsn or os.environ["POSTGRES_DSN"])
    Path(root).mkdir(parents=True, exist_ok=True)
    return SQLiteStateStore.open(Path(root) / "state.sqlite3")


def build_worker(root, dsn, *, registry=None, state=None, node_id=None, executor=None):
    root = Path(root)
    state = state or open_state(root, dsn)
    executor = executor or GridBacktestExecutor(dsn, registry or default_registry(), results_path(root))
    logger = build_logger(root / "logs" / "worker.jsonl", "grid.backtest.worker")
    return WorkerRuntime(state, Scheduler(state), executor, Lifecycle(), logger,
                         lambda: snapshot(root), node_id=node_id, execution_mode="thread",
                         resources=[state])


def enqueue(state, symbol, strategy_id, strategy_version):
    job = Job.new("backtest", symbol=symbol, strategy_id=strategy_id,
                  strategy_version=strategy_version, state=JobState.READY)
    state.put_job(job)
    return job
