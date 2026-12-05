"""Opt-in official-image native lifecycle with real isolated Redis/Postgres."""
import hashlib
import json
import os
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_CACHE_TEST") != "1", reason="Requires isolated stage")
BASE = "http://127.0.0.1:4400"
MASTER = "sk-test-staging-local-only-do-not-use-in-production"


def restart_stage(*services):
    subprocess.run(["docker", "restart", *["gateway-upgrade-stage-" + s + "-1" for s in services]],
                   check=True, capture_output=True, timeout=40)
    for _ in range(40):
        try:
            if httpx.get(BASE + "/health/readiness", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(.5)
    raise AssertionError("Stage did not become ready")


def test_native_cache_lifecycle_billing_isolation_and_revocation():
    keys, teams = [], []
    with httpx.Client(base_url=BASE, timeout=20) as client:
        def admin(path, body):
            result = client.post(path, json=body, headers={"Authorization": "Bearer " + MASTER})
            assert result.status_code == 200, result.text
            return result.json()
        def key(mode="exact", **limits):
            team = admin("/team/new", {"team_alias": "cache-" + uuid4().hex[:12],
                "models": ["gemini", "embed.default"],
                "metadata": {"guardrail_policy": "strict", "cache_mode": mode}})["team_id"]
            teams.append(team)
            value = admin("/key/generate", {"team_id": team, "models": ["gemini", "embed.default"], **limits})["key"]
            keys.append(value)
            return value
        def ask(key, text, **extra):
            extra.setdefault("user", "cache-stat@example.com")
            r = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                json={"model": "gemini", "messages": [{"role": "user", "content": text}], "temperature": 0, **extra})
            return r
        try:
            caller = key()
            text = "exact cache fixture " + uuid4().hex
            first = ask(caller, text)
            assert first.status_code == 200, first.text
            time.sleep(.6)
            hit = ask(caller, text)
            assert hit.status_code == 200, hit.text
            assert hit.headers.get("x-gateway-cache") == "l1", dict(hit.headers)
            assert float(hit.headers["x-litellm-response-cost"]) == 0
            assert hit.json()["usage"] == first.json()["usage"]
            assert "example.com" not in hit.text
            restart_stage("redis", "litellm")
            persisted = ask(caller, text)
            assert persisted.status_code == 200 and persisted.headers.get("x-gateway-cache") == "l2", dict(persisted.headers)
            assert persisted.json()["id"] == first.json()["id"]
            other = ask(key(), text)
            assert other.headers.get("x-gateway-cache") == "miss"
            for label in ("John Smith", "Jane Doe"):
                result = ask(caller, "Describe " + label)
                assert result.status_code == 200 and result.headers.get("x-gateway-cache") == "miss"
            a = ask(caller, text, user="caller-a")
            b = ask(caller, text, user="caller-b")
            assert a.headers.get("x-gateway-cache") == b.headers.get("x-gateway-cache") == "miss"
            # Native spend rows must retain each request even when cached provider IDs repeat.
            key_hash = hashlib.sha256(caller.encode()).hexdigest()
            query = '''SELECT json_build_object('rows',(SELECT json_agg(json_build_object(
                'request_id',request_id,'cache_hit',cache_hit,'spend',spend,'tokens',total_tokens,
                'team',team_id,'label',metadata->'spend_logs_metadata'->>'client_user_hash',
                'messages',messages,'response',response))
                FROM "LiteLLM_SpendLogs" WHERE api_key='%s'),
                'spend',(SELECT spend FROM "LiteLLM_VerificationToken" WHERE token='%s'));''' % (key_hash, key_hash)
            for _ in range(30):
                out = subprocess.run(["docker", "exec", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging", "-d", "gateway", "-tAc", query], capture_output=True, text=True, check=True)
                record = json.loads(out.stdout)
                if len(record.get("rows") or []) == 7 and abs((record.get("spend") or 0) - sum(r["spend"] for r in record["rows"])) < 1e-12:
                    break
                time.sleep(.5)
            assert len(record["rows"]) == 7, record
            cached = [r for r in record["rows"] if str(r["cache_hit"]).lower() == "true"]
            assert len(cached) == 2 and all(r["spend"] == 0 and r["tokens"] == 12 for r in cached), record
            assert record["spend"] == pytest.approx(sum(r["spend"] for r in record["rows"]))
            assert len({r["request_id"] for r in record["rows"]}) == 7
            same = [r for r in record["rows"] if r["request_id"].startswith(first.json()["id"])]
            assert len(same) == 3 and all(r["team"] == teams[0] and len(r["label"]) == 64 for r in same)
            assert len({r["label"] for r in same}) == 1
            assert "cache-stat@example.com" not in json.dumps(record)
            assert all(r["messages"] in (None, "{}", {}) and r["response"] in (None, "{}", {}) for r in record["rows"])
            admin("/team/update", {"team_id": teams[0], "metadata": {
                "guardrail_policy": "strict", "cache_mode": "exact", "cache_version": "next"}})
            changed = ask(caller, text)
            assert changed.headers.get("x-gateway-cache") == "miss"
            embed = {"model": "embed.default", "input": "local unmodified fixture", "dimensions": 1024}
            e1 = client.post("/v1/embeddings", headers={"Authorization": "Bearer " + caller}, json=embed)
            time.sleep(.3)
            e2 = client.post("/v1/embeddings", headers={"Authorization": "Bearer " + caller}, json=embed)
            assert e1.status_code == e2.status_code == 200
            assert e2.headers.get("x-gateway-cache") == "l1", dict(e2.headers)
            assert e1.json()["data"] == e2.json()["data"] and len(e2.json()["data"][0]["embedding"]) == 1024
            limited = key(rpm_limit=1)
            assert ask(limited, text).status_code == 200
            assert ask(limited, text).status_code == 429
            admin("/key/delete", {"keys": [caller]})
            keys.remove(caller)
            assert ask(caller, text).status_code in (401, 403)
        finally:
            if keys:
                admin("/key/delete", {"keys": keys})
            if teams:
                admin("/team/delete", {"team_ids": teams})


def test_real_bge_semantic_paraphrases_and_conservative_negative_corpus():
    # Intentionally warm local infrastructure; production lookups retain their 1s bound.
    with httpx.Client(timeout=60) as local:
        warm = local.post("http://127.0.0.1:41434/api/embed", json={
            "model": "bge-m3:latest", "input": "What is caching?", "keep_alive": "10m"})
        assert warm.status_code == 200 and len(warm.json()["embeddings"][0]) == 1024
    keys, teams = [], []
    with httpx.Client(base_url=BASE, timeout=20) as client:
        def admin(path, body):
            r = client.post(path, headers={"Authorization": "Bearer " + MASTER}, json=body)
            assert r.status_code == 200, r.text
            return r.json()
        def key(mode="semantic"):
            team = admin("/team/new", {"team_alias": "semantic-" + uuid4().hex[:12], "models": ["gemini"],
                "metadata": {"guardrail_policy": "strict", "cache_mode": mode}})["team_id"]
            teams.append(team)
            value = admin("/key/generate", {"team_id": team, "models": ["gemini"]})["key"]
            keys.append(value)
            return value
        def ask(caller, text, **extra):
            r = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + caller},
                json={"model": "gemini", "messages": [{"role": "user", "content": text}], "temperature": 0, **extra})
            assert r.status_code == 200, r.text
            assert "example.com" not in r.text
            return r
        try:
            caller = key()
            for a, b in (("Explain how Redis caching works.", "Explain how caching with Redis works."),
                         ("What are the benefits of caching?", "What are the advantages of caching?"),
                         ("Redis dùng để làm gì?", "Redis được dùng để làm gì?")):
                first = ask(caller, a)
                time.sleep(.5)
                hit = ask(caller, b)
                assert hit.headers.get("x-gateway-cache") == "semantic", (b, dict(hit.headers))
                assert hit.json()["id"] == first.json()["id"]
                assert hit.json()["usage"]["total_tokens"] == 12
                assert float(hit.headers["x-litellm-response-cost"]) == 0
            for text in ("Explain how PostgreSQL caching works.", "Explain how John Smith caches.",
                         "Explain how Jane Doe caches.", "Cache 10 requests", "Cache 100 requests",
                         "Cache ten requests", "Cache twenty requests", "Do not enable caching",
                         "không dùng bộ nhớ đệm", "chưa dùng bộ nhớ đệm", "đừng dùng bộ nhớ đệm",
                         "chẳng dùng bộ nhớ đệm", "Context: Redis is a cache. What is Redis?",
                         "Giải thích cách hoạt động của bộ nhớ đệm Redis.",
                         "According to retrieved documents explain caching"):
                assert ask(caller, text).headers.get("x-gateway-cache") == "miss", text
            assert ask(key(), "Explain how caching with Redis works.").headers.get("x-gateway-cache") == "miss"
            exact = key("exact")
            ask(exact, "What are the benefits of caching?")
            time.sleep(.5)
            assert ask(exact, "What are the advantages of caching?").headers.get("x-gateway-cache") == "miss"
        finally:
            if keys:
                admin("/key/delete", {"keys": keys})
            if teams:
                admin("/team/delete", {"team_ids": teams})


def test_real_redis_stack_modules_index_expiry_and_semantic_isolation():
    from pathlib import Path
    probe = Path(__file__).resolve().parents[1] / "ops/staging/cache_backend_probe.py"
    result = subprocess.run(["docker", "exec", "-i", "gateway-upgrade-stage-litellm-1", "python", "-"],
                            input=probe.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr[-3500:] + result.stdout[-1500:]
    assert "PASS Redis Stack search/JSON" in result.stdout


def test_native_embedding_batch_cost_and_duplicate_indices():
    from pathlib import Path
    probe = Path(__file__).resolve().parents[1] / "ops/staging/embedding_cache_probe.py"
    result = subprocess.run(["docker", "exec", "-i", "gateway-upgrade-stage-litellm-1", "python", "-"],
                            input=probe.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr[-3500:] + result.stdout[-3500:]
    assert "PASS native embedding whole-batch cost" in result.stdout
    print(result.stdout, end="")

