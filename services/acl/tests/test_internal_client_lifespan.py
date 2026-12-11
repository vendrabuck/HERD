"""Issue #1346, through acl's real lifespan: startup opens THE pooled client of the
process, the calls to the auth service share one connection on it (counted on a
local uvicorn standing in for auth), and shutdown closes it."""

import asyncio
import contextlib
import socket
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import uvicorn
from app import main as main_module
from app.services.auth_client import fetch_user_groups, fetch_user_groups_internal
from herd_common.internal_client import installed_internal_client
from uvicorn.protocols.http.h11_impl import H11Protocol

GROUP_ID = uuid.uuid4()


class _Sibling:
    """A pure ASGI app standing in for a sibling service: it answers every request
    with `body` and records the path of each; `_serving` counts the TCP connections
    it accepts in `connections`, so a test can tell how many connections the calls
    used. Never by the client port the sibling sees: once a connection has closed,
    the kernel can give its ephemeral port to the next one (#1932)."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.connections = 0
        self.paths: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        assert scope["type"] == "http"
        self.paths.append(scope["path"])
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": self.body})


def _counting(sibling: _Sibling) -> type[H11Protocol]:
    """uvicorn's h11 protocol, adding one to `sibling.connections` for each connection
    it accepts."""

    class Counting(H11Protocol):
        def connection_made(self, transport: Any) -> None:
            sibling.connections += 1
            super().connection_made(transport)

    return Counting


@contextlib.asynccontextmanager
async def _serving(app: _Sibling) -> AsyncIterator[str]:
    """uvicorn on 127.0.0.1, an ephemeral port, in this event loop, counting the
    connections it accepts."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(
        app,
        http=_counting(app),
        ws="none",
        lifespan="off",
        log_config=None,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        # Readiness polling only: the outcome of a test never depends on it.
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.005)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task
        sock.close()


async def test_the_lifespan_opens_one_client_the_auth_calls_share_and_closes_it(monkeypatch):
    monkeypatch.setattr(main_module, "create_all_and_stamp", AsyncMock())
    auth = _Sibling(b'[{"id": "%s", "name": "g"}]' % str(GROUP_ID).encode())
    user_id = uuid.uuid4()
    async with _serving(auth) as auth_url:
        assert installed_internal_client() is None
        async with main_module.lifespan(main_module.app):
            client = installed_internal_client()
            assert client is not None and not client.is_closed
            assert await fetch_user_groups(auth_url, user_id, "jwt") == [GROUP_ID]
            assert await fetch_user_groups_internal(auth_url, user_id, "tok") == [GROUP_ID]
            assert installed_internal_client() is client
        assert client.is_closed
        assert installed_internal_client() is None
    assert auth.paths == [f"/groups/user/{user_id}", f"/internal/users/{user_id}/groups"]
    assert auth.connections == 1
