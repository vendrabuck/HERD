"""Issue #1346, through the integration service's real lifespan and /api/v1 routes:
startup opens THE pooled client of the process before the consumer starts, two
facade reads share one connection to reservations (counted on a local uvicorn
standing in for it), and shutdown stops the consumer before it closes the client."""

import asyncio
import contextlib
import json
import socket
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import jwt
import uvicorn
from app import main as main_module
from app.config import settings
from herd_common.internal_client import installed_internal_client
from httpx import ASGITransport, AsyncClient
from uvicorn.protocols.http.h11_impl import H11Protocol

RESERVATION_ID = uuid.uuid4()
RESERVATION = {
    "id": str(RESERVATION_ID),
    "status": "ACTIVE",
    "device_ids": [],
    "topology_id": None,
    "start_time": "2030-01-01T00:00:00+00:00",
    "end_time": "2030-01-01T01:00:00+00:00",
    "created_at": "2029-12-31T00:00:00+00:00",
    "purpose_category": None,
}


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


async def test_the_lifespan_opens_one_client_the_facade_forwards_share_and_closes_it(
    monkeypatch,
):
    events: list[tuple[str, bool]] = []

    def _client_open() -> bool:
        client = installed_internal_client()
        return client is not None and not client.is_closed

    async def _start(app, outcome, **kwargs):
        events.append(("consumer started", _client_open()))

    async def _stop(app):
        events.append(("consumer stopped", _client_open()))

    monkeypatch.setattr(main_module, "create_all_and_stamp", AsyncMock())
    monkeypatch.setattr(main_module, "start_consumer_when_schema_ready", _start)
    monkeypatch.setattr(main_module, "stop_consumer_schema_gate", AsyncMock())
    monkeypatch.setattr(main_module, "stop_nats_consumer", _stop)
    app = main_module.app
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "user"}, settings.secret_key, algorithm="HS256"
    )
    reservations = _Sibling(json.dumps(RESERVATION).encode())
    async with _serving(reservations) as reservations_url:
        monkeypatch.setattr(settings, "reservations_service_url", reservations_url)
        assert installed_internal_client() is None
        async with main_module.lifespan(app):
            client = installed_internal_client()
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                for _ in range(2):
                    resp = await c.get(
                        f"/reservations/{RESERVATION_ID}",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    assert resp.status_code == 200
                    assert resp.json()["id"] == str(RESERVATION_ID)
            assert installed_internal_client() is client
        assert client.is_closed
        assert installed_internal_client() is None
    assert events == [("consumer started", True), ("consumer stopped", True)]
    assert reservations.paths == [f"/{RESERVATION_ID}"] * 2
    assert reservations.connections == 1
