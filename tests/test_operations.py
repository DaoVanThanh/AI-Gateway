"""Operations trust boundaries. No paid requests."""
import asyncio
import io
import json
import logging
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SECRET = "private-prompt-sk-secret-credential-user@example.test"


@pytest.mark.parametrize("extension", ["css", "js", "woff2"])
def test_admin_ui_assets_referenced_by_native_html_are_readable(extension):
    import re
    import httpx
    from gateway_app import app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            page = await client.get("/ui/")
            assert page.status_code == 200
            assets = re.findall(r'(?:href|src)="([^"<>]+)"', page.text)
            asset = next(path for path in assets if path.endswith("." + extension))
            response = await client.get(asset)
            assert response.status_code == 200, asset
            assert response.content
            assert "text/html" not in response.headers["content-type"]
            assert "application/json" not in response.headers["content-type"]
            head = await client.head(asset)
            assert head.status_code == 200
            assert head.headers["content-length"] == response.headers["content-length"]
            assert head.content == b""

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/get_image", "/get_favicon"])
def test_admin_ui_brand_images_are_readable(path):
    import httpx
    from gateway_app import app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.get(path)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("image/")
            assert response.content

    asyncio.run(run())


@pytest.mark.parametrize("method,path", [
    ("POST", "/litellm-asset-prefix/_next/static/chunks/app.js"),
    ("PUT", "/litellm-asset-prefix/_next/static/chunks/app.js"),
    ("DELETE", "/litellm-asset-prefix/_next/static/chunks/app.js"),
    ("POST", "/get_image"),
    ("POST", "/get_favicon"),
    ("POST", "/v2/model/info"),
    ("POST", "/get/ui_settings"),
    ("PATCH", "/get/ui_theme_settings"),
    ("GET", "/v2/model/info-private"),
    ("GET", "/get/config/unreviewed"),
    ("GET", "/litellm-asset-prefix/model/new"),
    ("GET", "/litellm-asset-prefix/_next-private/config"),
    ("GET", "/unreviewed-endpoint"),
    ("GET", "/v2/login"),
    ("PUT", "/v2/login"),
    ("POST", "/v2/login-extra"),
    ("POST", "/v2/login/extra"),
    ("POST", "/v2/model/new"),
])
def test_ui_asset_access_does_not_admit_writes_or_unrelated_routes(method, path):
    import httpx
    from gateway_app import GatewayBoundary

    async def native(scope, receive, send):
        raise AssertionError("unreviewed request reached native runtime")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.request(method, path)
            assert response.status_code == 403
            assert response.json()["error"]["type"] == "gateway_policy_error"

    asyncio.run(run())


@pytest.mark.parametrize("accepted", [True, False])
def test_native_json_login_reaches_authenticator_and_preserves_session_response(monkeypatch, accepted):
    import httpx
    import jwt
    from fastapi import HTTPException
    from gateway_app import app
    from litellm.proxy import proxy_server
    from litellm.proxy.auth import login_utils
    from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler

    signing_key = "fixture-ui-session-signing-key-at-least-32-bytes"
    monkeypatch.setattr(proxy_server, "master_key", signing_key)
    monkeypatch.setattr(proxy_server, "general_settings", {})
    monkeypatch.delenv("PROXY_BASE_URL", raising=False)
    monkeypatch.setattr(PrismaDBExceptionHandler, "is_database_service_unavailable_error", lambda exc: False)

    # Replace credential/database I/O only; native parsing, JWT, cookies and errors remain real.
    async def authenticate(**kwargs):
        assert kwargs["username"] == "fixture-admin"
        assert kwargs["password"] == "fixture-password"
        assert kwargs["master_key"] == signing_key
        if not accepted:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return login_utils.LoginResult(user_id="fixture-admin", key="sk-fixture-ui-session",
                                       user_email=None, user_role="proxy_admin")

    monkeypatch.setattr(login_utils, "authenticate_user", authenticate)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.post("/v2/login", json={"username": "fixture-admin", "password": "fixture-password"})
            assert response.status_code == (200 if accepted else 401), response.text
            if accepted:
                body = response.json()
                assert body["redirect_url"] == "http://local/ui?login=success"
                assert response.cookies["token"] == body["token"]
                claims = jwt.decode(body["token"], signing_key, algorithms=["HS256"])
                assert claims["key"] == "sk-fixture-ui-session"
                assert claims["user_role"] == "proxy_admin"
                assert claims["exp"] > 0
            else:
                assert response.json()["error"]["type"] == "auth_error"
                assert "token" not in response.cookies

    asyncio.run(run())


@pytest.mark.parametrize("api_key,expected_status", [(None, 401), ("sk-ui-route-test-only", 200)])
def test_admin_ui_v2_model_catalog_preserves_native_auth(monkeypatch, api_key, expected_status):
    import httpx
    from gateway_app import app
    from litellm.proxy import proxy_server
    from litellm.caching.caching import DualCache
    from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler

    monkeypatch.setattr(proxy_server, "master_key", "sk-ui-route-test-only")
    monkeypatch.setattr(proxy_server, "llm_router", None)
    monkeypatch.setattr(proxy_server, "prisma_client", None)
    monkeypatch.setattr(proxy_server, "user_api_key_cache", DualCache())
    # No database is used here; its optional Prisma driver is absent from the dev environment.
    monkeypatch.setattr(PrismaDBExceptionHandler, "is_database_service_unavailable_error", lambda exc: False)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.get("/v2/model/info?include_team_models=true&page=1&size=50",
                                        headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
            assert response.status_code == expected_status, response.text
            if expected_status == 200:
                assert response.json() == {"data": [], "total_count": 0, "current_page": 1,
                                           "total_pages": 0, "size": 50}
            else:
                assert response.json()["error"]["type"] == "auth_error"

    asyncio.run(run())


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", [
    "/get/ui_settings", "/get/ui_theme_settings",
    "/litellm/.well-known/litellm-ui-config", "/health/license", "/health/readiness/details",
    "/v2/user/info", "/public/litellm_blog_posts", "/gateway/daily/activity",
    "/get/user_banner", "/api/plugins", "/get/latest_release_info",
    "/config/list", "/public/litellm_model_cost_map", "/credentials",
])
def test_admin_ui_bootstrap_routes_are_read_only(method, path):
    import httpx
    from gateway_app import GatewayBoundary
    from starlette.responses import JSONResponse

    async def native(scope, receive, send):
        assert scope["method"] == "GET" and scope["path"] == path
        return await JSONResponse({"values": {"fixture_setting": True}})(scope, receive, send)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.request(method, path)
            if method == "GET":
                assert response.status_code == 200
                assert response.json() == {"values": {"fixture_setting": True}}
            else:
                assert response.status_code == 403
                assert response.json()["error"]["type"] == "gateway_policy_error"

    asyncio.run(run())


def test_log_formatter_never_renders_payload_args_exception_stack_or_extra():
    from gateway_telemetry import MetadataFormatter
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(MetadataFormatter())
    logger = logging.Logger("provider." + SECRET)
    logger.addHandler(handler)
    try:
        raise RuntimeError(SECRET)
    except RuntimeError:
        logger.error("provider url https://x/?key=%s", SECRET, exc_info=True, stack_info=True,
                     extra={"context": {"messages": SECRET}, "user": SECRET})
    logger.info(SECRET, extra={"response": SECRET})
    output = stream.getvalue()
    assert SECRET not in output
    assert [json.loads(line)["level"] for line in output.splitlines()] == ["ERROR", "INFO"]


@pytest.mark.parametrize("model,base", [
    ("nvidia_nim/enterprise/unknown", "https://enterprise.invalid/v1"),
    ("nvidia_nim/nvidia/nemotron-3-super-120b-a12b", "https://enterprise.invalid/v1"),
    ("openrouter/unknown:free", None), ("openai/unknown", None),
])
def test_unknown_or_unscoped_zero_prices_are_rejected(model, base):
    from provider_policy import resolved_pricing
    with pytest.raises(ValueError, match="pricing"):
        resolved_pricing({"model": model, "api_base": base}, lookup=lambda **kw: {
            "input_cost_per_token": 0, "output_cost_per_token": 0})


def test_free_and_local_exemptions_are_model_and_endpoint_scoped():
    from provider_policy import resolved_pricing
    for model, base in [
        ("nvidia_nim/nvidia/nemotron-3-super-120b-a12b", None),
        ("nvidia_nim/nvidia/nemotron-3.5-embed-1b", "https://integrate.api.nvidia.com/v1"),
        ("ollama/bge-m3", "http://host.docker.internal:41434"),
        ("ollama/bge-m3", "http://embed-egress:11434"),
    ]:
        assert resolved_pricing({"model": model, "api_base": base})["input_cost_per_token"] == 0


def test_resolved_paid_embedding_zero_output_is_allowed_but_null_input_is_not():
    from provider_policy import resolved_pricing
    params = {"model": "gemini/gemini-embedding-001"}
    assert resolved_pricing(params)["input_cost_per_token"] > 0
    with pytest.raises(ValueError, match="pricing"):
        resolved_pricing({"model": "openrouter/paid"}, lookup=lambda **kw: {
            "input_cost_per_token": None, "output_cost_per_token": 1})


def test_runtime_wildcard_price_validation_before_provider_dispatch(monkeypatch):
    from gateway_hooks import GatewayPolicyHook
    from fastapi import HTTPException
    import provider_policy
    monkeypatch.setattr(provider_policy, "resolved_pricing", lambda *a, **kw: (_ for _ in ()).throw(ValueError("pricing unavailable")))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(GatewayPolicyHook().async_pre_call_deployment_hook({
            "model": "nvidia_nim/enterprise/unknown", "api_base": "https://enterprise.invalid/v1"}, "acompletion"))
    assert exc.value.status_code == 503


def test_verified_image_gate_rejects_missing_and_wrong_digest():
    from gateway_operations import validate_image
    for image in [None, "ghcr.io/berriai/litellm:main-v1.106.0-stable", "evil.invalid/litellm@sha256:" + "a" * 64]:
        with pytest.raises(ValueError):
            validate_image(image)
    validate_image("ghcr.io/berriai/litellm@sha256:2e4c0371f3a8c28e4da131d77abaa8341cd3b0c2fcc4d34d7c5900431af7b9d0")


def test_production_disables_implicit_migration_inference_health_and_error_payload_rows():
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    assert config["general_settings"]["background_health_checks"] is False
    assert config["general_settings"]["disable_error_logs"] is True
    assert config["general_settings"].get("alerting", []) == []
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["services"]["litellm"]["environment"]["DISABLE_SCHEMA_UPDATE"] == "true"
    assert "docker.sock" not in str(compose["services"]["alloy"])


def test_telemetry_allowlist_drops_context_unknown_labels_and_invalid_numbers():
    from gateway_telemetry import safe_fields
    result = safe_fields({"provider": SECRET, "kind": "guardrail", "cost": float('nan'),
                          "response_tokens": 12, "billable_tokens": 0, "context": SECRET, "status": 503,
                          "cache": "l1", "reason": SECRET})
    assert result == {"kind": "guardrail", "cache": "l1", "response_tokens": 12, "billable_tokens": 0, "status": 503}


def test_native_error_rows_are_disabled_without_disabling_spend_ledger(monkeypatch):
    from litellm.proxy import proxy_server
    from litellm.proxy.hooks.proxy_track_cost_callback import ProxyDBLogger
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    monkeypatch.setattr(proxy_server, "general_settings", config["general_settings"])
    assert ProxyDBLogger._should_track_errors_in_db() is False
    assert config["general_settings"]["disable_spend_logs"] is False
    assert config["general_settings"]["maximum_spend_logs_retention_period"] == "90d"


def test_success_and_failure_telemetry_preserve_cost_usage_without_payload():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from gateway_telemetry import MetadataTelemetry
    hook = MetadataTelemetry()
    emitted = []
    hook.emit = emitted.append
    start = datetime.now()
    response = SimpleNamespace(usage=SimpleNamespace(total_tokens=12), _hidden_params={"cache_hit": True})
    kwargs = {"response_cost": 0.45, "exception": RuntimeError(SECRET), "messages": SECRET,
              "litellm_params": {"custom_llm_provider": "openai", "metadata": {
                  "spend_logs_metadata": {"gateway_call_kind": "guardrail"}, "context": SECRET}}}
    asyncio.run(hook.async_log_success_event(kwargs, response, start, start + timedelta(seconds=2)))
    asyncio.run(hook.async_log_failure_event(kwargs, RuntimeError(SECRET), start, start + timedelta(seconds=2)))
    assert emitted[0]["cost"] == 0 and emitted[0]["response_tokens"] == 12 and emitted[0]["billable_tokens"] == 0
    assert emitted[1]["outcome"] == "failure" and emitted[1]["kind"] == "guardrail"  # not the "generation" default: read from metadata
    assert SECRET not in json.dumps(emitted)
    assert kwargs["response_cost"] == 0.45  # Callback never rewrites native accounting.


def test_guardrail_failure_telemetry_is_a_bounded_reason(monkeypatch):
    import gateway_telemetry
    from gateway_hooks import GatewayPolicyHook
    emitted = []
    monkeypatch.setattr(gateway_telemetry.handler, "emit", emitted.append)
    hook = GatewayPolicyHook()
    hook.record_guardrail_failure(400)
    hook.record_guardrail_failure(503)
    assert [e["reason"] for e in emitted] == ["content_blocked", "scanner_unavailable"]
    assert all(e["kind"] == "guardrail" for e in emitted)


def test_native_retention_is_ninety_days_without_enterprise_gate(monkeypatch):
    from litellm.proxy.db.db_transaction_queue.spend_log_cleanup import SpendLogCleanup
    cleanup = SpendLogCleanup()
    monkeypatch.setattr(cleanup, "general_settings", {"maximum_spend_logs_retention_period": "90d"})
    assert cleanup._should_delete_spend_logs()
    assert cleanup.retention_seconds == 90 * 86400


def test_native_config_loader_reuses_one_telemetry_sdk_instance():
    from litellm.proxy.types_utils.utils import get_instance_fn
    from gateway_telemetry import handler
    config = yaml.safe_load((ROOT / 'src/config.yaml').read_text(encoding='utf-8'))
    callback = get_instance_fn(config['litellm_settings']['callbacks'][1], str(ROOT / 'src/config.yaml'))
    assert callback is handler


def test_openrouter_null_response_format_allows_text():
    from provider_policy import incompatibility_reason, OPENROUTER_FREE
    assert incompatibility_reason(OPENROUTER_FREE, {"response_format": None}) is None
    assert incompatibility_reason(OPENROUTER_FREE, {"response_format": {"type": "json_schema"}})


@pytest.mark.parametrize("enabled,failed", [(False, False), (True, False), (True, True)])
def test_optional_langsmith_transports_only_metadata_and_never_fails_inference(monkeypatch, enabled, failed):
    import httpx
    import gateway_app
    import gateway_telemetry
    import litellm.integrations.langsmith as native
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    monkeypatch.delenv("OTEL_ENDPOINT", raising=False)
    monkeypatch.setenv("GATEWAY_LANGSMITH_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fixture-export-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "fixture-metadata-project")
    monkeypatch.setenv("LANGSMITH_BASE_URL", "https://fixture.invalid")
    sent = []
    async def transport(request):
        sent.append(request)
        return httpx.Response(503 if failed else 200, text=SECRET if failed else "{}")
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            monkeypatch.setattr(native, "get_async_httpx_client", lambda **kw: client)
            telemetry = gateway_telemetry.MetadataTelemetry()
            monkeypatch.setattr(gateway_app, "telemetry", telemetry)
            async def app(scope, receive, send):
                await receive()
                telemetry.emit({"kind": "generation", "outcome": "failure", "status": 502,
                                "provider": SECRET, "messages": SECRET, "exception": RuntimeError(SECRET),
                                "cost": .25, "response_tokens": 12, "billable_tokens": 12})
                start = datetime.now()
                await telemetry.async_log_success_event({"response_cost": .1, "messages": SECRET,
                    "standard_logging_object": {"metadata": SECRET}, "litellm_params": {
                    "custom_llm_provider": "openai", "metadata": {"user": SECRET}}},
                    SimpleNamespace(usage=SimpleNamespace(total_tokens=4), _hidden_params={}),
                    start, start + timedelta(seconds=1))
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b'{}'})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app.GatewayBoundary(app)), base_url="http://local") as inference:
                result = await inference.post("/v1/chat/completions", json={"model": "worker", "messages": []})
                assert result.status_code == 200
            if enabled:
                assert telemetry.langsmith is not None
                await telemetry.langsmith.flush_queue()
                telemetry.langsmith._flush_task.cancel()
                await asyncio.gather(telemetry.langsmith._flush_task, return_exceptions=True)
            else:
                assert getattr(telemetry, "langsmith", None) is None
        if enabled:
            assert len(sent) == 1
            request = sent[0]
            assert str(request.url) == "https://fixture.invalid/api/v1/runs/batch"
            assert request.headers["x-api-key"] == "fixture-export-key"
            payload = json.loads(request.content)
            assert SECRET not in json.dumps(payload) and "fixture-export-key" not in json.dumps(payload)
            runs = payload["post"]
            assert len(runs) == 3
            for run in runs:
                assert run["inputs"] == {} and run["outputs"] == {}
                assert run["session_name"] == "fixture-metadata-project"
                assert run["extra"]["metadata"] == gateway_telemetry.safe_fields(run["extra"]["metadata"])
                assert "standard_logging_object" not in run
            assert runs[0]["error"] == "gateway_failure"
            assert runs[0]["extra"]["metadata"]["cost"] == .25
            assert runs[1]["extra"]["metadata"]["response_tokens"] == 4
        else:
            assert sent == []
    asyncio.run(run())


def test_langsmith_initialization_failure_is_isolated_and_payload_free(monkeypatch):
    import gateway_telemetry
    import litellm.integrations.langsmith as native
    monkeypatch.delenv("OTEL_ENDPOINT", raising=False)
    monkeypatch.setenv("GATEWAY_LANGSMITH_ENABLED", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fixture-export-key")
    def fail(**kwargs):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(native, "LangsmithLogger", fail)
    stream = io.StringIO()
    sink = logging.StreamHandler(stream)
    sink.setFormatter(gateway_telemetry.MetadataFormatter())
    logger = logging.getLogger("gateway.telemetry")
    logger.addHandler(sink)
    try:
        gateway_telemetry.MetadataTelemetry().emit({"kind": "request", "status": 200, "outcome": "success"})
        assert SECRET not in stream.getvalue()
        assert '"level":"ERROR"' in stream.getvalue()
    finally:
        logger.removeHandler(sink)
