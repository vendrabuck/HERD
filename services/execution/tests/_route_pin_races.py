"""Each route-pin insert branch losing its insert to another writer's pin (issue #2007).

Shared by the SQLite suite (test_route_pin_one_live_per_key.py) and the Postgres-live
suite (test_route_pin_one_live_per_key_live_pg.py), so one table is judged on both
databases. The writers are the three insert branches: `record_route_active`'s ACTIVE
insert ("active") and its frozen park's insert ("frozen-park", on a frozen
reservation), and `record_route_failed`'s key insert for a build ("build-failure") and
a removal ("release-failure"); one winner more, "active-then-frozen", leaves an ACTIVE
pin on a frozen reservation. `race` runs the loser in one session; the first time it
commits, the winner first runs to its own commit in another session, so the winner's
pin lands between the loser's reads and its insert, and the loser's insert is refused
by the one-live-pin index. `serial` runs the same two writers one after the other, the
winner first. The expected end of each pair is written out by hand: SERIAL for the
serial order, RACES for the race.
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

from tests._wiring_state_row import give_state_row

WIN_ROUTES = [{"destination": "10.9.0.0/24", "next_hop": "192.0.2.9", "interface": "eth9"}]
LOSE_ROUTES = [{"destination": "10.5.0.0/24", "next_hop": "192.0.2.5", "interface": "eth5"}]


async def _active(s, res, sw, routes):
    return await record_route_active(s, res, sw, routes)


async def _active_then_frozen(s, res, sw, routes):
    """A provision, then the reservation's wiring frozen: an ACTIVE pin on a frozen
    reservation, as a terminal teardown finds it before its park."""
    row = await record_route_active(s, res, sw, routes)
    await freeze_reservation_wiring(s, res)
    return row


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
    "active-then-frozen": _active_then_frozen,
}

UNION = WIN_ROUTES + LOSE_ROUTES
# (loser, winner): what the key's one live pin holds, (status, intended, attempts,
# last_error, routes), when the two run serially, the winner first, then the loser. The
# race does not change the order in which a writer's decision is made, so SERIAL is also
# what the race leaves, but for the routes (see RACES).
SERIAL = {
    # Not frozen. An ACTIVE pin is returned unchanged; a build failure never changes it
    # (WIRE-LEDGER-7).
    ("active", "active"): ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
    ("build-failure", "active"): ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
    # A FAILED pin is flipped ACTIVE by the compare-and-swap with the provision's routes.
    ("active", "build-failure"): ("ACTIVE", "ACTIVE", 2, None, LOSE_ROUTES),
    ("active", "release-failure"): ("ACTIVE", "ACTIVE", 2, None, LOSE_ROUTES),
    # A failure is written on the pin, its attempts added, its routes set.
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
    # Frozen. The park keeps the pin's routes and adds the provision's (WIRE-LEDGER-4);
    # a build failure records the teardown's park (WIRE-LEDGER-17).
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
    # An ACTIVE pin on a frozen reservation: a build failure never changes it.
    ("build-failure", "active-then-frozen"): ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
}

# (loser, winner): what the key's one live pin holds after the race (issue #2007). The
# loser computed its routes without seeing the winner's pin, and the winner never saw
# the loser's, so the pin records the routes of both, the winner's first (`UNION`):
# the loser's lost round widens an ACTIVE winner, flips a FAILED one with the union,
# and writes its failure with the union. Every other value is the serial order's, but
# for two direction rules of a build failure: one that loses to a pending removal
# (FAILED intended RELEASED) leaves it a pending removal with its own attempts and
# reason; one that loses to an ACTIVE pin missing any of its routes writes the pin
# FAILED intended ACTIVE, its attempts added and its reason, so the build is driven
# again (on a frozen reservation, the park of WIRE-LEDGER-17). The case of an ACTIVE
# pin that already records all of them, which writes nothing, is SUBSET.
RACES = {key: (*values[:4], UNION) for key, values in SERIAL.items()}
RACES[("build-failure", "active")] = ("FAILED", "ACTIVE", 3, "loser build", UNION)
RACES[("build-failure", "active-then-frozen")] = (
    "FAILED",
    "RELEASED",
    0,
    TEARDOWN_PENDING_REMOVAL,
    UNION,
)
RACES[("build-failure", "release-failure")] = ("FAILED", "RELEASED", 2, "winner removal", UNION)
RACES[("build-failure", "frozen-park")] = (
    "FAILED",
    "RELEASED",
    0,
    FROZEN_PROVISION_PENDING_REMOVAL,
    UNION,
)
# (loser, winner, the loser's routes): a build failure whose routes the ACTIVE winner
# already records loses the race and writes nothing, as the first round does
# (WIRE-LEDGER-7): the pin ends as the winner left it.
SUBSET = (
    "build-failure",
    "active",
    WIN_ROUTES,
    ("ACTIVE", "ACTIVE", 0, None, WIN_ROUTES),
)
FROZEN = {"frozen-park"}


async def race(session_factory, loser: str, winner: str, res, sw, routes=LOSE_ROUTES):
    """Run `loser` with `routes`; the first time it commits, `winner` first runs to its
    commit in a session of its own: the winner's pin lands between the loser's reads
    and its insert. Answer (the loser's answer, what each of its inserts answered). The
    freeze of "active-then-frozen" waits for the loser's round, which holds the wiring
    state, so it runs once that round is rolled back."""
    await give_state_row(session_factory, res)
    freezes_after = winner == "active-then-frozen"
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
                    await WINNERS["active" if freezes_after else winner](other, res, sw, WIN_ROUTES)
            await real_commit()

        real_rollback = s.rollback

        async def rollback_then_freeze():
            await real_rollback()
            if freezes_after and len(ran) == 1:
                ran.append(2)
                async with session_factory() as other:
                    await freeze_reservation_wiring(other, res)

        with (
            patch.object(s, "commit", new=commit_after_the_winner),
            patch.object(s, "rollback", new=rollback_then_freeze),
            patch.object(route_service, "_insert_live_pin", new=recorded_insert),
        ):
            row = await WRITERS[loser](s, res, sw, routes)
    return row, inserts


async def serial(session_factory, loser: str, winner: str, res, sw):
    """Run `winner`, then `loser`, each to its commit in a session of its own, with no
    race between them. Answer the loser's answer."""
    if loser in FROZEN or winner in FROZEN:
        async with session_factory() as s:
            await freeze_reservation_wiring(s, res)
    async with session_factory() as s:
        await WINNERS[winner](s, res, sw, WIN_ROUTES)
    async with session_factory() as s:
        return await WRITERS[loser](s, res, sw, LOSE_ROUTES)
