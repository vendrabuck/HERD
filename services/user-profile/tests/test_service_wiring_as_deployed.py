"""The user-profile service wired the way it is deployed.

The rest of this suite runs with an empty `CORS_ORIGINS`, a SQLite `DATABASE_URL`
(which takes no pool size), and an `app.main` imported once under the test
environment, so it never sees the origins, the pool settings, or the logging that
`app.main` and `app.database` set up at import.

Each probe run imports `app.main` in a process of its own
(`tests/_subprocess_probe.py`) with `LOG_LEVEL`, `CORS_ORIGINS` (the compose default
origin and two more), `DB_SCHEMA`, and the three pool settings in its environment, no
config file, and a Postgres `DATABASE_URL` nothing connects to (the lifespan is not
run, and building an engine opens no connection), after building uvicorn's `Config`,
which applies uvicorn's own logging setup first, as the container's
`uvicorn app.main:app` does. The probe reads the service engine's pool, sends requests
through `httpx.ASGITransport`, and the test reads what the process wrote to stdout and
stderr. There are two runs, at `LOG_LEVEL=INFO` and `LOG_LEVEL=WARNING`, and each gives
every pool setting a different value, so a value the service fixes in place of its
setting fails one of them. Not seen: the lifespan (`test_schema_at_start.py`),
uvicorn's server loop and its own access log, anything outside the app (the gateway).
"""

import json

import pytest

from tests._subprocess_probe import run_probe

# The probe. Sentinels mark what must never reach a log line: a query value, a header
# value, and a body.
_QUERY = "query-sentinel-2b7e"
_HEADER = "header-sentinel-c41d"
_BODY = "body-sentinel-80fa"
# CORS_ORIGINS of every run, in order, and an origin not in it.
_ORIGINS = ["https://localhost", "https://lab.example", "https://bench.example"]
_UNLISTED = "https://other.example"
_LISTED = _ORIGINS[1]
# The pool settings of each run, by LOG_LEVEL: every setting differs between the two
# (the defaults are 5, 10, and true).
_POOL = {
    "INFO": {"DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "1", "DB_POOL_PRE_PING": "false"},
    "WARNING": {"DB_POOL_SIZE": "7", "DB_MAX_OVERFLOW": "4", "DB_POOL_PRE_PING": "true"},
}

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
            *[
                await client.options(
                    "/preferences",
                    headers={{"Origin": origin, "Access-Control-Request-Method": "PUT"}},
                )
                for origin in {[*_ORIGINS, _UNLISTED]!r}
            ],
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
    *[("OPTIONS", "/preferences", 200) for _ in _ORIGINS],
    ("OPTIONS", "/preferences", 400),
    ("POST", "/health", 405),
    ("GET", "/preferences/internal", 401),
]


@pytest.fixture(scope="module")
def probe(tmp_path_factory):
    """`probe(log_level)` gives (result, lines) for one probe run at that level; each
    level runs once per module."""
    runs: dict[str, tuple[dict, list[str]]] = {}
    work_dir = tmp_path_factory.mktemp("no-config")

    def run(log_level: str) -> tuple[dict, list[str]]:
        if log_level not in runs:
            env = {
                "LOG_LEVEL": log_level,
                "CORS_ORIGINS": ",".join(_ORIGINS),
                "DB_SCHEMA": "user_profile",
                "DATABASE_URL": "postgresql+asyncpg://probe:probe@127.0.0.1:9/probe",
                **_POOL[log_level],
            }
            runs[log_level] = run_probe(_PROBE, env, work_dir)
        return runs[log_level]

    return run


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
    """OPS-LOG-7 and OPS-LOG-1 as deployed: each request, the four CORS preflights, a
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


def test_every_origin_in_cors_origins_is_allowed_and_another_is_not(probe):
    """`CORS_ORIGINS` is the comma-separated list of origins the CORS middleware allows
    (`docs/ENV_VARS.md`). With three origins listed, the compose default
    `https://localhost` first, a preflight from each of them, first, middle, and last,
    gets that origin back in `Access-Control-Allow-Origin`, and so does a request from
    the middle one; a preflight from an origin not in the list is refused with none.
    Both runs answer the same."""
    for log_level in _POOL:
        result, _ = probe(log_level)
        get, *preflights = result["answers"][: 2 + len(_ORIGINS)]
        assert get == [200, _LISTED]
        assert preflights == [[200, origin] for origin in _ORIGINS] + [[400, None]]


def test_the_pool_settings_reach_the_service_engine(probe):
    """`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING` (issue #1352,
    `docs/ENV_VARS.md`) configure the pool of the engine the service's sessions use:
    each of two runs gives every setting a different value, and each run's pool holds
    its own values, so a value fixed in the service fails one run."""
    for log_level, pool in _POOL.items():
        result, _ = probe(log_level)
        assert result["pool"] == [
            int(pool["DB_POOL_SIZE"]),
            int(pool["DB_MAX_OVERFLOW"]),
            pool["DB_POOL_PRE_PING"] == "true",
        ], log_level
