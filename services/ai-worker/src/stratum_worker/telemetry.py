from __future__ import annotations

import logging

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CollectorRegistry, Counter, Histogram, start_http_server

logger = logging.getLogger(__name__)


class WorkerMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.processing = Histogram(
            "worker_processing_duration_seconds",
            "Time to process one document event.",
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
            registry=self.registry,
        )
        self.indexed_total = Counter(
            "documents_indexed_total",
            "Documents moved to INDEXED.",
            registry=self.registry,
        )
        self.failed_total = Counter(
            "documents_failed_total",
            "Documents moved to FAILED.",
            ["error_code"],
            registry=self.registry,
        )
        self.dlq_total = Counter(
            "dlq_messages_total",
            "Messages routed to the dead-letter queue.",
            ["error_code"],
            registry=self.registry,
        )

    def observe_processing(self, seconds: float) -> None:
        self.processing.observe(seconds)

    def indexed(self) -> None:
        self.indexed_total.inc()

    def failed(self, code: str) -> None:
        self.failed_total.labels(error_code=code).inc()

    def dlq(self, code: str) -> None:
        self.dlq_total.labels(error_code=code).inc()


def start_metrics(port: int, metrics: WorkerMetrics) -> None:
    start_http_server(port, registry=metrics.registry)
    logger.info("metrics listening", extra={"port": port})


def setup_tracing(service_name: str, endpoint: str):
    """Returns a shutdown callable. Empty endpoint leaves tracing disabled."""
    if not endpoint:
        return lambda: None

    host = endpoint.removeprefix("http://").removeprefix("https://")
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=host, insecure=True))
    )
    trace.set_tracer_provider(provider)
    return provider.shutdown
