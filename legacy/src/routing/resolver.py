"""Resolve a request's alias into a provider chain and merged params."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.config import GatewayConfig
from ..core.schemas import PASSTHROUGH_PARAMS


@dataclass
class ResolvedCall:
    alias: str
    chain: list
    params: dict
    cache_enabled: bool
    cache_ttl: int
    stream: bool


def resolve_alias(config: GatewayConfig, request: dict) -> ResolvedCall:
    alias = request.get("model")
    acfg = config.aliases.get(alias)
    if acfg is None:
        raise KeyError(alias)
    params: dict[str, Any] = {}
    params.update(acfg.params or {})
    for k in PASSTHROUGH_PARAMS:
        if k in request and request[k] is not None:
            params[k] = request[k]
    params.update(acfg.force_params or {})
    ttl = acfg.cache.ttl_seconds or config.cache.default_ttl_seconds
    return ResolvedCall(
        alias=alias,
        chain=list(acfg.chain),
        params=params,
        cache_enabled=bool(acfg.cache.enabled),
        cache_ttl=ttl,
        stream=bool(request.get("stream")),
    )
