"""The holder's long-running test declaration (issue #1943, RES-LONGRUN-1 to
RES-LONGRUN-6).

`PUT /{id}/long-running` declares (or re-declares) and `DELETE /{id}/long-running`
clears. Owner only for every role; PENDING or ACTIVE only; one conditional UPDATE that
writes the two declaration columns and nothing else. Every test seeds a second
reservation that must not change (the same owner's other row, or another owner's), so
a write that lost its id or owner filter shows.
"""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services import reservation_service
from app.services.reservation_service import (
    LONG_RUNNING_STATUS_REFUSAL,
    LONG_RUNNING_STATUSES,
    stored_long_running_note,
)
from herd_common.column_text import nul_text_refusal
from sqlalchemy import Update, select, update

from tests._harness import TestSessionLocal

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
SVC = "app.services.reservation_service"
REFUSAL = {"detail": LONG_RUNNING_STATUS_REFUSAL}
NOT_FOUND = {"detail": "Reservation not found"}

# Every status, classified: may the holder declare or clear in it? A status added to
# ReservationStatus fails test_every_status_is_classified until it is listed here.
ALLOWED = {
    ReservationStatus.PENDING: True,
    ReservationStatus.ACTIVE: True,
    ReservationStatus.PENDING_PROVISION: False,
    ReservationStatus.COMPLETED: False,
    ReservationStatus.CANCELLED: False,
    ReservationStatus.FAILED: False,
}
FIXED_UPDATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
EARLIER = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _payload(sub: uuid.UUID, role: str = "user") -> dict:
    return {"sub": str(sub), "username": f"u-{role}", "role": role}


async def _insert(
    *,
    owner: uuid.UUID = OWNER,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    declared_at: datetime | None = None,
    note: str | None = None,
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=owner,
                owner_name="owner",
                device_ids=[uuid.uuid4()],
                topology_type=TopologyType.PHYSICAL,
                purpose="soak",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=2),
                status=status,
                long_running_declared_at=declared_at,
                long_running_note=note,
            )
        )
        await s.commit()
        # A fixed updated_at, so a test can see that the write left it alone.
        await s.execute(
            update(Reservation).where(Reservation.id == rid).values(updated_at=FIXED_UPDATED_AT)
        )
        await s.commit()
    return rid


async def _row(rid: uuid.UUID) -> Reservation:
    async with TestSessionLocal() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


def _as_utc(value: datetime | None) -> datetime | None:
    # SQLite hands a stored timestamp back naive.
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


async def _state(rid: uuid.UUID) -> tuple:
    row = await _row(rid)
    return (
        row.status,
        _as_utc(row.long_running_declared_at),
        row.long_running_note,
        _as_utc(row.updated_at),
        row.purpose,
        row.modified_by,
    )


def test_every_status_is_classified():
    assert set(ALLOWED) == set(ReservationStatus)
    assert LONG_RUNNING_STATUSES == {s for s, allowed in ALLOWED.items() if allowed}


# --- RES-LONGRUN-2: the status gate -------------------------------------------------


@pytest.mark.parametrize("status", list(ReservationStatus), ids=lambda s: s.value)
async def test_set_is_allowed_only_on_a_pending_or_active_reservation(make_client, status):
    rid = await _insert(status=status)
    bystander = await _insert(status=status)
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": "soak run"})
    if ALLOWED[status]:
        assert resp.status_code == 200
        assert resp.json()["long_running_note"] == "soak run"
        assert resp.json()["long_running_declared_at"] is not None
        row = await _row(rid)
        assert row.long_running_note == "soak run"
        assert row.long_running_declared_at is not None
    else:
        assert (resp.status_code, resp.json()) == (409, REFUSAL)
        assert await _state(rid) == before
    assert (await _row(bystander)).long_running_declared_at is None


@pytest.mark.parametrize("status", list(ReservationStatus), ids=lambda s: s.value)
async def test_clear_is_allowed_only_on_a_pending_or_active_reservation(make_client, status):
    rid = await _insert(status=status, declared_at=EARLIER, note="kept")
    bystander = await _insert(status=status, declared_at=EARLIER, note="bystander")
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        resp = await client.delete(f"/{rid}/long-running")
    if ALLOWED[status]:
        assert resp.status_code == 200
        body = resp.json()
        assert (body["long_running_declared_at"], body["long_running_note"]) == (None, None)
        row = await _row(rid)
        assert (row.long_running_declared_at, row.long_running_note) == (None, None)
    else:
        assert (resp.status_code, resp.json()) == (409, REFUSAL)
        assert await _state(rid) == before
    bystander_row = await _row(bystander)
    assert (_as_utc(bystander_row.long_running_declared_at), bystander_row.long_running_note) == (
        EARLIER,
        "bystander",
    )


# --- RES-LONGRUN-3: what a set writes -----------------------------------------------


async def test_a_first_set_stamps_the_request_clock(make_client):
    rid = await _insert()
    before = datetime.now(timezone.utc)
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": "traffic run"})
    after = datetime.now(timezone.utc)
    assert resp.status_code == 200
    declared = _as_utc((await _row(rid)).long_running_declared_at)
    assert before <= declared <= after


async def test_a_second_set_keeps_the_first_time_and_replaces_the_note(make_client):
    rid = await _insert(declared_at=EARLIER, note="first")
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": "second"})
    assert resp.status_code == 200
    row = await _row(rid)
    assert (_as_utc(row.long_running_declared_at), row.long_running_note) == (EARLIER, "second")
    assert datetime.fromisoformat(resp.json()["long_running_declared_at"]).replace(
        tzinfo=timezone.utc
    ) == EARLIER.replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("body", [{"note": None}, {}], ids=["null", "absent"])
async def test_a_set_without_a_note_clears_only_the_note(make_client, body):
    rid = await _insert(declared_at=EARLIER, note="first")
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json=body)
    assert resp.status_code == 200
    row = await _row(rid)
    assert (_as_utc(row.long_running_declared_at), row.long_running_note) == (EARLIER, None)


@pytest.mark.parametrize("note", ["", " ", "   ", "\t\n ", "　"])
async def test_an_empty_or_whitespace_note_is_stored_as_null(make_client, note):
    rid = await _insert()
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": note})
    assert resp.status_code == 200
    row = await _row(rid)
    assert row.long_running_note is None
    assert row.long_running_declared_at is not None
    assert resp.json()["long_running_note"] is None


@pytest.mark.parametrize(
    "note",
    [" padded ", "x" * 200, "é" * 200, "<b>not markup</b>", "line one\nline two"],
    ids=["padded", "200-ascii", "200-two-byte", "markup", "newline"],
)
async def test_a_note_is_stored_exactly_as_given(make_client, note):
    rid = await _insert()
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": note})
    assert resp.status_code == 200
    assert (await _row(rid)).long_running_note == note
    assert resp.json()["long_running_note"] == note


@pytest.mark.parametrize("note", ["x" * 201, "é" * 201, " " * 201])
async def test_a_note_of_201_characters_is_a_422_and_writes_nothing(make_client, note):
    rid = await _insert()
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": note})
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": [
            {
                "type": "string_too_long",
                "loc": ["body", "note"],
                "msg": "String should have at most 200 characters",
            }
        ]
    }
    assert await _state(rid) == before


@pytest.mark.parametrize("note", ["\x00", "soak\x00", "\x00soak"])
async def test_a_nul_in_the_note_is_a_422_and_writes_nothing(make_client, note):
    rid = await _insert()
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        resp = await client.put(f"/{rid}/long-running", json={"note": note})
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "note"))
    assert await _state(rid) == before


@pytest.mark.parametrize(
    ("note", "stored"),
    [(None, None), ("", None), (" \t", None), (" a ", " a "), ("a", "a")],
)
def test_stored_long_running_note(note, stored):
    assert stored_long_running_note(note) == stored


# --- RES-LONGRUN-4: one UPDATE of the two columns and nothing else ---------------


async def test_a_set_and_a_clear_write_no_other_column(make_client):
    rid = await _insert(declared_at=EARLIER, note="first")
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        assert (await client.put(f"/{rid}/long-running", json={"note": "x"})).status_code == 200
        after_set = await _state(rid)
        assert (await client.delete(f"/{rid}/long-running")).status_code == 200
    after_clear = await _state(rid)
    # status, updated_at, purpose, modified_by unchanged by either write.
    assert (after_set[0],) + after_set[3:] == (before[0],) + before[3:]
    assert (after_clear[0],) + after_clear[3:] == (before[0],) + before[3:]


async def test_the_write_is_a_conditional_update_on_id_owner_and_status():
    """The statement itself, compiled: the WHERE names the id, the owner, and the
    status set, and the SET names only the two columns and updated_at."""
    seen: list = []
    real_execute = reservation_service.AsyncSession.execute

    async def spy(self, statement, *args, **kwargs):
        seen.append(statement)
        return await real_execute(self, statement, *args, **kwargs)

    rid = await _insert()
    with patch.object(reservation_service.AsyncSession, "execute", spy):
        async with TestSessionLocal() as db:
            await reservation_service.declare_long_running(db, rid, OWNER, "n")
    updates = [s for s in seen if getattr(s, "is_dml", False) and s.is_update]
    assert len(updates) == 1
    sql = str(updates[0].compile(compile_kwargs={"literal_binds": False}))
    where = sql.split("WHERE", 1)[1]
    assert "reservations.id = " in where
    assert "reservations.user_id = " in where
    assert "reservations.status IN " in where
    set_clause = sql.split("SET", 1)[1].split("WHERE", 1)[0]
    assert sorted(re.findall(r"(\w+)=", set_clause)) == [
        "long_running_declared_at",
        "long_running_note",
        "updated_at",
    ]


async def test_a_row_that_left_the_status_before_the_write_is_refused_and_unchanged():
    """The status is judged by the UPDATE, not by a read before it: a row a release
    completed after the caller saw it ACTIVE is refused with nothing written."""
    rid = await _insert()
    async with TestSessionLocal() as other:
        await other.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(status=ReservationStatus.COMPLETED)
        )
        await other.commit()
    async with TestSessionLocal() as db:
        with pytest.raises(reservation_service.LongRunningStatusRefused):
            await reservation_service.declare_long_running(db, rid, OWNER, "late")
    row = await _row(rid)
    assert (row.status, row.long_running_declared_at) == (ReservationStatus.COMPLETED, None)


async def test_a_row_passing_through_provisioning_is_written_on_the_next_attempt():
    """A miss whose read finds the caller's row back in an allowed status (the sweep's
    activation took it through PENDING_PROVISION) runs the UPDATE again."""
    rid = await _insert(status=ReservationStatus.PENDING_PROVISION)
    real_execute = reservation_service.AsyncSession.execute
    updates = 0

    async def flip_after_first_miss(self, statement, *args, **kwargs):
        nonlocal updates
        result = await real_execute(self, statement, *args, **kwargs)
        if getattr(statement, "is_dml", False) and statement.is_update and updates == 0:
            updates += 1
            await real_execute(
                self,
                update(Reservation)
                .where(Reservation.id == rid)
                .values(status=ReservationStatus.ACTIVE),
            )
        return result

    with patch.object(reservation_service.AsyncSession, "execute", flip_after_first_miss):
        async with TestSessionLocal() as db:
            reservation = await reservation_service.declare_long_running(db, rid, OWNER, "n")
    assert reservation is not None
    row = await _row(rid)
    assert (row.status, row.long_running_note) == (ReservationStatus.ACTIVE, "n")


async def test_a_row_that_never_settles_is_refused_after_the_attempts():
    """The conditional UPDATE alone is wrapped, and a SEPARATE session moves the row:
    to PENDING_PROVISION just before each UPDATE (so it matches nothing) and to
    PENDING just after it (so whatever read decides the miss finds an allowed status
    and runs the UPDATE again). Nothing here depends on how that read is written."""
    rid = await _insert(status=ReservationStatus.PENDING_PROVISION)
    real_execute = reservation_service.AsyncSession.execute
    attempts = 0

    async def move_row_to(status: ReservationStatus) -> None:
        async with TestSessionLocal() as other:
            await real_execute(
                other,
                update(Reservation).where(Reservation.id == rid).values(status=status),
            )
            await other.commit()

    async def around_the_update(self, statement, *args, **kwargs):
        nonlocal attempts
        if not isinstance(statement, Update):
            return await real_execute(self, statement, *args, **kwargs)
        attempts += 1
        await move_row_to(ReservationStatus.PENDING_PROVISION)
        result = await real_execute(self, statement, *args, **kwargs)
        await move_row_to(ReservationStatus.PENDING)
        return result

    with patch.object(reservation_service.AsyncSession, "execute", around_the_update):
        async with TestSessionLocal() as db:
            with pytest.raises(reservation_service.LongRunningStatusRefused):
                await reservation_service.declare_long_running(db, rid, OWNER, "n")
    # Three attempts in all (RES-LONGRUN-4), pinned as a number so changing the limit fails.
    assert attempts == 3
    assert (await _row(rid)).long_running_declared_at is None


# --- RES-LONGRUN-5: clear is idempotent -------------------------------------------


async def test_clear_on_an_undeclared_reservation_answers_200_and_changes_nothing(make_client):
    rid = await _insert()
    before = await _state(rid)
    async with make_client(_payload(OWNER)) as client:
        first = await client.delete(f"/{rid}/long-running")
        second = await client.delete(f"/{rid}/long-running")
    assert (first.status_code, second.status_code) == (200, 200)
    assert await _state(rid) == before
    assert first.json()["long_running_declared_at"] is None


# --- RES-LONGRUN-1: owner only, the 404 shape -------------------------------------


@pytest.mark.parametrize("role", ["user", "admin", "superadmin"])
@pytest.mark.parametrize("method", ["put", "delete"])
async def test_anyone_but_the_owner_gets_404_and_changes_nothing(make_client, role, method):
    rid = await _insert(declared_at=EARLIER, note="owner's")
    before = await _state(rid)
    async with make_client(_payload(OTHER, role)) as client:
        kwargs = {"json": {"note": "not mine"}} if method == "put" else {}
        resp = await client.request(method.upper(), f"/{rid}/long-running", **kwargs)
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert await _state(rid) == before


@pytest.mark.parametrize("status", list(ReservationStatus), ids=lambda s: s.value)
@pytest.mark.parametrize("method", ["put", "delete"])
async def test_a_non_owner_learns_nothing_of_the_status(make_client, status, method):
    """The owner check comes before the status check: a terminal row answers a
    non-owner the same 404 an unknown id does, never the 409."""
    rid = await _insert(owner=OTHER, status=status)
    async with make_client(_payload(OWNER, "admin")) as client:
        kwargs = {"json": {"note": "x"}} if method == "put" else {}
        resp = await client.request(method.upper(), f"/{rid}/long-running", **kwargs)
        unknown = await client.request(method.upper(), f"/{uuid.uuid4()}/long-running", **kwargs)
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert (unknown.status_code, unknown.json()) == (404, NOT_FOUND)


async def test_the_owner_writes_only_their_named_reservation(make_client):
    rid = await _insert()
    mine_too = await _insert()
    theirs = await _insert(owner=OTHER)
    async with make_client(_payload(OWNER)) as client:
        assert (await client.put(f"/{rid}/long-running", json={"note": "n"})).status_code == 200
    assert (await _row(rid)).long_running_note == "n"
    for other in (mine_too, theirs):
        row = await _row(other)
        assert (row.long_running_declared_at, row.long_running_note) == (None, None)


# --- the note is never logged ------------------------------------------------------


async def test_the_note_is_never_logged(make_client, caplog):
    note = "marker-1943-" + uuid.uuid4().hex
    rid = await _insert()
    with caplog.at_level(logging.DEBUG):
        async with make_client(_payload(OWNER)) as client:
            await client.put(f"/{rid}/long-running", json={"note": note})
            await client.put(f"/{rid}/long-running", json={"note": note + "x" * 200})
            await client.delete(f"/{rid}/long-running")
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "reservation_long_running_declared" in actions
    assert "reservation_long_running_cleared" in actions
    # The database driver's own DEBUG lines echo bound parameters (aiosqlite here),
    # as they do for every column; what this service and the shared code log, at any
    # level, and every record at INFO or above, never carries the note.
    judged = [
        r for r in caplog.records if r.levelno >= logging.INFO or r.name.startswith(("app", "herd"))
    ]
    assert judged
    for record in judged:
        assert note not in record.getMessage()
        assert note not in repr(record.__dict__)


# --- RES-LONGRUN-6: carried wherever a reservation is answered ---------------------


@pytest.fixture
def inventory():
    with (
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{SVC}._fetch_devices", new=AsyncMock(return_value=[])),
        patch(f"{SVC}._fetch_devices_best_effort", new=AsyncMock(return_value=[])),
        patch(f"{SVC}._archive_reservation_fork_best_effort", new=AsyncMock()),
    ):
        yield


def _declared(body: dict, rid: uuid.UUID) -> tuple:
    assert body["id"] == str(rid)
    return (
        datetime.fromisoformat(body["long_running_declared_at"]).replace(tzinfo=timezone.utc),
        body["long_running_note"],
    )


async def test_every_reservation_answer_carries_the_declaration(make_client, inventory):
    rid = await _insert(declared_at=EARLIER, note="carried")
    plain = await _insert()
    expected = (EARLIER, "carried")
    now = datetime.now(timezone.utc)
    window = {
        "range_start": (now - timedelta(days=1)).isoformat(),
        "range_end": (now + timedelta(days=1)).isoformat(),
    }
    async with make_client(_payload(OWNER)) as client:
        assert _declared((await client.get(f"/{rid}")).json(), rid) == expected
        items = (await client.get("/")).json()["items"]
        by_id = {i["id"]: i for i in items}
        assert _declared(by_id[str(rid)], rid) == expected
        assert by_id[str(plain)]["long_running_declared_at"] is None
        assert by_id[str(plain)]["long_running_note"] is None
        patched = await client.patch(f"/{rid}", json={"purpose": "renamed"})
        assert _declared(patched.json(), rid) == expected
        category = await client.patch(f"/{rid}/purpose-category", json={"purpose_category": None})
        assert _declared(category.json(), rid) == expected
    async with make_client(_payload(OTHER, "admin")) as admin:
        calendar = {i["id"]: i for i in (await admin.get("/calendar", params=window)).json()}
        assert _declared(calendar[str(rid)], rid) == expected
        every = (await admin.get("/", params={"all": "true"})).json()["items"]
        listed = {i["id"]: i for i in every}
        assert _declared(listed[str(rid)], rid) == expected
    async with make_client(_payload(OWNER)) as client:
        released = await client.put(f"/{rid}/release")
    assert released.json()["status"] == "COMPLETED"
    assert _declared(released.json(), rid) == expected


async def test_the_purpose_review_answers_carry_the_declaration(make_client):
    rid = await _insert(status=ReservationStatus.COMPLETED, declared_at=EARLIER, note="carried")
    async with TestSessionLocal() as s:
        await s.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(
                purpose_suggestion={
                    "distribution": [{"category": "training", "probability": 1.0}],
                    "top_category": "training",
                    "pass": "end",
                    "model": "m",
                    "rationale": "r",
                    "generated_at": EARLIER.isoformat(),
                    "signals_used": [],
                },
                purpose_suggested_at=EARLIER,
            )
        )
        await s.commit()
    async with make_client(_payload(OTHER, "admin")) as admin:
        dismissed = await admin.post(f"/admin/purpose-review/{rid}/dismiss")
        accepted = await admin.post(
            f"/admin/purpose-review/{rid}/accept", json={"purpose_category": None}
        )
    assert _declared(dismissed.json(), rid) == (EARLIER, "carried")
    assert _declared(accepted.json(), rid) == (EARLIER, "carried")


async def test_a_create_answers_the_declaration_as_not_declared(make_client):
    device = uuid.uuid4()
    start = datetime.now(timezone.utc) + timedelta(days=2)
    devices = [
        {
            "id": str(device),
            "name": "d",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "exclusive": True,
        }
    ]
    with patch(f"{SVC}._fetch_devices", new=AsyncMock(return_value=devices)):
        async with make_client(_payload(OWNER, "admin")) as client:
            resp = await client.post(
                "/",
                json={
                    "device_ids": [str(device)],
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(hours=1)).isoformat(),
                },
            )
    assert resp.status_code == 201
    assert (resp.json()["long_running_declared_at"], resp.json()["long_running_note"]) == (
        None,
        None,
    )


# --- RES-LONGRUN-6: no event ---------------------------------------------------------


async def test_neither_write_stages_an_event(make_client):
    from app.models.outbox import OutboxEvent

    rid = await _insert()
    async with make_client(_payload(OWNER)) as client:
        await client.put(f"/{rid}/long-running", json={"note": "n"})
        await client.delete(f"/{rid}/long-running")
    async with TestSessionLocal() as s:
        assert (await s.execute(select(OutboxEvent))).scalars().all() == []
