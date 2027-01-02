"""Each call site that builds a driver's context keeps password-typed fields out (#1785).

Seven places build a driver's context and hand it, with the template's password keys,
to the sandbox and to a run's stored input: `run_driver_action`, the L1 wiring apply,
the VLAN definition op, the L2 membership apply, the L3 route apply, and a recipe's
provision and teardown. No call site names which keys its builder wrote: the builder
returns them with the context (`driver_sandbox.DriverContext`), so a site cannot pair
a context with another builder's keys.

Each test drives one site through its real code, with the real sandbox spawning a real
driver child (only the driver package load, the upstream reads, and the writes to
other services are replaced). The template holds password-typed fields named like the
keys the OTHER builder writes (a device's driver gets `request_id`,
`hypervisor_endpoint`, `hypervisor_type`; a recipe gets `device_id`, `device_name`,
`connection_type`), and one password-typed field spelled like a key the site's OWN
builder writes, in upper case (`DEVICE_ID` on a device site, `REQUEST_ID` on a recipe
site). Their values must be masked in every stored input and absent from every driver
child's environment, while the builder's value under that key is in every child's
environment and stored unmasked: a site that handed the sandbox a plain dict in place
of the builder's `DriverContext` would lose that value to the field's exclusion. A
recipe's secret entries are masked in every stored input too.

On the five device sites the device also stores values under keys its template does not
define (a renamed, a re-cased, and a removed field, and a key never in any template):
the exclusion withholds them like a password field's, while the template's text field
`ip` is carried into the environment and stored unmasked. Two more runs of
`run_driver_action` pin that such a key is withheld by its own key only (a text field
`host` beside a stored `HOST` keeps its variable and its stored value), and that a
dynamic instance's stored keys the template does not define, a recipe's attributes,
are carried and stored unmasked.
"""

import json
import logging
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.vlan_assignment import VlanAssignment
from app.services import driver_sandbox
from app.services import execution_service as ex_service
from app.services.dynamic_instance_service import (
    insert_or_get_creating,
    mark_active,
    set_instance_ref,
)
from app.services.execution_service import build_context, run_driver_action
from app.services.nats_consumer import (
    _apply_l2_memberships,
    _apply_l3_adjacency,
    _apply_wiring_pairs,
    _build_recipe_context,
    _execute_dynamic_teardown,
    _handle_provision_requested,
    _run_vlan_definition_op,
)
from app.services.vlan_define import DefineClaim
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

pytestmark = pytest.mark.timeout(120)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


def _builder_names(context) -> set[str]:
    return {key.removeprefix("HERD_") for key in context.written}


_DEVICE_NAMES = _builder_names(build_context({}, uuid.uuid4(), uuid.uuid4(), uuid.uuid4()))
_RECIPE_NAMES = _builder_names(_build_recipe_context({}, {}, None, "r", "r", "u")[0])
# Names only the other builder writes: a field named like one is a plain field here.
RECIPE_ONLY = sorted(_RECIPE_NAMES - _DEVICE_NAMES)
DEVICE_ONLY = sorted(_DEVICE_NAMES - _RECIPE_NAMES)
# A key each site's own builder writes, spelled in another case.
DEVICE_OWN = "DEVICE_ID"
RECIPE_OWN = "REQUEST_ID"
MASK = "***REDACTED***"
DEVICE_FIELDS = [*RECIPE_ONLY, DEVICE_OWN]
RECIPE_FIELDS = [*DEVICE_ONLY, RECIPE_OWN]

RES_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
SWITCH_ID = str(uuid.uuid4())
FABRIC = uuid.uuid4()

# Answers every method the sites call with success and an instance reference.
_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda **kwargs: {"success": True, "instance_ref": "vm-100", "reachable": True}
"""


def _guarded(names) -> dict[str, str]:
    return {name: f"guarded-value-of-{name}" for name in names}


def _password_template(names, **extra) -> dict:
    fields = [
        {"key": name, "type": "password", "default": value}
        for name, value in _guarded(names).items()
    ]
    fields.append({"key": "ip", "type": "string"})
    return {"id": "tmpl-1", "name": "T", "sections": [{"name": "S", "fields": fields}], **extra}


# Stored device keys the template does not define: a password field renamed away, one
# re-cased, one removed, and a key never in any template.
UNTYPED = ["password", "Admin_Password", "legacy_secret", "never_typed"]
TYPED = {"HERD_ip": "10.0.0.1"}


def _untyped_values() -> dict[str, str]:
    return {name: f"untyped-value-of-{name}" for name in UNTYPED}


def _switch(connection_type: str) -> dict:
    return {
        "id": SWITCH_ID,
        "name": "sw-1",
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": connection_type,
        "field_data": {"ip": "10.0.0.1", **_guarded(DEVICE_FIELDS), **_untyped_values()},
    }


@pytest.fixture
def children(tmp_path, monkeypatch):
    """The environments of the driver children the real sandbox starts; the driver
    package is the generic driver above."""
    (tmp_path / "driver.py").write_text(_DRIVER)
    real_popen = driver_sandbox.subprocess.Popen
    envs: list[dict] = []

    def spy(cmd, *args, **kwargs):
        env = kwargs.get("env") or {}
        if "HERD_TRANSCRIPT_PATH" in env:
            envs.append(dict(env))
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox.subprocess, "Popen", spy)
    load = AsyncMock(return_value=str(tmp_path))
    monkeypatch.setattr("app.services.driver_loader.load_driver", load)
    # run_driver_action holds its own reference to the loader.
    monkeypatch.setattr(ex_service, "load_driver", load)
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    return envs


def _reader(device: dict, template: dict, **tables) -> StubUpstreamReader:
    return StubUpstreamReader(
        devices=lambda key: device if str(key) == device["id"] else None,
        templates=always(template),
        **tables,
    )


async def _stored_inputs() -> list[dict]:
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    return [run.input_params for run in runs]


def _assert_kept_out(
    envs, stored, names, written: dict[str, str], *, children=3, runs=3, untyped=False
):
    """`names` are the password fields' keys; `written` the builder's own entries the
    site must carry, under the builder's spelling. With `untyped`, the device's values
    under keys its template does not define are withheld too, and its text field is
    carried and stored as it is."""
    values = _guarded(names)
    carried = dict(written)
    masked = [f"HERD_{name}" for name in names]
    if untyped:
        values.update(_untyped_values())
        carried.update(TYPED)
        masked += [f"HERD_{name}" for name in UNTYPED]
    expected_env = {key.upper(): value for key, value in carried.items()}
    assert (len(envs), len(stored)) == (children, runs), "the site did not run its session"
    for env in envs:
        assert set(values.values()).isdisjoint(env.values())
        assert {key: env.get(key) for key in expected_env} == expected_env
    for params in stored:
        assert {params[key] for key in masked} == {MASK}
        assert {key: params.get(key) for key in carried} == carried
        text = json.dumps(params)
        assert not [value for value in values.values() if value in text]


# --- the five device sites: fields named like a recipe's keys ------------------------


async def test_run_driver_action_keeps_password_fields_named_like_recipe_keys_out(children, caplog):
    device = _switch("Management")
    caplog.set_level(logging.DEBUG)
    async with TestSessionLocal() as db:
        run = await run_driver_action(
            db,
            device,
            _password_template(DEVICE_FIELDS),
            "status",
            uuid.UUID(USER_ID),
            initiator="user",
        )
    assert run.status == "SUCCESS", run.error
    stored = await _stored_inputs()
    _assert_kept_out(
        children,
        stored,
        DEVICE_FIELDS,
        {"HERD_device_id": SWITCH_ID},
        children=1,
        runs=1,
        untyped=True,
    )
    assert not [
        v
        for v in [*_guarded(DEVICE_FIELDS).values(), *_untyped_values().values()]
        if v in caplog.text
    ]


async def test_the_l1_wiring_apply_keeps_password_fields_named_like_recipe_keys_out(children):
    device = _switch("Layer 1 Switch")
    await _apply_wiring_pairs(
        RES_ID,
        {},
        {SWITCH_ID: [("0/0/1", "0/0/2", None)]},
        [],
        _reader(device, _password_template(DEVICE_FIELDS)),
        _db_session_factory(),
    )
    _assert_kept_out(
        children,
        await _stored_inputs(),
        DEVICE_FIELDS,
        {"HERD_device_id": SWITCH_ID},
        untyped=True,
    )


async def test_the_vlan_definition_op_keeps_password_fields_named_like_recipe_keys_out(children):
    device = _switch("Layer 2 Switch")
    async with TestSessionLocal() as s:
        allocation = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SWITCH_ID],
            defined_switch_ids=[],
            status="ACTIVE",
        )
        s.add(allocation)
        await s.commit()
        await s.refresh(allocation)
    ok, _attempts, error, _created = await _run_vlan_definition_op(
        SWITCH_ID,
        "create_vlan",
        allocation,
        _reader(device, _password_template(DEVICE_FIELDS)),
        _db_session_factory(),
        claim=DefineClaim(),
    )
    assert ok, error
    stored = await _stored_inputs()
    _assert_kept_out(
        children, stored, DEVICE_FIELDS, {"HERD_device_id": SWITCH_ID}, runs=1, untyped=True
    )


async def test_the_l2_membership_apply_keeps_password_fields_named_like_recipe_keys_out(
    children,
):
    device = _switch("Layer 2 Switch")
    async with TestSessionLocal() as s:
        allocation = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=100,
            switch_device_ids=[SWITCH_ID],
            defined_switch_ids=[SWITCH_ID],
            status="ACTIVE",
        )
        s.add(allocation)
        await s.commit()
        await s.refresh(allocation)
    add = {
        "switch_device_id": SWITCH_ID,
        "port": "0/0/1",
        "vlan_assignment_id": allocation.id,
        "vlan_id": 100,
    }
    with patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)):
        await _apply_l2_memberships(
            RES_ID,
            [],
            [add],
            _reader(device, _password_template(DEVICE_FIELDS)),
            _db_session_factory(),
        )
    _assert_kept_out(
        children,
        await _stored_inputs(),
        DEVICE_FIELDS,
        {"HERD_device_id": SWITCH_ID},
        untyped=True,
    )


async def test_the_l3_route_apply_keeps_password_fields_named_like_recipe_keys_out(children):
    device = _switch("Layer 3 Switch")
    routes = [{"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"}]
    await _apply_l3_adjacency(
        RES_ID,
        [],
        [{"device_id": SWITCH_ID, "routes": routes}],
        _reader(device, _password_template(DEVICE_FIELDS)),
        _db_session_factory(),
    )
    _assert_kept_out(
        children,
        await _stored_inputs(),
        DEVICE_FIELDS,
        {"HERD_device_id": SWITCH_ID},
        untyped=True,
    )


async def test_run_driver_action_carries_a_text_field_beside_its_key_upper_cased(children):
    """Template field `host` (string), stored `{host, HOST}`: the stored key the template
    does not define is withheld by its own key only, so the child's `HERD_HOST` holds
    the text field's value and the stored input keeps it, while `HOST` is masked."""
    device = {**_switch("Management"), "field_data": {"host": "10.0.0.5", "HOST": "v-old"}}
    template = {
        "id": "tmpl-1",
        "sections": [{"name": "S", "fields": [{"key": "host", "type": "string"}]}],
    }
    async with TestSessionLocal() as db:
        run = await run_driver_action(
            db, device, template, "status", uuid.UUID(USER_ID), initiator="user"
        )
    assert run.status == "SUCCESS", run.error
    [env] = children
    assert env["HERD_HOST"] == "10.0.0.5"
    assert "v-old" not in env.values()
    [params] = await _stored_inputs()
    assert (params["HERD_host"], params["HERD_HOST"]) == ("10.0.0.5", MASK)


async def test_run_driver_action_on_a_dynamic_instance_carries_its_recipe_attributes(children):
    """A dynamic instance device's stored keys its template does not define are the
    recipe's returned attributes: the child's environment carries them and the stored
    input keeps them, while the template's password field and that field's key in
    another case are withheld and masked."""
    device = {
        **_switch("Hypervisor"),
        "field_data": {
            "root_password": "v-root",
            "Root_Password": "v-root-recased",
            "mgmt_address": "10.9.9.9",
            "image": "debian-12",
        },
    }
    template = {
        "id": "tmpl-1",
        "template_type": "dynamic",
        "sections": [{"name": "S", "fields": [{"key": "root_password", "type": "password"}]}],
    }
    async with TestSessionLocal() as db:
        run = await run_driver_action(
            db, device, template, "status", uuid.UUID(USER_ID), initiator="user"
        )
    assert run.status == "SUCCESS", run.error
    [env] = children
    assert (env["HERD_MGMT_ADDRESS"], env["HERD_IMAGE"]) == ("10.9.9.9", "debian-12")
    assert {"v-root", "v-root-recased"}.isdisjoint(env.values())
    [params] = await _stored_inputs()
    assert params["HERD_mgmt_address"] == "10.9.9.9"
    assert params["HERD_image"] == "debian-12"
    assert (params["HERD_root_password"], params["HERD_Root_Password"]) == (MASK, MASK)


# --- the two recipe sites: fields named like a device's keys -------------------------

REQUEST_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
HYPERVISOR_ID = str(uuid.uuid4())
INSTANCE_DEVICE_ID = str(uuid.uuid4())
HYPERVISOR = {
    "id": HYPERVISOR_ID,
    "name": "pve-1",
    "endpoint": "https://pve.example:8006",
    "hypervisor_type": "proxmox",
    "secret_id": str(uuid.uuid4()),
    "enabled": True,
}
SECRET = {"username": "root", "password": "secret-entry-value"}


def _recipe_template() -> dict:
    return _password_template(
        RECIPE_FIELDS,
        id=TEMPLATE_ID,
        template_type="dynamic",
        driver_id=DRIVER_ID,
        driver_sha256="sha256abc",
        driver_filename="recipe.zip",
        connection_type="Hypervisor",
        hypervisor_id=HYPERVISOR_ID,
    )


def _recipe_reader(client=None) -> StubUpstreamReader:
    return StubUpstreamReader(
        templates=always(_recipe_template()),
        hypervisors=always(HYPERVISOR),
        secrets=always(SECRET),
        client=client,
    )


def _assert_recipe_kept_out(envs, stored):
    _assert_kept_out(envs, stored, RECIPE_FIELDS, {"HERD_request_id": REQUEST_ID})
    for env in envs:
        assert set(SECRET.values()).isdisjoint(env.values())
    for params in stored:
        assert {params[f"HERD_secret_{key}"] for key in SECRET} == {MASK}


async def test_a_recipe_provision_keeps_password_fields_named_like_device_keys_out(children):
    event = {
        "event": "reservation.provision_requested",
        "reservation_id": RES_ID,
        "user_id": USER_ID,
        "device_ids": [],
        "dynamic_requests": [{"id": REQUEST_ID, "template_id": TEMPLATE_ID}],
        "event_id": str(uuid.uuid4()),
    }
    with ExitStack() as stack:
        for target, value in (
            ("_verify_reservation_event", AsyncMock(return_value=None)),
            ("_create_dynamic_device", AsyncMock(return_value={"id": INSTANCE_DEVICE_ID})),
            ("_post_provision_result_best_effort", AsyncMock()),
        ):
            stack.enter_context(patch(f"app.services.nats_consumer.{target}", new=value))
        await _handle_provision_requested(
            event, _db_session_factory(), dedupe_key="s:1", reader=_recipe_reader()
        )
    _assert_recipe_kept_out(children, await _stored_inputs())


async def test_a_recipe_teardown_keeps_password_fields_named_like_device_keys_out(children):
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-100")
        await mark_active(db, REQUEST_ID, INSTANCE_DEVICE_ID, "vm-100")
    with patch(
        "app.services.nats_consumer._delete_dynamic_device", new=AsyncMock(return_value=True)
    ):
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _recipe_reader(client=AsyncMock())
        )
    _assert_recipe_kept_out(children, await _stored_inputs())


def test_the_names_are_the_other_builders():
    assert RECIPE_ONLY == ["hypervisor_endpoint", "hypervisor_type", "request_id"]
    assert DEVICE_ONLY == ["connection_type", "device_id", "device_name"]


def test_the_own_names_are_each_builders_in_another_case():
    assert DEVICE_OWN.lower() in _DEVICE_NAMES and DEVICE_OWN not in _DEVICE_NAMES
    assert RECIPE_OWN.lower() in _RECIPE_NAMES and RECIPE_OWN not in _RECIPE_NAMES
