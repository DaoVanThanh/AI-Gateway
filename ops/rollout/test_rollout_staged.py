"""Opt-in live rehearsal of the gated cutover on an isolated staging project. Fake credentials, mock provider, no paid call.

    STAGING_ROLLOUT_TEST=1 .venv/Scripts/python.exe -m pytest ops/rollout/test_rollout_staged.py -q -p no:randomly

Destructive by design: it stops the project's gateway and edge, restores databases and swaps them. Point it only at the
isolated rehearsal project (docs/cutover.md, "Rehearsal"), never at gateway-upgrade-stage while other work uses it.

The scenario is the real one: the pinned 1.77.7 image on its own old-schema database (ops/rollout/drill.old.yaml) is cut
over to the verified 1.106.0 image, then rolled back before and after traffic. The project is left serving the old stack.
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_ROLLOUT_TEST") != "1", reason="Destructive rehearsal; opt in explicitly")
ROOT = Path(__file__).resolve().parents[2]
PROJECT = os.environ.get("ROLLOUT_PROJECT", "gateway-rollout-drill")
SCHEMA = os.environ.get("DB_SCHEMA", "public")
BATCH = int(os.environ.get("PROXY_BATCH_WRITE_AT", "60"))  # production batches spend writes; the stage uses 1
PORT = int(os.environ.get("ROLLOUT_PORT", "4410"))
EDGE_PORT = int(os.environ.get("ROLLOUT_EDGE_PORT", "14453"))
BASE = f"http://127.0.0.1:{PORT}"
MASTER = "sk-staging-local-only-do-not-use-in-production"
STATE = ROOT / "ops/rollout/state"
assert re.fullmatch(r"gateway-(upgrade-stage|rollout-drill)[a-z0-9-]*", PROJECT), "isolated staging projects only"
RAG = ["rag-ai-orchestrator-api-1", "rag-knowledge-search-api-1"]
OLD = ["--old-compose-dir", str(ROOT), "--old-compose-file", "ops/rollout/drill.old.yaml"]
# 1.106.0 drops LiteLLM_MCPServerTable.spec_version, which a 1.77.7 database from the pinned image has. The
# guard blocks the statement; the operator waives that one column and the tool reads the evidence itself.
WAIVERS = ["--accept-old-image-spend-risk", "--accept-dropped-column", "LiteLLM_MCPServerTable.spec_version"]
ENV = {**os.environ, "STAGING_GATEWAY_PORT": str(PORT), "DRILL_EDGE_PORT": str(EDGE_PORT)}


def cutover(*args, expect=0, timeout=3600):
    cmd = [sys.executable, str(ROOT / "ops/rollout/cutover.py"), "--project", PROJECT, "--port", str(PORT), "--edge-port", str(EDGE_PORT)]
    for name in RAG:
        cmd += ["--watch", name]
    result = subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=timeout)
    output = result.stdout + result.stderr
    assert result.returncode == expect, f"cutover {' '.join(args)} exited {result.returncode}\n{output}"
    return output


def journal():
    return json.loads((STATE / (STATE / "LATEST").read_text().strip() / "journal.json").read_text())


def passed(gate):
    event = next((e for e in reversed(journal()["events"]) if e["gate"] == gate), None)
    return bool(event and event["ok"])


def docker(*args, check=True, timeout=300):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, env=ENV)
    assert not check or result.returncode == 0, result.stderr
    return result.stdout.strip()


def sql(statement, database="gateway"):
    # Unqualified names resolve in SCHEMA, the way every gateway statement does.
    return docker("exec", "-e", f"PGOPTIONS=-c search_path={SCHEMA}", f"{PROJECT}-postgres-1",
                  "psql", "-U", "staging", "-d", database, "-tAc", statement)


def admin(client, path, body):
    response = client.post(path, json=body, headers={"Authorization": "Bearer " + MASTER})
    assert response.status_code == 200, f"{path} -> {response.status_code}"
    return response.json()


def listening(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close()
        return True
    except OSError:
        return False


def version():
    return httpx.get(BASE + "/health/readiness", timeout=10).json().get("litellm_version")


def wait_ready(timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(BASE + "/health/readiness", timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(3)
    raise AssertionError("gateway never became ready")


def old_stack_ready():
    """Serve the pinned 1.77.7 image on a database it created itself, unless it already is."""
    try:
        if version() == "1.77.7":
            return
    except httpx.HTTPError:
        pass
    docker("stop", f"{PROJECT}-litellm-1", check=False)
    docker("stop", f"{PROJECT}-caddy-1", check=False)
    sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'gateway' AND pid <> pg_backend_pid()", "postgres")
    sql(f'ALTER DATABASE gateway RENAME TO "gateway_new_stack_{int(time.time())}"', "postgres")
    sql("CREATE DATABASE gateway", "postgres")
    sql(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"')  # the old image migrates into it; prisma does not create it
    docker("compose", "--project-directory", str(ROOT), "-p", PROJECT, "--env-file", str(ROOT / "ops/staging/staging.env"),
           "-f", str(ROOT / "ops/rollout/drill.old.yaml"), "up", "-d", "litellm")
    wait_ready()
    assert version() == "1.77.7"


def seed_old_stack():
    """A team, three keys and five priced requests written by the old image itself."""
    with httpx.Client(base_url=BASE, timeout=60) as client:
        team = admin(client, "/team/new", {"team_alias": "old-" + uuid4().hex[:6], "models": ["claude", "worker"]})["team_id"]
        keys = {name: admin(client, "/key/generate", {"team_id": team, "key_alias": f"old-{name}-{uuid4().hex[:4]}"})["key"]
                for name in ("main", "victim", "blocked")}
        for _ in range(5):
            response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + keys["main"]},
                                   json={"model": "claude", "messages": [{"role": "user", "content": "old stack " + uuid4().hex}]})
            assert response.status_code == 200
    tokens = {name: hashlib.sha256(key.encode()).hexdigest() for name, key in keys.items()}
    deadline = time.time() + 120
    while int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'")) < 5 and time.time() < deadline:
        time.sleep(3)
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'")) == 5
    return keys, tokens


class StreamLoad:
    """Four held streams, continuously renewed, until the gateway stops admitting connections."""

    def __init__(self):
        with httpx.Client(base_url=BASE, timeout=30) as client:
            self.team = admin(client, "/team/new", {"team_alias": "rollout-load-" + uuid4().hex[:8], "models": ["claude"],
                                                    "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}})["team_id"]
            self.key = admin(client, "/key/generate", {"team_id": self.team})["key"]
        self.stats = {"started": 0, "done": 0, "truncated": 0, "refused": 0}
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.threads = [threading.Thread(target=self.worker) for _ in range(4)]

    @property
    def key_hash(self):
        return hashlib.sha256(self.key.encode()).hexdigest()

    def worker(self):
        deadline = time.time() + 1800
        while not self.stop.is_set() and time.time() < deadline:
            began = False
            try:
                with httpx.Client(base_url=BASE, timeout=90) as client:
                    with client.stream("POST", "/v1/chat/completions", headers={"Authorization": "Bearer " + self.key},
                                       json={"model": "claude", "stream": True,
                                             "messages": [{"role": "user", "content": "fixture-stream-hold " + uuid4().hex}]}) as response:
                        if response.status_code != 200:
                            time.sleep(0.5)
                            continue
                        began = True
                        with self.lock:
                            self.stats["started"] += 1
                        body = b"".join(response.iter_bytes())
                with self.lock:
                    self.stats["done" if b"[DONE]" in body else "truncated"] += 1
            except (httpx.ConnectError, httpx.ConnectTimeout):
                with self.lock:
                    self.stats["refused"] += 1
                self.stop.set()
            except httpx.HTTPError:
                with self.lock:
                    self.stats["truncated" if began else "refused"] += 1
                time.sleep(0.5)

    def start(self):
        for thread in self.threads:
            thread.start()
        deadline = time.time() + 120
        while self.stats["started"] < 4 and time.time() < deadline:
            time.sleep(0.5)
        assert self.stats["started"] >= 1, "load never got a stream started"

    def finish(self):
        for thread in self.threads:
            thread.join(timeout=300)
        return dict(self.stats)


def write_drill_config():
    """The stage config with production's spend batch, regenerated each run so it cannot drift from the stage one.

    Generated rather than committed, and mounted by drill.override.yaml: a second copy of a 500-line config would be
    stale the first time the stage config changed, and the point of the drill is to run what the stage runs."""
    source = (ROOT / "ops/staging/config.yaml").read_text(encoding="utf-8")
    batched = re.sub(r"(?m)^(\s*proxy_batch_write_at:\s*)\d+", lambda m: m.group(1) + str(BATCH), source, count=1)
    assert batched != source, "proxy_batch_write_at not found in the stage config"
    (ROOT / "ops/rollout/drill.config.yaml").write_text(batched, encoding="utf-8")


@pytest.fixture(autouse=True)
def drill_up():
    write_drill_config()
    # A run that stopped at a gate leaves the gateway drained and stopped. Starting it here costs nothing when it is
    # already up and keeps one interrupted rehearsal from erroring every later test in its fixture instead of its body.
    for container in (f"{PROJECT}-litellm-1", f"{PROJECT}-caddy-1"):
        docker("start", container, check=False)
    wait_ready()
    yield
    for container in (f"{PROJECT}-litellm-1", f"{PROJECT}-caddy-1"):
        docker("start", container, check=False)
    wait_ready()


def test_production_is_refused_without_the_flag_before_anything_runs():
    output = subprocess.run([sys.executable, str(ROOT / "ops/rollout/cutover.py"), "--target", "prod", "preflight"],
                            capture_output=True, text=True, timeout=60)
    assert output.returncode == 3 and "--allow-production" in output.stderr


def test_old_to_new_cutover_validates_while_drained_and_pre_traffic_rollback_restores_old_image_and_schema():
    old_stack_ready()
    keys, tokens = seed_old_stack()
    spend_before = float(sql(f"SELECT spend FROM \"LiteLLM_VerificationToken\" WHERE token = '{tokens['main']}'"))
    cutover(*OLD, "--new-run", "preflight")
    output = cutover(*WAIVERS, "run")
    j = journal()
    assert j["phase"] == "validated" and "traffic is still closed" in output
    assert not listening(PORT) and not listening(EDGE_PORT), "raw gateway port and LAN edge are both closed while drained"
    assert "WAIVE flush_native_shutdown_flush" in output and "drain_quiet_before_stop" in output, "old image takes the idle-wait and waiver path"
    for gate in ("drain_edge_closed", "drain_raw_closed", "drain_consumers_untouched", "flush_graceful_exit", "flush_no_errors",
                 "flush_redis_buffers_empty", "flush_ledger_quiescent", "backup_exported", "backup_restore_verified",
                 "migrate_target_image", "migrate_target_schema", "migrate_script_safe", "migrate_unique_preflight",
                 "migrate_in_sync", "migrate_rows_preserved", "validate_neutral_credentials", "validate_unpublished",
                 "validate_liveness", "validate_readiness", "validate_database", "validate_auth", "validate_models",
                 "validate_guardrail", "validate_boundary", "validate_smoke_embedding", "validate_still_drained", "validate_ledger_clean"):
        assert passed(gate), f"gate {gate} missing or failed"
    # The smoke request really went through the gateway and wrote its own ledger row; that row is excluded from the clean-ledger proof.
    keys_ = j["validation_keys"]
    assert len(keys_) == 1 and int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{keys_[0]}'")) == 1
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_DailyUserSpend\" WHERE api_key = '{keys_[0]}'")) == 1, "both ledger tables carry the smoke row"
    assert sql("SELECT count(*) FROM information_schema.columns WHERE table_name = 'LiteLLM_DailyUserSpend' AND column_name = 'endpoint'") == "1", \
        "the explicit migration really changed the schema"
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'")) == 5
    output = cutover("rollback")
    assert journal()["phase"] == "rolled_back_pre" and "rollback_ledger_untouched" in output and "rollback_database_swapped" in output
    wait_ready()
    assert version() == "1.77.7", "the old image serves again"
    assert sql("SELECT count(*) FROM information_schema.columns WHERE table_name = 'LiteLLM_DailyUserSpend' AND column_name = 'endpoint'") == "0"
    assert httpx.get(BASE + "/v1/models", headers={"Authorization": "Bearer " + keys["main"]}, timeout=30).status_code == 200
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'")) == 5
    assert float(sql(f"SELECT spend FROM \"LiteLLM_VerificationToken\" WHERE token = '{tokens['main']}'")) == pytest.approx(spend_before)
    assert any(name.startswith("gateway_failed_") for name in sql("SELECT datname FROM pg_database", "postgres").split()), "migrated copy kept"


def test_post_traffic_rollback_finishes_in_flight_streams_preserves_the_ledger_and_replays_into_the_old_stack():
    old_stack_ready()
    keys, tokens = seed_old_stack()
    cutover(*OLD, "--new-run", "preflight")
    cutover(*WAIVERS, "run", "--reopen")
    assert journal()["phase"] == "open" and listening(PORT) and listening(EDGE_PORT)
    wait_ready()
    assert version() != "1.77.7", "the new image is serving"
    with httpx.Client(base_url=BASE, timeout=60) as client:
        team = admin(client, "/team/new", {"team_alias": "post-cutover-" + uuid4().hex[:8], "models": ["claude"],
                                           "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}})["team_id"]
        key = admin(client, "/key/generate", {"team_id": team, "key_alias": "post-cutover-key-" + uuid4().hex[:6]})["key"]
        for _ in range(3):
            assert client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                               json={"model": "claude", "messages": [{"role": "user", "content": "post cutover " + uuid4().hex}]}).status_code == 200
        assert client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + keys["main"]},
                           json={"model": "claude", "messages": [{"role": "user", "content": "main " + uuid4().hex}]}).status_code == 200
        admin(client, "/key/delete", {"keys": [tokens["victim"]]})
        admin(client, "/key/block", {"key": tokens["blocked"]})
    token = hashlib.sha256(key.encode()).hexdigest()
    deadline = time.time() + 90
    while int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{token}'")) < 3 and time.time() < deadline:
        time.sleep(3)
    main_spend = float(sql(f"SELECT spend FROM \"LiteLLM_VerificationToken\" WHERE token = '{tokens['main']}'"))
    assert main_spend > 0 and int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{token}'")) == 3
    # The rollback drains the NEW gateway while four held streams are in flight.
    load = StreamLoad()
    load.start()
    output = cutover("rollback")
    stats = load.finish()
    j = journal()
    assert stats["started"] >= 2 and stats["truncated"] == 0 and stats["done"] == stats["started"], (stats, output)
    assert stats["refused"] >= 1 and not listening(PORT) and not listening(EDGE_PORT)
    assert j["phase"] == "post_preserved" and j["preserved"]["verified"] and Path(j["preserved"]["file"]).is_file()
    assert "Choose: rollback --recover" in output and "rollback_database_swapped" not in output, "no restore before a recovery is chosen"
    # Spend flush on the new image: every stream the clients saw finish is in the preserved ledger.
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{load.key_hash}'")) == stats["done"]
    output = cutover("rollback", "--recover", "old-stack")
    j = journal()
    assert j["phase"] == "rolled_back_post" and "rollback_replay_verified" in output and "rollback_database_swapped" in output
    wait_ready()
    assert version() == "1.77.7", "old image, restored old-schema database"
    assert sql("SELECT count(*) FROM information_schema.columns WHERE table_name = 'LiteLLM_DailyUserSpend' AND column_name = 'endpoint'") == "0"
    auth = lambda value: httpx.get(BASE + "/v1/models", headers={"Authorization": "Bearer " + value}, timeout=30).status_code
    assert auth(key) == 200, "a key created after the cutover works on the old image"
    assert auth(load.key) == 200
    assert auth(keys["victim"]) == 401 and sql(f"SELECT count(*) FROM \"LiteLLM_VerificationToken\" WHERE token = '{tokens['victim']}'") == "0", \
        "a key deleted after the cutover is not resurrected"
    assert auth(keys["blocked"]) == 401, "a key blocked after the cutover stays blocked"
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{token}'")) == 3
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{load.key_hash}'")) == stats["done"]
    # `main_spend` was sampled before the new gateway's shutdown flush, and the spend counter of the sixth request (five seeded,
    # one after cutover) can still sit in memory at that moment, so it is only a floor. The exact oracles are the key's own ledger
    # rows and the pre-recovery database: the restored counter must equal both, which proves the flush happened and was replayed.
    counter = lambda database="gateway": float(sql(f"SELECT spend FROM \"LiteLLM_VerificationToken\" WHERE token = '{tokens['main']}'", database))
    ledger = lambda database="gateway": float(sql(f"SELECT coalesce(sum(spend), 0) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'", database))
    before_recovery = f"gateway_failed_{j['run_id']}"
    assert int(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{tokens['main']}'")) == 6
    assert counter() >= main_spend - 1e-12 and counter() == pytest.approx(ledger())
    assert counter() == pytest.approx(counter(before_recovery)) and ledger() == pytest.approx(ledger(before_recovery))
    kept =[name for name in sql("SELECT datname FROM pg_database", "postgres").split() if name.startswith("gateway_failed_")]
    assert any(sql(f"SELECT count(*) FROM \"LiteLLM_SpendLogs\" WHERE api_key = '{token}'", name) == "3" for name in kept), \
        "the pre-recovery database, with the new ledger rows, is kept"


def test_old_image_finishes_in_flight_streams_when_stopped_for_the_drain():
    """The first live drain stops the OLD image. Same `docker stop` the tool's drain issues, with streams held open."""
    old_stack_ready()
    gateway = f"{PROJECT}-litellm-1"
    load = StreamLoad()
    load.start()
    began = time.time()
    docker("stop", "-t", "150", gateway, timeout=300)
    elapsed = time.time() - began
    stats = load.finish()
    code = docker("inspect", "--format", "{{.State.ExitCode}} {{.State.OOMKilled}}", gateway)
    docker("start", gateway)
    wait_ready()
    assert version() == "1.77.7"
    assert stats["started"] >= 2 and stats["truncated"] == 0 and stats["done"] == stats["started"], (stats, elapsed)
    assert stats["refused"] >= 1 and code == "0 false", (code, elapsed)
