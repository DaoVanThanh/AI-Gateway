"""Auth dependency: single master key, constant-time compare."""
from __future__ import annotations

import hmac
from typing import Optional

from fastapi import Header, HTTPException, Request

from ..core.errors import openai_error


async def verify_master_key(request: Request, authorization: Optional[str] = Header(default=None)) -> bool:
    expected = request.app.state.settings.master_key
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(
            status_code=401,
            detail=openai_error("invalid or missing API key", err_type="authentication_error", code="invalid_api_key"),
        )
    return True
