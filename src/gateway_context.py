"""Canonical request context shared with callbacks loaded by native file import.

LiteLLM's config loader re-executes callback modules. Keep the ContextVar here so
the ASGI boundary and each callback instance use one process-local identity.
"""
from contextvars import ContextVar

client_request_context = ContextVar("gateway_client_request", default=None)
