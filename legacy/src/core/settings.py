"""Environment-driven process settings (secrets, ports, backing services)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass


@dataclass
class Settings:
    master_key: str
    config_path: Optional[str]
    host: str
    port: int
    db_url: Optional[str]
    redis_url: Optional[str]
    request_timeout: float
    connect_timeout: float


def _build_db_url() -> Optional[str]:
    user = os.getenv("DB_USER")
    pw = os.getenv("DB_PASSWORD")
    host = os.getenv("DB_HOST")
    port = os.getenv("DB_PORT", "5432")
    db = os.getenv("DB_DATABASE")
    if not all([user, pw, host, db]):
        return None
    return f"postgresql+psycopg://{user}:{pw}@{host}:{port}/{db}"


def _build_redis_url() -> Optional[str]:
    host = os.getenv("REDIS_HOST")
    if not host:
        return None
    port = os.getenv("REDIS_PORT", "6379")
    dbn = os.getenv("REDIS_DB", "0")
    pw = os.getenv("REDIS_PASSWORD")
    auth = f":{pw}@" if pw else ""
    return f"redis://{auth}{host}:{port}/{dbn}"


def load_settings() -> Settings:
    return Settings(
        master_key=os.getenv("LLM_GATEWAY_MASTER_KEY", "dev"),
        config_path=os.getenv("LLM_GATEWAY_CONFIG"),
        host=os.getenv("LLM_GATEWAY_HOST", "0.0.0.0"),
        port=int(os.getenv("LLM_GATEWAY_PORT", "8100")),
        db_url=_build_db_url(),
        redis_url=_build_redis_url(),
        request_timeout=float(os.getenv("LLM_GATEWAY_REQUEST_TIMEOUT", "120")),
        connect_timeout=float(os.getenv("LLM_GATEWAY_CONNECT_TIMEOUT", "10")),
    )
