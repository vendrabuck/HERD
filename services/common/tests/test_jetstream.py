"""Unit tests for herd_common.jetstream (issue #620).

ensure_stream: covers the add-then-fall-back-to-update contract for the
owning producer. A fresh create never calls update_stream, an identical
config succeeds via add_stream alone, a changed config (BadRequestError with
the JetStream "stream name already in use with a different configuration"
code) triggers exactly one update_stream call with the same config, a
BadRequestError carrying a different err_code propagates instead of being
swallowed, a non-BadRequestError propagates unchanged, and
max_age_seconds=None (or 0) yields a StreamConfig with no max_age.

ensure_stream_exists: covers the presence-only contract for a non-owning
consumer. An existing stream (stream_info succeeds) never calls add_stream;
a NotFoundError from stream_info triggers exactly one add_stream with the
given name/subjects and no max_age; any other stream_info exception
propagates; an add_stream failure on the create path propagates too.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from herd_common.jetstream import (
    JS_STREAM_NAME_IN_USE,
    decode_event_object,
    ensure_consumer,
    ensure_stream,
    ensure_stream_exists,
    nak_delay,
    parse_nak_backoff_schedule,
)
from nats.js.errors import BadRequestError, NotFoundError


def _make_js(add_stream_error: Exception | None = None) -> AsyncMock:
    js = AsyncMock()
    if add_stream_error is not None:
        js.add_stream.side_effect = add_stream_error
    return js


@pytest.mark.asyncio
async def test_fresh_create_calls_add_stream_once_and_never_update_stream():
    js = _make_js()

    await ensure_stream(
        js, name="HERD_RESERVATIONS", subjects=["herd.reservations.*"], max_age_seconds=604800
    )

    js.add_stream.assert_awaited_once()
    js.update_stream.assert_not_called()


@pytest.mark.asyncio
async def test_identical_config_add_stream_succeeds_is_a_noop_for_update():
    """add_stream succeeding at all (identical or first-time config) means no update_stream call."""
    js = _make_js()

    await ensure_stream(js, name="HERD_HEALTH", subjects=["herd.health.*"], max_age_seconds=None)

    js.add_stream.assert_awaited_once()
    js.update_stream.assert_not_called()


@pytest.mark.asyncio
async def test_stream_name_in_use_error_triggers_exactly_one_update_stream_with_same_config():
    err = BadRequestError(
        code=400, err_code=JS_STREAM_NAME_IN_USE, description="stream name already in use"
    )
    js = _make_js(add_stream_error=err)

    await ensure_stream(js, name="HERD_DLQ", subjects=["herd.*.dlq.>"], max_age_seconds=3600)

    js.add_stream.assert_awaited_once()
    js.update_stream.assert_awaited_once()
    add_config = js.add_stream.await_args.args[0]
    update_config = js.update_stream.await_args.args[0]
    assert add_config == update_config
    assert update_config.name == "HERD_DLQ"
    assert update_config.subjects == ["herd.*.dlq.>"]
    assert update_config.max_age == 3600


@pytest.mark.asyncio
async def test_bad_request_error_with_different_err_code_propagates():
    err = BadRequestError(code=400, err_code=99999, description="some other bad request")
    js = _make_js(add_stream_error=err)

    with pytest.raises(BadRequestError):
        await ensure_stream(
            js, name="HERD_RESERVATIONS", subjects=["herd.reservations.*"], max_age_seconds=None
        )

    js.update_stream.assert_not_called()


@pytest.mark.asyncio
async def test_non_bad_request_error_propagates():
    js = _make_js(add_stream_error=RuntimeError("connection reset"))

    with pytest.raises(RuntimeError):
        await ensure_stream(
            js, name="HERD_RESERVATIONS", subjects=["herd.reservations.*"], max_age_seconds=None
        )

    js.update_stream.assert_not_called()


@pytest.mark.asyncio
async def test_max_age_seconds_none_yields_config_with_no_max_age():
    js = _make_js()

    await ensure_stream(js, name="HERD_HEALTH", subjects=["herd.health.*"], max_age_seconds=None)

    config = js.add_stream.await_args.args[0]
    assert config.max_age is None


@pytest.mark.asyncio
async def test_max_age_seconds_zero_yields_config_with_no_max_age():
    """0 means no cap (config.py convention), same as None."""
    js = _make_js()

    await ensure_stream(js, name="HERD_HEALTH", subjects=["herd.health.*"], max_age_seconds=0)

    config = js.add_stream.await_args.args[0]
    assert config.max_age is None


def _make_js_for_exists(
    stream_info_error: Exception | None = None, add_stream_error: Exception | None = None
) -> AsyncMock:
    js = AsyncMock()
    if stream_info_error is not None:
        js.stream_info.side_effect = stream_info_error
    if add_stream_error is not None:
        js.add_stream.side_effect = add_stream_error
    return js


@pytest.mark.asyncio
async def test_ensure_stream_exists_existing_stream_never_calls_add_stream():
    js = _make_js_for_exists()

    await ensure_stream_exists(js, name="HERD_HEALTH", subjects=["herd.health.*"])

    js.stream_info.assert_awaited_once_with("HERD_HEALTH")
    js.add_stream.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_stream_exists_not_found_triggers_one_add_stream_with_no_max_age():
    err = NotFoundError(code=404, description="stream not found")
    js = _make_js_for_exists(stream_info_error=err)

    await ensure_stream_exists(js, name="HERD_DLQ", subjects=["herd.*.dlq.>"])

    js.add_stream.assert_awaited_once()
    config = js.add_stream.await_args.args[0]
    assert config.name == "HERD_DLQ"
    assert config.subjects == ["herd.*.dlq.>"]
    assert config.max_age is None


@pytest.mark.asyncio
async def test_ensure_stream_exists_other_stream_info_error_propagates():
    js = _make_js_for_exists(stream_info_error=RuntimeError("connection reset"))

    with pytest.raises(RuntimeError):
        await ensure_stream_exists(js, name="HERD_HEALTH", subjects=["herd.health.*"])

    js.add_stream.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_stream_exists_add_stream_failure_propagates():
    err = NotFoundError(code=404, description="stream not found")
    js = _make_js_for_exists(stream_info_error=err, add_stream_error=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await ensure_stream_exists(js, name="HERD_RESERVATIONS", subjects=["herd.reservations.*"])


# --- nak_delay / parse_nak_backoff_schedule / ensure_consumer (issue #895) ---


@pytest.mark.parametrize(
    "num_delivered,expected",
    [
        (1, 1),
        (2, 5),
        (3, 15),
        (4, 60),
        (5, 120),
    ],
)
def test_nak_delay_maps_each_delivery_to_its_schedule_entry(num_delivered, expected):
    schedule = [1, 5, 15, 60, 120]
    assert nak_delay(num_delivered, schedule) == expected


def test_nak_delay_clamps_num_delivered_past_schedule_length():
    schedule = [1, 5, 15, 60, 120]
    assert nak_delay(6, schedule) == 120
    assert nak_delay(1000, schedule) == 120


@pytest.mark.parametrize("num_delivered", [0, -1, None])
def test_nak_delay_falls_back_to_first_entry_for_non_positive_or_missing(num_delivered):
    schedule = [1, 5, 15, 60, 120]
    assert nak_delay(num_delivered, schedule) == 1


def test_nak_delay_empty_schedule_raises():
    with pytest.raises(ValueError, match="must not be empty"):
        nak_delay(1, [])


def test_parse_nak_backoff_schedule_from_comma_string():
    assert parse_nak_backoff_schedule("1,5,15,60,120") == [1, 5, 15, 60, 120]


def test_parse_nak_backoff_schedule_strips_whitespace():
    assert parse_nak_backoff_schedule(" 1 , 5 ,15") == [1, 5, 15]


def test_parse_nak_backoff_schedule_rejects_empty_string():
    with pytest.raises(ValueError, match="non-empty"):
        parse_nak_backoff_schedule("")


def test_parse_nak_backoff_schedule_rejects_empty_entry():
    with pytest.raises(ValueError, match="non-empty"):
        parse_nak_backoff_schedule("1,,5")


def test_parse_nak_backoff_schedule_rejects_non_integer_entry():
    with pytest.raises(ValueError, match="not an integer"):
        parse_nak_backoff_schedule("1,x,5")


def test_parse_nak_backoff_schedule_rejects_negative_entry():
    with pytest.raises(ValueError, match="non-negative"):
        parse_nak_backoff_schedule("1,-5,15")


@pytest.mark.parametrize(
    "value",
    [5, 5.0, True, [1, 5, 15], ("1", "5"), {"1": 5}, None, b"1,5,15"],
    ids=["int", "float", "bool", "list", "tuple", "dict", "none", "bytes"],
)
def test_parse_nak_backoff_schedule_refuses_a_value_that_is_not_text(value):
    """Issue #1872: anything but a str is a ValueError naming the type, never an
    AttributeError or TypeError from a string method, so a Settings validator that
    hands the parser its raw input still refuses with a ValidationError."""
    with pytest.raises(ValueError) as exc:
        parse_nak_backoff_schedule(value)

    assert type(exc.value) is ValueError
    assert str(exc.value) == (
        "NATS NAK backoff schedule must be text, a comma-separated list of "
        f"non-negative integers such as '1,5,15,60,120', not {type(value).__name__}"
    )


def test_parse_nak_backoff_schedule_refusal_inside_a_before_validator_names_the_field():
    """The parser's refusal is what a fourth consumer would get if it ran the parser
    on the raw input (`mode="before"`): a ValidationError located at its field."""
    from pydantic import BaseModel, ValidationError, field_validator

    class Consumer(BaseModel):
        nats_nak_backoff_seconds: str = "1,5,15,60,120"

        @field_validator("nats_nak_backoff_seconds", mode="before")
        @classmethod
        def _check(cls, v: object) -> str:
            return ",".join(str(n) for n in parse_nak_backoff_schedule(v))

    with pytest.raises(ValidationError) as exc:
        Consumer(nats_nak_backoff_seconds=5)

    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [
        (("nats_nak_backoff_seconds",), "value_error")
    ]


@pytest.mark.asyncio
async def test_ensure_consumer_sets_name_durable_name_filter_subject_and_calls_add_consumer():
    js = AsyncMock()
    config = SimpleNamespace(filter_subject=None, filter_subjects=None)

    await ensure_consumer(
        js,
        stream="HERD_RESERVATIONS",
        subject="herd.reservations.*",
        durable="my-durable",
        config=config,
    )

    assert config.name == "my-durable"
    assert config.durable_name == "my-durable"
    assert config.filter_subject == "herd.reservations.*"
    js.add_consumer.assert_awaited_once_with("HERD_RESERVATIONS", config=config)


@pytest.mark.asyncio
async def test_ensure_consumer_does_not_overwrite_an_already_set_filter_subject():
    js = AsyncMock()
    config = SimpleNamespace(filter_subject="herd.reservations.created", filter_subjects=None)

    await ensure_consumer(
        js,
        stream="HERD_RESERVATIONS",
        subject="herd.reservations.*",
        durable="my-durable",
        config=config,
    )

    assert config.filter_subject == "herd.reservations.created"


@pytest.mark.asyncio
async def test_ensure_consumer_tolerates_a_config_double_missing_filter_subject_attrs():
    """A minimal test double (e.g. a fake ConsumerConfig storing only **kwargs)
    need not predefine filter_subject/filter_subjects; ensure_consumer must
    read them with a default rather than raising AttributeError."""

    class _MinimalConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    js = AsyncMock()
    config = _MinimalConfig(max_deliver=5, ack_wait=30)

    await ensure_consumer(
        js,
        stream="HERD_RESERVATIONS",
        subject="herd.reservations.*",
        durable="my-durable",
        config=config,
    )

    assert config.name == "my-durable"
    assert config.durable_name == "my-durable"
    assert config.filter_subject == "herd.reservations.*"
    js.add_consumer.assert_awaited_once_with("HERD_RESERVATIONS", config=config)


# --- keep_messages_alive / process_batch_with_heartbeat (issue #911) --------


class _BeatMsg:
    def __init__(self, fail=False):
        self.beats = 0
        self._fail = fail

    async def in_progress(self):
        self.beats += 1
        if self._fail:
            raise RuntimeError("broker hiccup")


@pytest.mark.asyncio
async def test_keep_messages_alive_heartbeats_until_settled_or_cancelled():
    import asyncio

    from herd_common.jetstream import keep_messages_alive

    m1, m2 = _BeatMsg(), _BeatMsg()
    in_flight = [m1, m2]
    task = asyncio.create_task(keep_messages_alive(in_flight, 0.01))
    await asyncio.sleep(0.06)
    assert m1.beats >= 1 and m2.beats >= 1

    in_flight.remove(m1)
    frozen, before = m1.beats, m2.beats
    await asyncio.sleep(0.06)
    assert m1.beats == frozen
    assert m2.beats > before

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    after = m2.beats
    await asyncio.sleep(0.05)
    assert m2.beats == after


@pytest.mark.asyncio
async def test_keep_messages_alive_swallows_in_progress_errors():
    import asyncio

    from herd_common.jetstream import keep_messages_alive

    good = _BeatMsg()
    task = asyncio.create_task(keep_messages_alive([_BeatMsg(fail=True), good], 0.01))
    await asyncio.sleep(0.06)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert good.beats >= 1


@pytest.mark.asyncio
async def test_process_batch_settles_in_order_and_survives_a_raising_message():
    import asyncio

    from herd_common.jetstream import process_batch_with_heartbeat

    seen = []
    msgs = [_BeatMsg(), _BeatMsg(), _BeatMsg()]

    async def process_one(msg):
        seen.append(msg)
        if msg is msgs[0]:
            raise RuntimeError("boom")
        await asyncio.sleep(0.03)

    before = asyncio.all_tasks()
    await process_batch_with_heartbeat(msgs, process_one, 0.01)

    assert seen == msgs
    assert msgs[2].beats >= 1
    assert not (asyncio.all_tasks() - before - {asyncio.current_task()})


@pytest.mark.asyncio
async def test_process_batch_cancelled_mid_message_leaks_no_task():
    import asyncio

    from herd_common.jetstream import process_batch_with_heartbeat

    msg = _BeatMsg()
    started = asyncio.Event()

    async def process_one(_msg):
        started.set()
        await asyncio.sleep(10)

    before = asyncio.all_tasks()
    task = asyncio.create_task(process_batch_with_heartbeat([msg], process_one, 0.01))
    await started.wait()
    await asyncio.sleep(0.04)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert msg.beats >= 1
    assert not (asyncio.all_tasks() - before - {asyncio.current_task()})


@pytest.mark.asyncio
async def test_process_batch_cancel_while_stopping_heartbeat_still_propagates():
    """A cancel that lands while the batch helper awaits its heartbeat's
    shutdown must not be swallowed (it would leave a consumer loop running
    after stop_nats_consumer cancelled it, hanging shutdown)."""
    import asyncio

    from herd_common.jetstream import process_batch_with_heartbeat

    async def process_one(_msg):
        raise AssertionError("empty batch")

    task = asyncio.create_task(process_batch_with_heartbeat([], process_one, 0.01))
    await asyncio.sleep(0)  # task is now parked in the heartbeat shutdown
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- heartbeat_interval / validate_ack_wait_seconds (issue #944) -------------


@pytest.mark.parametrize(
    "ack_wait, expected",
    [(30, 15.0), (4, 2.0), (3, 1.5), (2, 1.0)],
)
def test_heartbeat_interval_is_exactly_half_of_ack_wait(ack_wait, expected):
    from herd_common.jetstream import heartbeat_interval

    assert heartbeat_interval(ack_wait) == expected


def test_heartbeat_interval_never_floors_to_zero_at_the_minimum_ack_wait():
    from herd_common.jetstream import MIN_ACK_WAIT_SECONDS, heartbeat_interval

    assert 0 < heartbeat_interval(MIN_ACK_WAIT_SECONDS) < MIN_ACK_WAIT_SECONDS


def test_validate_ack_wait_accepts_the_minimum_and_above():
    from herd_common.jetstream import MIN_ACK_WAIT_SECONDS, validate_ack_wait_seconds

    assert validate_ack_wait_seconds(MIN_ACK_WAIT_SECONDS) == MIN_ACK_WAIT_SECONDS
    assert validate_ack_wait_seconds(30) == 30


@pytest.mark.parametrize("bad", [1, 0, -1])
def test_validate_ack_wait_refuses_below_the_minimum_with_pinned_wording(bad):
    from herd_common.jetstream import validate_ack_wait_seconds

    with pytest.raises(ValueError) as exc:
        validate_ack_wait_seconds(bad)

    assert str(exc.value) == f"NATS_ACK_WAIT_SECONDS must be at least 2 seconds, got {bad}"


@pytest.mark.parametrize(
    "body, expected",
    [
        (b'{"event": "x"}', {"event": "x"}),
        (b"{}", {}),
        (b"null", None),
        (b"5", None),
        (b"[1]", None),
        (b'"text"', None),
        (b"true", None),
        (b"not json", None),
        (b"\xff\xfe", None),
    ],
)
def test_decode_event_object_accepts_only_json_objects(body, expected):
    """Issue #1074: anything but a JSON object is poison (None)."""
    assert decode_event_object(body) == expected
