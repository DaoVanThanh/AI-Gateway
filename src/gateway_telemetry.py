"""Metadata-only OSS telemetry via the native CustomLogger callback seam.

No native OTEL/LangSmith payload callback is enabled. Neither formatting nor
export ever inspects exception strings, arbitrary metadata, or request content.
"""
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from logging.handlers import RotatingFileHandler

from litellm.integrations.custom_logger import CustomLogger

ENUMS = {
    "provider": {"openai", "anthropic", "gemini", "nvidia_nim", "openrouter", "ollama", "unknown"},
    "kind": {"generation", "classifier", "request", "guardrail"},
    "cache": {"miss", "l1", "exact", "semantic", "l2", "native"},
    "policy": {"standard", "strict", "unknown"},
    "outcome": {"success", "failure"},
    "reason": {"llm_classifier", "default_model_fallback", "explicit", "fallback", "content_blocked", "scanner_unavailable", "unknown"},
}
NUMBERS = {"status", "duration", "cost", "response_tokens", "billable_tokens", "attempts"}


def safe_fields(fields):
    result = {}
    for name, allowed in ENUMS.items():
        value = fields.get(name)
        if isinstance(value, str) and value in allowed:
            result[name] = value
    for name in NUMBERS:
        value = fields.get(name)
        if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 1e12:
            result[name] = value
    return result


class MetadataFormatter(logging.Formatter):
    def format(self, record):
        # Do not call getMessage/formatException: even formatting args can leak.
        result = {"event": "gateway_log", "level": record.levelname if record.levelname in
                  {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"} else "INFO"}
        if record.name == "gateway.telemetry":
            result.update(safe_fields(getattr(record, "gateway_fields", {})))
        return json.dumps(result, separators=(",", ":"))


def install_metadata_logging():
    formatter = MetadataFormatter()
    loggers = [logging.getLogger()] + [v for v in logging.Logger.manager.loggerDict.values() if isinstance(v, logging.Logger)]
    for logger in loggers:
        for handler in logger.handlers:
            handler.setFormatter(formatter)
    logger = logging.getLogger("gateway.telemetry")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        logger.addHandler(console)
        path = os.environ.get("GATEWAY_EVENT_LOG")
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            file = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=3)
            file.setFormatter(formatter)
            logger.addHandler(file)
        logger.propagate = False


class MetadataTelemetry(CustomLogger):
    def __init__(self):
        super().__init__()
        self.tracer = self.meter = None
        self.instruments = {}
        self.providers = []
        self.langsmith = None

    def enqueue_langsmith(self, fields):
        if os.environ.get("GATEWAY_LANGSMITH_ENABLED", "false").lower() != "true":
            return
        if not os.environ.get("LANGSMITH_API_KEY"):
            raise ValueError("Missing telemetry credential")
        if self.langsmith is None:
            from litellm.integrations.langsmith import LangsmithLogger
            self.langsmith = LangsmithLogger(langsmith_project=os.environ.get("LANGSMITH_PROJECT") or "llm-gateway-metadata",
                                            max_queue_size=1000)
            install_metadata_logging()
        self.langsmith._ensure_periodic_flush_task()
        ended = datetime.now(timezone.utc)
        started = ended - timedelta(seconds=min(fields.get("duration", 0), 86400))
        run_id = str(uuid4())
        data = {"id": run_id, "trace_id": run_id,
                "dotted_order": started.strftime("%Y%m%dT%H%M%S%fZ") + run_id,
                "name": "gateway_metadata", "run_type": "chain", "inputs": {}, "outputs": {},
                "session_name": self.langsmith.default_credentials["LANGSMITH_PROJECT"],
                "start_time": started.isoformat(), "end_time": ended.isoformat(),
                "extra": {"metadata": dict(fields)}}
        if fields.get("outcome") == "failure":
            data["error"] = "gateway_failure"
        # Bypass native payload preparation entirely; reuse only its bounded queue/transport.
        # Drop the newest rather than trimming the front: the native flush deletes a
        # prefix sized before its POST, so front-trimming discards unsent events.
        if len(self.langsmith.log_queue) >= self.langsmith.max_queue_size:
            return
        self.langsmith.log_queue.append({"credentials": self.langsmith.default_credentials, "data": data})

    def initialize(self):
        endpoint = os.environ.get("OTEL_ENDPOINT")
        if not endpoint or self.tracer:
            return
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
        resource = Resource({"service.name": "llm-gateway"})
        traces = TracerProvider(resource=resource)
        traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True)))
        metrics = MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint, insecure=True), export_interval_millis=5000)])
        self.providers = [traces, metrics]
        self.tracer = traces.get_tracer("gateway.metadata")
        self.meter = metrics.get_meter("gateway.metadata")
        for name in ("cost", "response_tokens", "billable_tokens"):
            self.instruments[name] = self.meter.create_counter("gateway_" + name)
        self.instruments["duration"] = self.meter.create_histogram("gateway_duration", unit="s")

    def emit(self, fields):
        fields = safe_fields(fields)
        logging.getLogger("gateway.telemetry").info("gateway event", extra={"gateway_fields": fields})
        try:
            self.enqueue_langsmith(fields)
        except Exception:
            # Optional telemetry must not affect admission, billing, or response delivery.
            logging.getLogger("gateway.telemetry").error("optional telemetry unavailable")
        self.initialize()
        if not self.tracer:
            return
        from opentelemetry.trace import Status, StatusCode
        dimensions = {"gateway." + k: v for k, v in fields.items() if k in ENUMS}
        ended = time.time_ns()
        started = ended - int(fields.get("duration", 0) * 1e9)
        span = self.tracer.start_span("gateway_request" if fields.get("kind") == "request" else "litellm_request",
                                     start_time=started, attributes=dimensions)
        if fields.get("outcome") == "failure":
            span.set_status(Status(StatusCode.ERROR))
        span.end(end_time=ended)
        for name, instrument in self.instruments.items():
            if name in fields:
                if name == "duration":
                    instrument.record(fields[name], dimensions)
                else:
                    instrument.add(fields[name], dimensions)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        params = kwargs.get("litellm_params") or {}
        metadata = params.get("metadata") or {}
        spend = metadata.get("spend_logs_metadata") or {}
        hidden = getattr(response_obj, "_hidden_params", None) or {}
        usage = getattr(response_obj, "usage", None)
        tokens = getattr(usage, "total_tokens", 0) or 0
        hit = kwargs.get("cache_hit") is True or hidden.get("cache_hit") is True
        self.emit({"kind": spend.get("gateway_call_kind", "generation"),
                   "provider": params.get("custom_llm_provider", "unknown"), "outcome": "success",
                   "cache": "native" if hit else "miss", "cost": 0 if hit else kwargs.get("response_cost", 0),
                   "response_tokens": tokens, "billable_tokens": 0 if hit else tokens,
                   "duration": max(0, (end_time - start_time).total_seconds())})

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        params = kwargs.get("litellm_params") or {}
        self.emit({"kind": ((params.get("metadata") or {}).get("spend_logs_metadata") or {}).get("gateway_call_kind", "generation"),
                   "provider": params.get("custom_llm_provider", "unknown"), "outcome": "failure",
                   "duration": max(0, (end_time - start_time).total_seconds())})


handler = MetadataTelemetry()
