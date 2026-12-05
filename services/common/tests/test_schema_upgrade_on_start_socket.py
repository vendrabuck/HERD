"""Upgrade at start over a real socket (issue #1349): no request is answered first.

The compose healthcheck of every database service is a GET of `/health`, and a
dependent service starts only once that passes. These tests start uvicorn in this
process on 127.0.0.1 with an app whose lifespan calls
`create_all_and_stamp(..., migrate=True)` the way every service's lifespan does,
on a file-backed SQLite database stamped one revision behind its chain, and ask for
`/health` over the socket:

- while the upgrade runs (its env.py holds until the test releases it), `/health`
  gets no answer, then answers 200 once the schema is at the head;
- when the upgrade fails, uvicorn never starts serving, `/health` never answers, and
  uvicorn ends with exit status 3, so the container exits and its restart policy
  applies.

Each runs twice: with the socket only bound (how `make prod` starts uvicorn, which
listens after its lifespan) and already listening (how the `--reload` supervisor of
`make up` hands the worker its socket, so a connection waits in the backlog).
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from herd_common.schema_init import create_all_and_stamp
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.test_schema_upgrade_on_start import (
    _ENV_PY,
    _FAILING_SECOND_FILE,
    _FIRST_FILE,
    _SECOND_FILE,
    FIRST,
    SECOND,
    URL_VARIABLE,
    _widget_and_gadget,
)

GATE_VARIABLE = "HERD_SCHEMA_UPGRADE_TEST_GATE"
DEADLINE_SECONDS = 60.0

# Runs the real upgrade only once the test creates `<gate>.release`, after creating
# `<gate>.running` to say it has begun.
_HELD_ENV_PY = (
    f"""
import os, time
gate = os.environ["{GATE_VARIABLE}"]
open(gate + ".running", "w").close()
deadline = time.monotonic() + {DEADLINE_SECONDS}
while not os.path.exists(gate + ".release") and time.monotonic() < deadline:
    time.sleep(0.01)
"""
    + _ENV_PY
)


def _chain(tmp_path: Path, second: str, env_py: str) -> Path:
    location = tmp_path / "migrations"
    (location / "versions").mkdir(parents=True)
    (location / "versions" / f"{FIRST}.py").write_text(_FIRST_FILE)
    (location / "env.py").write_text(_ENV_PY)
    config = Config()
    config.set_main_option("script_location", str(location))
    command.upgrade(config, FIRST)
    (location / "versions" / f"{SECOND}.py").write_text(second)
    (location / "env.py").write_text(env_py)
    return location


def _app(engine, script_location: Path) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await create_all_and_stamp(
            engine,
            _widget_and_gadget(),
            schema=None,
            script_location=script_location,
            service="widgets",
            migrate=True,
        )
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app


@contextlib.asynccontextmanager
async def _uvicorn(app: FastAPI, *, listening: bool):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    if listening:
        sock.listen(16)
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        app, ws="none", lifespan="on", log_config=None, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)

    async def serve() -> int | None:
        # uvicorn ends a failed startup with sys.exit(3) (its STARTUP_FAILURE), the
        # exit status Docker's restart policy sees; caught here so it ends this task
        # with that code instead of the test's event loop.
        try:
            await server.serve(sockets=[sock])
        except SystemExit as exit_:
            return exit_.code
        return None

    task = asyncio.create_task(serve())
    try:
        yield server, task, f"http://127.0.0.1:{port}/health"
    finally:
        server.should_exit = True
        try:
            await task
        finally:
            sock.close()


async def _answered(url: str) -> bool:
    """Whether `/health` answers within a short wait. A refused or unanswered request
    is False; a slow host only makes "no answer" more likely, never a false True."""
    try:
        async with httpx.AsyncClient(timeout=0.5) as client:
            return (await client.get(url)).status_code == 200
    except httpx.TransportError:
        return False


async def _wait_for(predicate, what: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DEADLINE_SECONDS
    while not predicate():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


async def _stamp(engine) -> str:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()


@pytest.fixture
async def engine(tmp_path, monkeypatch):
    path = tmp_path / "served.sqlite"
    monkeypatch.setenv(URL_VARIABLE, f"sqlite:///{path}")
    monkeypatch.setenv(GATE_VARIABLE, str(tmp_path / "gate"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    yield engine
    await engine.dispose()


@pytest.mark.parametrize("listening", [False, True], ids=["bound", "listening"])
async def test_health_is_not_answered_until_the_upgrade_has_reached_the_head(
    tmp_path, engine, listening
):
    location = _chain(tmp_path, _SECOND_FILE, _HELD_ENV_PY)
    gate = tmp_path / "gate"
    async with _uvicorn(_app(engine, location), listening=listening) as (server, task, url):
        await _wait_for(lambda: Path(f"{gate}.running").exists() or task.done(), "the upgrade")
        assert not task.done()
        assert not await _answered(url), "/health answered while the upgrade was running"
        assert not server.started
        assert await _stamp(engine) == FIRST

        Path(f"{gate}.release").touch()
        await _wait_for(lambda: server.started or task.done(), "uvicorn to start")
        assert server.started
        assert await _stamp(engine) == SECOND
        assert await _answered(url)


@pytest.mark.parametrize("listening", [False, True], ids=["bound", "listening"])
async def test_health_is_never_answered_when_the_upgrade_fails(tmp_path, engine, listening, caplog):
    location = _chain(tmp_path, _FAILING_SECOND_FILE, _ENV_PY)
    async with _uvicorn(_app(engine, location), listening=listening) as (server, task, url):
        await _wait_for(task.done, "uvicorn to give up")
        assert task.result() == 3
        assert not server.started
        assert not await _answered(url)
    assert await _stamp(engine) == FIRST
    refusals = [r for r in caplog.records if getattr(r, "action", None) == "schema_start_refused"]
    assert len(refusals) == 1 and refusals[0].reason == "upgrade_failed"
