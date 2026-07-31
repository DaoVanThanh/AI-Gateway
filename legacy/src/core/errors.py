"""Normalized gateway errors and OpenAI-style error rendering."""
from __future__ import annotations

from typing import Any, Optional


class GatewayError(Exception):
    """Base for all gateway-raised errors."""


class ConfigError(GatewayError):
    """Raised at startup when gateway.yaml is invalid. Fail fast."""


class ProviderError(GatewayError):
    """Base for a single provider attempt failing."""

    def __init__(self, message: str, *, provider: Optional[str] = None, model: Optional[str] = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model

    @property
    def retryable(self) -> bool:
        return False


class ProviderHTTPError(ProviderError):
    """Upstream returned a non-2xx status."""

    def __init__(self, status: int, *, retry_after: Optional[float] = None, body: Any = None, provider: Optional[str] = None, model: Optional[str] = None) -> None:
        super().__init__(f"provider {provider!r} returned HTTP {status}", provider=provider, model=model)
        self.status = status
        self.retry_after = retry_after
        self.body = body

    @property
    def retryable(self) -> bool:
        return self.status in (429, 500, 502, 503, 504)


class ProviderTimeout(ProviderError):
    """Upstream did not respond within the configured timeout."""

    @property
    def retryable(self) -> bool:
        return True


class ProviderConnectionError(ProviderError):
    """Could not reach the provider (DNS, TLS, refused, missing API key)."""

    @property
    def retryable(self) -> bool:
        return True


class ProviderUnavailable(ProviderError):
    """Provider skipped without an attempt (breaker open, rate limited, no key)."""

    def __init__(self, reason: str, *, provider: Optional[str] = None, model: Optional[str] = None) -> None:
        super().__init__(f"provider {provider!r} unavailable: {reason}", provider=provider, model=model)
        self.reason = reason


class AllProvidersFailed(GatewayError):
    """Every provider in an alias chain failed or was unavailable."""

    def __init__(self, alias: str, trace: list) -> None:
        super().__init__(f"all providers failed for alias {alias!r}")
        self.alias = alias
        self.trace = trace


def openai_error(message: str, *, err_type: str = "invalid_request_error", code: Optional[str] = None, details: Any = None) -> dict:
    err: dict = {"message": message, "type": err_type}
    if code is not None:
        err["code"] = code
    if details is not None:
        err["details"] = details
    return {"error": err}
