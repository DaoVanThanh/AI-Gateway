"""Per-provider circuit breaker (in-process)."""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class _State:
    consecutive_failures: int = 0
    opened_at: float = 0.0
    state: str = "closed"  # closed | open | half_open


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 4, cooldown_seconds: float = 60.0) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._states: dict[str, _State] = {}

    def _get(self, provider: str) -> _State:
        return self._states.setdefault(provider, _State())

    def allow(self, provider: str) -> bool:
        s = self._get(provider)
        if s.state == "open":
            if time.monotonic() - s.opened_at >= self.cooldown_seconds:
                s.state = "half_open"
                return True
            return False
        return True

    def record_success(self, provider: str) -> None:
        s = self._get(provider)
        s.consecutive_failures = 0
        s.state = "closed"
        s.opened_at = 0.0

    def record_failure(self, provider: str) -> None:
        s = self._get(provider)
        s.consecutive_failures += 1
        if s.state == "half_open" or s.consecutive_failures >= self.failure_threshold:
            s.state = "open"
            s.opened_at = time.monotonic()

    def status(self, provider: str) -> dict:
        s = self._get(provider)
        cooldown_left = 0.0
        if s.state == "open":
            cooldown_left = max(0.0, self.cooldown_seconds - (time.monotonic() - s.opened_at))
        return {"breaker": s.state, "cooldown_s": round(cooldown_left, 1)}
