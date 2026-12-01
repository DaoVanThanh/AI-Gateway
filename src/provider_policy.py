"""Admission rules shared by explicit aliases and the automatic router.

Prices verified against official model documentation on 2026-10-19. LiteLLM
handles provider translation and tiered spend calculation; no SDK overrides.
"""
from datetime import date
import math

CLAUDE_MODEL = "anthropic/claude-haiku-5-5"
SONNET_MODEL = "anthropic/claude-sonnet-5-5"
GEMINI_MODEL = "gemini/gemini-3.8-flash"
GEMINI_PRICE_VALID_UNTIL = date(2026, 12, 31)

# Every alias and model string that reaches an Anthropic deployment. Listing them in one place is the point: when
# chat.fast, chat.critic and chat.strong were added they were left out of the check below, so a request Anthropic
# cannot honour -- temperature 0, say -- was not refused here. It went on to the native router, whose pre-call check
# filtered out the only deployment and returned 429, telling the caller to wait for a request that can never succeed.
HAIKU_ALIASES = ("claude", "chat.fast", "chat.critic", CLAUDE_MODEL, "claude-haiku-5-5")
SONNET_ALIASES = ("sonnet", "chat.strong", SONNET_MODEL, "claude-sonnet-5-5")


def incompatibility_reason(model: str, data: dict) -> str | None:
    """Return why Haiku cannot honor a request, without altering any parameter."""
    if model in ("openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free") and (data.get("response_format") or {}).get("type") == "json_schema":
        return "selected model does not support structured response schemas"
    sonnet = model in SONNET_ALIASES
    if not sonnet and model not in HAIKU_ALIASES:
        return None
    # Check the provider payload too: extra_body may override top-level fields
    # when native provider translation assembles the actual upstream body.
    params = {**data, **(data.get("extra_body") or {})}
    choice = params.get("tool_choice")
    if sonnet and (choice == "required" or isinstance(choice, dict) and choice.get("type") in ("function", "tool", "any")):
        return "sonnet does not support forced tool use"
    if data.get("extra_body"):
        reason = incompatibility_reason(model, {k: v for k, v in data.items() if k != "extra_body"})
        if reason:
            return reason
    if params.get("temperature") is not None and params["temperature"] != 1:
        return "this model supports only temperature=1"
    if params.get("top_p") is not None and params["top_p"] != 0.99:
        return "this model supports only top_p=0.99"
    if params.get("temperature") is not None and params.get("top_p") is not None:
        return "this model does not support temperature and top_p together"
    if params.get("top_k") is not None:
        return "this model does not support top_k"
    messages = params.get("messages") or []
    if messages and messages[-1].get("role") == "assistant":
        return "this model does not support assistant prefill"
    return None


def validate_request(model: str, data: dict) -> None:
    """Client requests cannot opt into silently dropping required parameters."""
    if "model" in (data.get("extra_body") or {}):
        raise ValueError("extra_body.model cannot override the selected model")
    for params in (data, data.get("extra_body") or {}):
        if params.get("drop_params") or params.get("allowed_openai_params") or params.get("additional_drop_params"):
            raise ValueError("client parameter dropping overrides are not supported")
    reason = incompatibility_reason(model, data)
    if reason:
        raise ValueError(reason)
    if model in ("gemini", GEMINI_MODEL) and date.today() > GEMINI_PRICE_VALID_UNTIL:
        raise ValueError("gemini introductory pricing expired; verify and update prices before use")


def validate_pricing(deployment: dict) -> None:
    """Require finite positive input/output prices on the new paid aliases."""
    info = deployment.get("model_info") or {}
    fields = ["input_cost_per_token", "output_cost_per_token"]
    if deployment.get("litellm_params", {}).get("model") == CLAUDE_MODEL:
        fields += ["input_cost_per_token_above_100k_tokens", "output_cost_per_token_above_100k_tokens"]
    for field in fields:
        value = info.get(field)
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{deployment.get('model_name')}: {field} must be a positive finite per-token price")


# Public developer endpoints only; these are not NIM enterprise price claims.
NVIDIA_CHAT = "nvidia_nim/nvidia/nemotron-3-super-120b-a12b"
NVIDIA_EMBED = "nvidia_nim/nvidia/nemotron-3.5-embed-1b"
OPENROUTER_FREE = "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
VERIFIED_MODELS = {
    NVIDIA_CHAT: {"mode": "chat", "litellm_provider": "nvidia_nim", "max_input_tokens": 1000000,
                  "supports_function_calling": True},
    NVIDIA_EMBED: {"mode": "embedding", "litellm_provider": "nvidia_nim"},
    OPENROUTER_FREE: {"mode": "chat", "litellm_provider": "openrouter", "max_input_tokens": 256000,
                      "max_output_tokens": 65536, "supports_function_calling": True,
                      "supports_response_schema": False},
}


def register_verified_models():
    import litellm
    litellm.register_model(model_cost={model: {**info, "input_cost_per_token": 0,
        "output_cost_per_token": 0} for model, info in VERIFIED_MODELS.items()})


def resolved_pricing(params, model_info=None, *, lookup=None):
    """Admission uses the resolved deployment, never an alias or a :free suffix."""
    import litellm
    model = params.get("model", "")
    provider = params.get("custom_llm_provider")
    if provider and not model.startswith(provider + "/"):
        model = provider + "/" + model
    base = (params.get("api_base") or "").rstrip("/")
    exemptions = {
        NVIDIA_CHAT: {"", "https://integrate.api.nvidia.com/v1"},
        NVIDIA_EMBED: {"", "https://integrate.api.nvidia.com/v1"},
        OPENROUTER_FREE: {"", "https://openrouter.ai/api/v1"},
        "ollama/bge-m3": {"http://host.docker.internal:41434", "http://localhost:41434", "http://127.0.0.1:41434",
                          "http://embed-egress:11434"},
        "ollama/bge-m3:latest": {"http://host.docker.internal:41434", "http://localhost:41434", "http://127.0.0.1:41434"},
        "openai/probe-never-answers": {"http://127.0.0.1:9/v1"},
    }
    if model in {"openai/staging-worker", "openai/staging-claude", "openai/staging-gemini", "openai/staging-sonnet",
                 "openai/staging-supervisor", "openai/staging-supervisor-second",
                 "openai/staging-chat-fast", "openai/staging-chat-critic", "openai/staging-chat-strong",
                 "openai/text-embedding-3-small"} and base == "http://mock-provider:8080/v1":
        return {"input_cost_per_token": params.get("input_cost_per_token", 0), "output_cost_per_token": params.get("output_cost_per_token", 0)}
    if base in exemptions.get(model, set()):
        return {"input_cost_per_token": 0, "output_cost_per_token": 0}
    try:
        info = (lookup or litellm.get_model_info)(model=model)
    except Exception:
        info = {}
    info = {**info, **(model_info or {})}
    # Native router registers administrator prices in get_model_info; preserve
    # explicit per-deployment overrides without accepting null or negative data.
    for name in ("input_cost_per_token", "output_cost_per_token"):
        if name in params:
            info[name] = params[name]
    prices = [info.get(name) for name in ("input_cost_per_token", "output_cost_per_token")]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in prices) or prices[0] <= 0:
        raise ValueError("Resolved model pricing is unavailable or not explicitly exempt")
    if model == CLAUDE_MODEL:
        validate_pricing({"model_name": "claude", "litellm_params": {"model": model}, "model_info": info})
    if model == GEMINI_MODEL and date.today() > GEMINI_PRICE_VALID_UNTIL:
        raise ValueError("Gemini introductory pricing expired")
    return info


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    import sys
    import yaml

    parser = argparse.ArgumentParser(description="Validate official provider aliases and prices without network calls")
    parser.add_argument("config", nargs="?", default=str(Path(__file__).with_name("config.yaml")))
    args = parser.parse_args()
    try:
        config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
        if config.get("litellm_settings", {}).get("drop_params") is not False:
            raise ValueError("drop_params must be false")
        for alias, model in (("claude", CLAUDE_MODEL), ("gemini", GEMINI_MODEL)):
            deployments = [m for m in config["model_list"] if m.get("model_name") == alias]
            if len(deployments) != 1 or deployments[0]["litellm_params"]["model"] != model:
                raise ValueError(f"{alias} must map to its verified official model")
            validate_pricing(deployments[0])
        register_verified_models()
        for deployment in config["model_list"]:
            params = deployment["litellm_params"]
            if "*" not in params["model"] and params["model"] != "auto_router/complexity_router":
                resolved_pricing(params, deployment.get("model_info"))
        print("All static provider prices validated; runtime wildcard dispatch requires resolved prices.")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"Provider validation failed: {exc}", file=sys.stderr)
        sys.exit(1)
