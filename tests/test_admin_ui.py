"""Pinned native UI compatibility; fixtures captured from the 33-page / 92-tab audit.

No provider calls or live database writes. The fixture is independent of the
gateway's allowlist so removing a required route breaks this contract.
"""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from starlette.responses import JSONResponse

OBSERVED_ROUTES = json.loads((Path(__file__).parent / "fixtures/admin_ui_reads.json").read_text(encoding="utf-8-sig"))
# This observed request initializes MCP clients/processes, rather than reading saved state.
UI_READS = [path for path in OBSERVED_ROUTES if path != "/v1/mcp/server/health"]
DETAIL_READS = [
    "/lens/service", "/lens/activity/available",
    "/health/history", "/guardrails/usage/logs", "/guardrails/usage/detail/fixture-id",
    "/guardrails/fixture-id/info", "/prompts/fixture-id/info", "/prompts/fixture-id/versions",
    "/credentials/by_name/team/fixture-name", "/credentials/by_model/fixture-id",
    "/global/activity", "/global/activity/model", "/global/activity/exceptions",
    "/global/activity/exceptions/deployment", "/global/spend", "/global/spend/keys",
    "/global/spend/teams", "/global/spend/models", "/global/spend/provider", "/global/spend/tags",
    "/global/spend/all_tag_names", "/global/spend/logs",
    "/global/spend/report", "/global/all_end_users",
]


@pytest.mark.parametrize("path", UI_READS + DETAIL_READS)
def test_observed_ui_reads_reach_native_without_rewriting_path_or_query(path):
    from gateway_app import GatewayBoundary

    async def native(scope, receive, send):
        assert scope["method"] == "GET"
        assert scope["path"] == path
        assert scope["query_string"] == b"page=1&size=50"
        # Preserve the native response, including authentication/license failures.
        await JSONResponse({"detail": "native authorization required"}, 401)(scope, receive, send)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.get(path + "?page=1&size=50")
            assert response.status_code == 401
            assert response.json() == {"detail": "native authorization required"}

    asyncio.run(run())


def test_native_post_end_user_analytics_is_a_filtered_read():
    from gateway_app import GatewayBoundary

    async def native(scope, receive, send):
        assert scope["path"] == "/global/spend/end_users"
        assert scope["method"] == "POST"
        assert json.loads((await receive())["body"]) == {"startTime": "2026-10-01"}
        await JSONResponse([], 200)(scope, receive, send)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            response = await client.post("/global/spend/end_users", json={"startTime": "2026-10-01"})
            assert response.status_code == 200
            for method, path in [("GET", "/global/spend/end_users"), ("POST", "/global/spend/reset"),
                                 ("POST", "/global/spend/refresh"), ("POST", "/v1/global/spend/end_users")]:
                assert (await client.request(method, path)).status_code == 403

    asyncio.run(run())


def test_ui_read_admission_rejects_writes_neighbors_and_unreviewed_v1_aliases():
    from gateway_app import GatewayBoundary

    async def never_native(*args):
        pytest.fail("Unreviewed method/path reached native app")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(never_native)), base_url="http://local") as client:
            for path in UI_READS + DETAIL_READS:
                for method in ("POST", "PUT", "PATCH", "DELETE"):
                    response = await client.request(method, path)
                    assert response.status_code == 403, (method, path)
                # Credential names deliberately accept slashes; native masks the returned value.
                for neighbor in (() if path.startswith("/credentials/by_name/") else (path + "/execute",)):
                    response = await client.get(neighbor)
                    assert response.status_code == 403, neighbor
            for path in ("/v1/router/settings", "/agents", "/v1/v1/agents", "/v1/health/latest", "/v2/unreviewed",
                         "/router/settings-private", "/guardrails/a/b/info", "/prompts/a/b/versions",
                         "/global/spend/reset", "/global/spend/refresh"):
                assert (await client.get(path)).status_code == 403, path

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/health", "/v1/health", "/v1/mcp/server/health"])
def test_active_health_probe_never_reaches_native(path):
    from gateway_app import GatewayBoundary

    async def never_native(*args):
        pytest.fail("Active probe could spend money outside the inference boundary")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(never_native)), base_url="http://local") as client:
            response = await client.get(path + "?model=worker")
            assert response.status_code == 403
            assert response.headers["x-gateway-attempts"] == "0"
            assert "probe" in response.json()["error"]["message"].lower()

    asyncio.run(run())


@pytest.mark.parametrize("query", ["query=hello", "query=", "health_check=true", "health_check=false&health_check=true",
                                 "health_check=true&health_check=false", "health_check=invalid", "%71uery=hello"])
def test_agent_listing_cannot_trigger_embeddings_or_active_health_checks(query):
    from gateway_app import GatewayBoundary

    async def never_native(*args):
        pytest.fail("Agent search/probes bypass the inference boundary")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(never_native)), base_url="http://local") as client:
            response = await client.get("/v1/agents?" + query)
            assert response.status_code == 403
            assert response.headers["x-gateway-attempts"] == "0"

    asyncio.run(run())


@pytest.mark.parametrize("query", ["health_check=false", "health_check=0", "health_check=false&health_check=false"])
def test_native_ui_agent_listing_with_explicit_false_does_not_probe(query):
    from gateway_app import GatewayBoundary

    async def native(scope, receive, send):
        assert scope["path"] == "/v1/agents"
        assert scope["query_string"].decode() == query
        await JSONResponse([])(scope, receive, send)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(native)), base_url="http://local") as client:
            assert (await client.get("/v1/agents?" + query)).status_code == 200

    asyncio.run(run())


@pytest.mark.parametrize("method,path", [("POST", "/model/new"), ("POST", "/model/delete"), ("PATCH", "/model/fixture-id/update")])
def test_file_managed_model_writes_explain_the_constraint(method, path):
    from gateway_app import GatewayBoundary

    async def never_native(*args):
        pytest.fail("File-managed models must not be mutated through the UI")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=GatewayBoundary(never_native)), base_url="http://local") as client:
            response = await client.request(method, path, json={})
            assert response.status_code == 403
            assert response.headers["x-gateway-attempts"] == "0"
            assert "src/config.yaml" in response.json()["error"]["message"]

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/router/settings", "/cache/settings", "/get/config/callbacks", "/v1/agents"])
def test_new_management_reads_preserve_real_native_auth(monkeypatch, path):
    from gateway_app import app
    from litellm.proxy import proxy_server
    from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler
    from litellm.caching.caching import DualCache

    monkeypatch.setattr(proxy_server, "master_key", "sk-fixture-admin-read")
    monkeypatch.setattr(proxy_server, "prisma_client", None)
    monkeypatch.setattr(proxy_server, "user_api_key_cache", DualCache())
    monkeypatch.setattr(PrismaDBExceptionHandler, "is_database_service_unavailable_error", lambda exc: False)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.get(path)
            assert response.status_code == 401, response.text
            assert response.json()["error"]["type"] == "auth_error"

    asyncio.run(run())


def test_native_plugins_empty_state_is_explicit_and_file_managed(monkeypatch):
    import yaml
    from litellm.proxy import proxy_server
    from litellm.proxy._types import UserAPIKeyAuth, LitellmUserRoles
    from litellm.proxy.config_resolvers import SettingsStore

    settings = SettingsStore("general_settings")
    config = yaml.safe_load((Path(__file__).parents[1] / "src/config.yaml").read_text(encoding="utf-8"))
    settings.load_yaml(config["general_settings"])
    monkeypatch.setattr(proxy_server.proxy_config, "settings", settings)
    # This native field read only checks DB availability; it does not query or mutate it.
    monkeypatch.setattr(proxy_server, "prisma_client", object())
    result = asyncio.run(proxy_server.get_config_general_settings(
        field_name="plugins", user_api_key_dict=UserAPIKeyAuth(user_role=LitellmUserRoles.PROXY_ADMIN)))
    assert result.field_value == []
    assert result.source == "config"
    assert result.editable is False
