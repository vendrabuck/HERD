"""The real cabling service as a process of its own, for the live suites that need both
services' routes over one Postgres.

Cabling's package is called `app` too, so it cannot be imported beside reservations'. It
runs under uvicorn on a port of its own, on a scratch schema its own start builds, as on a
fresh stack.
"""

import asyncio
import contextlib
import os
import re
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from app.config import settings
from herd_common.pg_live_suite import SCRATCH_PREFIX
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

_SERVICE = Path(__file__).resolve().parents[2] / "cabling"
_START_SECONDS = 60
# An address where nothing listens.
NOBODY = "http://127.0.0.1:9"
# What signs a token that cabling takes from a person, for a suite that calls its routes.
CABLING_SECRET_KEY = "cabling-beside-reservations-in-a-live-suite"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class CablingProcess:
    """`url` is where it answers. `stop()` ends it and `start()` brings it back on the same
    port. `engine` connects to its schema, whose name is `schema_name`."""

    def __init__(
        self, dsn: str, schema: str, engine: AsyncEngine, log_file: Path, reservations_url: str
    ) -> None:
        self._dsn, self._log_file, self._reservations_url = dsn, log_file, reservations_url
        self.schema_name, self.engine = schema, engine
        self._port = _free_port()
        self.url = f"http://127.0.0.1:{self._port}"
        self._process: subprocess.Popen | None = None

    async def start(self) -> None:
        env = {
            **os.environ,
            "DATABASE_URL": self._dsn,
            "DB_SCHEMA": self.schema_name,
            "INTERNAL_API_TOKEN": settings.internal_api_token,
            "SECRET_KEY": CABLING_SECRET_KEY,
            # No test here asks cabling for what inventory knows.
            "INVENTORY_SERVICE_URL": NOBODY,
            "RESERVATIONS_SERVICE_URL": self._reservations_url,
        }
        with self._log_file.open("ab") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]
                + ["--port", str(self._port), "--log-level", "warning", "--ws", "none"],
                cwd=_SERVICE,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        async with httpx.AsyncClient() as client, asyncio.timeout(_START_SECONDS):
            while True:
                assert self._process.poll() is None, self._log_file.read_text()[-3000:]
                with contextlib.suppress(httpx.HTTPError):
                    if (await client.get(f"{self.url}/health")).status_code == 200:
                        return
                await asyncio.sleep(0.05)

    def stop(self, *, at_once: bool = False) -> None:
        """End it: when its requests are answered, or `at_once`, as a crash would."""
        if self._process is not None:
            self._process.kill() if at_once else self._process.terminate()
            self._process.wait(timeout=30)
            self._process = None


@asynccontextmanager
async def cabling_process(
    dsn: str, log_file: Path, *, reservations_url: str = NOBODY
) -> AsyncIterator[CablingProcess]:
    schema = f"{SCRATCH_PREFIX}cabling_{uuid.uuid4().hex[:12]}"
    assert re.fullmatch(r"[a-z0-9_]+", schema)
    engine = create_async_engine(
        dsn, connect_args={"server_settings": {"search_path": schema, "lock_timeout": "20s"}}
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        cabling = CablingProcess(dsn, schema, engine, log_file, reservations_url)
        try:
            await cabling.start()
            yield cabling
        finally:
            cabling.stop()
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await engine.dispose()
