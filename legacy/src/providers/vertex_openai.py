"""Vertex AI adapter via its OpenAI-compat endpoint + ADC bearer token."""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Optional

from ..core.errors import ProviderConnectionError
from .openai_compat import OpenAICompatAdapter

logger = logging.getLogger("llm_gateway.providers")


class VertexTokenProvider:
    def __init__(self, scopes: Optional[list[str]] = None) -> None:
        self._scopes = scopes or ["https://www.googleapis.com/auth/cloud-platform"]
        self._creds = None
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        async with self._lock:
            if self._creds is None:
                self._creds = await asyncio.to_thread(self._load)
            elif self._needs_refresh():
                await asyncio.to_thread(self._refresh)
            return self._creds.token

    def _load(self):
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default(scopes=self._scopes)
        creds.refresh(Request())
        return creds

    def _needs_refresh(self) -> bool:
        exp = getattr(self._creds, "expiry", None)
        if exp is None:
            return False
        return (exp - datetime.datetime.utcnow()).total_seconds() < 300

    def _refresh(self) -> None:
        from google.auth.transport.requests import Request

        self._creds.refresh(Request())


def build_vertex_base_url(project: str, location: Optional[str]) -> str:
    loc = location or "global"
    if loc == "global":
        return f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi"
    return f"https://{loc}-aiplatform.googleapis.com/v1/projects/{project}/locations/{loc}/endpoints/openapi"


class VertexOpenAIAdapter(OpenAICompatAdapter):
    def __init__(
        self,
        name: str,
        *,
        project: Optional[str],
        location: Optional[str] = None,
        base_url: Optional[str] = None,
        request_timeout: float = 120.0,
        connect_timeout: float = 10.0,
        supports_stream_options: bool = True,
    ) -> None:
        available = bool(project or base_url)
        url = base_url or (build_vertex_base_url(project, location) if project else None)
        super().__init__(
            name,
            url,
            "vertex-adc" if available else "",
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
            supports_stream_options=supports_stream_options,
        )
        self.available = available
        self._token_provider = VertexTokenProvider() if available else None

    async def _extra_headers(self) -> Optional[dict[str, str]]:
        if not self._token_provider:
            return None
        try:
            tok = await self._token_provider.token()
        except Exception as e:
            raise ProviderConnectionError(f"vertex ADC token failed: {e}", provider=self.name) from e
        return {"Authorization": f"Bearer {tok}"}
