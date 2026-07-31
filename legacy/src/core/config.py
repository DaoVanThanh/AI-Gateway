"""Load and validate gateway.yaml into typed config; stamp a version hash."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field, ValidationError

from .errors import ConfigError


class ModelPricing(BaseModel):
    input_per_1m: float = 0.0
    output_per_1m: float = 0.0


class ProviderConfig(BaseModel):
    type: str
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None
    project_env: Optional[str] = None
    location_env: Optional[str] = None
    rpm: Optional[int] = None
    max_concurrency: int = 8
    supports_stream_options: bool = True
    models: dict[str, ModelPricing] = Field(default_factory=dict)


class ChainStep(BaseModel):
    provider: str
    model: str


class AliasCache(BaseModel):
    enabled: bool = False
    ttl_seconds: Optional[int] = None


class AliasConfig(BaseModel):
    chain: list[ChainStep]
    params: dict[str, Any] = Field(default_factory=dict)
    force_params: dict[str, Any] = Field(default_factory=dict)
    cache: AliasCache = Field(default_factory=AliasCache)


class RetryConfig(BaseModel):
    max_attempts_per_provider: int = 2
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0
    respect_retry_after: bool = True
    retry_after_cap_seconds: float = 15.0
    retry_on_status: list[int] = Field(default_factory=lambda: [429, 500, 502, 503, 504])


class BreakerConfig(BaseModel):
    failure_threshold: int = 4
    cooldown_seconds: float = 60.0


class CacheConfig(BaseModel):
    default_ttl_seconds: int = 3600
    only_when_temperature_zero: bool = True


class GatewayTimeouts(BaseModel):
    request_timeout_seconds: float = 120.0
    connect_timeout_seconds: float = 10.0


class GatewayConfig(BaseModel):
    gateway: GatewayTimeouts = Field(default_factory=GatewayTimeouts)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    breaker: BreakerConfig = Field(default_factory=BreakerConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    providers: dict[str, ProviderConfig]
    aliases: dict[str, AliasConfig]
    version: str = "unknown"

    def validate_refs(self) -> None:
        for alias, acfg in self.aliases.items():
            if not acfg.chain:
                raise ConfigError(f"alias {alias!r} has empty chain")
            for step in acfg.chain:
                p = self.providers.get(step.provider)
                if p is None:
                    raise ConfigError(f"alias {alias!r} references unknown provider {step.provider!r}")
                if p.models and step.model not in p.models:
                    raise ConfigError(f"alias {alias!r} references model {step.model!r} not declared under provider {step.provider!r}")


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "gateway.yaml"


def load_gateway_config(path: Optional[str] = None) -> GatewayConfig:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        raise ConfigError(f"gateway config not found: {cfg_path}")
    raw_text = cfg_path.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(raw_text) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {cfg_path}: {e}") from e
    data.pop("version", None)
    version = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:8]
    try:
        cfg = GatewayConfig(**data, version=version)
    except ValidationError as e:
        raise ConfigError(f"invalid gateway config: {e}") from e
    cfg.validate_refs()
    return cfg
