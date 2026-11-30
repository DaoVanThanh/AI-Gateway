"""Trusted enforcement through LiteLLM's registered callback dispatcher."""
import asyncio
import copy
import json
from contextlib import asynccontextmanager

import httpx
import pytest


def auth(policy="standard"):
    from litellm.proxy._types import UserAPIKeyAuth
    return UserAPIKeyAuth(team_id="team-a", user_id="service-a", end_user_id="customer-a",
                          team_metadata={"guardrail_policy": policy, "cache_mode": "exact"})


# Whole strings the real analyzer tags PERSON 0.85 although they are protocol keys or provider-assigned ids (measured on
# the staged analyzer: `logprobs`, `token`, and real-shaped Anthropic message and tool_use ids).
PERSON_FALSE_POSITIVES = {"logprobs", "token", "msg_01bX9yH1AVCw16b6OVNSCjLc", "toolu_01VM8dpUSjZ4rV5XuR92LfV4"}

# Every entity list the hook asked the analyzer for during one `runtime`, in order.
ANALYZE_ENTITIES = []


class ProviderStream:
    """What LiteLLM's CustomStreamWrapper looks like to the hook: an async iterator that also records the finish reason
    the provider itself sent (None when the provider ended the stream without one)."""
    def __init__(self, generator, finish_reason="stop"):
        self.generator, self.received_finish_reason = generator, finish_reason

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.generator.__anext__()

    async def aclose(self):
        await self.generator.aclose()


@asynccontextmanager
async def runtime(monkeypatch):
    """Only external Presidio HTTP is a fixture; native guardrail/dispatcher run."""
    import re
    from aiohttp import web
    import litellm
    from litellm.caching.caching import DualCache
    from litellm.proxy.utils import ProxyLogging
    from gateway_hooks import GatewayPolicyHook

    async def analyze(request):
        data = await request.json()
        text = data["text"]
        ANALYZE_ENTITIES.append(data.get("entities"))
        found = [{"entity_type": "EMAIL_ADDRESS", "start": m.start(), "end": m.end(), "score": 1.0}
                 for m in re.finditer(r"[\w.]+@[\w.]+\.com", text)]
        for entity, pattern in (("CREDIT_CARD", r"\b\d{4}(?: ?\d{4}){3}\b"), ("IBAN_CODE", r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"),
                                ("VN_CCCD", r"\b\d{12}\b")):
            found += [{"entity_type": entity, "start": m.start(), "end": m.end(), "score": 1.0} for m in re.finditer(pattern, text)]
        if text in PERSON_FALSE_POSITIVES:
            found.append({"entity_type": "PERSON", "start": 0, "end": len(text), "score": .85})
        return web.json_response(found)

    async def anonymize(request):
        data = await request.json()
        text = data["text"]
        for item in sorted(data["analyzer_results"], key=lambda x: x["start"], reverse=True):
            text = text[:item["start"]] + f"<{item['entity_type']}>" + text[item["end"]:]
        return web.json_response({"text": text, "items": []})

    service = web.Application()
    service.router.add_post("/analyze", analyze)
    service.router.add_post("/anonymize", anonymize)
    runner = web.AppRunner(service)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    monkeypatch.setenv("PRESIDIO_ANALYZER_API_BASE", base)
    monkeypatch.setenv("PRESIDIO_ANONYMIZER_API_BASE", base)
    ANALYZE_ENTITIES.clear()
    hook = GatewayPolicyHook()
    monkeypatch.setattr(litellm, "callbacks", [hook])
    proxy = ProxyLogging(user_api_key_cache=DualCache())
    try:
        yield proxy, hook
    finally:
        if hook._scanners:
            pii = hook._scanners[0]
            if pii._http_session:
                await pii._http_session.close()
        await runner.cleanup()


def test_native_registered_hook_masks_tools_and_ignores_client_policy(monkeypatch):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            data = {"model": "worker", "messages": [
                {"role": "assistant", "content": None, "tool_calls": [{"id": "call-1", "type": "function",
                    "function": {"name": "lookup", "arguments": '{"email":"a@example.com"}'}}]},
                {"role": "tool", "tool_call_id": "call-1", "content": "b@example.com"}]}
            result = await proxy.pre_call_hook(auth(), data, "acompletion", guardrails_only=True)
            assert result["messages"][0]["content"] is None
            assert json.loads(result["messages"][0]["tool_calls"][0]["function"]["arguments"]) == {"email": "<EMAIL_ADDRESS>"}
            assert result["messages"][1]["content"] == "<EMAIL_ADDRESS>"
            assert result["user"] == "customer-a"
    asyncio.run(run())


@pytest.mark.parametrize("field", ["text", "output_config", "stop", "suffix"])
def test_native_protocol_option_text_is_masked(monkeypatch, field):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            value = {"format": {"type": "json_schema", "description": "a@example.com"}} if field in {"text", "output_config"} else "a@example.com"
            data = {"model": "worker", "input": "safe", field: value}
            result = await proxy.pre_call_hook(auth(), data, "aresponses", guardrails_only=True)
            assert "a@example.com" not in json.dumps(result[field])
    asyncio.run(run())


def test_native_json_schema_keeps_description_and_name_policy(monkeypatch):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            data = {"model": "worker", "messages": [{"role": "user", "content": "safe"}],
                    "response_format": {"type": "json_schema", "json_schema": {
                        "name": "answer", "description": "a@example.com", "schema": {"type": "object"}}}}
            result = await proxy.pre_call_hook(auth(), data, "acompletion", guardrails_only=True)
            assert result["response_format"]["json_schema"]["description"] == "<EMAIL_ADDRESS>"
            data["response_format"]["json_schema"]["name"] = "a@example.com"
            with pytest.raises(HTTPException) as rejected:
                await proxy.pre_call_hook(auth(), data, "acompletion", guardrails_only=True)
            assert rejected.value.status_code == 400
    asyncio.run(run())


def test_limits_timeout_disconnect_and_service_failure_are_closed(monkeypatch):
    from fastapi import HTTPException
    from litellm.types.utils import ModelResponseStream
    import gateway_hooks
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            for mode in ("limit", "timeout", "cancel", "service"):
                closed = asyncio.Event()
                started = asyncio.Event()
                async def upstream():
                    try:
                        started.set()
                        yield ModelResponseStream(model="fixture", choices=[{"index": 0, "delta": {"content": "safe"}, "finish_reason": "stop"}])
                        if mode in {"timeout", "cancel"}:
                            await asyncio.Event().wait()
                    finally:
                        closed.set()
                monkeypatch.setattr(gateway_hooks, "STRICT_MAX_BYTES", 1 if mode == "limit" else 2 * 1024 * 1024)
                monkeypatch.setattr(gateway_hooks, "STRICT_TIMEOUT_SECONDS", .03 if mode == "timeout" else 120)
                if mode == "service":
                    hook.scanners()[0].presidio_analyzer_api_base = "http://127.0.0.1:1/"
                seen = []
                async def consume():
                    async for chunk in proxy.async_post_call_streaming_iterator_hook(ProviderStream(upstream()), auth("strict"), {}):
                        seen.append(chunk)
                task = asyncio.create_task(consume())
                await started.wait()
                if mode == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    with pytest.raises(HTTPException):
                        await task
                assert seen == [] and closed.is_set()
    asyncio.run(run())


@pytest.mark.parametrize("text", ["password=correct-horse-battery", "sk-abcdefghijklmnopqrstuvwxyz012345", "-----BEGIN PRIVATE KEY-----", '{"api_key":"abcdefghijklmno012345"}'])
def test_native_content_filter_blocks_credentials(monkeypatch, text):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException) as exc:
                await proxy.pre_call_hook(auth(), {"model": "worker", "messages": [{"role": "user", "content": text}]}, "acompletion")
            assert exc.value.status_code == 400
            assert text not in str(exc.value)
    asyncio.run(run())


@pytest.mark.parametrize("cached", [False, True])
def test_native_http_chat_uses_configured_hook_and_preserves_trusted_destination(monkeypatch, cached):
    import litellm
    from aiohttp import web
    from gateway_app import app, native_app
    from litellm.proxy import proxy_server
    from litellm.proxy.types_utils.utils import get_instance_fn
    from pathlib import Path
    import yaml
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            from litellm.caching.caching import Cache
            monkeypatch.setattr(litellm, "cache", Cache(type="local") if cached else None)
            alias = "router" if cached else "worker"
            observed = []
            async def provider(request):
                body = await request.json()
                observed.append(body)
                return web.json_response({"id": "fixture", "object": "chat.completion", "created": 1,
                    "model": body["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": "reply a@example.com"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
            service = web.Application()
            service.router.add_post("/v1/chat/completions", provider)
            runner = web.AppRunner(service)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1"
            router = litellm.Router(model_list=[{"model_name": alias, "litellm_params": {
                "model": "openai/trusted-fixture", "api_base": base, "api_key": "fixture-only",
                "input_cost_per_token": 1e-7, "output_cost_per_token": 5e-7}}], num_retries=0, cache_responses=cached)
            # Exercise native config's callback import contract, not direct custom calls.
            import gateway_hooks
            monkeypatch.setattr(gateway_hooks, "proxy_handler_instance", hook)
            config_path = Path(__file__).resolve().parents[1] / "src/config.yaml"
            config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            loaded = get_instance_fn(config["litellm_settings"]["callbacks"][0], str(config_path))
            monkeypatch.setattr(litellm, "callbacks", [loaded])
            monkeypatch.setattr(proxy_server, "llm_router", router)
            monkeypatch.setattr(proxy_server, "llm_model_list", router.model_list)
            monkeypatch.setattr(proxy_server, "proxy_logging_obj", proxy)
            native_app.dependency_overrides[proxy_server.user_api_key_auth] = lambda: auth("strict")
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                    payload = {"model": alias, "messages": [{"role": "user", "content": "a@example.com"}]}
                    response = await client.post("/v1/chat/completions", json=payload)
                    assert response.status_code == 200, response.text
                    assert response.json()["choices"][0]["message"]["content"] == "reply <EMAIL_ADDRESS>"
                    assert observed[0]["model"] == "trusted-fixture"
                    assert observed[0]["messages"][0]["content"] == "<EMAIL_ADDRESS>"
                    if cached:
                        response = await client.post("/v1/chat/completions", json=payload)
                        assert response.status_code == 200
                        assert response.json()["choices"][0]["message"]["content"] == "reply <EMAIL_ADDRESS>"
                        assert len(observed) == 1, "Second response must be a real native cache hit"
                    for bypass in ({"api_base": "https://attacker.invalid"}, {"extra_body": {"model": "other"}}):
                        response = await client.post("/v1/chat/completions", json={"model": "worker", "messages": [{"role": "user", "content": "hi"}], **bypass})
                        assert response.status_code == 400
                    assert len(observed) == 1
            finally:
                native_app.dependency_overrides.clear()
                await runner.cleanup()
    asyncio.run(run())


@pytest.mark.parametrize("model,blocked", [("embedding", True), ("embedding-google", True),
                                           ("embedding-nvidia", True), ("embed.default", False)])
def test_cloud_embedding_pii_rejected_local_unchanged(monkeypatch, model, blocked):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            data = {"model": model, "input": ["a@example.com"], "dimensions": 1024}
            if blocked:
                with pytest.raises(HTTPException) as exc:
                    await proxy.pre_call_hook(auth(), data, "aembedding")
                assert exc.value.status_code == 400
            else:
                result = await proxy.pre_call_hook(auth(), data, "aembedding")
                assert result["input"] == ["a@example.com"] and result["dimensions"] == 1024
    asyncio.run(run())


def test_strict_stream_masks_across_chunks_before_first_emit(monkeypatch):
    from litellm.types.utils import ModelResponseStream
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            ended = False
            async def upstream():
                nonlocal ended
                for text in ["a@", "example.com"]:
                    yield ModelResponseStream(model="fixture", choices=[{"index": 0, "delta": {"content": text}, "finish_reason": "stop" if text == "example.com" else None}])
                ended = True
            stream = proxy.async_post_call_streaming_iterator_hook(ProviderStream(upstream()), auth("strict"), {"model": "worker"})
            chunks = []
            async for chunk in stream:
                assert ended, "strict emitted content before complete scan"
                chunks.append(chunk)
            assert "a@example.com" not in str(chunks)
            assert chunks[0].choices[0].delta.content == "<EMAIL_ADDRESS>"
    asyncio.run(run())


def test_strict_failure_and_unknown_events_emit_nothing(monkeypatch):
    from fastapi import HTTPException
    from litellm.types.utils import ModelResponseStream
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            for fail in (True, False):
                closed = False
                async def upstream():
                    nonlocal closed
                    try:
                        yield ModelResponseStream(model="fixture", choices=[{"index": 0, "delta": {"content": "private"}}])
                        if fail:
                            raise RuntimeError("provider includes sensitive body")
                        yield {"unknown": "unscannable"}
                    finally:
                        closed = True
                seen = []
                with pytest.raises(HTTPException):
                    async for chunk in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {}):
                        seen.append(chunk)
                assert seen == [] and closed
    asyncio.run(run())


@pytest.mark.parametrize("field", ["api_base", "api_key", "custom_llm_provider", "deployment", "fallbacks",
    "num_retries", "cache", "guardrails", "metadata", "litellm_metadata", "model_info"])
def test_asgi_boundary_rejects_control_overrides(monkeypatch, field):
    from gateway_app import GatewayBoundary
    async def native(scope, receive, send):
        raise AssertionError("client override reached native app")
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            for extra in (False, True):
                body = {"model": "worker", "messages": [{"role": "user", "content": "hi"}]}
                body.update({"extra_body": {field: "override"}} if extra else {field: "override"})
                response = await client.post("/v1/chat/completions", json=body)
                assert response.status_code == 400
    asyncio.run(run())


def test_caller_user_is_scoped_statistics_not_quota_identity(monkeypatch):
    from gateway_app import GatewayBoundary
    from litellm.proxy.spend_tracking.spend_tracking_utils import _get_spend_logs_metadata
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            records = []
            async def native(scope, receive, send):
                body = json.loads((await receive())["body"])
                assert "user" not in body, "caller can select an identity before native auth"
                data = await proxy.pre_call_hook(auth(), body, "acompletion")
                assert data["user"] == "customer-a"
                records.append(_get_spend_logs_metadata(data["metadata"])["spend_logs_metadata"])
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"{}"})
            monkeypatch.setenv("LITELLM_SALT_KEY", "local-test-only")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
                for label in ("a@example.com", "b@example.com", "a@example.com"):
                    r = await client.post("/v1/chat/completions", json={"model": "worker", "user": label, "messages": [{"role": "user", "content": "hello"}]})
                    assert r.status_code == 200
            assert records[0]["client_user_hash"] == records[2]["client_user_hash"]
            assert records[0]["client_user_hash"] != records[1]["client_user_hash"]
            assert "example.com" not in str(records)
    asyncio.run(run())


def test_rerank_text_shapes_are_guarded(monkeypatch):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            result = await proxy.pre_call_hook(auth(), {"model": "reranker", "query": "a@example.com", "documents": ["b@example.com", {"text": "c@example.com"}]}, "arerank")
            assert result["query"] == "<EMAIL_ADDRESS>"
            assert result["documents"] == ["<EMAIL_ADDRESS>", {"text": "<EMAIL_ADDRESS>"}]
    asyncio.run(run())


def test_boundary_rejects_unknown_controls_and_uninspectable_routes():
    from gateway_app import GatewayBoundary
    async def native(scope, receive, send):
        raise AssertionError("unreviewed request reached native runtime")
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            for extra in ({"litellm_call_id": "override"}, {"use_litellm_proxy": True}, {"model_config": {"api_base": "https://attacker.invalid"}}):
                r = await client.post("/v1/chat/completions", json={"model": "worker", "messages": [], **extra})
                assert r.status_code == 400
            for path in ("/v1/files", "/v1/batches", "/v1/realtime", "/openai/v1/chat/completions"):
                r = await client.post(path, json={"model": "worker"})
                assert r.status_code == 403
    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["responses", "anthropic"])
def test_strict_native_protocol_events_mask_fragmented_text_and_tools(monkeypatch, protocol):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            if protocol == "responses":
                events = [
                    {"type": "response.output_text.delta", "item_id": "message-1", "output_index": 0, "content_index": 0, "delta": "a@"},
                    {"type": "response.output_text.delta", "item_id": "message-1", "output_index": 0, "content_index": 0, "delta": "example.com"},
                    {"type": "response.function_call_arguments.delta", "item_id": "call-1", "output_index": 1, "delta": '{"email":"b@'},
                    {"type": "response.function_call_arguments.delta", "item_id": "call-1", "output_index": 1, "delta": 'example.com"}'},
                    {"type": "response.completed", "response": {"output": []}},
                ]
            else:
                events = [
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "a@"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "example.com"}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"email":"b@'}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": 'example.com"}'}},
                    {"type": "message_stop"},
                ]
                events = [(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n").encode() for event in events]
            finished = False
            async def upstream():
                nonlocal finished
                for event in events:
                    yield event
                finished = True
            result = []
            async for event in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {}):
                assert finished
                result.append(event)
            if protocol == "anthropic":
                result = [json.loads(event.decode().split("data: ", 1)[1]) for event in result]
            texts = [event["delta"] if isinstance(event.get("delta"), str) else event.get("delta", {}).get("text", "") for event in result]
            assert "<EMAIL_ADDRESS>" in "".join(texts)
            assert "example.com" not in str(result)
            arguments = "".join(event["delta"] for event in result if event["type"] == "response.function_call_arguments.delta") if protocol == "responses" else "".join(event.get("delta", {}).get("partial_json", "") for event in result)
            assert json.loads(arguments) == {"email": "<EMAIL_ADDRESS>"}
    asyncio.run(run())


def test_tool_numeric_payment_is_blocked_and_safe_numeric_preserved(monkeypatch):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            # Native Presidio analyzer HTTP boundary: add a payment detection.
            pii = hook.scanners()[0]
            original = pii.analyze_text
            async def analyze(text, **kwargs):
                if "4111111111111111" in text:
                    return [{"entity_type": "CREDIT_CARD", "start": 0, "end": len(text), "score": 1}]
                return await original(text=text, **kwargs)
            monkeypatch.setattr(pii, "analyze_text", analyze)
            def body(value):
                return {"model": "worker", "messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "pay", "arguments": json.dumps({"value": value})}}]}]}
            with pytest.raises(HTTPException) as exc:
                await proxy.pre_call_hook(auth(), body(4111111111111111), "acompletion")
            assert exc.value.status_code == 400
            safe = await proxy.pre_call_hook(auth(), body(42), "acompletion")
            assert json.loads(safe["messages"][0]["tool_calls"][0]["function"]["arguments"])["value"] == 42
    asyncio.run(run())


def test_native_rerank_http_output_cannot_bypass_policy(monkeypatch):
    import litellm
    from gateway_app import app, native_app
    from litellm.proxy import proxy_server
    from litellm.types.rerank import RerankResponse
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            router = litellm.Router(model_list=[{"model_name": "reranker", "litellm_params": {"model": "cohere/rerank-v3.5", "api_key": "fixture"}}], num_retries=0)
            async def provider(**kwargs):
                assert kwargs["query"] == "<EMAIL_ADDRESS>"
                return RerankResponse(id="r1", results=[{"index": 0, "relevance_score": .9, "document": {"text": "new@example.com"}}])
            monkeypatch.setattr(router, "arerank", provider)
            monkeypatch.setattr(proxy_server, "llm_router", router)
            monkeypatch.setattr(proxy_server, "llm_model_list", router.model_list)
            monkeypatch.setattr(proxy_server, "proxy_logging_obj", proxy)
            native_app.dependency_overrides[proxy_server.user_api_key_auth] = lambda: auth("strict")
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                    response = await client.post("/v1/rerank", json={"model": "reranker", "query": "a@example.com", "documents": ["safe text"]})
                    assert response.status_code == 200, response.text
                    assert response.json()["results"][0]["document"]["text"] == "<EMAIL_ADDRESS>"
            finally:
                native_app.dependency_overrides.clear()
    asyncio.run(run())


def test_native_anthropic_dict_response_is_masked(monkeypatch):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            result = await proxy.post_call_success_hook(data={"model": "claude"}, user_api_key_dict=auth("strict"), response={
                "id": "msg1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "a@example.com"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1}})
            assert result["content"][0]["text"] == "<EMAIL_ADDRESS>"
    asyncio.run(run())


def test_output_masking_preserves_native_cost_and_route_metadata(monkeypatch):
    from litellm import ModelResponse
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            response = ModelResponse(choices=[{"message": {"role": "assistant", "content": "a@example.com"}}])
            response._hidden_params.update(model_id="deployment-a", response_cost=.004, cache_key="exact-a")
            result = await proxy.post_call_success_hook(data={}, user_api_key_dict=auth(), response=response)
            assert result._hidden_params["model_id"] == "deployment-a"
            assert result._hidden_params["response_cost"] == .004
            assert result._hidden_params["cache_key"] == "exact-a"
    asyncio.run(run())


def test_standard_stream_emits_after_input_scan_without_output_buffering(monkeypatch):
    from litellm.types.utils import ModelResponseStream
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            data = await proxy.pre_call_hook(auth(), {"model": "worker", "messages": [{"role": "user", "content": "a@example.com"}]}, "acompletion")
            assert data["messages"][0]["content"] == "<EMAIL_ADDRESS>"
            ended = False
            async def upstream():
                nonlocal ended
                yield ModelResponseStream(model="fixture", choices=[{"index": 0, "delta": {"content": "safe"}}])
                ended = True
            stream = proxy.async_post_call_streaming_iterator_hook(upstream(), auth(), data)
            assert (await anext(stream)).choices[0].delta.content == "safe"
            assert not ended
            await stream.aclose()
    asyncio.run(run())


def test_configured_native_quota_failure_does_not_fall_back_to_local(monkeypatch):
    import yaml
    from pathlib import Path
    from litellm.proxy import proxy_server
    from litellm.proxy.hooks.parallel_request_limiter_v3 import RateLimitUnverifiableError
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            config = yaml.safe_load((Path(__file__).resolve().parents[1] / "src/config.yaml").read_text(encoding="utf-8"))
            monkeypatch.setattr(proxy_server, "general_settings", config["general_settings"])
            proxy._add_proxy_hooks()
            limiter = proxy.get_proxy_hook("parallel_request_limiter")
            async def broken_redis(*args, **kwargs):
                raise ConnectionError("fixture shared quota unavailable")
            monkeypatch.setattr(limiter, "batch_counter_read_script", broken_redis)
            with pytest.raises(RateLimitUnverifiableError):
                await limiter._read_counter_values_without_incrementing(["fixture-key"], None)
    asyncio.run(run())


@pytest.mark.parametrize("data", [
    {"prompt": [123, 456]},
    {"messages": [{"role": "user", "content": [123, 456]}]},
    {"messages": [{"role": "user", "name": "a@example.com", "content": "hello"}]},
    {"input": [{"type": "item_reference", "id": "uninspectable-context"}]},
    {"input": [{"type": "reasoning", "encrypted_content": "opaque-ciphertext"}]},
    {"tools": [{"type": "web_search"}], "input": "hello"},
    {"logprobs": True, "messages": [{"role": "user", "content": "hello"}]},
])
def test_uninspectable_content_and_protocol_pii_cannot_reach_provider(monkeypatch, data):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException) as exc:
                await proxy.pre_call_hook(auth(), {"model": "worker", **data}, "acompletion")
            assert exc.value.status_code == 400
    asyncio.run(run())


@pytest.mark.parametrize("value", [[123, 456], [[123, 456]], {"text": "hello"}])
def test_cloud_embedding_token_arrays_reject_but_local_input_is_unchanged(monkeypatch, value):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException):
                await proxy.pre_call_hook(auth(), {"model": "embedding", "input": value}, "aembedding")
            result = await proxy.pre_call_hook(auth(), {"model": "embed.default", "input": value}, "aembedding")
            assert result["input"] == value
    asyncio.run(run())


def test_strict_clean_eof_without_finish_reason_emits_nothing(monkeypatch):
    from fastapi import HTTPException
    from litellm.types.utils import ModelResponseStream
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def truncated():
                yield ModelResponseStream(model="fixture", choices=[{"index": 0, "delta": {"content": "partial answer"}}])
            seen = []
            with pytest.raises(HTTPException):
                async for c in proxy.async_post_call_streaming_iterator_hook(truncated(), auth("strict"), {}):
                    seen.append(c)
            assert seen == []
    asyncio.run(run())


def test_native_text_completion_stream_masks_joined_text(monkeypatch):
    from litellm.types.utils import TextCompletionResponse
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            ended = False
            async def upstream():
                nonlocal ended
                for text in ("a@", "example.com"):
                    yield TextCompletionResponse(model="fixture", choices=[{"index": 0, "text": text,
                        "finish_reason": "stop" if text == "example.com" else None}])
                ended = True
            chunks = []
            async for chunk in proxy.async_post_call_streaming_iterator_hook(ProviderStream(upstream()), auth("strict"), {}):
                assert ended
                chunks.append(chunk)
            assert "".join(c.choices[0].text for c in chunks) == "<EMAIL_ADDRESS>"
            assert chunks[-1].choices[0].finish_reason == "stop"
    asyncio.run(run())


@pytest.mark.parametrize("disconnect", [True, False])
def test_asgi_disconnect_and_total_deadline_cancel_native_request(monkeypatch, disconnect):
    import gateway_app
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    async def run():
        started, closed = asyncio.Event(), asyncio.Event()
        async def native(scope, receive, send):
            await receive()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        first = True
        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b'{"model":"worker","messages":[]}', "more_body": False}
            await started.wait()
            if disconnect:
                return {"type": "http.disconnect"}
            await asyncio.Event().wait()
        sent = []
        async def send(event):
            sent.append(event)
        monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", .03, raising=False)
        task = asyncio.create_task(gateway_app.GatewayBoundary(native)({"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}, receive, send))
        try:
            await asyncio.wait_for(asyncio.shield(task), .3)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pytest.fail("ASGI boundary did not cancel the native request")
        assert closed.is_set()
        assert emitted[-1]["status"] == (499 if disconnect else 504)
        assert emitted[-1]["outcome"] == "failure"
        if disconnect:
            assert sent == []
        else:
            assert [event["status"] for event in sent if event["type"] == "http.response.start"] == [504]
            assert len([event for event in sent if event["type"] == "http.response.body" and not event.get("more_body")]) == 1
            assert sent[-1]["type"] == "http.response.body" and not sent[-1].get("more_body")
    asyncio.run(run())


def test_asgi_timeout_after_response_start_terminates_stream_once(monkeypatch):
    import gateway_app
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    async def run():
        closed = asyncio.Event()
        async def native(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        first = True
        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b'{"model":"worker","messages":[]}', "more_body": False}
            await asyncio.Event().wait()
        sent = []
        async def send(event):
            sent.append(event)
        monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", .03)
        await asyncio.wait_for(gateway_app.GatewayBoundary(native)(
            {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}, receive, send), .3)
        assert closed.is_set()
        assert [event["status"] for event in sent if event["type"] == "http.response.start"] == [200]
        assert len(sent) == 2 and sent[-1]["type"] == "http.response.body" and not sent[-1].get("more_body")
        assert b"timed out" in sent[-1]["body"]
        assert emitted[-1]["status"] == 504 and emitted[-1]["outcome"] == "failure"
    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 404])
def test_boundary_keeps_delivered_status_when_native_work_outlives_the_response(monkeypatch, status):
    """Servers answer a pending receive() with http.disconnect as soon as the response
    is complete, so native tail work must not turn a delivered reply into a 499."""
    import gateway_app
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    async def native(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b'{}'})
        await asyncio.sleep(.001)  # background task / middleware tail
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app.GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.post("/v1/chat/completions", json={"model": "worker", "messages": []})
        assert response.status_code == status
        assert emitted[-1]["status"] == status
        assert emitted[-1]["outcome"] == ("failure" if status >= 400 else "success")
    asyncio.run(run())


@pytest.mark.parametrize("status", [400, 502])
def test_boundary_rerank_rejection_is_the_reported_outcome(monkeypatch, status):
    import gateway_app
    from gateway_hooks import client_request_context
    from fastapi import HTTPException
    from types import SimpleNamespace
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    async def reject(*args):
        raise HTTPException(status, "private-provider-detail")
    async def native(scope, receive, send):
        await receive()
        client_request_context.get().update(hook=SimpleNamespace(async_post_call_success_hook=reject), auth=auth())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"results":[]}'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app.GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.post("/v1/rerank", json={"model": "reranker", "query": "safe", "documents": []})
        assert response.status_code == status
        assert emitted[-1]["status"] == status and emitted[-1]["outcome"] == "failure"
    asyncio.run(run())


@pytest.mark.parametrize("blocked", [True, False])
def test_post_header_native_stream_guardrail_error_is_reported(monkeypatch, blocked):
    import gateway_app
    from fastapi import HTTPException
    from litellm.types.utils import ModelResponseStream
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    async def run():
        async with runtime(monkeypatch) as (_, hook):
            # Native Presidio analyzer HTTP boundary: add a payment detection.
            pii = hook.scanners()[0]
            original = pii.analyze_text
            async def analyze(text, **kwargs):
                if "4111111111111111" in text:
                    return [{"entity_type": "CREDIT_CARD", "start": 0, "end": len(text), "score": 1}]
                return await original(text=text, **kwargs)
            monkeypatch.setattr(pii, "analyze_text", analyze)
            async def upstream():
                if not blocked:
                    raise RuntimeError("private-stream-error")
                yield ModelResponseStream(model="fixture", choices=[{"index": 0,
                    "delta": {"content": "4111111111111111"}, "finish_reason": "stop"}])
            async def native(scope, receive, send):
                await receive()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                try:
                    async for _ in hook.async_post_call_streaming_iterator_hook(auth("strict"), ProviderStream(upstream()), {"model": "worker"}):
                        pytest.fail("Rejected stream content escaped")
                except HTTPException:
                    # Native streaming handlers may consume errors into SSE after headers.
                    await send({"type": "http.response.body", "body": b'data: {"error":"rejected"}\n\n'})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app.GatewayBoundary(native)), base_url="http://local") as client:
                response = await client.post("/v1/chat/completions", json={"model": "worker", "messages": [], "stream": True})
                assert response.status_code == 200 and "error" in response.text
                assert "4111111111111111" not in response.text
            request = [e for e in emitted if e["kind"] == "request"][-1]
            assert request["status"] == (400 if blocked else 502) and request["outcome"] == "failure"
    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
def test_asgi_stalled_body_is_cancelled_at_admission_deadline(monkeypatch, partial):
    import gateway_app
    async def run():
        closed = asyncio.Event()
        async def native(scope, receive, send):
            pytest.fail("Incomplete body reached native app")
        first = True
        async def receive():
            nonlocal first
            if partial and first:
                first = False
                return {"type": "http.request", "body": b'{"model":', "more_body": True}
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        sent = []
        async def send(event):
            sent.append(event)
        monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", .03)
        try:
            await asyncio.wait_for(gateway_app.GatewayBoundary(native)(
                {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}, receive, send), .3)
        except TimeoutError:
            pytest.fail("Body admission exceeded the total deadline")
        assert closed.is_set()
        assert [event["status"] for event in sent if event["type"] == "http.response.start"] == [504]
        assert len(sent) == 2 and not sent[-1].get("more_body")
    asyncio.run(run())


def test_asgi_slow_body_consumes_native_processing_budget(monkeypatch):
    import gateway_app
    from gateway_hooks import client_request_context
    async def run():
        closed = asyncio.Event()
        completed = False
        async def native(scope, receive, send):
            nonlocal completed
            await receive()
            try:
                await asyncio.sleep(.12)
                completed = True
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"{}"})
            finally:
                closed.set()
        first = True
        async def receive():
            nonlocal first
            if first:
                first = False
                await asyncio.sleep(.12)
                return {"type": "http.request", "body": b'{"model":"worker","messages":[]}', "more_body": False}
            await asyncio.Event().wait()
        sent = []
        async def send(event):
            sent.append(event)
        monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", .2)
        await asyncio.wait_for(gateway_app.GatewayBoundary(native)(
            {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}, receive, send), 1)
        assert closed.is_set() and not completed
        assert [event["status"] for event in sent if event["type"] == "http.response.start"] == [504]
        assert len(sent) == 2 and not sent[-1].get("more_body")
        assert client_request_context.get() is None
    asyncio.run(run())


# ---- response keys and provider ids are wire constants; request keys and tool-argument keys are content ----------
FLAGGED_MESSAGE_ID, FLAGGED_TOOL_ID = "msg_01bX9yH1AVCw16b6OVNSCjLc", "toolu_01VM8dpUSjZ4rV5XuR92LfV4"
WIRE_RESPONSES = {
    # Providers always send `logprobs` on legacy completions and Responses output parts, and `token` inside chat logprobs.
    # A populated one is never forwarded (test_populated_logprobs_never_reach_the_client); the key itself is wire format.
    "completions": {"id": "cmpl-1", "object": "text_completion", "choices": [{"index": 0, "text": "hello", "finish_reason": "stop",
        "logprobs": {"tokens": ["hello"], "token_logprobs": [-0.1], "top_logprobs": None, "text_offset": [0]}}]},
    "chat": {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
        "message": {"role": "assistant", "content": "hello"},
        "logprobs": {"content": [{"token": "hello", "logprob": -0.1, "bytes": [104], "top_logprobs": []}]}}]},
    "responses": {"id": "resp_1", "object": "response", "output": [{"id": "msg_1", "type": "message", "role": "assistant",
        "status": "completed", "content": [{"type": "output_text", "text": "hello", "annotations": [], "logprobs": []}]}]},
    # Provider-assigned ids that the real analyzer tags PERSON.
    "chat-tool-call": {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "tool_calls",
        "message": {"role": "assistant", "content": None, "tool_calls": [{"id": FLAGGED_TOOL_ID, "type": "function",
            "function": {"name": "lookup", "arguments": '{"city": "Hanoi"}'}}]}}]},
    "messages-tool-use": {"id": FLAGGED_MESSAGE_ID, "type": "message", "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": FLAGGED_TOOL_ID, "name": "lookup", "input": {"city": "Hanoi"}}]},
    "responses-call": {"id": "resp_1", "object": "response", "output": [{"id": FLAGGED_MESSAGE_ID, "type": "function_call",
        "call_id": FLAGGED_TOOL_ID, "name": "lookup", "arguments": '{"city": "Hanoi"}', "status": "completed"}]},
}


@pytest.mark.parametrize("name", WIRE_RESPONSES)
def test_provider_response_keys_and_ids_are_not_scanned_as_content(monkeypatch, name):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            response = copy.deepcopy(WIRE_RESPONSES[name])
            result = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response)
            fields = {"choices", "output", "content"}
            expected = copy.deepcopy(WIRE_RESPONSES[name])
            for choice in expected.get("choices", []):
                if choice.get("logprobs"):
                    choice["logprobs"] = None  # token probabilities cannot be masked, so none are forwarded
            assert {k: v for k, v in result.items() if k in fields} == {k: v for k, v in expected.items() if k in fields}
    asyncio.run(run())


def test_strict_responses_stream_keeps_logprobs_keys_and_item_ids(monkeypatch):
    events = [
        {"type": "response.created", "response": {"id": "resp_1", "object": "response", "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": {"id": FLAGGED_MESSAGE_ID, "type": "message", "role": "assistant", "content": []}},
        {"type": "response.output_text.delta", "item_id": FLAGGED_MESSAGE_ID, "output_index": 0, "content_index": 0, "delta": "hello", "logprobs": []},
        {"type": "response.completed", "response": {"id": "resp_1", "output": []}},
    ]
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def upstream():
                for event in copy.deepcopy(events):
                    yield event
            result = [e async for e in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {})]
            assert result == events, "Provider ids were masked or rejected"
    asyncio.run(run())


def test_only_a_genuine_litellm_wrapped_id_is_exempt(monkeypatch):
    """LiteLLM rewrites a Responses id as `<prefix>_` + base64 of its own payload. No scanner can read base64, so a hit on
    one is chance: it rejected about one strict /v1/responses stream in fifteen. Decoding is what vouches for it -- a value
    merely shaped like base64 stays content, or padding would smuggle any blocked value through an id field."""
    import base64
    from fastapi import HTTPException
    from gateway_hooks import litellm_wrapped_id
    genuine = "resp_" + base64.b64encode(
        b"litellm:custom_llm_provider:openai;model_id:a1b2c3d4;response_id:resp_68f0c3d2a1b4c5d6e7f8091a").decode()
    smuggled = "x_" + "A" * 128 + "sk-ant-api03-abcdefghijklmnop"
    assert litellm_wrapped_id(genuine) and not litellm_wrapped_id(smuggled)
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            # The analyzer does flag the wrapper: that is the defect, and the point of the exemption.
            pii = hook.scanners()[0]
            original = pii.analyze_text
            async def analyze(text, **kwargs):
                if genuine in text:
                    return [{"entity_type": "PERSON", "start": 0, "end": len(text), "score": 1}]
                return await original(text=text, **kwargs)
            monkeypatch.setattr(pii, "analyze_text", analyze)
            def response(rid):
                return {"id": rid, "object": "response", "output": [
                    {"id": rid, "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}]}
            result = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response(genuine))
            assert result["output"] == response(genuine)["output"], "a wrapped id must survive the scan"
            # A credential padded to the old shape must still be scanned, and the content filter blocks it.
            with pytest.raises(HTTPException) as exc:
                await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response(smuggled))
            assert exc.value.status_code == 400, "padding must not smuggle a credential through an id"
    asyncio.run(run())


def test_strict_responses_stream_keeps_provider_numbers(monkeypatch):
    """Masking a number replaces it with a string and the event stops validating. Every 10-digit `created_at` reads as
    VN_MST on the real analyzer, so every strict /v1/responses stream failed. Caller content keeps its number scan."""
    events = [
        {"type": "response.created", "response": {"id": "resp_1", "object": "response", "created_at": 1782170892,
                                                  "status": "in_progress", "output": []}},
        {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "hi"},
        {"type": "response.completed", "response": {"id": "resp_1", "created_at": 1782170892, "output": []}},
    ]
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            pii = hook.scanners()[0]
            async def analyze(text, **kwargs):  # what the real analyzer does to a 10-digit number
                return [{"entity_type": "VN_MST", "start": 0, "end": len(text), "score": 1}] if text.strip().isdigit() and len(text.strip()) == 10 else []
            monkeypatch.setattr(pii, "analyze_text", analyze)
            async def upstream():
                for event in copy.deepcopy(events):
                    yield event
            result = [e async for e in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {})]
            assert result == events, "a provider number was masked into a string, so the event no longer validates"
    asyncio.run(run())


@pytest.mark.parametrize("form", ["string", "object"])
def test_tool_argument_numbers_are_still_scanned(monkeypatch, form):
    """The number exemption is for protocol values only. Inside tool arguments a number is the model's own text, whether
    the provider sends them as a JSON string or, as some do, as an object."""
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            pii = hook.scanners()[0]
            async def analyze(text, **kwargs):
                return [{"entity_type": "VN_MST", "start": 0, "end": len(text), "score": 1}] if text.strip().isdigit() and len(text.strip()) == 10 else []
            monkeypatch.setattr(pii, "analyze_text", analyze)
            arguments = {"mst": 1782170892}
            response = {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
                    "function": {"name": "pay", "arguments": json.dumps(arguments) if form == "string" else arguments}}]}}]}
            masked = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response)
            scanned = masked["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
            scanned = json.loads(scanned) if isinstance(scanned, str) else scanned
            assert scanned["mst"] != 1782170892, "a number inside tool arguments is caller content and is scanned"
    asyncio.run(run())


@pytest.mark.parametrize("where", ["response", "request"])
def test_a_thinking_signature_is_opaque_but_readable_base64_is_still_scanned(monkeypatch, where):
    """Sonnet signs its thinking, and the signature is a base64 blob. The content filter's aws_secret_key pattern
    matches base64 by chance -- measured 28% at 150 characters and 98% at 1500 -- so a real reasoning answer was
    refused with content_blocked while the provider had already been billed. A long base64 blob is machine data,
    and no scanner here reads decoded bytes, so its shape is the whole test. The key alone exempts nothing:
    neither a value that is not base64 nor one short enough for a detector to read, which is what stops the
    exemption becoming a hole. The request side matters too: the next turn echoes it back."""
    import base64
    from fastapi import HTTPException
    signature = base64.b64encode(bytes([255, 254, 0]) * 300).decode()        # encrypted bytes: not text
    # Not base64 at all: the key alone grants nothing, the value has to prove it is not text.
    smuggled = "password=hunter2hunter2 " * 10
    short = "4111111111111111"                   # valid base64 by chance, but short enough to read: a card
    # 64 characters and valid base64, with the card readable in the blob itself: the alphabet holds every
    # digit and `/`, so passing a blob unread is not the same as passing something no detector can read.
    carded = "AAAA/" + "4111111111111111" + "/" + "A" * 42
    identified = "AAAA/" + "001234567890" + "/" + "A" * 46   # an id the policy masks rather than blocks
    async def run():
        async with runtime(monkeypatch) as (proxy, hook):
            def block(value):
                thinking = {"type": "thinking", "thinking": "weighing the options", "signature": value}
                if where == "response":
                    return {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0,
                        "finish_reason": "stop", "message": {"role": "assistant", "content": "answer",
                                                             "thinking_blocks": [thinking]}}]}
                return {"model": "worker", "messages": [{"role": "assistant", "content": [thinking]}]}
            async def send(payload):
                if where == "response":
                    return await proxy.post_call_success_hook(data={"model": "worker"},
                        user_api_key_dict=auth("strict"), response=payload)
                return await proxy.pre_call_hook(auth("strict"), payload, "acompletion")
            result = await send(block(signature))
            carried = json.dumps(result)
            assert signature in carried, "a provider signature must reach the other side unaltered"
            # The analyzer names a PERSON in about a quarter of real signatures (measured against the staged
            # analyzer: 5 of 20 random blobs at 400 and at 1200 characters). Masking one breaks the next turn,
            # so a soft label alone neither alters the value nor refuses it.
            pii = hook.scanners()[0]
            original = pii.analyze_text
            async def analyze(text, **kwargs):
                if text == signature:
                    return [{"entity_type": "PERSON", "start": 0, "end": 12, "score": .85}]
                return await original(text=text, **kwargs)
            monkeypatch.setattr(pii, "analyze_text", analyze)
            assert signature in json.dumps(await send(block(signature))), "a soft label must not cost the signature"
            monkeypatch.setattr(pii, "analyze_text", original)
            for value, why in ((smuggled, "plain text"), (short, "a short readable value"),
                               (carded, "a card readable inside the base64"),
                               (identified, "an id readable inside the base64")):
                with pytest.raises(HTTPException) as exc:
                    await send(block(value))
                assert exc.value.status_code == 400, f"a signature field holding {why} is still scanned"
    asyncio.run(run())


def test_the_callers_request_id_reaches_the_spend_row_and_only_as_a_uuid():
    """RAG reconciles a charge against the id it sent, so the id has to reach the row. It is written verbatim into a
    column no scanner reads, which is why the shape is the whole defence: anything that is not a canonical UUID is
    refused at the boundary rather than trimmed, and a client that sends none leaves the field absent."""
    import gateway_app
    def scope(value):
        return {"headers": [(b"content-type", b"application/json")] + ([(b"x-request-id", value)] if value else [])}
    assert gateway_app.client_request_id(scope(b"3f2504e0-4f89-11d3-9a0c-0305e82c3301")) == "3f2504e0-4f89-11d3-9a0c-0305e82c3301"
    assert gateway_app.client_request_id(scope(None)) is None
    for bad in (b"not-a-uuid", b"3f2504e04f8911d39a0c0305e82c3301", b"3f2504e0-4f89-11d3-9a0c-0305e82c3301 ",
                b"../../etc/passwd", b"3f2504e0-4f89-11d3-9a0c-0305e82c330g"):
        try:
            gateway_app.client_request_id(scope(bad))
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} was accepted")


def test_a_request_id_is_carried_into_spend_metadata(monkeypatch):
    """The hook writes it beside the kind the gateway records for itself, and writes nothing when none was sent."""
    import gateway_hooks
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def metadata(**context):
                token = gateway_hooks.client_request_context.set({"original_request_hash": "h", "user": None, **context})
                try:
                    data = await proxy.pre_call_hook(auth(), {"model": "worker", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
                    return data.get("metadata", {}).get("spend_logs_metadata", {})
                finally:
                    gateway_hooks.client_request_context.reset(token)
            carried = await metadata(client_request_id="3f2504e0-4f89-11d3-9a0c-0305e82c3301")
            assert carried["client_request_id"] == "3f2504e0-4f89-11d3-9a0c-0305e82c3301"
            assert "client_request_id" not in await metadata(), "a caller that sends none leaves the field absent"
    asyncio.run(run())


@pytest.mark.parametrize("alias", ["chat.fast", "chat.critic", "chat.strong"])
def test_a_chat_alias_answers_once_and_names_itself(monkeypatch, alias):
    """RAG pins the alias it asked for and the count it expects, so each one has to answer as itself in one call."""
    from aiohttp import web
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            calls = []
            async def provider(request):
                calls.append(await request.json())
                return web.json_response({"id": "msg_1", "type": "message", "role": "assistant", "model": alias,
                    "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 4, "output_tokens": 2}})
            async with local_provider({"/v1/messages": provider}) as base:
                async with native_gateway(monkeypatch, proxy, shipped_router(base)) as client:
                    answer = await client.post("/v1/chat/completions",
                                               json={"model": alias, "messages": [{"role": "user", "content": "hello"}]})
                    assert answer.status_code == 200, answer.text
                    assert answer.headers["x-gateway-selected-model"] == alias and answer.headers["x-gateway-attempts"] == "1"
                    assert len(calls) == 1, "one request, one upstream call"
    asyncio.run(run())


def test_a_refusal_before_routing_says_zero_and_a_timeout_after_an_attempt_never_does(monkeypatch):
    """The two ends of the count. Input the scanner blocks is refused before the adapter sends anything, where zero
    is both true and knowable; publishing the counter only after admission used to leave that case with no header at
    all. A deadline that fires after an attempt was sent must never claim zero: the provider may already have billed
    it, and a caller releasing its budget hold on that would lose the charge."""
    from aiohttp import web
    import gateway_app
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            calls = []
            async def slow(request):
                calls.append(await request.json())
                await asyncio.sleep(3)
                return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": "claude",
                    "content": [{"type": "text", "text": "late"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}})
            async with local_provider({"/v1/messages": slow}) as base:
                async with native_gateway(monkeypatch, proxy, shipped_router(base)) as client:
                    blocked = await client.post("/v1/chat/completions",
                        json={"model": "chat.strong", "messages": [{"role": "user", "content": "my card is 4111111111111111"}]})
                    assert blocked.status_code >= 400, blocked.text
                    assert calls == [], "the scanner refuses before anything is sent"
                    assert blocked.headers.get("x-gateway-attempts") == "0", "nothing was sent, so say so"
                    monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", 1)
                    late = await client.post("/v1/chat/completions",
                                             json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]})
                    assert late.status_code == 504, late.text
                    assert len(calls) == 1, "the provider was called and may have billed it"
                    assert late.headers.get("x-gateway-attempts") != "0", "a timed-out attempt must never read as nothing sent"
    asyncio.run(run())


def test_two_request_ids_are_refused_rather_than_one_of_them_recorded(monkeypatch):
    """With two headers the row would carry an id the caller cannot predict, so neither is taken."""
    import gateway_app
    scope = {"headers": [(b"x-request-id", b"3f2504e0-4f89-11d3-9a0c-0305e82c3301"),
                         (b"x-request-id", b"8a1b0c2d-4e5f-11d3-9a0c-0305e82c3302")]}
    with pytest.raises(ValueError):
        gateway_app.client_request_id(scope)
    assert gateway_app.client_request_id({"headers": [(b"x-request-id", b"3F2504E0-4F89-11D3-9A0C-0305E82C3301")]})         == "3F2504E0-4F89-11D3-9A0C-0305E82C3301", "either case is accepted and stored exactly as sent"


def test_an_error_says_how_many_upstream_calls_it_made(monkeypatch):
    """A client holding a budget reservation has to know whether an error cost anything. The body is deliberately
    generic, so the count is the only honest signal: 0 means the request never left the boundary and the hold can be
    released, 1 means the provider answered and was billed even though the client sees a refusal -- the case that
    cost real money on 2026-10-21. The header rides on the error, not only on a success."""
    from aiohttp import web
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            calls = []
            async def provider(request):
                calls.append(await request.json())
                return web.json_response({"id": "msg_1", "type": "message", "role": "assistant",
                    "model": "claude-haiku-5-5", "content": [{"type": "text", "text": "card 4111111111111111"}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 4}})
            async with local_provider({"/v1/messages": provider}) as base:
                async with native_gateway(monkeypatch, proxy, shipped_router(base)) as client:
                    body = {"model": "claude", "messages": [{"role": "user", "content": "hello"}]}
                    refused = await client.post("/v1/chat/completions", json={**body, "num_retries": 0})
                    assert refused.status_code == 400 and calls == [], "a rejected field never reaches a provider"
                    assert refused.headers.get("x-gateway-attempts") == "0", "nothing was sent: the hold can be released"
                    malformed = await client.post("/v1/chat/completions", json=body, headers={"x-request-id": "not-a-uuid"})
                    assert malformed.status_code == 400 and calls == [], "a header that is not a UUID is refused at the boundary"
                    assert malformed.headers.get("x-gateway-attempts") == "0"
                    blocked = await client.post("/v1/chat/completions", json=body)
                    assert blocked.status_code == 400, blocked.text
                    assert len(calls) == 1, "the provider answered and was billed before the guardrail refused it"
                    assert blocked.headers.get("x-gateway-attempts") == "1", "sent once: the hold must be kept"
                    assert blocked.json()["error"]["type"] == "gateway_policy_error", "the body stays generic"
                    # Only the adapter counts attempts. A request it never drove has no count, and on such a path
                    # the native app can still reach a provider, so claiming "0" would release a hold for a call that
                    # was made. The gateway says nothing instead, and the caller keeps treating the error as sent.
                    unrouted = await client.post("/v1/chat/completions",
                                                 json={"model": "worker", "messages": [{"role": "user", "content": "4111111111111111"}]})
                    assert unrouted.status_code == 400
                    assert "x-gateway-attempts" not in unrouted.headers, "an uncounted path must not claim zero"
    asyncio.run(run())


def test_a_signature_cannot_carry_readable_content_past_the_boundary(monkeypatch):
    """The 2026-10-22 review's probe, kept as a regression. Through GatewayBoundary and the native app, a thinking
    signature whose base64 spells a card reached the provider with the card intact, because the value was forwarded
    on its shape alone. The real signature is the control: it still arrives byte for byte, which is what shows the
    refusal is about what the value says and not about the field it sits in."""
    import base64
    from aiohttp import web
    signature = base64.b64encode(bytes([255, 254, 0]) * 300).decode()
    carded = "AAAA/" + "4111111111111111" + "/" + "A" * 42
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            seen = []
            async def provider(request):
                seen.append(await request.json())
                return web.json_response({"id": "msg_1", "type": "message", "role": "assistant",
                    "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 2}})
            def history(value):
                return {"model": "sonnet", "max_tokens": 16, "messages": [
                    {"role": "user", "content": "think it through"},
                    {"role": "assistant", "content": [{"type": "thinking", "thinking": "weighing it", "signature": value}]},
                    {"role": "user", "content": "now answer"}]}
            async with local_provider({"/v1/messages": provider}) as base:
                async with native_gateway(monkeypatch, proxy, shipped_router(base)) as client:
                    refused = await client.post("/v1/messages", json=history(carded))
                    assert refused.status_code == 400, refused.text
                    assert seen == [], "a card readable inside a signature must not reach the provider"
                    allowed = await client.post("/v1/messages", json=history(signature))
                    assert allowed.status_code == 200, allowed.text
                    assert signature in json.dumps(seen), "the provider must receive a real signature unaltered"
    asyncio.run(run())


def test_a_strict_stream_carries_a_thinking_signature_instead_of_refusing_it(monkeypatch):
    """Sonnet's thinking stream ends with a `signature_delta`, whose field is a signature rather than text. It was
    not in the delta map, so strict streaming called the event uninspectable and returned 502: with thinking on,
    every strict /v1/messages stream failed, deterministically. The thinking text in the same stream is still
    masked, which is what shows the signature is carried by being a blob and not by being in that event."""
    import base64
    signature = base64.b64encode(bytes([255, 254, 0]) * 300).decode()
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            events = [
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "mail a@"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "example.com first"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": signature}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_stop"},
            ]
            frames = [(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n").encode()
                      for event in events]
            async def upstream():
                for frame in frames:
                    yield frame
            result = []
            async for event in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {}):
                result.append(json.loads(event.decode().split("data: ", 1)[1]))
            assert signature in json.dumps(result), "the signature must reach the client unaltered"
            thinking = "".join(event.get("delta", {}).get("thinking", "") for event in result)
            assert "<EMAIL_ADDRESS>" in thinking and "example.com" not in json.dumps(result)
    asyncio.run(run())


@pytest.mark.parametrize("field", ["role", "type", "name"])
def test_response_role_type_and_name_are_still_scanned(monkeypatch, field):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            response = {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"}}]}}]}
            message = response["choices"][0]["message"]
            {"role": message, "type": message["tool_calls"][0], "name": message["tool_calls"][0]["function"]}[field][field] = "a@example.com"
            with pytest.raises(HTTPException) as rejected:
                await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response)
            assert rejected.value.status_code == 400
    asyncio.run(run())


@pytest.mark.parametrize("shape", ["chat", "messages"])
def test_response_tool_argument_keys_are_still_scanned(monkeypatch, shape):
    """The model, not the wire format, chooses these keys: they keep key=value scanning in both directions."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            response = copy.deepcopy(WIRE_RESPONSES["chat-tool-call" if shape == "chat" else "messages-tool-use"])
            if shape == "chat":
                response["choices"][0]["message"]["tool_calls"][0].update(id="call_1")
                response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = '{"a@example.com": "x"}'
            else:
                response["content"][0].update(id="toolu_1", input={"a@example.com": "x"})
            result = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response)
            assert "example.com" not in json.dumps(result) and "<EMAIL_ADDRESS>" in json.dumps(result)
    asyncio.run(run())


def id_response(shape, value):
    """A provider response whose one provider-assigned id is `value`."""
    if shape == "chat":
        return {"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [{"id": value, "type": "function",
                "function": {"name": "lookup", "arguments": '{"city": "Hanoi"}'}}]}}]}
    if shape == "messages":
        return {"id": "msg_1", "type": "message", "role": "assistant", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": value, "name": "lookup", "input": {"city": "Hanoi"}}]}
    return {"id": "resp_1", "object": "response", "output": [{"id": "msg_1", "type": "function_call", "call_id": value,
            "name": "lookup", "arguments": '{"city": "Hanoi"}', "status": "completed"}]}


# Provider-assigned ids are exempt from the PII mask only when they look like ids; BLOCK entities and the content filter
# still run on them. Every value below was measured on the staged analyzer (CCCD and phone numbers are MASK entities, the
# others BLOCK or content-filter hits).
BAD_IDS = {"email": "call_john.smith@example.com", "card": "4111111111111111", "spaced-card": "4111 1111 1111 1111",
           "iban": "GB82WEST12345698765432", "cccd": "012345678901",
           "credential": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"}
REALISTIC_IDS = ["call_abcDEF123456789012345678", FLAGGED_TOOL_ID, "fc_" + "0123456789abcdef" * 3, "gen-1730000000-AbCdEfGhIjKlMnOpQrSt",
                 "call_123e4567e89b12d3a456426614174000", "chatcmpl-tool-123e4567-e89b-12d3-a456-426614174000",
                 "tooluse_AbCdEfGhIjKlMnOpQrStUv", "D681PevKs", "0", "7"]


@pytest.mark.parametrize("shape", ["chat", "messages", "responses"])
@pytest.mark.parametrize("value", BAD_IDS.values(), ids=BAD_IDS)
def test_response_ids_that_are_not_opaque_or_carry_blocked_content_are_refused(monkeypatch, shape, value):
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException) as rejected:
                await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=id_response(shape, value))
            assert rejected.value.status_code == 400
    asyncio.run(run())


@pytest.mark.parametrize("shape", ["chat", "messages", "responses"])
@pytest.mark.parametrize("value", REALISTIC_IDS)
def test_realistic_provider_ids_are_forwarded_unchanged(monkeypatch, shape, value):
    """Control for the refusals above: the shape check must not turn real ids (some of which the analyzer tags PERSON) into 400s."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            response = id_response(shape, value)
            result = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=copy.deepcopy(response))
            fields = {"choices", "output", "content"}
            assert {k: v for k, v in result.items() if k in fields} == {k: v for k, v in response.items() if k in fields}
    asyncio.run(run())


def message_response(**extra):
    response = id_response("chat", "call_1")
    response["choices"][0]["message"].update(extra)
    return response


def object_arguments(arguments):
    response = id_response("chat", "call_1")
    response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = arguments
    return response


@pytest.mark.parametrize("response", [
    message_response(**{"john.smith@example.com": "x"}),
    object_arguments({"john.smith@example.com": "x"}),
    object_arguments({"password": "hunter2hunter2"}),
    {"id": "msg_1", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "hi", "john.smith@example.com": 1}]},
], ids=["message-extra-key", "object-arguments-email-key", "object-arguments-labelled-secret", "content-block-extra-key"])
def test_response_keys_that_are_not_wire_keys_and_object_arguments_are_still_scanned(monkeypatch, response):
    """Only a key shaped like a protocol key (lowercase snake_case) is exempt, and the keys and values of a tool-call
    `arguments` object are model-authored content however the provider encodes them, exactly as for the string form."""
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException) as rejected:
                await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=response)
            assert rejected.value.status_code == 400
    asyncio.run(run())


# ---- raw token probabilities: refused on the way in, never forwarded on the way out -------------------------------------
POPULATED_LOGPROBS = {
    "chat": ({"id": "chatcmpl-1", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
        "message": {"role": "assistant", "content": "<EMAIL_ADDRESS>"},
        "logprobs": {"content": [{"token": "<EMAIL_ADDRESS>", "logprob": -0.1, "bytes": [106, 111, 104, 110, 64], "top_logprobs": []}]}}]}, None),
    "completions": ({"id": "cmpl-1", "object": "text_completion", "choices": [{"index": 0, "text": "<EMAIL_ADDRESS>", "finish_reason": "stop",
        "logprobs": {"tokens": ["john@example.com"], "token_logprobs": [-0.1], "top_logprobs": [{"john@example.com": -0.1}], "text_offset": [0]}}]}, None),
    "responses": ({"id": "resp_1", "object": "response", "output": [{"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "hello", "annotations": [],
                     "logprobs": [{"token": "john@example.com", "logprob": -0.1, "bytes": [106], "top_logprobs": []}]}]}]}, []),
}


@pytest.mark.parametrize("name", POPULATED_LOGPROBS)
def test_populated_logprobs_never_reach_the_client(monkeypatch, name):
    """Chat `bytes` are integers and legacy `tokens`/`top_logprobs` keys are the token text, so none of it can be masked.
    The field keeps its wire type (null, or an empty list for Responses) and the rest of the response is untouched."""
    response, emptied = POPULATED_LOGPROBS[name]
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            result = await proxy.post_call_success_hook(data={"model": "worker"}, user_api_key_dict=auth("strict"), response=copy.deepcopy(response))
            text = json.dumps(result)
            assert "john" not in text and "106" not in text, text
            expected = copy.deepcopy(response)
            for choice in expected.get("choices", []):
                choice["logprobs"] = emptied
            for item in expected.get("output", []):
                for part in item["content"]:
                    part["logprobs"] = emptied
            assert result == expected
    asyncio.run(run())


def test_strict_responses_stream_drops_populated_logprobs(monkeypatch):
    events = [
        {"type": "response.created", "response": {"id": "resp_1", "object": "response", "status": "in_progress", "output": []}},
        {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0, "delta": "hello",
         "logprobs": [{"token": "john@example.com", "logprob": -0.1, "bytes": [106], "top_logprobs": []}]},
        {"type": "response.completed", "response": {"id": "resp_1", "output": []}},
    ]
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def upstream():
                for event in copy.deepcopy(events):
                    yield event
            result = [e async for e in proxy.async_post_call_streaming_iterator_hook(upstream(), auth("strict"), {})]
            assert "john" not in json.dumps(result) and result[1]["logprobs"] == [] and result[1]["delta"] == "hello"
    asyncio.run(run())


@pytest.mark.parametrize("data", [{"logprobs": 0}, {"top_logprobs": 0}, {"logprobs": 0, "top_logprobs": 0}, {"logprobs": 5}, {"logprobs": True, "top_logprobs": 3}],
                         ids=["logprobs-zero", "top-logprobs-zero", "both-zero", "legacy-count", "chat-true"])
@pytest.mark.parametrize("call_type", ["acompletion", "atext_completion"])
def test_any_request_for_token_probabilities_is_refused_including_zero(monkeypatch, call_type, data):
    """`0` asks for the sampled token's own probability on the legacy API, so a truthiness test lets it through."""
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            body = {"model": "worker", **({"messages": [{"role": "user", "content": "hello"}]} if call_type == "acompletion" else {"prompt": "hello"}), **data}
            with pytest.raises(HTTPException) as exc:
                await proxy.pre_call_hook(auth(), body, call_type)
            assert exc.value.status_code == 400
    asyncio.run(run())


@pytest.mark.parametrize("data", [{}, {"logprobs": None}, {"logprobs": False, "top_logprobs": None}], ids=["absent", "null", "false"])
def test_requests_that_ask_for_no_token_probabilities_are_not_refused(monkeypatch, data):
    """Control: `false` and `null` are the explicit 'off' values clients send by default."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            result = await proxy.pre_call_hook(auth(), {"model": "worker", "messages": [{"role": "user", "content": "hello"}], **data}, "acompletion")
            assert result["messages"][0]["content"] == "hello"
    asyncio.run(run())


@pytest.mark.parametrize("data", [
    {"messages": [{"role": "user", "content": "hi", "a@example.com": "x"}]},
    {"messages": [{"role": "tool", "tool_call_id": "a@example.com", "content": "hi"}]},
    {"messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "function", "function": {
        "name": "f", "parameters": {"type": "object", "properties": {"a@example.com": {"type": "string"}}}}}]},
    {"input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi", "a@example.com": 1}]}]},
    {"input": [{"type": "function_call_output", "call_id": "a@example.com", "output": "hi"}]},
], ids=["message-key", "tool-call-id", "tool-schema-key", "responses-key", "responses-call-id"])
def test_request_side_keys_and_ids_are_still_rejected(monkeypatch, data):
    """Only provider responses are exempt: a caller controls request key names and ids, so they stay scanned."""
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            with pytest.raises(HTTPException) as exc:
                await proxy.pre_call_hook(auth(), {"model": "worker", **data}, "acompletion")
            assert exc.value.status_code == 400
    asyncio.run(run())


# ---- one generation attempt may enter the deployment hook more than once (Anthropic-to-Responses bridge) ----------
def test_bridge_reentry_for_one_attempt_is_not_a_new_attempt_but_cap_and_no_repeat_hold():
    """LiteLLM hands every hook entry of one attempt the same litellm_call_id. Re-entry must not consume an attempt;
    a new attempt (new context, new call id) still may not repeat a deployment, and a fourth attempt is refused."""
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook, client_request_context
    hook, state = GatewayPolicyHook(), {"attempts": 0, "visited": set()}

    async def enter(context, replica, call_id):
        kwargs = {"model": "openai/trusted-fixture", "api_base": f"http://replica-{replica}.invalid/v1",
                  "model_info": {"input_cost_per_token": 1e-7, "output_cost_per_token": 5e-7},
                  "messages": [{"role": "user", "content": "hi"}]}
        if call_id:
            kwargs["litellm_call_id"] = call_id
        token = client_request_context.set(context)
        try:
            return await hook.async_pre_call_deployment_hook(kwargs, "aresponses")
        finally:
            client_request_context.reset(token)

    def attempt():
        return {"routing": state, "attempt_group": "worker", "classifier": False}

    async def refused(context, replica, call_id):
        with pytest.raises(HTTPException) as exc:
            await enter(context, replica, call_id)
        assert exc.value.status_code == 400

    async def run():
        first = attempt()
        await enter(first, 0, "c1")
        await enter(first, 0, "c1")  # the bridge's second entry
        assert state["attempts"] == 1
        await refused(attempt(), 0, "c2")  # a new attempt on the same deployment
        second = attempt()
        await enter(second, 1, "c2")
        await enter(second, 1, "c2")
        third = attempt()
        await enter(third, 2, "c3")
        await enter(third, 2, "c3")
        assert state["attempts"] == 3
        await refused(attempt(), 3, "c4")  # the cap
        await refused(third, 3, "c3")  # the same call id on another deployment is not a re-entry
        await refused(third, 2, "c-other")  # nor is the same deployment under another call id
        assert state["attempts"] == 3 and len(state["visited"]) == 3
        quiet = {"routing": {"attempts": 0, "visited": set()}, "attempt_group": "worker", "classifier": False}
        await enter(quiet, 0, None)
        await refused(quiet, 0, None)  # without a call id nothing is exempt, even inside the same context
    asyncio.run(run())


@asynccontextmanager
async def local_provider(handlers):
    """The external provider is the only fixture: a local HTTP server that answers the given POST paths."""
    from aiohttp import web
    service = web.Application()
    for path, handler in handlers.items():
        service.router.add_post(path, handler)
    runner = web.AppRunner(service)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


def router_for(base, deployments, fallbacks=None):
    import litellm
    price = {"input_cost_per_token": 1e-7, "output_cost_per_token": 5e-7}
    # The official Haiku deployment needs its tiered prices, exactly as production declares them.
    info = {"model_info": {**price, "input_cost_per_token_above_100k_tokens": 1e-7, "output_cost_per_token_above_100k_tokens": 5e-7}}
    return litellm.Router(model_list=[{"model_name": name, "litellm_params": {
        "model": model, "api_base": base + ("/v1" if model.startswith(("openai/", "openrouter/", "nvidia_nim/")) else ""), "api_key": "fixture-only", **price},
        **(info if model.startswith(("anthropic/", "gemini/")) else {})} for name, model in deployments.items()],
        num_retries=0, fallbacks=fallbacks)


@asynccontextmanager
async def native_gateway(monkeypatch, proxy, router):
    """The real native app, Router and mandatory hook, called through the gateway's own ASGI boundary."""
    import litellm
    from gateway_app import app, native_app
    from litellm.proxy import proxy_server
    caller = auth("strict").model_copy(update={"user_id": None, "end_user_id": None})  # ollama rejects a `user` parameter
    async def admission(request, **kwargs):
        return caller
    original_auth = proxy_server.user_api_key_auth
    monkeypatch.setattr(litellm, "cache", None)
    monkeypatch.setattr(proxy_server, "llm_router", router)
    monkeypatch.setattr(proxy_server, "llm_model_list", router.model_list)
    monkeypatch.setattr(proxy_server, "proxy_logging_obj", proxy)
    native_app.dependency_overrides[original_auth] = lambda: caller
    monkeypatch.setattr(proxy_server, "user_api_key_auth", admission)  # routed admission calls it directly
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            yield client
    finally:
        native_app.dependency_overrides.clear()


def responses_payload(text):
    return {"id": "resp_1", "object": "response", "created_at": 1, "status": "completed", "model": "trusted-fixture",
            "output": [{"id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}


def test_anthropic_messages_on_a_bridged_alias_reaches_the_provider(monkeypatch):
    """worker has no native /v1/messages: LiteLLM bridges it through Responses and enters the hook twice per attempt."""
    from aiohttp import web
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            calls = []
            async def responses(request):
                calls.append(await request.json())
                return web.json_response(responses_payload("hello from the provider"))
            async with local_provider({"/v1/responses": responses}) as base:
                # `worker` is routed because a fallback list names it, which is how production declares it --
                # not because a deployment called "auto" happens to exist.
                router = router_for(base, {"worker": "openai/trusted-fixture", "sonnet": "openai/unused"},
                                    fallbacks=[{"worker": ["sonnet"]}])
                async with native_gateway(monkeypatch, proxy, router) as client:
                    response = await client.post("/v1/messages", json={"model": "worker", "max_tokens": 16,
                                                                       "messages": [{"role": "user", "content": "hello"}]})
                    assert response.status_code == 200, response.text
                    assert response.json()["content"][0]["text"] == "hello from the provider"
                    assert len(calls) == 1 and response.headers["x-gateway-attempts"] == "1"
    asyncio.run(run())


# ---- `auto` was removed by owner decision: a client that still sends it gets a 4xx, never another model -------------
def shipped_router(base=None):
    """A Router over the shipped src/config.yaml deployments of the two explicit Anthropic aliases (fake key; `base` is
    the local provider fixture). Nothing in it is named `auto`."""
    import litellm
    import yaml
    from pathlib import Path
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / "src/config.yaml").read_text(encoding="utf-8"))
    wanted = ("claude", "sonnet", "chat.fast", "chat.critic", "chat.strong")
    models = [copy.deepcopy(d) for d in config["model_list"] if d["model_name"] in wanted]
    assert {d["model_name"] for d in models} == set(wanted)
    for deployment in models:
        deployment["litellm_params"].update(api_key="fixture-only", **({"api_base": base} if base else {}))
    return litellm.Router(model_list=models, num_retries=0)


@pytest.mark.parametrize("path,body", [
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hello"}]}),
    ("/v1/responses", {"input": "hello"}),
    ("/v1/messages", {"max_tokens": 8, "messages": [{"role": "user", "content": "hello"}]}),
    ("/v1/completions", {"prompt": "hello"}),
    ("/v1/embeddings", {"input": "hello"}),
])
def test_a_client_that_still_sends_auto_gets_a_400_and_no_model_serves_it(monkeypatch, path, body):
    """Measured through GatewayBoundary and the native app with the shipped model list: an unknown alias is a 400 from
    native routing, the boundary swaps in its generic error body, and neither claude nor sonnet is called in its place.
    The control request proves the provider fixture is reachable, so "not called" cannot pass for the wrong reason."""
    from aiohttp import web
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            calls = []
            async def provider(request):
                calls.append(request.path)
                return web.json_response({"error": {"message": "fixture"}}, status=500)
            async with local_provider({"/v1/messages": provider}) as base:
                async with native_gateway(monkeypatch, proxy, shipped_router(base)) as client:
                    refused = await client.post(path, json={"model": "auto", **body})
                    assert refused.status_code == 400, refused.text
                    assert refused.json()["error"]["type"] == "gateway_policy_error"
                    assert "x-gateway-selected-model" not in refused.headers
                    assert calls == [], "a removed alias must not fall back to claude, sonnet or anything else"
                    await client.post("/v1/chat/completions", json={"model": "claude", "messages": [{"role": "user", "content": "control"}]})
                    assert calls == ["/v1/messages"], "control: a real alias does reach the same provider fixture"
    asyncio.run(run())


@pytest.mark.parametrize("token", [{"models": ["claude", "sonnet"]}, {"team_id": "team-a", "team_models": ["claude", "sonnet"]}],
                         ids=["key-allowlist", "team-allowlist"])
def test_auto_is_a_403_for_every_key_whose_allowlist_grants_claude_and_sonnet(token):
    """The path real clients take: virtual keys and teams carry an allowlist, and native admission refuses a model
    outside it. An unrestricted key, or one whose allowlist still names `auto`, passes admission and meets the 400 above."""
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.auth_checks import can_key_call_resolved_model
    router = shipped_router()
    async def run():
        with pytest.raises(Exception) as refused:
            await can_key_call_resolved_model("auto", router.model_list, UserAPIKeyAuth(**token), router)
        assert int(refused.value.code) == 403
        await can_key_call_resolved_model("claude", router.model_list, UserAPIKeyAuth(**token), router)  # control: this check admits
    asyncio.run(run())


# ---- strict streams: a provider that ended without a finish reason is a cut-off answer ---------------------------
def sse_frames(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


def stream_parts(endpoint):
    if endpoint == "chat":
        chunk = lambda delta, finish=None: {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                                            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return "/v1/chat/completions", [chunk({"role": "assistant", "content": "partial "}), chunk({"content": "answer"})], chunk({}, "stop")
    chunk = lambda text, finish=None: {"id": "cmpl-1", "object": "text_completion", "created": 1, "model": "m",
                                       "choices": [{"index": 0, "text": text, "logprobs": None, "finish_reason": finish}]}
    return "/v1/completions", [chunk("partial "), chunk("answer")], chunk("", "stop")


@pytest.mark.parametrize("endpoint", ["chat", "completions"])
@pytest.mark.parametrize("complete", [True, False])
def test_strict_stream_reports_a_provider_cut_off_that_litellm_repaired(monkeypatch, endpoint, complete):
    """LiteLLM appends finish_reason=stop to a stream whose provider never sent one, so its chunks look complete. The
    hook is handed the Router's real wrapper chain over a real SSE body, not a stand-in."""
    from aiohttp import web
    from fastapi import HTTPException
    path, parts, finish = stream_parts(endpoint)
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def provider(request):
                answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await answer.prepare(request)
                await answer.write(sse_frames(*parts, *([finish] if complete else [])).encode())
                if complete:
                    await answer.write(b"data: [DONE]\n\n")
                await answer.write_eof()
                return answer
            async with local_provider({path: provider}) as base:
                router = router_for(base, {"worker": "openai/trusted-fixture"})
                if endpoint == "chat":
                    stream = await router.acompletion(model="worker", messages=[{"role": "user", "content": "hi"}], stream=True)
                else:
                    stream = await router.atext_completion(model="worker", prompt="hi", stream=True)
                seen = []
                hooked = proxy.async_post_call_streaming_iterator_hook(stream, auth("strict"), {"model": "worker"})
                if complete:
                    seen = [chunk async for chunk in hooked]
                    text = "".join((c.choices[0].delta.content if endpoint == "chat" else c.choices[0].text) or "" for c in seen)
                    assert text == "partial answer" and seen[-1].choices[0].finish_reason == "stop"
                else:
                    with pytest.raises(HTTPException) as exc:
                        async for chunk in hooked:
                            seen.append(chunk)
                    assert exc.value.status_code == 502 and seen == []
    asyncio.run(run())


# ---- embed.default keeps answering with the deployment name the RAG project pins -------------------------------------
def embed_handlers(model):
    from aiohttp import web
    async def ollama(request):
        body = await request.json()
        count = len(body["input"]) if isinstance(body["input"], list) else 1
        return web.json_response({"model": "bge-m3", "embeddings": [[.1, .2, .3, .4]] * count, "prompt_eval_count": 3})
    async def openai(request):
        body = await request.json()
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return web.json_response({"object": "list", "model": "text-embedding-3-small", "usage": {"prompt_tokens": 3, "total_tokens": 3},
                                  "data": [{"object": "embedding", "index": i, "embedding": [.1, .2, .3, .4]} for i, _ in enumerate(inputs)]})
    return {"/api/embed": ollama, "/v1/embeddings": openai}


def test_embed_default_response_model_is_the_deployment_name_the_rag_project_pins(monkeypatch):
    """The RAG project records embedding_model='ollama/bge-m3' from this field and refuses to write vectors on any other
    value. Native 1.106 restamps the response with the requested alias, so only embed.default is exempted; any other
    embedding alias keeps the alias."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            import gateway_cache
            async def revision_verified(base):
                return True
            monkeypatch.setattr(gateway_cache, "verify_local_revision", revision_verified)
            async with local_provider(embed_handlers("bge-m3")) as base:
                # Embedding aliases are outside the routed set, so they take the adapter's bypass branch -- which is
                # also where their cancellation cleanup lives. No marker deployment is needed to get there.
                router = router_for(base, {"embed.default": "ollama/bge-m3",
                                           "embedding": "openai/text-embedding-3-small"})
                async with native_gateway(monkeypatch, proxy, router) as client:
                    for alias, expected in (("embed.default", "ollama/bge-m3"), ("embedding", "embedding")):
                        for text in ("hello", ["hello", "world"]):
                            response = await client.post("/v1/embeddings", json={"model": alias, "input": text})
                            assert response.status_code == 200, response.text
                            assert response.json()["model"] == expected, alias
                            assert len(response.json()["data"][0]["embedding"]) == 4
    asyncio.run(run())


def test_judge_default_response_model_is_the_provider_model_the_rag_harness_checks(monkeypatch):
    """The RAG harness refuses a judge whose response.model is unknown or a Claude model. Native 1.106 restamps the
    alias there, so judge.default asks for the provider's own name; any other chat alias keeps the alias."""
    from litellm.proxy.common_request_processing import should_return_raw_model_name
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            for alias, raw in (("judge.default", True), ("chat.fast", False)):
                data = {"model": alias, "messages": [{"role": "user", "content": "Is the sky blue?"}]}
                result = await proxy.pre_call_hook(auth(), data, "acompletion")
                assert should_return_raw_model_name(result) is raw, alias
    asyncio.run(run())


def native_stream_frames(provider, complete):
    if provider == "anthropic":
        event = lambda name, data: f"event: {name}\ndata: {json.dumps(data)}\n\n"
        frames = [event("message_start", {"type": "message_start", "message": {"id": "msg_x", "type": "message", "role": "assistant",
                      "model": "claude-haiku-5-5", "content": [], "stop_reason": None, "usage": {"input_tokens": 3, "output_tokens": 1}}}),
                  event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})]
        frames += [event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})
                   for text in ("partial ", "answer")]
        if complete:
            frames += [event("content_block_stop", {"type": "content_block_stop", "index": 0}),
                       event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                               "usage": {"output_tokens": 4}}), event("message_stop", {"type": "message_stop"})]
        return "".join(frames)
    frame = lambda text, finish=None: "data: " + json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": text}]},
        "index": 0, **({"finishReason": finish} if finish else {})}], "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2,
        "totalTokenCount": 5}, "modelVersion": "gemini-3.8-flash"}) + "\r\n\r\n"
    return frame("partial ") + (frame("answer", "STOP") if complete else frame("answer"))


@pytest.mark.parametrize("provider,complete", [
    ("anthropic", True), ("anthropic", False), ("gemini", True),
    ("gemini", False),
])
def test_strict_stream_native_provider_wire_formats(monkeypatch, provider, complete):
    """A clean stream must never be refused (the main regression risk of requiring the provider's finish state)."""
    from aiohttp import web
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async def serve(request):
                answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await answer.prepare(request)
                await answer.write(native_stream_frames(provider, complete).encode())
                await answer.write_eof()
                return answer
            path = "/v1/messages" if provider == "anthropic" else "/models/{model}:streamGenerateContent"
            async with local_provider({path: serve}) as base:
                model = "anthropic/claude-haiku-5-5" if provider == "anthropic" else "gemini/gemini-3.8-flash"
                router = router_for(base, {"x": model})
                stream = await router.acompletion(model="x", messages=[{"role": "user", "content": "hi"}], stream=True)
                hooked = proxy.async_post_call_streaming_iterator_hook(stream, auth("strict"), {"model": "x"})
                seen = []
                if complete:
                    seen = [chunk async for chunk in hooked]
                    assert "".join(c.choices[0].delta.content or "" for c in seen) == "partial answer"
                else:
                    with pytest.raises(HTTPException) as exc:
                        async for chunk in hooked:
                            seen.append(chunk)
                    assert exc.value.status_code == 502 and seen == []
    asyncio.run(run())


# ---- strict streams: only a finish reason the provider sent in a JSON chunk proves the answer is complete ---------------
def chunk_frame(delta=None, finish=None, usage=None):
    body = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "m",
            "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage:
        body["usage"] = usage
    return f"data: {json.dumps(body)}\n\n"


DONE = "data: [DONE]\n\n"
USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
HELLO = chunk_frame({"role": "assistant", "content": "partial "}) + chunk_frame({"content": "answer"})
CALL = {"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                              "function": {"name": "lookup", "arguments": '{"a": 1}'}}]}
OPENAI_COMPATIBLE_STREAMS = {  # shape -> (SSE body, did the provider finish its answer)
    "finish-then-done": (HELLO + chunk_frame({}, "stop") + DONE, True),
    "finish-without-done": (HELLO + chunk_frame({}, "stop"), True),
    "finish-usage-then-done": (HELLO + chunk_frame({}, "stop") + chunk_frame(usage=USAGE) + DONE, True),
    "finish-empty-delta-usage": (HELLO + chunk_frame({}, "stop") + chunk_frame({"content": ""}, usage=USAGE) + DONE, True),
    "comment-lines": (": PROCESSING\n\n" + HELLO + ": keepalive\n\n" + chunk_frame({}, "stop") + DONE, True),
    "tool-calls": (chunk_frame(CALL) + chunk_frame({}, "tool_calls") + DONE, True),
    "length": (HELLO + chunk_frame({}, "length") + DONE, True),
    "role-only": (chunk_frame({"role": "assistant", "content": ""}) + chunk_frame({}, "stop") + DONE, True),
    "cut-off-then-done": (HELLO + DONE, False),
    "cut-off-usage-then-done": (HELLO + chunk_frame(usage=USAGE) + DONE, False),
    "cut-off-without-done": (HELLO, False),
}


async def sse_provider(body):
    """Serve `body` as the SSE answer of one OpenAI-style chat call."""
    from aiohttp import web
    async def serve(request):
        answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await answer.prepare(request)
        await answer.write(body.encode())
        await answer.write_eof()
        return answer
    return serve


async def strict_stream(proxy, router, model="x"):
    """The chunks the strict hook emits for the Router's real stream wrapper chain, or the status of the HTTPException it raises."""
    from fastapi import HTTPException
    stream = await router.acompletion(model=model, messages=[{"role": "user", "content": "hi"}], stream=True)
    seen = []
    try:
        async for chunk in proxy.async_post_call_streaming_iterator_hook(stream, auth("strict"), {"model": model}):
            seen.append(chunk)
    except HTTPException as exc:
        return exc.status_code, seen
    return 200, seen


@pytest.mark.parametrize("provider", ["openai", "nvidia_nim", "openrouter"])
@pytest.mark.parametrize("shape", OPENAI_COMPATIBLE_STREAMS)
def test_strict_stream_trusts_only_a_finish_reason_the_provider_sent_in_a_chunk(monkeypatch, provider, shape):
    """LiteLLM's generic iterator (OpenRouter) turns a bare `[DONE]` line into finish_reason=stop, so a cut-off answer
    followed by `[DONE]` looked complete. A healthy stream sends a real finish chunk first, with or without the `[DONE]`."""
    body, complete = OPENAI_COMPATIBLE_STREAMS[shape]
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            async with local_provider({"/v1/chat/completions": await sse_provider(body)}) as base:
                status, seen = await strict_stream(proxy, router_for(base, {"x": f"{provider}/trusted-fixture"}))
                if complete:
                    assert status == 200 and seen and seen[-1].choices[0].finish_reason, status
                else:
                    assert status == 502 and seen == []
    asyncio.run(run())


def gemini_frame(**fields):
    return "data: " + json.dumps({"modelVersion": "gemini-3.8-flash", "usageMetadata": {
        "promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5}, **fields}) + "\r\n\r\n"


def gemini_candidate(text, finish=None):
    return {"content": {"role": "model", "parts": [{"text": text}]}, "index": 0, **({"finishReason": finish} if finish else {})}


async def gemini_chunks(proxy, body, policy="strict"):
    """(status, chunks) for a Gemini SSE body: strict through strict_stream, any other policy as a plain pass-through stream."""
    async with local_provider({"/models/{model}:streamGenerateContent": await sse_provider(body)}) as base:
        router = router_for(base, {"x": "gemini/gemini-3.8-flash"})
        if policy == "strict":
            return await strict_stream(proxy, router)
        stream = await router.acompletion(model="x", messages=[{"role": "user", "content": "hi"}], stream=True)
        return 200, [chunk async for chunk in proxy.async_post_call_streaming_iterator_hook(stream, auth(policy), {"model": "x"})]


@pytest.mark.parametrize("policy", ["standard", "strict"])
def test_gemini_prompt_block_keeps_its_content_filter_verdict(monkeypatch, policy):
    """A prompt-blocked Gemini chunk has finish_reason=content_filter and no `candidates`. The finish guard is process-wide,
    so it must leave that verdict for plain clients too: they could not tell a blocked prompt from an empty answer."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            status, seen = await gemini_chunks(proxy, gemini_frame(promptFeedback={"blockReason": "SAFETY"}), policy)
            assert status == 200, status
            assert [c.choices[0].finish_reason for c in seen if c.choices][-1] == "content_filter"
    asyncio.run(run())


@pytest.mark.parametrize("policy", ["standard", "strict"])
def test_gemini_chunk_with_null_candidates_is_not_a_stream_error(monkeypatch, policy):
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            body = gemini_frame(candidates=None) + gemini_frame(candidates=[gemini_candidate("partial ")]) + gemini_frame(candidates=[gemini_candidate("answer", "STOP")])
            status, seen = await gemini_chunks(proxy, body, policy)
            assert status == 200 and "".join(c.choices[0].delta.content or "" for c in seen if c.choices) == "partial answer", status
    asyncio.run(run())


@pytest.mark.parametrize("complete", [True, False])
def test_strict_gemini_stream_is_unproven_when_the_parser_guard_is_not_in_effect(monkeypatch, complete):
    """Gemini never sets the wrapper's finish flag, so without the guard's record there is no evidence either way: refuse."""
    from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import ModelResponseIterator
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            monkeypatch.setattr(ModelResponseIterator, "chunk_parser", ModelResponseIterator.chunk_parser.__wrapped__)
            body = gemini_frame(candidates=[gemini_candidate("partial ")]) + gemini_frame(candidates=[gemini_candidate("answer", "STOP" if complete else None)])
            status, seen = await gemini_chunks(proxy, body)
            assert status == 502 and seen == []
    asyncio.run(run())


@pytest.mark.parametrize("complete", [True, False])
def test_strict_openrouter_stream_is_unproven_when_the_done_guard_is_not_in_effect(monkeypatch, complete):
    """The generic iterator's own finish flag is what the guard corrects: without the record, refuse instead of trusting it."""
    from litellm.llms.base_llm.base_model_iterator import BaseModelResponseIterator
    body = HELLO + (chunk_frame({}, "stop") if complete else "") + DONE
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            monkeypatch.setattr(BaseModelResponseIterator, "_handle_string_chunk", BaseModelResponseIterator._handle_string_chunk.__wrapped__)
            async with local_provider({"/v1/chat/completions": await sse_provider(body)}) as base:
                status, seen = await strict_stream(proxy, router_for(base, {"x": "openrouter/trusted-fixture"}))
                assert status == 502 and seen == []
    asyncio.run(run())


def test_person_is_not_among_the_entities_the_analyzer_is_asked_for(monkeypatch):
    """The analyzer only returns entity types it was asked for, so `pii_entities_config` is what keeps the English
    spaCy model from scoring ordinary Vietnamese words as PERSON at the same 0.85 it gives a real name. Nothing
    downstream filters by that config: LiteLLM anonymizes whatever comes back, so the ask is the whole control."""
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            data = {"model": "worker", "messages": [{"role": "user", "content": "a@example.com"}]}
            result = await proxy.pre_call_hook(auth(), data, "acompletion", guardrails_only=True)
            assert result["messages"][0]["content"] == "<EMAIL_ADDRESS>"
            assert ANALYZE_ENTITIES, "the hook never reached the analyzer"
            for entities in ANALYZE_ENTITIES:
                assert entities, "an unrestricted ask returns every entity the model knows, PERSON included"
                assert "PERSON" not in entities
    asyncio.run(run())


RAG_DEEP_REFUSED = [line for line in (__import__("pathlib").Path(__file__).with_name("fixtures") / "rag_deep_refused.txt")
                    .read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]


@pytest.mark.parametrize("text", RAG_DEEP_REFUSED, ids=lambda text: f"line{RAG_DEEP_REFUSED.index(text) + 3}")
def test_scholarly_text_is_not_a_secret(monkeypatch, text):
    """RAG Deep screening output was refused with content_blocked by a secret-shape rule (2026-10-29), so the filter
    was switched off for every caller. Scholarly text -- a commit hash, a long repository path, a hyphenated method
    name -- has to pass, while a real credential is still refused: the AWS documentation's example keys. A bare
    40-character secret is no longer one; it has to carry its label (owner's decision, 2026-12-01)."""
    from fastapi import HTTPException
    async def run():
        async with runtime(monkeypatch) as (_, hook):
            for secret in ("aws_access_key_id = AKIAIOSFODNN7EXAMPLE",
                           "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                           "AWS Secret Access Key: 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'"):
                with pytest.raises(HTTPException):
                    await hook.scan_text(secret)
            assert await hook.scan_text(text) == text
    asyncio.run(run())
