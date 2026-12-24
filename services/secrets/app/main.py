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
from app.database import AsyncSessionLocal, Base, engine

# Import models so Base.metadata.create_all picks up the tables.
from app.models import KeyVersion, Secret  # noqa: F401
from app.routers.internal import router as internal_router
from app.routers.secrets import keys_router
from app.routers.secrets import router as secrets_router
from app.services.keyring import bootstrap_keyring

setup_logging("secrets", level=settings.log_level)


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
            service="secrets",
            migrate=settings.db_migrate_on_start,
        )
        # Refuse to boot without valid, matching key material (ADR 0003, decision
        # point 3): bootstrap_keyring raises KekError and startup fails here, before
        # the service can accept a write it could not encrypt or a read it could
        # not decrypt.
        async with AsyncSessionLocal() as session:
            app.state.keyring = await bootstrap_keyring(
                session,
                kek_encoded=settings.secrets_kek,
                previous_kek_encoded=settings.secrets_kek_previous,
            )
        yield


app = FastAPI(
    title="HERD Secrets Service",
    description="Encrypted-at-rest credential store",
    version=service_version("herd-secrets"),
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
# past the limit, before authentication; upload routes add their own bound). The
# internal routes are the exception to "before authentication": they check the
# internal token before the body is read at all (app/routers/internal.py).
install_validation_errors(app, max_body_bytes=settings.max_request_body_bytes)

app.include_router(secrets_router)
app.include_router(keys_router)
app.include_router(internal_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "secrets"}


add_version_route(app, service="secrets", distribution="herd-secrets")
