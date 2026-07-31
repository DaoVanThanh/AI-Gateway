"""Build provider adapters from config. Missing keys -> unavailable adapter."""
from __future__ import annotations

import logging
import os

from ..core.config import GatewayConfig
from .openai_compat import OpenAICompatAdapter
from .vertex_openai import VertexOpenAIAdapter

logger = logging.getLogger("llm_gateway.providers")


def build_adapters(config: GatewayConfig, *, request_timeout: float = 120.0, connect_timeout: float = 10.0) -> dict:
    adapters: dict = {}
    for name, pc in config.providers.items():
        if pc.type == "openai_compat":
            api_key = os.getenv(pc.api_key_env, "") if pc.api_key_env else ""
            if not api_key:
                logger.warning("provider %s: env %s not set; marked unavailable", name, pc.api_key_env)
            adapters[name] = OpenAICompatAdapter(
                name,
                pc.base_url,
                api_key,
                request_timeout=request_timeout,
                connect_timeout=connect_timeout,
                supports_stream_options=pc.supports_stream_options,
            )
        elif pc.type == "vertex_openai":
            project = os.getenv(pc.project_env, "") if pc.project_env else ""
            location = os.getenv(pc.location_env, "") if pc.location_env else ""
            if not (project or pc.base_url):
                logger.warning("provider %s: env %s not set; marked unavailable", name, pc.project_env)
            adapters[name] = VertexOpenAIAdapter(
                name,
                project=project or None,
                location=location or None,
                base_url=pc.base_url,
                request_timeout=request_timeout,
                connect_timeout=connect_timeout,
                supports_stream_options=pc.supports_stream_options,
            )
        else:
            raise ValueError(f"unknown provider type {pc.type!r} for {name}")
    return adapters
