"""Operational endpoints: GET /health, GET /metrics/summary."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..metrics.summary import summarize
from .deps import verify_master_key

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    app = request.app
    cfg = app.state.config
    breaker = app.state.breaker
    adapters = app.state.adapters
    providers = {
        name: {**breaker.status(name), "available": getattr(adapters.get(name), "available", False)}
        for name in cfg.providers
    }
    return {
        "status": "ok",
        "redis": app.state.redis_client is not None,
        "db": app.state.metrics.enabled,
        "providers": providers,
        "config_version": cfg.version,
    }


@router.get("/metrics/summary")
async def metrics_summary(request: Request, hours: int = 24, group_by: str = "alias", _: bool = Depends(verify_master_key)):
    sm = getattr(request.app.state.metrics, "_sessionmaker", None)
    return await summarize(sm, hours=hours, group_by=group_by)
