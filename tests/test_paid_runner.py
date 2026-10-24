"""Paid-smoke runner: cap, durability, crash recovery, price gate and credential handling.

Hermetic: a mock transport or a loopback stub stands in for the gateway. No provider is ever called.
"""
import asyncio
import copy
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops/paid"))
import runner  # noqa: E402

CONFIG = yaml.safe_load((ROOT / "src/config.yaml").read_text(encoding="utf-8"))
SECRETS = {"CLAUDE_API_KEY": "sk-ant-fixture-AAAA1111", "GOOGLE_API_KEY": "AIza-fixture-BBBB2222",
           "NVIDIA_API_KEY": "nvapi-fixture-CCCC3333", "OPENROUTER_API_KEY": "sk-or-fixture-DDDD4444"}
STEPS = {s["name"]: s for s in runner.PLAN}
chat_request = runner.chat
LEDGER_UNITS = 64_000_000  # USD 0.064 in nano-USD, for tests that bypass pricing


@pytest.fixture(autouse=True)
def stable_prices(monkeypatch, tmp_path):
    # The Gemini introductory price expires on a calendar date; these tests exercise the runner, not the calendar.
    monkeypatch.setattr("provider_policy.GEMINI_PRICE_VALID_UNTIL", date(2999, 1, 1))
    monkeypatch.setenv("PAID_RUNNER_HOME", str(tmp_path / "home"))


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / "credentials.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items()), encoding="utf-8")
    return str(path)


def go(tmp_path, env_file, *extra, transport=None, cmd="run", dry=True):
    ledger = ["--ledger", str(tmp_path / "ledger.sqlite3")] if cmd != "check" else []
    flags = ["--dry-run"] if cmd == "run" and dry else []
    return runner.main([cmd, "--env-file", env_file, *ledger, *flags, *extra], transport=transport)


def ledger(tmp_path):
    return runner.Ledger(tmp_path / "ledger.sqlite3")


def write_config(tmp_path, mutate):
    config = copy.deepcopy(CONFIG)
    mutate(config)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(path)


def deployment(config, alias):
    return next(d for d in config["model_list"] if d["model_name"] == alias)


# ------------------------------------------------------------------ credentials

def test_credentials_map_with_canonical_name_winning_and_report_holds_no_values(tmp_path):
    env = tmp_path / "x.env"
    env.write_text('export CLAUDE_API_KEY="fallback-value-1"\nANTHROPIC_API_KEY=\nGOOGLE_API_KEY=google-2 # note\n'
                   "GEMINI_API_KEY=canonical-3\n", encoding="utf-8")
    env.write_text(env.read_text(encoding="utf-8") + "NVIDIA_API_KEY=nvidia-4\n", encoding="utf-8")
    values, report = runner.resolve_credentials(runner.read_env_file(env), {
        "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "NVIDIA_NIM_API_KEY", "OPENROUTER_API_KEY"})
    assert values == {"ANTHROPIC_API_KEY": "fallback-value-1", "GEMINI_API_KEY": "canonical-3", "NVIDIA_NIM_API_KEY": "nvidia-4"}
    assert report == {"ANTHROPIC_API_KEY": "present via CLAUDE_API_KEY", "GEMINI_API_KEY": "present via GEMINI_API_KEY",
                      "NVIDIA_NIM_API_KEY": "present via NVIDIA_API_KEY", "OPENROUTER_API_KEY": "MISSING"}
    assert not any(v in json.dumps(report) for v in values.values())


def test_check_reports_presence_by_name_and_never_prints_a_value(tmp_path, env_file, capsys):
    assert go(tmp_path, env_file, cmd="check") == 0
    shown = capsys.readouterr()
    assert "credential ANTHROPIC_API_KEY: present via CLAUDE_API_KEY" in shown.out
    assert "credential GEMINI_API_KEY: present via GOOGLE_API_KEY" in shown.out
    assert not any(secret in shown.out + shown.err for secret in SECRETS.values())


def test_optional_sonnet_smokes_need_only_anthropic_and_reserve_its_full_output():
    steps = runner.select("sonnet-direct,sonnet-stream,sonnet-tools,sonnet-structured,claude-tools,claude-structured")
    assert len(steps) == 6
    for step in steps:
        assert runner.needed_credentials(CONFIG, step["request"]) == {"ANTHROPIC_API_KEY"}
        bound = runner.reservation(CONFIG, step["request"])
        assert 0 < bound["units"] <= runner.HARD_CAP
        if step["request"]["model"] == "sonnet":
            assert bound["units"] >= runner.nano("1.28")


def test_missing_credentials_block_only_the_steps_that_need_them(tmp_path, capsys):
    env = tmp_path / "partial.env"
    env.write_text("CLAUDE_API_KEY=" + SECRETS["CLAUDE_API_KEY"] + "\nGOOGLE_API_KEY=" + SECRETS["GOOGLE_API_KEY"] + "\n", encoding="utf-8")
    assert go(tmp_path, str(env), cmd="check") == runner.EXIT["usage"]  # worker-free needs NVIDIA and OpenRouter
    assert "credential NVIDIA_NIM_API_KEY: MISSING" in capsys.readouterr().out
    assert go(tmp_path, str(env), "--steps", "claude-direct,gemini-direct,claude-stream", cmd="check") == 0


def test_unreadable_env_file_is_a_clean_usage_error(tmp_path, capsys):
    assert runner.main(["check", "--env-file", str(tmp_path / "absent.env")]) == runner.EXIT["usage"]
    assert "cannot read --env-file" in capsys.readouterr().err


def test_env_exec_hands_mapped_credentials_to_the_child_only(tmp_path, env_file, capsys):
    probe = "import os, sys; sys.exit(0 if os.environ.get('ANTHROPIC_API_KEY') == sys.argv[1] else 9)"
    code = runner.main(["env-exec", "--env-file", env_file, "--steps", "claude-direct", "--",
                        sys.executable, "-c", probe, SECRETS["CLAUDE_API_KEY"]])
    assert code == 0
    shown = capsys.readouterr()
    assert not any(secret in shown.out + shown.err for secret in SECRETS.values())


# ------------------------------------------------------------------ price gate and worst-case reservation

def test_unknown_price_blocks_before_any_reservation(tmp_path, env_file, capsys):
    def mutate(config):
        params = deployment(config, "claude")["litellm_params"]
        params["model"] = "anthropic/claude-model-nobody-priced"
        deployment(config, "claude")["model_info"] = {}
    transport = runner.MockGateway()
    code = go(tmp_path, env_file, "--config", write_config(tmp_path, mutate), transport=transport)
    assert code == runner.EXIT["price"] and transport.sent == [] and ledger(tmp_path).rows() == []
    assert "pricing" in capsys.readouterr().err


def test_expired_price_blocks(tmp_path, env_file, monkeypatch, capsys):
    monkeypatch.setattr("provider_policy.GEMINI_PRICE_VALID_UNTIL", date.today() - timedelta(days=1))
    transport = runner.MockGateway()
    assert go(tmp_path, env_file, transport=transport) == runner.EXIT["price"]
    assert transport.sent == [] and "expired" in capsys.readouterr().err.lower()


def test_unknown_maximum_output_blocks_because_thinking_could_not_be_bounded(tmp_path, env_file, capsys):
    def mutate(config):
        deployment(config, "gemini")["litellm_params"]["model"] = "gemini/gemini-model-nobody-measured"
        deployment(config, "gemini")["model_info"].pop("max_output_tokens", None)
    assert go(tmp_path, env_file, "--config", write_config(tmp_path, mutate), transport=runner.MockGateway()) == runner.EXIT["price"]
    assert "max_output_tokens" in capsys.readouterr().err


def test_reservation_covers_every_attempt_and_provider_maximum_output():
    claude, sonnet = (deployment(CONFIG, a)["model_info"] for a in ("claude", "sonnet"))
    claude_floor = runner.nano(Decimal(str(claude["output_cost_per_token"])) * claude["max_output_tokens"])
    sonnet_floor = runner.nano(Decimal(str(sonnet["output_cost_per_token"])) * sonnet["max_output_tokens"])
    # A tiny client ceiling must not shrink the reservation: thinking tokens are billed outside what the client asked for.
    tiny = {**STEPS["claude-direct"]["request"], "max_tokens": 1}
    direct = runner.reservation(CONFIG, tiny)
    assert direct["attempts"] == 1 and direct["classifier"] == 0 and direct["units"] >= claude_floor
    worker = runner.reservation(CONFIG, STEPS["worker-free"]["request"])
    assert worker["attempts"] == 3 and worker["units"] >= sonnet_floor, "free aliases still fall back to paid Sonnet"
    assert (worker["free_first"], direct["free_first"]) == (True, False)
    assert all(runner.reservation(CONFIG, s["request"])["units"] > 0 for s in runner.PLAN)


def test_input_is_reserved_at_the_dearest_listed_price_and_long_prompts_at_the_100k_tier():
    info = deployment(CONFIG, "claude")["model_info"]
    dearest = max(Decimal(str(info[k])) for k in runner.INPUT_KEYS)
    assert dearest > Decimal(str(info["input_cost_per_token"])), "fixture: a cache-write price is dearer than plain input"
    short = runner.reservation(CONFIG, STEPS["claude-direct"]["request"])
    out = Decimal(str(info["output_cost_per_token"])) * info["max_output_tokens"]
    assert short["input_tokens_upper"] < 100_000
    assert short["units"] == runner.nano(dearest * short["input_tokens_upper"] + out)
    long = runner.reservation(CONFIG, chat_request("claude", "x" * 30_000))  # (30 KB + envelope) x 4 > 100k tokens
    assert long["input_tokens_upper"] > 100_000
    high_out = Decimal(str(info["output_cost_per_token_above_100k_tokens"])) * info["max_output_tokens"]
    high_in = max(Decimal(str(info[k + runner.HIGH_TIER])) for k in runner.INPUT_KEYS)
    assert long["units"] == runner.nano(high_in * long["input_tokens_upper"] + high_out)


def test_planned_run_fits_the_cap_even_if_every_call_returns_no_usage():
    total = sum(runner.reservation(CONFIG, s["request"])["units"] for s in runner.PLAN)
    assert total < runner.HARD_CAP


def test_gateway_hook_allows_each_deployment_once_and_three_attempts_total():
    """The reservation counts a deployment once per request and at most three attempts: pin the hook enforcing both."""
    from fastapi import HTTPException
    from gateway_hooks import GatewayPolicyHook, client_request_context
    info = deployment(CONFIG, "gemini")["model_info"]

    async def attempt(i):
        return await GatewayPolicyHook().async_pre_call_deployment_hook({
            "model": "gemini/gemini-3.8-flash", "api_base": f"http://replica-{i}.invalid/v1", "model_info": info,
            "messages": [{"role": "user", "content": "hi"}]}, "acompletion")

    async def run():
        state = {"attempts": 0, "visited": set()}
        token = client_request_context.set({"routing": state, "attempt_group": "gemini", "classifier": False})
        try:
            await attempt(0)
            with pytest.raises(HTTPException):
                await attempt(0)
            await attempt(1)
            await attempt(2)
            with pytest.raises(HTTPException):
                await attempt(3)
        finally:
            client_request_context.reset(token)
        return state["attempts"]
    assert asyncio.run(run()) == runner.MAX_GENERATION_ATTEMPTS


# ------------------------------------------------------------------ ledger: cap, durability, recovery

def test_cap_is_enforced_atomically_and_never_exceeded(tmp_path):
    book = runner.Ledger(tmp_path / "l.sqlite3")
    cap = 3 * LEDGER_UNITS
    for i in range(3):
        book.reserve(f"i{i}", f"s{i}", LEDGER_UNITS, cap, {})
    with pytest.raises(runner.RunnerError) as refused:
        book.reserve("i3", "s3", 1, cap, {})
    assert refused.value.kind == "cap" and book.total() == cap and len(book.rows()) == 3


def test_oversized_plan_is_refused_before_any_send(tmp_path, env_file):
    transport = runner.MockGateway()
    assert go(tmp_path, env_file, "--cap-usd", "0.05", transport=transport) == runner.EXIT["cap"]
    assert transport.sent == [] and ledger(tmp_path).rows() == []


def test_cap_flag_can_only_lower_the_hard_cap(tmp_path, env_file):
    book = ledger(tmp_path)
    spent = runner.HARD_CAP - runner.nano("0.5")  # 4.50 USD already owed from an earlier run
    book.finish(book.reserve("earlier", "earlier", spent, runner.HARD_CAP, {}), "done", spent, {})
    transport = runner.MockGateway()
    assert go(tmp_path, env_file, "--cap-usd", "100", transport=transport) == runner.EXIT["cap"] and transport.sent == []


def test_reservation_is_durably_committed_before_the_send(tmp_path, env_file):
    observed = []

    class Probe(runner.MockGateway):
        def send(self, step):
            rows = sqlite3.connect(tmp_path / "ledger.sqlite3").execute("SELECT step, state, reserved FROM calls").fetchall()
            observed.append((step["name"], rows[-1]))  # a separate connection sees only committed data
            return super().send(step)
    assert go(tmp_path, env_file, "--steps", "claude-direct,gemini-direct", transport=Probe()) == 0
    assert [(n, r[0], r[1]) for n, r in observed] == [("claude-direct", "claude-direct", "reserved"),
                                                      ("gemini-direct", "gemini-direct", "reserved")]
    assert all(r[2] > 0 for _, r in observed)


@pytest.mark.parametrize("behaviour", ["fail", "nousage"])
def test_failed_or_usage_less_call_keeps_its_worst_case_and_blocks_reruns(tmp_path, env_file, behaviour):
    transport = runner.MockGateway({"claude-direct": behaviour})
    assert go(tmp_path, env_file, transport=transport) == runner.EXIT["unresolved"]
    (row,) = ledger(tmp_path).rows()
    assert row[3] == "unknown" and row[5] is None and row[4] > 0, "no usage means unknown cost, not zero"
    assert ledger(tmp_path).total() == row[4]
    rerun = runner.MockGateway()
    assert go(tmp_path, env_file, transport=rerun) == runner.EXIT["unresolved"]
    assert rerun.sent == [], "a new run must not reset the cap or resend an uncertain call"


def test_cancelled_call_is_not_a_proven_zero_charge(tmp_path, env_file):
    class Cancelled(runner.MockGateway):
        def send(self, step):
            raise KeyboardInterrupt
    assert go(tmp_path, env_file, "--steps", "claude-direct", transport=Cancelled()) == 130
    (row,) = ledger(tmp_path).rows()
    assert row[3] == "unknown" and row[4] > 0 and ledger(tmp_path).total() == row[4]


CRASH = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, sys.argv[1])
    import runner
    runner.reservation = lambda config, request: {"units": %d, "generation": %d, "classifier": 0, "attempts": 1, "input_tokens_upper": 1}
    class Killed(runner.MockGateway):
        def send(self, step):
            os._exit(9)  # the process dies after the reservation committed and before any byte is sent
    book = runner.Ledger(sys.argv[2])
    sys.exit(runner.run_plan(book, None, runner.PLAN[:2], Killed(), cap=runner.HARD_CAP, settle=75, clock=runner.FakeClock()))
""" % (LEDGER_UNITS, LEDGER_UNITS))


def test_crash_between_reservation_and_send_is_still_counted_after_restart(tmp_path, env_file, capsys):
    done = subprocess.run([sys.executable, "-c", CRASH, str(ROOT / "ops/paid"), str(tmp_path / "ledger.sqlite3")], timeout=60)
    assert done.returncode == 9
    (row,) = ledger(tmp_path).rows()
    assert row[3] == "reserved" and row[4] == LEDGER_UNITS and row[5] is None
    assert ledger(tmp_path).total() == LEDGER_UNITS, "the unsent-or-maybe-sent call still counts in full"
    rerun = runner.MockGateway()
    assert go(tmp_path, env_file, transport=rerun) == runner.EXIT["unresolved"] and rerun.sent == []
    capsys.readouterr()
    idem = row[1]
    # Operator proves the cost (e.g. provider console shows no request) and resolves it; then the run resumes.
    assert runner.main(["reconcile", "--ledger", str(tmp_path / "ledger.sqlite3"), "--idem", idem,
                        "--actual-usd", "0", "--evidence", "provider console: zero requests in window"]) == 0
    assert go(tmp_path, env_file, "--steps", "claude-direct,gemini-direct", transport=rerun) == 0
    assert rerun.sent == ["gemini-direct"], "the reconciled step is not resent"


def test_single_instance_lock_blocks_a_second_runner_and_dies_with_its_holder(tmp_path, env_file):
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent("""
        import sys
        sys.path.insert(0, sys.argv[1])
        import runner
        with runner.single_instance(sys.argv[2] + ".lock"):
            print("locked", flush=True)
            sys.stdin.read()
    """), str(ROOT / "ops/paid"), str(tmp_path / "ledger.sqlite3")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        rival = runner.MockGateway()
        assert go(tmp_path, env_file, transport=rival) == runner.EXIT["busy"] and rival.sent == []
        holder.kill()  # a crash must not leave a stale lock behind
        holder.wait(timeout=30)
        for _ in range(60):  # Windows releases a dead process's byte-range lock asynchronously, but always releases it
            try:
                with runner.single_instance(str(tmp_path / "ledger.sqlite3") + ".lock"):
                    break
            except runner.RunnerError:
                time.sleep(0.5)
        else:
            pytest.fail("lock was still held 30 s after its holder was killed")
        assert go(tmp_path, env_file, "--steps", "claude-direct", transport=rival) == 0
    finally:
        holder.kill()


def test_dry_run_does_the_full_dance_reports_reserved_and_actual_separately_and_resumes(tmp_path, env_file, capsys):
    mock = runner.MockGateway()
    assert go(tmp_path, env_file, transport=mock) == 0
    rows = ledger(tmp_path).rows()
    assert [r[2] for r in rows] == [s["name"] for s in runner.PLAN] and {r[3] for r in rows} == {"done"}
    assert all(0 < r[5] < r[4] for r in rows), "actual is reconciled from native spend and is far below the reservation"
    assert {r[5] for r in rows} == {runner.nano(runner.MOCK_COST)}, "one native row per step, and actual is that row's spend"
    shown = capsys.readouterr().out
    assert "reserved total" in shown and "actual (reconciled)" in shown
    again = runner.MockGateway()
    assert go(tmp_path, env_file, transport=again) == 0 and again.sent == [], "resumable: finished steps are never resent"


def test_dry_run_refuses_the_real_ledger_path(tmp_path, env_file):
    real = tmp_path / "home" / "ledger.sqlite3"
    assert runner.main(["run", "--dry-run", "--env-file", env_file, "--ledger", str(real)]) == runner.EXIT["usage"]
    assert not real.exists()


def test_actual_above_reservation_halts_counts_the_actual_and_blocks_resuming(tmp_path, env_file):
    transport = runner.MockGateway({"claude-direct": "expensive"})
    assert go(tmp_path, env_file, transport=transport) == runner.EXIT["breach"]
    (row,) = ledger(tmp_path).rows()
    assert row[3] == "done" and row[5] > row[4] and ledger(tmp_path).total() == row[5]
    rerun = runner.MockGateway()
    assert go(tmp_path, env_file, transport=rerun) == runner.EXIT["breach"] and rerun.sent == []


# ------------------------------------------------------------------ reconciliation against native spend

class Lagged(runner.MockGateway):
    """Native key spend that flushes in batches, like proxy_batch_write_at."""

    def __init__(self, clock, schedule):
        super().__init__()
        self.clock, self.schedule = clock, schedule

    def native_spend(self):
        return sum((Decimal(inc) for at, inc in self.schedule if self.clock.now() >= at), Decimal(0))


def test_reconcile_waits_out_the_flush_and_sums_spend_that_lands_in_two_flushes():
    clock = runner.FakeClock()
    gateway = Lagged(clock, [(0, "0.00001"), (60, "0.00002")])  # native batches its spend writes: a second flush a minute later
    ok = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": 0.00002}
    assert runner.reconcile(gateway, ok, Decimal(0), 75, clock)[:2] == ("done", runner.nano("0.00003"))


def test_successful_final_answer_does_not_prove_cost_of_failed_earlier_attempts():
    clock = runner.FakeClock()
    outcome = {"status": 200, "usage": {"total_tokens": 3}, "header_cost": 0.00002, "attempts": "2"}
    assert runner.reconcile(Lagged(clock, [(0, "0.00002")]), outcome, Decimal(0), 75, clock)[:2] == ("unknown", None)



def test_reconcile_never_infers_zero_when_native_spend_does_not_move():
    clock = runner.FakeClock()
    paid_but_unseen = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": 0.00002}
    state, actual, note = runner.reconcile(Lagged(clock, []), paid_but_unseen, Decimal(0), 75, clock)
    assert (state, actual) == ("unknown", None) and "settle" in note
    free = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": 0}
    assert runner.reconcile(Lagged(runner.FakeClock(), []), free, Decimal(0), 75, runner.FakeClock())[:2] == ("done", 0)
    for outcome in ({"status": 200, "usage": None}, {"status": 503, "usage": None}, {"status": None, "usage": None}):
        assert runner.reconcile(Lagged(clock, []), outcome, Decimal(0), 75, clock)[0] == "unknown"


def test_a_missing_cost_header_proves_zero_only_for_a_free_first_answer_on_attempt_one():
    """Native omits x-litellm-response-cost at zero cost (seen on staging), so absence alone must not read as free."""
    def run(attempts, free_first):
        clock = runner.FakeClock()
        outcome = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": None, "attempts": attempts}
        return runner.reconcile(Lagged(clock, []), outcome, Decimal(0), 75, clock, free_first)[:2]
    assert run("1", True) == ("done", 0)
    assert run("2", True) == ("unknown", None), "a second attempt may have reached the paid fallback"
    assert run("1", False) == ("unknown", None), "a paid alias with no cost evidence is never read as free"
    assert run(None, True) == ("unknown", None)


def test_native_spend_that_goes_backwards_is_unknown_not_a_cost():
    """A counter that dropped (key replaced or reset) proves no cost, least of all a zero one."""
    for header in (0.00002, 0):  # with a zero header only the explicit guard stands between a reset and "proven free"
        clock = runner.FakeClock()
        outcome = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": header}
        assert runner.reconcile(Lagged(clock, [(0, "0.00001")]), outcome, Decimal("0.5"), 75, clock)[:2] == ("unknown", None)


class Flaky(Lagged):
    """native_spend fails for the first `failures` reads, as a gateway restart or reset would cause."""

    def __init__(self, clock, schedule, failures):
        super().__init__(clock, schedule)
        self.failures = failures

    def native_spend(self):
        if self.failures:
            self.failures -= 1
            raise ConnectionResetError("fixture")
        return super().native_spend()


def test_transient_spend_read_failures_are_retried_and_never_read_as_zero():
    ok = {"status": 200, "usage": {"total_tokens": 1}, "header_cost": 0.00002}
    clock = runner.FakeClock()
    assert runner.reconcile(Flaky(clock, [(0, "0.00002")], 3), ok, Decimal(0), 75, clock)[:2] == ("done", runner.nano("0.00002"))
    clock = runner.FakeClock()
    state, actual, _ = runner.reconcile(Flaky(clock, [(0, "0.00002")], 10**6), ok, Decimal(0), 75, clock)
    assert (state, actual) == ("unknown", None)


def test_gateway_unreachable_before_the_first_reservation_reserves_nothing(tmp_path, env_file, capsys):
    class Down(runner.MockGateway):
        def native_spend(self):
            raise ConnectionRefusedError("fixture")
    assert go(tmp_path, env_file, transport=Down()) == runner.EXIT["gateway"]
    assert ledger(tmp_path).rows() == [] and "GATEWAY: ConnectionRefusedError" in capsys.readouterr().err


# ------------------------------------------------------------------ the real HTTP transport against a loopback stub

@pytest.fixture
def stub():
    state = {"spend": Decimal(0), "seen": [], "mode": "ok", "budget": 5}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, payload, headers=()):
            body = json.dumps(payload).encode()
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            state["seen"].append((self.path, self.headers.get("Authorization")))
            self.reply(200, {"info": {"spend": str(state["spend"]), "max_budget": state["budget"]}})

        def do_POST(self):
            state["seen"].append((self.path, self.headers.get("Authorization")))
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if state["mode"] == "500":
                return self.reply(500, {"error": "boom"})
            if state["mode"] == "hang":
                time.sleep(120)  # the runner is killed while this request is in flight
                return
            if state["mode"] == "redirect":
                self.send_response(302)  # urllib turns a 302 POST into a GET and replays the Authorization header
                self.send_header("Location", state["redirect_to"])
                self.send_header("Content-Length", "0")
                return self.end_headers()
            state["spend"] += Decimal("0.00001")
            headers = [("x-litellm-response-cost", "0.00001"), ("x-gateway-attempts", "1"),
                       ("x-gateway-selected-model", "claude")]
            if not request.get("stream"):
                return self.reply(200, {"choices": state.get("choices", [{"message": {"content": "ok"}}]), "usage": {"total_tokens": 9}}, headers)
            self.send_response(200)
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            if state["mode"] != "empty-output":
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"1"}}]}\n\n')
            if state["mode"] == "stream-error":  # worst case: usage still arrives after the error, so only the error guard catches it
                self.wfile.write(b'data: {"error":{"message":"Upstream stream failed"}}\n\n')
            self.wfile.write(b'data: {"choices":[],"usage":{"total_tokens":9}}\n\n')
            if state["mode"] != "clean-eof":
                self.wfile.write(b'data: [DONE]\n\n')

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def real_run(tmp_path, stub, names):
    book = runner.Ledger(tmp_path / "http.sqlite3")
    gateway = runner.HttpGateway(stub["url"], "fixture-acceptance-key", timeout=10)
    code = runner.run_plan(book, CONFIG, [STEPS[n] for n in names], gateway, cap=runner.HARD_CAP, settle=0.3,
                           clock=runner.Clock, out=lambda *_: None)
    return code, book


def test_http_transport_reconciles_native_spend_for_json_and_stream(tmp_path, stub):
    code, book = real_run(tmp_path, stub, ["claude-direct", "claude-stream"])
    assert code == 0
    claude, stream = book.rows()
    assert (claude[5], stream[5]) == (runner.nano("0.00001"), runner.nano("0.00001"))
    paths = {p for p, _ in stub["seen"]}
    assert paths == {"/v1/chat/completions", "/key/info"}, "no credential or query string ever travels in a URL"
    assert {a for _, a in stub["seen"]} == {"Bearer fixture-acceptance-key"}


@pytest.mark.parametrize("expect", ["tools", "structured", "text"])
def test_paid_contract_validation_rejects_missing_tool_or_schema_output(stub, expect):
    gateway = runner.HttpGateway(stub["url"], "fixture-acceptance-key")
    step = {"name": "contract", "request": runner.chat("claude", "fixture"), "expect": expect}
    stub["choices"] = []
    assert gateway.send(step).get("error") == "contract_failed"
    message = ({"tool_calls": [{"function": {"name": "get_weather", "arguments": '{"city":"Hanoi"}'}}]}
               if expect == "tools" else {"content": "ok" if expect == "text" else '{"answer":"ok"}'})
    stub["choices"] = [{"message": message}]
    assert gateway.send(step)["status"] == 200


@pytest.mark.parametrize("mode", ["500", "stream-error", "clean-eof", "empty-output"])
def test_http_failures_and_truncated_streams_stay_unknown(tmp_path, stub, mode):
    stub["mode"] = mode
    code, book = real_run(tmp_path, stub, ["claude-direct"] if mode == "500" else ["claude-stream"])
    assert code == runner.EXIT["unresolved"]
    (row,) = book.rows()
    assert row[3] == "unknown" and row[4] > 0 and book.total() == row[4]


def test_http_transport_never_replays_the_key_to_a_redirect_target(tmp_path, stub):
    leaked = []

    class Elsewhere(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            leaked.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        stub["mode"], stub["redirect_to"] = "redirect", f"http://127.0.0.1:{other.server_address[1]}/capture"
        code, book = real_run(tmp_path, stub, ["claude-direct"])
    finally:
        other.shutdown()
        other.server_close()
    assert code == runner.EXIT["unresolved"] and leaked == [] and book.rows()[0][3] == "unknown"


def test_real_run_guards_refuse_production_port_missing_key_and_unbudgeted_key(tmp_path, env_file, stub, monkeypatch):
    monkeypatch.delenv("PAID_GATEWAY_KEY", raising=False)
    args = ["run", "--env-file", env_file, "--steps", "claude-direct"]  # default ledger: $PAID_RUNNER_HOME, a temp dir here
    assert runner.main(args + ["--gateway-url", "http://127.0.0.1:4000"]) == runner.EXIT["usage"]  # no key set yet
    monkeypatch.setenv("PAID_GATEWAY_KEY", "fixture-acceptance-key")
    assert runner.main(args + ["--gateway-url", "http://127.0.0.1:4000"]) == runner.EXIT["usage"]  # production port
    stub["budget"] = None
    assert runner.main(args + ["--gateway-url", stub["url"], "--settle-seconds", "75"]) == runner.EXIT["usage"]
    assert [p for p, _ in stub["seen"] if p == "/v1/chat/completions"] == [], "refused before any request was sent"
    stub["budget"] = 50
    assert runner.main(args + ["--gateway-url", stub["url"]]) == runner.EXIT["usage"], "a budget above the cap is not a second guard"


def test_killing_the_cli_while_its_request_is_in_flight_keeps_the_full_reservation(tmp_path, env_file, stub, monkeypatch, capsys):
    """Not a cooperative exit: the whole process tree is terminated mid-call, so no finally block or atexit runs."""
    stub["mode"] = "hang"
    monkeypatch.setenv("PAID_GATEWAY_KEY", "fixture-acceptance-key")
    args = ["run", "--env-file", env_file, "--steps", "claude-direct", "--gateway-url", stub["url"], "--settle-seconds", "75"]
    proc = subprocess.Popen([sys.executable, str(ROOT / "ops/paid/runner.py"), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def kill_tree():  # the venv python.exe launcher on Windows spawns the interpreter: kill both
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            proc.kill()
    try:
        for _ in range(240):  # the request reaches the stub only after the reservation was committed
            if any(path == "/v1/chat/completions" for path, _ in stub["seen"]):
                break
            time.sleep(0.5)
        else:
            pytest.fail("the runner never sent its request")
        kill_tree()
        proc.wait(timeout=30)
    finally:
        kill_tree()
    book = runner.Ledger(tmp_path / "home" / "ledger.sqlite3")
    (row,) = book.rows()
    assert row[3] == "reserved" and row[4] > 0 and row[5] is None and book.total() == row[4]
    sent_before = sum(p == "/v1/chat/completions" for p, _ in stub["seen"])
    stub["mode"] = "ok"
    for _ in range(60):  # Windows frees a dead process's lock asynchronously
        code = runner.main(args)
        if code != runner.EXIT["busy"]:
            break
        time.sleep(0.5)
    assert code == runner.EXIT["unresolved"], "the rerun must refuse while the killed call is unresolved"
    assert sum(p == "/v1/chat/completions" for p, _ in stub["seen"]) == sent_before, "and must not resend it"
    capsys.readouterr()
    assert runner.main(["status"]) == 0
    shown = capsys.readouterr().out
    assert "reserved " in shown and f"held by unresolved calls {runner.usd(row[4])}" in shown


def test_a_real_run_refuses_a_ledger_override_because_it_would_reset_the_cap(tmp_path, env_file, stub, monkeypatch):
    monkeypatch.setenv("PAID_GATEWAY_KEY", "fixture-acceptance-key")
    fresh = tmp_path / "fresh.sqlite3"
    code = runner.main(["run", "--env-file", env_file, "--ledger", str(fresh), "--steps", "claude-direct",
                        "--gateway-url", stub["url"], "--settle-seconds", "75"])
    assert code == runner.EXIT["usage"] and not fresh.exists()
    assert stub["seen"] == [], "refused before any request, including the budget read"


def test_a_settle_wait_shorter_than_the_gateway_flush_is_refused(tmp_path, env_file, stub, monkeypatch):
    monkeypatch.setenv("PAID_GATEWAY_KEY", "fixture-acceptance-key")
    code = runner.main(["run", "--env-file", env_file, "--steps", "claude-direct", "--gateway-url", stub["url"], "--settle-seconds", "5"])
    assert code == runner.EXIT["usage"] and stub["seen"] == []


# ------------------------------------------------------------------ opt-in: the real transport against the native staging gateway

STAGE = "http://127.0.0.1:4400"
STAGE_MASTER = "sk-staging-local-only-do-not-use-in-production"  # fake, staging only


def stage_sql(statement):
    done = subprocess.run(["docker", "exec", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging", "-d", "gateway", "-tAc", statement],
                          capture_output=True, text=True, timeout=50)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.skipif(os.environ.get("STAGING_PAID_RUNNER_TEST") != "1", reason="Requires the isolated staging stack")
def test_staged_runner_reconciles_against_native_spend_rows(tmp_path):
    """Priced MOCK providers only: proves the /key/info spend delta equals the native SpendLogs rows."""
    import hashlib
    from uuid import uuid4

    import httpx
    names = ["claude-direct", "gemini-direct", "claude-stream", "worker-free"]
    steps = []
    for name in names:  # unique text per run: no exact-cache hit may mask a charge
        request = copy.deepcopy(STEPS[name]["request"])
        request["messages"][0]["content"] += " " + uuid4().hex
        steps.append({"name": name, "request": request})
    key = None
    with httpx.Client(base_url=STAGE, timeout=30) as client:
        def admin(path, body):
            reply = client.post(path, headers={"Authorization": "Bearer " + STAGE_MASTER}, json=body)
            assert reply.status_code == 200, reply.text
            return reply.json()
        team = admin("/team/new", {"team_alias": "paid-runner-" + uuid4().hex[:10], "models": ["claude", "gemini", "worker"],
                                   "metadata": {"guardrail_policy": "standard", "cache_mode": "exact"}})["team_id"]
        try:
            key = admin("/key/generate", {"team_id": team, "max_budget": 5, "models": ["claude", "gemini", "worker"]})["key"]
            gateway = runner.HttpGateway(STAGE, key, timeout=60)
            assert gateway.key_budget() == 5
            book = runner.Ledger(tmp_path / "staged.sqlite3")
            code = runner.run_plan(book, CONFIG, steps, gateway, cap=runner.HARD_CAP, settle=25, clock=runner.Clock)
            rows = book.rows()
            assert code == 0 and [r[3] for r in rows] == ["done"] * len(names)
            token = hashlib.sha256(key.encode()).hexdigest()
            native_rows = Decimal(stage_sql(f'SELECT COALESCE(SUM(spend), 0) FROM "LiteLLM_SpendLogs" WHERE api_key=\'{token}\''))
            native_key = Decimal(stage_sql(f'SELECT spend FROM "LiteLLM_VerificationToken" WHERE token=\'{token}\''))
            actual = {r[2]: r[5] for r in rows}
            assert abs(native_rows - native_key) < Decimal("1e-9")
            assert abs(sum(actual.values()) - runner.nano(native_key)) <= len(names), "runner actuals must equal native spend"
            assert actual["worker-free"] == 0 and all(actual[n] > 0 for n in names[:3])
            # Every native row is accounted for by exactly one step.
            total_rows = int(stage_sql(f'SELECT COUNT(*) FROM "LiteLLM_SpendLogs" WHERE api_key=\'{token}\''))
            assert total_rows == len(names)
            assert all(r[4] > r[5] for r in rows), "reserved is a strict upper bound on actual"
        finally:
            if key:
                admin("/key/delete", {"keys": [key]})
            admin("/team/delete", {"team_ids": [team]})
