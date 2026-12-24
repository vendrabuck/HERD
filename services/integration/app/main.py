from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.consumer_schema_gate import (
    start_consumer_when_schema_ready,
    stop_consumer_schema_gate,
)
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.internal_client import internal_client_lifespan
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route

from app.config import settings
from app.database import Base, engine

# Import models so Base.metadata.create_all picks up the webhook tables.
from app.models import WebhookDelivery, WebhookSubscription  # noqa: F401
from app.routers.reservations import router as reservations_router
from app.routers.webhooks import router as webhooks_router
from app.routers.webhooks import test_sink_router
from app.services.nats_consumer import start_nats_consumer, stop_nats_consumer

setup_logging("integration", level=settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Issue #1346: THE client of every call to a sibling service (the facade's
    # forwards, the signing key reads), open before the consumer starts and closed
    # after it has stopped. Webhook deliveries to subscriber URLs keep their own.
    async with internal_client_lifespan():
        # The v1 facade is stateless, but the integration service owns its own schema
        # for the webhook subscription and delivery tables (issue #33, phase 4).
        outcome = await create_all_and_stamp(
            engine,
            Base.metadata,
            schema=settings.db_schema,
            script_location=Path(__file__).resolve().parents[1] / "migrations",
            service="integration",
            migrate=settings.db_migrate_on_start,
        )
        # Issue #463: defer consumer start while a managed schema is missing this
        # release's tables, so events wait on the stream instead of dead-lettering.
        await start_consumer_when_schema_ready(
            app,
            outcome,
            engine=engine,
            metadata=Base.metadata,
            schema=settings.db_schema,
            start_consumer=start_nats_consumer,
            service="integration",
        )
        yield
        await stop_consumer_schema_gate(app)
        await stop_nats_consumer(app)


app = FastAPI(
    title="HERD API v1",
    description="Versioned, stable external API facade for HERD",
    # This is the published /api/v1 facade CONTRACT version (also pinned in
    # docs/api/v1-openapi.json), a different thing from the product build
    # version. Do not point it at service_version("herd-integration"); the
    # product version is reported only through the /version endpoint below,
    # and that endpoint is excluded from this OpenAPI document for the same
    # reason (issue #846).
    version="1.0.0",
    lifespan=lifespan,
    openapi_url=None,
)

# The description and its pages, which work under the gateway's prefix (issue #2335).
add_api_pages(app)

# A route answers at its own path; any other path is a 404 (herd_common.exact_paths).
answer_exact_paths(app)

add_cors_middleware(app, settings.cors_origins)

app.add_middleware(RequestLoggingMiddleware)

# Every 422 is `{type, loc, msg}`: never the submitted `input` or `ctx`, and never
# a 500 on a lone surrogate (herd_common.validation_errors).
# Every request body is bounded at MAX_REQUEST_BODY_BYTES (a 413 before it is read
# past the limit, before authentication; upload routes add their own bound).
install_validation_errors(app, max_body_bytes=settings.max_request_body_bytes)

app.include_router(reservations_router)
app.include_router(webhooks_router)
# Test-only delivery sink, gated to the dev/test stack (never prod).
if settings.webhook_test_sink_enabled:
    app.include_router(test_sink_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "integration"}


# include_in_schema=False: /api/v1 is the published external API contract,
# and product build info must not enter it even though the route still
# answers (issue #846).
add_version_route(
    app,
    service="integration",
    distribution="herd-integration",
    include_in_schema=False,
)
