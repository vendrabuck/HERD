"""The retry tick's frozen-wiring warning (issue #1501, the owner's piece 4).

Once a reservation's wiring is frozen (its terminal event was handled, WIRE-FREEZE-1),
every wiring row it holds should end RELEASED: the teardown removes the ACTIVE rows and
parks the FAILED builds it can, and the retry channels drive the release-direction
rows. Some rows can stay unsettled with no pass that will settle them (issue #1501 and
section 13 of docs/specs/provisioning-and-wiring.md): a build held by a retry pass at
the teardown whose holder failed, a key-based build failure that committed after the
teardown's read, a release row with a pinned reason, a release that failed up to the
attempts cap, an allocation kept by a FAILED membership. The owner chose to make that
state visible rather than add more settling passes, so this module only reads and
reports; it never drives or writes a row.

The invariant. For every reservation r whose wiring state row is frozen with
`frozen_at` at or before `now - FROZEN_UNSETTLED_AFTER` (or NULL: frozen before the
column existed), and every row of r in LAYERS whose `status` is not "RELEASED":

    the row counts in the tick's one warning line, under its layer, and r counts
    among the line's reservations.

No other row counts: a reservation that is not frozen, frozen more recently than the
threshold, or with no wiring state row is left out, and so is every RELEASED row.

Why each piece is written the way it is:

  - "older than" is measured from the freeze, never from a row's `created_at`. The
    terminal handler freezes first and tears down after, so every ended reservation
    holds ACTIVE rows on a frozen reservation for as long as its teardown runs, and the
    tick then retries the release rows for up to WIRING_RETRY_MAX_ATTEMPTS ticks. A
    row's age says nothing about that: a reservation booked for a week has week-old
    rows the moment it ends.
  - The threshold is a constant, one hour: past the teardown and the retry window at the
    default settings (10 attempts at 60 seconds), so a line names wiring that is no
    longer converging on its own. It is not a setting.
  - The status test is `status != "RELEASED"`, the one settled state, never a list of
    unsettled states: a status the code writes in the future is reported until someone
    decides otherwise. The intended direction, the attempts, the reason, and the claim
    are not read; a FAILED release row under the cap that the tick is still retrying
    counts as much as one no pass will touch.
  - The frozen test is a correlated EXISTS over `reservation_wiring_state`, as in
    wiring_due, and its time test is NULL-tolerant on purpose. It is applied once per
    distinct reservation that holds an unsettled row, not once per row or per ledger
    (`counted_rows`).
  - Bounded. One aggregate statement per tick in the common case (nothing to report),
    over `counted_rows`: each ledger's rows that are not RELEASED, read through its
    partial index `ix_<table>_unreleased_reservation` (`status <> 'RELEASED'`, migration
    0022; an index-only scan on Postgres), then their distinct reservations, then the
    frozen test on each of those. With U the rows that are not RELEASED (the live wiring
    of every active reservation plus what is stuck) and R their distinct reservations,
    it costs O(U) index reads plus R primary-key probes of `reservation_wiring_state`, or
    one pass over that table where the planner finds the pass cheaper (it holds one
    narrow row per reservation ever wired), never a read of the RELEASED history the
    ledgers keep. Measured on Postgres 16 with 340,000 RELEASED ledger rows, about 3,400
    rows that are not, and about 20,000 wiring state rows: 4.3 ms, one pass over the
    state table; with about 500,000 wiring state rows the planner switched to 203
    primary-key probes, 2.0 ms. Only when a reservation qualifies does one id read
    follow. The line lists at most FROZEN_UNSETTLED_LIST_LIMIT reservation ids, oldest
    freeze first, with the total, so its size does not grow with the number of
    reservations.
  - The line carries reservation ids, layer names, row counts, and the threshold in
    seconds; no reason text, no driver output, no route or port content.

What it does not see (known limits, stated in the specification's section 13): a row
that is RELEASED while the device disagrees (a frozen release that drove a stale plan,
issue #1481), a VLAN definition left on a switch under a RELEASED allocation
(`defined_switch_ids`; a superseded delete keeps that list by design), and a reservation
whose terminal event never froze its wiring. It repeats on every tick while the rows
stay as they are; there is no acknowledgement.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, distinct, func, literal, or_, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment

# How long after the freeze a row that is not RELEASED is reported.
FROZEN_UNSETTLED_AFTER = timedelta(hours=1)
# At most this many reservation ids on one line; the line always carries the total.
FROZEN_UNSETTLED_LIST_LIMIT = 10
# The fixed log action of the warning line.
FROZEN_UNSETTLED_ACTION = "wiring_frozen_unsettled"
# The one settled status of every wiring ledger.
SETTLED_STATUS = "RELEASED"

# (layer name in the line, ledger model). "l2_allocation" is the VLAN allocation, whose
# number stays out of use in its fabric while the row is ACTIVE.
LAYERS: tuple[tuple[str, type], ...] = (
    ("l1", L1ConnectionAssignment),
    ("l2", L2PortAssignment),
    ("l2_allocation", VlanAssignment),
    ("l3", RouteAssignment),
)


@dataclass(frozen=True)
class FrozenUnsettled:
    """What one check found. `rows` maps every layer of LAYERS to its row count."""

    reservations: int
    rows: dict[str, int]
    reservation_ids: list[str]


def frozen_past(reservation_id, cutoff: datetime):
    """SQL for "the reservation `reservation_id` names was frozen at or before
    `cutoff`": a correlated EXISTS over `reservation_wiring_state`, which reaches the
    state row by its primary key. A NULL `frozen_at` on a frozen row counts as before
    any cutoff (frozen before the column existed). No state row means not frozen."""
    return (
        select(literal(1))
        .where(
            ReservationWiringState.reservation_id == reservation_id,
            ReservationWiringState.frozen.is_(true()),
            or_(
                ReservationWiringState.frozen_at.is_(None),
                ReservationWiringState.frozen_at <= cutoff,
            ),
        )
        .exists()
    )


def counted_rows(cutoff: datetime):
    """The rows the warning counts, one (layer, reservation_id) per ledger row: every
    row of LAYERS whose status is not RELEASED, on a reservation frozen at or before
    `cutoff`. `find_frozen_unsettled` aggregates exactly this; the tests read it too.

    Built in three steps so the frozen test runs once per reservation, never once per
    row or once per ledger: `unsettled_rows` (each ledger's rows that are not RELEASED,
    through its partial index), `unsettled_reservations` (their distinct
    reservations), and `frozen_unsettled` (those of them frozen past the cutoff, by a
    primary-key probe each, or one pass over `reservation_wiring_state` where the
    planner finds that cheaper)."""
    unsettled = union_all(
        *[
            select(
                literal(layer).label("layer"), model.reservation_id.label("reservation_id")
            ).where(model.status != SETTLED_STATUS)
            for layer, model in LAYERS
        ]
    ).cte("unsettled_rows")
    reservations = select(unsettled.c.reservation_id).distinct().cte("unsettled_reservations")
    frozen = (
        select(reservations.c.reservation_id)
        .where(frozen_past(reservations.c.reservation_id, cutoff))
        .cte("frozen_unsettled")
    )
    return select(unsettled.c.layer, unsettled.c.reservation_id).where(
        unsettled.c.reservation_id.in_(select(frozen.c.reservation_id))
    )


async def find_frozen_unsettled(db: AsyncSession, now: datetime) -> FrozenUnsettled:
    """Count the rows the warning reports at `now`, by layer, and name the oldest.

    Reads only; locks nothing. The counts are one statement, so they agree with each
    other; when the reservation count is above zero a second statement reads the ids,
    and a reservation whose last unsettled row settled between the two is not listed.
    """
    cutoff = now - FROZEN_UNSETTLED_AFTER
    counted = counted_rows(cutoff).subquery("counted")
    counts = (
        await db.execute(
            select(
                func.count(distinct(counted.c.reservation_id)),
                *[
                    func.coalesce(func.sum(case((counted.c.layer == layer, 1), else_=0)), 0)
                    for layer, _ in LAYERS
                ],
            )
        )
    ).one()
    total = int(counts[0])
    rows = {layer: int(n) for (layer, _), n in zip(LAYERS, counts[1:], strict=True)}
    if total == 0:
        return FrozenUnsettled(0, rows, [])

    counted = counted_rows(cutoff).subquery("counted")
    oldest = await db.execute(
        select(ReservationWiringState.reservation_id)
        .where(ReservationWiringState.reservation_id.in_(select(counted.c.reservation_id)))
        .order_by(
            ReservationWiringState.frozen_at.asc().nulls_first(),
            ReservationWiringState.reservation_id,
        )
        .limit(FROZEN_UNSETTLED_LIST_LIMIT)
    )
    return FrozenUnsettled(total, rows, [str(rid) for rid in oldest.scalars().all()])


def log_frozen_unsettled(log: logging.Logger, found: FrozenUnsettled) -> None:
    """The one warning line for `found`; the caller logs it only when a reservation
    qualifies. Ids, layer names, counts, and the threshold only."""
    threshold = int(FROZEN_UNSETTLED_AFTER.total_seconds())
    log.warning(
        "wiring retry tick: %d ended reservation(s) hold wiring rows that are not RELEASED "
        "%d seconds or more after their wiring was frozen (rows: l1 %d, l2 %d, "
        "l2_allocation %d, l3 %d); oldest freeze first, at most %d listed: %s",
        found.reservations,
        threshold,
        *(found.rows[layer] for layer, _ in LAYERS),
        FROZEN_UNSETTLED_LIST_LIMIT,
        ", ".join(found.reservation_ids),
        extra={
            "action": FROZEN_UNSETTLED_ACTION,
            "reservations": found.reservations,
            "reservation_ids": list(found.reservation_ids),
            "threshold_seconds": threshold,
            **{f"{layer}_rows": found.rows[layer] for layer, _ in LAYERS},
        },
    )
