"""Fallback engine: retry/backoff/Retry-After, provider hop, breaker, streaming."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Optional

from ..core.config import RetryConfig
from ..core.errors import (
    AllProvidersFailed,
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderTimeout,
    ProviderUnavailable,
)
from .breaker import CircuitBreaker

logger = logging.getLogger("llm_gateway.fallback")


@dataclass
class CallMeta:
    provider: Optional[str] = None
    model: Optional[str] = None
    attempts: int = 0
    providers_tried: int = 0
    fallback_used: bool = False
    status: str = "ok"
    http_status: Optional[int] = None
    error_code: Optional[str] = None
    ttft_ms: Optional[int] = None
    trace: list = field(default_factory=list)

    @property
    def retries(self) -> int:
        return max(0, self.attempts - self.providers_tried)


class FallbackEngine:
    def __init__(self, adapters: dict, retry: RetryConfig, breaker: CircuitBreaker, limiter, gate) -> None:
        self.adapters = adapters
        self.retry = retry
        self.breaker = breaker
        self.limiter = limiter
        self.gate = gate

    def _backoff(self, attempt: int) -> float:
        delay = min(self.retry.backoff_max_seconds, self.retry.backoff_base_seconds * (2 ** attempt))
        return delay * (0.5 + random.random() * 0.5)

    async def _wait_or_hop(self, exc: ProviderHTTPError, attempt: int) -> bool:
        if self.retry.respect_retry_after and exc.retry_after is not None:
            if exc.retry_after > self.retry.retry_after_cap_seconds:
                return False
            await asyncio.sleep(exc.retry_after)
            return True
        await asyncio.sleep(self._backoff(attempt))
        return True

    async def _preflight(self, adapter, step, meta: CallMeta) -> bool:
        if adapter is None or not getattr(adapter, "available", False):
            meta.trace.append({"provider": step.provider, "model": step.model, "status": "unavailable", "reason": "no_adapter_or_key"})
            return True
        if not self.breaker.allow(step.provider):
            meta.trace.append({"provider": step.provider, "model": step.model, "status": "skipped", "reason": "breaker_open"})
            return True
        if not await self.limiter.allow(step.provider):
            meta.trace.append({"provider": step.provider, "model": step.model, "status": "skipped", "reason": "rate_limited"})
            return True
        return False

    async def execute(self, alias: str, chain: list, payload: dict):
        meta = CallMeta()
        for step in chain:
            adapter = self.adapters.get(step.provider)
            if await self._preflight(adapter, step, meta):
                continue
            meta.providers_tried += 1
            if meta.providers_tried > 1:
                meta.fallback_used = True
            call_payload = {**payload, "model": step.model}
            result = await self._attempt_nonstream(adapter, step, call_payload, meta)
            if result is not None:
                meta.provider = step.provider
                meta.model = step.model
                meta.status = "ok"
                self.breaker.record_success(step.provider)
                return result, meta
            self.breaker.record_failure(step.provider)
        meta.status = "error"
        meta.error_code = meta.error_code or "all_providers_failed"
        raise AllProvidersFailed(alias=alias, trace=meta.trace)

    async def _attempt_nonstream(self, adapter, step, call_payload, meta: CallMeta):
        for attempt in range(self.retry.max_attempts_per_provider):
            meta.attempts += 1
            try:
                async with self.gate.slot(step.provider):
                    t0 = time.monotonic()
                    resp = await adapter.chat_completion(call_payload)
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "ok", "ms": int((time.monotonic() - t0) * 1000)})
                return resp
            except ProviderHTTPError as e:
                meta.http_status = e.status
                meta.error_code = f"http_{e.status}"
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": f"http_{e.status}", "retry_after": e.retry_after})
                if e.status not in self.retry.retry_on_status:
                    return None
                if attempt + 1 >= self.retry.max_attempts_per_provider:
                    return None
                if not await self._wait_or_hop(e, attempt):
                    return None
            except (ProviderTimeout, ProviderConnectionError) as e:
                meta.error_code = type(e).__name__
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "error", "error": str(e)[:200]})
                if attempt + 1 >= self.retry.max_attempts_per_provider:
                    return None
                await asyncio.sleep(self._backoff(attempt))
            except ProviderUnavailable:
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "unavailable"})
                return None
        return None

    async def execute_stream(self, alias: str, chain: list, payload: dict):
        meta = CallMeta()
        for step in chain:
            adapter = self.adapters.get(step.provider)
            if await self._preflight(adapter, step, meta):
                continue
            meta.providers_tried += 1
            if meta.providers_tried > 1:
                meta.fallback_used = True
            call_payload = {**payload, "model": step.model}
            gen = await self._attempt_stream(adapter, step, call_payload, meta)
            if gen is not None:
                meta.provider = step.provider
                meta.model = step.model
                meta.status = "ok"
                self.breaker.record_success(step.provider)
                return gen, meta
            self.breaker.record_failure(step.provider)
        meta.status = "error"
        meta.error_code = meta.error_code or "all_providers_failed"
        raise AllProvidersFailed(alias=alias, trace=meta.trace)

    async def _attempt_stream(self, adapter, step, call_payload, meta: CallMeta):
        for attempt in range(self.retry.max_attempts_per_provider):
            meta.attempts += 1
            t0 = time.monotonic()
            cp = dict(call_payload)
            if adapter.supports_stream_options:
                cp["stream_options"] = {"include_usage": True}
            acquired = await self.gate.acquire(step.provider)
            try:
                aiter = adapter.chat_completion_stream(cp).__aiter__()
                first = await aiter.__anext__()
                meta.ttft_ms = int((time.monotonic() - t0) * 1000)
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "ok_stream", "ms": meta.ttft_ms})
                return self._stream_wrapper(first, aiter, step, acquired)
            except StopAsyncIteration:
                await self.gate.release(step.provider, acquired)
                return self._empty_stream()
            except ProviderHTTPError as e:
                await self.gate.release(step.provider, acquired)
                meta.http_status = e.status
                meta.error_code = f"http_{e.status}"
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": f"http_{e.status}", "retry_after": e.retry_after})
                if e.status not in self.retry.retry_on_status:
                    return None
                if attempt + 1 >= self.retry.max_attempts_per_provider:
                    return None
                if not await self._wait_or_hop(e, attempt):
                    return None
            except (ProviderTimeout, ProviderConnectionError) as e:
                await self.gate.release(step.provider, acquired)
                meta.error_code = type(e).__name__
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "error", "error": str(e)[:200]})
                if attempt + 1 >= self.retry.max_attempts_per_provider:
                    return None
                await asyncio.sleep(self._backoff(attempt))
            except ProviderUnavailable:
                await self.gate.release(step.provider, acquired)
                meta.trace.append({"provider": step.provider, "model": step.model, "attempt": attempt + 1, "status": "unavailable"})
                return None
        return None

    async def _stream_wrapper(self, first, aiter, step, acquired):
        try:
            yield first
            async for chunk in aiter:
                yield chunk
        except (ProviderHTTPError, ProviderTimeout, ProviderConnectionError) as e:
            yield {"__stream_error__": True, "message": str(e)[:200]}
        finally:
            await self.gate.release(step.provider, acquired)

    async def _empty_stream(self):
        return
        yield
