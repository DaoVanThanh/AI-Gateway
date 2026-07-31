"""OpenAI-compatible provider adapter (openrouter, nvidia, groq, openai)."""
from __future__ import annotations

import logging
from typing import Any, Optional

import httpx
from openai import AsyncOpenAI, APIConnectionError, APIStatusError, APITimeoutError

from ..core.errors import (
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderTimeout,
    ProviderUnavailable,
)

logger = logging.getLogger("llm_gateway.providers")


def _parse_retry_after(headers: Any) -> Optional[float]:
    if not headers:
        return None
    val = headers.get("retry-after") or headers.get("Retry-After")
    if not val:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_body(exc: APIStatusError) -> Any:
    try:
        return exc.response.json()
    except Exception:
        try:
            return exc.response.text
        except Exception:
            return str(exc)


class OpenAICompatAdapter:
    def __init__(
        self,
        name: str,
        base_url: Optional[str],
        api_key: str,
        *,
        request_timeout: float = 120.0,
        connect_timeout: float = 10.0,
        supports_stream_options: bool = True,
    ) -> None:
        self.name = name
        self.supports_stream_options = supports_stream_options
        self.available = bool(api_key)
        self._base_url = base_url
        self._client: Optional[AsyncOpenAI] = None
        if self.available:
            self._client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                max_retries=0,
                timeout=httpx.Timeout(request_timeout, connect=connect_timeout),
            )

    async def _extra_headers(self) -> Optional[dict[str, str]]:
        return None

    def _ensure(self) -> None:
        if not self.available or self._client is None:
            raise ProviderUnavailable("api key not configured", provider=self.name)

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._ensure()
        headers = await self._extra_headers()
        try:
            resp = await self._client.chat.completions.create(extra_headers=headers, **payload)
        except APIStatusError as e:
            raise ProviderHTTPError(
                e.status_code,
                retry_after=_parse_retry_after(getattr(getattr(e, "response", None), "headers", None)),
                body=_safe_body(e),
                provider=self.name,
                model=payload.get("model"),
            ) from e
        except APITimeoutError as e:
            raise ProviderTimeout(str(e), provider=self.name, model=payload.get("model")) from e
        except APIConnectionError as e:
            raise ProviderConnectionError(str(e), provider=self.name, model=payload.get("model")) from e
        return resp.model_dump()

    async def chat_completion_stream(self, payload: dict[str, Any]):
        self._ensure()
        headers = await self._extra_headers()
        try:
            stream = await self._client.chat.completions.create(stream=True, extra_headers=headers, **payload)
            async for chunk in stream:
                yield chunk.model_dump()
        except APIStatusError as e:
            raise ProviderHTTPError(
                e.status_code,
                retry_after=_parse_retry_after(getattr(getattr(e, "response", None), "headers", None)),
                body=_safe_body(e),
                provider=self.name,
                model=payload.get("model"),
            ) from e
        except APITimeoutError as e:
            raise ProviderTimeout(str(e), provider=self.name, model=payload.get("model")) from e
        except APIConnectionError as e:
            raise ProviderConnectionError(str(e), provider=self.name, model=payload.get("model")) from e
