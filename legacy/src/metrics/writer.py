"""Async, non-blocking metrics writer: bounded queue + batched flush."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .models import Base, LlmRequestLog

logger = logging.getLogger("llm_gateway.metrics")


class MetricsWriter:
    def __init__(self, db_url: Optional[str], *, batch_size: int = 50, flush_interval: float = 2.0, queue_max: int = 1000) -> None:
        self._db_url = db_url
        self._engine = None
        self._sessionmaker = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_max)
        self._task = None
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._dropped = 0
        self.enabled = bool(db_url)

    async def start(self) -> None:
        if not self.enabled:
            logger.warning("metrics disabled: no DB configured")
            return
        self._engine = create_async_engine(self._db_url, pool_pre_ping=True)
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except Exception:
                self._task.cancel()
        if self._engine:
            await self._engine.dispose()

    def log(self, row: dict) -> None:
        if not self.enabled:
            return
        try:
            self._queue.put_nowait(row)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped % 100 == 1:
                logger.warning("metrics queue full; dropped=%d", self._dropped)

    async def _run(self) -> None:
        buf: list = []
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=self._flush_interval)
                if item is None:
                    await self._flush(buf)
                    buf = []
                    break
                buf.append(item)
                if len(buf) >= self._batch_size:
                    await self._flush(buf)
                    buf = []
            except asyncio.TimeoutError:
                if buf:
                    await self._flush(buf)
                    buf = []
            except Exception as e:
                logger.exception("metrics loop error: %s", e)
                buf = []

    async def _flush(self, rows: list) -> None:
        if not rows:
            return
        try:
            async with self._sessionmaker() as session:
                session.add_all([LlmRequestLog(**r) for r in rows])
                await session.commit()
        except Exception as e:
            logger.warning("metrics flush failed (%d rows): %s", len(rows), e)
