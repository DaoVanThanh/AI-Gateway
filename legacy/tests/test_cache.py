import asyncio

from llm_gateway.cache.response_cache import build_cache_key, cached_response_to_stream_chunks, ResponseCache
from tests.helpers import FakeRedis, ok_response


def test_key_stable_and_content_sensitive():
    k1 = build_cache_key("router", [{"role": "user", "content": "hi"}], {"temperature": 0.0}, "v1")
    k2 = build_cache_key("router", [{"role": "user", "content": "hi"}], {"temperature": 0.0}, "v1")
    k3 = build_cache_key("router", [{"role": "user", "content": "bye"}], {"temperature": 0.0}, "v1")
    assert k1 == k2
    assert k1 != k3


def test_put_get_roundtrip():
    async def run():
        c = ResponseCache(FakeRedis(), default_ttl=60)
        await c.put("k", ok_response("cached"))
        got = await c.get("k")
        assert got["choices"][0]["message"]["content"] == "cached"

    asyncio.run(run())


def test_stream_replay_shape():
    chunks = cached_response_to_stream_chunks(ok_response("hi"), "router", include_usage=True)
    assert chunks[0]["choices"][0]["delta"]["content"] == "hi"
    assert chunks[-1].get("usage") is not None
