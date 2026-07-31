"""Aggregate llm_request_log rows for the /metrics/summary endpoint."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, select

from .models import LlmRequestLog


async def summarize(sessionmaker, hours: int = 24, group_by: str = "alias") -> dict:
    if sessionmaker is None:
        return {"enabled": False}
    col = LlmRequestLog.provider if group_by == "provider" else LlmRequestLog.alias
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    errors = func.sum(case((LlmRequestLog.status != "ok", 1), else_=0)).label("errors")
    p95 = func.percentile_cont(0.95).within_group(LlmRequestLog.latency_ms.asc()).label("p95")
    stmt = (
        select(
            col.label("grp"),
            func.count().label("count"),
            func.coalesce(func.sum(LlmRequestLog.total_tokens), 0).label("tokens"),
            func.coalesce(func.sum(LlmRequestLog.cost_usd), 0).label("cost_usd"),
            errors,
            p95,
        )
        .where(LlmRequestLog.ts >= since)
        .group_by(col)
    )
    async with sessionmaker() as session:
        rows = (await session.execute(stmt)).all()
    groups = []
    for r in rows:
        cnt = r.count or 0
        errs = r.errors or 0
        groups.append(
            {
                "group": r.grp,
                "count": cnt,
                "tokens": int(r.tokens or 0),
                "cost_usd": float(r.cost_usd or 0),
                "error_rate": round(errs / cnt, 4) if cnt else 0.0,
                "p95_latency_ms": int(r.p95) if r.p95 is not None else None,
            }
        )
    return {"enabled": True, "hours": hours, "group_by": group_by, "groups": groups}
