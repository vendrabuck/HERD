"""Lifecycle tests for app.services.nats_consumer: start_nats_consumer and
stop_nats_consumer (the lifespan-wired connect/subscribe/background-task/close
machinery). test_nats_consumer.py already covers handle_event and
process_message thoroughly with a stubbed js/msg; this file covers the
surrounding start/stop control flow, modeled on
services/execution/tests/test_nats_consumer_full.py's pattern of
patch.dict("sys.modules", ...) to satisfy the module-local `import nats` /
`from nats.js.api import ConsumerConfig` without a real broker.

Issue #831 added a second durable consumer (HERD_HEALTH / herd.health.*)
started from the same `start_nats_consumer` call, so `_FakeJetStream` below
routes `pull_subscribe` by subject pattern (mirroring
services/notifications/tests/test_nats_consumer.py's `_FakeJetStream`) instead
of returning one fixed stub for every call: with two real subscriptions now
wired by every successful start, a single shared AsyncMock stub would have had
both consumer loops racing to drain the same one-shot fake subscription.
"""

import asyncio
import functools
import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import herd_common.consumer_schema_gate as gate_module
import pytest
from app import main as main_module
from app.database import Base
from app.services import nats_consumer
from app.services.nats_consumer import start_nats_consumer, stop_nats_consumer
from herd_common.jetstream import DurableSubscription
from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_LOGGER = "app.services.nats_consumer"
# Exception text a broker error could carry; no warning may repeat it.
_EXC_TEXT = "nats://herd-user:tok3n-value@broker:4222 replied with an error"


def _records(caplog):
    return [r for r in caplog.records if r.name == _LOGGER]


def _warnings(caplog):
    return [r.getMessage() for r in _records(caplog) if r.levelno == logging.WARNING]


class _StubTimeoutError(Exception):
    """Stands in for nats.errors.TimeoutError so the consumer loop's except
    clause (which references it by class) matches during a stubbed test."""


class _StubPullSub:
    """Fake pull subscription: fetch() yields the queued messages once, then
    raises the stub TimeoutError on every subsequent call (an idle consumer)."""

    def __init__(self, msgs):
        self._msgs = list(msgs)
        self._drained = False
        self.batch_calls = []

    async def fetch(self, batch, timeout=None):
        self.batch_calls.append(batch)
        if not self._drained:
            self._drained = True
            return self._msgs
        await asyncio.sleep(0.02)
        raise _StubTimeoutError()


class _FakeJetStream:
    """Routes pull_subscribe by subject pattern so the reservations and health
    subscriptions each get their own independent fake subscription instead of
    racing over one shared stub. `subs_by_subject` maps a subject pattern to
    the `_StubPullSub` (or equivalent) to return for it; an unlisted pattern
    gets a fresh empty (idle) `_StubPullSub([])`."""

    def __init__(self, subs_by_subject=None, add_stream_error=False):
        self._subs = dict(subs_by_subject or {})
        self.added_streams = []
        self.subscribe_calls = []
        self.add_consumer_calls = []
        # Every add_consumer and pull_subscribe as (operation, durable), in the
        # order they happened. The two lists above cannot say which came first.
        self.durable_calls = []
        self.published = []
        self._add_stream_error = add_stream_error

    async def add_stream(self, name, subjects):
        if self._add_stream_error:
            raise RuntimeError("stream exists / cannot update")
        self.added_streams.append((name, tuple(subjects)))

    async def add_consumer(self, stream, config):
        # issue #895: herd_common.jetstream.ensure_consumer calls this to
        # create-or-update the durable BEFORE pull_subscribe binds to it.
        # The durable is read NOW: the config object may be shared between durables.
        self.add_consumer_calls.append(
            {"stream": stream, "config": config, "durable": config.durable_name}
        )
        self.durable_calls.append(("add_consumer", config.durable_name))

    async def pull_subscribe(self, subject_pattern, durable, config):
        self.subscribe_calls.append(
            {"subject": subject_pattern, "durable": durable, "config": config}
        )
        self.durable_calls.append(("pull_subscribe", durable))
        return self._subs.setdefault(subject_pattern, _StubPullSub([]))

    async def publish(self, subject, payload):
        self.published.append((subject, payload))


async def _fake_ensure_stream_exists(js, *, name, subjects):
    """Stand-in for herd_common.jetstream.ensure_stream_exists: calls straight
    through to the fake JetStream's add_stream so existing assertions on
    `_FakeJetStream.added_streams` keep exercising the same call site without
    depending on the real helper's stream_info-first internals."""
    await js.add_stream(name, subjects)


def _patched_nats_modules(mock_nats):
    """Register `nats`, `nats.js`, and `nats.js.api` in sys.modules so the
    consumer's local imports (`import nats`, `from nats.js.api import
    ConsumerConfig`) resolve to test doubles instead of a real broker."""
    nats_js_api = MagicMock()
    nats_js_api.ConsumerConfig = MagicMock(return_value=MagicMock())
    nats_js = MagicMock()
    nats_js.api = nats_js_api
    mock_nats.errors = MagicMock()
    mock_nats.errors.TimeoutError = _StubTimeoutError
    return {
        "nats": mock_nats,
        "nats.js": nats_js,
        "nats.js.api": nats_js_api,
    }


async def _cancel(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _cancel_both(mock_app):
    for attr in ("nats_consumer_task", "nats_health_consumer_task"):
        task = getattr(mock_app.state, attr, None)
        if task is not None:
            await _cancel(task)
    # A start that failed leaves the background retry (issue #1350); stop it
    # before the test's stand-in modules are removed.
    retry = getattr(mock_app.state, "nats_consumer_retry_task", None)
    if isinstance(retry, asyncio.Task):
        await _cancel(retry)


# --- start_nats_consumer -----------------------------------------------------


async def test_start_nats_consumer_connection_failure_is_swallowed():
    """A broker that refuses the connection must not crash the lifespan; the
    service still boots and simply never delivers webhooks."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(side_effect=ConnectionRefusedError("nats unreachable"))

    with patch.dict("sys.modules", _patched_nats_modules(mock_nats)):
        await start_nats_consumer(mock_app)
        # The failed start left the background retry (issue #1350); stop it
        # before the stand-in modules are removed.
        await _cancel(mock_app.state.nats_consumer_retry_task)

    # Neither task was stashed since connect() never returned.
    assert not hasattr(mock_app.state, "nats_consumer_task") or not isinstance(
        mock_app.state.nats_consumer_task, asyncio.Task
    )
    assert not hasattr(mock_app.state, "nats_health_consumer_task") or not isinstance(
        mock_app.state.nats_health_consumer_task, asyncio.Task
    )


async def test_start_nats_consumer_stream_ensure_failure_still_starts_both_consumers(caplog):
    """ensure_stream_exists failing for a stream (e.g. transient broker error
    while the stream already exists) is logged but must not block either pull
    subscription from being set up; the streams are owned by their producing
    services, not this consumer. Issue #1418 pins the line: the class name
    only, and that the setup goes ahead."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_js = _FakeJetStream(add_stream_error=True)
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    ensure_stream_mock = AsyncMock(side_effect=RuntimeError("stream ensure failed"))
    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", ensure_stream_mock),
        caplog.at_level(logging.WARNING, logger=_LOGGER),
    ):
        await start_nats_consumer(mock_app)

    assert _warnings(caplog) == [
        f"JetStream stream {stream} could not be checked or created (RuntimeError); the "
        "consumer setup on it goes ahead, and fails if the stream is missing"
        for stream in (nats_consumer.NATS_STREAM, nats_consumer.HEALTH_STREAM)
    ]
    assert ensure_stream_mock.await_count == 2
    assert len(mock_js.subscribe_calls) == 2
    assert isinstance(mock_app.state.nats_consumer_task, asyncio.Task)
    assert isinstance(mock_app.state.nats_health_consumer_task, asyncio.Task)

    await _cancel_both(mock_app)


class _FailingJetStream(_FakeJetStream):
    """A `_FakeJetStream` whose add_consumer (ensure_consumer) raises for one
    durable, or whose pull_subscribe raises for one subject, after a good
    connect (issue #1418)."""

    def __init__(self, *, fail_add_consumer_for=None, fail_subscribe_for=None, error=None):
        super().__init__()
        self._fail_add_consumer_for = fail_add_consumer_for
        self._fail_subscribe_for = fail_subscribe_for
        self._error = error if error is not None else RuntimeError(_EXC_TEXT)

    async def add_consumer(self, stream, config):
        if config.durable_name == self._fail_add_consumer_for:
            raise self._error
        await super().add_consumer(stream, config)

    async def pull_subscribe(self, subject_pattern, durable, config):
        if subject_pattern == self._fail_subscribe_for:
            raise self._error
        return await super().pull_subscribe(subject_pattern, durable, config)


def _setup_failure_line(durable, stream, not_running, running):
    return (
        f"NATS consumer setup failed for durable {durable} on stream {stream} "
        f"(RuntimeError); not running: {not_running}; still running: {running}. The "
        "connection is kept, and the setup of each consumer not running is retried in "
        "this process at intervals that start at 1s and double up to 60s, until it "
        "succeeds or the service stops; a later attempt that fails the same way is not "
        "logged again, but while the start keeps failing a reminder is logged at the "
        "first failed attempt 300s or more after the first failure or the last reminder; "
        "events published to their streams meanwhile wait there, kept up to each "
        "stream's max age, and are processed once these consumers start"
    )


async def _start_with(js, caplog):
    app = SimpleNamespace(state=SimpleNamespace())
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=js)
    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)
    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        caplog.at_level(logging.INFO, logger=_LOGGER),
    ):
        await start_nats_consumer(app)
    return app, mock_nc


async def test_reservations_setup_failure_is_not_called_a_connect_failure(caplog):
    """Issue #1418: the connect succeeded and the reservations durable's setup
    raised. The warning names that durable and its stream, lists both durables
    as not running (the start stops at the first failure, so the health one is
    never reached), keeps the connection, and carries no exception text."""
    js = _FailingJetStream(fail_add_consumer_for=nats_consumer.NATS_DURABLE)

    app, mock_nc = await _start_with(js, caplog)

    assert _warnings(caplog) == [
        _setup_failure_line(
            nats_consumer.NATS_DURABLE,
            nats_consumer.NATS_STREAM,
            f"{nats_consumer.NATS_DURABLE}, {nats_consumer.HEALTH_DURABLE}",
            "none",
        )
    ]
    assert _records(caplog)[-1].exc_info is None
    assert "tok3n-value" not in caplog.text
    # No "consumers started" line: nothing started.
    assert [r.levelno for r in _records(caplog)] == [logging.WARNING]
    assert app.state.nats is mock_nc
    # "The connection is kept": the failed setup neither closes nor drains it.
    mock_nc.close.assert_not_awaited()
    mock_nc.drain.assert_not_awaited()
    assert not hasattr(app.state, "nats_consumer_task")
    assert not hasattr(app.state, "nats_health_consumer_task")
    assert js.subscribe_calls == []
    await _cancel_both(app)


async def test_health_setup_failure_leaves_the_reservations_consumer_running(caplog):
    """Issue #1418: the reservations subscription started and the health one's
    pull_subscribe raised. The reservations loop keeps running, and the warning
    says so: only the health durable is not running."""
    js = _FailingJetStream(fail_subscribe_for=nats_consumer.HEALTH_SUBJECT_PATTERN)

    app, mock_nc = await _start_with(js, caplog)
    try:
        assert _warnings(caplog) == [
            _setup_failure_line(
                nats_consumer.HEALTH_DURABLE,
                nats_consumer.HEALTH_STREAM,
                nats_consumer.HEALTH_DURABLE,
                nats_consumer.NATS_DURABLE,
            )
        ]
        assert "tok3n-value" not in caplog.text
        assert app.state.nats is mock_nc
        mock_nc.close.assert_not_awaited()
        mock_nc.drain.assert_not_awaited()
        task = app.state.nats_consumer_task
        assert isinstance(task, asyncio.Task)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert not hasattr(app.state, "nats_health_consumer_task")
    finally:
        await _cancel_both(app)


@pytest.mark.parametrize("step", ["connect", "setup"])
async def test_a_cancelled_start_propagates_the_cancellation(caplog, step):
    """Issue #1418 review: the start catches `Exception` only, so a
    CancelledError raised by the connect or by a setup step leaves
    start_nats_consumer instead of being logged as a failed start."""
    app = SimpleNamespace(state=SimpleNamespace())
    js = _FailingJetStream(
        fail_add_consumer_for=nats_consumer.NATS_DURABLE, error=asyncio.CancelledError()
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=js)
    mock_nats = MagicMock()
    if step == "connect":
        mock_nats.connect = AsyncMock(side_effect=asyncio.CancelledError())
    else:
        mock_nats.connect = AsyncMock(return_value=mock_nc)
    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        caplog.at_level(logging.WARNING, logger=_LOGGER),
        pytest.raises(asyncio.CancelledError),
    ):
        await start_nats_consumer(app)

    assert _warnings(caplog) == []


async def test_start_nats_consumer_wires_both_subscriptions():
    """A successful connect wires both streams and both durable pull
    subscriptions with the documented knobs, one background task each."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_js = _FakeJetStream()
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    patched_modules = _patched_nats_modules(mock_nats)
    with (
        patch.dict("sys.modules", patched_modules),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
    ):
        await start_nats_consumer(mock_app)

        assert (nats_consumer.NATS_STREAM, (nats_consumer.NATS_SUBJECT_PATTERN,)) in (
            mock_js.added_streams
        )
        assert (nats_consumer.HEALTH_STREAM, (nats_consumer.HEALTH_SUBJECT_PATTERN,)) in (
            mock_js.added_streams
        )

        durables = {c["durable"] for c in mock_js.subscribe_calls}
        assert durables == {nats_consumer.NATS_DURABLE, nats_consumer.HEALTH_DURABLE}
        subjects = {c["subject"] for c in mock_js.subscribe_calls}
        assert subjects == {
            nats_consumer.NATS_SUBJECT_PATTERN,
            nats_consumer.HEALTH_SUBJECT_PATTERN,
        }

        # issue #895: each durable is created-or-updated (add_consumer, through
        # ensure_consumer) exactly once and BEFORE the one pull_subscribe that
        # binds to it. pull_subscribe binds to whatever config an existing
        # durable already has, so the reverse order would leave a stale config
        # in force. Read from ONE ordered log: separate per-call lists hold
        # the same entries whichever call came first.
        for durable in (nats_consumer.NATS_DURABLE, nats_consumer.HEALTH_DURABLE):
            assert [op for op, name in mock_js.durable_calls if name == durable] == [
                "add_consumer",
                "pull_subscribe",
            ], mock_js.durable_calls
        # Both durables are created-or-updated with no `backoff` kwarg.
        assert len(mock_js.add_consumer_calls) == 2
        # Each durable is created on ITS stream. A membership check over the two
        # streams holds with them exchanged, so the pairing is asserted whole.
        assert {c["durable"]: c["stream"] for c in mock_js.add_consumer_calls} == {
            nats_consumer.NATS_DURABLE: nats_consumer.NATS_STREAM,
            nats_consumer.HEALTH_DURABLE: nats_consumer.HEALTH_STREAM,
        }
        consumer_config_calls = patched_modules["nats.js.api"].ConsumerConfig.call_args_list
        for call in consumer_config_calls:
            assert "backoff" not in call.kwargs
            assert call.kwargs.get("ack_wait") == nats_consumer.NATS_ACK_WAIT_SECONDS

        assert mock_app.state.nats is mock_nc
        assert isinstance(mock_app.state.nats_consumer_task, asyncio.Task)
        assert isinstance(mock_app.state.nats_health_consumer_task, asyncio.Task)
        assert not mock_app.state.nats_consumer_task.done()
        assert not mock_app.state.nats_health_consumer_task.done()

        await _cancel_both(mock_app)


async def test_start_nats_consumer_success_processes_fetched_reservation_message():
    """The reservations subscription drains and acks a fetched message end to
    end through the real process_message path."""
    # start_nats_consumer imports AsyncSessionLocal from app.database inline
    # and hands it straight to the real handle_event, so the consumer loop
    # needs a real (in-memory) webhook schema to query against, not a bare
    # MagicMock session factory.
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    test_session_factory = async_sessionmaker(engine, expire_on_commit=False)

    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_msg = MagicMock()
    mock_msg.data = json.dumps(
        {"event": "reservation.created", "reservation_id": str(uuid.uuid4())}
    ).encode()
    mock_msg.metadata = MagicMock(num_delivered=1)
    mock_msg.ack = AsyncMock()
    mock_msg.nak = AsyncMock()

    mock_js = _FakeJetStream(
        subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: _StubPullSub([mock_msg])}
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.database.AsyncSessionLocal", test_session_factory),
    ):
        await start_nats_consumer(mock_app)

        # Let the background loop drain the queued message. handle_event has
        # no matching subscriptions (none registered), so this exercises the
        # real process_message to handle_event to ack path end to end.
        for _ in range(50):
            if mock_msg.ack.await_count:
                break
            await asyncio.sleep(0.01)

        mock_msg.ack.assert_awaited_once()
        mock_msg.nak.assert_not_awaited()

        await _cancel_both(mock_app)

    await engine.dispose()


async def test_start_nats_consumer_success_processes_fetched_health_message():
    """Issue #831: the health subscription drains and acks a fetched
    device.health_transition message through the same process_message path,
    independently of the reservations subscription."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    test_session_factory = async_sessionmaker(engine, expire_on_commit=False)

    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_msg = MagicMock()
    mock_msg.data = json.dumps(
        {
            "event": "device.health_transition",
            "event_id": str(uuid.uuid4()),
            "device_id": str(uuid.uuid4()),
        }
    ).encode()
    mock_msg.metadata = MagicMock(num_delivered=1)
    mock_msg.ack = AsyncMock()
    mock_msg.nak = AsyncMock()

    mock_js = _FakeJetStream(
        subs_by_subject={nats_consumer.HEALTH_SUBJECT_PATTERN: _StubPullSub([mock_msg])}
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.database.AsyncSessionLocal", test_session_factory),
    ):
        await start_nats_consumer(mock_app)

        for _ in range(50):
            if mock_msg.ack.await_count:
                break
            await asyncio.sleep(0.01)

        mock_msg.ack.assert_awaited_once()
        mock_msg.nak.assert_not_awaited()

        await _cancel_both(mock_app)

    await engine.dispose()


async def test_consumer_loop_fetches_one_message_at_a_time_on_both_subscriptions():
    """Pins the issue #648 fix on BOTH subscriptions: the consumer loop must
    call fetch with batch == 1 on every call, never a larger batch, for the
    reservations subscription and the health subscription alike (both run
    the same loop of the shared runtime, issue #1350).

    nats-py's multi-message fetch (`_fetch_n`) holds already-received messages
    until the batch fills or the fetch's deadline expires, so a batch of 10 with
    fewer than 10 events in flight added up to NATS_FETCH_TIMEOUT_SECONDS of
    latency to every event before it was processed (issue #648). The batch=1
    path (`_fetch_one`) drains the client's pending queue and returns the first
    processable message immediately. If a future change reintroduces a batch >
    1 here, it must first confront why #648 moved off it."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    test_session_factory = async_sessionmaker(engine, expire_on_commit=False)

    mock_app = MagicMock()
    mock_app.state = MagicMock()

    res_msg = MagicMock()
    res_msg.data = json.dumps(
        {"event": "reservation.created", "reservation_id": str(uuid.uuid4())}
    ).encode()
    res_msg.metadata = MagicMock(num_delivered=1)
    res_msg.ack = AsyncMock()
    res_msg.nak = AsyncMock()

    health_msg = MagicMock()
    health_msg.data = json.dumps(
        {"event": "device.health_transition", "event_id": str(uuid.uuid4())}
    ).encode()
    health_msg.metadata = MagicMock(num_delivered=1)
    health_msg.ack = AsyncMock()
    health_msg.nak = AsyncMock()

    res_sub = _StubPullSub([res_msg])
    health_sub = _StubPullSub([health_msg])
    mock_js = _FakeJetStream(
        subs_by_subject={
            nats_consumer.NATS_SUBJECT_PATTERN: res_sub,
            nats_consumer.HEALTH_SUBJECT_PATTERN: health_sub,
        }
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.database.AsyncSessionLocal", test_session_factory),
        patch("app.services.nats_consumer.NATS_FETCH_TIMEOUT_SECONDS", 0.01),
    ):
        await start_nats_consumer(mock_app)

        for _ in range(50):
            if res_msg.ack.await_count and health_msg.ack.await_count:
                break
            await asyncio.sleep(0.01)
        res_msg.ack.assert_awaited_once()
        health_msg.ack.assert_awaited_once()
        # A few more idle-fetch cycles so more than one call is recorded on
        # each subscription.
        await asyncio.sleep(0.05)

        await _cancel_both(mock_app)

    await engine.dispose()

    assert res_sub.batch_calls, "reservations fetch was never called"
    assert health_sub.batch_calls, "health fetch was never called"
    assert all(batch == 1 for batch in res_sub.batch_calls)
    assert all(batch == 1 for batch in health_sub.batch_calls)


async def test_consumer_loop_survives_fetch_exception_and_retries():
    """A non-timeout exception from fetch() (e.g. a transient broker error)
    must not kill the background loop; it sleeps and retries rather than
    propagating out of the task. Exercised on the reservations subscription;
    both subscriptions share the identical closure body."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    class _FlakyPullSub:
        def __init__(self):
            self.calls = 0

        async def fetch(self, batch, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient broker hiccup")
            await asyncio.sleep(0.02)
            raise _StubTimeoutError()

    flaky = _FlakyPullSub()
    mock_js = _FakeJetStream(subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: flaky})
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.services.nats_consumer.NATS_FETCH_TIMEOUT_SECONDS", 0.01),
    ):
        await start_nats_consumer(mock_app)
        task = mock_app.state.nats_consumer_task

        for _ in range(100):
            if flaky.calls >= 2:
                break
            await asyncio.sleep(0.01)

        assert flaky.calls >= 2  # the loop survived the first exception
        assert not task.done()  # and is still running, not crashed

        await _cancel_both(mock_app)


async def test_consumer_loop_continues_after_idle_timeout():
    """A plain nats.errors.TimeoutError (no messages this fetch cycle) must be
    swallowed and the loop must keep polling, not exit or propagate. Both
    subscriptions are idle here (no queued messages for either subject)."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_js = _FakeJetStream()
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.services.nats_consumer.NATS_FETCH_TIMEOUT_SECONDS", 0.01),
    ):
        await start_nats_consumer(mock_app)

        # The stub raises the timeout error on every fetch; let several idle
        # cycles pass to prove the loop's `continue` keeps both tasks alive.
        await asyncio.sleep(0.1)
        assert not mock_app.state.nats_consumer_task.done()
        assert not mock_app.state.nats_health_consumer_task.done()

        await _cancel_both(mock_app)


async def test_consumer_loop_logs_and_continues_on_process_message_exception():
    """process_message itself is expected never to raise (it maps every
    outcome to ack/nak internally), but the loop's own try/except around the
    call is a defensive backstop: an unexpected escape must be logged and
    swallowed rather than killing the background task."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    mock_msg = MagicMock()
    mock_msg.data = json.dumps({"event": "reservation.created"}).encode()
    mock_msg.metadata = MagicMock(num_delivered=1)
    mock_msg.ack = AsyncMock()
    mock_msg.nak = AsyncMock()

    mock_js = _FakeJetStream(
        subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: _StubPullSub([mock_msg])}
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    process_message_mock = AsyncMock(side_effect=RuntimeError("unexpected escape"))
    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.services.nats_consumer.process_message", process_message_mock),
    ):
        await start_nats_consumer(mock_app)
        task = mock_app.state.nats_consumer_task

        for _ in range(50):
            if process_message_mock.await_count:
                break
            await asyncio.sleep(0.01)

        process_message_mock.assert_awaited()
        # The task survived the exception raised inside the loop body.
        await asyncio.sleep(0.02)
        assert not task.done()

        await _cancel_both(mock_app)


async def test_consumer_loop_passes_health_dlq_subject_for_health_subscription():
    """The health subscription's consumer loop must call process_message with
    dlq_subject=HEALTH_DLQ_SUBJECT, not the reservations DLQ subject, so a
    poison health message routes to herd.health.dlq.integration."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    health_msg = MagicMock()
    health_msg.data = b"not-json"
    health_msg.metadata = MagicMock(num_delivered=1)
    health_msg.ack = AsyncMock()
    health_msg.nak = AsyncMock()

    mock_js = _FakeJetStream(
        subs_by_subject={nats_consumer.HEALTH_SUBJECT_PATTERN: _StubPullSub([health_msg])}
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)

    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
    ):
        await start_nats_consumer(mock_app)

        for _ in range(50):
            if mock_js.published:
                break
            await asyncio.sleep(0.01)

        await _cancel_both(mock_app)

    assert mock_js.published, "the poison health message was never DLQ'd"
    dlq_subject, dlq_payload = mock_js.published[0]
    assert dlq_subject == nats_consumer.HEALTH_DLQ_SUBJECT
    assert dlq_payload == b"not-json"
    health_msg.ack.assert_awaited_once()
    health_msg.nak.assert_not_awaited()


# --- stop_nats_consumer -------------------------------------------------------


async def test_stop_nats_consumer_no_task_or_connection_is_a_noop():
    """Stopping before a successful start (state has neither attribute) must
    not raise."""
    mock_app = MagicMock()
    mock_app.state = MagicMock(spec=[])  # no consumer tasks, no nats

    await stop_nats_consumer(mock_app)


async def test_stop_nats_consumer_cancels_both_tasks_and_closes_connection():
    mock_app = MagicMock()

    async def _forever():
        await asyncio.sleep(3600)

    reservations_task = asyncio.create_task(_forever())
    health_task = asyncio.create_task(_forever())
    mock_nc = AsyncMock()

    mock_app.state.nats_consumer_task = reservations_task
    mock_app.state.nats_health_consumer_task = health_task
    mock_app.state.nats = mock_nc

    await stop_nats_consumer(mock_app)

    assert reservations_task.cancelled()
    assert health_task.cancelled()
    mock_nc.close.assert_awaited_once()


async def test_stop_nats_consumer_only_reservations_task_present_is_fine():
    """A partial start (e.g. the health subscription's pull_subscribe raised
    before its task was stashed) must still stop cleanly; stop_nats_consumer
    does not assume both task attributes exist."""
    mock_app = MagicMock()
    mock_app.state = MagicMock(spec=["nats_consumer_task", "nats"])

    async def _forever():
        await asyncio.sleep(3600)

    task = asyncio.create_task(_forever())
    mock_nc = AsyncMock()
    mock_app.state.nats_consumer_task = task
    mock_app.state.nats = mock_nc

    await stop_nats_consumer(mock_app)

    assert task.cancelled()
    mock_nc.close.assert_awaited_once()


async def test_stop_nats_consumer_close_failure_is_swallowed():
    """A close() failure (e.g. the socket already dropped) is logged, not
    raised, so shutdown always completes."""
    mock_app = MagicMock()
    mock_app.state = MagicMock(spec=["nats"])

    mock_nc = AsyncMock()
    mock_nc.close = AsyncMock(side_effect=RuntimeError("close failed"))
    mock_app.state.nats = mock_nc

    # No consumer task attributes on the spec'd Mock.
    await stop_nats_consumer(mock_app)

    mock_nc.close.assert_awaited_once()


async def test_started_consumer_loop_heartbeats_a_slow_handler():
    """Issue #911, wired end to end: a message fetched by the real consumer
    loop (the shared runtime's, issue #1350) whose handler outlasts several
    heartbeat intervals gets `in_progress` before it is acked. Fails if a loop
    is ever wired straight to `process_message` without the heartbeat."""
    mock_app = MagicMock()
    mock_app.state = MagicMock()

    msg = MagicMock()
    msg.data = json.dumps(
        {"event": "reservation.created", "reservation_id": str(uuid.uuid4())}
    ).encode()
    msg.metadata = MagicMock(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    msg.in_progress = AsyncMock()

    async def _slow_handler(event_data, raw_body, session_factory, dedupe_key):
        await asyncio.sleep(0.1)

    mock_js = _FakeJetStream(
        subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: _StubPullSub([msg])}
    )
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    mock_nats = MagicMock()
    mock_nats.connect = AsyncMock(return_value=mock_nc)

    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
        patch("app.services.nats_consumer.handle_event", _slow_handler),
        # The runtime heartbeats at half of the ack_wait it is handed: 0.01 s.
        patch("app.services.nats_consumer.NATS_ACK_WAIT_SECONDS", 0.02),
        patch("app.database.AsyncSessionLocal", MagicMock()),
    ):
        await start_nats_consumer(mock_app)
        for _ in range(100):
            if msg.ack.await_count:
                break
            await asyncio.sleep(0.01)

        msg.ack.assert_awaited_once()
        assert msg.in_progress.await_count >= 3

        await _cancel_both(mock_app)


@pytest.mark.parametrize("failure", ["none", "connect", "reservations-setup", "health-setup"])
async def test_start_nats_consumer_reports_whether_both_consumers_run(failure):
    """Issue #1592: the start answers True only when both consumers run, and False
    after any failure it logged, a health setup failure that leaves the reservations
    consumer running included; the schema gate words its line from this answer."""
    js = {
        "none": _FakeJetStream(),
        "connect": _FakeJetStream(),
        "reservations-setup": _FailingJetStream(fail_add_consumer_for=nats_consumer.NATS_DURABLE),
        "health-setup": _FailingJetStream(fail_subscribe_for=nats_consumer.HEALTH_SUBJECT_PATTERN),
    }[failure]
    app = SimpleNamespace(state=SimpleNamespace())
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=js)
    mock_nats = MagicMock()
    if failure == "connect":
        mock_nats.connect = AsyncMock(side_effect=RuntimeError(_EXC_TEXT))
    else:
        mock_nats.connect = AsyncMock(return_value=mock_nc)
    with (
        patch.dict("sys.modules", _patched_nats_modules(mock_nats)),
        patch("herd_common.jetstream.ensure_stream_exists", _fake_ensure_stream_exists),
    ):
        started = await start_nats_consumer(app)
    await _cancel_both(app)

    assert started is (failure == "none")


@pytest.mark.asyncio
async def test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer(monkeypatch):
    """OPS-SCHEMA-8, through the lifespan: the schema gate defers the consumer start,
    the start raises once the tables exist, and shutdown still runs
    stop_nats_consumer instead of ending at the gate's stop."""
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


def test_the_durables_keep_their_server_side_names_and_settings():
    """Issue #1350: the move onto the shared runtime renames nothing the broker
    knows. A durable is found by its name and filter subject, so a renamed one
    would replay its stream or orphan its backlog on a live deployment; the
    dead-letter subjects are what operators inspect. The literals are the point."""
    assert nats_consumer.SUBSCRIPTIONS == (
        DurableSubscription(
            stream="HERD_RESERVATIONS",
            subject="herd.reservations.*",
            durable="integration-webhooks-consumer",
            dlq_subject="herd.reservations.dlq.integration",
            task_attr="nats_consumer_task",
        ),
        DurableSubscription(
            stream="HERD_HEALTH",
            subject="herd.health.*",
            durable="integration-webhooks-health-consumer",
            dlq_subject="herd.health.dlq.integration",
            task_attr="nats_health_consumer_task",
        ),
    )
    assert (nats_consumer.NATS_MAX_DELIVER, nats_consumer.NATS_FETCH_TIMEOUT_SECONDS) == (5, 5)


async def test_start_hands_the_runtime_the_service_settings(monkeypatch):
    """start_nats_consumer hands the shared runtime this service's URL, durables,
    max_deliver, ack_wait, and fetch timeout, each read when it starts (the fetch
    timeout and ack_wait set to distinctive values here to show they are the
    module's constants, not literals)."""
    handed: dict = {}

    async def _runtime(app, **kwargs):
        handed.update(kwargs)
        return True

    monkeypatch.setattr(nats_consumer, "run_durable_consumer", _runtime)
    monkeypatch.setattr(nats_consumer, "NATS_FETCH_TIMEOUT_SECONDS", 0.37)
    monkeypatch.setattr(nats_consumer, "NATS_ACK_WAIT_SECONDS", 11)

    assert await nats_consumer.start_nats_consumer(SimpleNamespace(state=SimpleNamespace()))

    assert (
        handed["url"],
        handed["subscriptions"],
        handed["max_deliver"],
        handed["ack_wait"],
        handed["fetch_timeout"],
    ) == (
        nats_consumer.settings.nats_url,
        nats_consumer.SUBSCRIPTIONS,
        nats_consumer.NATS_MAX_DELIVER,
        11,
        0.37,
    )
