"""The API process. ``ads api`` runs it."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from ad_sales.booking import wiring
from ad_sales.entrypoints import demo
from ad_sales.platform import health
from ad_sales.platform.config import Settings, get_settings
from ad_sales.platform.db import create_engine
from ad_sales.platform.http import BodySizeLimitMiddleware, RequestContextMiddleware
from ad_sales.platform.logs import configure_logging
from ad_sales.platform.telemetry import Telemetry

SERVICE_NAME = "ads-api"

log = structlog.stdlib.get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """A factory, so importing has no side effects and tests pass own settings."""
    settings = settings or get_settings()
    telemetry = Telemetry(settings, service_name=SERVICE_NAME)
    configure_logging(
        level=settings.log_level,
        json=settings.log_json,
        extra_handlers=telemetry.log_handlers,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = create_engine(
            settings,
            service_name=SERVICE_NAME,
            pool_size=settings.api_pool_size,
            max_overflow=settings.api_max_overflow,
        )
        telemetry.instrument_engine(engine)
        app.state.engine = engine
        wiring.connect_api(app, engine, settings)
        log.info("api_started", env=settings.env)
        try:
            yield
        finally:
            await engine.dispose()
            log.info("api_stopped")
            telemetry.shutdown()

    app = FastAPI(title="ad-sales", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(health.router)
    wiring.install_api(app)
    if settings.env == "dev":
        demo.install(app)
    telemetry.instrument_app(app)
    app.add_middleware(BodySizeLimitMiddleware, limit=settings.max_body_bytes)
    # Added last, so it runs first: every log line has the request ID.
    app.add_middleware(RequestContextMiddleware, timeout_s=settings.request_timeout_s)
    return app
