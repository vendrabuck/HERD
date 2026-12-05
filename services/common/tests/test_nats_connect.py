"""Unit tests for herd_common.jetstream.connect_nats (issue #1083).

These drive the REAL nats-py client, not a mock that raises: a connect with
`max_reconnect_attempts=-1` never returns and never raises against a broker
that is down, so a mock that raises proved a path the real client never took.
The broker side is a minimal in-process fake that speaks just enough of the
NATS text protocol for a handshake (INFO, then PONG for every PING).
"""

import asyncio
import logging

import nats
import pytest
from herd_common.jetstream import (
    NATS_CLIENT_ERROR_LINE,
    NATS_CLIENT_LOGGER,
    NATS_INITIAL_CONNECT_ATTEMPTS,
    connect_nats,
)
from nats.errors import NoServersError

_INFO = (
    b'INFO {"server_id":"fake","version":"2.10.0","go":"go1.22","host":"127.0.0.1",'
    b'"port":4222,"max_payload":1048576,"proto":1,"headers":true}\r\n'
)


class _FakeBroker:
    """Accepts NATS clients on a fixed port; can be stopped and restarted."""

    def __init__(self) -> None:
        self.port: int | None = None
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
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port or 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for w in self._writers:
            w.close()
        self._writers.clear()
        await self._server.wait_closed()
        self._server = None


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


def _closed_port() -> int:
    # Port 1 (tcpmux) is never served on a test host: connect is refused at once.
    return 1


async def test_initial_connect_to_a_down_broker_raises_instead_of_hanging():
    """The bug: `nats.connect(..., max_reconnect_attempts=-1)` never returns.
    connect_nats must raise the client's NoServersError within its bound."""
    with pytest.raises(NoServersError):
        await asyncio.wait_for(
            connect_nats(
                f"nats://127.0.0.1:{_closed_port()}",
                initial_attempts=2,
                reconnect_time_wait=0.01,
            ),
            timeout=10,
        )


async def test_unbounded_initial_connect_hangs_documents_the_root_cause():
    """Pins the nats-py behavior the fix works around: a negative cap retries
    the FIRST connect forever (no return, no raise)."""
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            nats.connect(
                f"nats://127.0.0.1:{_closed_port()}",
                max_reconnect_attempts=-1,
                reconnect_time_wait=0.01,
            ),
            timeout=0.5,
        )


@pytest.mark.parametrize("attempts", [0, -1])
async def test_initial_attempts_below_one_is_refused(attempts):
    # nats-py reads 0 as unlimited too, so 0 would reintroduce the hang.
    with pytest.raises(ValueError, match="initial_attempts must be at least 1"):
        await connect_nats("nats://127.0.0.1:4222", initial_attempts=attempts)


def test_default_bound_is_at_least_one():
    assert NATS_INITIAL_CONNECT_ATTEMPTS >= 1


async def test_established_connection_reconnects_past_the_initial_bound():
    """Once connected, the reconnect cap is unlimited: the client survives a
    broker outage far longer than `initial_attempts` reconnect tries and
    reconnects when the broker returns."""
    broker = _FakeBroker()
    await broker.start()
    nc = await connect_nats(
        f"nats://127.0.0.1:{broker.port}",
        initial_attempts=1,
        reconnect_time_wait=0.05,
    )
    try:
        assert nc.is_connected
        assert nc.options["max_reconnect_attempts"] == -1

        await broker.stop()
        await _wait_for(lambda: not nc.is_connected)
        # 0.6 s at a 0.05 s wait is many more tries than the bound of 1.
        await asyncio.sleep(0.6)
        assert not nc.is_closed

        await broker.start()
        await _wait_for(lambda: nc.is_connected)
    finally:
        await nc.close()
        if broker._server is not None:
            await broker.stop()


async def test_control_a_bounded_cap_alone_closes_the_connection():
    """Control for the test above: without the switch to -1 the same outage
    exhausts the cap and closes the client, so the test above discriminates."""
    broker = _FakeBroker()
    await broker.start()
    nc = await nats.connect(
        f"nats://127.0.0.1:{broker.port}",
        max_reconnect_attempts=1,
        reconnect_time_wait=0.05,
    )
    try:
        await broker.stop()
        await _wait_for(lambda: nc.is_closed)
    finally:
        await nc.close()


# --- quiet_first_connect (issue #1350: the consumer runtime's retried connects) ---


def _client_error_records(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == NATS_CLIENT_LOGGER and r.getMessage() == NATS_CLIENT_ERROR_LINE
    ]


@pytest.mark.parametrize("quiet, logged", [(False, True), (True, False)])
async def test_a_quiet_first_connect_logs_no_client_traceback_per_failed_try(quiet, logged, caplog):
    """With the real client against a refused port: a default connect logs the
    client's own `nats: encountered error` line for its failed tries, as before
    issue #1350; a quiet one logs none of them and still raises the same error."""
    with caplog.at_level(logging.ERROR, logger=NATS_CLIENT_LOGGER):
        with pytest.raises(NoServersError):
            await asyncio.wait_for(
                connect_nats(
                    f"nats://127.0.0.1:{_closed_port()}",
                    initial_attempts=2,
                    reconnect_time_wait=0.01,
                    quiet_first_connect=quiet,
                ),
                timeout=10,
            )

    assert bool(_client_error_records(caplog)) is logged


async def test_a_quiet_first_connect_logs_the_established_connections_errors_as_the_client_does(
    caplog,
):
    """Once a quiet connect is established, the client's errors (here, the failed
    reconnects of a broker outage) are logged on the client's logger, with its
    line and the traceback, as its own default callback logs them."""
    broker = _FakeBroker()
    await broker.start()
    nc = await connect_nats(
        f"nats://127.0.0.1:{broker.port}",
        initial_attempts=1,
        reconnect_time_wait=0.05,
        quiet_first_connect=True,
    )
    try:
        with caplog.at_level(logging.ERROR, logger=NATS_CLIENT_LOGGER):
            await broker.stop()
            await _wait_for(lambda: _client_error_records(caplog))
        record = _client_error_records(caplog)[0]
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
    finally:
        await nc.close()
        if broker._server is not None:
            await broker.stop()


async def test_the_quiet_callback_logs_what_the_clients_default_logs(monkeypatch, caplog):
    """The callback a quiet connect hands the client logs nothing while the
    connect runs and, after it returns, the same record as nats-py's own default
    callback (so an upgrade that changes the client's line fails here). A connect
    that is not quiet hands the client no callback at all."""
    from nats.aio.client import _default_error_callback

    handed: list[dict] = []
    during_connect: list[int] = []

    async def _connect(url, **kwargs):
        handed.append(kwargs)
        if "error_cb" in kwargs:
            await kwargs["error_cb"](OSError("refused"))
            during_connect.append(len(_client_error_records(caplog)))
        return type("Conn", (), {"options": {}})()

    monkeypatch.setattr(nats, "connect", _connect)
    with caplog.at_level(logging.ERROR, logger=NATS_CLIENT_LOGGER):
        await connect_nats("nats://127.0.0.1:4222")
        await connect_nats("nats://127.0.0.1:4222", quiet_first_connect=True)
        error = OSError("later")
        await handed[1]["error_cb"](error)
        await _default_error_callback(error)

    assert "error_cb" not in handed[0]
    assert during_connect == [0]
    ours, library = _client_error_records(caplog)
    assert (ours.name, ours.levelno, ours.msg, ours.exc_info) == (
        library.name,
        library.levelno,
        library.msg,
        library.exc_info,
    )
