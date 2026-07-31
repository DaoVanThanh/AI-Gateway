import pytest

from llm_gateway.core.config import AliasConfig, ChainStep, GatewayConfig, ModelPricing, ProviderConfig
from llm_gateway.core.errors import ConfigError


def test_unknown_provider_ref():
    cfg = GatewayConfig(
        providers={"pa": ProviderConfig(type="openai_compat")},
        aliases={"x": AliasConfig(chain=[ChainStep(provider="nope", model="m")])},
        version="t",
    )
    with pytest.raises(ConfigError):
        cfg.validate_refs()


def test_unknown_model_ref():
    cfg = GatewayConfig(
        providers={"pa": ProviderConfig(type="openai_compat", models={"ma": ModelPricing()})},
        aliases={"x": AliasConfig(chain=[ChainStep(provider="pa", model="zzz")])},
        version="t",
    )
    with pytest.raises(ConfigError):
        cfg.validate_refs()


def test_empty_chain():
    cfg = GatewayConfig(
        providers={"pa": ProviderConfig(type="openai_compat")},
        aliases={"x": AliasConfig(chain=[])},
        version="t",
    )
    with pytest.raises(ConfigError):
        cfg.validate_refs()


def test_valid_ok():
    cfg = GatewayConfig(
        providers={"pa": ProviderConfig(type="openai_compat", models={"ma": ModelPricing()})},
        aliases={"x": AliasConfig(chain=[ChainStep(provider="pa", model="ma")])},
        version="t",
    )
    cfg.validate_refs()
