"""Per-provider concurrency limiter."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager


class ConcurrencyGate:
    def __init__(self, limits: dict) -> None:
        self._sems = {p: asyncio.Semaphore(max(1, n)) for p, n in limits.items()}

    @asynccontextmanager
    async def slot(self, provider: str):
        sem = self._sems.get(provider)
        if sem is None:
            yield
            return
        await sem.acquire()
        try:
            yield
        finally:
            sem.release()

    async def acquire(self, provider: str) -> bool:
        sem = self._sems.get(provider)
        if sem is None:
            return False
        await sem.acquire()
        return True

    async def release(self, provider: str, acquired: bool) -> None:
        if not acquired:
            return
        sem = self._sems.get(provider)
        if sem is not None:
            sem.release()
