"""Gateway policy hook for LiteLLM Proxy.

Reproduces the legacy gateway's cache rule (legacy/src/cache/response_cache.py +
legacy gateway.yaml `cache.only_when_temperature_zero` / per-alias `cache.enabled`):
only allow-listed model groups get cached, and only at temperature 0.
Everything else is forced to bypass the Redis cache.

Registered in config.yaml:
    litellm_settings:
      callbacks: [gateway_hooks.proxy_handler_instance]

Also the future home of any hard param overrides (legacy `force_params`,
currently empty in gateway.yaml so nothing is enforced here yet).
"""

from typing import Optional

from litellm.integrations.custom_logger import CustomLogger

# Model groups allowed to hit/store cache. Everything else is forced to bypass.
#   router     - classification calls at temperature 0 (legacy cache.enabled)
#   embedding  - embeddings are deterministic, so caching them is a large saving
#                when an app re-indexes a RAG corpus over unchanged chunks.
#                Requires "aembedding"/"embedding" in cache_params.supported_call_types.
# Adding a group here without adding its call type there (or vice versa) silently
# does nothing, which is why both sides carry a comment pointing at the other.
#   embedding-* - every embedding group, plus the "embedding" pointer clients use.
#                 The hook sees whatever the client sent, so both the alias and
#                 the concrete group names have to be listed.
CACHE_ALLOWED_GROUPS = {"router", "embedding", "embedding-google", "embedding-nvidia"}


class GatewayPolicyHook(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict,
        cache,
        data: dict,
        call_type: str,
    ) -> Optional[dict]:
        group = data.get("model")
        temp = data.get("temperature")
        # temp None is safe to treat as cacheable: cache-allowed groups default
        # to temperature 0.0 at the deployment level (config.yaml)
        cacheable = group in CACHE_ALLOWED_GROUPS and temp in (None, 0, 0.0)
        if not cacheable:
            data["cache"] = {"no-cache": True, "no-store": True}
        # force_params equivalent goes here if ever needed, e.g.:
        # if group == "router":
        #     data["max_tokens"] = min(data.get("max_tokens") or 512, 512)
        return data


proxy_handler_instance = GatewayPolicyHook()
