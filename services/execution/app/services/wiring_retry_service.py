"""Per-connection wiring retry: the manual and background reattempt of FAILED rows.

ADR 0007 Decision 6 items 2-3 (issue #345 P3b phase 4); direction-aware since ADR 0009
Decision 2 (issue #369). A hardware apply failure never rolls back the durable fork
save; it lands a FAILED l1_connection_assignments row (phase 3) tagged with the
direction (`intended`) the failed write was attempting. This module reattempts those
rows through the SAME driver machinery the consumer uses
(nats_consumer._apply_wiring_pairs), split by intended: an ACTIVE-intended row is
reattempted as a build (connect_ports, driving nothing for a pair that is ACTIVE already,
respecting the active-unique index, flipping the FAILED row to ACTIVE on success); a
RELEASED-intended row is reattempted as a release (disconnect_ports, respecting the
pair_needs_release idempotency gate, flipping the FAILED row to RELEASED on success).
Either way attempts/last_error accumulate on a repeat failure.

The freeze is direction-scoped (ADR 0009 phase 3, issue #369; vendra-approved
2026-07-22): a frozen reservation (ended: fork ARCHIVED, teardown ran) refuses only
BUILD-direction retries, since re-establishing a cross-connect for a dead reservation
is what the freeze exists to prevent. RELEASE-direction rows (intended RELEASED) are
still retryable while frozen: a disconnect that never confirmed leaves hardware
possibly still connected, and letting the terminal cleanup finish is exactly what a
frozen reservation wants. This is why the reservations proxy also permits retry for
COMPLETED/CANCELLED/FAILED and not just ACTIVE.

Two entry points share one core:

  - reattempt_reservation: the manual retry (the internal POST endpoint's worker).
    Reattempts every hardware-retryable FAILED row for one reservation regardless of
    the total-attempts cap (manual retry is the fallback for rows past the cap). On a
    frozen reservation it processes only RELEASE-direction rows and reports each
    BUILD-direction row with the outcome "frozen"; a frozen reservation with NO
    release-direction FAILED rows still raises WiringReservationFrozen (the pure-build
    refusal contract is unchanged).
  - run_wiring_retry_tick / run_wiring_retry_loop: the background auto-retry channel.
    Each tick sweeps at most wiring_retry_batch_size FAILED rows per ledger that are
    still under wiring_retry_max_attempts: a row with a pinned non-retryable reason,
    and a build-direction row of a frozen reservation, are left out by the selects
    themselves (wiring_due.tick_would_drive, issue #1190), so they never fill a batch.
    The selected rows are reattempted. Before the selects the same number bounds what
    the tick settles and releases of ended reservations (owes_nothing, WIRE-RETRY-33).

Both channels share one supersession guard (l1_assignment_service
supersede_release_if_reclaimed) run before a release retry fires the driver: a
release whose old cross-connect a newer build on another reservation already
destroyed is settled RELEASED with no driver call, reported as "superseded".

A FAILED row whose reason is one of the pinned verbatim-apply reasons (a recorded hop
that no longer resolves, or a hop set that is not a simple chain: ADR 0007 Decision 5)
is NOT hardware-retryable: the wiring intent itself cannot be applied and the recovery
is a fork re-save, so it is reported as such without burning a driver call.

Build-intent revalidation (issue #491): both channels verify a BUILD-direction row's
wiring against cabling's CURRENT intended set (fetched once per reservation) before
driving the driver, because a fork re-save may have removed the wiring while the row
sat FAILED. A stale build is never driven: it is parked FAILED intended RELEASED
(nats_consumer.WIRING_STALE_BUILD_REASON, attempts reset per the #479 rationale) and
settles through the release-direction machinery on a later pass. An unverifiable
intended set (fetch failure) drives nothing build-direction for that reservation that
tick: unverifiable intent never drives hardware (the issue #460 philosophy).

Row-identity failure writes (issue #814): a retry records its outcome against the ROW
it loaded, never by key. Both channels pass the loaded row ids into the shared applies
(retry_row_ids on L1 and L3; on L2 each op's own `row_id`, issue #2125), which hand
them to record_l1_failed/record_l2_failed/
record_route_failed as `row_id`, turning the key-based upsert into a compare-and-swap
on (id, status FAILED). A driver call can take seconds, and in that window the manual
channel can flip the row ACTIVE and a fork save can then release it; the key upsert
matches only non-RELEASED rows, so the late failure write found nothing and INSERTED a
fresh FAILED intended-ACTIVE row, resurrecting a membership the reservation no longer
intends. Under the CAS that write is a logged no-op. The two channels can still drive
the same row concurrently (nothing claims a row yet, and neither can corrupt the other
now that both write by identity).

Per-row drive claims (issue #817): the two channels can no longer drive the same row
at all. Every retried row is claimed immediately before its own driver call by a
compare-and-swap on the ledger row's `claimed_until` stamp (see wiring_claim), and a
row the other channel already holds is not driven: the manual channel reports it as
the seventh retry outcome, "in_progress", and the tick counts it and moves on. The
claim is per row and taken at drive time, not at selection, because one selected
batch is driven sequentially behind a per-switch login, so the last row of a batch
can reach its driver call minutes after the batch was selected. Every record path
clears the stamp, and a stamp left behind by a process that died mid-drive expires by
itself, so there is no reaper and no heartbeat. The three per-tick selects also skip
rows already claimed (FOR UPDATE SKIP LOCKED plus the claim predicate); the
per-reservation FAILED readers deliberately do NOT, because the reconcile's
stale-build widening shares them and must keep seeing every FAILED row.

Per-reservation upstream isolation (issue #1204). The tick's batch spans reservations,
and each layer retry calls its consumer apply once per reservation. The invariant: an
upstream read that fails inside one reservation's layer apply (a TransientUpstreamError
from the switch or template read, for L2 the fabric lookup, for L3 the route apply)
leaves ONLY that reservation's rows of that layer unchanged for the tick, with no
attempt counted (the outage posture of WIRE-RETRY-13), and every other reservation's
rows in the same layer and tick are driven as if that reservation were absent. A fabric
lookup that fails leaves only the reservation's joins unchanged: a removal needs none. Each of
the three `_reattempt_*` functions therefore catches TransientUpstreamError around each
reservation's apply call (and, for L2, around the lookups for its joins), logs one
line with the fixed action `wiring_retry_reservation_upstream_failed` (reservation id,
layer, exception class name only, never upstream text), and moves to the next
reservation; the tick reports the rows left unchanged as `skipped_upstream`. One more
call is caught the same way in tick mode: the L2 retry's release of the allocations its
superseded rows left orphaned, which runs after the per-reservation loop and after the
read-back and skip accounting (action `wiring_retry_superseded_release_upstream_failed`,
class name only); the outcomes stand. Since issue #1209 that release isolates its own
delete_vlan switch reads per allocation, so this catch is a backstop: no
TransientUpstreamError escapes the release today. Nothing wider than TransientUpstreamError is
caught there, but for one reservation's L2 apply (next paragraph): any exception those
catches do not take still drops the layer for the tick (WIRE-RETRY-15). The
TransientUpstreamError catch never leaves a drive claim behind, because no
upstream read sits between a row's claim and its record in any layer's apply. Only the
tick isolates: the manual channel passes no collector, so the error still propagates
and the endpoint answers 503 (WIRE-RETRY-12), one reservation being all it drives.
Within one reservation the apply is not undone: rows it drove before the read failed
keep their new state and are not counted as unchanged.

Any other exception from one reservation's L2 apply (issue #2232). In the tick it stops
only that reservation's L2 rows, as a failed upstream read does: one line with the fixed
action `wiring_retry_reservation_apply_failed` (class name only), no attempt counted for
it, the rows left as loaded reported as `skipped_error`, and the next reservation applied.
It can fall between a row's claim and its record, so the claim of the row it met may
stay until it expires; that row names its allocation all the same (WIRE-L2-9). The manual
channel raises the exception (500). In both channels the allocations of the rows the pass
settled as superseded are released all the same, since those rows are RELEASED and no later
tick selects them. The L1 and L3 applies are not contained this way: there such an exception
drops the layer.

A pending join that is assigned no VLAN number (issue #2190). The refusal
(vlan_service.ALLOCATION_REFUSALS: every number of the component is in use or held, or
the allocation lost to concurrent writers on every attempt) is that row's alone, in both
channels: _reattempt_l2_rows records it on the row (l2_join_numbers.record_refused_join)
and drives every other row of the batch, the same reservation's included, as if the row
were absent.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.config import settings
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import frozen_wiring, l2_join_numbers
from app.services.frozen_wiring import FrozenUnsettledReporter, find_frozen_unsettled
from app.services.l1_assignment_service import (
    canonical_port_pair,
    due_failed_rows,
    failed_assignments_for_reservation,
    get_wiring_state,
    park_stale_l1_build,
    supersede_release_if_reclaimed,
)
from app.services.l2_join_numbers import (
    RETRY_ALLOCATION_REFUSED_ACTION,
    log_refused_join,
    move_pending_join,
    record_refused_join,
)
from app.services.l2_membership_service import (
    due_failed_l2_rows,
    failed_memberships_for_reservation,
    park_stale_l2_build,
    supersede_l2_release_if_reclaimed,
)
from app.services.nats_consumer import NON_RETRYABLE_REASON_PREFIXES
from app.services.owes_nothing import settle_ended_reservations
from app.services.route_service import (
    due_failed_route_rows,
    failed_route_assignments_for_reservation,
    park_stale_route_build,
)
from app.services.vlan_service import (
    ALLOCATION_REFUSALS,
    FabricResolver,
    allocation_reaches,
    widen_definition_scope,
)
from app.services.wiring.upstream import (
    StoredConfigRefused,
    TransientUpstreamError,
    UpstreamReader,
    open_reader,
)
from app.services.wiring_claim import (
    WiringRowClaims,
    claimable_row_ids,
    settle_guard,
    write_guard,
)
from app.services.wiring_due import STARTED_REASONS, count_tick_excluded
from app.services.wiring_lag_sweep import run_wiring_lag_sweep
from app.services.wiring_step import is_being_driven

logger = logging.getLogger(__name__)

# The fixed log action for a reservation a retry tick passes over because an upstream
# read failed inside its layer apply (issue #1204).
RESERVATION_UPSTREAM_FAILED_ACTION = "wiring_retry_reservation_upstream_failed"
# The fixed log action for a TransientUpstreamError escaping the L2 retry's release of
# the allocations its superseded rows left orphaned (issue #1204 review); a backstop
# since issue #1209, which catches the release's own switch reads per allocation.
SUPERSEDED_RELEASE_UPSTREAM_FAILED_ACTION = "wiring_retry_superseded_release_upstream_failed"
# The fixed log action for the same release failing in a manual retry whose apply raised
# (issue #2232): the apply's exception is the one the caller gets.
SUPERSEDED_RELEASE_FAILED_ACTION = "wiring_retry_superseded_release_failed"
# The fixed log action for a reservation whose L2 apply raised anything else (issue #2232).
RESERVATION_APPLY_FAILED_ACTION = "wiring_retry_reservation_apply_failed"


def _row_snapshot(rows) -> dict[uuid.UUID, tuple[str, int, str | None]]:
    """(reservation, attempts, last_error) per loaded row, taken before anything is driven."""
    return {row.id: (str(row.reservation_id), row.attempts, row.last_error) for row in rows}


def _unchanged_rows(
    res_str: str,
    snapshot: dict[uuid.UUID, tuple[str, int, str | None]],
    by_id: dict,
    claims: WiringRowClaims,
) -> set[uuid.UUID]:
    """The reservation's rows an apply that raised left as loaded: still FAILED with the
    attempts and reason of the snapshot, and taken by no other channel."""
    return {
        rid
        for rid, (row_res, attempts, last_error) in snapshot.items()
        if row_res == res_str
        and rid not in claims.lost
        and (row := by_id.get(rid)) is not None
        and row.status == "FAILED"
        and row.attempts == attempts
        and row.last_error == last_error
    }


def _record_upstream_skips(
    layer: str,
    upstream_failed: dict[str, str],
    snapshot: dict[uuid.UUID, tuple[str, int, str | None]],
    by_id: dict,
    claims: WiringRowClaims,
    upstream_skips: set[uuid.UUID],
) -> None:
    """Log each reservation whose apply an upstream read stopped, and collect its rows.

    A row counts as left unchanged when it is still FAILED with the attempts and reason
    it was loaded with and no other channel took it: an apply that raised partway may
    already have driven and recorded some of the reservation's rows, and those are not
    counted. `upstream_failed` maps the reservation to the exception's CLASS NAME, the
    only part of the error that reaches the log (issue #1204; upstream text never does).
    """
    for res_str, error_class in upstream_failed.items():
        unchanged = _unchanged_rows(res_str, snapshot, by_id, claims)
        upstream_skips.update(unchanged)
        logger.warning(
            "wiring retry tick: an upstream read failed during the %s apply for "
            "reservation %s (%s); %d of its row(s) left unchanged this tick, no attempt "
            "counted",
            layer,
            res_str,
            error_class,
            len(unchanged),
            extra={
                "action": RESERVATION_UPSTREAM_FAILED_ACTION,
                "reservation_id": res_str,
                "layer": layer,
                "error_class": error_class,
                "rows_unchanged": len(unchanged),
            },
        )


def _record_apply_errors(
    apply_failed: dict[str, str],
    snapshot: dict[uuid.UUID, tuple[str, int, str | None]],
    by_id: dict,
    claims: WiringRowClaims,
) -> None:
    """The _record_upstream_skips of an L2 apply that raised anything but a
    TransientUpstreamError (issue #2232): one line per reservation, the exception's class
    name only, and the rows it left as loaded collected in `claims.left_by_error`."""
    for res_str, error_class in apply_failed.items():
        unchanged = _unchanged_rows(res_str, snapshot, by_id, claims)
        claims.left_by_error.update(unchanged)
        logger.warning(
            "wiring retry tick: the l2 apply for reservation %s raised %s; %d of its "
            "row(s) keep their attempts and reason, the other reservations are applied",
            res_str,
            error_class,
            len(unchanged),
            extra={
                "action": RESERVATION_APPLY_FAILED_ACTION,
                "reservation_id": res_str,
                "layer": "l2",
                "error_class": error_class,
                "rows_unchanged": len(unchanged),
            },
        )


# The pinned non-retryable reason prefixes (ADR 0007 Decision 5). A FAILED row whose
# last_error starts with either one records an intent that a verbatim apply cannot
# realize (the recorded switch/port is gone, or the flattened hop set cannot be paired):
# a hardware retry would re-hit the same wall, so recovery is a fork re-save. The
# load-error variants start with the same prefix only when the failure is permanent:
# the switch or its template is gone from inventory ("recorded hop unresolvable: switch
# <id> not found", etc.) or its driver package is broken ("recorded hop unresolvable:
# driver load failed: DriverPackageError"). A transient load failure (a download that
# failed while inventory or package storage was unreachable) records the plain
# "driver load failed: <ClassName>" text instead, which is retryable (issue #1002,
# nats_consumer._wiring_load_failure).
# Single-sourced from nats_consumer (issue #491 review): the reconcile's stale-build
# exclusions use the same tuple, so the two sides cannot drift.
_NON_RETRYABLE_PREFIXES = NON_RETRYABLE_REASON_PREFIXES


class WiringReservationFrozen(RuntimeError):
    """Raised when a build-only retry targets a reservation whose wiring is frozen.

    A frozen reservation has ended (fork ARCHIVED, teardown ran): reattempting a
    BUILD (connect_ports) would re-establish hardware for a dead reservation, so a
    frozen reservation with only build-direction FAILED rows refuses retry. The
    refusal is direction-scoped (ADR 0009 phase 3, issue #369): a frozen reservation
    that still has RELEASE-direction FAILED rows does NOT raise; its releases are
    processed and its build rows are reported "frozen". The internal endpoint maps
    this raise to 409 (ADR 0007 Decision 6/7).
    """


class WiringReservationNotFrozen(RuntimeError):
    """Raised when the admin re-drive of pinned release rows (issue #1199) targets a
    reservation whose wiring is not frozen: one that has not ended, or that execution
    has no wiring state for. The re-drive is for an ended reservation only; on a live
    one a fork re-save is the recovery (ADR 0007 Decision 5). The route maps this to
    409."""


def is_redrivable_pinned_release(row, layer: str) -> bool:
    """True for a row the admin re-drive may drive (issue #1199): FAILED, intended
    RELEASED, and pinned by a switch-level failure recorded while the switch itself was
    read, so the switch was there and the connection, membership, or route set the row
    describes may still be on it.

    Exactly three reasons qualify, matched against the texts the applies write:

      - a broken driver package: the reason starts with
        `nats_consumer.WIRING_PACKAGE_UNLOADABLE_PREFIX` (`_wiring_load_failure`'s
        permanent branch, issue #1002);
      - a missing template for the row's OWN switch: the reason equals
        `nats_consumer.wiring_template_missing_reason(layer, <the row's switch>)`;
      - the row's OWN switch answered with part of its field_data withheld: the
        reason equals `nats_consumer.wiring_field_data_withheld_reason(layer, <the
        row's switch>)` (issue #1842), driven once an admin has replaced the
        field_data (a switch still withheld is pinned again, undriven).

    An L2 row that owes a landed join's removal carries the reason followed by
    `l2_membership_service.PINNED_LANDED_JOIN_ENDING` (issue #2176); the reason before it
    is the one matched.

    Every other pinned reason stays excluded: a switch that was not found (since issue
    #1203 only an inventory 404 records that; a row written before it may carry it from
    a refused read, which the text cannot tell apart, and stays excluded too), a hop
    that does not resolve or a hop set that is not a simple chain (L1 rows keyed on raw
    hop endpoints, not on a switch's port pair, so a disconnect would drive a guessed
    pairing), and an L2 row an earlier release left with no VLAN allocation for its fabric. A
    build row (intended ACTIVE) is never re-driven, pinned or not: the re-drive only
    removes. `layer` is "l1", "l2", or "l3"; the L3 switch is the row's `device_id`.
    """
    from app.services.l2_membership_service import PINNED_LANDED_JOIN_ENDING
    from app.services.nats_consumer import (
        WIRING_PACKAGE_UNLOADABLE_PREFIX,
        wiring_field_data_withheld_reason,
        wiring_template_missing_reason,
    )

    if row.status != "FAILED" or row.intended != "RELEASED":
        return False
    reason = row.last_error or ""
    if layer == "l2":
        reason = reason.removesuffix(PINNED_LANDED_JOIN_ENDING)
    if reason.startswith(WIRING_PACKAGE_UNLOADABLE_PREFIX):
        return True
    switch_id = row.device_id if layer == "l3" else row.switch_device_id
    return reason in (
        wiring_template_missing_reason(layer, switch_id),
        wiring_field_data_withheld_reason(layer, switch_id),
    )


def is_retryable_failure(last_error: str | None) -> bool:
    """True when a FAILED row's reason is a transient/driver failure worth reattempting.

    False for the pinned verbatim-apply reasons (Decision 5): those name an
    unresolvable intent whose recovery is a re-save, not a driver retry. A None or
    empty reason is treated as retryable (a driver failure that recorded no message).
    """
    if not last_error:
        return True
    return not last_error.startswith(_NON_RETRYABLE_PREFIXES)


def _identity(row: L1ConnectionAssignment) -> dict:
    """The per-connection identity fields surfaced in a retry outcome."""
    return {
        "id": str(row.id),
        "switch_device_id": str(row.switch_device_id),
        "port_a": row.port_a,
        "port_b": row.port_b,
        "physical_connection_id": (
            str(row.physical_connection_id) if row.physical_connection_id else None
        ),
    }


def _outcome(row: L1ConnectionAssignment, outcome: str) -> dict:
    return {
        **_identity(row),
        "outcome": outcome,
        "status": row.status,
        "attempts": row.attempts,
        "last_error": row.last_error,
        # `layer` is additive (ADR 0009 phase 4): existing L1 consumers ignore it, and it
        # lets a caller group L1 cross-connect rows from L2 membership rows in one payload.
        "layer": "l1",
    }


def _l2_identity(row: L2PortAssignment) -> dict:
    """The per-membership identity fields surfaced in an L2 retry outcome.

    L2 rows are per (switch, port), not a port pair, so they carry `port` (not port_a/
    port_b) and their `vlan_assignment_id`. port_a/port_b stay absent (the L1 shape is
    unchanged; the layered WiringRetryOutcome model makes them optional for L2 rows).
    """
    return {
        "id": str(row.id),
        "switch_device_id": str(row.switch_device_id),
        "port": row.port,
        "vlan_assignment_id": str(row.vlan_assignment_id),
    }


def _l2_outcome(row: L2PortAssignment, outcome: str, vlan_id: int | None = None) -> dict:
    return {
        **_l2_identity(row),
        "outcome": outcome,
        "status": row.status,
        "attempts": row.attempts,
        "last_error": row.last_error,
        "layer": "l2",
        "vlan": vlan_id,
    }


def _l3_identity(row: RouteAssignment) -> dict:
    """The per-switch identity fields surfaced in an L3 route-pin retry outcome.

    An L3 row is a per-switch pinned route SET, not a port or a port pair, so it carries
    only switch_device_id and a route-set summary (route_count). The L1/L2 port fields stay
    absent (the layered WiringRetryOutcome model makes them optional for L3 rows).
    """
    return {
        "id": str(row.id),
        "switch_device_id": str(row.device_id),
        "route_count": len(row.routes or []),
    }


def _l3_outcome(row: RouteAssignment, outcome: str) -> dict:
    return {
        **_l3_identity(row),
        "outcome": outcome,
        "status": row.status,
        "attempts": row.attempts,
        "last_error": row.last_error,
        "layer": "l3",
    }


async def _reattempt_rows(
    rows: list[L1ConnectionAssignment],
    get_db_session,
    claims: WiringRowClaims | None = None,
    upstream_skips: set[uuid.UUID] | None = None,
    *,
    ctx: UpstreamReader,
) -> list[dict]:
    """Reattempt a list of retryable FAILED rows in their own direction; return outcomes.

    Splits the rows by `intended` (issue #369, ADR 0009 Decision 2) before grouping by
    (reservation, switch): a row whose intended is ACTIVE is reattempted as a build
    (connect_ports), a row whose intended is RELEASED is reattempted as a release
    (disconnect_ports) - the direction fix this module exists for. Both directions are
    driven through the SAME consumer apply (_apply_wiring_pairs) per reservation, so a
    release-direction retry gets the same idempotency gate (pair_needs_release), driver
    machinery, and per-connection failure handling as the normal reconcile path. The
    rows may span reservations (the background batch does), so _apply_wiring_pairs is
    called once per reservation with both of that reservation's sets. On success a
    build flips the FAILED row to ACTIVE in place (record_l1_connect reuses the row); a
    release flips it to RELEASED in place (release_l1_connection reuses the row); on
    repeat failure record_l1_failed accumulates attempts and last_error. Outcomes are
    read back by row id: ACTIVE is "reconnected", RELEASED is "released", anything else
    is "still_failed". A row settled by the supersession guard reports "superseded".

    Before the release set is built, each release-direction row runs through the shared
    supersession guard (supersede_release_if_reclaimed): a release whose old
    cross-connect a newer build on another reservation already destroyed is flipped
    RELEASED with no driver call and reported "superseded", never entering the release
    set (ADR 0009 phase 3, issue #369). Both retry channels reach this function, so
    both get the guard. A release that goes on to the apply is asked again at its own driver
    call, under its claim (`wiring_step._is_settled_under_the_claim`), so the rule reads the
    ledger as it stands then. One settled there reads "superseded" too (`claims.superseded`).

    Build-intent revalidation (issue #491): before any BUILD-direction row is driven,
    cabling's CURRENT intended set is fetched once per reservation and the row's
    (switch, canonical pair) identity, derived exactly as the reconcile derives it
    (_wires_to_switch_pairs), is checked against it. A row whose intent is gone is NOT
    driven: it is parked FAILED intended RELEASED (WIRING_STALE_BUILD_REASON, attempts
    reset) so the release-direction channels settle it, and it reads back
    "still_failed" this tick. If the intended set cannot be fetched
    (TransientUpstreamError, fail-closed per issue #460), NO build row of that
    reservation is driven this tick: unverifiable intent never drives hardware. The
    rows stay FAILED untouched and read back "still_failed"; release-direction rows are
    unaffected by all of this.

    A TransientUpstreamError raised inside one reservation's apply (a switch or template
    read on an inventory 5xx) depends on `upstream_skips` (issue #1204). The tick passes
    a set: the error is caught for that reservation alone, its rows stay as they were
    with no attempt counted, the ids of the rows left unchanged are added to the set, one
    `wiring_retry_reservation_upstream_failed` line is logged, and the next reservation
    is applied as if this one were absent. The manual channel passes None: the error
    propagates and the endpoint maps it to 503.

    Per-row drive claim (issue #817): a `WiringRowClaims` ledger rides into the apply,
    which claims each row immediately before its own driver call. A row the OTHER
    channel claimed first is not driven at all and reads back "in_progress", not
    "still_failed": nothing failed, another channel is mid-drive on it.

    Direction (issue #1496): the claim also requires the row to still intend the
    direction this pass planned for it. A build row another pass parked (intended
    RELEASED) after this pass revalidated it, or a release row whose intent became
    ACTIVE, is not driven, is left exactly as it is, and reads back by its status,
    "still_failed" while FAILED: it is work for the next pass in its true direction,
    not another channel's work in flight.

    Every upstream read (the intent fetch, the switch and template reads in the apply)
    goes through `ctx`, the UpstreamReader the caller opened for this layer's pass
    (issue #1341 step 1b); _reattempt_l2_rows and _reattempt_l3_rows take theirs the
    same way.
    """
    from app.services.nats_consumer import (
        WIRING_STALE_BUILD_REASON,
        _apply_wiring_pairs,
        _wires_to_switch_pairs,
    )

    if not rows:
        return []

    claims = claims if claims is not None else WiringRowClaims()
    retry_ids: list[uuid.UUID] = [row.id for row in rows]
    snapshot = _row_snapshot(rows)
    # reservation -> class name of the TransientUpstreamError that stopped its apply.
    upstream_failed: dict[str, str] = {}

    # Supersession guard (shared by both channels): a release whose port a newer build
    # on another reservation already reclaimed needs no driver call. Flip it RELEASED
    # up front and keep its id so the read-back reports "superseded", not "released".
    # Issue #1479: the settle is a write on a row this pass never claimed, so it runs
    # only on a row nobody holds (write_guard); a row another pass holds joins
    # claims.lost, is not driven here, and reads back in_progress.
    superseded_ids: set[uuid.UUID] = set()
    async with get_db_session() as db:
        for row in rows:
            if row.intended != "RELEASED":
                continue
            async with settle_guard(db, row, claims) as writable:
                if writable and await supersede_release_if_reclaimed(db, row):
                    superseded_ids.add(row.id)

    # reservation -> switch -> [(port_a, port_b, physical_connection_id)] for the
    # release direction; build-direction rows are kept whole per reservation so the
    # revalidation below can key each one. Superseded rows are already settled, so
    # they are left out of both apply sets.
    by_res_release: dict[str, dict[str, list[tuple[str, str, str | None]]]] = {}
    build_rows_by_res: dict[str, list[L1ConnectionAssignment]] = {}
    # (issue #814) reservation -> (switch, canonical pair) -> the id of the row THIS
    # channel loaded, so every failure write below records against that row under a
    # compare-and-swap instead of upserting by key onto whatever row the key resolves
    # to now. Keyed per reservation because two reservations can hold FAILED rows for
    # the same (switch, pair): the ACTIVE-only partial-unique index does not stop them.
    retry_ids_by_res: dict[str, dict[tuple[str, str, str], uuid.UUID]] = {}
    for row in rows:
        if row.id in superseded_ids or row.id in claims.lost:
            continue
        res_str = str(row.reservation_id)
        retry_ids_by_res.setdefault(res_str, {})[
            (str(row.switch_device_id), *canonical_port_pair(row.port_a, row.port_b))
        ] = row.id
        if row.intended == "RELEASED":
            phys = str(row.physical_connection_id) if row.physical_connection_id else None
            by_res_release.setdefault(res_str, {}).setdefault(str(row.switch_device_id), []).append(
                (row.port_a, row.port_b, phys)
            )
        else:
            build_rows_by_res.setdefault(res_str, []).append(row)

    by_res_build: dict[str, dict[str, list[tuple[str, str, str | None]]]] = {}
    for res_str, res_rows in build_rows_by_res.items():
        try:
            wires = await ctx.read_fork_intent(res_str)
            intended_pairs, _unresolvable = await _wires_to_switch_pairs(wires, ctx)
            # BB-PROT-5: the protected ports the apply judges these builds by, read
            # here so an outage blocks only the builds (the apply finds them cached).
            await ctx.get_protected_ports({str(row.switch_device_id) for row in res_rows})
        except TransientUpstreamError as exc:
            logger.warning(
                "wiring retry: cannot verify build intent for reservation %s (%s); "
                "%d build row(s) not driven this tick (unverifiable intent never "
                "drives hardware, issue #491)",
                res_str,
                exc,
                len(res_rows),
            )
            continue
        intended_keys = {
            (switch_id, *canonical_port_pair(pa, pb))
            for switch_id, pairs in intended_pairs.items()
            for pa, pb, _phys in pairs
        }
        for row in res_rows:
            key = (
                str(row.switch_device_id),
                *canonical_port_pair(row.port_a, row.port_b),
            )
            if key not in intended_keys:
                async with (
                    get_db_session() as db,
                    settle_guard(db, row, claims) as writable,
                ):
                    if writable:
                        await park_stale_l1_build(db, row.id, WIRING_STALE_BUILD_REASON)
                continue
            phys = str(row.physical_connection_id) if row.physical_connection_id else None
            by_res_build.setdefault(res_str, {}).setdefault(str(row.switch_device_id), []).append(
                (row.port_a, row.port_b, phys)
            )

    # In selection order (retry_ids_by_res is filled row by row), so the order the
    # reservations are applied in is the batch's own, not a set's hash order.
    for res_str in retry_ids_by_res:
        if res_str not in by_res_build and res_str not in by_res_release:
            continue
        build_by_switch = by_res_build.get(res_str, {})
        release_by_switch = by_res_release.get(res_str, {})
        try:
            await _apply_wiring_pairs(
                res_str,
                release_by_switch,
                build_by_switch,
                [],
                ctx,
                get_db_session,
                retry_row_ids=retry_ids_by_res.get(res_str),
                claims=claims,
            )
        except TransientUpstreamError as exc:
            if upstream_skips is None:
                raise
            # Issue #1204: this reservation only; the next one is still applied.
            upstream_failed[res_str] = type(exc).__name__

    async with get_db_session() as db:
        refreshed = (
            (
                await db.execute(
                    select(L1ConnectionAssignment).where(L1ConnectionAssignment.id.in_(retry_ids))
                )
            )
            .scalars()
            .all()
        )
    by_id = {r.id: r for r in refreshed}

    outcomes: list[dict] = []
    for rid in retry_ids:
        row = by_id.get(rid)
        if row is None:
            continue
        if rid in superseded_ids or rid in claims.superseded:
            outcome = "superseded"
        elif row.status == "ACTIVE":
            outcome = "reconnected"
        elif row.status == "RELEASED":
            outcome = "released"
        elif rid in claims.lost:
            # The other channel claimed this row before our driver call (issue #817).
            # Reported after the settled statuses on purpose: if the winner has already
            # finished, its real outcome is the honest answer.
            outcome = "in_progress"
        else:
            # Includes a row whose claim was refused for its direction (issue #1496,
            # claims.wrong_direction): nobody else is driving it, so it reads by status.
            outcome = "still_failed"
        outcomes.append(_outcome(row, outcome))
    if upstream_skips is not None:
        _record_upstream_skips("l1", upstream_failed, snapshot, by_id, claims, upstream_skips)
    return outcomes


async def _number_joins(
    res_str: str, targets: set[tuple[str, str]], wires: list[dict], ctx, get_db_session
) -> l2_join_numbers.JoinNumbers:
    """The numbers of one reservation's pending joins, each allocation's definition scope
    widened by the switches of the fork's `wires` in the joins' components (WIRE-VLAN-7), so
    the VLAN is also defined on the switches the traffic only crosses: after the save that was
    refused the number, no other pass may come.

    This pass does not hold the reservation's pass slot, so a save may stamp a newer fork's
    scope beside it: the scope is widened, never replaced. The components of `wires` are
    looked up before a number is taken. A lookup can still fail after that (for a second
    component, the switches of other allocations are looked up too), and then no row names
    the number taken: on an ended reservation it is released here."""
    from app.services.nats_consumer import _derive_l2_definition_scope

    resolver = FabricResolver()
    component: dict[uuid.UUID, set[str]] = {}
    for switch_id in await _derive_l2_definition_scope(wires, ctx):
        component.setdefault(await resolver.fabric_of(switch_id), set()).add(switch_id)
    try:
        numbers = await l2_join_numbers.resolve_add_allocations(
            res_str, targets, get_db_session, resolver, recorded=ALLOCATION_REFUSALS
        )
        # One allocation can serve two components (WIRE-VLAN-1): it gains the switches of both.
        gained: dict[uuid.UUID, set[str]] = {}
        for switch_id, (va_id, _vlan) in numbers.allocations.items():
            gained.setdefault(va_id, set()).update(component[await resolver.fabric_of(switch_id)])
        for va_id, switch_ids in gained.items():
            async with get_db_session() as db:
                await widen_definition_scope(db, va_id, switch_ids)
    except Exception:
        release_error = await _release_orphans_if_ended(res_str, ctx, get_db_session)
        if release_error is not None:
            logger.warning(
                "wiring retry: the check for allocations with no member of reservation %s "
                "failed after its joins could not be numbered (%s)",
                res_str,
                type(release_error).__name__,
                extra={"action": "wiring_retry_number_release_failed", "reservation_id": res_str},
            )
        raise
    return numbers


async def _needs_a_number(
    row: L2PortAssignment, allocations: dict[uuid.UUID, VlanAssignment], resolver: FabricResolver
) -> bool:
    """Whether the allocation of a pending join is resolved again before the join is driven:
    the row names none, one that is not ACTIVE (issue #1413: a join that lost to a release,
    or any failed join whose allocation was released since), or one that does not reach the
    row's switch on the current cabling graph. The last is the question a save's join asks of
    the reservation's own allocations (`vlan_service.allocation_reaches`). `allocations` are
    those the rows name, as the pass read them."""
    allocation = allocations.get(row.vlan_assignment_id)
    if allocation is None or allocation.status != "ACTIVE":
        return True
    fabric_id = await resolver.fabric_of(row.switch_device_id)
    return not await allocation_reaches(allocation, fabric_id, resolver)


async def _number_joins_anew(
    joins: dict[str, list[L2PortAssignment]],
    allocations: dict[uuid.UUID, VlanAssignment],
    intents: dict[str, list[dict]],
    ctx: UpstreamReader,
    get_db_session,
    unanswered: dict[str, TransientUpstreamError],
) -> dict[uuid.UUID, l2_join_numbers.JoinNumbers]:
    """The numbers of the pending joins whose allocation is resolved again
    (`_needs_a_number`), by row id; a join that is driven on the allocation its row names is
    not in the answer. `joins` are the wanted ones, by reservation.

    The question is asked with one resolver for the pass, so a switch is looked up once for
    all the joins on it. A number is assigned with lookups of its own (`_number_joins`).

    A lookup with no answer stops the joins of its reservation alone (issue #1204), which
    `unanswered` then holds with the exception. A removal needs no answer.
    """
    resolver = FabricResolver()
    by_row: dict[uuid.UUID, l2_join_numbers.JoinNumbers] = {}
    for res_str, rows in joins.items():
        try:
            unserved = [row for row in rows if await _needs_a_number(row, allocations, resolver)]
            if not unserved:
                continue
            targets = {(str(row.switch_device_id), row.port) for row in unserved}
            numbers = await _number_joins(res_str, targets, intents[res_str], ctx, get_db_session)
        except TransientUpstreamError as exc:
            unanswered[res_str] = exc
            continue
        by_row.update(dict.fromkeys((row.id for row in unserved), numbers))
    return by_row


async def _join_op(
    row: L2PortAssignment,
    numbers: l2_join_numbers.JoinNumbers | None,
    allocations: dict[uuid.UUID, VlanAssignment],
    claims: WiringRowClaims,
    get_db_session,
) -> dict | None:
    """The op that drives a pending join: on the number `numbers` holds for its switch, or,
    with None, on the allocation the row names. None when the join is not driven in this pass:
    its switch was assigned no number, which is then recorded on the row, or the row could not
    leave the ACTIVE allocation it names (`l2_join_numbers.move_pending_join`)."""
    switch_id = str(row.switch_device_id)
    named = allocations.get(row.vlan_assignment_id)
    if numbers is None:
        va_id, vlan_id = named.id, named.vlan_id
    elif (reason := numbers.refused.get(switch_id)) is not None:
        await _record_refusal(row, reason, claims, get_db_session)
        return None
    else:
        va_id, vlan_id = numbers.allocations[switch_id]
        leaves = named is not None and named.status == "ACTIVE" and named.id != va_id
        if leaves and not await move_pending_join(get_db_session, row, va_id, claims=claims):
            return None
    return {
        "switch_device_id": switch_id,
        "port": row.port,
        "vlan_assignment_id": va_id,
        "vlan_id": vlan_id,
        "row_id": row.id,
    }


async def _record_refusal(
    row: L2PortAssignment, reason: str, claims: WiringRowClaims, get_db_session
) -> None:
    """Record on a pending join this pass loaded that it could be assigned no VLAN number."""
    log_refused_join(
        row.reservation_id,
        row.switch_device_id,
        row.port,
        reason,
        action=RETRY_ALLOCATION_REFUSED_ACTION,
    )
    await record_refused_join(
        get_db_session,
        row.reservation_id,
        row.switch_device_id,
        row.port,
        reason,
        read=row,
        claims=claims,
    )


async def _settle_unwanted_join(
    row: L2PortAssignment, has_number: bool, claims: WiringRowClaims, get_db_session
) -> None:
    """Settle a pending join whose port the fork this pass read does not wire, only while the
    row is as this pass read it: a save that has written it since read a newer fork, and its
    row is then the only record that the port is wanted. With a number it is parked for the
    release channel; without one no driver was ever called for it, and it is released."""
    from app.services.l2_membership_service import release_l2_membership
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    async with (
        get_db_session() as db,
        settle_guard(db, row, claims) as writable,
    ):
        if not writable:
            return
        if has_number:
            await park_stale_l2_build(db, row.id, WIRING_STALE_BUILD_REASON)
            return
        # Issue #1413: only the row this pass read, on its nil or dangling allocation, never
        # one moved since.
        await release_l2_membership(
            db,
            row.reservation_id,
            row.switch_device_id,
            row.port,
            expected_vlan_assignment_id=row.vlan_assignment_id,
            removal_driven=False,
        )
    logger.warning(
        "wiring retry: build intent gone for reservation %s switch %s port %s with no "
        "resolvable allocation; released directly with no driver call (issue #491)",
        row.reservation_id,
        row.switch_device_id,
        row.port,
    )


async def _apply_l2_reservation(
    res_str: str,
    sets: dict[str, list[dict]],
    ctx: UpstreamReader,
    get_db_session,
    claims: WiringRowClaims,
    unanswered: TransientUpstreamError | None,
) -> Exception | None:
    """Apply one reservation's L2 retry ops; the Exception that ended it, or `unanswered`,
    the failed lookup that left its joins out of `sets`, or None.

    Any Exception is returned, never raised, so the caller decides what it stops (issue
    #2232); a cancellation propagates. The allocations of an ended reservation are checked
    also after an apply that raised partway (a removal on one switch, then a failed read
    for the next), whose per-pass check never ran. When the apply and the check both raised,
    the apply's exception is the one returned.
    """
    from app.services.nats_consumer import _apply_l2_memberships

    error: Exception | None = None
    try:
        await _apply_l2_memberships(
            res_str, sets["removes"], sets["adds"], ctx, get_db_session, claims=claims
        )
    except Exception as exc:  # noqa: BLE001 - one reservation's, for the caller to judge
        error = exc
    release_error = await _release_orphans_if_ended(res_str, ctx, get_db_session)
    return error or release_error or unanswered


async def _release_orphans_if_ended(
    res_str: str, ctx: UpstreamReader, get_db_session
) -> Exception | None:
    """Release the allocations no membership names of a reservation that has ended; the
    Exception that stopped it, or None.

    Issue #1497: on a frozen reservation no reconcile or teardown follows a retry pass, so
    the reservation-wide check runs in the pass. The freeze is never undone (WIRE-FREEZE-1),
    so a reservation read frozen here stays frozen; one read live is checked by its own next
    reconcile or its teardown."""
    from app.services.nats_consumer import _release_reservation_orphaned_allocations

    try:
        async with get_db_session() as db:
            state = await get_wiring_state(db, res_str)
        if state is not None and state.frozen:
            await _release_reservation_orphaned_allocations(res_str, ctx, get_db_session)
    except Exception as exc:  # noqa: BLE001 - one reservation's, for the caller to judge
        return exc
    return None


async def _release_superseded_allocations(
    superseded_va_ids: set[uuid.UUID], get_db_session, ctx: UpstreamReader, *, tick: bool
) -> None:
    """Release the allocations of the rows an L2 retry pass settled with no removal of
    its own (_reattempt_l2_rows). With `tick`, a
    TransientUpstreamError is logged and the rows' outcomes stand; on the manual channel
    it propagates (503).
    """
    from app.services.nats_consumer import _release_orphaned_allocations

    if not superseded_va_ids:
        return
    try:
        await _release_orphaned_allocations(superseded_va_ids, get_db_session, ctx)
    except TransientUpstreamError as exc:
        if not tick:
            raise
        # A backstop since issue #1209: the release isolates its own delete_vlan
        # switch reads per allocation (vlan_delete_upstream_failed), so no
        # TransientUpstreamError escapes it today. If one ever does, the allocations
        # the release had not reached stay as they are and no later tick re-drives them.
        logger.warning(
            "wiring retry tick: an upstream read failed while releasing the "
            "allocations of superseded L2 rows (%s); the row outcomes stand, "
            "allocations the release had not reached stay as they are",
            type(exc).__name__,
            extra={
                "action": SUPERSEDED_RELEASE_UPSTREAM_FAILED_ACTION,
                "layer": "l2",
                "error_class": type(exc).__name__,
                "allocation_count": len(superseded_va_ids),
            },
        )


async def _release_superseded_before_raising(
    superseded_va_ids: set[uuid.UUID], get_db_session, ctx: UpstreamReader
) -> None:
    """_release_superseded_allocations for a manual retry about to raise its apply's
    exception, which decides the answer (WIRE-RETRY-12): an Exception from the release is
    logged by class name, never raised in its place. A cancellation propagates."""
    try:
        await _release_superseded_allocations(superseded_va_ids, get_db_session, ctx, tick=False)
    except Exception as exc:  # noqa: BLE001 - the apply's exception is the answer
        logger.warning(
            "wiring retry: releasing the allocations of superseded L2 rows raised %s after "
            "the apply had raised; allocations the release had not reached stay as they are",
            type(exc).__name__,
            extra={
                "action": SUPERSEDED_RELEASE_FAILED_ACTION,
                "layer": "l2",
                "error_class": type(exc).__name__,
                "allocation_count": len(superseded_va_ids),
            },
        )


async def _reattempt_l2_rows(
    rows: list[L2PortAssignment],
    get_db_session,
    claims: WiringRowClaims | None = None,
    upstream_skips: set[uuid.UUID] | None = None,
    *,
    ctx: UpstreamReader,
) -> list[dict]:
    """Reattempt FAILED L2 membership rows in their own direction; return outcomes.

    The L2 analogue of _reattempt_rows. Split by intended: an ACTIVE-intended row is an
    add_to_vlan (join) reattempt (respecting is_membership_active), a RELEASED-intended
    row is a remove_from_vlan (leave) reattempt (respecting membership_needs_remove).
    Both directions drive through the SAME consumer apply (_apply_l2_memberships) per
    reservation, so a retry gets the same result gating, allocation lifecycle coupling
    (the last leave frees the allocation), and per-membership failure handling as the
    reconcile. Before the release set is built, each release-direction row runs through
    supersede_l2_release_if_reclaimed: a leave whose port an ACTIVE membership holds in the
    leave's own number is settled RELEASED with no driver call ("superseded"); a holder in
    another number does not settle it, and the removal is driven. A leave that goes on to the
    apply is checked at its own driver call too, under its claim, by the same rule
    (settle_removal_if_number_held): one settled there reads "superseded" as well.
    Outcomes are read back by id: ACTIVE is "reconnected", RELEASED is "released", else
    "still_failed"; each carries layer "l2" plus its switch/port/vlan.

    A pending join whose port is ACTIVE on another allocation of its reservation (issue
    #2176, WIRE-L2-8) is settled right after those, with no driver call and whatever the
    fork intends: parked as an owed removal from its own number ("still_failed"; a later
    pass drives the removal), or released when the port holds that number or the row has
    none ("released"). It is not revalidated, re-resolved, or driven.

    A build-direction row whose stored allocation is the nil-UUID placeholder (a row the
    legacy device-set path parked when its allocation readback failed), points at a
    vlan_assignment that no longer exists, (issue #1413) points at one that is not
    ACTIVE when this pass reads the rows (a join that lost to a release, or any failed
    join whose allocation was released since), or points at one that does not reach the
    row's switch on the current cabling graph (`_needs_a_number`) is re-resolved through
    resolve_add_allocations before the op is built, so the retry drives add_to_vlan
    with the REAL fabric VLAN of an allocation resolved as ACTIVE (not 0, and never the
    number of an allocation this pass read as not ACTIVE) and
    record_l2_membership_active heals the row's allocation on success. A row that
    leaves an ACTIVE allocation is moved before the drive, and a row of its own then owes the
    removal from the number it left (move_pending_join). The read is made
    in a session closed before the driver call: an allocation released after it is
    still driven with its number, and the join then loses at its guard and is undone or
    left owing the removal (record_l2_membership_active). A row that owes that removal
    is a release-direction row, so it is never re-resolved here.

    A row whose component is assigned no number (issue #2190) is NOT driven: the refusal
    is recorded on it with a fixed, retryable reason and one attempt
    (l2_join_numbers.record_refused_join), and it is reported "still_failed". Every other
    row of the batch is driven as if it were absent: the same reservation's removals and its joins
    in other components, the other reservations' rows, and the allocation releases at
    the end. Allocations are resolved before any removal is driven, so a number this
    pass frees is assigned by a later one.

    Build-intent revalidation (issue #491), the _reattempt_rows analogue: before any
    BUILD-direction row is driven, cabling's CURRENT intended set is fetched once per
    reservation and the row's (switch, port) identity, derived exactly as the reconcile
    derives it (_derive_l2_memberships), is checked against it. Revalidation runs
    BEFORE re-resolution so no allocation is minted for dead intent. A stale row with a
    resolvable allocation is parked FAILED intended RELEASED (WIRING_STALE_BUILD_REASON,
    attempts reset) for the release-direction channels and reads back "still_failed"; a
    stale row whose allocation is the nil placeholder (or dangling) has no VLAN number
    the release channel could drive remove_from_vlan against and provably never reached
    the driver, so it flips RELEASED directly with no driver call and reads back
    "released". A stale row on a RELEASED allocation still has that allocation's number,
    so it is parked like any resolvable row and the release channel removes the port
    from that number. A fetch failure drives NOTHING build-direction for that reservation
    this tick (fail-closed, issue #460); release-direction rows are unaffected.

    Per-row drive claim (issue #817), the _reattempt_rows shape: a row the other channel
    claimed first is never driven and reads back "in_progress".

    Per-reservation upstream isolation (issue #1204), the _reattempt_rows shape: with
    `upstream_skips` set (the tick), a TransientUpstreamError from one reservation's
    fabric lookups (whether its joins' allocations reach their switches, and the
    re-resolution; fail-closed) or from its apply (a switch or template read) stops only
    that reservation. A lookup that fails stops the reservation's joins, none of which is
    written or driven this tick; its removals need no lookup and are driven, and the other
    reservations are applied. With `upstream_skips` None (the manual channel) the error
    propagates (503), after the removals.

    The reservation-wide allocation check (issue #1497, WIRE-VLAN-4,
    nats_consumer._release_reservation_orphaned_allocations) runs after each
    reservation's apply when that reservation is frozen, whether the apply returned or
    raised an Exception, before that error is recorded as the reservation's
    skip (tick) or raised (manual channel). A frozen reservation gets no later
    reconcile or teardown, so an allocation an apply left with no member when it raised
    between two switches would otherwise stay ACTIVE for good. On a reservation that is
    not frozen it does not run here: the next full reconcile, or the terminal teardown,
    runs it. An exception from the frozen read or the check is handled like the
    apply's (the apply's, when both raised, is the one recorded or raised).

    Any other Exception from one reservation's apply (issue #2232: a ledger write that
    lost every round, a database error, an exception from a lost join's undo) stops only
    that reservation too. In tick mode it is logged once with the action
    `wiring_retry_reservation_apply_failed` and the class name only, the rows it left as
    loaded join `claims.left_by_error`, and the next reservation is applied. No attempt is
    counted and nothing is written for it here: the row it met holds what its own
    writers left (as loaded after a refused ledger write; after an undo that raised, the
    owed removal record_l2_membership_active wrote) and keeps this pass's drive claim
    until it expires, unless one of those writers cleared it. On the manual channel it is
    raised again (500). A cancellation always propagates. An exception raised before the
    applies (the settles, the intent or fabric reads, a refusal's record) or by the
    read-back is not contained here and ends the pass.

    The superseded rows' allocation release runs last, after the read-back and the
    skip accounting, also when a reservation's apply raised; on the manual channel it
    runs before an apply's exception is raised again, and what the release itself raises
    there is logged (`wiring_retry_superseded_release_failed`), never raised in its place
    (issue #2232). Since issue #1209
    the release catches a failed delete_vlan switch or template read per allocation
    itself (action `vlan_delete_upstream_failed`), so no TransientUpstreamError escapes
    it today. The catch in _release_superseded_allocations stays as a backstop: in tick
    mode a TransientUpstreamError that still escapes the release is logged with the
    action `wiring_retry_superseded_release_upstream_failed` and the class name only,
    and the outcomes are still returned; on the manual channel it propagates (503).
    """
    from app.services.l2_membership_service import (
        pending_joins_beside_an_active_row,
        settle_pending_join_beside_an_active_row,
    )
    from app.services.nats_consumer import _derive_l2_memberships

    if not rows:
        return []

    claims = claims if claims is not None else WiringRowClaims()
    _NIL = uuid.UUID(int=0)
    retry_ids: list[uuid.UUID] = [row.id for row in rows]
    snapshot = _row_snapshot(rows)
    # reservation -> class name of the TransientUpstreamError that stopped it (#1204).
    upstream_failed: dict[str, str] = {}
    # The same for any other exception from its apply (#2232).
    apply_failed: dict[str, str] = {}

    va_ids = {row.vlan_assignment_id for row in rows}
    async with get_db_session() as db:
        va_rows = (
            (await db.execute(select(VlanAssignment).where(VlanAssignment.id.in_(va_ids))))
            .scalars()
            .all()
        )
    allocations = {v.id: v for v in va_rows}
    vlan_by_va = {v.id: v.vlan_id for v in va_rows}

    superseded_ids: set[uuid.UUID] = set()
    superseded_va_ids: set[uuid.UUID] = set()
    async with get_db_session() as db:
        for row in rows:
            if row.intended != "RELEASED":
                continue
            # Issue #1479: only on a row nobody holds, as in _reattempt_rows.
            async with settle_guard(db, row, claims) as writable:
                superseded = writable and await supersede_l2_release_if_reclaimed(db, row)
            if superseded:
                superseded_ids.add(row.id)
                # A superseded row never rides _apply_l2_memberships, whose tail is
                # the ONLY live allocation-release site, so its allocation must be
                # freed here or a dead reservation's fabric VLAN number leaks
                # forever (issue #479). The release asks itself whether a membership
                # still names it (WIRE-VLAN-4).
                if row.vlan_assignment_id and row.vlan_assignment_id != _NIL:
                    superseded_va_ids.add(row.vlan_assignment_id)

    # Issue #2176: a pending join whose port is ACTIVE on another allocation of its
    # reservation is never driven (the join gate of _apply_l2_memberships), so the pass
    # that loaded it settles it here, before any upstream read, allocation, or switch
    # session, and the due select does not pick it as a join again. One another pass
    # holds is left to that pass (claims.lost). Either way this pass drives no add for it.
    settled_ids: set[uuid.UUID] = set()
    async with get_db_session() as db:
        beside_active = await pending_joins_beside_an_active_row(db, row_ids=retry_ids)
        for row_id in beside_active:
            settled_ids.add(row_id)
            async with write_guard(db, L2PortAssignment, row_id, claims) as writable:
                if writable:
                    freed = await settle_pending_join_beside_an_active_row(db, row_id)
                    if freed is not None:
                        superseded_va_ids.add(freed)

    def _has_no_vlan_number(row: L2PortAssignment) -> bool:
        # The nil placeholder or a vlan_assignment that no longer resolves: no number a
        # remove_from_vlan could name. A RELEASED allocation still has its number.
        return row.vlan_assignment_id == _NIL or row.vlan_assignment_id not in vlan_by_va

    # Build-intent revalidation (issue #491), BEFORE re-resolution so no allocation
    # is minted for dead intent. blocked_build_ids collects every build row that
    # must not be driven this tick: parked stale rows, directly-released nil rows,
    # and every build row of a reservation whose intent could not be verified.
    build_rows_by_res: dict[str, list[L2PortAssignment]] = {}
    for row in rows:
        if row.id in superseded_ids or row.id in settled_ids or row.intended == "RELEASED":
            continue
        build_rows_by_res.setdefault(str(row.reservation_id), []).append(row)

    # The verified intents, by reservation.
    intents: dict[str, list[dict]] = {}
    blocked_build_ids: set[uuid.UUID] = set(settled_ids)
    for res_str, res_rows in build_rows_by_res.items():
        try:
            wires = await ctx.read_fork_intent(res_str)
            intended_l2 = await _derive_l2_memberships(wires, ctx)
            intents[res_str] = wires
        except TransientUpstreamError as exc:
            logger.warning(
                "wiring retry: cannot verify build intent for reservation %s (%s); "
                "%d L2 build row(s) not driven this tick (unverifiable intent "
                "never drives hardware, issue #491)",
                res_str,
                exc,
                len(res_rows),
            )
            blocked_build_ids.update(row.id for row in res_rows)
            continue
        for row in res_rows:
            if (str(row.switch_device_id), row.port) in intended_l2:
                continue
            blocked_build_ids.add(row.id)
            has_number = not _has_no_vlan_number(row)
            await _settle_unwanted_join(row, has_number, claims, get_db_session)

    joins = {
        res_str: [row for row in res_rows if row.id not in blocked_build_ids]
        for res_str, res_rows in build_rows_by_res.items()
    }
    unanswered: dict[str, TransientUpstreamError] = {}
    numbers_by_row = await _number_joins_anew(
        joins, allocations, intents, ctx, get_db_session, unanswered
    )
    # Fold the freshly-resolved VLAN numbers into the read-back map so a healed
    # row's outcome reports its real VLAN, not None.
    for numbers in numbers_by_row.values():
        vlan_by_va.update(numbers.allocations.values())

    # reservation to {"removes": [...], "adds": [...]} of membership op dicts. Each op
    # carries (issue #814) the id of the row THIS channel loaded and built it from, as
    # `row_id`, so every failure write and the claim inside the apply record against
    # that row under a compare-and-swap instead of upserting by key. Issue #2125: per
    # op, not per (switch, port), since one port may hold live rows on two allocations
    # (an owed removal beside a join, issue #2132), and an add whose allocation is
    # re-resolved names an allocation its row does not hold yet.
    by_res: dict[str, dict[str, list[dict]]] = {
        res_str: {"removes": [], "adds": []} for res_str in unanswered
    }
    for row in rows:
        if row.id in superseded_ids or row.id in blocked_build_ids or row.id in claims.lost:
            continue
        res_str = str(row.reservation_id)
        if row.intended == "RELEASED":
            entry = {
                "switch_device_id": str(row.switch_device_id),
                "port": row.port,
                "vlan_assignment_id": row.vlan_assignment_id,
                "vlan_id": vlan_by_va.get(row.vlan_assignment_id, 0),
                "row_id": row.id,
            }
            by_res.setdefault(res_str, {"removes": [], "adds": []})["removes"].append(entry)
            continue

        if res_str in unanswered:
            continue
        join = await _join_op(row, numbers_by_row.get(row.id), allocations, claims, get_db_session)
        if join is not None:
            by_res.setdefault(res_str, {"removes": [], "adds": []})["adds"].append(join)

    for res_str, sets in by_res.items():
        apply_error = await _apply_l2_reservation(
            res_str, sets, ctx, get_db_session, claims, unanswered.get(res_str)
        )
        if apply_error is None:
            continue
        if upstream_skips is None:
            # The manual channel answers the error, but not before the release below:
            # no later tick selects the superseded rows (issue #2232).
            await _release_superseded_before_raising(superseded_va_ids, get_db_session, ctx)
            raise apply_error
        # Issues #1204 and #2232: this reservation only; the next one is still applied.
        upstream = isinstance(apply_error, TransientUpstreamError)
        (upstream_failed if upstream else apply_failed)[res_str] = type(apply_error).__name__

    # The read-back and the per-reservation skips are settled BEFORE the superseded
    # rows' allocation cleanup below, so nothing that cleanup does can discard them
    # (issue #1204 review): every membership row already holds its recorded state,
    # and the cleanup touches allocations only, never a membership row.
    async with get_db_session() as db:
        refreshed = (
            (await db.execute(select(L2PortAssignment).where(L2PortAssignment.id.in_(retry_ids))))
            .scalars()
            .all()
        )
    by_id = {r.id: r for r in refreshed}

    outcomes: list[dict] = []
    for rid in retry_ids:
        row = by_id.get(rid)
        if row is None:
            continue
        if rid in superseded_ids or rid in claims.superseded:
            outcome = "superseded"
        elif row.status == "ACTIVE":
            outcome = "reconnected"
        elif row.status == "RELEASED":
            outcome = "released"
        elif rid in claims.lost:
            # The other channel claimed this row before our driver call (issue #817).
            outcome = "in_progress"
        else:
            # Includes a row refused for its direction (issue #1496).
            outcome = "still_failed"
        outcomes.append(_l2_outcome(row, outcome, vlan_by_va.get(row.vlan_assignment_id)))
    if upstream_skips is not None:
        _record_upstream_skips("l2", upstream_failed, snapshot, by_id, claims, upstream_skips)
        _record_apply_errors(apply_failed, snapshot, by_id, claims)

    await _release_superseded_allocations(
        superseded_va_ids, get_db_session, ctx, tick=upstream_skips is not None
    )
    return outcomes


async def _reattempt_l3_rows(
    rows: list[RouteAssignment],
    get_db_session,
    claims: WiringRowClaims | None = None,
    upstream_skips: set[uuid.UUID] | None = None,
    *,
    ctx: UpstreamReader,
) -> list[dict]:
    """Reattempt FAILED L3 route pins in their own direction; return outcomes.

    The L3 analogue of _reattempt_rows. Split by intended: an ACTIVE-intended row is a
    provision (configure_route) reattempt, a RELEASED-intended row is a deprovision
    (remove_route) reattempt. Both directions drive the PINNED route set verbatim (issue
    #20: never re-derived from the switch's current config) through the SAME consumer apply
    (_apply_l3_adjacency) per reservation, so a retry gets the same result gating, adjacency
    handling, and per-switch failure handling as the reconcile. Outcomes are read back by
    id: ACTIVE is "reconnected", RELEASED is "released", else "still_failed"; each carries
    layer "l3".

    There is NO supersession guard for L3 (unlike L1/L2). A route pin is a per-reservation,
    non-exclusive set: route_assignments keys on (reservation, switch) and holds only THIS
    reservation's routes, so another reservation gaining routes on the same switch never
    reconfigures or removes this reservation's pinned routes. A stale release therefore
    cannot strip a newer reservation's live state the way a re-fired L1/L2 port op could,
    so there is nothing for a supersession guard to settle. See the module note below.

    Build-intent revalidation (issue #491), the _reattempt_rows analogue: before any
    BUILD-direction (provision) row is driven, cabling's CURRENT intended set is
    fetched once per reservation and the row's switch is checked against the adjacency
    derived exactly as the reconcile derives it (_derive_l3_adjacency, widened by ADR
    0014 addendum X-B when the fork carries intent for a trunk-skipped switch). A row
    whose switch is no longer adjacent is NOT driven: it is parked FAILED intended
    RELEASED (WIRING_STALE_BUILD_REASON, attempts reset) so the release-direction
    channels remove the pinned set verbatim (the #20 discipline), and it reads back
    "still_failed" this tick. A fetch failure drives NOTHING build-direction for that
    reservation this tick (fail-closed, issue #460); release-direction rows are
    unaffected.

    ADR 0014 addendum X5 (issue #34 phase 3): when the fork carries CURRENT routing
    intent for a still-adjacent switch, the retry drives that intent instead of the
    row's own (possibly stale) `routes`, through the same X-A/X-F gate the reconcile
    uses (`_gate_l3_drive_routes`, including its X-K interface-level check against
    the ports this fork's intended wires land on); a gate failure re-records the row
    FAILED with the gate's reason and drives nothing for it this tick. A switch whose intent is gone
    (never had any, or it was removed) is driven with the row's own pinned `routes`
    verbatim, unchanged from before phase 3 (addendum X4: intent disappearing is not
    a teardown signal, so the retry keeps reattempting the applied set). A row that
    records NO routes has no applied set (a gate refusal before anything was applied,
    issue #1004): it is driven with the switch's configured routes instead, and when
    those are empty too it is released with no driver call (WIRE-L3-4); a config read
    transport failure skips only that row, and a config inventory refuses
    (StoredConfigRefused, issue #1842) records the row FAILED `l3_switch_unconfigured`
    with no attempt counted, never released.

    The gate call is wrapped in its OWN per-row `try/except TransientUpstreamError`
    (review fix, issue #34 phase 3 review): `_gate_l3_drive_routes` re-validates
    through `ctx.get_latest_config`, which raises on an inventory 5xx (and, since
    issue #1216, on a 401 or 403) exactly like
    the per-reservation fetch/derive block above, and without this isolation that
    exception would propagate out of the whole function, silently discarding every
    OTHER reservation's already-accumulated `by_res` entries for the tick (a
    phase-3-introduced regression in the pre-existing "one reservation's fetch
    failure never blocks its siblings" guarantee). A gate transport failure for one
    row leaves that row FAILED and undriven this tick, exactly like an ordinary gate
    refusal, but never touches any other row.

    Per-row drive claim (issue #817), the _reattempt_rows shape: a pin the other channel
    claimed first is never driven and reads back "in_progress".

    Per-reservation upstream isolation (issue #1204), the _reattempt_rows shape: with
    `upstream_skips` set (the tick), a TransientUpstreamError out of one reservation's
    `_apply_l3_adjacency` (a switch or template read) stops only that reservation, the
    reservation-level counterpart of the per-row gate catch above. With `upstream_skips`
    None (the manual channel) it propagates (503).
    """
    from app.services.nats_consumer import (
        L3_SWITCH_UNCONFIGURED_REASON,
        WIRING_STALE_BUILD_REASON,
        _apply_l3_adjacency,
        _derive_l3_adjacency,
        _gate_l3_drive_routes,
        _wired_ports_by_device,
        wiring_field_data_withheld_reason,
    )
    from app.services.route_service import record_route_failed, release_unapplied_route_pin

    if not rows:
        return []

    claims = claims if claims is not None else WiringRowClaims()
    retry_ids: list[uuid.UUID] = [row.id for row in rows]
    snapshot = _row_snapshot(rows)
    # reservation -> class name of the TransientUpstreamError that stopped it (#1204).
    upstream_failed: dict[str, str] = {}

    # reservation -> {"deprovisions": [...], "provisions": [...]} of {device_id, routes}.
    # Deprovisions group up front; provisions are revalidated first (issue #491), so
    # build rows are kept whole per reservation until their intent is confirmed.
    by_res: dict[str, dict[str, list[dict]]] = {}
    build_rows_by_res: dict[str, list[RouteAssignment]] = {}
    # (issue #814) reservation -> switch -> the id of the pin row THIS channel loaded,
    # so every failure write inside the apply records against that row under a
    # compare-and-swap instead of upserting by (reservation, switch).
    retry_ids_by_res: dict[str, dict[str, uuid.UUID]] = {}
    for row in rows:
        res_str = str(row.reservation_id)
        retry_ids_by_res.setdefault(res_str, {})[str(row.device_id)] = row.id
        if row.intended == "RELEASED":
            entry = {"device_id": str(row.device_id), "routes": row.routes or []}
            by_res.setdefault(res_str, {"deprovisions": [], "provisions": []})[
                "deprovisions"
            ].append(entry)
        else:
            build_rows_by_res.setdefault(res_str, []).append(row)

    for res_str, res_rows in build_rows_by_res.items():
        try:
            fork_intent = await ctx.read_fork_intent(res_str)
            l3_intent_by_switch = getattr(fork_intent, "l3_routes", {}) or {}
            intended_adjacency = await _derive_l3_adjacency(fork_intent, ctx, l3_intent_by_switch)
            # ADR 0014 addendum X-K (issue #756): the gate judges a route's
            # interface against the ports THIS fork's intended wires land on,
            # from the same fetch the adjacency derivation just used.
            wired_ports = _wired_ports_by_device(fork_intent)
        except TransientUpstreamError as exc:
            logger.warning(
                "wiring retry: cannot verify build intent for reservation %s (%s); "
                "%d L3 build row(s) not driven this tick (unverifiable intent "
                "never drives hardware, issue #491)",
                res_str,
                exc,
                len(res_rows),
            )
            continue
        for row in res_rows:
            switch_id = str(row.device_id)
            if switch_id not in intended_adjacency:
                async with (
                    get_db_session() as db,
                    settle_guard(db, row, claims) as writable,
                ):
                    if writable:
                        await park_stale_route_build(db, row.id, WIRING_STALE_BUILD_REASON)
                continue
            intent_routes = l3_intent_by_switch.get(switch_id)
            if intent_routes:
                try:
                    clean, reason = await _gate_l3_drive_routes(
                        switch_id,
                        intent_routes,
                        ctx,
                        get_db_session,
                        wired_ports=wired_ports.get(switch_id, set()),
                    )
                except TransientUpstreamError as exc:
                    # Isolated to THIS row (review fix): an inventory 5xx while
                    # re-validating one switch's intent must never propagate out
                    # of _reattempt_l3_rows and discard every other reservation's
                    # already-accumulated by_res entries for the tick.
                    logger.warning(
                        "wiring retry: cannot re-validate L3 intent for switch %s, "
                        "reservation %s (%s); row not driven this tick "
                        "(unverifiable intent never drives hardware, ADR 0014 "
                        "addendum X-A)",
                        switch_id,
                        res_str,
                        exc,
                    )
                    continue
                if reason is not None:
                    # A switch inventory answered with part of its field_data withheld is
                    # recorded with no attempt counted, as every apply records it
                    # (WIRE-DRIVER-9); any other gate refusal counts this tick's attempt.
                    withheld = reason == wiring_field_data_withheld_reason("l3", switch_id)
                    async with get_db_session() as db:
                        await record_route_failed(
                            db,
                            res_str,
                            switch_id,
                            None,
                            0 if withheld else 1,
                            reason,
                            intended="ACTIVE",
                            row_id=row.id,
                            claims=claims,
                        )
                    continue
                entry = {"device_id": switch_id, "routes": clean}
            elif row.routes:
                entry = {"device_id": switch_id, "routes": row.routes}
            else:
                # Issue #1004: a row with no routes is a gate refusal recorded
                # before anything was applied, not an applied empty set, so with no
                # intent the switch falls back to its configured routes (ADR 0014
                # Decision 2), exactly as the reconcile does. Driving the empty list
                # used to log in and out around zero route calls and pin it ACTIVE.
                try:
                    detail = await ctx.get_latest_config(switch_id)
                except TransientUpstreamError as exc:
                    logger.warning(
                        "wiring retry: cannot read the configured routes for L3 "
                        "switch %s, reservation %s (%s); row not driven this tick",
                        switch_id,
                        res_str,
                        exc,
                    )
                    continue
                except StoredConfigRefused:
                    # Issue #1842: inventory refused the stored latest version, so the
                    # configured routes are unknown, not absent. The row is recorded
                    # FAILED under the gate's reason with no attempt counted, never
                    # released as having no routes, and nothing is driven
                    # (WIRE-ORDER-14).
                    async with get_db_session() as db:
                        await record_route_failed(
                            db,
                            res_str,
                            switch_id,
                            None,
                            0,
                            L3_SWITCH_UNCONFIGURED_REASON,
                            intended="ACTIVE",
                            row_id=row.id,
                            claims=claims,
                        )
                    continue
                configured = ((detail or {}).get("config") or {}).get("routes") or []
                if not configured:
                    # Nothing installed and nothing due: settle the row (WIRE-L3-4).
                    async with (
                        get_db_session() as db,
                        settle_guard(db, row, claims) as writable,
                    ):
                        if writable:
                            await release_unapplied_route_pin(db, res_str, switch_id, row_id=row.id)
                    continue
                entry = {"device_id": switch_id, "routes": configured}
            by_res.setdefault(res_str, {"deprovisions": [], "provisions": []})["provisions"].append(
                entry
            )

    for res_str, sets in by_res.items():
        try:
            await _apply_l3_adjacency(
                res_str,
                sets["deprovisions"],
                sets["provisions"],
                ctx,
                get_db_session,
                retry_row_ids=retry_ids_by_res.get(res_str),
                claims=claims,
            )
        except TransientUpstreamError as exc:
            if upstream_skips is None:
                raise
            # Issue #1204: this reservation only; the next one is still applied.
            upstream_failed[res_str] = type(exc).__name__

    async with get_db_session() as db:
        refreshed = (
            (await db.execute(select(RouteAssignment).where(RouteAssignment.id.in_(retry_ids))))
            .scalars()
            .all()
        )
    by_id = {r.id: r for r in refreshed}

    outcomes: list[dict] = []
    for rid in retry_ids:
        row = by_id.get(rid)
        if row is None:
            continue
        if row.status == "ACTIVE":
            outcome = "reconnected"
        elif row.status == "RELEASED":
            outcome = "released"
        elif rid in claims.lost:
            # The other channel claimed this pin before our driver call (issue #817).
            outcome = "in_progress"
        else:
            # Includes a pin refused for its direction (issue #1496).
            outcome = "still_failed"
        outcomes.append(_l3_outcome(row, outcome))
    if upstream_skips is not None:
        _record_upstream_skips("l3", upstream_failed, snapshot, by_id, claims, upstream_skips)
    return outcomes


async def reattempt_reservation(
    reservation_id: uuid.UUID | str,
    get_db_session,
    *,
    reader: UpstreamReader | None = None,
) -> dict:
    """Manual retry: reattempt every hardware-retryable FAILED row of one reservation.

    The frozen refusal is direction-scoped (ADR 0009 phase 3, issue #369): on a frozen
    reservation only RELEASE-direction rows are processed, each BUILD-direction row is
    reported with the outcome "frozen", and a frozen reservation with NO
    release-direction FAILED rows still raises WiringReservationFrozen (the pure-build
    refusal contract is unchanged). Ignores the total-attempts cap by design: manual
    retry is exactly the fallback for a row parked past the cap. Non-retryable rows
    (pinned reasons) are reported without a driver call.

    Returns {"reservation_id", "results": [outcome, ...]} where each outcome carries the
    connection identity, the post-retry status/attempts/last_error, and an `outcome` of
    "reconnected" (a build succeeded), "released" (a release succeeded, issue #369),
    "superseded" (a release a newer build already made redundant, no driver call),
    "still_failed", "not_retryable", "frozen" (a build refused on a frozen
    reservation), or "in_progress" (issue #817: the background tick holds this row's
    drive claim, so this call drove nothing for it).

    The claim is checked twice, deliberately. Rows already claimed when this call starts
    are reported "in_progress" up front, before any driver work, through
    claimable_row_ids; a row claimed in the window between that check and its own driver
    call loses the per-row compare-and-swap inside the apply and is reported the same way
    from the read-back. Reporting the row rather than omitting it is the issue #817
    decision: an absent row reads to the caller as one that was already fixed.

    Each layer's pass reads through its own UpstreamReader, opened by open_reader from
    `reader` (None, the route's call, opens a new one per pass; a supplied reader gives
    each pass a fresh() copy).
    """
    res_str = str(reservation_id)
    async with get_db_session() as db:
        state = await get_wiring_state(db, reservation_id)
        frozen = state is not None and state.frozen
        failed = await failed_assignments_for_reservation(db, reservation_id)
        failed_l2 = await failed_memberships_for_reservation(db, reservation_id)
        failed_l3 = await failed_route_assignments_for_reservation(db, reservation_id)

    has_release = (
        any(row.intended == "RELEASED" for row in failed)
        or any(row.intended == "RELEASED" for row in failed_l2)
        or any(row.intended == "RELEASED" for row in failed_l3)
    )
    if frozen and not has_release:
        # Pure-build (or empty) frozen case: nothing to release in EITHER layer, so retry
        # is refused exactly as before (the internal endpoint maps this to 409).
        raise WiringReservationFrozen(res_str)

    results: list[dict] = []
    retryable: list[L1ConnectionAssignment] = []
    for row in failed:
        if frozen and row.intended != "RELEASED":
            # A build cannot be reattempted for a dead reservation; report it without
            # a driver call while the release-direction rows below are still processed.
            results.append(_outcome(row, "frozen"))
        elif is_retryable_failure(row.last_error):
            retryable.append(row)
        else:
            results.append(_outcome(row, "not_retryable"))

    retryable_l2: list[L2PortAssignment] = []
    for row in failed_l2:
        if frozen and row.intended != "RELEASED":
            results.append(_l2_outcome(row, "frozen"))
        elif is_retryable_failure(row.last_error):
            retryable_l2.append(row)
        else:
            results.append(_l2_outcome(row, "not_retryable"))

    retryable_l3: list[RouteAssignment] = []
    for row in failed_l3:
        if frozen and row.intended != "RELEASED":
            results.append(_l3_outcome(row, "frozen"))
        elif is_retryable_failure(row.last_error):
            retryable_l3.append(row)
        else:
            results.append(_l3_outcome(row, "not_retryable"))

    # Per-row drive claim (issue #817): a row the background tick is already driving is
    # reported "in_progress" without a driver call. The unfiltered per-reservation
    # readers above are what let this call still SEE such a row (they are shared with
    # the reconcile's stale-build widening and deliberately carry no claim predicate;
    # see wiring_claim's module docstring), and claimable_row_ids is the retry-only
    # reader that says which of them are free right now.
    claims = WiringRowClaims()
    async with get_db_session() as db:
        free_l1 = await claimable_row_ids(db, L1ConnectionAssignment, [r.id for r in retryable])
        free_l2 = await claimable_row_ids(db, L2PortAssignment, [r.id for r in retryable_l2])
        free_l3 = await claimable_row_ids(db, RouteAssignment, [r.id for r in retryable_l3])

    for row in retryable:
        if row.id not in free_l1:
            results.append(_outcome(row, "in_progress"))
    for row in retryable_l2:
        if row.id not in free_l2:
            results.append(_l2_outcome(row, "in_progress"))
    for row in retryable_l3:
        if row.id not in free_l3:
            results.append(_l3_outcome(row, "in_progress"))

    retryable = [row for row in retryable if row.id in free_l1]
    retryable_l2 = [row for row in retryable_l2 if row.id in free_l2]
    retryable_l3 = [row for row in retryable_l3 if row.id in free_l3]

    # One reader per layer's pass, as the tick opens them (WIRE-ORDER-12). A layer with
    # no rows opens none: its pass would return [] before any read.
    if retryable:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_rows(retryable, get_db_session, claims, ctx=ctx))
    if retryable_l2:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_l2_rows(retryable_l2, get_db_session, claims, ctx=ctx))
    if retryable_l3:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_l3_rows(retryable_l3, get_db_session, claims, ctx=ctx))
    return {"reservation_id": res_str, "results": results}


def _is_listed_by_the_redrive(row, layer: str) -> bool:
    """Whether the admin re-drive reports this row: one it drives
    (`is_redrivable_pinned_release`), or a removal a pass has started. The start of a removal
    replaces the pinned reason, so without the second a call beside another one's drive would
    not show the row at all; it reports it `in_progress`, as any row under a live claim."""
    started = row.intended == "RELEASED" and row.last_error in STARTED_REASONS
    return is_redrivable_pinned_release(row, layer) or (started and is_being_driven(row))


async def redrive_pinned_releases(
    reservation_id: uuid.UUID | str,
    get_db_session,
    *,
    reader: UpstreamReader | None = None,
) -> dict:
    """Admin re-drive: drive once, now, the pinned release rows of an ended reservation.

    Issue #1199, owner decision (2026-11-25): option 2, a manual-only operator action.
    A release row (a disconnect, a VLAN leave, a route removal) that failed with a
    pinned reason while its switch still existed (a broken driver package or a missing
    template, `is_redrivable_pinned_release`) is driven by no other channel once its
    reservation has ended: the tick's selects leave pinned reasons out (WIRE-RETRY-14),
    the manual retry reports them `not_retryable` (WIRE-RETRY-4), and a fork re-save
    needs an ACTIVE reservation. This drives exactly those rows, once per call, in their
    own (release) direction, and changes nothing about the tick: the rows stay out of
    its selects, so a package that is still broken costs nothing until an admin asks
    again (making them tick-retryable would bring back the #1190 starvation, since a
    pinned load failure counts no attempt).

    Refuses with WiringReservationNotFrozen (409 at the route) unless the reservation's
    wiring is frozen, that is, its terminal event was handled; freezing is forward-only
    (WIRE-FREEZE-1), so a reservation read frozen here stays frozen. On a live
    reservation the recovery is a fork re-save.

    The rows go through the retry channels' own machinery, so everything that guards a
    manual retry guards this too: each row is claimed immediately before its own driver
    call by `WiringRowClaims.claim` (status FAILED, unclaimed, and the direction
    admitted, here RELEASED), so of two concurrent calls only one drives a row and the
    other reports it `in_progress`; a row already claimed when the call starts is
    reported `in_progress` up front (`claimable_row_ids`); every failure write is a
    row-identity compare-and-swap under the claim (WIRE-CLAIM-8 to WIRE-CLAIM-10); an
    L1 or L2 release another reservation's ACTIVE row superseded is settled with no
    driver call (WIRE-LEDGER-16); the switch, its template, and its driver are read
    fresh, so a switch deleted since is recorded `switch ... not found` with no driver
    call, and a package still broken records its pinned reason again (attempts
    unchanged); and on L2 the frozen reservation's allocation check runs after the
    apply (WIRE-RETRY-10). A success flips the row RELEASED, so a second call finds
    nothing to do: the call is idempotent.

    Not driven: build rows, release rows with a retryable reason (the tick's work), and
    every other pinned reason (`is_redrivable_pinned_release`). An L2 row whose
    allocation is the nil placeholder or no longer exists has no VLAN number a
    `remove_from_vlan` could name, so it is left out too. None of these appear in the
    results, which list only the rows this call drove or found held.

    Returns {"reservation_id", "results": [outcome, ...]} in the manual retry's shape;
    the outcomes are `released`, `superseded`, `still_failed`, and `in_progress`.
    A TransientUpstreamError during the apply propagates (the route answers 503).

    Each layer's pass reads through its own UpstreamReader, opened by open_reader from
    `reader` (None, the route's call, opens a new one per pass; a supplied reader gives
    each pass a fresh() copy).
    """
    from app.models.vlan_assignment import VlanAssignment

    res_str = str(reservation_id)
    nil = uuid.UUID(int=0)
    async with get_db_session() as db:
        state = await get_wiring_state(db, reservation_id)
        if state is None or not state.frozen:
            raise WiringReservationNotFrozen(res_str)
        failed = await failed_assignments_for_reservation(db, reservation_id)
        failed_l2 = await failed_memberships_for_reservation(db, reservation_id)
        failed_l3 = await failed_route_assignments_for_reservation(db, reservation_id)
        l2_candidates = [r for r in failed_l2 if _is_listed_by_the_redrive(r, "l2")]
        va_ids = {r.vlan_assignment_id for r in l2_candidates if r.vlan_assignment_id != nil}
        known_va_ids = (
            set(
                (await db.execute(select(VlanAssignment.id).where(VlanAssignment.id.in_(va_ids))))
                .scalars()
                .all()
            )
            if va_ids
            else set()
        )

    rows_l1 = [r for r in failed if _is_listed_by_the_redrive(r, "l1")]
    rows_l2 = [r for r in l2_candidates if r.vlan_assignment_id in known_va_ids]
    rows_l3 = [r for r in failed_l3 if _is_listed_by_the_redrive(r, "l3")]

    results: list[dict] = []
    claims = WiringRowClaims()
    async with get_db_session() as db:
        free_l1 = await claimable_row_ids(db, L1ConnectionAssignment, [r.id for r in rows_l1])
        free_l2 = await claimable_row_ids(db, L2PortAssignment, [r.id for r in rows_l2])
        free_l3 = await claimable_row_ids(db, RouteAssignment, [r.id for r in rows_l3])
    results.extend(_outcome(r, "in_progress") for r in rows_l1 if r.id not in free_l1)
    results.extend(_l2_outcome(r, "in_progress") for r in rows_l2 if r.id not in free_l2)
    results.extend(_l3_outcome(r, "in_progress") for r in rows_l3 if r.id not in free_l3)

    # One reader per layer's pass, as the tick opens them (WIRE-ORDER-12). A layer with
    # no rows opens none: its pass would return [] before any read.
    rows_l1 = [r for r in rows_l1 if r.id in free_l1]
    rows_l2 = [r for r in rows_l2 if r.id in free_l2]
    rows_l3 = [r for r in rows_l3 if r.id in free_l3]
    if rows_l1:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_rows(rows_l1, get_db_session, claims, ctx=ctx))
    if rows_l2:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_l2_rows(rows_l2, get_db_session, claims, ctx=ctx))
    if rows_l3:
        async with open_reader(reader) as ctx:
            results.extend(await _reattempt_l3_rows(rows_l3, get_db_session, claims, ctx=ctx))
    return {"reservation_id": res_str, "results": results}


# --- Background auto-retry channel (Decision 6 item 2) -----------------------


# The outcomes the tick totals; each is a key of its stats.
_TALLIED = ("reconnected", "released", "superseded", "still_failed", "in_progress")
# The stats of which one above zero puts the tick's line at INFO; it is DEBUG otherwise.
_NOTEWORTHY = (
    "rows_due",
    "excluded_not_retryable",
    "excluded_frozen",
    "settled_owing_nothing",
    "ended_allocations",
)


async def _standing_counts(
    get_db_session, max_attempts: int, reporter: FrozenUnsettledReporter | None
) -> dict[str, int | None]:
    """The tick's three standing counts, each None when its read failed: the FAILED,
    under-cap rows the selects leave out (issue #1190), and the frozen reservations past the
    threshold that still hold a row that is not RELEASED (issue #1501, frozen_wiring)."""
    stats: dict[str, int | None] = {
        "excluded_not_retryable": None,
        "excluded_frozen": None,
        "frozen_unsettled_reservations": None,
    }
    # The standing population the selects exclude, so a ledger's stale rows stay
    # visible on every tick now that they no longer reach the skip counters. On its own
    # session and best-effort: a failed count is logged and reported as None, and the
    # tick goes on to drive what it selected.
    try:
        async with get_db_session() as db:
            excluded = [
                await count_tick_excluded(db, model, max_attempts)
                for model in (L1ConnectionAssignment, L2PortAssignment, RouteAssignment)
            ]
        stats["excluded_not_retryable"] = sum(not_retryable for not_retryable, _ in excluded)
        stats["excluded_frozen"] = sum(frozen for _, frozen in excluded)
    except Exception:
        logger.warning(
            "wiring retry tick: could not count the rows its selects exclude; the "
            "excluded_* stats are unknown this tick",
            exc_info=True,
        )

    # Issue #1501, the owner's piece 4: wiring rows an ended reservation still holds,
    # not RELEASED, an hour or more after its freeze, reported in one warning line and
    # never driven (frozen_wiring). Read before anything is driven, on its own session
    # and best-effort like the count above: a failed read is logged, reports None,
    # never reaches the reporter, and the tick goes on. The reporter bounds the line's
    # repeats; the stat carries the count on every tick.
    try:
        async with get_db_session() as db:
            found = await find_frozen_unsettled(db, datetime.now(timezone.utc))
        stats["frozen_unsettled_reservations"] = found.reservations
        (reporter or frozen_wiring.DEFAULT_REPORTER).report(logger, found)
    except Exception:
        logger.warning(
            "wiring retry tick: could not read the unsettled wiring of frozen "
            "reservations; frozen_unsettled_reservations is unknown this tick",
            exc_info=True,
        )
    return stats


def _tally(stats: dict, outcomes: list[dict]) -> None:
    """Add a layer's outcomes to the tick's totals, each under its own name."""
    for outcome in outcomes:
        if outcome["outcome"] in _TALLIED:
            stats[outcome["outcome"]] += 1


async def run_wiring_retry_tick(
    get_db_session,
    reporter: FrozenUnsettledReporter | None = None,
    *,
    reader: UpstreamReader | None = None,
) -> dict:
    """One sweep of the background auto-retry channel; returns tick stats.

    Selects, per ledger, at most wiring_retry_batch_size FAILED rows still under
    wiring_retry_max_attempts (rows past the cap are manual-retry only) that neither
    skip rule sets aside, then reattempts them. The selects leave out the
    non-hardware-retryable rows and any BUILD-direction row whose reservation is frozen
    (wiring_due.tick_would_drive, issue #1190): dropping such a row here does not
    change it, so while they were dropped after the LIMIT, one batch of them at the old
    end of a ledger hid every newer retryable row from every later tick. The frozen
    exclusion is row-scoped and direction-aware (ADR 0009 phase 3, issue #369): a
    RELEASE-direction row is retried even on a frozen reservation, so a stuck
    disconnect can still finish after the reservation ends. The batch cap bounds the
    rows of one tick, and, before the selects, what settle_ended_reservations settles and
    releases of ended reservations (WIRE-RETRY-33); a repeat failure accumulates
    attempts, so a row converges toward the cap and eventually stops being swept. A
    selected row can still end the tick unchanged: a row an upstream read cannot be
    answered for is not driven and counts no attempt, so a batch of them delays newer
    rows until the upstream answers (a known limit by decision, see wiring_due's module
    docstring). A build row whose intent cannot be read is passed over on its own; a
    failed switch, template, or fabric read inside one reservation's layer apply passes
    over only that reservation's rows of that layer (issue #1204), and every other
    reservation in the batch is still driven.

    Stats. `skipped_not_retryable` and `skipped_frozen` keep their meaning, rows this
    tick LOADED and then set aside by its two Python checks below; a row the layer
    retry leaves unchanged for another reason (an upstream read failing, a claim the
    manual channel holds) is counted in `rows_retried` and its outcome instead.
    `skipped_upstream` (issue #1204) counts the rows, across the three layers, that a
    reservation's failed upstream read left unchanged (a subset of `still_failed`, so
    also of `rows_retried`, unless an exception no catch takes then drops that layer's
    outcomes, which leaves the rows already counted here). `skipped_error` (issue #2232)
    counts the L2 rows left with their attempts and reason by a reservation's apply that
    raised any other exception, on the same terms. A build row passed over
    because its intent read failed is not counted there, unless its reservation's apply
    then failed too. The
    selects apply the same two rules, so `skipped_frozen` now counts only a build row
    whose reservation was frozen between the select and the check below, and
    `skipped_not_retryable` stays 0 unless the select and the Python rule ever
    disagree; both are normally 0. `excluded_not_retryable` and `excluded_frozen`
    count the FAILED, under-cap rows the selects leave out, across the three ledgers:
    the standing population a long-lived stack carries, reported on every tick. They
    come from one aggregate per ledger on a session of their own and are None when
    that read fails, which never fails the tick. `frozen_unsettled_reservations`
    (issue #1501) counts the frozen reservations whose wiring was frozen at least
    `frozen_wiring.FROZEN_UNSETTLED_AFTER` ago and that still hold a row that is not
    RELEASED on any layer (L1, L2 membership, VLAN allocation, L3). It is read the
    same best-effort way, before any row is driven, and is None when the read fails.
    When it is above zero, `reporter` (`frozen_wiring.DEFAULT_REPORTER` when None)
    logs one warning line with the action `wiring_frozen_unsettled` if the line would
    differ from the last one it logged or `frozen_wiring.FROZEN_UNSETTLED_REPEAT` has
    passed since; a count of zero resets it, a failed read leaves it as it was.

    Per-row drive claim (issue #817): the three selects skip rows another channel already
    holds, and each row is claimed again by a compare-and-swap immediately before its own
    driver call, so the tick never drives a row the manual endpoint is working on. Such a
    row is simply left alone and counted in the additive `in_progress` stat.

    Each layer's pass reads through its own UpstreamReader, opened by open_reader from
    `reader` (None, the loop's call, opens a new one per pass; a supplied reader gives
    each pass a fresh() copy).
    """
    batch = max(1, settings.wiring_retry_batch_size)
    max_attempts = settings.wiring_retry_max_attempts
    # One claim ledger for the whole tick (issue #817): the three selects already
    # skipped rows claimed before the tick started, and the per-row compare-and-swap
    # inside each apply catches a row the manual channel claimed since.
    claims = WiringRowClaims()
    # Rows a reservation's failed upstream read left unchanged, across the three layers
    # (issue #1204). Passing the set is what turns on the per-reservation catch.
    upstream_skips: set[uuid.UUID] = set()

    settled = await settle_ended_reservations(get_db_session, batch, reader)

    async with get_db_session() as db:
        due = await due_failed_rows(db, batch, max_attempts)
        due_l2 = await due_failed_l2_rows(db, batch, max_attempts)
        due_l3 = await due_failed_route_rows(db, batch, max_attempts)

    # Combined totals across all layers (existing keys, unchanged shape) plus additive
    # per-layer retried counts (ADR 0009 phases 4-5): a caller can read the grand totals as
    # before or break them down by layer without the old keys shifting meaning.
    stats = {
        "rows_due": len(due) + len(due_l2) + len(due_l3),
        "rows_retried": 0,
        "reconnected": 0,
        "released": 0,
        "superseded": 0,
        "still_failed": 0,
        # Rows the manual channel was already driving when this tick reached them
        # (issue #817): additive counter, the tick's view of a lost claim.
        "in_progress": 0,
        "skipped_frozen": 0,
        "skipped_not_retryable": 0,
        "l1_rows_retried": 0,
        "l2_rows_retried": 0,
        "l3_rows_retried": 0,
    }

    stats.update(settled | await _standing_counts(get_db_session, max_attempts, reporter))

    frozen_cache: dict[uuid.UUID, bool] = {}

    async def _is_frozen(res_id: uuid.UUID) -> bool:
        if res_id not in frozen_cache:
            async with get_db_session() as db:
                state = await get_wiring_state(db, res_id)
            frozen_cache[res_id] = bool(state is not None and state.frozen)
        return frozen_cache[res_id]

    to_retry: list[L1ConnectionAssignment] = []
    to_retry_l2: list[L2PortAssignment] = []
    to_retry_l3: list[RouteAssignment] = []
    # The second line behind the selects (issue #1190). The selects already apply both
    # rules below, so the frozen check fires only for a reservation frozen after the
    # select ran, and the reason check only if the select and is_retryable_failure ever
    # disagree. A row skipped here is not changed by the skip. A freeze is never
    # undone, so the next tick's select excludes a frozen-check skip and it takes a
    # batch slot at most once. A reason-check skip would mean the select is wrong, and
    # the select would return that row again; the parity tests pin that it cannot.
    for row in due:
        if not is_retryable_failure(row.last_error):
            stats["skipped_not_retryable"] += 1
            continue
        # Direction-scoped freeze: only a BUILD-direction row is skipped on a frozen
        # reservation; a RELEASE-direction row is still retried (issue #369).
        if row.intended != "RELEASED" and await _is_frozen(row.reservation_id):
            stats["skipped_frozen"] += 1
            continue
        to_retry.append(row)
    for row in due_l2:
        if not is_retryable_failure(row.last_error):
            stats["skipped_not_retryable"] += 1
            continue
        if row.intended != "RELEASED" and await _is_frozen(row.reservation_id):
            stats["skipped_frozen"] += 1
            continue
        to_retry_l2.append(row)
    for row in due_l3:
        if not is_retryable_failure(row.last_error):
            stats["skipped_not_retryable"] += 1
            continue
        if row.intended != "RELEASED" and await _is_frozen(row.reservation_id):
            stats["skipped_frozen"] += 1
            continue
        to_retry_l3.append(row)

    if to_retry:
        try:
            async with open_reader(reader) as ctx:
                outcomes = await _reattempt_rows(
                    to_retry, get_db_session, claims, upstream_skips, ctx=ctx
                )
        except Exception:
            # Anything the per-reservation catches do not take (they take only a
            # TransientUpstreamError raised inside one reservation's apply, or in L2's
            # superseded allocation release, issue #1204, and on L2 any Exception of one
            # reservation's apply, issue #2232) must never wedge the loop: the
            # rows stay FAILED and the next tick re-sweeps them.
            logger.warning(
                "wiring retry tick: L1 reattempt failed; rows stay FAILED", exc_info=True
            )
            outcomes = []
        stats["l1_rows_retried"] = len(outcomes)
        _tally(stats, outcomes)

    if to_retry_l2:
        try:
            async with open_reader(reader) as ctx:
                outcomes_l2 = await _reattempt_l2_rows(
                    to_retry_l2, get_db_session, claims, upstream_skips, ctx=ctx
                )
        except Exception:
            logger.warning(
                "wiring retry tick: L2 reattempt failed; rows stay FAILED", exc_info=True
            )
            outcomes_l2 = []
        stats["l2_rows_retried"] = len(outcomes_l2)
        _tally(stats, outcomes_l2)

    if to_retry_l3:
        try:
            async with open_reader(reader) as ctx:
                outcomes_l3 = await _reattempt_l3_rows(
                    to_retry_l3, get_db_session, claims, upstream_skips, ctx=ctx
                )
        except Exception:
            logger.warning(
                "wiring retry tick: L3 reattempt failed; rows stay FAILED", exc_info=True
            )
            outcomes_l3 = []
        stats["l3_rows_retried"] = len(outcomes_l3)
        _tally(stats, outcomes_l3)

    stats["rows_retried"] = (
        stats["l1_rows_retried"] + stats["l2_rows_retried"] + stats["l3_rows_retried"]
    )
    # Rows a reservation's apply left as loaded when it raised: on a failed upstream read
    # (issue #1204, any layer), and on any other exception (issue #2232, L2 only).
    stats.update(skipped_upstream=len(upstream_skips), skipped_error=len(claims.left_by_error))

    # INFO while there is anything to see: rows selected, excluded, or settled, or numbers freed.
    # A stack whose ledgers hold only stale rows selects nothing, and must not go quiet.
    log = logger.info if any(stats.get(key) for key in _NOTEWORTHY) else logger.debug
    log("wiring_retry_tick", extra={"action": "wiring_retry_tick", **stats})
    return stats


async def run_wiring_retry_loop(get_db_session) -> None:
    """Long-running background auto-retry loop. Cancellable via task.cancel().

    Each tick runs run_wiring_retry_tick on the wiring_retry_interval_seconds cadence.
    A tick that raises (unexpected: the tick swallows reattempt failures) backs off
    exponentially up to a cap, exactly like the health scheduler loop; a healthy tick
    resets to the base interval.

    After each tick, healthy or not, the wiring lag sweep runs once
    (`run_wiring_lag_sweep`, issue #2107). It catches its own failures; anything else
    it raises is logged and changes neither the tick's back-off nor the next loop.
    """

    base_interval = max(1, settings.wiring_retry_interval_seconds)
    max_backoff = max(base_interval * 10, 300)
    current_backoff = base_interval
    logger.info(
        "wiring retry channel started; interval=%ss batch=%s max_attempts=%s",
        base_interval,
        settings.wiring_retry_batch_size,
        settings.wiring_retry_max_attempts,
    )
    while True:
        tick_failed = False
        try:
            await run_wiring_retry_tick(get_db_session)
        except asyncio.CancelledError:
            logger.info("wiring retry channel cancelled; exiting loop")
            raise
        except Exception:
            logger.exception("wiring retry tick failed")
            tick_failed = True
        try:
            await run_wiring_lag_sweep(get_db_session)
        except asyncio.CancelledError:
            logger.info("wiring retry channel cancelled; exiting loop")
            raise
        except Exception as exc:
            logger.warning(
                "wiring lag sweep failed",
                extra={"action": "wiring_lag_sweep_failed", "error_class": type(exc).__name__},
            )

        current_backoff = min(current_backoff * 2, max_backoff) if tick_failed else base_interval
        await asyncio.sleep(current_backoff)


def make_session_ctx_factory():
    """A get_db_session context factory over AsyncSessionLocal (consumer convention).

    Mirrors the NATS consumer's _get_db_session: `async with factory() as db` yields a
    fresh AsyncSession closed on exit. Used by the background loop, which has no request
    scope of its own.
    """
    from app.database import AsyncSessionLocal

    class _SessionCtx:
        async def __aenter__(self):
            self._session = AsyncSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    def _get():
        return _SessionCtx()

    return _get


async def start_wiring_retry_scheduler(app) -> None:
    """Start the auto-retry channel as a background task on the FastAPI app.

    Gated by settings.wiring_retry_enabled, mirroring the health scheduler's run-mode
    posture (issue #24): enabled by default so a poller-only replica runs it, and set
    false on API replicas to keep the background work on the poller fleet. Stored under
    app.state.wiring_retry_task so the shutdown hook can cancel and await it.
    """
    if not settings.wiring_retry_enabled:
        logger.info("wiring retry channel disabled; skipping startup")
        return
    get_db_session = make_session_ctx_factory()
    task = asyncio.create_task(run_wiring_retry_loop(get_db_session))

    def _surface_crash(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("wiring retry task exited unexpectedly: %s", exc)

    task.add_done_callback(_surface_crash)
    app.state.wiring_retry_task = task


async def stop_wiring_retry_scheduler(app) -> None:
    """Cancel the auto-retry channel task on app shutdown."""
    task = getattr(app.state, "wiring_retry_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
