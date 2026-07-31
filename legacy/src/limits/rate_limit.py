"""Per-provider RPM limiter: Redis fixed-window with in-process fallback."""
from __future__ import annotations

import time
from collections import deque
from typing import Optional


class RpmLimiter:
    def __init__(self, limits: dict, redis_client=None) -> None:
        self._limits = {p: n for p, n in limits.items() if n}
        self._redis = redis_client
        self._local: dict[str, deque] = {}

    async def allow(self, provider: str) -> bool:
        limit = self._limits.get(provider)
        if not limit:
            return True
        if self._redis is not None:
            try:
                return await self._allow_redis(provider, limit)
            except Exception:
                pass
        return self._allow_local(provider, limit)

    async def _allow_redis(self, provider: str, limit: int) -> bool:
        window = int(time.time() // 60)
        key = f"gw:rpm:{provider}:{window}"
        n = await self._redis.incr(key)
        if n == 1:
            await self._redis.expire(key, 65)
        return n <= limit

    def _allow_local(self, provider: str, limit: int) -> bool:
        now = time.monotonic()
        dq = self._local.setdefault(provider, deque())
        while dq and now - dq[0] >= 60.0:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True
