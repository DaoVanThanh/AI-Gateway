"""Exact-match Redis response cache + cached-response SSE replay helper."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Optional

logger = logging.getLogger("llm_gateway.cache")


def build_cache_key(alias: str, messages: list, params: dict, config_version: str) -> str:
    payload = {
        "alias": alias,
        "messages": messages,
        "params": {k: params[k] for k in sorted(params)},
        "v": config_version,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return "gw:cache:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


class ResponseCache:
    def __init__(self, redis_client=None, default_ttl: int = 3600) -> None:
        self._redis = redis_client
        self.default_ttl = default_ttl

    @property
    def enabled(self) -> bool:
        return self._redis is not None

    async def get(self, key: str) -> Optional[dict]:
        if not self._redis:
            return None
        try:
            raw = await self._redis.get(key)
        except Exception as e:
            logger.warning("cache get failed: %s", e)
            return None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    async def put(self, key: str, value: dict, ttl: Optional[int] = None) -> None:
        if not self._redis:
            return
        try:
            await self._redis.set(key, json.dumps(value, ensure_ascii=False, default=str), ex=ttl or self.default_ttl)
        except Exception as e:
            logger.warning("cache put failed: %s", e)


def cached_response_to_stream_chunks(response: dict, alias: str, include_usage: bool) -> list:
    choice = (response.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    rid = response.get("id", "cached")
    created = response.get("created", int(time.time()))
    base = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": alias}
    first = {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]}
    last = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason", "stop")}]}
    chunks = [first, last]
    if include_usage and response.get("usage"):
        chunks.append({**base, "choices": [], "usage": response["usage"]})
    return chunks
