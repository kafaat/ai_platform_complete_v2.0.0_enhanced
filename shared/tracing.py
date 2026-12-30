"""Explicit OTLP tracing for deployed HTTP services; no implicit cloud discovery."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from shared.process_secrets import redact_secrets, redact_values


def _without_secrets(span):
    """The span as it may leave the process: a query or an exception text can carry a secret."""
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.trace import Link, Status

    status = span.status
    if status.description:
        status = Status(status.status_code, redact_secrets(status.description))
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redact_values(dict(span.attributes or {})),
        events=[
            Event(e.name, redact_values(dict(e.attributes or {})), e.timestamp) for e in span.events
        ],
        links=[
            Link(link.context, redact_values(dict(link.attributes or {}))) for link in span.links
        ],
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def configure_tracing(app, service_name: str) -> bool:
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return False
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("OTEL_EXPORTER_OTLP_ENDPOINT must be an HTTP(S) collector URL")

    # A configured exporter is required to be installed; do not report tracing
    # enabled while swallowing an ImportError or exporting to a no-op provider.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")
    send = exporter.export
    # On the exporter's own thread: neither its cost nor its failure reaches a request.
    exporter.export = lambda spans: send([_without_secrets(span) for span in spans])
    provider.add_span_processor(BatchSpanProcessor(exporter))
    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=provider, excluded_urls="healthz,readyz,metrics"
    )
    app.state.sahool_tracer_provider = provider
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(instance):
        try:
            async with original_lifespan(instance) as state:
                yield state
        finally:
            provider.shutdown()

    app.router.lifespan_context = lifespan
    return True
