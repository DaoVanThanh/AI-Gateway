"""Run inside the disposable native stage; pause only this probe's process.

The real native lifespan/auth/Redis limiter/DB/scanners run unchanged. Test-local
wrappers pause after quota acquisition or public admission, before deployment.
"""
import asyncio
import sys
from contextvars import ContextVar
from uuid import uuid4

sys.path.insert(0, "/gateway")
import httpx
from gateway_app import app
from gateway_context import client_request_context
import gateway_app
from gateway_routing import _pending_auth
from litellm.proxy import proxy_server
from litellm.proxy.hooks.parallel_request_limiter_v3 import get_request_stash
from litellm.proxy.spend_tracking import budget_reservation as budgets


async def main():
    async with proxy_server.app.router.lifespan_context(proxy_server.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            admin_headers = {"Authorization": "Bearer sk-test-staging-local-only-do-not-use-in-production"}
            async def admin(path, payload):
                result = await client.post(path, headers=admin_headers, json=payload)
                assert result.status_code == 200, (path, result.status_code)
                return result.json()
            team_id = (await admin("/team/new", {"team_alias": "cancel-probe-" + uuid4().hex,
                "models": ["claude"], "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}}))["team_id"]
            keys = []
            limiter = proxy_server.proxy_logging_obj.get_proxy_hook("parallel_request_limiter")
            redis_timeout = limiter.internal_usage_cache.dual_cache.redis_cache.redis_kwargs["socket_timeout"]
            prisma = proxy_server.prisma_client.db._original_prisma
            db_timeout = prisma._engine.session.session_kwargs["timeout"]
            assert redis_timeout == 5.0 and db_timeout.read == 30.0 and db_timeout.connect == 30.0
            assert prisma._connect_timeout.total_seconds() == 10.0
            print("PASS I/O bounds: Redis socket=5s; Prisma HTTP=30s, engine connect=10s", flush=True)
            native_quota = limiter.async_pre_call_hook
            native_pre = proxy_server.proxy_logging_obj.pre_call_hook
            native_reserve = budgets._reserve_reservable_counters
            auth_release = asyncio.Event()
            marker = ContextVar("auth_probe", default=None)
            quota_calls = 0
            entered = asyncio.Event()
            phase, held = None, {}
            async def pause(auth):
                nonlocal phase
                held.update(reservation=auth.budget_reservation, stash=get_request_stash(),
                            context=client_request_context.get())
                phase = None
                entered.set()
                await asyncio.Event().wait()
            async def quota(*args, **kwargs):
                nonlocal quota_calls
                quota_calls += 1
                result = await native_quota(*args, **kwargs)
                if phase == "quota":
                    await pause(kwargs["user_api_key_dict"])
                return result
            async def pre(*args, **kwargs):
                if (args[1] if len(args) > 1 else kwargs.get("data", {})).get("model") == "claude":
                    assert marker.get() == "native-auth", "shielded auth lost its native ContextVar"
                if phase == "admission" and kwargs.get("guardrails_only"):
                    await pause(args[0] if args else kwargs["user_api_key_dict"])
                return await native_pre(*args, **kwargs)
            async def reserve(*args, **kwargs):
                nonlocal phase
                result = await native_reserve(*args, **kwargs)
                marker.set("native-auth")
                routed = bool((client_request_context.get() or {}).get("routing"))
                if phase in {"auth_admission", "auth_deadline"} and not routed or phase == "auth_child" and routed:
                    held.update(entries=kwargs["applied_entries"], cost=result)
                    phase = None
                    entered.set()
                    await auth_release.wait()
                return result
            limiter.async_pre_call_hook = quota
            proxy_server.proxy_logging_obj.pre_call_hook = pre
            budgets._reserve_reservable_counters = reserve
            try:
                for target in ("quota", "admission"):
                    key = (await admin("/key/generate", {"team_id": team_id, "models": ["claude"],
                        "max_parallel_requests": 1, "max_budget": 1, "budget_duration": "1d"}))["key"]
                    keys.append(key)
                    headers = {"Authorization": "Bearer " + key}
                    payload = {"model": "claude", "messages": [{"role": "user", "content": "cancellation probe"}]}
                    # Two cycles catch both a leak and an accidental double release.
                    for _ in range(2):
                        entered.clear()
                        held.clear()
                        phase = target
                        pending = asyncio.create_task(client.post("/v1/chat/completions", headers=headers, json=payload))
                        try:
                            await asyncio.wait_for(entered.wait(), 15)
                            assert isinstance(held["reservation"], dict), "native budget reservation required"
                            assert not held["reservation"]["finalized"]
                            assert "native_attempt_data" not in held["context"], "must pause before deployment hook"
                            if target == "quota":
                                assert held["stash"].parallel_slot is not None
                                extra = await client.post("/v1/chat/completions", headers=headers, json=payload)
                                assert extra.status_code == 429, "active request must hold exactly one native slot"
                        finally:
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                        recovered = await client.post("/v1/chat/completions", headers=headers, json=payload)
                        assert recovered.status_code == 200, f"{target}: next request blocked after cancellation: {recovered.status_code}"
                        assert held["reservation"]["finalized"], "native reservation was not released"
                        if target == "quota":
                            assert held["stash"].parallel_slot is None
                    print(f"PASS {target}: two cancel/recovery cycles; native reservation finalized", flush=True)
                for target in ("auth_admission", "auth_child", "auth_deadline"):
                    key = (await admin("/key/generate", {"team_id": team_id, "models": ["claude"],
                        "max_budget": 1, "budget_duration": "1d"}))["key"]
                    keys.append(key)
                    entered.clear()
                    held.clear()
                    auth_release.clear()
                    phase = target
                    before = quota_calls
                    old_timeout = gateway_app.REQUEST_TIMEOUT_SECONDS
                    if target == "auth_deadline":
                        gateway_app.REQUEST_TIMEOUT_SECONDS = 1
                    pending = asyncio.create_task(client.post("/v1/chat/completions",
                        headers={"Authorization": "Bearer " + key}, json=payload))
                    try:
                        await asyncio.wait_for(entered.wait(), 15)
                        assert held["entries"], "pause after real native budget counter mutation"
                        if target == "auth_deadline":
                            response = await asyncio.wait_for(pending, 2)
                            assert response.status_code == 504, "deadline must finish before auth cleanup"
                        else:
                            pending.cancel()
                            pending.cancel()  # Repeated disconnect/cancellation cannot cancel auth cleanup.
                            await asyncio.gather(pending, return_exceptions=True)
                        assert _pending_auth, "unpublished native reservation must finish after cancellation"
                        auth_release.set()
                        await asyncio.gather(*tuple(_pending_auth), return_exceptions=True)
                        values = [await proxy_server.get_current_spend(counter_key=e["counter_key"], fallback_spend=0)
                                  for e in held["entries"]]
                        assert all(abs(v) < 1e-10 for v in values), "auth cancellation stranded native budget before publication"
                        assert quota_calls == before, "canceled authentication must never dispatch inference"
                        print(f"PASS {target}: unpublished reservation released; no inference after cancellation", flush=True)
                    finally:
                        gateway_app.REQUEST_TIMEOUT_SECONDS = old_timeout
                        auth_release.set()
                        pending.cancel()
                        await asyncio.gather(pending, *tuple(_pending_auth), return_exceptions=True)
                        # Failed RED runs must not leave this disposable key's reservation behind.
                        for entry in held.get("entries", []):
                            value = await proxy_server.get_current_spend(counter_key=entry["counter_key"], fallback_spend=0)
                            if value > 1e-10:
                                await budgets._release_applied_entries_best_effort(entries=[entry], default_reserved_cost=held["cost"])
            finally:
                limiter.async_pre_call_hook = native_quota
                proxy_server.proxy_logging_obj.pre_call_hook = native_pre
                budgets._reserve_reservable_counters = native_reserve
                if keys:
                    await admin("/key/delete", {"keys": keys})
                await admin("/team/delete", {"team_ids": [team_id]})


asyncio.run(main())
