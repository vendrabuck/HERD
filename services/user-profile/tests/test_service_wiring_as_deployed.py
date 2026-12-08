"""The user-profile service wired the way it is deployed.

The rest of this suite runs with an empty `CORS_ORIGINS`, a SQLite `DATABASE_URL`
(which takes no pool size), and an `app.main` imported once under the test
environment, so it never sees the origins, the pool settings, or the logging that
`app.main` and `app.database` set up at import.

`_run_probe` imports `app.main` in a subprocess of its own with `LOG_LEVEL`,
`CORS_ORIGINS` (the compose default origin plus one more), `DB_SCHEMA`, and the three
pool settings in its environment, no config file, and a Postgres `DATABASE_URL`
nothing connects to (the lifespan is not run, and building an engine opens no
connection), after building uvicorn's `Config`, which applies uvicorn's own logging
setup first, as the container's `uvicorn app.main:app` does. The probe reads the
service engine's pool, sends requests through `httpx.ASGITransport`, and the test
reads what the process wrote to stdout and stderr. Not seen: the lifespan
(`test_schema_at_start.py`), uvicorn's server loop and its own access log, anything
outside the app (the gateway).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]

# The probe. Sentinels mark what must never reach a log line: a query value, a header
# value, and a body.
_QUERY = "query-sentinel-2b7e"
_HEADER = "header-sentinel-c41d"
_BODY = "body-sentinel-80fa"
_LISTED = "https://lab.example"
_UNLISTED = "https://other.example"
# Pool settings no default has (the defaults are 5, 10, and true).
_POOL = {"DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "1", "DB_POOL_PRE_PING": "false"}

_PROBE = f"""
import asyncio
import json
import logging

import httpx
from uvicorn.config import Config

Config("app.main:app")  # applies uvicorn's logging setup, as `uvicorn app.main:app` does
import app.database
import app.main


async def send():
    transport = httpx.ASGITransport(app=app.main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://probe") as client:
        responses = [
            await client.get(
                "/health?token={_QUERY}",
                headers={{"Authorization": "Bearer {_HEADER}", "Origin": "{_LISTED}"}},
            ),
            await client.options(
                "/preferences",
                headers={{"Origin": "{_LISTED}", "Access-Control-Request-Method": "PUT"}},
            ),
            await client.options(
                "/preferences",
                headers={{"Origin": "{_UNLISTED}", "Access-Control-Request-Method": "PUT"}},
            ),
            await client.post("/health", content=b"{_BODY}"),
            await client.get(
                "/preferences/internal",
                params={{"user_id": "00000000-0000-4000-8000-000000000001"}},
            ),
        ]
    return [
        [r.status_code, r.headers.get("access-control-allow-origin")] for r in responses
    ]


answers = asyncio.run(send())
pool = app.database.engine.pool
for level in (logging.DEBUG, logging.INFO, logging.WARNING):
    logging.getLogger("app.probe").log(level, "app.probe %s-PROBE", logging.getLevelName(level))
print(
    "PROBE-RESULT "
    + json.dumps(
        {{"answers": answers, "pool": [pool.size(), pool._max_overflow, pool._pre_ping]}}
    ),
    flush=True,
)
"""

# (method, path, status) of each request the probe sends, in order.
_REQUESTS = [
    ("GET", "/health", 200),
    ("OPTIONS", "/preferences", 200),
    ("OPTIONS", "/preferences", 400),
    ("POST", "/health", 405),
    ("GET", "/preferences/internal", 401),
]


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    """`probe(log_level)` gives (result, lines) for one probe run at that level; each
    level runs once per module."""
    runs: dict[str, tuple[dict, list[str]]] = {}
    config_dir = tmp_path_factory.mktemp("no-config")

    def run(log_level: str) -> tuple[dict, list[str]]:
        if log_level not in runs:
            runs[log_level] = _run_probe(config_dir, log_level)
        return runs[log_level]

    return run


def _run_probe(config_dir: Path, log_level: str) -> tuple[dict, list[str]]:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update(
        {
            "LOG_LEVEL": log_level,
            "CORS_ORIGINS": f"https://localhost,{_LISTED}",
            "DB_SCHEMA": "user_profile",
            "DATABASE_URL": "postgresql+asyncpg://probe:probe@127.0.0.1:9/probe",
            "HERD_CONFIG_FILE": str(config_dir / "absent.json"),
            **_POOL,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=SERVICE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    lines = (result.stdout + result.stderr).splitlines()
    marker = [line for line in lines if line.startswith("PROBE-RESULT ")]
    assert len(marker) == 1, lines
    return json.loads(marker[0].removeprefix("PROBE-RESULT ")), lines


def _as_record(line: str) -> dict | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _lines_holding(lines: list[str], text: str) -> list[str]:
    return [line for line in lines if text in line]


def _access_records(lines: list[str]) -> list[dict]:
    records = (_as_record(line) for line in lines)
    return [r for r in records if r is not None and r.get("logger") == "herd.access"]


def test_every_request_logs_one_access_line_through_the_json_handler(probe):
    """OPS-LOG-7 and OPS-LOG-1 as deployed: each request, the two CORS preflights, a
    405, and a 401 included, writes exactly one `herd.access` line, a JSON object
    carrying `timestamp`, `level`, `service`, `logger`, and `message`, with `method`,
    `path` (no query string), `status_code`, and a numeric `duration_ms`. No header,
    query value, or body appears in any line the process wrote."""
    result, lines = probe("INFO")
    assert [status for status, _ in result["answers"]] == [status for *_, status in _REQUESTS]

    access = _access_records(lines)
    assert [(r["method"], r["path"], r["status_code"]) for r in access] == _REQUESTS
    for record in access:
        assert {"timestamp", "level", "service", "logger", "message"} <= record.keys()
        assert record["service"] == "user-profile"
        assert record["level"] == "INFO"
        assert isinstance(record["duration_ms"], int | float)
        assert record["duration_ms"] >= 0

    for sentinel in (_QUERY, _HEADER, _BODY):
        assert not _lines_holding(lines, sentinel), sentinel


def test_the_root_logger_is_the_json_handler_at_log_level(probe):
    """OPS-LOG-8 as deployed, after uvicorn's own logging setup: at `LOG_LEVEL=INFO` an
    application logger's INFO line is written once, as JSON naming the service, and its
    DEBUG line is not. At `LOG_LEVEL=WARNING` the application logger's INFO line and
    every access line are gone, and its WARNING line is still written once, as JSON."""
    _, lines = probe("INFO")
    info = _lines_holding(lines, "app.probe INFO-PROBE")
    assert len(info) == 1
    assert (_as_record(info[0]) or {}).get("level") == "INFO"
    assert (_as_record(info[0]) or {}).get("service") == "user-profile"
    assert not _lines_holding(lines, "app.probe DEBUG-PROBE")

    _, lines = probe("WARNING")
    assert not _lines_holding(lines, "app.probe INFO-PROBE")
    assert not _access_records(lines)
    warning = _lines_holding(lines, "app.probe WARNING-PROBE")
    assert len(warning) == 1
    assert (_as_record(warning[0]) or {}).get("level") == "WARNING"


def test_an_origin_in_cors_origins_is_allowed_and_another_is_not(probe):
    """`CORS_ORIGINS` is the comma-separated list of origins the CORS middleware allows
    (`docs/ENV_VARS.md`). With the compose default `https://localhost` plus one more
    origin, a request and a preflight from the added origin get it back in
    `Access-Control-Allow-Origin`; a preflight from an origin not in the list is
    refused with none."""
    result, _ = probe("INFO")
    get, listed_preflight, unlisted_preflight = result["answers"][:3]
    assert get == [200, _LISTED]
    assert listed_preflight == [200, _LISTED]
    assert unlisted_preflight == [400, None]


def test_the_pool_settings_reach_the_service_engine(probe):
    """`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING` (issue #1352,
    `docs/ENV_VARS.md`) configure the pool of the engine the service's sessions use:
    with values no default has, the pool holds them."""
    result, _ = probe("INFO")
    assert result["pool"] == [3, 1, False]
