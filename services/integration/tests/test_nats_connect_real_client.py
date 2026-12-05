"""Issue #1083: start_nats_consumer against a broker that is down, with the
REAL nats client (no mock of nats.connect).

Before the fix the connect used max_reconnect_attempts=-1, which nats-py
applies to the FIRST connect as well: the call never returned and never
raised, so the service's lifespan never finished and the logged-and-continue
branch below was unreachable. herd_common.jetstream.connect_nats bounds the
first connect; the bound is shortened here so the test runs in well under a
second.

Issue #1418 pins the warning: it names the consumers that are not running and
says their events wait on the streams, with the exception class name only and
never the URL (which can hold credentials) or a traceback. Issue #1350 retries
the failed start in the background: the warning says so, and a broker that
comes up later starts the consumers with no restart while `/health` keeps
answering.
"""

import asyncio
import functools
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import herd_common.consumer_schema_gate as gate_module
import herd_common.jetstream as jetstream
import nats.errors
import nats.js
import pytest

# app.main calls setup_logging at import, which clears the root handlers; import
# it here, before caplog installs its handler, not inside a test.
from app import main as main_module
from app.config import settings
from app.services.nats_consumer import start_nats_consumer, stop_nats_consumer
from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult
from httpx import ASGITransport, AsyncClient

_SERVICE = "integration"
_DURABLES = "integration-webhooks-consumer, integration-webhooks-health-consumer"
_LOGGER = "app.services.nats_consumer"
_STARTED_LINE = "Integration webhook NATS consumers started (reservations + health)"


def _connect_retry_line(error_class: str, first: str = "1", cap: str = "60") -> str:
    return (
        f"NATS connect failed ({error_class}); not running: {_DURABLES}. The start is "
        f"retried in this process at intervals that start at {first}s and double up to "
        f"{cap}s, until it succeeds or the service stops; a later attempt that fails the "
        "same way is not logged again, but while the start keeps failing a reminder is "
        "logged at the first failed attempt 300s or more after the first failure or the "
        "last reminder; events published to their streams meanwhile wait there, kept up "
        "to each stream's max age, and are processed once these consumers start"
    )


@pytest.mark.asyncio
async def test_start_nats_consumer_returns_when_broker_is_down(monkeypatch, caplog):
    monkeypatch.setattr(jetstream, "NATS_INITIAL_CONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(jetstream, "NATS_RECONNECT_TIME_WAIT_SECONDS", 0.01)
    # A first retry an hour away: this test sees the inline attempt only.
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_FIRST_SECONDS", 3600)
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_MAX_SECONDS", 3600)
    # Port 1 is never served on a test host, so every connect is refused.
    # Userinfo in the URL stands for credentials the warning must never carry.
    monkeypatch.setattr(settings, "nats_url", "nats://herd-user:tok3n-value@127.0.0.1:1")
    app = SimpleNamespace(state=SimpleNamespace())

    with caplog.at_level("WARNING", logger=_LOGGER):
        started = await asyncio.wait_for(start_nats_consumer(app), timeout=10)

    # The failure is reported to the caller too, for the schema gate (issue #1592).
    assert started is False

    records = [r for r in caplog.records if r.name == _LOGGER]
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (
            logging.WARNING,
            _connect_retry_line("NoServersError", first="3600", cap="3600"),
        )
    ]
    assert records[0].exc_info is None
    assert "tok3n-value" not in caplog.text
    assert not hasattr(app.state, "nats")
    assert not hasattr(app.state, "nats_consumer_task")
    # The start is left to the background retry, and the stop ends it (issue #1350).
    retry = app.state.nats_consumer_retry_task
    assert not retry.done()
    await stop_nats_consumer(app)
    assert retry.cancelled()


@pytest.mark.asyncio
async def test_a_deferred_start_with_the_broker_down_never_logs_started(monkeypatch, caplog):
    """Issue #1592, through the lifespan with the real client: the schema gate defers
    the consumer start (a boot before `make migrate`), the tables appear, and the
    deferred start's connect fails. The log holds the deferral, the connect warning,
    and the gate's line that the start did not start every consumer; never a line
    that a consumer started."""
    monkeypatch.setattr(jetstream, "NATS_INITIAL_CONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(jetstream, "NATS_RECONNECT_TIME_WAIT_SECONDS", 0.01)
    # The background retry (issue #1350) waits an hour: no retry runs in this test.
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_FIRST_SECONDS", 3600)
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_MAX_SECONDS", 3600)
    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:1")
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
    app = SimpleNamespace(state=SimpleNamespace())

    with caplog.at_level("INFO"):
        async with main_module.lifespan(app):
            await asyncio.wait_for(app.state.consumer_schema_gate_task, timeout=10)

    ours = [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name in (_LOGGER, "herd_common.consumer_schema_gate")
    ]
    assert [level for level, _ in ours] == [logging.WARNING] * 3
    assert ours[0][1].startswith(f"Service '{_SERVICE}': schema is migration-managed")
    assert ours[1][1].startswith(f"NATS connect failed (NoServersError); not running: {_DURABLES}.")
    assert ours[2][1] == (
        f"Service '{_SERVICE}': schema is ready; the deferred NATS consumer start ran but did "
        "not start every consumer (the warning above names those not running)."
    )
    assert "consumer started" not in caplog.text
    assert "consumers started" not in caplog.text
    # The shutdown stopped the retry the failed start left.
    assert app.state.nats_consumer_retry_task.cancelled()


_INFO = (
    b'INFO {"server_id":"fake","version":"2.10.0","go":"go1.22","host":"127.0.0.1",'
    b'"port":4222,"max_payload":1048576,"proto":1,"headers":true}\r\n'
)


class _FakeBroker:
    """Accepts NATS clients on a fixed port with just enough of the text protocol
    for a handshake (INFO, then PONG for every PING); the same stand-in as
    services/common/tests/test_nats_connect.py. It speaks no JetStream, so the
    test below replaces the JetStream setup calls."""

    def __init__(self, port: int) -> None:
        self.port = port
        self._server: asyncio.base_events.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        writer.write(_INFO)
        await writer.drain()
        try:
            while line := await reader.readline():
                if line.startswith(b"PING"):
                    writer.write(b"PONG\r\n")
                    await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for w in self._writers:
            w.close()
        self._writers.clear()
        await self._server.wait_closed()


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _IdleSubscription:
    async def fetch(self, batch, timeout=None):
        await asyncio.sleep(0.01)
        raise nats.errors.TimeoutError()


async def _wait_for(predicate) -> None:
    # A hang guard only: the condition is an event the test causes, not a timing.
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart(
    monkeypatch, caplog
):
    """Issue #1350 (the #1593 decision), through the lifespan with the real client:
    the broker is down at boot, so the lifespan finishes with the consumers left to
    the background retry; `/health` answers 200 meanwhile (OPS-LIVE-1); once a
    listener comes up on the broker's port, the retry connects and both consumers
    start, with one connect warning however many retries failed the same way, and
    the shutdown stops them and closes the connection. The client's own
    `nats: encountered error` traceback is logged for the inline connect's failed
    tries, as before, and for none of the retried connects' (issue #1350: one
    per try would flood the log during a long outage)."""
    port = _unused_port()
    monkeypatch.setattr(jetstream, "NATS_INITIAL_CONNECT_ATTEMPTS", 1)
    monkeypatch.setattr(jetstream, "NATS_RECONNECT_TIME_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_FIRST_SECONDS", 0.01)
    monkeypatch.setattr(jetstream, "CONSUMER_START_RETRY_MAX_SECONDS", 0.05)
    monkeypatch.setattr(settings, "nats_url", f"nats://127.0.0.1:{port}")
    monkeypatch.setattr(
        main_module,
        "create_all_and_stamp",
        AsyncMock(return_value=SchemaInitOutcome(SchemaInitResult.ALREADY_MANAGED)),
    )
    # The stand-in broker speaks no JetStream: the stream check, the durable
    # create-or-update, and the bind are replaced; the connect is the real client's.
    monkeypatch.setattr(jetstream, "ensure_stream_exists", AsyncMock())
    monkeypatch.setattr(jetstream, "ensure_consumer", AsyncMock())
    bound: list[str] = []

    async def _pull_subscribe(self, subject, durable=None, config=None):
        bound.append(durable)
        return _IdleSubscription()

    monkeypatch.setattr(nats.js.JetStreamContext, "pull_subscribe", _pull_subscribe)
    real_connect = jetstream.connect_nats
    failed_retries: list[dict] = []

    async def _counted_connect(url, **kwargs):
        try:
            return await real_connect(url, **kwargs)
        except Exception:
            failed_retries.append(kwargs)
            raise

    monkeypatch.setattr(jetstream, "connect_nats", _counted_connect)
    app = SimpleNamespace(state=SimpleNamespace())
    broker = _FakeBroker(port)

    def _client_errors() -> int:
        return sum(r.name == jetstream.NATS_CLIENT_LOGGER for r in caplog.records)

    try:
        with caplog.at_level("INFO", logger=_LOGGER):
            async with main_module.lifespan(app):
                retry = app.state.nats_consumer_retry_task
                assert not hasattr(app.state, "nats")
                inline_client_errors = _client_errors()

                async with AsyncClient(
                    transport=ASGITransport(app=main_module.app), base_url="http://test"
                ) as client:
                    response = await client.get("/health")
                assert response.status_code == 200
                assert response.json() == {"status": "ok", "service": _SERVICE}
                assert not retry.done()
                # The inline failure plus two failed retried connects.
                await _wait_for(lambda: len(failed_retries) >= 3)
                assert failed_retries[0] == {}
                assert all(kwargs == {"quiet_first_connect": True} for kwargs in failed_retries[1:])
                assert inline_client_errors >= 1
                assert _client_errors() == inline_client_errors

                await broker.start()
                await _wait_for(retry.done)
                tasks = (app.state.nats_consumer_task, app.state.nats_health_consumer_task)
                assert not any(task.done() for task in tasks)
                assert app.state.nats.is_connected
                connection = app.state.nats
    finally:
        if broker._server is not None:
            await broker.stop()

    assert retry.exception() is None
    assert sorted(bound) == sorted(_DURABLES.split(", "))
    messages = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert messages == [
        _connect_retry_line("NoServersError", first="0.01", cap="0.05"),
        _STARTED_LINE,
    ]
    assert all(task.cancelled() for task in tasks)
    assert connection.is_closed
