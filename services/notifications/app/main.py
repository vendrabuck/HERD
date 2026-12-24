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
from herd_common.version import add_version_route, service_version

from app.config import settings
from app.database import Base, engine
from app.models.notification import Notification  # noqa: F401
from app.models.outbound_delivery import OutboundDelivery  # noqa: F401
from app.routers.notifications import router as notifications_router
from app.services.nats_consumer import start_nats_consumer, stop_nats_consumer

setup_logging("notifications", level=settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Issue #1346: THE client of every call to a sibling service, open before the
    # consumer starts and closed after it has stopped.
    async with internal_client_lifespan():
        outcome = await create_all_and_stamp(
            engine,
            Base.metadata,
            schema=settings.db_schema,
            script_location=Path(__file__).resolve().parents[1] / "migrations",
            service="notifications",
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
            service="notifications",
        )
        yield
        await stop_consumer_schema_gate(app)
        await stop_nats_consumer(app)


app = FastAPI(
    title="HERD Notifications Service",
    description="Event-driven in-app notifications for HERD",
    version=service_version("herd-notifications"),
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

app.include_router(notifications_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "notifications"}


add_version_route(app, service="notifications", distribution="herd-notifications")
