"""Sequential paid-smoke runner: real provider calls under a hard USD cap, accounted BEFORE they are sent.

Requests go to a guarded gateway process that holds the real keys; this tool never calls a provider itself.
Read ops/paid/README.md (SAFETY PREFLIGHT) before authorising any real spend.
"""
import argparse
import contextlib
import hashlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from urllib.parse import urlparse

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # price lookups must never touch the network
os.environ.setdefault("LITELLM_LOG", "ERROR")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from provider_policy import resolved_pricing  # noqa: E402  (pure Python; litellm and gateway_routing import lazily)

NANO = 10**9                      # ledger money is integer nano-USD: no float drift, every conversion rounds UP
HARD_CAP = 5 * NANO               # raising this means editing code; --cap-usd can only lower it
MAX_GENERATION_ATTEMPTS = 3       # gateway_hooks.async_pre_call_deployment_hook refuses a 4th (pinned by a test)
SANITIZE_EXPANSION = 4            # Presidio placeholders can be longer than the text they mask
ENVELOPE_BYTES = 2048             # provider-specific wrapper fields added around the user's JSON
CLASSIFIER_PROMPT_OVERHEAD_BYTES = 8192   # native rubric is ~1.4 KB on LiteLLM 1.106.0; a test pins the bound
INPUT_KEYS = ("input_cost_per_token", "cache_creation_input_token_cost", "cache_creation_input_token_cost_above_1hr")
HIGH_TIER = "_above_100k_tokens"
CREDENTIALS = {"ANTHROPIC_API_KEY": ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"),
               "GEMINI_API_KEY": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
               "NVIDIA_NIM_API_KEY": ("NVIDIA_NIM_API_KEY", "NVIDIA_API_KEY"),  # docker-compose.yml: NVIDIA_NIM_API_KEY=${NVIDIA_API_KEY}
               "OPENROUTER_API_KEY": ("OPENROUTER_API_KEY",)}
EXIT = {"ok": 0, "usage": 2, "busy": 3, "price": 4, "unresolved": 5, "cap": 6, "breach": 7, "gateway": 8}
TRANSIENT = (OSError, http.client.HTTPException)  # a failed reading is not a reading


def chat(model, text, **extra):
    return {"model": model, "max_tokens": 512, "messages": [{"role": "user", "content": text}], **extra}


WEATHER = {"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city",
           "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
PLAN = [
    {"name": "claude-direct", "request": chat("claude", "Reply with the single word: ok"), "expect": "text"},
    {"name": "gemini-direct", "request": chat("gemini", "Reply with the single word: ok")},
    {"name": "claude-stream", "request": chat("claude", "Count from one to three.", stream=True,
                                              stream_options={"include_usage": True})},
    {"name": "gemini-tools", "request": chat("gemini", "What is the weather in Hanoi?", tools=[WEATHER], tool_choice="auto")},
]


EXTRA_PLAN = [
    {"name": f"{model}-tools", "request": chat(model, "Use get_weather to check the weather in Hanoi. Call the tool.",
        tools=[WEATHER], tool_choice="auto"), "expect": "tools"}
    for model in ("claude", "sonnet")
] + [
    {"name": f"{model}-structured", "request": chat(model, "Return answer equal to ok.", response_format={
        "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": {
            "type": "object", "properties": {"answer": {"type": "string"}},
            "required": ["answer"], "additionalProperties": False}}}), "expect": "structured"}
    for model in ("claude", "sonnet")
] + [
    # The reasoning case. Every other Sonnet step sends a trivial prompt, so none of them engages adaptive
    # thinking -- and a thinking signature is a base64 blob that the content filter's aws_secret_key pattern
    # matches by chance (measured 63% at 400 characters, 100% at 1500). This is the only step that can show
    # whether that risk is real on live traffic.
    {"name": "sonnet-reasoning", "request": chat("sonnet", "Design a fault-tolerant multi-region ledger service "
        "and justify its consistency model in three sentences."), "expect": "text"},
    # The re-run that confirms the signature fix on live traffic. Thinking is asked for instead of hoped for:
    # the case above relied on a hard prompt to engage it, and `expect: text` cannot say whether a signature was
    # ever produced. With it enabled the provider must sign its thinking, so a 200 means the signature passed the
    # guardrail that refused the case above. A different request is also a different idem, so the halted row keeps
    # its reservation untouched.
    {"name": "sonnet-reasoning-signed", "request": chat("sonnet", "Design a consistent-hashing scheme for a cache "
        "ring that keeps keys stable as nodes join and leave, and justify the replica count.",
        max_tokens=3072, thinking={"type": "enabled", "budget_tokens": 1500}), "expect": "text"},
    {"name": "sonnet-direct", "request": chat("sonnet", "Reply with the single word: ok"), "expect": "text"},
    {"name": "sonnet-stream", "request": chat("sonnet", "Count from one to three.", stream=True,
        stream_options={"include_usage": True})},
] + [
    # The three RAG aliases. The RAG side pins each one's response_model string in chat_aliases.json to
    # detect a provider change under it, and only a real call reveals that string -- the staging mock
    # answers with its own fixture model name, and /model/info reports what we configured, not what
    # Anthropic returned. One trivial prompt each is the cheapest way to learn it.
    {"name": f"{alias}-direct", "request": chat(alias, "Reply with the single word: ready"), "expect": "text"}
    for alias in ("chat.fast", "chat.critic", "chat.strong")
]


class RunnerError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def nano(value):
    return int((Decimal(str(value)) * NANO).to_integral_value(ROUND_CEILING))


def usd(units):
    return f"${Decimal(units) / NANO:.6f}"


# ---------------------------------------------------------------- prices and worst-case reservation

def deployments(config, alias):
    found = [d for d in config["model_list"] if d["model_name"] == alias]
    if not found:
        raise ValueError(f"unknown alias {alias!r}")
    return found


def attempt_nano(deployment, input_tokens):
    """Upper bound for ONE upstream attempt: dearest input price x input bound + provider max output x output price.

    Thinking tokens are billed as output and cannot exceed the model's maximum output, so reserving that maximum
    covers them without assuming how a request ceiling interacts with thinking.
    """
    params = deployment["litellm_params"]
    info = resolved_pricing(params, deployment.get("model_info"))  # ValueError: unknown or expired price blocks the run
    tier = HIGH_TIER if input_tokens > 100_000 else ""
    in_price = max(Decimal(str(p)) for p in (info.get(k + tier, info.get(k)) for k in INPUT_KEYS) if p is not None)
    out_price = Decimal(str(info.get("output_cost_per_token" + tier, info["output_cost_per_token"])))
    if in_price == 0 and out_price == 0:
        return 0  # explicit free-endpoint exemption in provider_policy
    max_out = info.get("max_output_tokens")
    if isinstance(max_out, bool) or not isinstance(max_out, int) or max_out <= 0:
        raise ValueError(f"{params['model']}: max_output_tokens unknown, cannot bound thinking and output")
    return nano(in_price * input_tokens + out_price * max_out)


def reach(config, alias):
    """(classifier alias or None, aliases whose deployments can serve this request's generation attempts)."""
    from gateway_routing import auto_config, fallback_map
    fallbacks = fallback_map(config.get("router_settings", {}).get("fallbacks"))
    if alias == "auto":
        marker = auto_config(config["model_list"])
        return marker["classifier_llm_config"]["model"], set(marker["tiers"].values())
    seen, todo = set(), [alias]
    while todo:
        current = todo.pop()
        if current not in seen:
            seen.add(current)
            todo.extend(fallbacks.get(current, []))
    return None, seen


def reservation(config, request):
    """Worst-case nano-USD for one request: the native classifier call plus every possible generation attempt."""
    in_tokens = (len(json.dumps(request).encode()) + ENVELOPE_BYTES) * SANITIZE_EXPANSION
    classifier, aliases = reach(config, request["model"])
    # A deployment serves at most one generation attempt per request (visited set), capped at three in total.
    costs = sorted((attempt_nano(d, in_tokens) for a in aliases for d in deployments(config, a)), reverse=True)
    generation = sum(costs[:MAX_GENERATION_ATTEMPTS])
    clf = max(attempt_nano(d, CLASSIFIER_PROMPT_OVERHEAD_BYTES + in_tokens) for d in deployments(config, classifier)) if classifier else 0
    # Free-first: the requested alias itself holds only exempt zero-price deployments (paid ones are only fallbacks).
    free_first = request["model"] != "auto" and all(attempt_nano(d, in_tokens) == 0 for d in deployments(config, request["model"]))
    return {"units": generation + clf, "generation": generation, "classifier": clf, "input_tokens_upper": in_tokens,
            "attempts": min(MAX_GENERATION_ATTEMPTS, len(costs)) + (1 if classifier else 0), "free_first": free_first}


def needed_credentials(config, request):
    classifier, aliases = reach(config, request["model"])
    names = set()
    for alias in {*aliases, *([classifier] if classifier else [])}:
        for d in deployments(config, alias):
            key = d["litellm_params"].get("api_key", "")
            if isinstance(key, str) and key.startswith("os.environ/"):
                names.add(key.removeprefix("os.environ/"))
    return names


# ---------------------------------------------------------------- credentials (values never printed)

def read_env_file(path):
    values = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        value = value.strip()
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) > 1:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[name.strip()] = value
    return values


def resolve_credentials(env, names):
    """-> (canonical name -> value, canonical name -> 'present via X' | 'MISSING'). The report holds no values."""
    values, report = {}, {}
    for name in sorted(names):
        for source in CREDENTIALS.get(name, (name,)):
            value = env.get(source, "").strip()
            if value and not any(c.isspace() or ord(c) < 32 for c in value):
                values[name], report[name] = value, f"present via {source}"
                break
        else:
            report[name] = "MISSING"
    return values, report


# ---------------------------------------------------------------- durable ledger and single-instance lock

SCHEMA = """CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY, idem TEXT NOT NULL UNIQUE, step TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('reserved', 'unknown', 'done')),
  reserved INTEGER NOT NULL CHECK (reserved >= 0), actual INTEGER CHECK (actual >= 0),
  detail TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, updated REAL NOT NULL,
  CHECK ((state = 'done') = (actual IS NOT NULL)))"""
OWED = "SUM(CASE state WHEN 'done' THEN actual ELSE reserved END)"


class Ledger:
    """Acceptance spend, separate from the gateway's native ledger. Rows are only ever resolved, never deleted.

    reserved/unknown rows keep their full worst-case reservation: a crashed, cancelled or usage-less call is not a
    proven zero charge. A 'done' row owes its reconciled actual cost (even when that exceeds the reservation).
    """

    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.execute("PRAGMA synchronous=FULL")  # a committed reservation survives power loss, not just a crash
        self.db.execute(SCHEMA)

    def total(self):
        return self.db.execute(f"SELECT COALESCE({OWED}, 0) FROM calls").fetchone()[0]

    def rows(self):
        return self.db.execute("SELECT id, idem, step, state, reserved, actual, detail FROM calls ORDER BY id").fetchall()

    def known(self, idem):
        return self.db.execute("SELECT state FROM calls WHERE idem = ?", (idem,)).fetchone()

    def unresolved(self):
        return [r for r in self.rows() if r[3] != "done"]

    def reserve(self, idem, step, units, cap, detail):
        """Check the cap and commit the reservation in ONE transaction. Only after it returns may the call be sent."""
        self.db.execute("BEGIN IMMEDIATE")  # cross-process writer lock, in addition to the single-instance lock
        try:
            if self.known(idem):
                raise RunnerError("unresolved", f"{step}: already in the ledger")
            if self.total() + units > cap:
                raise RunnerError("cap", f"{step}: reserving {usd(units)} would exceed the {usd(cap)} cap "
                                         f"({usd(self.total())} already owed)")
            now = time.time()
            row = self.db.execute("INSERT INTO calls (idem, step, state, reserved, detail, created, updated) "
                                  "VALUES (?, ?, 'reserved', ?, ?, ?, ?)", (idem, step, units, json.dumps(detail), now, now)).lastrowid
            self.db.execute("COMMIT")
            return row
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def finish(self, row, state, actual, detail):
        self.db.execute("UPDATE calls SET state = ?, actual = ?, detail = ?, updated = ? WHERE id = ? AND state != 'done'",
                        (state, actual, json.dumps(detail), time.time(), row))


@contextlib.contextmanager
def single_instance(path):
    """OS-level exclusive lock: two runners cannot race one cap, and a killed runner can never leave it stale."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RunnerError("busy", "another runner process holds the lock for this ledger") from None
    try:
        yield
    finally:
        handle.close()  # the OS releases the lock here, or when the process dies


# ---------------------------------------------------------------- transports

class Clock:
    now = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


MOCK_COST = Decimal("0.00002")


class MockGateway:
    """Deterministic stand-in for the gateway plus its native key spend; spends nothing.

    behaviour maps step name -> ok | fail | nousage | expensive. nousage and expensive still bill natively.
    """

    def __init__(self, behaviour=None):
        self.spend, self.behaviour, self.sent = Decimal(0), behaviour or {}, []

    def native_spend(self):
        return self.spend

    def key_budget(self):
        return Decimal(5)

    def send(self, step):
        mode = self.behaviour.get(step["name"], "ok")
        self.sent.append(step["name"])
        calls = 2 if step["request"]["model"] == "auto" else 1  # classifier + generation are separate native rows
        if mode == "fail":
            return {"status": 503, "usage": None, "header_cost": None, "attempts": "1", "model": None}
        self.spend += Decimal(1) if mode == "expensive" else MOCK_COST * calls
        return {"status": 200, "usage": None if mode == "nousage" else {"total_tokens": 12},
                "header_cost": float(MOCK_COST), "attempts": "1", "model": "mock",
                "requires_classifier": calls == 2, "classifier_complete": True}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib would replay the Authorization header to wherever a redirect points


class HttpGateway:
    """The guarded gateway. The key travels only in the Authorization header, never in a URL or argv."""

    def __init__(self, base_url, key, timeout=150):
        self.base, self.key, self.timeout = base_url.rstrip("/"), key, timeout
        self.opener = urllib.request.build_opener(NoRedirect)

    def _open(self, path, body=None):
        request = urllib.request.Request(self.base + path, data=body, headers={
            "Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        return self.opener.open(request, timeout=self.timeout)

    def _key_info(self):
        try:
            with self._open("/key/info") as response:  # without a key parameter native auth reports the calling key
                return json.loads(response.read())["info"]
        except (ValueError, KeyError, TypeError) as exc:
            raise OSError("unreadable /key/info response") from exc

    def native_spend(self):
        try:
            return Decimal(str(self._key_info()["spend"]))
        except (KeyError, ArithmeticError) as exc:
            raise OSError("/key/info carries no usable spend") from exc

    def key_budget(self):
        budget = self._key_info().get("max_budget")
        return None if budget is None else Decimal(str(budget))

    def send(self, step):
        streaming = bool(step["request"].get("stream"))
        response_model = None
        try:
            with self._open("/v1/chat/completions", json.dumps(step["request"]).encode()) as response:
                headers, status, usage = response.headers, response.status, None
                if streaming:
                    finished, output_seen = False, False
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if line == "data: [DONE]":
                            finished = True
                        if line.startswith("data:") and line != "data: [DONE]":
                            chunk = json.loads(line[5:])
                            if "error" in chunk:
                                return {"status": None, "usage": None, "error": "stream_error"}
                            output_seen |= any(
                                (choice.get("delta") or {}).get("content") or (choice.get("delta") or {}).get("tool_calls")
                                for choice in chunk.get("choices", []))
                            usage = chunk.get("usage") or usage
                    if not finished:
                        return {"status": None, "usage": None, "error": "incomplete_stream"}
                    if not output_seen:
                        return {"status": None, "usage": usage, "error": "empty_output"}
                else:
                    payload = json.loads(response.read())
                    usage = payload.get("usage")
                    # What the provider called itself. The alias and the deployment string are both ours; this is the
                    # only field in the exchange that moves when the model behind an alias does, which is why a client
                    # pins it. Discarding it meant the one call that could reveal it told nobody.
                    response_model = payload.get("model")
                    if step.get("expect"):
                        message = (payload.get("choices") or [{}])[0].get("message", {})
                        try:
                            if step["expect"] == "tools":
                                calls = message["tool_calls"]
                                if not calls or calls[0]["function"]["name"] != "get_weather":
                                    raise ValueError("tool missing")
                                if not isinstance(json.loads(calls[0]["function"]["arguments"])["city"], str):
                                    raise ValueError("tool arguments invalid")
                            elif step["expect"] == "text":
                                if not isinstance(message.get("content"), str) or not message["content"].strip():
                                    raise ValueError("text output missing")
                            else:
                                if not isinstance(json.loads(message["content"])["answer"], str):
                                    raise ValueError("structured output invalid")
                        except (KeyError, IndexError, TypeError, ValueError):
                            return {"status": None, "usage": usage, "error": "contract_failed"}
        except urllib.error.HTTPError as exc:
            headers, status, usage = exc.headers, exc.code, None
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:  # timeout, reset, truncated body: cost unknown
            return {"status": None, "usage": None, "error": type(exc).__name__}
        cost = headers.get("x-litellm-response-cost")
        return {"status": status, "usage": usage, "header_cost": float(cost) if cost not in (None, "") else None,
                "response_model": response_model,
                "attempts": headers.get("x-gateway-attempts"), "model": headers.get("x-gateway-selected-model"),
                "requires_classifier": step["request"]["model"] == "auto",
                "classifier_complete": headers.get("x-gateway-classifier-complete") == "true"}


# ---------------------------------------------------------------- run and reconcile

def step_id(step):
    return step["name"] + ":" + hashlib.sha256(json.dumps(step["request"], sort_keys=True).encode()).hexdigest()[:12]


def settled_delta(gateway, before, expect_increase, settle, clock):
    """Native key spend added by the call, once it has been stable for `settle` seconds (> the gateway's flush)."""
    start = clock.now()
    last, since = None, start
    while clock.now() - start <= settle * 3:
        try:
            current = gateway.native_spend()
        except TRANSIENT:
            clock.sleep(min(5, settle / 3))
            continue
        if current < before:
            return None
        if current != last:
            last, since = current, clock.now()
        if clock.now() - since >= settle and (current > before or not expect_increase):
            return current - before
        clock.sleep(min(5, settle / 3))
    return None


def reconcile(gateway, outcome, before, settle, clock, free_first=False):
    """-> (state, actual nano-USD or None, note). Only HTTP 200 with usage and settled native spend proves a cost.

    Native omits the cost header when a call costs zero (and always on streams), so absence proves nothing. Zero is
    accepted without a spend increase only when the gateway says 0, or for a free-first alias answered on attempt 1
    (no earlier attempt, so no paid fallback was reached).
    """
    if outcome.get("status") != 200 or not outcome.get("usage"):
        return "unknown", None, f"no proof of cost (status={outcome.get('status')}, usage={'yes' if outcome.get('usage') else 'no'})"
    if outcome.get("requires_classifier") and not outcome.get("classifier_complete"):
        return "unknown", None, "classifier cost is unproven (cancelled, failed, or missing completion receipt)"
    if outcome.get("attempts") not in (None, "1", 1):
        return "unknown", None, "earlier generation attempt costs require provider billing evidence"
    header = outcome.get("header_cost")
    zero_ok = header == 0 or (free_first and str(outcome.get("attempts")) == "1")
    delta = settled_delta(gateway, before, not zero_ok, settle, clock)
    if delta is None:
        return "unknown", None, "native spend did not settle"
    # Native key spend also covers the classifier and any billed failed attempt; the header is only the final answer.
    return "done", max(nano(delta), nano(header or 0)), "native key spend delta"


def run_plan(ledger, config, steps, gateway, *, cap, settle, clock, out=print):
    if ledger.unresolved():
        out("REFUSED: unresolved calls keep their worst-case reservation. Reconcile them first (status, reconcile).")
        return EXIT["unresolved"]
    if any(r[5] is not None and r[5] > r[4] for r in ledger.rows()):
        out("REFUSED: an earlier call cost more than its reservation, so the worst-case model is wrong. Fix it first.")
        return EXIT["breach"]
    todo = [s for s in steps if not ledger.known(step_id(s))]
    need = sum(reservation(config, s["request"])["units"] for s in todo)  # ValueError here = unknown/expired price
    if ledger.total() + need > cap:
        out(f"REFUSED: remaining plan reserves {usd(need)} on top of {usd(ledger.total())} owed; cap is {usd(cap)}.")
        return EXIT["cap"]
    for step in todo:
        res = reservation(config, step["request"])  # recomputed per step: a price can expire mid-run
        before = gateway.native_spend()
        row = ledger.reserve(step_id(step), step["name"], res["units"], cap, res)  # durable BEFORE the send
        try:
            outcome = gateway.send(step)
            state, actual, note = reconcile(gateway, outcome, before, settle, clock, res["free_first"])
        except BaseException as exc:  # cancelled or interrupted: the provider may still have billed
            ledger.finish(row, "unknown", None, {**res, "error": type(exc).__name__})
            raise
        ledger.finish(row, state, actual, {**res, "note": note, "attempts_seen": outcome.get("attempts"),
                                           "selected_model": outcome.get("model"), "status": outcome.get("status"),
                                           "response_model": outcome.get("response_model"),
                                           "classifier_complete": outcome.get("classifier_complete")})
        out(f"{step['name']:<15} reserved {usd(res['units'])}  actual {usd(actual) if actual is not None else 'UNKNOWN (reservation kept)'}"
            f"  attempts {outcome.get('attempts')}  selected {outcome.get('model')}"
            + (f"  response_model {outcome['response_model']}" if outcome.get("response_model") else ""))
        if state != "done":
            out(f"HALTED at {step['name']}: {note}. Reservation stays counted until reconciled.")
            return EXIT["unresolved"]
        if actual > res["units"]:
            out(f"HALTED at {step['name']}: actual exceeded the reservation; the worst-case model is wrong.")
            return EXIT["breach"]
    return EXIT["ok"]


def report(ledger, cap, out=print):
    rows = ledger.rows()
    for _, idem, step, state, reserved, actual, _ in rows:
        out(f"  {step:<15} {state:<9} reserved {usd(reserved)}  actual {usd(actual) if actual is not None else '-'}"
            + ("" if state == "done" else f"  idem={idem}"))
    actual = sum(r[5] for r in rows if r[3] == "done")
    held = sum(r[4] for r in rows if r[3] != "done")
    out(f"reserved total {usd(sum(r[4] for r in rows))} | actual (reconciled) {usd(actual)} | "
        f"held by unresolved calls {usd(held)} | owed {usd(ledger.total())} | cap {usd(cap)} | remaining {usd(cap - ledger.total())}")


# ---------------------------------------------------------------- command line

def home():
    return Path(os.environ.get("PAID_RUNNER_HOME") or Path.home() / ".llm-gateway-paid-acceptance")


def select(names):
    available = PLAN + EXTRA_PLAN
    wanted = [n for n in names.split(",") if n]
    unknown = set(wanted) - {s["name"] for s in available}
    if unknown:
        raise RunnerError("usage", f"unknown step {sorted(unknown)}; available: {', '.join(s['name'] for s in available)}")
    return [s for s in available if s["name"] in wanted] if wanted else list(PLAN)


def preflight(args, out):
    """Everything that can block a run, without a network call or a ledger write."""
    import yaml
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    steps = select(args.steps)
    min_settle = int(config.get("general_settings", {}).get("proxy_batch_write_at", 10)) + 15
    try:
        reservations = {s["name"]: reservation(config, s["request"]) for s in steps}
        names = set().union(*(needed_credentials(config, s["request"]) for s in steps))
    except (ValueError, KeyError) as exc:
        raise RunnerError("price", f"price gate: {exc}") from None
    try:
        env = read_env_file(args.env_file)
    except OSError as exc:
        raise RunnerError("usage", f"cannot read --env-file: {exc.strerror}") from None
    values, creds = resolve_credentials(env, names)
    from gateway_routing import CLASSIFIER_MAX_OUTPUT_TOKENS
    out(f"classifier output ceiling in this build: {CLASSIFIER_MAX_OUTPUT_TOKENS} tokens (reservation still uses the provider maximum)")
    for name, state in creds.items():
        out(f"credential {name}: {state}")
    for s in steps:
        r = reservations[s["name"]]
        out(f"  {s['name']:<15} upstream attempts<={r['attempts']}  classifier {usd(r['classifier'])}  "
            f"generation {usd(r['generation'])}  reserve {usd(r['units'])}")
    out(f"plan reserves {usd(sum(r['units'] for r in reservations.values()))} if every call came back unknown; "
        f"peak single step {usd(max(r['units'] for r in reservations.values()))}; cap {usd(min(HARD_CAP, nano(args.cap_usd)))}")
    if "MISSING" in creds.values():
        raise RunnerError("usage", "credentials missing from the env file (names only are shown above)")
    return config, steps, values, min_settle


def parser():
    top = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = top.add_subparsers(dest="cmd", required=True)
    cmds = {name: sub.add_parser(name) for name in ("check", "run", "status", "reconcile", "env-exec")}
    for name in ("check", "run", "env-exec"):
        cmds[name].add_argument("--env-file", required=True, help="explicit credentials file, e.g. D:/LLM/LLM-Gateway/.env")
        cmds[name].add_argument("--config", default=str(ROOT / "src/config.yaml"))
        cmds[name].add_argument("--steps", default="", help="comma-separated subset of the plan")
        cmds[name].add_argument("--cap-usd", default="5", help="may only lower the hard 5 USD cap")
    for name in ("run", "status", "reconcile"):
        cmds[name].add_argument("--ledger", help="default: ~/.llm-gateway-paid-acceptance (override: $PAID_RUNNER_HOME)")
    cmds["run"].add_argument("--dry-run", action="store_true", help="full reservation/accounting against a mock transport")
    cmds["run"].add_argument("--gateway-url", help="guarded gateway carrying the real keys (never the production port)")
    cmds["run"].add_argument("--gateway-key-env", default="PAID_GATEWAY_KEY", help="env var holding the dedicated acceptance key")
    cmds["run"].add_argument("--allow-production-port", action="store_true")
    cmds["run"].add_argument("--settle-seconds", type=int)
    cmds["reconcile"].add_argument("--idem", required=True)
    cmds["reconcile"].add_argument("--actual-usd", required=True, help="cost proven from provider billing or native spend logs")
    cmds["reconcile"].add_argument("--evidence", required=True)
    cmds["env-exec"].add_argument("command", nargs=argparse.REMAINDER, help="-- <command> run with the mapped credentials in its env only")
    return top


def main(argv=None, transport=None):
    """transport is a test seam: any object with the MockGateway interface replaces the gateway (no real send)."""
    args, out = parser().parse_args(argv), print
    try:
        if args.cmd == "status":
            report(Ledger(args.ledger or home() / "ledger.sqlite3"), HARD_CAP, out)
            return EXIT["ok"]
        if args.cmd == "check":
            preflight(args, out)
            return EXIT["ok"]
        if args.cmd == "env-exec":
            _, _, values, _ = preflight(args, lambda *_: None)
            return subprocess.call([c for c in args.command if c != "--"], env={**os.environ, **values})
        dry = args.cmd == "run" and args.dry_run
        if args.cmd == "run" and not (dry or transport is not None) and args.ledger:
            raise RunnerError("usage", "a real run always uses the default ledger; another --ledger path would reset the cap")
        path = Path(args.ledger or home() / ("dry-run-ledger.sqlite3" if dry else "ledger.sqlite3"))
        if dry and path.resolve() == (home() / "ledger.sqlite3").resolve():
            raise RunnerError("usage", "a dry run must never write the real ledger")
        with single_instance(str(path) + ".lock"):
            ledger = Ledger(path)
            if args.cmd == "reconcile":
                row = next((r for r in ledger.unresolved() if r[1] == args.idem), None)
                if row is None:
                    raise RunnerError("usage", "no unresolved call with that idem; see status")
                ledger.finish(row[0], "done", nano(args.actual_usd), {"manual_reconcile": args.evidence})
                report(ledger, HARD_CAP, out)
                return EXIT["ok"]
            cap = min(HARD_CAP, nano(args.cap_usd))
            config, steps, _, min_settle = preflight(args, out)
            settle = args.settle_seconds or min_settle
            if settle < min_settle:
                raise RunnerError("usage", f"--settle-seconds must exceed the gateway spend flush; minimum {min_settle}")
            if dry or transport is not None:
                gateway, clock = transport or MockGateway(), FakeClock()
            else:
                key = os.environ.get(args.gateway_key_env)
                if not args.gateway_url or not key:
                    raise RunnerError("usage", f"real runs need --gateway-url and the key in ${args.gateway_key_env}")
                if urlparse(args.gateway_url).port == 4000 and not args.allow_production_port:
                    raise RunnerError("usage", "port 4000 is the production gateway; refusing without --allow-production-port")
                gateway, clock = HttpGateway(args.gateway_url, key), Clock
            budget = gateway.key_budget()
            if budget is None or nano(budget) > HARD_CAP:
                raise RunnerError("usage", "the acceptance key needs a native max_budget of at most 5 USD (second guard)")
            code = run_plan(ledger, config, steps, gateway, cap=cap, settle=settle, clock=clock, out=out)
            report(ledger, cap, out)
            return code
    except RunnerError as exc:
        print(f"{exc.kind.upper()}: {exc}", file=sys.stderr)
        return EXIT[exc.kind]
    except TRANSIENT as exc:
        print(f"GATEWAY: {type(exc).__name__}. A call that was in flight is recorded unknown and keeps its reservation "
              "(see status).", file=sys.stderr)
        return EXIT["gateway"]
    except ValueError as exc:  # unknown/expired price discovered before any reservation
        print(f"PRICE: {exc}", file=sys.stderr)
        return EXIT["price"]
    except KeyboardInterrupt:
        print("INTERRUPTED: the in-flight call is recorded as unknown cost; its reservation stays counted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
