import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.cors import add_cors_middleware
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version

from app.config import settings
from app.database import AsyncSessionLocal, Base, engine
from app.routers.apply_jobs import router as apply_jobs_router
from app.routers.bulk import router as bulk_router
from app.routers.device_configs import router as device_configs_router
from app.routers.device_groups import router as device_groups_router
from app.routers.devices import router as devices_router
from app.routers.drivers import router as drivers_router
from app.routers.hypervisors import router as hypervisors_router
from app.routers.ports import router as ports_router
from app.routers.templates import router as templates_router
from app.services.template_service import report_stored_field_keys
from app.storage import init_storage, shutdown_storage_executor

setup_logging("inventory", level=settings.log_level)
logger = logging.getLogger(__name__)


async def _seed_no_pool() -> None:
    """Create the 'No Pool' default device group on first startup."""
    from sqlalchemy.exc import IntegrityError

    from app.models.device_group import DeviceGroup
    from app.services.db_refusal import UNIQUE_VIOLATION, sqlstate_of
    from app.services.device_group_service import get_no_pool_group

    async with AsyncSessionLocal() as db:
        existing = await get_no_pool_group(db)
        if existing:
            return
        try:
            db.add(DeviceGroup(name="No Pool", description="Default group for unassigned devices"))
            await db.commit()
            logger.info("Default device group 'No Pool' created.")
        except IntegrityError as exc:
            await db.rollback()
            # Only a unique violation is another replica's 'No Pool' committed first;
            # any other refusal propagates (issue #1829).
            if sqlstate_of(exc) != UNIQUE_VIOLATION:
                raise
            logger.debug("'No Pool' group already exists.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_all_and_stamp(
        engine,
        Base.metadata,
        schema=settings.db_schema,
        script_location=Path(__file__).resolve().parents[1] / "migrations",
        log=logger,
        service="inventory",
        migrate=settings.db_migrate_on_start,
    )
    await _seed_no_pool()
    # Names only, never fails startup (INV-TPL-5, INV-TPL-32; issues #1785, #1802).
    await report_stored_field_keys(AsyncSessionLocal)
    init_storage()

    scheduler_task: asyncio.Task | None = None
    if settings.apply_scheduler_enabled:
        from app.services.apply_scheduler import run_scheduler_loop

        scheduler_task = asyncio.create_task(run_scheduler_loop(AsyncSessionLocal))

        def _log_scheduler_crash(task: asyncio.Task) -> None:
            # Surface a crash immediately rather than at process shutdown when
            # the finally block first awaits the task. Without this, a scheduler
            # that raises before its first `await` runs silently with no apply
            # jobs being processed until someone restarts the service.
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.error("Apply scheduler task crashed", exc_info=exc)

        scheduler_task.add_done_callback(_log_scheduler_crash)
        logger.info("Apply scheduler task started")

    try:
        yield
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except (asyncio.CancelledError, Exception):
                pass
        # Queued storage calls are cancelled; a running one is not waited for.
        shutdown_storage_executor()


app = FastAPI(
    title="HERD Inventory Service",
    description="Lab equipment inventory management for HERD",
    version=service_version("herd-inventory"),
    lifespan=lifespan,
)

add_cors_middleware(app, settings.cors_origins)

app.add_middleware(RequestLoggingMiddleware)

# Every 422 is `{type, loc, msg}`: never the submitted `input` or `ctx`, and never
# a 500 on a lone surrogate (herd_common.validation_errors).
# Every request body is bounded at MAX_REQUEST_BODY_BYTES (a 413 before it is read
# past the limit, before authentication; upload routes add their own bound).
install_validation_errors(app, max_body_bytes=settings.max_request_body_bytes)

app.include_router(bulk_router)
app.include_router(apply_jobs_router)
app.include_router(device_configs_router)
app.include_router(device_groups_router)
app.include_router(devices_router)
app.include_router(drivers_router)
app.include_router(hypervisors_router)
app.include_router(ports_router)
app.include_router(templates_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "inventory"}


add_version_route(app, service="inventory", distribution="herd-inventory")
