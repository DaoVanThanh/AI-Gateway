"""Disposable-process probe. Touches only UUID cache keys in isolated stage."""
import asyncio
import json
import sys
import time
from uuid import uuid4
sys.path.insert(0, "/gateway")
from gateway_cache import TieredResponseCache, LocalSemanticCache
from gateway_context import client_request_context
from litellm.caching.redis_cache import RedisCache
from redis.asyncio import Redis


class Scan:
    async def async_post_call_success_hook(self, data, auth, response):
        response["choices"][0]["message"]["content"] = "safe cached output"
        return response


async def main():
    prefix = "cache-probe-" + uuid4().hex
    exact = RedisCache(url="redis://redis:6379/2", namespace=prefix)
    semantic = LocalSemanticCache("redis://redis:6379/0", "http://host.docker.internal:41434")
    cache = TieredResponseCache(exact, semantic)
    r2 = Redis.from_url("redis://redis:6379/2", decode_responses=True)
    r0 = Redis.from_url("redis://redis:6379/0", decode_responses=True)
    scope = uuid4().hex
    state = {"exact": scope, "semantic": scope, "prompt": "Explain how Redis caching works."}
    token = client_request_context.set({"response_cache": state, "auth": object(), "hook": Scan()})
    try:
        # Initialization is explicitly warmed here, outside the production lookup budget.
        semantic._llmcache = await asyncio.to_thread(semantic._build_llmcache)
        vector = await semantic._get_async_embedding(state["prompt"])
        assert len(vector) == 1024
        value = {"timestamp": time.time(), "response": {"choices": [{"message": {"content": "raw@example.com"}}]}}
        await cache.async_set_cache("original", value)
        exact_keys = [k async for k in r2.scan_iter(match=prefix + ":*")]
        assert len(exact_keys) == 1
        assert 3595 <= await r2.ttl(exact_keys[0]) <= 3600
        assert "raw@example.com" not in await r2.get(exact_keys[0])
        native = semantic.llmcache
        hits = await native.acheck(vector=vector, filter_expression=semantic._get_cache_key_filter_expression(scope))
        assert hits, "Semantic native store failed"
        info = await r0.execute_command("FT.INFO", "gateway_semantic_v1")
        attrs = info[info.index("attributes") + 1]
        assert any("1024" in [str(v) for v in field] and "VECTOR" in field for field in attrs)
        modules = await r0.module_list()
        assert {m["name"] for m in modules} >= {"search", "ReJSON"}
        semantic_keys = []
        async for key in r0.scan_iter(match="gateway_semantic_v1:*"):
            if await r0.hget(key, "litellm_cache_key") == scope:
                semantic_keys.append(key)
        assert semantic_keys and all([3590 <= await r0.ttl(k) <= 3600 for k in semantic_keys])
        assert not [k async for k in r2.scan_iter(match="gateway_semantic_v1:*")]
        # A new adapter has no L1, but retains actual Redis exact/semantic data.
        fresh = TieredResponseCache(exact, semantic)
        assert await fresh.async_get_cache("original")
        state.pop("vector", None)
        state["exact"] = "paraphrase-" + scope
        state["prompt"] = "Explain how caching with Redis works."
        result = await fresh.async_get_cache("paraphrase")
        assert result and state["hit"] == "semantic"
        state["semantic"] = uuid4().hex
        state["exact"] = "other-tenant-" + scope
        assert await fresh.async_get_cache("other-tenant") is None
        state["semantic"] = scope
        for key in exact_keys:
            await r2.expire(key, 1)
        for key in semantic_keys:
            await r0.expire(key, 1)
        await asyncio.sleep(1.1)
        fresh = TieredResponseCache(exact, semantic)
        state["exact"] = scope
        assert await fresh.async_get_cache("original") is None
        assert not await r2.exists(exact_keys[0]) and not await r0.exists(semantic_keys[0])
        print("PASS Redis Stack search/JSON; vector1024; DB0/DB2 isolation; exact/semantic TTL3600 and expiry; restart; paraphrase; tenant isolation")
    finally:
        client_request_context.reset(token)
        async for key in r2.scan_iter(match=prefix + ":*"):
            await r2.delete(key)
        async for key in r0.scan_iter(match="gateway_semantic_v1:*"):
            if await r0.hget(key, "litellm_cache_key") == scope:
                await r0.delete(key)
        await r0.aclose()
        await r2.aclose()
        await exact.disconnect()


asyncio.run(main())
