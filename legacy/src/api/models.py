"""GET /v1/models — list configured aliases as virtual models."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from .deps import verify_master_key

router = APIRouter()


@router.get("/v1/models")
async def list_models(request: Request, _: bool = Depends(verify_master_key)):
    cfg = request.app.state.config
    return {"object": "list", "data": [{"id": a, "object": "model", "owned_by": "llm-gateway"} for a in cfg.aliases]}
