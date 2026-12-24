"""Each L1 and L2 insert branch losing its write to another writer's live row of the key
(issue #2029).

Shared by the SQLite suite (test_ledger_one_live_row_per_key.py) and the Postgres-live
suite (test_ledger_one_live_row_per_key_live_pg.py), so one table is judged on both
databases. The writers are every insert branch of the two ledgers:

- L1: `record_l1_connect`'s ACTIVE insert ("build") and its frozen park's insert
  ("frozen-park", on a frozen reservation), `record_l1_failed`'s key insert for a build
  ("build-failure") and for a removal ("release-failure");
- L2: `record_l2_membership_active`'s ACTIVE insert ("build") and its frozen park's
  insert ("frozen-park"), `record_l2_failed`'s key insert for a build and a removal.

One winner more, "active-then-frozen", leaves an ACTIVE row on a frozen reservation.
`race` runs the loser in one session; the first time it commits, the winner first runs
to its own commit in another session, so the winner's live row lands between the
loser's reads and its insert, and the loser's insert is refused by the one-live-row
index (the race is real: `race` answers what each of the loser's inserts answered).
`serial` runs the same two writers one after the other, the winner first.

The invariant (I2 of the issue's decision): after a race the key holds exactly one live
row, in the state the serial order (the winner first) leaves, written out by hand in
SERIAL. An L1 or L2 row records no route list, so unlike L3 (#2007) the race leaves
nothing the serial order would not: the loser's lost round reads the key as the serial
loser does, the winner committed, and takes the same update branch.
"""

import uuid
from unittest.mock import patch

from app.models.vlan_assignment import VlanAssignment
from app.services import l1_assignment_service, l2_membership_service
from app.services.l1_assignment_service import (
    FROZEN_BUILD_PENDING_RELEASE,
    freeze_reservation_wiring,
    record_l1_connect,
    record_l1_failed,
)
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    record_l2_failed,
    record_l2_membership_active,
)

from tests._wiring_state_row import give_state_row

CA, CB = "1/1", "1/2"
PORT = "0/0/7"
LAYERS = ("l1", "l2")
SERVICES = {"l1": l1_assignment_service, "l2": l2_membership_service}


class Key:
    """One ledger key of one layer: (reservation, switch, pair) on L1, (reservation,
    switch, port, allocation) on L2. `allocation` creates the L2 allocation it names."""

    def __init__(self, layer: str, res=None, sw=None):
        self.layer = layer
        self.res = res or uuid.uuid4()
        self.sw = sw or uuid.uuid4()
        self.va: uuid.UUID | None = None

    async def allocation(self, session_factory) -> None:
        if self.layer != "l2":
            return
        async with session_factory() as s:
            va = VlanAssignment(
                reservation_id=self.res,
                fabric_id=uuid.uuid4(),
                vlan_id=100,
                switch_device_ids=[str(self.sw)],
                defined_switch_ids=[str(self.sw)],
                status="ACTIVE",
            )
            s.add(va)
            await s.commit()
            self.va = va.id

    async def build(self, s):
        if self.layer == "l1":
            return await record_l1_connect(s, self.res, self.sw, CB, CA)
        return await record_l2_membership_active(s, self.res, self.va, self.sw, PORT)

    async def failure(self, s, intended: str, attempts: int, error: str):
        if self.layer == "l1":
            return await record_l1_failed(
                s, self.res, self.sw, CA, CB, attempts, error, intended=intended
            )
        return await record_l2_failed(
            s, self.res, self.va, self.sw, PORT, attempts, error, intended=intended
        )


async def _active_then_frozen(key, s):
    """A build, then the reservation's wiring frozen: an ACTIVE row on a frozen
    reservation, as a terminal teardown finds it before its park."""
    row = await key.build(s)
    await freeze_reservation_wiring(s, key.res)
    return row


def _failure(intended, attempts, error):
    async def write(key, s):
        return await key.failure(s, intended, attempts, error)

    return write


async def _build(key, s):
    return await key.build(s)


WRITERS = {
    "build": _build,
    "frozen-park": _build,
    "build-failure": _failure("ACTIVE", 3, "loser build"),
    "release-failure": _failure("RELEASED", 3, "loser removal"),
}
WINNERS = {
    "build": _build,
    "frozen-park": _build,
    "build-failure": _failure("ACTIVE", 2, "winner build"),
    "release-failure": _failure("RELEASED", 2, "winner removal"),
    "active-then-frozen": _active_then_frozen,
}
FROZEN = {"frozen-park"}

ACTIVE = ("ACTIVE", "ACTIVE", 0, None)


def _serial(layer: str) -> dict:
    """(loser, winner): the key's one live row, (status, intended, attempts,
    last_error), when the two run serially, the winner first, then the loser."""
    frozen_build = FROZEN_BUILD_PENDING_RELEASE if layer == "l1" else FROZEN_JOIN_PENDING_REMOVAL
    table = {
        # Not frozen. An ACTIVE row is returned unchanged, and a build failure never
        # changes it (WIRE-LEDGER-2, WIRE-LEDGER-7).
        ("build", "build"): ACTIVE,
        ("build-failure", "build"): ACTIVE,
        # A FAILED row is flipped ACTIVE in place by the compare-and-swap, its attempts
        # kept.
        ("build", "build-failure"): ("ACTIVE", "ACTIVE", 2, None),
        ("build", "release-failure"): ("ACTIVE", "ACTIVE", 2, None),
        # A failure is written on the row, its attempts added (WIRE-LEDGER-6).
        ("release-failure", "build"): ("FAILED", "RELEASED", 3, "loser removal"),
        ("build-failure", "build-failure"): ("FAILED", "ACTIVE", 5, "loser build"),
        ("build-failure", "release-failure"): ("FAILED", "ACTIVE", 5, "loser build"),
        ("release-failure", "build-failure"): ("FAILED", "RELEASED", 5, "loser removal"),
        ("release-failure", "release-failure"): ("FAILED", "RELEASED", 5, "loser removal"),
        # Frozen. A build failure with a retryable reason records the teardown's park,
        # intended RELEASED, attempts 0 (WIRE-LEDGER-17); a frozen build parks the row
        # (WIRE-LEDGER-4), its attempts kept.
        ("frozen-park", "build-failure"): ("FAILED", "RELEASED", 0, frozen_build),
        ("frozen-park", "release-failure"): ("FAILED", "RELEASED", 2, frozen_build),
        ("release-failure", "frozen-park"): (
            "FAILED",
            "RELEASED",
            3,
            # L2 keeps the reason of a row parked for an add that landed on its number
            # on a failed removal (WIRE-LEDGER-16, #1413).
            "loser removal" if layer == "l1" else frozen_build,
        ),
        # An ACTIVE row on a frozen reservation: a build failure never changes it.
        ("build-failure", "active-then-frozen"): ACTIVE,
    }
    if layer == "l1":
        table[("frozen-park", "frozen-park")] = ("FAILED", "RELEASED", 0, frozen_build)
        table[("build-failure", "frozen-park")] = ("FAILED", "RELEASED", 0, "loser build")
    else:
        # L2: a frozen join's park, or a build failure, leaves a row already parked for
        # an add that landed on its number as it is (WIRE-LEDGER-4, WIRE-LEDGER-17).
        table[("frozen-park", "frozen-park")] = ("FAILED", "RELEASED", 0, frozen_build)
        table[("build-failure", "frozen-park")] = ("FAILED", "RELEASED", 0, frozen_build)
    return table


SERIAL = {layer: _serial(layer) for layer in LAYERS}
PAIRS = [(layer, loser, winner) for layer in LAYERS for (loser, winner) in SERIAL[layer]]


def pair_id(pair) -> str:
    layer, loser, winner = pair
    return f"{layer}-{loser}-loses-to-{winner}"


async def _freeze_if_needed(session_factory, key, loser, winner) -> None:
    if loser in FROZEN or winner in FROZEN:
        async with session_factory() as s:
            await freeze_reservation_wiring(s, key.res)


async def race(session_factory, key: Key, loser: str, winner: str):
    """Run `loser`; the first time it commits, `winner` first runs to its commit in a
    session of its own: the winner's row lands between the loser's reads and its insert.
    Answer (the loser's answer, what each of the loser's inserts answered). The freeze of
    "active-then-frozen" waits for the loser's round, which holds the wiring state, so it
    runs once that round is rolled back."""
    await give_state_row(session_factory, key.res)
    await _freeze_if_needed(session_factory, key, loser, winner)
    freezes_after = winner == "active-then-frozen"
    service = SERVICES[key.layer]
    real_insert = service.insert_live_row
    inserts: list[bool] = []

    async with session_factory() as s:

        async def recorded_insert(db, row, what):
            committed = await real_insert(db, row, what)
            if db is s:
                inserts.append(committed)
            return committed

        real_commit = s.commit
        ran = []

        async def commit_after_the_winner():
            if not ran:
                ran.append(1)
                async with session_factory() as other:
                    await WINNERS["build" if freezes_after else winner](key, other)
            await real_commit()

        real_rollback = s.rollback

        async def rollback_then_freeze():
            await real_rollback()
            if freezes_after and len(ran) == 1:
                ran.append(2)
                async with session_factory() as other:
                    await freeze_reservation_wiring(other, key.res)

        with (
            patch.object(s, "commit", new=commit_after_the_winner),
            patch.object(s, "rollback", new=rollback_then_freeze),
            patch.object(service, "insert_live_row", new=recorded_insert),
        ):
            row = await WRITERS[loser](key, s)
    return row, inserts


async def serial(session_factory, key: Key, loser: str, winner: str):
    """Run `winner`, then `loser`, each to its commit in a session of its own. Answer the
    loser's answer."""
    await _freeze_if_needed(session_factory, key, loser, winner)
    async with session_factory() as s:
        await WINNERS[winner](key, s)
    async with session_factory() as s:
        return await WRITERS[loser](key, s)
