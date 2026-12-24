from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.internal_client import internal_client_lifespan
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version

from app.config import settings
from app.database import Base, engine
from app.models.grant import ResourceGrant  # noqa: F401
from app.routers.grants import router as grants_router
from app.routers.internal import router as internal_router

setup_logging("acl", level=settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Issue #1346: THE client of every call to a sibling service, open while the
    # service runs and closed after the last request has finished.
    async with internal_client_lifespan():
        await create_all_and_stamp(
            engine,
            Base.metadata,
            schema=settings.db_schema,
            script_location=Path(__file__).resolve().parents[1] / "migrations",
            service="acl",
            migrate=settings.db_migrate_on_start,
        )
        yield


app = FastAPI(
    title="HERD ACL Service",
    description="Access Control List service for HERD",
    version=service_version("herd-acl"),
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

app.include_router(grants_router)
app.include_router(internal_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "acl"}


add_version_route(app, service="acl", distribution="herd-acl")
