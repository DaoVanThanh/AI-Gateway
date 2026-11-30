"""Mandatory native LiteLLM policy hooks, including internal guardrail-only calls."""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import time
from contextvars import ContextVar
from functools import wraps
from gateway_context import client_request_context
from pathlib import Path

import aiohttp
import litellm
import yaml
from fastapi import HTTPException
from litellm.constants import RETURN_RAW_MODEL_NAME_METADATA_KEY
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.base_llm.base_model_iterator import BaseModelResponseIterator
from provider_policy import validate_request
# Native config re-executes callback files; reuse the canonical telemetry SDK.
from gateway_telemetry import handler as telemetry_handler

# TEMP 2026-10-28 (owner: "gateway của microsoft tôi nghĩ off thử xem sao"): Presidio PII scan off to
# test whether it blocks RAG Deep screening output. Content filter stays on. Delete to restore.
PII_SCAN_OFF = True
# TEMP 2026-10-29 (owner: "Tắt hẳn tạm"): content filter off too. With Presidio and both categories off,
# RAG Deep screening output was still refused (content_blocked) by an unidentified secret-shape rule.
# Every caller loses the secret-pattern block while this is set. Delete to restore.
CONTENT_FILTER_OFF = True
STRICT_MAX_BYTES = 2 * 1024 * 1024
STRICT_TIMEOUT_SECONDS = 120
POLICY_VERSION = "mandatory-v2"
TEXT_CALLS = {"completion", "acompletion", "text_completion", "atext_completion", "aresponses", "responses", "anthropic_messages", "arerank", "rerank"}
EMBEDDING_CALLS = {"embedding", "aembedding"}
STRUCTURAL_KEYS = {"role", "type", "id", "index", "tool_call_id", "call_id", "name"}
PROVIDER_IDS = {"id", "call_id", "item_id", "tool_call_id"}
# A model signs its thinking, and the signature is base64 of encrypted bytes. The content filter's
# aws_secret_key pattern matches base64 by chance -- measured 28% at 150 characters and 98% at 1500 --
# so a real Sonnet reasoning answer was refused with content_blocked after the provider had billed it.
SIGNATURE_KEYS = {"signature", "thought_signature"}
# The labels the analyzer invents on random base64, which a real signature is; see carried_signature().
SOFT_ENTITIES = {"PERSON", "LOCATION", "NRP"}
PII_LABEL = re.compile(r"<([A-Z_]+)>")
GEMINI_PROVIDERS = {"gemini", "vertex_ai", "vertex_ai_beta"}
# The shapes a provider response's protocol keys and ids have; anything outside them is scanned as content. An id needs a
# letter: a bare number (phone, CCCD) is a value, not an id.
WIRE_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
OPAQUE_ID = re.compile(r"(?=.*[A-Za-z])[A-Za-z0-9_.:-]{1,128}")
# LiteLLM rewrites a Responses or container id as `<prefix>_` + base64 of
# "litellm:custom_llm_provider:...;model_id:...;<kind>_id:<original>" (responses/utils.py). That is about 200 characters
# of base64, which no scanner can read, so a hit on one is chance: it rejected about one strict /v1/responses stream in
# fifteen. Decode and require the payload LiteLLM itself builds, so a value merely SHAPED like base64 stays content: a
# padded card, IBAN or API key does not decode to that format.
ENCODED_ID_PAYLOAD = re.compile(r"litellm:custom_llm_provider:[^;]*;model_id:[^;]*;[a-z_]+_id:.+", re.S)


def opaque_blob(value):
    """Whether `value` is a long base64 blob rather than something a detector could read.

    What limits this is the key, not the value: it is reached only for the two signature keys of a protocol
    frame. Within those the shape is the whole test. Decoding is not a second gate, because nothing here scans
    decoded bytes, so a blob that decodes to text and one that decodes to bytes are the same gibberish to every
    detector; requiring base64 and 64 characters only keeps a short human value from passing as a blob."""
    if not 64 <= len(value) <= 8192:
        return False
    try:
        base64.b64decode(value, validate=True)
    except ValueError:
        return False
    return True


def litellm_wrapped_id(value):
    """Whether `value` is an id LiteLLM itself wrapped, which is opaque base64 rather than provider text."""
    prefix, _, body = value.partition("_")
    if not (prefix.isalpha() and prefix.islower() and 16 <= len(body) <= 2048):
        return False
    try:
        payload = base64.b64decode(body, validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        return False
    return bool(ENCODED_ID_PAYLOAD.fullmatch(payload))
UNINSPECTABLE_TYPES = {"image_url", "input_image", "input_audio", "audio", "file", "input_file", "image", "document", "video", "computer_screenshot", "item_reference"}
# While prefetch walks a value, scan_text only records the strings it is asked about.
scan_dry_run = ContextVar("gateway_scan_dry_run", default=None)


def trusted_policy(auth):
    if auth is None:
        raise HTTPException(403, "Authenticated policy context required")
    metadata = getattr(auth, "team_metadata", None) or {}
    policy = metadata.get("guardrail_policy", "standard")
    if policy not in {"standard", "strict"}:
        raise HTTPException(403, "Invalid trusted guardrail policy")
    return policy


def provider_streams(stream):
    """The LiteLLM stream wrappers behind `stream`, which record the finish reason the provider itself sent.

    CustomStreamWrapper appends finish_reason=stop to a stream whose provider ended without one, so the chunks of a cut-off
    answer look complete. The Router and the legacy-completions path hide that wrapper behind another wrapper or an async
    generator, so follow the links LiteLLM keeps plus generator frames. A generator frame is gone once it is exhausted:
    call this while the stream is still being read. ponytail: SDK internals pinned by the verified image digest; an SDK
    change that hides the wrapper makes strict streams fail closed (502), never pass. Gemini's parser and LiteLLM's generic
    iterator (OpenRouter) record, per choice, the finishes that arrived in a provider JSON chunk, because the wrapper's own
    flag cannot tell those from the finish LiteLLM invents.
    """
    found, todo, seen = [], [stream], set()
    while todo and len(seen) < 32:
        node = todo.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if (hasattr(node, "received_finish_reason") or hasattr(node, "_gateway_seen")
                or getattr(type(node), "_handle_string_chunk", None) is BaseModelResponseIterator._handle_string_chunk):
            found.append(node)
        todo += [getattr(node, link, None) for link in ("_source", "inner", "completion_stream")]
        frame = getattr(node, "ag_frame", None)
        if frame is not None:
            todo += [v for v in frame.f_locals.values() if hasattr(v, "__aiter__")]
    return found


def provider_finished(streams):
    """True only when the provider itself sent a finish reason for every choice of the stream.

    Gemini, and every iterator that inherits LiteLLM's generic `_handle_string_chunk` (OpenRouter; provider_streams returns
    it too, because the wrapper drops its link to it at the end of the stream), must carry the parser record installed
    below: the wrapper's own flag is never set for Gemini, and a bare `[DONE]` sets it for the generic iterator. Such a
    stream without the record is unproven, so is a stream with no wrapper found. Every other wrapper (the OpenAI SDK path of
    openai and nvidia_nim, Anthropic) is trusted on received_finish_reason, which LiteLLM sets only from a finish the
    provider sent. A new provider whose parser synthesizes a finish would need a record of its own.
    """
    recorded = [s for s in streams if hasattr(s, "_gateway_seen")]
    if recorded:
        return all(s._gateway_seen and s._gateway_seen == s._gateway_finished for s in recorded)
    if any(getattr(s, "custom_llm_provider", None) in GEMINI_PROVIDERS or hasattr(s, "_handle_string_chunk") for s in streams):
        return False
    return any(getattr(s, "received_finish_reason", None) or getattr(s, "intermittent_finish_reason", None) for s in streams)


def install_gemini_finish_guard():
    # LiteLLM 1.106 invents "stop" for Gemini content chunks without finishReason.
    # Correct only the streaming parser; keep native parsing, billing and transport.
    from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import ModelResponseIterator

    original = ModelResponseIterator.chunk_parser
    if getattr(original, "_gateway_finish_guard", False):
        return

    @wraps(original)
    def parse(self, chunk):
        result = original(self, chunk)
        if result is not None:
            if not hasattr(self, "_gateway_seen"):
                self._gateway_seen, self._gateway_finished = set(), set()
            candidates = chunk.get("candidates") or []
            seen = {c.get("index", 0) for c in candidates}
            finished = {c.get("index", 0) for c in candidates if c.get("finishReason")}
            for choice in result.choices:
                if choice.index not in seen:
                    # Not built from a candidate: a prompt-level block, whose content_filter verdict is final.
                    seen.add(choice.index)
                    finished.add(choice.index)
                elif choice.index not in finished:
                    choice.finish_reason = None
            self._gateway_seen |= seen
            self._gateway_finished |= finished
        return result

    parse._gateway_finish_guard = True
    ModelResponseIterator.chunk_parser = parse


def install_done_finish_guard():
    # LiteLLM 1.106 turns a bare `[DONE]` line into is_finished/finish_reason=stop (base_model_iterator.py), so a stream
    # cut off before its finish chunk looks complete. Record only the finishes that arrived in a JSON chunk; the chunks
    # themselves are untouched. ponytail: a parser that returns GenericStreamingChunk records nothing, so its strict
    # streams fail closed; the only configured provider on this iterator, openrouter, returns ModelResponseStream.
    original = BaseModelResponseIterator._handle_string_chunk
    if getattr(original, "_gateway_finish_guard", False):
        return

    @wraps(original)
    def handle(self, str_line):
        result = original(self, str_line)
        if not hasattr(self, "_gateway_seen"):
            self._gateway_seen, self._gateway_finished = set(), set()
        if "[DONE]" not in str_line:
            choices = getattr(result, "choices", None) or []
            self._gateway_seen.update(c.index for c in choices)
            self._gateway_finished.update(c.index for c in choices if c.finish_reason)
        return result

    handle._gateway_finish_guard = True
    BaseModelResponseIterator._handle_string_chunk = handle


# Judge aliases answer with the provider's model name so the RAG harness can record which model judged.
RAW_MODEL_ALIASES = {"judge.default", "judge.fable"}

class GatewayPolicyHook(CustomLogger):
    enforces_request_content = True

    def __init__(self):
        super().__init__()
        install_gemini_finish_guard()
        install_done_finish_guard()
        for model in ("claude-haiku-5-5", "anthropic/claude-haiku-5-5"):
            litellm.register_model(model_cost={model: {"supports_sampling_params": True}})
        self._scanners = None

    def scanners(self):
        if self._scanners is None:
            from litellm.proxy.guardrails.guardrail_hooks.presidio import _OPTIONAL_PresidioPIIMasking
            from litellm.proxy.guardrails.guardrail_hooks.litellm_content_filter.content_filter import ContentFilterGuardrail
            config_path = os.environ.get("CONFIG_FILE_PATH", str(Path(__file__).with_name("config.yaml")))
            config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
            specs = {g["guardrail_name"]: g["litellm_params"] for g in config["guardrails"]}
            def parameters(name):
                params = dict(specs[name])
                params.pop("guardrail")
                params["event_hook"] = params.pop("mode")
                return params
            pii = _OPTIONAL_PresidioPIIMasking(guardrail_name="mandatory-pii", **parameters("presidio-pii"))
            analyze = pii.analyze_text
            async def analyze_text(text, presidio_config, request_data):
                # Answers prefetch fetched for this text in one call. Detection decisions still all run in check_pii.
                answers = request_data.get("analysis", {})
                return answers[text] if text in answers else await analyze(text=text, presidio_config=presidio_config, request_data=request_data)
            pii.analyze_text = analyze_text
            self._scanners = (pii, ContentFilterGuardrail(guardrail_name="mandatory-content", **parameters("content-filter")))
        return self._scanners

    def scan_memo(self):
        # The answers for one client request: a string is analysed once however often the request, its attempts and its
        # response are scanned. ponytail: per request and never shared. A cross-request cache would need a per-tenant key
        # and an argument that hit timing reveals nothing; one request only ever sees its own tenant's content.
        context = client_request_context.get()
        return context.setdefault("scan_memo", {}) if context is not None else {}

    async def scan_text(self, text, *, reject_pii=False, secret_shapes=True):
        # secret_shapes=False drops the content filter's shape rules for this one string and keeps the analyzer.
        # Only carried_signature() passes it, and only for a value no shape rule can read. Such a string stays out
        # of the shared memo and out of the prefetch batch, so `text in memo` keeps meaning the filter cleared it.
        if not text:
            return text
        if scan_dry_run.get() is not None:
            if secret_shapes:
                scan_dry_run.get().append(text)
            return text
        try:
            pii, content = self.scanners()
            memo = self.scan_memo() if secret_shapes else {}
            if text not in memo:
                # Detector metadata stays private; no unmask maps or payload traces.
                if secret_shapes and not CONTENT_FILTER_OFF:
                    await content.apply_guardrail({"texts": [text]}, {}, "request")
                memo[text] = text if PII_SCAN_OFF else await pii.check_pii(text, output_parse_pii=False, presidio_config=None, request_data={})
            masked = memo[text]
            if reject_pii and masked != text:
                raise HTTPException(400, "PII is not permitted in cloud embeddings")
            return masked
        except HTTPException:
            self.record_guardrail_failure(400)
            raise HTTPException(400, "Content rejected by gateway policy") from None
        except Exception as exc:
            from litellm.proxy.guardrails.guardrail_hooks.presidio import BlockedPiiEntityError
            status = 400 if isinstance(exc, BlockedPiiEntityError) else 503
            self.record_guardrail_failure(status)
            raise HTTPException(status, "Content policy rejected request" if status == 400 else "Policy service unavailable") from None

    async def carried_signature(self, value):
        """A thinking signature: forwarded unread, but not unexamined.

        It is base64 of encrypted bytes, and neither reading can judge the value itself: the content filter's
        secret shapes match base64 by chance (63% of real signatures at 400 characters, 100% at 1500) and the
        analyzer names a PERSON, LOCATION or NRP in a quarter of random blobs (measured, 5 of 20 at both 400
        and 1200 characters). What base64 can still spell is a card or an id, because its alphabet holds every
        digit and `/`: `AAAA/4111111111111111/AAA...` is a valid blob with a readable card in it. So the
        analyzer still runs, the entities the policy blocks still raise, and a structured identifier it would
        have masked refuses the value instead -- a masked signature is not a signature. Only the soft labels
        are ignored, and the value is never altered: the next turn has to send it back byte for byte."""
        masked = await self.scan_text(value, secret_shapes=False)
        if masked != value and not set(PII_LABEL.findall(masked)) - set(PII_LABEL.findall(value)) <= SOFT_ENTITIES:
            self.record_guardrail_failure(400)
            raise HTTPException(400, "Content rejected by gateway policy")
        return value

    def record_guardrail_failure(self, status):
        from gateway_telemetry import handler
        handler.emit({"kind": "guardrail", "status": status, "outcome": "failure",
                      "reason": "content_blocked" if status == 400 else "scanner_unavailable"})

    async def prefetch(self, *values, **kwargs):
        """Ask the analyzer about every string scan_value(value, **kwargs) is about to scan in one call instead of one each.

        A dry run of the real walk collects the strings, so exactly the strings the real scan asks about are analysed. The
        analyzer's list form answers what one call per string would (verified on the staged analyzer) and the answers reach
        check_pii through analyze_text, so the score filter, block check and anonymizer decide as ever; the masked results
        fill the request's memo. This decides nothing and never raises: it stops at the first anomaly (a content-filter
        block, a blocked entity, an analyzer error) and leaves what it did not answer, oversized strings included, to the
        real scan, which analyses it alone and reports any error in its usual order. Content-filter blocks never reach the
        analyzer. ponytail: SDK internals are pinned by the verified image digest, so a change there only loses the speedup;
        the SDK's session lock keeps one analyzer request in flight per process, so more analyzer WORKERS alone do not help.
        """
        context = client_request_context.get()
        if context is None or PII_SCAN_OFF:
            return
        texts = []
        token = scan_dry_run.set(texts)
        try:
            for value in values:
                await self.scan_value(value, **kwargs)
        except Exception:
            return
        finally:
            scan_dry_run.reset(token)
        try:
            pii, content = self.scanners()
            memo, limit = self.scan_memo(), pii.presidio_analyze_chunk_size_bytes
            # The cache write and the response scan run concurrently: the second finds the first one's answers.
            async with context.setdefault("scan_lock", asyncio.Lock()):
                groups, size = [[]], 0
                for text in dict.fromkeys(texts):
                    width = len(json.dumps(text))
                    if not text.strip() or text in memo or width > limit:  # oversized: scan_text chunks it
                        continue
                    if size + width > limit:
                        groups.append([])
                        size = 0
                    groups[-1].append(text)
                    size += width
                for group in filter(None, groups):
                    await content.apply_guardrail({"texts": group}, {}, "request")
                    payload = pii._get_presidio_analyze_request_payload(text=group, presidio_config=None, request_data={})
                    timeout = aiohttp.ClientTimeout(total=pii.timeout) if isinstance(pii.timeout, (int, float)) else aiohttp.client.DEFAULT_TIMEOUT
                    async with pii._get_session_iterator() as session:
                        async with session.post(pii.presidio_analyzer_api_base + "analyze", json=payload,
                                                headers={"Accept": "application/json"}, timeout=timeout) as response:
                            results = await response.json() if response.status == 200 else None
                    if not (isinstance(results, list) and len(results) == len(group)
                            and all(isinstance(r, list) and all(isinstance(i, dict) for i in r) for r in results)):
                        return
                    for text, found in zip(group, results):
                        memo[text] = await pii.check_pii(text, output_parse_pii=False, presidio_config=None,
                                                         request_data={"analysis": {text: found}})
        except Exception:
            pass

    async def scan_value(self, value, *, reject_pii=False, key=None, protocol=True, outbound=False):
        # outbound: a provider response. Its protocol key names and provider-assigned ids are fixed by the wire format,
        # not content: the analyzer tags `logprobs`, `token` and 2-9% of real ids as PERSON. So a response key shaped like
        # a protocol key (WIRE_KEY) and an id shaped like an opaque id (OPAQUE_ID) skip the PII mask, nothing else: ids
        # still get the content filter and the BLOCK entities, any other key or id is scanned in full. Request keys and
        # ids, and the keys inside tool arguments, are chosen by the caller or the model and stay scanned. Token
        # probabilities cannot be masked, so they are not forwarded.
        if isinstance(value, str):
            if not value:
                return value
            if key == "arguments":
                try:
                    parsed = json.loads(value)
                except (ValueError, TypeError):
                    raise HTTPException(400, "Tool arguments must be inspectable JSON") from None
                return json.dumps(await self.scan_value(parsed, reject_pii=reject_pii, protocol=False), ensure_ascii=False)
            return await self.scan_text(value, reject_pii=reject_pii)
        if isinstance(value, list):
            return [await self.scan_value(v, reject_pii=reject_pii, protocol=protocol, outbound=outbound) for v in value]
        if isinstance(value, dict):
            if protocol and (value.get("type") in UNINSPECTABLE_TYPES or value.get("encrypted_content") or any(k in value for k in ("image_url", "file_id", "file_data", "audio"))):
                raise HTTPException(400, "Uninspectable content is not supported")
            result = {}
            for k, v in value.items():
                if not protocol or (outbound and key == "arguments"):
                    # Keep credential labels adjacent to their values for the
                    # native filter, even when JSON arguments are structured
                    # (or a provider sends the arguments as an object).
                    await self.scan_text(f"{k}={json.dumps(v)}", reject_pii=False)
                safe_key = k if protocol and (k == "json_schema" or outbound and WIRE_KEY.fullmatch(k)) else await self.scan_text(k, reject_pii=protocol or reject_pii)
                if protocol and k == "type" and v == "json_schema":
                    result[safe_key] = v  # Fixed wire enum; Presidio mislabels it as a person.
                elif protocol and k in SIGNATURE_KEYS and isinstance(v, str) and opaque_blob(v):
                    result[safe_key] = await self.carried_signature(v)  # Both directions: the next turn sends it back.
                elif protocol and outbound and k == "logprobs":
                    result[safe_key] = [] if isinstance(v, list) else None  # bytes and token keys are the text itself
                elif protocol and outbound and k in PROVIDER_IDS and isinstance(v, str) and litellm_wrapped_id(v):
                    result[safe_key] = v  # opaque to every scanner; the decode above is what vouches for it
                elif protocol and outbound and k in PROVIDER_IDS and isinstance(v, str):
                    await self.scan_text(v, reject_pii=False)
                    result[safe_key] = v if OPAQUE_ID.fullmatch(v) else await self.scan_text(v, reject_pii=True)
                elif protocol and k in STRUCTURAL_KEYS:
                    result[safe_key] = await self.scan_text(v, reject_pii=True) if isinstance(v, str) else v
                else:
                    # Inside tool arguments the values are model text, so the provider exemptions stop here; the
                    # credential scan above still sees the real `outbound`, and the string form already recurses
                    # with protocol=False.
                    result[safe_key] = await self.scan_value(v, reject_pii=reject_pii, key=k if protocol else None,
                        outbound=outbound and key != "arguments",
                        protocol=protocol and not (k == "input" and value.get("type") == "tool_use"))
            return result
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if outbound:
                # A provider number is a timestamp, index, count or score. Masking one replaces it with a string
                # and the event no longer validates: every 10-digit `created_at` reads as VN_MST, so every strict
                # /v1/responses stream failed. Tool arguments reach here as caller content, not outbound.
                return value
            masked = await self.scan_text(str(value), reject_pii=reject_pii)
            return value if masked == str(value) else masked
        if value is None or isinstance(value, bool):
            return value
        raise HTTPException(400, "Uninspectable content is not supported")

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        try:
            validate_request(data.get("model"), data)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        trusted_policy(user_api_key_dict)
        if call_type not in TEXT_CALLS | EMBEDDING_CALLS:
            raise HTTPException(400, "Endpoint cannot enforce content policy")
        identity = getattr(user_api_key_dict, "end_user_id", None) or getattr(user_api_key_dict, "user_id", None)
        if identity:
            data["user"] = identity
        else:
            data.pop("user", None)
        context = client_request_context.get()
        if context and context.get("routing"):
            data.update(num_retries=0, max_retries=0, disable_fallbacks=True)
            for bucket in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                spend = data.setdefault(bucket, {}).setdefault("spend_logs_metadata", {})
                spend["gateway_call_kind"] = "classifier" if context.get("classifier") else "generation"
                spend["gateway_route_reason"] = context["routing"].get("reason", {})
        if context:
            context.update(auth=user_api_key_dict, hook=self)
            for metadata_key in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                data.setdefault(metadata_key, {})["gateway_original_request_hash"] = context["original_request_hash"]
        if context and context.get("client_request_id"):
            # The caller's own id for this attempt, echoed into the row so a client holding a budget reservation can
            # reconcile a charge with the call it made. Validated as a UUID at the boundary; nothing else gets here.
            for metadata_key in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                data.setdefault(metadata_key, {}).setdefault("spend_logs_metadata", {})["client_request_id"] = context["client_request_id"]
        if context and context.get("user") is not None:
            salt = os.environ.get("LITELLM_SALT_KEY")
            if not salt:
                raise HTTPException(503, "Statistics identity configuration unavailable")
            scope = json.dumps([getattr(user_api_key_dict, "team_id", None),
                                getattr(user_api_key_dict, "api_key", None), context["user"]])
            label = hmac.new(salt.encode(), scope.encode(), hashlib.sha256).hexdigest()
            for metadata_key in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                data.setdefault(metadata_key, {}).setdefault("spend_logs_metadata", {}).update(
                    client_user_hash=label, policy_version=POLICY_VERSION)
        if call_type in EMBEDDING_CALLS:
            if data.get("model") != "embed.default":
                value = data.get("input")
                if not isinstance(value, str) and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                    raise HTTPException(400, "Cloud embedding input must be inspectable text")
                await self.prefetch(value)
                await self.scan_value(value, reject_pii=True)
            else:
                # Native 1.106 restamps response.model with the requested alias. The RAG project pins the deployment name
                # (ollama/bge-m3) from that field, as the 1.77.7 gateway returned it, and refuses to write vectors otherwise.
                for bucket in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                    data.setdefault(bucket, {})[RETURN_RAW_MODEL_NAME_METADATA_KEY] = True
        else:
            if data.get("model") in RAW_MODEL_ALIASES:
                # The RAG harness checks the judge is not a Claude model from response.model; the restamped alias
                # tells it nothing, so this alias, like embed.default, answers with the provider's model name.
                for bucket in {"metadata", "litellm_metadata"}.intersection(data) or {"metadata"}:
                    data.setdefault(bucket, {})[RETURN_RAW_MODEL_NAME_METADATA_KEY] = True
            if data.get("previous_response_id") or data.get("conversation") or data.get("background"):
                raise HTTPException(400, "Stored or background context is not supported")
            prompt = data.get("prompt")
            if prompt is not None and not isinstance(prompt, str) and not (isinstance(prompt, list) and all(isinstance(p, str) for p in prompt)):
                raise HTTPException(400, "Tokenized prompts cannot be inspected")
            for message in data.get("messages") or []:
                content = message.get("content") if isinstance(message, dict) else False
                if content is not None and not isinstance(content, (str, list)):
                    raise HTTPException(400, "Message content cannot be inspected")
                if isinstance(content, list) and any(not isinstance(c, dict) for c in content):
                    raise HTTPException(400, "Message content cannot be inspected")
            if any(tool.get("type", "function") != "function" for tool in data.get("tools") or []):
                raise HTTPException(400, "Hosted tool context cannot be inspected")
            # 0 asks for the sampled token's own probability on the legacy API: only null and false ask for none.
            if any(data.get(f) is not None and data.get(f) is not False for f in ("logprobs", "top_logprobs")):
                raise HTTPException(400, "Raw token probabilities cannot enforce output masking")
            fields = [f for f in ("messages", "input", "prompt", "instructions", "system", "tools", "functions", "response_format", "query", "documents",
                                  "text", "output_config", "stop", "suffix", "tool_choice", "function_call", "reasoning", "thinking", "rank_fields") if f in data]
            await self.prefetch(*[data[f] for f in fields])
            for field in fields:
                data[field] = await self.scan_value(data[field])
        from gateway_cache import prepare_cache, install_cache_adapter
        prepare_cache(context, user_api_key_dict, data, call_type)
        install_cache_adapter()
        return data

    async def async_filter_deployments(self, model, healthy_deployments, messages, request_kwargs=None, parent_otel_span=None):
        from gateway_routing import deployment_identity
        from provider_policy import incompatibility_reason
        context = client_request_context.get()
        if not context or not context.get("routing"):
            return healthy_deployments
        data = {**(request_kwargs or {}), "messages": messages or []}
        return [d for d in healthy_deployments
                if (context.get("classifier") or deployment_identity(d) not in context["routing"]["visited"])
                and not incompatibility_reason(d["litellm_params"]["model"], data)]

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        from provider_policy import resolved_pricing
        try:
            resolved_pricing(kwargs, kwargs.get("model_info"))
            validate_request(kwargs.get("model"), kwargs)
        except ValueError:
            raise HTTPException(503, "Resolved provider pricing unavailable") from None
        from gateway_routing import deployment_identity
        from gateway_cache import deployment_cache_scope, verify_local_revision
        context = client_request_context.get()
        deployment_cache_scope(context, kwargs)
        if kwargs.get("model") in {"ollama/bge-m3", "ollama/bge-m3:latest", "bge-m3", "bge-m3:latest"}:
            if not await verify_local_revision(kwargs.get("api_base")):
                kwargs["cache"] = {"no-cache": True, "no-store": True}
                if context:
                    context.pop("response_cache", None)
        if not context or not context.get("routing"):
            return kwargs
        context["native_attempt_data"] = kwargs
        # Native proxy prehook just scanned this specific attempt. Recheck the
        # selected model so a deployment default cannot evade provider admission.
        validate_request(context["attempt_group"], kwargs)
        if not context.get("classifier"):
            state = context["routing"]
            identity = deployment_identity(kwargs)
            # The Anthropic-to-Responses bridge enters this hook twice for one attempt, with the same litellm_call_id
            # (LiteLLM assigns it; clients cannot send one). Every attempt has its own context and call id, so only a
            # re-entry matches: another attempt on a visited deployment, or a fourth attempt, is still refused below.
            call_id = kwargs.get("litellm_call_id")
            if call_id and context.get("attempt") == (identity, call_id):
                return kwargs
            if state["attempts"] >= 3 or identity in state["visited"]:
                raise HTTPException(400, "Generation attempt limit reached")
            state["visited"].add(identity)
            state["attempts"] += 1
            context["attempt"] = (identity, call_id)
        return kwargs

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict, traceback_str=None):
        context = client_request_context.get()
        if context and context.get("routing"):
            context["failure"] = original_exception

    async def async_post_call_response_headers_hook(self, data, user_api_key_dict, response,
                                                   request_headers=None, litellm_call_info=None):
        context = client_request_context.get() or {}
        state = context.get("response_cache") or {}
        native_hit = (getattr(response, "_hidden_params", None) or {}).get("cache_hit") is True
        headers = {"x-gateway-cache": state.get("hit", "miss") if native_hit else "miss"}
        if native_hit:
            # The adapter permits only whole-batch embedding hits. Native spend
            # callbacks charge zero on full hits; preserve original usage tokens.
            headers["x-litellm-response-cost"] = "0"
        return headers

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        trusted_policy(user_api_key_dict)
        from litellm.types.utils import EmbeddingResponse
        if isinstance(response, EmbeddingResponse):
            return response
        if not isinstance(response, dict) and not hasattr(response, "model_dump"):
            raise HTTPException(502, "Uninspectable provider response")
        payload = dict(response) if isinstance(response, dict) else response.model_dump()
        if trusted_policy(user_api_key_dict) == "strict" and len(json.dumps(payload).encode()) > STRICT_MAX_BYTES:
            raise HTTPException(502, "Strict response exceeds buffer limit")
        fields = [f for f in ("choices", "output", "content", "results") if f in payload]
        await self.prefetch(*[payload[f] for f in fields], outbound=True)
        for field in fields:
            payload[field] = await self.scan_value(payload[field], outbound=True)
        if not fields:
            raise HTTPException(502, "Uninspectable provider response")
        if isinstance(response, dict):
            return payload
        safe = type(response)(**payload)
        if hasattr(response, "_hidden_params"):
            safe._hidden_params = dict(response._hidden_params)
        return safe

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        from litellm.types.utils import ModelResponseStream, TextCompletionResponse
        from litellm.llms.base_llm.base_model_iterator import convert_model_response_to_streaming
        strict = trusted_policy(user_api_key_dict) == "strict"
        try:
            if not strict:
                async for chunk in response:
                    yield chunk
                return
            chunks, size, streams = [], 0, None
            # Total deadline includes the upstream read and the final scans.
            context = client_request_context.get()
            elapsed = time.monotonic() - context["started"] if context else 0
            async with asyncio.timeout(max(0, STRICT_TIMEOUT_SECONDS - elapsed)):
                async for chunk in response:
                    if streams is None:
                        streams = provider_streams(response)
                    encoded = chunk if isinstance(chunk, bytes) else (
                        chunk.model_dump_json().encode() if hasattr(chunk, "model_dump_json") else json.dumps(chunk).encode())
                    size += len(encoded)
                    if size > STRICT_MAX_BYTES:
                        raise HTTPException(502, "Strict response exceeds buffer limit")
                    chunks.append(chunk)
                if not chunks:
                    raise HTTPException(502, "Empty strict stream")
                if all(isinstance(c, ModelResponseStream) for c in chunks):
                    choices = {choice.index for c in chunks for choice in c.choices}
                    finished = {choice.index for c in chunks for choice in c.choices if choice.finish_reason is not None}
                    if not choices or choices != finished or not provider_finished(streams):
                        raise HTTPException(502, "Incomplete strict stream")
                    complete = litellm.stream_chunk_builder(chunks, messages=request_data.get("messages"))
                    safe = await self.async_post_call_success_hook(request_data, user_api_key_dict, complete)
                    outgoing = [convert_model_response_to_streaming(safe)]
                elif all(isinstance(c, TextCompletionResponse) for c in chunks):
                    # Native text completions carry choices.text, not chat deltas.
                    # Preserve multiple choices rather than concatenating indexes.
                    grouped = {}
                    for chunk in chunks:
                        for choice in chunk.choices:
                            grouped.setdefault(choice.index, []).append(choice)
                    if (not grouped or any(not any(c.finish_reason for c in group) for group in grouped.values())
                            or not provider_finished(streams)):
                        raise HTTPException(502, "Incomplete strict stream")
                    payload = chunks[-1].model_dump()
                    payload["choices"] = [{**group[-1].model_dump(), "text": "".join(c.text or "" for c in group)}
                                          for group in grouped.values()]
                    complete = TextCompletionResponse(**payload)
                    outgoing = [await self.async_post_call_success_hook(request_data, user_api_key_dict, complete)]
                else:
                    outgoing = await self.scan_protocol_events(chunks)
            for chunk in outgoing:
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except HTTPException as exc:
            context = client_request_context.get() or {}
            if "boundary_outcome" in context:
                context["boundary_outcome"]["failure_status"] = exc.status_code
            raise
        except Exception:
            context = client_request_context.get() or {}
            if "boundary_outcome" in context:
                context["boundary_outcome"]["failure_status"] = 502
            raise HTTPException(502, "Upstream stream failed") from None
        finally:
            close = getattr(response, "aclose", None)
            if close is not None:
                await close()

    async def scan_protocol_events(self, chunks):
        """Buffer text/tool deltas by native Responses/Anthropic identity.

        Every event is scanned before replay. Fragmented arguments are parsed only
        after assembly; replacements live in the first delta, later deltas empty.
        Unknown or opaque protocols fail closed instead of native passthrough.
        """
        raw = all(isinstance(c, bytes) for c in chunks)
        if raw:
            wire = b"".join(chunks).decode("utf-8").replace("\r\n", "\n")
            events = []
            for frame in wire.split("\n\n"):
                data = "\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:"))
                if data and data != "[DONE]":
                    events.append(json.loads(data))
            constructors = [None] * len(events)
        else:
            if any(not isinstance(c, dict) and not hasattr(c, "model_dump") for c in chunks):
                raise HTTPException(502, "Uninspectable strict stream")
            events = [c.model_dump() if hasattr(c, "model_dump") else dict(c) for c in chunks]
            constructors = [type(c) if hasattr(c, "model_dump") else None for c in chunks]
        allowed = {"message_start", "message_delta", "message_stop", "content_block_start", "content_block_delta", "content_block_stop", "ping",
                   "response.created", "response.in_progress", "response.completed", "response.output_item.added", "response.output_item.done",
                   "response.content_part.added", "response.content_part.done", "response.output_text.delta", "response.output_text.done",
                   "response.function_call_arguments.delta", "response.function_call_arguments.done", "response.refusal.delta", "response.refusal.done",
                   "response.reasoning_summary_part.added", "response.reasoning_summary_part.done", "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"}
        if not events or not any(e.get("type") in {"message_stop", "response.completed"} for e in events):
            raise HTTPException(502, "Incomplete strict stream")
        groups = {}
        for event in events:
            kind = event.get("type")
            if kind not in allowed:
                raise HTTPException(502, "Uninspectable strict stream event")
            if kind == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "signature_delta":
                    continue  # Carries no text field. The per-event scan below forwards it under SIGNATURE_KEYS.
                field = {"text_delta": "text", "input_json_delta": "partial_json", "thinking_delta": "thinking"}.get(delta.get("type"))
                if field is None:
                    raise HTTPException(502, "Uninspectable strict stream delta")
                group = (event.get("index"), field)
                target, arguments = delta, field == "partial_json"
            elif kind.endswith(".delta"):
                field, target = "delta", event
                group = (kind, event.get("item_id"), event.get("output_index"), event.get("content_index"))
                arguments = kind == "response.function_call_arguments.delta"
            else:
                continue
            value = target.get(field)
            if not isinstance(value, str):
                raise HTTPException(502, "Uninspectable strict stream delta")
            groups.setdefault(group, []).append((target, field, value, arguments))
            target[field] = ""
        # Scan non-delta copies, including complete response/output_item events.
        await self.prefetch(*events, outbound=True)
        safe_events = [await self.scan_value(event, outbound=True) for event in events]
        for entries in groups.values():
            combined = "".join(entry[2] for entry in entries)
            safe = await self.scan_value(combined, key="arguments" if entries[0][3] else None)
            target, field, _, _ = entries[0]
            # Locate the corresponding sanitized event by identity in original.
            for original, sanitized in zip(events, safe_events):
                if target is original:
                    sanitized[field] = safe
                    break
                if target is original.get("delta"):
                    sanitized["delta"][field] = safe
                    break
        if raw:
            return [(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n").encode() for e in safe_events]
        return [constructor(**e) if constructor else e for constructor, e in zip(constructors, safe_events)]


proxy_handler_instance = GatewayPolicyHook()
