"""Shared test doubles and config/engine builders (no network, no real deps)."""
from __future__ import annotations

from llm_gateway.core.config import (
    AliasConfig,
    ChainStep,
    GatewayConfig,
    ModelPricing,
    ProviderConfig,
    RetryConfig,
)
from llm_gateway.limits.concurrency import ConcurrencyGate
from llm_gateway.limits.rate_limit import RpmLimiter
from llm_gateway.routing.breaker import CircuitBreaker
from llm_gateway.routing.fallback import FallbackEngine


def ok_response(content="hello", usage=None):
    return {
        "id": "cmpl-x",
        "object": "chat.completion",
        "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": usage or {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }


def default_chunks():
    return [
        {"id": "c", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "he"}, "finish_reason": None}]},
        {"id": "c", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"content": "llo"}, "finish_reason": None}]},
        {"id": "c", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c", "object": "chat.completion.chunk", "model": "m", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}},
    ]


class FakeAdapter:
    def __init__(self, name, behaviors=None, *, supports_stream_options=True, available=True, stream_chunks=None):
        self.name = name
        self.available = available
        self.supports_stream_options = supports_stream_options
        self._behaviors = list(behaviors or [])
        self._stream_chunks = stream_chunks
        self.calls = 0

    def _next(self):
        if self._behaviors:
            return self._behaviors.pop(0)
        return ok_response()

    async def chat_completion(self, payload):
        self.calls += 1
        b = self._next()
        if isinstance(b, Exception):
            raise b
        return b

    async def chat_completion_stream(self, payload):
        self.calls += 1
        b = self._next()
        if isinstance(b, Exception):
            raise b
        for c in (self._stream_chunks or default_chunks()):
            yield c


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, k):
        return self.store.get(k)

    async def set(self, k, v, ex=None):
        self.store[k] = v

    async def incr(self, k):
        self.store[k] = int(self.store.get(k, 0)) + 1
        return self.store[k]

    async def expire(self, k, s):
        pass

    async def ping(self):
        return True


def make_config():
    return GatewayConfig(
        providers={
            "pa": ProviderConfig(type="openai_compat", base_url="http://a", api_key_env="X", models={"ma": ModelPricing(input_per_1m=1.0, output_per_1m=2.0)}),
            "pb": ProviderConfig(type="openai_compat", base_url="http://b", api_key_env="Y", models={"mb": ModelPricing()}),
        },
        aliases={
            "supervisor": AliasConfig(chain=[ChainStep(provider="pa", model="ma"), ChainStep(provider="pb", model="mb")], params={"temperature": 0.2}),
            "router": AliasConfig(chain=[ChainStep(provider="pa", model="ma")], params={"temperature": 0.0}, cache={"enabled": True, "ttl_seconds": 60}),
        },
        version="test",
    )


def make_engine(adapters, retry=None, breaker=None, limiter=None, gate=None):
    retry = retry or RetryConfig(max_attempts_per_provider=1, backoff_base_seconds=0.0, backoff_max_seconds=0.0)
    breaker = breaker or CircuitBreaker(failure_threshold=4, cooldown_seconds=60)
    limiter = limiter or RpmLimiter({}, None)
    gate = gate or ConcurrencyGate({"pa": 4, "pb": 4})
    return FallbackEngine(adapters, retry, breaker, limiter, gate)
