import pytest

from llm_gateway.routing.resolver import resolve_alias
from tests.helpers import make_config


def test_param_merge_request_overrides_alias():
    cfg = make_config()
    r = resolve_alias(cfg, {"model": "supervisor", "messages": [], "temperature": 0.9})
    assert r.params["temperature"] == 0.9
    assert r.alias == "supervisor"
    assert len(r.chain) == 2


def test_alias_defaults():
    cfg = make_config()
    r = resolve_alias(cfg, {"model": "router", "messages": []})
    assert r.params["temperature"] == 0.0
    assert r.cache_enabled is True
    assert r.cache_ttl == 60


def test_unknown_alias():
    cfg = make_config()
    with pytest.raises(KeyError):
        resolve_alias(cfg, {"model": "nope", "messages": []})
