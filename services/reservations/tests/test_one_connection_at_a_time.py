"""A request takes no second pooled connection while its own session is in a
transaction (issue #2013).

A writer commits and then refreshes the row it answers with, which opens a
transaction again and keeps the session's pooled connection. A later step that opens a
session of its own (the overlap report's ledger lookup, RES-CONFLICT-10; the fork
create and the fork prune storing their outcome; the purpose classifier) then needs a
second connection from the same pool, and a burst of such requests that fills the pool
waits out `pool_timeout`. Each request ends its transaction first.

Every path here runs through its real route. The harness database is one shared
in-memory SQLite connection, so nothing can wait for a connection here; what is
asserted is the state that would make it wait on a pool: `in_transaction()` of the
request's own session at the moment each other session is opened. Both ways the app
opens one are recorded, by the name of the function that opens it: the module-level
`AsyncSessionLocal`, and `AsyncSession(db.bind)` in the report. The wait itself, on a
real pool, is in test_one_connection_at_a_time_live_pg.py.
"""

import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers import purpose_review
from app.routers.reservations import bearer_scheme
from app.services import fork_device_set, purpose_service
from app.services import reservation_service as svc
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests._fork_stand_in import TakingNumbers
from tests._harness import override_bearer

SVC = "app.services.reservation_service"
ROUTER = "app.routers.reservations"
OWNER = uuid.uuid4()
TOKEN = "internal-token-of-this-test"
H = timedelta(hours=1)
# D is judged shared by the writer's first read and exclusive by every later one; E is
# always exclusive.
D, E = sorted((uuid.uuid4() for _ in range(2)), key=str)
OVERLAP = "reservation_exclusive_hold_overlap"
RECHECK_FAILED = "reservation_exclusive_recheck_failed"


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class Sessions:
    """The request's own session, and every other session opened while it runs.

    `opened` holds (the function that opened it, whether the request's session was in
    a transaction at that moment); `lookups` holds the same flag at each ledger lookup
    that ran in another session than the request's; `at_the_end` is the flag when the
    route has answered."""

    def __init__(self):
        self.request: AsyncSession | None = None
        self.opened: list[tuple[str, bool]] = []
        self.lookups: list[bool] = []
        self.at_the_end: bool | None = None

    async def get_db(self):
        async with AsyncSessionLocal() as session:
            self.request = session
            yield session
            self.at_the_end = session.in_transaction()

    def _recorded(self, make):
        def open_session(*args, **kwargs):
            assert self.request is not None
            opener = sys._getframe(1).f_code.co_name
            self.opened.append((opener, self.request.in_transaction()))
            return make(*args, **kwargs)

        return open_session

    def _recorded_lookup(self, real):
        async def lookup(db, *args, **kwargs):
            if db is not self.request:
                self.lookups.append(self.request.in_transaction())
            return await real(db, *args, **kwargs)

        return lookup

    @property
    def openers(self):
        return [name for name, _ in self.opened]


@pytest.fixture
def sessions(monkeypatch):
    seen = Sessions()
    monkeypatch.setattr(svc, "AsyncSessionLocal", seen._recorded(AsyncSessionLocal))
    monkeypatch.setattr(fork_device_set, "AsyncSessionLocal", seen._recorded(AsyncSessionLocal))
    monkeypatch.setattr(purpose_service, "AsyncSessionLocal", seen._recorded(AsyncSessionLocal))
    monkeypatch.setattr(purpose_review, "AsyncSessionLocal", seen._recorded(AsyncSessionLocal))
    monkeypatch.setattr(svc, "AsyncSession", seen._recorded(AsyncSession))
    monkeypatch.setattr(svc, "_holding_windows", seen._recorded_lookup(svc._holding_windows))
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    return seen


@pytest.fixture
def client(sessions):
    app.dependency_overrides[get_db] = sessions.get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


class Inventory:
    """D shared on the first read and exclusive after, every other device exclusive;
    the batch read of a user's writer and the per-device read of the provision result.
    `d_again` holds whether the request's session was in a transaction at each read of D
    alone after the first: the report's read again."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.reads = 0
        self.d_again: list[bool] = []

    async def __call__(self, ids, token=None):
        self.reads += 1
        if self.reads > 1 and [str(d) for d in ids] == [str(D)]:
            self.d_again.append(self.sessions.request.in_transaction())
        return [
            {
                "id": str(d),
                "name": f"dev-{str(d)[:8]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": not (d == D and self.reads == 1),
            }
            for d in ids
        ]


@pytest.fixture(autouse=True)
def peers(sessions):
    """Inventory and cabling faked at reservations' own call helpers."""
    inventory = Inventory(sessions)
    with (
        patch(f"{SVC}._fetch_devices", new=inventory),
        patch(f"{SVC}._fetch_devices_best_effort", new=inventory),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{SVC}._validate_topology_connectivity", new=AsyncMock(return_value=None)),
        patch(f"{SVC}.require_stored_topology", new=AsyncMock()),
        patch(f"{SVC}._validate_dynamic_requests", new=AsyncMock()),
        patch(f"{SVC}._create_reservation_fork", new=AsyncMock(return_value=1)),
    ):
        yield inventory


async def _insert(devices, start, end, *, status=ReservationStatus.PENDING, dynamic=False, **kw):
    rid = uuid.uuid4()
    async with AsyncSessionLocal() as s:
        row = Reservation(
            id=rid,
            user_id=OWNER,
            device_ids=[str(d) for d in devices],
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start,
            end_time=end,
            status=status,
            **kw,
        )
        if dynamic:
            row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
        s.add(row)
        await s.commit()
    return rid


async def _row(rid):
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


async def _outbox_subjects(rid):
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(select(OutboxEvent))).scalars().all()
    return sorted(e.subject for e in rows if e.payload.get("reservation_id") == str(rid))


def _body(devices, start, end, **extra):
    return {
        "device_ids": [str(d) for d in devices],
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "purpose": "t",
        **extra,
    }


# --- the five writer paths that report ----------------------------------------------
#
# Each returns (response, the row's id, the row's status, the functions that opened a
# session of their own in order, the outbox subjects the request staged). D is held by
# another reservation over the writer's window, so each report reaches its lookup.


async def _future_create(client):
    await _insert([D], NOW + 2 * H, NOW + 3 * H)
    resp = await client.post("/", json=_body([D], NOW + 2 * H, NOW + 3 * H))
    return resp, 201, "PENDING", ["_report_overlaps"], []


async def _present_create(client):
    await _insert([D], NOW, NOW + H)
    topology = str(uuid.uuid4())
    resp = await client.post("/", json=_body([D, E], NOW, NOW + H, topology_id=topology))
    fork = ["_record_wiring_refusal", "_create_reservation_fork_best_effort"]
    events = ["herd.reservations.created", "herd.reservations.wiring_changed"]
    return resp, 201, "ACTIVE", [*fork, "_report_overlaps"], events


async def _present_dynamic_create(client):
    await _insert([D], NOW, NOW + H)
    asked = [{"template_id": str(uuid.uuid4())}]
    resp = await client.post("/", json=_body([D, E], NOW, NOW + H, dynamic_requests=asked))
    events = ["herd.reservations.provision_requested"]
    return resp, 201, "PENDING_PROVISION", ["_report_overlaps"], events


async def _patch(client):
    """Adds D and an exclusive device and removes E from an ACTIVE row, so the edit reserves
    the exclusive one, and owes a prune and a release."""
    keep, added = uuid.uuid4(), uuid.uuid4()
    mine = await _insert([E, keep], NOW, NOW + 3 * H, status=ReservationStatus.ACTIVE)
    await _insert([D], NOW + 2 * H, NOW + 3 * H)
    pruned = httpx.Response(200, json={"changed": True, "version_number": 2, "released": []})
    with patch(f"{SVC}._cabling_fork_call", new=TakingNumbers(AsyncMock(return_value=pruned))):
        resp = await client.patch(f"/{mine}", json={"device_ids": [str(keep), str(D), str(added)]})
    own = [
        "_hold_added_devices_after_edit",
        "device_set_to_send",
        "_devices_marked_for_a_prune",
        "_prune_removed_devices_from_fork",
        "_clear_pending_fork_prune",
        "_release_exclusive_devices_best_effort",
    ]
    events = ["herd.reservations.updated", "herd.reservations.wiring_changed"]
    return resp, 200, "ACTIVE", [*own, "_report_overlaps"], events


async def _provision_result(client):
    mine = await _insert(
        [E],
        NOW,
        NOW + 5 * H,
        status=ReservationStatus.PENDING_PROVISION,
        dynamic=True,
        topology_id=uuid.uuid4(),
    )
    await _insert([D], NOW + H, NOW + 2 * H)
    resp = await client.post(
        f"/internal/{mine}/provision-result",
        json={"succeeded": True, "device_ids": [str(D)]},
        headers={"X-Internal-Token": TOKEN},
    )
    fork = ["_record_wiring_refusal", "_create_reservation_fork_best_effort"]
    events = ["herd.reservations.created", "herd.reservations.wiring_changed"]
    return resp, 200, "ACTIVE", [*fork, "_report_overlaps"], events


WRITERS = [
    pytest.param(_future_create, id="future_create"),
    pytest.param(_present_create, id="present_create"),
    pytest.param(_present_dynamic_create, id="present_dynamic_create"),
    pytest.param(_patch, id="patch"),
    pytest.param(_provision_result, id="provision_result"),
]


def _actions(caplog, action):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


async def _assert_the_answer(resp, code, status):
    """The answer equals the committed row, and returns the row's id."""
    assert resp.status_code == code, resp.text
    answer = resp.json()
    rid = uuid.UUID(answer.get("reservation_id") or answer["id"])
    row = await _row(rid)
    assert answer["status"] == status == row.status.value
    if "device_ids" in answer:
        assert set(answer["device_ids"]) == {str(d) for d in row.device_ids}
        assert len(answer["dynamic_requests"]) == len(row.dynamic_requests)
    return rid


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_is_in_no_transaction_when_the_reports_lookup_runs(
    writer, client, sessions, caplog
):
    with caplog.at_level(logging.WARNING, logger=svc.logger.name):
        resp, code, status, _, _ = await writer(client)
    assert sessions.lookups == [False]
    rid = await _assert_the_answer(resp, code, status)
    [report] = _actions(caplog, OVERLAP)
    assert (report.reservation_id, report.device_id) == (str(rid), str(D))
    assert _actions(caplog, RECHECK_FAILED) == []


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_is_in_no_transaction_when_the_report_reads_the_devices_again(
    writer, client, peers
):
    """The transaction ends before the read again, not only before the lookup after it:
    that read waits on inventory, and the connection is back in the pool meanwhile."""
    resp, code, _, _, _ = await writer(client)
    assert resp.status_code == code, resp.text
    assert peers.d_again == [False]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_is_in_no_transaction_whenever_another_session_is_opened(
    writer, client, sessions
):
    """The report and every step before it that opens a session of its own; the answer
    is then built without the session opening a transaction again, and the request
    stages each event it owes once."""
    resp, code, status, openers, events = await writer(client)
    assert sessions.opened == [(name, False) for name in openers]
    assert sessions.at_the_end is False
    rid = await _assert_the_answer(resp, code, status)
    assert await _outbox_subjects(rid) == events


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_transaction_that_cannot_be_ended_changes_no_answer_and_skips_no_step(
    writer, client, sessions, caplog
):
    """The connection is lost after the writer's commit: ending the transaction raises,
    is logged by class name alone, and the writer does and answers all it would have."""
    from sqlalchemy.exc import OperationalError

    secret = "connection to 10.9.8.7 lost"
    real_end = svc._end_read_transaction

    async def lost(db):
        failing = AsyncMock(side_effect=OperationalError("COMMIT", {}, Exception(secret)))
        with patch.object(db, "commit", new=failing):
            await real_end(db)

    with (
        patch(f"{SVC}._end_read_transaction", new=lost),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        resp, code, status, openers, events = await writer(client)
    rid = await _assert_the_answer(resp, code, status)
    assert sessions.openers == openers
    assert await _outbox_subjects(rid) == events
    assert len(_actions(caplog, OVERLAP)) == 1
    failures = _actions(caplog, "read_transaction_end_failed")
    assert failures and {r.error_class for r in failures} == {"OperationalError"}
    for record in caplog.records:
        assert secret not in " ".join(map(repr, vars(record).values()))
        assert record.exc_info is None


# --- the other request paths that open a session of their own ------------------------


@pytest.mark.parametrize("status_code", [201, 409])
async def test_a_fork_read_that_creates_the_fork_is_in_no_transaction_when_it_stores_the_outcome(
    status_code, client, sessions
):
    mine = await _insert([E], NOW, NOW + H, status=ReservationStatus.ACTIVE)
    answers = [
        httpx.Response(404, json={"detail": "Fork not found"}),
        httpx.Response(200, json={"version_number": 1}),
    ]
    created = httpx.Response(status_code, json={"detail": "no"})
    with (
        patch(f"{ROUTER}._cabling_fork_call", new=AsyncMock(side_effect=answers)),
        patch(f"{SVC}._cabling_fork_call", new=AsyncMock(return_value=created)),
    ):
        resp = await client.get(f"/{mine}/fork")
    assert resp.status_code == (200 if status_code == 201 else 503), resp.text
    assert sessions.opened == [("device_set_to_send", False), ("_record_wiring_refusal", False)]


@pytest.mark.parametrize("outcome", ["ok", "failed"])
async def test_an_on_demand_classification_is_in_no_transaction_when_the_classifier_runs(
    outcome, client, sessions
):
    mine = await _insert(
        [E],
        NOW - 3 * H,
        NOW - H,
        status=ReservationStatus.COMPLETED,
        purpose_classify_requested_at=NOW - H,
    )
    suggestion = {
        "distribution": [{"category": "qa_regression", "probability": 0.9}],
        "top_category": "qa_regression",
        "pass": "end",
        "model": "test-model",
        "rationale": "r",
        "generated_at": NOW.isoformat(),
        "signals_used": ["purpose_text"],
    }
    answer = httpx.Response(200, json=suggestion) if outcome == "ok" else httpx.Response(422)
    with patch("app.services.purpose_service.call_service", new=AsyncMock(return_value=answer)):
        resp = await client.post(f"/admin/purpose-review/{mine}/classify")
    assert resp.status_code == 200, resp.text
    assert resp.json()["outcome"] == outcome
    # The answer is read after the classifier committed, in a session of the route's own.
    assert resp.json()["purpose_suggestion"] == (suggestion if outcome == "ok" else None)
    second = "_store_suggestion" if outcome == "ok" else "_bump_purpose_classify_attempts"
    openers = ["_classify_payload", second, "trigger_purpose_classify"]
    assert sessions.opened == [(name, False) for name in openers]
    assert sessions.at_the_end is False
