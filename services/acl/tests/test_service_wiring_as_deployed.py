"""The acl service wired the way it is deployed: logging, access log, CORS, and the
database pool.

The rest of this suite imports `app.main` once, under `conftest.py`'s environment: an
empty `CORS_ORIGINS`, the default `LOG_LEVEL`, an SQLite `DATABASE_URL` (whose pool
takes no size arguments), and the default pool settings. So none of it can see a
`setup_logging` call, a CORS middleware, or a request logging middleware that is
missing from `app/main.py`, nor a pool setting `app/database.py` does not pass on.

`_run_probe` imports `app.main` in a subprocess of its own, after building uvicorn's
`Config` (which applies uvicorn's own logging setup first, as the container's
`uvicorn app.main:app` does), with what compose passes acl: `LOG_LEVEL`, `CORS_ORIGINS`
(the compose default origin plus two more), `DB_SCHEMA=acl`, a Postgres
`DATABASE_URL` nothing connects to (the lifespan is not run; building an engine opens
no connection), `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING`, and no
config file. It runs twice, at `LOG_LEVEL=INFO` and `LOG_LEVEL=WARNING`, with other
pool values each time (`_POOL`), so each pool setting is seen with two values. The
probe sends requests through `httpx.ASGITransport`, reads the pool of
`app.database.engine`, and the tests read what the process wrote to stdout and
stderr. Not seen: the lifespan (it is in `test_schema_start_as_deployed.py`),
uvicorn's server loop and its own access log, and anything outside the app (the
gateway).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]

# Sentinels that must never reach a log line: a query value, a header value, a body.
_QUERY = "query-sentinel-2b6e"
_HEADER = "header-sentinel-c41d"
_BODY = "body-sentinel-90fa"
# `CORS_ORIGINS` lists these three, in this order; `_LISTED` is the middle one.
_ORIGINS = ("https://localhost", "https://lab.example", "https://third.example")
_LISTED = _ORIGINS[1]
_UNLISTED = "https://other.example"
_HELD_AT_WARNING = ("uvicorn.access", "uvicorn.error", "sqlalchemy.engine")

# The pool settings of each probe run, by `LOG_LEVEL`, and the pool each must give as
# [size, max overflow, pre-ping]. SQLAlchemy's own defaults are 5, 10, and no pre-ping;
# `make_database`'s, which HerdBaseSettings takes as the defaults of DB_POOL_SIZE,
# DB_MAX_OVERFLOW, and DB_POOL_PRE_PING, are 5, 10, and pre-ping on. Neither size nor
# overflow is a default in either run, size differs from overflow in both, and
# pre-ping is off in one run and on in the other.
_POOL = {
    "INFO": (
        {"DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "2", "DB_POOL_PRE_PING": "false"},
        [3, 2, False],
    ),
    "WARNING": (
        {"DB_POOL_SIZE": "7", "DB_MAX_OVERFLOW": "4", "DB_POOL_PRE_PING": "true"},
        [7, 4, True],
    ),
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
        ]
        for origin in {_ORIGINS + (_UNLISTED,)!r}:
            responses.append(
                await client.options(
                    "/health",
                    headers={{"Origin": origin, "Access-Control-Request-Method": "GET"}},
                )
            )
        responses += [
            await client.post("/health", content=b"{_BODY}"),
            await client.get("/grants"),
        ]
    return [
        [r.status_code, r.headers.get("access-control-allow-origin")] for r in responses
    ]


answers = asyncio.run(send())
pool = app.database.engine.sync_engine.pool
# One line per logger and level. The five arguments are the shape uvicorn's access
# formatter unpacks, so the uvicorn.access handler can format the record too.
for name in ("app.probe",) + {_HELD_AT_WARNING!r}:
    for level in (logging.DEBUG, logging.INFO, logging.WARNING):
        text = name + " " + logging.getLevelName(level) + "-PROBE"
        logging.getLogger(name).log(level, '%s - "%s %s HTTP/%s" %d', "p", "GET", text, "1.1", 299)
result = {{
    "answers": answers,
    "pool": [pool.size(), pool._max_overflow, pool._pre_ping],
}}
print("PROBE-RESULT " + json.dumps(result), flush=True)
"""

# (method, path, status) of each request the probe sends, in order.
_REQUESTS = [
    ("GET", "/health", 200),
    *[("OPTIONS", "/health", 200) for _ in _ORIGINS],
    ("OPTIONS", "/health", 400),
    ("POST", "/health", 405),
    ("GET", "/grants", 401),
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
            "CORS_ORIGINS": ",".join(_ORIGINS),
            "DB_SCHEMA": "acl",
            "DATABASE_URL": "postgresql+asyncpg://probe:probe@127.0.0.1:9/probe",
            "HERD_CONFIG_FILE": str(config_dir / "absent.json"),
            **_POOL[log_level][0],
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
    """OPS-LOG-7 and OPS-LOG-1 as deployed: each request, the four CORS preflights, a
    405, and a 401 included, writes exactly one `herd.access` line, a JSON object
    carrying `timestamp`, `level`, `service` (`acl`), `logger`, and `message`, with
    `method`, `path` (no query string), `status_code`, and a numeric `duration_ms`. No
    header, query value, or body appears in any line the process wrote."""
    result, lines = probe("INFO")
    assert [status for status, _ in result["answers"]] == [status for *_, status in _REQUESTS]

    access = _access_records(lines)
    assert [(r["method"], r["path"], r["status_code"]) for r in access] == _REQUESTS
    for record in access:
        assert {"timestamp", "level", "service", "logger", "message"} <= record.keys()
        assert record["service"] == "acl"
        assert record["level"] == "INFO"
        assert isinstance(record["duration_ms"], int | float)
        assert record["duration_ms"] >= 0

    for sentinel in (_QUERY, _HEADER, _BODY):
        assert not _lines_holding(lines, sentinel), sentinel


def test_the_root_logger_is_the_json_handler_at_log_level(probe):
    """OPS-LOG-8 as deployed, after uvicorn's own logging setup: at `LOG_LEVEL=INFO` an
    application logger's INFO line is written once, as JSON naming the service `acl`,
    and its DEBUG line is not; `uvicorn.access`, `uvicorn.error`, and
    `sqlalchemy.engine` each write their WARNING line once and no INFO line. At
    `LOG_LEVEL=WARNING` the application logger's INFO line and every access line are
    gone, and its WARNING line is still written once, as JSON."""
    _, lines = probe("INFO")
    info = _lines_holding(lines, "app.probe INFO-PROBE")
    assert len(info) == 1
    assert (_as_record(info[0]) or {}).get("level") == "INFO"
    assert (_as_record(info[0]) or {}).get("service") == "acl"
    assert not _lines_holding(lines, "app.probe DEBUG-PROBE")
    for held in _HELD_AT_WARNING:
        assert not _lines_holding(lines, f"{held} INFO-PROBE"), held
        assert len(_lines_holding(lines, f"{held} WARNING-PROBE")) == 1, held

    _, lines = probe("WARNING")
    assert not _lines_holding(lines, "app.probe INFO-PROBE")
    assert not _access_records(lines)
    warning = _lines_holding(lines, "app.probe WARNING-PROBE")
    assert len(warning) == 1
    assert (_as_record(warning[0]) or {}).get("level") == "WARNING"


def test_an_origin_in_cors_origins_is_allowed_and_another_is_not(probe):
    """OPS-CORS-1 for acl: `CORS_ORIGINS` is the comma-separated list of origins acl's
    CORS middleware allows. With the compose default `https://localhost` and two more
    origins, a request from the middle one, and a preflight from each of the three
    (first, middle, and last), get that origin back in `Access-Control-Allow-Origin`;
    a preflight from an origin not in the list is refused with none."""
    result, _ = probe("INFO")
    answers = result["answers"]
    preflights = answers[1 : 2 + len(_ORIGINS)]
    assert preflights == [[200, origin] for origin in _ORIGINS] + [[400, None]]
    assert answers[0] == [200, _LISTED]


def test_the_pool_settings_reach_the_engine_pool(probe):
    """OPS-POOL-1 for acl: `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING`
    configure the pool of the engine acl's sessions use (`docs/ENV_VARS.md`). Each is
    seen with two values over the two runs (`_POOL`), so a setting that does not reach
    the pool, one that is fixed in code, and size and overflow passed to each other's
    places each fail."""
    for log_level, (_, pool) in _POOL.items():
        result, _ = probe(log_level)
        assert result["pool"] == pool, log_level
