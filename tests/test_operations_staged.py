"""Opt-in isolated operations evidence. Fixed staging names and fake keys only."""
import hashlib
import json
import os
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_OPERATIONS_TEST") != "1", reason="Requires isolated operations stack")
BASE = "http://127.0.0.1:4400"
MASTER = "sk-test-staging-local-only-do-not-use-in-production"
SENTINELS = ["privacy-sentinel-private-prompt", "private-tool-argument", "raw-user-label", "sk-private-credential"]


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=50)
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr if args[0] == "logs" else result.stdout


def internal_get(url):
    script = "import urllib.request,sys; print(urllib.request.urlopen(sys.argv[1],timeout=15).read().decode())"
    return docker("exec", "gateway-upgrade-stage-litellm-1", "python", "-c", script, url)


def sql(statement, database="gateway"):
    return docker("exec", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging", "-d", database, "-tAc", statement).strip()


@pytest.fixture(autouse=True)
def ready_gateway():
    for _ in range(60):
        try:
            if httpx.get(BASE + "/health/readiness", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError("Stage readiness timed out")


def test_staged_health_and_payload_free_success_error_cache_and_routing():
    for url in ["http://prometheus:9090/-/ready", "http://grafana:3000/api/health", "http://tempo:3200/ready",
                "http://loki:3100/ready", "http://alloy:12345/-/ready", "http://alertmanager:9093/-/ready",
                "http://postgres-exporter:9187/metrics", "http://redis-exporter:9121/metrics"]:
        for attempt in range(20):
            try:
                assert internal_get(url)
                break
            except AssertionError:
                if attempt == 19: raise
                time.sleep(1)
    teams, keys = [], []
    since = str(int(time.time()))
    with httpx.Client(base_url=BASE, timeout=50) as client:
        def admin(path, body):
            r = client.post(path, json=body, headers={"Authorization": "Bearer " + MASTER})
            assert r.status_code == 200
            return r.json()
        try:
            team = admin("/team/new", {"team_alias": "operations-" + uuid4().hex[:10],
                "models": ["worker", "gemini", "claude", "sonnet"],
                "metadata": {"guardrail_policy": "strict", "cache_mode": "exact"}})["team_id"]
            teams.append(team)
            key = admin("/key/generate", {"team_id": team})["key"]
            keys.append(key)
            headers = {"Authorization": "Bearer " + key}
            payload = {"model": "gemini", "user": "raw-user-label", "temperature": 0,
                "messages": [{"role": "user", "content": "privacy-sentinel-private-prompt " + uuid4().hex}]}
            first = client.post("/v1/chat/completions", headers=headers, json=payload)
            assert first.status_code == 200
            time.sleep(.7)
            hit = client.post("/v1/chat/completions", headers=headers, json=payload)
            assert hit.status_code == 200 and hit.headers["x-gateway-cache"] == "l1"
            assert float(hit.headers["x-litellm-response-cost"]) == 0
            fail = client.post("/v1/chat/completions", headers=headers, json={**payload,
                "messages": [{"role": "user", "content": "fixture-private-error privacy-sentinel-private-prompt"}],
                "tools": [{"type": "function", "function": {"name": "safe_tool", "description": "private-tool-argument", "parameters": {"type": "object", "properties": {}}}}]})
            assert fail.status_code == 400
            assert all(s not in fail.text for s in SENTINELS)
            fallback = client.post("/v1/chat/completions", headers=headers, json={"model": "worker",
                "messages": [{"role": "user", "content": "fallback-safe " + uuid4().hex}]})
            assert fallback.status_code == 200 and fallback.headers["x-gateway-attempts"] == "2"
            blocked = client.post("/v1/chat/completions", headers=headers, json={"model": "worker",
                "messages": [{"role": "user", "content": "My card is 4111111111111111"}]})
            assert blocked.status_code == 400
            token_hash = hashlib.sha256(key.encode()).hexdigest()
            query = '''SELECT COALESCE(json_agg(json_build_object('spend',spend,'tokens',total_tokens,
                'cache',cache_hit,'metadata',metadata,'messages',messages,'response',response)), '[]')
                FROM "LiteLLM_SpendLogs" WHERE api_key='%s';''' % token_hash
            rows = []
            for _ in range(40):
                rows = json.loads(sql(query))
                if len(rows) >= 3:
                    break
                time.sleep(.5)
            assert len(rows) == 3, "success + cache hit + the fallback's one billed generation row; failure rows disabled"
            assert all(s not in json.dumps(rows) for s in SENTINELS)
            assert any(str(r["cache"]).lower() == "true" and r["spend"] == 0 and r["tokens"] == 12 for r in rows)
            assert any(r["spend"] > 0 for r in rows)
            # Native accounting is the source of truth, not the telemetry callback. The key's spend lands in
            # its own batch write, which can trail the rows: wait for it the way the rows above are waited for.
            billed, spend = sum(r["spend"] for r in rows), None
            for _ in range(40):
                spend = float(sql('SELECT spend FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_hash))
                if spend == pytest.approx(billed):
                    break
                time.sleep(.5)
            assert spend == pytest.approx(billed)
            for container in ["litellm", "caddy", "otel-collector", "alloy"]:
                logs = docker("logs", "--since", since, "gateway-upgrade-stage-" + container + "-1")
                assert all(s not in logs for s in SENTINELS)
            for _ in range(20):
                metrics = internal_get("http://otel-collector:8889/metrics")
                if "gateway_response_tokens_total" in metrics and 'gateway_cache="l1"' in metrics and 'gateway_reason="fallback"' in metrics and 'gateway_reason="content_blocked"' in metrics:
                    break
                time.sleep(1)
            assert "gateway_response_tokens_total" in metrics and "gateway_billable_tokens_total" in metrics
            assert 'gateway_cache="l1"' in metrics and 'gateway_kind="generation"' in metrics
            assert all(s not in metrics for s in SENTINELS)
            assert 'gateway_reason="fallback"' in metrics and 'gateway_reason="content_blocked"' in metrics
            for _ in range(30):
                traces = json.loads(internal_get("http://tempo:3200/api/search?limit=30"))
                if traces.get("traces"): break
                time.sleep(2)
            assert traces.get("traces")
            for trace in traces["traces"]:
                exported = internal_get("http://tempo:3200/api/traces/" + trace["traceID"])
                assert all(s not in exported for s in SENTINELS)
            logs = internal_get("http://loki:3100/loki/api/v1/query_range?query=%7Bjob%3D%22gateway%22%7D&limit=100")
            assert json.loads(logs)["data"]["result"]
            assert all(s not in logs for s in SENTINELS)
        finally:
            if keys: admin("/key/delete", {"keys": keys})
            if teams: admin("/team/delete", {"team_ids": teams})


def test_tls_edge_route_allowlist_and_access_log_privacy(tmp_path):
    # --resolve verifies the actual hostname against the exported internal CA.
    ca = tmp_path / "root.crt"
    docker("cp", "gateway-upgrade-stage-caddy-1:/data/caddy/pki/authorities/local/root.crt", str(ca))
    for method, path, expected in [("GET", "/v1/models", 200), ("GET", "/models", 200),
                                  ("GET", "/health", 403), ("GET", "/v1/health", 403),
                                  ("POST", "/key/generate", 403), ("GET", "/team/list", 403),
                                  ("POST", "/v1/chat/completions", 400), ("POST", "/chat/completions", 400),
                                  *[("POST", prefix + route, 400) for prefix in ("", "/v1") for route in ("/completions", "/embeddings", "/responses", "/messages", "/rerank")],
                                  ("GET", "/ui", 403), ("GET", "/v1/model/info", 403), ("GET", "/metrics", 403)]:
        result = subprocess.run(["curl.exe", "--silent", "--show-error", "--ssl-revoke-best-effort", "--noproxy", "*", "--cacert", str(ca),
            "--resolve", "llm-gateway.home.arpa:14443:127.0.0.1", "-X", method,
            "-H", "Authorization: Bearer " + MASTER, "-H", "X-Test-Private: sk-private-credential",
            "-o", os.devnull, "-w", "%{http_code}", "https://llm-gateway.home.arpa:14443" + path + "?private=sk-private-credential"],
            capture_output=True, text=True, timeout=20)
        assert result.returncode == 0 and result.stdout == str(expected), (path, result.stdout, result.stderr)
    logs = docker("logs", "gateway-upgrade-stage-caddy-1")
    assert "sk-private-credential" not in logs and MASTER not in logs
    assert '"status":403' in logs


def test_scoped_backup_keeps_seven_successes_and_restores_native_ledger():
    # Only the dedicated staging DB and backups volume are involved.
    sql('CREATE SCHEMA IF NOT EXISTS unrelated; CREATE TABLE IF NOT EXISTS unrelated.sentinel (id integer);')
    before = int(sql('SELECT count(*) FROM "LiteLLM_SpendLogs"'))
    docker("exec", "gateway-upgrade-stage-backup-1", "bash", "-c",
           "for i in {1..8}; do bash /ops/backup.sh once || exit; done")
    listing = docker("exec", "gateway-upgrade-stage-backup-1", "bash", "-c", "find /backups -name 'gateway_public_*.dump' -type f | sort")
    copies = listing.strip().splitlines()
    assert len(copies) == 7
    failed = subprocess.run(["docker", "exec", "-e", "PGSCHEMA=does_not_exist", "gateway-upgrade-stage-backup-1", "bash", "/ops/backup.sh", "once"], capture_output=True)
    assert failed.returncode != 0
    assert docker("exec", "gateway-upgrade-stage-backup-1", "bash", "-c", "find /backups -name 'gateway_public_*.dump' -type f | sort") == listing
    contents = docker("exec", "gateway-upgrade-stage-backup-1", "pg_restore", "--list", copies[-1])
    assert "unrelated" not in contents and "LiteLLM_SpendLogs" in contents
    target = "restore_" + uuid4().hex[:12]
    docker("exec", "gateway-upgrade-stage-postgres-1", "createdb", "-U", "staging", target)
    try:
        docker("exec", "-e", "PGTARGETDATABASE=" + target, "gateway-upgrade-stage-backup-1", "bash", "/ops/restore.sh", copies[-1])
        assert int(sql('SELECT count(*) FROM "LiteLLM_SpendLogs"', target)) == before
        assert sql("SELECT count(*) FROM pg_tables WHERE schemaname='unrelated'", target) == "0"
        refused = subprocess.run(["docker", "exec", "-e", "PGTARGETDATABASE=" + target, "gateway-upgrade-stage-backup-1", "bash", "/ops/restore.sh", copies[-1]], capture_output=True)
        assert refused.returncode != 0 and b"not empty" in refused.stderr
    finally:
        docker("exec", "gateway-upgrade-stage-postgres-1", "dropdb", "-U", "staging", target)


def test_daily_backup_failure_is_visible_sanitized_and_keeps_existing_copies():
    listing = docker("exec", "gateway-upgrade-stage-backup-1", "bash", "-c", "find /backups -type f | sort")
    # Override sleep in this child shell only: prove the daily loop schedules its
    # next day after failure without waiting a day or changing the live sidecar.
    # Counting stub: let the first wait return so a SECOND iteration must run and
    # fail again; returning 0 keeps set -e from ending the loop for us.
    command = ("export n=0; sleep() { [[ $1 == 86400 ]] || exit 99; n=$((n+1));"
               " if [[ $n -ge 2 ]]; then exit 0; fi; return 0; }; export -f sleep;"
               " exec bash /ops/backup.sh daily")
    result = subprocess.run(["docker", "exec", "-e", "PGSCHEMA=private_failure_sentinel", "gateway-upgrade-stage-backup-1",
                             "bash", "-c", command], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0
    event = '{"event":"gateway_backup","outcome":"failure"}'
    # Two events prove the loop kept going after the first failure rather than exiting.
    assert result.stderr.splitlines() == [event, event]
    assert result.stdout == ""
    assert docker("exec", "gateway-upgrade-stage-backup-1", "bash", "-c", "find /backups -type f | sort") == listing
