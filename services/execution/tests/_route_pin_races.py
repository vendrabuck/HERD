"""Each route-pin insert branch losing its insert to another writer's pin (issue #2007).

Shared by the SQLite suite (test_route_pin_one_live_per_key.py) and the Postgres-live
suite (test_route_pin_one_live_per_key_live_pg.py), so one table is judged on both
databases. The writers are the three insert branches: `record_route_active`'s ACTIVE
insert ("active") and its frozen park's insert ("frozen-park", on a frozen
reservation), and `record_route_failed`'s key insert for a build ("build-failure") and
a removal ("release-failure"). `race` runs the loser in one session; the first time it
commits, the winner first runs to its own commit in another session, so the winner's
pin lands between the loser's reads and its insert, and the loser's insert is refused
by the one-live-pin index. The expected end of each pair is written out by hand: what
the serial order (the winner first, then the loser) leaves.
"""

from unittest.mock import patch

from app.services import route_service
from app.services.l1_assignment_service import freeze_reservation_wiring
from app.services.route_service import (
    FROZEN_PROVISION_PENDING_REMOVAL,
    TEARDOWN_PENDING_REMOVAL,
    record_route_active,
    record_route_failed,
)

WIN_ROUTES = [{"destination": "10.9.0.0/24", "next_hop": "192.0.2.9", "interface": "eth9"}]
LOSE_ROUTES = [{"destination": "10.5.0.0/24", "next_hop": "192.0.2.5", "interface": "eth5"}]


async def _active(s, res, sw, routes):
    return await record_route_active(s, res, sw, routes)


def _failure(intended, attempts, error):
    async def write(s, res, sw, routes):
        return await record_route_failed(s, res, sw, routes, attempts, error, intended=intended)

    return write


WRITERS = {
    "active": _active,
    "frozen-park": _active,
    "build-failure": _failure("ACTIVE", 3, "loser build"),
    "release-failure": _failure("RELEASED", 3, "loser removal"),
}
WINNERS = {
    "active": _active,
    "frozen-park": _active,
    "build-failure": _failure("ACTIVE", 2, "winner build"),
    "release-failure": _failure("RELEASED", 2, "winner removal"),
}

UNION = WIN_ROUTES + LOSE_ROUTES
# (loser, winner): what the key's one live pin holds after the race, (status, intended,
# attempts, last_error, routes): the serial order, the winner first, then the loser.
RACES = {
    # Not frozen. An ACTIVE winner is returned unchanged; a build failure never changes
    # it (WIRE-LEDGER-7).
    ("active", "active"): ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
    ("build-failure", "active"): ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
    # A FAILED winner is flipped ACTIVE by the compare-and-swap with the loser's routes.
    ("active", "build-failure"): ("ACTIVE", "ACTIVE", 2, None, LOSE_ROUTES),
    ("active", "release-failure"): ("ACTIVE", "ACTIVE", 2, None, LOSE_ROUTES),
    # A failure is written on the winner, its attempts added.
    ("release-failure", "active"): ("FAILED", "RELEASED", 3, "loser removal", LOSE_ROUTES),
    ("build-failure", "build-failure"): ("FAILED", "ACTIVE", 5, "loser build", LOSE_ROUTES),
    ("build-failure", "release-failure"): ("FAILED", "ACTIVE", 5, "loser build", LOSE_ROUTES),
    ("release-failure", "build-failure"): (
        "FAILED",
        "RELEASED",
        5,
        "loser removal",
        LOSE_ROUTES,
    ),
    ("release-failure", "release-failure"): (
        "FAILED",
        "RELEASED",
        5,
        "loser removal",
        LOSE_ROUTES,
    ),
    # Frozen. The park keeps the winner's routes and adds the loser's (WIRE-LEDGER-4); a
    # build failure records the teardown's park (WIRE-LEDGER-17).
    ("frozen-park", "frozen-park"): (
        "FAILED",
        "RELEASED",
        0,
        FROZEN_PROVISION_PENDING_REMOVAL,
        UNION,
    ),
    ("frozen-park", "build-failure"): (
        "FAILED",
        "RELEASED",
        0,
        FROZEN_PROVISION_PENDING_REMOVAL,
        UNION,
    ),
    ("frozen-park", "release-failure"): (
        "FAILED",
        "RELEASED",
        2,
        FROZEN_PROVISION_PENDING_REMOVAL,
        UNION,
    ),
    ("build-failure", "frozen-park"): (
        "FAILED",
        "RELEASED",
        0,
        TEARDOWN_PENDING_REMOVAL,
        LOSE_ROUTES,
    ),
    ("release-failure", "frozen-park"): ("FAILED", "RELEASED", 3, "loser removal", LOSE_ROUTES),
}
FROZEN = {"frozen-park"}


async def race(session_factory, loser: str, winner: str, res, sw):
    """Run `loser`; the first time it commits, `winner` first runs to its commit in a
    session of its own: the winner's pin lands between the loser's reads and its
    insert. Answer (the loser's answer, what each of its inserts answered)."""
    if loser in FROZEN or winner in FROZEN:
        async with session_factory() as s:
            await freeze_reservation_wiring(s, res)
    inserts: list[bool] = []
    real_insert = route_service._insert_live_pin

    async def recorded_insert(db, row):
        committed = await real_insert(db, row)
        if db is s:
            inserts.append(committed)
        return committed

    async with session_factory() as s:
        real_commit = s.commit
        ran = []

        async def commit_after_the_winner():
            if not ran:
                ran.append(1)
                async with session_factory() as other:
                    await WINNERS[winner](other, res, sw, WIN_ROUTES)
            await real_commit()

        with (
            patch.object(s, "commit", new=commit_after_the_winner),
            patch.object(route_service, "_insert_live_pin", new=recorded_insert),
        ):
            row = await WRITERS[loser](s, res, sw, LOSE_ROUTES)
    return row, inserts
