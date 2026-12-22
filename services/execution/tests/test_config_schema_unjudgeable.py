"""A configure on a driver whose published schema the schema library cannot judge with
is judged by the registry (CFG-SCHEMA-5, CFG-SCHEMA-12, issue #1923).

Before issue #1923 a cyclic `$ref` in the stored schema made the validator raise
`RecursionError`, which no caller anticipated: the run-wide guard ended every
`configure` on that driver `FAILED` with `execution failed: RecursionError`, whatever
the arguments. A `$ref` the library cannot follow ended it the same way with the
library's own class, and a `pattern` or `patternProperties` key whose repetition count
is past the regex engine's limit with `OverflowError`, which the schema check let
through. The validator now raises `PublishedSchemaError` for each schema it cannot
read or judge with (and reads those patterns with RE2, CFG-SCHEMA-15), so the
configure falls back to the registry: arguments the registry takes reach the driver,
arguments it refuses answer its 422.

Functional, through `POST /execute/internal` with the real `get_driver_config_schema`
reading a seeded driver cache row; the device reads, the driver load, and the sandbox
are patched.
"""

import json
import logging
import re
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.driver_cache import DriverCache
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token
from app.services import execution_service as ex_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

# Written into every stored schema: no answer, row, or log record may carry it.
MARKER = "drv-marker-9e42"

SCHEMAS = {
    "ref-to-root": {"title": MARKER, "$ref": "#"},
    "allof-ref-to-root": {"title": MARKER, "allOf": [{"$ref": "#"}]},
    "defs-a-to-b-to-a": {
        "title": MARKER,
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
        "$ref": "#/$defs/a",
    },
    "ref-to-a-missing-target": {"title": MARKER, "$ref": "#/$defs/missing"},
    "ref-to-a-number": {"title": MARKER, "minimum": 1, "$ref": "#/minimum"},
    # Under `dependencies`, which only the schema check reads; it tests the pattern
    # with RE2.
    "pattern-outside-the-syntax-under-dependencies": {
        "title": MARKER,
        "dependencies": {"hostname": {"pattern": "(a)\\1"}},
    },
    # Past the step budget for every config (PUBLISHED_SCHEMA_STEP_BUDGET): 15 levels
    # of `allOf` over two `$ref`s to the next level, which makes no error.
    "past-the-step-budget": {
        "title": MARKER,
        "$defs": {
            **{
                f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
                for i in range(15)
            },
            "d15": {},
        },
        "$ref": "#/$defs/d0",
    },
    # Past the cap on errors for every config (PUBLISHED_SCHEMA_MAX_ERRORS): 15 levels
    # of `anyOf` over two `$ref`s to the next level, each leaf refusing the config.
    "past-the-error-cap": {
        "title": MARKER,
        "$defs": {
            **{
                f"d{i}": {"anyOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
                for i in range(15)
            },
            "d15": {"type": "string"},
        },
        "$ref": "#/$defs/d0",
    },
    "pattern-outside-the-syntax": {
        "title": MARKER,
        "properties": {"hostname": {"type": "string", "pattern": "(a)\\1"}},
    },
    "patterns-past-the-limit": {
        "title": MARKER,
        "patternProperties": {f"{c}{{996}}": {} for c in "abcdefghijklmnopqrstu"},
    },
}
# The fixed text each shape falls back with. The class is pinned only where HERD's own
# rule names it (CFG-SCHEMA-5): RecursionError for a cyclic `$ref`. Elsewhere the
# library picks the class, so None means "a bare class name", whichever.
FAILURE_TEXT = {
    "ref-to-root": "published schema could not judge the config (RecursionError)",
    "allof-ref-to-root": "published schema could not judge the config (RecursionError)",
    "defs-a-to-b-to-a": "published schema could not judge the config (RecursionError)",
    "ref-to-a-missing-target": None,
    "ref-to-a-number": None,
    "pattern-outside-the-syntax-under-dependencies": (
        "published schema uses a pattern outside the supported syntax"
    ),
    "past-the-step-budget": "published schema could not judge the config within 400000 steps",
    "past-the-error-cap": "published schema could not judge the config within 16384 errors",
    "pattern-outside-the-syntax": "published schema uses a pattern outside the supported syntax",
    "patterns-past-the-limit": (
        "published schema's patterns compile to more than 20000 instructions"
    ),
}
COULD_NOT_JUDGE_A_CLASS = re.compile(
    r"published schema could not judge the config \([A-Za-z_][A-Za-z0-9_]*\)"
)
FALLBACK_PREFIX = (
    "Driver-published schema unusable (PublishedSchemaError); falling back to registry: "
)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed(schema: dict) -> uuid.UUID:
    """A driver cache row holding the schema a load captured."""
    driver_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        session.add(
            DriverCache(
                driver_id=driver_id,
                sha256="abc",
                local_path="/tmp/driver",
                config_schema_json=json.dumps(schema),
            )
        )
        await session.commit()
    return driver_id


def _wire(monkeypatch, driver_id: uuid.UUID) -> MagicMock:
    device = {
        "id": str(uuid.uuid4()),
        "name": "r1",
        "driver_id": str(driver_id),
        "driver_sha256": "abc",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value={"sections": []}))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    sandbox = MagicMock(return_value={"success": True, "output": None, "duration_ms": 1})
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    return sandbox


async def _configure(client, device_id: str, method_kwargs: dict):
    return await client.post(
        "/execute/internal",
        json={
            "device_id": device_id,
            "user_id": str(uuid.uuid4()),
            "action": "configure",
            "method_kwargs": method_kwargs,
        },
    )


async def _runs() -> list[ExecutionRun]:
    async with TestSessionLocal() as session:
        return list((await session.execute(select(ExecutionRun))).scalars().all())


def _log_text(caplog) -> str:
    return "\n".join(f"{r.getMessage()} {vars(r)!r}" for r in caplog.records)


@pytest.mark.parametrize("shape", list(SCHEMAS))
async def test_a_configure_on_an_unjudgeable_published_schema_is_judged_by_the_registry(
    client, monkeypatch, caplog, shape
):
    driver_id = await _seed(SCHEMAS[shape])
    sandbox = _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    caplog.set_level(logging.INFO)

    taken = await _configure(client, device_id, {"hostname": "mgmt"})
    refused = await _configure(client, device_id, {"bogus": 1})

    assert taken.status_code == 201, taken.text
    assert (taken.json()["status"], taken.json()["error"]) == ("SUCCESS", None)
    assert sandbox.call_count == 1
    assert sandbox.call_args.kwargs["method_kwargs"] == {"hostname": "mgmt"}
    assert (refused.status_code, refused.json()) == (
        422,
        {
            "detail": "device 'r1': config failed schema validation at the top level: "
            "does not allow the field 'bogus'"
        },
    )
    assert sorted((r.status, r.error or "") for r in await _runs()) == [
        (
            "FAILED",
            "device 'r1': config failed schema validation at the top level: "
            "does not allow the field 'bogus'",
        ),
        ("SUCCESS", ""),
    ]
    fallbacks = [
        (r.levelno, r.getMessage(), r.error_class, r.driver_id)
        for r in caplog.records
        if r.getMessage().startswith("Driver-published schema unusable")
    ]
    assert [(level, cls, drv) for level, _, cls, drv in fallbacks] == 2 * [
        (logging.WARNING, "PublishedSchemaError", str(driver_id))
    ]
    for _, message, _, _ in fallbacks:
        assert message.startswith(FALLBACK_PREFIX), message
        text = message[len(FALLBACK_PREFIX) :]
        if FAILURE_TEXT[shape] is not None:
            assert text == FAILURE_TEXT[shape]
        else:
            assert COULD_NOT_JUDGE_A_CLASS.fullmatch(text), text
    assert "execution failed" not in _log_text(caplog)
    assert MARKER not in taken.text + refused.text
    assert MARKER not in _log_text(caplog)


class _JumpingClock:
    """A processor-time clock three seconds later at each read: every judgment that
    reads it after its deadline is past the two-second ceiling."""

    def __init__(self) -> None:
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return 3.0 * self.reads


async def test_a_configure_past_the_processor_time_ceiling_is_judged_by_the_registry(
    client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's ceiling, through the route: the judgment ends as a spent budget
    does, with its own fixed text, and the registry judges the arguments."""
    from herd_common import device_config

    # More than 256 steps for any arguments: the clock is read again past 256.
    driver_id = await _seed(
        {
            "title": MARKER,
            "not": {"anyOf": [{"enum": list(range(200))}, {"enum": list(range(200, 400))}]},
        }
    )
    sandbox = _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    clock = _JumpingClock()
    monkeypatch.setattr(device_config, "_cpu_clock", clock)
    caplog.set_level(logging.INFO)

    taken = await _configure(client, device_id, {"hostname": "mgmt"})
    refused = await _configure(client, device_id, {"bogus": 1})

    assert taken.status_code == 201, taken.text
    assert sandbox.call_count == 1
    assert refused.status_code == 422, refused.text
    assert clock.reads >= 4
    texts = [
        r.getMessage()[len(FALLBACK_PREFIX) :]
        for r in caplog.records
        if r.getMessage().startswith(FALLBACK_PREFIX) and r.levelno == logging.WARNING
    ]
    assert texts == 2 * [
        "published schema could not judge the config within 2000 milliseconds of processor time"
    ]
    assert MARKER not in taken.text + refused.text + _log_text(caplog)


async def test_a_configure_past_the_read_ceiling_is_judged_by_the_registry(
    client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's read ceiling, through the route: a read whose clock passes one
    second of processor time makes the schema unusable with its own fixed text, and
    the registry judges the arguments (it refuses the field `bogus`, which the
    published schema allows); the refusal is the read's answer for that schema, so
    the second configure logs the same text."""
    from herd_common import device_config

    driver_id = await _seed({"title": MARKER + " read", "properties": {"vlan": {}}})
    sandbox = _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    clock = _JumpingClock()
    monkeypatch.setattr(device_config, "_read_cpu_clock", clock)
    caplog.set_level(logging.INFO)

    taken = await _configure(client, device_id, {"hostname": "mgmt"})
    refused = await _configure(client, device_id, {"bogus": 1})

    assert taken.status_code == 201, taken.text
    assert sandbox.call_count == 1
    assert refused.status_code == 422, refused.text
    assert clock.reads == 2
    texts = [
        r.getMessage()[len(FALLBACK_PREFIX) :]
        for r in caplog.records
        if r.getMessage().startswith(FALLBACK_PREFIX) and r.levelno == logging.WARNING
    ]
    assert texts == 2 * [
        "published schema could not be read within 1000 milliseconds of processor time"
    ]
    assert MARKER not in taken.text + refused.text + _log_text(caplog)


async def test_a_configure_with_a_match_past_the_cap_is_judged_by_the_registry(
    client, monkeypatch, caplog
):
    """CFG-SCHEMA-15's cap on one match, through the route: a `hostname` whose one match
    would cost more than 32,768 steps ends the judgment before the match runs, and the
    registry judges the arguments (it refuses a hostname past 128 characters); a short
    hostname is judged by the published schema and reaches the driver."""
    driver_id = await _seed(
        {
            "title": MARKER,
            "properties": {"hostname": {"type": "string", "pattern": "^[a-z]{0,1000}$"}},
        }
    )
    sandbox = _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    caplog.set_level(logging.INFO)

    taken = await _configure(client, device_id, {"hostname": "abc"})
    assert not [r for r in caplog.records if r.getMessage().startswith(FALLBACK_PREFIX)]
    refused = await _configure(client, device_id, {"hostname": "a" * 5000})

    assert taken.status_code == 201, taken.text
    assert sandbox.call_count == 1
    assert sandbox.call_args.kwargs["method_kwargs"] == {"hostname": "abc"}
    assert (refused.status_code, refused.json()) == (
        422,
        {
            "detail": "device 'r1': config failed schema validation at hostname: "
            "must be at most 128 characters long"
        },
    )
    texts = [
        r.getMessage()[len(FALLBACK_PREFIX) :]
        for r in caplog.records
        if r.getMessage().startswith(FALLBACK_PREFIX) and r.levelno == logging.WARNING
    ]
    assert texts == [
        "published schema could not judge the config within 32768 steps for one pattern match"
    ]
    assert MARKER not in taken.text + refused.text + _log_text(caplog)


async def test_a_configure_on_a_self_referencing_published_schema_is_judged_by_it(
    client, monkeypatch
):
    """A healthy recursive schema judges, through the route, arguments as deep as the
    route takes (63 levels); it is the published schema that judged, since the
    registry refuses the field `a`."""
    driver_id = await _seed(
        {"type": "object", "properties": {"a": {"$ref": "#"}}, "additionalProperties": False}
    )
    sandbox = _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    kwargs: dict = {}
    for _ in range(62):
        kwargs = {"a": kwargs}

    taken = await _configure(client, device_id, kwargs)
    refused = await _configure(client, device_id, {"a": {"b": 1}})

    assert taken.status_code == 201, taken.text
    assert taken.json()["status"] == "SUCCESS"
    assert sandbox.call_count == 1
    assert (refused.status_code, refused.json()) == (
        422,
        {
            "detail": "device 'r1': config failed schema validation at a: "
            "does not allow the field 'b'"
        },
    )


async def test_the_registry_judges_a_fallback_outside_the_published_schema_error(
    client, monkeypatch
):
    """The registry validation of a fallback runs past the handling of the
    published-schema error, as inventory's does: no exception is being handled when
    it runs, so its refusal carries no published-schema error as its context."""
    driver_id = await _seed(SCHEMAS["past-the-step-budget"])
    _wire(monkeypatch, driver_id)
    device_id = ex_router.fetch_device.return_value["id"]
    real = ex_service.validate_device_config
    handling: list = []
    raised: list = []

    def registry(*args, **kwargs):
        handling.append(sys.exc_info()[1])
        try:
            return real(*args, **kwargs)
        except Exception as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(ex_service, "validate_device_config", registry)

    taken = await _configure(client, device_id, {"hostname": "mgmt"})
    refused = await _configure(client, device_id, {"bogus": 1})

    assert taken.status_code == 201, taken.text
    assert refused.status_code == 422, refused.text
    assert handling == [None, None]
    assert len(raised) == 1
    assert raised[0].__context__ is None
    assert raised[0].__cause__ is None


def test_every_test_here_reads_schema_clocks_that_stand_still():
    """The suite's `_schema_clocks_stand_still` fixture holds both published-schema
    clocks still, so a judgment ends at a counted bound on any host: a reading after
    work reads the same as one before it."""
    import time

    from herd_common import device_config

    assert device_config._cpu_clock is not time.thread_time
    assert device_config._read_cpu_clock is not time.thread_time
    before = (device_config._cpu_clock(), device_config._read_cpu_clock())
    sum(i * i for i in range(200_000))
    assert (device_config._cpu_clock(), device_config._read_cpu_clock()) == before


def test_a_judgment_at_the_recursion_limit_runs_no_collection_there(monkeypatch):
    """The suite's `_judgments_run_with_the_collector_off` fixture, on a judgment of
    `{"$ref": "#"}`, which walks to the interpreter's recursion limit. Deep in the walk
    a closed event loop is left waiting in a reference cycle and an object whose
    finalizer raises is dropped; then, one frame above the deepest frame the
    interpreter allows, the youngest generation's threshold is set to 1 and new objects
    the collector counts are made (instances of a plain class: an empty list can come
    from CPython's free list, which the count does not see), which runs a collection at
    that frame when the collector is on. The
    collector is off there and the loop is still waiting; the finalizer's ValueError
    reached `sys.unraisablehook` during the walk; and each judgment leaves the
    collector as it found it, on or off."""
    import asyncio
    import gc
    import sys
    import weakref

    from herd_common import device_config
    from herd_common.device_config import (
        PublishedSchemaError,
        validate_device_config_with_schema,
    )

    class AtTheLimit(Exception):
        pass

    class RaisesWhenFinalized:
        def __del__(self):
            raise ValueError("raised on purpose")

    class Counted:
        pass

    seen_there: list[bool] = []
    waiting: list[weakref.ref] = []

    def frames():
        frame, count = sys._getframe(), 0
        while frame is not None:
            frame, count = frame.f_back, count + 1
        return count

    def one_frame_above_the_limit():
        try:
            one_frame_above_the_limit()
        except RecursionError:
            raise AtTheLimit from None
        except AtTheLimit:
            # Only builtins are called from here, and a builtin takes no frame.
            seen_there.append(gc.isenabled())
            thresholds = gc.get_threshold()
            gc.set_threshold(1)
            made: list[Counted] = []
            while len(made) < 8:
                made.append(Counted())
            gc.set_threshold(*thresholds)
            seen_there.append(waiting[0]() is not None)

    library_spend = device_config._spend

    def spend(steps: int):
        if not waiting and frames() > sys.getrecursionlimit() - 100:
            loop = asyncio.new_event_loop()
            loop.close()
            cycle = {"loop": loop}
            cycle["cycle"] = cycle
            waiting.append(weakref.ref(loop))
            del loop, cycle
            RaisesWhenFinalized()
            one_frame_above_the_limit()
        library_spend(steps)

    reported: list = []
    monkeypatch.setattr(device_config, "_spend", spend)
    monkeypatch.setattr(sys, "unraisablehook", reported.append)

    def judge():
        with pytest.raises(PublishedSchemaError) as exc:
            validate_device_config_with_schema(
                "Management", {"vlan": 10}, schema={"$ref": "#"}, role="r1"
            )
        assert str(exc.value) == "published schema could not judge the config (RecursionError)"

    assert gc.isenabled()
    judge()
    assert seen_there == [False, True]
    assert [(type(r.exc_value), str(r.exc_value)) for r in reported] == [
        (ValueError, "raised on purpose")
    ]
    assert gc.isenabled()
    gc.disable()
    try:
        judge()
        assert not gc.isenabled()
    finally:
        gc.enable()
    gc.collect()
    assert waiting[0]() is None
    assert len(reported) == 1
