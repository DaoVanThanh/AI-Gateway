"""Opt-in task-7 acceptance for the two cache gates left open by task 5.

GATE A (natural-cold): a real semantic-eligible request through the stage gateway while the
shared local BGE-M3 is genuinely idle-evicted. The shared Ollama is only ever READ (/api/ps,
/api/tags, container log text); it is never unloaded, reconfigured or duplicated.

GATE B (production-shaped embedding): an isolated disposable gateway serves
embed.default = ollama/bge-m3 exactly as src/config.yaml declares it, and is compared with a
direct call to the same local Ollama at the pinned digest. No cloud endpoint is contacted:
the cloud-bound embedding alias points at the stage mock provider with a fake key.
"""
import json
import math
import os
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml

from gateway_cache import BGE_REVISION

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_COLDCACHE_TEST") != "1", reason="Requires isolated stage")
ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:4400"
MASTER = "sk-test-staging-local-only-do-not-use-in-production"
OLLAMA = "http://127.0.0.1:41434"
OLLAMA_CONTAINER = "rag-ollama-1"  # read-only: `docker logs` only
EVICTION_WAIT = int(os.environ.get("STAGING_COLDCACHE_WAIT_S", "900"))


def docker(*args, timeout=60):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, result.stderr[-1500:]
    return result.stdout + (result.stderr if args[0] == "logs" else "")


def resident():
    """Read-only: bge-m3 entries currently loaded in the shared Ollama."""
    for attempt in range(6):  # a busy shared Ollama may answer slowly; never treat "unknown" as "evicted"
        try:
            models = httpx.get(OLLAMA + "/api/ps", timeout=15).json()["models"]
            return [{"name": m["name"], "expires_at": m.get("expires_at")} for m in models if m["name"].startswith("bge-m3")]
        except httpx.HTTPError:
            time.sleep(2)
    raise AssertionError("shared Ollama /api/ps did not answer")


def pinned_revision_present():
    tags = httpx.get(OLLAMA + "/api/tags", timeout=5).json()["models"]
    return any(m["name"] == "bge-m3:latest" and m["digest"] == BGE_REVISION for m in tags)


def semantic_docs():
    out = docker("exec", "gateway-upgrade-stage-redis-1", "redis-cli", "FT.INFO", "gateway_semantic_v1").split("\n")
    return int(out[out.index("num_docs") + 1])


@contextmanager
def tenants(client):
    """Fresh team+key per call; everything is deleted afterwards. Master key is the fake stage key."""
    teams, keys = [], []

    def admin(path, body):
        r = client.post(path, json=body, headers={"Authorization": "Bearer " + MASTER})
        assert r.status_code == 200, r.text
        return r.json()

    def make(models, mode="exact", team=None):
        if team is None:
            team = admin("/team/new", {"team_alias": "w4-" + uuid4().hex[:12], "models": models,
                                       "metadata": {"guardrail_policy": "strict", "cache_mode": mode}})["team_id"]
            teams.append(team)
        keys.append(admin("/key/generate", {"team_id": team, "models": models})["key"])
        return keys[-1]

    make.teams, make.keys = teams, keys

    try:
        yield make
    finally:
        if keys:
            admin("/key/delete", {"keys": keys})
        if teams:
            admin("/team/delete", {"team_ids": teams})


def chat(client, key, text):
    started = time.perf_counter()
    r = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                    json={"model": "gemini", "messages": [{"role": "user", "content": text}], "temperature": 0})
    return r, time.perf_counter() - started


# Closed-vocabulary semantic-eligible questions (see gateway_cache.WORDS), one per attempt.
COLD_TEXTS = ["Explain how Redis caching works.", "What is a database index?", "How does hashing work?"]
LOAD_STARTED = re.compile(r'time=(\S+).*msg="starting llama-server"')


def ollama_load_starts(since):
    """Read-only: epoch times at which the shared Ollama began loading a model since `since`."""
    from datetime import datetime
    lines = docker("logs", OLLAMA_CONTAINER, "--since", str(int(since))).splitlines()
    return [datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).timestamp()
            for m in map(LOAD_STARTED.search, lines) if m]


def test_natural_cold_semantic_lookup_is_a_safe_miss_and_the_request_continues():
    assert pinned_revision_present(), "local bge-m3 is not at the pinned digest"
    evidence = {"known_real_cold_embed_s": 26.573, "known_real_warm_embed_s": 0.621, "attempts": []}
    with httpx.Client(base_url=BASE, timeout=60) as client, tenants(client) as make:
        exact_key, semantic_key = make(["gemini"], "exact"), make(["gemini"], "semantic")
        waited = time.monotonic()
        while resident():  # natural idle eviction only; nothing here can unload the model
            if time.monotonic() - waited > EVICTION_WAIT:
                pytest.skip(f"PENDING natural-cold gate: bge-m3 still resident after {EVICTION_WAIT}s: {resident()}")
            time.sleep(5)
        evidence["waited_for_eviction_s"] = round(time.monotonic() - waited, 1)

        # Same code path minus the embedding: exact-mode requests never vectorize.
        baseline = []
        for _ in range(3):
            r, seconds = chat(client, exact_key, "baseline " + uuid4().hex)
            assert r.status_code == 200 and r.headers["x-gateway-cache"] == "miss", r.text
            baseline.append(seconds)
        reference = r.json()
        evidence["baseline_s"] = [round(s, 3) for s in baseline]

        # A freshly started gateway spends its first semantic lookup initializing the index inside the
        # 1s deadline (a safe miss that never reaches Ollama). Only an attempt that Ollama actually
        # received while the model is idle-evicted is the natural-cold evidence.
        for text in COLD_TEXTS:
            if resident():
                pytest.skip(f"PENDING natural-cold gate: bge-m3 was loaded by someone else: {resident()}")
            docs_before, begun = semantic_docs(), time.time()
            cold, seconds = chat(client, semantic_key, text)
            finished = time.time()
            time.sleep(1.2)  # native store runs after the response
            starts = []
            for _ in range(10):
                starts = [t for t in ollama_load_starts(begun - 1) if begun - 1 <= t <= finished + 1]
                if starts:
                    break
                time.sleep(.5)
            attempt = {"text": text, "status": cold.status_code, "cache": cold.headers.get("x-gateway-cache"),
                       "seconds": round(seconds, 3), "ollama_load_started_after_request_began_s":
                       [round(t - begun, 3) for t in starts], "semantic_docs": [docs_before, semantic_docs()]}
            evidence["attempts"].append(attempt)
            assert cold.status_code == 200 and attempt["cache"] == "miss", (cold.text, attempt)
            assert cold.json()["choices"][0]["message"] == reference["choices"][0]["message"]
            assert cold.json()["usage"] == reference["usage"] and "example.com" not in cold.text
            assert seconds < max(baseline) + 2.0, evidence  # a 1s lookup deadline plus jitter, never ~26s
            if starts:
                break
        repeat, _ = chat(client, semantic_key, text)
        evidence["repeat_cache_header"] = repeat.headers.get("x-gateway-cache")
        evidence["load_completed_after_s"] = None
        for second in range(150):  # the abandoned embedding lets Ollama finish a natural load
            if resident():
                evidence["load_completed_after_s"] = second
                break
            time.sleep(1)
        print("\nCOLD_EVIDENCE " + json.dumps(evidence, ensure_ascii=False))

        assert starts, "no attempt reached Ollama while bge-m3 was evicted; gate not proven: " + json.dumps(evidence)
        assert seconds > min(baseline) + 0.8, evidence  # the cold lookup really ran into its 1s deadline
        assert attempt["semantic_docs"][0] == attempt["semantic_docs"][1], evidence  # nothing vectorized or stored
        assert repeat.status_code == 200 and repeat.headers.get("x-gateway-cache") in {"l1", "l2"}, evidence
        assert repeat.json()["id"] == cold.json()["id"]  # the normal exact store still happened

        # Positive control: the same team/key/request shape does vectorize, store and hit once warm.
        # (Retries: the very first warm lookups of a new process can still spend their deadline on setup.)
        if not resident():
            warm = httpx.post(OLLAMA + "/api/embed", timeout=150, json={
                "model": "bge-m3:latest", "input": "What is caching?", "keep_alive": "10m"})
            assert warm.status_code == 200 and len(warm.json()["embeddings"][0]) == 1024
        pairs = [("What are the benefits of caching?", "What are the advantages of caching?"),
                 ("Redis dùng để làm gì?", "Redis được dùng để làm gì?")]
        for first_text, paraphrase in pairs:
            before = semantic_docs()
            first, _ = chat(client, semantic_key, first_text)
            assert first.status_code == 200 and first.headers.get("x-gateway-cache") == "miss"
            time.sleep(2)
            if semantic_docs() == before + 1:
                hit, _ = chat(client, semantic_key, paraphrase)
                assert hit.headers.get("x-gateway-cache") == "semantic" and hit.json()["id"] == first.json()["id"]
                return
        raise AssertionError("warm semantic-eligible requests never stored a semantic entry")


# ---------------------------------------------------------------------------------------------
# GATE B: production-shaped embed.default = ollama/bge-m3 on an isolated, disposable gateway.
# ---------------------------------------------------------------------------------------------
ISOLATED = "gateway-upgrade-w4-embed"
ISOLATED_BASE = "http://127.0.0.1:4421"
# Values are read from the running stage container into this process' environment and forwarded
# by NAME only (`docker create -e NAME`): they never reach a command line, a file or the output.
STAGE_ENV = ["DATABASE_URL", "DISABLE_ADMIN_UI", "DISABLE_SCHEMA_UPDATE", "LEGACY_MULTI_INSTANCE_RATE_LIMITING",
             "LITELLM_IMAGE", "LITELLM_LOCAL_MODEL_COST_MAP", "LITELLM_LOG", "LITELLM_MASTER_KEY", "LITELLM_MODE",
             "LITELLM_SALT_KEY", "PRESIDIO_ANALYZER_API_BASE", "PRESIDIO_ANONYMIZER_API_BASE", "REDIS_URL",
             "STORE_PROMPTS_IN_SPEND_LOGS"]
MODULES = ["gateway_hooks", "provider_policy", "gateway_app", "gateway_routing", "gateway_context",
           "gateway_cache", "gateway_operations", "gateway_telemetry"]
EN = "Redis keeps hot data in memory so reads stay fast."
VI = "Bộ nhớ đệm giúp truy vấn dữ liệu nhanh hơn."
PII = "Please email jane.doe@example.com about the renewal contract."
MASKED = "Please email <EMAIL_ADDRESS> about the renewal contract."


def isolated_config():
    """Staging config with ONLY embed.default swapped for production's own deployment."""
    stage = yaml.safe_load((ROOT / "ops/staging/config.yaml").read_text(encoding="utf-8"))
    production = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
    local = [d for d in production["model_list"] if d["model_name"] == "embed.default"]
    assert len(local) == 1 and local[0]["litellm_params"]["model"] == "ollama/bge-m3"
    assert local[0]["litellm_params"]["api_base"] == "http://host.docker.internal:41434"
    assert local[0]["model_info"]["cache_revision"] == BGE_REVISION
    mock = next(d for d in stage["model_list"] if d["model_name"] == "embed.default")
    stage["model_list"] = [d for d in stage["model_list"] if d["model_name"] != "embed.default"]
    # embedding-cloud is any non-local embedding alias (mock backend, fake key): it must be PII-scanned.
    stage["model_list"] += [local[0], {**mock, "model_name": "embedding-cloud"}]
    stage["litellm_settings"]["cache_params"]["namespace"] = "w4.response_cache"  # never share stage keys
    return stage


def stop_isolated():
    subprocess.run(["docker", "rm", "-f", ISOLATED], capture_output=True, timeout=60)


def wait_ready(seconds=420):
    for _ in range(seconds * 2):
        try:
            if httpx.get(ISOLATED_BASE + "/health/readiness", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(.5)
    raise AssertionError("Isolated gateway not ready:\n" + docker("logs", ISOLATED, "--tail", "40")[-2500:])


def start_isolated(config_dir):
    inspected = json.loads(docker("inspect", "gateway-upgrade-stage-litellm-1", "--format", "{{json .Config}}"))
    values = dict(item.split("=", 1) for item in inspected["Env"])
    (config_dir / "config.yaml").write_text(yaml.safe_dump(isolated_config(), sort_keys=False, allow_unicode=True),
                                            encoding="utf-8")
    stop_isolated()
    args = ["create", "--name", ISOLATED, "--network", "gateway-upgrade-stage_edge", "-p", "127.0.0.1:4421:4000",
            "--entrypoint", "python", "-e", "CONFIG_FILE_PATH=/gateway/config.yaml",
            "-e", "GATEWAY_EVENT_LOG=/tmp/w4/events.jsonl",  # no OTEL endpoint: stage telemetry stays untouched
            "-v", config_dir.as_posix() + "/config.yaml:/gateway/config.yaml:ro"]
    for name in STAGE_ENV:
        args += ["-e", name]
    for module in MODULES:
        args += ["-v", f"{(ROOT / 'src' / (module + '.py')).as_posix()}:/gateway/{module}.py:ro"]
    args += [inspected["Image"], "-m", "uvicorn", "gateway_app:app", "--app-dir", "/gateway",
             "--host", "0.0.0.0", "--port", "4000"]
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60,
                            env={**os.environ, **{name: values[name] for name in STAGE_ENV}})
    assert result.returncode == 0, result.stderr[-1500:]
    docker("network", "connect", "gateway-upgrade-stage_default", ISOLATED)
    docker("start", ISOLATED)
    wait_ready()


@pytest.fixture(scope="module")
def isolated(tmp_path_factory):
    try:
        start_isolated(tmp_path_factory.mktemp("w4-embed"))
        yield ISOLATED_BASE
    finally:
        stop_isolated()


def direct(inputs):
    """Direct local Ollama call at the pinned revision (same wire shape LiteLLM's ollama provider uses)."""
    started = time.perf_counter()
    r = httpx.post(OLLAMA + "/api/embed", json={"model": "bge-m3", "input": inputs}, timeout=150)
    assert r.status_code == 200, r.text
    return r.json(), round(time.perf_counter() - started, 3)


def compare(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b)), max(abs(x - y) for x, y in zip(a, b))


def vectors(response):
    return [d["embedding"] for d in sorted(response.json()["data"], key=lambda d: d["index"])]


def embed(client, key, inputs, model="embed.default"):
    started = time.perf_counter()
    r = client.post("/v1/embeddings", headers={"Authorization": "Bearer " + key}, json={"model": model, "input": inputs})
    return r, round(time.perf_counter() - started, 3)


def eventually(client, key, inputs, wanted, attempts=8):
    """Repeat one request until `x-gateway-cache` is `wanted`; return every response and the attempt count.

    By design the gateway bypasses the response cache for the local embedding model whenever it cannot
    verify the pinned digest within 0.3s (first use in a new process, a saturated host): that is a 5s
    back-off, not a miss we may count as evidence. Retrying outlasts it and reports how often it fired.
    """
    seen = []
    for attempt in range(1, attempts + 1):
        seen.append(embed(client, key, inputs)[0])
        if seen[-1].headers["x-gateway-cache"] == wanted:
            return seen, attempt
        time.sleep(5.5)
    raise AssertionError(f"never saw {wanted!r}: {[r.headers['x-gateway-cache'] for r in seen]}")


def test_embed_default_vectors_match_direct_ollama_and_the_exact_cache_covers_it(isolated):
    evidence = {}
    with httpx.Client(base_url=isolated, timeout=150) as client, tenants(client) as make:
        key = make(["embed.default"])
        assert pinned_revision_present()
        single, evidence["direct_single_s"] = direct([EN])
        batch, evidence["direct_batch_s"] = direct([EN, VI])
        assert len(single["embeddings"][0]) == 1024 and batch["embeddings"][1] != batch["embeddings"][0]

        seen, evidence["single_attempts_to_l1"] = eventually(client, key, EN, "l1")
        first, hit = seen[0], seen[-1]
        body = first.json()
        assert first.status_code == 200 and first.headers["x-gateway-cache"] == "miss", first.text[:300]
        assert body["object"] == "list" and [d["index"] for d in body["data"]] == [0]
        assert {d["object"] for d in body["data"]} == {"embedding"} and len(vectors(first)[0]) == 1024
        evidence["single_cosine_maxabs"] = compare(vectors(first)[0], single["embeddings"][0])
        evidence["single_bitwise_equal"] = vectors(first)[0] == single["embeddings"][0]
        evidence["usage_gateway_vs_ollama"] = [body["usage"], single["prompt_eval_count"]]
        assert evidence["single_cosine_maxabs"][0] > 0.99999 and evidence["single_cosine_maxabs"][1] < 1e-4
        assert body["usage"]["prompt_tokens"] == body["usage"]["total_tokens"] == single["prompt_eval_count"]
        # Negative control: the comparison can tell different content apart.
        assert compare(vectors(first)[0], batch["embeddings"][1])[0] < 0.99
        assert all(vectors(r) == vectors(first) for r in seen)  # every cache tier returns the same vector
        assert hit.json()["model"] == body["model"] and hit.json()["usage"] == body["usage"]

        seen, evidence["batch_attempts_to_l1"] = eventually(client, key, [EN, VI], "l1")
        two = seen[0]
        assert two.status_code == 200 and two.headers["x-gateway-cache"] == "miss"
        assert [d["index"] for d in two.json()["data"]] == [0, 1] and two.json()["model"] == body["model"]
        evidence["batch_cosine_maxabs"] = [compare(v, d) for v, d in zip(vectors(two), batch["embeddings"])]
        evidence["batch_bitwise_equal"] = vectors(two) == batch["embeddings"]
        assert all(c > 0.99999 and m < 1e-4 for c, m in evidence["batch_cosine_maxabs"])
        assert vectors(two)[0] != vectors(two)[1] and all(vectors(r) == vectors(two) for r in seen)

        subprocess.run(["docker", "restart", ISOLATED], check=True, capture_output=True, timeout=90)
        wait_ready()  # L1 is process memory: a hit now can only come from Redis
        seen, evidence["restart_attempts_to_l2"] = eventually(client, key, EN, "l2")
        assert vectors(seen[-1]) == vectors(first) and seen[-1].json()["model"] == body["model"]
        assert pinned_revision_present()
        print("\nEMBED_EVIDENCE " + json.dumps(evidence, ensure_ascii=False))


def test_embed_default_response_model_is_the_deployment_name_rag_pins(isolated):
    # RAG compares response.model with the generation it indexed (`embedding_model = ollama/bge-m3`,
    # recorded from the 1.77.7 gateway) and refuses to write vectors on any difference.
    with httpx.Client(base_url=isolated, timeout=150) as client, tenants(client) as make:
        r, _ = embed(client, make(["embed.default"]), [EN, VI])
        assert r.status_code == 200 and len(vectors(r)[0]) == 1024
        assert r.json()["model"] == "ollama/bge-m3", f"gateway answered model={r.json()['model']!r}"


def test_embed_default_exact_cache_is_tenant_isolated(isolated):
    with httpx.Client(base_url=isolated, timeout=150) as client, tenants(client) as make:
        owner, other_team = make(["embed.default"]), make(["embed.default"])
        sibling = make(["embed.default"], team=make.teams[0])
        seen, _ = eventually(client, owner, VI, "l1")
        for label, stranger in (("other team", other_team), ("same team, other key", sibling)):
            # The owner's entry was just served from cache, so revision verification is valid right now:
            # a miss here is isolation, not the bypass back-off.
            assert embed(client, owner, VI)[0].headers["x-gateway-cache"] in {"l1", "l2"}
            first, _ = embed(client, stranger, VI)
            assert first.status_code == 200 and first.headers["x-gateway-cache"] == "miss", label
            assert vectors(first) == vectors(seen[0])  # same deterministic model, recomputed rather than shared
            assert eventually(client, stranger, VI, "l1")[0][-1].headers["x-gateway-cache"] == "l1", label
        revoked = client.post("/key/delete", json={"keys": [owner]}, headers={"Authorization": "Bearer " + MASTER})
        make.keys.remove(owner)
        assert revoked.status_code == 200 and embed(client, owner, VI)[0].status_code in (401, 403)


def test_cloud_embedding_rejects_pii_while_local_embedding_stays_as_it_is(isolated):
    with httpx.Client(base_url=isolated, timeout=150) as client, tenants(client) as make:
        key = make(["embed.default", "embedding-cloud"])
        assert embed(client, key, EN, "embedding-cloud")[0].status_code == 200  # the alias itself works
        for payload in (PII, [EN, PII]):
            rejected, _ = embed(client, key, payload, "embedding-cloud")
            assert rejected.status_code == 400 and "jane.doe" not in rejected.text, rejected.text[:300]
            assert embed(client, key, payload, "embedding-cloud")[0].status_code == 400  # never cached into a 200

        original, _ = direct([PII])
        masked, _ = direct([MASKED])
        local, _ = embed(client, key, PII)  # production-shaped local alias, PII untouched by the gateway
        assert local.status_code == 200
        to_original = compare(vectors(local)[0], original["embeddings"][0])
        to_masked = compare(vectors(local)[0], masked["embeddings"][0])
        print("\nPII_EVIDENCE " + json.dumps({"local_vs_direct_original": to_original, "local_vs_direct_masked": to_masked}))
        assert to_original[0] > 0.99999 and to_original[1] < 1e-4  # vectorized exactly what the caller sent
        assert to_masked[0] < 0.9999  # and not the Presidio-masked rewrite
