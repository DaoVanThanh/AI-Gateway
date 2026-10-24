from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_clients_choose_claude_or_sonnet_explicitly_and_auto_is_not_an_alias():
    """`auto` (a Haiku classifier that picked claude or sonnet) was removed by owner decision, before it ever shipped."""
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    names = [d["model_name"] for d in config["model_list"]]
    assert "auto" not in names
    assert not [d for d in config["model_list"] if str(d["litellm_params"]["model"]).startswith("auto_router/")]
    assert {"claude", "sonnet"} <= set(names)
    for alias in ("claude", "sonnet"):  # the two explicit Anthropic choices need only the one key
        (deployment,) = [d for d in config["model_list"] if d["model_name"] == alias]
        assert deployment["litellm_params"]["api_key"] == "os.environ/ANTHROPIC_API_KEY"


def test_a_chat_alias_is_one_upstream_call_to_a_named_provider():
    """RAG holds a budget reservation per attempt and pins the provider from the response, so each chat.* alias has
    exactly one deployment, names its api_base, and is reachable by no fallback list: a second upstream call it never
    asked for is a charge it cannot reconcile. Prices sit in model_info because a price in litellm_params is
    re-registered without its rates by a /v1/completions call, after which /v1/responses on it bills zero."""
    config = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    routing = config["router_settings"]
    named_in_fallbacks = {n for key in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")
                          for group in (routing.get(key) or []) for source, targets in group.items() for n in (source, *targets)}
    for alias, model in (("chat.fast", "anthropic/claude-haiku-5-5"), ("chat.critic", "anthropic/claude-haiku-5-5"),
                         ("chat.strong", "anthropic/claude-sonnet-5-5")):
        (deployment,) = [d for d in config["model_list"] if d["model_name"] == alias]
        params, info = deployment["litellm_params"], deployment["model_info"]
        assert params["model"] == model and params["api_base"] == "https://api.anthropic.com"
        assert params["api_key"] == "os.environ/ANTHROPIC_API_KEY"
        assert params["num_retries"] == 0 and params["cooldown_time"] == 0
        assert info["input_cost_per_token"] > 0 and info["output_cost_per_token"] > 0
        assert not {"input_cost_per_token", "output_cost_per_token"} & set(params), "a price here bills later calls at zero"
        assert alias not in named_in_fallbacks, "a chat alias must never be re-routed"


def test_a_chat_alias_is_driven_by_the_adapter_and_granted_to_nobody_by_default():
    """Without the adapter there is no x-gateway-selected-model to pin and no per-attempt allowlist check; without
    the wildcard exclusion every team holding "*" would inherit aliases that bill to the academic assistant."""
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from gateway_routing import DIRECT_ALIASES
    spec = yaml.safe_load((ROOT / "src/teams.yaml").read_text(encoding="utf-8"))
    chat = {"chat.fast", "chat.critic", "chat.strong"}
    assert chat <= DIRECT_ALIASES
    # Out of the wildcard, not refused outright: never_grant is absolute and would also refuse the team below,
    # which is how the RAG team was first created with no models at all.
    assert chat <= set(spec["wildcard_excludes"]) and not (chat & set(spec["never_grant"]))
    (team,) = [t for t in spec["teams"] if t["team_alias"] == "rag-academic-assistant"]
    assert set(team["aliases"]) == chat, "the RAG team gets its own aliases and nothing else"
    keys = {k["key_alias"]: k for k in team["keys"]}
    assert keys["ai-orchestrator-worker"]["max_budget"] <= team["max_budget"]
    assert keys["ai-orchestrator-spend-read"]["allowed_routes"] == ["/spend/logs"], "the read key must not reach /v1/*"
    assert "max_budget" not in keys["ai-orchestrator-spend-read"], "a key that cannot spend needs no budget"


@pytest.mark.parametrize("params", [
    {"temperature": 0}, {"top_p": .5}, {"top_k": 3},
    {"tool_choice": "required"},
    {"tool_choice": {"type": "function", "function": {"name": "lookup"}}},
])
def test_sonnet_unsupported_parameters_fail_before_an_upstream_call(params):
    from provider_policy import validate_request
    with pytest.raises(ValueError):
        validate_request("sonnet", params)
