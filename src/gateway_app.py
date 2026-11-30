"""Early admission wrapper around the unchanged native LiteLLM app/lifespan.

Run with CONFIG_FILE_PATH=/gateway/config.yaml python -m uvicorn gateway_app:app.
"""
import asyncio
import json
import hashlib
import re
import time
from urllib.parse import parse_qsl
from starlette.responses import JSONResponse
from fastapi import HTTPException
from gateway_hooks import client_request_context
from gateway_telemetry import handler as telemetry, install_metadata_logging

install_metadata_logging()

INFERENCE_PATHS = {"/chat/completions", "/completions", "/embeddings", "/responses", "/messages", "/rerank"}
REQUEST_TIMEOUT_SECONDS = 120
DISCONNECT_GRACE_SECONDS = 1
ADMIN_PREFIXES = ("/key/", "/team/", "/user/", "/organization/", "/customer/", "/spend/", "/budget/", "/ui", "/sso/", "/login", "/logout")
UI_ASSET_PREFIX = "/litellm-asset-prefix/_next/"
READ_PATHS = {
    "/models", "/model/info", "/v2/model/info", "/health/liveliness",
    "/health/readiness", "/health/services", "/metrics", "/get_image", "/get_favicon",
    # Read requests made by the pinned native Admin UI; native auth still applies.
    "/get/ui_settings", "/get/ui_theme_settings", "/litellm/.well-known/litellm-ui-config",
    "/health/license", "/health/readiness/details", "/v2/user/info", "/public/litellm_blog_posts",
    "/gateway/daily/activity", "/get/user_banner", "/api/plugins", "/get/latest_release_info",
    "/config/list", "/public/litellm_model_cost_map", "/credentials",
}
# Exact native paths used by the pinned 1.106.0 UI, including its real /v1 routes.
# Do not use prefix admission: adjacent management routes can execute models/tools.
ADMIN_READ_PATHS = {
    "/.well-known/litellm-ui-config", "/access_group/list", "/alerting/settings",
    "/auto_router/benchmarks", "/cache/settings", "/callbacks/configs", "/claude-code/plugins",
    "/cloudzero/settings", "/config/block_requests_for_models_without_pricing",
    "/config/cost_discount_config", "/config/cost_margin_config", "/config/field/info",
    "/config/pass_through_endpoint", "/config_overrides/cyberark", "/config_overrides/hashicorp_vault",
    "/coordination_redis/settings", "/cost_optimization/prompt_caching/requests", "/email/event_settings",
    "/get/config/callbacks", "/get/default_team_settings", "/get/internal_user_settings",
    "/get/mcp_semantic_filter_settings", "/get/mcp_tool_search_settings", "/get/sso_settings",
    "/get/websearch_interception_settings", "/global/activity/cache_hits", "/guardrails/list",
    "/guardrails/submissions", "/guardrails/ui/add_guardrail_settings", "/guardrails/ui/provider_specific_params",
    "/guardrails/usage/overview", "/health/latest", "/lens", "/lens/datasets", "/lens/signals",
    "/lens/service", "/lens/activity/available",
    "/management/v1/budgets", "/model-insights", "/model/cost_map/source", "/model_group/info",
    "/policies/attachments/list", "/policies/list", "/policy/templates", "/project/list", "/prompts/list",
    "/public/agents/fields", "/public/model_hub/info", "/public/providers/fields", "/router/fields",
    "/router/settings", "/schedule/model_cost_map_reload/status", "/search_tools/list",
    "/search_tools/ui/available_providers", "/tag/daily/activity/aggregated", "/tag/list", "/tag/summary",
    "/v1/access_group", "/v1/agents", "/v1/indexes", "/v1/mcp/network/client-ip", "/v1/mcp/server",
    "/v1/mcp/server/submissions", "/v1/mcp/sessions", "/v1/mcp/toolset", "/v1/mcp/user-env-vars/status",
    "/v1/memory", "/v1/tool/list", "/v1/tool/spend", "/v1/traces", "/v1/traces/agents",
    "/v1/workflows/runs", "/v2/guardrails/list", "/v2/team/list", "/vector_store/list",
    "/health/history", "/guardrails/usage/logs",
    "/global/activity", "/global/activity/model", "/global/activity/exceptions",
    "/global/activity/exceptions/deployment", "/global/spend", "/global/spend/keys",
    "/global/spend/teams", "/global/spend/models", "/global/spend/provider", "/global/spend/tags",
    "/global/spend/all_tag_names", "/global/spend/logs", "/global/spend/report", "/global/all_end_users",
}
ADMIN_DETAIL_READ = re.compile(
    r"/(?:guardrails/usage/detail/[^/]+|guardrails/[^/]+/info|prompts/[^/]+/(?:info|versions)"
    r"|credentials/by_name/.+|credentials/by_model/[^/]+)"
)
RESERVED = {"api_base", "base_url", "api_key", "api_version", "custom_llm_provider", "deployment",
    "deployment_id", "model_info", "model_list", "model_group", "model_group_alias", "router",
    "fallbacks", "default_fallbacks", "context_window_fallbacks", "content_policy_fallbacks",
    "num_retries", "max_retries", "retry_policy", "retry_after", "timeout", "request_timeout", "stream_timeout",
    "cache", "caching", "cache_control", "ttl", "cache_key", "preset_cache_key", "guardrails", "guardrail_config",
    "metadata", "litellm_metadata", "litellm_params", "proxy_server_request", "user_api_key_dict",
    "mock_response", "mock_testing_fallbacks", "drop_params", "allowed_openai_params", "additional_drop_params",
    "callbacks", "success_callback", "failure_callback", "logger_fn", "client", "http_client",
    "headers", "extra_headers", "extra_query", "query_params", "use_in_pass_through", "deployment_model_name",
    "team_id", "user_id", "end_user_id", "safety_identifier", "secret_fields"}
CLIENT_FIELDS = {"model", "messages", "input", "prompt", "instructions", "system", "user", "stream", "stream_options",
    "temperature", "top_p", "top_k", "n", "max_tokens", "max_completion_tokens", "max_output_tokens", "stop",
    "presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs", "seed", "response_format",
    "tools", "tool_choice", "parallel_tool_calls", "functions", "function_call", "reasoning_effort", "reasoning",
    "thinking", "verbosity", "text", "output_config", "dimensions", "encoding_format", "query", "documents",
    "top_n", "return_documents", "max_chunks_per_doc", "rank_fields", "suffix", "echo", "best_of", "extra_body",
    "truncation", "service_tier"}


CLIENT_REQUEST_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def client_request_id(scope):
    """The caller's own id for this attempt, or None. Raises ValueError for anything that is not a canonical UUID.

    It is copied verbatim into a spend row, which no scanner ever reads, so the shape is the whole defence: a free-form
    header here would be a way to write chosen text into the ledger. Refusing a malformed one is better than trimming
    it, because a client reconciling a charge against an id it did not send would read the wrong row."""
    sent = [value for key, value in scope.get("headers", []) if key.lower() == b"x-request-id"]
    if not sent:
        return None
    if len(sent) > 1:
        raise ValueError("x-request-id")  # picking one would record an id the caller cannot predict
    text = sent[0].decode("latin-1")
    if not CLIENT_REQUEST_ID.fullmatch(text):
        raise ValueError("x-request-id")
    return text


def refused(result, status, attempts=0):
    """A refusal the boundary writes itself, carrying the number of upstream calls it made.

    A plain string is wrapped into the one shape every refusal uses, so a caller parsing an error never has to
    guess which of two shapes it got: the generic body is the contract, and the string stays out of it.

    The error body is deliberately generic, so this count is the only thing that tells a caller holding a budget
    reservation whether the request cost anything: 0 means it never left the boundary. attempts=None says the
    gateway does not know, and leaves the header off rather than claiming a zero a caller would act on."""
    headers = {} if attempts is None else {"x-gateway-attempts": str(attempts)}
    if not isinstance(result, dict) or not isinstance(result.get("error"), dict):
        result = {"error": {"message": "Gateway request rejected", "type": "gateway_policy_error"}}
    return JSONResponse(result, status, headers=headers)


def reject_controls(body):
    if not isinstance(body, dict) or RESERVED.intersection(body) or set(body) - CLIENT_FIELDS:
        return True
    extra = body.get("extra_body", {})
    # Unreviewed extension parameters can replace the upstream model/messages
    # after admission and scanning. Supported parameters belong at top level.
    return not isinstance(extra, dict) or bool(extra)


class GatewayBoundary:
    def __init__(self, native_app):
        self.native_app = native_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            from gateway_operations import startup_preflight
            startup_preflight()
            async def lifecycle_send(event):
                if event["type"] == "lifespan.startup.complete":
                    install_metadata_logging()
                    telemetry.initialize()
                    install_metadata_logging()
                await send(event)
            return await self.native_app(scope, receive, lifecycle_send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        path = scope.get("path", "")
        path = path[3:] if path.startswith("/v1/") else path
        if path in INFERENCE_PATHS and scope.get("method") == "POST":
            started = time.monotonic()
            deadline = started + REQUEST_TIMEOUT_SECONDS
            raw = bytearray()
            try:
                # One deadline covers body admission, native processing, and scans.
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    while True:
                        event = await receive()
                        if event["type"] == "http.disconnect":
                            return
                        raw.extend(event.get("body", b""))
                        if len(raw) > 2 * 1024 * 1024:
                            return await refused({"error": "Request too large"}, 413)(scope, receive, send)
                        if not event.get("more_body"):
                            break
            except TimeoutError:
                return await refused({"error": {"message": "Gateway request timed out"}}, 504)(scope, receive, send)
            try:
                body = json.loads(raw)
                if reject_controls(body):
                    raise ValueError()
            except (ValueError, TypeError):
                return await refused({"error": "Invalid or server-owned request parameters"}, 400)(scope, receive, send)
            original_request_hash = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            try:
                request_id = client_request_id(scope)
            except ValueError:
                return await refused({"error": "x-request-id must be a canonical UUID"}, 400)(scope, receive, send)
            client_user = body.pop("user", None)
            if client_user is not None and not isinstance(client_user, str):
                return await refused({"error": "user must be a string"}, 400)(scope, receive, send)
            # Remove caller quota identity before native authentication. Preserve
            # its distinction only as a scoped hash in native spend metadata.
            raw = json.dumps(body).encode()
            scope = dict(scope)
            scope["headers"] = [(k, v) for k, v in scope.get("headers", [])
                                if k.lower() != b"content-length" and not k.lower().startswith(b"x-litellm-")]
            first = True
            incoming = asyncio.Queue(maxsize=1)
            async def replay():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": bytes(raw), "more_body": False}
                return await incoming.get()
            if time.monotonic() >= deadline:
                return await refused({"error": {"message": "Gateway request timed out"}}, 504)(scope, receive, send)
            from gateway_cache import semantic_candidate
            boundary_outcome = {}
            token = client_request_context.set({"user": client_user, "started": started, "original_request_hash": original_request_hash, "boundary_outcome": boundary_outcome,
                                                "client_request_id": request_id, "semantic_candidate": semantic_candidate(body)})
            start, buffered, too_large = None, bytearray(), False
            final_status, completed = 503, False
            async def checked_send(event):
                nonlocal start, too_large, final_status, completed
                if event["type"] == "http.response.start":
                    start = event
                    final_status = event["status"]
                    if path != "/rerank" and event["status"] < 400:
                        await send(event)
                    return
                if event["type"] != "http.response.body" or (path != "/rerank" and start["status"] < 400):
                    if event["type"] == "http.response.body" and not event.get("more_body"):
                        completed = True
                    return await send(event)
                # Rerank has no native output-hook call. Also replace native
                # error bodies, which may contain provider payloads/exceptions.
                if not too_large:
                    buffered.extend(event.get("body", b""))
                    too_large = len(buffered) > 2 * 1024 * 1024
                    if too_large:
                        buffered.clear()
                if event.get("more_body"):
                    return
                status = start["status"]
                result = {"error": {"message": "Gateway request rejected", "type": "gateway_policy_error"}}
                if status < 400:
                    try:
                        context = client_request_context.get()
                        if too_large or "hook" not in context:
                            raise HTTPException(502, "Uninspectable response")
                        result = await context["hook"].async_post_call_success_hook(body, context["auth"], json.loads(buffered))
                    except HTTPException as exc:
                        status = exc.status_code
                    except Exception:
                        status = 502
                # An error body is deliberately generic, so the attempt count is the only thing that tells a caller
                # whether this cost anything: 0 means the request never left the boundary, and a refusal after the
                # provider answered still reports the call it made.
                context = client_request_context.get() or {}
                routing = context.get("telemetry_routing") or context.get("routing")
                # Only the adapter counts attempts. When it did not run, the native app may still have called a
                # provider, so the header is left off rather than claiming a zero: absent means the gateway does not
                # know, which a caller must treat as possibly sent. A refusal written before any of this says 0.
                if status >= 400:
                    headers = {} if routing is None else {"x-gateway-attempts": str(routing.get("attempts", 0))}
                else:
                    headers = {k.decode(): v.decode() for k, v in start.get("headers", [])
                               if k.lower() not in {b"content-length", b"content-type"}}
                final_status = status
                await JSONResponse(result, status, headers=headers)(scope, receive, send)
                completed = True
            async def watch_disconnect():
                while True:
                    event = await receive()
                    await incoming.put(event)
                    if event["type"] == "http.disconnect":
                        return
            native_task = asyncio.create_task(self.native_app(scope, replay, checked_send))
            disconnect_task = asyncio.create_task(watch_disconnect())
            try:
                done, _ = await asyncio.wait({native_task, disconnect_task}, timeout=max(0, deadline - time.monotonic()),
                                             return_when=asyncio.FIRST_COMPLETED)
                if native_task in done:
                    return await native_task
                if disconnect_task in done and body.get("stream") and not completed:
                    # While native buffers a stream's first chunk (all of it under strict policy) it is the one that
                    # closes the provider call on a disconnect, but only if it runs to see it. Cancelling it in the
                    # same turn leaves the call generating, and billed, for a client that is gone. The grace never
                    # outlasts the total deadline; a delivered response has nothing left to clean up.
                    await asyncio.wait({native_task}, timeout=min(DISCONNECT_GRACE_SECONDS, max(0, deadline - time.monotonic())))
                native_task.cancel()
                await asyncio.gather(native_task, return_exceptions=True)
                if disconnect_task in done:
                    # Servers report http.disconnect as soon as a response is fully
                    # delivered, so only an unfinished response is a client abort.
                    if not completed:
                        final_status = 499
                    return
                final_status = 504
                if start is None or path == "/rerank" or start["status"] >= 400:
                    # The deadline can fire after an attempt was sent, so this refusal cannot claim zero. It reports
                    # what was counted, or nothing when the adapter never ran: a client releasing a budget hold on a
                    # bare "0" here would release it for a call the provider has already billed.
                    timed_out = client_request_context.get() or {}
                    timed_out = timed_out.get("telemetry_routing") or timed_out.get("routing")
                    await refused({"error": {"message": "Gateway request timed out"}}, 504,
                                  attempts=None if timed_out is None else timed_out.get("attempts", 0))(scope, receive, send)
                else:
                    await send({"type": "http.response.body", "body": b'data: {"error":{"message":"Gateway request timed out"}}\n\n', "more_body": False})
                return
            except asyncio.CancelledError:
                if not completed:
                    final_status = 499
                raise
            except Exception:
                # Keep a status the client actually received; 502 is only a default.
                if not completed:
                    final_status = final_status if final_status >= 400 else 502
                raise
            finally:
                native_task.cancel()
                disconnect_task.cancel()
                await asyncio.gather(native_task, disconnect_task, return_exceptions=True)
                context = client_request_context.get() or {}
                policy = getattr(context.get("auth"), "team_metadata", None) or {}
                state = context.get("telemetry_routing") or context.get("routing") or {}
                response_headers = dict((start or {}).get("headers", []))
                status = boundary_outcome.get("failure_status", final_status)
                client_request_context.reset(token)
                telemetry.emit({"kind": "request", "status": status,
                    "outcome": "failure" if status >= 400 else "success",
                    "duration": time.monotonic() - started, "policy": policy.get("guardrail_policy", "unknown"),
                    "cache": response_headers.get(b"x-gateway-cache", b"miss").decode("ascii", errors="ignore"),
                    "attempts": state.get("attempts", 0), "reason": "fallback" if state.get("attempts", 0) > 1 else (state.get("reason") or {}).get("cause", "explicit")})
        if path.startswith(UI_ASSET_PREFIX) and scope.get("method") in {"GET", "HEAD"}:
            return await self.native_app(scope, receive, send)
        if path == "/v2/login" and scope.get("method") == "POST":
            return await self.native_app(scope, receive, send)
        if path in {"/health", "/mcp/server/health"}:
            return await refused({"error": {"message": "Active health probes are disabled by gateway policy. Use /health/readiness or /health/latest for saved status.",
                                            "type": "gateway_policy_error"}}, 403)(scope, receive, send)
        if scope.get("path") == "/v1/agents" and any(
            key == "query" or (key == "health_check" and value.lower() not in {"false", "0", "off", "no", "f", "n"})
            for key, value in parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        ):
            return await refused({"error": {"message": "Agent semantic search and active health probes are disabled by gateway policy. Plain agent listing is available.",
                                            "type": "gateway_policy_error"}}, 403)(scope, receive, send)
        if path.startswith("/model/") and scope.get("method") in {"POST", "PUT", "PATCH", "DELETE"}:
            return await refused({"error": {"message": "Models are managed in src/config.yaml (store_model_in_db=false). Edit that file and restart the gateway to apply model changes.",
                                            "type": "gateway_policy_error"}}, 403)(scope, receive, send)
        if scope.get("method") == "GET" and (
            scope.get("path") in ADMIN_READ_PATHS or ADMIN_DETAIL_READ.fullmatch(scope.get("path", ""))
        ):
            return await self.native_app(scope, receive, send)
        # Native end-user analytics takes body filters but only reads stored spend.
        if scope.get("path") == "/global/spend/end_users" and scope.get("method") == "POST":
            return await self.native_app(scope, receive, send)
        if (path in READ_PATHS and scope.get("method") == "GET") or path.startswith(ADMIN_PREFIXES):
            return await self.native_app(scope, receive, send)
        return await refused({"error": "Endpoint cannot enforce gateway policy"}, 403)(scope, receive, send)


from litellm.proxy.proxy_server import app as native_app
from litellm.proxy.proxy_server import user_api_key_auth as native_auth
from gateway_routing import RoutedNativeApp, cancellation_safe_auth
from functools import wraps
from inspect import signature


@wraps(native_auth)
async def guarded_native_auth(request, **kwargs):
    return await cancellation_safe_auth(native_auth, request, **kwargs)


# Keep native FastAPI header/security dependencies and evaluated annotations.
guarded_native_auth.__signature__ = signature(native_auth, eval_str=True)
native_app.dependency_overrides[native_auth] = guarded_native_auth

app = GatewayBoundary(RoutedNativeApp(native_app))
