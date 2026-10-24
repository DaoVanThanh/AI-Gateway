"""Acceptance: 20 concurrent requests sustained against the mock provider, no 5xx outside induced failures, no leak.

Default run: only the hermetic checks of the verdict logic (no Docker, no network). The soak itself is opt-in because it
saturates the shared staging gateway and must not overlap tests that restart it:

    STAGING_LOAD_TEST=1 .venv/Scripts/python.exe -m pytest tests/test_acceptance_load.py -q -s -p no:randomly   # 75 s smoke
    STAGING_LOAD_TEST=1 STAGING_LOAD_SECONDS=600 .venv/Scripts/python.exe -m pytest tests/test_acceptance_load.py -q -s -p no:randomly

Mock provider and fake keys only. The JSON report lands in .venv/artifacts/ (git-ignored).
"""
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("soak", ROOT / "ops/load/soak.py")
soak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(soak)

staged = pytest.mark.skipif(os.environ.get("STAGING_LOAD_TEST") != "1", reason="Saturates the isolated staging stack; opt in with STAGING_LOAD_TEST=1")
# Regression ceilings, not a performance target: they catch queue collapse, starvation and deadlock. The stage is currently
# bound by its single-worker Presidio analyzer (see the task report), so they sit well above the measured p95/p99 and just
# under the 60 s client timeout. Tighten them through the environment once that capacity limit is lifted.
P95_MAX_S = float(os.environ.get("STAGING_LOAD_P95_MAX_S", "45"))
P99_MAX_S = float(os.environ.get("STAGING_LOAD_P99_MAX_S", "55"))
MIN_RPS = float(os.environ.get("STAGING_LOAD_MIN_RPS", "0.8"))


# ----------------------------------------------------------------------------- verdict logic, hermetic
def series(seconds, level, fill_until=0, fill_from=400, leak_per_min=0.0, step=5):
    """Memory in MiB: ramp from fill_from to level while the cache fills, then flat jitter plus an optional leak."""
    out = []
    for i, t in enumerate(range(0, seconds, step)):
        base = fill_from + (level - fill_from) * min(1, t / fill_until) if fill_until else level
        out.append((t, base + ((i * 7) % 5 - 2) + leak_per_min * max(0, t - fill_until) / 60))
    return out


def test_cache_fill_then_plateau_is_not_a_leak_but_only_once_warm_up_is_excluded():
    memory = series(600, 650, fill_until=120)
    assert soak.memory_verdict(memory, warmup_s=180)["verdict"] == "ok"
    # The same data judged without a warm-up window reads as growth: proof the detector sees the fill and why the cut exists.
    assert soak.memory_verdict(memory, warmup_s=0)["verdict"] == "leak"


def test_continuous_growth_after_warm_up_is_a_leak_and_a_late_ratchet_is_too():
    leaking = soak.memory_verdict(series(600, 650, fill_until=120, leak_per_min=10), warmup_s=180)
    assert leaking["verdict"] == "leak" and leaking["slope_mib_per_min"] == pytest.approx(10, abs=1)
    ratchet = [(t, m + (60 if t > 450 else 0)) for t, m in series(600, 650, fill_until=120)]
    assert soak.memory_verdict(ratchet, warmup_s=180)["verdict"] == "leak"
    # A slow steady leak (3 MiB/min, 21 MiB projected) is caught by the slope even though early and late thirds differ by under 16 MiB.
    slow = soak.memory_verdict(series(600, 650, fill_until=120, leak_per_min=3), warmup_s=180)
    assert slow["verdict"] == "leak" and slow["last_third_minus_first_third_mib"] < slow["tolerance_mib"]
    # Sub-tolerance drift is not reported as a leak: 1 MiB/min over 7 minutes stays inside max(15 MiB, 2.5%).
    assert soak.memory_verdict(series(600, 650, fill_until=120, leak_per_min=1), warmup_s=180)["verdict"] == "ok"


def test_too_few_steady_samples_are_never_called_ok():
    assert soak.memory_verdict(series(600, 650, fill_until=120), warmup_s=580)["verdict"] == "insufficient"


def test_nearest_rank_percentiles():
    values = [i / 100 for i in range(1, 101)]
    assert [soak.percentile(values, p) for p in (50, 95, 99)] == [0.5, 0.95, 0.99]
    assert soak.percentile([], 50) is None and soak.percentile([7], 99) == 7


def ledger_for(records, keys):
    """The ledger an honest gateway would hold: exactly one row per answered request, priced as the mix says."""
    want = soak.expected_ledger(records)
    keyed, spent = {}, {}
    for k, key in enumerate(keys):
        w = want.get(k, {"rows": 0, "priced": 0, "hits": 0})
        spend = w["priced"] * soak.PRICED_CALL
        keyed[key["hash"]] = {"rows": w["rows"], "distinct": w["rows"], "spend": spend, "hits": w["hits"],
                              "teams": [key["team"]], "labels": [f"{k}" * 64]}
        spent[key["hash"]] = spend
    teams = {t: sum(spent[k["hash"]] for k in keys if k["team"] == t) for t in {k["team"] for k in keys}}
    return want, {"keys": keyed, "key_spend": spent, "team_spend": teams}


def test_ledger_reconciliation_detects_collapsed_doubled_and_misattributed_rows():
    keys = [{"hash": "h0", "team": "team-a"}, {"hash": "h1", "team": "team-a"}, {"hash": "h2", "team": "team-b"}]
    records = [("chat_miss", 0, True)] * 3 + [("chat_claude", 1, True)] * 2 + [("chat_hit", 2, True)] * 2 + [("fail_pii", 0, True), ("chat_miss", 2, False)]
    want, honest = ledger_for(records, keys)
    assert soak.reconcile(want, keys, honest) == []

    def broken(mutate):
        _, ledger = ledger_for(records, keys)
        mutate(ledger)
        return soak.reconcile(want, keys, ledger)

    collapsed = broken(lambda l: l["keys"]["h0"].update(rows=2, distinct=2))                      # a row vanished
    assert any("key0: rows ledger=2 sent=3" in p for p in collapsed)
    doubled = broken(lambda l: l["keys"]["h1"].update(rows=5, distinct=4, spend=l["keys"]["h1"]["spend"] + soak.PRICED_CALL))
    assert any("double-counted" in p for p in doubled) and any("key1: rows" in p for p in doubled)
    ghost = broken(lambda l: l["keys"]["h1"].update(rows=3, distinct=3))                            # a row nobody sent, whatever wrote it
    assert any("key1: rows ledger=3 sent=2" in p for p in ghost)
    moved =broken(lambda l: l["keys"]["h2"].update(teams=["team-a"]))                              # booked to someone else
    assert any("key2: rows attributed to teams" in p for p in moved)
    native = broken(lambda l: l["key_spend"].update(h0=l["key_spend"]["h0"] * 2))                   # native key total double counts
    assert any("native key spend" in p for p in native)
    team = broken(lambda l: l["team_spend"].update({"team-b": 1.0}))
    assert any("native team spend" in p for p in team)
    shared = broken(lambda l: l["keys"]["h1"].update(labels=l["keys"]["h0"]["labels"]))             # caller hash not key scoped
    assert any("share a caller hash" in p for p in shared)
    hit_as_miss = broken(lambda l: l["keys"]["h2"].update(hits=0))                                   # cache hit billed as a fresh call
    assert any("key2: hits" in p for p in hit_as_miss)


def test_traffic_mix_keeps_every_required_path_and_a_single_induced_5xx():
    scenarios = soak.SCENARIOS
    assert sum(s.weight for s in scenarios.values()) == 100
    assert sum(s.weight for n, s in scenarios.items() if n.startswith("fail_")) <= 10, "the failure slice must stay small"
    assert [n for n, s in scenarios.items() if s.status >= 500] == ["fail_exhausted"]
    for required in ("chat_miss", "chat_hit", "chat_claude", "stream", "embed_miss", "embed_hit", "fallback", "fallback3"):
        assert scenarios[required].weight > 0 and scenarios[required].status == 200
    assert "auto" not in scenarios and "auto" not in soak.MODELS, "the removed alias must not creep back into the soak"
    assert {"strict", "standard"} <= set(soak.POLICY)
    assert all((s.hits == 1) == (n.endswith("_hit")) for n, s in scenarios.items())


def judge(report, seconds, concurrency):
    """Every acceptance assertion over a soak report. The hermetic tests below feed it doctored reports to prove each can fail."""
    # The run itself has to be valid before its results mean anything.
    assert report["gateway"]["before"] == report["gateway"]["after"], "gateway restarted or was OOM-killed mid-run: the run is void"
    assert report["timing"]["peak_inflight"] == concurrency, "the requested concurrency was never reached"
    assert report["timing"]["timed_seconds"] >= seconds
    assert report["timing"]["timed_requests"] >= MIN_RPS * seconds, "far too little traffic: the gateway or the client stalled"
    by_scenario = report["status"]["by_scenario"]
    assert set(by_scenario) == set(soak.SCENARIOS), "a scenario was never issued, so the mix was not representative"

    # No unexpected status anywhere (warm-up and fill included), and 5xx only from the induced all-attempts-fail slice.
    assert report["unexpected"]["count"] == 0, report["unexpected"]["first"]
    stray = {f"{name}:{code}": n for name, codes in by_scenario.items() for code, n in codes.items()
             if (code >= 500 or code == 0) and name != "fail_exhausted"}
    assert not stray, stray
    assert list(by_scenario["fail_exhausted"]) == [503], "induced failure did not stay a clean 503"

    latency = report["latency_ms"]["overall"]
    assert latency["p95"] <= P95_MAX_S * 1000 and latency["p99"] <= P99_MAX_S * 1000, latency

    memory = report["memory"]
    assert memory["verdict"] == "ok", {k: v for k, v in memory.items() if k != "all_samples"}
    assert report["ledger"]["problems"] == [], report["ledger"]["problems"]


def good_report(seconds=75, concurrency=20):
    return {"gateway": {"before": "t0 restarts=0 oom=false", "after": "t0 restarts=0 oom=false"},
            "timing": {"peak_inflight": concurrency, "timed_seconds": seconds + 8, "timed_requests": 3 * seconds},
            "status": {"by_scenario": {n: {s.status: 4} for n, s in soak.SCENARIOS.items()}},
            "unexpected": {"count": 0, "first": []},
            "latency_ms": {"overall": {"p50": 9000, "p95": 15000, "p99": 17000}},
            "memory": {"verdict": "ok"}, "ledger": {"problems": []}}


def test_every_acceptance_assertion_can_fail():
    judge(good_report(), 75, 20)
    # mutation of a good report -> text its failure message must carry, so each assertion is shown failing for its own reason
    cases = [
        (lambda r: r["gateway"].update(after="t1 restarts=1 oom=false"), "restarted"),
        (lambda r: r["timing"].update(peak_inflight=11), "concurrency"),
        (lambda r: r["timing"].update(timed_requests=10), "too little traffic"),
        (lambda r: r["status"]["by_scenario"].pop("fail_model"), "never issued"),
        (lambda r: r["unexpected"].update(count=1, first=[{"scenario": "chat_miss", "status": 200}]), "chat_miss"),
        (lambda r: r["status"]["by_scenario"]["chat_miss"].update({502: 1}), "chat_miss:502"),
        (lambda r: r["status"]["by_scenario"]["stream"].update({0: 1}), "stream:0"),  # a dropped connection is not a status code
        (lambda r: r["status"]["by_scenario"]["fail_exhausted"].update({500: 1}), "clean 503"),
        (lambda r: r["latency_ms"]["overall"].update(p95=P95_MAX_S * 1000 + 1), f"{P95_MAX_S * 1000 + 1}"),
        (lambda r: r["latency_ms"]["overall"].update(p99=P99_MAX_S * 1000 + 1), f"{P99_MAX_S * 1000 + 1}"),
        (lambda r: r["memory"].update(verdict="leak"), "'verdict': 'leak'"),
        (lambda r: r["ledger"].update(problems=["key0: rows ledger=2 sent=3"]), "key0: rows ledger=2 sent=3"),
    ]
    for mutate, reason in cases:
        report = good_report()
        mutate(report)
        with pytest.raises(AssertionError) as raised:
            judge(report, 75, 20)
        assert reason in str(raised.value), (reason, str(raised.value))


# ----------------------------------------------------------------------------- the soak itself
@staged
def test_twenty_concurrent_requests_hold_without_stray_5xx_leaks_or_ledger_drift():
    seconds = int(os.environ.get("STAGING_LOAD_SECONDS", "75"))
    concurrency = int(os.environ.get("STAGING_LOAD_CONCURRENCY", "20"))
    report = soak.run(seconds, concurrency, log=lambda line: print(line, flush=True))
    out = ROOT / ".venv/artifacts" / time.strftime(f"load-{seconds}s-%Y%m%d-%H%M%S.json", time.gmtime())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    brief = {k: report[k] for k in ("timing", "status", "unexpected", "gateway", "containers")}
    brief["latency_ms"] = report["latency_ms"]["overall"]
    brief["memory"] = {k: v for k, v in report["memory"].items() if k != "all_samples"}
    brief["ledger_problems"] = report["ledger"]["problems"]
    print("\nREPORT", out, "\n" + json.dumps(brief, indent=1), flush=True)
    judge(report, seconds, concurrency)
