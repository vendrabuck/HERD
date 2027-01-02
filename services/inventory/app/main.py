import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.background_tasks import await_stopped_task, log_task_crash
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.jetstream import connect_nats, ensure_stream
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.outbox import run_outbox_relay
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.database import AsyncSessionLocal, Base, engine
from app.models.outbox import OutboxEvent
from app.routers.apply_jobs import router as apply_jobs_router
from app.routers.bulk import router as bulk_router
from app.routers.device_configs import router as device_configs_router
from app.routers.device_groups import router as device_groups_router
from app.routers.devices import router as devices_router
from app.routers.drivers import router as drivers_router
from app.routers.hypervisors import router as hypervisors_router
from app.routers.ports import router as ports_router
from app.routers.templates import router as templates_router
from app.services.activity_events import INVENTORY_STREAM, INVENTORY_STREAM_SUBJECTS
from app.services.db_refusal import answer_deadlock
from app.services.network_card import ensure_network_card_template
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


OUTBOX_RELAY_TASK_NAME = "outbox_relay"


async def _connect_nats_and_ensure_stream(app: FastAPI) -> None:
    """Connect the outbox relay's NATS client and declare HERD_INVENTORY (issue #1945).

    Bounded first connect (`connect_nats`, issue #1083): a broker down at boot raises
    after a few tries, so startup finishes without NATS and `app.state.nats` stays
    None for the life of the process: the relay publishes nothing and the events wait
    in the outbox until the service is restarted with the broker reachable
    (OPS-NATS-1). A connect that succeeds keeps its connection even when the stream
    declaration then fails. While HERD_INVENTORY is missing, a publish fails; the relay
    publishes the outbox oldest row first and ends its pass at a failed publish
    (`herd_common.outbox._publish_pending`), so it stops at the oldest unpublished
    event, retries it every tick, and every event staged after it waits behind it (this
    outbox holds only `herd.inventory.*` events) until the stream exists (OPS-NATS-19).
    Each line names the exception's class only, never its text or the broker URL.
    """
    app.state.nats = None
    try:
        nc = await connect_nats(settings.nats_url)
        app.state.nats = nc
        # The broker URL is not logged.
        logger.info("Connected to NATS")
        await ensure_stream(
            nc.jetstream(),
            name=INVENTORY_STREAM,
            subjects=list(INVENTORY_STREAM_SUBJECTS),
            max_age_seconds=settings.nats_stream_max_age_seconds,
        )
        logger.info("JetStream stream HERD_INVENTORY ready")
    except Exception as exc:
        if app.state.nats is None:
            logger.warning(
                "NATS unavailable (%s); events wait in the outbox until the service "
                "is restarted with the broker reachable",
                type(exc).__name__,
            )
        else:
            logger.warning(
                "JetStream stream HERD_INVENTORY could not be created or updated (%s); "
                "the connection is kept; while the stream is missing, the outbox relay "
                "stops at the oldest unpublished event and retries it every tick, and "
                "every later event waits behind it",
                type(exc).__name__,
            )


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
    await ensure_network_card_template(AsyncSessionLocal)
    # Names only, never fails startup (INV-TPL-5, INV-TPL-32; issues #1785, #1802).
    await report_stored_field_keys(AsyncSessionLocal)
    init_storage()

    await _connect_nats_and_ensure_stream(app)
    # The transactional-outbox relay (issue #1945): drains the config-version activity
    # events to HERD_INVENTORY and prunes old published rows. get_nats is read each
    # tick, so an established connection that drops is waited out until the client
    # reconnects; nothing assigns app.state.nats after the connect above, so when that
    # connect failed the events wait in the outbox until a restart (OPS-NATS-1). A
    # crash is logged the moment it happens, by class name only (issue #1549).
    outbox_task = log_task_crash(
        asyncio.create_task(
            run_outbox_relay(
                AsyncSessionLocal,
                lambda: getattr(app.state, "nats", None),
                OutboxEvent,
                name="inventory-outbox",
                tick_seconds=settings.outbox_relay_tick_seconds,
                batch_size=settings.outbox_batch_size,
                retention_seconds=settings.outbox_retention_seconds,
                engine=engine,
                wake_on_write=settings.outbox_wake_on_write,
            )
        ),
        name=OUTBOX_RELAY_TASK_NAME,
        log=logger,
    )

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
        # The relay: cancelled, then awaited through await_stopped_task, which returns,
        # never raises, what it ended with (logged by class name), so the steps after
        # it still run.
        outbox_task.cancel()
        await await_stopped_task(outbox_task, name=OUTBOX_RELAY_TASK_NAME, log=logger)
        if app.state.nats is not None:
            try:
                await app.state.nats.close()
            except Exception as exc:
                logger.warning("Error closing NATS connection (%s)", type(exc).__name__)
        # Queued storage calls are cancelled; a running one is not waited for.
        shutdown_storage_executor()
        # A lifespan cancelled while it awaited the relay gets the same CancelledError
        # the relay ends with, which await_stopped_task swallows; this task's own
        # pending cancel request is honoured after the shutdown steps.
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise asyncio.CancelledError()


app = FastAPI(
    title="HERD Inventory Service",
    description="Lab equipment inventory management for HERD",
    version=service_version("herd-inventory"),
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

# A deadlock PostgreSQL ended is a worded refusal on every route but the immediate apply
# of a configuration (INV-ERR-1).
app.add_exception_handler(DBAPIError, answer_deadlock)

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
