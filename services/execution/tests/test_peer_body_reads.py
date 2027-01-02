"""Every read of another HERD service's JSON body in execution takes its documented
failure path on a body it cannot use (issue #2032).

The space per site: a body nested past the decoder's recursion limit, a body that is not
JSON, each wrong top-level type, and a wrong-typed field. Each bad body that can hold text
holds MARKER, and no exception or log line may hold it.
"""

import json
import uuid

import httpx
import pytest
from app.config import settings
from app.routers import executions
from app.services import health_scheduler
from app.services.device_visibility import VisibleDevicesUnavailable, fetch_visible_device_ids
from app.services.execution_service import fetch_device, fetch_template
from app.services.nats_consumer import _create_dynamic_device, _verify_reservation_event
from app.services.vlan_service import fetch_fabric_id
from app.services.wiring import upstream
from app.services.wiring.upstream import TransientUpstreamError
from fastapi import HTTPException

MARKER = "peer-body-marker-2032"
# Far past every interpreter's limit: the depth at which the decoder raises differs.
DEEP = b"[" * 100_000 + b"]" * 100_000
A = str(uuid.UUID(int=1))
B = str(uuid.UUID(int=2))

UNPARSED = {"too_deep": (DEEP, "too_deep"), "html": (f"<p>{MARKER}".encode(), "not_json")}
TOP = {
    "object": json.dumps({MARKER: MARKER}).encode(),
    "list": json.dumps([MARKER]).encode(),
    "string": json.dumps(MARKER).encode(),
    "number": b"5",
    "null": b"null",
}
NOT_AN_OBJECT = {
    **UNPARSED,
    **{name: (body, "wrong_type") for name, body in TOP.items() if name != "object"},
}
NOT_A_LIST = {
    **UNPARSED,
    **{name: (body, "wrong_type") for name, body in TOP.items() if name != "list"},
}


def _fields(*bodies) -> dict:
    return {f"field_{i}": (json.dumps(b).encode(), "wrong_field") for i, b in enumerate(bodies)}


@pytest.fixture
def peer(monkeypatch):
    """Answer every request of the code under test with one raw body."""
    answer = {"status": 200, "body": b"{}"}
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            answer["status"],
            content=answer["body"],
            headers={"content-type": "application/json"},
        )
    )
    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    return answer


def _no_leak(caplog, *texts):
    for text in [r.getMessage() for r in caplog.records] + list(texts):
        assert MARKER not in text
        assert "recursion" not in text and "Expecting value" not in text


WIRE = {
    "id": A,
    "device_a_id": A,
    "port_a": "p1",
    "device_b_id": B,
    "port_b": "p2",
    "layer": "L1",
}
ROUTE = {"device_id": A, "destination": "10.0.0.0/24", "interface": "eth0", "next_hop": None}


def _fork(**changes) -> dict:
    return {"wires_keyed_by_line": True, "connections": [WIRE], "l3_routes": [ROUTE], **changes}


async def _create(client):
    return await _create_dynamic_device(
        client, template_id=A, reservation_id=B, field_data={}, request_id=A
    )


async def _verify(client):
    event = {"event": "reservation.created", "reservation_id": A}
    return await _verify_reservation_event(event, client)


# One id in the spellings `uuid.UUID` reads and no HERD service sends.
LETTERED = uuid.UUID("abcdef00-0000-4000-8000-00000000000a")
RESPELLED = [str(LETTERED).upper(), LETTERED.hex, LETTERED.urn, f"{{{LETTERED}}}"]

# site: (call, status, wrong-field bodies)
TRANSIENT_SITES = {
    "device": (lambda c: upstream._fetch_device(A, c), 200, []),
    "template": (lambda c: upstream._fetch_template(A, c), 200, []),
    "hypervisor": (lambda c: upstream._fetch_hypervisor(A, c), 200, []),
    "secret": (
        lambda c: upstream._fetch_secret_value(A, c),
        200,
        [
            {},
            {"data": None},
            {"data": [MARKER]},
            {"data": MARKER},
            {"data": {"username": MARKER, "port": 22}},
            {"data": {"username": None}},
        ],
    ),
    "latest_config": (
        lambda c: upstream._fetch_latest_config(A, c),
        200,
        [{}, {"config": None}, {"config": [MARKER]}, {"config": MARKER}],
    ),
    "fork": (
        lambda c: upstream._fetch_fork_intended_wires(A, c),
        200,
        [
            {"wires_keyed_by_line": True},
            _fork(connections=None),
            _fork(connections={MARKER: 1}),
            _fork(connections=[MARKER]),
            _fork(connections=[{**WIRE, "layer": 1}]),
            _fork(connections=[{**WIRE, "device_a_id": 5}]),
            _fork(connections=[{**WIRE, "device_b_id": MARKER}]),
            *(_fork(connections=[{**WIRE, "device_a_id": odd}]) for odd in RESPELLED),
            *(_fork(connections=[{**WIRE, "device_b_id": odd}]) for odd in RESPELLED),
            _fork(connections=[{**WIRE, "port_a": None}]),
            _fork(connections=[{**WIRE, "port_b": 7}]),
            _fork(connections=[WIRE, {k: v for k, v in WIRE.items() if k != "port_b"}]),
            _fork(l3_routes={MARKER: 1}),
            _fork(l3_routes=False),
            _fork(l3_routes=[MARKER]),
            _fork(l3_routes=[{**ROUTE, "device_id": None}]),
            *(_fork(l3_routes=[{**ROUTE, "device_id": odd}]) for odd in RESPELLED),
            _fork(l3_routes=[{**ROUTE, "destination": 5}]),
            _fork(l3_routes=[{**ROUTE, "interface": None}]),
        ],
    ),
    "fabric": (
        lambda c: fetch_fabric_id(A),
        200,
        [
            {},
            {"fabric_id": None},
            {"fabric_id": MARKER},
            {"fabric_id": int("1" * 32)},
            {"fabric_id": A, "device_ids": None},
            {"fabric_id": A, "device_ids": {B: B}},
            {"fabric_id": A, "device_ids": [B, MARKER]},
            {"fabric_id": A, "device_ids": [B, None]},
        ],
    ),
    "verify_event": (
        _verify,
        200,
        [{}, {"status": None}, {"status": True}, {"status": ["ACTIVE"]}],
    ),
    "create_device": (_create, 201, [{}, {"id": None}, {"id": 5}, {"id": MARKER}]),
}
_CASES = [
    pytest.param(site, body, reason, id=f"{site}-{name}")
    for site, (_, _, fields) in TRANSIENT_SITES.items()
    for name, (body, reason) in {**NOT_AN_OBJECT, **_fields(*fields)}.items()
]


@pytest.mark.asyncio
@pytest.mark.parametrize("site,body,reason", _CASES)
async def test_an_unusable_body_is_transient_and_named_by_its_reason(
    peer, caplog, site, body, reason
):
    """The event is redelivered, or the retry tick leaves its rows: such a body is never
    read as an absent record, an empty fork, or a status that does not corroborate."""
    caplog.set_level("DEBUG")
    call, status, _ = TRANSIENT_SITES[site]
    peer.update(status=status, body=body)
    async with httpx.AsyncClient() as client:
        with pytest.raises(TransientUpstreamError) as failed:
            await call(client)
    assert str(failed.value).endswith(f"({reason})")
    assert failed.value.__cause__ is None
    assert failed.value.__suppress_context__ or failed.value.__context__ is None
    _no_leak(caplog, str(failed.value))


@pytest.mark.asyncio
async def test_a_usable_fork_is_read_as_before(peer):
    """The honest direction: only L1 rows are hops, a missing layer is L1, a row of
    another layer is not judged as a hop, and null or absent routes are no intent."""
    unlayered = {k: v for k, v in WIRE.items() if k != "layer"}
    other = {"layer": "L2", "device_a_id": None}
    peer["body"] = json.dumps(_fork(connections=[WIRE, unlayered, other])).encode()
    intent = await upstream._fetch_fork_intended_wires(A)
    assert list(intent) == [WIRE, unlayered]
    assert intent.l3_routes == {A: [ROUTE]}
    for body in (_fork(l3_routes=None), {"wires_keyed_by_line": True, "connections": []}):
        peer["body"] = json.dumps(body).encode()
        assert (await upstream._fetch_fork_intended_wires(A)).l3_routes == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch", [fetch_device, fetch_template])
@pytest.mark.parametrize("name", list(NOT_AN_OBJECT))
async def test_the_on_demand_reads_answer_503_malformed(peer, caplog, fetch, name):
    peer["body"], reason = NOT_AN_OBJECT[name]
    with pytest.raises(HTTPException) as failed:
        await fetch(uuid.UUID(A))
    assert failed.value.status_code == 503
    assert failed.value.detail.endswith("upstream service answered with a malformed body")
    assert reason in caplog.text
    _no_leak(caplog, failed.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    list(
        {
            **NOT_AN_OBJECT,
            **_fields({}, {"device_ids": MARKER}, {"device_ids": [A, 5]}, {"device_ids": [MARKER]}),
        }.values()
    ),
)
async def test_the_visibility_read_fails_closed(peer, caplog, body, reason):
    peer["body"] = body
    with pytest.raises(VisibleDevicesUnavailable):
        await fetch_visible_device_ids(A, "Bearer t")
    assert f"({reason})" in caplog.text
    _no_leak(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    list(
        {
            **NOT_A_LIST,
            **_fields([MARKER], [{"id": A}], [{"id": 5, "user_id": A}], [{"id": A, "user_id": 5}]),
        }.values()
    ),
)
async def test_the_execute_reservation_check_fails_closed(peer, caplog, body, reason):
    peer["body"] = body
    with pytest.raises(HTTPException) as failed:
        await executions._assert_execute_reservation(
            uuid.UUID(A), uuid.UUID(B), {"role": "admin", "sub": A}
        )
    assert (failed.value.status_code, failed.value.detail) == (
        503,
        executions.EXECUTE_RESERVATION_UNAVAILABLE_DETAIL,
    )
    assert f"({reason})" in caplog.text
    _no_leak(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    list({**NOT_AN_OBJECT, **_fields({}, {"config": None}, {"config": [MARKER]})}.values()),
)
async def test_the_retrys_config_read_fails_closed(peer, caplog, body, reason):
    from types import SimpleNamespace

    peer["body"] = body
    run = SimpleNamespace(id=A, device_id=B, input_params={"config_version_id": A})
    with pytest.raises(HTTPException) as failed:
        await executions._recover_masked_kwargs(run, "Bearer t")
    assert (failed.value.status_code, failed.value.detail) == (
        503,
        executions.RETRY_CONFIG_UNAVAILABLE_DETAIL,
    )
    assert f"({reason})" in caplog.text
    _no_leak(caplog)


# --- the health poll registry (OPS-POLL-2) --------------------------------------------


def _row(interval, device_id=A) -> dict:
    return {"device_id": device_id, "resolved_interval_seconds": interval}


BAD_ROWS = {
    "true": _row(True),
    "false": _row(False),
    "string": _row("60"),
    "fraction": _row(60.9),
    "whole_float": _row(60.0),
    "null": _row(None),
    "no_interval": {"device_id": A},
    "no_id": {"resolved_interval_seconds": 60},
    "id_not_a_uuid": _row(60, MARKER),
    "id_a_number": _row(60, int("1" * 32)),
    "not_an_object": MARKER,
    "a_list": [A, 60],
}
# Readable rows with nothing to poll: only the interval is below the floor.
LOW_ROWS = {"below_the_floor": _row(29), "zero": _row(0), "negative": _row(-60)}


@pytest.fixture
async def refresh(peer, monkeypatch):
    """Refresh the registry from one body, over a previous registry of one device; the
    database steps after it are recorded, not run."""
    previous = {uuid.UUID(B): 120}
    seeded = []

    async def _record(db, device_ids, now):
        seeded.append(set(device_ids))

    monkeypatch.setattr(health_scheduler, "_seed_missing_status_rows", _record)
    monkeypatch.setattr(health_scheduler, "_make_unregistered_rows_due", _record)
    monkeypatch.setattr(health_scheduler, "_registry", dict(previous))
    monkeypatch.setattr(health_scheduler, "_registry_last_refresh", None)

    async def _refresh(body: bytes):
        from datetime import datetime, timezone

        peer["body"] = body
        async with httpx.AsyncClient() as client:
            await health_scheduler._refresh_registry_if_due(
                client, datetime.now(timezone.utc), None
            )
        return health_scheduler._registry, seeded

    _refresh.previous = previous
    return _refresh


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    list(
        {
            **NOT_A_LIST,
            **_fields(
                *([row] for row in BAD_ROWS.values()),
                list(BAD_ROWS.values()),
                [LOW_ROWS["below_the_floor"], BAD_ROWS["string"]],
            ),
        }.values()
    ),
)
async def test_an_unusable_registry_answer_keeps_the_previous_registry(
    refresh, caplog, body, reason
):
    """Rows of which not one is usable are an unusable answer, not an empty registry,
    unless each is readable and only its interval is below the floor (the next test)."""
    registry, seeded = await refresh(body)
    assert registry == refresh.previous
    assert seeded == []
    assert health_scheduler._registry_last_refresh is None
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"health scheduler: registry answer unusable ({reason})"
    ]
    _no_leak(caplog)


@pytest.mark.asyncio
async def test_an_empty_list_is_an_honest_empty_registry(refresh, caplog):
    registry, seeded = await refresh(b"[]")
    assert registry == {}
    assert seeded == [set(), set()]
    assert health_scheduler._registry_last_refresh is not None
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows", [*([row] for row in LOW_ROWS.values()), list(LOW_ROWS.values())], ids=len
)
async def test_rows_all_below_the_floor_are_an_honest_answer_with_nothing_to_poll(
    refresh, caplog, rows
):
    """One skip count per refresh, as for a registry with some usable rows, and the
    refresh time is set, so inventory is not asked again on every tick."""
    registry, _ = await refresh(json.dumps(rows).encode())
    assert registry == {}
    assert health_scheduler._registry_last_refresh is not None
    n = len(rows)
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"health scheduler: skipped {n} of {n} registry rows without a usable id or interval"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [*BAD_ROWS, *LOW_ROWS])
async def test_a_row_without_a_usable_id_or_interval_is_skipped(refresh, caplog, bad):
    floor = health_scheduler.MIN_REGISTRY_INTERVAL_SECONDS
    good = str(uuid.UUID(int=3))
    registry, _ = await refresh(
        json.dumps([{**BAD_ROWS, **LOW_ROWS}[bad], _row(floor, good)]).encode()
    )
    assert registry == {uuid.UUID(good): floor}
    assert "skipped 1 of 2 registry rows" in caplog.text
    _no_leak(caplog)


@pytest.mark.asyncio
async def test_a_refused_registry_read_logs_the_status_only(refresh, peer, caplog):
    peer["status"] = 502
    registry, _ = await refresh(MARKER.encode())
    assert registry == refresh.previous
    assert "registry fetch answered 502" in caplog.text
    _no_leak(caplog)


# --- the flag reads of herd_common.acl (CFG-EXEC-1) -------------------------------------

BAD_FLAGS = [{}, *({"allowed": v} for v in (None, "true", "false", 1, 0, [True]))]


@pytest.mark.asyncio
@pytest.mark.parametrize("body,_reason", list({**NOT_AN_OBJECT, **_fields(*BAD_FLAGS)}.values()))
async def test_an_unusable_flag_answer_is_no_grant_for_a_manual_configure(peer, body, _reason):
    """The answer of an unreachable acl: 403, before any other read."""
    peer["body"] = body
    request = executions.ManualExecuteRequest(device_id=A, action="configure", user_id=B)
    with pytest.raises(HTTPException) as failed:
        await executions.manual_execute(request, {"role": "user", "sub": B}, "Bearer t", None)
    assert (failed.value.status_code, failed.value.detail) == (
        403,
        "Admin access or device manage grant required",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False])
async def test_a_json_boolean_decides_the_manual_configure_grant(peer, flag):
    peer["body"] = json.dumps({"allowed": flag}).encode()
    assert await executions._user_has_acl_manage(B, uuid.UUID(A), "Bearer t") is flag
