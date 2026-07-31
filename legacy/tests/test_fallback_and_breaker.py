import asyncio

import pytest

from llm_gateway.core.config import ChainStep
from llm_gateway.core.errors import AllProvidersFailed, ProviderHTTPError
from llm_gateway.routing.breaker import CircuitBreaker
from tests.helpers import FakeAdapter, make_engine, ok_response


def test_hop_on_429():
    a = FakeAdapter("pa", behaviors=[ProviderHTTPError(429, provider="pa")])
    b = FakeAdapter("pb", behaviors=[ok_response("fromB")])
    eng = make_engine({"pa": a, "pb": b})
    chain = [ChainStep(provider="pa", model="ma"), ChainStep(provider="pb", model="mb")]
    resp, meta = asyncio.run(eng.execute("supervisor", chain, {"messages": []}))
    assert meta.provider == "pb"
    assert meta.fallback_used is True
    assert resp["choices"][0]["message"]["content"] == "fromB"


def test_all_fail_raises():
    a = FakeAdapter("pa", behaviors=[ProviderHTTPError(500, provider="pa")])
    b = FakeAdapter("pb", behaviors=[ProviderHTTPError(500, provider="pb")])
    eng = make_engine({"pa": a, "pb": b})
    chain = [ChainStep(provider="pa", model="ma"), ChainStep(provider="pb", model="mb")]
    with pytest.raises(AllProvidersFailed):
        asyncio.run(eng.execute("supervisor", chain, {"messages": []}))


def test_non_retryable_status_hops_without_retry():
    a = FakeAdapter("pa", behaviors=[ProviderHTTPError(400, provider="pa")])
    b = FakeAdapter("pb", behaviors=[ok_response("fromB")])
    eng = make_engine({"pa": a, "pb": b})
    chain = [ChainStep(provider="pa", model="ma"), ChainStep(provider="pb", model="mb")]
    resp, meta = asyncio.run(eng.execute("supervisor", chain, {"messages": []}))
    assert meta.provider == "pb"
    assert a.calls == 1


def test_breaker_opens_after_threshold():
    br = CircuitBreaker(failure_threshold=2, cooldown_seconds=60)
    br.record_failure("p")
    assert br.allow("p") is True
    br.record_failure("p")
    assert br.allow("p") is False


def test_breaker_halfopen_after_cooldown():
    br = CircuitBreaker(failure_threshold=1, cooldown_seconds=0)
    br.record_failure("p")
    assert br.allow("p") is True


def test_unavailable_provider_skipped():
    a = FakeAdapter("pa", available=False)
    b = FakeAdapter("pb", behaviors=[ok_response("fromB")])
    eng = make_engine({"pa": a, "pb": b})
    chain = [ChainStep(provider="pa", model="ma"), ChainStep(provider="pb", model="mb")]
    resp, meta = asyncio.run(eng.execute("supervisor", chain, {"messages": []}))
    assert meta.provider == "pb"
    assert a.calls == 0
