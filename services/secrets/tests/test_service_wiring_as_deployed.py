"""The secrets service wired the way it is deployed.

The rest of this suite runs with an empty `CORS_ORIGINS`, an empty `DB_SCHEMA`, a
SQLite `DATABASE_URL` (which takes no pool size), and an `app.main` imported once
under the test environment, so it never sees the origins, the schema, the pool
settings, or the logging that `app.main`, `app.models`, and `app.database` set up at
import.

Each probe run imports `app.main` in a process of its own
(`tests/_subprocess_probe.py`) with `LOG_LEVEL`, `CORS_ORIGINS` (the compose default
origin and two more), `DB_SCHEMA=secrets` (the compose value), and the three pool
settings in its environment, no config file, and a Postgres `DATABASE_URL` nothing
connects to (the lifespan is not run, and building an engine opens no connection),
after building uvicorn's `Config`, which applies uvicorn's own logging setup first, as
the container's `uvicorn app.main:app` does. The probe reads the service engine's
pool, sends requests through `httpx.ASGITransport`, and builds the service's tables
with `Base.metadata.create_all` on a SQLite database that has a second database
attached under the name `secrets` (SQLite's form of a schema), writes one key version
and one secret through the ORM, and reads back where they landed. The test reads what
the process wrote to stdout and stderr. There are three runs, at `LOG_LEVEL` DEBUG,
INFO, and WARNING, and each gives the pool settings values of its own, so a value the
service fixes in place of its setting fails at least one of them. Not seen: the
lifespan (`test_schema_at_start.py`), uvicorn's server loop and its own access log,
anything outside the app (the gateway), and a Postgres schema
(`services/common/tests/test_migration_model_parity_live_pg.py` builds the models on
Postgres).
"""

import json

import pytest

from tests._subprocess_probe import run_probe

# Sentinels mark what must never reach a log line: a query value, a header value, and
# a body.
_QUERY = "query-sentinel-5d1a"
_HEADER = "header-sentinel-9e07"
_BODY = "body-sentinel-c3b2"
# CORS_ORIGINS of every run, in order, and an origin not in it.
_ORIGINS = ["https://localhost", "https://lab.example", "https://bench.example"]
_UNLISTED = "https://other.example"
_LISTED = _ORIGINS[1]
# The pool settings of each run, by LOG_LEVEL: no size or overflow is a default (5 and
# 10), each setting differs between any two runs but the pre-ping, which takes both of
# its values.
_POOL = {
    "DEBUG": {"DB_POOL_SIZE": "4", "DB_MAX_OVERFLOW": "6", "DB_POOL_PRE_PING": "false"},
    "INFO": {"DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "1", "DB_POOL_PRE_PING": "false"},
    "WARNING": {"DB_POOL_SIZE": "7", "DB_MAX_OVERFLOW": "2", "DB_POOL_PRE_PING": "true"},
}
_SECRET_ID = "00000000-0000-4000-8000-000000000001"

_PROBE = f"""
import asyncio
import json
import logging
import uuid

import httpx
from uvicorn.config import Config

Config("app.main:app")  # applies uvicorn's logging setup, as `uvicorn app.main:app` does
import app.database
import app.main
from app.models import KeyVersion, Secret
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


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
                    "/secrets",
                    headers={{"Origin": origin, "Access-Control-Request-Method": "POST"}},
                )
                for origin in {[*_ORIGINS, _UNLISTED]!r}
            ],
            await client.post("/health", content=b"{_BODY}"),
            await client.get("/internal/secrets/{_SECRET_ID}/value"),
        ]
    return [
        [r.status_code, r.headers.get("access-control-allow-origin")] for r in responses
    ]


async def placement():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("ATTACH DATABASE ':memory:' AS secrets")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(app.database.Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(KeyVersion(version=1, wrapped_dek=b"wrapped"))
        await session.flush()
        session.add(
            Secret(
                id=uuid.uuid4(),
                name="placement-probe",
                type="generic",
                ciphertext=b"c",
                nonce=b"n",
                key_version=1,
            )
        )
        await session.commit()
    found = {{}}
    async with engine.connect() as conn:
        for database in ("secrets", "main"):
            rows = await conn.execute(
                text(f"SELECT name FROM {{database}}.sqlite_master WHERE type = 'table'")
            )
            found[database] = sorted(row[0] for row in rows)
        rows = await conn.execute(text("SELECT name, key_version FROM secrets.secrets"))
        found["secret_rows"] = [list(row) for row in rows]
        rows = await conn.execute(text("SELECT version FROM secrets.key_versions"))
        found["key_versions"] = [row[0] for row in rows]
    await engine.dispose()
    return found


answers = asyncio.run(send())
where = asyncio.run(placement())
pool = app.database.engine.pool
for level in (logging.DEBUG, logging.INFO, logging.WARNING):
    logging.getLogger("app.probe").log(level, "app.probe %s-PROBE", logging.getLevelName(level))
print(
    "PROBE-RESULT "
    + json.dumps(
        {{
            "answers": answers,
            "pool": [pool.size(), pool._max_overflow, pool._pre_ping],
            "placement": where,
        }}
    ),
    flush=True,
)
"""

# (method, path, status) of each request the probe sends, in order.
_REQUESTS = [
    ("GET", "/health", 200),
    *[("OPTIONS", "/secrets", 200) for _ in _ORIGINS],
    ("OPTIONS", "/secrets", 400),
    ("POST", "/health", 405),
    ("GET", f"/internal/secrets/{_SECRET_ID}/value", 403),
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
                "DB_SCHEMA": "secrets",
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
    405, and an internal read refused for want of the token included, writes exactly
    one `herd.access` line, a JSON object carrying `timestamp`, `level`, `service`,
    `logger`, and `message`, with `method`, `path` (no query string), `status_code`,
    and a numeric `duration_ms`. No header, query value, or body appears in any line
    the process wrote."""
    result, lines = probe("INFO")
    assert [status for status, _ in result["answers"]] == [status for *_, status in _REQUESTS]

    access = _access_records(lines)
    assert [(r["method"], r["path"], r["status_code"]) for r in access] == _REQUESTS
    for record in access:
        assert {"timestamp", "level", "service", "logger", "message"} <= record.keys()
        assert record["service"] == "secrets"
        assert record["level"] == "INFO"
        assert isinstance(record["duration_ms"], int | float)
        assert record["duration_ms"] >= 0

    for sentinel in (_QUERY, _HEADER, _BODY):
        assert not _lines_holding(lines, sentinel), sentinel


def test_the_root_logger_is_the_json_handler_at_log_level(probe):
    """OPS-LOG-8 as deployed, after uvicorn's own logging setup: at `LOG_LEVEL=DEBUG` an
    application logger's DEBUG line is written once, as JSON naming the service. At
    `LOG_LEVEL=INFO` its INFO line is written once and its DEBUG line is not. At
    `LOG_LEVEL=WARNING` its INFO line and every access line are gone, and its WARNING
    line is still written once, as JSON."""
    _, lines = probe("DEBUG")
    debug = _lines_holding(lines, "app.probe DEBUG-PROBE")
    assert len(debug) == 1
    assert (_as_record(debug[0]) or {}).get("level") == "DEBUG"
    assert (_as_record(debug[0]) or {}).get("service") == "secrets"

    _, lines = probe("INFO")
    info = _lines_holding(lines, "app.probe INFO-PROBE")
    assert len(info) == 1
    assert (_as_record(info[0]) or {}).get("level") == "INFO"
    assert (_as_record(info[0]) or {}).get("service") == "secrets"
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
    Every run answers the same."""
    for log_level in _POOL:
        result, _ = probe(log_level)
        get, *preflights = result["answers"][: 2 + len(_ORIGINS)]
        assert get == [200, _LISTED], log_level
        assert preflights == [[200, origin] for origin in _ORIGINS] + [[400, None]], log_level


def test_the_pool_settings_reach_the_service_engine(probe):
    """`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING` (issue #1352,
    `docs/ENV_VARS.md`) configure the pool of the engine the service's sessions use:
    each of three runs gives the settings values of its own, and each run's pool holds
    its own values, so a value fixed in the service fails at least one run."""
    for log_level, pool in _POOL.items():
        result, _ = probe(log_level)
        assert result["pool"] == [
            int(pool["DB_POOL_SIZE"]),
            int(pool["DB_MAX_OVERFLOW"]),
            pool["DB_POOL_PRE_PING"] == "true",
        ], log_level


def test_both_tables_are_built_and_written_in_the_db_schema(probe):
    """`DB_SCHEMA` (compose passes `secrets`) is the schema both tables live in
    (OPS-SECRET-31, `docs/ENV_VARS.md`): built from the models, `key_versions` and
    `secrets` are in the database attached as `secrets` and not in the default one,
    and a key version and a secret written through the ORM are read back from there."""
    result, _ = probe("INFO")
    placement = result["placement"]
    assert placement["secrets"] == ["key_versions", "secrets"]
    assert placement["main"] == []
    assert placement["secret_rows"] == [["placement-probe", 1]]
    assert placement["key_versions"] == [1]
