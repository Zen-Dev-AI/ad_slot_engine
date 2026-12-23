"""OpenTelemetry traces, metrics and logs, exported over OTLP/HTTP.

Does nothing unless ``ADS_OTEL_ENABLED=true``, so tests and local runs need no
collector.
"""

import logging
import os
import socket
from collections.abc import Callable
from typing import TYPE_CHECKING

from ad_sales.platform.config import Settings
from ad_sales.platform.logs import FlattenStructlogRecords

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine


class Telemetry:
    """This process's telemetry. Create one per process, at startup."""

    def __init__(self, settings: Settings, *, service_name: str) -> None:
        self.enabled = settings.otel_enabled
        self.log_handlers: list[logging.Handler] = []
        self._shutdowns: list[Callable[[], object]] = []
        if self.enabled:
            self._start(settings, service_name)

    def _start(self, settings: Settings, service_name: str) -> None:
        # The stable HTTP metric names. Instrumentations read this when first
        # used, so it is set before any of them load.
        os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

        # Imported here: none of this loads unless telemetry is on.
        from opentelemetry import metrics, trace  # noqa: PLC0415
        from opentelemetry._logs import set_logger_provider  # noqa: PLC0415
        from opentelemetry.exporter.otlp.proto.http.log_exporter import (  # noqa: PLC0415
            OTLPLogExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (  # noqa: PLC0415
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.logging.handler import (  # noqa: PLC0415
            LoggingHandler,
        )
        from opentelemetry.sdk.logs import LoggerProvider  # noqa: PLC0415
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor  # noqa: PLC0415
        from opentelemetry.sdk.metrics import MeterProvider  # noqa: PLC0415
        from opentelemetry.sdk.metrics.export import (  # noqa: PLC0415
            PeriodicExportingMetricReader,
        )
        from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
        from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415
        from opentelemetry.sdk.trace.sampling import (  # noqa: PLC0415
            ParentBased,
            TraceIdRatioBased,
        )

        base = settings.otel_endpoint.rstrip("/")
        resource = Resource.create(
            {
                "service.name": service_name,
                # Tells processes apart: without it, the counters of 4 API
                # processes would overwrite each other in Prometheus.
                "service.instance.id": f"{socket.gethostname()}:{os.getpid()}",
                "deployment.environment.name": settings.env,
            }
        )

        # The first process decides; the others follow its choice in traceparent.
        sampler = ParentBased(TraceIdRatioBased(settings.otel_trace_ratio))
        tracers = TracerProvider(resource=resource, sampler=sampler)
        tracers.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces"))
        )
        trace.set_tracer_provider(tracers)

        exporter = OTLPMetricExporter(endpoint=f"{base}/v1/metrics")
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=10_000)
        meters = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(meters)

        loggers = LoggerProvider(resource=resource)
        loggers.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{base}/v1/logs"))
        )
        set_logger_provider(loggers)
        handler = LoggingHandler(level=logging.INFO, logger_provider=loggers)
        handler.addFilter(FlattenStructlogRecords())
        self.log_handlers.append(handler)

        self._shutdowns += [tracers.shutdown, meters.shutdown, loggers.shutdown]

    def instrument_app(self, app: FastAPI) -> None:
        if self.enabled:
            from opentelemetry.instrumentation.fastapi import (  # noqa: PLC0415
                FastAPIInstrumentor,
            )

            FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")

    def instrument_engine(self, engine: AsyncEngine) -> None:
        if self.enabled:
            from opentelemetry.instrumentation.sqlalchemy import (  # noqa: PLC0415
                SQLAlchemyInstrumentor,
            )

            SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)

    def shutdown(self) -> None:
        """Send what's still buffered. Call before the process exits."""
        for shutdown in self._shutdowns:
            shutdown()
