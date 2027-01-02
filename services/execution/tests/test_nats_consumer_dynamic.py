"""Tests for the dynamic-resource create/teardown paths (ADR 0004, issue #32).

Invariants under test:
- A recipe is a Hypervisor-type driver package; REQUIRED_METHODS validation
  rejects one missing a required method.
- The dynamic_instances ledger drives idempotency: a redelivery that finds an
  ACTIVE row with a device skips the create; teardown drives only from the
  ledger and is a no-op for DESTROYED rows.
- Create failures NAK with the row left CREATING; a missing config resource is a
  PermanentEventError that dead-letters and fires the failure callback.
- Teardown mirrors the L3 discipline: a driver-result failure ACKs and leaves
  the row ACTIVE (may-still-exist); a transient upstream error NAKs.
- A row becomes DESTROYED only after the driver destroyed the instance or
  confirmed none exists (issue #937): a row with no instance_ref gets a keyed
  destroy (instance_ref=None, HERD_request_id in the context), and a failed or
  raising keyed destroy leaves the row live with a pinned log action.
- Secret values reach the recipe only through the context file, never the child
  environment (the password_keys plumbing).
"""

import io
import json
import uuid
import zipfile
from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import Base
from app.models.dynamic_instance import DynamicInstance
from app.models.execution_run import ExecutionRun
from app.services import dynamic_instance_service as dynamic_instance_service_module
from app.services import nats_consumer
from app.services.driver_loader import (
    DriverPackageError,
    extract_driver_package,
    validate_driver,
)
from app.services.dynamic_instance_service import (
    get_by_request_id,
    insert_or_get_creating,
    list_teardown_candidates,
    mark_active,
    mark_destroyed,
    set_instance_ref,
)
from app.services.execution_service import driver_result_failed
from app.services.nats_consumer import (
    NATS_DLQ_SUBJECT,
    _build_recipe_context,
    _create_dynamic_device,
    _delete_dynamic_device,
    _execute_dynamic_teardown,
    _handle_provision_requested,
    _maybe_post_provision_failure,
    _post_provision_result_best_effort,
    _recipe_reported_success,
    handle_reservation_event,
    process_reservation_message,
)
from app.services.recipe_result import field_data_problem
from app.services.wiring.upstream import PermanentEventError, TransientUpstreamError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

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


class _ReservationsStatusClient:
    """Stands in for reservations' GET /internal/{id}, reporting state["status"]."""

    def __init__(self, state):
        self._state = state

    async def get(self, url, **kwargs):
        code = self._state.get("code", 200)
        return httpx.Response(code, json={"status": self._state["status"]})


@pytest.fixture(autouse=True)
def reservation_status():
    """Run the REAL corroboration gate against a stubbed reservations answer.

    reservation.provision_requested is gated since issue #937, so every test
    that drives process_reservation_message would otherwise make a real HTTP
    call and NAK on its transport error. Defaults to PENDING_PROVISION, the
    status a legitimate provision_requested is staged under; a test sets
    reservation_status["status"] to model a reservation that has since ended.
    """
    state = {"status": "PENDING_PROVISION"}
    real_verify = nats_consumer._verify_reservation_event

    async def _verify(event_data, client):
        return await real_verify(event_data, _ReservationsStatusClient(state))

    # A test that scripts reservations' answers itself reaches the real verifier here.
    _verify.__wrapped_real__ = real_verify

    with patch("app.services.nats_consumer._verify_reservation_event", new=_verify):
        yield state


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    def _get():
        return _Ctx()

    return _get


REQUEST_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
HYPERVISOR_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
SECRET_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
DEVICE_ID = str(uuid.uuid4())

TEMPLATE_DATA = {
    "id": TEMPLATE_ID,
    "name": "Linux VM",
    "template_type": "dynamic",
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha256abc",
    "driver_filename": "recipe.zip",
    "connection_type": "Hypervisor",
    "hypervisor_id": HYPERVISOR_ID,
    "sections": [
        {"name": "Instance", "fields": [{"key": "image", "type": "string", "default": "debian12"}]}
    ],
}

HYPERVISOR_DATA = {
    "id": HYPERVISOR_ID,
    "name": "pve-1",
    "endpoint": "https://pve.example:8006",
    "hypervisor_type": "proxmox",
    "secret_id": SECRET_ID,
    "enabled": True,
}

SECRET_DATA = {"username": "root", "password": "hunter2"}

LOGIN_OK = {"success": True, "output": {"ok": True}, "error": None, "duration_ms": 5}
CREATE_OK = {
    "success": True,
    "output": {"success": True, "instance_ref": "vm-100", "field_data": {"mgmt_ip": "10.0.0.9"}},
    "error": None,
    "duration_ms": 5,
}
CREATE_DRIVER_FAIL = {
    "success": True,
    "output": {"success": False},
    "error": "hypervisor rejected",
    "duration_ms": 5,
}
DESTROY_OK = {"success": True, "output": {"success": True}, "error": None, "duration_ms": 5}
DESTROY_DRIVER_FAIL = {
    "success": True,
    "output": {"success": False},
    "error": "still running",
    "duration_ms": 5,
}


def _recipe_execute(results_by_action):
    """execute_driver_method stub recording (action, method_kwargs, context)."""
    calls: list[tuple[str, dict, dict]] = []

    def _execute(driver_path, action, context, **kwargs):
        calls.append((action, kwargs.get("method_kwargs") or {}, dict(context)))
        return results_by_action.get(action, LOGIN_OK)

    return calls, _execute


def _upstream(
    *, template=TEMPLATE_DATA, hypervisor=HYPERVISOR_DATA, secret=SECRET_DATA, client=None
):
    """The stub reader for the create and teardown flows: the template, hypervisor, and
    secret reads answer these for every id (an exception is raised), and `client` is
    the event's client the flows send their writes on."""
    return StubUpstreamReader(
        templates=always(template),
        hypervisors=always(hypervisor),
        secrets=always(secret),
        client=client,
    )


def _create_patches(execute_fn, *, device_return={"id": DEVICE_ID}):
    """Patch the create/teardown flow's external seams other than its upstream reads
    (HTTP writes + sandbox); the reads come from the reader the test passes."""
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/recipe")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch(
            "app.services.nats_consumer._create_dynamic_device",
            new=AsyncMock(return_value=device_return),
        ),
    ]


async def _rows():
    async with TestSessionLocal() as db:
        result = await db.execute(select(DynamicInstance))
        return list(result.scalars().all())


async def _runs():
    async with TestSessionLocal() as db:
        result = await db.execute(select(ExecutionRun).order_by(ExecutionRun.created_at))
        return list(result.scalars().all())


def _event(requests=None):
    return {
        "event": "reservation.provision_requested",
        "reservation_id": RES_ID,
        "user_id": USER_ID,
        "device_ids": [],
        "dynamic_requests": requests
        if requests is not None
        else [{"id": REQUEST_ID, "template_id": TEMPLATE_ID}],
        "event_id": str(uuid.uuid4()),
    }


# --- REQUIRED_METHODS Hypervisor validation ---------------------------------


def _make_zip(code: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", code)
    return buf.getvalue()


_VALID_RECIPE = """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def create_instance(self):
        return {"success": True, "instance_ref": "vm-1", "field_data": {}}

    def destroy_instance(self, instance_ref):
        return {"success": True}

    def status(self):
        return {"reachable": True}
"""

_RECIPE_MISSING_DESTROY = """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def create_instance(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}
"""


def test_required_methods_registers_hypervisor():
    assert nats_consumer  # module import sanity
    from app.services.driver_loader import REQUIRED_METHODS

    assert REQUIRED_METHODS["Hypervisor"] == [
        "login",
        "logout",
        "create_instance",
        "destroy_instance",
        "status",
    ]


def test_valid_hypervisor_recipe_passes_validation(tmp_path):
    dest = tmp_path / "recipe"
    extract_driver_package(_make_zip(_VALID_RECIPE), "recipe.zip", dest)
    assert validate_driver(dest, "Hypervisor") == []


def test_recipe_missing_destroy_instance_fails_validation(tmp_path):
    dest = tmp_path / "recipe"
    extract_driver_package(_make_zip(_RECIPE_MISSING_DESTROY), "recipe.zip", dest)
    errors = validate_driver(dest, "Hypervisor")
    assert any("destroy_instance" in e for e in errors)


# --- ledger transitions + request_id uniqueness -----------------------------


async def test_ledger_insert_is_idempotent_on_request_id():
    async with TestSessionLocal() as db:
        row = await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        assert row.status == "CREATING"
        row2 = await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    assert str(row2.id) == str(row.id)
    assert len(await _rows()) == 1


async def test_insert_or_get_creating_concurrent_race_returns_winner_row():
    """A genuine two-session duplicate insert trips the IntegrityError recovery
    branch (lines 67-74): the loser rolls back and re-reads the winner's row
    instead of raising or double-inserting.

    The interleaving is real, not a mocked exception: `get_by_request_id` is
    wrapped so that, on the loser's FIRST read (a miss, matching the real race
    window), a second session inserts and commits the same request_id before
    the loser's own commit runs. SQLite's unique constraint on request_id then
    raises IntegrityError on the loser's real `db.commit()` call.
    """
    real_get_by_request_id = dynamic_instance_service_module.get_by_request_id
    call_count = {"n": 0}

    async def _interleave_winner_before_first_read(db, request_id, *, reservation_id=None):
        call_count["n"] += 1
        result = await real_get_by_request_id(db, request_id, reservation_id=reservation_id)
        if call_count["n"] == 1:
            # Simulate the concurrent redelivery: a second session wins the
            # race and commits its row between the loser's read and insert.
            # Built directly (not via insert_or_get_creating) so the winner's
            # own read does not also go through the patched function below.
            async with TestSessionLocal() as db_winner:
                winner_row = DynamicInstance(
                    request_id=uuid.UUID(REQUEST_ID),
                    reservation_id=uuid.UUID(RES_ID),
                    template_id=uuid.UUID(TEMPLATE_ID),
                    hypervisor_id=uuid.UUID(HYPERVISOR_ID),
                    status="CREATING",
                )
                db_winner.add(winner_row)
                await db_winner.commit()
                await db_winner.refresh(winner_row)
                call_count["winner_id"] = winner_row.id
        return result

    async with TestSessionLocal() as db_loser:
        with patch.object(
            dynamic_instance_service_module,
            "get_by_request_id",
            side_effect=_interleave_winner_before_first_read,
        ):
            loser_row = await insert_or_get_creating(
                db_loser, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID
            )

    # The loser recovered the winner's row rather than raising or duplicating.
    assert loser_row.id == call_count["winner_id"]
    assert loser_row.status == "CREATING"
    # The wrapper was called twice: the initial miss, then the post-rollback
    # re-read inside the except IntegrityError branch.
    assert call_count["n"] == 2
    assert len(await _rows()) == 1


async def test_insert_or_get_creating_reraises_when_no_row_found_after_integrity_error():
    """The documented real-anomaly path: IntegrityError fires, but the
    post-rollback re-read finds nothing. That combination should never happen
    from a legitimate unique-constraint race, so the function re-raises
    instead of silently retrying forever.
    """
    real_get_by_request_id = dynamic_instance_service_module.get_by_request_id
    call_count = {"n": 0}

    async def _integrity_error_then_missing_row(db, request_id, *, reservation_id=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            # First read: a real miss, plus a concurrent winner commits so the
            # loser's own commit below genuinely raises IntegrityError. Built
            # directly (not via insert_or_get_creating) so the winner's own
            # read does not also go through the patched function below.
            result = await real_get_by_request_id(db, request_id, reservation_id=reservation_id)
            async with TestSessionLocal() as db_winner:
                winner_row = DynamicInstance(
                    request_id=uuid.UUID(REQUEST_ID),
                    reservation_id=uuid.UUID(RES_ID),
                    template_id=uuid.UUID(TEMPLATE_ID),
                    hypervisor_id=uuid.UUID(HYPERVISOR_ID),
                    status="CREATING",
                )
                db_winner.add(winner_row)
                await db_winner.commit()
            return result
        # Second read (the post-rollback recovery re-read): report the real
        # anomaly by returning None even though a row now exists.
        return None

    async with TestSessionLocal() as db_loser:
        with patch.object(
            dynamic_instance_service_module,
            "get_by_request_id",
            side_effect=_integrity_error_then_missing_row,
        ):
            with pytest.raises(IntegrityError):
                await insert_or_get_creating(
                    db_loser, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID
                )

    assert call_count["n"] == 2
    # The winner's row still exists; only the loser's redundant insert failed.
    assert len(await _rows()) == 1


async def test_ledger_active_then_destroyed_transition():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await set_instance_ref(db, REQUEST_ID, "vm-100")
        await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")
    async with TestSessionLocal() as db:
        row = await get_by_request_id(db, REQUEST_ID)
        assert row.status == "ACTIVE"
        assert str(row.device_id) == DEVICE_ID
        assert row.instance_ref == "vm-100"
    async with TestSessionLocal() as db:
        assert await mark_destroyed(db, REQUEST_ID, instance_ref="vm-100", device_id=DEVICE_ID)
        row = await get_by_request_id(db, REQUEST_ID)
        assert row.status == "DESTROYED"


async def test_list_teardown_candidates_excludes_destroyed():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        other = str(uuid.uuid4())
        await insert_or_get_creating(db, other, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_destroyed(db, other, instance_ref=None, device_id=None)
    async with TestSessionLocal() as db:
        candidates = await list_teardown_candidates(db, RES_ID)
    assert {str(c.request_id) for c in candidates} == {REQUEST_ID}


# --- row-absent no-op guards -------------------------------------------------
#
# set_instance_ref / mark_active / mark_destroyed each re-read the row by
# request_id and no-op if it is missing (a redelivery racing a row that was
# never inserted, or was inserted under a different request_id). None of the
# existing tests call these against an unknown request_id, so the `if row is
# None: return` guards were never exercised.


async def test_set_instance_ref_is_noop_for_unknown_request_id():
    unknown = str(uuid.uuid4())
    async with TestSessionLocal() as db:
        await set_instance_ref(db, unknown, "vm-999")
    assert await _rows() == []


async def test_mark_active_is_noop_for_unknown_request_id():
    unknown = str(uuid.uuid4())
    async with TestSessionLocal() as db:
        await mark_active(db, unknown, DEVICE_ID, "vm-999")
    assert await _rows() == []


async def test_mark_destroyed_is_noop_for_unknown_request_id():
    unknown = str(uuid.uuid4())
    async with TestSessionLocal() as db:
        assert not await mark_destroyed(db, unknown, instance_ref=None, device_id=None)
    assert await _rows() == []


# --- create flow happy path -------------------------------------------------


async def test_provision_happy_path_records_runs_ledger_device_and_callback():
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    create_dev = AsyncMock(return_value={"id": DEVICE_ID})
    callback = AsyncMock()
    patches = _create_patches(execute)
    # Swap in the spy variants we assert on.
    patches[-1] = patch("app.services.nats_consumer._create_dynamic_device", new=create_dev)
    patches.append(
        patch(
            "app.services.nats_consumer._post_provision_result_best_effort",
            new=callback,
        )
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    # Recipe ran login -> create_instance -> logout, in order.
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]

    # ExecutionRun rows recorded for all three, keyed on the hypervisor id. The
    # login->create->logout order is asserted via `calls`; here we assert the
    # recorded set (SQLite created_at is second-precision and can tie).
    runs = await _runs()
    assert sorted(r.action for r in runs) == ["create_instance", "login", "logout"]
    assert all(str(r.device_id) == HYPERVISOR_ID for r in runs)
    assert all(r.status == "SUCCESS" for r in runs)

    # Ledger row ACTIVE with the materialized device + instance_ref.
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "ACTIVE"
    assert str(rows[0].device_id) == DEVICE_ID
    assert rows[0].instance_ref == "vm-100"

    # Device create call shape: (client, template_id, reservation_id, field_data,
    # request_id). The ledger request_id is threaded through so a redelivered
    # create is idempotent inventory-side (issue #275).
    args = create_dev.await_args.args
    assert args[1] == TEMPLATE_ID
    assert args[2] == RES_ID
    assert args[3] == {"mgmt_ip": "10.0.0.9"}
    assert args[4] == REQUEST_ID

    # Success callback body.
    callback.assert_awaited_once()
    kwargs = callback.await_args.kwargs
    assert kwargs["succeeded"] is True
    assert kwargs["device_ids"] == [DEVICE_ID]
    assert kwargs["error"] is None


async def test_dispatch_routes_provision_requested_to_create_flow():
    """handle_reservation_event dispatches the new event to the create flow."""
    with patch("app.services.nats_consumer._handle_provision_requested", new=AsyncMock()) as spy:
        await handle_reservation_event(_event(), _db_session_factory(), dedupe_key="s:1")
    spy.assert_awaited_once()


# --- redelivery idempotency -------------------------------------------------


async def test_redelivery_skips_active_row_and_still_reports_success():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    callback = AsyncMock()
    patches = _create_patches(execute)
    patches.append(
        patch(
            "app.services.nats_consumer._post_provision_result_best_effort",
            new=callback,
        )
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:2", reader=_upstream()
        )

    # No recipe method ran; the create was skipped entirely.
    assert calls == []
    # Still reports success with the already-materialized device id.
    callback.assert_awaited_once()
    assert callback.await_args.kwargs["device_ids"] == [DEVICE_ID]


# --- permanent + transient classification -----------------------------------


async def test_missing_template_is_permanent_dlq_with_failure_callback():
    calls, execute = _recipe_execute({})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()

    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg,
            js,
            partial(handle_reservation_event, reader=_upstream(template=None)),
            _db_session_factory(),
        )

    assert result == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    # Best-effort failure callback fired with an empty device set.
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is False
    assert posted.await_args.kwargs["device_ids"] == []


async def test_missing_template_raises_permanent_directly():
    calls, execute = _recipe_execute({})
    patches = _create_patches(execute)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(PermanentEventError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream(template=None)
            )


async def test_transient_5xx_naks():
    calls, execute = _recipe_execute({})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()

    # A 5xx on the template fetch surfaces as TransientUpstreamError (the reader below).
    patches = _create_patches(execute)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg,
            js,
            partial(
                handle_reservation_event,
                reader=_upstream(template=TransientUpstreamError("upstream 503")),
            ),
            _db_session_factory(),
        )

    assert result == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()


# --- broken recipe package classification (issue #279) ----------------------
#
# A structurally broken package (missing Driver class, missing a required
# Hypervisor method, invalid archive, unparseable driver.py) can never load, so
# load_driver raises DriverPackageError. The create path maps that to a
# PermanentEventError, dead-lettering on FIRST delivery instead of NAK'ing
# through the full max_deliver ladder. A download failure (inventory
# unreachable) stays a transient RuntimeError and still NAKs for retry.

# The message load_driver pins for a missing Driver class (see
# driver_loader.validate_driver + load_driver); the recipe path wraps it.
_VALIDATION_MSG = "Driver validation failed: driver.py must define a class named Driver"


def _broken_package_patches(execute, exc):
    """create-flow patches with load_driver raising `exc` (a package failure)."""
    patches = _create_patches(execute)
    patches[0] = patch(
        "app.services.driver_loader.load_driver",
        new=AsyncMock(side_effect=exc),
    )
    return patches


async def test_broken_package_raises_permanent_with_diagnosable_message():
    """A DriverPackageError from the recipe load becomes a PermanentEventError
    whose message names the request and carries the underlying reason."""
    calls, execute = _recipe_execute({})
    patches = _broken_package_patches(execute, DriverPackageError(_VALIDATION_MSG))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    message = str(excinfo.value)
    assert "recipe package cannot load" in message
    assert REQUEST_ID in message
    # The diagnosable underlying reason is preserved for the DLQ log/callback.
    assert "must define a class named Driver" in message
    # No recipe method ran: the package never loaded, so login/create never fired.
    assert calls == []


async def test_broken_package_dlqs_on_first_delivery_with_failure_callback():
    """The whole event dead-letters on the FIRST delivery (no retry ladder) and
    the best-effort failure callback fires so reservations fails fast."""
    calls, execute = _recipe_execute({})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    # First delivery: a permanent failure must DLQ here, not ride the ladder.
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()

    patches = _broken_package_patches(execute, DriverPackageError(_VALIDATION_MSG))
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    # The recipe never executed: no NAK ladder, no sandbox steps.
    assert calls == []
    # Failure callback fired with an empty device set: reservations transitions
    # to FAILED without waiting for the 900s timeout backstop.
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is False
    assert posted.await_args.kwargs["device_ids"] == []
    # The reason posted to reservations is class-name-only (issue #870): the
    # diagnosable message (_VALIDATION_MSG) never leaves this service, since
    # it can carry driver-package internals. It IS still fully readable in
    # this process's log via exc_info, per process_reservation_message's
    # "Permanent error processing NATS message" record.
    assert posted.await_args.kwargs["error"] == "provisioning failed: PermanentEventError"
    assert _VALIDATION_MSG not in posted.await_args.kwargs["error"]


async def test_broken_package_leaves_row_creating_for_teardown():
    """The permanent create failure leaves the CREATING ledger row (inserted
    before the load) for the reservation.failed teardown handler to retire."""
    calls, execute = _recipe_execute({})
    patches = _broken_package_patches(execute, DriverPackageError(_VALIDATION_MSG))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(PermanentEventError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "CREATING"
    assert rows[0].instance_ref is None
    assert rows[0].device_id is None


async def test_recipe_download_failure_still_naks():
    """A transient load failure (inventory unreachable: RuntimeError from the
    download step) is NOT permanent; it NAKs so JetStream retries with backoff."""
    calls, execute = _recipe_execute({})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()

    patches = _broken_package_patches(
        execute, RuntimeError("Failed to download driver abc: connect error")
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()


async def test_create_instance_driver_failure_naks_row_stays_creating():
    """A create_instance the driver reports failed is a transient failure: driven
    through process_reservation_message on its FIRST delivery it NAKs (a
    PermanentEventError would dead-letter instead), and the row stays CREATING."""
    calls, execute = _recipe_execute({"create_instance": CREATE_DRIVER_FAIL})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    patches = _create_patches(execute)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]

    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "CREATING"
    # create_instance failed before the instance_ref could be persisted.
    assert rows[0].instance_ref is None
    assert rows[0].device_id is None


# --- device create/delete HTTP shape ----------------------------------------


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self, **_kwargs):
        return self._payload


def _inventory_client(*answers):
    """A real httpx client whose transport answers inventory's device create with
    `answers` in turn (an int status, or an exception to raise) and records each
    request it was sent."""
    sent: list[httpx.Request] = []
    pending = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        answer = pending.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, payload = answer
        return httpx.Response(status, json=payload)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), sent


async def test_create_dynamic_device_maps_status_codes():
    client, sent = _inventory_client((201, {"id": DEVICE_ID}), (500, {}), (422, {}))
    async with client:
        got = await _create_dynamic_device(client, TEMPLATE_ID, RES_ID, {"k": "v"}, REQUEST_ID)
        assert got == {"id": DEVICE_ID}
        assert sent[0].method == "POST"
        assert sent[0].url.path == "/devices/internal"
        assert sent[0].headers["X-Internal-Token"] == nats_consumer.settings.internal_api_token
        assert sent[0].extensions["timeout"]["read"] == 30.0
        # request_id is carried so inventory can dedupe a redelivered create (issue #275).
        assert json.loads(sent[0].content) == {
            "template_id": TEMPLATE_ID,
            "reservation_id": RES_ID,
            "field_data": {"k": "v"},
            "request_id": REQUEST_ID,
        }

        with pytest.raises(TransientUpstreamError):
            await _create_dynamic_device(client, TEMPLATE_ID, RES_ID, {}, REQUEST_ID)

        assert await _create_dynamic_device(client, TEMPLATE_ID, RES_ID, {}, REQUEST_ID) is None
    assert len(sent) == 3


@pytest.mark.parametrize(
    ("field_data", "error_class"),
    [
        ({"load": float("nan")}, "ValueError"),
        ({"load": float("inf")}, "ValueError"),
        ({"name": "a\ud800b"}, "UnicodeEncodeError"),
        ({"k\ud800": "v"}, "UnicodeEncodeError"),
        ({"x": object()}, "TypeError"),
    ],
    ids=["nan", "infinity", "surrogate-value", "surrogate-key", "not-json"],
)
async def test_create_dynamic_device_body_that_cannot_be_encoded_is_permanent(
    field_data, error_class
):
    """The backstop (issue #1835): any exception from building the request is a
    PermanentEventError naming only its class, never a transient retry and never the
    bare exception, and nothing is sent. `field_data_problem` refuses the first four
    before this call; an unencodable value it does not know of (a non-JSON type here,
    which no driver answer can hold) still lands here."""
    client, sent = _inventory_client()
    async with client:
        with pytest.raises(PermanentEventError) as caught:
            await _create_dynamic_device(client, TEMPLATE_ID, RES_ID, field_data, REQUEST_ID)
    assert str(caught.value) == (
        f"create dynamic device: the request body cannot be encoded ({error_class})"
    )
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)
    assert sent == []


async def test_delete_dynamic_device_maps_status_codes():
    client = AsyncMock()
    client.delete = AsyncMock(return_value=_Resp(204))
    assert await _delete_dynamic_device(client, DEVICE_ID) is True

    client.delete = AsyncMock(return_value=_Resp(404))
    assert await _delete_dynamic_device(client, DEVICE_ID) is True

    client.delete = AsyncMock(return_value=_Resp(500))
    with pytest.raises(TransientUpstreamError):
        await _delete_dynamic_device(client, DEVICE_ID)

    client.delete = AsyncMock(return_value=_Resp(409))
    assert await _delete_dynamic_device(client, DEVICE_ID) is False


async def test_post_provision_result_posts_body_and_raises_for_status():
    """The real (unmocked) implementation: POSTs the expected body and calls
    raise_for_status so a non-2xx surfaces as an httpx error, not silently."""
    from app.services.nats_consumer import _post_provision_result

    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)

    await _post_provision_result(client, RES_ID, succeeded=True, device_ids=[DEVICE_ID], error=None)

    client.post.assert_awaited_once()
    _url, kwargs = client.post.await_args.args, client.post.await_args.kwargs
    assert kwargs["json"] == {"succeeded": True, "device_ids": [DEVICE_ID], "error": None}
    resp.raise_for_status.assert_called_once()


async def test_post_provision_result_propagates_raise_for_status():
    from app.services.nats_consumer import _post_provision_result

    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=RuntimeError("500 Server Error"))
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)

    with pytest.raises(RuntimeError, match="500 Server Error"):
        await _post_provision_result(client, RES_ID, succeeded=False, device_ids=[], error="boom")


async def test_create_dynamic_device_raises_on_transport_error():
    client, sent = _inventory_client(httpx.ConnectError("connection refused"))
    async with client:
        with pytest.raises(TransientUpstreamError):
            await _create_dynamic_device(client, TEMPLATE_ID, RES_ID, {}, REQUEST_ID)
    assert len(sent) == 1


async def test_delete_dynamic_device_raises_on_transport_error():
    import httpx

    client = AsyncMock()
    client.delete = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
    with pytest.raises(TransientUpstreamError):
        await _delete_dynamic_device(client, DEVICE_ID)


# --- teardown matrix --------------------------------------------------------


async def _seed_active(instance_ref="vm-100", device_id=DEVICE_ID):
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        if instance_ref is not None:
            await set_instance_ref(db, REQUEST_ID, instance_ref)
        if instance_ref is not None and device_id is not None:
            await mark_active(db, REQUEST_ID, device_id, instance_ref)


def _teardown_patches(execute, *, delete=None):
    patches = [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/recipe")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
    ]
    if delete is not None:
        patches.append(patch("app.services.nats_consumer._delete_dynamic_device", new=delete))
    return patches


async def test_teardown_happy_path_destroys_and_marks_destroyed():
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=client)
        )

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    # destroy_instance received the instance_ref via method_kwargs.
    destroy_call = next(c for c in calls if c[0] == "destroy_instance")
    assert destroy_call[1] == {"instance_ref": "vm-100"}
    delete.assert_awaited_once()
    rows = await _rows()
    assert rows[0].status == "DESTROYED"


async def test_teardown_driver_failure_leaves_active_and_acks():
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_DRIVER_FAIL})
    delete = AsyncMock(return_value=True)
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        # Must NOT raise (ACK); the row stays ACTIVE as may-still-exist.
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=client)
        )

    delete.assert_not_awaited()
    rows = await _rows()
    assert rows[0].status == "ACTIVE"


async def test_teardown_transient_delete_raises():
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(side_effect=TransientUpstreamError("delete 503"))
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError):
            await _execute_dynamic_teardown(
                RES_ID, USER_ID, _db_session_factory(), _upstream(client=client)
            )

    rows = await _rows()
    assert rows[0].status == "ACTIVE"


async def test_teardown_creating_without_instance_ref_runs_keyed_destroy():
    """Issue #937 (replaces the old "no instance_ref means nothing to destroy"
    test, which retired the row with no driver call): a CREATING row with no
    instance_ref may have a real instance behind it, so teardown drives
    destroy_instance with instance_ref=None and HERD_request_id in the
    context, and the row becomes DESTROYED only because that destroy reported
    success."""
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=client)
        )

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    destroy_call = next(c for c in calls if c[0] == "destroy_instance")
    assert destroy_call[1] == {"instance_ref": None}
    assert destroy_call[2]["HERD_request_id"] == REQUEST_ID
    # No device was ever materialized, so there is nothing to delete.
    delete.assert_not_awaited()
    rows = await _rows()
    assert rows[0].status == "DESTROYED"
    # The run row records the keyed call shape, which is what an operator (and
    # the live integration test) reads to tell a keyed destroy apart.
    destroy_runs = [r for r in await _runs() if r.action == "destroy_instance"]
    assert destroy_runs[0].input_params["method_kwargs"] == {"instance_ref": None}


async def test_teardown_destroyed_row_is_noop():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_destroyed(db, REQUEST_ID, instance_ref=None, device_id=None)
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=client)
        )
    assert calls == []


async def test_teardown_updated_only_removed_devices():
    """reservation.updated teardown destroys only rows whose device was removed."""
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    client = AsyncMock()
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        # Removed set does NOT include this instance's device: it is left alone.
        await _execute_dynamic_teardown(
            RES_ID,
            USER_ID,
            _db_session_factory(),
            _upstream(client=client),
            removed_device_ids=[str(uuid.uuid4())],
        )
    assert calls == []
    rows = await _rows()
    assert rows[0].status == "ACTIVE"

    # Now with the instance's device in the removed set: it is torn down.
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID,
            USER_ID,
            _db_session_factory(),
            _upstream(client=client),
            removed_device_ids=[DEVICE_ID],
        )
    rows = await _rows()
    assert rows[0].status == "DESTROYED"


# --- secret isolation via password_keys -------------------------------------

_ENV_DUMP_RECIPE = """
import os

class Driver:
    def __init__(self, context):
        self.context = context

    def create_instance(self):
        return {
            "env_has_secret": "HERD_SECRET_PASSWORD" in os.environ,
            "context_secret": self.context.get("HERD_secret_password", "MISSING"),
        }
"""


def test_recipe_context_secret_keys_excluded_from_child_env(tmp_path):
    """Secret values reach the recipe via the context file, never the env."""
    from app.services.driver_sandbox import execute_driver_method

    dest = tmp_path / "recipe"
    for name, content in {"driver.py": _ENV_DUMP_RECIPE}.items():
        (dest).mkdir(parents=True, exist_ok=True)
        (dest / name).write_text(content)

    context, secret_keys = _build_recipe_context(
        TEMPLATE_DATA, HYPERVISOR_DATA, SECRET_DATA, REQUEST_ID, RES_ID, USER_ID
    )
    # Both secret values are present in context and flagged as password keys.
    assert context["HERD_secret_password"] == "hunter2"
    assert secret_keys == {"HERD_secret_username", "HERD_secret_password"}

    result = execute_driver_method(
        str(dest), "create_instance", context, timeout=10, password_keys=secret_keys
    )
    assert result["success"] is True
    assert result["output"]["env_has_secret"] is False
    assert result["output"]["context_secret"] == "hunter2"


def test_build_recipe_context_carries_hypervisor_and_ids():
    context, _ = _build_recipe_context(
        TEMPLATE_DATA, HYPERVISOR_DATA, SECRET_DATA, REQUEST_ID, RES_ID, USER_ID
    )
    assert context["HERD_hypervisor_endpoint"] == "https://pve.example:8006"
    assert context["HERD_hypervisor_type"] == "proxmox"
    assert context["HERD_request_id"] == REQUEST_ID
    assert context["HERD_reservation_id"] == RES_ID
    assert context["HERD_user_id"] == USER_ID
    # Template field default lands as a HERD_ key.
    assert context["HERD_image"] == "debian12"


def test_build_recipe_context_skips_field_with_no_key():
    """A malformed section field with no `key` contributes no HERD_ context entry
    (defensively skipped) rather than raising or producing a HERD_None key."""
    template = {
        **TEMPLATE_DATA,
        "sections": [
            {
                "name": "Instance",
                "fields": [
                    {"key": "image", "type": "string", "default": "debian12"},
                    {"type": "string", "default": "orphan-value"},
                ],
            }
        ],
    }
    context, _ = _build_recipe_context(
        template, HYPERVISOR_DATA, SECRET_DATA, REQUEST_ID, RES_ID, USER_ID
    )
    assert context["HERD_image"] == "debian12"
    assert "HERD_None" not in context
    assert "orphan-value" not in context.values()


# --- callback retry-then-log ------------------------------------------------


async def test_callback_retries_then_succeeds():
    attempts = {"n": 0}

    async def _flaky(client, reservation_id, *, succeeded, device_ids, error):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("callback 503")

    with patch("app.services.nats_consumer._post_provision_result", new=_flaky):
        await _post_provision_result_best_effort(
            RES_ID, succeeded=True, device_ids=[DEVICE_ID], error=None
        )
    assert attempts["n"] == 3


async def test_callback_persistent_failure_is_swallowed():
    async def _always_fail(client, reservation_id, *, succeeded, device_ids, error):
        raise RuntimeError("callback down")

    with patch("app.services.nats_consumer._post_provision_result", new=_always_fail):
        # Must not raise: the timeout backstop covers a lost callback.
        await _post_provision_result_best_effort(
            RES_ID, succeeded=True, device_ids=[DEVICE_ID], error=None
        )


# --- _maybe_post_provision_failure: best-effort DLQ failure callback --------


async def test_maybe_post_provision_failure_ignores_other_events():
    """Only reservation.provision_requested gets the failure callback; any other
    event type is a silent no-op (no callback attempt at all)."""
    called = {"n": 0}

    async def _spy(client, reservation_id, *, succeeded, device_ids, error):
        called["n"] += 1

    with patch("app.services.nats_consumer._post_provision_result", new=_spy):
        await _maybe_post_provision_failure(
            {"event": "reservation.wiring_changed", "reservation_id": RES_ID}, "boom"
        )
    assert called["n"] == 0


async def test_maybe_post_provision_failure_ignores_missing_reservation_id():
    called = {"n": 0}

    async def _spy(client, reservation_id, *, succeeded, device_ids, error):
        called["n"] += 1

    with patch("app.services.nats_consumer._post_provision_result", new=_spy):
        await _maybe_post_provision_failure({"event": "reservation.provision_requested"}, "boom")
    assert called["n"] == 0


async def test_maybe_post_provision_failure_posts_failed_callback():
    seen = {}

    async def _spy(client, reservation_id, *, succeeded, device_ids, error):
        seen["reservation_id"] = reservation_id
        seen["succeeded"] = succeeded
        seen["device_ids"] = device_ids
        seen["error"] = error

    with patch("app.services.nats_consumer._post_provision_result", new=_spy):
        await _maybe_post_provision_failure(
            {"event": "reservation.provision_requested", "reservation_id": RES_ID},
            "DLQ exhausted",
        )

    assert seen == {
        "reservation_id": RES_ID,
        "succeeded": False,
        "device_ids": [],
        "error": "DLQ exhausted",
    }


async def test_maybe_post_provision_failure_swallows_callback_error():
    async def _always_fail(client, reservation_id, *, succeeded, device_ids, error):
        raise RuntimeError("reservations unreachable")

    with patch("app.services.nats_consumer._post_provision_result", new=_always_fail):
        # Must not raise: this is a best-effort callback on an already-DLQ'd event.
        await _maybe_post_provision_failure(
            {"event": "reservation.provision_requested", "reservation_id": RES_ID}, "boom"
        )


# --- driver_result_failed vs _recipe_reported_success missing-key divergence ---
#
# The two helpers deliberately disagree on a missing output "success" key:
# driver_result_failed treats it as a bare-data return and stays SUCCESS, while
# _recipe_reported_success layers a stricter missing-key-is-failure rule on top
# (nats_consumer.py, _recipe_reported_success docstring). Each pair below drives
# both helpers on the SAME input so the opposite defaults are pinned together.


def test_bare_data_output_diverges_on_missing_success_key():
    result = {
        "success": True,
        "output": {"instance_ref": "vm-9"},
        "error": None,
        "duration_ms": 1,
    }
    assert driver_result_failed(result) == (False, None)
    assert _recipe_reported_success(result) is False


def test_output_none_diverges_on_missing_success_key():
    result = {"success": True, "output": None, "error": None, "duration_ms": 1}
    assert driver_result_failed(result) == (False, None)
    assert _recipe_reported_success(result) is False


def test_explicit_output_failure_agrees_on_both_helpers():
    result = {
        "success": True,
        "output": {"success": False, "error": "hypervisor rejected"},
        "error": None,
        "duration_ms": 1,
    }
    assert driver_result_failed(result) == (True, "hypervisor rejected")
    assert _recipe_reported_success(result) is False


def test_explicit_output_success_agrees_on_both_helpers():
    result = {
        "success": True,
        "output": {"success": True, "instance_ref": "vm-9"},
        "error": None,
        "duration_ms": 1,
    }
    assert driver_result_failed(result) == (False, None)
    assert _recipe_reported_success(result) is True


def test_transport_failure_agrees_on_both_helpers():
    """A sandbox-level failure (transport flag False) fails both helpers alike."""
    result = {"success": False, "output": None, "error": "driver crashed", "duration_ms": 1}
    assert driver_result_failed(result) == (True, "driver crashed")
    assert _recipe_reported_success(result) is False


# --- _fetch_hypervisor / _fetch_secret_value: the fetch helpers themselves ----
#
# Both are mocked out wholesale everywhere else in this file; these exercise their
# own status-code handling directly (mirrors the _StubClient pattern used for
# _fetch_fork_intended_wires in test_nats_consumer_wiring_changed.py).


class _StubResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self, **_kwargs):
        return self._payload


class _StubClient:
    def __init__(self, status_code, payload=None):
        self._response = _StubResponse(status_code, payload)

    async def get(self, url, **kwargs):
        return self._response


@pytest.mark.asyncio
async def test_fetch_hypervisor_200_returns_record():
    from app.services.wiring.upstream import _fetch_hypervisor

    payload = {"id": "hv-1", "secret_id": "sec-1"}
    result = await _fetch_hypervisor("hv-1", _StubClient(200, payload))
    assert result == payload


@pytest.mark.asyncio
async def test_fetch_hypervisor_404_returns_none():
    """A genuine 404 is a permanent config error to the caller, not a retryable one."""
    from app.services.wiring.upstream import _fetch_hypervisor

    assert await _fetch_hypervisor("hv-gone", _StubClient(404)) is None


@pytest.mark.asyncio
async def test_fetch_hypervisor_5xx_raises_transient():
    from app.services.wiring.upstream import TransientUpstreamError, _fetch_hypervisor

    with pytest.raises(TransientUpstreamError):
        await _fetch_hypervisor("hv-1", _StubClient(503))


@pytest.mark.asyncio
async def test_fetch_secret_value_200_returns_data_mapping():
    from app.services.wiring.upstream import _fetch_secret_value

    payload = {"data": {"username": "admin", "password": "hunter2"}}
    result = await _fetch_secret_value("sec-1", _StubClient(200, payload))
    assert result == {"username": "admin", "password": "hunter2"}


@pytest.mark.asyncio
async def test_fetch_secret_value_200_non_dict_body_raises_transient():
    """A 200 whose body is not an object is transient, never an empty data mapping
    (DYN-CREATE-10, issue #2032)."""
    from app.services.wiring.upstream import _fetch_secret_value

    with pytest.raises(TransientUpstreamError):
        await _fetch_secret_value("sec-1", _StubClient(200, ["not", "a", "dict"]))


@pytest.mark.asyncio
async def test_fetch_secret_value_404_returns_none():
    from app.services.wiring.upstream import _fetch_secret_value

    assert await _fetch_secret_value("sec-gone", _StubClient(404)) is None


@pytest.mark.asyncio
async def test_fetch_secret_value_5xx_raises_transient():
    from app.services.wiring.upstream import TransientUpstreamError, _fetch_secret_value

    with pytest.raises(TransientUpstreamError):
        await _fetch_secret_value("sec-1", _StubClient(500))


# --- forward-only ledger (issue #896) ----------------------------------------
#
# Invariant: a dynamic-instance ledger row moves only CREATING to ACTIVE to
# DESTROYED and never leaves DESTROYED; a hypervisor instance exists only while
# its row is CREATING or ACTIVE.


def _actions(caplog):
    return [
        rec.action
        for rec in caplog.records
        if getattr(rec, "action", None) and str(rec.action).startswith("dynamic_")
    ]


async def _seed_status(status):
    """Seed the ledger row for REQUEST_ID in the named scenario state."""
    if status == "absent":
        return
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    if status == "CREATING":
        return
    async with TestSessionLocal() as db:
        if status == "ACTIVE with device":
            await set_instance_ref(db, REQUEST_ID, "vm-100")
            await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-100")
        elif status == "ACTIVE without device":
            row = await get_by_request_id(db, REQUEST_ID)
            row.status = "ACTIVE"
            await db.commit()
        elif status == "DESTROYED":
            await mark_destroyed(db, REQUEST_ID, instance_ref=None, device_id=None)


@pytest.mark.parametrize(
    "seed, expected_calls, expected_status, expected_device, expected_actions, expect_callback",
    [
        ("absent", ["login", "create_instance", "logout"], "ACTIVE", DEVICE_ID, [], True),
        ("CREATING", ["login", "create_instance", "logout"], "ACTIVE", DEVICE_ID, [], True),
        ("ACTIVE with device", [], "ACTIVE", DEVICE_ID, [], True),
        (
            "ACTIVE without device",
            ["login", "create_instance", "logout"],
            "ACTIVE",
            DEVICE_ID,
            [],
            True,
        ),
        (
            "DESTROYED",
            [],
            "DESTROYED",
            None,
            ["dynamic_instance_resurrection_refused"],
            False,
        ),
    ],
    # The ids are the seeded ledger states, so a test id is the same on every collection:
    # DEVICE_ID above is drawn at import and would otherwise land in the id (issue #1555).
    ids=["absent", "CREATING", "ACTIVE with device", "ACTIVE without device", "DESTROYED"],
)
async def test_provision_over_every_ledger_state(
    seed,
    expected_calls,
    expected_status,
    expected_device,
    expected_actions,
    expect_callback,
    caplog,
):
    await _seed_status(seed)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    callback = AsyncMock()
    patches = _create_patches(execute)
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    assert [c[0] for c in calls] == expected_calls
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == expected_status
    assert (str(rows[0].device_id) if rows[0].device_id else None) == expected_device
    actions = _actions(caplog)
    if expected_actions:
        assert actions == expected_actions + ["dynamic_provision_abandoned"]
    else:
        assert actions == []
    assert (callback.await_count == 1) is expect_callback


@pytest.mark.parametrize("seed", ["absent", "CREATING"])
async def test_disabled_hypervisor_is_refused_and_the_row_stays_creating(seed, caplog):
    """Issue #1033: the second line behind the booking's check. A hypervisor an
    admin disabled after the booking creates nothing: no recipe call, no device,
    no success callback; the row stays CREATING and the event is abandoned with
    the fixed action, like the resurrection refusal."""
    await _seed_status(seed)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    callback = AsyncMock()
    create_device = AsyncMock(return_value={"id": DEVICE_ID})
    patches = _create_patches(execute)
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    patches.append(patch("app.services.nats_consumer._create_dynamic_device", new=create_device))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(),
            _db_session_factory(),
            dedupe_key="s:1",
            reader=_upstream(hypervisor={**HYPERVISOR_DATA, "enabled": False}),
        )

    assert calls == []
    assert create_device.await_count == 0
    assert callback.await_count == 0
    rows = await _rows()
    assert [(r.status, r.device_id, r.instance_ref) for r in rows] == [("CREATING", None, None)]
    assert _actions(caplog) == [
        "dynamic_instance_hypervisor_disabled",
        "dynamic_provision_abandoned",
    ]
    (rec,) = [r for r in caplog.records if getattr(r, "action", None) == _DISABLED]
    assert (rec.request_id, rec.reservation_id, rec.hypervisor_id) == (
        REQUEST_ID,
        RES_ID,
        HYPERVISOR_ID,
    )


_DISABLED = "dynamic_instance_hypervisor_disabled"


async def test_disabled_hypervisor_does_not_undo_an_instance_already_active(caplog):
    """A redelivery for a request whose instance already exists still reports it:
    the refusal guards creation only, never a finished create."""
    await _seed_status("ACTIVE with device")
    calls, execute = _recipe_execute({})
    callback = AsyncMock()
    patches = _create_patches(execute)
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(),
            _db_session_factory(),
            dedupe_key="s:1",
            reader=_upstream(hypervisor={**HYPERVISOR_DATA, "enabled": False}),
        )
    assert calls == []
    assert callback.await_count == 1
    assert _DISABLED not in _actions(caplog)


async def test_ledger_cas_refuses_destroyed_row():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_destroyed(db, REQUEST_ID, instance_ref=None, device_id=None)
    async with TestSessionLocal() as db:
        assert await set_instance_ref(db, REQUEST_ID, "vm-1") is False
        assert await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-1") is False
    row = (await _rows())[0]
    assert row.status == "DESTROYED"
    assert row.instance_ref is None
    assert row.device_id is None


async def test_ledger_cas_wins_on_creating_row():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        assert await set_instance_ref(db, REQUEST_ID, "vm-1") is True
        assert await mark_active(db, REQUEST_ID, DEVICE_ID, "vm-1") is True
    row = (await _rows())[0]
    assert (row.status, row.instance_ref, str(row.device_id)) == ("ACTIVE", "vm-1", DEVICE_ID)


async def test_teardown_between_create_and_instance_ref_destroys_created_instance(caplog):
    """Teardown retires the CREATING row (no instance_ref yet) while
    create_instance is in flight: the set_instance_ref CAS loses, the instance
    just created is destroyed again, and no device is ever created."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK, "destroy_instance": DESTROY_OK})
    create_dev = AsyncMock(return_value={"id": DEVICE_ID})
    callback = AsyncMock()
    real_set_ref = dynamic_instance_service_module.set_instance_ref

    async def _teardown_first(db, request_id, instance_ref):
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )
        return await real_set_ref(db, request_id, instance_ref)

    patches = _create_patches(execute)
    patches[-1] = patch("app.services.nats_consumer._create_dynamic_device", new=create_dev)
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    patches.append(
        patch.object(dynamic_instance_service_module, "set_instance_ref", new=_teardown_first)
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    # Teardown's keyed destroy (no instance_ref yet, issue #937), then the
    # compensating destroy with the instance_ref create just returned.
    destroys = [c for c in calls if c[0] == "destroy_instance"]
    assert [c[1] for c in destroys] == [{"instance_ref": None}, {"instance_ref": "vm-100"}]
    create_dev.assert_not_awaited()
    callback.assert_not_awaited()
    assert (await _rows())[0].status == "DESTROYED"
    assert _actions(caplog) == [
        "dynamic_instance_compensated",
        "dynamic_instance_create_lost_to_teardown",
        "dynamic_provision_abandoned",
    ]


async def test_teardown_between_instance_ref_and_active_flip_leaves_no_orphan(caplog):
    """Teardown destroys the instance after set_instance_ref but before
    mark_active: the ACTIVE flip loses, the device just created is deleted, the
    instance is destroyed through the driver with its instance_ref, and the row
    stays DESTROYED."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK, "destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    callback = AsyncMock()

    async def _create_device_then_teardown(client, *args, **kwargs):
        # Stands in for the window in which the other replica's teardown runs.
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )
        return {"id": DEVICE_ID}

    patches = _create_patches(execute)
    patches[-1] = patch(
        "app.services.nats_consumer._create_dynamic_device",
        new=_create_device_then_teardown,
    )
    patches.append(patch("app.services.nats_consumer._delete_dynamic_device", new=delete))
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    # One destroy from teardown, one compensating destroy; both with vm-100.
    destroys = [c[1] for c in calls if c[0] == "destroy_instance"]
    assert destroys == [{"instance_ref": "vm-100"}, {"instance_ref": "vm-100"}]
    delete.assert_awaited_once()
    assert delete.await_args.args[1] == DEVICE_ID
    callback.assert_not_awaited()
    row = (await _rows())[0]
    assert row.status == "DESTROYED"
    assert row.device_id is None
    assert _actions(caplog) == [
        "dynamic_instance_compensated",
        "dynamic_instance_create_lost_to_teardown",
        "dynamic_provision_abandoned",
    ]


async def test_failed_compensating_destroy_is_logged_not_raised(caplog):
    calls, execute = _recipe_execute(
        {"create_instance": CREATE_OK, "destroy_instance": DESTROY_DRIVER_FAIL}
    )
    real_set_ref = dynamic_instance_service_module.set_instance_ref

    async def _retire_row_first(db, request_id, instance_ref):
        await mark_destroyed(db, request_id, instance_ref=None, device_id=None)
        return await real_set_ref(db, request_id, instance_ref)

    patches = _create_patches(execute)
    patches.append(
        patch.object(dynamic_instance_service_module, "set_instance_ref", new=_retire_row_first)
    )
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    assert _actions(caplog) == [
        "dynamic_instance_compensation_failed",
        "dynamic_instance_create_lost_to_teardown",
        "dynamic_provision_abandoned",
    ]
    assert (await _rows())[0].status == "DESTROYED"


# --- keyed destroy (issue #937) -----------------------------------------------
#
# Invariant: a ledger row becomes DESTROYED only after the driver destroyed the
# instance or confirmed that none exists for its HERD_request_id. A row whose
# create outcome is unknown (no instance_ref, whatever its status) gets a keyed
# destroy, never a silent retirement.


def _formatted(caplog, action):
    """The JSONFormatter rendering of every record carrying `action`.

    Pinned through the real formatter (CLAUDE.md, LOG EXTRAS), not caplog text,
    so the test sees exactly the keys an operator's log search sees.
    """
    from herd_common.logging import JSONFormatter

    formatter = JSONFormatter("execution")
    return [
        json.loads(formatter.format(rec))
        for rec in caplog.records
        if getattr(rec, "action", None) == action
    ]


async def _seed_creating():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)


async def test_keyed_destroy_driver_failure_leaves_row_creating_and_logs(caplog):
    """A keyed destroy that returns a driver-result failure: the row stays
    CREATING (not DESTROYED), teardown does not raise (the message ACKs), and
    the pinned operator action carries the request and reservation ids but no
    driver text."""
    await _seed_creating()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_DRIVER_FAIL})
    delete = AsyncMock(return_value=True)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[1] for c in calls if c[0] == "destroy_instance"] == [{"instance_ref": None}]
    delete.assert_not_awaited()
    rows = await _rows()
    assert rows[0].status == "CREATING"
    assert rows[0].instance_ref is None

    [record] = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    assert record["level"] == "ERROR"
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID
    assert record["ledger_status"] == "CREATING"
    assert record["reason"] == "destroy_failed"
    # The driver's own error text never reaches the log extras.
    assert "still running" not in json.dumps(record)


async def test_keyed_destroy_on_active_row_without_ref_destroys_and_deletes_device():
    """Variant 2 as already-stored data: an ACTIVE row with a device and a NULL
    instance_ref (written before issue #937 made a ref-less create a failure).
    The no-ref branch keys on the missing ref, not on CREATING, so teardown
    runs the keyed destroy, then deletes the device, then retires the row."""
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_active(db, REQUEST_ID, DEVICE_ID, None)
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    with ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[1] for c in calls if c[0] == "destroy_instance"] == [{"instance_ref": None}]
    delete.assert_awaited_once()
    assert delete.await_args.args[1] == DEVICE_ID
    assert (await _rows())[0].status == "DESTROYED"


@pytest.mark.parametrize(
    "seed_patch, reason",
    [
        # (a patch, or None; the template the read answers)
        ((None, None), "recipe_config_missing"),
        (
            (
                patch(
                    "app.services.driver_loader.load_driver",
                    new=AsyncMock(side_effect=DriverPackageError("broken")),
                ),
                TEMPLATE_DATA,
            ),
            "recipe_load_failed",
        ),
    ],
)
async def test_keyed_destroy_that_cannot_run_leaves_row_creating(seed_patch, reason, caplog):
    """A no-ref row whose recipe cannot even be driven (config gone, package
    will not load) used to be retired as "nothing to destroy"; it now stays
    CREATING with the pinned action and the fixed reason word."""
    await _seed_creating()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    seed_patch, template = seed_patch
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute):
            stack.enter_context(p)
        if seed_patch is not None:
            stack.enter_context(seed_patch)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(template=template, client=AsyncMock())
        )

    assert calls == []
    assert (await _rows())[0].status == "CREATING"
    [record] = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    assert record["reason"] == reason


async def test_keyed_destroy_login_failure_leaves_row_creating(caplog):
    await _seed_creating()
    login_fail = {"success": False, "output": None, "error": "denied", "duration_ms": 1}
    calls, execute = _recipe_execute({"login": login_fail})
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[0] for c in calls] == ["login"]
    assert (await _rows())[0].status == "CREATING"
    [record] = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    assert record["reason"] == "login_failed"


async def test_by_ref_destroy_failure_does_not_emit_the_keyed_action(caplog):
    """The pinned action is specific to the keyed case; the existing by-ref
    failure path keeps its own log line."""
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_DRIVER_FAIL})
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=AsyncMock(return_value=True)):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert (await _rows())[0].status == "ACTIVE"
    assert _formatted(caplog, "dynamic_instance_keyed_destroy_failed") == []


# --- create that succeeds without an instance_ref (variant 2) -----------------


@pytest.mark.parametrize("bad_ref", [None, "", "   ", 4711, "vm-\x00-1", "\x00"])
async def test_create_success_without_instance_ref_is_a_failed_create(bad_ref, caplog):
    """A create_instance that reports success with a missing, empty, or
    non-string instance_ref, or one holding a NUL character that the ledger's text
    column cannot store, never reaches set_instance_ref or mark_active: the
    create raises a PermanentEventError (a recipe defect, not a transient), the
    row stays CREATING with no ref, no device is created, and no success
    callback is posted."""
    output = {"success": True, "field_data": {"mgmt_ip": "10.0.0.9"}}
    if bad_ref is not None:
        output["instance_ref"] = bad_ref
    create_no_ref = {"success": True, "output": output, "error": None, "duration_ms": 5}
    calls, execute = _recipe_execute({"create_instance": create_no_ref})
    create_dev = AsyncMock(return_value={"id": DEVICE_ID})
    callback = AsyncMock()
    set_ref = AsyncMock(return_value=True)
    activate = AsyncMock(return_value=True)
    patches = _create_patches(execute)
    patches[-1] = patch("app.services.nats_consumer._create_dynamic_device", new=create_dev)
    patches += [
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback),
        patch.object(dynamic_instance_service_module, "set_instance_ref", new=set_ref),
        patch.object(dynamic_instance_service_module, "mark_active", new=activate),
    ]
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(PermanentEventError, match="no instance_ref"):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    set_ref.assert_not_awaited()
    activate.assert_not_awaited()
    create_dev.assert_not_awaited()
    callback.assert_not_awaited()
    row = (await _rows())[0]
    assert (row.status, row.instance_ref, row.device_id) == ("CREATING", None, None)
    [record] = _formatted(caplog, "dynamic_instance_create_missing_ref")
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID


# --- compensation with no instance_ref (_destroy_orphaned_instance) -----------


async def _compensate(execute, instance_ref):
    from app.services.nats_consumer import _destroy_orphaned_instance

    with patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute):
        async with TestSessionLocal() as db:
            await _destroy_orphaned_instance(
                db,
                uuid.UUID(HYPERVISOR_ID),
                TEMPLATE_DATA,
                uuid.UUID(USER_ID),
                {},
                uuid.UUID(RES_ID),
                "/tmp/recipe",
                {"HERD_request_id": REQUEST_ID},
                set(),
                REQUEST_ID,
                instance_ref,
            )


@pytest.mark.parametrize("instance_ref", [None, ""])
async def test_compensation_without_instance_ref_runs_keyed_destroy(instance_ref, caplog):
    """The #896 compensation's no-ref branch used to log and give up; it now
    issues the keyed destroy like teardown does."""
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    with caplog.at_level("INFO"):
        await _compensate(execute, instance_ref)

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    destroy_call = next(c for c in calls if c[0] == "destroy_instance")
    assert destroy_call[1] == {"instance_ref": None}
    assert destroy_call[2]["HERD_request_id"] == REQUEST_ID
    assert _actions(caplog) == ["dynamic_instance_compensated"]


async def test_compensation_keyed_destroy_failure_is_logged_not_raised(caplog):
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_DRIVER_FAIL})
    with caplog.at_level("INFO"):
        await _compensate(execute, None)

    assert [c[1] for c in calls if c[0] == "destroy_instance"] == [{"instance_ref": None}]
    assert _actions(caplog) == ["dynamic_instance_compensation_failed"]


# --- stateful driver double, real sandbox (variants 1 and 2) ------------------
#
# The checked-in mock hypervisor is stateless, so it acknowledges any destroy
# and cannot show that an instance was really found and removed. This double
# keeps its "hypervisor" in a JSON file named by a template field default, runs
# as a real subprocess through the sandbox, and derives the instance name from
# HERD_request_id in create and in the keyed destroy, as the contract requires.

_STATEFUL_RECIPE = """
import json
from pathlib import Path


class Driver:
    def __init__(self, context):
        self.context = context
        self.state = Path(context["HERD_state_file"])
        self.mode = context.get("HERD_double_mode") or ""

    def _load(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def _save(self, vms):
        self.state.write_text(json.dumps(vms))

    def _name(self):
        return "vm-" + self.context["HERD_request_id"]

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}

    def create_instance(self, **_):
        vms = self._load()
        vms[self._name()] = "id-" + self._name()
        self._save(vms)
        if self.mode == "fail_after_create":
            return {"success": False, "error": "power-on failed after the VM was created"}
        if self.mode == "no_ref":
            return {"success": True, "field_data": {}}
        return {"success": True, "instance_ref": vms[self._name()], "field_data": {}}

    def destroy_instance(self, instance_ref=None, **_):
        vms = self._load()
        if self.mode == "legacy":
            # A recipe written to the pre-#937 contract: it assumes a ref.
            name = instance_ref.removeprefix("id-")
        elif instance_ref is None:
            name = self._name()
        else:
            name = instance_ref.removeprefix("id-")
        vms.pop(name, None)
        self._save(vms)
        return {"success": True}
"""


def _stateful_template(state_file, mode):
    return {
        **TEMPLATE_DATA,
        "sections": [
            {
                "name": "Double",
                "fields": [
                    {"key": "state_file", "type": "string", "default": str(state_file)},
                    {"key": "double_mode", "type": "string", "default": mode},
                ],
            }
        ],
    }


def _stateful_patches(recipe_dir, *, delete=None):
    """Every external seam except the sandbox, which runs the double for real, and the
    upstream reads, which come from the reader the test passes."""
    return [
        patch(
            "app.services.driver_loader.load_driver", new=AsyncMock(return_value=str(recipe_dir))
        ),
        patch(
            "app.services.nats_consumer._create_dynamic_device",
            new=AsyncMock(return_value={"id": DEVICE_ID}),
        ),
        patch(
            "app.services.nats_consumer._delete_dynamic_device",
            new=delete or AsyncMock(return_value=True),
        ),
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=AsyncMock()),
    ]


def _write_double(tmp_path):
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    (recipe_dir / "driver.py").write_text(_STATEFUL_RECIPE)
    return recipe_dir, tmp_path / "hypervisor.json"


def _hypervisor_vms(state_file):
    return json.loads(state_file.read_text()) if state_file.exists() else {}


@pytest.mark.parametrize("mode", ["fail_after_create", "no_ref"])
async def test_create_side_effect_then_failure_is_destroyed_by_teardown(tmp_path, mode):
    """Variant 1 (create fails after the VM exists) and variant 2 (create
    succeeds but returns no instance_ref), end to end through the real sandbox:
    the create NAKs with the row CREATING and no ref, the reservation goes
    terminal, and teardown's keyed destroy removes the VM the double really
    holds. Under the pre-#937 code the VM survived and the row was DESTROYED."""
    recipe_dir, state_file = _write_double(tmp_path)
    template = _stateful_template(state_file, mode)

    with ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        with pytest.raises(RuntimeError):
            await _handle_provision_requested(
                _event(),
                _db_session_factory(),
                dedupe_key="s:1",
                reader=_upstream(template=template),
            )
        # The side effect is real: the hypervisor holds the instance.
        assert _hypervisor_vms(state_file) == {f"vm-{REQUEST_ID}": f"id-vm-{REQUEST_ID}"}
        row = (await _rows())[0]
        assert (row.status, row.instance_ref) == ("CREATING", None)

        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(template=template, client=AsyncMock())
        )

    assert _hypervisor_vms(state_file) == {}
    assert (await _rows())[0].status == "DESTROYED"


async def test_legacy_recipe_keyed_destroy_raises_row_stays_creating(tmp_path, caplog):
    """A recipe written to the old contract raises when instance_ref is None.
    Policy: the row stays CREATING as a may-still-exist record (the VM really
    does still exist), teardown does not raise (ACK), the run row stores only
    the exception class, and the pinned action names the request."""
    recipe_dir, state_file = _write_double(tmp_path)
    template = _stateful_template(state_file, "legacy")
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    state_file.write_text(json.dumps({f"vm-{REQUEST_ID}": f"id-vm-{REQUEST_ID}"}))

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(template=template, client=AsyncMock())
        )

    assert _hypervisor_vms(state_file) == {f"vm-{REQUEST_ID}": f"id-vm-{REQUEST_ID}"}
    assert (await _rows())[0].status == "CREATING"
    destroy_run = next(r for r in await _runs() if r.action == "destroy_instance")
    assert destroy_run.error == "driver raised AttributeError"
    assert destroy_run.input_params["method_kwargs"] == {"instance_ref": None}
    [record] = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    assert record["request_id"] == REQUEST_ID
    assert record["reason"] == "destroy_failed"
    assert "removeprefix" not in json.dumps(record)


async def test_teardown_rerun_retries_a_failed_keyed_destroy(tmp_path):
    """A row left CREATING by a failed keyed destroy is still a teardown
    candidate, so a later teardown run (a redelivered or replayed terminal
    event, after the recipe was fixed) retries the keyed destroy and only then
    retires the row."""
    recipe_dir, state_file = _write_double(tmp_path)
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    state_file.write_text(json.dumps({f"vm-{REQUEST_ID}": f"id-vm-{REQUEST_ID}"}))

    with ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID,
            USER_ID,
            _db_session_factory(),
            _upstream(template=_stateful_template(state_file, "legacy"), client=AsyncMock()),
        )
    assert (await _rows())[0].status == "CREATING"

    with ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID,
            USER_ID,
            _db_session_factory(),
            _upstream(template=_stateful_template(state_file, ""), client=AsyncMock()),
        )
    assert _hypervisor_vms(state_file) == {}
    assert (await _rows())[0].status == "DESTROYED"


# --- no resurrection after a failed keyed destroy -------------------------------


@pytest.mark.parametrize("status", ["CANCELLED", "COMPLETED", "FAILED", "ACTIVE", "PENDING"])
async def test_provision_redelivery_after_reservation_left_pending_provision_creates_nothing(
    tmp_path, reservation_status, status, caplog
):
    """A failed keyed destroy leaves the row CREATING, which the #896
    DESTROYED refusal does not cover. A provision_requested that arrives after
    the reservation left PENDING_PROVISION (a NAK-backoff redelivery behind a
    cancel) is refused by the corroboration gate: ACK, no recipe call, row
    unchanged."""
    await _seed_creating()
    reservation_status["status"] = status
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=2)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "ack"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert calls == []
    row = (await _rows())[0]
    assert (row.status, row.instance_ref) == ("CREATING", None)
    [record] = _formatted(caplog, "nats_event_unverified")
    assert record["event"] == "reservation.provision_requested"
    assert record["reported_status"] == status


async def test_provision_requested_under_pending_provision_still_runs(reservation_status):
    """The gate's positive case: the status reservations stages the event under."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg,
            MagicMock(),
            partial(handle_reservation_event, reader=_upstream()),
            _db_session_factory(),
        )

    assert result == "ack"
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    assert (await _rows())[0].status == "ACTIVE"


async def test_create_success_without_instance_ref_dead_letters_on_first_delivery():
    """Decision on #937 review: a ref-less success is deterministic, so the
    message dead-letters on its FIRST delivery with the failed provision-result
    callback instead of NAKing through five more create_instance calls."""
    create_no_ref = {
        "success": True,
        "output": {"success": True, "field_data": {}},
        "error": None,
        "duration_ms": 5,
    }
    calls, execute = _recipe_execute({"create_instance": create_no_ref})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=1)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "dlq"
    msg.nak.assert_not_awaited()
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
    assert [c[0] for c in calls].count("create_instance") == 1
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is False
    assert posted.await_args.kwargs["error"] == "provisioning failed: RecipeResultRefused"
    assert (await _rows())[0].status == "CREATING"


# --- a field_data the device create cannot carry (issue #1835) ------------------


def _nested_arrays(depth: int) -> object:
    value: object = 1
    for _ in range(depth):
        value = [value]
    return value


# (id, field_data as the recipe returned it, the problem named). Each is built through
# the child's JSON answer and the parent's read below, as a real create's is.
_REFUSED_FIELD_DATA = [
    ("nan", {"load": float("nan")}, 'field_data["load"] is a number that is not finite'),
    ("infinity", {"load": float("inf")}, 'field_data["load"] is a number that is not finite'),
    (
        "negative-infinity-nested",
        {"m": [{"x": float("-inf")}]},
        'field_data["m"][0]["x"] is a number that is not finite',
    ),
    ("surrogate-value", {"name": "a\ud800b"}, 'field_data["name"] holds a surrogate'),
    ("surrogate-key", {"k\ud800": "v"}, 'the key field_data["k\\ud800"] holds a surrogate'),
    ("low-surrogate-value", {"name": "a\udcffb"}, 'field_data["name"] holds a surrogate'),
    ("low-surrogate-key", {"k\udcff": "v"}, 'the key field_data["k\\udcff"] holds a surrogate'),
    (
        "nested-past-the-bound",
        {"d": _nested_arrays(63), "ip": "10.0.0.9"},
        'field_data["d"]' + "[0]" * 7 + "..." + "[0]" * 8 + " is nested deeper than 63 levels",
    ),
    ("array", ["10.0.0.9"], "field_data is an array, not an object"),
    ("string", "10.0.0.9", "field_data is a string, not an object"),
]


def _create_returning(field_data) -> dict:
    output = {"success": True, "instance_ref": "vm-100", "field_data": field_data}
    return {
        "success": True,
        "output": json.loads(json.dumps(output, default=str)),
        "error": None,
        "duration_ms": 5,
    }


@pytest.mark.parametrize(
    ("field_data", "problem"),
    [case[1:] for case in _REFUSED_FIELD_DATA],
    ids=[case[0] for case in _REFUSED_FIELD_DATA],
)
async def test_create_field_data_that_cannot_be_sent_dead_letters_on_first_delivery(
    field_data, problem, caplog
):
    """DYN-CREATE-31: a create whose field_data cannot be sent is a failed create on its
    FIRST delivery (dead-lettered with the failure callback), not a NAK into four more
    rounds of recipe calls ending as `provisioning failed: ValueError`. create_instance
    runs once, nothing is sent to inventory (the real device create runs on a client
    that records every request), and the row stays CREATING with its ref, so teardown
    destroys the instance by ref. The log says whether a key or a value is wrong and what
    is wrong with it; the key path is in `field_data_problem`'s own text, and the value and
    its keys are in the create's run."""
    calls, execute = _recipe_execute({"create_instance": _create_returning(field_data)})
    client, sent = _inventory_client()
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    patches = _create_patches(execute)[:-1]  # the real _create_dynamic_device
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async with client:
            result = await process_reservation_message(
                msg,
                js,
                partial(handle_reservation_event, reader=_upstream(client=client)),
                _db_session_factory(),
            )

    assert result == "dlq"
    msg.nak.assert_not_awaited()
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    assert sent == []
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is False
    assert posted.await_args.kwargs["error"] == "provisioning failed: RecipeResultRefused"
    row = (await _rows())[0]
    assert (row.status, row.instance_ref, row.device_id) == ("CREATING", "vm-100", None)
    [record] = _formatted(caplog, "dynamic_instance_create_field_data_refused")
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID
    assert problem in str(field_data_problem(_create_returning(field_data)))
    assert problem.rsplit("] ", 1)[-1] in record["message"]
    assert "field_data[" not in record["message"]
    assert "10.0.0.9" not in record["message"]


@pytest.mark.parametrize(
    "field_data",
    [
        {"name": "a\x00b", "n": 2**63},
        {"d": _nested_arrays(62)},
        None,
        [],
        "",
        0,
        False,
    ],
    ids=[
        "nul-and-wide-integer",
        "nested-to-the-bound",
        "null",
        "empty-array",
        "empty-string",
        "zero",
        "false",
    ],
)
async def test_create_field_data_the_device_create_can_carry_is_sent(field_data):
    """The rule is never stricter than inventory: a NUL and an integer past 64 bits are
    sent as given, and a falsy field_data is sent as an empty object, as before."""
    calls, execute = _recipe_execute({"create_instance": _create_returning(field_data)})
    client, sent = _inventory_client((201, {"id": DEVICE_ID}))
    callback = AsyncMock()
    patches = _create_patches(execute)[:-1]
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async with client:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream(client=client)
            )

    [request] = sent
    assert json.loads(request.content)["field_data"] == (field_data or {})
    row = (await _rows())[0]
    assert (row.status, row.instance_ref) == ("ACTIVE", "vm-100")


async def test_a_create_that_breaks_both_rules_is_refused_for_its_missing_ref(caplog):
    """The order of the create rules (issue #1835 review): a create with no ref and a
    field_data that cannot be sent is refused for the missing ref (DYN-CREATE-19), as
    the validator reports it, never for its field_data; the row has no ref to record."""
    create = {
        "success": True,
        "output": json.loads(json.dumps({"success": True, "field_data": {"x": float("nan")}})),
        "error": None,
        "duration_ms": 5,
    }
    calls, execute = _recipe_execute({"create_instance": create})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "dlq"
    assert posted.await_args.kwargs["error"] == "provisioning failed: RecipeResultRefused"
    assert len(_formatted(caplog, "dynamic_instance_create_missing_ref")) == 1
    assert _formatted(caplog, "dynamic_instance_create_field_data_refused") == []
    row = (await _rows())[0]
    assert (row.status, row.instance_ref) == ("CREATING", None)


# --- provision_requested gate outage (issue #937 review) -------------------------


def _provision_msg(num_delivered):
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=num_delivered)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


async def test_reservations_5xx_on_the_provision_gate_naks(reservation_status):
    """The gate fails closed: a reservations 5xx is transient, so the message
    NAKs with a delay and no recipe step runs."""
    reservation_status["code"] = 503
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    assert calls == []
    assert await _rows() == []


async def test_reservations_outage_through_max_deliver_dead_letters_without_a_create(
    reservation_status,
):
    """An outage longer than the NAK schedule: the last delivery dead-letters
    and best-effort posts the failure callback (which, reservations being down,
    is lost; the provision timeout then fails the reservation). No create was
    ever attempted and no ledger row exists, so there is nothing to tear down."""
    reservation_status["code"] = 503
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock(side_effect=httpx.ConnectError("reservations down"))
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(nats_consumer.NATS_MAX_DELIVER)
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert result == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
    msg.ack.assert_awaited_once()
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["error"] == "provisioning failed: TransientUpstreamError"
    assert calls == []
    assert await _rows() == []


# --- DESTROYED compare-and-swap (issue #937 review) ------------------------------
#
# Teardown holds its row snapshot across minutes of recipe calls; mark_destroyed
# must win only while the row is live AND still holds what teardown destroyed.

OTHER_DEVICE_ID = str(uuid.uuid4())


async def _seed_row(status, instance_ref, device_id):
    async with TestSessionLocal() as db:
        row = await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        row.status = status
        row.instance_ref = instance_ref
        row.device_id = uuid.UUID(device_id) if device_id else None
        await db.commit()


@pytest.mark.parametrize(
    "stored, snapshot, wins",
    [
        (("CREATING", None, None), (None, None), True),
        (("ACTIVE", "vm-1", DEVICE_ID), ("vm-1", DEVICE_ID), True),
        (("ACTIVE", None, DEVICE_ID), (None, DEVICE_ID), True),
        # A create recorded a ref after the snapshot.
        (("CREATING", "vm-1", None), (None, None), False),
        # A create recorded a ref and a device and flipped ACTIVE.
        (("ACTIVE", "vm-1", DEVICE_ID), (None, None), False),
        # The ref changed under the snapshot.
        (("ACTIVE", "vm-2", DEVICE_ID), ("vm-1", DEVICE_ID), False),
        # A device appeared, or changed.
        (("ACTIVE", "vm-1", DEVICE_ID), ("vm-1", None), False),
        (("ACTIVE", "vm-1", OTHER_DEVICE_ID), ("vm-1", DEVICE_ID), False),
        # The snapshot holds a ref the row no longer has.
        (("CREATING", None, None), ("vm-1", None), False),
        # Already DESTROYED: never re-written.
        (("DESTROYED", None, None), (None, None), False),
    ],
)
async def test_mark_destroyed_cas_matches_status_ref_and_device(stored, snapshot, wins):
    await _seed_row(*stored)
    async with TestSessionLocal() as db:
        won = await mark_destroyed(db, REQUEST_ID, instance_ref=snapshot[0], device_id=snapshot[1])
    assert won is wins
    row = (await _rows())[0]
    assert row.status == ("DESTROYED" if wins else stored[0])
    assert row.instance_ref == stored[1]


async def test_teardown_loses_cas_to_a_landing_create_then_destroys_what_it_holds(tmp_path):
    """The review's two-replica interleaving with the stateful double: B tears
    down R (CREATING, no ref, no device); its keyed destroy truthfully finds no
    VM; before B retires R, A's create lands in full (VM created, ref recorded,
    device materialized, ACTIVE). B's CAS must lose, B re-reads R and destroys
    the VM by ref and the device, and only then is R DESTROYED."""
    recipe_dir, state_file = _write_double(tmp_path)
    template = _stateful_template(state_file, "")
    await _seed_creating()
    delete = AsyncMock(return_value=True)
    real_mark = dynamic_instance_service_module.mark_destroyed
    seen = {"landed": False}

    async def _create_lands_first(db, request_id, **snapshot):
        if not seen["landed"]:
            seen["landed"] = True
            # Replica A's create completes inside B's window.
            await _handle_provision_requested(
                _event(),
                _db_session_factory(),
                dedupe_key="a:1",
                reader=_upstream(template=template),
            )
            assert _hypervisor_vms(state_file) == {f"vm-{REQUEST_ID}": f"id-vm-{REQUEST_ID}"}
            assert (await _rows())[0].status == "ACTIVE"
        return await real_mark(db, request_id, **snapshot)

    with ExitStack() as stack:
        for p in _stateful_patches(recipe_dir, delete=delete):
            stack.enter_context(p)
        stack.enter_context(
            patch.object(dynamic_instance_service_module, "mark_destroyed", new=_create_lands_first)
        )
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(template=template, client=AsyncMock())
        )

    assert seen["landed"]
    assert _hypervisor_vms(state_file) == {}
    delete.assert_awaited_once()
    assert delete.await_args.args[1] == DEVICE_ID
    row = (await _rows())[0]
    assert row.status == "DESTROYED"
    # The first pass was keyed, the second destroyed by the ref the create
    # recorded (compared as a set: SQLite created_at can tie).
    destroys = {
        r.input_params["method_kwargs"]["instance_ref"]
        for r in await _runs()
        if r.action == "destroy_instance"
    }
    assert destroys == {None, f"id-vm-{REQUEST_ID}"}


async def test_teardown_that_keeps_losing_the_cas_leaves_the_row_live(caplog):
    """Bounded: if every pass loses the CAS the row is left live with the pinned
    contended action, never retired from a stale snapshot."""
    await _seed_creating()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    always_loses = AsyncMock(return_value=False)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=AsyncMock(return_value=True)):
            stack.enter_context(p)
        stack.enter_context(
            patch.object(dynamic_instance_service_module, "mark_destroyed", new=always_loses)
        )
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert always_loses.await_count == nats_consumer.DYNAMIC_TEARDOWN_MAX_ATTEMPTS
    assert [c[0] for c in calls].count("destroy_instance") == 3
    assert (await _rows())[0].status == "CREATING"
    [record] = _formatted(caplog, "dynamic_instance_teardown_contended")
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID
    assert record["attempts"] == 3


# --- failed create whose row teardown retired meanwhile (issue #937 review) -----


@pytest.mark.parametrize("mode", ["fail_after_create", "no_ref"])
async def test_failed_create_after_teardown_retired_the_row_is_compensated(tmp_path, mode, caplog):
    """B's keyed teardown runs while A is about to create: it finds no VM and
    retires R. A's create then makes the VM and fails (or returns no ref). A
    must not just raise into the resurrection refusal: it sees R DESTROYED and
    runs the keyed compensation, which removes the VM."""
    recipe_dir, state_file = _write_double(tmp_path)
    template = _stateful_template(state_file, mode)
    real_step = nats_consumer._run_recipe_step
    seen = {"teardown": False}

    async def _teardown_before_create(db, *args, **kwargs):
        if args[2] == "create_instance" and not seen["teardown"]:
            seen["teardown"] = True
            await _execute_dynamic_teardown(
                RES_ID,
                USER_ID,
                _db_session_factory(),
                _upstream(template=template, client=AsyncMock()),
            )
            assert (await _rows())[0].status == "DESTROYED"
            assert _hypervisor_vms(state_file) == {}
        return await real_step(db, *args, **kwargs)

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        stack.enter_context(
            patch("app.services.nats_consumer._run_recipe_step", new=_teardown_before_create)
        )
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="a:1", reader=_upstream(template=template)
        )

    assert seen["teardown"]
    assert _hypervisor_vms(state_file) == {}
    assert (await _rows())[0].status == "DESTROYED"
    assert _actions(caplog) == [
        "dynamic_instance_compensated",
        "dynamic_instance_create_lost_to_teardown",
        "dynamic_provision_abandoned",
    ]


# --- issue #1029: a transient recipe download failure during teardown NAKs ----


async def _seed_by_ref_active():
    await _seed_active()


@pytest.mark.parametrize(
    "seed, ledger_status",
    [(_seed_by_ref_active, "ACTIVE"), (_seed_creating, "CREATING")],
    ids=["by-ref", "keyed"],
)
async def test_teardown_recipe_download_failure_naks_then_redelivery_destroys(
    seed, ledger_status, caplog
):
    """load_driver's RuntimeError (the download step: a cache miss while
    inventory or package storage is unreachable) is transient. Teardown used
    to ACK it with the row left live and nothing ever retrying; it now raises
    TransientUpstreamError (the NAK path) with no recipe call and no row
    change, and the redelivered terminal event destroys the instance."""
    await seed()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    load = AsyncMock(
        side_effect=[RuntimeError("Failed to download driver x: ConnectError"), "/tmp/recipe"]
    )
    delete = AsyncMock(return_value=True)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        stack.enter_context(patch("app.services.driver_loader.load_driver", new=load))
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _execute_dynamic_teardown(
                RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
            )

        assert str(excinfo.value) == (
            f"recipe load failed for teardown of request {REQUEST_ID}: RuntimeError"
        )
        assert calls == []
        assert (await _rows())[0].status == ledger_status
        assert _formatted(caplog, "dynamic_instance_keyed_destroy_failed") == []

        # The redelivery: the package downloads this time and the destroy runs.
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    assert (await _rows())[0].status == "DESTROYED"


async def test_teardown_broken_package_still_acks_with_row_live(caplog):
    """The permanent half of the split stays as it was: a DriverPackageError
    can never load, so teardown ACKs, leaves the row live, and logs the keyed
    action with reason recipe_load_failed."""
    await _seed_creating()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "app.services.driver_loader.load_driver",
                new=AsyncMock(side_effect=DriverPackageError("broken")),
            )
        )
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert calls == []
    assert (await _rows())[0].status == "CREATING"
    [record] = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    assert record["reason"] == "recipe_load_failed"


# --- issue #1028: no create after a teardown that never saw the row ----------

REQUEST_ID_2 = str(uuid.uuid4())


async def test_create_for_a_request_teardown_never_listed_creates_nothing(
    reservation_status, caplog
):
    """The losing order from issue #1028 with two replicas: request 1 is
    ACTIVE, then (before request 2 has a row) the user cancels and another
    replica's teardown lists and destroys request 1 only. Request 2 must not
    create an instance or a device: its row is committed, the reservation is
    re-read, and the create stops there. Before the fix it created both and
    left them under the cancelled reservation."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK, "destroy_instance": DESTROY_OK})
    real_fetch = AsyncMock(return_value=TEMPLATE_DATA)
    seen = {"template_reads": 0, "torn_down": False}

    async def _fetch_template_then_cancel(template_id, client=None):
        seen["template_reads"] += 1
        if seen["template_reads"] == 2 and not seen["torn_down"]:
            # Request 2 is about to run and has no ledger row yet: the cancel
            # commits and the other replica's teardown runs now.
            seen["torn_down"] = True
            reservation_status["status"] = "CANCELLED"
            await _execute_dynamic_teardown(
                RES_ID, USER_ID, _db_session_factory(), _cancel_reader(AsyncMock())
            )
        return await real_fetch(template_id, client)

    def _cancel_reader(client=None):
        return StubUpstreamReader(
            templates=_fetch_template_then_cancel,
            hypervisors=always(HYPERVISOR_DATA),
            secrets=always(SECRET_DATA),
            client=client,
        )

    create_dev = AsyncMock(return_value={"id": DEVICE_ID})
    callback = AsyncMock()
    patches = _create_patches(execute)
    patches[-1] = patch("app.services.nats_consumer._create_dynamic_device", new=create_dev)
    patches.append(
        patch("app.services.nats_consumer._delete_dynamic_device", new=AsyncMock(return_value=True))
    )
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    event = _event(
        [
            {"id": REQUEST_ID, "template_id": TEMPLATE_ID},
            {"id": REQUEST_ID_2, "template_id": TEMPLATE_ID},
        ]
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            event, _db_session_factory(), dedupe_key="s:1", reader=_cancel_reader()
        )

    assert seen["torn_down"]
    creates = [c[2]["HERD_request_id"] for c in calls if c[0] == "create_instance"]
    assert creates == [REQUEST_ID]
    create_dev.assert_awaited_once()
    callback.assert_not_awaited()
    rows = {str(r.request_id): r for r in await _rows()}
    assert rows[REQUEST_ID].status == "DESTROYED"
    assert rows[REQUEST_ID_2].status == "CREATING"
    assert rows[REQUEST_ID_2].instance_ref is None
    assert rows[REQUEST_ID_2].device_id is None
    [record] = _formatted(caplog, "dynamic_instance_create_skipped_reservation_ended")
    assert record["request_id"] == REQUEST_ID_2
    assert record["reservation_id"] == RES_ID
    assert record["reported_status"] == "CANCELLED"
    assert "dynamic_provision_abandoned" in _actions(caplog)


async def test_create_recheck_5xx_naks_before_any_recipe_call(reservation_status):
    """The per-request re-check fails closed like the event gate: a 5xx from
    reservations raises TransientUpstreamError (NAK) with the row CREATING and
    no recipe call."""
    reservation_status["code"] = 503
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    assert calls == []
    rows = await _rows()
    assert [r.status for r in rows] == ["CREATING"]


class _ScriptedStatusClient:
    """Answers reservations' GET /internal/{id} from a list of status codes, one per
    call in order: 200 answers PENDING_PROVISION, anything else the token refusal."""

    def __init__(self, codes):
        self._codes = list(codes)

    async def get(self, url, **kwargs):
        code = self._codes.pop(0)
        if code == 200:
            return httpx.Response(200, json={"status": "PENDING_PROVISION"})
        return httpx.Response(code, json={"detail": "Invalid internal token"})


@pytest.mark.parametrize("status", [401, 403])
async def test_create_recheck_token_refusal_naks_then_redelivery_creates(status, caplog):
    """Issue #1215: the per-request re-check after the CREATING row is committed goes
    through the same verifier as the event gate, so a 401 or 403 there (reservations
    refusing execution's token mid-rotation) NAKs with no recipe call and is never
    read as "the reservation ended": no `dynamic_instance_create_skipped_reservation_ended`,
    no abandon, no DLQ, no failure callback. The redelivery reuses the CREATING row and
    creates the instance. Delivery 1 answers the gate 200 and the re-check `status`;
    delivery 2 answers both 200."""
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    real_verify = nats_consumer._verify_reservation_event.__wrapped_real__

    def run_patches(codes):
        client = _ScriptedStatusClient(codes)

        async def _verify(event_data, _client):
            return await real_verify(event_data, client)

        patches = _create_patches(execute)
        patches.append(patch("app.services.nats_consumer._verify_reservation_event", new=_verify))
        patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
        return patches, client

    patches, client = run_patches([200, status])
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, partial(handle_reservation_event, reader=_upstream()), _db_session_factory()
        )

    assert client._codes == [], "the gate and the re-check both asked"
    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    posted.assert_not_awaited()
    actions = _actions(caplog)
    assert "dynamic_instance_create_skipped_reservation_ended" not in actions
    assert "dynamic_provision_abandoned" not in actions
    [nak] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert str(nak.exc_info[1]) == f"verify reservation event: upstream {status}"
    assert calls == []
    [creating] = await _rows()
    assert creating.status == "CREATING"
    assert creating.instance_ref is None

    redelivery = MagicMock()
    redelivery.data = msg.data
    redelivery.metadata = SimpleNamespace(num_delivered=2)
    redelivery.ack = AsyncMock()
    redelivery.nak = AsyncMock()
    patches, client = run_patches([200, 200])
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            redelivery,
            js,
            partial(handle_reservation_event, reader=_upstream()),
            _db_session_factory(),
        )

    assert result == "ack"
    redelivery.nak.assert_not_awaited()
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    [row] = await _rows()
    assert row.id == creating.id, "the redelivery reuses the CREATING row"
    assert (row.status, row.instance_ref) == ("ACTIVE", "vm-100")
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is True


@pytest.mark.parametrize(
    "delete_effect",
    [
        TransientUpstreamError(f"delete dynamic device {DEVICE_ID}: upstream 503"),
        False,
    ],
    ids=["delete-5xx", "delete-409"],
)
async def test_lost_active_flip_destroys_even_when_the_device_delete_fails(delete_effect, caplog):
    """Issue #1028 (b): teardown retires the row between the device create and
    the ACTIVE flip, and inventory refuses the compensating device DELETE. The
    compensating destroy must still run (a 5xx used to raise before it), the
    handler must not raise (a NAK is refused by the gate on a terminal
    reservation), and the leftover device is named under a fixed action rather
    than reported as a clean undo."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK, "destroy_instance": DESTROY_OK})
    if isinstance(delete_effect, Exception):
        delete = AsyncMock(side_effect=delete_effect)
    else:
        delete = AsyncMock(return_value=delete_effect)
    callback = AsyncMock()

    async def _create_device_then_teardown(client, *args, **kwargs):
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )
        return {"id": DEVICE_ID}

    patches = _create_patches(execute)
    patches[-1] = patch(
        "app.services.nats_consumer._create_dynamic_device", new=_create_device_then_teardown
    )
    patches.append(patch("app.services.nats_consumer._delete_dynamic_device", new=delete))
    patches.append(
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=callback)
    )
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
        )

    destroys = [c[1] for c in calls if c[0] == "destroy_instance"]
    assert destroys == [{"instance_ref": "vm-100"}, {"instance_ref": "vm-100"}]
    delete.assert_awaited_once()
    callback.assert_not_awaited()
    assert (await _rows())[0].status == "DESTROYED"
    [record] = _formatted(caplog, "dynamic_instance_compensation_device_left")
    assert record["device_id"] == DEVICE_ID
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID
    assert _actions(caplog) == [
        "dynamic_instance_compensated",
        "dynamic_instance_compensation_device_left",
        "dynamic_instance_create_lost_to_teardown",
        "dynamic_provision_abandoned",
    ]


async def test_get_by_request_id_scoped_to_reservation():
    """The create path never trusts a row another reservation wrote under the
    same request id (issue #1028 hardening)."""
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    async with TestSessionLocal() as db:
        assert await get_by_request_id(db, REQUEST_ID, reservation_id=RES_ID) is not None
        assert await get_by_request_id(db, REQUEST_ID, reservation_id=str(uuid.uuid4())) is None
        assert await get_by_request_id(db, REQUEST_ID) is not None


async def test_insert_or_get_creating_refuses_a_foreign_reservations_row():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
    async with TestSessionLocal() as db:
        with pytest.raises(IntegrityError):
            await insert_or_get_creating(
                db, REQUEST_ID, str(uuid.uuid4()), TEMPLATE_ID, HYPERVISOR_ID
            )
    rows = await _rows()
    assert [str(r.reservation_id) for r in rows] == [RES_ID]


# --- issue #1027: login results are judged; the post-destroy delete is loud ---

LOGIN_PAYLOAD_FAIL = {
    "success": True,
    "output": {"success": False, "error": "auth denied"},
    "error": None,
    "duration_ms": 1,
}
LOGIN_TRANSPORT_FAIL = {"success": False, "output": None, "error": "denied", "duration_ms": 1}


@pytest.mark.parametrize(
    "result, succeeded",
    [
        (LOGIN_OK, True),  # no success key: a bare-data return stays success
        ({"success": True, "output": {"success": True}, "duration_ms": 1}, True),
        ({"success": True, "output": None, "duration_ms": 1}, True),
        (LOGIN_PAYLOAD_FAIL, False),
        ({"success": True, "output": {"success": 0}, "duration_ms": 1}, False),
        (LOGIN_TRANSPORT_FAIL, False),
    ],
)
def test_recipe_session_succeeded_is_the_physical_rule(result, succeeded):
    from app.services.recipe_result import recipe_session_succeeded

    assert recipe_session_succeeded(result) is succeeded
    assert recipe_session_succeeded(result) is not driver_result_failed(result)[0]


async def test_create_login_payload_failure_is_a_failed_create():
    """A login that answers {"success": false} without raising used to be
    followed by create_instance and logout, all three runs SUCCESS. It is now a
    failed create: nothing else runs, the row stays CREATING, the event NAKs,
    and the login run is FAILED with the recipe's own error text."""
    calls, execute = _recipe_execute({"login": LOGIN_PAYLOAD_FAIL, "create_instance": CREATE_OK})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(RuntimeError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    assert str(excinfo.value) == f"recipe login failed for request {REQUEST_ID}"
    # A RuntimeError that is not a PermanentEventError NAKs; a PermanentEventError
    # (also a RuntimeError) would dead-letter on the first delivery.
    assert not isinstance(excinfo.value, PermanentEventError)
    assert [c[0] for c in calls] == ["login"]
    rows = await _rows()
    assert [(r.status, r.instance_ref) for r in rows] == [("CREATING", None)]
    [run] = await _runs()
    assert (run.action, run.status, run.error) == ("login", "FAILED", "auth denied")


async def test_create_login_transport_failure_runs_nothing_else():
    calls, execute = _recipe_execute({"login": LOGIN_TRANSPORT_FAIL})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(RuntimeError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )
    assert [c[0] for c in calls] == ["login"]


@pytest.mark.parametrize(
    "seed, ledger_status, keyed",
    [(_seed_by_ref_active, "ACTIVE", False), (_seed_creating, "CREATING", True)],
    ids=["by-ref", "keyed"],
)
async def test_teardown_login_payload_failure_leaves_row_live(seed, ledger_status, keyed, caplog):
    await seed()
    calls, execute = _recipe_execute({"login": LOGIN_PAYLOAD_FAIL, "destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[0] for c in calls] == ["login"]
    delete.assert_not_awaited()
    assert (await _rows())[0].status == ledger_status
    records = _formatted(caplog, "dynamic_instance_keyed_destroy_failed")
    if keyed:
        [record] = records
        assert record["reason"] == "login_failed"
    else:
        assert records == []


@pytest.mark.parametrize(
    "login", [LOGIN_PAYLOAD_FAIL, LOGIN_TRANSPORT_FAIL], ids=["payload", "transport"]
)
async def test_compensation_login_failure_runs_no_destroy(login, caplog):
    """DYN-COMP-7: a failed compensation login, by payload or by transport,
    runs neither destroy_instance nor logout and logs the failure action."""
    calls, execute = _recipe_execute({"login": login, "destroy_instance": DESTROY_OK})
    with caplog.at_level("INFO"):
        await _compensate(execute, "vm-100")

    assert [c[0] for c in calls] == ["login"]
    assert _actions(caplog) == ["dynamic_instance_compensation_failed"]


async def _seed_active_without_ref():
    async with TestSessionLocal() as db:
        await insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        await mark_active(db, REQUEST_ID, DEVICE_ID, None)


@pytest.mark.parametrize(
    "seed", [_seed_by_ref_active, _seed_active_without_ref], ids=["by-ref", "keyed"]
)
async def test_device_delete_failure_after_destroy_logs_fixed_action(seed, caplog):
    """A successful destroy followed by an inventory 409 on the device delete
    used to log a plain line saying ACTIVE whatever the row held. The row
    still stays live (retiring it would orphan the device with no record), and
    the failure now carries a fixed action with the device and the row's real
    status. The keyed action is not emitted: the keyed destroy succeeded."""
    await seed()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=False)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _teardown_patches(execute, delete=delete):
            stack.enter_context(p)
        await _execute_dynamic_teardown(
            RES_ID, USER_ID, _db_session_factory(), _upstream(client=AsyncMock())
        )

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    delete.assert_awaited_once()
    assert (await _rows())[0].status == "ACTIVE"
    [record] = _formatted(caplog, "dynamic_instance_device_delete_failed")
    assert record["device_id"] == DEVICE_ID
    assert record["request_id"] == REQUEST_ID
    assert record["reservation_id"] == RES_ID
    assert record["ledger_status"] == "ACTIVE"
    assert _formatted(caplog, "dynamic_instance_keyed_destroy_failed") == []


async def test_recipe_run_status_follows_the_recipe_verdict():
    """DYN-RESULT-4 as changed by issue #1027: a call that completed but
    returned success false is recorded FAILED, as physical runs are."""
    calls, execute = _recipe_execute({"create_instance": CREATE_DRIVER_FAIL})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(RuntimeError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=_upstream()
            )

    by_action = {r.action: r for r in await _runs()}
    assert by_action["login"].status == "SUCCESS"
    assert by_action["logout"].status == "SUCCESS"
    assert by_action["create_instance"].status == "FAILED"
    assert by_action["create_instance"].error == "driver reported failure"


# --- issue #1032: secret values never reach a run row (DYN-CTX-4) -------------


async def test_full_recipe_cycle_never_stores_secret_plaintext():
    """ADR 0004's promised pin: across a full create cycle and its teardown, no
    hypervisor secret value and no password-typed template default appears in
    any column of any ExecutionRun row, and the redaction marker does.

    The same holds for what the recipe returns in `field_data` under a password field's
    key (DYN-CTX-6), one not named like a credential and one in another case included,
    while inventory is sent the recipe's own values."""
    template = json.loads(json.dumps(TEMPLATE_DATA))
    template["sections"][0]["fields"].append(
        {"key": "vm_password", "type": "password", "default": "tmpl-pw-5150"}
    )
    template["sections"][0]["fields"].append({"key": "console_pin", "type": "password"})
    secret = {"username": "svc-hv", "password": "hunter2", "api_token": "tok-8675309"}
    plaintexts = ["hunter2", "tok-8675309", "tmpl-pw-5150"]
    generated = {"vm_password": "gen-7731", "console_pin": "gen-4242", "Console_PIN": "gen-9009"}
    returned = {"mgmt_ip": "10.0.0.9", **generated}
    create = {**CREATE_OK, "output": {**CREATE_OK["output"], "field_data": returned}}
    calls, execute = _recipe_execute({"create_instance": create, "destroy_instance": DESTROY_OK})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "app.services.nats_consumer._delete_dynamic_device",
                new=AsyncMock(return_value=True),
            )
        )
        stack.enter_context(
            patch("app.services.nats_consumer._post_provision_result_best_effort", new=AsyncMock())
        )
        await _handle_provision_requested(
            _event(),
            _db_session_factory(),
            dedupe_key="s:1",
            reader=_upstream(template=template, secret=secret),
        )
        assert nats_consumer._create_dynamic_device.await_args.args[3] == {
            "mgmt_ip": "10.0.0.9",
            "vm_password": "gen-7731",
            "console_pin": "gen-4242",
            "Console_PIN": "gen-9009",
        }
        await _execute_dynamic_teardown(
            RES_ID,
            USER_ID,
            _db_session_factory(),
            _upstream(template=template, secret=secret, client=AsyncMock()),
        )

    # The recipe itself did receive the secrets (through the context file).
    assert calls[0][2]["HERD_secret_password"] == "hunter2"
    runs = await _runs()
    assert sorted(r.action for r in runs) == [
        "create_instance",
        "destroy_instance",
        "login",
        "login",
        "logout",
        "logout",
    ]
    for run in runs:
        for column in ExecutionRun.__table__.columns:
            value = json.dumps(getattr(run, column.name), default=str)
            for plaintext in plaintexts:
                assert plaintext not in value, (run.action, column.name)
            assert not [v for v in generated.values() if v in value], (run.action, column.name)
        assert "***REDACTED***" in json.dumps(run.input_params, default=str)
    [created] = [json.loads(r.output) for r in runs if r.action == "create_instance"]
    assert created["field_data"] == {
        "mgmt_ip": "10.0.0.9",
        **dict.fromkeys(generated, "***REDACTED***"),
    }


# --- issue #1203: a non-404 answer to the template read is transient, never missing ---
#
# These run the REAL _fetch_template (and, on the redelivery, the real hypervisor and
# secret reads) on an httpx MockTransport. A 401 or 403 from inventory (an
# INTERNAL_API_TOKEN rotation) is an answer about an existing template: the create must
# NAK, not dead-letter as a missing template and fail the reservation, and the teardown
# must NAK, not leave the row live with `recipe_config_missing`.


def _inventory_transport(denied: dict, unexpected: list):
    """Answer the template, hypervisor, and secret reads from the tables above; a path in
    `denied` gets its status instead (with the token refusal's body, or for a
    `(status, body)` value that body, JSON for a dict and raw bytes otherwise; for an
    exception value, raises it as a transport error); anything else is recorded in
    `unexpected`."""
    from app.config import settings

    template_path = f"/templates/{TEMPLATE_ID}/internal"
    hold_path = f"/templates/{TEMPLATE_ID}/recipe-hold/{HYPERVISOR_ID}/internal"
    hypervisor_path = f"/hypervisors/{HYPERVISOR_ID}/internal"
    secret_path = httpx.URL(
        f"{settings.secrets_service_url}/internal/secrets/{SECRET_ID}/value"
    ).path
    # The create's hold read (DYN-HOLD-3): the template unchanged, the hypervisor there.
    hold = {
        "template_found": True,
        "driver_id": TEMPLATE_DATA["driver_id"],
        "hypervisor_id": TEMPLATE_DATA["hypervisor_id"],
        "hypervisor_found": True,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in denied:
            if isinstance(denied[path], Exception):
                raise denied[path]
            if isinstance(denied[path], tuple):
                status, body = denied[path]
                if isinstance(body, dict):
                    return httpx.Response(status, json=body)
                return httpx.Response(status, content=body)
            return httpx.Response(denied[path], json={"detail": "Invalid internal token"})
        if path == template_path:
            return httpx.Response(200, json=TEMPLATE_DATA)
        if path == hold_path:
            return httpx.Response(200, json=hold)
        if path == hypervisor_path:
            return httpx.Response(200, json=HYPERVISOR_DATA)
        if path == secret_path:
            return httpx.Response(200, json={"data": SECRET_DATA})
        unexpected.append((request.method, str(request.url)))
        return httpx.Response(404, json={"detail": "unexpected request"})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    return patch(
        "app.services.nats_consumer.httpx.AsyncClient",
        new=lambda *a, **kw: real_client(transport=transport),
    )


@pytest.mark.parametrize("status", [401, 403])
async def test_create_template_read_auth_error_naks_and_never_dead_letters(status, caplog):
    """A provision_requested whose template read answers 401 or 403 NAKs with the
    backoff delay: no DLQ publish, no failure callback (which would FAIL the
    reservation), no `nats_dlq_permanent`, no ledger row, no recipe call. Before #1203
    the read returned None and the create raised PermanentEventError."""
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    unexpected: list = []
    # Every create seam; no reader is passed, so the handler opens its own and the three
    # config reads run for real on the transport.
    patches = _create_patches(execute)
    patches.append(_inventory_transport({f"/templates/{TEMPLATE_ID}/internal": status}, unexpected))
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    posted.assert_not_awaited()
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "nats_dlq_permanent" not in actions
    [nak] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert isinstance(nak.exc_info[1], TransientUpstreamError)
    assert str(nak.exc_info[1]) == f"fetch template {TEMPLATE_ID}: upstream {status}"
    assert await _rows() == []
    assert calls == []
    assert unexpected == []


@pytest.mark.parametrize("seed", ["keyed_creating", "by_ref_active"])
async def test_teardown_template_read_auth_error_raises_and_leaves_row_unchanged(seed, caplog):
    """A terminal event whose dynamic teardown template read answers 403 raises
    TransientUpstreamError (the consumer NAKs), leaves the ledger row exactly as it was,
    and logs no `recipe_config_missing` (the left-live outcome a missing template takes);
    the redelivery, with inventory answering, destroys the instance and retires the row.
    Before #1203 the read returned None and the row was left live and ACKed."""
    if seed == "keyed_creating":
        await _seed_creating()
    else:
        await _seed_active()

    async def snapshot():
        return [
            {c.key: getattr(r, c.key) for c in DynamicInstance.__mapper__.column_attrs}
            for r in await _rows()
        ]

    before = await snapshot()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    unexpected: list = []
    event = {
        "event": "reservation.cancelled",
        "reservation_id": RES_ID,
        "user_id": USER_ID,
        "device_ids": [],
    }

    def patches(denied):
        return [
            _inventory_transport(denied, unexpected),
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/r")),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
            patch("app.services.nats_consumer._delete_dynamic_device", new=delete),
            patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        ]

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches({f"/templates/{TEMPLATE_ID}/internal": 403}):
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError) as exc_info:
            await handle_reservation_event(event, _db_session_factory())

    assert str(exc_info.value) == f"fetch template {TEMPLATE_ID}: upstream 403"
    assert await snapshot() == before
    assert calls == []
    delete.assert_not_awaited()
    assert not [r for r in caplog.records if getattr(r, "reason", None) == "recipe_config_missing"]
    assert not [r for r in caplog.records if "Cannot load recipe deps" in r.getMessage()]

    with ExitStack() as stack:
        for p in patches({}):
            stack.enter_context(p)
        await handle_reservation_event(event, _db_session_factory())

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    rows = await _rows()
    assert [r.status for r in rows] == ["DESTROYED"]
    assert unexpected == []


# --- issue #1216: a 401 or 403 on the hypervisor or secret read is transient ---
#
# Inventory and secrets answer a wrong X-Internal-Token with 403 "Invalid internal
# token". Before #1216 the hypervisor and secret reads read any answer below 500 other
# than 200 as missing: a create raised PermanentEventError on its first delivery (DLQ,
# failure callback, reservation FAILED instead of retried), and a teardown left the row
# live with `recipe_config_missing` and never destroyed the VM. The REAL reads run on
# the httpx MockTransport above.


def _config_read_path(resource):
    from app.config import settings

    if resource == "template":
        return f"/templates/{TEMPLATE_ID}/internal"
    if resource == "hypervisor":
        return f"/hypervisors/{HYPERVISOR_ID}/internal"
    return httpx.URL(f"{settings.secrets_service_url}/internal/secrets/{SECRET_ID}/value").path


def _config_read_what(resource):
    if resource == "template":
        return f"fetch template {TEMPLATE_ID}"
    if resource == "hypervisor":
        return f"fetch hypervisor {HYPERVISOR_ID}"
    return f"fetch secret {SECRET_ID}"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("resource", ["hypervisor", "secret"])
async def test_create_config_read_auth_error_naks_then_redelivery_creates(resource, status, caplog):
    """A provision_requested whose hypervisor or secret read answers 401 or 403 NAKs
    with the backoff delay: no DLQ publish, no failure callback, no
    `nats_dlq_permanent`, no ledger row, no recipe call. The redelivery of the same
    message, with the read answering 200, creates the instance and reports success."""
    text = await _create_config_read_fails_then_redelivery_creates(resource, status, caplog)
    assert text == f"{_config_read_what(resource)}: upstream {status}"


async def _create_config_read_fails_then_redelivery_creates(resource, failure, caplog):
    """Deliver a provision_requested whose `resource` read answers `failure` (a value of
    `_inventory_transport`'s `denied`) and check it NAKs with no row and no recipe call,
    then redeliver it with every read answering and check the instance is created.
    Returns the text of the NAKed error."""
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    unexpected: list = []
    denied = {_config_read_path(resource): failure}

    def run_patches():
        # No reader is passed: the handler opens its own, so the reads run for real.
        patches = _create_patches(execute)
        patches.append(_inventory_transport(denied, unexpected))
        patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
        return patches

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in run_patches():
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    posted.assert_not_awaited()
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "nats_dlq_permanent" not in actions
    [nak] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert isinstance(nak.exc_info[1], TransientUpstreamError)
    text = str(nak.exc_info[1])
    assert await _rows() == []
    assert calls == []

    denied.clear()
    redelivery = MagicMock()
    redelivery.data = msg.data
    redelivery.metadata = SimpleNamespace(num_delivered=2)
    redelivery.ack = AsyncMock()
    redelivery.nak = AsyncMock()
    with ExitStack() as stack:
        for p in run_patches():
            stack.enter_context(p)
        result = await process_reservation_message(
            redelivery, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "ack"
    redelivery.nak.assert_not_awaited()
    js.publish.assert_not_awaited()
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    rows = await _rows()
    assert [(r.status, r.instance_ref) for r in rows] == [("ACTIVE", "vm-100")]
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is True
    assert unexpected == []
    return text


async def _teardown_config_read_fails_then_redelivery_destroys(seed, resource, failure, caplog):
    """Seed a live row, run a terminal event whose `resource` read fails with `failure`
    (a status, or an exception raised as a transport error), and check the teardown
    raised TransientUpstreamError with the row unchanged, no recipe step, no device
    delete, and no `recipe_config_missing`; then redeliver with every read answering and
    check the instance is destroyed and the row retired. Returns the raised text."""
    if seed == "keyed_creating":
        await _seed_creating()
    else:
        await _seed_active()

    async def snapshot():
        return [
            {c.key: getattr(r, c.key) for c in DynamicInstance.__mapper__.column_attrs}
            for r in await _rows()
        ]

    before = await snapshot()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    delete = AsyncMock(return_value=True)
    unexpected: list = []
    event = {
        "event": "reservation.cancelled",
        "reservation_id": RES_ID,
        "user_id": USER_ID,
        "device_ids": [],
    }

    def patches(denied):
        return [
            _inventory_transport(denied, unexpected),
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/r")),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
            patch("app.services.nats_consumer._delete_dynamic_device", new=delete),
            patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        ]

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches({_config_read_path(resource): failure}):
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError) as exc_info:
            await handle_reservation_event(event, _db_session_factory())

    assert await snapshot() == before
    assert calls == []
    delete.assert_not_awaited()
    assert not [r for r in caplog.records if getattr(r, "reason", None) == "recipe_config_missing"]
    assert not [r for r in caplog.records if "Cannot load recipe deps" in r.getMessage()]

    with ExitStack() as stack:
        for p in patches({}):
            stack.enter_context(p)
        await handle_reservation_event(event, _db_session_factory())

    assert [c[0] for c in calls] == ["login", "destroy_instance", "logout"]
    rows = await _rows()
    assert [r.status for r in rows] == ["DESTROYED"]
    assert unexpected == []
    return str(exc_info.value)


# --- issue #2032: a 200 to the secret read whose body cannot be used is transient ---
#
# The body of a 200 that is not the secrets service's own shape is no answer about the
# secret, like a 5xx: the event NAKs before any recipe call, on create and on teardown,
# and the redelivery with a readable body does the work. An empty `data` is an answer.

_UNUSABLE_SECRET_BODIES = {
    "not_json": (b"<p>not json</p>", "not_json"),
    "too_deep": (b"[" * 100_000 + b"]" * 100_000, "too_deep"),
    "list": (b"[]", "wrong_type"),
    "null": (b"null", "wrong_type"),
    "no_data": ({"id": SECRET_ID}, "wrong_field"),
    "data_null": ({"data": None}, "wrong_field"),
    "data_a_list": ({"data": ["x"]}, "wrong_field"),
    "data_text": ({"data": "x"}, "wrong_field"),
    "value_a_number": ({"data": {**SECRET_DATA, "port": 22}}, "wrong_field"),
    "value_null": ({"data": {**SECRET_DATA, "password": None}}, "wrong_field"),
}


@pytest.mark.parametrize("shape", list(_UNUSABLE_SECRET_BODIES))
async def test_create_with_an_unusable_secret_body_naks_then_redelivery_creates(shape, caplog):
    body, reason = _UNUSABLE_SECRET_BODIES[shape]
    text = await _create_config_read_fails_then_redelivery_creates("secret", (200, body), caplog)
    assert text == f"fetch secret {SECRET_ID}: upstream answered with a malformed body ({reason})"


@pytest.mark.parametrize("shape", list(_UNUSABLE_SECRET_BODIES))
@pytest.mark.parametrize("seed", ["keyed_creating", "by_ref_active"])
async def test_teardown_with_an_unusable_secret_body_leaves_the_row_then_redelivery_destroys(
    seed, shape, caplog
):
    body, reason = _UNUSABLE_SECRET_BODIES[shape]
    text = await _teardown_config_read_fails_then_redelivery_destroys(
        seed, "secret", (200, body), caplog
    )
    assert text == f"fetch secret {SECRET_ID}: upstream answered with a malformed body ({reason})"


@pytest.mark.parametrize("shape", list(_UNUSABLE_SECRET_BODIES))
async def test_a_terminal_message_with_an_unusable_secret_body_is_naked(
    shape, reservation_status, caplog
):
    """The same through the message layer: a cancelled event is NAKed with the backoff
    delay, never acked, with no recipe call and the row still live."""
    reservation_status["status"] = "CANCELLED"
    await _seed_active()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    msg = _provision_msg(1)
    event = {"event": "reservation.cancelled", "reservation_id": RES_ID, "user_id": USER_ID}
    msg.data = json.dumps({**event, "device_ids": [], "event_id": str(uuid.uuid4())}).encode()
    js = MagicMock()
    js.publish = AsyncMock()
    denied = {_config_read_path("secret"): (200, _UNUSABLE_SECRET_BODIES[shape][0])}
    unexpected: list = []
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in [
            _inventory_transport(denied, unexpected),
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/r")),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
            patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        ]:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )
    assert result == "nak"
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    assert calls == [] and unexpected == []
    assert [(r.status, r.instance_ref) for r in await _rows()] == [("ACTIVE", "vm-100")]


async def test_an_empty_secret_is_an_answer_with_no_keys():
    from app.services.wiring.upstream import _fetch_secret_value

    assert await _fetch_secret_value("sec-1", _StubClient(200, {"data": {}})) == {}


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("resource", ["hypervisor", "secret"])
@pytest.mark.parametrize("seed", ["keyed_creating", "by_ref_active"])
async def test_teardown_config_read_auth_error_raises_and_leaves_row_unchanged(
    seed, resource, status, caplog
):
    """A terminal event whose dynamic teardown reads the hypervisor or secret and gets
    401 or 403 raises TransientUpstreamError (the consumer NAKs), leaves the ledger row
    exactly as it was, runs no recipe step, and logs no `recipe_config_missing`; the
    redelivery, with the read answering, destroys the instance and retires the row."""
    text = await _teardown_config_read_fails_then_redelivery_destroys(
        seed, resource, status, caplog
    )
    assert text == f"{_config_read_what(resource)}: upstream {status}"


@pytest.mark.parametrize("failure", [503, "transport"])
@pytest.mark.parametrize("resource", ["template", "hypervisor", "secret"])
async def test_teardown_config_read_5xx_or_transport_error_raises_and_leaves_row_unchanged(
    resource, failure, caplog
):
    """DYN-DESTROY-17's other half: a 5xx or a transport error on the template,
    hypervisor, or secret read during teardown raises TransientUpstreamError the same
    way, before any recipe call and with the row unchanged, and the redelivery destroys
    the instance."""
    denial = httpx.ConnectError("connection refused") if failure == "transport" else failure
    text = await _teardown_config_read_fails_then_redelivery_destroys(
        "keyed_creating", resource, denial, caplog
    )
    if failure == "transport":
        assert text == f"{_config_read_what(resource)}: transport error: connection refused"
    else:
        assert text == f"{_config_read_what(resource)}: upstream {failure}"


# --- A recipe download that does not hash to the template's SHA256 (issue #1821) ---
#
# Through the REAL load_driver, with only the download patched: the template names
# one package and the download returns another, as when the driver file is replaced
# between the template read and the download. Transient on both paths.

_NAMED_RECIPE = b"the recipe package the template names"
_OTHER_RECIPE = b"another recipe package"


def _mismatched_recipe_patches(execute_fn):
    """(download, patches): the real load_driver with its download returning the
    other package, the sandbox, and the device create."""
    download = AsyncMock(return_value=_OTHER_RECIPE)
    return download, [
        patch("app.services.driver_loader.download_driver_package", new=download),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch(
            "app.services.nats_consumer._create_dynamic_device",
            new=AsyncMock(return_value={"id": DEVICE_ID}),
        ),
    ]


def _template_naming_the_recipe():
    import hashlib

    return {**TEMPLATE_DATA, "driver_sha256": hashlib.sha256(_NAMED_RECIPE).hexdigest()}


@pytest.mark.parametrize(
    "delivery, settled",
    [(1, "nak"), (nats_consumer.NATS_MAX_DELIVER, "dlq")],
    ids=["first-delivery", "last-delivery"],
)
async def test_create_recipe_digest_mismatch_naks_and_dead_letters_only_at_the_last_delivery(
    tmp_path, delivery, settled
):
    """A mismatch is never a permanent package error: the create NAKs with no recipe
    call and the row left CREATING for teardown; at the last delivery the event is
    dead-lettered and the failure callback names the class only."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(delivery)
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    download, patches = _mismatched_recipe_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        mock_settings = stack.enter_context(patch("app.services.driver_loader.settings"))
        mock_settings.driver_cache_path = str(cache_root)
        result = await process_reservation_message(
            msg,
            js,
            partial(
                handle_reservation_event, reader=_upstream(template=_template_naming_the_recipe())
            ),
            _db_session_factory(),
        )

    assert result == settled
    assert download.await_count == 1
    assert calls == []
    assert list(cache_root.iterdir()) == []
    assert [r.status for r in await _rows()] == ["CREATING"]
    if settled == "nak":
        msg.nak.assert_awaited_once()
        msg.ack.assert_not_awaited()
        js.publish.assert_not_awaited()
        posted.assert_not_awaited()
    else:
        js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, msg.data)
        posted.assert_awaited_once()
        assert posted.await_args.kwargs["error"] == (
            "provisioning failed: DriverDigestMismatchError"
        )


async def test_teardown_recipe_digest_mismatch_is_transient_and_leaves_the_row(tmp_path, caplog):
    """Teardown with a mismatched download raises TransientUpstreamError naming the
    class only, before any recipe call, with the row unchanged (DYN-DESTROY-8)."""
    await _seed_creating()
    calls, execute = _recipe_execute({"destroy_instance": DESTROY_OK})
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    download, patches = _mismatched_recipe_patches(execute)
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        mock_settings = stack.enter_context(patch("app.services.driver_loader.settings"))
        mock_settings.driver_cache_path = str(cache_root)
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _execute_dynamic_teardown(
                RES_ID,
                USER_ID,
                _db_session_factory(),
                _upstream(template=_template_naming_the_recipe(), client=AsyncMock()),
            )

    assert str(excinfo.value) == (
        f"recipe load failed for teardown of request {REQUEST_ID}: DriverDigestMismatchError"
    )
    assert download.await_count == 1
    assert calls == []
    assert list(cache_root.iterdir()) == []
    assert [r.status for r in await _rows()] == ["CREATING"]
    assert _formatted(caplog, "dynamic_instance_keyed_destroy_failed") == []


# --- a redelivered create acts on the row's hypervisor (issue #1976) -------------
# Invariant: a ledger row names the hypervisor its instance was, or may have been,
# created on, and every recipe call for the row (create, compensation, teardown) acts
# on that hypervisor. The template's current hypervisor only names the hypervisor of
# a row being inserted; an admin who points the template at another hypervisor
# between two deliveries moves nothing that already has a row.

MOVED_HV_ID = str(uuid.uuid4())
MOVED_SECRET_ID = str(uuid.uuid4())
MOVED_HV_DATA = {
    **HYPERVISOR_DATA,
    "id": MOVED_HV_ID,
    "name": "pve-2",
    "endpoint": "https://pve2.example:8006",
    "secret_id": MOVED_SECRET_ID,
}
# The moved hypervisor's own credentials, so a recipe call shows whose it was given.
MOVED_SECRET_DATA = {"username": "admin2", "password": "moved-hv-credential"}
# The template after the admin's edit: it now names the other hypervisor.
MOVED_TEMPLATE = {**TEMPLATE_DATA, "hypervisor_id": MOVED_HV_ID}


def _two_hypervisors(*, template=MOVED_TEMPLATE, row_hv=HYPERVISOR_DATA, moved_hv=MOVED_HV_DATA):
    """Reads that tell the two hypervisors apart: a mapping per kind, so a read of an
    id the test did not expect raises, and `reads_of` shows which one was asked."""
    return StubUpstreamReader(
        templates=always(template),
        hypervisors={HYPERVISOR_ID: row_hv, MOVED_HV_ID: moved_hv},
        secrets={SECRET_ID: SECRET_DATA, MOVED_SECRET_ID: MOVED_SECRET_DATA},
    )


async def _seed_on_row_hypervisor(state):
    """Seed REQUEST_ID's row on HYPERVISOR_ID in the named ledger state."""
    if state == "CREATING with ref":
        await _seed_status("CREATING")
        async with TestSessionLocal() as db:
            assert await set_instance_ref(db, REQUEST_ID, "vm-100")
        return
    await _seed_status(state)


@pytest.mark.parametrize(
    "state, expected_hv, expected_endpoint, expected_calls, expected_status",
    [
        (
            "absent",
            MOVED_HV_ID,
            MOVED_HV_DATA["endpoint"],
            ["login", "create_instance", "logout"],
            "ACTIVE",
        ),
        (
            "CREATING",
            HYPERVISOR_ID,
            HYPERVISOR_DATA["endpoint"],
            ["login", "create_instance", "logout"],
            "ACTIVE",
        ),
        (
            "CREATING with ref",
            HYPERVISOR_ID,
            HYPERVISOR_DATA["endpoint"],
            ["login", "create_instance", "logout"],
            "ACTIVE",
        ),
        (
            "ACTIVE without device",
            HYPERVISOR_ID,
            HYPERVISOR_DATA["endpoint"],
            ["login", "create_instance", "logout"],
            "ACTIVE",
        ),
        ("ACTIVE with device", None, None, [], "ACTIVE"),
        ("DESTROYED", None, None, [], "DESTROYED"),
    ],
    ids=[
        "absent",
        "CREATING",
        "CREATING with ref",
        "ACTIVE without device",
        "ACTIVE with device",
        "DESTROYED",
    ],
)
async def test_redelivered_create_acts_on_the_rows_hypervisor_at_every_ledger_state(
    state, expected_hv, expected_endpoint, expected_calls, expected_status
):
    """The template now names MOVED_HV_ID. A request with no row takes it; a request
    whose row names HYPERVISOR_ID logs in to that one, sends it every recipe call, keys
    every run on it, and never reads the template's new hypervisor; a finished or
    destroyed row reads no hypervisor at all. The row's hypervisor never changes."""
    await _seed_on_row_hypervisor(state)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors()
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
        )

    assert [c[0] for c in calls] == expected_calls
    assert {c[2]["HERD_hypervisor_endpoint"] for c in calls} == (
        {expected_endpoint} if expected_calls else set()
    )
    assert reader.reads_of("hypervisor") == ([expected_hv] if expected_hv else [])
    runs = await _runs()
    assert {str(r.device_id) for r in runs} == ({expected_hv} if expected_hv else set())
    [row] = await _rows()
    assert row.status == expected_status
    assert str(row.hypervisor_id) == (HYPERVISOR_ID if state != "absent" else MOVED_HV_ID)


async def test_redelivered_create_whose_row_hypervisor_is_gone_is_permanent():
    """The row's hypervisor answers missing while the template names a live one: the
    create is a missing-config error (dead-lettered), naming the row's hypervisor, with
    no recipe call, and it never falls back to the template's hypervisor."""
    await _seed_on_row_hypervisor("CREATING")
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors(row_hv=None)
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )

    assert str(excinfo.value) == (
        f"hypervisor {HYPERVISOR_ID} of the ledger row not found for request {REQUEST_ID}"
    )
    assert calls == []
    assert reader.reads_of("hypervisor") == [HYPERVISOR_ID]
    [row] = await _rows()
    assert (row.status, str(row.hypervisor_id), row.instance_ref) == (
        "CREATING",
        HYPERVISOR_ID,
        None,
    )


async def test_new_request_whose_template_hypervisor_is_gone_keeps_its_message():
    """With no row the template's hypervisor is the one read, and a missing one still
    raises the template wording, before any row is written (DYN-CREATE-9)."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors(moved_hv=None)
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )

    assert str(excinfo.value) == (
        f"hypervisor for template {TEMPLATE_ID} not found for request {REQUEST_ID}"
    )
    assert calls == []
    assert reader.reads_of("hypervisor") == [MOVED_HV_ID]
    assert await _rows() == []


@pytest.mark.parametrize("state", ["absent", "CREATING"])
async def test_a_missing_hypervisor_secret_on_create_is_permanent(state):
    """The secret of the hypervisor the create acts on answers missing: permanent, no
    recipe call, and no row written for a request that had none (DYN-CREATE-9)."""
    await _seed_on_row_hypervisor(state)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors().replace(secrets={SECRET_ID: None, MOVED_SECRET_ID: None})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )

    assert str(excinfo.value) == f"hypervisor secret not found for request {REQUEST_ID}"
    assert calls == []
    expected_secret = MOVED_SECRET_ID if state == "absent" else SECRET_ID
    assert reader.reads_of("secret_value") == [expected_secret]
    assert [(r.status, str(r.hypervisor_id)) for r in await _rows()] == (
        [] if state == "absent" else [("CREATING", HYPERVISOR_ID)]
    )


@pytest.mark.parametrize(
    "row_enabled, moved_enabled, expect_refused",
    [(False, True, True), (True, False, False)],
    ids=["row hypervisor disabled", "template hypervisor disabled"],
)
async def test_the_disabled_check_reads_the_rows_hypervisor(
    row_enabled, moved_enabled, expect_refused, caplog
):
    """DYN-CREATE-29 judges the hypervisor the create would act on: the row's. A
    disabled row hypervisor is refused (naming it) even though the template's new one
    is enabled; a disabled template hypervisor does not stop a create on the row's."""
    await _seed_on_row_hypervisor("CREATING")
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors(
        row_hv={**HYPERVISOR_DATA, "enabled": row_enabled},
        moved_hv={**MOVED_HV_DATA, "enabled": moved_enabled},
    )
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
        )

    [row] = await _rows()
    if expect_refused:
        assert calls == []
        assert row.status == "CREATING"
        [record] = _formatted(caplog, _DISABLED)
        assert record["hypervisor_id"] == HYPERVISOR_ID
    else:
        assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
        assert row.status == "ACTIVE"
        assert _formatted(caplog, _DISABLED) == []
    assert {str(r.device_id) for r in await _runs()} == (
        set() if expect_refused else {HYPERVISOR_ID}
    )
    assert str(row.hypervisor_id) == HYPERVISOR_ID


async def _create_while_another_delivery_inserts(winner_after_read, reader, caplog):
    """Drive one create whose own reads find no row, while a concurrent delivery that
    read the template before the admin's edit commits the row on HYPERVISOR_ID: after
    this delivery's pre-read (1) or after the insert's own read (2, so the insert trips
    the unique request id and re-reads the winner's row). Returns the recipe calls."""
    real_get = dynamic_instance_service_module.get_by_request_id
    count = {"n": 0}

    async def _winner_commits_meanwhile(db, request_id, *, reservation_id=None):
        count["n"] += 1
        found = await real_get(db, request_id, reservation_id=reservation_id)
        if count["n"] == winner_after_read:
            async with TestSessionLocal() as other:
                await insert_or_get_creating(other, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        return found

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(
            patch.object(
                dynamic_instance_service_module,
                "get_by_request_id",
                side_effect=_winner_commits_meanwhile,
            )
        )
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
        )
    return calls


_RACE_SHAPES = pytest.mark.parametrize(
    "winner_after_read", [1, 2], ids=["before the insert's read", "inside the insert"]
)


@_RACE_SHAPES
async def test_a_row_another_delivery_inserts_meanwhile_keeps_its_hypervisor(
    winner_after_read, caplog
):
    """The race the first read cannot see: this delivery finds no row, so it reads the
    template's hypervisor (MOVED_HV_ID) and its secret, and a concurrent delivery that
    read the template before the admin's edit commits the row on HYPERVISOR_ID before
    this one inserts. Either way (the insert's own read finds that row, or the insert
    trips the unique request id and re-reads it) the create acts on the row's
    hypervisor with the row hypervisor's own credentials, never the template's."""
    reader = _two_hypervisors()
    calls = await _create_while_another_delivery_inserts(winner_after_read, reader, caplog)

    assert reader.reads_of("hypervisor") == [MOVED_HV_ID, HYPERVISOR_ID]
    assert reader.reads_of("secret_value") == [MOVED_SECRET_ID, SECRET_ID]
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    assert {c[2]["HERD_hypervisor_endpoint"] for c in calls} == {HYPERVISOR_DATA["endpoint"]}
    assert {(c[2]["HERD_secret_username"], c[2]["HERD_secret_password"]) for c in calls} == {
        (SECRET_DATA["username"], SECRET_DATA["password"])
    }
    assert {str(r.device_id) for r in await _runs()} == {HYPERVISOR_ID}
    [row] = await _rows()
    assert (row.status, str(row.hypervisor_id)) == ("ACTIVE", HYPERVISOR_ID)


@_RACE_SHAPES
async def test_a_row_another_delivery_inserts_meanwhile_on_a_disabled_hypervisor_is_refused(
    winner_after_read, caplog
):
    """The same race, with the row's hypervisor disabled and the template's enabled: the
    disabled check judges the hypervisor read again for the row, so the create is
    refused with no recipe call, the row stays CREATING, and the log names the row's
    hypervisor (DYN-CREATE-29, DYN-CREATE-32)."""
    reader = _two_hypervisors(row_hv={**HYPERVISOR_DATA, "enabled": False})
    calls = await _create_while_another_delivery_inserts(winner_after_read, reader, caplog)

    assert reader.reads_of("hypervisor") == [MOVED_HV_ID, HYPERVISOR_ID]
    assert calls == []
    assert await _runs() == []
    [row] = await _rows()
    assert (row.status, str(row.hypervisor_id), row.instance_ref) == (
        "CREATING",
        HYPERVISOR_ID,
        None,
    )
    [record] = _formatted(caplog, _DISABLED)
    assert (record["hypervisor_id"], record["request_id"]) == (HYPERVISOR_ID, REQUEST_ID)


@pytest.mark.parametrize("site", ["create failed", "instance_ref lost", "active flip lost"])
async def test_compensation_acts_on_and_records_under_the_rows_hypervisor(site, caplog):
    """DYN-LEDGER-9 for compensation. The template now names MOVED_HV_ID and the request's
    CREATING row names HYPERVISOR_ID; teardown retires the row while the create runs, at
    each of the three points the create compensates from: after a create that failed
    (the keyed destroy), when recording the instance_ref, and when flipping the row
    ACTIVE after the device create. Each compensating destroy logs in to the row's
    hypervisor and its runs, like every run of the create, are recorded under the row's
    hypervisor id."""
    await _seed_on_row_hypervisor("CREATING")
    results = {"destroy_instance": DESTROY_OK}
    results["create_instance"] = CREATE_DRIVER_FAIL if site == "create failed" else CREATE_OK
    calls, execute = _recipe_execute(results)
    patches = _create_patches(execute)
    patches.append(patch("app.services.nats_consumer._post_provision_result_best_effort"))
    patches.append(
        patch("app.services.nats_consumer._delete_dynamic_device", new=AsyncMock(return_value=True))
    )

    async def _retire(instance_ref):
        async with TestSessionLocal() as db:
            assert await mark_destroyed(db, REQUEST_ID, instance_ref=instance_ref, device_id=None)

    if site == "create failed":
        real_get = dynamic_instance_service_module.get_by_request_id
        count = {"n": 0}

        async def _retire_before_the_fresh_read(db, request_id, *, reservation_id=None):
            # Reads 1 and 2 are the pre-read and the insert's; 3 is the fresh read
            # after the failed create.
            count["n"] += 1
            if count["n"] == 3:
                await _retire(None)
            return await real_get(db, request_id, reservation_id=reservation_id)

        patches.append(
            patch.object(
                dynamic_instance_service_module,
                "get_by_request_id",
                side_effect=_retire_before_the_fresh_read,
            )
        )
    elif site == "instance_ref lost":
        real_set_ref = dynamic_instance_service_module.set_instance_ref

        async def _retire_first(db, request_id, instance_ref):
            await _retire(None)
            return await real_set_ref(db, request_id, instance_ref)

        patches.append(
            patch.object(dynamic_instance_service_module, "set_instance_ref", new=_retire_first)
        )
    else:

        async def _create_device_then_retire(*args, **kwargs):
            await _retire("vm-100")
            return {"id": DEVICE_ID}

        patches.append(
            patch(
                "app.services.nats_consumer._create_dynamic_device", new=_create_device_then_retire
            )
        )

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=_two_hypervisors()
        )

    expected_ref = None if site == "create failed" else "vm-100"
    assert [(c[0], c[1]) for c in calls] == [
        ("login", {}),
        ("create_instance", {}),
        ("logout", {}),
        ("login", {}),
        ("destroy_instance", {"instance_ref": expected_ref}),
        ("logout", {}),
    ]
    assert {c[2]["HERD_hypervisor_endpoint"] for c in calls} == {HYPERVISOR_DATA["endpoint"]}
    runs = await _runs()
    assert sorted(r.action for r in runs) == sorted(c[0] for c in calls)
    assert {str(r.device_id) for r in runs} == {HYPERVISOR_ID}
    [row] = await _rows()
    assert (row.status, str(row.hypervisor_id)) == ("DESTROYED", HYPERVISOR_ID)
    assert "dynamic_instance_compensated" in _actions(caplog)


# A stateful double that keeps one record per hypervisor, chosen by the endpoint host
# in the context, so a test reads where each instance really lives.
_PER_HYPERVISOR_RECIPE = """
import json
from pathlib import Path
from urllib.parse import urlparse


class Driver:
    def __init__(self, context):
        self.context = context
        host = urlparse(context["HERD_hypervisor_endpoint"]).hostname
        self.state = Path(context["HERD_state_dir"]) / (host + ".json")
        self.mode = context.get("HERD_double_mode") or ""

    def _load(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def _save(self, vms):
        self.state.write_text(json.dumps(vms))

    def _name(self):
        return "vm-" + self.context["HERD_request_id"]

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}

    def create_instance(self, **_):
        vms = self._load()
        vms[self._name()] = "id-" + self._name()
        self._save(vms)
        if self.mode == "fail_after_create":
            return {"success": False, "error": "power-on failed after the VM was created"}
        return {"success": True, "instance_ref": vms[self._name()], "field_data": {}}

    def destroy_instance(self, instance_ref=None, **_):
        vms = self._load()
        name = self._name() if instance_ref is None else instance_ref.removeprefix("id-")
        vms.pop(name, None)
        self._save(vms)
        return {"success": True}
"""


def _per_hypervisor_template(state_dir, hypervisor_id, mode):
    return {
        **TEMPLATE_DATA,
        "hypervisor_id": hypervisor_id,
        "sections": [
            {
                "name": "Double",
                "fields": [
                    {"key": "state_dir", "type": "string", "default": str(state_dir)},
                    {"key": "double_mode", "type": "string", "default": mode},
                ],
            }
        ],
    }


def _vms_on(state_dir, hypervisor):
    path = state_dir / f"{hypervisor['endpoint'].split('//')[1].split(':')[0]}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _delivery(num_delivered):
    msg = MagicMock()
    msg.data = json.dumps(_event()).encode()
    msg.metadata = SimpleNamespace(num_delivered=num_delivered)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


async def test_template_moved_between_deliveries_creates_and_destroys_on_one_hypervisor(
    tmp_path,
):
    """Issue #1976 end to end through the consumer and the real sandbox. Delivery 1
    creates the VM on the first hypervisor, then fails (NAK, row CREATING). The admin
    points the template at the second hypervisor and fixes the recipe's knob. Delivery 2
    creates on the row's hypervisor (the same VM, by the determinism contract), never on
    the new one; teardown destroys it there, and the second hypervisor's record was
    never written. Before the fix delivery 2 created on the second hypervisor and
    teardown destroyed on the first, so the second's VM survived."""
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    (recipe_dir / "driver.py").write_text(_PER_HYPERVISOR_RECIPE)
    state_dir = tmp_path / "hypervisors"
    state_dir.mkdir()
    vm = f"vm-{REQUEST_ID}"

    def reader(template):
        return _two_hypervisors(template=template).replace(client=AsyncMock())

    before = _per_hypervisor_template(state_dir, HYPERVISOR_ID, "fail_after_create")
    after = _per_hypervisor_template(state_dir, MOVED_HV_ID, "")

    with ExitStack() as stack:
        for p in _stateful_patches(recipe_dir):
            stack.enter_context(p)
        first = await process_reservation_message(
            _delivery(1),
            MagicMock(),
            partial(handle_reservation_event, reader=reader(before)),
            _db_session_factory(),
        )
        assert first == "nak"
        assert _vms_on(state_dir, HYPERVISOR_DATA) == {vm: f"id-{vm}"}
        [row] = await _rows()
        assert (row.status, str(row.hypervisor_id), row.instance_ref) == (
            "CREATING",
            HYPERVISOR_ID,
            None,
        )

        second = await process_reservation_message(
            _delivery(2),
            MagicMock(),
            partial(handle_reservation_event, reader=reader(after)),
            _db_session_factory(),
        )
        assert second == "ack"
        assert _vms_on(state_dir, HYPERVISOR_DATA) == {vm: f"id-{vm}"}
        assert _vms_on(state_dir, MOVED_HV_DATA) is None
        [row] = await _rows()
        assert (row.status, str(row.hypervisor_id), row.instance_ref) == (
            "ACTIVE",
            HYPERVISOR_ID,
            f"id-{vm}",
        )

        await _execute_dynamic_teardown(RES_ID, USER_ID, _db_session_factory(), reader(after))

    assert _vms_on(state_dir, HYPERVISOR_DATA) == {}
    assert _vms_on(state_dir, MOVED_HV_DATA) is None
    assert (await _rows())[0].status == "DESTROYED"
    assert {str(r.device_id) for r in await _runs()} == {HYPERVISOR_ID}


# --- issues #2004 and #2005: the create's hold read (DYN-HOLD-3) ---
#
# After the create's ledger row is committed and before any recipe step, it reads the
# template and the row's hypervisor again with inventory holding both rows FOR SHARE.
# The space: the ledger state the delivery starts from (no row, a CREATING row, a
# CREATING row with a ref, an ACTIVE row without a device) x the hold read's answer (the
# same driver and hypervisor, another driver, another hypervisor, both, the template
# gone, the row's hypervisor gone, a read that raises).

NEW_DRIVER_ID = str(uuid.uuid4())
SAME_HOLD = {"driver_id": DRIVER_ID, "hypervisor_id": HYPERVISOR_ID, "hypervisor_found": True}
CHANGED_HOLDS = {
    "driver": {**SAME_HOLD, "driver_id": NEW_DRIVER_ID},
    "hypervisor": {**SAME_HOLD, "hypervisor_id": MOVED_HV_ID},
    "both": {**SAME_HOLD, "driver_id": NEW_DRIVER_ID, "hypervisor_id": MOVED_HV_ID},
}


def _held(answer):
    """A hold-read table giving `answer` (raised when an exception) for every key."""
    return always(answer)


async def _seed_hold_state(state):
    if state == "ACTIVE without device":
        await _seed_status("ACTIVE without device")
        return
    await _seed_on_row_hypervisor(state)


async def test_the_hold_read_follows_the_row_commit_and_precedes_every_recipe_step():
    """The hold read is made once, for the row's template and hypervisor, when the row
    is already committed as CREATING and no recipe call has run; the create then goes
    on and reports its device."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    seen = []

    async def _hold(key):
        async with TestSessionLocal() as db:
            rows = (await db.execute(select(DynamicInstance))).scalars().all()
        seen.append((key, [(str(r.request_id), r.status) for r in rows], list(calls)))
        return SAME_HOLD

    reader = _upstream().replace(recipe_holds=_hold)
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
        )

    assert seen == [((TEMPLATE_ID, HYPERVISOR_ID), [(REQUEST_ID, "CREATING")], [])]
    assert reader.reads_of("recipe_hold") == [(TEMPLATE_ID, HYPERVISOR_ID)]
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    assert [(r.status, str(r.device_id)) for r in await _rows()] == [("ACTIVE", DEVICE_ID)]


@pytest.mark.parametrize("state", ["CREATING", "CREATING with ref", "ACTIVE without device"])
async def test_a_redelivery_on_an_existing_row_makes_the_hold_read_on_the_rows_hypervisor(state):
    """A delivery that finds its row makes the hold read too, naming the row's
    hypervisor, which the template no longer names: the template's own hypervisor is
    compared with the delivery's first read of it, so the moved template is the same
    in both and the create goes on, on the row's hypervisor (DYN-CREATE-32)."""
    await _seed_hold_state(state)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _two_hypervisors()
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
        )

    assert reader.reads_of("recipe_hold") == [(TEMPLATE_ID, HYPERVISOR_ID)]
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    assert {c[2]["HERD_hypervisor_endpoint"] for c in calls} == {HYPERVISOR_DATA["endpoint"]}


@pytest.mark.parametrize("change", sorted(CHANGED_HOLDS))
@pytest.mark.parametrize("state", ["absent", "CREATING", "CREATING with ref"])
async def test_a_template_changed_before_the_hold_read_naks_before_any_recipe_step(
    state, change, caplog
):
    """The template's driver or hypervisor changed after the delivery read it: the
    create raises TransientUpstreamError (so the event is nacked) with no recipe call,
    no driver load, no device, and the row as it was, still naming the hypervisor of
    the first read; `dynamic_instance_template_changed_before_create` is logged."""
    await _seed_on_row_hypervisor(state)
    before = [(r.status, r.instance_ref, str(r.hypervisor_id)) for r in await _rows()]
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    load = AsyncMock(return_value="/tmp/recipe")
    create_dev = AsyncMock(return_value={"id": DEVICE_ID})
    reader = _upstream().replace(recipe_holds=_held(CHANGED_HOLDS[change]))
    with caplog.at_level("INFO"), ExitStack() as stack:
        stack.enter_context(patch("app.services.driver_loader.load_driver", new=load))
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute)
        )
        stack.enter_context(
            patch("app.services.nats_consumer._create_dynamic_device", new=create_dev)
        )
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )

    assert str(excinfo.value) == (
        f"template {TEMPLATE_ID} changed after request {REQUEST_ID} read it"
    )
    assert calls == []
    load.assert_not_awaited()
    create_dev.assert_not_awaited()
    after = [(r.status, r.instance_ref, str(r.hypervisor_id)) for r in await _rows()]
    assert after == (before or [("CREATING", None, HYPERVISOR_ID)])
    [record] = _formatted(caplog, "dynamic_instance_template_changed_before_create")
    assert record["request_id"] == REQUEST_ID
    assert record["template_id"] == TEMPLATE_ID


@pytest.mark.parametrize("change", ["driver", "hypervisor"])
async def test_the_redelivery_after_a_change_runs_every_step_with_one_driver_and_hypervisor(
    change,
):
    """The delivery that met the change nacks; the next one reads the changed template,
    its hold read agrees, and every recipe step of the row, the create and then the
    teardown, loads the template's new driver (a driver change) and acts on the row's
    hypervisor, the one the row was inserted with (a hypervisor change)."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK, "destroy_instance": DESTROY_OK})
    load = AsyncMock(return_value="/tmp/recipe")
    changed = (
        {**TEMPLATE_DATA, "driver_id": NEW_DRIVER_ID}
        if change == "driver"
        else {**TEMPLATE_DATA, "hypervisor_id": MOVED_HV_ID}
    )
    first = _two_hypervisors(template=TEMPLATE_DATA).replace(
        recipe_holds=_held(CHANGED_HOLDS[change])
    )
    after = _two_hypervisors(template=changed)
    with ExitStack() as stack:
        stack.enter_context(patch("app.services.driver_loader.load_driver", new=load))
        stack.enter_context(
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute)
        )
        stack.enter_context(
            patch(
                "app.services.nats_consumer._create_dynamic_device",
                new=AsyncMock(return_value={"id": DEVICE_ID}),
            )
        )
        stack.enter_context(
            patch(
                "app.services.nats_consumer._delete_dynamic_device",
                new=AsyncMock(return_value=True),
            )
        )
        stack.enter_context(
            patch("app.services.nats_consumer._post_provision_result_best_effort", new=AsyncMock())
        )
        with pytest.raises(TransientUpstreamError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=first
            )
        assert calls == []
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:2", reader=after
        )
        [row] = await _rows()
        await _execute_dynamic_teardown(RES_ID, USER_ID, _db_session_factory(), after)

    expected_driver = NEW_DRIVER_ID if change == "driver" else DRIVER_ID
    assert {str(c.args[1]) for c in load.await_args_list} == {expected_driver}
    assert [c[0] for c in calls] == [
        "login",
        "create_instance",
        "logout",
        "login",
        "destroy_instance",
        "logout",
    ]
    assert {c[2]["HERD_hypervisor_endpoint"] for c in calls} == {HYPERVISOR_DATA["endpoint"]}
    assert str(row.hypervisor_id) == HYPERVISOR_ID
    assert [r.status for r in await _rows()] == ["DESTROYED"]
    runs = await _runs()
    assert {str(run.device_id) for run in runs} == {HYPERVISOR_ID}
    assert {str(run.driver_id) for run in runs} == {expected_driver}


@pytest.mark.parametrize(
    "gone, hold, message",
    [
        ("template", None, f"template {TEMPLATE_ID} not found for request {REQUEST_ID}"),
        (
            "hypervisor",
            {**SAME_HOLD, "hypervisor_found": False},
            f"hypervisor {HYPERVISOR_ID} of the ledger row not found for request {REQUEST_ID}",
        ),
    ],
)
@pytest.mark.parametrize(
    "state, retired",
    [("absent", True), ("CREATING", True), ("CREATING with ref", False)],
)
async def test_a_template_or_hypervisor_deleted_before_the_hold_read_stops_the_create(
    gone, hold, message, state, retired, caplog
):
    """The template, or the row's hypervisor, was deleted after the delivery read it:
    the create raises the missing-resource PermanentEventError of DYN-CREATE-8 or
    DYN-CREATE-9 with no recipe call. A CREATING row with no ref and no device is
    retired to DESTROYED (no recipe step can have run for it); a row holding a ref is
    left as it was. `dynamic_instance_recipe_gone_before_create` says which."""
    await _seed_on_row_hypervisor(state)
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    reader = _upstream().replace(recipe_holds=_held(hold))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )

    assert str(excinfo.value) == message
    assert calls == []
    [row] = await _rows()
    assert row.status == ("DESTROYED" if retired else "CREATING")
    assert row.instance_ref == (None if state != "CREATING with ref" else "vm-100")
    [record] = _formatted(caplog, "dynamic_instance_recipe_gone_before_create")
    assert record["request_id"] == REQUEST_ID
    assert record["retired"] is retired
    assert record["hypervisor_id"] == HYPERVISOR_ID


async def test_a_retired_row_refuses_the_redelivery_with_no_recipe_call():
    """After the retire, a redelivery finds the row DESTROYED and is refused (DYN-CREATE-6)."""
    reader = _upstream().replace(recipe_holds=_held(None))
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(PermanentEventError):
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )
        await _handle_provision_requested(
            _event(), _db_session_factory(), dedupe_key="s:2", reader=_upstream()
        )
    assert calls == []
    assert [r.status for r in await _rows()] == ["DESTROYED"]


async def test_a_hold_read_that_fails_naks_before_any_recipe_step():
    """A hold read that raises TransientUpstreamError (inventory down, a 5xx, a token
    refusal, a lock wait past its bound) propagates: no recipe call, the row CREATING."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    failure = TransientUpstreamError(f"hold template {TEMPLATE_ID}: upstream 503")
    reader = _upstream().replace(recipe_holds=_held(failure))
    with ExitStack() as stack:
        for p in _create_patches(execute):
            stack.enter_context(p)
        with pytest.raises(TransientUpstreamError) as excinfo:
            await _handle_provision_requested(
                _event(), _db_session_factory(), dedupe_key="s:1", reader=reader
            )
    assert excinfo.value is failure
    assert calls == []
    assert [(r.status, r.instance_ref) for r in await _rows()] == [("CREATING", None)]


# The hold read through the consumer, on the real fetcher (DYN-HOLD-3): only the hold
# route's own 200 answer says a template or a hypervisor is gone. A 404 is a route that
# is not there (an inventory older than the hold route, during a split upgrade).

HOLD_PATH = f"/templates/{TEMPLATE_ID}/recipe-hold/{HYPERVISOR_ID}/internal"


def _row_columns(rows):
    return [
        {c.key: getattr(r, c.key) for c in DynamicInstance.__mapper__.column_attrs} for r in rows
    ]


@pytest.mark.parametrize(
    "body",
    [{"detail": "Not Found"}, b"404 page not found\n"],
    ids=["FastAPI's missing route", "the gateway's text"],
)
async def test_a_hold_read_404_naks_with_nothing_run_then_the_next_delivery_creates(body, caplog):
    """A delivery whose hold read meets a 404 (inventory without the hold route) is
    nacked with the backoff delay: no recipe call, no DLQ publish, no failure callback,
    no retire, and the committed row exactly as it was (CREATING, no ref, no device).
    The next delivery of the same message, against an inventory that has the route,
    goes on with that row and creates the instance."""
    from app.services.nats_consumer import NATS_NAK_BACKOFF_SECONDS

    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    posted = AsyncMock()
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    unexpected: list = []
    denied = {HOLD_PATH: (404, body)}

    def run_patches():
        patches = _create_patches(execute)
        patches.append(_inventory_transport(denied, unexpected))
        patches.append(patch("app.services.nats_consumer._post_provision_result", new=posted))
        return patches

    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in run_patches():
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()
    posted.assert_not_awaited()
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "nats_dlq_permanent" not in actions
    assert "dynamic_instance_recipe_gone_before_create" not in actions
    [nak] = [r for r in caplog.records if getattr(r, "action", None) == "nats_message_nak"]
    assert isinstance(nak.exc_info[1], TransientUpstreamError)
    assert str(nak.exc_info[1]) == f"hold template {TEMPLATE_ID}: upstream 404"
    assert calls == []
    first = _row_columns(await _rows())
    assert [(r["request_id"], r["status"], r["instance_ref"], r["device_id"]) for r in first] == [
        (uuid.UUID(REQUEST_ID), "CREATING", None, None)
    ]

    denied.clear()
    redelivery = _provision_msg(2)
    with ExitStack() as stack:
        for p in run_patches():
            stack.enter_context(p)
        result = await process_reservation_message(
            redelivery, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "ack"
    redelivery.nak.assert_not_awaited()
    js.publish.assert_not_awaited()
    assert [c[0] for c in calls] == ["login", "create_instance", "logout"]
    [row] = await _rows()
    assert (row.request_id, row.status, row.instance_ref, str(row.device_id)) == (
        uuid.UUID(REQUEST_ID),
        "ACTIVE",
        "vm-100",
        DEVICE_ID,
    )
    assert row.created_at == first[0]["created_at"]
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["succeeded"] is True
    assert unexpected == []


@pytest.mark.parametrize("gone", ["template", "hypervisor"])
async def test_the_hold_routes_own_gone_answer_retires_the_row_and_dead_letters(gone, caplog):
    """The hold route's 200 that says the template (`template_found` false) or the
    row's hypervisor (`hypervisor_found` false) is gone, read by the real fetcher:
    the row, which no recipe step ran for, is retired and the create is dead-lettered
    on its first delivery with no recipe call."""
    calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    js = MagicMock()
    js.publish = AsyncMock()
    msg = _provision_msg(1)
    unexpected: list = []
    if gone == "template":
        answer = {
            "template_found": False,
            "driver_id": None,
            "hypervisor_id": None,
            "hypervisor_found": True,
        }
    else:
        answer = {
            "template_found": True,
            "driver_id": TEMPLATE_DATA["driver_id"],
            "hypervisor_id": TEMPLATE_DATA["hypervisor_id"],
            "hypervisor_found": False,
        }
    patches = _create_patches(execute)
    patches.append(_inventory_transport({HOLD_PATH: (200, answer)}, unexpected))
    patches.append(patch("app.services.nats_consumer._post_provision_result", new=AsyncMock()))
    with caplog.at_level("INFO"), ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await process_reservation_message(
            msg, js, handle_reservation_event, _db_session_factory()
        )

    assert result == "dlq"
    msg.nak.assert_not_awaited()
    assert calls == []
    assert [(r.status, r.instance_ref, r.device_id) for r in await _rows()] == [
        ("DESTROYED", None, None)
    ]
    [record] = _formatted(caplog, "dynamic_instance_recipe_gone_before_create")
    assert record["retired"] is True
    assert unexpected == []
