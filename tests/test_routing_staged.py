"""Opt-in real native auth/quota/guardrail routing checks; local providers only."""
import os
import json
import subprocess
import time
import hashlib
from uuid import uuid4
import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_ROUTING_TEST") != "1", reason="Requires isolated native mock fixture")
BASE = "http://127.0.0.1:4400"
MASTER = "sk-test-staging-local-only-do-not-use-in-production"


def test_native_cancel_after_quota_before_deployment_recovers_slot_and_budget():
    from pathlib import Path
    probe = Path(__file__).resolve().parents[1] / "ops/staging/routing_cancel_probe.py"
    result = subprocess.run(["docker", "exec", "-i", "gateway-upgrade-stage-litellm-1", "python", "-"],
                            input=probe.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr[-2500:]
    assert "PASS quota: two cancel/recovery cycles" in result.stdout
    assert "PASS admission: two cancel/recovery cycles" in result.stdout
    for phase in ("auth_admission", "auth_child", "auth_deadline"):
        assert f"PASS {phase}: unpublished reservation released; no inference after cancellation" in result.stdout


def test_native_fallback_reauthenticates_every_selected_alias():
    team_id, keys, team_ids = None, [], []
    with httpx.Client(base_url=BASE, timeout=20) as client:
        def admin(path, body):
            r = client.post(path, json=body, headers={"Authorization": "Bearer " + MASTER})
            assert r.status_code == 200, f"fixture admin failed {r.status_code}"
            return r.json()
        try:
            team_id = admin("/team/new", {"team_alias": "routing-" + uuid4().hex[:12],
                "models": ["claude", "gemini", "sonnet", "worker", "supervisor"],
                "metadata": {"guardrail_policy": "strict", "cache_mode": "exact"}})["team_id"]
            team_ids.append(team_id)
            def key(models, **limits):
                value = admin("/key/generate", {"team_id": team_id, "models": models, **limits})["key"]
                keys.append(value)
                return {"Authorization": "Bearer " + value}
            headers = key(["claude", "gemini", "sonnet", "worker", "supervisor"])
            def ask(model, text, headers=headers, **extra):
                return client.post("/v1/chat/completions", headers=headers, json={"model": model,
                    "messages": [{"role": "user", "content": text}], **extra})
            r = ask("claude", "Hello " + uuid4().hex)
            assert r.status_code == 200, r.text
            assert r.headers["x-gateway-selected-model"] == "claude"
            assert r.headers["x-gateway-attempts"] == "1", dict(r.headers)
            assert "example.com" not in r.text
            r = ask("worker", "Hello", response_format={"type": "json_schema", "json_schema": {
                "name": "private@example.com", "schema": {"type": "object"}}})
            assert r.status_code == 400, "schema names must still undergo structural PII rejection"
            r = ask("worker", "fallback-safe " + uuid4().hex)
            assert r.status_code == 200 and r.headers["x-gateway-attempts"] == "2", r.text
            r = ask("worker", "fallback-safe " + uuid4().hex, headers=key(["worker"]))
            assert r.status_code >= 400, "fallback must not widen model permissions"
            r = ask("supervisor", "fixture-fail-supervisor " + uuid4().hex)
            assert r.status_code == 200 and r.headers["x-gateway-attempts"] == "3", r.text
            for marker, expected in (("fixture-auth-error", 401), ("fixture-parameter-error", 400)):
                r = ask("worker", marker + " " + uuid4().hex)
                assert r.status_code == expected, r.text
            r = ask("worker", "fallback-safe " + uuid4().hex,
                    headers=key(["worker", "sonnet"], rpm_limit=1))  # sonnet is worker's fallback target
            assert r.status_code == 429, "fallback must consume its own quota"
            # A priced alias: `worker` costs zero in the stage config, so no budget could ever be exhausted on it.
            # The gateway reports the refusal as a policy rejection rather than naming the budget, so the status is
            # 403 here; what the gate has to prove is that the request is refused and never reaches a provider.
            r = ask("claude", "Hello " + uuid4().hex,
                    headers=key(["claude", "gemini"], max_budget=0.00000001, budget_duration="1d"))
            assert r.status_code in (402, 403, 422, 429), f"routing admission must honor native budget enforcement, got {r.status_code}"
            assert "budget" not in r.text.lower(), "a refusal must not disclose the budget figure"
            r = ask("worker", "fixture-stream-fail " + uuid4().hex, stream=True)
            assert "private@example.com" not in r.text
            # Strict mode rejects an incomplete upstream before headers; error responses strip native headers.
            assert r.status_code == 502
            assert r.json()["error"]["type"] == "gateway_policy_error"
            billing_key = key(["claude", "gemini"], max_budget=1, budget_duration="1d", max_parallel_requests=1)
            r = ask("claude", "Billing fixture " + uuid4().hex, headers=billing_key, user="routing-stat@example.com")
            assert r.status_code == 200, r.text
            key_hash = hashlib.sha256(billing_key["Authorization"].removeprefix("Bearer ").encode()).hexdigest()
            query = '''SELECT json_build_object('rows', (SELECT json_agg(json_build_object(
                'kind', metadata->'spend_logs_metadata'->>'gateway_call_kind',
                'label', metadata->'spend_logs_metadata'->>'client_user_hash',
                'team',team_id,'spend',spend,'messages',messages,'response',response))
                FROM "LiteLLM_SpendLogs" WHERE api_key='%s' AND spend>0),
                'key_spend',(SELECT spend FROM "LiteLLM_VerificationToken" WHERE token='%s'));''' % (key_hash, key_hash)
            record = {}
            for _ in range(30):
                output = subprocess.run(["docker", "exec", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging", "-d", "gateway", "-tAc", query], capture_output=True, text=True, check=True)
                record = json.loads(output.stdout)
                if len(record.get("rows") or []) == 1 and record.get("key_spend"):
                    break
                time.sleep(.5)
            rows = record.get("rows") or []
            assert len(rows) == 1, "Expected exactly one generation spend row"
            assert {r["kind"] for r in rows} == {"generation"}
            assert all(r["team"] == team_id and len(r["label"]) == 64 for r in rows)
            assert "routing-stat@example.com" not in json.dumps(record)
            assert record["key_spend"] == pytest.approx(sum(r["spend"] for r in rows))
            team_id = admin("/team/new", {"team_alias": "routing-stream-" + uuid4().hex[:12],
                "models": ["worker", "gemini"],
                "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}})["team_id"]
            team_ids.append(team_id)
            stream_key = key(["worker", "gemini"], max_parallel_requests=1)
            payload = {"model": "worker", "stream": True,
                       "messages": [{"role": "user", "content": "fixture-stream-hold"}]}
            for _ in range(2):
                started = time.monotonic()
                with client.stream("POST", "/v1/chat/completions", headers=stream_key, json=payload) as streaming:
                    assert streaming.status_code == 200
                    iterator = streaming.iter_bytes()
                    next(iterator)
                    assert time.monotonic() - started < 2, "standard stream should emit before provider finishes"
                    with httpx.Client(base_url=BASE, timeout=10) as concurrent:
                        extra = concurrent.post("/v1/chat/completions", headers=stream_key,
                            json={"model": "worker", "messages": [{"role": "user", "content": "extra request"}]})
                    assert extra.status_code == 429, "one active stream must occupy exactly one slot"
                for _ in range(15):
                    after = ask("worker", "After disconnect " + uuid4().hex, headers=stream_key)
                    if after.status_code == 200:
                        break
                    time.sleep(.1)
                assert after.status_code == 200, "disconnect leaked native concurrency slot"
        finally:
            if keys:
                admin("/key/delete", {"keys": keys})
            if team_ids:
                admin("/team/delete", {"team_ids": team_ids})
