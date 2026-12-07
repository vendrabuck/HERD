"""The shared durable pull-consumer runtime (issue #1350): `run_durable_consumer`,
`stop_durable_consumer`, `process_durable_batch`, and `process_durable_message`
in herd_common.jetstream, and the background retry of a failed first connect or
consumer setup (the #1593 decision).

The broker side is the fake JetStream harness the consumer services' own tests
use (services/notifications/tests/test_nats_consumer.py: a fake subscription
that returns its messages once and then times out, a fake JetStream that records
add_consumer and pull_subscribe in order, and a fake connection); here the
connect is replaced at `jetstream.connect_nats` and the real `ConsumerConfig` and
`ensure_consumer` run. The retry's waits, the pause after a fetch error, and the
clock the reminder reads are injected, so no test depends on the wall clock: a
wait is either recorded and skipped (advancing the test's clock by its length),
or blocked on an event the test controls.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import herd_common.jetstream as jetstream
import nats.errors
import pytest
from herd_common.background_tasks import TASK_CRASHED_ACTION
from herd_common.jetstream import (
    DurableSubscription,
    PermanentMessageError,
    consumer_start_retry_delays,
    heartbeat_interval,
    process_durable_batch,
    process_durable_message,
    run_durable_consumer,
    stop_durable_consumer,
)

# A backstop for a task that ignores its cancellation, which the loop's teardown
# would wait on forever: the thread method ends the run with a stack dump.
pytestmark = pytest.mark.timeout(60, method="thread")

_LOG = logging.getLogger("test.durable_consumer")
_URL = "nats://herd-user:tok3n-value@broker:4222"
_EXC_TEXT = f"{_URL} replied with an error"
_STARTED = "test consumers started"

FIRST = DurableSubscription(
    stream="S1",
    subject="s1.*",
    durable="first-consumer",
    dlq_subject="s1.dlq.test",
    task_attr="first_task",
)
SECOND = DurableSubscription(
    stream="S2",
    subject="s2.*",
    durable="second-consumer",
    dlq_subject="s2.dlq.test",
    task_attr="second_task",
)
SUBSCRIPTIONS = (FIRST, SECOND)
SCHEDULE = [1, 5, 15, 60, 120]
MAX_DELIVER = 5


# --- the harness ---------------------------------------------------------------


class _Msg:
    def __init__(self, body: bytes, num_delivered: int = 1):
        self.data = body
        self.metadata = SimpleNamespace(num_delivered=num_delivered, sequence=None)
        self.ack = AsyncMock()
        self.nak = AsyncMock()
        self.in_progress = AsyncMock()


def _event(name: str = "thing.happened") -> bytes:
    return json.dumps({"event": name, "event_id": "e-1"}).encode()


class _Subscription:
    """Returns its messages on the first fetch, then times out on every later one
    (an idle durable the loop keeps polling)."""

    def __init__(self, msgs=()):
        self._msgs = list(msgs)
        self._drained = False
        self.batch_calls: list[int] = []

    async def fetch(self, batch, timeout=None):
        self.batch_calls.append(batch)
        if not self._drained and self._msgs:
            self._drained = True
            return self._msgs
        await asyncio.sleep(0)
        raise nats.errors.TimeoutError()


class _JetStream:
    def __init__(self, subs_by_subject=None, fail_add_consumer=None, fail_stream_info=None):
        self._subs = dict(subs_by_subject or {})
        # durable to a list of exceptions its add_consumer raises, one per call.
        self._fail_add_consumer = {k: list(v) for k, v in (fail_add_consumer or {}).items()}
        # An exception every stream_info call raises, if any.
        self._fail_stream_info = fail_stream_info
        self.durable_calls: list[tuple[str, str]] = []
        self.configs: dict[str, object] = {}
        self.published: list[tuple[str, bytes]] = []
        self.stream_checks: list[str] = []

    async def stream_info(self, name):
        self.stream_checks.append(name)
        if self._fail_stream_info is not None:
            raise self._fail_stream_info
        return SimpleNamespace(name=name)

    async def add_consumer(self, stream, config):
        failures = self._fail_add_consumer.get(config.durable_name)
        if failures:
            raise failures.pop(0)
        self.durable_calls.append(("add_consumer", config.durable_name))
        self.configs[config.durable_name] = (stream, config)

    async def pull_subscribe(self, subject, durable, config):
        self.durable_calls.append(("pull_subscribe", durable))
        return self._subs.setdefault(subject, _Subscription())

    async def publish(self, subject, payload):
        self.published.append((subject, payload))


class _Connection:
    def __init__(self, js):
        self._js = js
        self.closed = False

    def jetstream(self):
        return self._js

    async def close(self):
        self.closed = True


class _Connector:
    """Stands in for `connect_nats`: raises each queued outcome that is an
    exception, in order, then returns the connection. `block` makes one call wait
    on an event the test never sets (a connect still in flight). Records each
    call's URL and keyword arguments."""

    def __init__(self, conn, failures=(), block_on_call: int | None = None):
        self.conn = conn
        self._failures = list(failures)
        self._block_on_call = block_on_call
        self.urls: list[str] = []
        self.kwargs: list[dict] = []
        self.entered = asyncio.Event()

    async def __call__(self, url, **kwargs):
        self.urls.append(url)
        self.kwargs.append(kwargs)
        if self._block_on_call == len(self.urls):
            self.entered.set()
            await asyncio.Event().wait()
        if self._failures:
            raise self._failures.pop(0)
        return self.conn


class _Clock:
    """The injected monotonic clock: only a `_Sleeps` wait moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Sleeps:
    """The injected retry sleep: records each wait, advances `clock` (if given) by
    it, and returns at once, or, at call `block_at`, blocks on an event the test
    never sets. A call after that one means the retry went on after the stop
    cancelled it, and raises, so that ends the retry with an error the test sees
    instead of a hang."""

    def __init__(self, block_at: int | None = None, clock: _Clock | None = None):
        self.waits: list[float] = []
        self._block_at = block_at
        self._clock = clock
        self.blocked = asyncio.Event()

    async def __call__(self, seconds):
        self.waits.append(seconds)
        if self._clock is not None:
            self._clock.now += seconds
        if self._block_at is not None and len(self.waits) > self._block_at:
            raise AssertionError("the retry waited again after it was cancelled")
        if self._block_at is not None and len(self.waits) == self._block_at:
            self.blocked.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)


async def _hang_guard(awaitable):
    """Fail, instead of hanging, when `awaitable` does not finish; never a timing
    assertion. `asyncio.wait` does not cancel what it waits for, so a stop that
    swallows its own cancellation is reported here rather than waited on forever
    (the module's timeout mark is the backstop for the loop's teardown)."""
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=10)
    assert task in done, "did not finish: it would hang"
    return task.result()


async def _start(app, connector, monkeypatch, *, sleeps=None, process=None, **kwargs):
    monkeypatch.setattr(jetstream, "connect_nats", connector)
    seen: list[tuple[object, DurableSubscription]] = []

    async def _record(msg, js, subscription):
        seen.append((msg, subscription))
        await msg.ack()

    return await run_durable_consumer(
        app,
        url=_URL,
        subscriptions=SUBSCRIPTIONS,
        max_deliver=MAX_DELIVER,
        ack_wait=kwargs.pop("ack_wait", 30),
        fetch_timeout=kwargs.pop("fetch_timeout", 0.01),
        process_message=process or _record,
        log=_LOG,
        started_line=_STARTED,
        retry_first_seconds=kwargs.pop("first", 1),
        retry_max_seconds=kwargs.pop("cap", 60),
        retry_reminder_seconds=kwargs.pop("reminder", 300),
        retry_sleep=sleeps or _Sleeps(),
        fetch_error_sleep=kwargs.pop("fetch_error_sleep", asyncio.sleep),
        clock=kwargs.pop("clock", _Clock()),
    )


def _app():
    return SimpleNamespace(state=SimpleNamespace())


def _connect_line(error_class: str, reminder: str = "300") -> str:
    return (
        f"NATS connect failed ({error_class}); not running: first-consumer, second-consumer. "
        "The start is retried in this process at intervals that start at 1s and double "
        "up to 60s, until it succeeds or the service stops; a later attempt that fails the "
        "same way is not logged again, but while the start keeps failing a reminder is "
        f"logged at the first failed attempt {reminder}s or more after the first failure or "
        "the last reminder; events published to their streams meanwhile wait there, kept "
        "up to each stream's max age, and are processed once these consumers start"
    )


def _lines(caplog, level=None):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOG.name and (level is None or r.levelno == level)
    ]


# --- process_durable_message: the settling of one message ------------------------


async def _settle(msg, handle, js=None):
    js = js if js is not None else AsyncMock()
    outcome = await process_durable_message(
        msg,
        js,
        handle,
        max_deliver=MAX_DELIVER,
        nak_schedule=SCHEDULE,
        dlq_subject="x.dlq.test",
        log=_LOG,
    )
    return outcome, js


async def test_a_handler_that_returns_acks_and_sees_the_event_and_the_message():
    msg = _Msg(_event())
    handle = AsyncMock()

    outcome, js = await _settle(msg, handle)

    assert outcome == "ack"
    handle.assert_awaited_once_with({"event": "thing.happened", "event_id": "e-1"}, msg)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    js.publish.assert_not_awaited()


@pytest.mark.parametrize("body", [b"not json", b"\xff\xfe", b"null", b"5", b"[1]", b'"text"'])
async def test_a_body_that_is_not_a_json_object_is_dead_lettered_before_the_handler(body, caplog):
    msg = _Msg(body)
    handle = AsyncMock()

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        outcome, js = await _settle(msg, handle)

    assert outcome == "dlq"
    handle.assert_not_awaited()
    js.publish.assert_awaited_once_with("x.dlq.test", body)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name == _LOG.name]
    assert record.action == "nats_poison_message"
    assert record.dlq_subject == "x.dlq.test"


@pytest.mark.parametrize("delivery", [1, 2, 3, 4])
async def test_a_failing_handler_before_the_last_delivery_naks_with_the_scheduled_delay(
    delivery, caplog
):
    msg = _Msg(_event(), num_delivered=delivery)

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        outcome, js = await _settle(msg, AsyncMock(side_effect=RuntimeError("down")))

    assert outcome == "nak"
    msg.nak.assert_awaited_once_with(delay=SCHEDULE[delivery - 1])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name == _LOG.name]
    assert (record.action, record.delivered, record.delay_seconds) == (
        "nats_message_nak",
        delivery,
        SCHEDULE[delivery - 1],
    )


@pytest.mark.parametrize("delivery", [MAX_DELIVER, MAX_DELIVER + 1])
async def test_a_failing_handler_at_max_deliver_is_dead_lettered_and_acked(delivery, caplog):
    msg = _Msg(_event(), num_delivered=delivery)

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        outcome, js = await _settle(msg, AsyncMock(side_effect=RuntimeError("down")))

    assert outcome == "dlq"
    js.publish.assert_awaited_once_with("x.dlq.test", msg.data)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name == _LOG.name]
    assert (record.action, record.delivered) == ("nats_dlq_exhausted", delivery)


@pytest.mark.parametrize("delivery", [1, 2, MAX_DELIVER - 1, MAX_DELIVER])
async def test_a_permanent_failure_is_dead_lettered_on_the_delivery_it_is_raised(delivery, caplog):
    """Issue #1822: a handler that raises PermanentMessageError is dead-lettered and
    acked on that delivery, the first included, never NAKed to max_deliver."""
    msg = _Msg(_event(), num_delivered=delivery)
    js = AsyncMock()
    order: list[str] = []
    js.publish.side_effect = lambda *a, **k: order.append("publish")
    msg.ack.side_effect = lambda *a, **k: order.append("ack")

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        outcome, _ = await _settle(
            msg, AsyncMock(side_effect=PermanentMessageError("refused")), js=js
        )

    assert outcome == "dlq"
    js.publish.assert_awaited_once_with("x.dlq.test", msg.data)
    assert order == ["publish", "ack"]
    msg.nak.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name == _LOG.name]
    assert (record.levelno, record.action, record.delivered, record.dlq_subject) == (
        logging.ERROR,
        "nats_dlq_permanent",
        delivery,
        "x.dlq.test",
    )


async def test_a_failed_dead_letter_publish_is_logged_and_the_message_still_acked(caplog):
    msg = _Msg(b"not json")
    js = AsyncMock()
    js.publish.side_effect = RuntimeError("no DLQ stream")

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        outcome, _ = await _settle(msg, AsyncMock(), js=js)

    assert outcome == "dlq"
    msg.ack.assert_awaited_once()
    assert "Failed to publish to NATS DLQ subject x.dlq.test" in _lines(caplog)


@pytest.mark.parametrize("publish_fails", [False, True], ids=["published", "publish_failed"])
@pytest.mark.parametrize("branch", ["poison", "exhausted"])
async def test_dead_lettering_publishes_before_it_acks(branch, publish_fails, caplog):
    """Both dead-letter paths publish the message to the dead-letter subject
    first and ack it only after, so an ack can never leave a message that was not
    yet copied (the order main had in both services). A publish that fails is
    logged and the message is still acked, as on main (INTEG-CONSUME-9)."""
    order: list[str] = []
    msg = _Msg(b"not json" if branch == "poison" else _event(), num_delivered=MAX_DELIVER)
    msg.ack.side_effect = lambda: order.append("ack")
    js = AsyncMock()

    async def _publish(subject, payload):
        order.append(f"publish {subject}")
        if publish_fails:
            raise RuntimeError(_EXC_TEXT)

    js.publish.side_effect = _publish

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        outcome, _ = await _settle(msg, AsyncMock(side_effect=RuntimeError("down")), js=js)

    assert outcome == "dlq"
    assert order == ["publish x.dlq.test", "ack"]
    msg.nak.assert_not_awaited()
    failed = "Failed to publish to NATS DLQ subject x.dlq.test"
    assert (failed in _lines(caplog)) is publish_fails


async def test_a_cancelled_handler_leaves_the_message_unsettled_for_redelivery():
    msg = _Msg(_event())

    with pytest.raises(asyncio.CancelledError):
        await _settle(msg, AsyncMock(side_effect=asyncio.CancelledError()))

    msg.ack.assert_not_awaited()
    msg.nak.assert_not_awaited()


# --- process_durable_batch: the heartbeat batch ------------------------------------


async def test_the_batch_heartbeats_at_half_the_ack_wait_it_is_handed(monkeypatch):
    seen: list[float] = []

    async def _record(msgs, process_one, interval):
        seen.append(interval)
        for msg in msgs:
            await process_one(msg)

    monkeypatch.setattr(jetstream, "process_batch_with_heartbeat", _record)
    processed = []

    async def _process(msg, js, subscription):
        processed.append((msg, js, subscription))

    await process_durable_batch(["m"], "js", FIRST, _process, ack_wait=7)

    assert seen == [heartbeat_interval(7)] == [3.5]
    assert processed == [("m", "js", FIRST)]


async def test_a_slow_message_is_heartbeated_until_it_is_settled():
    msg = _Msg(_event())
    release = asyncio.Event()

    async def _process(m, js, subscription):
        await release.wait()
        await m.ack()

    task = asyncio.create_task(process_durable_batch([msg], None, FIRST, _process, ack_wait=0.02))
    await _hang_guard(_until(lambda: msg.in_progress.await_count >= 3))
    msg.ack.assert_not_awaited()
    release.set()
    await task
    msg.ack.assert_awaited_once()


async def _until(predicate):
    while not predicate():
        await asyncio.sleep(0.005)


async def test_a_poison_message_does_not_block_the_rest_of_the_batch():
    poison, good = _Msg(b"not json"), _Msg(_event())
    js = AsyncMock()

    async def _process(msg, js_, subscription):
        await process_durable_message(
            msg,
            js_,
            AsyncMock(),
            max_deliver=MAX_DELIVER,
            nak_schedule=SCHEDULE,
            dlq_subject=subscription.dlq_subject,
            log=_LOG,
        )

    await process_durable_batch([poison, good], js, FIRST, _process, ack_wait=30)

    js.publish.assert_awaited_once_with(FIRST.dlq_subject, b"not json")
    poison.ack.assert_awaited_once()
    good.ack.assert_awaited_once()


async def test_a_message_whose_processing_raises_does_not_stop_the_next():
    first, second = _Msg(_event()), _Msg(_event())

    async def _process(msg, js, subscription):
        if msg is first:
            raise RuntimeError("escaped")
        await msg.ack()

    await process_durable_batch([first, second], None, FIRST, _process, ack_wait=30)

    second.ack.assert_awaited_once()


# --- run_durable_consumer: a start that succeeds -----------------------------------


async def test_a_good_start_configures_binds_and_runs_every_durable(monkeypatch, caplog):
    msg = _Msg(_event())
    js = _JetStream(subs_by_subject={SECOND.subject: _Subscription([msg])})
    conn = _Connection(js)
    connector = _Connector(conn)
    app = _app()
    processed: list = []

    async def _process(m, js_, subscription):
        processed.append((m, js_, subscription))
        await m.ack()

    with caplog.at_level(logging.INFO, logger=_LOG.name):
        started = await _start(app, connector, monkeypatch, process=_process, ack_wait=12)
    try:
        assert started is True
        assert connector.urls == [_URL]
        assert app.state.nats is conn
        for sub in SUBSCRIPTIONS:
            # Created or updated before the one bind (issue #895), on its own stream.
            assert [op for op, d in js.durable_calls if d == sub.durable] == [
                "add_consumer",
                "pull_subscribe",
            ]
            stream, config = js.configs[sub.durable]
            assert stream == sub.stream
            assert (config.durable_name, config.filter_subject) == (sub.durable, sub.subject)
            assert (config.max_deliver, config.ack_wait, config.backoff) == (MAX_DELIVER, 12, None)
            assert not getattr(app.state, sub.task_attr).done()
        await _hang_guard(_until(lambda: msg.ack.await_count))
        assert processed == [(msg, js, SECOND)]
        assert _lines(caplog) == [_STARTED]
        assert not hasattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_every_fetch_asks_for_one_message(monkeypatch):
    sub = _Subscription([_Msg(_event())])
    js = _JetStream(subs_by_subject={FIRST.subject: sub})
    app = _app()
    await _start(app, _Connector(_Connection(js)), monkeypatch)
    try:
        await _hang_guard(_until(lambda: len(sub.batch_calls) >= 3))
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert set(sub.batch_calls) == {1}


async def test_every_fetch_waits_the_fetch_timeout_it_is_handed(monkeypatch):
    timeouts: list[float] = []

    class _Recording(_Subscription):
        async def fetch(self, batch, timeout=None):
            timeouts.append(timeout)
            return await super().fetch(batch, timeout)

    sub = _Recording()
    app = _app()
    await _start(
        app,
        _Connector(_Connection(_JetStream(subs_by_subject={FIRST.subject: sub}))),
        monkeypatch,
        fetch_timeout=0.25,
    )
    try:
        await _hang_guard(_until(lambda: len(timeouts) >= 3))
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert set(timeouts) == {0.25}


async def test_a_fetch_error_pauses_the_fetch_timeout_before_the_next_fetch(monkeypatch):
    """A fetch that keeps failing is not a hot loop: after each error the loop
    waits `fetch_timeout` before it fetches again."""

    class _Broken(_Subscription):
        async def fetch(self, batch, timeout=None):
            self.batch_calls.append(batch)
            await asyncio.sleep(0)
            raise RuntimeError("broker gone")

    sub = _Broken()
    pauses: list[float] = []
    paused = asyncio.Event()
    release = asyncio.Event()

    async def _pause(seconds):
        pauses.append(seconds)
        paused.set()
        await release.wait()

    app = _app()
    await _start(
        app,
        _Connector(_Connection(_JetStream(subs_by_subject={FIRST.subject: sub}))),
        monkeypatch,
        fetch_timeout=0.25,
        fetch_error_sleep=_pause,
    )
    try:
        await _hang_guard(paused.wait())
        for _ in range(20):
            await asyncio.sleep(0)
        # Held in the pause: no second fetch.
        assert (len(sub.batch_calls), pauses) == (1, [0.25])
        release.set()
        await _hang_guard(_until(lambda: len(sub.batch_calls) >= 2))
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_a_fetch_error_is_logged_and_the_loop_fetches_again(monkeypatch, caplog):
    class _Flaky(_Subscription):
        async def fetch(self, batch, timeout=None):
            if not self.batch_calls:
                self.batch_calls.append(batch)
                raise RuntimeError(_EXC_TEXT)
            return await super().fetch(batch, timeout)

    sub = _Flaky()
    js = _JetStream(subs_by_subject={FIRST.subject: sub})
    app = _app()
    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(app, _Connector(_Connection(js)), monkeypatch)
        try:
            await _hang_guard(_until(lambda: len(sub.batch_calls) >= 2))
            assert not app.state.first_task.done()
        finally:
            await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert _lines(caplog) == [f"NATS pull fetch failed for {FIRST.subject}; will retry"]


# --- stop_durable_consumer -------------------------------------------------------


async def test_stop_with_no_message_in_flight_stops_every_loop_and_closes(monkeypatch):
    js = _JetStream()
    conn = _Connection(js)
    app = _app()
    before = asyncio.all_tasks()
    await _start(app, _Connector(conn), monkeypatch)
    tasks = [getattr(app.state, sub.task_attr) for sub in SUBSCRIPTIONS]

    await _hang_guard(stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG))

    assert all(task.cancelled() for task in tasks)
    assert conn.closed
    assert not {t for t in asyncio.all_tasks() - before if t is not asyncio.current_task()}


async def test_stop_mid_message_neither_settles_it_nor_hangs(monkeypatch):
    """The message is left unacked, so the server redelivers it after ack_wait:
    shutdown does not drop it, and it does not wait for the handler to finish."""
    msg = _Msg(_event())
    js = _JetStream(subs_by_subject={FIRST.subject: _Subscription([msg])})
    app = _app()
    entered = asyncio.Event()

    async def _process(m, js_, subscription):
        entered.set()
        await asyncio.Event().wait()

    before = asyncio.all_tasks()
    await _start(app, _Connector(_Connection(js)), monkeypatch, process=_process)
    await _hang_guard(entered.wait())

    await _hang_guard(stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG))

    msg.ack.assert_not_awaited()
    msg.nak.assert_not_awaited()
    assert app.state.first_task.cancelled()
    # The heartbeat task of the interrupted batch is gone too.
    assert not {t for t in asyncio.all_tasks() - before if t is not asyncio.current_task()}


async def test_stop_before_any_start_is_a_noop():
    await stop_durable_consumer(_app(), subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_stop_logs_a_close_failure_and_returns(caplog):
    app = _app()
    app.state.nats = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("gone")))

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert _lines(caplog) == ["Failed to close NATS connection"]


# --- the retry of a failed first connect or setup (#1593 option 1) -----------------


def test_the_retry_waits_double_from_the_first_delay_up_to_the_cap():
    delays = consumer_start_retry_delays(1, 60)
    assert [next(delays) for _ in range(10)] == [1, 2, 4, 8, 16, 32, 60, 60, 60, 60]


@pytest.mark.parametrize("first, cap", [(0, 60), (-1, 60), (5, 4)])
def test_a_retry_schedule_without_0_lt_first_le_cap_is_refused(first, cap):
    with pytest.raises(ValueError, match="0 < first delay <= cap"):
        consumer_start_retry_delays(first, cap)


async def test_a_bad_retry_schedule_is_refused_before_any_connect(monkeypatch):
    connector = _Connector(_Connection(_JetStream()))
    with pytest.raises(ValueError):
        await _start(_app(), connector, monkeypatch, first=10, cap=1)
    assert connector.urls == []


async def test_a_failed_connect_is_retried_with_backoff_until_it_connects(monkeypatch, caplog):
    js = _JetStream()
    conn = _Connection(js)
    failures = [OSError(_EXC_TEXT) for _ in range(3)]
    connector = _Connector(conn, failures=failures)
    sleeps = _Sleeps()
    app = _app()

    with caplog.at_level(logging.INFO, logger=_LOG.name):
        started = await _start(app, connector, monkeypatch, sleeps=sleeps)
        retry = getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
        await _hang_guard(retry)
    try:
        assert started is False
        # Attempt 1 inline, then three retries: the waits double from the first.
        assert len(connector.urls) == 4
        assert sleeps.waits == [1, 2, 4]
        assert app.state.nats is conn
        assert all(not getattr(app.state, s.task_attr).done() for s in SUBSCRIPTIONS)
        # One line for the three failures of one class, then the started line.
        assert _lines(caplog) == [_connect_line("OSError"), _STARTED]
        assert all(r.exc_info is None for r in caplog.records)
        assert "tok3n-value" not in caplog.text
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_the_retry_wait_never_exceeds_the_cap(monkeypatch):
    connector = _Connector(_Connection(_JetStream()), failures=[OSError() for _ in range(9)])
    sleeps = _Sleeps()
    app = _app()

    await _start(app, connector, monkeypatch, sleeps=sleeps, first=1, cap=60)
    await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert sleeps.waits == [1, 2, 4, 8, 16, 32, 60, 60, 60]


async def test_a_different_failure_class_is_logged_again(monkeypatch, caplog):
    failures = [OSError(), OSError(), TimeoutError(), OSError()]
    connector = _Connector(_Connection(_JetStream()), failures=failures)
    app = _app()

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(app, connector, monkeypatch)
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert [line.split(";")[0] for line in _lines(caplog)] == [
        "NATS connect failed (OSError)",
        "NATS connect failed (TimeoutError)",
    ]


async def test_a_failed_setup_retries_only_the_durables_not_running(monkeypatch, caplog):
    js = _JetStream(fail_add_consumer={SECOND.durable: [RuntimeError(_EXC_TEXT)] * 2})
    connector = _Connector(_Connection(js))
    sleeps = _Sleeps()
    app = _app()

    with caplog.at_level(logging.INFO, logger=_LOG.name):
        started = await _start(app, connector, monkeypatch, sleeps=sleeps)
        first_task = app.state.first_task
        assert not hasattr(app.state, "second_task")
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    try:
        assert started is False
        # The connection is kept: one connect for the whole start.
        assert connector.urls == [_URL]
        assert [op for op, d in js.durable_calls if d == FIRST.durable] == [
            "add_consumer",
            "pull_subscribe",
        ]
        assert app.state.first_task is first_task and not first_task.done()
        assert not app.state.second_task.done()
        assert sleeps.waits == [1, 2]
        assert _lines(caplog) == [
            "NATS consumer setup failed for durable second-consumer on stream S2 "
            "(RuntimeError); not running: second-consumer; still running: first-consumer. "
            "The connection is kept, and the setup of each consumer not running is retried "
            "in this process at intervals that start at 1s and double up to 60s, until it "
            "succeeds or the service stops; a later attempt that fails the same way is not "
            "logged again, but while the start keeps failing a reminder is logged at the "
            "first failed attempt 300s or more after the first failure or the last reminder; "
            "events published to their streams meanwhile wait there, kept up to each "
            "stream's max age, and are processed once these consumers start",
            _STARTED,
        ]
        assert "tok3n-value" not in caplog.text
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_an_attempt_that_makes_progress_restarts_the_backoff(monkeypatch):
    js = _JetStream(fail_add_consumer={FIRST.durable: [RuntimeError(), RuntimeError()]})
    connector = _Connector(_Connection(js), failures=[OSError(), OSError()])
    sleeps = _Sleeps()
    app = _app()

    await _start(app, connector, monkeypatch, sleeps=sleeps)
    await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    # Connect fails inline and on retry 1; retry 2 connects (progress) but the
    # setup fails, so retry 3 waits the first delay again; retry 3 fails the same
    # way (no progress), retry 4 starts everything.
    assert sleeps.waits == [1, 2, 1, 2]


async def test_stop_during_a_retry_wait_returns_and_nothing_connects_after(monkeypatch):
    connector = _Connector(_Connection(_JetStream()), failures=[OSError()])
    sleeps = _Sleeps(block_at=1)
    app = _app()

    await _start(app, connector, monkeypatch, sleeps=sleeps)
    retry = getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
    await _hang_guard(sleeps.blocked.wait())

    await _hang_guard(stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG))

    assert retry.cancelled()
    assert sleeps.waits == [1]
    await asyncio.sleep(0)
    assert connector.urls == [_URL]
    assert not hasattr(app.state, "nats")


async def test_stop_during_a_retried_connect_returns_with_nothing_running(monkeypatch):
    connector = _Connector(_Connection(_JetStream()), failures=[OSError()], block_on_call=2)
    app = _app()

    await _start(app, connector, monkeypatch)
    retry = getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
    await _hang_guard(connector.entered.wait())

    await _hang_guard(stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG))

    assert retry.cancelled()
    assert not hasattr(app.state, "nats")
    assert not hasattr(app.state, "first_task")


async def test_a_cancelled_inline_attempt_propagates_and_leaves_no_retry(monkeypatch):
    connector = _Connector(_Connection(_JetStream()), failures=[asyncio.CancelledError()])
    app = _app()

    with pytest.raises(asyncio.CancelledError):
        await _start(app, connector, monkeypatch)

    assert not hasattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)


class _Crash(BaseException):
    """Not an `Exception`: the retry does not catch it, so its task ends with it."""


async def test_a_retry_that_crashes_is_logged_by_class_and_stop_still_closes(monkeypatch, caplog):
    js = _JetStream(fail_add_consumer={FIRST.durable: [RuntimeError(), _Crash(_EXC_TEXT)]})
    conn = _Connection(js)
    app = _app()

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        await _start(app, _Connector(conn), monkeypatch)
        retry = getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
        await _hang_guard(asyncio.wait([retry]))
        assert isinstance(retry.exception(), _Crash)
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    crashed = [r for r in caplog.records if getattr(r, "action", None) == TASK_CRASHED_ACTION]
    assert [r.getMessage() for r in crashed] == [
        "Background task NATS consumer start retry ended with _Crash"
    ]
    assert "tok3n-value" not in caplog.text
    assert conn.closed


async def test_only_a_retried_connect_is_quieted(monkeypatch):
    """The inline connect logs as the client always did; each retried connect
    asks `connect_nats` not to log the client's traceback per failed try."""
    connector = _Connector(_Connection(_JetStream()), failures=[OSError(), OSError()])
    app = _app()

    await _start(app, connector, monkeypatch)
    await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert connector.kwargs == [{}, {"quiet_first_connect": True}, {"quiet_first_connect": True}]


async def test_a_setup_failure_is_logged_once_per_durable(monkeypatch, caplog):
    """The setup line's once-per-class key includes the durable: the same error
    class on another durable is logged again."""
    js = _JetStream(
        fail_add_consumer={FIRST.durable: [RuntimeError()], SECOND.durable: [RuntimeError()]}
    )
    app = _app()

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(app, _Connector(_Connection(js)), monkeypatch)
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    assert [line.split(";")[0] for line in _lines(caplog)] == [
        "NATS consumer setup failed for durable first-consumer on stream S1 (RuntimeError)",
        "NATS consumer setup failed for durable second-consumer on stream S2 (RuntimeError)",
    ]


async def test_a_stream_check_failure_is_logged_once_per_stream(monkeypatch, caplog):
    """A stream check that fails on every attempt is logged once for each stream,
    not once per attempt; the setup goes on after it."""
    js = _JetStream(
        fail_stream_info=RuntimeError(_EXC_TEXT),
        fail_add_consumer={FIRST.durable: [RuntimeError(), RuntimeError()]},
    )
    app = _app()

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(app, _Connector(_Connection(js)), monkeypatch)
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    # Three attempts checked S1, the last one S2 too.
    assert js.stream_checks == ["S1", "S1", "S1", "S2"]
    stream_lines = [line for line in _lines(caplog) if line.startswith("JetStream stream")]
    assert stream_lines == [
        "JetStream stream S1 could not be checked or created (RuntimeError); the consumer "
        "setup on it goes ahead, and fails if the stream is missing",
        "JetStream stream S2 could not be checked or created (RuntimeError); the consumer "
        "setup on it goes ahead, and fails if the stream is missing",
    ]
    assert "tok3n-value" not in caplog.text


def _reminder_line(seconds: int, error_class: str) -> str:
    return (
        f"NATS consumers still not running {seconds} seconds after the first failed start: "
        f"first-consumer, second-consumer. The latest attempt failed ({error_class}); the "
        "start is still retried in this process"
    )


async def test_a_reminder_is_logged_at_the_interval_until_the_start_succeeds(monkeypatch, caplog):
    """While the retry keeps failing, the first failed attempt 300 s or more (by
    the injected clock) after the first failure, then after the last reminder,
    logs one reminder naming the durables not running, the seconds since the
    first failure, and the latest error's class; none follows the start."""
    clock = _Clock()
    sleeps = _Sleeps(clock=clock)
    # Retry k fails with failures[k]; the waits 1, 2, 4, ..., 32, then 60 put
    # retry 10 at 303 s, retry 15 at 603 s, and retry 16 (which connects) at 663 s.
    failures = [OSError(_EXC_TEXT) for _ in range(10)] + [TimeoutError() for _ in range(6)]
    connector = _Connector(_Connection(_JetStream()), failures=failures)
    app = _app()

    with caplog.at_level(logging.INFO, logger=_LOG.name):
        await _start(app, connector, monkeypatch, sleeps=sleeps, clock=clock)
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    try:
        assert len(connector.urls) == 17
        assert _lines(caplog) == [
            _connect_line("OSError"),
            _connect_line("TimeoutError"),
            _reminder_line(303, "TimeoutError"),
            _reminder_line(603, "TimeoutError"),
            _STARTED,
        ]
        assert [r.levelno for r in caplog.records if r.name == _LOG.name][:4] == [
            logging.WARNING
        ] * 4
        assert all(r.exc_info is None for r in caplog.records)
        assert "tok3n-value" not in caplog.text
        assert "broker:4222" not in caplog.text
    finally:
        await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)


async def test_a_reminder_names_only_the_durables_still_not_running(monkeypatch, caplog):
    clock = _Clock()
    js = _JetStream(fail_add_consumer={SECOND.durable: [RuntimeError()] * 3})
    app = _app()

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(
            app,
            _Connector(_Connection(js)),
            monkeypatch,
            sleeps=_Sleeps(clock=clock),
            clock=clock,
            reminder=2,
        )
        await _hang_guard(getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR))
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG)

    # Waits 1, 2: retry 1 at 1 s (no reminder), retry 2 at 3 s (reminder).
    assert [line for line in _lines(caplog) if line.startswith("NATS consumers still")] == [
        "NATS consumers still not running 3 seconds after the first failed start: "
        "second-consumer. The latest attempt failed (RuntimeError); the start is still "
        "retried in this process"
    ]


async def test_stop_ends_the_reminders(monkeypatch, caplog):
    clock = _Clock()
    sleeps = _Sleeps(block_at=4, clock=clock)
    connector = _Connector(_Connection(_JetStream()), failures=[OSError()] * 10)
    app = _app()

    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await _start(app, connector, monkeypatch, sleeps=sleeps, clock=clock, reminder=1)
        retry = getattr(app.state, jetstream.CONSUMER_START_RETRY_TASK_ATTR)
        await _hang_guard(sleeps.blocked.wait())
        reminders = [line for line in _lines(caplog) if line.startswith("NATS consumers still")]
        await _hang_guard(stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=_LOG))
        clock.now += 3600
        for _ in range(20):
            await asyncio.sleep(0)

    # Retries 1 to 3 failed before the fourth wait blocked; each was 1 s or more
    # after the last reminder.
    assert len(reminders) == 3
    assert retry.cancelled()
    assert [line for line in _lines(caplog) if line.startswith("NATS consumers still")] == (
        reminders
    )


async def test_a_bad_reminder_interval_is_refused_before_any_connect(monkeypatch):
    connector = _Connector(_Connection(_JetStream()))
    with pytest.raises(ValueError, match="reminder needs a positive interval"):
        await _start(_app(), connector, monkeypatch, reminder=0)
    assert connector.urls == []
