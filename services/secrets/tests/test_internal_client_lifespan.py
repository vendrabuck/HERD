"""Issue #1346, through the secrets service's real lifespan: startup opens THE
pooled client of the process, the calls to the ACL service share one connection on
it (counted on a local uvicorn standing in for ACL), and shutdown closes it."""

import asyncio
import contextlib
import socket
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import uvicorn
from app import main as main_module
from app.config import settings
from app.routers.secrets import _granted_secret_ids
from herd_common.internal_client import installed_internal_client
from uvicorn.protocols.http.h11_impl import H11Protocol

SECRET_ID = uuid.uuid4()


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


async def test_the_lifespan_opens_one_client_the_acl_calls_share_and_closes_it(monkeypatch):
    monkeypatch.setattr(main_module, "create_all_and_stamp", AsyncMock())
    monkeypatch.setattr(main_module, "bootstrap_keyring", AsyncMock(return_value=object()))
    acl = _Sibling(b'[{"resource_id": "%s"}]' % str(SECRET_ID).encode())
    app = main_module.app
    # The lifespan sets the keyring on the shared app; put the old state back after.
    monkeypatch.setattr(app.state, "keyring", None, raising=False)
    async with _serving(acl) as acl_url:
        monkeypatch.setattr(settings, "acl_service_url", acl_url)
        assert installed_internal_client() is None
        async with main_module.lifespan(app):
            client = installed_internal_client()
            assert client is not None and not client.is_closed
            for permission in ("view", "manage"):
                assert await _granted_secret_ids("u", permission, "Bearer x") == {SECRET_ID}
            assert installed_internal_client() is client
        assert client.is_closed
        assert installed_internal_client() is None
    assert acl.paths == ["/resources", "/resources"]
    assert acl.connections == 1
