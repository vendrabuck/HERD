"""Dynamic-instance create and teardown at their edges (dynamic-resources.md).

Invariants pinned here, each enumerated over its cases:

- The corroboration read, the provision-result callback, and the device delete carry
  the internal token and the 10 second timeout the spec's outbound table names (the
  device create's 30 seconds is not pinned here); for the device create and delete a
  5xx is transient and anything below 500 is not; a provision-success callback is
  tried three times, then logged.
- A missing template, hypervisor, or secret is a permanent refusal whose text names
  which one is missing; a template that names no hypervisor is the missing-hypervisor
  refusal, never a crash that would retry.
- The ledger decides before any upstream read or recipe call: a request already
  ACTIVE with a device answers that device even when its template has since gone; a
  row another reservation holds under the same request id is never answered; a row
  that turns ACTIVE or DESTROYED while the deps are read is honored with no recipe call.
- Each recipe run of a create carries the event's dedupe key.
- The recipe package is loaded as the template names it: a missing filename is a
  zip, a missing connection type is a Hypervisor recipe, and a .tar.gz name is a tar.
- Teardown that cannot read its deps leaves the row live without raising, and a row
  removed while its destroy ran ends the teardown quietly after one destroy.
"""

import hashlib
import io
import logging
import tarfile
import uuid
import zipfile
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.models.execution_run import ExecutionRun
from app.services import nats_consumer
from app.services.dynamic_instance_service import (
    get_by_request_id,
    insert_or_get_creating,
    mark_active,
    mark_destroyed,
    set_instance_ref,
)
from app.services.nats_consumer import (
    _delete_dynamic_device,
    _execute_dynamic_teardown,
    _handle_provision_requested,
    _post_provision_result,
    _post_provision_result_best_effort,
    _provision_one_instance,
    _verify_reservation_event,
)
from app.services.wiring.upstream import PermanentEventError, TransientUpstreamError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from tests._upstream_stub import StubUpstreamReader, always
from tests.test_nats_consumer_dynamic import (  # noqa: F401 (the autouse fixtures)
    _VALID_RECIPE,
    CREATE_OK,
    DESTROY_DRIVER_FAIL,
    DESTROY_OK,
    DEVICE_ID,
    HYPERVISOR_DATA,
    HYPERVISOR_ID,
    REQUEST_ID,
    RES_ID,
    SECRET_DATA,
    TEMPLATE_DATA,
    TEMPLATE_ID,
    USER_ID,
    TestSessionLocal,
    _actions,
    _compensate,
    _create_patches,
    _db_session_factory,
    _event,
    _recipe_execute,
    _rows,
    _teardown_patches,
    _upstream,
    reservation_status,
    setup_db,
)

TOKEN = nats_consumer.settings.internal_api_token
OTHER_RES_ID = str(uuid.uuid4())
OTHER_DEVICE_ID = str(uuid.uuid4())


def _recording_client(*answers):
    """A real httpx client whose transport answers with `answers` in turn (status
    codes) and records every request."""
    sent: list[httpx.Request] = []
    pending = list(answers)

    def handler(request):
        sent.append(request)
        status = pending.pop(0) if pending else 500
        return httpx.Response(status, json={"status": "PENDING_PROVISION"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), sent


def _token_and_timeout(request):
    return request.headers.get("X-Internal-Token"), request.extensions["timeout"]["read"]


def _carried(record):
    """The values a log record carries: its arguments and its structured fields, as
    strings. A test checks the ids a line must carry here, never its free text."""
    return {str(a) for a in record.args or ()} | {
        str(v) for k, v in vars(record).items() if k in ("request_id", "reservation_id")
    }


def _consumer_records(caplog, level):
    return [r for r in caplog.records if r.name == nats_consumer.logger.name and r.levelno == level]


# --- outbound calls -----------------------------------------------------------


async def test_the_corroboration_read_carries_the_token_and_ten_seconds():
    client, sent = _recording_client(200)
    async with client:
        verdict = await _verify_reservation_event(
            {"event": "reservation.provision_requested", "reservation_id": RES_ID}, client
        )
    assert verdict.verified is True
    [request] = sent
    assert request.url.path == f"/internal/{RES_ID}"
    assert _token_and_timeout(request) == (TOKEN, 10.0)


async def test_the_device_delete_carries_the_token_and_ten_seconds():
    client, sent = _recording_client(204)
    async with client:
        assert await _delete_dynamic_device(client, DEVICE_ID) is True
    [request] = sent
    assert (request.method, request.url.path) == ("DELETE", f"/devices/{DEVICE_ID}/internal")
    assert _token_and_timeout(request) == (TOKEN, 10.0)


async def test_the_provision_result_callback_carries_the_token_and_ten_seconds():
    client, sent = _recording_client(200)
    async with client:
        await _post_provision_result(client, RES_ID, succeeded=True, device_ids=[], error=None)
    [request] = sent
    assert request.url.path == f"/internal/{RES_ID}/provision-result"
    assert _token_and_timeout(request) == (TOKEN, 10.0)


@pytest.mark.parametrize("status", [499, 409, 422])
async def test_an_answer_below_500_is_not_transient(status):
    """499 is the edge: only 500 and up raise TransientUpstreamError (a NAK)."""
    client, _sent = _recording_client(status, status)
    async with client:
        assert await _delete_dynamic_device(client, DEVICE_ID) is False
        created = await nats_consumer._create_dynamic_device(
            client, TEMPLATE_ID, RES_ID, {}, REQUEST_ID
        )
    assert created is None


async def test_an_answer_of_500_is_transient_for_both_writes():
    client, _sent = _recording_client(500, 500)
    async with client:
        with pytest.raises(TransientUpstreamError):
            await _delete_dynamic_device(client, DEVICE_ID)
        with pytest.raises(TransientUpstreamError):
            await nats_consumer._create_dynamic_device(client, TEMPLATE_ID, RES_ID, {}, REQUEST_ID)


async def test_a_success_callback_that_keeps_failing_is_tried_three_times_then_logged(caplog):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(503)

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        return real_client(transport=httpx.MockTransport(handler))

    with (
        patch("app.services.nats_consumer.httpx.AsyncClient", new=client_factory),
        patch("asyncio.sleep", new=AsyncMock()),
        caplog.at_level(logging.ERROR),
    ):
        await _post_provision_result_best_effort(
            RES_ID, succeeded=True, device_ids=[DEVICE_ID], error=None
        )
    assert len(sent) == 3
    [record] = _consumer_records(caplog, logging.ERROR)
    assert record.exc_info is not None
    assert RES_ID in _carried(record)


# --- refusals name what is missing --------------------------------------------


@pytest.mark.parametrize(
    ("reader_kwargs", "expected"),
    [
        ({"template": None}, f"template {TEMPLATE_ID} not found for request {REQUEST_ID}"),
        (
            {"hypervisor": None},
            f"hypervisor for template {TEMPLATE_ID} not found for request {REQUEST_ID}",
        ),
        (
            {"template": {**TEMPLATE_DATA, "hypervisor_id": None}},
            f"hypervisor for template {TEMPLATE_ID} not found for request {REQUEST_ID}",
        ),
        ({"secret": None}, f"hypervisor secret not found for request {REQUEST_ID}"),
    ],
    ids=["template", "hypervisor", "template-names-no-hypervisor", "secret"],
)
async def test_a_missing_recipe_resource_is_refused_naming_it(reader_kwargs, expected):
    calls, execute = _recipe_execute({})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as caught:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream(**reader_kwargs)
            )
    assert str(caught.value) == expected
    assert calls == []


async def test_an_inventory_refusal_of_the_device_create_is_permanent_and_named():
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    with ExitStack() as stack:
        for p in _create_patches(execute, device_return=None):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as caught:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )
    assert str(caught.value) == (
        f"inventory rejected dynamic device create for request {REQUEST_ID}"
    )
    # DYN-CREATE-23: the row keeps its instance_ref in CREATING, so teardown destroys
    # the instance by ref.
    [row] = await _rows()
    assert (row.status, row.instance_ref, row.device_id) == ("CREATING", "vm-100", None)


# --- the ledger decides first ---------------------------------------------------


async def _provision(reader, execute, dedupe_key="s:1"):
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        return await _provision_one_instance(
            {"id": REQUEST_ID, "template_id": TEMPLATE_ID},
            RES_ID,
            USER_ID,
            _db_session_factory(),
            dedupe_key,
            reader,
        )


async def test_an_active_request_answers_its_device_even_after_its_template_is_gone():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-100")
        await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")
    calls, execute = _recipe_execute({})
    reader = _upstream(template=None)
    assert await _provision(reader, execute) == DEVICE_ID
    assert calls == []
    assert reader.reads == []


async def test_another_reservations_row_under_the_same_request_id_is_never_answered():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, OTHER_RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-9")
        await mark_active(db, REQUEST_ID, OTHER_DEVICE_ID, "vm-9")
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    # DYN-CREATE-30: the scoped read returns nothing, so the insert trips the unique
    # request id and that error is raised, before any recipe call.
    with pytest.raises(IntegrityError, match="request_id"):
        await _provision(_upstream(), execute)
    assert calls == []
    async with TestSessionLocal() as db:
        row = await get_by_request_id(db, REQUEST_ID)
    assert (str(row.reservation_id), row.status, str(row.device_id)) == (
        OTHER_RES_ID,
        "ACTIVE",
        OTHER_DEVICE_ID,
    )


def _template_read_that(effect):
    """A template table that runs `effect` (a coroutine function) on the read, the
    way another replica writes the row while this one reads its deps."""

    async def read(_key):
        await effect()
        return TEMPLATE_DATA

    return read


async def test_a_row_that_turns_active_while_the_deps_are_read_answers_its_device():
    async def finish_elsewhere():
        async with TestSessionLocal() as db:
            await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
            await set_instance_ref(db, REQUEST_ID, "vm-100")
            await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = StubUpstreamReader(
        templates=_template_read_that(finish_elsewhere),
        hypervisors=always(HYPERVISOR_DATA),
        secrets=always(SECRET_DATA),
    )
    assert await _provision(reader, execute) == DEVICE_ID
    assert calls == []


async def test_a_row_destroyed_while_the_deps_are_read_is_refused_and_logged(caplog):
    async def destroy_elsewhere():
        async with TestSessionLocal() as db:
            await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
            await mark_destroyed(db, REQUEST_ID, instance_ref=None, device_id=None)

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = StubUpstreamReader(
        templates=_template_read_that(destroy_elsewhere),
        hypervisors=always(HYPERVISOR_DATA),
        secrets=always(SECRET_DATA),
    )
    with caplog.at_level(logging.WARNING):
        assert await _provision(reader, execute) is None
    assert calls == []
    assert _actions(caplog) == ["dynamic_instance_resurrection_refused"]


async def test_every_recipe_run_of_a_create_carries_the_event_dedupe_key():
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    assert await _provision(_upstream(), execute, dedupe_key="HERD_RESERVATIONS:41") == DEVICE_ID
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    assert sorted(r.action for r in runs) == ["create_instance", "login", "logout"]
    assert {r.dedupe_key for r in runs} == {"HERD_RESERVATIONS:41"}


# --- the recipe package is loaded as the template names it ----------------------


def _zip(code):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", code)
    return buf.getvalue()


def _tar_gz(code):
    buf = io.BytesIO()
    data = code.encode()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _package_cases():
    plain = {
        k: v for k, v in TEMPLATE_DATA.items() if k not in ("driver_filename", "connection_type")
    }
    zipped, tarred = _zip(_VALID_RECIPE), _tar_gz(_VALID_RECIPE)
    return [
        pytest.param(plain, zipped, id="no-filename-no-type-is-a-zip-hypervisor-recipe"),
        pytest.param(
            {**TEMPLATE_DATA, "driver_filename": "recipe.tar.gz"}, tarred, id="tar-gz-name-is-a-tar"
        ),
    ]


def _recipe_actions(calls):
    """The recipe methods called, leaving out the loader's own schema read."""
    return [c[0] for c in calls if not c[0].startswith("__")]


def _real_load_patches(execute, package, tmp_path, *, teardown=False):
    patches = [
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=package),
        ),
        patch("app.services.driver_loader.settings.driver_cache_path", str(tmp_path)),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
    ]
    if not teardown:
        patches.append(patch("app.services.nats_consumer._post_provision_result", new=AsyncMock()))
        patches.append(
            patch(
                "app.services.nats_consumer._create_dynamic_device",
                new=AsyncMock(return_value={"id": DEVICE_ID}),
            )
        )
    else:
        patches.append(
            patch(
                "app.services.nats_consumer._delete_dynamic_device",
                new=AsyncMock(return_value=True),
            )
        )
    return patches


@pytest.mark.parametrize(("template", "package"), _package_cases())
async def test_a_create_loads_the_recipe_package_as_the_template_names_it(
    template, package, tmp_path
):
    template = {**template, "driver_sha256": hashlib.sha256(package).hexdigest()}
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    with ExitStack() as stack:
        for p in _real_load_patches(execute, package, tmp_path):
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream(template=template)
        )
    assert _recipe_actions(calls) == ["login", "create_instance", "logout"]
    [row] = await _rows()
    assert (row.status, str(row.device_id)) == ("ACTIVE", DEVICE_ID)


@pytest.mark.parametrize(("template", "package"), _package_cases())
async def test_a_teardown_loads_the_recipe_package_as_the_template_names_it(
    template, package, tmp_path
):
    template = {**template, "driver_sha256": hashlib.sha256(package).hexdigest()}
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-100")
        await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    with ExitStack() as stack:
        for p in _real_load_patches(execute, package, tmp_path, teardown=True):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(template=template)
        )
    assert _recipe_actions(calls) == ["login", "destroy_instance", "logout"]
    [row] = await _rows()
    assert row.status == "DESTROYED"


# --- teardown edges ---------------------------------------------------------------


async def _seed_by_ref_active():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-100")
        await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")


@pytest.mark.parametrize(
    "reader_kwargs",
    [{"template": None}, {"hypervisor": None}, {"secret": None}],
    ids=["template", "hypervisor", "secret"],
)
async def test_a_teardown_that_cannot_read_a_recipe_resource_leaves_the_row_live(
    reader_kwargs, caplog
):
    await _seed_by_ref_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    deleted = AsyncMock(return_value=True)
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=deleted):
            stack.enter_context(p)
        with caplog.at_level(logging.ERROR):
            await _execute_dynamic_teardown(
                RES_ID, USER_ID, _db_session_factory(), _upstream(**reader_kwargs)
            )
    assert calls == []
    deleted.assert_not_awaited()
    [row] = await _rows()
    assert (row.status, row.instance_ref) == ("ACTIVE", "vm-100")
    [record] = _consumer_records(caplog, logging.ERROR)
    assert REQUEST_ID in _carried(record)


async def test_a_row_removed_while_its_destroy_ran_ends_the_teardown_after_one_destroy():
    """The row is removed by another writer between the destroy and the DESTROYED
    compare-and-swap (here, while the device delete is answered): the swap finds
    nothing, the re-read finds no row, and the teardown ends without a second destroy
    and without raising."""
    from app.models.dynamic_instance import DynamicInstance

    await _seed_by_ref_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})

    async def delete_device_while_the_row_is_removed(client, device_id):
        async with TestSessionLocal() as db:
            await db.execute(delete(DynamicInstance))
            await db.commit()
        return True

    with ExitStack() as stack:
        for p in _teardown_patches(
            execute, delete=AsyncMock(side_effect=delete_device_while_the_row_is_removed)
        ):
            stack.enter_context(p)
        await _execute_dynamic_teardown(RES_ID, USER_ID, _db_session_factory(), _upstream())
    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    assert await _rows() == []


@pytest.mark.parametrize(
    ("instance_ref", "named"),
    [
        ("vm-100", "by its instance_ref"),
        (None, "keyed by request id"),
        ("", "keyed by request id"),
    ],
    ids=["by-ref", "keyed-none", "keyed-empty"],
)
@pytest.mark.parametrize(
    ("destroy", "level", "action"),
    [
        (DESTROY_OK, logging.WARNING, "dynamic_instance_compensated"),
        (DESTROY_DRIVER_FAIL, logging.ERROR, "dynamic_instance_compensation_failed"),
    ],
    ids=["done", "failed"],
)
async def test_a_compensating_destroy_line_says_how_the_instance_was_named(
    instance_ref, named, destroy, level, action, caplog
):
    """DYN-COMP-5: the compensation's line carries its action at its level, the
    request id, and whether the recipe was given the instance's ref or found it by the
    request id; the ref itself is in the destroy run's arguments."""
    _calls, execute = _recipe_execute({"destroy_instance": destroy})
    with caplog.at_level(logging.INFO):
        await _compensate(execute, instance_ref)
    [record] = [r for r in caplog.records if str(getattr(r, "action", "")).startswith("dynamic_")]
    assert (record.action, record.levelno) == (action, level)
    assert {named, REQUEST_ID} <= _carried(record)
    assert "vm-100" not in record.getMessage()
