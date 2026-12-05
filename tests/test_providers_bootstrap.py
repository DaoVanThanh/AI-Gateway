"""Provider admission and bootstrap behavior, with no paid provider requests."""
import asyncio
import copy
import os
import subprocess
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

import bootstrap_teams as bootstrap

ROOT = Path(__file__).resolve().parents[1]


def test_an_alias_can_be_kept_out_of_the_wildcard_without_being_refused_to_the_team_that_names_it():
    """Found on the stage: chat.* sat in never_grant so that `aliases: ["*"]` would not pick it up, and the team
    that named all three was created with no models at all. Its key then saw an empty /v1/models, which from the
    client side is indistinguishable from a gateway serving nothing. never_grant is absolute; keeping an alias out
    of the wildcard is a different thing and needs its own list."""
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from bootstrap_teams import resolve_models
    catalogue = ["chat.critic", "chat.fast", "chat.strong", "claude", "sonnet", "worker"]
    excluded = {"chat.fast", "chat.critic", "chat.strong"}
    assert resolve_models(["*"], catalogue, set(), excluded)[0] == ["claude", "sonnet", "worker"]
    assert resolve_models(["chat.fast", "chat.strong"], catalogue, set(), excluded)[0] == ["chat.fast", "chat.strong"]
    refused, warnings = resolve_models(["fallback-probe"], catalogue, {"fallback-probe"}, set())
    assert refused == [] and any("never_grant" in w for w in warnings), "an absolute deny stays absolute"


def test_team_policy_defaults_and_updates_preserve_unrelated_metadata():
    existing = {"models": ["worker"], "metadata": {"owner": "ops"}}
    assert bootstrap.team_drift(existing, {}, ["worker"]) == {
        "metadata": {"owner": "ops", "guardrail_policy": "standard", "cache_mode": "exact"}}
    existing["metadata"].update(guardrail_policy="strict", cache_mode="semantic")
    assert bootstrap.team_drift(existing, {"guardrail_policy": "strict", "cache_mode": "semantic"}, ["worker"]) == {}


@pytest.mark.parametrize("field,value", [("guardrail_policy", "off"), ("cache_mode", "auto")])
def test_invalid_team_policy_fails_before_any_api_call(tmp_path, monkeypatch, field, value):
    manifest = tmp_path / "teams.yaml"
    manifest.write_text(yaml.safe_dump({"teams": [{"team_alias": "test", field: value}]}))
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only")
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])
    def forbidden(*args, **kwargs):
        pytest.fail("invalid policy reached the gateway")
    monkeypatch.setattr(bootstrap, "call", forbidden)
    assert bootstrap.main() == 2


def test_global_page_two_restricted_key_moves_team_without_resetting_limits(tmp_path, monkeypatch):
    original_key = {"token": "hash-rag", "key_alias": "rag-dev-embed", "team_id": None,
                    "models": ["embed.default"], "rpm_limit": 7, "tpm_limit": 800,
                    "max_budget": 2, "expires": "2027-01-01T00:00:00Z", "spend": 1.25}
    stored = copy.deepcopy(original_key)
    team = {"team_alias": "default-team", "team_id": "team-one", "models": ["embed.default", "worker"],
            "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}}
    writes = []
    manifest = tmp_path / "teams.yaml"
    manifest.write_text(yaml.safe_dump({"teams": [{"team_alias": "default-team", "aliases": ["*"],
        "keys": [{"key_alias": "rag-dev-embed", "aliases": ["embed.default"], "reconcile_existing": True,
                  "rpm_limit": 99, "duration": "90d"}]}]}))

    def api(base, key, path, payload=None):
        split = urlsplit(path)
        query = parse_qs(split.query)
        if split.path == "/v1/models":
            return {"data": [{"id": "worker"}, {"id": "embed.default"}]}
        if split.path == "/team/list":
            return [team]
        if split.path == "/key/list":
            assert query.get("return_full_object") == ["true"]
            assert "team_id" not in query, "unattached keys must also be found"
            page = int(query.get("page", [1])[0])
            keys = [{"token": f"hash-{i}", "key_alias": f"other-{i}"} for i in range(10)] if page == 1 else [stored]
            return {"keys": copy.deepcopy(keys), "total_pages": 2, "current_page": page, "total_count": 11}
        if split.path == "/key/update":
            writes.append(payload.copy())
            stored.update({k: v for k, v in payload.items() if k != "key"})
            return stored
        pytest.fail(f"unexpected API call: {split.path}")

    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only")
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])
    monkeypatch.setattr(bootstrap, "call", api)
    assert bootstrap.main() == 0
    assert bootstrap.main() == 0
    assert writes == [{"key": "hash-rag", "team_id": "team-one"}]
    assert stored == {**original_key, "team_id": "team-one"}


@pytest.mark.usefixtures("native_litellm")
@pytest.mark.parametrize("params", [
    {"temperature": 0}, {"top_p": 0.5}, {"temperature": 1, "top_p": 0.99},
    {"top_k": 1}, {"messages": [{"role": "assistant", "content": "prefill"}]},
    {"drop_params": True},
    {"extra_body": {"temperature": 0}, "temperature": 1},
    {"extra_body": {"drop_params": True}, "drop_params": False},
])
def test_claude_rejects_incompatible_parameters_before_upstream(params):
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook
    with pytest.raises(HTTPException) as exc:
        asyncio.run(GatewayPolicyHook().async_pre_call_hook(None, None, {"model": "claude", **params}, "acompletion"))
    assert exc.value.status_code == 400


@pytest.mark.usefixtures("native_litellm")
@pytest.mark.parametrize("alias", ["chat.fast", "chat.critic", "chat.strong"])
@pytest.mark.parametrize("params", [{"temperature": 0}, {"top_k": 1}])
def test_chat_aliases_reject_incompatible_parameters_like_their_base_models(alias, params):
    """They run the same Anthropic models as claude and sonnet, so they must refuse the same requests here.

    Until 2026-10-24 they were absent from the alias list in provider_policy, so this check passed them through. The
    native router then found no deployment able to serve the request and answered 429, which tells a caller to wait
    for something that can never succeed, and fills a rate-limit counter with requests that were never rate limited.
    """
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook
    with pytest.raises(HTTPException) as exc:
        asyncio.run(GatewayPolicyHook().async_pre_call_hook(None, None, {"model": alias, **params}, "acompletion"))
    assert exc.value.status_code == 400


@pytest.mark.usefixtures("native_litellm")
@pytest.mark.parametrize("params", [{}, {"temperature": 1}, {"top_p": 0.99}])
def test_claude_supported_sampling_is_unchanged(params, monkeypatch):
    from gateway_hooks import GatewayPolicyHook
    from test_guardrails import auth, runtime
    data = {"model": "claude", "messages": [{"role": "user", "content": "safe request"}], **params}
    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            return await proxy.pre_call_hook(auth(), copy.deepcopy(data), "acompletion")
    result = asyncio.run(run())
    for key, value in data.items():
        assert result[key] == value
    assert ("temperature" in result) == ("temperature" in params)


@pytest.mark.usefixtures("native_litellm")
@pytest.mark.parametrize("alias", ["claude", "gemini", "worker", "embed.default"])
def test_alias_cannot_override_upstream_model_in_extra_body(alias):
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook
    with pytest.raises(HTTPException) as exc:
        asyncio.run(GatewayPolicyHook().async_pre_call_hook(None, None, {
            "model": alias, "extra_body": {"model": "claude-opus-5-5"}}, "acompletion"))
    assert exc.value.status_code == 400


@pytest.mark.usefixtures("native_litellm")
def test_extra_body_model_is_rejected_before_native_anthropic_http_boundary(monkeypatch):
    import httpx
    import litellm
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from test_guardrails import auth, runtime

    requests = []
    async def fixture_provider(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, request=request, json={
            "id": "fixture", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": "fixture response"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    async def native_request(extra_body):
        client = AsyncHTTPHandler(transport=httpx.MockTransport(fixture_provider))
        data = {"model": "claude", "messages": [{"role": "user", "content": "safe fixture"}],
                "extra_body": extra_body}
        try:
            async with runtime(monkeypatch) as (proxy, _):
                data = await proxy.pre_call_hook(auth(), data, "acompletion")
            return await litellm.acompletion(model="anthropic/claude-haiku-5-5", api_key="staging-fake",
                api_base="https://fixture.invalid", messages=data["messages"], extra_body=data["extra_body"],
                client=client, num_retries=0, max_tokens=8)
        finally:
            await client.client.aclose()

    # Legitimate top-level alias selection survives native HTTP translation.
    # Reserved overrides must be rejected before that boundary.
    asyncio.run(native_request({}))
    assert requests[0]["model"] == "claude-haiku-5-5"
    requests.clear()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(native_request({"model": "claude-opus-5-5"}))
    assert exc.value.status_code == 400
    assert requests == []


def test_registered_paid_providers_have_resolved_prices():
    from provider_policy import validate_pricing
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    for alias in ("claude", "gemini"):
        deployment = next(m for m in config["model_list"] if m["model_name"] == alias)
        validate_pricing(deployment)
        broken = copy.deepcopy(deployment)
        broken["model_info"]["input_cost_per_token"] = 0
        with pytest.raises(ValueError):
            validate_pricing(broken)


def test_provider_configuration_preserves_legacy_embedding_dimensions_and_rejects_dropping():
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    assert config["litellm_settings"]["drop_params"] is False
    deployments = {m["model_name"]: m for m in config["model_list"]}
    assert deployments["claude"]["litellm_params"]["model"] == "anthropic/claude-haiku-5-5"
    assert "temperature" not in deployments["claude"]["litellm_params"]
    assert deployments["gemini"]["litellm_params"]["model"] == "gemini/gemini-3.8-flash"
    # embedding-google is commented out in config.yaml while this deployment has no Google key. The width is
    # still pinned whenever the group exists, because mixing widths corrupts a collection silently; there is
    # simply nothing to pin when it is absent.
    if "embedding-google" in deployments:
        assert deployments["embedding-google"]["litellm_params"]["dimensions"] == 1536
    assert deployments["embed.default"]["litellm_params"]["model"] == "ollama/bge-m3"


@pytest.mark.usefixtures("native_litellm")
def test_native_router_translates_supported_haiku_top_p_and_prices_100k_boundary():
    import litellm
    from litellm import ModelResponse, Router, Usage
    from litellm.utils import get_optional_params
    from gateway_hooks import GatewayPolicyHook
    GatewayPolicyHook()
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    deployments = [copy.deepcopy(m) for m in config["model_list"] if m["model_name"] in ("claude", "gemini")]
    for entry in deployments:
        entry["litellm_params"]["api_key"] = "test-only"
    router = Router(model_list=deployments)
    optional = get_optional_params(model="claude-haiku-5-5", custom_llm_provider="anthropic", top_p=0.99, drop_params=False)
    assert optional["top_p"] == 0.99
    claude = next(m for m in router.model_list if m["model_name"] == "claude")
    gemini = next(m for m in router.model_list if m["model_name"] == "gemini")
    for prompt_tokens, want in [(100000, 0.0105), (100001, 0.0525005)]:
        response = ModelResponse(model="claude-haiku-5-5", usage=Usage(
            prompt_tokens=prompt_tokens, completion_tokens=1000, total_tokens=prompt_tokens + 1000))
        cost = litellm.completion_cost(completion_response=response, model="anthropic/claude-haiku-5-5",
            custom_llm_provider="anthropic", router_model_id=claude["model_info"]["id"])
        assert cost == pytest.approx(want)
    response = ModelResponse(model="gemini-3.8-flash", usage=Usage(prompt_tokens=1000, completion_tokens=1000, total_tokens=2000))
    assert litellm.completion_cost(completion_response=response, model="gemini/gemini-3.8-flash",
        custom_llm_provider="gemini", router_model_id=gemini["model_info"]["id"]) == pytest.approx(0.0045)


def test_reconciliation_never_widens_existing_restrictions():
    assert bootstrap.key_reconciliation({"team_id": "old", "models": ["embed.default"]}, "new",
        ["embed.default", "worker"]) == {"team_id": "new"}
    with pytest.raises(bootstrap.GatewayError):
        bootstrap.key_reconciliation({"models": ["worker"]}, "new", ["embed.default"])


@pytest.mark.parametrize("canonical,legacy,want", [("canonical-test", "legacy-test", "canonical-test"),
                                                  ("", "legacy-test", "legacy-test"), ("", "", "")])
def test_compose_credential_mapping_prefers_nonempty_canonical_name(canonical, legacy, want):
    env = {**os.environ, "ANTHROPIC_API_KEY": canonical, "CLAUDE_API_KEY": legacy,
           "GOOGLE_API_KEY": "google-test", "GF_ADMIN_PASSWORD": "staging-test-only", "DB_DATABASE": "gateway_fixture",
           "EMBED_UPSTREAM": "http://embed.invalid:11434"}
    result = subprocess.run(["docker", "compose", "--env-file", str(ROOT / "ops/staging/staging.env"),
        "-f", str(ROOT / "docker-compose.yml"), "config", "--format", "json"],
        env=env, capture_output=True, text=True)
    assert result.returncode == 0, "compose validation failed"
    provider_env = json.loads(result.stdout)["services"]["litellm"]["environment"]
    assert provider_env["ANTHROPIC_API_KEY"] == want
    assert provider_env["GEMINI_API_KEY"] == "google-test"


@pytest.mark.usefixtures("native_litellm")
def test_native_config_callback_loader_preserves_haiku_metadata():
    import litellm
    from litellm.proxy.types_utils.utils import get_instance_fn
    before = copy.deepcopy(litellm.model_cost["claude-haiku-5-5"])
    callback = get_instance_fn(value="gateway_hooks.proxy_handler_instance", config_file_path=str(ROOT / "src/config.yaml"))
    callback.__init__()
    after = litellm.model_cost["claude-haiku-5-5"]
    for field, value in before.items():
        if field != "supports_sampling_params":
            assert after[field] == value
    assert after["supports_sampling_params"] is True


def test_pricing_validator_rejects_missing_nonfinite_and_negative_rates():
    from provider_policy import validate_pricing
    for value in (None, float("nan"), float("inf"), -1, "0.01"):
        with pytest.raises(ValueError):
            validate_pricing({"model_name": "paid", "model_info": {
                "input_cost_per_token": value, "output_cost_per_token": 0.1}})


def test_gemini_stale_introductory_price_blocks_requests(monkeypatch):
    import provider_policy
    from datetime import date
    class ExpiredDate(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)
    monkeypatch.setattr(provider_policy, "date", ExpiredDate)
    with pytest.raises(ValueError, match="pricing expired"):
        provider_policy.validate_request("gemini", {})


def test_config_validation_command_fails_for_an_unpriced_registered_provider(tmp_path):
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    next(m for m in config["model_list"] if m["model_name"] == "claude")["model_info"]["input_cost_per_token"] = 0
    broken = tmp_path / "config.yaml"
    broken.write_text(yaml.safe_dump(config))
    result = subprocess.run([sys.executable, str(ROOT / "src/provider_policy.py"), str(broken)], capture_output=True, text=True)
    assert result.returncode == 1
    assert "input_cost_per_token" in result.stderr


def test_bootstrap_creates_policy_and_restricted_key_once(tmp_path, monkeypatch):
    manifest = tmp_path / "teams.yaml"
    manifest.write_text(yaml.safe_dump({"teams": [{"team_alias": "new-team", "aliases": ["*"],
        "guardrail_policy": "strict", "cache_mode": "semantic", "keys": [
            {"key_alias": "embed-client", "aliases": ["embed.default"], "rpm_limit": 4, "duration": "90d"}]}]}))
    teams, keys, writes = [], [], []
    def api(base, master, path, payload=None):
        route = urlsplit(path).path
        if route == "/v1/models":
            return {"data": [{"id": "worker"}, {"id": "embed.default"}]}
        if route == "/team/list":
            return copy.deepcopy(teams)
        if route == "/key/list":
            return {"keys": copy.deepcopy(keys), "total_pages": 1}
        writes.append((route, copy.deepcopy(payload)))
        if route == "/team/new":
            teams.append({"team_id": "new-id", **payload})
            return teams[-1]
        if route == "/key/generate":
            keys.append({"token": "hash-created", **payload})
            return {"key": "staging-test-only", "token": "hash-created"}
        pytest.fail(f"unexpected mutation {route}")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only")
    monkeypatch.setattr(bootstrap, "call", api)
    monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
    monkeypatch.setattr(bootstrap, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])
    assert bootstrap.main() == 0
    assert bootstrap.main() == 0
    assert writes == [("/team/new", {"team_alias": "new-team", "models": ["embed.default", "worker"],
        "metadata": {"guardrail_policy": "strict", "cache_mode": "semantic"}}),
        ("/key/generate", {"team_id": "new-id", "key_alias": "embed-client", "models": ["embed.default"],
                           "rpm_limit": 4, "duration": "90d"})]


def _budget_api(teams, keys, writes, catalogue=("worker", "embed.default")):
    """A gateway that stores model_max_budget the way LiteLLM does: as a whole BudgetConfig, with every
    member the caller did not give echoed back as null."""
    def api(base, master, path, payload=None):
        route = urlsplit(path).path
        if route == "/v1/models":
            return {"data": [{"id": m} for m in catalogue]}
        if route == "/team/list":
            return copy.deepcopy(teams)
        if route == "/key/list":
            return {"keys": copy.deepcopy(keys), "total_pages": 1}
        writes.append((route, copy.deepcopy(payload)))
        stored = copy.deepcopy(payload)
        if "model_max_budget" in stored:
            stored["model_max_budget"] = {
                model: {"max_budget": None, "budget_duration": None, "tpm_limit": None, "rpm_limit": None,
                        **config}
                for model, config in stored["model_max_budget"].items()}
        if route == "/team/new":
            teams.append({"team_id": "new-id", **stored})
            return teams[-1]
        if route == "/key/generate":
            keys.append({"token": "hash-created", **stored})
            return {"key": "staging-test-only", "token": "hash-created"}
        pytest.fail(f"unexpected mutation {route}")
    return api


def test_per_model_budget_is_applied_once_and_not_rewritten_by_the_null_members_litellm_echoes(
        tmp_path, monkeypatch):
    """A team budget caps every model it can call together, so `max_budget` alone cannot stop one expensive
    model from eating the month. model_max_budget caps them one by one -- but LiteLLM returns it as a full
    BudgetConfig, and comparing that to the three fields teams.yaml declares makes every run report drift and
    rewrite the team, which is how a bootstrap script stops being safe to re-run."""
    manifest = tmp_path / "teams.yaml"
    manifest.write_text(yaml.safe_dump({"teams": [{
        "team_alias": "capped", "aliases": ["*"],
        "model_max_budget": {"worker": {"max_budget": 5, "budget_duration": "30d"}},
        "keys": [{"key_alias": "capped-prod",
                  "model_max_budget": {"worker": {"max_budget": 2, "budget_duration": "30d"}}}]}]}))
    teams, keys, writes = [], [], []
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only")
    monkeypatch.setattr(bootstrap, "call", _budget_api(teams, keys, writes))
    monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
    monkeypatch.setattr(bootstrap, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])

    assert bootstrap.main() == 0
    assert [route for route, _ in writes] == ["/team/new", "/key/generate"]
    assert dict(writes)["/team/new"]["model_max_budget"] == {"worker": {"max_budget": 5,
                                                                       "budget_duration": "30d"}}
    assert dict(writes)["/key/generate"]["model_max_budget"] == {"worker": {"max_budget": 2,
                                                                           "budget_duration": "30d"}}
    assert bootstrap.main() == 0, "a second run must be a no-op"
    assert [route for route, _ in writes] == ["/team/new", "/key/generate"], "the echoed nulls are not drift"


@pytest.mark.parametrize("where", ["team", "key"])
def test_a_per_model_budget_on_a_model_the_allowlist_refuses_is_rejected_before_any_team_is_written(
        tmp_path, monkeypatch, where):
    """The budget would be stored and never charged: no request can name a model the allowlist refuses, so the
    counter stays at zero forever while /team/info reports the cap. A typo is an uncapped team that reads as
    capped, which is the one failure this field can produce silently."""
    budget = {"model_max_budget": {"wroker": {"max_budget": 5, "budget_duration": "30d"}}}
    team = {"team_alias": "capped", "aliases": ["worker"], "keys": [{"key_alias": "capped-prod"}]}
    team.update(budget) if where == "team" else team["keys"][0].update(budget)
    manifest = tmp_path / "teams.yaml"
    manifest.write_text(yaml.safe_dump({"teams": [team]}))
    writes = []
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only")
    monkeypatch.setattr(bootstrap, "call", _budget_api([], [], writes))
    monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
    monkeypatch.setattr(bootstrap, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])

    with pytest.raises(bootstrap.GatewayError):
        bootstrap.main()
    assert writes == [], "nothing is written when a budget names a model the allowlist refuses"
