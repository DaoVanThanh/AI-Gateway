"""Routing behavior: typed fallback admission, load-balancing profiles, client disconnects and quota release.

The `auto` alias is gone (owner decision; see docs/providers.md), and so are its tests. The replay adapter no longer
depends on it: it engages for any request that has an identity and a router, so no fixture needs to name a deployment
`auto` to switch it on. A fixture that did would hide exactly the regression removing the alias caused."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


@pytest.fixture(autouse=True)
def isolate_native_router_callbacks():
    import litellm
    callbacks = list(litellm.callbacks)
    try:
        yield
    finally:
        litellm.callbacks = callbacks


def test_typed_fallback_admission():
    from gateway_routing import retryable
    import litellm
    common = {"message": "fixture", "model": "x", "llm_provider": "openai"}
    for cls in (litellm.RateLimitError, litellm.Timeout, litellm.ServiceUnavailableError, litellm.ContentPolicyViolationError, litellm.ContextWindowExceededError):
        assert retryable(cls(**common))
    for exc in (litellm.AuthenticationError(**common), litellm.BadRequestError(**common), HTTPException(429, "tenant quota"), HTTPException(400, "gateway policy")):
        assert not retryable(exc)


def test_protocol_json_schema_enum_is_not_user_content(monkeypatch):
    from gateway_hooks import GatewayPolicyHook
    from fastapi import HTTPException
    hook = GatewayPolicyHook()
    async def scanner(text, reject_pii=False):
        if text == "json_schema" and reject_pii:
            raise HTTPException(400, "fixture detector false positive on protocol enum")
        return text
    monkeypatch.setattr(hook, "scan_text", scanner)
    result = asyncio.run(hook.scan_value({"type": "json_schema", "json_schema": {"name": "classifier", "schema": {"type": "object"}}}))
    assert result["type"] == "json_schema"


@pytest.mark.parametrize("strategy", ["usage-based-routing-v2", "simple-shuffle", "least-busy", "latency-based-routing", "cost-based-routing"])
def test_native_load_balancing_profiles_select_only_live_deployments(strategy):
    from pathlib import Path
    import yaml
    from litellm import Router
    profile = yaml.safe_load((Path(__file__).resolve().parents[1] / "ops/routing-profiles.yaml").read_text())[strategy]
    router = Router(model_list=[{"model_name": "worker", "litellm_params": {
        "model": "openai/gpt-4o-mini", "api_key": "fake", "api_base": "http://127.0.0.1:9/" + str(i),
        "rpm": 100, "tpm": 10000, "input_cost_per_token": .000001 * (i+1), "output_cost_per_token": .000002}} for i in range(2)], **profile)
    async def run():
        selected = await router.async_get_available_deployment(model="worker", messages=[{"role": "user", "content": "hello"}], request_kwargs={})
        assert selected in router.model_list
    asyncio.run(run())


def test_native_config_loader_uses_same_trusted_context():
    from pathlib import Path
    from litellm.proxy.types_utils.utils import get_instance_fn
    from gateway_hooks import client_request_context
    config = Path(__file__).resolve().parents[1] / "src/config.yaml"
    loaded = get_instance_fn("gateway_hooks.proxy_handler_instance", str(config))
    assert loaded.async_pre_call_hook.__globals__["client_request_context"] is client_request_context
    context = {"started": 123.5, "original_request_hash": "original-hash", "user": "ephemeral",
               "routing": {"attempts": 2, "visited": {("provider/model", None)}}}
    token = client_request_context.set(context)
    try:
        assert loaded.async_pre_call_hook.__globals__["client_request_context"].get() is context
    finally:
        client_request_context.reset(token)


@pytest.mark.parametrize("model", ["anthropic/claude-haiku-5-5", "gemini/gemini-3.8-flash"])
def test_official_provider_transport_does_not_retry_when_adapter_disables_it(model):
    from aiohttp import web
    import litellm
    async def run():
        calls = []
        async def fail(request):
            calls.append(request.path)
            return web.json_response({"error": {"message": "fixture unavailable", "type": "overloaded_error", "code": 503, "status": "UNAVAILABLE"}}, status=503)
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", fail)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            with pytest.raises(Exception):
                await litellm.acompletion(model=model, api_key="fixture-only", api_base=base,
                    messages=[{"role": "user", "content": "hello"}], num_retries=0, max_retries=0,
                    timeout=3, caching=False)
            assert len(calls) == 1, f"Expected one wire attempt; observed {len(calls)}"
        finally:
            await runner.cleanup()
    asyncio.run(run())


def test_routed_stream_failure_never_sends_second_response_or_retries(monkeypatch):
    import time
    from gateway_routing import RoutedNativeApp
    import gateway_routing
    from gateway_hooks import client_request_context
    from litellm.proxy import proxy_server
    from litellm.proxy._types import UserAPIKeyAuth
    # Routes are declared, not inherited from a default: an undeclared graph is empty.
    router = SimpleNamespace(model_names=["worker", "gemini"], fallbacks=[{"worker": ["gemini"]}], model_list=[
        {"model_name": a, "litellm_params": {"model": "openai/" + a}} for a in ("worker", "gemini")])
    async def auth(*args, **kwargs): return UserAPIKeyAuth()
    async def pre(*args, **kwargs): return args[1]
    async def permit(*args): return True
    monkeypatch.setattr(proxy_server, "llm_router", router)
    monkeypatch.setattr(proxy_server, "user_api_key_auth", auth)
    monkeypatch.setattr(proxy_server, "proxy_logging_obj", SimpleNamespace(pre_call_hook=pre))
    monkeypatch.setattr(gateway_routing, "permitted", permit)
    calls, outgoing = [], []
    async def native(scope, receive, send):
        calls.append(json.loads((await receive())["body"]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'data: {"delta":"partial"}\n\n', "more_body": True})
        raise RuntimeError("fixture stream failed")
    async def run():
        outcome = {}
        token = client_request_context.set({"started": time.monotonic(), "user": None, "original_request_hash": "fixture", "boundary_outcome": outcome})
        async def receive(): return {"type": "http.request", "body": b'{"model":"worker","messages":[],"stream":true}'}
        async def send(event): outgoing.append(event)
        try:
            await RoutedNativeApp(native)({"type":"http", "method":"POST", "path":"/v1/chat/completions", "headers":[], "query_string": b""}, receive, send)
            assert outcome == {"failure_status": 502}
        finally:
            client_request_context.reset(token)
    asyncio.run(run())
    assert len(calls) == 1
    assert len([e for e in outgoing if e["type"] == "http.response.start"]) == 1
    assert outgoing[-1].get("more_body") is False


def test_fallback_configuration_matches_finite_adapter_and_has_no_cycle():
    from pathlib import Path
    import yaml
    from gateway_routing import fallback_map
    settings = yaml.safe_load((Path(__file__).resolve().parents[1] / "src/config.yaml").read_text(encoding="utf-8"))["router_settings"]
    graph = {k:v for rule in settings["fallbacks"] for k,v in rule.items()}
    assert fallback_map(settings["fallbacks"]) == graph
    assert graph["worker"] == ["sonnet"] and graph["supervisor"] == ["worker", "sonnet"]
    assert not {"claude", "gemini", "sonnet"}.intersection(graph) and settings["num_retries"] == 0
    def visit(node, ancestors):
        assert node not in ancestors
        for target in graph.get(node, []): visit(target, ancestors | {node})
    for node in graph: visit(node, set())


# ---- what survives a client disconnect --------------------------------------------------------------------------
STREAM_BODY = b'{"model":"worker","messages":[],"stream":true}'
PLAIN_BODY = b'{"model":"worker","messages":[]}'


def drive_boundary(monkeypatch, native, body, *, hangup, closed, timeout=5, grace=30):
    """Run GatewayBoundary around `native`: the client posts `body`, then hangs up once the `hangup` event is set (a
    native that never sets it leaves the client connected). Returns (seconds the boundary took, sent events, telemetry,
    whether `closed` was already set when the boundary returned: loop shutdown would cancel anything left running)."""
    import time
    import gateway_app
    emitted = []
    monkeypatch.setattr(gateway_app.telemetry, "emit", emitted.append)
    monkeypatch.setattr(gateway_app, "REQUEST_TIMEOUT_SECONDS", timeout)
    monkeypatch.setattr(gateway_app, "DISCONNECT_GRACE_SECONDS", grace)
    async def run():
        first = True
        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": body, "more_body": False}
            await hangup.wait()
            return {"type": "http.disconnect"}
        sent = []
        async def send(event): sent.append(event)
        started = time.monotonic()
        await asyncio.wait_for(gateway_app.GatewayBoundary(native)(
            {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}, receive, send), timeout + 3)
        return time.monotonic() - started, sent, closed.is_set()
    elapsed, sent, was_closed = asyncio.run(run())
    return elapsed, sent, emitted, was_closed


def test_stream_hangup_while_buffering_the_first_chunk_closes_the_provider_stream(monkeypatch):
    """Native closes the provider stream itself when it sees the disconnect during its first-chunk wait, but only if the
    boundary has not cancelled it first. Strict policy lives in that wait until the whole answer is scanned, so the
    old immediate cancel left the provider call generating (and billed) for a client that was gone."""
    from litellm.proxy.common_request_processing import _ClientDisconnectedBeforeFirstChunk, _buffer_first_chunk_honoring_disconnect
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    hangup, closed = asyncio.Event(), asyncio.Event()
    async def provider_stream():
        try:
            await asyncio.sleep(.05)  # native is parked in its first-chunk wait when the client goes away
            hangup.set()
            await asyncio.Event().wait()
            yield "no first chunk yet"
        finally:
            closed.set()
    async def native(scope, receive, send):
        await receive()
        try:
            await _buffer_first_chunk_honoring_disconnect(provider_stream(), Request(scope, receive))
        except _ClientDisconnectedBeforeFirstChunk:  # create_response answers it with a 499 nobody reads
            await JSONResponse({"error": "client disconnected"}, 499)(scope, receive, send)
    _, _, emitted, was_closed = drive_boundary(monkeypatch, native, STREAM_BODY, hangup=hangup, closed=closed)
    assert was_closed, "the provider stream must be closed before the boundary lets go of native"
    assert emitted[-1]["status"] == 499 and emitted[-1]["outcome"] == "failure", "a hang-up is never relabelled"


@pytest.mark.parametrize("body,timeout,hangs_up,status", [
    # nothing in native listens for a disconnect on a plain request: cancel at once
    pytest.param(PLAIN_BODY, 5, True, 499, id="plain-request-is-cancelled-at-once"),
    # the grace is cut off by the total deadline, never added to it
    pytest.param(STREAM_BODY, .3, True, 499, id="stream-grace-ends-at-the-deadline"),
    pytest.param(STREAM_BODY, .3, False, 504, id="deadline-has-no-grace"),
])
def test_hangup_grace_is_for_streams_only_and_never_outlasts_the_deadline(monkeypatch, body, timeout, hangs_up, status):
    hangup, closed = asyncio.Event(), asyncio.Event()
    async def native(scope, receive, send):  # never looks at receive() again
        await receive()
        if hangs_up:
            hangup.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    elapsed, sent, emitted, was_closed = drive_boundary(monkeypatch, native, body, hangup=hangup, closed=closed, timeout=timeout)
    assert was_closed and emitted[-1]["status"] == status
    assert elapsed < .6, f"a 30 s grace must not delay cancellation past the deadline ({elapsed:.2f}s)"
    assert bool(sent) is not hangs_up, "a client that hung up gets no response; a deadline gets exactly the 504"


def test_delivered_stream_is_not_held_for_the_grace_while_native_tail_work_runs(monkeypatch):
    hangup, closed = asyncio.Event(), asyncio.Event()
    async def native(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": False})
        hangup.set()  # servers report the disconnect as soon as the response has been delivered
        try:
            await asyncio.Event().wait()  # tail work
        finally:
            closed.set()
    elapsed, _, emitted, was_closed = drive_boundary(monkeypatch, native, STREAM_BODY, hangup=hangup, closed=closed)
    assert was_closed and elapsed < .6
    assert emitted[-1]["status"] == 200 and emitted[-1]["outcome"] == "success", "a delivered reply is not turned into a 499"


class NativeQuota:
    """The real native max_parallel_requests limiter behind RoutedNativeApp, with one native request that takes a slot,
    then holds ("hold", "stream") or answers. A request's end is reported as the status its client would see."""
    def __init__(self, monkeypatch, alias):
        import gateway_routing
        from pathlib import Path
        import yaml
        from litellm import Router
        from litellm.caching.caching import DualCache
        from litellm.proxy import proxy_server
        from litellm.proxy.spend_tracking import budget_reservation
        from litellm.proxy.utils import ProxyLogging
        self.alias, self.held, self.released, self.sequence = alias, asyncio.Queue(), [], 0
        config = yaml.safe_load((Path(__file__).resolve().parents[1] / "src/config.yaml").read_text(encoding="utf-8"))
        monkeypatch.setattr(proxy_server, "general_settings", config["general_settings"])
        proxy = ProxyLogging(user_api_key_cache=DualCache())
        proxy._add_proxy_hooks()
        self.limiter = proxy.get_proxy_hook("parallel_request_limiter")

        router = Router(model_list=[{"model_name": name, "litellm_params": {"model": "openai/gpt-4o-mini", "api_key": "fake"}}
                                    for name in (alias, "sonnet")],
                        fallbacks=[{"worker": ["sonnet"]}])
        async def auth(*args, **kwargs): return self.key()
        async def pre(*args, **kwargs): return args[1]
        async def permit(*args): return True
        async def release(reservation): self.released.append(reservation)
        monkeypatch.setattr(proxy_server, "llm_router", router)
        monkeypatch.setattr(proxy_server, "user_api_key_auth", auth)
        monkeypatch.setattr(proxy_server, "proxy_logging_obj", SimpleNamespace(pre_call_hook=pre, get_proxy_hook=proxy.get_proxy_hook))
        monkeypatch.setattr(gateway_routing, "permitted", permit)
        monkeypatch.setattr(budget_reservation, "release_budget_reservation_on_cancel", release)

    @staticmethod
    def key():
        from litellm.proxy._types import UserAPIKeyAuth
        return UserAPIKeyAuth(api_key="hashed-key", token="hashed-key", max_parallel_requests=1)

    async def native(self, scope, receive, send):
        from gateway_hooks import client_request_context
        from starlette.requests import Request
        data = json.loads((await receive())["body"])
        auth = self.key()
        client_request_context.get().update(auth=auth)  # the gateway pre-call hook does this before native quota runs
        self.sequence += 1
        Request(scope).state.budget_reservation = {"request": self.sequence, "finalized": False}  # native auth does this
        await self.limiter.async_pre_call_hook(user_api_key_dict=auth, cache=None, data=data, call_type="acompletion")
        content = data["messages"][0]["content"]
        if content == "stream":
            await send({"type": "http.response.start", "status": 200, "headers": []})
        if content in ("hold", "stream"):
            await self.held.put(self.sequence)
            await asyncio.Event().wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    async def request(self, content):
        import time
        from gateway_hooks import client_request_context
        from gateway_routing import RoutedNativeApp
        client_request_context.set({"started": time.monotonic(), "user": None, "original_request_hash": "fixture"})
        sent = []
        async def receive(): return {"type": "http.request", "body": json.dumps(
            {"model": self.alias, "messages": [{"role": "user", "content": content}]}).encode()}
        async def send(event): sent.append(event)
        try:
            await RoutedNativeApp(self.native)({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                                                "headers": [], "query_string": b""}, receive, send)
        except HTTPException as exc:
            return exc.status_code
        return sent[0]["status"]

    async def start(self, content="hold"):
        """A request that is in flight and holds its slot."""
        task = asyncio.create_task(self.request(content))
        await asyncio.wait_for(self.held.get(), 3)
        return task


# embed.default is outside the routed set (the bypass branch); worker goes through the replayed attempts.
@pytest.mark.parametrize("alias", ["embed.default", "worker"])
def test_cancelled_request_frees_its_quota_slot_and_budget_reservation_exactly_once(monkeypatch, alias):
    async def run():
        quota = NativeQuota(monkeypatch, alias)
        for cycle in range(2):  # two cycles catch both a leaked slot and a double release
            try:
                task = await quota.start()
            except TimeoutError:
                pytest.fail(f"cycle {cycle}: the quota slot must come back after a client cancels")
            assert await quota.request("probe") == 429, f"cycle {cycle}: one request in flight occupies exactly one slot"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert [r["request"] for r in quota.released] == [1, 3], "each cancelled request releases its own reservation once"
    asyncio.run(run())


@pytest.mark.parametrize("alias", ["embed.default", "worker"])
def test_cancellation_cleanup_cannot_itself_be_cancelled(monkeypatch, alias):
    async def run():
        quota = NativeQuota(monkeypatch, alias)
        release, entered, gate = quota.limiter._release_stashed_parallel_slot, asyncio.Event(), asyncio.Event()
        async def slow_release(*args, **kwargs):
            entered.set()
            await gate.wait()
            return await release(*args, **kwargs)
        monkeypatch.setattr(quota.limiter, "_release_stashed_parallel_slot", slow_release)
        task = await quota.start()
        task.cancel()
        await asyncio.wait_for(entered.wait(), 3)  # the cleanup is running and blocked
        task.cancel()  # a repeated disconnect/deadline cancellation arrives while it runs
        await asyncio.gather(task, return_exceptions=True)
        gate.set()
        for _ in range(30):
            if await quota.request("free") == 200:
                return
            await asyncio.sleep(.05)
        pytest.fail("the slot stayed held: the second cancellation interrupted the cleanup")
    asyncio.run(run())


@pytest.mark.parametrize("alias", ["embed.default", "worker"])
def test_cancel_after_the_response_started_is_left_to_native_stream_cleanup(monkeypatch, alias):
    """Native's stream cleanup is the single owner of the slot and reservation once a stream is running, so it can bill
    the partial output; a second release from the adapter would race it."""
    async def run():
        quota = NativeQuota(monkeypatch, alias)
        task = await quota.start("stream")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert quota.released == []
        assert await quota.request("probe") == 429
    asyncio.run(run())


def routed_fixture(monkeypatch, aliases, fallbacks, *, allow=None, visit=True):
    """The adapter driven over a fake native pipeline. The fake records the attempt and the deployment the way the
    deployment hook does, because an attempt that never reached a deployment is a policy refusal and must not fail
    over. `allow` narrows the allowlist; everything not in it is refused before any upstream call."""
    import time, litellm
    from gateway_routing import RoutedNativeApp, deployment_identity
    import gateway_routing
    from gateway_hooks import client_request_context
    from litellm.proxy import proxy_server
    from litellm.proxy._types import UserAPIKeyAuth
    model_list = [{"model_name": a, "litellm_params": {"model": "openai/" + a}} for a in aliases]
    router = SimpleNamespace(model_names=list(aliases), fallbacks=fallbacks, model_list=model_list)
    permitted = set(aliases) if allow is None else set(allow)
    async def auth(*args, **kwargs): return UserAPIKeyAuth()
    async def pre(*args, **kwargs): return args[1]
    async def permit(alias, *args): return alias in permitted
    monkeypatch.setattr(proxy_server, "llm_router", router)
    monkeypatch.setattr(proxy_server, "user_api_key_auth", auth)
    monkeypatch.setattr(proxy_server, "proxy_logging_obj", SimpleNamespace(pre_call_hook=pre))
    monkeypatch.setattr(gateway_routing, "permitted", permit)
    seen, outgoing = [], []
    async def native(scope, receive, send):
        model = json.loads((await receive())["body"])["model"]
        seen.append(model)
        child = client_request_context.get()
        child["routing"]["attempts"] += 1
        if visit:
            child["routing"]["visited"].add(deployment_identity(next(d for d in model_list if d["model_name"] == model)))
        if model != "sonnet":
            child["failure"] = litellm.ServiceUnavailableError("fixture upstream down", llm_provider="openai", model=model)
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b'{"error":"upstream down"}'})
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"choices":[]}'})
    async def run():
        token = client_request_context.set({"started": time.monotonic(), "user": None,
                                            "original_request_hash": "fixture", "boundary_outcome": {}})
        async def receive(): return {"type": "http.request", "body": b'{"model":"worker","messages":[]}'}
        async def send(event): outgoing.append(event)
        try:
            await RoutedNativeApp(native)({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                                           "headers": [], "query_string": b""}, receive, send)
        finally:
            client_request_context.reset(token)
    asyncio.run(run())
    return seen, [e for e in outgoing if e["type"] == "http.response.start"]


def test_adapter_still_replays_fallbacks_without_an_auto_marker(monkeypatch):
    """Dropping the `auto` alias must not switch the replay adapter off. The adapter owns the per-attempt allowlist
    re-check, the attempt cap and the cancellation cleanup native does not do, so none of it may hang off an optional
    alias."""
    seen, start = routed_fixture(monkeypatch, ("worker", "sonnet"), [{"worker": ["sonnet"]}])
    assert seen and seen[0] == "worker" and "sonnet" in seen, f"the adapter must replay the fallback itself, saw {seen}"
    assert len(start) == 1 and start[0]["status"] == 200
    headers = {k.decode().lower(): v.decode() for k, v in start[0].get("headers", [])}
    assert headers.get("x-gateway-selected-model") == "sonnet", headers
    assert headers.get("x-gateway-attempts"), "the adapter reports how many attempts it made"


def test_a_fallback_target_outside_the_allowlist_is_never_called(monkeypatch):
    """The point of replaying attempts in the gateway is that every one of them is re-checked. A tenant that may call
    `worker` but not `sonnet` must not reach Sonnet just because a fallback list names it."""
    seen, start = routed_fixture(monkeypatch, ("worker", "sonnet"), [{"worker": ["sonnet"]}], allow={"worker"})
    assert "sonnet" not in seen, f"a refused alias must never reach the provider, saw {seen}"
    assert len(start) == 1 and start[0]["status"] >= 400, "the caller gets the failure, not someone else's model"


def test_the_three_attempt_cap_holds_however_long_the_fallback_list_is(monkeypatch):
    """Four candidates, three upstream calls: the cap is the gateway's, not the provider's."""
    seen, _ = routed_fixture(monkeypatch, ("worker", "gemini", "router", "sonnet"),
                             [{"worker": ["gemini", "router", "sonnet"]}])
    assert len(seen) == 3, f"at most three upstream attempts, saw {seen}"
    assert "sonnet" not in seen, f"the fourth candidate is never reached, saw {seen}"


def test_a_cached_answer_reports_no_upstream_call():
    """Found by the RAG spikes on the stage: a second identical request came back from l1 with the count still
    reading 1, so a caller reconciling spend would look for a charge that was never made. The cache header is the
    only thing that distinguishes the two, and it is already on the response when the count is written."""
    from gateway_routing import reported_attempts
    assert reported_attempts([(b"x-gateway-cache", b"l1")], 1) == 0
    assert reported_attempts([(b"x-gateway-cache", b"l2")], 2) == 0
    assert reported_attempts([(b"x-gateway-cache", b"miss")], 1) == 1
    assert reported_attempts([(b"x-gateway-cache", b"")], 3) == 3, "an empty header is not a hit"
    assert reported_attempts([], 2) == 2, "no cache header at all means the answer came from upstream"


def test_the_chat_aliases_are_never_cached():
    """Their prompts carry tenant document text, and that client's policy forbids caching chat at all. The team's
    cache_mode does not get a say: a request for one of these aliases is marked no-cache before it reaches native."""
    from gateway_cache import NEVER_CACHE, prepare_cache

    class Auth:
        team_metadata = {"cache_mode": "exact", "guardrail_policy": "standard"}
        api_key = team_id = user_id = end_user_id = None

    assert {"chat.fast", "chat.critic", "chat.strong"} <= NEVER_CACHE
    for alias, cached in (("chat.fast", False), ("chat.critic", False), ("chat.strong", False), ("worker", True)):
        data = {"model": alias, "messages": [{"role": "user", "content": "hi"}]}
        context = {}
        prepare_cache(context, Auth(), data, "acompletion")
        assert context["cache_prepared"]["enabled"] is cached, alias
        assert ("cache" in data) is not cached, f"{alias} must carry the no-cache marker"
