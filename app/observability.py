"""Structured logging, Prometheus metrics and optional OpenTelemetry tracing.

Logs always go to **stderr**: over the stdio transport, stdout is the MCP protocol channel
and a single stray print would corrupt it.

The MCP SDK already wraps every inbound message in an OpenTelemetry span through the
``opentelemetry-api`` (a no-op until an SDK is configured). ``configure_tracing`` installs
the OTLP exporter so those spans - plus ours - are actually shipped.
"""

from __future__ import annotations

import logging
import sys

import structlog
from prometheus_client import Counter, Histogram

from app.security.redaction import redaction_processor

TOOL_CALLS = Counter("mcpks_tool_calls_total", "MCP tool calls", ["tool", "outcome"])
TOOL_LATENCY = Histogram(
    "mcpks_tool_call_seconds",
    "MCP tool call latency",
    ["tool"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
RESOURCE_READS = Counter("mcpks_resource_reads_total", "MCP resource reads", ["outcome"])
DOCUMENT_REQUESTS = Counter(
    "mcpks_document_requests_total", "Requests to the document routes", ["action", "outcome"]
)
RATE_LIMITED = Counter("mcpks_rate_limited_total", "Requests rejected by the rate limiter", ["method"])
SQL_REJECTED = Counter("mcpks_sql_rejected_total", "Statements refused by the SQL guard or database")


def configure_logging(json_logs: bool, level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format="%(message)s", stream=sys.stderr, force=True)
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.format_exc_info,
            redaction_processor,  # last before rendering: nothing reaches a sink unredacted
            renderer,
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )


def configure_tracing(service_name: str, endpoint: str) -> None:
    """Export spans over OTLP/gRPC (Jaeger, Tempo, an OTel collector). Needs the ``otel`` extra."""
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
