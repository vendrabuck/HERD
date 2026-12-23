"""Deliberate unit tests for app.services.published_schema.

Every consumer test (test_device_configs.py, test_drivers.py) patches the
resolver functions at the router boundary, so the module's own HTTP-handling
branches (the 200 parse-and-validate guard, the non-200 fallback, the
transport-error fallback, and the in-process TTL memo) were never directly
exercised (issue #567). httpx.AsyncClient is routed through httpx.MockTransport
by subclassing it and monkeypatching the module's `httpx.AsyncClient` name, the
same idiom used in notifications/tests/test_contact_client.py and
ai-orchestrator/tests/test_inventory_client.py; no production code changes.
"""

import uuid

import httpx
import pytest
from app.models.driver_package import DriverPackage
from app.services import published_schema as mod


def _make_driver(**overrides) -> DriverPackage:
    """An unpersisted DriverPackage; the resolver only reads plain attributes."""
    defaults = dict(
        id=uuid.uuid4(),
        name=f"driver-{uuid.uuid4().hex[:8]}",
        connection_type="Management",
        filename="driver.zip",
        storage_key="drivers/driver.zip",
        size_bytes=1024,
        sha256=uuid.uuid4().hex,
        uploaded_by="tester",
        supports_dry_run=False,
    )
    defaults.update(overrides)
    return DriverPackage(**defaults)


def _patch_transport(monkeypatch, handler):
    """Route app.services.published_schema's httpx.AsyncClient through a MockTransport."""
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    class PatchedAsync(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.published_schema.httpx.AsyncClient", PatchedAsync)


@pytest.fixture(autouse=True)
def _clear_memo():
    """Every test starts and ends with a clean memo so cases cannot leak state."""
    mod._invalidate_memo()
    yield
    mod._invalidate_memo()


@pytest.mark.asyncio
async def test_valid_200_parses_and_returns_schema(monkeypatch):
    driver = _make_driver()
    published = {
        "type": "object",
        "properties": {"hostname": {"type": "string"}},
        "additionalProperties": False,
    }
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.url.path == f"/drivers/{driver.id}/config-schema"
        assert request.headers["X-Internal-Token"] == "test-token"
        assert request.url.params["sha256"] == driver.sha256
        assert request.url.params["filename"] == driver.filename
        assert request.url.params["connection_type"] == driver.connection_type
        return httpx.Response(200, json={"has_schema": True, "schema": published})

    _patch_transport(monkeypatch, handler)

    result = await mod.published_schema_for_driver(driver)
    assert result == published
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_200_malformed_body_falls_back_to_none(monkeypatch):
    """has_schema True but schema is not a dict must not be trusted verbatim."""
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_schema": True, "schema": "not-a-dict"})

    _patch_transport(monkeypatch, handler)

    result = await mod.published_schema_for_driver(driver)
    assert result is None


@pytest.mark.asyncio
async def test_200_has_schema_false_falls_back_to_none(monkeypatch):
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_schema": False, "schema": None})

    _patch_transport(monkeypatch, handler)

    result = await mod.published_schema_for_driver(driver)
    assert result is None


@pytest.mark.asyncio
async def test_non_200_falls_back_to_none_with_warning(monkeypatch, caplog):
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "execution unavailable"})

    _patch_transport(monkeypatch, handler)

    with caplog.at_level("WARNING"):
        result = await mod.published_schema_for_driver(driver)
    assert result is None
    assert any("execution config-schema returned 503" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_transport_error_falls_back_to_none(monkeypatch, caplog):
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    _patch_transport(monkeypatch, handler)

    with caplog.at_level("WARNING"):
        result = await mod.published_schema_for_driver(driver)
    assert result is None
    assert any("could not resolve published schema" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_memo_hit_within_ttl_skips_second_http_call(monkeypatch):
    driver = _make_driver()
    published = {"type": "object", "properties": {}}
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"has_schema": True, "schema": published})

    _patch_transport(monkeypatch, handler)

    first = await mod.published_schema_for_driver(driver)
    second = await mod.published_schema_for_driver(driver)

    assert first == published
    assert second == published
    assert calls["n"] == 1  # second call served from the memo, no second request


@pytest.mark.asyncio
async def test_invalidate_memo_forces_a_fresh_fetch(monkeypatch):
    """The _invalidate_memo test hook (previously caller-less) clears the memo
    so a case can force a second real fetch within the same TTL window."""
    driver = _make_driver()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"has_schema": True, "schema": {"type": "object"}})

    _patch_transport(monkeypatch, handler)

    await mod.published_schema_for_driver(driver)
    assert calls["n"] == 1

    mod._invalidate_memo()

    await mod.published_schema_for_driver(driver)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_memo_is_keyed_per_driver_sha256(monkeypatch):
    """A different driver (different id/sha256) must not hit another driver's memo entry."""
    driver_a = _make_driver()
    driver_b = _make_driver()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"has_schema": True, "schema": {"type": "object"}})

    _patch_transport(monkeypatch, handler)

    await mod.published_schema_for_driver(driver_a)
    await mod.published_schema_for_driver(driver_b)

    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_published_schema_for_device_returns_none_when_no_driver():
    """The driver-is-None early return in published_schema_for_device: a device
    whose template has no linked driver must resolve to None without any HTTP
    attempt (no transport is patched, so a real call would fail the test)."""

    class _NoDriverTemplate:
        driver = None

    class _Device:
        template = _NoDriverTemplate()

    result = await mod.published_schema_for_device(_Device())
    assert result is None


@pytest.mark.asyncio
async def test_published_schema_for_device_returns_none_when_no_template():
    class _Device:
        template = None

    result = await mod.published_schema_for_device(_Device())
    assert result is None


@pytest.mark.asyncio
async def test_published_schema_for_device_delegates_to_driver_fetch(monkeypatch):
    driver = _make_driver()
    published = {"type": "object", "properties": {"ip": {"type": "string"}}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_schema": True, "schema": published})

    _patch_transport(monkeypatch, handler)

    class _Template:
        driver = None

    template = _Template()
    template.driver = driver

    class _Device:
        pass

    device = _Device()
    device.template = template

    result = await mod.published_schema_for_device(device)
    assert result == published


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [[{"has_schema": True, "schema": {}}], "schema", 1, None])
async def test_200_body_not_an_object_falls_back_to_none(monkeypatch, body):
    """A 200 whose JSON is not an object is malformed: the registry is used
    (fail open), never an AttributeError (issue #1096)."""
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    _patch_transport(monkeypatch, handler)

    result = await mod.published_schema_for_driver(driver)
    assert result is None


# --- A published schema's structural bounds, where inventory receives it (CFG-SCHEMA-16)

PAST_A_BOUND = {
    "objects": (
        {"type": "object", "x-objects": [{} for _ in range(200)]},
        "published schema holds more than 200 JSON objects",
    ),
    "string": (
        {"type": "object", "description": "d" * 1025},
        "published schema holds a string longer than 1024 characters",
    ),
    "size": (
        {"type": "object", "x-filler": ["a" * 1000] * 66},
        "published schema is larger than 65536 bytes of JSON",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", list(PAST_A_BOUND))
async def test_a_schema_past_a_bound_is_refused_once_where_it_is_received(
    monkeypatch, caplog, bound
):
    schema, problem = PAST_A_BOUND[bound]
    driver = _make_driver()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"has_schema": True, "schema": schema})

    _patch_transport(monkeypatch, handler)
    caplog.set_level("WARNING", logger=mod.logger.name)

    assert await mod.published_schema_for_driver(driver) is None
    assert await mod.published_schema_for_driver(driver) is None
    assert calls["n"] == 1  # the refusal is remembered like any answer
    assert [r.getMessage() for r in caplog.records] == [
        f"published schema for driver {driver.id} is past a published schema's bounds "
        f"({problem}); using registry"
    ]


AT_THE_BOUNDS = {
    "objects": {"type": "object", "x-objects": [{} for _ in range(199)]},
    # 200 objects; the booleans and lists in `default` are data and add nothing.
    "objects-with-data-named-after-keywords": {
        "type": "object",
        "default": {"not": True, "allOf": [True, False], "properties": {"a": True, "b": []}},
        "x-objects": [{} for _ in range(197)],
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", list(AT_THE_BOUNDS))
async def test_a_schema_at_the_bounds_is_received_whole(monkeypatch, bound):
    schema = AT_THE_BOUNDS[bound]
    driver = _make_driver()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"has_schema": True, "schema": schema})

    _patch_transport(monkeypatch, handler)
    assert await mod.published_schema_for_driver(driver) == schema


def test_the_memo_holds_at_most_256_answers_dropping_the_oldest():
    assert mod._MEMO_MAX_ENTRIES == 256
    for i in range(300):
        mod._remember((f"d{i}", "sha"), 1000.0, None)
        assert len(mod._MEMO) <= 256
    assert len(mod._MEMO) == 256
    assert ("d43", "sha") not in mod._MEMO
    assert ("d44", "sha") in mod._MEMO
    assert ("d299", "sha") in mod._MEMO


def test_a_store_drops_the_expired_answers():
    mod._remember(("old", "sha"), 0.0, None)  # expires at 30.0
    mod._remember(("live", "sha"), 10.0, None)  # expires at 40.0
    mod._remember(("new", "sha"), 30.0, None)
    assert set(mod._MEMO) == {("live", "sha"), ("new", "sha")}


def test_storing_an_answer_again_makes_it_the_newest():
    """A full memo: storing `d100` again moves it to the newest place and drops no
    other answer, so 101 new answers then drop `d0` to `d99` and `d101`, never it."""
    for i in range(256):
        mod._remember((f"d{i}", "sha"), 1000.0, None)
    mod._remember(("d100", "sha"), 1000.0, {"type": "object"})
    assert len(mod._MEMO) == 256
    assert ("d0", "sha") in mod._MEMO
    for i in range(101):
        mod._remember((f"n{i}", "sha"), 1000.0, None)
    assert mod._MEMO[("d100", "sha")] == (1030.0, {"type": "object"})
    assert ("d101", "sha") not in mod._MEMO
    assert ("d102", "sha") in mod._MEMO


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
    that frame when the collector is on. The collector is off there and the loop is
    still waiting; the finalizer's ValueError reached `sys.unraisablehook` during the
    walk; and each judgment leaves the collector as it found it, on or off."""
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
