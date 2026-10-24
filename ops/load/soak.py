"""Closed-loop soak driver for the isolated staging gateway. Mock provider and fake keys only: zero paid calls.

run() keeps `concurrency` requests in flight for `seconds`, samples container memory with `docker stats`, then reads the
native spend ledger back from the staging Postgres. It only MEASURES. Judgement lives in tests/test_acceptance_load.py so a
red test names the broken invariant. The pure helpers (percentile, memory_verdict, reconcile) need no Docker and are
unit-tested by default.

    STAGING_LOAD_TEST=1 STAGING_LOAD_SECONDS=600 .venv/Scripts/python.exe -m pytest tests/test_acceptance_load.py -q -s -p no:randomly

Never point this at production: it creates teams and keys, and hammers whatever BASE answers.
"""
import asyncio
import hashlib
import json
import math
import random
import re
import statistics
import subprocess
import threading
import time
from collections import Counter, defaultdict, namedtuple
from uuid import uuid4

import httpx

BASE = "http://127.0.0.1:4400"
MASTER = "sk-staging-local-only-do-not-use-in-production"
PROJECT = "gateway-upgrade-stage"
GATEWAY = PROJECT + "-litellm-1"
POSTGRES = PROJECT + "-postgres-1"
WATCHED = [PROJECT + "-" + s + "-1" for s in ("litellm", "redis", "postgres", "mock-provider", "presidio-analyzer")]
MODELS = ["worker", "gemini", "claude", "sonnet", "supervisor", "embed.default"]
PRICED_CALL = 8 * 1.0e-07 + 4 * 5.0e-07  # mock usage is 8 in / 4 out; claude, gemini, sonnet, supervisor are priced in the stage config
HOT = 5  # warmed prompts and warmed embedding inputs per key

# weight, expected HTTP status, spend-ledger rows, priced calls billed, rows that are cache hits.
# These numbers are the contract the ledger is held to; every one was checked against a live run, none are guessed.
# The weights are percentages and sum to 100. The `auto` alias (a classifier that routed to claude or sonnet) was removed by
# owner decision; the 8 points it carried went to chat_claude, so the share of priced calls (44) is unchanged.
S = namedtuple("S", "weight status rows priced hits")
SCENARIOS = {
    "chat_miss":           S(26, 200, 1, 1, 0),  # gemini, unique prompt, temperature 0: miss then store
    "chat_hit":            S(14, 200, 1, 0, 1),  # prompt warmed before the run: l1 or l2 hit, billed at zero
    "chat_claude":         S(14, 200, 1, 1, 0),
    "chat_worker":         S(6, 200, 1, 0, 0),   # worker is priced at zero in the stage config
    "stream":              S(14, 200, 1, 0, 0),  # strict buffers and scans the whole stream, standard passes it through
    "embed_miss":          S(7, 200, 1, 0, 0),   # embed.default is local-shaped and free
    "embed_hit":           S(5, 200, 1, 0, 1),
    "fallback":            S(4, 200, 1, 1, 0),   # worker 503, then sonnet: two attempts, one billed row
    "fallback3":           S(3, 200, 1, 0, 0),   # supervisor 503 twice, then worker: three attempts
    "fail_upstream_auth":  S(1, 401, 0, 0, 0),   # provider answers 401
    "fail_upstream_param": S(1, 400, 0, 0, 0),   # provider answers 400
    "fail_pii":            S(1, 400, 0, 0, 0),   # payment card number is blocked before any provider is called
    "fail_model":          S(1, 403, 0, 0, 0),   # a key whose allowlist is only `worker` asks for gemini
    "fail_badkey":         S(1, 403, 0, 0, 0),
    "fail_exhausted":      S(2, 503, 0, 0, 0),   # three attempts all fail: the ONLY scenario allowed to produce a 5xx
}
KEYS = 5  # 0,1 strict team, 2,3 standard team, 4 strict team restricted to `worker`
POLICY = ["strict", "strict", "standard", "standard", "strict"]
NARROW = 4


def percentile(values, p):
    """Nearest rank: the smallest value with at least p percent of the sample at or below it."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)] if ordered else None


def latency_summary(seconds):
    return {"count": len(seconds), **{f"p{p}": round(percentile(seconds, p) * 1000, 1) for p in (50, 95, 99)},
            "max": round(max(seconds) * 1000, 1)} if seconds else {"count": 0}


def memory_verdict(samples, warmup_s, tolerance_mib=15.0, tolerance_fraction=0.025, minimum=6):
    """Continuous growth after the warm-up window. `samples` is [(seconds since start, MiB)].

    Bounded caches fill during warm-up (L1 holds 1000 entries for 60 s) and then stop: that is a plateau, not a leak.
    The slope is Theil-Sen (median of pairwise slopes) so one allocator step or GC dip cannot fake or hide a trend, and
    is projected over the whole steady window. Growth beyond max(tolerance_mib, 2.5 percent of the median) is a leak, and
    so is a late third of the window that sits that far above the early third (a ratchet the slope can average away).
    """
    steady = [(t, m) for t, m in samples if t >= warmup_s]
    if len(steady) < minimum:
        return {"verdict": "insufficient", "steady_samples": len(steady), "minimum": minimum}
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) for i, a in enumerate(steady) for b in steady[i + 1:] if b[0] - a[0] >= 1]
    window = steady[-1][0] - steady[0][0]
    base = statistics.median(m for _, m in steady)
    slope = statistics.median(slopes)
    tolerance = max(tolerance_mib, tolerance_fraction * base)
    third = max(1, len(steady) // 3)
    rise = statistics.median(m for _, m in steady[-third:]) - statistics.median(m for _, m in steady[:third])
    steps = [b[1] >= a[1] for a, b in zip(steady, steady[1:])]
    return {"verdict": "leak" if max(slope * window, rise) > tolerance else "ok", "steady_samples": len(steady),
            "window_s": round(window, 1), "median_mib": round(base, 1), "slope_mib_per_min": round(slope * 60, 3),
            "projected_growth_mib": round(slope * window, 2), "tolerance_mib": round(tolerance, 2),
            "last_third_minus_first_third_mib": round(rise, 2),
            "non_decreasing_steps": round(sum(steps) / len(steps), 2),
            "min_mib": round(min(m for _, m in steady), 1), "max_mib": round(max(m for _, m in steady), 1)}


def expected_ledger(records):
    """Per key what the ledger must hold, from the requests the gateway actually answered as expected."""
    want = defaultdict(lambda: {"rows": 0, "priced": 0, "hits": 0})
    for name, k, ok in records:
        if ok:
            for field in ("rows", "priced", "hits"):
                want[k][field] += getattr(SCENARIOS[name], field)
    return want


def reconcile(want, keys, ledger, tolerance=1e-9):
    """Compare what was sent with the native ledger. Returns a list of problems; empty means consistent.

    keys: [{"hash", "team"}] by index. ledger: {"keys": {hash: aggregate}, "key_spend": {hash: spend}, "team_spend": {team: spend}}.
    """
    problems, labels, team_rows = [], {}, defaultdict(float)
    for k, key in enumerate(keys):
        got = ledger["keys"].get(key["hash"]) or {"rows": 0, "distinct": 0, "spend": 0, "hits": 0, "teams": [], "labels": []}
        exp = want.get(k, {"rows": 0, "priced": 0, "hits": 0})
        name = f"key{k}"
        # Every scenario is exact: one request, one row. A row nobody sent is a mismatch, whatever wrote it.
        for field, sent in (("rows", exp["rows"]), ("hits", exp["hits"])):
            if got[field] != sent:
                problems.append(f"{name}: {field} ledger={got[field]} sent={sent}")
        if got["distinct"] != got["rows"]:
            problems.append(f"{name}: {got['rows']} rows share only {got['distinct']} request ids (double-counted)")
        priced = exp["priced"] * PRICED_CALL
        if abs(got["spend"] - priced) > tolerance + 1e-6 * got["spend"]:
            problems.append(f"{name}: spend ledger={got['spend']:.9g} expected={priced:.9g}")
        if got["rows"] and got["teams"] != [key["team"]]:
            problems.append(f"{name}: rows attributed to teams {got['teams']}, key belongs to {key['team']}")
        if got["rows"] and (len(got["labels"]) != 1 or len(got["labels"][0] or "") != 64):
            problems.append(f"{name}: expected one salted 64 hex caller hash, got {len(got['labels'])}")
        elif got["rows"]:
            labels[k] = got["labels"][0]
        spent = ledger["key_spend"].get(key["hash"])
        if spent is None or abs(spent - got["spend"]) > tolerance + 1e-6 * got["spend"]:
            problems.append(f"{name}: native key spend {spent} differs from the sum of its rows {got['spend']:.9g}")
        team_rows[key["team"]] += got["spend"]
    if len(set(labels.values())) != len(labels):
        problems.append("two keys share a caller hash: the label is not key/team scoped")
    for team, total in team_rows.items():
        spent = ledger["team_spend"].get(team)
        if spent is None or abs(spent - total) > tolerance + 1e-6 * total:
            problems.append(f"team {team[:8]}: native team spend {spent} differs from its keys' rows {total:.9g}")
    return problems


def mib(text):
    value, unit = re.fullmatch(r"\s*([\d.]+)\s*([A-Za-z]+).*", text.split("/")[0]).groups()
    return float(value) * {"B": 1 / 2**20, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "kB": 1e3 / 2**20, "MB": 1e6 / 2**20, "GB": 1e9 / 2**20}[unit]


def docker(*args, timeout=60):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, result.stderr[-500:]
    return result.stdout.strip()


def sql(statement):
    return docker("exec", POSTGRES, "psql", "-U", "staging", "-d", "gateway", "-tAc", statement)


class Sampler(threading.Thread):
    """docker stats of every watched container every `interval` seconds, timestamped on one monotonic clock."""

    def __init__(self, started, interval):
        super().__init__(daemon=True)
        self.started, self.interval, self.stop, self.samples = started, interval, threading.Event(), []

    def run(self):
        while not self.stop.is_set():
            began = time.monotonic()
            try:
                out = docker("stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}", *WATCHED, timeout=30)
                self.samples.append((began - self.started, {n: (mib(m), float(c.rstrip("%"))) for n, m, c in
                                                            (line.split("|") for line in out.splitlines())}))
            except Exception:
                pass  # a missed sample is a gap in the series, never a reason to stop the load
            self.stop.wait(max(0.1, self.interval - (time.monotonic() - began)))


class Soak:
    def __init__(self, concurrency, seed, log):
        self.concurrency, self.rng, self.log = concurrency, random.Random(seed), log
        self.run_id, self.keys, self.teams = uuid4().hex[:10], [], []
        self.inflight = self.peak = 0
        self.records = []  # (phase, scenario, key, status, seconds, ok, problems)
        self.started = None

    # ------------------------------------------------------------------ fixtures
    def admin(self, path, body):
        response = httpx.post(BASE + path, json=body, headers={"Authorization": "Bearer " + MASTER}, timeout=30)
        assert response.status_code == 200, f"fixture {path} -> {response.status_code}"
        return response.json()

    def create_fixtures(self):
        teams = {}
        for p in ("strict", "standard"):
            teams[p] = self.admin("/team/new", {"team_alias": f"load-{p}-{self.run_id}", "models": MODELS,
                                                "metadata": {"guardrail_policy": p, "cache_mode": "exact"}})["team_id"]
            self.teams.append(teams[p])  # recorded at once so a failure half way still cleans up
        for k in range(KEYS):
            body = {"team_id": teams[POLICY[k]], **({"models": ["worker"]} if k == NARROW else {})}
            key = self.admin("/key/generate", body)["key"]
            self.keys.append({"key": key, "hash": hashlib.sha256(key.encode()).hexdigest(), "team": teams[POLICY[k]]})

    def drop_fixtures(self):
        if self.keys:
            self.admin("/key/delete", {"keys": [k["key"] for k in self.keys]})
        if self.teams:
            self.admin("/team/delete", {"team_ids": self.teams})

    # ------------------------------------------------------------------ one request
    def build(self, name, k, hot=None):
        u, user = uuid4().hex, f"load-{k}"
        def chat(model, text, **extra):
            return "/v1/chat/completions", {"model": model, "user": user, "messages": [{"role": "user", "content": text}], **extra}
        if name == "chat_miss":
            return chat("gemini", f"chat miss {u}", temperature=0)
        if name == "chat_hit":
            return chat("gemini", f"hot chat {hot} {self.run_id}", temperature=0)
        if name == "chat_claude":
            return chat("claude", f"claude {u}")
        if name == "chat_worker":
            return chat("worker", f"worker {u}")
        if name == "stream":
            return chat("worker", f"stream {u}", stream=True)
        if name in ("embed_miss", "embed_hit"):
            text = f"hot embed {hot} {self.run_id}" if name == "embed_hit" else f"embed miss {u}"
            return "/v1/embeddings", {"model": "embed.default", "input": text, "dimensions": 1024, "user": user}
        return chat({"fallback": "worker", "fallback3": "supervisor", "fail_upstream_auth": "worker", "fail_upstream_param": "worker",
                     "fail_pii": "gemini", "fail_model": "gemini", "fail_badkey": "worker", "fail_exhausted": "supervisor"}[name],
                    {"fallback": f"fallback-safe {u}", "fallback3": f"fixture-fail-supervisor {u}",
                     "fail_upstream_auth": f"fixture-auth-error {u}", "fail_upstream_param": f"fixture-parameter-error {u}",
                     "fail_pii": f"my card is 4111111111111111 {u}", "fail_model": f"not allowed {u}", "fail_badkey": f"x {u}",
                     "fail_exhausted": f"fixture-fail-supervisor fallback-safe {u}"}[name])

    def check(self, name, k, response, body):
        """Per-response invariants beyond the status code. Returns a list of problem strings."""
        if response.status_code != SCENARIOS[name].status:
            return [f"status {response.status_code} != {SCENARIOS[name].status}"]
        if response.status_code != 200:
            return []
        problems, header = [], response.headers.get
        if name == "stream":
            if "[DONE]" not in body:
                problems.append("stream incomplete")
            if POLICY[k] == "strict" and "example.com" in body:
                problems.append("strict stream leaked unmasked PII")  # the mock provider always echoes an address
            return problems
        if name.startswith("embed"):
            vectors = json.loads(body)["data"]
            if len(vectors) != 1 or len(vectors[0]["embedding"]) != 1024:
                problems.append("embedding shape changed")
        elif "example.com" in body:
            problems.append("unmasked PII in a response")
        tiers = ("l1", "l2") if SCENARIOS[name].hits else ("miss",)
        if header("x-gateway-cache") not in tiers:
            problems.append(f"cache header {header('x-gateway-cache')} for {name}")
        if not name.startswith("embed") and not SCENARIOS[name].hits:
            attempts = {"fallback": "2", "fallback3": "3"}.get(name, "1")
            if header("x-gateway-attempts") != attempts:
                problems.append(f"attempts {header('x-gateway-attempts')} != {attempts}")
        return problems

    async def issue(self, client, phase, name, k=None, hot=None, warm=False):
        k = self.rng.choice((0, 1, 2, 3)) if k is None else k
        if name == "fail_model":
            k = NARROW
        path, payload = self.build(name, k, hot)
        label = {"chat_hit": "chat_miss", "embed_hit": "embed_miss"}[name] if warm else name  # a warming request is a miss
        auth = "Bearer sk-load-invalid-key" if name == "fail_badkey" else "Bearer " + self.keys[k]["key"]
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        began, body, response = time.monotonic(), "", None
        try:
            if payload.get("stream"):
                async with client.stream("POST", path, json=payload, headers={"Authorization": auth}) as response:
                    body = (await response.aread()).decode("utf-8", "replace")
            else:
                response = await client.post(path, json=payload, headers={"Authorization": auth})
                body = response.text
            status, problems = response.status_code, self.check(label, k, response, body)
        except Exception as exc:  # a dropped connection or timeout is a failed request, never a skipped one
            status, problems = 0, [type(exc).__name__]
        finally:
            self.inflight -= 1
        self.records.append((phase, label, k, status, time.monotonic() - began, not problems, problems))

    # ------------------------------------------------------------------ phases
    async def pool(self, phase, next_job):
        async def worker():
            while (job := next_job()) is not None:
                await self.issue(client, phase, *job)
        async with httpx.AsyncClient(base_url=BASE, timeout=60, limits=httpx.Limits(max_connections=self.concurrency + 4)) as client:
            await asyncio.gather(*(worker() for _ in range(self.concurrency)))

    async def drive(self, seconds, fill):
        async with httpx.AsyncClient(base_url=BASE, timeout=60) as client:
            for k in range(4):  # cache scope is per key and caller label: warm every key's hot prompts once, serially
                for h in range(HOT):
                    await self.issue(client, "warm", "chat_hit", k, h, warm=True)
                    await self.issue(client, "warm", "embed_hit", k, h, warm=True)
        await asyncio.sleep(2)  # cache writes are asynchronous
        order = iter(range(fill))
        def fill_job():  # fill the 1000-entry L1 to its cap before measuring, so cache fill is not mistaken for a leak
            return None if next(order, None) is None else ("embed_miss",)
        self.log(f"fill: {fill} unique embedding requests (L1 holds 1000 entries)")
        await self.pool("fill", fill_job)
        names, weights = list(SCENARIOS), [s.weight for s in SCENARIOS.values()]
        self.timed_began = time.monotonic()
        self.timed_offset = self.timed_began - self.started  # on the sampler's clock
        self.peak, deadline = self.inflight, time.monotonic() + seconds
        first = list(SCENARIOS)
        self.rng.shuffle(first)  # every scenario once before the weighted draw, so a 1 percent path cannot go unissued in a short run
        def timed_job():
            if time.monotonic() >= deadline:
                return None
            name = first.pop() if first else self.rng.choices(names, weights)[0]
            return name, None, self.rng.randrange(HOT)
        self.log(f"timed run: {seconds}s at {self.concurrency} concurrent")
        await self.pool("timed", timed_job)
        self.timed_seconds = time.monotonic() - self.timed_began

    def fetch_ledger(self):
        hashes = ",".join("'%s'" % k["hash"] for k in self.keys)
        teams = ",".join("'%s'" % t for t in self.teams)
        return json.loads(sql(f'''SELECT json_build_object(
            'keys', COALESCE((SELECT json_object_agg(api_key, r) FROM (SELECT api_key, json_build_object(
                'rows', count(*), 'distinct', count(DISTINCT request_id), 'spend', COALESCE(sum(spend), 0),
                'hits', count(*) FILTER (WHERE lower(cache_hit::text) = 'true'),
                'teams', json_agg(DISTINCT team_id),
                'labels', json_agg(DISTINCT metadata->'spend_logs_metadata'->>'client_user_hash')) r
              FROM "LiteLLM_SpendLogs" WHERE api_key IN ({hashes}) GROUP BY api_key) s), '{{}}'::json),
            'key_spend', COALESCE((SELECT json_object_agg(token, spend) FROM "LiteLLM_VerificationToken" WHERE token IN ({hashes})), '{{}}'::json),
            'team_spend', COALESCE((SELECT json_object_agg(team_id, spend) FROM "LiteLLM_TeamTable" WHERE team_id IN ({teams})), '{{}}'::json));'''))


def gateway_identity():
    return docker("inspect", "-f", "{{.State.StartedAt}} restarts={{.RestartCount}} oom={{.State.OOMKilled}}", GATEWAY)


def run(seconds, concurrency=20, fill=1100, warmup_fraction=0.3, sample_interval=5.0, seed=20261020, settle_s=90, log=print):
    """Drive the load and return every measurement. Raises only on infrastructure failure, never on a bad result."""
    soak = Soak(concurrency, seed, log)
    for _ in range(60):
        try:
            if httpx.get(BASE + "/health/readiness", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(1)
    else:
        raise AssertionError("stage gateway is not ready")
    identity_before = gateway_identity()
    soak.started = time.monotonic()
    sampler = Sampler(soak.started, sample_interval)
    ledger, problems = None, ["ledger never read"]
    try:
        soak.create_fixtures()
        sampler.start()
        reporter = threading.Event()
        def progress():
            while not reporter.wait(15):
                timed = [r for r in soak.records if r[0] == "timed"]
                bad = sum(1 for r in soak.records if not r[5])
                last = sampler.samples[-1][1].get(GATEWAY, (0, 0)) if sampler.samples else (0, 0)
                log(f"  t={time.monotonic() - soak.started:5.0f}s requests={len(soak.records)} timed={len(timed)} "
                    f"unexpected={bad} inflight={soak.inflight} gateway={last[0]:.0f}MiB cpu={last[1]:.0f}%")
        threading.Thread(target=progress, daemon=True).start()
        asyncio.run(soak.drive(seconds, fill))
        reporter.set()
        want = expected_ledger([(r[1], r[2], r[5]) for r in soak.records])
        deadline = time.monotonic() + settle_s  # native spend is written in batches; poll until the ledger agrees or we give up
        while True:
            ledger = soak.fetch_ledger()
            problems = reconcile(want, soak.keys, ledger)
            if not problems or time.monotonic() > deadline:
                break
            time.sleep(2)
        log(f"ledger: {'consistent' if not problems else str(len(problems)) + ' problems'}")
        identity_after = gateway_identity()
        sampler.stop.set()
        sampler.join(timeout=35)
    finally:
        sampler.stop.set()
        soak.drop_fixtures()

    timed = [r for r in soak.records if r[0] == "timed"]
    codes, by_scenario, seconds_by = Counter(), defaultdict(Counter), defaultdict(list)
    for _, name, _, status, took, _, _ in timed:
        codes[status] += 1
        by_scenario[name][status] += 1
        seconds_by[name].append(took)
    gateway_series = [(t, c[GATEWAY][0]) for t, c in sampler.samples if GATEWAY in c]
    loaded = [(t, m) for t, m in gateway_series if t <= soak.timed_offset + soak.timed_seconds]  # idle settling is not load
    unexpected = [r for r in soak.records if not r[5]]
    return {
        "config": {"seconds": seconds, "concurrency": concurrency, "fill": fill, "seed": seed, "warmup_fraction": warmup_fraction,
                   "sample_interval_s": sample_interval, "run_id": soak.run_id},
        "timing": {"timed_seconds": round(soak.timed_seconds, 1), "timed_requests": len(timed), "all_requests": len(soak.records),
                   "timed_rps": round(len(timed) / soak.timed_seconds, 1), "peak_inflight": soak.peak,
                   "setup_and_fill_seconds": round(soak.timed_offset, 1)},
        "status": {"overall": dict(sorted(codes.items())), "by_scenario": {n: dict(sorted(c.items())) for n, c in by_scenario.items()}},
        "latency_ms": {"overall": latency_summary([r[4] for r in timed]),
                       "by_scenario": {n: latency_summary(v) for n, v in sorted(seconds_by.items())}},
        "unexpected": {"count": len(unexpected), "rate": round(len(unexpected) / len(soak.records), 6),
                       "first": [{"phase": r[0], "scenario": r[1], "status": r[3], "problems": r[6]} for r in unexpected[:15]]},
        "memory": {**memory_verdict(loaded, soak.timed_offset + warmup_fraction * seconds),
                   "all_samples": [(round(t, 1), round(m, 1)) for t, m in gateway_series]},
        # docker stats over the whole run: the CPU columns show which container the load queued behind.
        "containers": {n.removeprefix(PROJECT + "-").removesuffix("-1"): {
            "mem_first_mib": round(m[0], 1), "mem_last_mib": round(m[-1], 1), "mem_max_mib": round(max(m), 1),
            "cpu_mean_percent": round(statistics.mean(u), 1), "cpu_max_percent": round(max(u), 1)}
            for n in WATCHED if (m := [c[n][0] for _, c in sampler.samples if n in c])
            and (u := [c[n][1] for _, c in sampler.samples if n in c])},
        "gateway": {"before": identity_before, "after": identity_after},
        "ledger": {"problems": problems, "per_key": {f"key{k}": ledger["keys"].get(key["hash"]) for k, key in enumerate(soak.keys)},
                   "native_key_spend": [ledger["key_spend"].get(k["hash"]) for k in soak.keys],
                   "native_team_spend": ledger["team_spend"]} if ledger else {"problems": problems},
    }
