"""
Cabling Service

Manages the physical and virtual backend connections between devices within a topology.
These connections are made by administrators and are not visible to end-users as raw
cable data; the frontend topology editor reflects them, but users cannot create or
delete cabling entries directly.

Also manages topology persistence (canvas layouts saved to database).
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version

from app.config import settings
from app.database import Base, engine
from app.models import *  # noqa: F401, F403
from app.routes.bulk import router as bulk_router
from app.routes.connections import router as connections_router
from app.routes.fabric import router as fabric_router
from app.routes.forks import router as forks_router
from app.routes.pathfind import router as pathfind_router
from app.routes.protected_ports import router as protected_ports_router
from app.routes.templates import router as templates_router
from app.routes.topologies import router as topologies_router
from app.routes.versions import router as versions_router

setup_logging("cabling", level=settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_all_and_stamp(
        engine,
        Base.metadata,
        schema=settings.db_schema,
        script_location=Path(__file__).resolve().parents[1] / "migrations",
        service="cabling",
        migrate=settings.db_migrate_on_start,
    )
    yield


app = FastAPI(
    title="HERD Cabling Service",
    description="Backend connection management between lab devices",
    version=service_version("herd-cabling"),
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

app.include_router(bulk_router)
app.include_router(connections_router)
app.include_router(fabric_router)
app.include_router(forks_router)
app.include_router(pathfind_router)
app.include_router(protected_ports_router)
app.include_router(templates_router)
app.include_router(topologies_router)
app.include_router(versions_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "cabling"}


add_version_route(app, service="cabling", distribution="herd-cabling")
