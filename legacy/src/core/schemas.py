"""OpenAI-shaped request schema. Responses/chunks flow through as dicts."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict

# Params forwarded verbatim to the upstream provider when present.
PASSTHROUGH_PARAMS = {
    "temperature",
    "top_p",
    "max_tokens",
    "stop",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "response_format",
    "user",
    "tools",
    "tool_choice",
}


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    stop: Any = None
    seed: Optional[int] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    response_format: Any = None
    user: Optional[str] = None
    stream_options: Optional[dict[str, Any]] = None
    n: Optional[int] = None
    tools: Any = None
    tool_choice: Any = None
