"""Tests for app/main.py startup helpers.

These are unit-level: they assert _ensure_dlq_stream binds the right stream
name and subject pattern, is safe when NATS is down, and swallows broker
errors so the service still boots. They do NOT prove a DLQ'd message is
actually retained under a live broker; that needs the stack up (see
the integration coverage note in docs/GAPS.md / OPERATIONS.md).
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app import main as main_module
from app.config import settings
from app.database import engine
from app.main import (
    _ensure_dlq_stream,
    _ensure_execution_stream,
    _ensure_health_stream,
    start_outbox_relay,
    stop_outbox_relay,
)

# Exception text a broker error could carry; no warning may repeat it.
_EXC_TEXT = "nats://herd-user:tok3n-value@broker:4222 replied with an error"


def _main_warnings(caplog):
    """app.main's WARNING messages. A record with a traceback is left out, so a
    warning that logs exc_info again (and with it the exception text) fails the
    equality checks below (issue #1418)."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "app.main" and r.levelno == logging.WARNING and r.exc_info is None
    ]


@pytest.mark.asyncio
async def test_ensure_dlq_stream_binds_shared_stream(monkeypatch):
    """Creates HERD_DLQ over the herd.*.dlq.> subject space via ensure_stream."""
    mock_js = AsyncMock()
    mock_nc = MagicMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    ensure_stream_mock = AsyncMock()
    monkeypatch.setattr(main_module, "ensure_stream", ensure_stream_mock)

    app = MagicMock()
    app.state.nats = mock_nc

    await _ensure_dlq_stream(app)

    ensure_stream_mock.assert_awaited_once_with(
        mock_js,
        name="HERD_DLQ",
        subjects=["herd.*.dlq.>"],
        max_age_seconds=settings.nats_stream_max_age_seconds,
    )


@pytest.mark.asyncio
async def test_ensure_dlq_stream_noop_when_nats_down():
    """No NATS connection: helper returns without touching JetStream."""
    app = MagicMock()
    app.state.nats = None

    # Must not raise.
    await _ensure_dlq_stream(app)


@pytest.mark.asyncio
async def test_ensure_dlq_stream_swallows_broker_error(monkeypatch, caplog):
    """ensure_stream failure is logged, not raised, so the service still boots.
    Issue #1418 pins the line: the class name only, never the exception text,
    and what a missing HERD_DLQ means for a dead-lettered message."""
    mock_js = AsyncMock()
    mock_nc = MagicMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    ensure_stream_mock = AsyncMock(side_effect=Exception(_EXC_TEXT))
    monkeypatch.setattr(main_module, "ensure_stream", ensure_stream_mock)

    app = MagicMock()
    app.state.nats = mock_nc

    # Must not raise.
    with caplog.at_level(logging.WARNING, logger="app.main"):
        await _ensure_dlq_stream(app)
    ensure_stream_mock.assert_awaited_once()
    assert _main_warnings(caplog) == [
        "JetStream stream HERD_DLQ could not be created or updated (Exception); if it "
        "exists, dead-lettered messages are kept on it, and while it is missing a "
        "dead-letter publish fails and the original message is acked, so it is not "
        "dead-lettered and the consumer that failed it does not receive it again; it "
        "stays only on its source stream, up to that stream's max age"
    ]
    assert "tok3n-value" not in caplog.text


@pytest.mark.asyncio
async def test_ensure_health_stream_failure_says_health_events_wait_in_the_outbox(
    monkeypatch, caplog
):
    """Issue #1418: a failed HERD_HEALTH ensure keeps the connection (the
    relay still publishes) and logs the class name only. Issue #1972: the line says
    what the relay does while the stream is missing (it stops at the oldest
    unpublished health event, and every later execution event, the activity events
    included, waits behind it), as OPS-NATS-4 quotes it."""
    mock_nc = MagicMock()
    mock_nc.jetstream = MagicMock(return_value=AsyncMock())
    monkeypatch.setattr(
        main_module, "ensure_stream", AsyncMock(side_effect=RuntimeError(_EXC_TEXT))
    )
    app = SimpleNamespace(state=SimpleNamespace(nats=mock_nc))

    with caplog.at_level(logging.WARNING, logger="app.main"):
        await _ensure_health_stream(app)

    assert _main_warnings(caplog) == [
        "JetStream stream HERD_HEALTH could not be created or updated (RuntimeError); "
        "the connection is kept; while the stream is missing, the outbox relay stops at "
        "the oldest unpublished health event and retries it every tick, and every later "
        "execution event, activity events included, waits behind it"
    ]
    assert "tok3n-value" not in caplog.text
    assert app.state.nats is mock_nc


@pytest.mark.asyncio
async def test_ensure_execution_stream_binds_the_activity_stream(monkeypatch):
    """Issue #1944, OPS-NATS-18: execution owns HERD_EXECUTION over herd.execution.*,
    with HERD_HEALTH's max age, and its subject carries the activity event."""
    from herd_common.activity import ACTIVITY_SUBJECT

    mock_js = AsyncMock()
    mock_nc = MagicMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    ensure_stream_mock = AsyncMock()
    monkeypatch.setattr(main_module, "ensure_stream", ensure_stream_mock)
    app = SimpleNamespace(state=SimpleNamespace(nats=mock_nc))

    await _ensure_execution_stream(app)

    ensure_stream_mock.assert_awaited_once_with(
        mock_js,
        name="HERD_EXECUTION",
        subjects=["herd.execution.*"],
        max_age_seconds=settings.nats_stream_max_age_seconds,
    )
    assert ACTIVITY_SUBJECT.startswith("herd.execution.")
    assert ACTIVITY_SUBJECT.count(".") == 2


@pytest.mark.asyncio
async def test_ensure_execution_stream_is_a_no_op_without_nats(monkeypatch):
    ensure_stream_mock = AsyncMock()
    monkeypatch.setattr(main_module, "ensure_stream", ensure_stream_mock)
    await _ensure_execution_stream(SimpleNamespace(state=SimpleNamespace(nats=None)))
    ensure_stream_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_execution_stream_failure_says_activity_events_wait_in_the_outbox(
    monkeypatch, caplog
):
    """A failed HERD_EXECUTION ensure keeps the connection and logs the class name only
    (OPS-NATS-4's pattern)."""
    mock_nc = MagicMock()
    mock_nc.jetstream = MagicMock(return_value=AsyncMock())
    monkeypatch.setattr(
        main_module, "ensure_stream", AsyncMock(side_effect=RuntimeError(_EXC_TEXT))
    )
    app = SimpleNamespace(state=SimpleNamespace(nats=mock_nc))

    with caplog.at_level(logging.WARNING, logger="app.main"):
        await _ensure_execution_stream(app)

    assert _main_warnings(caplog) == [
        "JetStream stream HERD_EXECUTION could not be created or updated (RuntimeError); "
        "the connection is kept; while the stream is missing, the outbox relay stops at "
        "the oldest unpublished activity event and retries it every tick, and every "
        "later execution event waits behind it"
    ]
    assert "tok3n-value" not in caplog.text
    assert app.state.nats is mock_nc


# --- outbox relay lifespan wiring (issue #21) ---


@pytest.mark.asyncio
async def test_start_outbox_relay_starts_task_and_stop_cancels(monkeypatch):
    """start_outbox_relay schedules the relay; stop_outbox_relay cancels it.

    Also pins (issue #682) that the relay's engine and the four outbox
    settings (tick/batch/retention/wake_on_write) are forwarded, closing the
    gap docs/ENV_VARS.md used to flag: execution previously passed only `name`.
    """
    started = asyncio.Event()
    captured: dict = {}

    async def _idle_relay(session_factory, get_nats, model, **kwargs):
        # Stand in for run_outbox_relay: confirm wiring, then idle until cancel.
        captured.update(kwargs)
        started.set()
        assert get_nats() is None  # reads app.state.nats lazily
        await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "run_outbox_relay", _idle_relay)

    app = SimpleNamespace(state=SimpleNamespace(nats=None))
    await start_outbox_relay(app)

    task = app.state.outbox_relay_task
    assert task is not None
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert not task.done()

    assert captured["tick_seconds"] == settings.outbox_relay_tick_seconds
    assert captured["batch_size"] == settings.outbox_batch_size
    assert captured["retention_seconds"] == settings.outbox_retention_seconds
    assert captured["engine"] is engine
    assert captured["wake_on_write"] == settings.outbox_wake_on_write

    await stop_outbox_relay(app)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_stop_outbox_relay_noop_when_never_started():
    """stop_outbox_relay is safe when no relay task was ever stored."""
    app = SimpleNamespace(state=SimpleNamespace())
    # Must not raise.
    await stop_outbox_relay(app)


# --- consumer schema gate lifespan wiring (issue #463) ---


def _stub_lifespan_periphery(monkeypatch):
    """Stub every lifespan start/stop except schema init and the consumer gate."""
    for name in (
        "start_health_scheduler",
        "stop_health_scheduler",
        "start_outbox_relay",
        "stop_outbox_relay",
        "start_wiring_retry_scheduler",
        "stop_wiring_retry_scheduler",
        "_ensure_health_stream",
        "_ensure_execution_stream",
        "_ensure_dlq_stream",
    ):
        monkeypatch.setattr(main_module, name, AsyncMock())


@pytest.mark.asyncio
async def test_lifespan_starts_consumer_immediately_when_schema_ready(monkeypatch):
    """No managed-path drift: the consumer starts inline, no gate task exists."""
    from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult

    _stub_lifespan_periphery(monkeypatch)
    monkeypatch.setattr(
        main_module,
        "create_all_and_stamp",
        AsyncMock(return_value=SchemaInitOutcome(SchemaInitResult.ALREADY_MANAGED)),
    )
    started = AsyncMock()
    monkeypatch.setattr(main_module, "start_nats_consumer", started)

    app = SimpleNamespace(state=SimpleNamespace())
    async with main_module.lifespan(app):
        started.assert_awaited_once_with(app)
        assert getattr(app.state, "consumer_schema_gate_task", None) is None
        # The stream ensures still run right after consumer start.
        main_module._ensure_health_stream.assert_awaited_once_with(app)
        main_module._ensure_execution_stream.assert_awaited_once_with(app)
        main_module._ensure_dlq_stream.assert_awaited_once_with(app)


@pytest.mark.asyncio
async def test_lifespan_starts_the_worker_pool_and_says_the_process_bound_first(monkeypatch):
    """CFG-SBX-11 and CFG-SBX-12: before the schema step (and with it anything else
    the lifespan starts), the worker pool runs every thread and is the loop's default
    executor, and the process bound has been logged once with the settings' values;
    on the way out the pool's idle threads end."""
    import threading
    import time

    from app.services.worker_pool import WORKER_THREAD_PREFIX, worker_pool_size
    from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult

    def pool_threads():
        return [t for t in threading.enumerate() if t.name.startswith(WORKER_THREAD_PREFIX)]

    _stub_lifespan_periphery(monkeypatch)
    monkeypatch.setattr(main_module, "start_nats_consumer", AsyncMock())
    seen: dict = {}

    def bound(**kwargs):
        seen["bound"] = kwargs

    async def schema_step(*args, **kwargs):
        seen["bound_logged_first"] = "bound" in seen
        seen["default_thread"] = await asyncio.to_thread(lambda: threading.current_thread().name)
        return SchemaInitOutcome(SchemaInitResult.ALREADY_MANAGED)

    monkeypatch.setattr(main_module, "log_process_bound", bound)
    monkeypatch.setattr(main_module, "create_all_and_stamp", schema_step)

    app = SimpleNamespace(state=SimpleNamespace())
    async with main_module.lifespan(app):
        threads = pool_threads()
        assert len(threads) == worker_pool_size()
    assert seen["default_thread"].startswith(WORKER_THREAD_PREFIX)
    assert seen["bound_logged_first"] is True
    assert seen["bound"] == {
        "pids_limit": settings.execution_pids_limit,
        "nproc": settings.driver_rlimit_nproc,
    }
    # One 30-second budget for all of them, so a pool left running fails in 30 s.
    deadline = time.monotonic() + 30
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    assert pool_threads() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [True, False])
async def test_consumer_step_reports_what_the_consumer_start_reported(monkeypatch, outcome):
    """Issue #1592: `_start_consumer_and_streams` answers the schema gate with
    start_nats_consumer's own outcome, and still runs both stream ensures."""
    _stub_lifespan_periphery(monkeypatch)
    monkeypatch.setattr(main_module, "start_nats_consumer", AsyncMock(return_value=outcome))
    app = SimpleNamespace(state=SimpleNamespace())

    assert await main_module._start_consumer_and_streams(app) is outcome
    main_module._ensure_health_stream.assert_awaited_once_with(app)
    main_module._ensure_execution_stream.assert_awaited_once_with(app)
    main_module._ensure_dlq_stream.assert_awaited_once_with(app)


@pytest.mark.asyncio
async def test_lifespan_defers_consumer_on_managed_schema_missing_tables(monkeypatch):
    """The issue #463 window: consumer start is gated; shutdown cancels the gate.

    The rest of the lifespan (schedulers, outbox relay) starts as usual; only
    the consumer waits. The gate's poll interval is the 5s default, so within
    this context nothing touches the real database engine.
    """
    from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult

    _stub_lifespan_periphery(monkeypatch)
    monkeypatch.setattr(
        main_module,
        "create_all_and_stamp",
        AsyncMock(
            return_value=SchemaInitOutcome(
                SchemaInitResult.ALREADY_MANAGED, frozenset({"l2_port_assignments"})
            )
        ),
    )
    started = AsyncMock()
    monkeypatch.setattr(main_module, "start_nats_consumer", started)

    app = SimpleNamespace(state=SimpleNamespace())
    async with main_module.lifespan(app):
        started.assert_not_awaited()
        gate_task = app.state.consumer_schema_gate_task
        assert gate_task is not None and not gate_task.done()
        # Everything else started despite the gated consumer.
        main_module.start_health_scheduler.assert_awaited_once()
        main_module.start_outbox_relay.assert_awaited_once()
        main_module.start_wiring_retry_scheduler.assert_awaited_once()
        # The stream ensures ride the deferred consumer start, so not yet.
        main_module._ensure_execution_stream.assert_not_awaited()
        main_module._ensure_dlq_stream.assert_not_awaited()

    assert gate_task.cancelled()
    started.assert_not_awaited()


@pytest.mark.asyncio
async def test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer(monkeypatch):
    """OPS-SCHEMA-8, through the lifespan: the schema gate defers the consumer start,
    the start raises once the tables exist, and shutdown still runs
    stop_nats_consumer instead of ending at the gate's stop."""
    import functools

    import herd_common.consumer_schema_gate as gate_module
    from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult

    _stub_lifespan_periphery(monkeypatch)
    monkeypatch.setattr(
        main_module,
        "create_all_and_stamp",
        AsyncMock(
            return_value=SchemaInitOutcome(
                SchemaInitResult.ALREADY_MANAGED, frozenset({"a_new_table"})
            )
        ),
    )
    # `make migrate` has run by the first poll: the tables exist.
    monkeypatch.setattr(gate_module, "missing_model_tables", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        main_module,
        "start_consumer_when_schema_ready",
        functools.partial(gate_module.start_consumer_when_schema_ready, poll_interval_seconds=0.01),
    )
    monkeypatch.setattr(
        main_module, "start_nats_consumer", AsyncMock(side_effect=RuntimeError("test start"))
    )
    stop = AsyncMock()
    monkeypatch.setattr(main_module, "stop_nats_consumer", stop)
    app = SimpleNamespace(state=SimpleNamespace())

    async with main_module.lifespan(app):
        gate_task = app.state.consumer_schema_gate_task
        await asyncio.wait_for(asyncio.wait([gate_task]), timeout=10)
        assert isinstance(gate_task.exception(), RuntimeError)

    stop.assert_awaited_once_with(app)
