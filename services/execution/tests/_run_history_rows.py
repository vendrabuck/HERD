"""Migration 0036 on staged run histories, shared by test_joins_of_the_run_history.py
(SQLite) and test_joins_of_the_run_history_live_pg.py (PostgreSQL 16) (WIRE-LEDGER-23).

`RunHistoryStage` is `JoinStage` whose joins leave a run and no membership row, which is what
the migration reads, and `migrate()` runs the real migration on its database.
"""

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_join_start
from sqlalchemy import select

from tests._held_allocation_stage import P1, P2
from tests._migration_module import load_migration
from tests._port_clearance import under_a_step
from tests._started_join_stage import PINNED, JoinStage

migration = load_migration("0036_joins_of_the_run_history_have_rows")
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
WIRING = NO_ALLOCATION = uuid.UUID(int=0)


async def _no_row_first(_db, _res, _va, switch, port, *, row_id=None, **_kwargs):
    step = under_a_step("add_to_vlan", switch, port)
    return replace(step, row_id=row_id) if row_id else step


class RunHistoryStage(JoinStage):
    async def migrate(self) -> None:
        def _upgrade(sync_session):
            with Operations.context(MigrationContext.configure(sync_session.connection())):
                migration.upgrade()

        async with self.sessions() as s:
            await s.run_sync(_upgrade)
            await s.commit()

    async def run_row(self, action, *, port=P1, vlan=None, res=None, at=0, took=1, **values):
        """One run that started `at` minutes after T0 and took `took` minutes (None: it never
        ended)."""
        started = T0 + timedelta(minutes=at)
        async with self.sessions() as s:
            s.add(
                ExecutionRun(
                    **{
                        "device_id": uuid.UUID(self.s1),
                        "driver_id": uuid.uuid4(),
                        "driver_sha256": "sha",
                        "action": action,
                        "user_id": WIRING,
                        "status": "SUCCESS" if took is not None else "RUNNING",
                        "reservation_id": uuid.UUID(res or self.a),
                        "port_a": port,
                        "input_params": {
                            "dry_run": False,
                            "method_kwargs": {"port": port, "vlan_id": vlan or self.vlan},
                        },
                        "initiator": "wiring",
                        "created_at": started,
                        "completed_at": None if took is None else started + timedelta(minutes=took),
                        **values,
                    }
                )
            )
            await s.commit()

    async def written(self) -> list[tuple]:
        """(port, intended, allocation, reason) of every row that is not RELEASED."""
        async with self.sessions() as s:
            rows = await s.scalars(
                select(L2PortAssignment)
                .where(L2PortAssignment.status != "RELEASED")
                .order_by(L2PortAssignment.port)
            )
            return [(r.port, r.intended, r.vlan_assignment_id, r.last_error) for r in rows]


# --- which ports are taken up: (the runs, what is written for P1) ---

JOIN, REMOVAL = migration.JOIN_REASON, migration.REMOVAL_REASON
TAKEN_UP = {
    "a_join_and_no_removal": ([("add_to_vlan", {})], True),
    "a_failed_join": ([("add_to_vlan", {"status": "FAILED"})], True),
    "a_join_that_never_ended": ([("add_to_vlan", {"took": None})], True),
    "a_retried_join": ([("add_to_vlan", {"initiator": "retry"})], True),
    "removed_since": ([("add_to_vlan", {}), ("remove_from_vlan", {"at": 5})], False),
    "removed_by_an_admin_since": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "user_id": uuid.uuid4()})],
        False,
    ),
    "removed_in_a_dry_run_since": (
        [
            ("add_to_vlan", {}),
            (
                "remove_from_vlan",
                {
                    "at": 5,
                    "user_id": uuid.uuid4(),
                    "input_params": {
                        "dry_run": True,
                        "method_kwargs": {"port": P1, "vlan_id": 300},
                    },
                },
            ),
        ],
        True,
    ),
    "removed_through_another_reservation": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "res": str(uuid.uuid4())})],
        False,
    ),
    "a_removal_that_failed": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "status": "FAILED"})],
        True,
    ),
    "removed_before_the_latest_join": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5}), ("add_to_vlan", {"at": 9})],
        True,
    ),
    "removed_while_the_join_may_still_land": (
        [("add_to_vlan", {"took": None}), ("remove_from_vlan", {"at": 59})],
        True,
    ),
    "removed_after_the_join_could_land": (
        [("add_to_vlan", {"took": None}), ("remove_from_vlan", {"at": 61})],
        False,
    ),
    "removed_from_another_number": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "vlan": 999})],
        True,
    ),
    "a_later_join_that_never_ended": (
        [
            ("add_to_vlan", {}),
            ("add_to_vlan", {"at": 20, "took": None}),
            ("remove_from_vlan", {"at": 21}),
        ],
        True,
    ),
    "joined_by_hand": ([("add_to_vlan", {"user_id": uuid.uuid4()})], False),
    "no_vlan_number_stored": ([("add_to_vlan", {"input_params": {"dry_run": False}})], False),
}


async def taken_up(stage: RunHistoryStage, case: str) -> None:
    runs, expected = TAKEN_UP[case]
    await stage.seed_n1()
    for action, values in runs:
        await stage.run_row(action, **values)
    await stage.migrate()
    assert await stage.written() == ([(P1, "ACTIVE", stage.n1, JOIN)] if expected else [])


async def a_row_settled_by_hand(stage: RunHistoryStage, *, since: bool, removed: bool) -> None:
    """An admin settled P1's row after its join ended, or before the port joined again;
    `removed`: a removal of the later join succeeded too."""
    await stage.seed_n1()
    await stage.seed_row(
        P1,
        status="RELEASED",
        intended="RELEASED",
        last_error=f"{migration.SETTLED_PREFIX}; user u; reason: r",
        released_at=T0 + timedelta(minutes=9),
    )
    await stage.run_row("add_to_vlan", at=5 if since else 20)
    if removed:
        await stage.run_row("remove_from_vlan", at=30)
    await stage.migrate()
    out = since or removed
    assert await stage.written() == ([] if out else [(P1, "ACTIVE", stage.n1, JOIN)])


async def a_port_a_row_names_is_left(stage: RunHistoryStage) -> None:
    """Its member, a pending join, an owed removal, and another reservation's member."""
    await stage.seed_n1()
    for port, status, intended in (
        ("0/1/1", "ACTIVE", "ACTIVE"),
        ("0/1/2", "FAILED", "ACTIVE"),
        ("0/1/3", "FAILED", "RELEASED"),
    ):
        await stage.seed_row(port, status=status, intended=intended)
        await stage.run_row("add_to_vlan", port=port)
        await stage.run_row("add_to_vlan", port=port, res=str(uuid.uuid4()))
    before = await stage.written()
    await stage.migrate()
    assert await stage.written() == before


# case: (the other reservation's allocation of the number, its row on P1, whether that row
# holds the number for P1)
ANOTHERS = {
    "its_member": ("ACTIVE", {}, True),
    "its_member_on_a_released_allocation": ("RELEASED", {}, False),
    "its_pending_join": ("ACTIVE", {"status": "FAILED", "last_error": "boom"}, False),
    "its_owed_removal": (
        "RELEASED",
        {"status": "FAILED", "intended": "RELEASED", "last_error": "boom"},
        False,
    ),
}


async def a_row_of_another_reservation(stage: RunHistoryStage, case: str) -> None:
    """Only a member on an ACTIVE allocation holds the number for this reservation's port too;
    beside any other row of another reservation the port gets its row on N1."""
    status, row, holds = ANOTHERS[case]
    await stage.seed_n1()
    other = uuid.uuid4()
    theirs = await stage.allocation(stage.vlan, status, apart=True)
    await _change(stage, theirs, reservation_id=other)
    await stage.seed_row(P1, reservation_id=other, vlan_assignment_id=theirs, **row)
    before = await stage.written()
    await stage.run_row("add_to_vlan")
    await stage.migrate()
    after = before + ([] if holds else [(P1, "ACTIVE", stage.n1, JOIN)])
    assert sorted(await stage.written(), key=str) == sorted(after, key=str)


async def _change(stage: RunHistoryStage, allocation: uuid.UUID, **values) -> None:
    async with stage.sessions() as s:
        row = await s.get(VlanAssignment, allocation)
        for name, value in values.items():
            setattr(row, name, value)
        await s.commit()


async def the_direction(stage: RunHistoryStage, *, ended: bool, released: bool) -> None:
    """The newest allocation of the number is the one named; one port has none."""
    await stage.seed_n1()
    newest = await stage.allocation(stage.vlan, "RELEASED" if released else "ACTIVE", apart=True)
    if released:
        await _change(stage, stage.n1, status="RELEASED")
    await stage.run_row("add_to_vlan")
    await stage.run_row("add_to_vlan", port="0/1/9", vlan=77)
    if ended:
        await stage.freeze()
    await stage.migrate()
    joins = not ended and not released
    assert await stage.written() == [
        (P1, "ACTIVE" if joins else "RELEASED", newest, JOIN if joins else REMOVAL)
    ]
    await stage.migrate()
    assert len(await stage.written()) == 1, "a second upgrade adds nothing"


async def the_retry_finishes_the_rows(stage: RunHistoryStage, *, ended: bool) -> None:
    """A port with a run and no row. The migration writes its row, which keeps the number, and
    the retry removes the port, or joins it when the fork still asks for it."""
    await stage.seed_n1()
    with patch.object(l2_join_start, "start_l2_join", new=_no_row_first):
        stage.fault = "record_refused"
        await stage.step("the join", stage.save(P1))
    stage.broken_rule.clear()
    if ended:
        await stage.end()
        await stage.teardown()
    assert stage.members == {(stage.s1, P1, stage.vlan)}
    assert await stage.written() == []
    await stage.migrate()
    assert await stage.pick() != stage.vlan
    if ended:
        await stage.step("tick", stage.tick())
        assert stage.members == set()
        assert await stage.active_numbers() == []
        assert await stage.pick() == stage.vlan
        return
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert [r[:3] for r in await stage.written()] == [(P1, "ACTIVE", stage.n1)]
    await stage.step("a save without the port", stage.save())
    assert stage.members == set()


ELSEWHERE = {"switch_device_ids": [str(uuid.uuid4())], "defined_switch_ids": []}
# case: (N1, the older allocation of the number; the younger one; which of the two is named)
NAMED = {
    "the_older_reaches": ({}, ELSEWHERE, "older"),
    "the_older_was_defined_there": (
        {"switch_device_ids": ELSEWHERE["switch_device_ids"]},
        ELSEWHERE,
        "older",
    ),
    "the_older_is_wired_there": ({"defined_switch_ids": []}, ELSEWHERE, "older"),
    "both_reach": ({}, {}, "younger"),
    "both_reach_and_the_younger_is_released": ({}, {"status": "RELEASED"}, "older"),
    "the_younger_is_active_and_the_older_reaches": ({"status": "RELEASED"}, ELSEWHERE, "older"),
    "none_reaches": (ELSEWHERE, ELSEWHERE, "younger"),
}


async def the_allocation_named(stage: RunHistoryStage, case: str) -> None:
    """A join is pending only on an ACTIVE allocation that reaches P1's switch; otherwise the
    port's removal is owed."""
    older, younger, expected = NAMED[case]
    await stage.seed_n1()
    ids = {"older": stage.n1, "younger": await stage.allocation(stage.vlan, apart=True)}
    await _change(stage, ids["older"], **older)
    await _change(stage, ids["younger"], **younger)
    await stage.run_row("add_to_vlan")
    await stage.migrate()
    joins = case not in ("the_younger_is_active_and_the_older_reaches", "none_reaches")
    assert await stage.written() == [
        (P1, "ACTIVE" if joins else "RELEASED", ids[expected], JOIN if joins else REMOVAL)
    ]


async def a_pending_join_that_holds_nothing(stage: RunHistoryStage, *, same: bool) -> None:
    """P1's pending join is on a RELEASED allocation of the number, where a retry left it when
    it joined the port on another one, N1. `same`: N1 is RELEASED too, and older."""
    await stage.seed_n1()
    gone = await stage.allocation(stage.vlan, "RELEASED")
    if same:
        await _change(stage, stage.n1, status="RELEASED")
    await stage.seed_row(P1, status="FAILED", vlan_assignment_id=gone, last_error="boom")
    await stage.run_row("add_to_vlan")
    await stage.migrate()
    pending = (P1, "ACTIVE", NO_ALLOCATION if same else stage.n1, JOIN)
    old = (P1, "RELEASED", gone, REMOVAL) if same else (P1, "ACTIVE", gone, "boom")
    assert sorted(await stage.written(), key=str) == sorted([pending, old], key=str)
    before = await stage.written()
    await stage.migrate()
    assert len(await stage.written()) == len(before), "a second upgrade adds nothing"
    stage.members.add((stage.s1, P1, stage.vlan))
    for _ in range(3):
        await stage.tick()
    assert stage.members == set()
    await stage.save()
    assert await stage.active_numbers() == []


async def one_pending_join_is_left(stage: RunHistoryStage, *, nil: bool) -> None:
    """P1 was joined in two numbers, and a pending join is on a RELEASED allocation of each:
    both owe their removal, and one join on no allocation is left. `nil`: there was one."""
    await stage.seed_n1()
    await _change(stage, stage.n1, status="RELEASED")
    other = await stage.allocation(77, "RELEASED")
    for allocation, vlan in ((stage.n1, stage.vlan), (other, 77)):
        await stage.seed_row(P1, status="FAILED", vlan_assignment_id=allocation)
        await stage.run_row("add_to_vlan", vlan=vlan)
    if nil:
        await stage.seed_row(
            P1, status="FAILED", vlan_assignment_id=NO_ALLOCATION, last_error="boom"
        )
    await stage.migrate()
    assert sorted(await stage.written(), key=str) == sorted(
        [
            (P1, "RELEASED", stage.n1, REMOVAL),
            (P1, "RELEASED", other, REMOVAL),
            (P1, "ACTIVE", NO_ALLOCATION, "boom" if nil else JOIN),
        ],
        key=str,
    )


async def a_row_on_no_allocation(stage: RunHistoryStage, **row) -> None:
    """P1's pending join on a RELEASED allocation owes its removal, and P1's row on no
    allocation, whatever it says, is the one pending join that is left. The rows on none of
    another port, switch, and reservation, and a settled one of P1, stay as they are."""
    await stage.seed_n1()
    await _change(stage, stage.n1, status="RELEASED")
    await stage.seed_row(P1, status="FAILED", last_error="boom")
    none = {"vlan_assignment_id": NO_ALLOCATION, "last_error": "none", **row}
    owed = {"status": "FAILED", "intended": "RELEASED"}
    turned = await stage.seed_row(P1, **none, attempts=12)
    others = [
        await stage.seed_row(P2, **none),
        await stage.seed_row(P1, switch=stage.s2, **none),
        await stage.seed_row(P1, reservation_id=uuid.uuid4(), **{**none, **owed}),
        await stage.seed_row(P1, **{**none, "status": "RELEASED"}),
    ]
    before = [await stage.row(r) for r in others]
    await stage.run_row("add_to_vlan")
    for _ in range(2):
        await stage.migrate()
        assert await stage.row(turned) == ("FAILED", "ACTIVE", NO_ALLOCATION)
        assert [await stage.row(r) for r in others] == before
        rows = [r for r in await stage.written() if r[3] != "none"]
        assert sorted(rows, key=str) == [
            (P1, "ACTIVE", NO_ALLOCATION, JOIN),
            (P1, "RELEASED", stage.n1, REMOVAL),
        ]


async def an_ended_reservation_gets_no_join(stage: RunHistoryStage) -> None:
    """A pinned pending join on a RELEASED allocation of the number, and one on none: the
    first owes its removal, and the second is left as it is."""
    await stage.seed_n1()
    await _change(stage, stage.n1, status="RELEASED")
    await stage.seed_row(P1, status="FAILED", last_error=PINNED)
    await stage.seed_row(P2, status="FAILED", vlan_assignment_id=NO_ALLOCATION, last_error="boom")
    await stage.run_row("add_to_vlan")
    await stage.freeze()
    await stage.migrate()
    assert await stage.written() == [
        (P1, "RELEASED", stage.n1, REMOVAL),
        (P2, "ACTIVE", NO_ALLOCATION, "boom"),
    ]


async def a_pending_join_of_an_ended_reservation(stage: RunHistoryStage, *, pinned: bool) -> None:
    """It owes its removal after the upgrade, its claim gone, and the retry frees the number;
    one with a pinned reason is left as it is."""
    await stage.seed_n1()
    reason = PINNED if pinned else "boom"
    await stage.seed_row(
        P1,
        status="FAILED",
        attempts=12,
        last_error=reason,
        claimed_until=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    stage.members.add((stage.s1, P1, stage.vlan))
    await stage.freeze()
    await stage.migrate()
    left = ("ACTIVE", reason) if pinned else ("RELEASED", REMOVAL)
    assert await stage.written() == [(P1, left[0], stage.n1, left[1])]
    await stage.tick()
    assert (stage.members == set()) is not pinned
    assert (await stage.active_numbers() == []) is not pinned


async def a_claimed_join_on_no_allocation(stage: RunHistoryStage, *, claimed: bool) -> None:
    """A retry held P1's pending join, on no allocation yet, when execution stopped for the
    upgrade (issue #2527). The migration leaves the row, and so do the teardown and a tick
    while the claim is live; the first tick after it settles the row. `claimed` False: the
    claim had ended before the reservation did, and the teardown settles it."""
    until = datetime.now(timezone.utc) + timedelta(minutes=5 if claimed else -5)
    where = {"vlan_assignment_id": NO_ALLOCATION, "last_error": "boom", "claimed_until": until}
    row = await stage.seed_row(P1, status="FAILED", attempts=1, **where)
    await stage.migrate()
    left = [(P1, "ACTIVE", NO_ALLOCATION, "boom")]
    assert await stage.written() == left
    async with stage.sessions() as s:
        stored = (await s.get(L2PortAssignment, row)).claimed_until
    assert stored.replace(tzinfo=timezone.utc) == until
    await stage.freeze()
    assert await stage.teardown() == []
    if claimed:
        assert await stage.tick() == []
        assert await stage.written() == left
        await stage.end_claims()
        assert await stage.tick() == []
    assert await stage.written() == []
    assert (await stage.last_error(row)).endswith("the reservation has ended; it was: boom")


async def a_claimed_join_of_a_live_reservation(stage: RunHistoryStage) -> None:
    """The same row while its reservation is live is joined once the claim has ended."""
    await stage.seed_n1()
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    where = {"vlan_assignment_id": NO_ALLOCATION, "last_error": "boom", "claimed_until": until}
    row = await stage.seed_row(P1, status="FAILED", attempts=1, **where)
    await stage.migrate()
    assert await stage.tick(P1) == []
    await stage.end_claims()
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert await stage.row(row) == ("ACTIVE", "ACTIVE", stage.n1)
