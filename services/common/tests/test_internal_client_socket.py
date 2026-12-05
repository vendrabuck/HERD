"""The pooled internal client over real sockets (issue #1346).

`test_internal_client.py` pins what `call_service` sends; these tests pin what the
pooled client does on the wire, against a sibling played by uvicorn in this process
on 127.0.0.1 (started and stopped inside each test, the way the socket tests of the
request body limit run it), or by a bare asyncio server where uvicorn cannot play
the part:

- two calls in a row share one connection (the sibling sees one client port), where
  per-call clients open one each;
- a connection the sibling closed while it sat idle (its keep-alive timeout, a
  restart) is replaced, so the next call succeeds, and a call to a sibling that is
  down fails with the error a per-call client gets;
- a request whose connection dies after the sibling received it fails and is never
  sent again;
- the pool holds `MAX_CONNECTIONS` connections: one call past it waits, and fails
  with `httpx.PoolTimeout` at its timeout without reaching the sibling;
- proxy settings from the environment apply as they do to a per-call client.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn
from herd_common.internal_client import (
    MAX_CONNECTIONS,
    InternalTokenAuth,
    call_service,
    internal_client_lifespan,
)

_AUTH = InternalTokenAuth(token="tok")


class _Sibling:
    """A pure ASGI app standing in for a sibling service. It records the client
    port and path of every request; `/block` waits until `release` is set."""

    def __init__(self) -> None:
        self.ports: list[int] = []
        self.paths: list[str] = []
        self.hosts: list[str] = []
        self.release = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        assert scope["type"] == "http"
        self.ports.append(scope["client"][1])
        self.paths.append(scope["path"])
        self.hosts.append(dict(scope["headers"]).get(b"host", b"").decode())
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


async def _get(base_url: str, path: str = "/ok", timeout: float = 10.0) -> httpx.Response:
    return await call_service(base_url, "GET", path, timeout=timeout, auth=_AUTH)


async def test_two_calls_in_a_row_share_one_connection():
    sibling = _Sibling()
    async with _serving(sibling) as (url, _server):
        async with internal_client_lifespan():
            assert (await _get(url)).status_code == 200
            assert (await _get(url)).status_code == 200
        pooled = list(sibling.ports)
        sibling.ports.clear()
        # The same two calls with no client installed: one connection each.
        assert (await _get(url)).status_code == 200
        assert (await _get(url)).status_code == 200
        per_call = list(sibling.ports)
    assert len(pooled) == 2 and len(set(pooled)) == 1
    assert len(per_call) == 2 and len(set(per_call)) == 2


async def test_a_connection_the_sibling_closed_while_idle_is_replaced():
    """The sibling's keep-alive timeout closes the idle connection first (here 0.1 s,
    so well inside this side's expiry): the next call opens a new connection and
    succeeds."""
    sibling = _Sibling()
    async with _serving(sibling, keep_alive=0.1) as (url, server):
        async with internal_client_lifespan():
            assert (await _get(url)).status_code == 200
            await _until(
                lambda: not server.server_state.connections,
                what="the sibling to close the idle connection",
            )
            assert (await _get(url)).status_code == 200
    assert len(sibling.ports) == 2 and len(set(sibling.ports)) == 2


async def test_a_call_after_the_sibling_restarted_succeeds_on_a_new_connection():
    first, second = _Sibling(), _Sibling()
    async with internal_client_lifespan():
        async with _serving(first) as (url, _server):
            assert (await _get(url)).status_code == 200
        port = int(url.rsplit(":", 1)[1])
        async with _serving(second, port=port) as (url_again, _server):
            assert url_again == url
            assert (await _get(url)).status_code == 200
    assert first.paths == ["/ok"]
    assert second.paths == ["/ok"]


async def test_a_call_to_a_sibling_that_went_down_fails_as_a_per_call_clients_would():
    sibling = _Sibling()
    async with internal_client_lifespan():
        async with _serving(sibling) as (url, _server):
            assert (await _get(url)).status_code == 200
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
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"content-length":
                    length = int(value)
            await reader.readexactly(length)
            received.append(head.split(b"\r\n", 1)[0])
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
    assert len(set(sibling.ports)) == MAX_CONNECTIONS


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
