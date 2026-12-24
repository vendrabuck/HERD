import asyncio
import logging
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
from herd_common.jetstream import ensure_stream
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.outbox import run_outbox_relay
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version

from app.config import settings
from app.database import AsyncSessionLocal, Base, engine
from app.models import *  # noqa: F401, F403
from app.models.outbox import OutboxEvent
from app.routers.executions import router as executions_router
from app.routers.health import router as health_router
from app.routers.validation import router as validation_router
from app.services.health_scheduler import start_health_scheduler, stop_health_scheduler
from app.services.nats_consumer import start_nats_consumer, stop_nats_consumer
from app.services.process_bound import log_process_bound
from app.services.wiring_retry_service import (
    start_wiring_retry_scheduler,
    stop_wiring_retry_scheduler,
)
from app.services.worker_pool import start_worker_pool

setup_logging("execution", level=settings.log_level)
logger = logging.getLogger(__name__)


async def _ensure_health_stream(app: FastAPI) -> None:
    """Create or update the HERD_HEALTH stream if NATS is up.

    Idempotent: ensure_stream creates the stream if it does not exist, or
    updates it in place if it exists with a different configuration (e.g. a
    changed max_age on an upgraded-in-place stack); a matching existing
    config is a no-op. Non-fatal so the service still boots: with no NATS
    connection it returns at once, and a failed ensure is logged. The health
    scheduler never publishes; it stages transition events in the outbox, and
    they wait there unpublished while the relay has no connection. While the
    stream is missing, a health event's publish fails; the relay publishes the
    outbox oldest row first and ends its pass at a failed publish
    (`herd_common.outbox._publish_pending`), so it stops at the oldest
    unpublished health event, retries it every tick, and every execution event
    staged after it, the `device.activity` events on `herd.execution.activity`
    included, waits behind it until the stream exists.
    """
    nc = getattr(app.state, "nats", None)
    if nc is None:
        return
    try:
        js = nc.jetstream()
        await ensure_stream(
            js,
            name="HERD_HEALTH",
            subjects=["herd.health.*"],
            max_age_seconds=settings.nats_stream_max_age_seconds,
        )
        logger.info("JetStream stream HERD_HEALTH ready")
    except Exception as exc:
        # Class name only, never the exception text (issue #1418, OPS-NATS-4).
        logger.warning(
            "JetStream stream HERD_HEALTH could not be created or updated (%s); the "
            "connection is kept; while the stream is missing, the outbox relay stops at "
            "the oldest unpublished health event and retries it every tick, and every "
            "later execution event, activity events included, waits behind it",
            type(exc).__name__,
        )


async def _ensure_execution_stream(app: FastAPI) -> None:
    """Create or update the HERD_EXECUTION stream (`herd.execution.*`) if NATS is up.

    Execution owns it (issue #1944, OPS-NATS-18): a counted run stages its
    `device.activity` event on `herd.execution.activity` in the run row's transaction,
    and the outbox relay publishes it here for reservations' activity consumer. The
    same max age as HERD_HEALTH. Idempotent and non-fatal exactly as
    `_ensure_health_stream`: with no connection it returns at once, and a failed ensure
    is logged by class name. While the stream is missing, an activity event's publish
    fails; the relay publishes the outbox oldest row first and ends its pass at a failed
    publish (`herd_common.outbox._publish_pending`), so it stops at the oldest
    unpublished activity event, retries it every tick, and every execution event
    staged after it waits behind it until the stream exists.
    """
    nc = getattr(app.state, "nats", None)
    if nc is None:
        return
    try:
        js = nc.jetstream()
        await ensure_stream(
            js,
            name="HERD_EXECUTION",
            subjects=["herd.execution.*"],
            max_age_seconds=settings.nats_stream_max_age_seconds,
        )
        logger.info("JetStream stream HERD_EXECUTION ready")
    except Exception as exc:
        # Class name only, never the exception text (issue #1418, OPS-NATS-4).
        logger.warning(
            "JetStream stream HERD_EXECUTION could not be created or updated (%s); the "
            "connection is kept; while the stream is missing, the outbox relay stops at "
            "the oldest unpublished activity event and retries it every tick, and every "
            "later execution event waits behind it",
            type(exc).__name__,
        )


async def _ensure_dlq_stream(app: FastAPI) -> None:
    """Create the shared HERD_DLQ stream if NATS is up.

    Every consumer routes poison and retry-exhausted messages to a 4-token
    DLQ subject (herd.reservations.dlq.execution, herd.reservations.dlq.notifications,
    herd.health.dlq.notifications, herd.reservations.dlq.integration, and
    herd.health.dlq.integration, the latter two owned by the integration
    service's two webhook consumers, issue #831). Those subjects are
    deliberately one token longer than any consumer's 3-token filter so a
    DLQ'd message is never redelivered to the consumer that failed it; the
    flip side is that no producing stream captures them, so without this
    stream _publish_to_dlq's publish fails and the caller acks the original:
    the message is not dead-lettered, the failing consumer never sees it
    again, and it stays only on its source stream (limits retention, so an
    ack removes nothing) until that stream's max age. The "herd.*.dlq.>"
    pattern binds all current and future DLQ subjects into one inspectable
    stream.

    Idempotent: ensure_stream creates the stream if it does not exist, or
    updates it in place if it exists with a different configuration (e.g. a
    changed max_age on an upgraded-in-place stack); a matching existing
    config is a no-op. Non-fatal if NATS is down so the service still boots;
    DLQ publishes are best-effort and swallow their own errors in that case.
    """
    nc = getattr(app.state, "nats", None)
    if nc is None:
        return
    try:
        js = nc.jetstream()
        await ensure_stream(
            js,
            name="HERD_DLQ",
            subjects=["herd.*.dlq.>"],
            max_age_seconds=settings.nats_stream_max_age_seconds,
        )
        logger.info("JetStream stream HERD_DLQ ready")
    except Exception as exc:
        # Class name only, never the exception text (issue #1418, OPS-NATS-4).
        logger.warning(
            "JetStream stream HERD_DLQ could not be created or updated (%s); if it "
            "exists, dead-lettered messages are kept on it, and while it is missing a "
            "dead-letter publish fails and the original message is acked, so it is not "
            "dead-lettered and the consumer that failed it does not receive it again; "
            "it stays only on its source stream, up to that stream's max age",
            type(exc).__name__,
        )


async def start_outbox_relay(app: FastAPI) -> None:
    """Start the transactional-outbox relay as a background task (issue #21).

    Drains unpublished OutboxEvent rows (staged by the health scheduler in the
    same transaction as the status update) to JetStream and prunes old ones.
    `get_nats` is read each tick via app.state.nats, which start_nats_consumer
    sets only when its connect succeeds, and nothing retries a failed connect.
    A consumer start deferred by the issue #463 schema gate that connects after
    boot is used from the relay's next tick, with no restart, and an
    established connection that drops is waited out until the client
    reconnects. A connect that failed (at boot or in the deferred start)
    leaves app.state.nats unset: the relay publishes nothing, and events wait
    in the outbox until the service is restarted with the broker reachable
    (OPS-NATS-1).
    Mirrors start_health_scheduler: stored on app.state for shutdown to cancel.
    """
    task = asyncio.create_task(
        run_outbox_relay(
            AsyncSessionLocal,
            lambda: getattr(app.state, "nats", None),
            OutboxEvent,
            name="execution-outbox",
            tick_seconds=settings.outbox_relay_tick_seconds,
            batch_size=settings.outbox_batch_size,
            retention_seconds=settings.outbox_retention_seconds,
            engine=engine,
            wake_on_write=settings.outbox_wake_on_write,
        )
    )

    def _surface_crash(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("outbox relay task exited unexpectedly: %s", exc)

    task.add_done_callback(_surface_crash)
    app.state.outbox_relay_task = task


async def stop_outbox_relay(app: FastAPI) -> None:
    """Cancel the outbox relay task on app shutdown."""
    task = getattr(app.state, "outbox_relay_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _start_consumer_and_streams(app: FastAPI) -> bool:
    """Start the NATS consumer, then ensure the streams its connection enables.

    The stream ensures read app.state.nats, which start_nats_consumer sets, so
    they must follow it. Grouped so the issue #463 schema gate preserves that
    ordering when consumer start is deferred past boot. Returns what
    start_nats_consumer returned (True only when the consumer is running), for
    the gate's line after a deferred start (issue #1592); the stream ensures
    log their own failures and do not change it.
    """
    started = await start_nats_consumer(app)
    await _ensure_health_stream(app)
    await _ensure_execution_stream(app)
    await _ensure_dlq_stream(app)
    return started


@asynccontextmanager
async def lifespan(app: FastAPI):
    # First, before anything calls asyncio.to_thread: the default executor with
    # every thread running, so a call it accepts never waits on a thread start the
    # container's process limit can refuse (CFG-SBX-12). A pool that cannot start
    # whole fails the startup.
    worker_pool = await start_worker_pool()
    # Which process bound is in force, said once (CFG-SBX-11); never refuses.
    log_process_bound(pids_limit=settings.execution_pids_limit, nproc=settings.driver_rlimit_nproc)
    outcome = await create_all_and_stamp(
        engine,
        Base.metadata,
        schema=settings.db_schema,
        script_location=Path(__file__).resolve().parents[1] / "migrations",
        log=logger,
        service="execution",
        migrate=settings.db_migrate_on_start,
    )
    # Issue #463: on a managed schema missing this release's tables (boot before
    # `make migrate`), defer consumer start so events wait on the stream instead
    # of dead-lettering; everything below still starts as usual.
    await start_consumer_when_schema_ready(
        app,
        outcome,
        engine=engine,
        metadata=Base.metadata,
        schema=settings.db_schema,
        start_consumer=_start_consumer_and_streams,
        service="execution",
        log=logger,
    )
    await start_health_scheduler(app)
    await start_outbox_relay(app)
    await start_wiring_retry_scheduler(app)
    yield
    await stop_wiring_retry_scheduler(app)
    await stop_outbox_relay(app)
    await stop_health_scheduler(app)
    await stop_consumer_schema_gate(app)
    await stop_nats_consumer(app)
    # Idle workers leave now; one still running a call finishes it first.
    worker_pool.shutdown(wait=False)


app = FastAPI(
    title="HERD Execution Service",
    description="Driver execution engine for infrastructure devices",
    version=service_version("herd-execution"),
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


def mount_api_routers(target: FastAPI) -> bool:
    """Mount the HTTP API routers unless this replica runs poller-only.

    EXECUTION_POLLER_ONLY=true (issue #24) turns the replica into a background
    worker: the NATS consumer, health scheduler, and outbox relay all run, but
    only the bare /health liveness route is served. Consumed at startup, so the
    same image serves both roles; API replicas pair it with
    HEALTH_POLL_SCHEDULER_ENABLED=false for a clean split. Returns whether the
    routers were mounted.
    """
    if settings.execution_poller_only:
        logger.info("execution_poller_only set; HTTP API routers not mounted")
        return False
    target.include_router(executions_router)
    target.include_router(health_router)
    target.include_router(validation_router)
    return True


mount_api_routers(app)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "execution"}


# Registered unconditionally, like /health above: EXECUTION_POLLER_ONLY mounts
# no API routers via mount_api_routers, but both liveness endpoints must still
# answer on a poller-only replica.
add_version_route(app, service="execution", distribution="herd-execution")
