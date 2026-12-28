"""Protected ports on the manual paths (ADR 0019, BB-PROT-3 to BB-PROT-5).

`POST /execute` and `POST /runs/{id}/retry` reach a driver through `run_driver_action`,
which judges every port action against one read of the device's protected ports before
it writes a run row or loads a driver. A build or a removal naming a protected port is
409 (port names compared without regard to case or surrounding spaces), arguments the
check cannot read are 422 on a device with a protected port and pass on a device with
none, and a cabling read with no usable answer is 503; an ordinary port, and an action
that is not a port action, run as before.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers.executions import get_current_user_payload, require_admin
from app.services.execution_service import (
    PORT_ARGUMENTS_UNJUDGEABLE_DETAIL,
    PROTECTED_PORT_BUILD_DETAIL,
    PROTECTED_PORT_UNDO_DETAIL,
    PROTECTED_PORTS_UNAVAILABLE_DETAIL,
)
from app.services.nats_consumer import WIRING_SYSTEM_USER
from app.services.wiring import upstream
from app.services.wiring.upstream import ProtectedPortsUnavailable, TransientUpstreamError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
DEVICE_ID = str(uuid.uuid4())
DEVICE = {
    "id": DEVICE_ID,
    "name": "core-sw",
    "template_id": str(uuid.uuid4()),
    "driver_id": str(uuid.uuid4()),
    "driver_sha256": "abc",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 2 Switch",
    "field_data": {"ip": "10.0.0.1"},
}
TEMPLATE = {"id": DEVICE["template_id"], "name": "T", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 1}
TRUNK = "eth48"

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Sessions = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _db():
    async with Sessions() as session:
        yield session


@pytest.fixture
async def client():
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    app.dependency_overrides[require_admin] = lambda: ADMIN
    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def cabling(monkeypatch):
    """Cabling's protected-port read: `answer` is the protected ports of DEVICE_ID, or an
    exception to raise; `asked` records each read's ids."""

    class Cabling:
        answer: object = (TRUNK,)
        asked: list = []

    async def fetch(device_ids, client=None):
        Cabling.asked.append([str(d) for d in device_ids])
        if isinstance(Cabling.answer, BaseException):
            raise Cabling.answer
        return {str(uuid.UUID(str(d))): frozenset(Cabling.answer) for d in device_ids}

    Cabling.asked = []
    monkeypatch.setattr(upstream, "fetch_protected_ports", fetch)
    return Cabling


@pytest.fixture
def driver():
    """The inventory reads, the driver load, and the sandbox, all recorded."""
    sandbox = []

    def execute(**kwargs):
        sandbox.append(kwargs)
        return SUCCESS

    load = AsyncMock(return_value="/tmp/driver")
    with (
        patch("app.routers.executions.fetch_device", AsyncMock(return_value=DEVICE)),
        patch("app.routers.executions.fetch_template", AsyncMock(return_value=TEMPLATE)),
        patch("app.services.execution_service.load_driver", load),
        patch("app.services.execution_service.execute_driver_method", side_effect=execute),
    ):
        yield type("Driver", (), {"sandbox": sandbox, "load": load})


async def _runs():
    async with Sessions() as s:
        return (await s.execute(select(ExecutionRun))).scalars().all()


def _execute(client, action, **body):
    return client.post(
        "/execute",
        json={"device_id": DEVICE_ID, "action": action, "user_id": ADMIN["sub"], **body},
    )


BUILDS = [
    ("connect_ports", {"port_a": TRUNK, "port_b": "eth1"}),
    ("connect_ports", {"method_kwargs": {"port_a": "eth1", "port_b": TRUNK}}),
    ("add_to_vlan", {"method_kwargs": {"port": TRUNK, "vlan_id": 10, "tag": "tagged"}}),
]
UNDOS = [
    ("disconnect_ports", {"port_a": "eth1", "port_b": TRUNK}),
    ("remove_from_vlan", {"method_kwargs": {"port": TRUNK, "vlan_id": 10}}),
]


@pytest.mark.parametrize("action, body", BUILDS)
async def test_a_build_on_a_protected_port_is_refused_409(client, cabling, driver, action, body):
    resp = await _execute(client, action, **body)
    assert resp.status_code == 409
    assert resp.json() == {"detail": PROTECTED_PORT_BUILD_DETAIL}
    assert PROTECTED_PORT_BUILD_DETAIL == {
        "error": "port_protected",
        "message": (
            "A port this action names is protected: it is an end of a shared connection, "
            "and HERD never connects it or adds it to a VLAN."
        ),
    }
    assert cabling.asked == [[DEVICE_ID]]
    assert await _runs() == []
    driver.load.assert_not_called()
    assert driver.sandbox == []


@pytest.mark.parametrize("action, body", UNDOS)
async def test_a_removal_on_a_protected_port_is_refused_409(client, cabling, driver, action, body):
    resp = await _execute(client, action, **body)
    assert resp.status_code == 409
    assert resp.json() == {"detail": PROTECTED_PORT_UNDO_DETAIL}
    assert PROTECTED_PORT_UNDO_DETAIL["message"] == (
        "A port this action names is protected: it is an end of a shared connection, and "
        "HERD removes it from a cross-connect or a VLAN only to undo its own wiring, never "
        "from a manual run or a run retry."
    )
    assert await _runs() == []
    driver.load.assert_not_called()


async def test_a_dry_run_on_a_protected_port_is_refused_409(client, cabling, driver):
    resp = await _execute(client, "connect_ports", port_a=TRUNK, port_b="eth1", dry_run=True)
    assert resp.status_code == 409
    assert resp.json() == {"detail": PROTECTED_PORT_BUILD_DETAIL}
    assert await _runs() == []
    assert driver.sandbox == []


@pytest.mark.parametrize("action, body", [*BUILDS, *UNDOS])
async def test_an_ordinary_port_runs_as_before(client, cabling, driver, action, body):
    cabling.answer = ("eth99",)
    resp = await _execute(client, action, **body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "SUCCESS"
    assert len(driver.sandbox) == 1 and driver.sandbox[0]["action"] == action


@pytest.mark.parametrize(
    "failure",
    [
        ProtectedPortsUnavailable("fetch protected ports of 1 device(s): upstream 404"),
        ProtectedPortsUnavailable("upstream answered with a malformed body"),
        TransientUpstreamError("transport error: TimeoutError"),
    ],
    ids=["404", "malformed", "timeout"],
)
async def test_no_answer_from_cabling_is_503_with_nothing_run(client, cabling, driver, failure):
    cabling.answer = failure
    resp = await _execute(client, "connect_ports", port_a="eth1", port_b="eth2")
    assert resp.status_code == 503
    assert resp.json() == {"detail": PROTECTED_PORTS_UNAVAILABLE_DETAIL}
    assert PROTECTED_PORTS_UNAVAILABLE_DETAIL == (
        "Could not read the device's protected ports from cabling; nothing was run. "
        "Retry the request."
    )
    assert await _runs() == []
    driver.load.assert_not_called()


async def test_a_removal_is_503_too_when_cabling_gives_no_answer(client, cabling, driver):
    cabling.answer = ProtectedPortsUnavailable("down")
    resp = await _execute(client, "remove_from_vlan", method_kwargs={"port": "eth1", "vlan_id": 3})
    assert resp.status_code == 503
    assert await _runs() == []


UNJUDGEABLE = [
    {"port": ["eth1"], "vlan_id": 3},
    {"port": "eth1", "interface": "eth2"},
    {"ports": ["e"]},
    {"port": "eth1", "vlan_id": 3, "speed": "10g"},
]


@pytest.mark.parametrize("kwargs", UNJUDGEABLE)
async def test_arguments_the_check_cannot_read_are_422_on_a_device_with_a_protected_port(
    client, cabling, driver, kwargs
):
    resp = await _execute(client, "add_to_vlan", method_kwargs=kwargs)
    assert resp.status_code == 422
    assert resp.json() == {"detail": PORT_ARGUMENTS_UNJUDGEABLE_DETAIL}
    assert PORT_ARGUMENTS_UNJUDGEABLE_DETAIL == (
        "This device has a protected port, so a port action on it must name its ports "
        "only as port, port_a, or port_b, each a string, beside vlan_id and tag; these "
        "arguments cannot be checked for protected ports, so nothing was run"
    )
    assert cabling.asked == [[DEVICE_ID]]
    assert await _runs() == []
    driver.load.assert_not_called()
    assert driver.sandbox == []


@pytest.mark.parametrize("kwargs", UNJUDGEABLE)
async def test_any_arguments_pass_on_a_device_with_no_protected_port(
    client, cabling, driver, kwargs
):
    cabling.answer = ()
    resp = await _execute(client, "add_to_vlan", method_kwargs=kwargs)
    assert resp.status_code == 201, resp.text
    assert cabling.asked == [[DEVICE_ID]]
    (call,) = driver.sandbox
    assert call["action"] == "add_to_vlan" and call["method_kwargs"] == kwargs


async def test_arguments_the_check_cannot_read_are_503_when_cabling_gives_no_answer(
    client, cabling, driver
):
    cabling.answer = ProtectedPortsUnavailable("down")
    resp = await _execute(client, "connect_ports", method_kwargs={"port_a": "e1", "speed": 1})
    assert resp.status_code == 503
    assert resp.json() == {"detail": PROTECTED_PORTS_UNAVAILABLE_DETAIL}
    assert await _runs() == []


@pytest.mark.parametrize("spelling", [TRUNK.upper(), f" {TRUNK}", f"{TRUNK} ", "Eth48"])
async def test_a_protected_port_is_matched_without_regard_to_case_or_spaces(
    client, cabling, driver, spelling
):
    resp = await _execute(client, "connect_ports", port_a=spelling, port_b="eth1")
    assert resp.status_code == 409
    assert resp.json() == {"detail": PROTECTED_PORT_BUILD_DETAIL}
    assert driver.sandbox == []


@pytest.mark.parametrize("port, code", [("eth1", 409), ("eth2", 201)])
async def test_a_case_cousin_of_a_protected_port_is_refused_on_the_manual_path(
    client, cabling, driver, port, code
):
    # Wiring keeps `eth1` apart from a protected `ETH1` (WIRE-PROT-10); a person typing a
    # name here may mean the shared port, so the manual path refuses the cousin.
    cabling.answer = ("ETH1",)
    resp = await _execute(client, "add_to_vlan", method_kwargs={"port": port, "vlan_id": 5})
    assert resp.status_code == code, resp.text
    assert len(driver.sandbox) == (1 if code == 201 else 0)


async def test_a_vendor_alias_of_a_protected_port_is_not_recognized(client, cabling, driver):
    # The stated limit (CFG-EXEC-19): `Et48` is not read as `eth48`.
    resp = await _execute(client, "connect_ports", port_a="Et48", port_b="eth1")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("action", ["status", "configure", "login", "create_vlan"])
async def test_an_action_that_is_not_a_port_action_reads_nothing(client, cabling, driver, action):
    body = {"method_kwargs": {"vlan_id": 3}} if action == "create_vlan" else {}
    await _execute(client, action, **body)
    assert cabling.asked == []


async def _failed_run(
    action, port_a=None, port_b=None, kwargs=None, *, user=None, initiator="wiring"
) -> str:
    async with Sessions() as s:
        run = ExecutionRun(
            device_id=uuid.UUID(DEVICE_ID),
            driver_id=uuid.UUID(DEVICE["driver_id"]),
            driver_sha256="abc",
            action=action,
            user_id=user or uuid.UUID(ADMIN["sub"]),
            status="FAILED",
            port_a=port_a,
            port_b=port_b,
            input_params={"dry_run": False, "method_kwargs": kwargs},
            initiator=initiator,
        )
        s.add(run)
        await s.commit()
        return str(run.id)


@pytest.mark.parametrize(
    "action, ports, kwargs, detail",
    [
        ("connect_ports", (TRUNK, "eth1"), None, PROTECTED_PORT_BUILD_DETAIL),
        ("disconnect_ports", ("eth1", TRUNK), None, PROTECTED_PORT_UNDO_DETAIL),
        ("add_to_vlan", (None, None), {"port": TRUNK, "vlan_id": 4}, PROTECTED_PORT_BUILD_DETAIL),
        (
            "remove_from_vlan",
            (None, None),
            {"port": TRUNK, "vlan_id": 4},
            PROTECTED_PORT_UNDO_DETAIL,
        ),
    ],
)
async def test_a_run_retry_on_a_protected_port_is_refused_409(
    client, cabling, driver, action, ports, kwargs, detail
):
    run_id = await _failed_run(action, *ports, kwargs=kwargs)
    resp = await client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 409
    assert resp.json() == {"detail": detail}
    assert len(await _runs()) == 1, "no new run row"
    driver.load.assert_not_called()


async def test_a_run_retry_on_an_ordinary_port_runs(client, cabling, driver):
    cabling.answer = ()
    run_id = await _failed_run("connect_ports", "eth1", "eth2")
    resp = await client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "SUCCESS"


# --- a wiring pass's VLAN join is not retried as a run (CFG-RUN-13) ---


@pytest.mark.parametrize("initiator", ["wiring", "retry", "unknown"])
async def test_a_retry_of_a_wiring_join_is_refused_409(client, cabling, driver, initiator):
    """Whatever started the run last: a retry keeps the user of the run it repeats, and a
    run older than the initiator column is known by that user too."""
    cabling.answer = ()
    kwargs = {"port": "eth1", "vlan_id": 4, "tag": "tagged"}
    run_id = await _failed_run(
        "add_to_vlan", "eth1", kwargs=kwargs, user=WIRING_SYSTEM_USER, initiator=initiator
    )
    resp = await client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": "A port's VLAN join made by a reservation's wiring cannot be retried as a run; "
        "use Retry failed on the reservation's Wiring tab instead"
    }
    assert len(await _runs()) == 1, "no new run row"
    driver.load.assert_not_called()


@pytest.mark.parametrize(
    ("action", "user"),
    [("remove_from_vlan", WIRING_SYSTEM_USER), ("add_to_vlan", None)],
    ids=["a_wiring_removal", "an_admin_s_own_join"],
)
async def test_every_other_vlan_run_is_retried_as_before(client, cabling, driver, action, user):
    cabling.answer = ()
    run_id = await _failed_run(action, "eth1", kwargs={"port": "eth1", "vlan_id": 4}, user=user)
    resp = await client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "SUCCESS"


async def test_a_run_retry_is_503_when_cabling_gives_no_answer(client, cabling, driver):
    cabling.answer = ProtectedPortsUnavailable("down")
    run_id = await _failed_run("connect_ports", "eth1", "eth2")
    resp = await client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 503
    assert resp.json() == {"detail": PROTECTED_PORTS_UNAVAILABLE_DETAIL}
