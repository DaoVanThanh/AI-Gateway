import asyncio

import httpx
from httpx import ASGITransport

from llm_gateway.core.config import RetryConfig
from llm_gateway.core.settings import Settings
from llm_gateway.cache.response_cache import ResponseCache
from llm_gateway.limits.concurrency import ConcurrencyGate
from llm_gateway.limits.rate_limit import RpmLimiter
from llm_gateway.main import app
from llm_gateway.metrics.writer import MetricsWriter
from llm_gateway.routing.breaker import CircuitBreaker
from llm_gateway.routing.fallback import FallbackEngine
from tests.helpers import FakeAdapter, make_config, ok_response


def _wire(adapters, redis=None):
    cfg = make_config()
    app.state.settings = Settings(master_key="secret", config_path=None, host="0", port=8100, db_url=None, redis_url=None, request_timeout=120, connect_timeout=10)
    app.state.config = cfg
    app.state.adapters = adapters
    app.state.breaker = CircuitBreaker()
    app.state.redis_client = redis
    app.state.cache = ResponseCache(redis)
    app.state.metrics = MetricsWriter(None)
    app.state.fallback_engine = FallbackEngine(adapters, RetryConfig(max_attempts_per_provider=1), app.state.breaker, RpmLimiter({}, None), ConcurrencyGate({"pa": 4, "pb": 4}))


def _client():
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def test_missing_key_401():
    async def run():
        _wire({"pa": FakeAdapter("pa"), "pb": FakeAdapter("pb")})
        async with _client() as c:
            r = await c.post("/v1/chat/completions", json={"model": "supervisor", "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 401
            assert r.json()["error"]["type"] == "authentication_error"

    asyncio.run(run())


def test_models_list():
    async def run():
        _wire({"pa": FakeAdapter("pa"), "pb": FakeAdapter("pb")})
        async with _client() as c:
            r = await c.get("/v1/models", headers={"Authorization": "Bearer secret"})
            assert r.status_code == 200
            ids = [m["id"] for m in r.json()["data"]]
            assert "supervisor" in ids and "router" in ids

    asyncio.run(run())


def test_nonstream_ok():
    async def run():
        _wire({"pa": FakeAdapter("pa", behaviors=[ok_response("hi there")]), "pb": FakeAdapter("pb")})
        async with _client() as c:
            r = await c.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={"model": "supervisor", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["model"] == "supervisor"
            assert body["choices"][0]["message"]["content"] == "hi there"
            assert r.headers["x-llm-provider"] == "pa"

    asyncio.run(run())


def test_stream_ok():
    async def run():
        _wire({"pa": FakeAdapter("pa"), "pb": FakeAdapter("pb")})
        async with _client() as c:
            async with c.stream(
                "POST",
                "/v1/chat/completions",
                headers={"Authorization": "Bearer secret"},
                json={"model": "supervisor", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            ) as r:
                assert r.status_code == 200
                text = ""
                async for line in r.aiter_lines():
                    text += line
                assert "[DONE]" in text

    asyncio.run(run())
