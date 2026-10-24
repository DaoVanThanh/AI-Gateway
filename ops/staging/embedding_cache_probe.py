"""Official native SDK + priced local HTTP mock; disposable memory, no paid calls."""
import asyncio
import json
import sys

sys.path.insert(0, "/gateway")
import litellm
from litellm.caching.caching import Cache
from litellm.caching.in_memory_cache import InMemoryCache
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from gateway_cache import TieredResponseCache, prepare_cache, deployment_cache_scope
from gateway_context import client_request_context
from gateway_hooks import GatewayPolicyHook


class Costs(CustomLogger):
    def __init__(self):
        self.events = []

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self.events.append({"cache_hit": kwargs.get("cache_hit"), "cost": kwargs.get("response_cost"),
                            "tokens": response_obj.usage.total_tokens})


async def main():
    events = Costs()
    litellm.callbacks = [events]
    litellm.cache = Cache(type="local", supported_call_types=["aembedding"])
    l2 = InMemoryCache()
    adapter = TieredResponseCache(l2)
    litellm.cache.cache = adapter
    auth = UserAPIKeyAuth(api_key="local-probe", team_id="probe", team_metadata={"cache_mode": "exact"})
    hook = GatewayPolicyHook()

    async def call(inputs):
        data = {"model": "openai/text-embedding-3-small", "input": inputs, "dimensions": 1024}
        context = {"original_request_hash": "probe-" + str(len(inputs)), "auth": auth, "hook": hook}
        prepare_cache(context, auth, data, "aembedding")
        kwargs = {**data, "api_base": "http://mock-provider:8080/v1", "api_key": "local-mock-only",
                  "input_cost_per_token": .001, "output_cost_per_token": 0}
        deployment_cache_scope(context, kwargs)
        token = client_request_context.set(context)
        before = len(events.events)
        try:
            response = await litellm.aembedding(**kwargs)
            hidden = response._hidden_params
            headers = ProxyBaseLLMRequestProcessing.get_custom_headers(
                user_api_key_dict=auth, response_cost=hidden.get("response_cost"), hidden_params=hidden)
            headers.update(await hook.async_post_call_response_headers_hook(data, auth, response))
            for _ in range(100):
                if len(events.events) > before and l2.cache_dict:
                    break
                await asyncio.sleep(.02)
            assert len(events.events) == before + 1, events.events
            return response, headers, events.events[-1]
        finally:
            client_request_context.reset(token)

    async def scenario(inputs):
        first, _, first_cost = await call(inputs)
        full, full_headers, full_cost = await call(inputs)
        assert full.model_dump()["data"] == first.model_dump()["data"] and full.usage == first.usage
        assert float(full_headers["x-litellm-response-cost"]) == full_cost["cost"] == 0
        assert first_cost["cost"] == .001 * len(inputs)
        # Old adapter stores individual keys; new adapter stores one native-record list.
        key, value = next(iter(l2.cache_dict.items()))
        if "embedding_batch" in value["response"]:
            value["response"]["embedding_batch"].pop()
        else:
            l2.delete_cache(key)
        adapter.memory.flush_cache()
        fresh, fresh_headers, fresh_cost = await call(inputs)
        summary = {"inputs": len(inputs), "initial_cost": first_cost["cost"], "full_cost": full_cost["cost"],
                   "incomplete_cost": fresh_cost["cost"], "incomplete_header": fresh_headers,
                   "usage": fresh.usage.total_tokens, "indices": [item["index"] for item in fresh.data]}
        print(json.dumps(summary), flush=True)
        assert fresh_headers["x-gateway-cache"] == "miss", summary
        assert float(fresh_headers["x-litellm-response-cost"]) == fresh_cost["cost"] == first_cost["cost"], summary
        assert fresh.model_dump()["data"] == first.model_dump()["data"] and fresh.usage == first.usage
        again, headers, cost = await call(inputs)
        assert headers["x-gateway-cache"] == "l1" and float(headers["x-litellm-response-cost"]) == cost["cost"] == 0
        assert again.model_dump()["data"] == first.model_dump()["data"] and again.usage == first.usage
        assert [item["index"] for item in again.data] == list(range(len(inputs)))
        assert all(len(item["embedding"]) == 1024 and set(item["embedding"]) == {.125} for item in again.data)

    await scenario(["first", "second"])
    adapter.memory.flush_cache()
    l2.flush_cache()
    await scenario(["duplicate", "other", "duplicate"])
    print("PASS native embedding whole-batch cost, incomplete eviction, duplicate indices, vectors and usage")


asyncio.run(main())
