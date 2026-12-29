"""The staged retry batch in which one join of the first reservation raises, shared by
test_raised_apply_leaves_the_batch_going.py (SQLite) and
test_raised_apply_leaves_the_batch_going_live_pg.py (PostgreSQL 16), so both run it
through the real retry tick and manual retry (WIRE-RETRY-26, issue #2232).

Six FAILED L2 rows, oldest first, so A is applied first:

- A: a pending join of (S1, P1), the one whose record raises, and one of (S1, P2), both on
  A's allocation V, and a row that owes the removal of (S2, P5) from A's allocation in S2's
  component, which D's ACTIVE membership of that port in the same number supersedes;
- B: a row that owes the removal of (S1, P3), and a pending join of (S2, P4) that names no
  allocation;
- C: a row that owes the removal of (S1, P5), which D's ACTIVE membership supersedes.

`raising(fault)` makes the join's record raise in one of two ways:

- `lost_rounds`: a second writer, on its own session, moves the row from V to A's other
  allocation X after each round's read, and back before the next, so the record loses its
  three rounds and raises the real LiveRowWriteRefused;
- `undo_error`: a second writer releases V once the add has landed, so the join loses its
  allocation and is undone, and the first read of the undo raises a database error.

`seed_landed_join(names)` turns A's two joins into ones whose own allocation is unusable
(RELEASED, or none), so the pass drives them on V, and adds a row of A that owes (S1, P5) on V.
`unrecorded_join()` then makes the first statement of the join's record raise a database
error: the add has landed, and the row it was started on names V (WIRE-L2-9).
`seed_second_raising_reservation` and `seed_second_component` add another such join, of B or
of A, in S2's component, beside a row that owes a removal on the allocation it is driven on.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import patch

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_membership_service, vlan_service
from app.services.l2_join_start import JOIN_STARTED
from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from tests._held_allocation_stage import P1, P2, P3
from tests._refused_join_stage import (
    B_VLAN,
    C_VLAN,
    NIL,
    OLD,
    P4,
    P5,
    SEEDED_ATTEMPTS,
    SEEDED_REASON,
    RefusedJoinStage,
)

V_VLAN, X_VLAN, A2_VLAN, B2_VLAN = 300, 301, 302, 304
# Text of the database error, which must reach no log line of the tick.
DB_TEXT = "UPDATE secret_table password=hunter2"
FAULTS = {"lost_rounds": "LiveRowWriteRefused", "undo_error": "OperationalError"}


class RaisedApplyStage(RefusedJoinStage):
    async def seed_batch(self) -> None:
        held = {"status": "ACTIVE", "attempts": 0, "last_error": None}
        self.va_v = await self.allocation(self.a, V_VLAN, self.s1)
        self.va_x = await self.allocation(self.a, X_VLAN, self.s1)
        self.va_a2 = await self.allocation(self.a, A2_VLAN, self.s2)
        self.va_b = await self.allocation(self.b, B_VLAN, self.s1)
        self.va_c = await self.allocation(self.c, C_VLAN, self.s1)
        self.va_d = await self.allocation(self.d, C_VLAN, self.s1, fabric=uuid.uuid4())
        self.va_d2 = await self.allocation(self.d, A2_VLAN, self.s2, fabric=uuid.uuid4())
        self.raised = await self.failed_row(self.a, self.s1, P1, "ACTIVE", self.va_v)
        self.a_next = await self.failed_row(self.a, self.s1, P2, "ACTIVE", self.va_v, age=1)
        self.a_owed = await self.failed_row(self.a, self.s2, P5, "RELEASED", self.va_a2, age=2)
        self.b_owed = await self.failed_row(self.b, self.s1, P3, "RELEASED", self.va_b, age=3)
        self.b_join = await self.failed_row(self.b, self.s2, P4, "ACTIVE", age=4)
        self.c_owed = await self.failed_row(self.c, self.s1, P5, "RELEASED", self.va_c, age=5)
        self.d_row = await self.failed_row(self.d, self.s1, P5, "ACTIVE", self.va_d, **held)
        self.d_row2 = await self.failed_row(self.d, self.s2, P5, "ACTIVE", self.va_d2, **held)
        # The second writer's moves of the row that raises.
        self.moves = 0

    @property
    def wired(self) -> tuple:
        return ((self.s1, P1), (self.s1, P2), (self.s2, P4))

    @contextmanager
    def raising(self, fault: str):
        with {"lost_rounds": self._lost_rounds, "undo_error": self._undo_error}[fault]():
            yield

    @contextmanager
    def _lost_rounds(self):
        real = l2_membership_service._find_reusable_failed

        async def _move(to) -> None:
            async with self.sessions() as writer:
                await writer.execute(
                    update(L2PortAssignment)
                    .where(L2PortAssignment.id == self.raised)
                    .values(vlan_assignment_id=to)
                )
                await writer.commit()

        async def _read_then_moved(db, res, switch, port, **kwargs):
            raised = (str(res), str(switch), port) == (self.a, self.s1, P1)
            if raised and self.moves:
                await _move(self.va_v)
            found = await real(db, res, switch, port, **kwargs)
            if raised:
                assert found[0].id == self.raised
                await _move(self.va_x)
                self.moves += 1
            return found

        with patch.object(l2_membership_service, "_find_reusable_failed", new=_read_then_moved):
            yield

    @contextmanager
    def _undo_error(self, error: BaseException | None = None):
        real = vlan_service.hold_active_allocation

        async def _released_first(db, allocation_id):
            if allocation_id == self.va_v:
                async with self.sessions() as writer:
                    await writer.execute(
                        update(VlanAssignment)
                        .where(VlanAssignment.id == self.va_v)
                        .values(status="RELEASED")
                    )
                    await writer.commit()
            return await real(db, allocation_id)

        holds_number = l2_membership_service.port_holds_number_live

        async def _broken(db, switch, port, *args, **kwargs):
            if port == P1:
                raise error or OperationalError(DB_TEXT, {}, Exception(DB_TEXT))
            return await holds_number(db, switch, port, *args, **kwargs)

        with (
            patch.object(vlan_service, "hold_active_allocation", new=_released_first),
            patch.object(l2_membership_service, "port_holds_number_live", new=_broken),
        ):
            yield

    async def seed_landed_join(self, names: str) -> None:
        async with self.sessions() as s:
            await s.execute(
                update(VlanAssignment)
                .where(VlanAssignment.id == self.va_x)
                .values(status="RELEASED")
            )
            await s.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.id.in_((self.raised, self.a_next)))
                .values(vlan_assignment_id={"released": self.va_x, "none": NIL}[names])
            )
            await s.commit()
        self.v_owed = await self.failed_row(self.a, self.s1, P5, "RELEASED", self.va_v, age=6)

    async def seed_second_raising_reservation(self) -> None:
        """B's join of (S2, P4) is driven on `va_b2`, which a row of B owes a removal from."""
        self.va_b2 = await self.allocation(self.b, B2_VLAN, self.s2)
        self.b2_owed = await self.failed_row(self.b, self.s2, P5, "RELEASED", self.va_b2, age=7)

    async def seed_second_component(self) -> None:
        """A join of (S2, P1) by A, driven on `va_a2`, which A's superseded row is on."""
        await self.failed_row(self.a, self.s2, P1, "ACTIVE", age=7)

    async def check_kept(self, *kept: tuple[uuid.UUID, int]) -> None:
        for va, vlan in kept:
            assert await self.va_status(va) == "ACTIVE", vlan
            assert ("delete_vlan", None, vlan) not in self.drives

    @contextmanager
    def unrecorded_join(
        self, *, freeze: bool = False, claim_expires: bool = False, also: tuple[str, ...] = ()
    ):
        """The records of A's joins, and of those of the reservations in `also`, raise.
        `freeze`: A is frozen while its add is on the wire. `claim_expires`: the drive
        claim of its row has run out by then too."""

        real = l2_membership_service.hold_wiring_state

        async def _broken(db, res):
            if str(res) not in (self.a, *also):
                return await real(db, res)
            if freeze:
                await self.freeze()
            if claim_expires:
                async with self.sessions() as s:
                    await s.execute(
                        update(L2PortAssignment)
                        .where(L2PortAssignment.id == self.raised)
                        .values(claimed_until=OLD)
                    )
                    await s.commit()
            raise OperationalError(DB_TEXT, {}, Exception(DB_TEXT))

        with patch.object(l2_membership_service, "hold_wiring_state", new=_broken):
            yield

    async def check_the_landed_join_keeps_its_number(self) -> None:
        """P1's add landed on V and could not be recorded: its row names V, so V is ACTIVE and
        its VLAN is not deleted, while the allocation of A's superseded row is released."""
        assert ("add_to_vlan", P1, V_VLAN) in self.drives
        assert ("remove_from_vlan", P1, V_VLAN) not in self.drives
        row = await self.get(self.raised)
        assert (row.status, row.vlan_assignment_id) == ("FAILED", self.va_v)
        assert (await self.get(self.v_owed)).status == "RELEASED"
        assert await self.va_status(self.va_v) == "ACTIVE"
        assert ("delete_vlan", None, V_VLAN) not in self.drives
        assert (await self.get(self.a_owed)).status == "RELEASED"
        assert await self.va_status(self.va_a2) == "RELEASED"

    async def check_the_row_that_raised(self, fault: str) -> None:
        """Lost rounds leave the row as the join's start wrote it, its attempts as loaded and
        its drive claim live, where the second writer moved it. A raised undo leaves the owed
        removal its own record wrote."""
        status, intended, attempts, reason, claimed_until, va = await self.written(self.raised)
        if fault == "lost_rounds":
            assert self.moves == 3
            assert (status, intended, attempts, reason, va) == (
                "FAILED",
                "ACTIVE",
                SEEDED_ATTEMPTS,
                JOIN_STARTED,
                self.va_x,
            )
            assert claimed_until is not None
        else:
            assert (status, intended, attempts, reason, claimed_until, va) == (
                "FAILED",
                "RELEASED",
                SEEDED_ATTEMPTS + 1,
                JOIN_UNDO_PENDING_REMOVAL,
                None,
                self.va_v,
            )

    async def check_a_s_other_rows(self) -> None:
        """A's join after the one that raised is not driven and stays as loaded; the
        allocation of A's superseded row is released."""
        assert await self.written(self.a_next) == (
            "FAILED",
            "ACTIVE",
            SEEDED_ATTEMPTS,
            SEEDED_REASON,
            None,
            self.va_v,
        )
        assert ("add_to_vlan", P2, V_VLAN) not in self.drives
        assert (await self.get(self.a_owed)).status == "RELEASED"
        assert await self.va_status(self.va_a2) == "RELEASED"

    async def check_the_rest_of_the_batch(self) -> None:
        """B's rows are driven, C's is superseded, and D's memberships are untouched."""
        assert (await self.get(self.b_owed)).status == "RELEASED"
        assert (await self.get(self.b_join)).status == "ACTIVE"
        assert (await self.get(self.c_owed)).status == "RELEASED"
        for va in (self.va_b, self.va_c):
            assert await self.va_status(va) == "RELEASED"
        for row, va in ((self.d_row, self.va_d), (self.d_row2, self.va_d2)):
            assert await self.written(row) == ("ACTIVE", "ACTIVE", 0, None, None, va)
            assert await self.va_status(va) == "ACTIVE"
