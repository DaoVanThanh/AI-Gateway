"""Small policy adapter over native LiteLLM classification and request lifecycles."""
from fastapi import HTTPException
import litellm
from provider_policy import incompatibility_reason
import asyncio

if not hasattr(asyncio.Task, "get_context"):
    raise RuntimeError("Gateway cancellation-safe native auth requires Python 3.12 or newer")

_pending_auth = set()

# Native ComplexityRouter calls the classifier with no max_tokens, and its 2 s timeout stops the wait, not the
# provider charge. The verdict is a one-field JSON object, so cap every classifier call at the adapter seam.
CLASSIFIER_MAX_OUTPUT_TOKENS = 1024


async def cancellation_safe_auth(native_auth, request, **kwargs):
    """Finish native auth's reservation transaction even when its caller cancels.

    Auth can await Redis after incrementing a budget but before publishing its
    reservation. Cancel only the caller, not that transaction. Sharing the current
    task context preserves native auth ContextVars (Python 3.12+ target runtime).
    """
    from litellm.proxy.spend_tracking.budget_reservation import release_unbound_budget_reservation
    cancelled = False
    async def authenticate():
        try:
            return await native_auth(request=request, **kwargs)
        finally:
            if cancelled:
                reservation = getattr(request.state, "budget_reservation", None)
                if isinstance(reservation, dict):
                    await release_unbound_budget_reservation(reservation)
    task = asyncio.create_task(authenticate(), context=asyncio.current_task().get_context())
    _pending_auth.add(task)
    def finished(done):
        _pending_auth.discard(done)
        if not done.cancelled():
            done.exception()  # Consume an abandoned auth error without logging credentials.
    task.add_done_callback(finished)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled = True
        # Do not extend the ingress deadline while native auth finishes. Only
        # authentication/cleanup continues, retained until its native I/O ends.
        raise


async def release_cancelled(state, data, auth):
    """Release what a cancelled native request still holds: its budget reservation (the input tokens stay billed) and its
    max_parallel_requests slot. Shielded, so a repeated cancellation cannot interrupt it. Both releases are idempotent,
    so a native cleanup that already ran makes this a no-op. No auth means no pre-call hook ran, so no slot was taken:
    the gateway hook, which records the auth, precedes native quota in the callback order."""
    from litellm.proxy import proxy_server
    from litellm.proxy.spend_tracking.budget_reservation import release_budget_reservation_on_cancel
    async def release():
        await release_budget_reservation_on_cancel(state.get("budget_reservation"))
        limiter = proxy_server.proxy_logging_obj.get_proxy_hook("parallel_request_limiter")
        if limiter is not None and auth is not None:
            await limiter.async_post_call_failure_hook(data, HTTPException(504, "Internal attempt cancelled"), auth)
    await asyncio.shield(release())


def auto_config(model_list):
    marker = next((d for d in model_list if d["model_name"] == "auto"), {})
    configured = marker.get("litellm_params", {}).get("complexity_router_config") or {}
    return {
        "classifier_llm_config": {"model": "gemini", "timeout_ms": 2000},
        "tiers": {"SIMPLE": "claude", "MEDIUM": "claude", "COMPLEX": "gemini", "REASONING": "gemini"},
        **configured,
    }


# Aliases the adapter drives itself: every attempt is re-checked against the key's allowlist and quota, a cancelled
# call is cleaned up, and the reply carries x-gateway-selected-model and x-gateway-attempts. An alias outside this set
# is passed to the native app untouched, which is why chat.* is named here even though it has no fallbacks to replay.
DIRECT_ALIASES = {"claude", "gemini", "sonnet", "chat.fast", "chat.critic", "chat.strong"}


def reported_attempts(headers, attempts):
    """How many upstream calls this answer cost: none when it came from cache.

    Counting the attempt prepared for a cached answer would tell a caller a provider had been reached, and billed,
    when the response came out of Redis -- and the count is the only thing a caller reconciling spend can act on."""
    served = dict(headers or []).get(b"x-gateway-cache", b"miss")
    return 0 if served not in (b"miss", b"") else attempts


def fallback_map(configured=None):
    """The declared fallback graph. A config without `router_settings.fallbacks` has none: standing in a
    hardcoded default here would route aliases somewhere the operator never asked for, and a Router built
    without the setting really does carry `fallbacks is None`."""
    return {k: v for group in (configured or []) for k, v in group.items()}


def compatible_tiers(data, allowed, configured=None):
    tiers = configured or auto_config([])["tiers"]
    candidates = [a for a in dict.fromkeys(tiers.values()) if a in allowed and not incompatibility_reason(a, data)]
    if not candidates:
        raise HTTPException(400, "No allowed model supports the requested parameters")
    return {tier: preferred if preferred in candidates else candidates[0] for tier, preferred in tiers.items()}


async def classify(router, complete, data, allowed):
    from litellm.router_strategy.complexity_router.complexity_router import ComplexityRouter
    config = auto_config(router.model_list)
    tiers = compatible_tiers(data, allowed, config["tiers"])
    class ClassifierCalls:
        def __getattr__(self, name):
            return getattr(router, name)
        async def acompletion(self, **kwargs):
            return await complete(**{**kwargs, "max_tokens": CLASSIFIER_MAX_OUTPUT_TOKENS})
        async def aresponses(self, **kwargs):
            # Native classifies an encrypted `input` task over Responses; __getattr__ would hand that to the raw
            # router: no gateway hook, no attempt accounting, no ceiling. Refuse it; native falls back to default_model.
            raise HTTPException(400, "Classifier Responses calls are not supported")
    strategy = ComplexityRouter("auto", ClassifierCalls(), complexity_router_config={
        "classifier_type": "llm", "classifier_llm_config": {**config["classifier_llm_config"], "timeout_ms": 2000},
        "classifier_fallback": "default_model", "default_model": tiers["SIMPLE"],
        "max_tokens_from_tier_model": False, "context_compaction": False,
        "deployment_affinity": False, "tiers": tiers,
    })
    result = await strategy.async_pre_routing_hook(model="auto", request_kwargs=dict(data), messages=data["messages"])
    return result.model, result.routing_decision


def retryable(error):
    # Only typed provider refusals/outages qualify. Gateway policy and quotas do not.
    return isinstance(error, (litellm.RateLimitError, litellm.Timeout, litellm.ServiceUnavailableError,
        litellm.APIConnectionError, litellm.ContentPolicyViolationError, litellm.ContextWindowExceededError))

# Acyclic public groups. Native LB still chooses a deployment within each group.
FALLBACKS = {"supervisor": ["worker", "gemini"], "worker": ["gemini"],
             "router": ["worker", "gemini"], "summarizer": ["worker", "gemini"],
             "fallback-probe": ["fallback-probe-fb1"]}


def deployment_identity(deployment):
    params = deployment.get("litellm_params", deployment)
    return (params.get("model"), params.get("api_base"))


async def permitted(alias, auth, router):
    from litellm.proxy.auth.auth_checks import can_key_call_resolved_model
    from litellm.proxy._types import ProxyException
    try:
        await can_key_call_resolved_model(alias, router.model_list, auth, router)
        return True
    except (HTTPException, ProxyException) as exc:
        if getattr(exc, "status_code", getattr(exc, "code", None)) in (401, 403, "401", "403"):
            return False
        raise


class RoutedNativeApp:
    """Replay finite attempts through the unchanged native ASGI auth/processor.

    No network loopback, SDK monkeypatch, credentials copy in metadata, or custom
    spend ledger. Every replay is a full native request and owns its own cleanup.
    """
    def __init__(self, native_app):
        self.native_app = native_app

    async def __call__(self, scope, receive, send):
        import asyncio
        import json
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        from gateway_hooks import client_request_context
        from litellm.proxy import proxy_server
        from litellm.proxy.spend_tracking.budget_reservation import release_unbound_budget_reservation

        context = client_request_context.get()
        router = proxy_server.llm_router
        # Only a request with no identity or no router keeps the bare native lifecycle. Everything else goes
        # through the adapter, because it owns the per-attempt allowlist and quota re-check, the attempt cap,
        # and the cancellation cleanup native does not do -- none of which may depend on an optional alias.
        if not context or router is None:
            return await self.native_app(scope, receive, send)
        event = await receive()
        data = json.loads(event["body"])
        original = data.get("model")
        # `auto` is optional. Without its marker there are no tiers and no classifier, and the hardcoded
        # defaults must not stand in for them.
        marker = any(d.get("model_name") == "auto" for d in router.model_list)
        profile = auto_config(router.model_list) if marker else None
        tier_models = set(profile["tiers"].values()) if profile else set()
        classifier_model = profile["classifier_llm_config"]["model"] if profile else None
        fallbacks = fallback_map(getattr(router, "fallbacks", None))
        # Protected aliases: the explicit ones, plus every source and every target of a fallback list.
        # Targets matter: `sonnet` is only ever a target, and `claude` appears in neither.
        routed = {*DIRECT_ALIASES, *tier_models, *fallbacks,
                  *(t for targets in fallbacks.values() for t in targets)}
        if marker:
            routed.add("auto")
        if original not in routed:
            async def replay_original():
                nonlocal event
                if event is not None:
                    result, event = event, None
                    return result
                return await receive()
            # Native does not release a cancelled request's slot or reservation itself; a replayed attempt gets that
            # cleanup, so this one does too, from inside the native task like the replayed one. Once a response has
            # started, native's own stream cleanup owns the release.
            scope, started = {**scope, "state": {}}, False
            async def send_started(message):
                nonlocal started
                started = started or message["type"] == "http.response.start"
                await send(message)
            try:
                return await self.native_app(scope, replay_original, send_started)
            except asyncio.CancelledError:
                if not started:
                    await release_cancelled(scope["state"], data, context.get("auth"))
                raise
        path = scope["path"].removeprefix("/v1")
        if original == "auto" and path != "/chat/completions":
            return await JSONResponse({"error": "auto supports chat completions only"}, 400)(scope, receive, send)

        async def request_for(payload, target_path=None):
            child_scope = {**scope, "state": {}, "path": target_path or scope["path"]}
            child_scope["raw_path"] = child_scope["path"].encode()
            first = True
            async def child_receive():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}
                return await receive()
            return Request(child_scope, child_receive)

        # Published before admission: an alias the key may not call, a key over budget or input the scanner blocks
        # is refused below, and those refusals can say zero honestly. Leaving it until after them sent them out with
        # no count at all, which a caller must read as "possibly sent".
        state = {"visited": set(), "attempts": 0, "origin": original}
        context["telemetry_routing"] = state
        request = await request_for(data)
        try:
            # Public alias admission, before classification. This does not run the
            # quota prehook: only actual native inference attempts consume RPM.
            auth = await cancellation_safe_auth(proxy_server.user_api_key_auth, request,
                api_key=request.headers.get("authorization"),
                azure_api_key_header=request.headers.get("api-key"),
                anthropic_api_key_header=request.headers.get("x-api-key"),
                google_ai_studio_api_key_header=request.headers.get("x-goog-api-key"),
                azure_apim_header=None, custom_litellm_key_header=None)
            await proxy_server.proxy_logging_obj.pre_call_hook(auth, data, "acompletion", guardrails_only=True)
        except Exception as exc:
            status = getattr(exc, "status_code", 403)
            return await JSONResponse({"error": "Routing admission rejected"}, status)(scope, receive, send)
        finally:
            reservation = getattr(request.state, "budget_reservation", None)
            if isinstance(reservation, dict):
                await release_unbound_budget_reservation(reservation)
        # The mandatory prehook may add server metadata; rebuild each child from
        # client fields only. Each native request regenerates its own auth metadata.
        from gateway_app import CLIENT_FIELDS
        data = {k: v for k, v in data.items() if k in CLIENT_FIELDS}
        data.pop("user", None)
        allowed = set()
        try:
            for alias in {original, *([classifier_model] if classifier_model else []), *tier_models, *fallbacks.get(original, [])}:
                if await permitted(alias, auth, router):
                    allowed.add(alias)
        except Exception as exc:
            return await JSONResponse({"error": "Routing admission rejected"}, getattr(exc, "status_code", 503))(scope, receive, send)

        async def attempt(payload, *, classifier=False, forward=None):
            child = {**context, "routing": state, "classifier": classifier, "failure": None,
                     "attempt_group": payload["model"]}
            token = client_request_context.set(child)
            start, chunks, buffered_bytes = None, [], 0
            req = await request_for(payload, "/v1/chat/completions" if classifier else None)
            async def capture(message):
                nonlocal start, buffered_bytes
                if message["type"] == "http.response.start":
                    start = message
                    if forward is not None and start["status"] < 400:
                        state["emitted"] = True
                        headers = list(start.get("headers", [])) + [
                            (b"x-gateway-selected-model", payload["model"].encode()),
                            (b"x-gateway-attempts", str(reported_attempts(start.get("headers", []), state["attempts"])).encode())]
                        if original == "auto":
                            headers = [(k, v) for k, v in headers if k.lower() != b"x-gateway-classifier-complete"]
                            headers.append((b"x-gateway-classifier-complete",
                                            b"true" if state.get("classifier_complete") else b"false"))
                        await forward({**message, "headers": headers})
                elif start is not None and start["status"] < 400 and forward is not None:
                    await forward(message)
                    state["finished"] = not message.get("more_body", False)
                else:
                    buffered_bytes += len(message.get("body", b""))
                    if buffered_bytes > 2 * 1024 * 1024:
                        raise HTTPException(502, "Internal response exceeds buffer limit")
                    chunks.append(message.get("body", b""))
            async def run_native():
                try:
                    await self.native_app(req.scope, req.receive, capture)
                except asyncio.CancelledError:
                    if not state.get("emitted"):
                        # Run inside the native task: quota can be acquired before
                        # our deployment hook. Native stash/idempotency owns release.
                        await release_cancelled(req.scope["state"], child.get("native_attempt_data", payload), child.get("auth", auth))
                    raise
            try:
                # Every replay isolates native limiter/reservation ContextVars.
                await asyncio.create_task(run_native())
                return start, b"".join(chunks), child["failure"]
            finally:
                reservation = getattr(req.state, "budget_reservation", None)
                if isinstance(reservation, dict):
                    await release_unbound_budget_reservation(reservation)
                client_request_context.reset(token)

        fatal = None
        async def classifier_call(**kwargs):
            nonlocal fatal
            payload = {k: v for k, v in kwargs.items() if k in CLIENT_FIELDS}
            payload["stream"] = False
            response, raw, failure = await attempt(payload, classifier=True)
            if response["status"] >= 400:
                error = failure or HTTPException(response["status"], "Classifier request rejected")
                if not retryable(error):
                    fatal = error
                raise error
            result = json.loads(raw)
            state["classifier_complete"] = bool(result.get("usage"))
            return litellm.ModelResponse(**result)

        try:
            if original == "auto":
                if classifier_model not in allowed:
                    raise HTTPException(403, "Classifier model not allowed")
                selected, reason = await classify(router, classifier_call, data, allowed)
                if fatal is not None:
                    raise fatal
                state["reason"] = {k: reason[k] for k in ("cause", "tier", "classifier_failure_reason") if k in reason}
                sequence = [selected, *sorted(tier_models - {selected})]
            else:
                sequence = [original, original, *fallbacks.get(original, [])]
            last = None
            for alias in sequence:
                if state["attempts"] >= 3:
                    break
                if alias not in allowed or incompatibility_reason(alias, data):
                    continue
                available = [d for d in router.model_list if d["model_name"] == alias
                             and deployment_identity(d) not in state["visited"]]
                if not available:
                    continue
                before = state["attempts"]
                result = await attempt({**data, "model": alias}, forward=send)
                if result[0]["status"] < 400:
                    return
                last = result
                # Native auth/quotas/guardrails reject before deployment; never
                # turn those denials into provider failover.
                if state["attempts"] == before or not retryable(result[2]):
                    break
            if last:
                await send(last[0])
                await send({"type": "http.response.body", "body": last[1], "more_body": False})
            else:
                await JSONResponse({"error": "No allowed compatible deployment"}, 400)(scope, receive, send)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if state.get("emitted"):
                if "boundary_outcome" in context:
                    context["boundary_outcome"]["failure_status"] = getattr(exc, "status_code", 502)
                if not state.get("finished"):
                    await send({"type": "http.response.body", "body": b'data: {"error":{"message":"Upstream stream failed"}}\n\n', "more_body": False})
                return
            status = getattr(exc, "status_code", 503)
            await JSONResponse({"error": "Routing request rejected"}, status)(scope, receive, send)
