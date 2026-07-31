"""FastAPI app + lifespan wiring for the LLM gateway."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from .api import admin as admin_api
from .api import chat as chat_api
from .api import models as models_api
from .cache.response_cache import ResponseCache
from .core.config import load_gateway_config
from .core.errors import openai_error
from .core.settings import load_settings
from .limits.concurrency import ConcurrencyGate
from .limits.rate_limit import RpmLimiter
from .metrics.writer import MetricsWriter
from .providers.registry import build_adapters
from .routing.breaker import CircuitBreaker
from .routing.fallback import FallbackEngine

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("llm_gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    config = load_gateway_config(settings.config_path)
    app.state.settings = settings
    app.state.config = config

    adapters = build_adapters(
        config,
        request_timeout=config.gateway.request_timeout_seconds,
        connect_timeout=config.gateway.connect_timeout_seconds,
    )
    app.state.adapters = adapters

    redis_client = None
    if settings.redis_url:
        try:
            import redis.asyncio as aredis

            redis_client = aredis.from_url(settings.redis_url, decode_responses=True)
            await redis_client.ping()
        except Exception as e:
            logger.warning("redis unavailable: %s", e)
            redis_client = None
    app.state.redis_client = redis_client

    breaker = CircuitBreaker(config.breaker.failure_threshold, config.breaker.cooldown_seconds)
    app.state.breaker = breaker
    gate = ConcurrencyGate({n: p.max_concurrency for n, p in config.providers.items()})
    limiter = RpmLimiter({n: p.rpm for n, p in config.providers.items()}, redis_client=redis_client)
    app.state.fallback_engine = FallbackEngine(adapters, config.retry, breaker, limiter, gate)
    app.state.cache = ResponseCache(redis_client, default_ttl=config.cache.default_ttl_seconds)

    metrics = MetricsWriter(settings.db_url)
    await metrics.start()
    app.state.metrics = metrics

    logger.info(
        "gateway ready: %d providers, %d aliases, config_version=%s",
        len(config.providers), len(config.aliases), config.version,
    )
    try:
        yield
    finally:
        await metrics.stop()
        if redis_client:
            try:
                await redis_client.aclose()
            except Exception:
                pass


app = FastAPI(title="LLM Gateway", version="0.1.0", lifespan=lifespan)


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        content = detail
    elif isinstance(detail, dict):
        content = {"error": detail}
    else:
        content = openai_error(str(detail), err_type="invalid_request_error")
    return JSONResponse(status_code=exc.status_code, content=content)


app.include_router(chat_api.router)
app.include_router(models_api.router)
app.include_router(admin_api.router)
