"""OpenTelemetry setup. Spans leave in batches from a background thread, never on the request path."""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

from breakwater.config import TracingConfig


def setup(cfg: TracingConfig) -> TracerProvider | None:
    if not cfg.endpoint:
        return None
    provider = TracerProvider(
        resource=Resource.create({"service.name": "breakwater"}),
        sampler=ParentBased(TraceIdRatioBased(cfg.sample_ratio)),
    )
    exporter = OTLPSpanExporter(endpoint=f"{cfg.endpoint.rstrip('/')}/v1/traces", timeout=5)
    provider.add_span_processor(BatchSpanProcessor(exporter, max_queue_size=8192))
    trace.set_tracer_provider(provider)
    return provider
