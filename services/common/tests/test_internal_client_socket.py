"""The pooled internal client over real sockets (issue #1346).

`test_internal_client.py` pins what `call_service` sends; these tests pin what the
pooled client does on the wire, against a sibling played by uvicorn in this process
on 127.0.0.1 (started and stopped inside each test, the way the socket tests of the
request body limit run it), or by a bare asyncio server where uvicorn cannot play
the part:

- two calls in a row share one connection, where per-call clients open one each;
- a connection the sibling closed while it sat idle (its keep-alive timeout, a
  restart) is replaced, so the next call succeeds, and a call to a sibling that is
  down fails with the error a per-call client gets;
- the pool never reuses a connection once the product's keep-alive expiry has passed
  for it, so no call is sent on a connection the sibling is closing at the end of
  uvicorn's keep-alive, where an expiry at or above that keep-alive, or none, sends
  one into the sibling's close;
- a request whose connection dies after the sibling received it fails and is never
  sent again;
- the pool holds `MAX_CONNECTIONS` connections: one call past it waits, and fails
  with `httpx.PoolTimeout` at its timeout without reaching the sibling;
- proxy settings from the environment apply as they do to a per-call client.

A connection is identified by the client's network stream object
(`response.extensions["network_stream"]`, one per connection), never by the client
port the sibling sees: once a connection has closed, the kernel can hand its
ephemeral port to the next connection, so two connections in a row can share a
port (issue #1932, seen in CI and on the test host). A test that needs the client
to have seen the sibling's close waits for that close to be readable on the client
socket, which is what the pool checks before it reuses a connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import socket
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn
from herd_common import internal_client
from herd_common.internal_client import (
    INTERNAL_CLIENT_LIMITS,
    MAX_CONNECTIONS,
    InternalTokenAuth,
    call_service,
    internal_client_lifespan,
)
from httpcore._async import http11 as httpcore_http11

_AUTH = InternalTokenAuth(token="tok")


class _Sibling:
    """A pure ASGI app standing in for a sibling service. It records the path and
    host header of every request; `/block` waits until `release` is set."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.hosts: list[str] = []
        self.release = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        assert scope["type"] == "http"
        self.paths.append(scope["path"])
        self.hosts.append(dict(scope["headers"]).get(b"host", b"").decode())
        while (await receive()).get("more_body"):
            pass
        if scope["path"] == "/block":
            await self.release.wait()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok": true}'})


def _bound_socket(port: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


@contextlib.asynccontextmanager
async def _serving(
    app: Any, *, port: int = 0, keep_alive: float = 5
) -> AsyncIterator[tuple[str, uvicorn.Server]]:
    """uvicorn on 127.0.0.1 in this event loop; shut down cleanly on exit."""
    sock = _bound_socket(port)
    bound = sock.getsockname()[1]
    config = uvicorn.Config(
        app,
        ws="none",
        lifespan="off",
        log_config=None,
        log_level="warning",
        access_log=False,
        timeout_keep_alive=keep_alive,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        # Readiness polling only: the outcome of a test never depends on it.
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.005)
        yield f"http://127.0.0.1:{bound}", server
    finally:
        server.should_exit = True
        await task
        sock.close()


async def _until(predicate, *, what: str) -> None:
    """Poll for a state the test waits for; never a bound on how long it takes."""
    for _ in range(6000):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


async def _read_request(reader: asyncio.StreamReader) -> bytes:
    """Read one HTTP/1.1 request with a `content-length` body; return its request line."""
    head = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    await reader.readexactly(length)
    return head.split(b"\r\n", 1)[0]


async def _get(base_url: str, path: str = "/ok", timeout: float = 10.0) -> httpx.Response:
    return await call_service(base_url, "GET", path, timeout=timeout, auth=_AUTH)


def _stream(response: httpx.Response) -> object:
    """The network stream the response came over: one object per connection."""
    return response.extensions["network_stream"]


def _connections(responses: list[httpx.Response]) -> int:
    """How many connections the responses came over. The list holds every response,
    and so every stream, alive, so no two streams share an id."""
    return len({id(_stream(r)) for r in responses})


async def _until_the_client_sees_the_close(response: httpx.Response) -> None:
    """Wait until the sibling's close of the response's connection is readable on the
    client socket: the state in which the pool drops the connection instead of
    sending a call on it."""
    await _until(
        lambda: _stream(response).get_extra_info("is_readable"),
        what="the client to see the sibling's close",
    )


async def test_two_calls_in_a_row_share_one_connection():
    sibling = _Sibling()
    async with _serving(sibling) as (url, _server):
        async with internal_client_lifespan():
            pooled = [await _get(url), await _get(url)]
        # The same two calls with no client installed: one connection each.
        per_call = [await _get(url), await _get(url)]
    assert [r.status_code for r in pooled + per_call] == [200] * 4
    assert _connections(pooled) == 1
    assert _connections(per_call) == 2


async def test_a_connection_the_sibling_closed_while_idle_is_replaced():
    """The sibling's keep-alive timeout closes the idle connection first (here 0.1 s,
    so well inside this side's expiry): the next call opens a new connection and
    succeeds."""
    sibling = _Sibling()
    async with _serving(sibling, keep_alive=0.1) as (url, server):
        async with internal_client_lifespan():
            first = await _get(url)
            await _until(
                lambda: not server.server_state.connections,
                what="the sibling to close the idle connection",
            )
            await _until_the_client_sees_the_close(first)
            second = await _get(url)
    assert first.status_code == second.status_code == 200
    assert _connections([first, second]) == 2


# uvicorn's default keep-alive timeout, which every HERD service runs with.
_UVICORN_KEEP_ALIVE = (
    inspect.signature(uvicorn.Config.__init__).parameters["timeout_keep_alive"].default
)


class _PoolClock:
    """The clock the pool's keep-alive expiry reads, standing still until the test
    moves it. httpcore's HTTP/1.1 connection stamps a connection's expiry from
    `time.monotonic()` when a response ends and reads the same clock before it hands
    the connection out again; the test puts this object in place of the `time`
    module that code reads, so an idle gap is a number the test sets, not a wait a
    slow runner can stretch. If httpcore stops reading its clock there,
    `monkeypatch.setattr` fails on the missing attribute, or the gaps stop expiring
    anything and the test fails on the reuse; it does not pass unseen."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _KeepAliveSibling:
    """A sibling on a bare asyncio server whose keep-alive timeout runs on the pool's
    clock. It answers every request but one that arrives on a connection idle for
    `keep_alive` or longer by that clock: such a request has crossed the sibling's
    close of the idle connection, which uvicorn makes at its keep-alive timeout, so
    the sibling records it in `crossed` and closes the connection without answering,
    and the call fails with a transport error, as a call that crosses uvicorn's
    close does. Connections are numbered from 0 in the order they were opened;
    `answered` holds the number of the connection each answered request came on."""

    def __init__(self, clock: _PoolClock, keep_alive: float) -> None:
        self.clock = clock
        self.keep_alive = keep_alive
        self.answered: list[int] = []
        self.crossed: list[int] = []
        self._opened = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        number = self._opened
        self._opened += 1
        idle_since: float | None = None
        try:
            while True:
                try:
                    await _read_request(reader)
                except (asyncio.IncompleteReadError, ConnectionError):
                    return  # the client closed the connection
                if idle_since is not None and self.clock.now - idle_since >= self.keep_alive:
                    self.crossed.append(number)
                    return
                self.answered.append(number)
                idle_since = self.clock.now
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}")
                await writer.drain()
        finally:
            writer.close()


@contextlib.asynccontextmanager
async def _keep_alive_sibling(clock: _PoolClock) -> AsyncIterator[tuple[str, _KeepAliveSibling]]:
    """A `_KeepAliveSibling` with uvicorn's default keep-alive, on 127.0.0.1."""
    sibling = _KeepAliveSibling(clock, _UVICORN_KEEP_ALIVE)
    server = await asyncio.start_server(sibling.handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", sibling
    finally:
        server.close()
        await server.wait_closed()


async def _calls_after_idle_gaps(url: str, clock: _PoolClock, gaps: list[float]) -> list[Exception]:
    """One POST, then one more after each gap of `gaps` on the pool's clock, through
    the real lifespan, factory, and `call_service`. The clock stands still during a
    call, so each gap is exactly how long the connection sat idle by the clock the
    pool and the sibling both read. Returns the transport errors the calls raised."""
    errors: list[Exception] = []
    async with internal_client_lifespan():
        await call_service(url, "POST", "/p", json_body={"n": 0}, timeout=10, auth=_AUTH)
        for n, gap in enumerate(gaps, start=1):
            clock.now += gap
            try:
                await call_service(url, "POST", "/p", json_body={"n": n}, timeout=10, auth=_AUTH)
            except httpx.TransportError as exc:
                errors.append(exc)
    return errors


async def test_a_connection_past_the_keepalive_expiry_is_never_reused(monkeypatch):
    """The product keeps an idle connection for the expiry of `INTERNAL_CLIENT_LIMITS`
    (`KEEPALIVE_EXPIRY_SECONDS`, 4 s) against uvicorn's default keep-alive of 5 s,
    unscaled, with the pool's clock in the test's hands. After gaps of none and half
    the expiry the call goes on the kept connection; after a gap past the expiry but
    short of the keep-alive, one at the keep-alive (where the sibling closes the
    connection), and one at twice it, each call opens a new connection. No call is
    sent into the sibling's close, and none fails.

    Until #1932 this test scaled both sides down (a 0.1 s keep-alive against a 0.08 s
    expiry) on the wall clock and counted the client ports the sibling saw. The
    kernel can give a new connection the port of the one just closed, so the count
    came up short with every connection new: in CI run 48255485622 and in 2 of 240
    runs on the test host pinned to one core.
    """
    assert _UVICORN_KEEP_ALIVE == 5
    expiry = INTERNAL_CLIENT_LIMITS.keepalive_expiry
    assert expiry is not None, "the pooled client keeps an idle connection forever"
    clock = _PoolClock()
    monkeypatch.setattr(httpcore_http11, "time", clock)
    gaps = [0.0, expiry / 2, (expiry + _UVICORN_KEEP_ALIVE) / 2]
    gaps += [_UVICORN_KEEP_ALIVE, 2 * _UVICORN_KEEP_ALIVE]

    async with _keep_alive_sibling(clock) as (url, sibling):
        errors = await _calls_after_idle_gaps(url, clock, gaps)
    assert errors == []
    assert sibling.crossed == []
    assert sibling.answered == [0, 0, 0, 1, 2, 3]


@pytest.mark.parametrize(
    "expiry",
    [
        pytest.param(2 * _UVICORN_KEEP_ALIVE, id="above_the_keepalive"),
        pytest.param(None, id="no_expiry"),
    ],
)
async def test_an_expiry_not_below_the_keepalive_sends_a_call_into_the_siblings_close(
    monkeypatch, expiry
):
    """The control for the test above: the same sibling and clock, with an expiry
    above uvicorn's keep-alive, or none (an expiry exactly at the keep-alive is a race
    between the two sides, so it is not a case here). After a gap of the keep-alive the pool
    still holds the connection the sibling is closing and sends the call on it, and
    that call fails; the next call opens a new connection.

    `make_internal_client` takes no expiry (a parameter for a test would be reachable
    from production code), so the test replaces `INTERNAL_CLIENT_LIMITS`, which the
    real factory reads, with a copy whose only change is the expiry.
    """
    clock = _PoolClock()
    monkeypatch.setattr(httpcore_http11, "time", clock)
    monkeypatch.setattr(
        internal_client,
        "INTERNAL_CLIENT_LIMITS",
        httpx.Limits(
            max_connections=INTERNAL_CLIENT_LIMITS.max_connections,
            max_keepalive_connections=INTERNAL_CLIENT_LIMITS.max_keepalive_connections,
            keepalive_expiry=expiry,
        ),
    )
    gaps = [0.0, _UVICORN_KEEP_ALIVE / 2, _UVICORN_KEEP_ALIVE, 2 * _UVICORN_KEEP_ALIVE]

    async with _keep_alive_sibling(clock) as (url, sibling):
        errors = await _calls_after_idle_gaps(url, clock, gaps)
    assert sibling.crossed == [0]
    assert [type(e) for e in errors] == [httpx.RemoteProtocolError]
    assert sibling.answered == [0, 0, 0, 1]


async def test_a_call_after_the_sibling_restarted_succeeds_on_a_new_connection():
    first, second = _Sibling(), _Sibling()
    async with internal_client_lifespan():
        async with _serving(first) as (url, _server):
            before = await _get(url)
        await _until_the_client_sees_the_close(before)
        port = int(url.rsplit(":", 1)[1])
        async with _serving(second, port=port) as (url_again, _server):
            assert url_again == url
            after = await _get(url)
    assert before.status_code == after.status_code == 200
    assert _connections([before, after]) == 2
    assert first.paths == ["/ok"]
    assert second.paths == ["/ok"]


async def test_a_call_to_a_sibling_that_went_down_fails_as_a_per_call_clients_would():
    sibling = _Sibling()
    async with internal_client_lifespan():
        async with _serving(sibling) as (url, _server):
            assert (first := await _get(url)).status_code == 200
        await _until_the_client_sees_the_close(first)
        with pytest.raises(httpx.HTTPError) as pooled:
            await _get(url)
    with pytest.raises(httpx.HTTPError) as per_call:
        await _get(url)
    assert type(pooled.value) is type(per_call.value) is httpx.ConnectError


async def test_a_request_whose_connection_died_after_it_was_received_is_not_sent_again():
    """The sibling reads the second request on a kept connection and closes it
    without answering: the call raises, and the request reached the sibling once."""
    received: list[bytes] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            received.append(await _read_request(reader))
            if len(received) == 1:
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}")
                await writer.drain()
                continue
            writer.close()
            return

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with internal_client_lifespan():
            first = await call_service(url, "POST", "/a", json_body={}, timeout=10, auth=_AUTH)
            assert first.status_code == 200
            with pytest.raises(httpx.RemoteProtocolError):
                await call_service(url, "POST", "/b", json_body={}, timeout=10, auth=_AUTH)
    finally:
        server.close()
        await server.wait_closed()
    assert received == [b"POST /a HTTP/1.1", b"POST /b HTTP/1.1"]


async def test_a_call_past_the_pool_limit_waits_and_fails_as_a_pool_timeout():
    """MAX_CONNECTIONS calls hold every connection: one more waits for a free one,
    and at its timeout fails with httpx.PoolTimeout without reaching the sibling.
    Once the held calls finish, the next call goes through."""
    sibling = _Sibling()
    async with _serving(sibling) as (url, _server):
        async with internal_client_lifespan():
            held = [
                asyncio.create_task(_get(url, "/block", timeout=60.0))
                for _ in range(MAX_CONNECTIONS)
            ]
            try:
                await _until(
                    lambda: sibling.paths.count("/block") == MAX_CONNECTIONS,
                    what="every held call to reach the sibling",
                )
                with pytest.raises(httpx.PoolTimeout):
                    await _get(url, "/ok", timeout=0.2)
                assert "/ok" not in sibling.paths
            finally:
                sibling.release.set()
                answers = await asyncio.gather(*held, return_exceptions=True)
            assert [getattr(a, "status_code", a) for a in answers] == [200] * MAX_CONNECTIONS
            assert (await _get(url)).status_code == 200
    assert sibling.paths.count("/ok") == 1
    assert _connections(answers) == MAX_CONNECTIONS


async def test_environment_proxy_settings_apply_as_to_a_per_call_client(monkeypatch):
    """trust_env stays on: HTTP_PROXY routes a sibling call through the proxy for the
    pooled client exactly as for a per-call client (no compose file sets one today)."""
    proxy = _Sibling()
    async with _serving(proxy) as (proxy_url, _server):
        for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        async with internal_client_lifespan():
            pooled = await _get("http://sibling.invalid", "/x")
        per_call = await _get("http://sibling.invalid", "/x")
    assert pooled.status_code == per_call.status_code == 200
    assert proxy.hosts == ["sibling.invalid", "sibling.invalid"]
