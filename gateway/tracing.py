"""OpenTelemetry tracing. Off unless an OTLP endpoint is configured.

Set OTEL_EXPORTER_OTLP_ENDPOINT (for example http://jaeger:4318) to send traces. Each
request gets a server span from the FastAPI instrumentation, one `llm.attempt` span per
provider call from the router, and client spans for outgoing HTTP calls from the httpx
instrumentation, so a failover shows up as sibling attempt spans in one trace.
"""

import logging
import os

from fastapi import FastAPI

from gateway import __version__

log = logging.getLogger("gateway.tracing")


def setup_tracing(app: FastAPI, service_name: str = "llm-gateway") -> bool:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": os.environ.get("OTEL_SERVICE_NAME", service_name),
                "service.version": __version__,
            }
        )
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,metrics")
    HTTPXClientInstrumentor().instrument()
    log.info("tracing enabled, exporting to %s", os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"])
    return True
