"""Upgrade regressions. Run with --runxfail to see unresolved task gates."""
import asyncio
import copy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def config():
    return yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))


@pytest.mark.usefixtures("native_litellm")
def test_presidio_output_replaces_pii_in_response():
    from litellm.proxy.guardrails.guardrail_hooks.presidio import _OPTIONAL_PresidioPIIMasking
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm import ModelResponse

    params = next(g["litellm_params"] for g in config()["guardrails"]
                  if g["guardrail_name"] == "presidio-pii-output").copy()
    params.pop("guardrail")
    params["event_hook"] = params.pop("mode")
    guard = _OPTIONAL_PresidioPIIMasking(
        mock_testing=True, mock_redacted_text={"text": "<EMAIL_ADDRESS>", "items": []},
        guardrail_name="presidio-pii-output", **params,
    )
    response = ModelResponse(choices=[{"message": {"role": "assistant", "content": "user@example.com"}}])
    masked = asyncio.run(guard.async_post_call_success_hook(
        data={"guardrails": ["presidio-pii-output"]},
        user_api_key_dict=UserAPIKeyAuth(), response=response,
    ))
    assert masked.choices[0].message.content == "<EMAIL_ADDRESS>"


@pytest.mark.usefixtures("native_litellm")
def test_presidio_preserves_null_tool_history_and_masks_correct_index():
    from litellm.proxy.guardrails.guardrail_hooks.presidio import _OPTIONAL_PresidioPIIMasking
    from litellm.proxy._types import UserAPIKeyAuth

    guard = _OPTIONAL_PresidioPIIMasking(
        mock_testing=True, mock_redacted_text={"text": "<EMAIL_ADDRESS>", "items": []},
        guardrail_name="test-pii", event_hook="pre_call", default_on=True,
    )
    tool = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    ]}
    data = {"model": "worker", "messages": [copy.deepcopy(tool),
            {"role": "tool", "tool_call_id": "call_1", "content": "user@example.com"}]}
    result = asyncio.run(guard.async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(), cache=None, data=data, call_type="completion"))
    assert result["messages"][0] == tool
    assert result["messages"][1]["content"] == "<EMAIL_ADDRESS>"


def test_bootstrap_second_run_does_not_duplicate_key_on_page_two(tmp_path, monkeypatch):
    import bootstrap_teams as bootstrap

    spec = tmp_path / "teams.yaml"
    spec.write_text(yaml.safe_dump({"teams": [{"team_alias": "test-team", "aliases": ["worker"],
                                             "keys": [{"key_alias": "existing-page-two"}]}]}))
    created = []
    # Emulates the target API: key/list defaults to hashed token strings; full objects
    # require return_full_object=true, and the desired alias is beyond its first page.
    def api(base, key, path, payload=None):
        from urllib.parse import parse_qs, urlsplit
        route, query = urlsplit(path).path, parse_qs(urlsplit(path).query)
        if route == "/v1/models":
            return {"data": [{"id": "worker"}]}
        if route == "/team/list":
            return [{"team_id": "team-1", "team_alias": "test-team", "models": ["worker"],
                     "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}}]
        if route == "/key/list":
            page = int(query.get("page", ["1"])[0])
            aliases = [f"other-{i}" for i in range(10)] if page == 1 else ["existing-page-two"]
            keys = [{"key_alias": x, "token": f"hash-{x}"} for x in aliases]
            if query.get("return_full_object") != ["true"]:
                keys = [x["token"] for x in keys]
            return {"keys": keys, "total_count": 11, "current_page": page, "total_pages": 2}
        if route == "/key/generate":
            created.append(payload)
            return {"key": "sk-test-only-not-a-provider-key"}
        raise AssertionError(f"unexpected bootstrap call: {path}")

    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-test-only")
    monkeypatch.setenv("GATEWAY_URL", "http://test.invalid")
    monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
    monkeypatch.setattr(bootstrap, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["bootstrap_teams.py", "--file", str(spec)])
    with patch.object(bootstrap, "call", side_effect=api):
        assert bootstrap.main() == 0
        assert bootstrap.main() == 0
    assert created == [], "Existing page-two key was generated again"



@pytest.mark.usefixtures("native_litellm")
def test_embed_default_is_cacheable_without_changing_vectors():
    from gateway_hooks import GatewayPolicyHook
    from litellm.proxy._types import UserAPIKeyAuth
    request = {"model": "embed.default", "input": "unchanged local corpus"}
    result = asyncio.run(GatewayPolicyHook().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(), cache=None, data=request, call_type="aembedding"))
    assert result.get("cache", {}).get("no-cache") is not True
    assert result.get("cache", {}).get("no-store") is not True
    assert result["input"] == "unchanged local corpus"


def test_smoke_pricing_accepts_resolved_paid_price():
    # libjq evaluates the actual smoke expression, including its fallback semantics.
    import jq
    smoke = (ROOT / "src/smoke.sh").read_text(encoding="utf-8")
    start = smoke.index("UNPRICED=\"$(echo \"$MINFO\" | jq -r '")
    expression = smoke[start:].split("jq -r '", 1)[1].split("' 2>/dev/null", 1)[0]
    info = {"data": [{"model_name": "worker", "litellm_params": {"model": "anthropic/claude-sonnet-4-6"},
                      "model_info": {"input_cost_per_token": 0.000003, "output_cost_per_token": 0.000015}}]}
    assert jq.compile(expression).input_value(info).all() == [], "Resolved paid deployment wrongly reported unpriced"


@pytest.mark.usefixtures("native_litellm")
@pytest.mark.parametrize("field", ["tools", "messages"])
def test_a_present_but_null_optional_collection_is_not_a_permission_error(field, monkeypatch):
    """OpenAI clients send `tools: null` to mean "no tools"; the hook used to iterate it and die.

    data.get("tools", []) returns None when the key is present with a null value, so the default never applied. The
    TypeError surfaced to the caller as 403, which says the key is not allowed to do this -- a caller with a correct
    key and a legal request reading that it lacks permission, and no provider call in sight to explain it.
    """
    from gateway_hooks import GatewayPolicyHook
    from test_guardrails import auth, runtime
    data = {"model": "claude", "messages": [{"role": "user", "content": "safe request"}], field: None}

    async def run():
        async with runtime(monkeypatch) as (proxy, _):
            return await proxy.pre_call_hook(auth(), copy.deepcopy(data), "acompletion")

    result = asyncio.run(run())
    assert result is not None, "a null optional collection must read as absent, not raise"
