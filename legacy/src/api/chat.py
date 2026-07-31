"""POST /v1/chat/completions — resolve alias, cache, run chain, stream, log."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..cache.response_cache import build_cache_key, cached_response_to_stream_chunks
from ..core.errors import AllProvidersFailed, openai_error
from ..core.schemas import ChatCompletionRequest
from ..routing.resolver import resolve_alias
from .deps import verify_master_key

logger = logging.getLogger("llm_gateway.api")
router = APIRouter()


def _compute_cost(config, provider, model, prompt_tokens, completion_tokens):
    if provider is None or model is None:
        return None
    pc = config.providers.get(provider)
    if not pc:
        return None
    pricing = pc.models.get(model)
    if pricing is None:
        return None
    pt = prompt_tokens or 0
    ct = completion_tokens or 0
    return round((pt * pricing.input_per_1m + ct * pricing.output_per_1m) / 1_000_000, 6)


def _usage_fields(usage):
    if not usage:
        return None, None, None
    return usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("total_tokens")


def _log(metrics, **row):
    metrics.log(row)


def _sse(chunk: dict) -> str:
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, body: ChatCompletionRequest, _: bool = Depends(verify_master_key)):
    app = request.app
    config = app.state.config
    engine = app.state.fallback_engine
    cache = app.state.cache
    metrics = app.state.metrics

    req = body.model_dump(exclude_none=True)
    request_id = "gw-" + uuid.uuid4().hex[:16]
    started = time.monotonic()

    attribution = {
        "user_id": request.headers.get("X-User-Id") or req.get("user"),
        "thread_id": request.headers.get("X-Thread-Id"),
        "app_name": request.headers.get("X-App-Name"),
    }

    try:
        resolved = resolve_alias(config, req)
    except KeyError:
        return JSONResponse(
            status_code=404,
            content=openai_error(f"unknown model alias {req.get('model')!r}", err_type="invalid_request_error", code="model_not_found"),
        )

    messages = req.get("messages", [])
    req_chars = sum(len(str(m.get("content", ""))) for m in messages)
    include_usage = bool((req.get("stream_options") or {}).get("include_usage"))

    temp = resolved.params.get("temperature")
    cache_eligible = (
        resolved.cache_enabled
        and cache.enabled
        and (not config.cache.only_when_temperature_zero or temp in (0, 0.0))
    )
    cache_key = build_cache_key(resolved.alias, messages, resolved.params, config.version) if cache_eligible else None

    provider_payload = {"messages": messages, **resolved.params}

    if cache_key:
        hit = await cache.get(cache_key)
        if hit is not None:
            return _cache_hit_response(hit, resolved, include_usage, request_id, metrics, attribution, req_chars, started)

    if resolved.stream:
        return await _stream_response(engine, resolved, provider_payload, cache, cache_key, include_usage, request_id, metrics, attribution, req_chars, started, config)
    return await _nonstream_response(engine, resolved, provider_payload, cache, cache_key, include_usage, request_id, metrics, attribution, req_chars, started, config)


def _cache_hit_response(hit, resolved, include_usage, request_id, metrics, attribution, req_chars, started):
    latency = int((time.monotonic() - started) * 1000)
    pt, ct, tt = _usage_fields(hit.get("usage"))
    resp = dict(hit)
    resp["model"] = resolved.alias
    resp_chars = len(str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content", "")))
    _log(
        metrics,
        request_id=request_id, alias=resolved.alias, provider=None, model=None,
        status="ok", http_status=None, error_code=None, stream=bool(resolved.stream),
        cache_hit=True, fallback_used=False, attempts=0, retries=0,
        latency_ms=latency, ttft_ms=None, prompt_tokens=pt, completion_tokens=ct, total_tokens=tt,
        cost_usd=0.0, user_id=attribution["user_id"], thread_id=attribution["thread_id"], app_name=attribution["app_name"],
        request_chars=req_chars, response_chars=resp_chars, extra={"cache": "hit"},
    )
    headers = {
        "X-LLM-Cache": "hit", "X-LLM-Request-Id": request_id, "X-LLM-Fallback": "0",
        "X-LLM-Provider": "cache", "X-LLM-Model": "",
    }
    if resolved.stream:
        chunks = cached_response_to_stream_chunks(hit, resolved.alias, include_usage)

        async def gen():
            for c in chunks:
                yield _sse(c)
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)
    return JSONResponse(content=resp, headers=headers)


async def _nonstream_response(engine, resolved, provider_payload, cache, cache_key, include_usage, request_id, metrics, attribution, req_chars, started, config):
    try:
        resp, meta = await engine.execute(resolved.alias, resolved.chain, provider_payload)
    except AllProvidersFailed as e:
        latency = int((time.monotonic() - started) * 1000)
        _log(
            metrics, request_id=request_id, alias=resolved.alias, provider=None, model=None,
            status="error", http_status=None, error_code="all_providers_failed", stream=False,
            cache_hit=False, fallback_used=True, attempts=0, retries=0, latency_ms=latency, ttft_ms=None,
            prompt_tokens=None, completion_tokens=None, total_tokens=None, cost_usd=None,
            user_id=attribution["user_id"], thread_id=attribution["thread_id"], app_name=attribution["app_name"],
            request_chars=req_chars, response_chars=None, extra={"trace": e.trace},
        )
        return JSONResponse(status_code=502, content=openai_error(str(e), err_type="upstream_error", code="all_providers_failed", details=e.trace))

    latency = int((time.monotonic() - started) * 1000)
    usage = resp.get("usage")
    pt, ct, tt = _usage_fields(usage)
    cost = _compute_cost(config, meta.provider, meta.model, pt, ct)
    resp["model"] = resolved.alias
    content = str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content", ""))

    if cache_key:
        asyncio.create_task(cache.put(cache_key, resp, ttl=resolved.cache_ttl))

    _log(
        metrics, request_id=request_id, alias=resolved.alias, provider=meta.provider, model=meta.model,
        status="ok", http_status=meta.http_status, error_code=None, stream=False,
        cache_hit=False, fallback_used=meta.fallback_used, attempts=meta.attempts, retries=meta.retries,
        latency_ms=latency, ttft_ms=None, prompt_tokens=pt, completion_tokens=ct, total_tokens=tt, cost_usd=cost,
        user_id=attribution["user_id"], thread_id=attribution["thread_id"], app_name=attribution["app_name"],
        request_chars=req_chars, response_chars=len(content), extra={"trace": meta.trace, "usage_missing": usage is None},
    )
    headers = {
        "X-LLM-Provider": meta.provider or "", "X-LLM-Model": meta.model or "", "X-LLM-Request-Id": request_id,
        "X-LLM-Cache": "miss" if cache_key else "bypass", "X-LLM-Fallback": "1" if meta.fallback_used else "0",
    }
    return JSONResponse(content=resp, headers=headers)


async def _stream_response(engine, resolved, provider_payload, cache, cache_key, include_usage, request_id, metrics, attribution, req_chars, started, config):
    try:
        gen, meta = await engine.execute_stream(resolved.alias, resolved.chain, provider_payload)
    except AllProvidersFailed as e:
        latency = int((time.monotonic() - started) * 1000)
        _log(
            metrics, request_id=request_id, alias=resolved.alias, provider=None, model=None,
            status="error", http_status=None, error_code="all_providers_failed", stream=True,
            cache_hit=False, fallback_used=True, attempts=0, retries=0, latency_ms=latency, ttft_ms=None,
            prompt_tokens=None, completion_tokens=None, total_tokens=None, cost_usd=None,
            user_id=attribution["user_id"], thread_id=attribution["thread_id"], app_name=attribution["app_name"],
            request_chars=req_chars, response_chars=None, extra={"trace": e.trace},
        )
        return JSONResponse(status_code=502, content=openai_error(str(e), err_type="upstream_error", code="all_providers_failed", details=e.trace))

    headers = {
        "X-LLM-Provider": meta.provider or "", "X-LLM-Model": meta.model or "", "X-LLM-Request-Id": request_id,
        "X-LLM-Cache": "miss" if cache_key else "bypass", "X-LLM-Fallback": "1" if meta.fallback_used else "0",
    }

    async def event_stream():
        captured_usage = None
        parts: list = []
        status = "ok"
        try:
            async for chunk in gen:
                if chunk.get("__stream_error__"):
                    status = "stream_aborted"
                    yield _sse(openai_error(chunk.get("message", "stream aborted"), err_type="upstream_error", code="stream_aborted"))
                    break
                if chunk.get("usage"):
                    captured_usage = chunk["usage"]
                for ch in chunk.get("choices", []):
                    d = ch.get("delta") or {}
                    if d.get("content"):
                        parts.append(d["content"])
                out = dict(chunk)
                out["model"] = resolved.alias
                if out.get("usage") and not include_usage:
                    out.pop("usage", None)
                    if not out.get("choices"):
                        continue
                yield _sse(out)
            if status == "ok":
                yield "data: [DONE]\n\n"
        finally:
            latency = int((time.monotonic() - started) * 1000)
            content = "".join(parts)
            pt, ct, tt = _usage_fields(captured_usage)
            cost = _compute_cost(config, meta.provider, meta.model, pt, ct)
            if status == "ok" and cache_key:
                cached = {
                    "id": request_id, "object": "chat.completion", "model": resolved.alias,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                }
                if captured_usage:
                    cached["usage"] = captured_usage
                asyncio.create_task(cache.put(cache_key, cached, ttl=resolved.cache_ttl))
            _log(
                metrics, request_id=request_id, alias=resolved.alias, provider=meta.provider, model=meta.model,
                status=status, http_status=meta.http_status,
                error_code=(None if status == "ok" else (meta.error_code or "stream_aborted")),
                stream=True, cache_hit=False, fallback_used=meta.fallback_used, attempts=meta.attempts, retries=meta.retries,
                latency_ms=latency, ttft_ms=meta.ttft_ms, prompt_tokens=pt, completion_tokens=ct, total_tokens=tt, cost_usd=cost,
                user_id=attribution["user_id"], thread_id=attribution["thread_id"], app_name=attribution["app_name"],
                request_chars=req_chars, response_chars=len(content), extra={"trace": meta.trace, "usage_missing": captured_usage is None},
            )

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)
