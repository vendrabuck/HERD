"""A pending join that is assigned no VLAN number is that row's failure alone
(issue #2190, WIRE-RETRY-8).

The retry resolves an allocation for every pending join that needs one before it drives
anything. When the picker refuses one (every number of the component is in use or held,
or the insert lost to concurrent writers on every attempt), the refusal is recorded on
that row, with a fixed retryable reason and one attempt, and every other row of the batch
is driven in the same pass: the same reservation's removals and its joins in other
components, the other reservations' rows, and the release of the allocations the pass
emptied, a superseded row's included. Before, the refusal ended the batch, nothing was
written on the row, and each later tick ended the same way; the manual retry answered 500.

The staged batch lives in _refused_join_stage.py, which the live-Postgres suite runs too.
"""

import functools
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_join_numbers import RETRY_ALLOCATION_REFUSED_ACTION
from app.services.nats_consumer import NON_RETRYABLE_REASON_PREFIXES
from app.services.vlan_service import (
    ALLOCATION_REFUSALS,
    NoFreeVlanNumber,
    VlanAllocationContended,
)
from app.services.wiring.upstream import PermanentEventError
from app.services.wiring_retry_service import is_retryable_failure
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2
from tests._refused_join_stage import (
    B_VLAN,
    C_VLAN,
    NIL,
    SAVES,
    SEEDED_ATTEMPTS,
    RefusedJoinStage,
    after_each_pick,
    tick_overtaken_by,
)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

REFUSED = (
    "FAILED",
    "ACTIVE",
    SEEDED_ATTEMPTS + 1,
    "no free VLAN number in the switch's cabling component",
    None,
    NIL,
)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield RefusedJoinStage(TestSessionLocal)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- the batch goes on ---


@pytest.mark.parametrize("refused_age", [0, 9], ids=["oldest", "newest"])
async def test_a_tick_records_the_refusal_and_drives_the_rest_of_the_batch(stage, refused_age):
    """Wherever the refused join stands in the batch. The next tick then joins it on a
    number this one freed."""
    await stage.seed_batch(refused_age=refused_age)
    stats = await stage.tick(*stage.wired)

    assert await stage.written(stage.refused) == REFUSED
    await stage.check_the_rest_of_the_batch()
    counts = ("rows_due", "rows_retried", "released", "reconnected", "superseded", "still_failed")
    assert [stats[k] for k in counts] == [5, 5, 2, 1, 1, 1]
    assert stats["skipped_upstream"] == 0

    await stage.tick(*stage.wired)
    assert (await stage.get(stage.refused)).status == "ACTIVE"
    assert await stage.vlan_of(stage.refused) in (B_VLAN, C_VLAN)


async def test_the_same_reservation_s_join_in_another_component_goes_on(stage):
    await stage.seed_refused_join()
    other = await stage.failed_row(stage.a, stage.s2, P2, "ACTIVE", age=1)
    await stage.tick((stage.s1, P1), (stage.s2, P2))
    assert await stage.written(stage.refused) == REFUSED
    assert (await stage.get(other)).status == "ACTIVE"


async def test_one_refusal_is_recorded_on_the_rows_of_both_switches_of_the_component(stage):
    """The pass picks once per component, so one refusal answers for every switch in it."""
    stage.open_fabric = stage.fabric  # S2 is cabled to S1
    await stage.seed_refused_join()
    other = await stage.failed_row(stage.a, stage.s2, P2, "ACTIVE", age=1)
    await stage.tick((stage.s1, P1), (stage.s2, P2))
    assert await stage.written(stage.refused) == REFUSED
    assert await stage.written(other) == REFUSED
    assert stage.drives == []


async def test_every_refused_join_of_a_batch_is_recorded_once(stage):
    """Three reservations and two ports of one of them, then a removal, newest."""
    await stage.seed_refused_join()
    refused = [stage.refused] + [
        await stage.failed_row(res, stage.s1, port, "ACTIVE", age=age)
        for age, (res, port) in enumerate(
            [(stage.a, "0/1/1"), (stage.b, "0/1/2"), (stage.c, "0/1/3")], start=1
        )
    ]
    va = await stage.allocation(stage.d, 200, stage.s2)
    owed = await stage.failed_row(stage.d, stage.s2, P2, "RELEASED", va, age=9)
    await stage.tick(*((stage.s1, p) for p in (P1, "0/1/1", "0/1/2", "0/1/3")))
    for row_id in refused:
        assert await stage.written(row_id) == REFUSED
    assert (await stage.get(owed)).status == "RELEASED"


async def test_two_pending_joins_of_one_port_each_record_their_own_refusal(stage):
    """One names no allocation, the other one that is released: each row counts one attempt."""
    await stage.seed_refused_join()
    va = await stage.allocation(stage.a, 200, stage.s2)
    async with stage.sessions() as s:
        await s.execute(
            update(VlanAssignment).where(VlanAssignment.id == va).values(status="RELEASED")
        )
        await s.commit()
    other = await stage.failed_row(stage.a, stage.s1, P1, "ACTIVE", va, age=1)
    await stage.tick((stage.s1, P1))
    assert await stage.written(stage.refused) == REFUSED
    assert await stage.written(other) == (*REFUSED[:-1], va)
    assert stage.drives == []


async def test_an_allocation_lost_to_concurrent_writers_is_contained_the_same_way(stage):
    await stage.seed_batch()

    async def _contended(reservation_id, _refusal):
        if reservation_id == stage.a:
            raise VlanAllocationContended("persistent contention")

    with after_each_pick(_contended):
        await stage.tick(*stage.wired)
    assert await stage.written(stage.refused) == (
        "FAILED",
        "ACTIVE",
        SEEDED_ATTEMPTS + 1,
        "VLAN allocation lost to concurrent writers",
        None,
        NIL,
    )
    await stage.check_the_rest_of_the_batch()


async def test_another_runtime_error_from_the_picker_still_drops_the_layer(stage, caplog):
    """Only ALLOCATION_REFUSALS are contained, not the RuntimeError they are: nothing is
    recorded or driven, and the tick logs the error itself."""
    await stage.seed_batch()
    batch = (stage.refused, stage.a_owed, stage.b_owed, stage.b_join)
    before = [await stage.written(row_id) for row_id in batch]
    unrelated = RuntimeError("not a refusal")

    async def _broken(reservation_id, _refusal):
        if reservation_id == stage.a:
            raise unrelated

    with after_each_pick(_broken):
        stats = await stage.tick(*stage.wired)
    (record,) = [r for r in caplog.records if "L2 reattempt failed" in r.message]
    assert record.exc_info[1] is unrelated
    assert (stats["rows_due"], stats["rows_retried"]) == (5, 0)
    assert [await stage.written(row_id) for row_id in batch] == before
    assert stage.drives == []


def refusal_lines(caplog) -> list[tuple[str, str]]:
    """(reservation, switch) of each warning that a pass was refused a number for a row."""
    return [
        (r.reservation_id, r.switch_id)
        for r in caplog.records
        if getattr(r, "action", None) == RETRY_ALLOCATION_REFUSED_ACTION
    ]


async def test_the_refusal_is_logged_with_its_reservation_and_switch(stage, caplog):
    await stage.seed_refused_join()
    await stage.tick((stage.s1, P1))
    assert refusal_lines(caplog) == [(stage.a, stage.s1)]


# --- the manual retry ---


async def test_a_manual_retry_reports_the_refused_join_and_drives_the_removals(stage):
    await stage.seed_batch()
    outcomes = await stage.manual_retry(*stage.wired)
    assert outcomes == {stage.refused: "still_failed", stage.a_owed: "released"}
    assert await stage.written(stage.refused) == REFUSED
    assert await stage.va_status(stage.va_a) == "RELEASED"


async def test_a_manual_retry_releases_a_superseded_row_s_allocation_past_a_refusal(stage):
    await stage.seed_refused_join()
    va = await stage.allocation(stage.a, 200, stage.s2)
    owed = await stage.failed_row(stage.a, stage.s2, P2, "RELEASED", va, age=1)
    holder = await stage.allocation(stage.d, 200, stage.s2, fabric=uuid.uuid4())
    await stage.failed_row(stage.d, stage.s2, P2, "ACTIVE", holder, status="ACTIVE")
    outcomes = await stage.manual_retry((stage.s1, P1))
    assert outcomes == {stage.refused: "still_failed", owed: "superseded"}
    assert await stage.va_status(va) == "RELEASED"
    assert await stage.va_status(holder) == "ACTIVE"


async def test_the_manual_retry_route_answers_200_with_the_refused_row_still_failed(
    stage, monkeypatch
):
    """Functional, through POST /internal/reservations/{id}/wiring/retry."""
    from app.main import app
    from app.routers import executions as ex_router
    from app.services.wiring_retry_service import reattempt_reservation
    from httpx import ASGITransport, AsyncClient

    await stage.seed_batch()
    answers = []

    async def _call(reader):
        monkeypatch.setattr(ex_router, "make_session_ctx_factory", stage.factory)
        monkeypatch.setattr(
            ex_router,
            "reattempt_reservation",
            functools.partial(reattempt_reservation, reader=reader),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            answers.append(
                await c.post(
                    f"/internal/reservations/{stage.a}/wiring/retry",
                    headers={"X-Internal-Token": "test-token"},
                )
            )

    await stage._run(stage.wires(*stage.wired), _call)
    (resp,) = answers
    assert resp.status_code == 200
    by_id = {uuid.UUID(o["id"]): o for o in resp.json()["results"]}
    assert set(by_id) == {stage.refused, stage.a_owed}
    refused = by_id[stage.refused]
    assert (refused["outcome"], refused["attempts"], refused["last_error"], refused["vlan"]) == (
        "still_failed",
        SEEDED_ATTEMPTS + 1,
        REFUSED[3],
        None,
    )
    assert by_id[stage.a_owed]["outcome"] == "released"


# --- the reason is retryable ---


@pytest.mark.parametrize("refusal", ALLOCATION_REFUSALS)
def test_each_refusal_s_reason_is_fixed_and_retryable(refusal):
    assert is_retryable_failure(refusal.row_reason)
    assert not refusal.row_reason.startswith(NON_RETRYABLE_REASON_PREFIXES)


def test_only_a_full_component_is_a_permanent_event_error():
    """The reconcile dead-letters a full component and has contention redelivered."""
    assert issubclass(NoFreeVlanNumber, PermanentEventError)
    assert not issubclass(VlanAllocationContended, PermanentEventError)


async def test_the_tick_stops_at_the_attempts_cap_and_a_manual_retry_goes_on(stage, monkeypatch):
    monkeypatch.setattr(settings, "wiring_retry_max_attempts", SEEDED_ATTEMPTS + 2)
    await stage.seed_refused_join()
    due = [(await stage.tick((stage.s1, P1)))["rows_due"] for _ in range(3)]
    assert due == [1, 1, 0]
    assert (await stage.get(stage.refused)).attempts == SEEDED_ATTEMPTS + 2

    assert await stage.manual_retry((stage.s1, P1)) == {stage.refused: "still_failed"}
    assert (await stage.get(stage.refused)).attempts == SEEDED_ATTEMPTS + 3
    await stage.free_number(3000)
    assert await stage.manual_retry((stage.s1, P1)) == {stage.refused: "reconnected"}
    assert await stage.vlan_of(stage.refused) == 3000


@pytest.mark.parametrize("on", ["no_allocation", "released_allocation"])
async def test_the_end_of_the_reservation_settles_a_refused_join(stage, on):
    """A pinned reason would leave the row on a real allocation FAILED for good."""
    values = {}
    if on == "released_allocation":
        va = await stage.allocation(stage.a, 3000, stage.s1)
        async with stage.sessions() as s:
            await s.execute(
                update(VlanAssignment).where(VlanAssignment.id == va).values(status="RELEASED")
            )
            await s.commit()
        values["va"] = va
    await stage.seed_refused_join(**values)
    await stage.tick((stage.s1, P1))
    assert await stage.written(stage.refused) == (*REFUSED[:5], values.get("va", NIL))

    await stage.freeze()
    await stage.teardown()
    assert (await stage.get(stage.refused)).status == "RELEASED"
    assert stage.drives == ([("remove_from_vlan", P1, 3000)] if values else [])


# --- the write on the refused row ---


async def test_an_expired_claim_on_the_refused_row_is_cleared(stage):
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    await stage.seed_refused_join(claimed_until=past)
    await stage.tick((stage.s1, P1))
    assert await stage.written(stage.refused) == REFUSED


async def test_a_refused_row_another_pass_holds_is_left_to_it(stage, caplog):
    """The refusal is logged all the same: the line counts refusals, not writes."""
    await stage.seed_refused_join()
    before = []

    async def _claimed_meanwhile(_reservation_id, _refusal):
        async with stage.sessions() as s:
            row = await s.get(L2PortAssignment, stage.refused)
            row.claimed_until = datetime.now(timezone.utc) + timedelta(minutes=5)
            await s.commit()
        before.append(await stage.written(stage.refused))

    with after_each_pick(_claimed_meanwhile):
        stats = await stage.tick((stage.s1, P1))
    assert before == [await stage.written(stage.refused)]
    assert (stats["in_progress"], stats["still_failed"]) == (1, 0)
    assert refusal_lines(caplog) == [(stage.a, stage.s1)]


@pytest.mark.parametrize("save", SAVES)
async def test_a_save_that_wrote_the_row_after_the_refusal_is_not_overwritten(stage, save):
    await stage.seed_refused_join()
    await tick_overtaken_by(stage, SAVES[save])
