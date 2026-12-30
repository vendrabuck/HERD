"""Cabling's refusal of a reservation's fork create, stored and shown (RES-FORK-2,
RES-FORK-21), and the owner told of it and of its clear (RES-FORK-23, RES-FORK-25).

When cabling refuses the fork create at activation, the reservation stays ACTIVE with
no wiring. The refusal is stored on the row (`wiring_refusal`, `wiring_refused_at`),
answered to the owner and admins as `wiring_refusal`, cleared when a fork is created
or the sweep sees one, and a port claim is asked again by the sweep every tick until
the other booking lets the port go.

Every database write here goes through the harness engine: `AsyncSessionLocal` is
patched in both the service and the sweep, so the route reads, the recording, the
sweep's select, and the initial wiring staging all see one database. Cabling is faked
at `_create_reservation_fork` (its HTTP answer turned into the refusal by the real
`_fork_create_refused`), at the active-fork listing, and at the archive call.
"""

import json
import logging
import typing
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.main import app
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    WIRING_REFUSAL_MAX_PORTS,
    WIRING_REFUSAL_PORT_MAX_LENGTH,
    Reservation,
    ReservationStatus,
    TopologyType,
    wiring_refusal_answer,
)
from app.schemas.reservation import PaginatedReservationResponse, ReservationResponse
from app.services import fork_device_set, reservation_service
from app.services.reservation_service import (
    _create_reservation_fork_best_effort,
    _fork_create_refused,
    _record_wiring_refusal,
)
from app.tasks import expiration
from app.tasks.expiration import _backstop_missing_forks, _run_fork_archive_reconcile
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel
from sqlalchemy import select, update

from tests._harness import TestSessionLocal

ROUTER = "app.routers.reservations"
SVC_LOGGER = "app.services.reservation_service"
REFUSED = "reservation_fork_membership_refused"
RECORD_FAILED = "reservation_wiring_refusal_record_failed"
WIRING_REFUSED = "reservation.wiring_refused"

OWNER = uuid.uuid4()
OTHER_USER = uuid.uuid4()
ADMIN = uuid.uuid4()
DEV_A = uuid.uuid4()
DEV_B = uuid.uuid4()
OTHER_DEV = uuid.uuid4()
# A switch on the path that the reservation does not hold (hidden transit gear).
TRANSIT = uuid.uuid4()
# The booking whose fork holds the port: cabling names it, HERD never stores it.
HOLDER = uuid.uuid4()
OLD = datetime(2020, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _one_database():
    with (
        patch.object(reservation_service, "AsyncSessionLocal", TestSessionLocal),
        patch.object(fork_device_set, "AsyncSessionLocal", TestSessionLocal),
        patch.object(expiration, "AsyncSessionLocal", TestSessionLocal),
    ):
        reservation_service._fork_membership_refused.clear()
        expiration._fork_backstop_attempts.clear()
        expiration._fork_backstop_last_asked.clear()
        yield
        reservation_service._fork_membership_refused.clear()
        expiration._fork_backstop_attempts.clear()
        expiration._fork_backstop_last_asked.clear()


# --- Helpers ------------------------------------------------------------------------


def _claim(*pairs: tuple[object, str], message: str = "already claimed") -> dict:
    """Cabling's port-claim 409 detail (TOPO-CLAIM-1) naming `pairs`."""
    return {
        "message": message,
        "conflicts": [
            {"reservation_id": str(HOLDER), "device_id": str(device), "port": port}
            for device, port in pairs
        ],
    }


def _membership() -> dict:
    return {"error": "fork_device_not_member", "device_ids": [str(OTHER_DEV)]}


def _refused(status: int, body: object = None, *, content: bytes | None = None):
    """What `_create_reservation_fork` raises for cabling answering `status`."""
    if content is not None:
        return _fork_create_refused(httpx.Response(status, content=content))
    return _fork_create_refused(httpx.Response(status, json=body))


def _claim_refusal(*pairs: tuple[object, str]):
    return _refused(409, {"detail": _claim(*pairs)})


async def _insert(
    *,
    user: uuid.UUID = OWNER,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    devices: tuple[uuid.UUID, ...] = (DEV_A, DEV_B),
    topology: bool = True,
    record: dict | None = None,
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(
            Reservation(
                id=rid,
                user_id=user,
                owner_name="owner",
                device_ids=list(devices),
                topology_id=uuid.uuid4() if topology else None,
                topology_type=TopologyType.PHYSICAL,
                purpose="wiring refusal",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=2),
                status=status,
                wiring_refusal_record=record,
                wiring_refused_at=now if record is not None else None,
            )
        )
        await db.commit()
    return rid


async def _stored(rid: uuid.UUID):
    """The stored record, its time, updated_at, and both columns' SQL-level IS NULL."""
    async with TestSessionLocal() as db:
        return (
            await db.execute(
                select(
                    Reservation.wiring_refusal_record,
                    Reservation.wiring_refused_at,
                    Reservation.updated_at,
                    Reservation.wiring_refusal_record.is_(None).label("record_is_null"),
                    Reservation.wiring_refused_at.is_(None).label("time_is_null"),
                ).where(Reservation.id == rid)
            )
        ).one()


async def _age(rid: uuid.UUID) -> None:
    """Move updated_at and wiring_refused_at to OLD, so a write shows."""
    async with TestSessionLocal() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(updated_at=OLD, wiring_refused_at=OLD)
            .execution_options(synchronize_session=False)
        )
        await db.commit()


async def _set_status(rid: uuid.UUID, status: ReservationStatus) -> None:
    async with TestSessionLocal() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(status=status)
            .execution_options(synchronize_session=False)
        )
        await db.commit()


async def _ledger(rid: uuid.UUID) -> int | None:
    async with TestSessionLocal() as db:
        row = await db.get(ForkWiringLedger, rid)
        return None if row is None else row.last_staged_fork_version


async def _answer(rid: uuid.UUID) -> dict | None:
    async with TestSessionLocal() as db:
        row = (await db.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
        return ReservationResponse.model_validate(row).model_dump(mode="json")["wiring_refusal"]


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None)


def _refusal_logs(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == REFUSED]


def _claimed_record(*pairs: tuple[object, str], omitted: int = 0) -> dict:
    return {
        "reason": "port_claimed",
        "ports": [{"device_id": str(d), "port": p} for d, p in pairs],
        "ports_omitted": omitted,
    }


# --- The stored record: reason and ports from cabling's answer ---------------------


def test_a_port_claim_records_each_port_once_canonical_and_sorted_and_never_the_holder():
    upper = str(DEV_B).upper()
    exc = _refused(
        409,
        {
            "detail": {
                "message": "One or more ports are already claimed",
                "conflicts": [
                    {"reservation_id": str(HOLDER), "device_id": upper, "port": "eth2"},
                    {"reservation_id": str(HOLDER), "device_id": str(DEV_A), "port": "eth1"},
                    {"reservation_id": str(uuid.uuid4()), "device_id": str(DEV_B), "port": "eth2"},
                ],
            }
        },
    )
    expected = sorted([(str(DEV_A), "eth1"), (str(DEV_B), "eth2")])
    assert exc.refusal == _claimed_record(*expected)
    assert exc.reason == "port_claimed"
    assert exc.final is False
    stored = json.dumps(exc.refusal)
    assert str(HOLDER) not in stored
    assert "already claimed" not in stored


def test_a_membership_refusal_records_device_not_in_reservation():
    exc = _refused(409, {"detail": _membership()})
    assert exc.refusal == {"reason": "device_not_in_reservation", "ports": [], "ports_omitted": 0}
    assert exc.final is True
    assert exc.device_ids == [str(OTHER_DEV)]


_GOOD = {"reservation_id": str(HOLDER), "device_id": str(DEV_A), "port": "eth1"}


@pytest.mark.parametrize(
    ("status", "body", "content"),
    [
        (422, {"detail": _claim((DEV_A, "eth1"))}, None),
        (409, {"detail": {"conflicts": []}}, None),
        (409, {"detail": {"conflicts": "eth1"}}, None),
        (409, {"detail": {"conflicts": [_GOOD, "eth2"]}}, None),
        (409, {"detail": {"conflicts": [{**_GOOD, "device_id": "not-a-uuid"}]}}, None),
        (409, {"detail": {"conflicts": [{"reservation_id": str(HOLDER), "port": "eth1"}]}}, None),
        (409, {"detail": {"conflicts": [{**_GOOD, "port": ""}]}}, None),
        (409, {"detail": {"conflicts": [{**_GOOD, "port": 7}]}}, None),
        (
            409,
            {
                "detail": {
                    "conflicts": [{**_GOOD, "port": "p" * (WIRING_REFUSAL_PORT_MAX_LENGTH + 1)}]
                }
            },
            None,
        ),
        (409, {"detail": "One or more ports are already claimed"}, None),
        (409, {"detail": {"message": "no conflicts key"}}, None),
        (409, [_GOOD], None),
        (409, None, b"<html>not json</html>"),
        (409, None, b""),
    ],
    ids=[
        "422-with-conflicts",
        "empty-list",
        "not-a-list",
        "one-entry-not-an-object",
        "device-not-a-uuid",
        "device-missing",
        "port-empty",
        "port-not-a-string",
        "port-past-the-bound",
        "detail-a-string",
        "no-conflicts-key",
        "body-a-list",
        "body-not-json",
        "body-empty",
    ],
)
def test_every_other_refusal_or_malformed_answer_is_other_and_final(status, body, content):
    exc = _refused(status, body, content=content)
    assert exc.refusal == {"reason": "other", "ports": [], "ports_omitted": 0}
    assert exc.final is True


def test_the_record_keeps_at_most_the_bound_and_counts_the_rest():
    longest = "p" * WIRING_REFUSAL_PORT_MAX_LENGTH
    pairs = [(DEV_A, f"eth{i:03d}") for i in range(WIRING_REFUSAL_MAX_PORTS + 10)]
    exc = _claim_refusal(*pairs, (DEV_B, longest))
    assert exc.reason == "port_claimed"
    assert len(exc.refusal["ports"]) == WIRING_REFUSAL_MAX_PORTS
    assert exc.refusal["ports_omitted"] == 11
    single = _claim_refusal((DEV_B, longest))
    assert single.refusal == _claimed_record((DEV_B, longest))


# --- Activation records the refusal --------------------------------------------------


@pytest.mark.parametrize(
    ("refusal", "reason", "final"),
    [
        (lambda: _claim_refusal((TRANSIT, "p9")), "port_claimed", False),
        (lambda: _refused(409, {"detail": _membership()}), "device_not_in_reservation", True),
        (lambda: _refused(422, {"detail": [{"msg": "bad"}]}), "other", True),
        (lambda: _refused(409, content=b"not json"), "other", True),
    ],
    ids=["port-claimed", "device-not-in-reservation", "422", "unreadable-409"],
)
async def test_activation_records_each_reason_on_its_row_alone(caplog, refusal, reason, final):
    rid = await _insert()
    bystander = await _insert()
    create = AsyncMock(side_effect=refusal())
    with (
        patch.object(reservation_service, "_create_reservation_fork", create),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        assert await _create_reservation_fork_best_effort(rid, uuid.uuid4()) is True

    create.assert_awaited_once()
    stored = await _stored(rid)
    assert stored.wiring_refusal_record["reason"] == reason
    assert stored.wiring_refused_at is not None
    untouched = await _stored(bystander)
    assert untouched.record_is_null and untouched.time_is_null
    assert reservation_service.is_fork_membership_refused(rid) is final
    logs = _refusal_logs(caplog)
    assert [(r.levelno, r.reason, r.final, r.recorded) for r in logs] == [
        (logging.WARNING, reason, final, "written")
    ]
    answer = await _answer(rid)
    assert answer["reason"] == reason
    assert answer["retrying"] is (not final)


async def test_an_identical_refusal_writes_nothing_and_logs_at_info(caplog):
    rid = await _insert()
    create = AsyncMock(side_effect=_claim_refusal((DEV_A, "eth1")))
    with (
        patch.object(reservation_service, "_create_reservation_fork", create),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())
        await _age(rid)
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())

    stored = await _stored(rid)
    assert _naive(stored.updated_at) == _naive(OLD)
    assert _naive(stored.wiring_refused_at) == _naive(OLD)
    assert stored.wiring_refusal_record == _claimed_record((DEV_A, "eth1"))
    assert [(r.levelno, r.recorded) for r in _refusal_logs(caplog)] == [
        (logging.WARNING, "written"),
        (logging.INFO, "unchanged"),
    ]


async def test_a_changed_refusal_is_written_and_warned_again(caplog):
    rid = await _insert()
    create = AsyncMock(
        side_effect=[_claim_refusal((DEV_A, "eth1")), _claim_refusal((DEV_A, "eth2"))]
    )
    with (
        patch.object(reservation_service, "_create_reservation_fork", create),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())
        await _age(rid)
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())

    stored = await _stored(rid)
    assert stored.wiring_refusal_record == _claimed_record((DEV_A, "eth2"))
    assert _naive(stored.wiring_refused_at) != _naive(OLD)
    assert _naive(stored.updated_at) != _naive(OLD)
    assert [r.levelno for r in _refusal_logs(caplog)] == [logging.WARNING, logging.WARNING]


async def test_a_refusal_never_logs_or_stores_cablings_text(caplog):
    rid = await _insert()
    detail = _claim((DEV_A, "eth1"), message="SECRET-MESSAGE")
    with (
        patch.object(
            reservation_service,
            "_create_reservation_fork",
            AsyncMock(side_effect=_refused(409, {"detail": detail})),
        ),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())
    assert "SECRET-MESSAGE" not in caplog.text
    assert str(HOLDER) not in caplog.text
    assert "SECRET-MESSAGE" not in json.dumps((await _stored(rid)).wiring_refusal_record)


# --- The sweep: a port claim is asked again every tick ------------------------------


async def test_the_sweep_asks_again_every_tick_for_a_port_claim_and_wires_once_freed(caplog):
    rid = await _insert()
    refusals = expiration._FORK_BACKSTOP_MAX_ATTEMPTS + 2
    create = AsyncMock(side_effect=[_claim_refusal((TRANSIT, "p9"))] * refusals + [1])
    with (
        patch.object(reservation_service, "_create_reservation_fork", create),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        for _ in range(refusals):
            await _backstop_missing_forks(known_fork_ids=set())
            assert rid not in expiration._fork_backstop_attempts
            assert (await _answer(rid))["retrying"] is True
        assert await _ledger(rid) is None
        await _backstop_missing_forks(known_fork_ids=set())

    assert create.await_count == refusals + 1
    stored = await _stored(rid)
    assert stored.record_is_null and stored.time_is_null
    assert await _ledger(rid) == 1
    # One WARNING for the first refusal; every repeat after it is INFO.
    assert [r.levelno for r in _refusal_logs(caplog)].count(logging.WARNING) == 1


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: _refused(409, {"detail": _membership()}),
        lambda: _refused(422, {"detail": "shape"}),
        lambda: _refused(409, content=b"<html>"),
    ],
    ids=["device-not-in-reservation", "422", "unreadable-409"],
)
async def test_a_final_refusal_is_asked_once_and_not_again(refusal):
    rid = await _insert()
    create = AsyncMock(side_effect=refusal())
    with patch.object(reservation_service, "_create_reservation_fork", create):
        for _ in range(3):
            await _backstop_missing_forks(known_fork_ids=set())
    create.assert_awaited_once()
    assert (await _answer(rid))["retrying"] is False
    assert rid not in expiration._fork_backstop_attempts


async def test_a_final_refusal_that_became_a_port_claim_is_asked_again():
    became = await _insert(record=_claimed_record((DEV_A, "eth1")))
    still_final = await _insert(record={"reason": "other", "ports": [], "ports_omitted": 0})
    reservation_service._fork_membership_refused.update({became, still_final})
    create = AsyncMock(side_effect=_claim_refusal((DEV_A, "eth1")))
    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _backstop_missing_forks(known_fork_ids=set())
    assert [c.args[0] for c in create.await_args_list] == [became]
    assert (await _answer(became))["retrying"] is True
    assert (await _answer(still_final))["retrying"] is False


async def test_failed_calls_never_stop_the_retry_of_a_port_claim():
    claimed = await _insert(record=_claimed_record((DEV_A, "eth1")))
    unrefused = await _insert()
    ticks = expiration._FORK_BACKSTOP_MAX_ATTEMPTS + 2
    create = AsyncMock(return_value=False)
    with patch.object(expiration, "_create_reservation_fork_best_effort", create):
        for _ in range(ticks):
            await _backstop_missing_forks(known_fork_ids=set())
    asked = [c.args[0] for c in create.await_args_list]
    assert asked.count(claimed) == ticks
    assert asked.count(unrefused) == expiration._FORK_BACKSTOP_MAX_ATTEMPTS


async def test_the_sweep_clears_a_stored_refusal_once_cabling_lists_a_fork():
    listed = await _insert(record=_claimed_record((DEV_A, "eth1")))
    still_refused = await _insert(record=_claimed_record((DEV_A, "eth1")))
    create = AsyncMock(side_effect=_claim_refusal((DEV_A, "eth1")))
    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _backstop_missing_forks(known_fork_ids={listed})
    cleared = await _stored(listed)
    assert cleared.record_is_null and cleared.time_is_null
    assert (await _stored(still_refused)).wiring_refusal_record == _claimed_record((DEV_A, "eth1"))
    assert [c.args[0] for c in create.await_args_list] == [still_refused]


async def test_the_sweep_leaves_a_listed_row_with_no_refusal_unwritten():
    rid = await _insert()
    await _age(rid)
    await _backstop_missing_forks(known_fork_ids={rid})
    assert _naive((await _stored(rid)).updated_at) == _naive(OLD)


# --- Clears ---------------------------------------------------------------------------


async def test_a_fork_created_at_activation_clears_the_stored_refusal_alone():
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    bystander = await _insert(record=_claimed_record((DEV_B, "eth2")))
    with patch.object(reservation_service, "_create_reservation_fork", AsyncMock(return_value=1)):
        assert await _create_reservation_fork_best_effort(rid, uuid.uuid4()) is True
    cleared = await _stored(rid)
    assert cleared.record_is_null and cleared.time_is_null
    assert (await _stored(bystander)).wiring_refusal_record == _claimed_record((DEV_B, "eth2"))
    assert await _ledger(rid) == 1


async def test_only_an_active_row_is_written():
    record = _claimed_record((DEV_A, "eth1"))
    ended = await _insert(status=ReservationStatus.COMPLETED)
    assert await _record_wiring_refusal(ended, record) == "not_active"
    assert (await _stored(ended)).record_is_null

    ended_with_record = await _insert(status=ReservationStatus.CANCELLED, record=record)
    await _age(ended_with_record)
    assert await _record_wiring_refusal(ended_with_record, None) == "unchanged"
    kept = await _stored(ended_with_record)
    assert kept.wiring_refusal_record == record
    assert _naive(kept.updated_at) == _naive(OLD)

    assert await _record_wiring_refusal(uuid.uuid4(), record) == "not_active"


async def test_no_refusal_and_a_cleared_refusal_are_sql_null_never_json_null():
    rid = await _insert()
    fresh = await _stored(rid)
    assert fresh.record_is_null and fresh.time_is_null

    assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth1"))) == "written"
    recorded = await _stored(rid)
    assert not recorded.record_is_null and not recorded.time_is_null

    assert await _record_wiring_refusal(rid, None) == "written"
    cleared = await _stored(rid)
    assert cleared.record_is_null and cleared.time_is_null
    # A second clear finds nothing to clear.
    assert await _record_wiring_refusal(rid, None) == "unchanged"


# --- The owner is told once per refusal (RES-FORK-23) --------------------------------


async def _told(rid: uuid.UUID) -> list[dict]:
    """The reservation.wiring_refused payloads staged for `rid`, oldest first."""
    async with TestSessionLocal() as db:
        rows = (await db.execute(select(OutboxEvent))).scalars().all()
    return [
        row.payload
        for row in rows
        if row.payload["event"] == WIRING_REFUSED and row.payload["reservation_id"] == str(rid)
    ]


@pytest.mark.parametrize(
    ("refusal", "reason", "retrying"),
    [
        (lambda: _claim_refusal((DEV_A, "eth1"), (TRANSIT, "p9")), "port_claimed", True),
        (lambda: _refused(409, {"detail": _membership()}), "device_not_in_reservation", False),
        (lambda: _refused(422, {"detail": "SECRET-MESSAGE"}), "other", False),
    ],
    ids=["port-claimed", "device-not-in-reservation", "other"],
)
async def test_a_new_refusal_tells_the_owner_once_with_the_fixed_reason_only(
    refusal, reason, retrying
):
    rid = await _insert()
    with patch.object(
        reservation_service, "_create_reservation_fork", AsyncMock(side_effect=refusal())
    ):
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())

    [event] = await _told(rid)
    event_id = event.pop("event_id")
    assert uuid.UUID(event_id)
    assert event == {
        "event": WIRING_REFUSED,
        "reservation_id": str(rid),
        "user_id": str(OWNER),
        "reason": reason,
        "retrying": retrying,
    }
    async with TestSessionLocal() as db:
        [row] = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.id == uuid.UUID(event_id)))
        ).scalars()
    assert row.subject == "herd.reservations.wiring_refused"
    # The event carries what the owner's answer says, and nothing it does not.
    answer = await _answer(rid)
    assert (answer["reason"], answer["retrying"]) == (reason, retrying)
    text = json.dumps(event)
    for hidden in ("SECRET-MESSAGE", str(HOLDER), str(TRANSIT), str(DEV_A), "eth1", "p9"):
        assert hidden not in text


async def test_the_sweep_asking_again_tells_the_owner_nothing_more():
    rid = await _insert()
    create = AsyncMock(side_effect=_claim_refusal((DEV_A, "eth1")))
    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _create_reservation_fork_best_effort(rid, uuid.uuid4())
        for _ in range(3):
            await _backstop_missing_forks(known_fork_ids=set())
    assert create.await_count == 4
    assert len(await _told(rid)) == 1


async def test_new_held_ports_under_the_same_reason_are_stored_without_telling_again():
    rid = await _insert()
    assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth1"))) == "written"
    assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth2"))) == "written"
    assert (await _stored(rid)).wiring_refusal_record == _claimed_record((DEV_A, "eth2"))
    assert len(await _told(rid)) == 1


async def test_a_different_reason_or_a_refusal_after_a_clear_tells_the_owner_again():
    rid = await _insert()
    other = {"reason": "other", "ports": [], "ports_omitted": 0}
    assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth1"))) == "written"
    assert await _record_wiring_refusal(rid, other) == "written"
    assert await _record_wiring_refusal(rid, None) == "written"
    assert await _record_wiring_refusal(rid, other) == "written"
    assert [(e["reason"], e["retrying"]) for e in await _told(rid)] == [
        ("port_claimed", True),
        ("other", False),
        ("other", False),
    ]


async def test_a_port_claim_on_a_reservation_with_no_topology_is_told_as_not_retried():
    rid = await _insert(topology=False)
    assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth1"))) == "written"
    assert [(e["reason"], e["retrying"]) for e in await _told(rid)] == [("port_claimed", False)]
    assert (await _answer(rid))["retrying"] is False


async def test_a_row_not_active_or_a_failed_write_tells_nobody(caplog):
    ended = await _insert(status=ReservationStatus.COMPLETED)
    assert await _record_wiring_refusal(ended, _claimed_record((DEV_A, "eth1"))) == "not_active"
    assert await _told(ended) == []

    rid = await _insert()
    with (
        patch.object(reservation_service, "enqueue_event", AsyncMock(side_effect=RuntimeError)),
        caplog.at_level(logging.ERROR, logger=SVC_LOGGER),
    ):
        assert await _record_wiring_refusal(rid, _claimed_record((DEV_A, "eth1"))) == "failed"
    # The write and its event are one transaction: neither is kept.
    assert (await _stored(rid)).record_is_null
    assert await _told(rid) == []
    assert [r.levelno for r in caplog.records if getattr(r, "action", None) == RECORD_FAILED] == [
        logging.ERROR
    ]


# --- A database failure never breaks the caller --------------------------------------


def _broken_session():
    raise RuntimeError("database down")


async def test_a_database_failure_while_recording_is_logged_and_swallowed(caplog):
    rid = await _insert()
    with (
        patch.object(reservation_service, "AsyncSessionLocal", _broken_session),
        patch.object(
            reservation_service,
            "_create_reservation_fork",
            AsyncMock(side_effect=_refused(409, {"detail": _membership()})),
        ),
        caplog.at_level(logging.INFO, logger=SVC_LOGGER),
    ):
        assert await _create_reservation_fork_best_effort(rid, uuid.uuid4()) is True

    assert reservation_service.is_fork_membership_refused(rid) is True
    failed = [r for r in caplog.records if getattr(r, "action", None) == RECORD_FAILED]
    assert [r.levelno for r in failed] == [logging.ERROR]
    assert [(r.levelno, r.recorded) for r in _refusal_logs(caplog)] == [(logging.WARNING, "failed")]


async def test_a_database_failure_while_clearing_never_breaks_activation_or_the_sweep():
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    with (
        patch.object(reservation_service, "AsyncSessionLocal", _broken_session),
        patch.object(reservation_service, "_create_reservation_fork", AsyncMock(return_value=1)),
    ):
        assert await _create_reservation_fork_best_effort(rid, uuid.uuid4()) is True
        await _backstop_missing_forks(known_fork_ids={rid})
    assert (await _stored(rid)).wiring_refusal_record == _claimed_record((DEV_A, "eth1"))


# --- The answer -----------------------------------------------------------------------


def test_the_answer_names_only_ports_on_the_reservations_own_devices_and_counts_the_rest():
    record = _claimed_record((DEV_A, "eth1"), (TRANSIT, "p9"), (OTHER_DEV, "eth3"), omitted=3)
    answer = wiring_refusal_answer(
        record,
        OLD,
        status=ReservationStatus.ACTIVE,
        topology_id=uuid.uuid4(),
        device_ids=[DEV_A, DEV_B],
    )
    assert answer == {
        "reason": "port_claimed",
        "retrying": True,
        "ports": [{"device_id": str(DEV_A), "port": "eth1"}],
        "other_ports": 5,
        "refused_at": OLD,
    }


@pytest.mark.parametrize(
    "status", [s for s in ReservationStatus if s != ReservationStatus.ACTIVE], ids=lambda s: s.value
)
def test_the_answer_is_null_unless_active(status):
    record = _claimed_record((DEV_A, "eth1"))
    kwargs = {"topology_id": uuid.uuid4(), "device_ids": [DEV_A]}
    assert wiring_refusal_answer(record, OLD, status=status, **kwargs) is None
    assert wiring_refusal_answer(record, OLD, status=ReservationStatus.ACTIVE, **kwargs)


def test_the_answer_says_retrying_only_for_a_port_claim_the_sweep_can_retry():
    active = {"status": ReservationStatus.ACTIVE, "device_ids": [DEV_A]}
    claim = _claimed_record((DEV_A, "eth1"))
    assert wiring_refusal_answer(claim, OLD, topology_id=None, **active)["retrying"] is False
    for reason in ("device_not_in_reservation", "other"):
        record = {"reason": reason, "ports": [], "ports_omitted": 0}
        assert (
            wiring_refusal_answer(record, OLD, topology_id=uuid.uuid4(), **active)["retrying"]
            is False
        )


@pytest.mark.parametrize(
    ("record", "refused_at", "expected"),
    [
        (None, OLD, None),
        ([1, 2], OLD, None),
        (_claimed_record((DEV_A, "eth1")), None, None),
        (
            {"reason": "made_up", "ports": "x", "ports_omitted": True},
            OLD,
            {"reason": "other", "retrying": False, "ports": [], "other_ports": 0},
        ),
        (
            {
                "reason": "port_claimed",
                "ports": [{"device_id": 1, "port": "e"}],
                "ports_omitted": -1,
            },
            OLD,
            {"reason": "port_claimed", "retrying": True, "ports": [], "other_ports": 1},
        ),
    ],
    ids=["none", "not-an-object", "no-time", "unknown-shape", "bad-entry"],
)
def test_a_stored_value_of_another_shape_never_breaks_the_answer(record, refused_at, expected):
    answer = wiring_refusal_answer(
        record,
        refused_at,
        status=ReservationStatus.ACTIVE,
        topology_id=uuid.uuid4(),
        device_ids=[DEV_A],
    )
    if expected is None:
        assert answer is None
    else:
        assert {k: v for k, v in answer.items() if k != "refused_at"} == expected


# --- Who sees it ----------------------------------------------------------------------


def _payload(user: uuid.UUID, role: str = "user") -> dict:
    return {"sub": str(user), "username": "u", "role": role}


async def test_the_owner_reads_the_refusal_on_the_detail_and_the_list(make_client):
    rid = await _insert(record=_claimed_record((DEV_A, "eth1"), (TRANSIT, "p9")))
    async with make_client(_payload(OWNER)) as client:
        detail = (await client.get(f"/{rid}")).json()
        listed = (await client.get("/")).json()["items"]
    expected = {
        "reason": "port_claimed",
        "retrying": True,
        "ports": [{"device_id": str(DEV_A), "port": "eth1"}],
        "other_ports": 1,
    }
    assert {k: v for k, v in detail["wiring_refusal"].items() if k != "refused_at"} == expected
    assert detail["wiring_refusal"]["refused_at"]
    assert [item["wiring_refusal"] for item in listed] == [detail["wiring_refusal"]]


async def test_the_calendar_shows_a_refusal_to_its_owner_and_an_admin_and_to_no_other_user(
    make_client,
):
    record = _claimed_record((DEV_A, "eth1"))
    mine = await _insert(record=record)
    theirs = await _insert(user=OTHER_USER, devices=(OTHER_DEV,), record=record)
    now = datetime.now(timezone.utc)
    params = {
        "range_start": (now - timedelta(hours=3)).isoformat(),
        "range_end": (now + timedelta(hours=3)).isoformat(),
    }
    visible = AsyncMock(return_value={str(DEV_A), str(DEV_B), str(OTHER_DEV)})

    async def calendar(payload: dict) -> dict:
        with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=visible):
            async with make_client(payload) as client:
                resp = await client.get("/calendar", params=params)
        assert resp.status_code == 200, resp.text
        return {item["id"]: item["wiring_refusal"] for item in resp.json()}

    as_owner = await calendar(_payload(OWNER))
    assert set(as_owner) == {str(mine), str(theirs)}
    assert as_owner[str(mine)]["reason"] == "port_claimed"
    assert as_owner[str(theirs)] is None

    as_other = await calendar(_payload(OTHER_USER))
    assert as_other[str(mine)] is None
    assert as_other[str(theirs)]["reason"] == "port_claimed"

    for role in ("admin", "superadmin"):
        as_admin = await calendar(_payload(ADMIN, role))
        assert as_admin[str(mine)]["reason"] == "port_claimed"
        assert as_admin[str(theirs)]["reason"] == "port_claimed"


async def test_an_ended_reservation_shows_no_refusal(make_client):
    record = _claimed_record((DEV_A, "eth1"))
    rid = await _insert(status=ReservationStatus.COMPLETED, record=record)
    async with make_client(_payload(OWNER)) as client:
        assert (await client.get(f"/{rid}")).json()["wiring_refusal"] is None
        assert [i["wiring_refusal"] for i in (await client.get("/")).json()["items"]] == [None]


def _answers_a_reservation(model: object, seen: frozenset = frozenset()) -> bool:
    """Whether `model` is, holds, or nests a ReservationResponse at any depth."""
    if model is ReservationResponse:
        return True
    if model in seen:
        return False
    seen = seen | {model}
    if isinstance(model, type) and issubclass(model, BaseModel):
        return any(
            _answers_a_reservation(field.annotation, seen) for field in model.model_fields.values()
        )
    return any(_answers_a_reservation(arg, seen) for arg in typing.get_args(model))


def test_every_route_that_answers_a_reservation_is_known():
    """A new route answering a reservation must decide whether its caller may see
    another user's `wiring_refusal` (RES-FORK-21): every route here answers only the
    owner or an admin, except the calendar, which withholds it."""
    found = {
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        if route.methods is not None
        and _answers_a_reservation(getattr(route, "response_model", None))
        for method in route.methods - {"HEAD", "OPTIONS"}
    }
    assert _answers_a_reservation(PaginatedReservationResponse)
    assert found == {
        ("POST", "/"),
        ("GET", "/"),
        ("GET", "/calendar"),
        ("GET", "/{reservation_id}"),
        ("PATCH", "/{reservation_id}"),
        ("PUT", "/{reservation_id}/release"),
        ("PATCH", "/{reservation_id}/purpose-category"),
        ("PUT", "/{reservation_id}/long-running"),
        ("DELETE", "/{reservation_id}/long-running"),
        ("POST", "/admin/purpose-review/{reservation_id}/accept"),
        ("POST", "/admin/purpose-review/{reservation_id}/dismiss"),
    }


# --- The lazy create on read ---------------------------------------------------------

FORKS_URL = f"{reservation_service.settings.cabling_service_url}/internal/forks"


@pytest.fixture
def cabling(monkeypatch):
    monkeypatch.setattr(reservation_service.settings, "internal_api_token", "lazy-token")
    with respx.mock(assert_all_called=False) as router:
        yield router


async def test_a_refused_lazy_create_records_the_refusal_and_still_answers_503(
    cabling, make_client
):
    rid = await _insert()
    cabling.get(f"{FORKS_URL}/{rid}").mock(return_value=httpx.Response(404))
    cabling.post(FORKS_URL).mock(
        return_value=httpx.Response(409, json={"detail": _claim((DEV_B, "eth2"))})
    )
    async with make_client(_payload(OWNER)) as client:
        resp = await client.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Cabling fork-create returned 409"}
    assert (await _stored(rid)).wiring_refusal_record == _claimed_record((DEV_B, "eth2"))


async def test_a_lazy_create_cabling_accepts_clears_the_refusal(cabling, make_client):
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    cabling.get(f"{FORKS_URL}/{rid}").mock(
        side_effect=[httpx.Response(404), httpx.Response(200, json={"reservation_id": str(rid)})]
    )
    cabling.post(FORKS_URL).mock(return_value=httpx.Response(201, json={"version_number": 1}))
    async with make_client(_payload(OWNER)) as client:
        assert (await client.get(f"/{rid}/fork")).status_code == 200
        # The next read finds the fork; nothing is cleared, nobody is told again.
        cabling.get(f"{FORKS_URL}/{rid}").mock(
            return_value=httpx.Response(200, json={"reservation_id": str(rid)})
        )
        assert (await client.get(f"/{rid}/fork")).status_code == 200
    cleared = await _stored(rid)
    assert cleared.record_is_null and cleared.time_is_null
    # The owner is told once that the wiring is no longer blocked (RES-FORK-25).
    assert [(s, e["user_id"]) for s, e in await _unblocked(rid)] == [
        ("herd.reservations.wiring_unblocked", str(OWNER))
    ]


async def test_a_lazy_create_whose_record_fails_still_answers_503(cabling, make_client):
    rid = await _insert()
    cabling.get(f"{FORKS_URL}/{rid}").mock(return_value=httpx.Response(404))
    cabling.post(FORKS_URL).mock(return_value=httpx.Response(422, json={"detail": "x"}))
    with patch.object(reservation_service, "AsyncSessionLocal", _broken_session):
        async with make_client(_payload(OWNER)) as client:
            resp = await client.get(f"/{rid}/fork")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Cabling fork-create returned 422"}


# --- Two bookings contending for a port, and a booking that ends mid-create ----------


class _FakeCabling:
    """Cabling's fork state for the sweep: which reservation has an ACTIVE fork, and
    which one's fork holds the contended trunk port (TRANSIT p9)."""

    def __init__(self) -> None:
        self.forks: dict[uuid.UUID, int] = {}
        self.port_holder: uuid.UUID | None = None
        self.on_create = None

    async def create(self, reservation_id, topology_id, created_by=None, parent_version_id=None):
        if self.on_create is not None:
            await self.on_create(reservation_id)
        if self.port_holder not in (None, reservation_id):
            raise _claim_refusal((TRANSIT, "p9"))
        self.forks[reservation_id] = 1
        self.port_holder = reservation_id
        return 1

    async def listing(self) -> list[tuple[uuid.UUID, int]]:
        return list(self.forks.items())

    async def archive(self, reservation_id) -> None:
        self.forks.pop(reservation_id, None)
        if self.port_holder == reservation_id:
            self.port_holder = None


@pytest.fixture
def fake_cabling():
    fake = _FakeCabling()
    with (
        patch.object(reservation_service, "_create_reservation_fork", fake.create),
        patch.object(expiration, "_fetch_active_forks", fake.listing),
        patch.object(expiration, "_archive_reservation_fork_best_effort", fake.archive),
    ):
        yield fake


async def test_the_second_of_two_bookings_on_one_port_is_wired_after_the_first_ends(fake_cabling):
    first = await _insert()
    second = await _insert(devices=(OTHER_DEV,))
    await _create_reservation_fork_best_effort(first, uuid.uuid4())
    await _create_reservation_fork_best_effort(second, uuid.uuid4())
    refused = await _answer(second)
    assert refused["reason"] == "port_claimed" and refused["retrying"] is True
    # The port is on transit gear the second booking does not hold: counted, not named.
    assert refused["ports"] == [] and refused["other_ports"] == 1

    await _run_fork_archive_reconcile()
    assert (await _answer(second))["reason"] == "port_claimed"

    # The first ends; its own archive call is lost, so its fork still holds the port.
    await _set_status(first, ReservationStatus.COMPLETED)
    await _run_fork_archive_reconcile()

    assert first not in fake_cabling.forks
    assert fake_cabling.port_holder == second
    assert await _answer(second) is None
    assert (await _stored(second)).record_is_null
    assert await _ledger(second) == 1
    async with TestSessionLocal() as db:
        staged = (await db.execute(select(OutboxEvent))).scalars().all()
    wiring = [e.payload for e in staged if e.payload["event"] == "reservation.wiring_changed"]
    assert [p["reservation_id"] for p in wiring if p["fork_version"] == 1].count(str(second)) == 1
    # The owner of the second booking was told once, though the sweep asked again.
    refused_events = [p for p in (e.payload for e in staged) if p["event"] == WIRING_REFUSED]
    assert [p["reservation_id"] for p in refused_events] == [str(second)]
    # And told once that it is no longer blocked; the first booking, never refused, not.
    assert [e["reservation_id"] for _, e in await _unblocked()] == [str(second)]
    await _run_fork_archive_reconcile()
    assert [e["reservation_id"] for _, e in await _unblocked()] == [str(second)]


async def test_a_fork_made_for_a_booking_that_ended_meanwhile_is_archived_on_the_next_tick(
    fake_cabling,
):
    """The race of RES-FORK-2's retry: the booking ends between the sweep's select and
    its create, so cabling makes an ACTIVE fork for an ended booking. The next tick's
    archive step (RES-FORK-12) archives it before that tick's backstop runs, so a
    booking waiting on its port is wired the same tick."""
    ending = await _insert()
    waiting = await _insert(devices=(OTHER_DEV,))

    async def end_it_first(reservation_id):
        if reservation_id == ending:
            await _set_status(ending, ReservationStatus.CANCELLED)

    fake_cabling.on_create = end_it_first
    # Asked more recently than `ending` as far as the rotation knows, so the backstop
    # asks `ending` first (RES-FORK-14 orders by last asked, then by id).
    expiration._fork_backstop_last_asked[waiting] = expiration._fork_backstop_tick + 1
    await _backstop_missing_forks(known_fork_ids=set())
    assert ending in fake_cabling.forks
    assert (await _answer(waiting))["reason"] == "port_claimed"
    # Nothing is recorded on the ended booking.
    assert (await _stored(ending)).record_is_null

    fake_cabling.on_create = None
    await _run_fork_archive_reconcile()
    assert ending not in fake_cabling.forks
    assert fake_cabling.port_holder == waiting
    assert await _answer(waiting) is None


# --- The owner is told once when a refusal clears (RES-FORK-25) ----------------------
#
# The invariant, enumerated: every writer that clears a stored refusal because
# cabling's fork now exists stages exactly one reservation.wiring_unblocked for it,
# whatever the stored reason, and nothing else ever does.

WIRING_UNBLOCKED = "reservation.wiring_unblocked"
UNBLOCKED_SUBJECT = "herd.reservations.wiring_unblocked"

# Every value a refusal record can hold: the three fixed reasons, and an object whose
# reason this build does not know, which the answer still shows (as `other`).
_STORED_REFUSALS = {
    "port-claimed": _claimed_record((DEV_A, "eth1")),
    "device-not-in-reservation": {
        "reason": "device_not_in_reservation",
        "ports": [],
        "ports_omitted": 0,
    },
    "other": {"reason": "other", "ports": [], "ports_omitted": 0},
    "unknown-reason": {"reason": "from-a-later-build", "ports": [], "ports_omitted": 0},
}


async def _unblocked(rid: uuid.UUID | None = None) -> list[tuple[str, dict]]:
    """The (subject, payload) of every reservation.wiring_unblocked staged, for `rid`
    alone when given, oldest first."""
    async with TestSessionLocal() as db:
        rows = (await db.execute(select(OutboxEvent).order_by(OutboxEvent.created_at))).scalars()
        return [
            (row.subject, dict(row.payload))
            for row in rows
            if row.payload["event"] == WIRING_UNBLOCKED
            and (rid is None or row.payload["reservation_id"] == str(rid))
        ]


async def _at_activation(rid: uuid.UUID, cabling) -> None:
    with patch.object(reservation_service, "_create_reservation_fork", AsyncMock(return_value=1)):
        assert await _create_reservation_fork_best_effort(rid, uuid.uuid4()) is True


async def _by_the_sweeps_create(rid: uuid.UUID, cabling) -> None:
    create = AsyncMock(return_value=1)
    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _backstop_missing_forks(known_fork_ids=set())
    assert rid in [c.args[0] for c in create.await_args_list]


async def _by_the_sweeps_listing(rid: uuid.UUID, cabling) -> None:
    create = AsyncMock(return_value=1)
    with patch.object(reservation_service, "_create_reservation_fork", create):
        await _backstop_missing_forks(known_fork_ids={rid})
    assert rid not in [c.args[0] for c in create.await_args_list]


async def _by_a_lazy_create_on_read(rid: uuid.UUID, cabling) -> None:
    cabling.post(FORKS_URL).mock(return_value=httpx.Response(201, json={"version_number": 1}))
    await reservation_service._lazy_create_reservation_fork(rid, uuid.uuid4(), str(OWNER))


# Every writer that clears a stored refusal on the ground that the fork now exists.
_CLEARING_WRITERS = {
    "activation": _at_activation,
    "sweep-create": _by_the_sweeps_create,
    "sweep-listing": _by_the_sweeps_listing,
    "lazy-create": _by_a_lazy_create_on_read,
}


@pytest.mark.parametrize("stored", list(_STORED_REFUSALS), ids=list(_STORED_REFUSALS))
@pytest.mark.parametrize("writer", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
async def test_every_writer_that_clears_a_refusal_tells_the_owner_exactly_once(
    cabling, writer, stored
):
    rid = await _insert(record=_STORED_REFUSALS[stored])
    # Another user's refused reservation with no topology, which the sweep never reads:
    # only the writer's own row may be cleared or told about.
    bystander = await _insert(
        user=OTHER_USER, topology=False, record=_claimed_record((DEV_B, "eth2"))
    )
    clear = _CLEARING_WRITERS[writer]

    await clear(rid, cabling)
    await clear(rid, cabling)

    assert (await _stored(rid)).record_is_null
    [(subject, event)] = await _unblocked()
    assert subject == UNBLOCKED_SUBJECT
    assert uuid.UUID(event.pop("event_id"))
    assert event == {"event": WIRING_UNBLOCKED, "reservation_id": str(rid), "user_id": str(OWNER)}
    assert (await _stored(bystander)).wiring_refusal_record == _claimed_record((DEV_B, "eth2"))


@pytest.mark.parametrize("second", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
@pytest.mark.parametrize("first", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
async def test_two_writers_clearing_one_refusal_tell_the_owner_once(cabling, first, second):
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    await _CLEARING_WRITERS[first](rid, cabling)
    await _CLEARING_WRITERS[second](rid, cabling)
    assert len(await _unblocked(rid)) == 1


@pytest.mark.parametrize("writer", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
async def test_a_clearing_writer_with_nothing_stored_tells_nobody(cabling, writer):
    rid = await _insert()
    await _age(rid)
    await _CLEARING_WRITERS[writer](rid, cabling)
    assert await _unblocked() == []
    assert _naive((await _stored(rid)).updated_at) == _naive(OLD)


# Every writer, the sweep's create included: the sweep reads the stored reason of each
# row it may create for, so a value it cannot read must not stop the tick, and another
# user's refused row in the same tick is still asked for and told about.
@pytest.mark.parametrize("value", [["port_claimed"], "port_claimed", 7], ids=["list", "str", "int"])
@pytest.mark.parametrize("writer", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
async def test_a_stored_value_never_shown_as_a_refusal_is_cleared_without_telling(
    cabling, writer, value
):
    rid = await _insert(record=value)
    neighbour = await _insert(user=OTHER_USER, record=_claimed_record((DEV_B, "eth2")))
    assert await _answer(rid) is None
    await _CLEARING_WRITERS[writer](rid, cabling)
    assert (await _stored(rid)).record_is_null
    assert await _unblocked(rid) == []
    if writer.startswith("sweep-"):
        # The tick went on past the unreadable value and served the other row.
        assert (await _stored(neighbour)).record_is_null
        assert [event["user_id"] for _, event in await _unblocked()] == [str(OTHER_USER)]
    else:
        assert (await _stored(neighbour)).wiring_refusal_record == _claimed_record((DEV_B, "eth2"))
        assert await _unblocked() == []


@pytest.mark.parametrize(
    "status",
    [ReservationStatus.COMPLETED, ReservationStatus.CANCELLED, ReservationStatus.FAILED],
)
async def test_a_refusal_on_a_row_that_ended_is_never_cleared_or_told(cabling, status):
    record = _claimed_record((DEV_A, "eth1"))
    rid = await _insert(record=record)
    async with TestSessionLocal() as db:
        assert await reservation_service._claim_status_transition(
            db, rid, {ReservationStatus.ACTIVE}, status, ended_at=datetime.now(timezone.utc)
        )
        await db.commit()

    assert await _record_wiring_refusal(rid, None) == "unchanged"
    await _at_activation(rid, cabling)
    with patch.object(reservation_service, "_create_reservation_fork", AsyncMock(return_value=1)):
        await _backstop_missing_forks(known_fork_ids=set())
        await _backstop_missing_forks(known_fork_ids={rid})
    assert (await _stored(rid)).wiring_refusal_record == record
    assert await _answer(rid) is None
    assert await _unblocked() == []


@pytest.mark.parametrize("end", ["cancel", "release"])
async def test_cancel_or_release_ends_the_notice_without_telling(end):
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    with (
        patch.object(reservation_service, "_fetch_devices_best_effort", AsyncMock(return_value=[])),
        patch.object(reservation_service, "_archive_reservation_fork_best_effort", AsyncMock()),
    ):
        async with TestSessionLocal() as db:
            if end == "cancel":
                await reservation_service.cancel_reservation(db, rid, OWNER)
            else:
                await reservation_service.release_reservation(db, rid, OWNER)
    assert await _answer(rid) is None
    assert await _unblocked() == []


async def test_a_refusal_replaced_by_another_refusal_tells_nothing_of_a_clear():
    rid = await _insert(record=_claimed_record((DEV_A, "eth1")))
    other = {"reason": "other", "ports": [], "ports_omitted": 0}
    assert await _record_wiring_refusal(rid, other) == "written"
    assert await _record_wiring_refusal(rid, _claimed_record((DEV_B, "eth2"))) == "written"
    assert await _unblocked() == []


@pytest.mark.parametrize("writer", list(_CLEARING_WRITERS), ids=list(_CLEARING_WRITERS))
async def test_a_clear_whose_event_fails_keeps_the_refusal_and_is_told_by_the_next(
    cabling, caplog, writer
):
    record = _claimed_record((DEV_A, "eth1"))
    rid = await _insert(record=record)
    with (
        patch.object(reservation_service, "enqueue_event", AsyncMock(side_effect=RuntimeError)),
        caplog.at_level(logging.ERROR, logger=SVC_LOGGER),
    ):
        await _CLEARING_WRITERS[writer](rid, cabling)
    # The clear and its event are one transaction: neither is kept.
    assert (await _stored(rid)).wiring_refusal_record == record
    assert await _unblocked() == []
    assert [r.levelno for r in caplog.records if getattr(r, "action", None) == RECORD_FAILED] == [
        logging.ERROR
    ]

    await _CLEARING_WRITERS[writer](rid, cabling)
    assert (await _stored(rid)).record_is_null
    assert len(await _unblocked(rid)) == 1


async def test_the_clear_update_keeps_its_conditions_when_its_read_is_stale():
    """A clear whose row was cleared by another writer after its read writes nothing
    and stages nothing: the UPDATE's own conditions decide (rowcount 0), not the read.
    The read is made stale by answering it with the row as it was."""
    record = _claimed_record((DEV_A, "eth1"))
    rid = await _insert(record=record)
    assert await _record_wiring_refusal(rid, None) == "written"
    [(_, first)] = await _unblocked(rid)

    stale = typing.NamedTuple("Stale", [("user_id", uuid.UUID), ("wiring_refusal_record", dict)])(
        OWNER, record
    )

    class _StaleRead:
        def __init__(self) -> None:
            self._session = TestSessionLocal()

        async def __aenter__(self):
            session = await self._session.__aenter__()
            execute = session.execute

            async def stale_select(statement, *args, **kwargs):
                if getattr(statement, "is_select", False):
                    result = AsyncMock()
                    result.one_or_none = lambda: stale
                    return result
                return await execute(statement, *args, **kwargs)

            session.execute = stale_select
            return session

        async def __aexit__(self, *exc):
            return await self._session.__aexit__(*exc)

    with patch.object(reservation_service, "AsyncSessionLocal", _StaleRead):
        assert await _record_wiring_refusal(rid, None) == "unchanged"
    assert [e["event_id"] for _, e in await _unblocked(rid)] == [first["event_id"]]
