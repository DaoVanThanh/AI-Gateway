"""Provider adapter protocol. All adapters normalize to OpenAI wire format."""
from __future__ import annotations

from typing import Any, AsyncIterator, Protocol, runtime_checkable


@runtime_checkable
class ProviderAdapter(Protocol):
    name: str
    supports_stream_options: bool
    available: bool

    async def chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        ...

    def chat_completion_stream(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ...
