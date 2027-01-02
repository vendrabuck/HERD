"""What a recipe step's run stores and answers: its returned `field_data` follows the
template's field types (DYN-CTX-6), and the recipe's own values go on to inventory.

The rule's space is enumerated on `stored_run_output`; then the real consumer, with a real
sandbox child, runs each shape and the runs are read through `GET /runs` and `GET /runs/{id}`;
then `POST /execute` runs a recipe on an instance device. The migration of the same form
(DYN-CTX-7) is test_recipe_runs_follow_the_field_types.py.
"""

import copy
import json
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import get_db
from app.main import app
from app.routers.executions import get_current_user_payload, require_admin
from app.services import execution_service
from app.services.execution_service import stored_run_output
from app.services.wiring.upstream import PermanentEventError
from herd_common.field_masking import FIELDS_UNKNOWN, keys_treated_as_password

from tests import test_nats_consumer_dynamic as harness
from tests.test_nats_consumer_dynamic import reservation_status, setup_db  # noqa: F401

pytestmark = pytest.mark.timeout(120)

MASK = "***REDACTED***"
VALUE = "gen-7731"

FIELDS = [
    {"key": "image", "type": "string", "default": "debian12"},
    {"key": "root_password", "type": "password", "default": ""},
    {"key": "console_pin", "type": "password", "default": ""},
    {"key": "untyped"},
]


def _template(sections=None, template_type="dynamic") -> dict:
    sections = [{"name": "Instance", "fields": FIELDS}] if sections is None else sections
    return {
        **harness.TEMPLATE_DATA,
        "template_type": template_type,
        "sections": copy.deepcopy(sections),
    }


NO_NAMES = {
    "null": None,
    "empty": [],
    "not a list": {"fields": FIELDS},
    "a section with no fields": [{"name": "Instance"}],
    "a field with no key": [{"name": "Instance", "fields": [*FIELDS, {"type": "string"}]}],
}

# A returned key and value, and what the run holds in the value's place.
RULED = {
    "a password field": ("root_password", VALUE, MASK),
    "a password field not named like a credential": ("console_pin", VALUE, MASK),
    "its key in upper case": ("CONSOLE_PIN", VALUE, MASK),
    "its key in mixed case": ("Root_Password", VALUE, MASK),
    "a field with no type": ("untyped", VALUE, MASK),
    "an object under a password field": ("root_password", {"value": VALUE}, MASK),
    "a list under a password field": ("root_password", [VALUE], MASK),
    "a number under a password field": ("console_pin", 7731, MASK),
    "an empty value under a password field": ("console_pin", "", MASK),
    "a field of another type": ("image", "debian13", "debian13"),
    "a key the template does not define": ("mgmt_ip", "10.0.0.9", "10.0.0.9"),
    "an object under such a key": ("vm", {"disks": [1, 2]}, {"disks": [1, 2]}),
}
NOT_OBJECTS = {"text": VALUE, "list": [VALUE], "number": 7731, "true": True, "null": None}


def _stored(output, template):
    """The stored form of `output`, which is itself left as it was."""
    before = copy.deepcopy(output)
    text = stored_run_output(output, template)
    assert output == before
    return json.loads(text)


@pytest.mark.parametrize("success", [True, False], ids=["success", "failure"])
@pytest.mark.parametrize("case", RULED)
def test_each_returned_key_follows_its_field_type(case, success):
    key, value, held = RULED[case]
    output = {"success": success, "instance_ref": "vm-1", "field_data": {"os": "linux", key: value}}
    assert _stored(output, _template()) == {
        "success": success,
        "instance_ref": "vm-1",
        "field_data": {"os": "linux", key: held},
    }


@pytest.mark.parametrize("template_type", ["dynamic", "device"])
def test_the_values_replaced_are_the_ones_the_shared_rule_names(template_type):
    """The same answer as `keys_treated_as_password`, the rule of inventory's reads."""
    template = _template(template_type=template_type)
    returned = {key: value or "x" for key, value, _held in RULED.values()}
    held = _stored({"field_data": returned}, template)["field_data"]
    named = keys_treated_as_password(template["sections"], template_type, returned)
    assert named and named is not FIELDS_UNKNOWN
    assert {key for key in returned if held[key] == MASK} == named
    assert {key: held[key] for key in returned if key not in named} == {
        key: returned[key] for key in returned if key not in named
    }


@pytest.mark.parametrize("sections", NO_NAMES)
def test_every_value_is_replaced_when_the_template_does_not_name_its_fields(sections):
    template = _template([{}]) | {"sections": NO_NAMES[sections]}
    output = {"success": True, "field_data": {"mgmt_ip": "10.0.0.9", "root_password": VALUE}}
    assert _stored(output, template) == {
        "success": True,
        "field_data": {"mgmt_ip": MASK, "root_password": MASK},
    }


def test_every_value_is_replaced_when_the_template_is_an_empty_object():
    """An empty template is a recipe's that names no field, not the `None` of another driver."""
    assert _stored({"field_data": {"mgmt_ip": "10.0.0.9"}}, {}) == {"field_data": {"mgmt_ip": MASK}}


def test_a_field_that_differs_from_a_password_field_only_in_case_keeps_its_value():
    """A template stored before INV-TPL-32 may define both: each returned key follows the
    field that has exactly its key."""
    fields = [*FIELDS, {"key": "Root_Password", "type": "string"}]
    returned = {"root_password": VALUE, "Root_Password": "see the vault"}
    held = _stored({"field_data": returned}, _template([{"name": "Instance", "fields": fields}]))
    assert held == {"field_data": {"root_password": MASK, "Root_Password": "see the vault"}}


@pytest.mark.parametrize("shape", NOT_OBJECTS)
def test_a_field_data_that_is_not_an_object_is_withheld_whole(shape):
    output = {"success": True, "instance_ref": "vm-1", "field_data": NOT_OBJECTS[shape]}
    assert _stored(output, _template()) == {
        "success": True,
        "instance_ref": "vm-1",
        "field_data": MASK,
    }


@pytest.mark.parametrize(
    "output", [VALUE, [{"field_data": {"root_password": VALUE}}], 7731, True], ids=str
)
def test_an_answer_that_is_not_an_object_is_withheld_whole(output):
    assert _stored(output, _template()) == MASK


@pytest.mark.parametrize("output", [None, {}, [], "", 0, False], ids=repr)
@pytest.mark.parametrize("template", [None, _template()], ids=["another driver", "recipe"])
def test_a_falsy_answer_stores_no_output(output, template):
    assert stored_run_output(output, template) is None


def test_an_answer_with_no_field_data_and_an_empty_one_are_stored_as_they_are():
    for output in ({"success": True, "root_password": "kept"}, {"field_data": {}}):
        assert _stored(output, _template()) == output


@pytest.mark.parametrize("output", [{"field_data": {"root_password": VALUE}}, [VALUE], VALUE])
def test_the_answer_of_a_driver_that_is_no_recipe_is_stored_as_it_is(output):
    assert _stored(output, None) == output


# --- through the consumer, a real driver child, and the runs API ---------------------------

RECIPE = """
RESULTS = {results!r}


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return RESULTS.get("login", {{"success": True}})

    def logout(self):
        return RESULTS.get("logout", {{"success": True}})

    def create_instance(self, **_):
        return RESULTS["create_instance"]

    def destroy_instance(self, instance_ref=None, **_):
        return RESULTS.get("destroy_instance", {{"success": True}})

    def status(self):
        return RESULTS.get("status", {{"reachable": True}})
"""


@pytest.fixture
def drive(tmp_path):
    """Run the create and then the teardown of one instance; answer the device create mock."""

    async def _drive(results, template, refused=None):
        (tmp_path / "driver.py").write_text(RECIPE.format(results=results))
        created = AsyncMock(return_value={"id": harness.DEVICE_ID})
        seam = "app.services.nats_consumer."
        with ExitStack() as stack:
            for target, new in {
                "app.services.driver_loader.load_driver": AsyncMock(return_value=str(tmp_path)),
                seam + "_create_dynamic_device": created,
                seam + "_delete_dynamic_device": AsyncMock(return_value="deleted"),
                seam + "_post_provision_result_best_effort": AsyncMock(),
            }.items():
                stack.enter_context(patch(target, new=new))
            create = harness._handle_provision_requested(
                harness._event(),
                harness._db_session_factory(),
                dedupe_key="s:1",
                reader=harness._upstream(template=template),
            )
            if refused is None:
                await create
            else:
                with pytest.raises(refused):
                    await create
            await harness._execute_dynamic_teardown(
                harness.RES_ID,
                harness.USER_ID,
                harness._db_session_factory(),
                harness._upstream(template=template, client=AsyncMock()),
            )
        return created

    return _drive


@pytest.fixture
async def admin():
    async def _db():
        async with harness.TestSessionLocal() as session:
            yield session

    payload = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_payload] = lambda: payload
    app.dependency_overrides[require_admin] = lambda: payload
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Authorization": "Bearer x"}
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _outputs(admin) -> dict[str, object]:
    """Each run's output as `GET /runs` answers it, which `GET /runs/{id}` answers too."""
    listed = await admin.get("/runs", params={"reservation_id": harness.RES_ID, "limit": 100})
    assert listed.status_code == 200, listed.text
    outputs = {}
    for item in listed.json()["items"]:
        detail = await admin.get(f"/runs/{item['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["output"] == item["output"]
        assert VALUE not in listed.text + detail.text
        outputs.setdefault(item["action"], json.loads(item["output"]))
    return outputs


RETURNED = {"mgmt_ip": "10.0.0.9", "root_password": VALUE, "Console_Pin": VALUE}


@pytest.mark.parametrize("named", [True, False], ids=["fields named", "fields not named"])
async def test_the_runs_answer_follows_the_types_and_inventory_gets_the_recipes_values(
    drive, admin, named
):
    """Every step's `field_data`, not the create's alone."""
    created = await drive(
        {
            "create_instance": {"success": True, "instance_ref": "vm-1", "field_data": RETURNED},
            **{
                action: {"success": True, "field_data": RETURNED}
                for action in ("login", "logout", "destroy_instance")
            },
        },
        _template() if named else _template([]),
    )
    assert created.await_args.args[3] == RETURNED
    held = {"mgmt_ip": "10.0.0.9" if named else MASK, "root_password": MASK, "Console_Pin": MASK}
    assert await _outputs(admin) == {
        "create_instance": {"success": True, "instance_ref": "vm-1", "field_data": held},
        **{
            action: {"success": True, "field_data": held}
            for action in ("login", "logout", "destroy_instance")
        },
    }
    assert [row.status for row in await harness._rows()] == ["DESTROYED"]


FAILED_CREATES = {
    # The recipe says it failed, and returns its instance's attributes all the same.
    "failed": (
        {"success": False, "error": "quota", "field_data": RETURNED},
        RuntimeError,
        {
            "success": False,
            "error": "quota",
            "field_data": {"mgmt_ip": "10.0.0.9", "root_password": MASK, "Console_Pin": MASK},
        },
    ),
    # DYN-CREATE-31: refused before it is sent to inventory.
    "field_data not an object": (
        {"success": True, "instance_ref": "vm-1", "field_data": [VALUE]},
        PermanentEventError,
        {"success": True, "instance_ref": "vm-1", "field_data": MASK},
    ),
    "field_data holding a surrogate": (
        {
            "success": True,
            "instance_ref": "vm-1",
            "field_data": {"note": "\ud800", "root_password": VALUE},
        },
        PermanentEventError,
        {
            "success": True,
            "instance_ref": "vm-1",
            "field_data": {"note": "\ud800", "root_password": MASK},
        },
    ),
    # DYN-CREATE-19: a success with no instance_ref.
    "no instance_ref": (
        {"success": True, "field_data": {"root_password": VALUE}},
        PermanentEventError,
        {"success": True, "field_data": {"root_password": MASK}},
    ),
    "not an object": ([True, RETURNED], RuntimeError, MASK),
}


@pytest.mark.parametrize("case", FAILED_CREATES)
async def test_a_create_that_counts_as_failed_follows_the_types_too(drive, admin, case):
    returned, refused, held = FAILED_CREATES[case]
    created = await drive({"create_instance": returned}, _template(), refused)
    created.assert_not_awaited()
    assert (await _outputs(admin))["create_instance"] == held


# --- a recipe run on an instance device through POST /execute --------------------------------


@pytest.mark.parametrize("connection_type", ["Hypervisor", "Management"])
@pytest.mark.parametrize(
    "action, answer, ended",
    [
        ("status", {"reachable": True}, "SUCCESS"),
        ("status", {"success": False}, "FAILED"),
        ("login", {"success": True}, "SUCCESS"),
    ],
)
async def test_a_run_on_an_instance_device_follows_the_types(
    admin, tmp_path, monkeypatch, connection_type, action, answer, ended
):
    """`status` or `login` of a recipe answers `field_data` by the rule, also when it says it
    failed; another driver's answer is stored as it is."""
    (tmp_path / "driver.py").write_text(
        RECIPE.format(results={action: {**answer, "field_data": {"console_pin": 1234}}})
    )
    device = {
        "id": harness.DEVICE_ID,
        "name": "vm-1",
        "template_id": harness.TEMPLATE_ID,
        "driver_id": harness.DRIVER_ID,
        "connection_type": connection_type,
        "field_data": {},
    }
    monkeypatch.setattr("app.routers.executions.fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        "app.routers.executions.fetch_template", AsyncMock(return_value=_template())
    )
    monkeypatch.setattr(execution_service, "load_driver", AsyncMock(return_value=str(tmp_path)))
    body = {"device_id": harness.DEVICE_ID, "action": action, "user_id": harness.USER_ID}
    ran = await admin.post("/execute", json=body)
    assert ran.status_code == 201, ran.text
    held = MASK if connection_type == "Hypervisor" else 1234
    stored = (await admin.get(f"/runs/{ran.json()['id']}")).json()
    for run in (ran.json(), stored):
        assert run["status"] == ended
        assert json.loads(run["output"]) == {**answer, "field_data": {"console_pin": held}}
