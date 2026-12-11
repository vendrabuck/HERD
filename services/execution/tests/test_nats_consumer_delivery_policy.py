"""The execution consumer's delivery policy, as WIRE-CONSUME-1, -2, -9, -10 and -11 state it.

- The durable redelivers a message at most five times, and the consumer dead-letters a
  failing message at exactly that delivery: the server's count and the consumer's
  count are the same number, so a message is never redelivered past the point where
  the consumer would have given up, and never given up while the server would still
  redeliver it.
- A message with no delivery count (no metadata, a count of None or 0) is a first
  delivery: it gets the schedule's first delay and its log line says delivery 1.
- The loop fetches with a 5 second wait and pauses 5 seconds after a failed fetch,
  and every database session it hands the handler comes from the service's session
  maker and is closed when the handler is done.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# app.main calls setup_logging at import, which clears the root handlers; import it
# here, before caplog installs its handler.
from app import main as _main  # noqa: F401
from app.services import nats_consumer
from app.services.nats_consumer import (
    NATS_NAK_BACKOFF_SECONDS,
    process_reservation_message,
)
from app.services.wiring.upstream import PermanentEventError

from tests.test_nats_consumer_full import _patched_nats_modules, _StubTimeoutError

PAYLOAD = json.dumps({"event": "reservation.created"}).encode()


def _msg(meta="absent"):
    """A message with ack and nak. `meta` "absent" gives no metadata attribute at
    all; anything else is the metadata's num_delivered."""
    msg = SimpleNamespace(data=PAYLOAD, ack=AsyncMock(), nak=AsyncMock())
    if meta != "absent":
        msg.metadata = SimpleNamespace(num_delivered=meta)
    return msg


def _js():
    js = MagicMock()
    js.publish = AsyncMock()
    return js


async def _process(msg, exc):
    """Run one message whose handler raises `exc`, with the consumer's default
    max_deliver (no override)."""
    return await process_reservation_message(
        msg, _js(), AsyncMock(side_effect=exc), session_factory=lambda: None
    )


async def _first_dead_lettered_delivery():
    """The first delivery count at which a transiently failing message is
    dead-lettered under the consumer's own default."""
    for n in range(1, 21):
        if await _process(_msg(n), RuntimeError("down")) == "dlq":
            return n
    return None


# --- max_deliver: the server's count and the consumer's count agree -------------


async def test_a_failing_message_is_naked_to_the_fourth_delivery_and_dead_lettered_at_the_fifth():
    for n in range(1, 5):
        msg = _msg(n)
        assert await _process(msg, RuntimeError("down")) == "nak", n
        msg.ack.assert_not_awaited()
    msg = _msg(5)
    assert await _process(msg, RuntimeError("down")) == "dlq"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert await _first_dead_lettered_delivery() == 5


async def test_the_durable_redelivers_exactly_as_often_as_the_consumer_counts():
    """The ConsumerConfig handed to the server carries max_deliver equal to the
    delivery the consumer dead-letters at, and that is five (WIRE-CONSUME-1)."""
    mock_js = AsyncMock()
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    mock_js.pull_subscribe = AsyncMock(return_value=MagicMock())
    mock_nats = MagicMock()
    modules = _patched_nats_modules(mock_nats)
    app = MagicMock()
    with (
        patch.dict("sys.modules", modules),
        patch("app.services.nats_consumer.connect_nats", new=AsyncMock(return_value=mock_nc)),
        patch("app.services.nats_consumer.ensure_stream_exists", new=AsyncMock()),
        patch("app.services.nats_consumer.ensure_consumer", new=AsyncMock()),
        patch("app.services.nats_consumer.process_batch", new=AsyncMock()),
    ):
        assert await nats_consumer.start_nats_consumer(app) is True
        task = app.state.nats_consumer_task
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    server_max_deliver = modules["nats.js.api"].ConsumerConfig.call_args.kwargs.get("max_deliver")
    assert server_max_deliver == await _first_dead_lettered_delivery() == 5


# --- a message without a delivery count is a first delivery ---------------------


@pytest.mark.parametrize("meta", ["absent", None, 0], ids=["no-metadata", "none", "zero"])
async def test_a_transient_failure_without_a_delivery_count_waits_the_first_delay(meta, caplog):
    msg = _msg(meta)
    with caplog.at_level(logging.WARNING):
        assert await _process(msg, RuntimeError("down")) == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    [record] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert record.delivered == 1


@pytest.mark.parametrize("meta", ["absent", None, 0], ids=["no-metadata", "none", "zero"])
async def test_a_permanent_failure_without_a_delivery_count_logs_delivery_one(meta, caplog):
    msg = _msg(meta)
    with caplog.at_level(logging.ERROR):
        assert await _process(msg, PermanentEventError("no free VLAN")) == "dlq"
    [record] = [r for r in caplog.records if getattr(r, "action", None) == "nats_dlq_permanent"]
    assert record.delivered == 1


@pytest.mark.parametrize("n", [2, 3, 4])
async def test_a_permanent_failure_logs_the_delivery_it_failed_on(n, caplog):
    """The permanent branch dead-letters at once whatever the count, and its log
    line carries the real count, not a constant."""
    msg = _msg(n)
    with caplog.at_level(logging.ERROR):
        assert await _process(msg, PermanentEventError("no free VLAN")) == "dlq"
    [record] = [r for r in caplog.records if getattr(r, "action", None) == "nats_dlq_permanent"]
    assert record.delivered == n


# --- the pull loop ----------------------------------------------------------------


class _ScriptedSub:
    """A pull subscription whose fetch follows a script: each step is "error"
    (a broken connection), "idle" (the wait expires) or a list of messages. After
    the script it stays idle. `timeout` defaults to nats-py's own default (5)."""

    def __init__(self, script):
        self.script = list(script)
        self.timeouts = []

    async def fetch(self, batch=1, timeout=5, **_kwargs):
        self.timeouts.append(timeout)
        step = self.script.pop(0) if self.script else "idle"
        await _real_sleep(0)
        if step == "error":
            raise ConnectionError("broker gone")
        if step == "idle":
            raise _StubTimeoutError()
        return step


_real_sleep = asyncio.sleep


async def _run_loop(sub, *, until, process_batch=None):
    """Start the consumer with `sub`, record every asyncio.sleep the loop makes,
    and stop it once `until()` holds (bounded)."""
    mock_js = AsyncMock()
    mock_nc = AsyncMock()
    mock_nc.jetstream = MagicMock(return_value=mock_js)
    mock_js.pull_subscribe = AsyncMock(return_value=sub)
    modules = _patched_nats_modules(MagicMock())
    sleeps = []

    async def recording_sleep(seconds, *args, **kwargs):
        sleeps.append(seconds)
        await _real_sleep(0)

    app = MagicMock()
    with (
        patch.dict("sys.modules", modules),
        patch("app.services.nats_consumer.connect_nats", new=AsyncMock(return_value=mock_nc)),
        patch("app.services.nats_consumer.ensure_stream_exists", new=AsyncMock()),
        patch("app.services.nats_consumer.ensure_consumer", new=AsyncMock()),
        patch("app.services.nats_consumer.process_batch", new=process_batch or AsyncMock()),
    ):
        assert await nats_consumer.start_nats_consumer(app) is True
        task = app.state.nats_consumer_task
        with patch.object(nats_consumer.asyncio, "sleep", new=recording_sleep):
            for _ in range(2000):
                if until():
                    break
                await _real_sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    return sleeps


async def test_every_fetch_waits_five_seconds():
    sub = _ScriptedSub(["idle", [], "idle"])
    await _run_loop(sub, until=lambda: len(sub.timeouts) >= 4)
    assert sub.timeouts and set(sub.timeouts) == {5}


async def test_a_failed_fetch_pauses_five_seconds_before_the_next_fetch():
    """WIRE-CONSUME-2: a fetch error is followed by a 5 second pause, so a broker
    that is down is not polled in a tight loop; an empty wait is not."""
    sub = _ScriptedSub(["error", "idle", "error"])
    sleeps = await _run_loop(sub, until=lambda: len(sub.timeouts) >= 4)
    assert sleeps.count(5) == 2, sleeps


async def test_every_session_handed_to_the_handler_comes_from_the_session_maker_and_is_closed():
    """Every session the loop's factory hands the handler is one the service's session
    maker opened, still open while the handler uses it, and closed once the handler's
    block ends, whether the product closes it itself or through the session's own
    context manager: the fake supports both, and records a close either way."""
    opened = []

    class _Session:
        def __init__(self):
            self.closes = 0
            opened.append(self)

        async def close(self):
            self.closes += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await self.close()

    seen = []

    async def batch(msgs, js, session_factory):
        for _ in range(2):
            async with session_factory() as session:
                assert session.closes == 0
                seen.append(session)
            assert session.closes >= 1

    sub = _ScriptedSub([[object()], [object()]])
    with patch("app.database.AsyncSessionLocal", new=_Session):
        await _run_loop(sub, until=lambda: len(seen) >= 4, process_batch=batch)
    assert len(seen) == 4
    assert seen == opened
    assert all(s.closes >= 1 for s in opened)
