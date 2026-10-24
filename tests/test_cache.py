"""Cache policy tests: real native backends, no provider/network needed."""
import asyncio
import copy
import time
from types import SimpleNamespace

import pytest


def request(text="Explain how Redis caching works.", **extra):
    return {"model": "worker", "messages": [{"role": "user", "content": text}], "temperature": 0, **extra}


def test_semantic_shape_rejects_ambiguous_content():
    from gateway_cache import semantic_candidate
    for text in ("Explain how Redis caching works.", "Explain how caching with Redis works.",
                 "Redis dùng để làm gì?", "Redis được dùng để làm gì?",
                 "What are the benefits of caching?", "What are the advantages of caching?"):
        assert semantic_candidate(request(text)), text
    for text in ("Explain how John Smith caches.", "Explain how Jane Doe caches.",
                 "Explain <PERSON> caching.", "Cache 10 requests", "Cache 100 requests", "Cache ten requests",
                 "Cache twenty requests", "Do not enable caching", "không dùng bộ nhớ đệm",
                 "chưa dùng bộ nhớ đệm", "đừng dùng bộ nhớ đệm", "chẳng dùng bộ nhớ đệm",
                 "Context: Redis is a cache. What is Redis?", "According to retrieved documents explain caching",
                 "Redis caching\nExplain this context", "What is Acme used for?"):
        assert not semantic_candidate(request(text)), text
    for extra in ({"temperature": 1}, {"tools": []}, {"response_format": {"type": "json_object"}},
                  {"stream": True}, {"unknown": True}, {"messages": [{"role": "system", "content": "Context: secret"},
                  {"role": "user", "content": "What is caching?"}]}):
        assert not semantic_candidate(request(**extra))
    for messages in ([None], [4], ["text"], [["role", "content"]], {"role": "user"}, []):
        assert not semantic_candidate(request(messages=messages))


def test_scope_isolates_original_pii_deployment_tenant_and_params_but_not_semantic_wording():
    from gateway_cache import prepare_cache, deployment_cache_scope
    auth = SimpleNamespace(api_key="hashed-key", team_id="team-a", user_id="user-a", end_user_id="end-a",
                           team_metadata={"guardrail_policy": "strict", "cache_mode": "semantic"})
    def scoped(text, original="original-a", **changes):
        ctx = {"auth": copy.deepcopy(auth), "user": "caller-a", "original_request_hash": original,
               "semantic_candidate": True}
        ctx.update(changes.pop("context", {}))
        data = request(text)
        prepare_cache(ctx, ctx["auth"], data, "acompletion")
        deployment_cache_scope(ctx, {**data, "model": "openai/revision-1", "model_info": {"id": "deployment-1"}, **changes})
        return ctx["response_cache"]
    a = scoped("What are the benefits of caching?")
    b = scoped("What are the advantages of caching?", original="original-b")
    assert a["exact"] != b["exact"] and a["semantic"] == b["semantic"]
    for other in (scoped("What are the benefits of caching?", original="other-pii"),
                  scoped("What are the benefits of caching?", model="openai/revision-2"),
                  scoped("What are the benefits of caching?", temperature=0.1),
                  scoped("What are the benefits of caching?", context={"user": "caller-b"})):
        assert a["exact"] != other["exact"]
    for attr in ("api_key", "team_id", "user_id", "end_user_id"):
        changed = copy.deepcopy(auth)
        setattr(changed, attr, "other")
        other = scoped("What are the benefits of caching?", context={"auth": changed})
        assert a["exact"] != other["exact"] and a["semantic"] != other["semantic"]
    changed = copy.deepcopy(auth)
    changed.team_metadata["cache_version"] = "policy-next"
    assert a["semantic"] != scoped("What are the benefits of caching?", context={"auth": changed})["semantic"]
    assert scoped("What are the benefits of caching?", temperature=.5)["semantic"] is None
    first = scoped("What are the benefits of caching?", model_info=None,
                   metadata={"model_info": {"id": "deployment-1", "cache_revision": "weights-1"}})
    changed = scoped("What are the benefits of caching?", model_info=None,
                     metadata={"model_info": {"id": "deployment-1", "cache_revision": "weights-2"}})
    assert first["exact"] != changed["exact"] and first["semantic"] != changed["semantic"]


def test_native_tiers_expire_bound_and_never_persist_raw_response():
    from gateway_cache import TieredResponseCache
    from gateway_context import client_request_context
    from litellm.caching.in_memory_cache import InMemoryCache
    class Scan:
        async def async_post_call_success_hook(self, data, auth, response):
            response["choices"][0]["message"]["content"] = "<EMAIL_ADDRESS>"
            return response
    async def run():
        l2 = InMemoryCache(max_size_in_memory=2000)
        cache = TieredResponseCache(l2)
        clock = [time.time()]
        cache.memory = InMemoryCache(max_size_in_memory=1000, default_ttl=60, clock=lambda: clock[0])
        context = {"auth": object(), "hook": Scan(), "response_cache": {"exact": "tenant-a", "semantic": None}}
        token = client_request_context.set(context)
        try:
            value = {"timestamp": time.time(), "response": {"choices": [{"message": {"content": "private@example.com"}}]}}
            await cache.async_set_cache("key", value)
            assert "private@example.com" not in str(l2.cache_dict)
            l2.delete_cache("tenant-a:key")
            clock[0] += 59
            assert await cache.async_get_cache("key"), "L1 survives backend loss"
            clock[0] += 2
            assert await cache.async_get_cache("key") is None, "Reading must not extend the 60s L1 TTL"
            for i in range(1005):
                await cache.async_set_cache(str(i), value)
            assert len(cache.memory.cache_dict) <= 1000
            fresh = TieredResponseCache(l2)
            assert await fresh.async_get_cache("1004"), "L2 survives adapter restart"
            context["response_cache"]["exact"] = "tenant-b"
            assert await fresh.async_get_cache("1004") is None
        finally:
            client_request_context.reset(token)
        assert await cache.async_get_cache("key") is None, "No trusted context must never read cache"
    asyncio.run(run())


def test_native_hit_header_reports_zero_billed_cost_without_erasing_usage():
    import litellm
    from gateway_hooks import GatewayPolicyHook
    from gateway_context import client_request_context
    async def run():
        response = litellm.ModelResponse(usage={"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12})
        response._hidden_params.update(cache_hit=True, response_cost=.0000028)
        token = client_request_context.set({"response_cache": {"hit": "l1"}})
        try:
            headers = await GatewayPolicyHook().async_post_call_response_headers_hook({}, None, response)
            assert headers["x-litellm-response-cost"] == "0"
            assert response.usage.total_tokens == 12
        finally:
            client_request_context.reset(token)
    asyncio.run(run())


def test_semantic_timeout_is_one_second_and_never_retried_on_store():
    from gateway_cache import TieredResponseCache
    from gateway_context import client_request_context
    from litellm.caching.in_memory_cache import InMemoryCache
    class Stalled:
        async def async_get_cache(self, key, **kwargs):
            await asyncio.sleep(20)
        async def async_set_cache(self, key, value, **kwargs):
            await asyncio.sleep(20)
    async def run():
        cache = TieredResponseCache(InMemoryCache(), Stalled())
        token = client_request_context.set({"response_cache": {"exact": "scope", "semantic": "semantic", "prompt": "What is caching?"}})
        started = time.monotonic()
        try:
            assert await cache.async_get_cache("key") is None
            assert time.monotonic() - started < 1.3
            started = time.monotonic()
            await cache.async_set_cache("key", {"timestamp": time.time(), "response": {"embedding": [1.]}})
            assert time.monotonic() - started < .2, "Store must not retry timed-out semantic work"
            assert await cache.async_get_cache("key"), "Exact caching remains available after semantic timeout"
        finally:
            client_request_context.reset(token)
    asyncio.run(run())


def test_local_revision_mismatch_bypasses_embedding_cache(monkeypatch):
    from gateway_hooks import GatewayPolicyHook
    from gateway_context import client_request_context
    import gateway_cache
    async def wrong_revision(base):
        return False
    monkeypatch.setattr(gateway_cache, "verify_local_revision", wrong_revision, raising=False)
    async def run():
        context = {"response_cache": {"exact": "old-model", "semantic": None}}
        token = client_request_context.set(context)
        try:
            result = await GatewayPolicyHook().async_pre_call_deployment_hook(
                {"model": "ollama/bge-m3", "api_base": "http://localhost:41434"}, "aembedding")
            assert result.get("cache", {}).get("no-cache") is True
            assert result.get("cache", {}).get("no-store") is True
        finally:
            client_request_context.reset(token)
    asyncio.run(run())


def test_embedding_batch_missing_item_is_all_miss_and_reads_share_snapshot():
    from gateway_cache import TieredResponseCache
    from gateway_context import client_request_context
    from litellm.caching.in_memory_cache import InMemoryCache
    async def run():
        l2 = InMemoryCache()
        cache = TieredResponseCache(l2)
        context = {}
        token = client_request_context.set(context)
        def fresh():
            context["response_cache"] = {"exact": "batch", "semantic": None, "embedding_count": 2}
        records = [(str(i), {"timestamp": time.time(), "response": {"embedding": [float(i)]}}) for i in range(2)]
        try:
            fresh()
            await cache.async_set_cache_pipeline(records)
            assert len(l2.cache_dict) == 1, "Embedding batches must be published atomically"
            fresh()
            assert await cache.async_get_cache("0") == records[0][1]
            cache.memory.flush_cache()
            l2.flush_cache()
            assert await cache.async_get_cache("1") == records[1][1], "Use the same batch snapshot despite eviction"
            fresh()
            assert await cache.async_get_cache("0") is None
            await cache.async_set_cache_pipeline(records)
            stored = next(iter(l2.cache_dict.values()))
            stored["response"]["embedding_batch"].pop()
            cache.memory.flush_cache()
            fresh()
            assert await asyncio.gather(cache.async_get_cache("0"), cache.async_get_cache("1")) == [None, None]
            # A partially produced native pipeline must never replace a full batch.
            l2.flush_cache()
            await cache.async_set_cache_pipeline(records[:1])
            assert not l2.cache_dict
        finally:
            client_request_context.reset(token)
    asyncio.run(run())


def test_semantic_index_transient_failure_backs_off_then_recovers_once(monkeypatch):
    import gateway_cache
    import httpx
    from gateway_context import client_request_context
    clock = [100.]
    monkeypatch.setattr(gateway_cache, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    attempts = []
    ready = object()
    def build():
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("temporary Redis outage")
        time.sleep(.03)
        return ready
    async def revision(base):
        return True
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"embeddings": [[.125] * 1024]}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    monkeypatch.setattr(gateway_cache, "verify_local_revision", revision)
    async def run():
        cache = gateway_cache.LocalSemanticCache("redis://localhost:6379/0", "http://localhost:41434")
        monkeypatch.setattr(cache, "_build_llmcache", build)
        async def lookup():
            token = client_request_context.set({"response_cache": {}})
            try:
                return await cache._get_async_embedding("What is caching?")
            finally:
                client_request_context.reset(token)
        with pytest.raises(ConnectionError):
            await lookup()
        for _ in range(3):
            with pytest.raises(ConnectionError):
                await lookup()
        assert len(attempts) == 1, "Outage requests must respect backoff"
        clock[0] += 5
        results = await asyncio.gather(lookup(), lookup())
        assert results == [[.125] * 1024] * 2
        assert cache._llmcache is ready and len(attempts) == 2, "Only one concurrent recovery build"
    asyncio.run(run())
