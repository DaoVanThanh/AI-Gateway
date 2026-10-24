"""Opt-in end-to-end endpoint/protocol matrix on the signed official image.

Why this file brings its own provider and gateway process
---------------------------------------------------------
The shared stage mock only speaks chat completions and embeddings, so it cannot
serve Responses, legacy completions or rerank, and it cannot return tool calls.
Nothing in this file edits the shared mock, the shared config or the shared stage
containers. Instead the fixture starts

* a deterministic provider on a loopback port of this host (so every assertion can
  look at exactly what the gateway sent upstream), and
* a disposable clone of the stage gateway container: same verified image digest,
  same mounted gateway source, same environment, same native Postgres/Redis/Presidio,
  and the stage config with only provider destinations and prices rewritten and two
  aliases added (`embed.cloud`, `rerank.default`).

Every request therefore passes the unchanged production code path: GatewayBoundary,
RoutedNativeApp replay, native auth/quota/budget, mandatory guardrails, spend rows.
Only fake keys are used, there is no paid provider, and the clone has no telemetry
exporter and no event-log volume, so it cannot pollute the stage observability.

Correlating a request with the provider calls it caused
-------------------------------------------------------
Never by text. Every request passes a mandatory Presidio scan that masks what it takes for a PERSON, and it takes a
random marker for one a few times in a hundred, whatever the alphabet (measured: 1 to 6 in 400 per shape), so the provider
receives text that no longer contains the marker. Looking a marker up in the provider's log then fails at random when the
test expects a call, and, worse, "the provider was not called" passes for the wrong reason when it expects none. A test
takes `provider.mark()` before the request and reads `provider.since(mark)` after it: a position in the log, which no scan
can rewrite. `tag()` is only a salt that keeps request texts unique. A cloud embeddings input must not carry one at all,
because there a masked marker is a 400 by design.

ACCEPTANCE_MASK_MARKERS=1 makes that failure certain instead of rare: the clone's analyzer answers PERSON for every `tag`
marker, so every test must still reach its verdict with every marker masked. The section "the negative assertions cannot
pass for the wrong reason" proves, per "was not called" assertion, that a refused request which still reached the
provider (its text masked) fails it.
"""
import asyncio
import copy
import hashlib
import json
import os
import random
import re
import select
import string
import socket
import subprocess
import threading
import time
import zlib
from pathlib import Path
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest
import yaml

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_ACCEPTANCE_TEST") != "1",
                                reason="Requires the isolated staging stack; opt in with STAGING_ACCEPTANCE_TEST=1")
REPO = Path(__file__).resolve().parents[1]
STAGE = "gateway-upgrade-stage-litellm-1"
CLONE = "gateway-upgrade-acceptance-endpoints"
ANALYZER = "gateway-upgrade-acceptance-analyzer"
MASK_MARKERS = os.environ.get("ACCEPTANCE_MASK_MARKERS") == "1"
MASTER = "sk-staging-local-only-do-not-use-in-production"
EMAIL = "test.user@example.com"
CARD = "4111111111111111"
SENTINELS = ["privacy-sentinel-private-prompt", "sk-private-credential"]
# `sonnet` is the declared fallback target for `worker`, and the gateway refuses a target the key may not
# call rather than substituting one, so a tenant that is meant to fail over has to be granted it.
TEAM_MODELS = ["worker", "gemini", "claude", "sonnet", "supervisor", "embed.default", "embed.cloud", "rerank.default"]
PRICE = {"input_cost_per_token": 1.0e-07, "output_cost_per_token": 5.0e-07}
USAGE_COST = 8 * PRICE["input_cost_per_token"] + 4 * PRICE["output_cost_per_token"]  # 8 in / 4 out tokens


# --------------------------------------------------------------------------- provider
def vector(text, index, dimensions):
    """Deterministic and input dependent: any rewrite of the text changes the vector."""
    seed = zlib.crc32(text.encode()) % 997
    return [((seed + index * 7 + j) % 101) / 100 for j in range(dimensions)]


def fragments(text):
    if "fixture-card" in text:
        return ["Card 41111111", "11111111 on file"]
    if "fixture-secret" in text:
        return ["Key sk-live1234567890", "abcdefghij ok"]
    if "fixture-pii" in text:
        return ["Contact test.user@exa", "mple.com today"]
    return ["Hello from ", "the staged mock."]


def tokens(text):
    """(prompt, completion) tokens reported by the provider; one expensive call exhausts a small key budget."""
    return (50000, 20000) if "fixture-expensive" in text else (8, 4)


def tool_arguments(text):
    value = {"contact": EMAIL} if "fixture-tool-pii" in text else {"city": "Hanoi", "unit": "celsius"}
    raw = json.dumps(value)
    return value, [raw[:12], raw[12:]]


class Provider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ProviderHandler)
        self.calls, self.lock = [], threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]

    def mark(self):
        """A position in the call log, taken just before the request under test."""
        with self.lock:
            return len(self.calls)

    def since(self, mark, until=None):
        """The calls that arrived after `mark` (and before the mark `until`). Position, not text: the guardrail may rewrite
        the text, so a marker in the prompt cannot say which calls a request caused, and not finding the marker in the log
        proves nothing about whether the provider was called."""
        with self.lock:
            return self.calls[mark:until]


class ProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Request bodies and credentials never belong in test output.

    def send_json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def start_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

    def event(self, name, value, named=True):
        head = f"event: {name}\n" if named else ""
        self.wfile.write(f"{head}data: {json.dumps(value)}\n\n".encode())
        self.wfile.flush()

    def hold(self, seconds):
        """Wait for the client; False means the gateway closed the upstream connection."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if select.select([self.connection], [], [], 0.05)[0]:
                try:
                    if self.connection.recv(1, socket.MSG_PEEK) == b"":
                        return False
                except OSError:
                    return False
        return True

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        text = json.dumps(body, ensure_ascii=False)
        call = {"path": self.path, "model": body.get("model"), "body": body, "text": text,
                "stream": bool(body.get("stream")), "outcome": "ok"}
        with self.server.lock:
            self.server.calls.append(call)
        try:
            self.route(body, text, call)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            call["outcome"] = "aborted"

    HOLD_SECONDS = 6

    def held(self, text, call, marker="fixture-hold"):
        if marker in text and not self.hold(self.HOLD_SECONDS):
            call["outcome"] = "aborted"
            return False
        return True

    def route(self, body, text, call):
        model = body.get("model")
        if "fixture-bad-request" in text:
            call["outcome"] = "bad_request"
            return self.send_json(400, {"error": {"type": "invalid_request_error",
                "message": "privacy-sentinel-private-prompt sk-private-credential rejected"}})
        if "fixture-fail-all" in text or ("fixture-fail-worker" in text and model == "staging-worker"):
            call["outcome"] = "unavailable"
            return self.send_json(503, {"error": {"type": "server_error",
                "message": "privacy-sentinel-private-prompt sk-private-credential unavailable"}})
        handler = {"/v1/chat/completions": self.chat, "/v1/completions": self.completions, "/v1/responses": self.respond,
                   "/v2/rerank": self.rerank, "/v1/embeddings": self.embeddings,
                   "/v1/messages": self.anthropic}.get(self.path)
        if handler is None:
            return self.send_json(404, {"error": {"message": "unknown fixture endpoint"}})
        handler(body, text, call)

    def usage(self, text):
        prompt, completion = tokens(text)
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}

    def chat(self, body, text, call):
        model = body["model"]
        tools = body.get("tools") if "fixture-tool" in text else None
        parts = fragments(text)
        base = {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion.chunk", "created": 1, "model": model}
        if tools:
            name = tools[0]["function"]["name"]
            _, pieces = tool_arguments(text)
            call_delta = [{"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": pieces[0]}}]
        if not body.get("stream"):
            if not self.held(text, call):
                return
            message = {"role": "assistant", "content": None if tools else "".join(parts)}
            if tools:
                message["tool_calls"] = [{"id": "call_1", "type": "function",
                                          "function": {"name": name, "arguments": "".join(pieces)}}]
            return self.send_json(200, {**base, "object": "chat.completion", "usage": self.usage(text), "choices": [
                {"index": 0, "finish_reason": "tool_calls" if tools else "stop", "message": message}]})
        self.start_sse()
        deltas = ([{"tool_calls": call_delta}, {"tool_calls": [{"index": 0, "function": {"arguments": pieces[1]}}]}]
                  if tools else [{"content": p} for p in parts])
        for number, delta in enumerate(deltas):
            self.event("chunk", {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}, named=False)
            if number == 0 and not self.held(text, call, "fixture-stream-hold"):
                return
        if "fixture-stream-truncate" in text:
            return
        self.event("chunk", {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tools else "stop"}]}, named=False)
        self.event("chunk", {**base, "choices": [], "usage": self.usage(text)}, named=False)
        self.wfile.write(b"data: [DONE]\n\n")

    def completions(self, body, text, call):
        parts = fragments(text)
        base = {"id": "cmpl-" + uuid4().hex, "object": "text_completion", "created": 1, "model": body["model"]}
        if not body.get("stream"):
            if not self.held(text, call):
                return
            return self.send_json(200, {**base, "usage": self.usage(text), "choices": [
                {"index": 0, "text": "".join(parts), "logprobs": None, "finish_reason": "stop"}]})
        self.start_sse()
        for number, part in enumerate(parts):
            self.event("chunk", {**base, "choices": [{"index": 0, "text": part, "logprobs": None, "finish_reason": None}]}, named=False)
            if number == 0 and not self.held(text, call, "fixture-stream-hold"):
                return
        if "fixture-stream-truncate" in text:
            return
        self.event("chunk", {**base, "choices": [{"index": 0, "text": "", "logprobs": None, "finish_reason": "stop"}],
                             "usage": self.usage(text)}, named=False)
        self.wfile.write(b"data: [DONE]\n\n")

    def respond(self, body, text, call):
        rid, model = "resp_" + uuid4().hex, body["model"]
        prompt, completion = tokens(text)
        usage = {"input_tokens": prompt, "output_tokens": completion, "total_tokens": prompt + completion,
                 "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
        tools = body.get("tools") if "fixture-tool" in text else None
        parts = fragments(text)
        if tools:
            arguments, pieces = tool_arguments(text)
            item = {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "call_1",
                    "name": tools[0]["name"], "arguments": "".join(pieces)}
        else:
            item = {"id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": "".join(parts), "annotations": [], "logprobs": []}]}
        def response(status, output):
            # A real epoch, not 1: a masked number becomes a string and the event stops validating.
            return {"id": rid, "object": "response", "created_at": 1782170892, "status": status, "model": model, "output": output,
                    "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "usage": usage if status == "completed" else None}
        if not body.get("stream"):
            if not self.held(text, call):
                return
            return self.send_json(200, response("completed", [item]))
        self.start_sse()
        sequence = iter(range(1000))
        def emit(kind, **fields):
            self.event(kind, {"type": kind, "sequence_number": next(sequence), **fields})
        emit("response.created", response=response("in_progress", []))
        emit("response.in_progress", response=response("in_progress", []))
        empty = {**item, "status": "in_progress", **({"arguments": ""} if tools else {"content": []})}
        emit("response.output_item.added", output_index=0, item=empty)
        if tools:
            for number, piece in enumerate(pieces):
                emit("response.function_call_arguments.delta", item_id="fc_1", output_index=0, delta=piece)
                if number == 0 and not self.held(text, call, "fixture-stream-hold"):
                    return
            if "fixture-stream-truncate" in text:
                return
            emit("response.function_call_arguments.done", item_id="fc_1", output_index=0, arguments="".join(pieces))
        else:
            emit("response.content_part.added", item_id="msg_1", output_index=0, content_index=0,
                 part={"type": "output_text", "text": "", "annotations": [], "logprobs": []})
            for number, part in enumerate(parts):
                emit("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta=part, logprobs=[])
                if number == 0 and not self.held(text, call, "fixture-stream-hold"):
                    return
            if "fixture-stream-truncate" in text:
                return
            emit("response.output_text.done", item_id="msg_1", output_index=0, content_index=0, text="".join(parts), logprobs=[])
            emit("response.content_part.done", item_id="msg_1", output_index=0, content_index=0, part=item["content"][0])
        emit("response.output_item.done", output_index=0, item=item)
        emit("response.completed", response=response("completed", [item]))

    def anthropic(self, body, text, call):
        """Native Anthropic wire format, served for the real `anthropic/` provider path."""
        model = body["model"]
        # Native spend rows are keyed by the provider response id, so it must be fresh per call. The ids have the real
        # Claude shape, which the Presidio analyzer tags as PERSON in a few percent of draws: a provider-assigned id must
        # never cause a rejection. The marker selects a pair it flags deterministically.
        fresh = lambda prefix: prefix + "".join(random.choices(string.ascii_letters + string.digits, k=22))
        mid, tool_id = ("msg_01bX9yH1AVCw16b6OVNSCjLc", "toolu_01VM8dpUSjZ4rV5XuR92LfV4") if "fixture-flagged-id" in text else (
            fresh("msg_01"), fresh("toolu_01"))
        tools = body.get("tools") if "fixture-tool" in text else None
        parts = fragments(text)
        if tools:
            arguments, pieces = tool_arguments(text)
            block = {"type": "tool_use", "id": tool_id, "name": tools[0]["name"], "input": arguments}
        else:
            block = {"type": "text", "text": "".join(parts)}
        reason = "tool_use" if tools else "end_turn"
        prompt, completion = tokens(text)
        message = {"id": mid, "type": "message", "role": "assistant", "model": model, "content": [block],
                   "stop_reason": reason, "stop_sequence": None, "usage": {"input_tokens": prompt, "output_tokens": completion}}
        if not body.get("stream"):
            if not self.held(text, call):
                return
            return self.send_json(200, message)
        self.start_sse()
        self.event("message_start", {"type": "message_start", "message": {**message, "content": [], "stop_reason": None,
                                                                          "usage": {"input_tokens": prompt, "output_tokens": 1}}})
        start = {"type": "tool_use", "id": tool_id, "name": block.get("name"), "input": {}} if tools else {"type": "text", "text": ""}
        self.event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": start})
        self.event("ping", {"type": "ping"})
        for number, piece in enumerate(pieces if tools else parts):
            delta = {"type": "input_json_delta", "partial_json": piece} if tools else {"type": "text_delta", "text": piece}
            self.event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta})
            if number == 0 and not self.held(text, call, "fixture-stream-hold"):
                return
        if "fixture-stream-truncate" in text:
            return
        self.event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self.event("message_delta", {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
                                     "usage": {"output_tokens": completion}})
        self.event("message_stop", {"type": "message_stop"})

    def rerank(self, body, text, call):
        if not self.held(text, call):
            return
        documents = [d if isinstance(d, str) else d.get("text", "") for d in body.get("documents", [])]
        flagged = any(marker in text for marker in ("fixture-pii", "fixture-card", "fixture-secret"))
        top = "".join(fragments(text)) if flagged else documents[-1]
        order = list(reversed(range(len(documents))))
        results = [{"index": index, "relevance_score": round(0.9 - 0.2 * rank, 3),
                    "document": {"text": top if rank == 0 else documents[index]}} for rank, index in enumerate(order)]
        self.send_json(200, {"id": "rerank-" + uuid4().hex, "results": results, "meta": {"billed_units": {"search_units": 1}}})

    def embeddings(self, body, text, call):
        if not self.held(text, call):
            return
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        dimensions = body.get("dimensions", 1536)
        count = 200000 if "fixture-expensive" in text else len(inputs)
        self.send_json(200, {"object": "list", "model": body["model"], "data": [
            {"object": "embedding", "index": i, "embedding": vector(value, i, dimensions)} for i, value in enumerate(inputs)],
            "usage": {"prompt_tokens": count, "total_tokens": count}})


# --------------------------------------------------------------------------- gateway clone
def docker(*args, check=True, env=None, timeout=120):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, env=env)
    if check:
        assert result.returncode == 0, f"docker {args[0]} failed: {result.stderr[-1500:]}"
    return result.stdout


# The stage analyzer, relayed unchanged, except that every `tag` marker is answered as a PERSON (what the real NER does a few
# times in a hundred). Runs on the stage's own image and network, so the clone's masking path is the real one.
ANALYZER_STUB = '''
import json, re, sys, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM, MARKER = sys.argv[1].rstrip("/"), re.compile(r"tag[0-9a-f]{32}")


def flag(text, found):
    spans = [m.span() for m in MARKER.finditer(text)]
    kept = [f for f in found if not any(f["start"] < end and start < f["end"] for start, end in spans)]
    return kept + [{"analysis_explanation": None, "entity_type": "PERSON", "score": 0.85, "start": s, "end": e} for s, e in spans]


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def relay(self, method):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        request = urllib.request.Request(UPSTREAM + self.path, data=raw or None, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                status, kind, body = response.status, response.headers["Content-Type"], response.read()
        except urllib.error.HTTPError as error:
            status, kind, body = error.code, error.headers["Content-Type"], error.read()
        if method == "POST" and self.path == "/analyze" and status == 200:
            text, found = json.loads(raw)["text"], json.loads(body)
            body = json.dumps([flag(t, f) for t, f in zip(text, found)] if isinstance(text, list) else flag(text, found)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind or "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = lambda self: self.relay("GET")
    do_POST = lambda self: self.relay("POST")


ThreadingHTTPServer(("0.0.0.0", 3000), Relay).serve_forever()
'''


def start_analyzer_stub(stage, upstream, network, directory):
    """ACCEPTANCE_MASK_MARKERS=1: returns the analyzer base URL the clone must use instead of the stage's."""
    script = directory / "analyzer_stub.py"
    script.write_text(ANALYZER_STUB, encoding="utf-8")
    docker("rm", "-f", ANALYZER, check=False)
    docker("run", "-d", "--name", ANALYZER, "--network", network, "--entrypoint", "python",
           "--mount", f"type=bind,source={script},target=/stub.py,readonly", stage["Config"]["Image"], "/stub.py", upstream)
    return f"http://{ANALYZER}:3000/"


def start_clone(provider, directory):
    stage = json.loads(docker("inspect", STAGE))[0]
    mounts = {m["Destination"]: m["Source"] for m in stage["Mounts"] if m["Type"] == "bind"}
    # Read the stage profile from the repo, not from the mount's Source: Docker Desktop reports that as
    # /run/desktop/mnt/host/... , a path only the VM can open.
    config = yaml.safe_load((REPO / "ops/staging/config.yaml").read_text(encoding="utf-8"))
    production = yaml.safe_load((REPO / "src/config.yaml").read_text(encoding="utf-8"))
    assert "auto" not in {d["model_name"] for d in config["model_list"]}, (
        "the stage config still defines the removed `auto` alias: take it out of ops/staging/config.yaml and recreate the stage gateway")
    base = f"http://host.docker.internal:{provider.port}"
    for deployment in config["model_list"]:
        params = deployment["litellm_params"]
        if params.get("api_base") == "http://mock-provider:8080/v1":
            params.update(api_base=base + "/v1")
            # Priced, so spend rows are measurable. Prices live in model_info, exactly as production prices its paid aliases:
            # LiteLLM 1.106.0 zeroes a deployment's later /v1/responses cost after a /v1/completions call when the price
            # is declared in litellm_params (pinned by test_responses_cost_survives_a_completions_call_on_the_same_deployment).
            for name in PRICE:
                params.pop(name, None)
            deployment["model_info"] = {**deployment.get("model_info", {}), **PRICE}
        if deployment["model_name"] == "claude":
            # The official alias shape: native Anthropic provider and production price table.
            info = next(m for m in production["model_list"] if m["model_name"] == "claude")["model_info"]
            deployment.update(litellm_params={"model": "anthropic/claude-haiku-5-5", "api_base": base,
                                              "api_key": "staging-fake-key"}, model_info=info)
    config["model_list"] += [
        {"model_name": "embed.cloud", "litellm_params": {"model": "openai/text-embedding-3-small", "api_base": base + "/v1",
                                                         "api_key": "staging-fake-key"}, "model_info": dict(PRICE)},
        {"model_name": "rerank.default", "litellm_params": {"model": "cohere/rerank-english-v3.0", "api_base": base,
                                                            "api_key": "staging-fake-key"}, "model_info": dict(PRICE)}]
    config["litellm_settings"]["cache_params"]["namespace"] = "acceptance.response_cache"
    for deployment in config["model_list"]:  # nothing may ever be addressed to a real provider
        params = deployment["litellm_params"]
        assert params["api_base"].startswith("http://host.docker.internal:")
    path = directory / "config.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    forwarded = dict(entry.split("=", 1) for entry in stage["Config"]["Env"])
    for name in ("OTEL_ENDPOINT", "GATEWAY_EVENT_LOG"):
        forwarded.pop(name, None)  # no telemetry exporter and no shared event-log volume
    networks = list(stage["NetworkSettings"]["Networks"])
    internal = {n: json.loads(docker("network", "inspect", n))[0]["Internal"] for n in networks}
    ordered = sorted(networks, key=lambda n: internal[n])  # publishing needs a non-internal primary network
    if MASK_MARKERS:  # the stage analyzer lives on the stage's own (internal) network, the last one
        forwarded["PRESIDIO_ANALYZER_API_BASE"] = start_analyzer_stub(stage, forwarded["PRESIDIO_ANALYZER_API_BASE"], ordered[-1], directory)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    docker("rm", "-f", CLONE, check=False)
    args = ["run", "-d", "--name", CLONE, "--entrypoint", "python", "--network", ordered[0], "-p", f"127.0.0.1:{port}:4000"]
    for host in ("api.anthropic.com", "generativelanguage.googleapis.com", "aiplatform.googleapis.com", "openrouter.ai",
                 "integrate.api.nvidia.com"):
        args += ["--add-host", host + ":127.0.0.1"]  # belt and braces: paid providers are unreachable from the clone
    candidate = os.environ.get("ACCEPTANCE_SRC")  # run the matrix against a candidate src/ tree instead of the stage's
    for destination, source in mounts.items():
        name = destination.rsplit("/", 1)[-1]
        if destination == "/gateway/config.yaml":
            source = path
        elif candidate and os.path.exists(os.path.join(candidate, name)):
            source = os.path.join(candidate, name)
        args += ["--mount", f"type=bind,source={source},target={destination},readonly"]
    for name in forwarded:
        args += ["-e", name]  # value comes from the child environment, never from argv
    docker(*args, stage["Config"]["Image"], *stage["Config"]["Cmd"], env={**os.environ, **forwarded})
    for network in ordered[1:]:
        docker("network", "connect", network, CLONE)
    url = f"http://127.0.0.1:{port}"
    for _ in range(180):
        try:
            if httpx.get(url + "/health/readiness", timeout=2).status_code == 200:
                return url
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError("Acceptance gateway never became ready: " + docker("logs", "--tail", "20", CLONE, check=False))


# --------------------------------------------------------------------------- client side
MASTER_HEADERS = {"Authorization": "Bearer " + MASTER}
WEATHER = {"city": "Hanoi", "unit": "celsius"}


class Gateway:
    def __init__(self, provider, url):
        self.provider, self.url = provider, url
        self.client = httpx.Client(base_url=url, timeout=120)

    def admin(self, path, body):
        response = self.client.post(path, json=body, headers=MASTER_HEADERS)
        assert response.status_code == 200, f"fixture admin request failed ({path}: {response.status_code})"
        return response.json()

    def sql(self, statement):
        return docker("exec", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging", "-d", "gateway", "-tAc", statement).strip()

    def spend_rows(self, key):
        query = """SELECT COALESCE(json_agg(json_build_object('call_type', call_type, 'spend', spend, 'tokens', total_tokens,
            'team', team_id, 'metadata', metadata, 'messages', messages, 'response', response) ORDER BY "startTime"), '[]')
            FROM "LiteLLM_SpendLogs" WHERE api_key='%s';""" % key.token
        return json.loads(self.sql(query))

    def key_spend(self, key):
        return float(self.sql("""SELECT spend FROM "LiteLLM_VerificationToken" WHERE token='%s'""" % key.token))

    def settled_rows(self, key, count, wait=40):
        """Native spend logs flush asynchronously; wait for `count` rows, then prove no extra row follows."""
        rows = []
        for _ in range(int(wait * 2)):
            rows = self.spend_rows(key)
            if len(rows) >= count:
                break
            time.sleep(.5)
        time.sleep(2)
        return self.spend_rows(key) if len(rows) >= count else rows


class Key:
    def __init__(self, value):
        self.value = value
        self.headers = {"Authorization": "Bearer " + value}
        self.token = hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def tenant(gw, policy="strict", models=None):
    """UUID-scoped team plus keys, always removed again (the revocation test removes its own key first)."""
    team = gw.admin("/team/new", {"team_alias": "acceptance-" + uuid4().hex[:10], "models": models or TEAM_MODELS,
                                  "metadata": {"guardrail_policy": policy, "cache_mode": "exact"}})["team_id"]
    keys = []

    def new_key(**limits):
        keys.append(Key(gw.admin("/key/generate", {"team_id": team, **limits})["key"]))
        return keys[-1]
    try:
        yield team, new_key
    finally:
        for key in keys:
            gw.client.post("/key/delete", json={"keys": [key.value]}, headers=MASTER_HEADERS)
        gw.client.post("/team/delete", json={"team_ids": [team]}, headers=MASTER_HEADERS)


def sse(raw):
    events = []
    for frame in raw.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].strip() for line in frame.splitlines() if line.startswith("data:"))
        if data and data != "[DONE]":
            events.append(json.loads(data))
    return events


class Endpoint:
    def __init__(self, name, path, model, upstream_path, body, text, stream_parts, tools=None, tool=None):
        self.name, self.path, self.model, self.upstream_path = name, path, model, upstream_path
        self.body, self.text, self.stream_parts, self.tools, self.tool = body, text, stream_parts, tools, tool

    def request(self, text, model=None, **extra):
        return {"model": model or self.model, **self.body(text), **extra}


def responses_stream(events):
    return ("".join(e["delta"] for e in events if e.get("type") == "response.output_text.delta"),
            "".join(e["delta"] for e in events if e.get("type") == "response.function_call_arguments.delta"),
            any(e.get("type") == "response.completed" for e in events))


def completions_stream(events):
    return ("".join(c.get("text") or "" for e in events for c in e.get("choices", [])), "",
            any(c.get("finish_reason") for e in events for c in e.get("choices", [])))


def messages_stream(events):
    deltas = [e["delta"] for e in events if e.get("type") == "content_block_delta"]
    return ("".join(d.get("text", "") for d in deltas), "".join(d.get("partial_json", "") for d in deltas),
            any(e.get("type") == "message_stop" for e in events))


MESSAGE_TOOLS = [{"name": "get_weather", "description": "Weather", "input_schema": {"type": "object", "properties": {}}}]
message_body = lambda text: {"max_tokens": 64, "messages": [{"role": "user", "content": text}]}
message_text = lambda j: "".join(b["text"] for b in j["content"] if b["type"] == "text")
message_tool = lambda j: next(b["input"] for b in j["content"] if b["type"] == "tool_use")
ENDPOINTS = {
    "responses": Endpoint("responses", "/v1/responses", "worker", "/v1/responses", lambda text: {"input": text},
        lambda j: "".join(p["text"] for i in j["output"] if i["type"] == "message" for p in i["content"]), responses_stream,
        [{"type": "function", "name": "get_weather", "description": "Weather", "parameters": {"type": "object", "properties": {}}}],
        lambda j: json.loads(next(i for i in j["output"] if i["type"] == "function_call")["arguments"])),
    "completions": Endpoint("completions", "/v1/completions", "worker", "/v1/completions", lambda text: {"prompt": text},
        lambda j: j["choices"][0]["text"], completions_stream),
    # The official claude alias is a native Anthropic deployment: one native hook pass per attempt.
    "messages": Endpoint("messages", "/v1/messages", "claude", "/v1/messages", message_body, message_text, messages_stream,
                         MESSAGE_TOOLS, message_tool),
    # worker has no native messages support: LiteLLM bridges it through its Responses path.
    "messages_bridge": Endpoint("messages_bridge", "/v1/messages", "worker", "/v1/responses", message_body, message_text,
                                messages_stream, MESSAGE_TOOLS, message_tool),
}
TOOLED = [name for name, endpoint in ENDPOINTS.items() if endpoint.tools]
NATIVE = ["responses", "completions", "messages"]

def tag():
    """Keeps request texts unique (the response cache keys on the original text). NEVER a way to find what the provider
    received: the scan masks it as a PERSON a few times in a hundred. Use provider.mark()/since()."""
    return "tag" + uuid4().hex


def only(calls):
    assert len(calls) == 1, f"expected exactly one upstream call, saw {[(c['path'], c['model'], c['outcome']) for c in calls]}"
    return calls[0]


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(.1)
    return condition()


def key_spend_is(gw, key, rows, wait=20):
    """Key spend is flushed by a separate native batch, so it may trail the spend rows briefly."""
    return wait_for(lambda: gw.key_spend(key) == pytest.approx(sum(row["spend"] for row in rows)), wait)


def row_facts(rows):
    """Non-sensitive facts only (no prompt, no response, no metadata) for assertion messages."""
    return [{k: row[k] for k in ("call_type", "spend", "tokens")} for row in rows]


@pytest.fixture(scope="module")
def gw(tmp_path_factory):
    provider = Provider()
    try:
        gateway = Gateway(provider, start_clone(provider, tmp_path_factory.mktemp("acceptance")))
        with tenant(gateway) as (_, new_key):  # first calls pay lazy Presidio/provider initialisation
            gateway.client.post("/v1/chat/completions", headers=new_key().headers, json={"model": "worker", "messages": [
                {"role": "user", "content": "warm up " + tag()}]})
        yield gateway
    finally:
        docker("rm", "-f", CLONE, check=False)
        if MASK_MARKERS:
            docker("rm", "-f", ANALYZER, check=False)
        provider.shutdown()


# --------------------------------------------------------------------------- the matrix
EMBED = Endpoint("embeddings", "/v1/embeddings", "embed.default", "/v1/embeddings",
                 lambda text: {"input": [text], "dimensions": 1024}, None, None)
RERANK = Endpoint("rerank", "/v1/rerank", "rerank.default", "/v2/rerank",
                  lambda text: {"query": text, "documents": ["alpha", "beta", "gamma"], "return_documents": True}, None, None)
def chat_stream(events):
    deltas = [c.get("delta", {}) for e in events for c in e.get("choices", [])]
    return ("".join(d.get("content") or "" for d in deltas), "",
            any(c.get("finish_reason") for e in events for c in e.get("choices", [])))


# Chat is outside the matrix; it only shows that LiteLLM's truncation repair is not specific to legacy completions.
CHAT = Endpoint("chat", "/v1/chat/completions", "worker", "/v1/chat/completions",
                lambda text: {"messages": [{"role": "user", "content": text}]}, None, chat_stream)
EVERY = {**ENDPOINTS, "embeddings": EMBED, "rerank": RERANK, "chat": CHAT}
PRIMARY = ["responses", "completions", "messages", "embeddings", "rerank"]
HOLD = ProviderHandler.HOLD_SECONDS


def post(gw, key, endpoint, text, **extra):
    return gw.client.post(endpoint.path, headers=key.headers, json=endpoint.request(text, **extra))


def stream(gw, key, endpoint, text, **extra):
    """(status, headers, seconds to first byte, seconds in total, body)"""
    started, first, raw = time.monotonic(), None, b""
    with gw.client.stream("POST", endpoint.path, headers=key.headers, json=endpoint.request(text, stream=True, **extra)) as r:
        for chunk in r.iter_bytes():
            first = first if first is not None else time.monotonic() - started
            raw += chunk
    return r.status_code, r.headers, first, time.monotonic() - started, raw.decode()


# ---- success, input masking and usage accounting --------------------------------------------------------------
@pytest.mark.parametrize("name", list(ENDPOINTS))
def test_success_masks_input_and_output_through_the_replay(gw, name):
    endpoint = ENDPOINTS[name]
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"write to {EMAIL} fixture-pii {tag()}")
    assert r.status_code == 200, r.text[:300]
    assert r.headers["x-gateway-selected-model"] == endpoint.model and r.headers["x-gateway-attempts"] == "1"
    assert "<EMAIL_ADDRESS>" in endpoint.text(r.json()) and "example.com" not in r.text
    upstream = gw.provider.since(mark)
    assert [(c["path"], c["outcome"]) for c in upstream] == [(endpoint.upstream_path, "ok")]
    assert EMAIL not in upstream[0]["text"] and "<EMAIL_ADDRESS>" in upstream[0]["text"], "input must be masked before the provider"


@pytest.mark.parametrize("name", list(ENDPOINTS))
def test_usage_is_accounted_once_per_call(gw, name):
    endpoint, t = ENDPOINTS[name], tag()
    with tenant(gw) as (team, new_key):
        key = new_key()
        mark = gw.provider.mark()
        for number in range(2):
            r = post(gw, key, endpoint, f"count {number} {t}", user="acceptance-caller")
            assert r.status_code == 200, r.text[:300]
        rows = gw.settled_rows(key, 2)
        assert len(rows) == len(gw.provider.since(mark)) == 2, "exactly one native spend row per upstream call"
        assert all(row["team"] == team and row["tokens"] == 12 for row in rows)
        assert all(row["spend"] == pytest.approx(USAGE_COST) for row in rows), row_facts(rows)
        assert key_spend_is(gw, key, rows), "native key spend equals the sum of its spend rows"
        # The prompt words are checked as well as the marker: a persisted prompt would hold the marker's masked form, not the marker.
        stored = json.dumps(rows)
        assert t not in stored and "count 0" not in stored and "count 1" not in stored and "acceptance-caller" not in stored, "no prompt or raw caller label persisted"
        labels = {row["metadata"]["spend_logs_metadata"]["client_user_hash"] for row in rows}
        assert len(labels) == 1 and len(labels.pop()) == 64, "scoped HMAC caller attribution survives non-chat endpoints"


@pytest.mark.parametrize("name,policy", [(n, p) for p in ("strict", "standard") for n in ENDPOINTS])
def test_streamed_calls_are_accounted_once(gw, name, policy):
    endpoint = ENDPOINTS[name]
    with tenant(gw, policy) as (team, new_key):
        key = new_key()
        mark = gw.provider.mark()
        status, _, _, _, raw = stream(gw, key, endpoint, f"stream usage {tag()}")
        assert status == 200 and endpoint.stream_parts(sse(raw))[2], raw[:300]
        upstream = len(gw.provider.since(mark))
        assert upstream == 1, "one streamed call is one upstream call (zero would also make the row count below vacuous)"
        rows = gw.settled_rows(key, upstream)
        assert len(rows) == upstream and all(r["team"] == team and r["tokens"] > 0 and r["spend"] > 0 for r in rows), row_facts(rows)
        assert key_spend_is(gw, key, rows), "native key spend equals the sum of its spend rows"


@pytest.mark.parametrize("marker", ["fixture-card", "fixture-secret"])
@pytest.mark.parametrize("name", list(ENDPOINTS))
def test_strict_policy_refuses_cards_and_credentials_in_provider_output(gw, name, marker):
    endpoint = ENDPOINTS[name]
    with tenant(gw, "strict") as (_, new_key):
        key = new_key()
        # Control: the same endpoint answers a benign call, so the refusals below come from the scan and not from a blanket rejection.
        assert post(gw, key, endpoint, f"benign {tag()}").status_code == 200, "control: a clean provider answer must pass"
        plain_mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"{marker} {tag()}")
        assert r.status_code == 400 and "41111111" not in r.text and "sk-live" not in r.text, r.text[:300]
        streamed_mark = gw.provider.mark()
        _, _, _, _, raw = stream(gw, key, endpoint, f"{marker} {tag()}")
        assert "41111111" not in raw and "sk-live" not in raw and "Card" not in raw
        assert not (endpoint.stream_parts(sse(raw))[2] if raw.startswith(("data:", "event:")) else False)
        streamed_end = gw.provider.mark()
    for answered in (gw.provider.since(plain_mark, streamed_mark), gw.provider.since(streamed_mark, streamed_end)):
        assert [c["path"] for c in answered] == [endpoint.upstream_path], "the provider did answer; only the gateway refused"


@pytest.mark.parametrize("name,kind", [("messages", "flagged-id")])
def test_provider_assigned_ids_never_cause_a_policy_rejection(gw, name, kind):
    endpoint = ENDPOINTS[name]
    with tenant(gw, "strict") as (_, new_key):
        key = new_key()
        r = post(gw, key, endpoint, f"fixture-tool fixture-flagged-id {tag()}", tools=endpoint.tools)
        assert r.status_code == 200 and endpoint.tool(r.json()) == WEATHER, "tool_use id is provider assigned, not user content"
        assert r.json()["content"][0]["id"] == "toolu_01VM8dpUSjZ4rV5XuR92LfV4"
        status, _, _, _, raw = stream(gw, key, endpoint, f"fixture-flagged-id {tag()}")
        assert status == 200 and endpoint.stream_parts(sse(raw))[2], "message_start id is provider assigned, not user content"


# ---- provider failures -------------------------------------------------------------------------------------------
FAILURES = {"fallback": ("fixture-fail-worker", 200), "exhausted": ("fixture-fail-all", 503), "rejected": ("fixture-bad-request", 400)}
WORKER = {"fallback": [("staging-worker", "unavailable"), ("staging-sonnet", "ok")],
          "exhausted": [("staging-worker", "unavailable"), ("staging-sonnet", "unavailable")],
          "rejected": [("staging-worker", "bad_request")]}
EXPLICIT = {"exhausted": [("claude-haiku-5-5", "unavailable")], "rejected": [("claude-haiku-5-5", "bad_request")]}


@pytest.mark.parametrize("name,kind", [(n, "fallback") for n in ENDPOINTS if n != "messages"]
                         + [(n, k) for n in ENDPOINTS for k in ("exhausted", "rejected")])
def test_provider_failures_use_finite_fallback_and_never_leak(gw, name, kind):
    endpoint = ENDPOINTS[name]
    marker, status = FAILURES[kind]
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"{marker} {tag()}")
    expected = (WORKER if endpoint.model == "worker" else EXPLICIT)[kind]
    assert [(c["model"], c["outcome"]) for c in gw.provider.since(mark)] == expected, "attempts, order and fallbacks"
    assert r.status_code == status, r.text[:300]
    assert not any(s in r.text for s in SENTINELS), "provider error text must never reach the client"
    if kind == "fallback":
        assert r.headers["x-gateway-selected-model"] == "sonnet" and r.headers["x-gateway-attempts"] == "2"


@pytest.mark.parametrize("name", ["responses", "completions"])
def test_fallback_never_widens_the_team_allowlist(gw, name):
    endpoint = ENDPOINTS[name]
    with tenant(gw, models=["worker"]) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"fixture-fail-worker {tag()}")
    assert r.status_code == 503
    assert [(c["model"], c["outcome"]) for c in gw.provider.since(mark)] == [("staging-worker", "unavailable")]


# ---- streaming and tool calls ------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", list(ENDPOINTS))
def test_strict_stream_scans_everything_before_the_first_byte(gw, name):
    endpoint, t = ENDPOINTS[name], tag()
    with tenant(gw, "strict") as (_, new_key):
        status, headers, first, total, raw = stream(gw, new_key(), endpoint, f"fixture-pii fixture-stream-hold {t}")
    text, _, finished = endpoint.stream_parts(sse(raw))
    assert status == 200 and finished, raw[:300]
    assert "<EMAIL_ADDRESS>" in text and "example.com" not in raw and "test.user" not in raw, "fragments are joined before the scan"
    assert first >= HOLD - 0.5 and total - first < 1.5, "nothing is emitted until the provider finished and the scan passed"
    assert headers["x-gateway-attempts"] == "1"


@pytest.mark.parametrize("name", list(ENDPOINTS))
def test_standard_stream_emits_after_input_scan_without_waiting(gw, name):
    endpoint, t = ENDPOINTS[name], tag()
    with tenant(gw, "standard") as (_, new_key):
        status, _, first, total, raw = stream(gw, new_key(), endpoint, f"fixture-stream-hold {t}")
    text, _, finished = endpoint.stream_parts(sse(raw))
    assert status == 200 and finished and text
    assert total - first >= HOLD - 2.5, "standard streams forward chunks while the provider is still generating"


@pytest.mark.parametrize("name", TOOLED)
def test_tool_calls_survive_the_scan_streaming_or_not(gw, name):
    endpoint = ENDPOINTS[name]
    with tenant(gw, "strict") as (_, new_key):
        key = new_key()
        r = post(gw, key, endpoint, f"fixture-tool {tag()}", tools=endpoint.tools)
        assert r.status_code == 200 and endpoint.tool(r.json()) == WEATHER, r.text[:300]
        r = post(gw, key, endpoint, f"fixture-tool fixture-tool-pii {tag()}", tools=endpoint.tools)
        assert r.status_code == 200 and endpoint.tool(r.json()) == {"contact": "<EMAIL_ADDRESS>"}, "arguments are scanned, still valid JSON"
        for text, expected in ((f"fixture-tool {tag()}", WEATHER), (f"fixture-tool fixture-tool-pii {tag()}", {"contact": "<EMAIL_ADDRESS>"})):
            status, _, _, _, raw = stream(gw, key, endpoint, text, tools=endpoint.tools)
            _, arguments, finished = endpoint.stream_parts(sse(raw))
            assert status == 200 and finished and json.loads(arguments) == expected and EMAIL not in raw


def reported_incomplete(status, raw):
    """True only when the client was told the answer is incomplete: HTTP 5xx, or a 200 stream whose own protocol carries an
    explicit failure event. A 400 does not count: it is a policy rejection, not a report that the answer was cut off."""
    events = sse(raw) if raw.startswith(("data:", "event:")) else []
    return status >= 500 or (status == 200 and any("failed" in str(e.get("type", "")) or "error" in e for e in events))


@pytest.mark.parametrize("name", ["responses", "messages", "messages_bridge", "chat", "completions"])
def test_truncated_streams_are_reported_incomplete_and_never_retried(gw, name):
    endpoint = EVERY[name]
    with tenant(gw, "strict") as (_, strict_key), tenant(gw, "standard") as (_, standard_key):
        strict_key, standard_key = strict_key(), standard_key()
        strict_mark = gw.provider.mark()
        strict_status, _, _, _, strict = stream(gw, strict_key, endpoint, f"fixture-pii fixture-stream-truncate {tag()}")
        standard_mark = gw.provider.mark()
        standard_status, _, _, _, standard = stream(gw, standard_key, endpoint, f"fixture-pii fixture-stream-truncate {tag()}")
        end = gw.provider.mark()
    finished = lambda raw: endpoint.stream_parts(sse(raw))[2] if raw.startswith(("data:", "event:")) else False
    assert not finished(strict) and reported_incomplete(strict_status, strict),         f"strict: a truncated provider stream must be reported as incomplete, not completed (status {strict_status})"
    assert "test.user" not in strict and "Contact" not in strict, "strict policy emits no partial content"
    assert [len(gw.provider.since(*window)) for window in ((strict_mark, standard_mark), (standard_mark, end))] == [1, 1], \
        "no replay once the provider started answering"
    # Standard policy forwards what the provider sent. Responses and Anthropic streams then end without their
    # terminal event; chat/completions streams cannot show it because LiteLLM itself appends finish_reason=stop.
    assert standard_status == 200, "standard policy forwards the truncated stream (control: it is not a gateway rejection)"
    assert name in ("completions", "chat") or not finished(standard)


# ---- cancellation through the native replay ----------------------------------------------------------------------
async def interrupted(gw, key, endpoint, text, stream_mode):
    """Start a held request, wait until the provider has it, probe the quota, then drop the client connection."""
    mark = gw.provider.mark()
    held = lambda: [c for c in gw.provider.since(mark) if text in c["text"]]  # `text` is a fixture word the scan leaves alone
    async with httpx.AsyncClient(base_url=gw.url, timeout=None) as client:
        received = []

        async def call():
            body = endpoint.request(f"{text} {tag()}", **({"stream": True} if stream_mode else {}))
            if stream_mode:
                async with client.stream("POST", endpoint.path, headers=key.headers, json=body) as response:
                    async for chunk in response.aiter_bytes():
                        received.append(chunk)
            else:
                received.append((await client.post(endpoint.path, headers=key.headers, json=body)).content)
        task = asyncio.create_task(call())
        for _ in range(300):
            await asyncio.sleep(.1)
            if held() or task.done():
                break
        assert held() and not task.done(), "the request must be in flight at the provider"
        extra = await client.post(endpoint.path, headers=key.headers, json=endpoint.request("extra " + tag()))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return received, held()[0], extra.status_code


CANCELLED = [(n, "plain") for n in PRIMARY] + [(n, "stream") for n in NATIVE]
HOLDS = {"plain": "fixture-hold", "stream": "fixture-stream-hold"}


@pytest.mark.parametrize("name,mode", CANCELLED)
def test_strict_cancellation_delivers_nothing_and_frees_quota_exactly_once(gw, name, mode):
    endpoint = EVERY[name]
    with tenant(gw, "strict") as (_, new_key):
        key = new_key(max_parallel_requests=1)
        for cycle in range(2):  # two cycles catch both a leaked slot and a double release
            received, call, extra = asyncio.run(interrupted(gw, key, endpoint, HOLDS[mode], mode == "stream"))
            assert received == [], "strict policy must not have emitted any content before the cancellation"
            assert extra == 429, f"cycle {cycle}: one in-flight request occupies exactly one slot"
            after = wait_for(lambda: post(gw, key, endpoint, "after " + tag()).status_code != 429, 15)
            assert after, f"cycle {cycle}: the quota slot must come back after the client disconnects"


@pytest.mark.parametrize("name,mode", CANCELLED)
def test_strict_cancellation_aborts_the_provider_call(gw, name, mode):
    endpoint = EVERY[name]
    with tenant(gw, "strict") as (_, new_key):
        _, call, _ = asyncio.run(interrupted(gw, new_key(max_parallel_requests=1), endpoint, HOLDS[mode], mode == "stream"))
        assert wait_for(lambda: call["outcome"] == "aborted", 4), "the upstream connection must be closed, not left generating"


@pytest.mark.parametrize("name", NATIVE)
def test_standard_stream_cancellation_aborts_the_provider_call(gw, name):
    with tenant(gw, "standard") as (_, new_key):
        _, call, _ = asyncio.run(interrupted(gw, new_key(max_parallel_requests=1), ENDPOINTS[name], "fixture-stream-hold", True))
        assert wait_for(lambda: call["outcome"] == "aborted", 4)


# ---- `auto` was removed by owner decision: a client that still sends it is refused, and nothing is called in its place --------
@pytest.mark.parametrize("name", [*PRIMARY, "chat"])
def test_removed_auto_alias_is_refused_with_a_4xx_before_any_upstream_call(gw, name):
    """The team allowlist (every real client has one) does not name `auto`, so native admission refuses it with 401/403 on
    every endpoint. Without a list the model is merely unknown and routing answers 400 (hermetic test in test_guardrails)."""
    endpoint = EVERY[name]
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"hello {tag()}", model="auto")
        assert r.status_code in (401, 403), r.text[:300]
        assert "x-gateway-selected-model" not in r.headers
        time.sleep(2)
        assert gw.provider.since(mark) == [], "the removed auto alias must not reach any provider"
        assert gw.spend_rows(key) == []


# ---- raw token probabilities cannot be masked, so they are refused before any upstream call ------------------------------
@pytest.mark.parametrize("extra", [{"logprobs": 0}, {"top_logprobs": 0}, {"logprobs": True}], ids=["logprobs-zero", "top-logprobs-zero", "logprobs-true"])
@pytest.mark.parametrize("name", ["chat", "completions", "responses"])
def test_token_probabilities_are_refused_before_any_upstream_call(gw, name, extra):
    """`0` still asks the legacy API for the sampled token's own probability and text, so a truthiness test let it through."""
    endpoint = EVERY[name]
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = post(gw, key, endpoint, f"hello {tag()}", **extra)
        assert r.status_code == 400, r.text[:300]
        time.sleep(1)
        assert gw.provider.since(mark) == [], "the provider must not be called"


# ---- tenant and quota invariants -------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", PRIMARY)
def test_revoked_key_is_refused(gw, name):
    endpoint = EVERY[name]
    with tenant(gw) as (_, new_key):
        key = new_key()
        live = gw.provider.mark()
        post(gw, key, endpoint, f"before {tag()}")
        assert wait_for(lambda: gw.provider.since(live)), "the live key must reach the provider"
        assert gw.client.post("/key/delete", json={"keys": [key.value]}, headers=MASTER_HEADERS).status_code == 200
        revoked = gw.provider.mark()
        r = post(gw, key, endpoint, f"after {tag()}")
        assert r.status_code in (401, 403), r.text[:300]
        assert gw.provider.since(revoked) == [], "a revoked key must not reach the provider"


FORBIDDEN = {"responses": "supervisor", "completions": "supervisor", "messages": "worker", "embeddings": "embed.cloud", "rerank": "worker"}


@pytest.mark.parametrize("name", PRIMARY)
def test_model_outside_the_team_allowlist_is_refused(gw, name):
    endpoint = EVERY[name]
    with tenant(gw, models=[endpoint.model]) as (_, new_key):
        key = new_key()
        own = gw.provider.mark()
        post(gw, key, endpoint, f"allowed {tag()}")
        assert wait_for(lambda: gw.provider.since(own)), "the team's own model must reach the provider"
        outside = gw.provider.mark()
        r = post(gw, key, endpoint, f"refused {tag()}", model=FORBIDDEN[name])
        assert r.status_code in (401, 403), r.text[:300]
        assert gw.provider.since(outside) == [], "a model outside the team allowlist must not reach the provider"


@pytest.mark.parametrize("name", ["responses", "completions", "messages", "embeddings"])
def test_exhausted_budget_is_refused(gw, name):
    endpoint = EVERY[name]
    limits = {"responses": {"max_output_tokens": 16}, "completions": {"max_tokens": 16}}.get(name, {})
    with tenant(gw) as (_, new_key):
        key = new_key(max_budget=0.01, budget_duration="1d")
        r = post(gw, key, endpoint, f"fixture-expensive {tag()}", **limits)
        assert r.status_code == 200, r.text[:300]
        attempts = []  # the log position before each attempt: only the last, refused one is held to "never reaches the provider"

        def refused_now():
            attempts.append(gw.provider.mark())
            status = post(gw, key, endpoint, f"again {len(attempts)} {tag()}", **limits).status_code
            return status if status != 200 else 0
        status = wait_for(refused_now, 30)
        assert status in (400, 402, 422, 429), "the spent budget must refuse the next call"
        assert gw.provider.since(attempts[-1]) == [], "the refused call never reaches the provider"


# ---- embeddings ------------------------------------------------------------------------------------------------------
def test_local_embeddings_keep_vectors_dimensions_and_content(gw):
    t = tag()
    texts = [f"alpha {EMAIL} {t}", f"beta {t}"]
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = gw.client.post("/v1/embeddings", headers=key.headers, json={"model": "embed.default", "input": texts, "dimensions": 1024})
        assert r.status_code == 200, r.text[:300]
        data = r.json()["data"]
        assert [d["index"] for d in data] == [0, 1] and r.json()["usage"]["prompt_tokens"] == 2
        assert [d["embedding"] for d in data] == [vector(text, i, 1024) for i, text in enumerate(texts)], "vectors and order untouched"
        call = only(gw.provider.since(mark))
        assert call["body"]["input"] == texts and call["body"]["dimensions"] == 1024, "local embedding content is never masked"
        single = tag()
        mark = gw.provider.mark()
        r = gw.client.post("/v1/embeddings", headers=key.headers, json={"model": "embed.default", "input": single})
        assert r.status_code == 200 and len(r.json()["data"][0]["embedding"]) == 1536, "no dimension is injected or altered"
        sent = only(gw.provider.since(mark))["body"]
        assert sent["input"] == single and "dimensions" not in sent


def test_cloud_embeddings_reject_pii_instead_of_rewriting_vectors(gw):
    # No tag in any input here: a cloud embeddings input the scan would change is rejected, so a marker it takes for a PERSON
    # (a few times in a hundred) would turn the clean control into a 400. The key is new, so the inputs differ anyway.
    with tenant(gw) as (_, new_key):
        key = new_key()
        def ask(value):
            return gw.client.post("/v1/embeddings", headers=key.headers, json={"model": "embed.cloud", "input": value, "dimensions": 256})
        r = ask("plain text")
        assert r.status_code == 200 and r.json()["data"][0]["embedding"] == vector("plain text", 0, 256)
        mark = gw.provider.mark()
        assert ask(f"mail {EMAIL}").status_code == 400
        assert ask(["fine", f"mail {EMAIL}"]).status_code == 400, "one PII element rejects the whole batch"
        assert ask([[1, 2, 3]]).status_code == 400, "tokenized input cannot be inspected"
        assert gw.provider.since(mark) == [], "rejected inputs never reach the provider"


def test_embedding_usage_is_accounted_and_failures_are_sanitized(gw):
    t = tag()
    with tenant(gw) as (team, new_key):
        key = new_key()
        r = gw.client.post("/v1/embeddings", headers=key.headers, json={"model": "embed.default", "input": [f"a {t}", f"b {t}", f"c {t}"], "dimensions": 1024})
        assert r.status_code == 200
        rows = gw.settled_rows(key, 1)
        assert len(rows) == 1 and rows[0]["team"] == team and rows[0]["tokens"] == 3
        assert rows[0]["spend"] == pytest.approx(3 * PRICE["input_cost_per_token"]) and key_spend_is(gw, key, rows)
        mark = gw.provider.mark()
        r = gw.client.post("/v1/embeddings", headers=key.headers, json={"model": "embed.default", "input": [f"fixture-fail-all {tag()}"]})
        assert 500 <= r.status_code < 600 and not any(s in r.text for s in SENTINELS)
        failed = gw.provider.since(mark)
        assert {c["outcome"] for c in failed} == {"unavailable"} and len(failed) <= 3, "embedding retries stay bounded (provider SDK default)"


# ---- rerank ------------------------------------------------------------------------------------------------------------
def test_rerank_keeps_the_provider_ranking_and_masks_documents_going_out(gw):
    with tenant(gw) as (_, new_key):
        key = new_key()
        mark = gw.provider.mark()
        r = gw.client.post("/v1/rerank", headers=key.headers, json={"model": "rerank.default", "query": f"find {tag()}",
                           "documents": ["alpha", f"beta {EMAIL}", "gamma"], "return_documents": True})
    assert r.status_code == 200, r.text[:300]
    results = r.json()["results"]
    assert [(x["index"], x["relevance_score"]) for x in results] == [(2, 0.9), (1, 0.7), (0, 0.5)]
    upstream = only(gw.provider.since(mark))
    assert upstream["path"] == "/v2/rerank" and EMAIL not in upstream["text"]


def test_rerank_output_boundary_masks_pii_and_blocks_cards_and_credentials(gw):
    with tenant(gw) as (_, new_key):
        key = new_key()
        ask = lambda marker: gw.client.post("/v1/rerank", headers=key.headers, json={"model": "rerank.default",
                                            "query": f"{marker} {tag()}", "documents": ["alpha", "beta"], "return_documents": True})
        masked = ask("fixture-pii")
        assert masked.status_code == 200 and "example.com" not in masked.text
        assert masked.json()["results"][0]["document"]["text"] == "Contact <EMAIL_ADDRESS> today"
        blocked = ask("fixture-card")
        assert blocked.status_code == 400 and CARD not in blocked.text and "Card" not in blocked.text
        secret = ask("fixture-secret")
        assert secret.status_code == 400 and "sk-live" not in secret.text, "credentials in provider output are blocked"


def test_rerank_input_guard_provider_failure_and_usage(gw):
    with tenant(gw) as (team, new_key):
        key = new_key()
        ask = lambda text: gw.client.post("/v1/rerank", headers=key.headers, json={"model": "rerank.default", "query": text, "documents": ["alpha", "beta"]})
        mark = gw.provider.mark()
        assert ask(f"my card is {CARD} {tag()}").status_code == 400
        assert gw.provider.since(mark) == [], "a blocked card never reaches the provider"
        r = ask(f"fixture-fail-all {tag()}")
        assert 500 <= r.status_code < 600 and not any(s in r.text for s in SENTINELS)
        assert ask(f"count {tag()}").status_code == 200
        rows = gw.settled_rows(key, 1)
        assert len(rows) == 1 and rows[0]["team"] == team and rows[0]["call_type"] == "arerank"


# ---- the negative assertions cannot pass for the wrong reason ---------------------------------------------------------------
def leaking(gw):
    """The gateway as it would be if it refused a client and still forwarded the request upstream: behind every 4xx the
    provider receives a call whose text is already masked, which is all a masked marker leaves of a request. A test that
    looks the call up by its marker is blind to it and passes; a test that looks at the log position must fail."""
    real, leaky = gw.client, copy.copy(gw)

    class Client:
        def post(self, *args, **kwargs):
            response = real.post(*args, **kwargs)
            if 400 <= response.status_code < 500:
                httpx.post(f"http://127.0.0.1:{gw.provider.port}/v1/leaked", json={"input": "<PERSON>"})
            return response

        def __getattr__(self, name):
            return getattr(real, name)
    leaky.client = Client()
    return leaky


# (the test, its arguments, the message of the assertion that must catch the leak): one case per "was not called" assertion
NEGATIVE = [
    (test_removed_auto_alias_is_refused_with_a_4xx_before_any_upstream_call, ("responses",), "the removed auto alias must not reach any provider"),
    (test_token_probabilities_are_refused_before_any_upstream_call, ("completions", {"logprobs": 0}), "the provider must not be called"),
    (test_revoked_key_is_refused, ("responses",), "a revoked key must not reach the provider"),
    (test_model_outside_the_team_allowlist_is_refused, ("responses",), "a model outside the team allowlist must not reach the provider"),
    (test_exhausted_budget_is_refused, ("responses",), "the refused call never reaches the provider"),
    (test_cloud_embeddings_reject_pii_instead_of_rewriting_vectors, (), "rejected inputs never reach the provider"),
    (test_rerank_input_guard_provider_failure_and_usage, (), "a blocked card never reaches the provider"),
]


@pytest.mark.parametrize("case", NEGATIVE, ids=lambda case: case[0].__name__)
def test_a_refused_request_that_still_reached_the_provider_fails_its_test(gw, case):
    test, args, message = case
    with pytest.raises(AssertionError, match=re.escape(message)):
        test(leaking(gw), *args)


# ---- native pricing note ------------------------------------------------------------------------------------------------
# Native LiteLLM only, no gateway code: it explains why the clone prices its deployments in model_info.
@pytest.mark.parametrize("placement", [
    "model_info",
    pytest.param("litellm_params", marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "NATIVE LiteLLM 1.106.0, not gateway code and not fixed here: a /v1/completions call re-registers the deployment price "
        "without its rates, so every later /v1/responses call on that deployment is billed 0 (LiteLLM logs 'pricing entry "
        "declares non-zero rates ... $0'). Production is not exposed: it prices its paid aliases (claude, gemini) in model_info, "
        "where the [model_info] case passes, and every other alias costs 0. The pin turns red if LiteLLM fixes it.")))])
def test_responses_cost_survives_a_completions_call_on_the_same_deployment(placement):
    import litellm
    from litellm import Router
    provider, callbacks = Provider(), list(litellm.callbacks)  # a native Router appends global callbacks; restore them
    try:
        params = {"model": "openai/staging-worker", "api_base": f"http://127.0.0.1:{provider.port}/v1", "api_key": "staging-fake-key"}
        info = {"id": "price-" + placement}
        (params if placement == "litellm_params" else info).update(PRICE)
        router = Router(model_list=[{"model_name": "worker", "litellm_params": params, "model_info": info}], num_retries=0)

        async def billed():
            costs = []
            for call, field in ((router.aresponses, "input"), (router.atext_completion, "prompt"), (router.aresponses, "input")):
                costs.append((await call(model="worker", **{field: "price probe " + tag()}))._hidden_params.get("response_cost"))
            return costs
        assert asyncio.run(billed()) == [pytest.approx(USAGE_COST)] * 3, "responses, completions, responses are all billed"
    finally:
        litellm.callbacks = callbacks
        provider.shutdown()
