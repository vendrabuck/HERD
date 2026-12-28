"""NATS consumer: subscribe to reservation lifecycle events and trigger driver execution."""

import asyncio
import json
import logging
import uuid
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from typing import TYPE_CHECKING, NamedTuple

import httpx
from herd_common.advisory_lock import (
    dedicated_connection,
    is_postgres_dialect,
    session_lock,
    session_lock_held,
    session_try_lock,
    session_unlock,
)
from herd_common.jetstream import (
    connect_nats,
    decode_event_object,
    ensure_consumer,
    ensure_stream_exists,
    heartbeat_interval,
    log_consumer_connect_failure,
    log_consumer_setup_failure,
    log_consumer_stream_check_failure,
    nak_delay,
    parse_nak_backoff_schedule,
    process_batch_with_heartbeat,
)
from herd_common.l3_route_identity import route_identity_key
from herd_common.l3_route_limit import distinct_route_count, route_limit_exceeded
from herd_common.l3_validation import (
    usable_interface_attachments,
    usable_interfaces,
    usable_virtual_routers,
    validate_one_route,
)
from herd_common.outbox import event_dedupe_key
from herd_common.retry import retry_with_backoff
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from sqlalchemy import select

from app.config import settings
from app.models.execution_run import RunInitiator
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.services.execution_service import device_field_data_withheld, driver_result_failed
from app.services.health_scheduler import apply_reservation_event_tiers
from app.services.protected_ports import (
    PORT_ACTIONS,
    REFUSED_PROTECTED,
    PortClearance,
    ProtectedPorts,
    clear_port_operation,
    named_ports,
)
from app.services.recipe_result import (
    RecipeResultRefused,
    created_instance_ref,
    field_data_problem,
    recipe_reported_success,
    recipe_session_succeeded,
)

# The upstream reads moved to app.services.wiring.upstream (issue #1341 step 1). This
# module re-exports the moved names until the release after 0.8.0, so an old import
# path keeps working; that release removes the names written `X as X`, the ones this
# module does not use itself, and a later step of #1341 owns the removal.
# No module in this service, product or test, reads a moved name through this module
# any more: each imports it from app.services.wiring.upstream, and
# tests/unit/test_patch_targets_are_live.py refuses a new read through here and a
# patch here of a name this module's own code does not load, so dropping these
# re-exports breaks nothing in the repository. Since step 1b every read
# here goes through the UpstreamReader a layer is given, so a test hands its stub
# reader to the function it calls instead of patching a fetcher
# (tests/_upstream_stub.py).
from app.services.wiring.upstream import (
    _TOKEN_REFUSED_STATUSES as _TOKEN_REFUSED_STATUSES,
)
from app.services.wiring.upstream import (
    INTERNAL_READ_DEADLINE_SECONDS as INTERNAL_READ_DEADLINE_SECONDS,
)
from app.services.wiring.upstream import (
    ForkIntent as ForkIntent,
)
from app.services.wiring.upstream import (
    PermanentEventError,
    ProtectedPortsUnavailable,
    ReleasePassReads,
    StoredConfigRefused,
    TransientUpstreamError,
    UpstreamReader,
    get_internal,
    internal_record_found,
    open_reader,
)
from app.services.wiring.upstream import (
    _AsyncNullCtx as _AsyncNullCtx,
)
from app.services.wiring.upstream import (
    _client_ctx as _client_ctx,
)
from app.services.wiring.upstream import (
    _fetch_device as _fetch_device,
)
from app.services.wiring.upstream import (
    _fetch_fork_intended_wires as _fetch_fork_intended_wires,
)
from app.services.wiring.upstream import (
    _fetch_hypervisor as _fetch_hypervisor,
)
from app.services.wiring.upstream import (
    _fetch_latest_config as _fetch_latest_config,
)
from app.services.wiring.upstream import (
    _fetch_secret_value as _fetch_secret_value,
)
from app.services.wiring.upstream import (
    _fetch_template as _fetch_template,
)
from app.services.wiring.upstream import (
    _inventory_record_or_none as _inventory_record_or_none,
)
from app.services.wiring.upstream import (
    _raise_if_token_refused as _raise_if_token_refused,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.wiring_claim import ParkHolds, RemovalParks, WiringRowClaims

logger = logging.getLogger(__name__)


# Reservation lifecycle events this consumer handles for their NON-wiring roles:
# health-poll tier transitions (issue #24), dynamic-instance teardown (issue #32),
# and terminal ledger-driven wiring teardown (ADR 0009 phase 6). As of ADR 0009
# phase 7 NONE of these events drives wiring provisioning: all wiring (initial
# provisioning included) is driven exclusively by reservation.wiring_changed, which
# activation stages for the fork's initial version. reservation.provision_requested
# and reservation.wiring_changed are dispatched separately, so they are not listed.
HANDLED_RESERVATION_EVENTS = frozenset(
    {
        "reservation.created",
        "reservation.updated",
        "reservation.cancelled",
        "reservation.completed",
        "reservation.failed",
    }
)

# JetStream consumer policy (issue #895: `ConsumerConfig` no longer carries a
# `backoff` list). max_deliver bounds total delivery attempts; ack_wait is now
# a REAL 30s in-flight window, since a `backoff` list on ConsumerConfig used to
# make JetStream silently replace the server-side ack_wait with backoff[0] (1s,
# measured against nats-server 2.10.29, not assumed). Redelivery timing for a
# transient-error NAK is driven entirely by the explicit `nak(delay=...)` call
# in the transient branch below (NATS_NAK_BACKOFF_SECONDS), not by this
# ConsumerConfig; ack_wait/backoff only ever governed an UN-acked/nak'd
# message's timeout redelivery, which the #317 heartbeat below exists to avoid.
NATS_MAX_DELIVER = 5
# Read from settings (NATS_ACK_WAIT_SECONDS, issue #944; production 30, validated
# at least 2 at load). Never hardcode it here.
NATS_ACK_WAIT_SECONDS = settings.nats_ack_wait_seconds
# NAK-delay schedule (issue #895), from Settings so it is a knob
# (NATS_NAK_BACKOFF_SECONDS): production defaults to [1, 5, 15, 60, 120],
# matching the values this consumer's ConsumerConfig used to (ineffectively)
# pass as `backoff`; docker-compose.override.yml pins a short dev/test
# schedule so tests/integration/test_dynamic_resources.py's transient-failure
# exhaustion finishes quickly. Parsed once at import time; nak_delay() maps a
# message's num_delivered to the entry to pass as msg.nak(delay=...).
NATS_NAK_BACKOFF_SECONDS = parse_nak_backoff_schedule(settings.nats_nak_backoff_seconds)
# Work-in-progress heartbeat cadence (issue #317). A provisioning handler runs
# the driver sandbox for up to recipe_timeout_seconds (300s), far beyond
# ack_wait (30s, genuinely 30s now that ConsumerConfig carries no `backoff` to
# silently shrink it, issue #895). While a message is being processed (or
# waits its turn behind a slow one in the same fetch batch), the loop resets
# its ack timer on this interval so JetStream does not redeliver a message
# that is still in flight and double-execute its provisioning, possibly on a
# peer replica. Half of ack_wait leaves margin for a late heartbeat. A crashed
# consumer stops heartbeating, so ack_wait still expires and the message
# correctly redelivers.
NATS_HEARTBEAT_SECONDS = heartbeat_interval(NATS_ACK_WAIT_SECONDS)
# Pull-consumer fetch tuning. A pull consumer re-establishes on the next fetch
# after a broker reconnect, which a push subscription does not do reliably, so it
# survives a NATS restart (issue #21).
NATS_FETCH_TIMEOUT_SECONDS = 5
# DLQ subject is 4 tokens so the consumer's 3-token "herd.reservations.*" filter
# (single-token wildcard matches exactly one token) does NOT match it. If it did,
# every DLQ'd message would be redelivered to this same consumer: a poison message
# would loop forever and a max_deliver-exhausted message would re-run the
# non-idempotent handler. This mirrors the notifications service's
# "herd.reservations.dlq.notifications". This 4-token subject is not bound to the
# HERD_RESERVATIONS source stream (subjects=["herd.reservations.*"]); instead it is
# captured by the dedicated HERD_DLQ stream (subjects=["herd.*.dlq.>"]), created at
# execution startup by _ensure_dlq_stream, which retains DLQ'd messages for
# inspection and replay (see docs/OPERATIONS.md). The _publish_to_dlq publish stays
# best-effort and swallows errors so a DLQ outage cannot wedge the consumer.
NATS_DLQ_SUBJECT = "herd.reservations.dlq.execution"

# The stream and durable this service's one consumer reads; the startup warnings
# name them (issue #1418).
EXECUTION_STREAM = "HERD_RESERVATIONS"
EXECUTION_DURABLE = "execution-consumer"

# Event name for the connection-driven L1 reconcile (ADR 0007, issue #345 P3b).
WIRING_CHANGED_EVENT = "reservation.wiring_changed"
# Per-connection in-line retry for a transient driver failure while applying one
# cross-connect (ADR 0007 Decision 6 item 1). Mirrors run_driver_action's discipline
# (herd_common.retry.retry_with_backoff): a bounded number of attempts with
# exponential backoff, then the connection is parked FAILED and the pass continues.
# A per-connection DRIVER failure never NAKs the message (Decision 7); only an
# UPSTREAM cabling/inventory failure does. Delays are small so a failing connection
# does not blow the integration suite's per-test timeout budget.
WIRING_DRIVER_ATTEMPTS = 3
WIRING_DRIVER_INITIAL_DELAY = 0.2
WIRING_DRIVER_BACKOFF_FACTOR = 2.0
WIRING_DRIVER_MAX_DELAY = 2.0
# Reason pinned on a FAILED row when a recorded hop no longer resolves to a live
# switch/port (ADR 0007 Decision 5): execution applies recorded hops verbatim and
# never re-routes, so a graph change between save and apply strands the connection.
WIRING_UNRESOLVABLE_REASON = "recorded hop unresolvable"
# Reason pinned when a set of recorded hops does not form a simple chain (a switch
# touched by more than two hops in one apply, or a cycle). The switch cross-connect
# pairing is then not recoverable from the flattened wire delta (the pairing lived in
# the canvas edge, which the delta discards), so the reconcile refuses to guess and
# fails those hops rather than risk a physical mis-cross-connect (ADR 0007 review).
WIRING_NOT_SIMPLE_CHAIN_REASON = "hop set is not a simple chain"
# Reason pinned when a FAILED build row's wiring is no longer in cabling's intended set
# (issue #491): a fork re-save removed the connection while the build was parked FAILED,
# so reattempting the build would wire hardware for intent that no longer exists. The row
# is re-parked FAILED intended RELEASED (attempts reset, the #479 rationale: the release
# direction has not failed yet) and the release-direction channels settle whatever the
# failed build may have half-applied. Deliberately OUTSIDE wiring_retry_service's
# _NON_RETRYABLE_PREFIXES so the auto channel sweeps it in the release direction.
WIRING_STALE_BUILD_REASON = "build intent gone; pending release"

# The reason an L3 switch records when its routes cannot be judged against a config:
# it has no config version, no usable interface, or inventory refused its stored latest
# version (StoredConfigRefused, issue #1842).
L3_SWITCH_UNCONFIGURED_REASON = "l3_switch_unconfigured"

# The canonical non-retryable prefix set (ADR 0007 Decision 5). Single-sourced here
# (issue #491 review): the three stale-build reconcile exclusions below and
# wiring_retry_service._NON_RETRYABLE_PREFIXES must never drift apart, or the most
# safety-critical exclusion in the reconcile misclassifies asymmetrically. The retry
# tick's three due selects build their SQL reason test from this tuple too
# (wiring_due.retryable_reason, issue #1190), so a prefix added here is excluded by the
# selects with no second list to edit.
NON_RETRYABLE_REASON_PREFIXES = (WIRING_UNRESOLVABLE_REASON, WIRING_NOT_SIMPLE_CHAIN_REASON)

# The three pinned reasons a switch-level failure records on a row while the switch
# itself was read (issue #1199): its driver package is broken (`_wiring_load_failure`,
# issue #1002), its template is missing (`wiring_template_missing_reason`), or inventory
# answered it with part of its field_data withheld (`wiring_field_data_withheld_reason`,
# issue #1842). None says the switch or the hop is gone, so a release row pinned by one
# of them may still describe a connection on the device; the admin re-drive
# (`wiring_retry_service.redrive_pinned_releases`) drives exactly those rows.
WIRING_PACKAGE_UNLOADABLE_PREFIX = f"{WIRING_UNRESOLVABLE_REASON}: driver load failed: "

# The switch label each layer's reasons use: "switch" (L1), "L2 switch", "L3 switch".
WIRING_SWITCH_LABELS = {"l1": "switch", "l2": "L2 switch", "l3": "L3 switch"}


def wiring_template_missing_reason(layer: str, switch_id) -> str:
    """The pinned reason a row records when its switch was read but the switch's
    template was not found (inventory answered 404), for `layer` "l1", "l2", or "l3".
    The one builder of that text, so the re-drive's match (issue #1199) cannot drift
    from what the applies write."""
    return (
        f"{WIRING_UNRESOLVABLE_REASON}: template for {WIRING_SWITCH_LABELS[layer]} "
        f"{switch_id} not found"
    )


def wiring_field_data_withheld_reason(layer: str, switch_id) -> str:
    """The pinned reason a row records when its switch was read but inventory answered
    it with part of its stored field_data withheld (INV-DEV-19, issue #1842), for
    `layer` "l1", "l2", or "l3". The one builder of that text, so the re-drive's match
    (issue #1199) cannot drift from what the applies write."""
    return (
        f"{WIRING_UNRESOLVABLE_REASON}: field_data of {WIRING_SWITCH_LABELS[layer]} "
        f"{switch_id} withheld by inventory"
    )


def wiring_protected_port_reason(layer: str, switch_id, ports) -> str:
    """The pinned reason a build row records when its port is protected (BB-PROT-3): it
    is an end of a shared connection, so HERD never connects it or adds it to a VLAN.
    Starts with WIRING_UNRESOLVABLE_REASON, so no retry channel drives the row
    (WIRE-RETRY-4); a fork save or heal that still wants the port is refused again."""
    return (
        f"{WIRING_UNRESOLVABLE_REASON}: port {', '.join(ports)} of "
        f"{WIRING_SWITCH_LABELS[layer]} {switch_id} is protected"
    )


def wiring_uncleared_port_action_reason(action: str) -> str:
    """The pinned reason `_run_driver_with_retry` answers for a port action that holds
    no clearance for the ports it names (BB-PROT-3): no driver child is started."""
    return f"{WIRING_UNRESOLVABLE_REASON}: {action} not cleared by the protected-port check"


def _wiring_port_decision(
    layer: str,
    action: str,
    switch_id,
    ports: tuple,
    protected: "ProtectedPorts | None",
) -> "PortClearance | str":
    """The protected-port decision (`clear_port_operation`) for one build a wiring apply
    plans: the clearance, or the pinned reason its row records when the build names a
    protected port. Any other refusal means the protected set was not read for the
    switch, so the pass is deferred (ProtectedPortsUnavailable), never guessed."""
    decision = clear_port_operation(
        action, switch_id, ports, protected=protected, ledger_undo=False, fold_names=False
    )
    if isinstance(decision, PortClearance):
        return decision
    if decision.cause == REFUSED_PROTECTED:
        return wiring_protected_port_reason(layer, switch_id, decision.ports)
    raise ProtectedPortsUnavailable(
        f"protected ports of {WIRING_SWITCH_LABELS[layer]} {switch_id}: {decision.cause}"
    )


async def _refusal_leaves_row(db, model, res_uuid: uuid.UUID, switch_id, **key) -> bool:
    """True when a protected-port refusal must write nothing on its key (BB-PROT-4).

    The key is this reservation's live (non-RELEASED) rows of `model` on `switch_id` with
    the given port column values. The refusal leaves them as they are unless every one is
    a FAILED intended-ACTIVE row with a pinned non-retryable reason, a build that never
    reached a driver. Any other live row still has to be undone or settled by its own
    channel: an ACTIVE row and a FAILED intended-ACTIVE row with a retryable reason (a
    driver call that may have landed) by the teardown, and a row intended RELEASED by the
    release-direction retry channels or the admin re-drive. Overwriting one with the
    non-retryable protected reason would take it out of every one of those."""
    rows = (
        (
            await db.execute(
                select(model).where(
                    model.reservation_id == res_uuid,
                    model.switch_device_id == uuid.UUID(str(switch_id)),
                    model.status != "RELEASED",
                    *(getattr(model, column) == value for column, value in key.items()),
                )
            )
        )
        .scalars()
        .all()
    )
    return any(
        row.status != "FAILED"
        or row.intended != "ACTIVE"
        or not (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES)
        for row in rows
    )


def _log_refusal_left_row(layer: str, switch_id, res_uuid) -> None:
    """One INFO line when a protected-port refusal left a live row as it was."""
    logger.info(
        "Protected-port refusal on %s %s for reservation %s left its live row as it was; "
        "that row is still undone by its own channel",
        WIRING_SWITCH_LABELS[layer],
        switch_id,
        res_uuid,
        extra={
            "action": "wiring_protected_refusal_left_row",
            "switch_device_id": str(switch_id),
            "reservation_id": str(res_uuid),
        },
    )


def _wiring_undo_clearance(action: str, switch_id, ports: tuple) -> PortClearance | None:
    """The clearance of a removal the caller has just found a wiring-ledger row for
    (BB-PROT-4): `disconnect_ports` or `remove_from_vlan` undoing HERD's own change.
    None only for a switch id that is not a UUID, which `_run_driver_with_retry` then
    refuses."""
    decision = clear_port_operation(
        action, switch_id, ports, protected=None, ledger_undo=True, fold_names=False
    )
    return decision if isinstance(decision, PortClearance) else None


def wiring_switch_read_failure(
    layer: str, switch_id, switch_data: dict | None, template_data: dict | None
) -> str | None:
    """The pinned reason every row of a switch records when the switch cannot be
    driven as read, or None when it can: the switch not found (inventory answered
    404, WIRE-ORDER-11), the switch answered with part of its field_data withheld
    (`execution_service.device_field_data_withheld`, issue #1842: a driver given that
    context would run with fields missing, and only an admin replacing the field_data
    changes it), or its template not found. Each reason starts with
    WIRING_UNRESOLVABLE_REASON, so no retry channel drives the row (WIRE-RETRY-4), and
    it is recorded with no attempt counted, before any context is built or driver
    loaded. The one judge of a switch read for the L1, L2, and L3 applies and the L2
    VLAN definition op (WIRE-DRIVER-9)."""
    if switch_data is None:
        return f"{WIRING_UNRESOLVABLE_REASON}: {WIRING_SWITCH_LABELS[layer]} {switch_id} not found"
    if device_field_data_withheld(switch_data):
        return wiring_field_data_withheld_reason(layer, switch_id)
    if template_data is None:
        return wiring_template_missing_reason(layer, switch_id)
    return None


def _wiring_load_failure(exc: BaseException, switch_id: str) -> tuple[str, int]:
    """The (last_error, attempts) a wiring row records when ``load_driver`` raised.

    Issue #1002: classified by exception type through driver_loader's one
    classifier. A broken package (``DriverPackageError``) can never load, so the
    row carries the pinned non-retryable prefix and 0 attempts, and its recovery
    is a driver fix plus a fork re-save. Any other failure (a download failure
    while inventory or package storage is unreachable) is transient: the row
    carries the plain sanitized text, outside NON_RETRYABLE_REASON_PREFIXES, so
    both retry channels drive it again in its own direction, and it counts one
    attempt so a lasting outage still reaches the auto-retry attempts cap. The
    text is ``driver load failed: <ClassName>`` either way (issue #887); the full
    exception text goes only into the log message.
    """
    from app.services.driver_loader import driver_load_failure_text, is_permanent_load_failure

    text = driver_load_failure_text(exc)
    permanent = is_permanent_load_failure(exc)
    logger.error(
        "Wiring driver load failed for switch %s (%s): %s",
        switch_id,
        "permanent" if permanent else "transient, retryable",
        exc,
    )
    if permanent:
        return f"{WIRING_UNRESOLVABLE_REASON}: {text}", 0
    return text, 1


async def _run_sandbox(*args, **kwargs):
    """Run the synchronous driver sandbox off the event loop (issue #317).

    execute_driver_method blocks on its driver child for up to
    recipe_timeout_seconds. Running it inline on the consumer's event-loop task
    stalls the loop, starving the outbox relay, the health scheduler, and the
    per-message ack heartbeat, and serializes every replica's provisioning on one
    thread. This mirrors execution_service.run_driver_action's to_thread wrap
    (added for the health path in #306); the consumer manages its own execution
    runs, so it calls the sandbox directly rather than through run_driver_action.
    Imported lazily to match the module's existing driver_sandbox import style.
    """
    from app.services.driver_sandbox import execute_driver_method

    return await asyncio.to_thread(execute_driver_method, *args, **kwargs)


async def _prepare_driver_dependencies(driver_path: str) -> str:
    """Run `driver_sandbox.prepare_driver_dependencies` off the event loop, once per
    wiring driver action (issue #1495, `_run_driver_with_retry`).

    It may wait on a `pip install` child for up to DRIVER_PIP_INSTALL_TIMEOUT_SECONDS,
    so it runs on a worker thread like `_run_sandbox`. It never raises; its answer
    (installed, failed, not needed, disabled) is returned for the caller and the tests.
    """
    from app.services.driver_sandbox import prepare_driver_dependencies

    return await asyncio.to_thread(prepare_driver_dependencies, driver_path)


# --- Reservation-event corroboration gate ------------------------------------
#
# NATS carries no authentication (hardening tracked separately), and both it and
# Postgres used to be published on every host interface. Anyone who could open a
# TCP connection to the broker could therefore publish a `herd.reservations.*`
# message and drive this consumer's handlers directly: a forged
# reservation.cancelled froze wiring and tore down a live reservation's ledgers
# and dynamic instances, a forged reservation.updated destroyed dynamic instances
# for made-up removed_device_ids, and a forged reservation.created or
# reservation.wiring_changed acted on a made-up device/wiring claim. The gate
# below closes that: before any handler mutates hardware, a ledger row, or a
# dynamic instance, the event's claim about the reservation is corroborated
# against reservations' own record of the row (GET /internal/{id}, the same
# X-Internal-Token call every other cross-service check in this file uses).
#
# Each entry maps an event name to a predicate over the reservation's reported
# ReservationStatus (a plain str, e.g. "ACTIVE") and the event payload. A
# predicate returning False means the event is NOT corroborated: the caller
# acks the message without running the handler, rather than acting on an
# unverifiable claim. An event with no entry here (anything unrecognized) is not
# subject to this gate. reservation.provision_requested joined the table with
# issue #937: reservations stages it only while the row is PENDING_PROVISION, but
# a delivery that arrives after the reservation ended (a NAK-backoff redelivery
# behind a cancel, or the timeout backstop's FAILED) must not create an instance
# for a terminal reservation. The #896 DESTROYED refusal used to catch that, but
# a teardown whose keyed destroy fails now leaves the ledger row CREATING.
def _terminal_event_corroborated(status: str, event_data: dict) -> bool:
    """Any terminal status corroborates a terminal event, not only the matching one.

    A forged (or merely late-arriving) reservation.cancelled for a row
    reservations now reports COMPLETED or FAILED still names a reservation that
    has genuinely ended: refusing it on a name mismatch would only teach an
    attacker to guess the exact terminal event name, and would also refuse a
    legitimate stale-in-flight event for no security benefit. The one thing
    that must never corroborate is a NON-terminal status: that is exactly the
    forged-event case (an ACTIVE row that never ended).
    """
    return status in ("COMPLETED", "CANCELLED", "FAILED")


def _created_event_corroborated(status: str, event_data: dict) -> bool:
    """reservation.created is staged atomically with ACTIVE for a physical-only
    reservation and with PENDING_PROVISION for a dynamic-carrying one (see the
    reservation state machine); either is a legitimate reported status.
    """
    return status in ("PENDING_PROVISION", "ACTIVE")


def _updated_event_corroborated(status: str, event_data: dict) -> bool:
    """reservation.updated is staged by the device-set PATCH
    (reservation_service.update_reservation_devices, the `enqueue_event(...,
    "herd.reservations.updated", ...)` call around line 2238) at FUNCTION
    level, not inside the `if removed_ids and reservation.status ==
    ReservationStatus.ACTIVE:` prune-marker branch a few lines above it. That
    branch only decides whether to record a pending-prune marker; the event
    itself is staged regardless, and `update_reservation` accepts either
    ACTIVE or PENDING (its own status guard: "Cannot update a {status}
    reservation" otherwise). So a metadata-only or device-set edit on a
    PENDING (or, defensively, PENDING_PROVISION) booking legitimately emits
    this event too; only a terminal status (the reservation has already
    ended) fails to corroborate it.
    """
    return status not in ("COMPLETED", "CANCELLED", "FAILED")


def _provision_requested_event_corroborated(status: str, event_data: dict) -> bool:
    """reservation.provision_requested is staged only by a compare-and-swap that
    holds the row in PENDING_PROVISION (the immediate-booking path and the
    scheduler's claim path, issue #899), and the row leaves PENDING_PROVISION only
    for ACTIVE (after every instance exists, so there is nothing left to create)
    or a terminal status (so creating would leak an instance nothing tears down).
    """
    return status == "PENDING_PROVISION"


def _wiring_changed_event_corroborated(status: str, event_data: dict) -> bool:
    """reservation.wiring_changed is staged only for an ACTIVE reservation:
    every stage_wiring_changed call site (activation's initial-fork staging,
    the fork-save route, the provision-result callback, and the expiration
    sweep's wiring-heal reconciler, which iterates only its own `active_ids`)
    gates on `reservation.status == ReservationStatus.ACTIVE` before staging,
    because cabling only has a fork to read wiring intent from once a
    reservation is ACTIVE.
    """
    return status == "ACTIVE"


# ReservationInternalStatus deliberately carries no device list ("No PII; no
# device list" in its own docstring), so a payload's device_ids or
# removed_device_ids claim cannot be cross-checked against reservations' record
# here; extending that schema to add one would change the contract snapshot and
# is left as a follow-up. Status is the only corroborable field today.
_EVENT_CORROBORATION_RULES: dict[str, Callable[[str, dict], bool]] = {
    "reservation.cancelled": _terminal_event_corroborated,
    "reservation.completed": _terminal_event_corroborated,
    "reservation.failed": _terminal_event_corroborated,
    "reservation.created": _created_event_corroborated,
    "reservation.updated": _updated_event_corroborated,
    "reservation.provision_requested": _provision_requested_event_corroborated,
    WIRING_CHANGED_EVENT: _wiring_changed_event_corroborated,
}


class ReservationEventVerification(NamedTuple):
    verified: bool
    reported_status: str | None
    reason: str


async def _verify_reservation_event(
    event_data: dict, client
) -> ReservationEventVerification | None:
    """Corroborate one event's claim against reservations' own record of the row.

    Returns None when the event carries no entry in `_EVENT_CORROBORATION_RULES`
    (not subject to this gate; proceed as before). Otherwise returns a
    ReservationEventVerification: `verified=True` means the reported status
    corroborates the event and the caller should proceed; `verified=False`
    means it does not (a 200 whose status does not corroborate the event, or a
    404, "reservation not found") and the caller must ack without running the
    handler. Raises TransientUpstreamError on a 5xx or transport error (via
    `get_internal`) and, since issue #1215, on every other non-200 that is not
    a 404 (via `internal_record_found`): a 401 or 403 during an
    INTERNAL_API_TOKEN rotation, or a 422 for a malformed id, is no answer
    about the reservation, and neither is a 200 whose body is not a JSON object
    with a string `status` (issue #2032), so the message NAKs and retries (and is
    dead-lettered after the backoff schedule if the answer persists) instead
    of being acked and dropped unrun. Fail closed either way: an unanswered
    check never corroborates and never runs the handler.
    """
    event_type = event_data.get("event", "")
    rule = _EVENT_CORROBORATION_RULES.get(event_type)
    if rule is None:
        return None
    reservation_id = event_data.get("reservation_id")
    if not reservation_id:
        # Every handler already guards a missing reservation_id itself (issue
        # #455); let that existing, already-tested guard handle it rather than
        # duplicating it here with nothing to verify against.
        return None
    url = f"{settings.reservations_service_url}/internal/{reservation_id}"
    resp = await get_internal(
        client,
        url,
        what="verify reservation event",
        headers={"X-Internal-Token": settings.internal_api_token},
        timeout=10.0,
    )
    if not internal_record_found(resp, what="verify reservation event"):
        return ReservationEventVerification(False, None, "reservation not found")
    try:
        reported_status = read_json_body(resp, expect=dict).get("status")
        if not isinstance(reported_status, str):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        raise TransientUpstreamError(
            f"verify reservation event: upstream answered with a malformed body ({exc.reason})"
        ) from None
    if rule(reported_status, event_data):
        return ReservationEventVerification(True, reported_status, "")
    return ReservationEventVerification(False, reported_status, "status does not corroborate event")


def _route_run_identity(destination, next_hop, interface, virtual_router=None) -> tuple[str, str]:
    """Identity of one route as its execution run records it in port_a and port_b.

    ExecutionRun exposes two free-form columns (port_a/port_b), but a route is
    uniquely identified by FOUR fields: (destination, next_hop, interface,
    virtual_router). Two routes to the same prefix out the same interface via
    different next hops are distinct ECMP paths; since ADR 0014 addendum X-G
    (issue #755) the same is true of two routes differing only by VRF, which are
    distinct rows in cabling's fork_l3_routes (the four-field `route_identity_key`,
    X-E) and land in different kernel routing tables on the device. So destination
    goes in port_a, and interface, next hop, and virtual router are packed into
    port_b, so each route's run names all four fields.

    next_hop may be None (an interface route) and virtual_router may be None (a
    default-table route); both render as empty. Widening port_b changed the string
    a default-table route's run carries ("eth0|10.0.0.2" became "eth0|10.0.0.2|").
    The packing was made for a redelivery guard keyed on these columns (issue
    #133), but the consumer runs no such guard (`docs/specs/dynamic-resources.md`,
    section 13), so no code compares the identity.
    """
    return destination, f"{interface}|{next_hop or ''}|{virtual_router or ''}"


# --- Dynamic resources (ADR 0004, issue #32) --------------------------------
#
# A recipe is an ordinary driver package with connection_type "Hypervisor". The
# create flow handles the new reservation.provision_requested event: for each
# requested instance it loads the recipe, runs login/create_instance/logout in
# the sandbox, materializes the result as an inventory device, and records the
# outcome in the dynamic_instances ledger. Teardown drives from that ledger on
# the lifecycle events, the peer of the L2/L3 applied-state teardown. This whole
# path is inert until phase 3 publishes provision_requested; unknown events keep
# flowing exactly as before.

# Lifecycle events that tear down dynamic instances of the whole reservation.
# reservation.updated is handled separately (only removed devices), so it is not
# in this set.
DYNAMIC_TEARDOWN_EVENTS = {
    "reservation.completed",
    "reservation.cancelled",
    "reservation.failed",
}


def _build_recipe_context(
    template: dict,
    hypervisor: dict,
    secret_data: dict,
    request_id: str,
    reservation_id: str,
    user_id: str,
) -> tuple[dict, set[str]]:
    """Build the sandbox context for a Hypervisor recipe and its secret keys.

    Template field defaults arrive as the usual HERD_<field> keys (there is no
    device row yet, so defaults stand in for field_data). The recipe also gets
    the hypervisor endpoint/type and the request/reservation/user ids.
    HERD_request_id is deterministic per requested instance, so a recipe MUST
    name its hypervisor-side resources from it: the redelivery idempotency story
    relies on a retried create naming the same instance rather than leaking a
    duplicate. Every secret value is merged under HERD_secret_<key>, and all such
    keys are returned so the caller can list them in password_keys; they then
    travel only in the context temp file, never the child environment. The
    metadata and the secret entries are built as two dicts, and the returned
    context lists only the metadata's keys as `written`, so a secret entry is
    never among them (issue #1785).
    """
    from app.services.driver_sandbox import DriverContext

    context: dict = {}
    sections = template.get("sections")
    # A section or a field of another shape is skipped, and the good ones are kept.
    for section in sections if isinstance(sections, list) else []:
        fields = section.get("fields") if isinstance(section, dict) else None
        for field in fields if isinstance(fields, list) else []:
            key = field.get("key") if isinstance(field, dict) else None
            if key is None:
                continue
            context[f"HERD_{key}"] = field.get("default")

    metadata = {
        "HERD_hypervisor_endpoint": hypervisor.get("endpoint"),
        "HERD_hypervisor_type": hypervisor.get("hypervisor_type"),
        "HERD_request_id": str(request_id),
        "HERD_reservation_id": str(reservation_id),
        "HERD_user_id": str(user_id),
    }
    secrets = {f"HERD_secret_{key}": value for key, value in (secret_data or {}).items()}
    context.update(metadata)
    context.update(secrets)
    return DriverContext(context, written=metadata), set(secrets)


async def _run_recipe_step(
    db,
    device_id: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    action: str,
    user_id: uuid.UUID,
    redacted: dict,
    reservation_id: uuid.UUID,
    driver_path: str,
    context: dict,
    password_keys: set[str],
    *,
    dedupe_key: str | None = None,
    method_kwargs: dict | None = None,
) -> dict:
    """Run one recipe method in the sandbox, recording an ExecutionRun row.

    The same login/op/logout ExecutionRun bookkeeping the L1/L2/L3 flows do, so
    recipe actions are auditable alongside physical provisioning. There is no
    device yet for a create, so device_id is the hypervisor id: the recipe acts
    on the hypervisor, and create and teardown runs group under it. Recipe steps
    get the long recipe timeout, not the 30s driver default. The run's user is the
    `user_id` given (the event's, the reservation owner) and its initiator is
    `dynamic_instance` (CFG-RUN-10), so it does not read as a run that user started.

    The row's status follows the physical runs' rule (``driver_result_failed``,
    as in run_driver_action): a call that completed but returned a present,
    falsy ``success`` is FAILED, with the recipe's own error text, so a login
    that answered ``{"success": false}`` no longer reads as SUCCESS (issue
    #1027). Whether a step counts as done is still the caller's decision
    (``recipe_session_succeeded`` for login, ``recipe_reported_success`` for
    the instance methods).

    A sandbox call that raises ends the run FAILED with `driver raised <ClassName>`
    (`driver_sandbox.driver_raised_text`) and its start and end times, the message
    going to the log only, and the exception is then raised to the caller as before,
    so the event's NAK, dead-letter, and provision-result handling are unchanged. A run
    whose result cannot be stored is logged (`store_run_result`) and changes neither the
    answer nor the exception the caller gets.
    """
    from datetime import datetime, timezone

    from app.services.driver_sandbox import driver_raised_text
    from app.services.execution_service import create_execution_run, store_run_result

    run = await create_execution_run(
        db,
        device_id,
        driver_id,
        driver_sha256,
        action,
        user_id,
        redacted,
        reservation_id,
        method_kwargs=method_kwargs,
        dedupe_key=dedupe_key,
        initiator=RunInitiator.DYNAMIC_INSTANCE,
    )
    started = datetime.now(timezone.utc)
    try:
        result = await _run_sandbox(
            driver_path,
            action,
            context,
            method_kwargs=method_kwargs,
            password_keys=password_keys,
            timeout=settings.recipe_timeout_seconds,
        )
    except Exception as exc:
        # Class name only on the row (issue #840's rule); the text and the
        # traceback go to this log record alone.
        logger.warning(
            "Recipe step %s raised %s on run %s: %s",
            action,
            type(exc).__name__,
            run.id,
            exc,
            exc_info=exc,
            extra={
                "action": "recipe_step_raised",
                "driver_action": action,
                "run_id": str(run.id),
                "error_class": type(exc).__name__,
            },
        )
        await store_run_result(
            db,
            run,
            "FAILED",
            error=driver_raised_text(type(exc).__name__),
            started_at=started,
            completed_at=datetime.now(timezone.utc),
        )
        raise
    result_failed, result_error = driver_result_failed(result)
    if result["success"]:
        status = "FAILED" if result_failed else "SUCCESS"
        error = result_error if result_failed else result.get("error")
    else:
        status, error = "FAILED", result.get("error")
    await store_run_result(
        db,
        run,
        status,
        output=json.dumps(result["output"], default=str) if result.get("output") else None,
        error=error,
        started_at=started,
        completed_at=datetime.now(timezone.utc),
        duration_ms=result["duration_ms"],
    )
    return result


# The recipe result rules live in one module so the consumer and the package
# validator judge a recipe identically (issue #937); the underscored names are
# the consumer's historical spellings, kept for its callers and tests.
_recipe_reported_success = recipe_reported_success
_created_instance_ref = created_instance_ref
_recipe_session_succeeded = recipe_session_succeeded


async def _create_dynamic_device(
    client, template_id: str, reservation_id: str, field_data: dict, request_id: str | None = None
) -> dict | None:
    """POST /devices/internal to materialize an instance as a device.

    Returns the created device dict (with its id) on 201. Raises
    TransientUpstreamError on a 5xx or transport error so the message NAKs; a
    4xx returns None, which the caller treats as a permanent config error. Any
    exception from building the request (a body that cannot be encoded) raises
    PermanentEventError naming its class, and nothing is sent (issue #1835).

    request_id is the booking's dynamic-request id and makes the create
    idempotent (issue #275): a redelivered provision_requested re-posts the same
    request_id, so inventory returns the already-materialized device row instead
    of creating a second one that the ledger would orphan.
    """
    url = f"{settings.inventory_service_url}/devices/internal"
    body = {
        "template_id": template_id,
        "reservation_id": reservation_id,
        "field_data": field_data,
        "request_id": request_id,
    }
    try:
        request = client.build_request(
            "POST",
            url,
            json=body,
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=30.0,
        )
    except Exception as exc:
        # A body that cannot be encoded (a value no UTF-8 JSON carries, or nesting past
        # the encoder's recursion limit) gives the same answer on every delivery, so it
        # is permanent (issue #1835). `recipe_result.field_data_problem` refuses the
        # values it knows of first; this is the backstop for any other. Class name only:
        # the exception's text can quote the value.
        raise PermanentEventError(
            f"create dynamic device: the request body cannot be encoded ({type(exc).__name__})"
        ) from exc
    try:
        resp = await client.send(request)
    except httpx.HTTPError as exc:
        raise TransientUpstreamError(f"create dynamic device: transport error: {exc}") from exc
    if resp.status_code >= 500:
        raise TransientUpstreamError(f"create dynamic device: upstream {resp.status_code}")
    if resp.status_code == 201:
        try:
            device = read_json_body(resp, expect=dict)
            if not is_uuid_text(device.get("id")):
                raise UpstreamBodyUnusable(WRONG_FIELD)
        except UpstreamBodyUnusable as exc:
            # The device exists: a redelivery sends the same request_id and inventory
            # answers that row, so this is no refusal (DYN-CREATE-22, issue #2032).
            raise TransientUpstreamError(
                f"create dynamic device: upstream answered with a malformed body ({exc.reason})"
            ) from None
        return device
    logger.error(
        "Inventory rejected dynamic device create for template %s: %s",
        template_id,
        resp.status_code,
    )
    return None


async def _delete_dynamic_device(client, device_id: str) -> bool:
    """DELETE /devices/{id}/internal. True on 204 or 404 (already gone).

    Raises TransientUpstreamError on a 5xx or transport error so the teardown
    NAKs. An unexpected 4xx returns False; the caller leaves the ledger row
    live rather than falsely recording the instance as destroyed.
    """
    url = f"{settings.inventory_service_url}/devices/{device_id}/internal"
    try:
        resp = await client.delete(
            url,
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        raise TransientUpstreamError(
            f"delete dynamic device {device_id}: transport error: {exc}"
        ) from exc
    if resp.status_code >= 500:
        raise TransientUpstreamError(
            f"delete dynamic device {device_id}: upstream {resp.status_code}"
        )
    if resp.status_code in (204, 404):
        return True
    logger.warning("Unexpected status %s deleting dynamic device %s", resp.status_code, device_id)
    return False


async def _post_provision_result(
    client, reservation_id: str, *, succeeded: bool, device_ids: list[str], error: str | None
) -> None:
    """POST the provision-result callback to reservations; raise on any failure."""
    url = f"{settings.reservations_service_url}/internal/{reservation_id}/provision-result"
    body = {"succeeded": succeeded, "device_ids": device_ids, "error": error}
    resp = await client.post(
        url,
        json=body,
        headers={"X-Internal-Token": settings.internal_api_token},
        timeout=10.0,
    )
    resp.raise_for_status()


async def _post_provision_result_best_effort(
    reservation_id: str, *, succeeded: bool, device_ids: list[str], error: str | None
) -> None:
    """Post the provision-result callback with retry-then-log (3 attempts).

    Mirrors the fork-hook precedent. If the callback still fails after retries
    it is logged and swallowed: the reservations-side timeout backstop
    (provision_timeout_seconds) transitions a stuck PENDING_PROVISION
    reservation to FAILED, so a lost callback does not strand the reservation.
    """
    async with httpx.AsyncClient() as client:
        try:
            await retry_with_backoff(
                lambda: _post_provision_result(
                    client,
                    reservation_id,
                    succeeded=succeeded,
                    device_ids=device_ids,
                    error=error,
                ),
                attempts=3,
            )
        except Exception:
            logger.error(
                "provision-result callback failed after retries for reservation %s; "
                "relying on the reservations timeout backstop",
                reservation_id,
                exc_info=True,
            )


async def _maybe_post_provision_failure(event_data: dict, reason: str) -> None:
    """Best-effort failure callback for a dead-lettered provision_requested.

    Only fires for reservation.provision_requested. Reservations responds to the
    failure callback by transitioning to FAILED and publishing reservation.failed,
    whose teardown handler owns instance cleanup, so we deliberately do NOT tear
    down already-created instances here (that would race the teardown handler).
    Any error is swallowed; the timeout backstop covers a lost callback.
    """
    if event_data.get("event") != "reservation.provision_requested":
        return
    reservation_id = event_data.get("reservation_id")
    if not reservation_id:
        return
    async with httpx.AsyncClient() as client:
        try:
            await _post_provision_result(
                client, reservation_id, succeeded=False, device_ids=[], error=reason
            )
        except Exception:
            logger.error(
                "Best-effort provision-failure callback failed for reservation %s",
                reservation_id,
                exc_info=True,
            )


async def _fetch_recipe_deps(
    template_id: str, hypervisor_id: str | None, ctx: UpstreamReader
) -> tuple[dict | None, dict | None, dict | None]:
    """Fetch (template, hypervisor, secret_data) for a recipe run.

    Any of the three being None means a missing config resource (the template
    read answers None only on a 404 since issue #1203; the hypervisor and secret
    reads keep the non-200-below-500 idiom, minus a 401 or 403 since issue
    #1216); the caller decides whether that is a permanent create-flow error or
    a teardown that should leave the row ACTIVE. A 5xx or transport error, any
    non-404 non-200 on the template read, and a 401 or 403 on any of the three
    has already raised TransientUpstreamError inside the fetch helpers. Each read is
    a new request through the reader's read_* methods, never its caches.
    """
    template = await ctx.read_template(template_id)
    if template is None:
        return None, None, None
    if hypervisor_id is None:
        hypervisor_id = template.get("hypervisor_id")
    if not hypervisor_id:
        return template, None, None
    hypervisor = await ctx.read_hypervisor(hypervisor_id)
    if hypervisor is None:
        return template, None, None
    secret = await ctx.read_secret_value(hypervisor.get("secret_id"))
    return template, hypervisor, secret


async def _require_recipe_deps(
    template_id: str, hypervisor_id: str | None, request_id, ctx: UpstreamReader
) -> tuple[dict, dict, dict]:
    """The create path's `_fetch_recipe_deps`: a missing resource is permanent.

    `hypervisor_id` is the ledger row's when the request has one, read by that id
    whatever the template names now (issue #1976), or None for the template's
    current hypervisor. A missing template, hypervisor, or secret raises
    PermanentEventError (DYN-CREATE-8, DYN-CREATE-9).
    """
    template, hypervisor, secret = await _fetch_recipe_deps(template_id, hypervisor_id, ctx)
    if template is None:
        raise PermanentEventError(f"template {template_id} not found for request {request_id}")
    if hypervisor is None:
        if hypervisor_id is None:
            raise PermanentEventError(
                f"hypervisor for template {template_id} not found for request {request_id}"
            )
        raise PermanentEventError(
            f"hypervisor {hypervisor_id} of the ledger row not found for request {request_id}"
        )
    if secret is None:
        raise PermanentEventError(f"hypervisor secret not found for request {request_id}")
    return template, hypervisor, secret


def _same_id(left, right) -> bool:
    """Whether two ids as inventory answers them (a UUID string or null) are the same."""
    if left is None or right is None:
        return left is None and right is None
    try:
        return uuid.UUID(str(left)) == uuid.UUID(str(right))
    except ValueError:
        return False


async def _hold_recipe(
    template: dict,
    template_id: str,
    hypervisor_id: str,
    request_id,
    ctx: UpstreamReader,
    get_db_session,
) -> None:
    """The create's hold read: after its ledger row is committed and before any recipe
    step, read the template and the row's hypervisor again with inventory holding both
    rows `FOR SHARE` (DYN-HOLD-3, issues #2004 and #2005).

    Inventory changes a dynamic template's driver or hypervisor, deletes a template, or
    deletes a hypervisor only after asking execution how many live rows name it, while
    it holds that template's or that hypervisor's row `FOR UPDATE` until the write
    commits (DYN-HOLD-2). This read takes the same rows `FOR SHARE` after the row is
    committed, so either the read comes first and the write's ask counts the row (the
    write is refused), or the read waits for the write to commit and sees it. So:

    - the template gone, or the row's hypervisor gone: no create of this row passed
      this read before the delete (the delete's ask would have seen the row), so no
      recipe step ever ran for it. The row is retired (`retire_unstarted`) and the
      missing-resource `PermanentEventError` of DYN-CREATE-8 or DYN-CREATE-9 is raised;
    - the template's `driver_id` or `hypervisor_id` differing from the template this
      delivery read first: the change committed after that read, and everything this
      delivery read from it (the driver, the sections) is stale. It raises
      `TransientUpstreamError`, so the event is nacked before any recipe step and the
      next delivery reads the template again, with the row in place;
    - the same values: the create goes on, and from here until the row is retired the
      template keeps its driver and its hypervisor and neither it nor the row's
      hypervisor can be deleted, since every such write now counts the row.

    The template is gone only when the hold route itself answers so (a 200 with
    `template_found` false). A transport error, a 5xx, any other status, a 404 included
    (an inventory without the route, during a split upgrade), or a body without the four
    fields raises `TransientUpstreamError` too (`_recipe_hold_or_none`), so the event is
    nacked with nothing run and the row left as it is.
    """
    from app.services.dynamic_instance_service import retire_unstarted

    hold = await ctx.read_recipe_hold(template_id, hypervisor_id)
    gone = None
    if hold is None:
        gone = PermanentEventError(f"template {template_id} not found for request {request_id}")
    elif hold["hypervisor_found"] is not True:
        gone = PermanentEventError(
            f"hypervisor {hypervisor_id} of the ledger row not found for request {request_id}"
        )
    if gone is not None:
        async with get_db_session() as db:
            retired = await retire_unstarted(db, request_id)
        logger.warning(
            "The %s of request %s was deleted before any recipe step; %s",
            "template" if hold is None else "hypervisor",
            request_id,
            "its ledger row is retired" if retired else "its ledger row is left as it is",
            extra={
                "action": "dynamic_instance_recipe_gone_before_create",
                "request_id": str(request_id),
                "template_id": str(template_id),
                "hypervisor_id": str(hypervisor_id),
                "retired": retired,
            },
        )
        raise gone
    if not (
        _same_id(hold["driver_id"], template.get("driver_id"))
        and _same_id(hold["hypervisor_id"], template.get("hypervisor_id"))
    ):
        logger.warning(
            "The template of request %s changed its driver or hypervisor after the create "
            "read it; nacked before any recipe step",
            request_id,
            extra={
                "action": "dynamic_instance_template_changed_before_create",
                "request_id": str(request_id),
                "template_id": str(template_id),
            },
        )
        raise TransientUpstreamError(
            f"template {template_id} changed after request {request_id} read it"
        )


async def _destroy_orphaned_instance(
    db,
    hypervisor_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    user_uuid: uuid.UUID,
    redacted: dict,
    res_uuid: uuid.UUID,
    driver_path: str,
    context: dict,
    password_keys: set[str],
    request_id,
    instance_ref: str | None,
) -> None:
    """Compensating destroy for an instance the ledger no longer tracks (issue #896).

    Called when a create lost its ledger CAS because teardown retired the row to
    DESTROYED while create_instance was in flight. The instance exists on the
    hypervisor but no teardown candidate will ever point at it, so destroy it
    here. With no instance_ref the destroy is KEYED (issue #937): it runs with
    instance_ref=None and the recipe finds the instance by the name it derived
    from HERD_request_id, which is in the context. A failed destroy is logged
    with its own fixed action and not raised: a redelivery would only hit the
    DESTROYED refusal, so a NAK would loop without helping.
    """
    instance_ref = instance_ref or None
    login = await _run_recipe_step(
        db,
        hypervisor_uuid,
        driver_id,
        driver_sha256,
        "login",
        user_uuid,
        redacted,
        res_uuid,
        driver_path,
        context,
        password_keys,
    )
    destroy = None
    if _recipe_session_succeeded(login):
        destroy = await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "destroy_instance",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
            method_kwargs={"instance_ref": instance_ref},
        )
        await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "logout",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
        )
    target = instance_ref or "(keyed by request id)"
    if destroy is not None and _recipe_reported_success(destroy):
        logger.warning(
            "Destroyed instance %s created for request %s after teardown won the ledger row",
            target,
            request_id,
            extra={"action": "dynamic_instance_compensated"},
        )
    else:
        logger.error(
            "Compensating destroy of instance %s for request %s did not succeed; "
            "the instance may still exist",
            target,
            request_id,
            extra={"action": "dynamic_instance_compensation_failed"},
        )


def _refuse_resurrection(request_id) -> None:
    logger.warning(
        "Refusing provision for request %s: its ledger row is DESTROYED",
        request_id,
        extra={"action": "dynamic_instance_resurrection_refused"},
    )


def _refuse_disabled_hypervisor(request_id, reservation_id, hypervisor_id) -> None:
    logger.warning(
        "Refusing provision for request %s: hypervisor %s is disabled",
        request_id,
        hypervisor_id,
        extra={
            "action": "dynamic_instance_hypervisor_disabled",
            "request_id": str(request_id),
            "reservation_id": str(reservation_id),
            "hypervisor_id": str(hypervisor_id),
        },
    )


def _log_lost_to_teardown(request_id) -> None:
    logger.warning(
        "Create for request %s lost its ledger row to teardown; ran the compensation",
        request_id,
        extra={"action": "dynamic_instance_create_lost_to_teardown"},
    )


async def _delete_compensated_device(client, device_id: str, request_id, reservation_id) -> None:
    """Delete the device a create materialized after teardown won its row (issue #1028).

    Never raises. A redelivery of the provision_requested event is refused by
    the corroboration gate (the reservation is terminal), so a NAK would not
    retry this delete; instead a delete that fails (a 5xx, a transport error,
    or a 4xx other than 404) logs ``dynamic_instance_compensation_device_left``
    naming the device, which no ledger row tracks any more and an operator must
    delete through inventory.
    """
    try:
        deleted = await _delete_dynamic_device(client, device_id)
    except TransientUpstreamError:
        deleted = False
    if deleted:
        return
    logger.error(
        "Could not delete device %s created for request %s after teardown won the "
        "ledger row; the device is left in inventory with no ledger row",
        device_id,
        request_id,
        extra={
            "action": "dynamic_instance_compensation_device_left",
            "request_id": str(request_id),
            "reservation_id": str(reservation_id),
            "device_id": str(device_id),
        },
    )


async def _provision_one_instance(
    req: dict,
    reservation_id: str,
    user_id: str,
    get_db_session,
    dedupe_key: str | None,
    ctx: UpstreamReader,
) -> str | None:
    """Create one dynamic instance and return its materialized device id.

    Idempotent on the ledger: a redelivery that finds the row already ACTIVE with
    a device skips the whole create. The ledger only moves forward (issue #896):
    a DESTROYED row is REFUSED (returns None, nothing created, log action
    ``dynamic_instance_resurrection_refused``), and if teardown retires the row
    while create_instance is in flight the ledger CAS loses, the instance just
    created is destroyed again and any device removed (returns None, log action
    ``dynamic_instance_create_lost_to_teardown``). A missing template/hypervisor/secret (404),
    or a structurally broken recipe package that can never load, is a
    PermanentEventError (retry cannot heal), and so is a create that reports
    success with no usable instance_ref (a recipe defect, issue #937); a
    driver-result failure or sandbox error raises so the message NAKs with the
    row left CREATING for an idempotent retry. A failed create whose row teardown
    retired meanwhile is compensated with a keyed destroy and returns None.
    After its CREATING row is committed the request re-checks that the
    reservation is still PENDING_PROVISION and returns None without any recipe
    call when it is not (issue #1028, a teardown that listed rows before this
    one existed). A hypervisor whose `enabled` flag is false is refused after
    the CREATING row is committed (returns None, nothing created, log action
    ``dynamic_instance_hypervisor_disabled``, issue #1033). A failed login,
    judged by ``recipe_session_succeeded``, is a failed create (issue #1027).
    A request whose ledger row exists acts on the row's hypervisor, never the
    template's current one, also when the row appeared after the first read
    (issue #1976). After the row is committed and before any recipe step the
    template and the row's hypervisor are read again under inventory's shared row
    locks (`_hold_recipe`, issues #2004 and #2005).
    """
    from app.services.driver_loader import DriverPackageError, load_driver
    from app.services.dynamic_instance_service import (
        get_by_request_id,
        insert_or_get_creating,
        mark_active,
        set_instance_ref,
    )
    from app.services.execution_service import (
        extract_password_keys,
        redact_context_for_logging,
    )

    request_id = req.get("id")
    template_id = req.get("template_id")

    async with get_db_session() as db:
        existing = await get_by_request_id(db, request_id, reservation_id=reservation_id)
        if existing is not None and existing.status == "ACTIVE" and existing.device_id is not None:
            logger.info(
                "Dynamic instance for request %s already ACTIVE (device %s); skipping",
                request_id,
                existing.device_id,
            )
            return str(existing.device_id)
        if existing is not None and existing.status == "DESTROYED":
            return _refuse_resurrection(request_id)

    # A ledger row names the hypervisor its instance was, or may have been,
    # created on, and every recipe call for the row acts on that one (issue
    # #1976): a redelivery after an admin pointed the template at another
    # hypervisor must not create on the new one while teardown, which reads the
    # row, destroys on the old one. Only a request with no row yet takes the
    # template's current hypervisor. A row's hypervisor that is gone is the
    # missing-config error below; one that is disabled is refused further down;
    # neither falls back to the template's.
    row_hypervisor_id = str(existing.hypervisor_id) if existing is not None else None
    template, hypervisor, secret = await _require_recipe_deps(
        template_id, row_hypervisor_id, request_id, ctx
    )
    hypervisor_id = row_hypervisor_id or str(uuid.UUID(str(template.get("hypervisor_id"))))

    # Insert (or reuse) the CREATING ledger row before any hypervisor action, so
    # a NAK mid-create leaves a row to retry against.
    async with get_db_session() as db:
        row = await insert_or_get_creating(
            db, request_id, reservation_id, template_id, hypervisor_id
        )
        if row.status == "ACTIVE" and row.device_id is not None:
            return str(row.device_id)
        if row.status == "DESTROYED":
            return _refuse_resurrection(request_id)

    if str(row.hypervisor_id) != hypervisor_id:
        # A concurrent delivery inserted the row after the read above, while the
        # template named another hypervisor: the row's still wins.
        hypervisor_id = str(row.hypervisor_id)
        template, hypervisor, secret = await _require_recipe_deps(
            template_id, hypervisor_id, request_id, ctx
        )

    # Read the template and the row's hypervisor again under inventory's shared locks,
    # now that the row is committed and before any recipe step (issues #2004, #2005).
    await _hold_recipe(template, template_id, hypervisor_id, request_id, ctx, get_db_session)

    # A disabled hypervisor is refused as the second line behind the booking's
    # check (issue #1033): an admin may disable it after the booking was taken.
    # The row stays CREATING (a redelivery of an earlier, interrupted delivery
    # may have touched the hypervisor, so it stays a may-still-exist record for
    # teardown) and the event is ACKed and abandoned like the resurrection
    # refusal: the flag will not change by itself, so a NAK would only spend the
    # retry schedule, and the reservation fails by the provision timeout.
    if hypervisor.get("enabled") is False:
        return _refuse_disabled_hypervisor(request_id, reservation_id, hypervisor_id)

    # Re-check the reservation now that the row is committed (issue #1028). The
    # event was corroborated once, before the first request, and a teardown on
    # another replica lists the rows that exist when it runs. Teardown runs only
    # after the reservation's terminal status is committed, so either it listed
    # after this insert (and will destroy whatever this create makes, through
    # the CAS paths below) or the status read here is already terminal. In the
    # second case nothing may be created: the row stays CREATING as a
    # may-still-exist record (no recipe ran for it in this delivery), and a
    # re-published terminal event retires it with a keyed destroy.
    still_pending = await _verify_reservation_event(
        {"event": "reservation.provision_requested", "reservation_id": reservation_id},
        ctx.client,
    )
    if still_pending is not None and not still_pending.verified:
        logger.warning(
            "Not creating the instance for request %s: reservation %s is no longer "
            "PENDING_PROVISION",
            request_id,
            reservation_id,
            extra={
                "action": "dynamic_instance_create_skipped_reservation_ended",
                "request_id": str(request_id),
                "reservation_id": str(reservation_id),
                "reported_status": still_pending.reported_status,
            },
        )
        return None

    context, secret_keys = _build_recipe_context(
        template, hypervisor, secret, request_id, reservation_id, user_id
    )
    password_keys = extract_password_keys(template, context) | secret_keys
    redacted = redact_context_for_logging(context, password_keys)

    driver_id = uuid.UUID(template["driver_id"])
    driver_sha256 = template.get("driver_sha256") or "unknown"
    driver_filename = template.get("driver_filename") or "driver.zip"
    connection_type = template.get("connection_type") or "Hypervisor"

    # The recipe acts on the hypervisor; there is no device yet, so ExecutionRun
    # rows for the create are keyed on the hypervisor id.
    hypervisor_uuid = uuid.UUID(str(hypervisor_id))
    user_uuid = uuid.UUID(user_id)
    res_uuid = uuid.UUID(reservation_id)

    async with get_db_session() as db:
        try:
            driver_path = await load_driver(
                db, driver_id, driver_sha256, driver_filename, connection_type
            )
        except DriverPackageError as exc:
            # A structurally broken recipe (invalid archive, missing Driver class,
            # a missing required Hypervisor method, unparseable driver.py) can
            # never load, so NAK'ing through the full max_deliver ladder only
            # delays the DLQ. Dead-letter on first delivery with a diagnosable
            # reason (issue #279). This raises out of the per-instance loop, so a
            # broken package fails the whole provision_requested event, matching
            # the missing-config-resource permanent path above. A download failure
            # (inventory unreachable) stays a transient RuntimeError and is left
            # to propagate as a NAK.
            raise PermanentEventError(
                f"recipe package cannot load for request {request_id}: {exc}"
            ) from exc

        login = await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "login",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
            dedupe_key=dedupe_key,
        )
        if not _recipe_session_succeeded(login):
            # A login that raised or answered {"success": false} (issue #1027) is
            # a failed create. create_instance never ran in this delivery, so
            # there is nothing to compensate: NAK with the row CREATING, exactly
            # like a failed create_instance.
            raise RuntimeError(f"recipe login failed for request {request_id}")

        create = await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "create_instance",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
            dedupe_key=dedupe_key,
        )
        # Always log out so a failed create does not leak a hypervisor session.
        await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "logout",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
            dedupe_key=dedupe_key,
        )

        create_succeeded = _recipe_reported_success(create)
        instance_ref = _created_instance_ref(create) if create_succeeded else None
        if instance_ref is None:
            # The create failed, timed out, or reported success with no handle.
            # Either way it may have touched the hypervisor, and teardown may
            # have retired the row while it ran (its keyed destroy found nothing
            # because the instance did not exist yet). A raise would only NAK
            # into the resurrection refusal or the gate, leaving that instance
            # with no record, so compensate first (issue #937).
            async with get_db_session() as fresh:
                current = await get_by_request_id(fresh, request_id, reservation_id=reservation_id)
            if current is not None and current.status == "DESTROYED":
                await _destroy_orphaned_instance(
                    db,
                    hypervisor_uuid,
                    driver_id,
                    driver_sha256,
                    user_uuid,
                    redacted,
                    res_uuid,
                    driver_path,
                    context,
                    password_keys,
                    request_id,
                    None,
                )
                _log_lost_to_teardown(request_id)
                return None
        if not create_succeeded:
            raise RuntimeError(
                f"recipe create_instance did not succeed for request {request_id}: "
                f"{create.get('error')}"
            )
        if instance_ref is None:
            # A success without a handle is a deterministic recipe defect (issue
            # #937): never record an ACTIVE row teardown cannot address, and do
            # not NAK into four more create_instance calls that would answer the
            # same. Dead-letter on first delivery (the failure callback fails the
            # reservation); the row stays CREATING and teardown destroys by
            # HERD_request_id.
            logger.error(
                "create_instance for request %s reported success without an "
                "instance_ref; treating it as a failed create",
                request_id,
                extra={
                    "action": "dynamic_instance_create_missing_ref",
                    "request_id": str(request_id),
                    "reservation_id": str(reservation_id),
                },
            )
            raise RecipeResultRefused(
                f"recipe create_instance returned no instance_ref for request {request_id}"
            )
        output = create.get("output") or {}
        # A falsy field_data (a missing key, null, false, 0, "", [], or {}) is sent as
        # an empty object; any other value is judged by field_data_problem below before
        # it is sent.
        field_data = output.get("field_data") or {}

        # Persist the hypervisor-side handle immediately: if the device create
        # below fails and NAKs, teardown can still destroy the instance.
        if not await set_instance_ref(db, request_id, instance_ref):
            # Teardown retired the row while create_instance ran: the instance
            # is untracked, destroy it and create no device (issue #896).
            await _destroy_orphaned_instance(
                db,
                hypervisor_uuid,
                driver_id,
                driver_sha256,
                user_uuid,
                redacted,
                res_uuid,
                driver_path,
                context,
                password_keys,
                request_id,
                instance_ref,
            )
            _log_lost_to_teardown(request_id)
            return None

    problem = field_data_problem(create)
    if problem is not None:
        # A field_data the device create cannot carry (a surrogate code point, a
        # number that is not finite, a value that is not an object, nesting deeper than
        # FIELD_DATA_MAX_DEPTH, a bound under the depth inventory can answer for) is a
        # deterministic recipe defect, like a success
        # without a ref (issue #1835): every redelivery would run create_instance again
        # and get the same answer. Dead-letter on the first delivery, with the
        # RecipeResultRefused class as the stored reason; the row keeps its
        # instance_ref in CREATING, so teardown destroys the instance by ref once the
        # reservation fails. The problem names a key path or a JSON type, never the
        # value, and goes to the message only.
        logger.error(
            "create_instance for request %s returned a field_data that cannot be sent "
            "to inventory (%s); treating it as a failed create",
            request_id,
            problem,
            extra={
                "action": "dynamic_instance_create_field_data_refused",
                "request_id": str(request_id),
                "reservation_id": str(reservation_id),
            },
        )
        raise RecipeResultRefused(
            f"recipe create_instance returned a field_data that cannot be sent to "
            f"inventory for request {request_id}: {problem}"
        )

    device = await _create_dynamic_device(
        ctx.client, template_id, reservation_id, field_data, request_id
    )
    if device is None:
        raise PermanentEventError(
            f"inventory rejected dynamic device create for request {request_id}"
        )
    device_id = device["id"]

    async with get_db_session() as db:
        won = await mark_active(db, request_id, device_id, instance_ref)
        if not won:
            # Teardown ran between create_instance and this flip. Undo both the
            # device and the hypervisor instance so nothing is orphaned. Teardown
            # saw the instance_ref set_instance_ref recorded, so it has usually
            # destroyed the instance already and this destroy is a repeat; that
            # is safe because destroy_instance is idempotent by driver contract
            # (docs/DRIVERS.md, the same rule a redelivered teardown relies on),
            # and it covers a keyed teardown destroy that found nothing because
            # it ran before create_instance named the instance (issue #937).
            # The destroy runs first and never raises, so a device delete that
            # fails cannot skip it (issue #1028); the delete's answer is then
            # acted on rather than discarded.
            await _destroy_orphaned_instance(
                db,
                hypervisor_uuid,
                driver_id,
                driver_sha256,
                user_uuid,
                redacted,
                res_uuid,
                driver_path,
                context,
                password_keys,
                request_id,
                instance_ref,
            )
            await _delete_compensated_device(ctx.client, str(device_id), request_id, reservation_id)
            _log_lost_to_teardown(request_id)
            return None

    logger.info(
        "Materialized dynamic instance for request %s as device %s",
        request_id,
        device_id,
    )
    return str(device_id)


async def _handle_provision_requested(
    event_data: dict,
    get_db_session,
    dedupe_key: str | None = None,
    *,
    reader: UpstreamReader | None = None,
) -> None:
    """Create every dynamic instance a reservation booked, then report success.

    Raises out to process_reservation_message on any failure (transient NAK,
    permanent DLQ); only when all requests are ACTIVE does it post the success
    callback. The success callback is retry-then-log, so a lost callback falls
    to the reservations timeout backstop rather than NAK'ing an already-done
    provisioning. One UpstreamReader, opened by open_reader from `reader`, serves
    every request of the event: its reads and the writes sent on its client.
    """
    reservation_id = event_data.get("reservation_id")
    user_id = event_data.get("user_id")
    requests = event_data.get("dynamic_requests", [])

    if not reservation_id:
        logger.warning("provision_requested with no reservation_id; skipping")
        return

    logger.info(
        "Processing provision_requested",
        extra={"reservation_id": reservation_id, "request_count": len(requests)},
    )

    device_ids: list[str] = []
    async with open_reader(reader) as ctx:
        for req in requests:
            device_id = await _provision_one_instance(
                req, reservation_id, user_id, get_db_session, dedupe_key, ctx
            )
            if device_id is None:
                # Refused or undone (issue #896): the reservation is being torn
                # down, so there is no success to report. Reservations ignores a
                # provision-result for a non-PENDING_PROVISION row anyway.
                logger.warning(
                    "provision_requested for reservation %s abandoned; no success reported",
                    reservation_id,
                    extra={"action": "dynamic_provision_abandoned"},
                )
                return
            device_ids.append(device_id)

    # Reached only when every request is ACTIVE.
    await _post_provision_result_best_effort(
        reservation_id, succeeded=True, device_ids=device_ids, error=None
    )
    logger.info(
        "Completed provision_requested",
        extra={"reservation_id": reservation_id, "device_count": len(device_ids)},
    )


def _log_keyed_destroy_failed(row, reservation_id: str, reason: str) -> None:
    """The operator signal for a no-instance_ref row teardown could not retire.

    The row stays CREATING (or ACTIVE) as a may-still-exist record: an instance
    named from its request id may exist on the hypervisor. `reason` is a fixed
    vocabulary word, never driver text (the LOG EXTRAS rule); the driver's own
    error stays on its ExecutionRun row, class name only (issue #840).
    """
    logger.error(
        "Keyed destroy_instance for request %s (reservation %s) did not succeed; "
        "leaving the ledger row %s: an instance named from this request id may "
        "still exist on the hypervisor",
        row.request_id,
        reservation_id,
        row.status,
        extra={
            "action": "dynamic_instance_keyed_destroy_failed",
            "request_id": str(row.request_id),
            "reservation_id": str(reservation_id),
            "ledger_status": row.status,
            "reason": reason,
        },
    )


async def _teardown_attempt(
    row,
    reservation_id: str,
    user_id: str,
    get_db_session,
    ctx: UpstreamReader,
) -> str:
    """One teardown pass over a row snapshot, mirroring the L3 discipline.

    Load the recipe and run login/destroy_instance/logout, then delete the
    materialized device (404 is success), then mark DESTROYED. The row becomes
    DESTROYED ONLY after the driver reported a successful destroy (issue #937):
    a row with no instance_ref (a create that failed, timed out, or lost its
    process after touching the hypervisor, whatever its status) gets a KEYED
    destroy, instance_ref=None with HERD_request_id in the context, and the
    recipe resolves the instance by the name create_instance derived from that
    id, reporting success when none exists. Any failure (missing recipe config,
    a broken recipe package, a login or driver-result failure, a raise) does
    NOT raise: ACK, the row stays in its live status as an accurate
    may-still-exist record, and the keyed case logs
    ``dynamic_instance_keyed_destroy_failed``. A device delete that fails after
    a successful destroy leaves the row live too and logs
    ``dynamic_instance_device_delete_failed`` (issue #1027). A
    TransientUpstreamError raises and NAKs, and so does a recipe package that
    could not be fetched (issue #1029): the cache miss is transient, and a
    redelivered terminal event is the only thing that would ever retry it.

    Returns "destroyed", "left_live" (a failure was logged), or "row_changed"
    when the DESTROYED compare-and-swap lost because the row no longer matches
    this snapshot; _teardown_one_instance then re-reads and goes again.
    """
    from app.services.driver_loader import DriverPackageError, load_driver
    from app.services.dynamic_instance_service import mark_destroyed
    from app.services.execution_service import (
        extract_password_keys,
        redact_context_for_logging,
    )

    request_id = row.request_id
    device_id = str(row.device_id) if row.device_id is not None else None
    # One call shape everywhere: instance_ref is always passed, None when the
    # ledger never learned it (the keyed destroy, docs/DRIVERS.md).
    instance_ref = row.instance_ref or None
    keyed = instance_ref is None

    def _left_live(reason: str, message: str, *args) -> None:
        if keyed:
            _log_keyed_destroy_failed(row, reservation_id, reason)
        else:
            logger.error(message, *args)

    template, hypervisor, secret = await _fetch_recipe_deps(
        str(row.template_id), str(row.hypervisor_id), ctx
    )
    if template is None or hypervisor is None or secret is None:
        # The recipe's config is gone (404), so we cannot drive destroy_instance.
        # Leave the row live as a may-still-exist record and ACK (retrying will
        # not resurrect a deleted template); do not raise.
        _left_live(
            "recipe_config_missing",
            "Cannot load recipe deps to destroy instance for request %s; leaving "
            "ledger row %s as a may-still-exist record",
            request_id,
            row.status,
        )
        return "left_live"

    context, secret_keys = _build_recipe_context(
        template, hypervisor, secret, request_id, reservation_id, user_id
    )
    password_keys = extract_password_keys(template, context) | secret_keys
    redacted = redact_context_for_logging(context, password_keys)

    driver_id = uuid.UUID(template["driver_id"])
    driver_sha256 = template.get("driver_sha256") or "unknown"
    driver_filename = template.get("driver_filename") or "driver.zip"
    connection_type = template.get("connection_type") or "Hypervisor"

    hypervisor_uuid = uuid.UUID(str(row.hypervisor_id))
    user_uuid = uuid.UUID(user_id)
    res_uuid = uuid.UUID(reservation_id)

    async with get_db_session() as db:
        try:
            driver_path = await load_driver(
                db, driver_id, driver_sha256, driver_filename, connection_type
            )
        except DriverPackageError as e:
            # A structurally broken package can never load; retrying the event
            # would not help, so ACK with the row live (the keyed-destroy
            # failure path).
            _left_live(
                "recipe_load_failed",
                "Failed to load recipe to destroy request %s: %s; leaving ledger row %s",
                request_id,
                e,
                row.status,
            )
            return "left_live"
        except Exception as e:
            # Anything else, a download failure (RuntimeError from load_driver)
            # first of all, is transient (issue #1029): NAK so the terminal event
            # is redelivered and the destroy actually runs, as the create path
            # does (DYN-CREATE-13). Class name only in the raised text.
            raise TransientUpstreamError(
                f"recipe load failed for teardown of request {request_id}: {type(e).__name__}"
            ) from e

        login = await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "login",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
        )
        if not _recipe_session_succeeded(login):
            _left_live(
                "login_failed",
                "Recipe login failed during teardown of request %s; leaving ledger row %s",
                request_id,
                row.status,
            )
            return "left_live"

        destroy = await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "destroy_instance",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
            method_kwargs={"instance_ref": instance_ref},
        )
        await _run_recipe_step(
            db,
            hypervisor_uuid,
            driver_id,
            driver_sha256,
            "logout",
            user_uuid,
            redacted,
            res_uuid,
            driver_path,
            context,
            password_keys,
        )

    if not _recipe_reported_success(destroy):
        # Driver-result failure or a raise (the L3 discipline): ACK, leave the
        # row live as an accurate "instance may still exist" record, and log it.
        # A legacy recipe that cannot destroy without an instance_ref lands
        # here on every keyed teardown.
        _left_live(
            "destroy_failed",
            "destroy_instance did not cleanly succeed for request %s; leaving "
            "ledger row %s (instance may still exist)",
            request_id,
            row.status,
        )
        return "left_live"

    # Instance is gone hypervisor-side; retire its device (404 = already gone).
    if device_id is not None:
        deleted = await _delete_dynamic_device(ctx.client, device_id)
        if not deleted:
            # The instance is gone but its device is not (inventory refused the
            # delete with a 4xx other than 404). Keep the row live: retiring it
            # would leave the device with no record, while a live row lets a
            # re-published terminal event retry (destroy_instance is idempotent,
            # then the delete runs again). Same fixed action for a keyed row and
            # a row with a ref, since the destroy itself succeeded (issue #1027).
            logger.error(
                "Device %s delete failed for request %s after destroy_instance; "
                "leaving ledger row %s",
                device_id,
                request_id,
                row.status,
                extra={
                    "action": "dynamic_instance_device_delete_failed",
                    "request_id": str(request_id),
                    "reservation_id": str(reservation_id),
                    "device_id": device_id,
                    "ledger_status": row.status,
                },
            )
            return "left_live"

    async with get_db_session() as db:
        won = await mark_destroyed(
            db, request_id, instance_ref=row.instance_ref, device_id=row.device_id
        )
    if not won:
        # The row moved while the recipe ran (a create on another replica
        # recorded its instance_ref or device): what was destroyed is not
        # everything the row now holds. Never retire it from this snapshot.
        return "row_changed"
    logger.info(
        "Destroyed dynamic instance for request %s%s",
        request_id,
        " (keyed by request id)" if keyed else "",
    )
    return "destroyed"


# Bounded re-reads when a create keeps landing under a teardown (issue #937).
# Each pass is a full login/destroy/logout, so this is a safety bound, not a
# tuning knob: one lost race is the realistic case.
DYNAMIC_TEARDOWN_MAX_ATTEMPTS = 3


async def _teardown_one_instance(
    row,
    reservation_id: str,
    user_id: str,
    get_db_session,
    ctx: UpstreamReader,
) -> None:
    """Destroy one dynamic instance; retire its row only from a current snapshot.

    Runs _teardown_attempt over the row as read. When the DESTROYED
    compare-and-swap loses (a create on another replica recorded an
    instance_ref or a device while the recipe ran), re-read the row and tear
    down what it holds now, up to DYNAMIC_TEARDOWN_MAX_ATTEMPTS passes; after
    that the row is left live and ``dynamic_instance_teardown_contended`` is
    logged. A row a concurrent writer already retired ends the loop.
    """
    from app.services.dynamic_instance_service import LIVE_STATUSES, get_by_request_id

    for _ in range(DYNAMIC_TEARDOWN_MAX_ATTEMPTS):
        outcome = await _teardown_attempt(row, reservation_id, user_id, get_db_session, ctx)
        if outcome != "row_changed":
            return
        async with get_db_session() as db:
            current = await get_by_request_id(db, row.request_id)
        if current is None or current.status not in LIVE_STATUSES:
            return
        row = current
    logger.error(
        "Teardown of dynamic instance for request %s (reservation %s) kept losing "
        "its ledger row to concurrent writes; leaving it %s",
        row.request_id,
        reservation_id,
        row.status,
        extra={
            "action": "dynamic_instance_teardown_contended",
            "request_id": str(row.request_id),
            "reservation_id": str(reservation_id),
            "ledger_status": row.status,
            "attempts": DYNAMIC_TEARDOWN_MAX_ATTEMPTS,
        },
    )


async def _execute_dynamic_teardown(
    reservation_id: str | None,
    user_id: str,
    get_db_session,
    ctx: UpstreamReader,
    removed_device_ids: list[str] | None = None,
) -> None:
    """Tear down a reservation's dynamic instances from the ledger (issue #32).

    When removed_device_ids is None every CREATING/ACTIVE row of the reservation
    is torn down (complete, cancel, fail); when it is a list only rows whose
    materialized device is in it are (the reservation.updated removal path).
    Already-DESTROYED rows are excluded by list_teardown_candidates, so a
    redelivery is a no-op for them.
    """
    if not reservation_id:
        return

    from app.services.dynamic_instance_service import list_teardown_candidates

    async with get_db_session() as db:
        candidates = await list_teardown_candidates(db, reservation_id)

    if removed_device_ids is not None:
        removed = {str(d) for d in removed_device_ids}
        candidates = [
            c for c in candidates if c.device_id is not None and str(c.device_id) in removed
        ]
    if not candidates:
        return

    for row in candidates:
        await _teardown_one_instance(row, reservation_id, user_id, get_db_session, ctx)


# --- Connection-driven L1 reconcile (ADR 0007, issue #345 P3b phase 3) --------
#
# A reservation.wiring_changed event says a fork has a new version. The consumer reads
# the fork's intended wires and brings the hardware to them connection-by-connection:
# disconnect the switch cross-connects that left, then connect the new ones, keyed by
# the l1_connection_assignments table (phase 1).
# Ordering, gap-reconcile, verbatim-hop apply, per-connection failure, and the frozen
# no-op guard are all Decision 4 to 7 of ADR 0007.

# System actor for consumer-driven execution runs: wiring_changed carries no acting
# user (it is a reconcile, not a user action), so runs are attributed to the nil UUID.
# Every run written under it carries initiator `wiring` (CFG-RUN-10); the nil UUID
# alone does not tell a wiring run from a health poll's.
WIRING_SYSTEM_USER = uuid.UUID(int=0)


def _chain_walk_group(
    group: list[dict],
    device_is_switch: dict[str, bool],
) -> tuple[dict[str, list[tuple[str, str, str | None]]], list[tuple[dict, str]]]:
    """Chain-walk one hop set into switch cross-connect pairs, order-independently.

    `group` is a list of resolved hop dicts (ep_a, ep_b, phys, wire). It is either the
    hops of one canvas edge (grouped by edge_key, a single path by construction) or the
    ungrouped NULL-edge_key remainder. Each (device, port) endpoint appears in at most
    one hop, so the set is disjoint simple chains. Build a device-level adjacency, split
    into connected components, and walk each from a degree-1 end: every interior L1
    switch was entered on one port and left on another, and those two ports are exactly
    its cross-connect for that path. A component that is not a simple chain (a switch
    touched by more than two hops, or a cycle) is ambiguous once flattened, so every hop
    in it lands unresolvable rather than a guessed pairing. Within an edge_key group this
    never happens (one edge is one simple path); it is the fail-safe for the NULL set.

    Returns (pairs_by_switch, unresolvable) for this group.
    """
    touches: dict[str, list[tuple[str, int]]] = {}
    for idx, rw in enumerate(group):
        da, pa = rw["ep_a"]
        db_dev, pb = rw["ep_b"]
        touches.setdefault(da, []).append((pa, idx))
        touches.setdefault(db_dev, []).append((pb, idx))

    def _other(idx: int, dev: str, port: str) -> tuple[str, str]:
        rw = group[idx]
        return rw["ep_b"] if rw["ep_a"] == (dev, port) else rw["ep_a"]

    pairs_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
    unresolvable: list[tuple[dict, str]] = []
    seen_dev: set[str] = set()
    for start_dev in list(touches.keys()):
        if start_dev in seen_dev:
            continue
        # BFS the connected component and collect its hop indices.
        comp_devices: list[str] = []
        comp_hops: set[int] = set()
        stack = [start_dev]
        seen_dev.add(start_dev)
        while stack:
            d = stack.pop()
            comp_devices.append(d)
            for port, idx in touches[d]:
                comp_hops.add(idx)
                nd, _np = _other(idx, d, port)
                if nd not in seen_dev:
                    seen_dev.add(nd)
                    stack.append(nd)

        degrees = {d: len(touches[d]) for d in comp_devices}
        endpoints = [d for d in comp_devices if degrees[d] == 1]
        # A simple chain: no node above degree 2, and two degree-1 ends (a lone hop is
        # two ends). Zero ends is a cycle; a degree above 2 is a branch. Either is
        # ambiguous, so fail every hop in the component rather than mis-pair.
        if max(degrees.values()) > 2 or len(endpoints) != 2:
            for idx in comp_hops:
                unresolvable.append((group[idx]["wire"], WIRING_NOT_SIMPLE_CHAIN_REASON))
            continue

        # Walk the path from one end. Track the port the walk arrived on; an interior
        # switch's (arrival_port, departure_port) is its cross-connect for this path.
        current = endpoints[0]
        prev_hop = -1
        in_port: str | None = None
        while True:
            out_entry = next(((p, i) for p, i in touches[current] if i != prev_hop), None)
            if out_entry is None:
                break  # reached the far end of the chain
            out_port, idx = out_entry
            if in_port is not None and device_is_switch.get(current):
                pairs_by_switch.setdefault(current, []).append(
                    (in_port, out_port, group[idx]["phys"])
                )
            nd, np_ = _other(idx, current, out_port)
            prev_hop = idx
            in_port = np_
            current = nd
    return pairs_by_switch, unresolvable


def _wire_device_ids(wires: Iterable[dict]) -> list[str]:
    """Every device id the wires name at either end, once each, in first-named order;
    an id that is not a UUID is left out (its hop is unresolvable and is parked)."""
    ids: dict[str, None] = {}
    for wire in wires:
        for key in ("device_a_id", "device_b_id"):
            try:
                ids[str(uuid.UUID(str(wire.get(key))))] = None
            except ValueError:
                continue
    return list(ids)


async def _wires_to_switch_pairs(
    wires: list[dict],
    ctx: UpstreamReader,
) -> tuple[dict[str, list[tuple[str, str, str | None]]], list[tuple[dict, str]]]:
    """Derive L1 switch cross-connect pairs from recorded wires, grouped by edge_key.

    Each recorded wire is one physical hop between the port-endpoints (device_a, port_a)
    and (device_b, port_b), applied verbatim (ADR 0007 Decision 5). A canvas edge that
    routes through one or more L1 matrix switches is recorded as a run of such hops:
    A to SW1 to SW2 to B is three hops. The cross-connect a switch must apply is the
    pair of ports by which its path enters and leaves it, and that pairing lives in the
    edge, NOT in any single hop: SW1's two ports sit in two different hop rows.

    Pairing is BY edge_key FIRST (issue #345, PR #367 propagates the canvas edge id each
    hop was resolved from through cabling's fork GET, the save-delta, and this event).
    Grouping by edge_key makes the pairing exact: within one group the hops are one path
    by construction, so the chain-walk is unambiguous even when two groups traverse the
    SAME switch (each group's chain yields that switch's own cross-connect). A NULL/absent
    edge_key is a pre-migration (legacy) row with no grouping; the whole NULL remainder is
    chain-walked as one set with the not-a-simple-chain fail-safe, so a genuinely
    ambiguous legacy delta (two edges on one switch, no keys) fails rather than mis-pairs.
    A mixed delta processes keyed groups exactly and the NULL remainder via the fallback.

    Positional pairing (group a switch's hop ports, pair them by array order) is UNSOUND
    and NOT used: the fork read orders fork_connections by a shared-timestamp created_at,
    so equal-time ties are unstable. Array-order pairing can physically mis-cross-connect.

    A cable listed twice in one group (a fork stored before #2283 may hold a row for each
    way two lines cross it) is one hop. Two or more hops that each end on one Layer 1
    switch and pair with nothing there are logged, `wiring_hops_pair_with_nothing`: the
    canvas draws something on that switch that no cross-connect serves.

    Returns (pairs_by_switch, unresolvable):
      pairs_by_switch: switch_id -> list of (port_a, port_b, physical_connection_id).
                       A switch may carry several pairs from several edge_key groups.
      unresolvable:    list of (wire, reason). A hop whose endpoint device no longer
                       resolves is WIRING_UNRESOLVABLE_REASON (Decision 5); an ambiguous
                       (non-simple-chain) group is WIRING_NOT_SIMPLE_CHAIN_REASON.

    Raises TransientUpstreamError (through ctx.get_device) on a transport error or any
    non-200 other than a 404 (a 5xx, and since issue #1203 a 401 or 403 too) while
    classifying an endpoint, so an UPSTREAM outage NAKs the whole message rather than
    mis-classifying a live switch as gone (Decision 7 error split).
    """
    device_is_switch: dict[str, bool] = {}
    keyed_groups: dict[str, list[dict]] = {}
    null_group: list[dict] = []
    unresolvable: list[tuple[dict, str]] = []
    seen_cables: set[tuple] = set()
    for wire in wires:
        da = str(wire.get("device_a_id"))
        pa = wire.get("port_a")
        db_dev = str(wire.get("device_b_id"))
        pb = wire.get("port_b")
        cable = (wire.get("edge_key"), frozenset(((da, pa), (db_dev, pb))))
        if cable in seen_cables:
            continue
        seen_cables.add(cable)
        dev_a = await ctx.get_device(da)
        dev_b = await ctx.get_device(db_dev)
        if dev_a is None or dev_b is None:
            # A recorded hop endpoint is gone: verbatim apply cannot proceed and a
            # re-route is forbidden (Decision 5).
            unresolvable.append((wire, WIRING_UNRESOLVABLE_REASON))
            continue
        if da == db_dev:
            # A self-loop hop is not a simple chain link; refuse to guess.
            unresolvable.append((wire, WIRING_NOT_SIMPLE_CHAIN_REASON))
            continue
        device_is_switch[da] = dev_a.get("connection_type") == "Layer 1 Switch"
        device_is_switch[db_dev] = dev_b.get("connection_type") == "Layer 1 Switch"
        rw = {
            "ep_a": (da, pa),
            "ep_b": (db_dev, pb),
            "phys": wire.get("physical_connection_id"),
            "wire": wire,
        }
        edge_key = wire.get("edge_key")
        if edge_key is None:
            null_group.append(rw)
        else:
            keyed_groups.setdefault(str(edge_key), []).append(rw)

    pairs_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
    groups = list(keyed_groups.values())
    if null_group:
        groups.append(null_group)
    unpaired: dict[str, list[str]] = {}
    for group in groups:
        group_pairs, group_unresolvable = _chain_walk_group(group, device_is_switch)
        for switch_id, pairs in group_pairs.items():
            pairs_by_switch.setdefault(switch_id, []).extend(pairs)
        unresolvable.extend(group_unresolvable)
        ends: dict[str, list[str]] = {}
        for rw in group:
            for device_id, port in (rw["ep_a"], rw["ep_b"]):
                if device_is_switch[device_id]:
                    ends.setdefault(device_id, []).append(str(port))
        for switch_id, ports in ends.items():
            if len(ports) == 1:
                unpaired.setdefault(switch_id, []).extend(ports)
    for switch_id, ports in unpaired.items():
        if len(ports) > 1:
            logger.warning(
                "%d wires end on Layer 1 switch %s and pair with nothing there",
                len(ports),
                switch_id,
                extra={
                    "action": "wiring_hops_pair_with_nothing",
                    "device_id": switch_id,
                    "ports": sorted(ports),
                },
            )
    return pairs_by_switch, unresolvable


async def _run_driver_with_retry(
    driver_path: str,
    action: str,
    context: dict,
    password_keys: set,
    method_kwargs: dict | None = None,
    *,
    device_id: uuid.UUID,
    clearance: PortClearance | None = None,
) -> tuple[bool, int, str | None, dict | None]:
    """Run one driver action in the sandbox with bounded in-line retry/backoff.

    Mirrors run_driver_action's discipline (ADR 0007 Decision 6 item 1): a transient
    driver failure (a sandbox result with success false, or a raised exception) is
    retried up to WIRING_DRIVER_ATTEMPTS with exponential backoff. Returns
    (success, attempts, last_error, last_result). A driver failure is compensated
    per connection and never NAKs the message (Decision 7).

    The package's dependency install (`driver_sandbox.prepare_driver_dependencies`,
    a `pip install` only with ALLOW_DRIVER_PIP_INSTALL on, a package that has a
    `requirements.txt`, and no `_deps` yet) runs ONCE per call, before the first
    attempt, and every attempt runs with `install_dependencies=False` (issue #1495).
    So one action spends at most one install, bounded by
    DRIVER_PIP_INSTALL_TIMEOUT_SECONDS, plus its attempts, each bounded by the sandbox
    timeout; a failed or timed-out install is logged and is not repeated by the
    remaining attempts, which run the driver child without the missing dependencies.
    The next action (or the next pass) tries the install again, once.

    An attempt whose sandbox call raises leaves the error `driver raised <ClassName>`
    (`driver_sandbox.driver_raised_text`), the form a driver that raised in its child
    has; the exception's message goes to the log only, with its traceback, in the
    `wiring_driver_call_raised` WARNING.

    An attempt that returns failure without raising (a sandbox failure such as a
    timeout, or a driver result that reports failure, `driver_result_failed`) logs one
    `wiring_driver_call_failed` WARNING with the action, the device id, and the
    attempt number, and nothing of the result (issue #1791).

    `device_id` is the id of the switch the action runs on, which every caller holds
    as a UUID; both WARNINGs carry it as `str(device_id)` in their `device_id` field.
    It is a required keyword, so a call site cannot leave it out, and nothing in
    `context` is read for it.

    A port action (`connect_ports`, `disconnect_ports`, `add_to_vlan`,
    `remove_from_vlan`) runs only with a `clearance` from
    `protected_ports.clear_port_operation` that admits this action, this device, and
    exactly the ports `method_kwargs` names (BB-PROT-3, BB-PROT-4). Without one, nothing
    is installed or started: the answer is (False, 0,
    `wiring_uncleared_port_action_reason(action)`, None) and an ERROR
    `wiring_port_action_uncleared` is logged.
    """
    from app.services.driver_sandbox import driver_raised_text

    device = str(device_id)
    if action in PORT_ACTIONS and (
        clearance is None
        or not clearance.admits(action, device_id, named_ports(None, None, method_kwargs))
    ):
        logger.error(
            "Wiring driver call %s on device %s refused: no protected-port clearance",
            action,
            device,
            extra={
                "action": "wiring_port_action_uncleared",
                "driver_action": action,
                "device_id": device,
            },
        )
        return False, 0, wiring_uncleared_port_action_reason(action), None
    await _prepare_driver_dependencies(driver_path)
    delay = WIRING_DRIVER_INITIAL_DELAY
    last_error: str | None = None
    last_result: dict | None = None
    attempt = 0
    for attempt in range(1, WIRING_DRIVER_ATTEMPTS + 1):
        try:
            result = await _run_sandbox(
                driver_path,
                action,
                context,
                method_kwargs=method_kwargs,
                password_keys=password_keys,
                install_dependencies=False,
            )
        except Exception as exc:  # noqa: BLE001 - sandbox failures are per-connection
            # Class name only on the row (issue #840's rule); the text and the
            # traceback go to this log record alone.
            logger.warning(
                "Wiring driver call %s raised %s on attempt %d of %d: %s",
                action,
                type(exc).__name__,
                attempt,
                WIRING_DRIVER_ATTEMPTS,
                exc,
                exc_info=exc,
                extra={
                    "action": "wiring_driver_call_raised",
                    "driver_action": action,
                    "device_id": device,
                    "attempt": attempt,
                    "error_class": type(exc).__name__,
                },
            )
            last_error = driver_raised_text(type(exc).__name__)
            last_result = None
        else:
            last_result = result
            # Gate on the driver RESULT payload, not only the transport-level sandbox
            # success (#345 phase 4 live-gate): a driver returning success=False
            # without raising is a per-connection failure to retry/park, not a success.
            op_failed, op_error = driver_result_failed(result)
            if not op_failed:
                return True, attempt, None, result
            last_error = op_error
            # The run row keeps only the last attempt, so this line is the one trace of
            # an earlier attempt that failed and may still have changed the switch
            # (issue #1791). It carries the action, the device id, and the attempt
            # number only: never the result, its error, or any other driver text.
            logger.warning(
                "Wiring driver call %s on device %s returned failure on attempt %d of %d",
                action,
                device,
                attempt,
                WIRING_DRIVER_ATTEMPTS,
                extra={
                    "action": "wiring_driver_call_failed",
                    "driver_action": action,
                    "device_id": device,
                    "attempt": attempt,
                },
            )
        if attempt < WIRING_DRIVER_ATTEMPTS:
            await asyncio.sleep(min(delay, WIRING_DRIVER_MAX_DELAY))
            delay *= WIRING_DRIVER_BACKOFF_FACTOR
    return False, attempt, last_error, last_result


async def _apply_wiring_pairs(
    reservation_id: str,
    release_by_switch: dict[str, list[tuple[str, str, str | None]]],
    build_by_switch: dict[str, list[tuple[str, str, str | None]]],
    unresolvable: list[tuple[dict, str]],
    ctx: UpstreamReader,
    get_db_session,
    retry_row_ids: dict[tuple[str, str, str], uuid.UUID] | None = None,
    claims: "WiringRowClaims | None" = None,
    parks: "RemovalParks | None" = None,
    holds: "ParkHolds | None" = None,
) -> None:
    """Apply an L1 reconcile: release the released pairs, then build the built ones.

    Release-before-build in one pass, per switch (ADR 0007 Decision 4): a moved cable
    frees its old port before the new claim, so the ACTIVE-only partial-unique index is
    never tripped. Each connection is independent (Decision 6): a driver failure after
    the in-line retry cap lands a FAILED row and the pass continues; it never aborts the
    surviving connections and never NAKs. Assignment rows flip exactly as phase 1's
    projection does: record_l1_connect on a successful connect, release_l1_connection on
    a successful disconnect. A recorded hop that no longer resolves to a live
    switch/port is a FAILED row with the pinned unresolvable reason (Decision 5).

    `unresolvable` items are hops of the intended set, (wire, reason), so each parks
    FAILED with intended ACTIVE.

    `retry_row_ids` (issue #814) is passed ONLY by the retry channels, which call
    this per reservation: it maps (switch_id, canonical pair) to the id of the FAILED
    row that channel loaded, and every failure write for a mapped pair goes through
    record_l1_failed's row-identity compare-and-swap instead of the key-based upsert.
    A retry therefore records its outcome against the row it started from, and writes
    nothing at all if a concurrent writer flipped or released that row while the
    driver call was in flight. The reconcile path passes nothing and keeps the upsert
    (a build after a release is a legitimate re-add).

    `claims` (issue #817) is the retry pass's per-row claim ledger, passed together
    with `retry_row_ids`: each retried row is claimed by a compare-and-swap on
    `claimed_until` immediately before its own driver call, and a row another channel
    already holds is not driven at all. The reconcile path passes neither; it drives the
    intended set, not a loaded FAILED row, and holds a pair's FAILED row through `parks`.

    `parks` (issue #1823) is passed only by the wiring_changed reconcile: the stale
    FAILED builds it settles (WIRE-STALE-1), keyed by (switch_id, canonical pair). Each
    is parked and held (`wiring_claim.RemovalParks.park`) at its own step on its switch,
    right before its pair_needs_release gate (after the switch's login and the
    removals before it, or right before the failure write on a switch that cannot be
    driven or whose login failed), and a declined park drives and writes nothing for
    the pair. So the hold covers the row's own removal, however long the switches
    ahead of it took. Its ledger also holds the FAILED row of each pair the reconcile
    connects, at the same step (`hold_l1_build`, issue #2283): a pair whose row a retry
    pass is driving at that moment is left to that pass, driven and written nothing for.

    A release admitted by `pair_needs_release` is settled with no driver call when a newer
    row of another reservation holds one of its ports (`settle_release_if_port_held`,
    issue #2283). The reconcile and the teardown ask right after that gate; a retry pass
    asks once it holds the row's claim, right before the disconnect
    (`_apply_one_port_action`), and asked it of the rows it loaded before this call too.

    `holds` (issue #1823) is passed only by the terminal teardown, whose parks ran
    before this apply: at the start of each switch, before its reads, the holds of the
    rows on that switch and the switches not started yet are renewed for this switch's
    walk (`wiring_claim.ParkHolds.renew`, `switch_walk_budget` of its login, pairs,
    and logout), and a pair whose row the renewal found no longer held by this pass
    (`ParkHolds.is_lost`) is driven and written nothing for, at the same step as a
    declined park.

    Protected ports (ADR 0019, BB-PROT-3 to BB-PROT-5): before anything else, the
    protected ports of every switch with a build pair are read through `ctx` in one
    `get_protected_ports` call; a failed read raises ProtectedPortsUnavailable with
    nothing written or driven. A build pair that names a protected port is recorded
    FAILED intended ACTIVE, attempts 0, with `wiring_protected_port_reason`, unless its
    key has a live row that still owes an undo (`_refusal_leaves_row`), which is left as
    it was; either way the pair is dropped before any switch is read, so a switch left
    with no pair loads no driver.
    Each connect is driven with the clearance that decision gave, and each disconnect
    with a ledger-undo clearance taken after its `pair_needs_release` gate, so a
    release never needs the read.
    """
    from datetime import datetime, timezone

    from app.services.driver_loader import load_driver
    from app.services.execution_service import (
        build_context,
        create_execution_run,
        extract_password_keys,
        redact_context_for_logging,
        store_run_result,
    )
    from app.services.l1_assignment_service import (
        canonical_port_pair,
        hold_l1_build,
        is_pair_active,
        pair_needs_release,
        record_l1_failed,
        settle_release_if_port_held,
    )
    from app.services.wiring_claim import park_planned, switch_walk_budget

    res_uuid = uuid.UUID(reservation_id)
    retry_ids = retry_row_ids or {}

    def _retry_id(switch_id: str, port_a: str, port_b: str) -> uuid.UUID | None:
        return retry_ids.get((switch_id, *canonical_port_pair(port_a, port_b)))

    async def _release_is_due(db, switch_id: str, port_a: str, port_b: str) -> bool:
        # Issue #1823: a stale build the reconcile settles is parked and held here, at its
        # own step, so its hold starts at its own removal.
        if not await park_planned(
            parks,
            db,
            (switch_id, *canonical_port_pair(port_a, port_b)),
            holds=holds,
            model=L1ConnectionAssignment,
        ):
            return False
        if not await pair_needs_release(db, res_uuid, uuid.UUID(switch_id), port_a, port_b):
            # Nothing believed live for this pair (already released, never applied, or a
            # FAILED row whose intended is ACTIVE): an idempotent no-op.
            return False
        # A retry pass (`claims`) asks under the row's own claim (_apply_one_port_action).
        return claims is not None or not await settle_release_if_port_held(
            db, res_uuid, uuid.UUID(switch_id), port_a, port_b
        )

    async def _may_build(db, switch_id: str, port_a: str, port_b: str) -> bool:
        return parks is None or await hold_l1_build(
            db, res_uuid, uuid.UUID(switch_id), port_a, port_b, parks.holds
        )

    # Protected ports (BB-PROT-3): one read for every switch with a build, before any
    # write or driver call; a build naming a protected port is parked and dropped.
    build_switch_ids = [switch_id for switch_id, pairs in build_by_switch.items() if pairs]
    protected = await ctx.get_protected_ports(build_switch_ids) if build_switch_ids else None
    build_clearances: dict[tuple[str, str, str], PortClearance] = {}
    refused_builds: list[tuple[str, str, str, str | None, str]] = []
    cleared_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
    for switch_id, pairs in build_by_switch.items():
        kept = []
        for port_a, port_b, phys in pairs:
            decision = _wiring_port_decision(
                "l1", "connect_ports", switch_id, (port_a, port_b), protected
            )
            if isinstance(decision, str):
                refused_builds.append((switch_id, port_a, port_b, phys, decision))
                continue
            build_clearances[(switch_id, port_a, port_b)] = decision
            kept.append((port_a, port_b, phys))
        if kept or not pairs:
            cleared_by_switch[switch_id] = kept
    build_by_switch = cleared_by_switch
    if refused_builds:
        async with get_db_session() as db:
            for switch_id, port_a, port_b, phys, reason in refused_builds:
                ca, cb = canonical_port_pair(port_a, port_b)
                if await _refusal_leaves_row(
                    db, L1ConnectionAssignment, res_uuid, switch_id, port_a=ca, port_b=cb
                ):
                    _log_refusal_left_row("l1", switch_id, res_uuid)
                    continue
                await record_l1_failed(
                    db,
                    res_uuid,
                    uuid.UUID(switch_id),
                    port_a,
                    port_b,
                    0,
                    reason,
                    phys,
                    intended="ACTIVE",
                    row_id=_retry_id(switch_id, port_a, port_b),
                    claims=claims,
                )

    # Unresolvable hops (Decision 5): a recorded endpoint is gone, or the hop set is
    # not a simple chain so its pairing is unrecoverable. A verbatim apply cannot
    # proceed and re-routing/guessing is forbidden. Park each hop FAILED with its
    # pinned reason, keyed on the hop's own recorded endpoints.
    for wire, reason in unresolvable:
        async with get_db_session() as db:
            await record_l1_failed(
                db,
                res_uuid,
                str(wire.get("device_a_id")),
                str(wire.get("port_a")),
                str(wire.get("port_b")),
                attempts=0,
                last_error=reason,
                physical_connection_id=wire.get("physical_connection_id"),
                intended="ACTIVE",
            )

    switch_ids = list({*release_by_switch.keys(), *build_by_switch.keys()})
    for index, switch_id in enumerate(switch_ids):
        release_pairs = release_by_switch.get(switch_id, [])
        build_pairs = build_by_switch.get(switch_id, [])
        switch_uuid = uuid.UUID(switch_id)
        if holds is not None:
            await holds.renew(
                get_db_session,
                L1ConnectionAssignment,
                switch_ids[index:],
                switch_walk_budget(2 + len(release_pairs) + len(build_pairs)),
            )

        switch_data = await ctx.get_device(switch_id)
        template_data = (
            await ctx.read_template(switch_data.get("template_id", "")) if switch_data else None
        )
        driver_path = None
        load_error = wiring_switch_read_failure("l1", switch_id, switch_data, template_data)
        load_attempts = 0

        context: dict = {}
        password_keys: set = set()
        driver_id = None
        driver_sha256 = "unknown"
        if load_error is None:
            driver_id = uuid.UUID(switch_data["driver_id"])
            driver_sha256 = switch_data.get("driver_sha256", "unknown")
            driver_filename = switch_data.get("driver_filename", "driver.zip")
            connection_type = switch_data.get("connection_type", "Layer 1 Switch")
            context = build_context(switch_data, switch_uuid, WIRING_SYSTEM_USER, res_uuid)
            password_keys = extract_password_keys(template_data, context)
            async with get_db_session() as db:
                try:
                    driver_path = await load_driver(
                        db, driver_id, driver_sha256, driver_filename, connection_type
                    )
                except Exception as exc:  # noqa: BLE001 - a load failure strands the hops
                    load_error, load_attempts = _wiring_load_failure(exc, switch_id)

        # A switch we cannot drive: every pair on it (release and build) is a FAILED
        # unresolvable row. A release with nothing believed live is still a no-op
        # (nothing to tear down), so only build/held pairs are unconditionally
        # surfaced as failures.
        if load_error is not None or driver_path is None:
            async with get_db_session() as db:
                for port_a, port_b, phys in build_pairs:
                    if not await _may_build(db, switch_id, port_a, port_b):
                        continue
                    await record_l1_failed(
                        db,
                        res_uuid,
                        switch_uuid,
                        port_a,
                        port_b,
                        load_attempts,
                        load_error,
                        phys,
                        intended="ACTIVE",
                        row_id=_retry_id(switch_id, port_a, port_b),
                        claims=claims,
                    )
                for port_a, port_b, phys in release_pairs:
                    if await _release_is_due(db, switch_id, port_a, port_b):
                        await record_l1_failed(
                            db,
                            res_uuid,
                            switch_uuid,
                            port_a,
                            port_b,
                            load_attempts,
                            load_error,
                            phys,
                            intended="RELEASED",
                            row_id=_retry_id(switch_id, port_a, port_b),
                            claims=claims,
                        )
            continue

        redacted = redact_context_for_logging(context, password_keys)

        async with get_db_session() as db:
            # Login once per switch.
            login_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "login",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            login_started = datetime.now(timezone.utc)
            login_ok, login_attempts, login_err, login_result = await _run_driver_with_retry(
                driver_path, "login", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                login_run,
                "SUCCESS" if login_ok else "FAILED",
                output=(
                    json.dumps(login_result["output"], default=str)
                    if login_ok and login_result
                    else None
                ),
                error=None if login_ok else login_err,
                started_at=login_started,
                completed_at=datetime.now(timezone.utc),
            )
            if not login_ok:
                # A driver-level login failure (Decision 7: never NAKs). Every pair we
                # would have applied on this switch is parked FAILED with the attempts,
                # tagged with the direction it was going (issue #369).
                for port_a, port_b, phys in build_pairs:
                    if not await _may_build(db, switch_id, port_a, port_b):
                        continue
                    await record_l1_failed(
                        db,
                        res_uuid,
                        switch_uuid,
                        port_a,
                        port_b,
                        login_attempts,
                        f"driver login failed: {login_err}",
                        phys,
                        intended="ACTIVE",
                        row_id=_retry_id(switch_id, port_a, port_b),
                        claims=claims,
                    )
                for port_a, port_b, phys in release_pairs:
                    if await _release_is_due(db, switch_id, port_a, port_b):
                        await record_l1_failed(
                            db,
                            res_uuid,
                            switch_uuid,
                            port_a,
                            port_b,
                            login_attempts,
                            f"driver login failed: {login_err}",
                            phys,
                            intended="RELEASED",
                            row_id=_retry_id(switch_id, port_a, port_b),
                            claims=claims,
                        )
                continue

            # Release-before-build. Disconnect the released pairs first so a moved
            # cable frees its port before the rebuild claims it.
            for port_a, port_b, phys in release_pairs:
                if not await _release_is_due(db, switch_id, port_a, port_b):
                    continue
                await _apply_one_port_action(
                    db,
                    "disconnect_ports",
                    driver_path,
                    context,
                    password_keys,
                    switch_uuid,
                    driver_id,
                    driver_sha256,
                    res_uuid,
                    port_a,
                    port_b,
                    phys,
                    retry_row_id=_retry_id(switch_id, port_a, port_b),
                    claims=claims,
                    # The gate above found the ledger row this disconnect undoes.
                    clearance=_wiring_undo_clearance(
                        "disconnect_ports", switch_id, (port_a, port_b)
                    ),
                )

            # Build the built pairs.
            for port_a, port_b, phys in build_pairs:
                if not await _may_build(db, switch_id, port_a, port_b):
                    continue
                if await is_pair_active(db, res_uuid, switch_uuid, port_a, port_b):
                    # Convergent replay: the pair is already ACTIVE for this
                    # reservation, so the build is a no-op success, not a driver call.
                    continue
                await _apply_one_port_action(
                    db,
                    "connect_ports",
                    driver_path,
                    context,
                    password_keys,
                    switch_uuid,
                    driver_id,
                    driver_sha256,
                    res_uuid,
                    port_a,
                    port_b,
                    phys,
                    retry_row_id=_retry_id(switch_id, port_a, port_b),
                    claims=claims,
                    clearance=build_clearances.get((switch_id, port_a, port_b)),
                )

            # Logout once per switch.
            logout_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "logout",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            logout_started = datetime.now(timezone.utc)
            logout_ok, _la, logout_err, logout_result = await _run_driver_with_retry(
                driver_path, "logout", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                logout_run,
                "SUCCESS" if logout_ok else "FAILED",
                output=(
                    json.dumps(logout_result["output"], default=str)
                    if logout_ok and logout_result and logout_result.get("output")
                    else None
                ),
                error=None if logout_ok else logout_err,
                started_at=logout_started,
                completed_at=datetime.now(timezone.utc),
            )


async def _claimed_release_is_due(
    db, model, row_id: uuid.UUID | None, claims: "WiringRowClaims | None", settle
) -> bool:
    """Check a release row a retry pass claimed, before its driver call; True when the call is
    due (WIRE-LEDGER-16).

    A batch is driven row by row, so this is asked for each row at its own step. `settle` is
    the layer's rule at the call: it releases the row with no driver call and answers True
    when that rule settles it. It runs in `write_guard`, under the claim the pass just took,
    and a settled row joins `claims.superseded`. A row the pass no longer holds is not driven
    (`claims.lost`). True with nothing asked when no retry pass drives the row: the reconcile
    and the teardown make their own check at the row's step.
    """
    from app.services.wiring_claim import write_guard

    if claims is None or row_id is None:
        return True
    async with write_guard(db, model, row_id, claims) as writable:
        settled = writable and await settle()
    if settled:
        claims.superseded.add(row_id)
    return writable and not settled


async def _apply_one_port_action(
    db,
    action: str,
    driver_path: str,
    context: dict,
    password_keys: set,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    res_uuid: uuid.UUID,
    port_a: str,
    port_b: str,
    phys: str | None,
    retry_row_id: uuid.UUID | None = None,
    claims: "WiringRowClaims | None" = None,
    clearance: PortClearance | None = None,
) -> None:
    """Apply one connect/disconnect cross-connect, flipping its assignment row.

    Writes an execution_run audit row, runs the driver with bounded retry, and on
    success flips the l1_connection_assignments projection (ACTIVE on connect,
    RELEASED on disconnect); on exhausting the retry cap it lands a FAILED row with the
    attempts and last_error, leaving siblings untouched (ADR 0007 Decision 6).

    `retry_row_id` (issue #814) is the id of the FAILED row a retry channel loaded for
    this pair; it makes the failure write a row-identity compare-and-swap, so a row a
    concurrent writer flipped or released while this driver call ran is left alone
    instead of being resurrected as a new FAILED row. None on the reconcile path.

    `claims` (issue #817) claims `retry_row_id` immediately before the driver call:
    a row the other retry channel already holds returns without an execution_run, a
    driver call, or a ledger write, so the two channels can never drive one row at
    once. A row that no longer intends this action's direction (a build row another
    pass parked intended RELEASED since this pass planned it, issue #1496) returns the
    same way. The claim is per row and taken HERE, not at selection, because a selected
    batch is driven sequentially behind a per-switch login and the last row of a
    batch can reach its driver call minutes after selection. A disconnect is then checked
    under that claim (`_claimed_release_is_due`, WIRE-LEDGER-16): one the port rule settles,
    as the ledger stands then, makes no execution_run and no driver call.

    `clearance` (BB-PROT-3, BB-PROT-4) is the protected-port clearance the caller got
    for this action, switch, and pair; it is handed to `_run_driver_with_retry`, which
    starts no driver child without one that admits the call.
    """
    from datetime import datetime, timezone

    from app.services.execution_service import (
        create_execution_run,
        redact_context_for_logging,
        store_run_result,
    )
    from app.services.l1_assignment_service import (
        record_l1_connect,
        record_l1_failed,
        release_l1_connection,
        settle_release_if_port_held,
    )

    # The direction this call drives (issue #1496): the claim requires the row to
    # intend it, and a failure write records it (WIRE-LEDGER-5).
    intended = "ACTIVE" if action == "connect_ports" else "RELEASED"
    if claims is not None and not await claims.claim(
        db, L1ConnectionAssignment, retry_row_id, intended=intended
    ):
        return
    if action == "disconnect_ports" and not await _claimed_release_is_due(
        db,
        L1ConnectionAssignment,
        retry_row_id,
        claims,
        lambda: settle_release_if_port_held(db, res_uuid, switch_uuid, port_a, port_b),
    ):
        return

    redacted = redact_context_for_logging(context, password_keys)
    port_kwargs = {"port_a": port_a, "port_b": port_b}
    run = await create_execution_run(
        db,
        switch_uuid,
        driver_id,
        driver_sha256,
        action,
        WIRING_SYSTEM_USER,
        redacted,
        res_uuid,
        port_a,
        port_b,
        method_kwargs=port_kwargs,
        initiator=RunInitiator.WIRING,
    )
    started = datetime.now(timezone.utc)
    ok, attempts, err, result = await _run_driver_with_retry(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=port_kwargs,
        device_id=switch_uuid,
        clearance=clearance,
    )
    if ok:
        await store_run_result(
            db,
            run,
            "SUCCESS",
            output=json.dumps(result["output"], default=str) if result else None,
            started_at=started,
            completed_at=datetime.now(timezone.utc),
        )
        if action == "connect_ports":
            await record_l1_connect(db, res_uuid, switch_uuid, port_a, port_b, phys)
        else:
            await release_l1_connection(db, res_uuid, switch_uuid, port_a, port_b)
    else:
        await store_run_result(
            db,
            run,
            "FAILED",
            error=err,
            started_at=started,
            completed_at=datetime.now(timezone.utc),
        )
        await record_l1_failed(
            db,
            res_uuid,
            switch_uuid,
            port_a,
            port_b,
            attempts,
            err,
            phys,
            intended=intended,
            row_id=retry_row_id,
            claims=claims,
        )


# --- L2 layered reconcile (ADR 0009 phase 4, issue #416) ---------------------
#
# Membership is derived from the SAME recorded hops the L1 reconcile applies (option C,
# the #416 phase 4 resolution): a hop endpoint landing on a Layer 2 Switch implies that
# (switch, port) joins the reservation's VLAN on that switch's fabric, UNLESS the hop's
# other endpoint is ALSO a Layer 2 Switch, in which case the hop is an inter-switch trunk
# (assumed provisioned, no membership; membership is path-terminal only). fork_connections
# stay L1-hop-only; nothing new is recorded at save time. Unlike the legacy device-set
# resolver (_resolve_l2_switch_operations), which only saw a RESERVED device's DIRECT
# adjacency to an L2 switch, this hop walk also credits an L2 membership reached THROUGH
# intervening L1 matrix switches, since it classifies both endpoints of every recorded hop
# rather than only reserved-device adjacencies. That is the one deliberate divergence, and
# it is strictly more correct (it never misses a terminal L2 port a multi-hop path reaches).
#
# VLAN DEFINITION lifecycle (issue #442, Option B, decided 2026-08-01) is HERD-owned and
# coupled to the allocation lifecycle: create_vlan on the first built membership of a
# fabric allocation (before the first add_to_vlan per switch), delete_vlan on last-free,
# only on the switches where create_vlan reported that it created the VLAN (issue #1769).
# The definition scope is the same hop walk WITHOUT the trunk exclusion (transit switches
# need the definition to forward). Both halves live in the shared allocation-transition
# code (_define_pending_for_allocations inside _apply_l2_memberships, and the undefine in
# _release_orphaned_allocations), so the fork-save reconcile, the terminal teardown, and
# both retry channels get one implementation.


async def _derive_l2_memberships(
    wires: list[dict],
    ctx: UpstreamReader,
) -> set[tuple[str, str]]:
    """Derive the intended per-port L2 memberships from a set of recorded hops.

    Returns {(switch_device_id, switch_port)} for every hop endpoint that lands on a
    Layer 2 Switch whose opposite endpoint is not itself a Layer 2 Switch. Classifies
    each endpoint device through ctx.get_device (memoized per event), so a transport
    error or any non-200 other than a 404 while classifying (a 5xx, and since issue
    #1203 a 401 or 403) raises TransientUpstreamError and NAKs the whole message
    (Decision 7): an upstream outage must never be mistaken for "this port is not an
    L2 member".

    A protected port is never a member, whatever device is at the far end of its hop
    (BB-PROT-2): the protected ports of every switch with a candidate member are read
    through `ctx` in one `get_protected_ports` call, and a candidate the decision
    (`clear_port_operation` for `add_to_vlan`) refuses as protected is left out. A
    failed read raises ProtectedPortsUnavailable, a TransientUpstreamError, so an
    outage is never mistaken for "protected" either, which would remove a live member.
    """
    memberships: set[tuple[str, str]] = set()
    for wire in wires:
        da = str(wire.get("device_a_id"))
        pa = wire.get("port_a")
        db_dev = str(wire.get("device_b_id"))
        pb = wire.get("port_b")
        dev_a = await ctx.get_device(da)
        dev_b = await ctx.get_device(db_dev)
        if dev_a is None or dev_b is None:
            # A recorded endpoint is gone: the hop is unresolvable, so it can imply no
            # membership. The L1 reconcile parks it FAILED; L2 simply omits it.
            continue
        a_is_l2 = dev_a.get("connection_type") == "Layer 2 Switch"
        b_is_l2 = dev_b.get("connection_type") == "Layer 2 Switch"
        if a_is_l2 and b_is_l2:
            # Inter-switch trunk: assumed provisioned, contributes no membership.
            continue
        if a_is_l2 and pa is not None:
            memberships.add((da, str(pa)))
        if b_is_l2 and pb is not None:
            memberships.add((db_dev, str(pb)))
    if not memberships:
        return memberships
    protected = await ctx.get_protected_ports({switch_id for switch_id, _port in memberships})
    return {
        (switch_id, port)
        for switch_id, port in memberships
        if not isinstance(
            _wiring_port_decision("l2", "add_to_vlan", switch_id, (port,), protected), str
        )
    }


async def _derive_l2_definition_scope(
    wires: list[dict],
    ctx: UpstreamReader,
) -> set[str]:
    """Derive the VLAN-DEFINITION scope from a set of recorded hops (issue #442).

    Returns {switch_device_id} for EVERY hop endpoint that lands on a Layer 2 Switch,
    trunk hops included. The same recorded-hop walk as _derive_l2_memberships with the
    trunk exclusion deliberately dropped: the exclusion is correct for MEMBERSHIP (a
    trunk port is not an access member of the reservation's VLAN) and wrong for
    DEFINITIONS (an undefined VLAN on a trunk-transit switch forwards nothing on strict
    NOS), so the definition scope is the membership switches plus the trunk-transit
    switches. Unresolvable endpoints (a 404) are omitted exactly as in the membership
    walk; a transport error or any other non-200 while classifying raises
    TransientUpstreamError through ctx.get_device and NAKs the whole message.
    """
    scope: set[str] = set()
    for wire in wires:
        for dev_id in (str(wire.get("device_a_id")), str(wire.get("device_b_id"))):
            dev = await ctx.get_device(dev_id)
            if dev is not None and dev.get("connection_type") == "Layer 2 Switch":
                scope.add(dev_id)
    return scope


async def _run_vlan_definition_op(
    switch_id: str,
    action: str,
    vlan_id: int,
    res_uuid: uuid.UUID,
    ctx: UpstreamReader | ReleasePassReads,
    get_db_session,
) -> tuple[bool, int, str | None, bool]:
    """Drive one create_vlan/delete_vlan definition op on a switch (issue #442).

    `ctx` is the event's UpstreamReader for a create, and the release pass's
    ReleasePassReads view for a delete (issue #1358); only get_device and
    get_template are used.

    A self-contained driver session (login, action, best-effort logout) with one
    execution_run audit row for the definition action itself, result-gated through
    _run_driver_with_retry like every other L2/L3 driver site (Decision 3). Definition
    ops are rare (an allocation's first built membership, a scope growth, last-free),
    so the extra login alongside the membership loop's own session is accepted for the
    simplicity of one shared helper serving create and delete alike. Returns
    (ok, attempts, error, created); the CALLER owns the consequence of a failure (park
    the dependent membership builds for create, log-and-continue for delete).
    `created` (issue #1769) is true only for a successful create_vlan whose driver
    reported that it created the VLAN (execution_service.vlan_create_reported_created);
    it is false for a delete, a failure, and a create that found the VLAN present or
    could not tell. With in-line retries it reads the answer of the attempt that
    succeeded, so a create whose first attempt landed but answered a failure is
    reported as present by the retry and is never deleted.
    """
    from datetime import datetime, timezone

    from app.services.driver_loader import load_driver
    from app.services.execution_service import (
        build_context,
        create_execution_run,
        extract_password_keys,
        redact_context_for_logging,
        store_run_result,
        vlan_create_reported_created,
    )

    switch_uuid = uuid.UUID(switch_id)
    switch_data = await ctx.get_device(switch_id)
    template_data = (
        await ctx.get_template(switch_data.get("template_id", "")) if switch_data else None
    )
    read_failure = wiring_switch_read_failure("l2", switch_id, switch_data, template_data)
    if read_failure is not None:
        return False, 0, read_failure, False

    driver_id = uuid.UUID(switch_data["driver_id"])
    driver_sha256 = switch_data.get("driver_sha256", "unknown")
    driver_filename = switch_data.get("driver_filename", "driver.zip")
    connection_type = switch_data.get("connection_type", "Layer 2 Switch")
    context = build_context(switch_data, switch_uuid, WIRING_SYSTEM_USER, res_uuid)
    password_keys = extract_password_keys(template_data, context)
    async with get_db_session() as db:
        try:
            driver_path = await load_driver(
                db, driver_id, driver_sha256, driver_filename, connection_type
            )
        except Exception as exc:  # noqa: BLE001 - a load failure strands the op
            reason, load_attempts = _wiring_load_failure(exc, switch_id)
            return False, load_attempts, reason, False

    redacted = redact_context_for_logging(context, password_keys)
    method_kwargs = {"vlan_id": vlan_id}
    async with get_db_session() as db:
        run = await create_execution_run(
            db,
            switch_uuid,
            driver_id,
            driver_sha256,
            action,
            WIRING_SYSTEM_USER,
            redacted,
            res_uuid,
            method_kwargs=method_kwargs,
            initiator=RunInitiator.WIRING,
        )
        started = datetime.now(timezone.utc)
        login_ok, login_attempts, login_err, _lr = await _run_driver_with_retry(
            driver_path, "login", context, password_keys, device_id=switch_uuid
        )
        if not login_ok:
            err = f"driver login failed: {login_err}"
            await store_run_result(
                db,
                run,
                "FAILED",
                error=err,
                started_at=started,
                completed_at=datetime.now(timezone.utc),
            )
            return False, login_attempts, err, False
        ok, attempts, err, result = await _run_driver_with_retry(
            driver_path,
            action,
            context,
            password_keys,
            method_kwargs=method_kwargs,
            device_id=switch_uuid,
        )
        await store_run_result(
            db,
            run,
            "SUCCESS" if ok else "FAILED",
            output=json.dumps(result["output"], default=str) if ok and result else None,
            error=None if ok else err,
            started_at=started,
            completed_at=datetime.now(timezone.utc),
        )
        # Logout is best-effort: the definition outcome is already decided and recorded.
        await _run_driver_with_retry(
            driver_path, "logout", context, password_keys, device_id=switch_uuid
        )
    created = ok and action == "create_vlan" and vlan_create_reported_created(result)
    return ok, attempts, err, created


async def _undo_unrecorded_definition(
    row,
    switch_id: str,
    ctx: UpstreamReader,
    get_db_session,
    *,
    created: bool,
) -> None:
    """Drive delete_vlan for a create_vlan the define pre-pass could not record because
    the allocation `row` was released meanwhile (issue #1413).

    The release winner deletes only the switches it read in defined_switch_ids, and this
    switch was never added there, so this is the one delete it gets. It runs only when
    that create_vlan reported that it created the VLAN (`created`, issue #1769): a VLAN
    that was already on the switch, or a create whose driver could not tell, is left in
    place with one line logged with the action `vlan_define_undo_skipped_not_created`,
    and nothing else is asked. Otherwise it is judged by the
    rule the release's own deletes use (WIRE-VLAN-11): when another ACTIVE allocation now
    holds the number in the switch's current component, no delete runs. When that cannot
    be judged (TransientUpstreamError from the fabric lookup) no delete runs and one line
    is logged with the action `vlan_define_undo_unjudged`. A failed delete is logged and
    the definition lingers, as with a release's failed delete. Anything else raised
    propagates, as from the create before it.
    """
    from app.services.vlan_service import FabricResolver, find_superseding_allocation

    if not created:
        logger.info(
            "Not undoing create_vlan for VLAN %d on switch %s (allocation %s released "
            "meanwhile): the driver did not report that it created the VLAN, so it is "
            "left in place",
            row.vlan_id,
            switch_id,
            row.id,
            extra={
                "action": "vlan_define_undo_skipped_not_created",
                "vlan_assignment_id": str(row.id),
            },
        )
        return
    try:
        async with get_db_session() as db:
            winner = await find_superseding_allocation(db, row, [switch_id], FabricResolver())
    except TransientUpstreamError as exc:
        logger.error(
            "Not undoing create_vlan for VLAN %d on switch %s (allocation %s released "
            "meanwhile): supersession could not be judged (%s); the definition lingers",
            row.vlan_id,
            switch_id,
            row.id,
            type(exc).__name__,
            extra={
                "action": "vlan_define_undo_unjudged",
                "error_class": type(exc).__name__,
                "vlan_assignment_id": str(row.id),
            },
        )
        return
    if winner is not None:
        logger.warning(
            "Not undoing create_vlan for VLAN %d on switch %s: allocation %s now holds "
            "the number in the switch's component",
            row.vlan_id,
            switch_id,
            winner,
        )
        return
    ok, _attempts, err, _created = await _run_vlan_definition_op(
        switch_id, "delete_vlan", row.vlan_id, row.reservation_id, ctx, get_db_session
    )
    if not ok:
        logger.error(
            "delete_vlan undoing VLAN %d on switch %s (allocation %s released meanwhile) "
            "failed: %s; the empty VLAN definition lingers on the switch",
            row.vlan_id,
            switch_id,
            row.id,
            err,
        )


async def _define_pending_for_allocations(
    allocation_ids: set,
    ctx: UpstreamReader,
    get_db_session,
) -> dict[str, tuple[int, str]]:
    """Drive create_vlan on every scope switch not yet defined, per allocation (issue #442).

    The define half of the shared allocation-transition step: for each ACTIVE
    allocation, the pending set is switch_device_ids (the transit-inclusive definition
    scope) minus defined_switch_ids, so a transit-only switch is defined even though it
    never gains a membership, and a switch whose earlier create failed is re-attempted
    on the next apply. A gated success appends the switch to defined_switch_ids, and to
    created_switch_ids only when the driver reported that it created the VLAN (issue
    #1769); create_vlan against an already-defined VLAN is REQUIRED to succeed (the
    documented driver idempotency contract), which is what makes this convergence loop
    safe under redelivery and concurrent list updates. A switch already in
    defined_switch_ids is not pending, so a redelivered or retried define drives no
    second create_vlan there and cannot change what the first one recorded. Returns
    {switch_id: (attempts, error)} for the failures; the caller parks that switch's
    dependent membership builds (no new row type, per the #442 decision) and a
    transit-only failure is only loudly logged here (there is no membership row to
    park; the pending set keeps it retried).

    Issue #1413: the success is recorded through vlan_service.record_allocation_defined,
    under the allocation's row lock and only while it is ACTIVE. When the allocation was
    released after this pass read it, the switch is not recorded; the create just made
    is undone by _undo_unrecorded_definition when its driver reported that it created
    the VLAN (and left in place otherwise), the rest of that allocation's pending
    switches are not defined, and each of them, the undone one included, is returned as
    a failure with attempts 0 and JOIN_LOST_ALLOCATION_RELEASED, so the caller parks
    the joins on those switches instead of driving them on the released number. Joins
    on the allocation's switches that were already defined are not failures here: they
    are still driven on that number, and each loses at the join's guard and is undone
    like any lost join (_undo_lost_join).
    """
    from app.models.vlan_assignment import VlanAssignment
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.vlan_service import record_allocation_defined

    failures: dict[str, tuple[int, str]] = {}
    nil = uuid.UUID(int=0)
    for va_id in allocation_ids:
        va_uuid = va_id if isinstance(va_id, uuid.UUID) else uuid.UUID(str(va_id))
        if va_uuid == nil:
            continue
        async with get_db_session() as db:
            row = (
                await db.execute(
                    select(VlanAssignment).where(
                        VlanAssignment.id == va_uuid,
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            continue
        pending = [
            str(s)
            for s in (row.switch_device_ids or [])
            if str(s) not in {str(d) for d in (row.defined_switch_ids or [])}
        ]
        for index, switch_id in enumerate(pending):
            ok, attempts, err, created = await _run_vlan_definition_op(
                switch_id, "create_vlan", row.vlan_id, row.reservation_id, ctx, get_db_session
            )
            if ok:
                async with get_db_session() as db:
                    recorded = await record_allocation_defined(
                        db, va_uuid, switch_id, created=created
                    )
                if recorded:
                    continue
                # Issue #1413: the allocation was released after this pass read it, so
                # the switch is not added to a RELEASED row (whose release winner has
                # already chosen the switches it deletes from). Undo this create, and
                # park the joins of this switch and of every switch of the allocation
                # not yet defined, rather than drive them on the released number (joins
                # on switches already defined are still driven, lose at the join's
                # guard, and are undone).
                not_defined = pending[index:]
                for parked in not_defined:
                    failures[parked] = (0, JOIN_LOST_ALLOCATION_RELEASED)
                logger.warning(
                    "create_vlan for VLAN %d on switch %s lost to the release of "
                    "allocation %s (reservation %s); undoing it and parking the joins "
                    "of switches %s",
                    row.vlan_id,
                    switch_id,
                    va_uuid,
                    row.reservation_id,
                    not_defined,
                    extra={
                        "action": "vlan_define_lost_to_release",
                        "vlan_assignment_id": str(va_uuid),
                        "switch_ids": not_defined,
                    },
                )
                await _undo_unrecorded_definition(
                    row, switch_id, ctx, get_db_session, created=created
                )
                break
            else:
                failures[switch_id] = (attempts, err or "create_vlan failed")
                logger.error(
                    "create_vlan for VLAN %d failed on switch %s (allocation %s, "
                    "reservation %s): %s; dependent membership builds on this switch "
                    "are parked FAILED and retryable",
                    row.vlan_id,
                    switch_id,
                    va_uuid,
                    row.reservation_id,
                    err,
                )
    return failures


async def _refresh_allocation_scopes(
    reservation_id: str,
    scope: set[str],
    get_db_session,
    resolver=None,
) -> list[uuid.UUID]:
    """Stamp the current transit-inclusive definition scope onto the reservation's
    ACTIVE allocations, grouped by connected component (issues #442, #1003). Returns
    their ids.

    switch_device_ids is REPLACED with the scope switches that sit in the allocation's
    component on the CURRENT cabling graph: a scope switch belongs to an allocation
    when its current fabric id equals the current fabric id of any of the allocation's
    anchor switches (switch_device_ids plus defined_switch_ids) or the allocation's
    stored fabric id. The stored id alone is never the test (issue #1003): a cable
    change re-keys a component, and comparing against the stale id would empty the
    scope and lose the allocation's position. A switch that left the scope keeps its
    definition (defined_switch_ids is untouched here) and is undefined at last-free,
    the accepted bounded lingering. A fabric lookup that cannot be answered raises
    TransientUpstreamError (fail closed, no stand-in fabric).
    """
    from app.models.vlan_assignment import VlanAssignment
    from app.services.vlan_service import FabricResolver, allocation_anchor_switches

    resolver = resolver if resolver is not None else FabricResolver()
    async with get_db_session() as db:
        rows = (
            (
                await db.execute(
                    select(VlanAssignment).where(
                        VlanAssignment.reservation_id == uuid.UUID(reservation_id),
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return []

        fabric_of: dict[str, uuid.UUID] = {}
        for sid in scope:
            fabric_of[sid] = await resolver.fabric_of(sid)

        for row in rows:
            keys = {row.fabric_id}
            for anchor in allocation_anchor_switches(row):
                keys.add(await resolver.fabric_of(anchor))
            new_scope = sorted(s for s, f in fabric_of.items() if f in keys)
            if set(new_scope) != {str(s) for s in (row.switch_device_ids or [])}:
                row.switch_device_ids = new_scope
        await db.commit()
        return [row.id for row in rows]


async def _resolve_add_allocations(
    reservation_id: str,
    add_switch_ports: set[tuple[str, str]],
    get_db_session,
    resolver=None,
    *,
    refused: dict[str, str] | None = None,
) -> dict[str, tuple[uuid.UUID, int]]:
    """Resolve (vlan_assignment_id, vlan_id) per switch for the components gaining a member.

    Groups the switches that have at least one ADD by their CURRENT fabric id (the
    connected-component key cabling computes on the current graph) and resolves one
    allocation per group through find_or_assign_allocation, which reuses this
    reservation's allocation that reaches the component and otherwise allocates a
    number no other live allocation in reach holds (issue #1003). Allocation happens
    on a component's FIRST built membership (ADR 0009 Decision 4): only switches with
    an add are grouped, so a component with no add allocates nothing here. A NEW
    allocation is seeded with the add switches as its switch_device_ids; the reconcile
    then stamps the transit-inclusive definition scope over it via
    _refresh_allocation_scopes before the define pre-pass reads it (issue #442). The
    retry channel resolves through here with no wires in hand, so its allocations keep
    the add-switch seed until the next fork-driven reconcile widens them.

    Fail closed (issue #1003): a fabric lookup that cannot be answered raises
    TransientUpstreamError, which NAKs the reconcile, leaves the retry tick's rows
    FAILED, and answers 503 on the manual retry. Nothing is allocated.

    A component that is assigned no number (vlan_service.ALLOCATION_REFUSALS) raises too
    when `refused` is None, the reconcile: its event is dead-lettered (WIRE-VLAN-3) or
    redelivered. The retry passes a dict (issue #2190): each switch of such a component
    is added to it with the refusal's fixed row reason and is absent from the answer, and
    the reservation's other components are still resolved.
    """
    from app.services.vlan_service import (
        ALLOCATION_REFUSALS,
        FabricResolver,
        find_or_assign_allocation,
    )

    resolver = resolver if resolver is not None else FabricResolver()
    switch_ids = sorted({sid for sid, _port in add_switch_ports})
    switch_fabric: dict[str, uuid.UUID] = {}
    for sid in switch_ids:
        switch_fabric[sid] = await resolver.fabric_of(sid)

    fabric_switches: dict[uuid.UUID, list[str]] = {}
    for sid, fid in switch_fabric.items():
        fabric_switches.setdefault(fid, []).append(sid)

    fabric_alloc: dict[uuid.UUID, tuple[uuid.UUID, int]] = {}
    async with get_db_session() as db:
        for fid, sids in fabric_switches.items():
            try:
                fabric_alloc[fid] = await find_or_assign_allocation(
                    db, reservation_id, fid, sids, resolver
                )
            except ALLOCATION_REFUSALS as exc:
                if refused is None:
                    raise
                refused.update(dict.fromkeys(sids, exc.row_reason))

    return {sid: fabric_alloc[fid] for sid, fid in switch_fabric.items() if fid in fabric_alloc}


async def _vlan_ids_for(
    vlan_assignment_ids: set[uuid.UUID],
    get_db_session,
) -> dict[uuid.UUID, int]:
    """Map vlan_assignment_id -> vlan_id (for driving remove_from_vlan on a leave).

    A leave reads its VLAN number from the allocation its membership row already points
    at, ACTIVE or RELEASED alike (a RELEASED allocation still carries the number the
    hardware was configured with), so the driver call names the right VLAN.
    """
    from app.models.vlan_assignment import VlanAssignment

    if not vlan_assignment_ids:
        return {}
    async with get_db_session() as db:
        rows = (
            (
                await db.execute(
                    select(VlanAssignment).where(VlanAssignment.id.in_(vlan_assignment_ids))
                )
            )
            .scalars()
            .all()
        )
    return {row.id: row.vlan_id for row in rows}


async def _release_orphaned_allocations(
    vlan_assignment_ids: Iterable[uuid.UUID],
    get_db_session,
    ctx: UpstreamReader,
    *,
    reservation_wide: bool = False,
) -> None:
    """Release each vlan_assignment that no ACTIVE and no FAILED membership names
    (Decision 4, WIRE-VLAN-4), then undefine the freed VLAN on each switch it was defined
    on (issue #442).

    `reservation_wide` is passed only by _release_reservation_orphaned_allocations
    (issue #1497, ADR 0018 D11): the guarded release then also requires that
    vlan_service.held_by_a_failed_membership is false for the allocation, and an allocation
    that fails that guard in the UPDATE is a lost race like any other.

    Runs AFTER the whole membership pass (removes and adds both applied), so a port moved
    to a different port on the same fabric leaves the fabric with one member and its
    allocation intact; only a fabric whose last member truly left is freed.

    The release itself is a compare-and-swap (issue #1357) through
    vlan_service.release_allocation_if_orphaned: one guarded UPDATE that matches only
    while the row is ACTIVE with no ACTIVE membership and no FAILED membership naming it
    (vlan_service.named_by_a_failed_membership, WIRE-VLAN-4). An allocation such a row
    names when this pass reads it is kept with one INFO line, action
    `vlan_release_held_for_failed_row`, and no delete_vlan; it is released by the pass
    that settles the row (a removal of the reconcile, the teardown, or the retry; a
    supersession), or by a later reservation-wide check. Two callers can reach one
    allocation at once (a reservation's L2 apply tail and the retry channels' release
    of superseded rows); the one that loses the swap logs the fixed action
    `vlan_release_lost_race`, drives no delete_vlan, and the pass goes on with the next
    allocation. A row that is not ACTIVE when first read is skipped silently, as before.

    The undefine half of the shared allocation-transition step (issue #442, Option B):
    on last-free, delete_vlan runs per switch in defined_switch_ids (what create_vlan
    provably defined, never the raw scope) that is also in created_switch_ids (issue
    #1769: where the driver reported that its create_vlan created the VLAN). A switch
    where the VLAN was already present, or where the driver could not tell, is never
    asked to delete it: it stays listed in defined_switch_ids, and one line is logged
    with the action `vlan_delete_skipped_not_created` and its `switch_ids`. An
    allocation with no such switch asks cabling nothing and drives no delete. Below,
    "the delete targets" are the switches in both lists. Guards, per the decision:

      - Reuse race: skipped entirely when another ACTIVE allocation now holds the same
        vlan_id in the CURRENT connected component of any of the delete targets:
        the number was re-allocated by the time the delete would run, so deleting would
        strip the newer reservation's definition (the #424 supersession rule, applied to
        definitions). The winner's own define pass is idempotent. Reachability is judged
        on the current cabling graph through vlan_service.find_superseding_allocation,
        the rule allocation uses (issue #1065), never by comparing stored fabric ids.
      - Unjudgeable: when cabling cannot answer a fabric lookup (TransientUpstreamError)
        supersession cannot be ruled out, so no delete runs for that allocation, its
        switches stay in defined_switch_ids, and the pass continues with the next
        allocation. The error is not re-raised: the row is already RELEASED, so a NAK
        would not re-drive this delete, and raising would leave every later orphaned
        allocation in the set unreleased.
      - Delete-failure: log-and-continue with a loud line. The allocation row is already
        RELEASED (allocation lifecycle is a database decision, never coupled to hardware
        cleanup) and bounded lingering of an empty VLAN definition is accepted; there is
        deliberately no free-after-delete state and no parked row.
      - Upstream failure (issue #1209): when a delete cannot start because the switch
        or template read fails (inventory answered anything but the record or a 404: a
        5xx, a 401 or 403 during an INTERNAL_API_TOKEN rotation, a malformed body; or
        could not be reached), _run_vlan_definition_op raises TransientUpstreamError
        before any driver call, and the remaining deletes of THAT allocation are not
        attempted. Only the switches whose delete succeeded before it leave
        defined_switch_ids; the failing switch and every switch not yet tried
        stay listed, because their definition may still be on the switch. One line is
        logged with the action `vlan_delete_upstream_failed` and the exception's class
        name only (its text can carry upstream detail), and the pass continues with the
        next allocation. The error is not re-raised for the same reasons as the
        unjudged case; nothing re-drives these deletes (a limit by decision, like the
        unjudged skip). The failed read is remembered for the rest of THIS pass only
        (issue #1358, a ReleasePassReads view built per call), so a later allocation
        defined on the same switch (or one sharing its template) is stopped at once
        with its own line and no second inventory request: an outage costs one read
        timeout per switch per pass, not one per allocation. A failure seen before the
        pass started, by an apply or by another reservation in the same retry tick,
        is never consulted, and the next pass reads again.

    Any other exception (a database error from a session, a commit, or an execution run
    write; an inventory record missing a field the driver load needs) is not caught
    here and propagates to the caller, as everywhere else in this module: it is not
    specific to one allocation.
    """
    from app.models.vlan_assignment import VlanAssignment
    from app.services.l2_membership_service import count_active_memberships_for_vlan
    from app.services.vlan_service import (
        FabricResolver,
        find_superseding_allocation,
        named_by_a_failed_membership,
        release_allocation_if_orphaned,
        trim_allocation_definitions,
    )

    resolver = FabricResolver()
    # Issue #1358: this pass's own memory of failed inventory reads, empty on every call.
    reads = ReleasePassReads(ctx)
    for va_id in vlan_assignment_ids:
        async with get_db_session() as db:
            if await count_active_memberships_for_vlan(db, va_id) > 0:
                continue
            row = (
                await db.execute(
                    select(VlanAssignment).where(
                        VlanAssignment.id == va_id,
                        VlanAssignment.status == "ACTIVE",
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                continue
            named = (
                await db.execute(
                    select(VlanAssignment.id).where(
                        VlanAssignment.id == va_id, named_by_a_failed_membership()
                    )
                )
            ).first()
            if named is not None:
                # WIRE-VLAN-4: a FAILED membership row (a removal owed, or a pending
                # join) names this allocation, so it stays ACTIVE; the guarded release
                # re-checks it.
                logger.info(
                    "Kept VLAN allocation %s (VLAN %d): a FAILED membership row names it",
                    va_id,
                    row.vlan_id,
                    extra={
                        "action": "vlan_release_held_for_failed_row",
                        "vlan_assignment_id": str(va_id),
                    },
                )
                continue
            released = await (
                release_allocation_if_orphaned(db, va_id, reservation_wide=True)
                if reservation_wide
                else release_allocation_if_orphaned(db, va_id)
            )
            if not released:
                # Issue #1357: the row changed between the reads above and the guarded
                # write (another pass released it, a membership joined it, or a failure
                # was recorded on it, WIRE-VLAN-4; on the reservation-wide check, #1497,
                # also a join of its reservation that failed since). The winner owns
                # whatever comes next; this pass drives nothing for it.
                logger.info(
                    "Skipped releasing VLAN allocation %s: it was released, joined, or "
                    "held by a concurrent writer after the orphan check",
                    va_id,
                    extra={
                        "action": "vlan_release_lost_race",
                        "vlan_assignment_id": str(va_id),
                    },
                )
                continue
            # Re-read after the claim: the delete pass works from the row as it stood
            # when this pass released it, not from the copy loaded before the write.
            await db.refresh(row)
            logger.info("Released orphaned VLAN allocation %s (last membership left)", va_id)

        # Issue #1769: delete only where HERD created the VLAN. A switch defined but not
        # created (the VLAN was already there, or the driver could not tell) keeps it.
        created = {str(s) for s in (row.created_switch_ids or [])}
        listed = [str(s) for s in (row.defined_switch_ids or [])]
        targets = [s for s in listed if s in created]
        left_in_place = [s for s in listed if s not in created]
        if left_in_place:
            logger.info(
                "Leaving VLAN %d on switches %s (allocation %s, reservation %s): HERD's "
                "create_vlan did not report creating it there",
                row.vlan_id,
                left_in_place,
                row.id,
                row.reservation_id,
                extra={
                    "action": "vlan_delete_skipped_not_created",
                    "vlan_assignment_id": str(row.id),
                    "switch_ids": left_in_place,
                },
            )
        if not targets:
            continue

        try:
            async with get_db_session() as db:
                winner = await find_superseding_allocation(db, row, targets, resolver)
        except TransientUpstreamError as exc:
            logger.error(
                "Skipping delete_vlan for VLAN %d (allocation %s, reservation %s): "
                "supersession could not be judged (%s); the definition lingers on "
                "switches %s",
                row.vlan_id,
                row.id,
                row.reservation_id,
                exc,
                targets,
                extra={"action": "vlan_delete_unjudged"},
            )
            continue
        if winner is not None:
            logger.warning(
                "Skipping delete_vlan for VLAN %d: the number was re-allocated in the "
                "current component of switches %s (allocation %s superseded by %s) by "
                "the time the delete would run",
                row.vlan_id,
                targets,
                row.id,
                winner,
            )
            continue

        remaining: list[str] = []
        for index, switch_id in enumerate(targets):
            try:
                ok, _attempts, err, _created = await _run_vlan_definition_op(
                    switch_id, "delete_vlan", row.vlan_id, row.reservation_id, reads, get_db_session
                )
            except TransientUpstreamError as exc:
                # Issue #1209: this allocation only. The switch read failed before any
                # driver call, so this switch and the ones not yet tried keep their
                # definition and stay listed; deletes that already succeeded are trimmed
                # below. Class name only: the error text can carry upstream detail.
                not_reached = targets[index:]
                remaining.extend(not_reached)
                logger.error(
                    "Skipping delete_vlan for VLAN %d on switches %s (allocation %s, "
                    "reservation %s): an upstream read failed (%s); the definition may "
                    "linger on those switches and nothing re-drives the delete",
                    row.vlan_id,
                    not_reached,
                    row.id,
                    row.reservation_id,
                    type(exc).__name__,
                    extra={
                        "action": "vlan_delete_upstream_failed",
                        "error_class": type(exc).__name__,
                        "vlan_assignment_id": str(row.id),
                        "reservation_id": str(row.reservation_id),
                        "vlan_id": row.vlan_id,
                        "switch_ids": not_reached,
                    },
                )
                break
            if ok:
                continue
            remaining.append(switch_id)
            logger.error(
                "delete_vlan for VLAN %d failed on switch %s (allocation %s, "
                "reservation %s): %s; the empty VLAN definition lingers on the switch "
                "(log-and-continue, allocation already RELEASED)",
                row.vlan_id,
                switch_id,
                row.id,
                row.reservation_id,
                err,
            )
        if remaining != targets:
            # Issue #1413: remove what was deleted from the list as it stands now, under
            # the row lock, never overwrite it with this pass's copy.
            async with get_db_session() as db:
                await trim_allocation_definitions(
                    db, row.id, [s for s in targets if s not in remaining]
                )


async def _release_reservation_orphaned_allocations(
    reservation_id: str,
    ctx: UpstreamReader,
    get_db_session,
) -> None:
    """The reservation-wide allocation check (issue #1497, ADR 0018 D11).

    _apply_l2_memberships checks only the allocations its own removes touched, and only
    when it reaches its last statement. A pass that raises after removing a membership
    on one switch (a switch or template read for the next switch failing) leaves that
    membership's allocation ACTIVE with no member, and the redelivered pass no longer
    sees the removed membership, so no later pass would touch the allocation. So this
    check runs, in addition to the per-pass one, over every ACTIVE allocation of the
    reservation: at the end of every full L2 reconcile (_reconcile_l2_memberships; in
    its no-delta early return before the scope refresh and the define step), at the
    end of the terminal teardown's L2 step (_teardown_from_ledgers, also when it finds
    no L2 row), and, on a frozen reservation, after each retry pass's apply of the
    reservation's L2 rows (wiring_retry_service._apply_l2_reservation, also when that
    apply raised an Exception, but for one other than TransientUpstreamError from an
    apply that had joins to drive), since no reconcile or teardown follows a retry of an
    ended reservation.

    An allocation is released when no ACTIVE membership references it and
    vlan_service.held_by_a_failed_membership is false: no FAILED membership of the
    reservation names it; on a reservation that is not frozen, the reservation has no
    FAILED membership that is intended ACTIVE or owes the removal of a lost join's add
    (JOIN_UNDO_PENDING_REMOVAL, issue #1413); and none of its FAILED intended-ACTIVE
    memberships holds a live drive claim (a retry pass that claimed it before the
    freeze may still land its join, the case the teardown leaves alone,
    WIRE-TEARDOWN-6). The candidates are one read
    (vlan_service.reservation_orphaned_allocations); the release is the
    compare-and-swap of WIRE-VLAN-4 through _release_orphaned_allocations and
    release_allocation_if_orphaned, which takes the allocation's row lock before its
    guarded UPDATE, as every release does (issue #1413), re-checks both conditions in
    that UPDATE, and drives delete_vlan for the winner. A join of the reservation with
    no FAILED row (a first join in flight) is not seen; it loses at the join's guard
    (record_l2_membership_active). A read that fails raises before anything is
    released (fail closed): the reconcile's or teardown's message is redelivered, and
    on a retry pass the exception is handled as one from that reservation's apply (the
    tick goes on with the next reservation, the manual channel raises it).
    """
    from app.services.vlan_service import reservation_orphaned_allocations

    async with get_db_session() as db:
        candidates = await reservation_orphaned_allocations(db, reservation_id)
    if candidates:
        await _release_orphaned_allocations(candidates, get_db_session, ctx, reservation_wide=True)


async def _join_switch_ports(
    db,
    adds: list[dict],
    driver_path: str,
    context: dict,
    password_keys: set,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    res_uuid: uuid.UUID,
    *,
    claims: "WiringRowClaims | None",
    clearances: dict[tuple[str, str], PortClearance],
    holds: "ParkHolds | None",
) -> set[uuid.UUID]:
    """The joins of one switch in `_apply_l2_memberships`, in its logged-in session: each
    port not already ACTIVE is joined. Answers the allocations the gate released a pending
    join from, for that apply's check of emptied allocations."""
    from app.services.l2_membership_service import (
        is_membership_active,
        settle_pending_join_beside_an_active_row,
    )
    from app.services.wiring_claim import write_guard

    settled: set[uuid.UUID] = set()
    for a in adds:
        if await is_membership_active(db, res_uuid, switch_uuid, a["port"]):
            # Issue #2176: a retried row whose port joined on another allocation
            # since the retry read it is settled here, not left to be selected
            # again; the row itself found ACTIVE is left as it is.
            if a.get("row_id") is not None:
                async with write_guard(db, L2PortAssignment, a.get("row_id"), claims) as writable:
                    if writable:
                        freed = await settle_pending_join_beside_an_active_row(db, a.get("row_id"))
                        if freed is not None:
                            settled.add(freed)
            continue
        await _apply_one_vlan_action(
            db,
            "add_to_vlan",
            driver_path,
            context,
            password_keys,
            switch_uuid,
            driver_id,
            driver_sha256,
            res_uuid,
            a["port"],
            a["vlan_id"],
            a["vlan_assignment_id"],
            retry_row_id=a.get("row_id"),
            claims=claims,
            clearance=clearances.get((str(a["switch_device_id"]), a["port"])),
            holds=holds,
        )
    return settled


async def _apply_l2_memberships(
    reservation_id: str,
    removes: list[dict],
    adds: list[dict],
    ctx: UpstreamReader,
    get_db_session,
    define_allocation_ids: set | None = None,
    claims: "WiringRowClaims | None" = None,
    parks: "RemovalParks | None" = None,
    holds: "ParkHolds | None" = None,
) -> None:
    """Apply an L2 membership reconcile: leave the removed ports, then join the added ones.

    `removes`/`adds` are dicts with switch_device_id, port, vlan_assignment_id, vlan_id.
    Per switch: login once, drive remove_from_vlan for each removed membership still
    believed live (membership_needs_remove gate), then add_to_vlan for each added
    membership not already ACTIVE (is_membership_active gate; a retried pending join it
    gates out beside an ACTIVE row on another allocation is settled there, issue #2176),
    then logout. Every driver
    call is result-gated through _run_driver_with_retry (Decision 3). A success flips the
    ledger (release_l2_membership on a leave, record_l2_membership_active on a join); an
    exhausted retry lands a FAILED row tagged with its direction (issue #369) and the pass
    continues (Decision 6, never NAKs). A switch that cannot be driven parks its adds and
    still-live removes FAILED. After the whole pass, an allocation its removes named that
    no ACTIVE and no FAILED membership names any more is released (allocation lifecycle
    coupling, Decision 4, WIRE-VLAN-4). This one apply is
    shared by the reconcile, the terminal teardown, and both retry channels, which is
    exactly why the issue #442 VLAN-definition lifecycle lives here and in the
    orphan-release step it ends with, not in any single caller:

      - Define pre-pass: before any membership op, create_vlan runs for every pending
        (allocation, switch) in scope via _define_pending_for_allocations, over the
        allocations referenced by the adds plus `define_allocation_ids` (the reconcile
        passes the reservation's ACTIVE allocations so transit-only scope growth
        defines too; retries and teardown pass nothing extra). Running the whole
        pre-pass first trivially preserves the define-before-first-add ordering per
        switch. A create failure parks that switch's adds FAILED intended ACTIVE with
        the create error (the membership ledger row is the parking spot, no new row
        type) and their driver calls are skipped; removes are unaffected (a switch
        with a live membership was necessarily already defined). A switch whose
        definition lost to a release of its allocation (issue #1413) parks its adds
        the same way, under JOIN_LOST_ALLOCATION_RELEASED with no prefix.
      - Undefine: _release_orphaned_allocations drives delete_vlan on last-free.

    `row_id` in a membership dict (issue #814; per op since issue #2125) is set ONLY by
    the retry channels, which call this per reservation: the id of the FAILED membership
    row that channel loaded and built this op from, and every failure write and the
    per-action claim of that op go through that row (record_l2_failed's row-identity
    compare-and-swap) instead of the key-based upsert. Each op names its own row, so a
    port with live rows on two allocations (an owed removal beside a join, issue #2132)
    has each op's claim and failure written on the row of that op's allocation, never
    on the port's other row.
    That upsert matches only non-RELEASED rows, so a retry whose rows were flipped
    ACTIVE and then RELEASED while its driver call was in flight used to find nothing
    and INSERT a fresh FAILED intended-ACTIVE zombie row for a membership the
    reservation no longer intends. The reconcile path passes nothing and keeps the
    upsert (a join after a release is a legitimate re-add).

    `claims` (issue #817) is the retry pass's per-row claim ledger, passed together with
    those row ids: each retried row is claimed by a compare-and-swap on `claimed_until`
    immediately before its own driver call, so the manual channel and the background tick
    can never drive one row at once. The reconcile passes neither; its joins claim their row.

    `parks` (issue #1823) is passed only by the wiring_changed reconcile: the stale
    FAILED joins it settles (WIRE-STALE-2), keyed by (switch_id, port, allocation id).
    Each is parked and held (`wiring_claim.RemovalParks.park`) at its own step on its
    switch, right before its membership_needs_remove gate (after the define pre-pass,
    the switch's login, and the removes before it, or right before the failure write on
    a switch that cannot be driven or whose login failed). A declined park drives and
    writes nothing for that remove, and its allocation joins the emptied-allocation
    check only through another remove of the pass (the caller's reservation-wide check
    still covers it).

    `holds` (issue #1823) is passed only by the terminal teardown, whose parks ran
    before this apply: at the start of each switch, before its reads, the holds of the
    rows on that switch and the switches not started yet are renewed for this switch's
    walk (`wiring_claim.ParkHolds.renew`, `switch_walk_budget` of its login, removes,
    adds with their possible undo, and logout), and a remove whose row the renewal
    found no longer held by this pass (`ParkHolds.is_lost`) is treated as a declined
    park.
    """
    from datetime import datetime, timezone

    from app.services.driver_loader import load_driver
    from app.services.execution_service import (
        build_context,
        create_execution_run,
        extract_password_keys,
        redact_context_for_logging,
        store_run_result,
    )
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        membership_needs_remove,
        membership_owes_undo,
        record_l2_failed,
    )
    from app.services.wiring_claim import park_planned, switch_walk_budget

    res_uuid = uuid.UUID(reservation_id)
    # The allocations of the pending joins the join gate below released (issue #2176).
    settled_allocations: set[uuid.UUID] = set()

    def _retry_id(op: dict) -> uuid.UUID | None:
        # Issue #2125: the row this op was built from, never a lookup by (switch, port).
        return op.get("row_id")

    def _park_key(r: dict) -> tuple[str, str, str]:
        return (str(r["switch_device_id"]), r["port"], str(r["vlan_assignment_id"]))

    async def _may_remove(db, r: dict) -> bool:
        return await park_planned(parks, db, _park_key(r), holds=holds, model=L2PortAssignment)

    # Issue #1413: a port whose row still owes the removal of a lost join's add from a
    # released number gets no add, no define, and no build write here: its row cannot
    # move to a new allocation until that removal succeeds (the release-direction retry
    # drives it, and the build retry then re-allocates the row).
    if adds:
        async with get_db_session() as db:
            owed = [
                a
                for a in adds
                if await membership_owes_undo(
                    db, res_uuid, uuid.UUID(str(a["switch_device_id"])), a["port"]
                )
            ]
        if owed:
            logger.info(
                "Deferring %d L2 join(s) of reservation %s: each row still owes the "
                "removal of a lost join's add",
                len(owed),
                reservation_id,
                extra={"action": "l2_join_deferred_for_owed_undo"},
            )
            adds = [a for a in adds if a not in owed]

    # Protected ports (BB-PROT-3): one read for every switch with an add, before the
    # define pre-pass and any driver call; an add naming a protected port is parked.
    add_clearances: dict[tuple[str, str], PortClearance] = {}
    if adds:
        protected = await ctx.get_protected_ports({str(a["switch_device_id"]) for a in adds})
        refused_adds: list[tuple[dict, str]] = []
        for a in adds:
            decision = _wiring_port_decision(
                "l2", "add_to_vlan", str(a["switch_device_id"]), (a["port"],), protected
            )
            if isinstance(decision, str):
                refused_adds.append((a, decision))
            else:
                add_clearances[(str(a["switch_device_id"]), a["port"])] = decision
        if refused_adds:
            async with get_db_session() as db:
                for a, reason in refused_adds:
                    if await _refusal_leaves_row(
                        db, L2PortAssignment, res_uuid, a["switch_device_id"], port=a["port"]
                    ):
                        _log_refusal_left_row("l2", a["switch_device_id"], res_uuid)
                        continue
                    await record_l2_failed(
                        db,
                        res_uuid,
                        a["vlan_assignment_id"],
                        uuid.UUID(str(a["switch_device_id"])),
                        a["port"],
                        0,
                        reason,
                        intended="ACTIVE",
                        row_id=_retry_id(a),
                        claims=claims,
                    )
            refused_ids = {id(a) for a, _reason in refused_adds}
            adds = [a for a in adds if id(a) not in refused_ids]

    define_ids = {uuid.UUID(str(a["vlan_assignment_id"])) for a in adds}
    define_ids.update(uuid.UUID(str(v)) for v in (define_allocation_ids or ()) if v is not None)
    define_failures = (
        await _define_pending_for_allocations(define_ids, ctx, get_db_session) if define_ids else {}
    )
    if define_failures:
        parked_adds = [a for a in adds if str(a["switch_device_id"]) in define_failures]
        adds = [a for a in adds if str(a["switch_device_id"]) not in define_failures]
        async with get_db_session() as db:
            for a in parked_adds:
                attempts, err = define_failures[str(a["switch_device_id"])]
                park_error = (
                    err
                    if err.startswith(WIRING_UNRESOLVABLE_REASON)
                    or err == JOIN_LOST_ALLOCATION_RELEASED
                    else f"create_vlan failed: {err}"
                )
                await record_l2_failed(
                    db,
                    res_uuid,
                    a["vlan_assignment_id"],
                    uuid.UUID(str(a["switch_device_id"])),
                    a["port"],
                    attempts,
                    park_error,
                    intended="ACTIVE",
                    row_id=_retry_id(a),
                    claims=claims,
                )

    removes_by_switch: dict[str, list[dict]] = {}
    adds_by_switch: dict[str, list[dict]] = {}
    for r in removes:
        removes_by_switch.setdefault(str(r["switch_device_id"]), []).append(r)
    for a in adds:
        adds_by_switch.setdefault(str(a["switch_device_id"]), []).append(a)

    switch_ids = list({*removes_by_switch.keys(), *adds_by_switch.keys()})
    for index, switch_id in enumerate(switch_ids):
        switch_uuid = uuid.UUID(switch_id)
        switch_removes = removes_by_switch.get(switch_id, [])
        switch_adds = adds_by_switch.get(switch_id, [])
        if holds is not None:
            await holds.renew(
                get_db_session,
                L2PortAssignment,
                switch_ids[index:],
                switch_walk_budget(2 + len(switch_removes) + 2 * len(switch_adds)),
            )

        switch_data = await ctx.get_device(switch_id)
        template_data = (
            await ctx.read_template(switch_data.get("template_id", "")) if switch_data else None
        )
        load_error = wiring_switch_read_failure("l2", switch_id, switch_data, template_data)
        load_attempts = 0

        context: dict = {}
        password_keys: set = set()
        driver_id = None
        driver_sha256 = "unknown"
        driver_path = None
        if load_error is None:
            driver_id = uuid.UUID(switch_data["driver_id"])
            driver_sha256 = switch_data.get("driver_sha256", "unknown")
            driver_filename = switch_data.get("driver_filename", "driver.zip")
            connection_type = switch_data.get("connection_type", "Layer 2 Switch")
            context = build_context(switch_data, switch_uuid, WIRING_SYSTEM_USER, res_uuid)
            password_keys = extract_password_keys(template_data, context)
            async with get_db_session() as db:
                try:
                    driver_path = await load_driver(
                        db, driver_id, driver_sha256, driver_filename, connection_type
                    )
                except Exception as exc:  # noqa: BLE001 - a load failure strands the ops
                    load_error, load_attempts = _wiring_load_failure(exc, switch_id)

        if load_error is not None or driver_path is None:
            async with get_db_session() as db:
                for a in switch_adds:
                    await record_l2_failed(
                        db,
                        res_uuid,
                        a["vlan_assignment_id"],
                        switch_uuid,
                        a["port"],
                        load_attempts,
                        load_error,
                        intended="ACTIVE",
                        row_id=_retry_id(a),
                        claims=claims,
                    )
                for r in switch_removes:
                    if not await _may_remove(db, r):
                        continue
                    if await membership_needs_remove(
                        db, res_uuid, switch_uuid, r["port"], r["vlan_assignment_id"]
                    ):
                        await record_l2_failed(
                            db,
                            res_uuid,
                            r["vlan_assignment_id"],
                            switch_uuid,
                            r["port"],
                            load_attempts,
                            load_error,
                            intended="RELEASED",
                            row_id=_retry_id(r),
                            claims=claims,
                        )
            continue

        redacted = redact_context_for_logging(context, password_keys)
        async with get_db_session() as db:
            login_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "login",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            login_started = datetime.now(timezone.utc)
            login_ok, login_attempts, login_err, login_result = await _run_driver_with_retry(
                driver_path, "login", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                login_run,
                "SUCCESS" if login_ok else "FAILED",
                output=(
                    json.dumps(login_result["output"], default=str)
                    if login_ok and login_result
                    else None
                ),
                error=None if login_ok else login_err,
                started_at=login_started,
                completed_at=datetime.now(timezone.utc),
            )
            if not login_ok:
                for a in switch_adds:
                    await record_l2_failed(
                        db,
                        res_uuid,
                        a["vlan_assignment_id"],
                        switch_uuid,
                        a["port"],
                        login_attempts,
                        f"driver login failed: {login_err}",
                        intended="ACTIVE",
                        row_id=_retry_id(a),
                        claims=claims,
                    )
                for r in switch_removes:
                    if not await _may_remove(db, r):
                        continue
                    if await membership_needs_remove(
                        db, res_uuid, switch_uuid, r["port"], r["vlan_assignment_id"]
                    ):
                        await record_l2_failed(
                            db,
                            res_uuid,
                            r["vlan_assignment_id"],
                            switch_uuid,
                            r["port"],
                            login_attempts,
                            f"driver login failed: {login_err}",
                            intended="RELEASED",
                            row_id=_retry_id(r),
                            claims=claims,
                        )
                continue

            # Leave-before-join: remove departed memberships before adding new ones.
            for r in switch_removes:
                # Issue #1823: a stale join the reconcile settles is parked and held
                # here, at its own step, so its hold starts at its own removal.
                if not await _may_remove(db, r):
                    continue
                if not await membership_needs_remove(
                    db, res_uuid, switch_uuid, r["port"], r["vlan_assignment_id"]
                ):
                    continue
                await _apply_one_vlan_action(
                    db,
                    "remove_from_vlan",
                    driver_path,
                    context,
                    password_keys,
                    switch_uuid,
                    driver_id,
                    driver_sha256,
                    res_uuid,
                    r["port"],
                    r["vlan_id"],
                    r["vlan_assignment_id"],
                    retry_row_id=_retry_id(r),
                    claims=claims,
                    # The gate above found the ledger row this removal undoes.
                    clearance=_wiring_undo_clearance("remove_from_vlan", switch_id, (r["port"],)),
                )
            settled_allocations |= await _join_switch_ports(
                db,
                switch_adds,
                driver_path,
                context,
                password_keys,
                switch_uuid,
                driver_id,
                driver_sha256,
                res_uuid,
                claims=claims,
                clearances=add_clearances,
                holds=parks.holds if parks is not None else None,
            )

            logout_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "logout",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            logout_started = datetime.now(timezone.utc)
            logout_ok, _la, logout_err, logout_result = await _run_driver_with_retry(
                driver_path, "logout", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                logout_run,
                "SUCCESS" if logout_ok else "FAILED",
                output=(
                    json.dumps(logout_result["output"], default=str)
                    if logout_ok and logout_result and logout_result.get("output")
                    else None
                ),
                error=None if logout_ok else logout_err,
                started_at=logout_started,
                completed_at=datetime.now(timezone.utc),
            )

    # The allocations this pass's removes named, less those of a remove whose planned
    # park was declined, or whose row the teardown's renewal lost (issue #1823): that
    # row was left to another pass, so it does not itself bring its allocation into
    # this check.
    declined = set(parks.declined) if parks is not None else set()
    if holds is not None:
        declined.update(
            _park_key(r) for r in removes if holds.is_lost(L2PortAssignment, _park_key(r))
        )
    touched_allocations: set[uuid.UUID] = {
        uuid.UUID(str(r["vlan_assignment_id"])) for r in removes if _park_key(r) not in declined
    } | settled_allocations
    await _release_orphaned_allocations(touched_allocations, get_db_session, ctx)


async def _drive_vlan_call(
    db,
    action: str,
    driver_path: str,
    context: dict,
    password_keys: set,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    res_uuid: uuid.UUID,
    port: str,
    method_kwargs: dict,
    *,
    clearance: PortClearance | None,
) -> tuple[bool, int, str | None]:
    """Drive one add_to_vlan or remove_from_vlan as an execution run of its own: the run
    row, the call (`_run_driver_with_retry`, gated on the driver RESULT, Decision 3), and
    the run's result. Answers (succeeded, attempts, error); no ledger row is touched."""
    from datetime import datetime, timezone

    from app.services.execution_service import (
        create_execution_run,
        redact_context_for_logging,
        store_run_result,
    )

    run = await create_execution_run(
        db,
        switch_uuid,
        driver_id,
        driver_sha256,
        action,
        WIRING_SYSTEM_USER,
        redact_context_for_logging(context, password_keys),
        res_uuid,
        port,
        method_kwargs=method_kwargs,
        initiator=RunInitiator.WIRING,
    )
    started = datetime.now(timezone.utc)
    ok, attempts, err, result = await _run_driver_with_retry(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=method_kwargs,
        device_id=switch_uuid,
        clearance=clearance,
    )
    await store_run_result(
        db,
        run,
        "SUCCESS" if ok else "FAILED",
        output=json.dumps(result["output"], default=str) if ok and result else None,
        error=None if ok else err,
        started_at=started,
        completed_at=datetime.now(timezone.utc),
    )
    return ok, attempts, err


async def _undo_lost_join(
    db,
    driver_path: str,
    context: dict,
    password_keys: set,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    res_uuid: uuid.UUID,
    port: str,
    vlan_id: int,
) -> bool:
    """Remove the port of a join that lost to the release of its allocation from the
    number its add_to_vlan used (issue #1413); True when the port is known not to be left
    in that number by this join.

    Runs in the caller's logged-in switch session, after the join's session was rolled
    back, so no row lock is held across the driver call. Superseded first: when an
    ACTIVE membership on this (switch, port), of any reservation, sits on an ACTIVE
    allocation holding the same number (l2_membership_service.port_holds_number_live),
    the port belongs in that number, no driver call is made, and the answer is True.
    Otherwise one remove_from_vlan is driven, with its own execution run, result-gated
    like every other call (Decision 3); the answer is whether it succeeded. A failure is
    logged with the action `l2_join_undo_failed` and no driver text; the caller records
    the removal as owed.
    """
    from app.services.l2_membership_service import port_holds_number_live

    if await port_holds_number_live(db, switch_uuid, port, vlan_id):
        logger.info(
            "Not undoing the lost join of reservation %s on switch %s port %s: a live "
            "membership holds VLAN %d on that port",
            res_uuid,
            switch_uuid,
            port,
            vlan_id,
            extra={"action": "l2_join_undo_superseded"},
        )
        return True
    action = "remove_from_vlan"
    ok, _attempts, _err = await _drive_vlan_call(
        db,
        action,
        driver_path,
        context,
        password_keys,
        switch_uuid,
        driver_id,
        driver_sha256,
        res_uuid,
        port,
        {"port": port, "vlan_id": vlan_id},
        # The join this removes was just recorded on the row it undoes (BB-PROT-4).
        clearance=_wiring_undo_clearance(action, switch_uuid, (port,)),
    )
    if not ok:
        logger.error(
            "Undo of the lost join of reservation %s on switch %s port %s failed; the "
            "removal from VLAN %d is owed and stays tracked on the row",
            res_uuid,
            switch_uuid,
            port,
            vlan_id,
            extra={"action": "l2_join_undo_failed", "reservation_id": str(res_uuid)},
        )
    return ok


async def _vlan_removal_is_due(
    db,
    row_id: uuid.UUID | None,
    vlan_assignment_id,
    vlan_id: int,
    claims: "WiringRowClaims | None",
) -> bool:
    """The two checks before one removal's driver call in `_apply_one_vlan_action`: the
    retry's claim on the row, and the own-number rule under it. True when the call is due."""
    from app.services.l2_membership_service import settle_removal_if_number_held

    if claims is not None and not await claims.claim(
        db, L2PortAssignment, row_id, intended="RELEASED"
    ):
        return False

    async def _settle_removal() -> bool:
        row = await db.get(L2PortAssignment, row_id, populate_existing=True)
        return row.vlan_assignment_id == vlan_assignment_id and (
            await settle_removal_if_number_held(db, row, vlan_id)
        )

    return await _claimed_release_is_due(db, L2PortAssignment, row_id, claims, _settle_removal)


async def _apply_one_vlan_action(
    db,
    action: str,
    driver_path: str,
    context: dict,
    password_keys: set,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    res_uuid: uuid.UUID,
    port: str,
    vlan_id: int,
    vlan_assignment_id,
    retry_row_id: uuid.UUID | None = None,
    claims: "WiringRowClaims | None" = None,
    clearance: PortClearance | None = None,
    holds: "ParkHolds | None" = None,
) -> None:
    """Apply one add_to_vlan/remove_from_vlan membership op, flipping its ledger row.

    Writes an execution_run audit row, runs the driver with bounded retry gated on the
    driver RESULT (Decision 3), and on success flips the l2_port_assignments projection
    (ACTIVE on add, RELEASED on remove); on exhausting the retry cap it lands a FAILED
    row tagged with the op's direction, leaving siblings untouched (Decision 6).

    `retry_row_id` (issue #814) is the id of the FAILED row a retry channel loaded for
    this membership; it makes the failure write a row-identity compare-and-swap, so a
    row a concurrent writer flipped or released while this driver call ran is left
    alone instead of being resurrected as a new FAILED row. None on the reconcile path,
    whose join records its outcome on the row its start wrote (`l2_join_start`, WIRE-L2-9).

    `claims` (issue #817) holds the row from before the driver call, an add's by its start:
    a row another pass holds returns without an execution_run, a driver call, or a ledger
    write, and so does a row that no longer intends this action's direction (issue #1496).
    `holds` is told of such a drive of a save's port. A removal is then checked under that
    claim, as a disconnect is (`_claimed_release_is_due`), by the own-number rule alone
    (`settle_removal_if_number_held`): it is settled with no driver call when an ACTIVE
    membership on the port holds the number it names, while its row is on the allocation
    it names. A membership in another number does not settle it: a removal touches only
    the VLAN it names (docs/DRIVERS.md).

    Issue #1413: an add whose join lost to the release of its allocation is undone in
    this same session by _undo_lost_join (record_l2_membership_active then records the
    outcome), and a successful remove of a row that owed such an undo turns it back
    into a pending join (settle_undone_join) instead of releasing it.

    `clearance` (BB-PROT-3, BB-PROT-4) is the protected-port clearance the caller got
    for this action, switch, and port; `_run_driver_with_retry` starts no driver child
    without one that admits the call.
    """
    from app.services import l2_join_start
    from app.services.l2_membership_service import (
        record_l2_failed,
        record_l2_membership_active,
        release_l2_membership,
        settle_undone_join,
    )
    from app.services.wiring_claim import WiringRowClaims

    # The direction this call drives (issue #1496): the claim requires the row to
    # intend it, and a failure write records it (WIRE-LEDGER-5).
    intended = "ACTIVE" if action == "add_to_vlan" else "RELEASED"
    if action == "add_to_vlan":
        # WIRE-L2-9: the row is committed under its claim before the switch is asked, and
        # the outcome is recorded on that row.
        claims = claims if claims is not None else WiringRowClaims()
        retry_row_id = await l2_join_start.start_l2_join(
            db,
            res_uuid,
            vlan_assignment_id,
            switch_uuid,
            port,
            claims=claims,
            row_id=retry_row_id,
            holds=holds,
        )
        if retry_row_id is None:
            return
    elif not await _vlan_removal_is_due(db, retry_row_id, vlan_assignment_id, vlan_id, claims):
        return

    method_kwargs = (
        {"port": port, "vlan_id": vlan_id, "tag": "tagged"}
        if action == "add_to_vlan"
        else {"port": port, "vlan_id": vlan_id}
    )
    ok, attempts, err = await _drive_vlan_call(
        db,
        action,
        driver_path,
        context,
        password_keys,
        switch_uuid,
        driver_id,
        driver_sha256,
        res_uuid,
        port,
        method_kwargs,
        clearance=clearance,
    )
    if ok:
        if action == "add_to_vlan":

            async def _undo() -> bool:
                return await _undo_lost_join(
                    db,
                    driver_path,
                    context,
                    password_keys,
                    switch_uuid,
                    driver_id,
                    driver_sha256,
                    res_uuid,
                    port,
                    vlan_id,
                )

            await record_l2_membership_active(
                db,
                res_uuid,
                vlan_assignment_id,
                switch_uuid,
                port,
                row_id=retry_row_id,
                claims=claims,
                undo_lost_join=_undo,
            )
        elif not await settle_undone_join(
            db, res_uuid, switch_uuid, port, vlan_assignment_id=vlan_assignment_id
        ):
            # Issue #1413: a row that owed a lost join's undo on the allocation this
            # removal drove becomes a pending join again (settle_undone_join); every
            # other removal is released as before, except a row now on ANOTHER
            # allocation (moved there after this removal was planned, FAILED or
            # ACTIVE), which is left as it is.
            await release_l2_membership(
                db,
                res_uuid,
                switch_uuid,
                port,
                expected_vlan_assignment_id=vlan_assignment_id,
                own_claim=claims.held.get(retry_row_id) if claims is not None else None,
            )
    else:
        await record_l2_failed(
            db,
            res_uuid,
            vlan_assignment_id,
            switch_uuid,
            port,
            attempts,
            err,
            intended=intended,
            row_id=retry_row_id,
            claims=claims,
        )


async def _settle_pending_joins_beside_active_rows(reservation_id: str, get_db_session) -> None:
    """The save's side of issue #2176 (WIRE-L2-8): settle every pending join of the
    reservation whose port is ACTIVE on another allocation, whatever its attempts or its
    reason, so also one no retry tick selects. A row under another pass's live claim is
    left to that pass. No driver call: a removal it leaves owed is the retry's."""
    from app.services.l2_membership_service import (
        pending_joins_beside_an_active_row,
        settle_pending_join_beside_an_active_row,
    )
    from app.services.wiring_claim import WiringRowClaims, write_guard

    async with get_db_session() as db:
        row_ids = await pending_joins_beside_an_active_row(db, reservation_id=reservation_id)
        for row_id in row_ids:
            async with write_guard(db, L2PortAssignment, row_id, WiringRowClaims()) as writable:
                if writable:
                    await settle_pending_join_beside_an_active_row(db, row_id)


async def _reconcile_l2_memberships(
    reservation_id: str,
    intended_wires: list[dict],
    ctx: UpstreamReader,
    get_db_session,
    *,
    holds: "ParkHolds | None" = None,
) -> None:
    """Full L2 membership reconcile against cabling's intended wires (ADR 0009 phase 4).

    L2 membership is ALWAYS a full reconcile (not a per-hop delta), on every apply (delta,
    heal, or gap): two hops can imply the same (switch, port) membership, so a released
    hop alone cannot prove a membership should leave; only the intended set can. Derives
    the intended memberships (option C), diffs against this reservation's ACTIVE
    memberships, and drives removes-then-adds through the shared _apply_l2_memberships. A
    port that left the intended set gets one removal per ACTIVE row it has, oldest row
    first, each from its row's own number (issue #2203, WIRE-L2-2). The
    L1 reconcile keeps its verbatim delta semantics untouched; this runs after it so L2
    removes land after L1 builds (Decision 4 ordering).

    `holds` is the pass's `wiring_claim.ParkHolds` (issue #1823), which the park of each
    stale join records its hold in; handle_wiring_changed passes the one it clears at
    the end of the pass. Called with none, this opens and clears its own.
    """
    from app.services.l2_membership_service import (
        LANDED_JOIN_PENDING_REMOVAL,
        active_memberships_for_reservation,
        failed_memberships_for_reservation,
        park_stale_l2_build_unless_number_held,
        release_l2_membership,
    )
    from app.services.vlan_service import FabricResolver
    from app.services.wiring_claim import RemovalParks, park_holds_cleared_at_end

    if holds is None:
        async with park_holds_cleared_at_end(get_db_session) as own:
            return await _reconcile_l2_memberships(
                reservation_id, intended_wires, ctx, get_db_session, holds=own
            )

    intended = await _derive_l2_memberships(intended_wires, ctx)
    definition_scope = await _derive_l2_definition_scope(intended_wires, ctx)

    async with get_db_session() as db:
        # FAILED first, then ACTIVE, as the L1 pass reads them: a retry's join recorded
        # between the two reads is then in the second list.
        failed_rows = await failed_memberships_for_reservation(db, reservation_id)
        active_rows = await active_memberships_for_reservation(db, reservation_id)
    # The ports this reservation is joined on, for the add side. The remove side is built
    # from the rows themselves (issue #2203): a port may hold an ACTIVE row on each of two
    # allocations (WIRE-LEDGER-3), and each row's own number is removed.
    current = {(str(row.switch_device_id), row.port) for row in active_rows}
    leaving = [row for row in active_rows if (str(row.switch_device_id), row.port) not in intended]
    active_keys = {
        (str(row.switch_device_id), row.port, row.vlan_assignment_id) for row in active_rows
    }

    # Stale-build widening (issue #491): FAILED intended-ACTIVE memberships whose
    # (switch, port) left the intended set join the REMOVE side so the failed join is
    # settled instead of being rebuilt forever by the retry channel. The ADD diff below
    # deliberately keeps comparing intended against ACTIVE rows ONLY: widening it would
    # make a failed-but-still-intended membership look "current" and stop being rebuilt
    # (the load-bearing asymmetry). Nil-allocation rows are widened regardless of their
    # (non-retryable) parking reason: they provably never drove add_to_vlan, so their
    # settlement is a direct flip below, never a driver call. Other pinned-reason rows
    # (switch/template gone) stay parked: their recovery is a re-save.
    _nil = uuid.UUID(int=0)
    stale_rows = []
    for row in failed_rows:
        if row.intended != "ACTIVE":
            continue
        key = (str(row.switch_device_id), row.port)
        # Issue #2203: an ACTIVE row covers only the FAILED row of its own allocation; a
        # pending join on another one is settled in this save, beside that row's removal.
        if key in intended or (*key, row.vlan_assignment_id) in active_keys:
            continue
        nil_alloc = row.vlan_assignment_id is None or row.vlan_assignment_id == _nil
        if not nil_alloc and (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES):
            continue
        stale_rows.append(row)

    add_keys = intended - current

    if not add_keys and not leaving and not stale_rows:
        # The reservation-wide check (issue #1497): an allocation an earlier, raised
        # pass left with no member is released here too, delta or not. It runs BEFORE
        # the scope refresh and the define step below, which read only ACTIVE
        # allocations, so a memberless allocation it releases is not defined first. A
        # pending join beside an ACTIVE row of its port is settled before it (issue #2176).
        await _settle_pending_joins_beside_active_rows(reservation_id, get_db_session)
        await _release_reservation_orphaned_allocations(reservation_id, ctx, get_db_session)
        # No membership delta, but the DEFINITION scope may still have changed (issue
        # #442): a re-wire can reroute through a new trunk-transit switch while every
        # terminal membership stays put. Refresh the stored scope on the reservation's
        # ACTIVE allocations and define any newly-pending switches; a create failure
        # here has no dependent membership build to park, so it is loudly logged by
        # the define step and stays pending for the next apply.
        alloc_ids = await _refresh_allocation_scopes(
            reservation_id, definition_scope, get_db_session
        )
        if alloc_ids:
            await _define_pending_for_allocations(set(alloc_ids), ctx, get_db_session)
        return

    # One memoized fabric resolver for the whole pass (issue #1003): each switch's
    # current fabric is looked up at most once across allocation and scope refresh.
    resolver = FabricResolver()
    alloc_by_switch = await _resolve_add_allocations(
        reservation_id, add_keys, get_db_session, resolver
    )
    # Refresh AFTER resolving so allocations created for first-membership fabrics get
    # the transit-inclusive scope stamped before the define pre-pass reads it (#442).
    define_allocation_ids = set(
        await _refresh_allocation_scopes(reservation_id, definition_scope, get_db_session, resolver)
    )

    adds: list[dict] = []
    for switch_id, port in add_keys:
        alloc = alloc_by_switch.get(switch_id)
        if alloc is None:
            # Defensive: no allocation resolved for this switch (a lookup failure raises
            # before this point, issue #1003); park the join FAILED for the retry channel.
            async with get_db_session() as db:
                from app.services.l2_membership_service import record_l2_failed

                await record_l2_failed(
                    db,
                    uuid.UUID(reservation_id),
                    None,
                    uuid.UUID(switch_id),
                    port,
                    0,
                    f"{WIRING_UNRESOLVABLE_REASON}: no VLAN allocation for fabric",
                    intended="ACTIVE",
                )
            continue
        va_id, vlan_id = alloc
        adds.append(
            {
                "switch_device_id": switch_id,
                "port": port,
                "vlan_assignment_id": va_id,
                "vlan_id": vlan_id,
            }
        )

    remove_alloc_ids = {row.vlan_assignment_id for row in leaving}
    remove_alloc_ids.update(
        row.vlan_assignment_id
        for row in stale_rows
        if row.vlan_assignment_id is not None and row.vlan_assignment_id != _nil
    )
    vlan_by_alloc = await _vlan_ids_for(remove_alloc_ids, get_db_session)
    # One removal per row, oldest row first on each switch (the read's order), each naming
    # its row's own allocation, so its release or its failure is written on that row.
    removes: list[dict] = [
        {
            "switch_device_id": str(row.switch_device_id),
            "port": row.port,
            "vlan_assignment_id": row.vlan_assignment_id,
            "vlan_id": vlan_by_alloc.get(row.vlan_assignment_id, 0),
        }
        for row in leaving
    ]

    # Settle stale failed builds (issue #491). A row whose allocation resolves rides
    # the normal remove path: its direction is flipped (the park) at its own step in
    # the apply, right before membership_needs_remove, which then admits it, and the
    # park leaves it held (issue #1823); remove_from_vlan then drives result-gated
    # (success flips it RELEASED via release_l2_membership, which matches FAILED rows;
    # failure re-parks it FAILED intended RELEASED for the retry channels, clearing
    # the hold). A nil-placeholder or dangling allocation has NO VLAN number to drive
    # remove_from_vlan against, and a nil allocation proves the build never reached
    # the driver, so such rows flip RELEASED directly with no driver call. Issue #2092:
    # at that step, under the row's lock and before the park, a row whose number a live
    # membership holds on its port is never removed: under no live claim it is released
    # with no driver call, and under a retry's live build claim it is parked with that
    # claim cleared (park_stale_l2_build_unless_number_held, the teardown's own-number
    # check).
    stale_by_id: dict[uuid.UUID, tuple] = {}

    async def _park_unless_number_held(db, row_id, reason, *, hold=None):
        read_row, vlan_id = stale_by_id[row_id]
        # Issue #2176: beside an ACTIVE row of its port it is settled as WIRE-L2-8 settles
        # one of a port the save keeps, under the reason of a join that may have landed.
        if (str(read_row.switch_device_id), read_row.port) in current:
            reason = LANDED_JOIN_PENDING_REMOVAL
        return await park_stale_l2_build_unless_number_held(
            db, row_id, reason, read_row=read_row, vlan_id=vlan_id, hold=hold
        )

    l2_parks = RemovalParks(_park_unless_number_held, WIRING_STALE_BUILD_REASON, holds)
    for row in stale_rows:
        va_id = row.vlan_assignment_id
        if va_id is None or va_id == _nil or va_id not in vlan_by_alloc:
            async with get_db_session() as db:
                # Issue #1413: only the row this pass read, on its nil or dangling
                # allocation, never one moved since.
                await release_l2_membership(
                    db,
                    row.reservation_id,
                    row.switch_device_id,
                    row.port,
                    expected_vlan_assignment_id=va_id,
                    removal_driven=False,
                )
            logger.warning(
                "Stale L2 build for reservation %s switch %s port %s has no resolvable "
                "VLAN allocation (%s); released directly with no driver call (issue #491)",
                reservation_id,
                row.switch_device_id,
                row.port,
                va_id,
            )
            continue
        stale_by_id[row.id] = (row, vlan_by_alloc[va_id])
        l2_parks.plan((str(row.switch_device_id), row.port, str(va_id)), row.id)
        removes.append(
            {
                "switch_device_id": str(row.switch_device_id),
                "port": row.port,
                "vlan_assignment_id": va_id,
                "vlan_id": vlan_by_alloc[va_id],
            }
        )

    await _apply_l2_memberships(
        reservation_id,
        removes,
        adds,
        ctx,
        get_db_session,
        define_allocation_ids=define_allocation_ids,
        parks=l2_parks,
    )
    # Issue #2176: after the adds, which may have joined a port that has a pending join on
    # another allocation, and before the check, which then sees what the settlement freed.
    await _settle_pending_joins_beside_active_rows(reservation_id, get_db_session)
    # The reservation-wide check (issue #1497), after the per-pass one above.
    await _release_reservation_orphaned_allocations(reservation_id, ctx, get_db_session)


# --- L3 layered reconcile (ADR 0009 phase 5, issue #416) ---------------------
#
# Adjacency is derived from the SAME recorded hops the L1 reconcile applies and the L2
# reconcile classifies (option C, layer-agnostic): a hop endpoint landing on a Layer 3
# Switch makes the reservation L3-adjacent to that switch, UNLESS the hop's other endpoint
# is ALSO a Layer 3 Switch, in which case the hop is an inter-switch trunk (the same trunk
# boundary L2 uses: it contributes no adjacency). Unlike the legacy device-set resolver
# (_resolve_l3_switch_operations), which only saw a RESERVED device's DIRECT adjacency to
# an L3 switch, this hop walk also credits an L3 switch reached THROUGH intervening L1
# matrix switches, since it classifies both endpoints of every recorded hop rather than
# only reserved-device adjacencies. That is the one deliberate divergence, and it is
# strictly more correct (it never misses an L3 switch a multi-hop path reaches).
#
# The pin lifecycle is UNCHANGED (issue #20): routes come from the switch's latest config
# version at first provision, pinned per reservation in route_assignments, captured once
# and reused verbatim by every later provision/deprovision/retry (get_effective_pinned_
# routes), NEVER re-derived. Phase 5 changes only WHEN a switch is provisioned or
# deprovisioned (it gained or lost adjacency in the intended set), and gates the pin's
# STATUS on the driver outcome. Adjacency is shared derived state (many hops can imply the
# same switch), so the L3 pass is ALWAYS a full reconcile against cabling's intended set,
# exactly like L2: a single released hop cannot prove adjacency ended.


async def _derive_l3_adjacency(
    wires: list[dict],
    ctx: UpstreamReader,
    l3_intent: dict[str, list[dict]] | None = None,
) -> set[str]:
    """Derive the intended L3-adjacent switch set from a set of recorded hops (option C).

    Returns {switch_device_id} for every hop endpoint that lands on a Layer 3 Switch whose
    opposite endpoint is not itself a Layer 3 Switch. Classifies each endpoint device
    through ctx.get_device (memoized per event), so a transport error or any non-200
    other than a 404 while classifying (a 5xx, and since issue #1203 a 401 or 403)
    raises TransientUpstreamError and NAKs the whole message (Decision 7): an upstream
    outage must never be mistaken for "this switch is no longer adjacent". The L2 derivation's exact
    shape, keyed on the switch device id (an L3 pin is per switch, not per port).

    ADR 0014 addendum X-B (issue #34 phase 3): when `l3_intent` (the fork's routing
    intent, grouped by switch device id) names a switch, that switch is ALSO
    adjacent whenever it is an endpoint of any wire here, even an inter-switch
    trunk hop whose both ends are Layer 3 Switches (normally "assumed provisioned,
    contributes no adjacency" below). Explicit routing intent overrides the trunk
    inference: the intent is the user's direct instruction to route on that
    switch, regardless of what HERD infers about the hop it happens to ride.
    `l3_intent` defaults to no override, so every pre-phase-3 caller (and every
    existing test that calls this with two positional args) is unaffected.
    """
    l3_intent = l3_intent or {}
    switches: set[str] = set()
    for wire in wires:
        da = str(wire.get("device_a_id"))
        db_dev = str(wire.get("device_b_id"))
        dev_a = await ctx.get_device(da)
        dev_b = await ctx.get_device(db_dev)
        if dev_a is None or dev_b is None:
            # A recorded endpoint is gone: the hop is unresolvable, so it can imply no
            # adjacency. The L1 reconcile parks it FAILED; L3 simply omits it.
            continue
        a_is_l3 = dev_a.get("connection_type") == "Layer 3 Switch"
        b_is_l3 = dev_b.get("connection_type") == "Layer 3 Switch"
        if a_is_l3 and b_is_l3:
            # Inter-switch trunk: assumed provisioned, contributes no adjacency,
            # UNLESS one or both ends carry explicit routing intent (X-B), in
            # which case that side still joins the adjacency set.
            if da in l3_intent:
                switches.add(da)
            if db_dev in l3_intent:
                switches.add(db_dev)
            continue
        if a_is_l3:
            switches.add(da)
        if b_is_l3:
            switches.add(db_dev)
    return switches


def _wired_ports_by_device(wires: list[dict]) -> dict[str, set[str]]:
    """Every intended hop's port, grouped by the device id that owns it (ADR 0014
    addendum X-K, issue #756).

    The execution-side twin of cabling's ``wired_ports_from_specs``, over the same
    hops in their over-the-wire dict form: cabling's fork rows are exactly what
    ``_fetch_fork_intended_wires`` returns. Device ids are strings here, matching
    every other device-id key in this module. A wire missing an endpoint field
    contributes nothing for that end rather than a ``None`` key, so a malformed row
    can never make an unrelated switch look wired.
    """
    ports: dict[str, set[str]] = {}
    for wire in wires:
        for device_key, port_key in (("device_a_id", "port_a"), ("device_b_id", "port_b")):
            device_id = wire.get(device_key)
            port = wire.get(port_key)
            if device_id is None or port is None:
                continue
            ports.setdefault(str(device_id), set()).add(str(port))
    return ports


def _validate_route_at_drive_time(
    route: dict,
    interfaces: dict[str, str | None],
    virtual_routers: dict[str, set[str]] | None = None,
    *,
    interface_attachments: dict | None = None,
    wired_ports: set[str] | None = None,
) -> str | None:
    """Unpack one route dict into the shared per-route L3 validation pass.

    ADR 0014 addendum X-A (issue #34 phase 3) re-runs cabling's per-route
    reasons before any driver call. Addendum X-I (issue #755) moved the pass
    itself into ``herd_common.l3_validation.validate_one_route``, which cabling's
    save gate imports too, so the two can no longer drift: before X-I this
    function was a hand-synced copy of cabling's, which is exactly the
    arrangement the VRF reasons would have broken. This wrapper only unpacks the
    plain route dict carried on the fork's ``l3_routes`` payload
    (``destination``/``next_hop``/``interface``/``virtual_router``), since
    execution never imports cabling's ``RouteSpec`` across the service boundary.

    ``wired_ports`` (addendum X-K, issue #756) is this switch's own hop-carrying
    port names, derived from the fork's intended wires the caller already
    fetched, so the interface-level reason is judged here with the same
    vocabulary and order cabling's save gate uses.
    """
    return validate_one_route(
        route.get("destination"),
        route.get("next_hop"),
        route.get("interface"),
        route.get("virtual_router"),
        interfaces=interfaces,
        virtual_routers=virtual_routers,
        interface_attachments=interface_attachments,
        wired_ports=wired_ports,
    )


async def _l3_driver_supports_vrf(
    switch_id: str, ctx: UpstreamReader, get_db_session
) -> bool | str:
    """Whether this switch's driver declares ``supports_vrf`` (ADR 0014 addendum
    X-G, issue #755), or, when the load is refused over the package's SHA256, the
    reason the gate records instead.

    Reads the cached driver metadata, but calls ``load_driver`` first, which is
    a cache hit and a no-op once the package is known: the gate runs BEFORE
    ``_apply_l3_adjacency``'s own load, so on a cold cache (the first drive
    after an execution restart, or a driver this service has never loaded)
    ``get_driver_metadata`` would answer with DEFAULT_DRIVER_METADATA and park a
    perfectly drivable VRF route as ``l3_vrf_unsupported``. Loading first is
    also what ``get_driver_metadata``'s own contract asks of a caller that needs
    the freshest metadata, since it keys on driver_id alone while
    ``load_driver`` re-extracts on a SHA256 change.

    A switch inventory answered with ``field_data_withheld`` true returns
    ``wiring_field_data_withheld_reason("l3", ...)`` before any driver load, the reason
    the apply itself records for it (WIRE-DRIVER-9, issue #1842).

    Fail-closed on anything it cannot resolve (the switch is gone from
    inventory, it carries no driver, or the package will not load): a route is
    refused rather than driven through a driver whose VRF support is unproven,
    because every shipped L3 signature ends in ``**_`` and would swallow the
    keyword in silence. A transport failure reaching inventory propagates as
    ``TransientUpstreamError`` instead, exactly like the config re-validation
    below, so an outage defers the drive rather than recording a wrong reason.

    A load refused over the package's SHA256 (``DriverDigestMismatchError``: the
    download does not hash to the switch's SHA256; ``DriverDigestInvalidError``:
    the record carries no valid SHA256; issue #1821, CFG-LOAD-7) returns its
    ``driver load failed: <ClassName>`` text instead, as the gate's reason: the
    retry tick records it with one attempt counted, so a refusal that persists
    stops at ``WIRING_RETRY_MAX_ATTEMPTS`` rather than downloading once per tick
    for as long as the reservation lives, and the reconcile records it with none.

    Called only when a route set actually names a VRF, so the ordinary
    default-table drive pays nothing for it.
    """
    from app.services.driver_loader import (
        DriverDigestInvalidError,
        DriverDigestMismatchError,
        driver_load_failure_text,
        get_driver_metadata,
        is_permanent_load_failure,
        load_driver,
    )

    switch_data = await ctx.get_device(switch_id)
    if switch_data and device_field_data_withheld(switch_data):
        # No driver load for a switch inventory answered with part of its field_data
        # withheld (issue #1842): the gate records the apply's own pinned reason.
        return wiring_field_data_withheld_reason("l3", switch_id)
    if not switch_data or not switch_data.get("driver_id"):
        logger.warning(
            "L3 VRF capability check: switch %s has no resolvable driver; "
            "refusing its VRF routes (ADR 0014 addendum X-G)",
            switch_id,
        )
        return False
    driver_id = uuid.UUID(switch_data["driver_id"])
    async with get_db_session() as db:
        try:
            await load_driver(
                db,
                driver_id,
                switch_data.get("driver_sha256", "unknown"),
                switch_data.get("driver_filename", "driver.zip"),
                switch_data.get("connection_type", "Layer 3 Switch"),
            )
        except (DriverDigestMismatchError, DriverDigestInvalidError) as exc:
            logger.warning(
                "L3 VRF capability check: driver load for switch %s refused (%s); "
                "recording it as the gate's reason",
                switch_id,
                exc,
            )
            return driver_load_failure_text(exc)
        except Exception as exc:  # noqa: BLE001 - classified below
            if not is_permanent_load_failure(exc):
                # A transient load failure (issue #1002: the one classifier in
                # driver_loader): inventory or package storage is unreachable.
                raise TransientUpstreamError(
                    f"cannot read driver metadata for L3 switch {switch_id}: {exc}"
                ) from exc
            # A broken package proves no capability.
            logger.warning(
                "L3 VRF capability check: driver for switch %s will not load (%s); "
                "refusing its VRF routes (ADR 0014 addendum X-G)",
                switch_id,
                exc,
            )
            return False
        metadata = await get_driver_metadata(db, driver_id)
    return bool(metadata.get("supports_vrf", False))


# Issue #1493: the reason a switch whose route set is over the per-switch limit
# (herd_common.l3_route_limit.MAX_ROUTES_PER_SWITCH) is recorded FAILED with, before
# any driver call (on a frozen reservation the reconcile path's key-based write records
# the teardown park instead: FAILED intended RELEASED, TEARDOWN_PENDING_REMOVAL,
# WIRE-LEDGER-17). A fixed code like the gate's other reasons: no driver or route text.
# Retryable (outside NON_RETRYABLE_REASON_PREFIXES). What a retry drives depends on the
# row: a refused row that records no routes falls back to the switch's configured
# routes (WIRE-L3-3), so a config trimmed under the limit is driven by the next
# reconcile, a manual retry, or the tick while the row is under its attempts cap; a
# refused row that records routes is re-driven from those routes, so a config trim
# does not help it; new intent under the limit, the switch leaving the fork's wiring
# (the stale-build release), or the teardown settles it.
L3_TOO_MANY_ROUTES_REASON = "l3_too_many_routes"


def _l3_route_set_over_limit(routes: list[dict]) -> bool:
    """Whether a switch's route set is over the per-switch limit (issue #1493),
    counted as cabling counts it: distinct routes by the shared identity key."""
    return route_limit_exceeded(distinct_route_count(routes))


async def _gate_l3_drive_routes(
    switch_id: str,
    routes: list[dict],
    ctx: UpstreamReader,
    get_db_session,
    *,
    wired_ports: set[str],
) -> tuple[list[dict], str | None]:
    """Pre-flight gate for one switch's intent-driven route set, before any
    driver call (ADR 0014 addenda X-A and X-F, issue #34 phase 3).

    Returns ``(routes, None)`` when every route is drivable (the input `routes`
    returned unchanged, never a subset: a per-switch `route_assignments` row
    cannot record a partial pin, so one bad route fails the WHOLE switch's drive
    this pass, matching X-A's "any failing route lands a FAILED assignment row
    ... no driver call"). Returns ``([], reason)`` when the switch must land
    FAILED with that reason and drive nothing.

    X-F runs first: a route naming a ``virtual_router`` fails the WHOLE switch
    with ``l3_vrf_unsupported`` and drives nothing, regardless of validation
    staleness, since the ledger pins one route list per switch and there is no
    way to drive "everything except the VRF routes" while still recording an
    honest pin. Since ADR 0014 addendum X-G (issue #755) that refusal is
    CAPABILITY-CONDITIONAL rather than unconditional: the driver contract now
    carries ``virtual_router``, so a switch whose driver declares
    ``supports_vrf`` passes this check and is driven with the keyword, while a
    switch whose driver does not is still refused here. The check costs nothing
    for a route set that names no VRF: it is only reached when one does. A driver
    load refused over the package's SHA256 refuses the switch with that load's
    ``driver load failed: <ClassName>`` text instead (issue #1821).

    X-A then re-validates only when warranted: a route's own
    ``validated_config_version_id`` is missing, or does not match the switch's
    CURRENT latest inventory config version (fetched at most once per switch
    per event via ``ctx.get_latest_config``, memoized). When every route's
    stamp is current, the routes are trusted verbatim and no inventory-content
    validation runs (the S6 amendment's deliberate gap: cabling's last
    L3-touching save already judged them). Re-validation reuses cabling's exact
    per-route reason vocabulary (``l3_switch_unconfigured`` when the switch has
    no config version or no usable interfaces, or inventory refused its stored
    latest version, StoredConfigRefused, issue #1842; then per route:
    ``l3_bad_destination``, ``l3_bad_next_hop``, ``l3_unknown_interface``,
    ``l3_interface_unwired``, ``l3_next_hop_unverifiable``,
    ``l3_next_hop_outside_interface``). The
    attachment check (``l3_switch_unattached``) needs no re-check here: every
    caller of this function already established the switch is adjacent (an
    endpoint of a recorded hop) before calling it, whether through the ordinary
    derivation or the X-B intent override, so attachment is an invariant of
    being called at all, not something this gate re-verifies.

    The INTERFACE-level check (``l3_interface_unwired``, addendum X-K, issue
    #756) is a different matter and does run here, because switch-level
    adjacency says nothing about WHICH port a route's interface claims.
    ``wired_ports`` is required, not defaulted: every caller derives it from the
    fork's intended wires it has already fetched (``_wired_ports_by_device``),
    and a silently-skipped check is exactly what the argument being mandatory
    prevents. Like the rest of X-A it applies only on the re-validating path; a
    route whose validation stamp is current is trusted verbatim, the S6
    amendment's deliberate gap, unchanged here.

    The per-switch route limit (issue #1493) runs before everything else: a route
    set with more distinct routes than
    ``herd_common.l3_route_limit.MAX_ROUTES_PER_SWITCH`` refuses the whole switch
    with ``l3_too_many_routes``, with no driver load and no inventory read. Cabling
    refuses the same set at save, by the same count, so this only ever fires for
    intent stored before the limit existed.
    """
    if _l3_route_set_over_limit(routes):
        return [], L3_TOO_MANY_ROUTES_REASON

    if any(route.get("virtual_router") for route in routes):
        supports_vrf = await _l3_driver_supports_vrf(switch_id, ctx, get_db_session)
        if isinstance(supports_vrf, str):
            return [], supports_vrf
        if not supports_vrf:
            return [], "l3_vrf_unsupported"

    stale = any(route.get("validated_config_version_id") is None for route in routes)
    detail = None
    if not stale:
        try:
            detail = await ctx.get_latest_config(switch_id)
        except StoredConfigRefused:
            return [], L3_SWITCH_UNCONFIGURED_REASON
        current_version_id = str(detail["id"]) if detail and detail.get("id") else None
        stale = any(
            str(route.get("validated_config_version_id")) != current_version_id for route in routes
        )
    if not stale:
        return routes, None

    if detail is None:
        try:
            detail = await ctx.get_latest_config(switch_id)
        except StoredConfigRefused:
            return [], L3_SWITCH_UNCONFIGURED_REASON
    if detail is None:
        return [], L3_SWITCH_UNCONFIGURED_REASON

    config = detail.get("config") or {}
    interfaces = usable_interfaces(config.get("interfaces"))
    if not interfaces:
        return [], L3_SWITCH_UNCONFIGURED_REASON
    virtual_routers = usable_virtual_routers(config.get("virtual_routers"))
    interface_attachments = usable_interface_attachments(config.get("interfaces"))

    for route in routes:
        reason = _validate_route_at_drive_time(
            route,
            interfaces,
            virtual_routers,
            interface_attachments=interface_attachments,
            wired_ports=wired_ports,
        )
        if reason is not None:
            return [], reason
    return routes, None


async def _drive_l3_route(
    db,
    switch_uuid: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    driver_path: str,
    method: str,
    context: dict,
    password_keys: set,
    redacted: dict,
    res_uuid: uuid.UUID,
    route: dict,
    supports_vrf: bool = False,
) -> tuple[bool, int, str | None]:
    """Drive one configure_route/remove_route call: create the execution_run row,
    run the sandbox call with result gating, and record the outcome.

    Shared by _apply_l3_adjacency's uniform provision/deprovision loop (one method
    for every route on the switch) and its mixed-method reconcile loop (ADR 0014
    Decision 3, issue #34 phase 3: remove_route for the departing routes,
    configure_route for the arriving ones, within the SAME login/logout), so the
    run bookkeeping and result gating are identical regardless of which drove it.

    ``supports_vrf`` is the driver package's own declaration (ADR 0014 addendum
    X-G, issue #755), read from its cached metadata after the package loaded.
    It gates the ``virtual_router`` keyword and NOTHING else: a declaring driver
    receives it on EVERY route call (null for a default-table route), and a
    non-declaring driver never receives it at all, not even as null. That
    asymmetry is the whole point: every shipped L3 signature ends in ``**_``, so
    a non-declaring driver handed the keyword would swallow it in silence,
    install the route in the default table, and report success. The run identity
    packs the VRF either way, since it records what was INTENDED, and a switch
    whose driver does not declare support never reaches here at all (the X-F
    gate refuses it with ``l3_vrf_unsupported``).
    """
    from datetime import datetime, timezone

    from app.services.execution_service import create_execution_run, store_run_result

    destination = route.get("destination")
    next_hop = route.get("next_hop")
    interface = route.get("interface")
    virtual_router = route.get("virtual_router")
    ident_a, ident_b = _route_run_identity(destination, next_hop, interface, virtual_router)
    route_kwargs = {"destination": destination, "next_hop": next_hop, "interface": interface}
    if supports_vrf:
        route_kwargs["virtual_router"] = virtual_router
    run = await create_execution_run(
        db,
        switch_uuid,
        driver_id,
        driver_sha256,
        method,
        WIRING_SYSTEM_USER,
        redacted,
        res_uuid,
        ident_a,
        ident_b,
        method_kwargs=route_kwargs,
        initiator=RunInitiator.WIRING,
    )
    op_started = datetime.now(timezone.utc)
    ok, attempts, err, result = await _run_driver_with_retry(
        driver_path,
        method,
        context,
        password_keys,
        method_kwargs=route_kwargs,
        device_id=switch_uuid,
    )
    await store_run_result(
        db,
        run,
        "SUCCESS" if ok else "FAILED",
        output=json.dumps(result["output"], default=str)
        if ok and result and result.get("output")
        else None,
        error=None if ok else err,
        started_at=op_started,
        completed_at=datetime.now(timezone.utc),
    )
    return ok, attempts, err


async def _apply_l3_adjacency(
    reservation_id: str,
    deprovisions: list[dict],
    provisions: list[dict],
    ctx: UpstreamReader,
    get_db_session,
    reconciles: list[dict] | None = None,
    retry_row_ids: dict[str, uuid.UUID] | None = None,
    claims: "WiringRowClaims | None" = None,
    parks: "RemovalParks | None" = None,
    holds: "ParkHolds | None" = None,
) -> None:
    """Apply an L3 adjacency reconcile: deprovision departed switches, provision new
    ones, and reconcile the route-set delta on switches that stayed adjacent but
    whose fork intent changed (ADR 0014 Decision 3, issue #34 phase 3).

    `deprovisions`/`provisions` are dicts with device_id and routes (the pinned set).
    `reconciles` (added phase 3) are dicts with device_id, remove_routes, add_routes,
    intent (the full new set to pin on success), and previous_routes (the pinned set
    this delta was computed against, review fix P2: threaded through to both
    bookkeeping calls as the compare-and-swap baseline, below). The three switch
    sets are disjoint (adjacency is per-switch binary, and a reconcile item is only
    built for a switch that stayed adjacent both before and after), and
    deprovisions run before provisions (ADR 0009 Decision 4 ordering: L3
    deprovision before L3 provision); reconciles run last since they never interact
    with the other two sets. Per switch: login once, drive its route calls, then
    logout. For a plain provision or deprovision every route uses the SAME method
    (configure_route or remove_route respectively); for a reconcile item,
    remove_route calls run for `remove_routes` BEFORE configure_route calls for
    `add_routes`, both within the one login/logout (ADR 0014 Decision 3). Every
    driver call is result-gated through _run_driver_with_retry (Decision 3 of ADR
    0009).

    A clean provision records the switch ACTIVE (record_route_active); a clean
    removal releases the pin (release_route_membership); a clean reconcile advances
    the pin to the new set (record_route_reconciled). A per-switch failure (any
    route failed, a login failure, or an undrivable switch) lands a FAILED row
    tagged with its direction (issue #369) and the pass continues (Decision 6,
    never NAKs). This one apply is shared by the reconcile and both retry
    channels, the _apply_l2_memberships analogue.

    A FAILED row's `routes` is what may still be installed (issue #1001): a failed
    reconcile records the previous pin minus the removals that confirmed plus every
    route it tried to add (the previous pin verbatim when nothing was driven), and a
    failed provision records its own routes plus any residue it could not remove. A
    provision over an existing FAILED pin (a reconcile-time rebuild or a retry) first
    drives remove_route for that pin's routes its own route set drops (the residue),
    then configure_route for its set, in the one login/logout, so a rebuild never
    forgets a route an earlier failed pass left on the switch.

    Review fix P2 (issue #34 phase 3 review, the #412 extension): both
    record_route_reconciled and record_route_reconcile_failed are called with
    `previous_routes` and compare it against the row's CURRENT `.routes` before
    writing anything; a mismatch means a faster concurrent writer already moved
    this row (reachable only with more than one process pulling the durable
    wiring_changed consumer, EXECUTION_POLLER_ONLY), and the call is a logged,
    silent no-op rather than downgrading or corrupting what the faster writer
    established. See both functions' docstrings in route_service.py.

    Direction scoping for a reconcile item (ADR 0014 addendum X3, ADR 0009 Decision
    5): when the reservation's wiring is frozen at the START of processing this
    switch, `remove_routes` still drives (a release is always permitted) and
    `add_routes` does not; a frozen reconcile whose `remove_routes` is empty (only
    additions) is skipped entirely with one INFO log, no driver call. Since freeze
    is monotonic (never reverts), a reconcile that saw frozen at the start of this
    switch's processing still sees it frozen at record time, so
    record_route_reconciled parks the row FAILED intended RELEASED with the prior
    routes this function hands it (a superset of what is left, which is safe: removing
    an already-removed route is idempotent). One that saw it frozen only at record time
    hands it the full target, and the parked pin keeps the prior routes and those.

    `retry_row_ids` (issue #814) is passed ONLY by the retry channels, which call this
    per reservation and only ever with deprovisions/provisions (never reconciles): it
    maps switch_id to the id of the FAILED pin row that channel loaded, and every
    failure write for a mapped switch goes through record_route_failed's row-identity
    compare-and-swap instead of the key-based upsert. A retry therefore records its
    outcome against the row it started from, and writes nothing at all if a concurrent
    writer flipped or released that row while the driver calls were in flight. The
    reconcile path passes nothing and keeps the upsert (a provision after a release is
    a legitimate re-pin).

    `claims` (issue #817) is the retry pass's per-row claim ledger, passed together
    with `retry_row_ids`. An L3 row IS the per-switch pin, so its claim is taken once
    per work item, immediately before that switch's login and route drive: a pin the
    other retry channel already holds is skipped with no driver call and no ledger
    write, and so is a pin that no longer intends the item's direction (issue #1496). A
    reconcile item never carries a retry row id, so it never claims. The
    claim's budget is `l3_pin_claim_budget` of the switch's drive sequence, counted
    before the claim, so the one claim outlives the login, every route operation, and
    the logout (issue #1482).

    A provision's route set is deduplicated by route identity and then held to the
    per-switch route limit (issue #1493) before anything else is read: over the limit,
    the switch is recorded FAILED `l3_too_many_routes` with its existing routes kept
    and no claim, load, or driver call (on a frozen reservation the reconcile path's
    key-based write records the teardown park instead: FAILED intended RELEASED,
    `TEARDOWN_PENDING_REMOVAL`, WIRE-LEDGER-17). So a drive configures at most
    `MAX_ROUTES_PER_SWITCH` routes. A reconcile item needs no check here: its only
    producer builds it from intent that passed `_gate_l3_drive_routes`, which applies
    the same limit. Removals are never limited (a deprovision, a delta's removals, a
    provision's residue): refusing one would leave routes installed.

    `parks` (issue #1823) is passed only by the wiring_changed reconcile: the stale
    FAILED pins it settles (WIRE-STALE-3), keyed by switch id. Such a deprovision skips
    the route_needs_remove gate (its pin is still intended ACTIVE until the park), and
    the pin is parked and held (`wiring_claim.RemovalParks.park`) right after the
    switch's reads and driver load, where a retry pass would claim it, before the
    failure write of an undrivable switch or the login. The deprovision then removes
    the routes the parked pin records. A declined park drives and writes nothing for
    the switch. A pin that has become ACTIVE since the reconcile read it (a retry
    built it meanwhile) is answered by the park as it is and deprovisioned with the
    routes it records, unheld, as before #1823.

    `holds` (issue #1823) is passed only by the terminal teardown, whose parks ran
    before this apply and whose deprovision of a parked pin carries the pin's id
    (`row_id`): at the start of each work item, after its gate and before its reads,
    the holds of the pins of that item and the items not started yet are renewed for
    this item's walk (`wiring_claim.ParkHolds.renew`, `switch_walk_budget` of its
    login, route operations, and logout), and an item whose pin the renewal found no
    longer held by this pass (`ParkHolds.is_lost`) is driven and written nothing for.
    """
    from datetime import datetime, timezone

    from app.services.driver_loader import get_driver_metadata, load_driver
    from app.services.execution_service import (
        build_context,
        create_execution_run,
        extract_password_keys,
        redact_context_for_logging,
        store_run_result,
    )
    from app.services.l1_assignment_service import get_wiring_state
    from app.services.route_service import (
        possibly_installed_routes,
        record_route_active,
        record_route_failed,
        record_route_reconcile_failed,
        record_route_reconciled,
        release_route_membership,
        route_needs_remove,
        routes_not_in,
        union_routes,
    )
    from app.services.wiring_claim import l3_pin_claim_budget, switch_walk_budget

    res_uuid = uuid.UUID(reservation_id)
    retry_ids = retry_row_ids or {}
    work = (
        [("deprovision", d) for d in deprovisions]
        + [("provision", p) for p in provisions]
        + [("reconcile", r) for r in (reconciles or [])]
    )

    for index, (direction, item) in enumerate(work):
        switch_id = str(item["device_id"])
        switch_uuid = uuid.UUID(switch_id)

        routes: list[dict] = []
        remove_routes: list[dict] = []
        add_routes: list[dict] = []
        previous_routes: list[dict] = []
        # Issue #1001: routes a FAILED pin for this switch records as possibly installed
        # that this provision's own route set drops. Removed before the configures.
        residue: list[dict] = []
        method = ""
        intended = "ACTIVE"
        frozen_now = False

        if direction == "reconcile":
            remove_routes = item.get("remove_routes") or []
            add_routes = item.get("add_routes") or []
            previous_routes = item.get("previous_routes") or []
            async with get_db_session() as db:
                state = await get_wiring_state(db, res_uuid)
            frozen_now = state is not None and state.frozen
            if frozen_now:
                if not remove_routes:
                    logger.info(
                        "L3 reconcile for frozen reservation %s switch %s has only "
                        "additions; skipped (ADR 0009 decision 5 direction scoping)",
                        reservation_id,
                        switch_id,
                    )
                    continue
                add_routes = []
            if not remove_routes and not add_routes:
                continue
        else:
            routes = item["routes"] or []
            method = "remove_route" if direction == "deprovision" else "configure_route"
            intended = "RELEASED" if direction == "deprovision" else "ACTIVE"

            # A deprovision whose pin is no longer believed installed (already
            # released, or a FAILED-intended-ACTIVE row that never applied) is an
            # idempotent no-op. A stale pin the reconcile settles (issue #1823) is
            # still intended ACTIVE here; its park below decides instead.
            if direction == "deprovision":
                if parks is None or not parks.planned(switch_id):
                    async with get_db_session() as db:
                        if not await route_needs_remove(db, res_uuid, switch_id):
                            continue
            else:
                # A provision with no routes has nothing to configure. Driving it would
                # log in and out around zero route calls and pin an empty set ACTIVE,
                # which a retry then reports as reconnected (issue #1004); every caller
                # resolves its route source first, so this only guards the invariant.
                if not routes:
                    logger.warning(
                        "L3 provision for switch %s in reservation %s carries no routes; "
                        "nothing driven or recorded",
                        switch_id,
                        reservation_id,
                    )
                    continue
                # Issue #1493: the per-switch route limit, here because every provision
                # passes this point whatever its route source (gated intent, a reused
                # pin, the switch's configured routes, a retry's pinned set). Duplicates
                # are dropped first, so the count is exactly the configure calls the
                # drive would make. Refused before the claim and the driver load, with
                # no route call; `None` keeps whatever an existing FAILED row records as
                # possibly installed and stores nothing for a fresh switch (WIRE-L3-13's
                # shape).
                routes = union_routes(routes)
                if _l3_route_set_over_limit(routes):
                    logger.warning(
                        "L3 provision for switch %s in reservation %s carries %d routes, "
                        "over the per-switch limit; refused with no driver call",
                        switch_id,
                        reservation_id,
                        len(routes),
                    )
                    async with get_db_session() as db:
                        await record_route_failed(
                            db,
                            res_uuid,
                            switch_id,
                            None,
                            1 if switch_id in retry_ids else 0,
                            L3_TOO_MANY_ROUTES_REASON,
                            intended=intended,
                            row_id=retry_ids.get(switch_id),
                            claims=claims,
                        )
                    continue
                # A provision over a FAILED pin (a reconcile-time rebuild or a retry)
                # must first remove what that pin may have left installed and the new
                # route set no longer names (issue #1001); recording ACTIVE with the new
                # set would otherwise forget those routes for good.
                async with get_db_session() as db:
                    residue = routes_not_in(
                        await possibly_installed_routes(db, res_uuid, switch_id), routes
                    )

        # Issue #1823: the terminal teardown's held pins are renewed at the start of
        # each item, for this item's walk, and a pin no longer held is left alone.
        if holds is not None:
            operations = len(routes) + len(residue) + len(remove_routes) + len(add_routes)
            await holds.renew(
                get_db_session,
                RouteAssignment,
                {str(later["device_id"]) for _direction, later in work[index:]},
                switch_walk_budget(2 + operations),
            )
            held_id = item.get("row_id")
            if held_id is not None and holds.is_lost(RouteAssignment, (switch_id, str(held_id))):
                continue

        switch_data = await ctx.get_device(switch_id)
        template_data = (
            await ctx.read_template(switch_data.get("template_id", "")) if switch_data else None
        )
        load_error = wiring_switch_read_failure("l3", switch_id, switch_data, template_data)
        load_attempts = 0

        context: dict = {}
        password_keys: set = set()
        driver_id = None
        driver_sha256 = "unknown"
        driver_path = None
        supports_vrf = False
        if load_error is None:
            driver_id = uuid.UUID(switch_data["driver_id"])
            driver_sha256 = switch_data.get("driver_sha256", "unknown")
            driver_filename = switch_data.get("driver_filename", "driver.zip")
            connection_type = switch_data.get("connection_type", "Layer 3 Switch")
            context = build_context(switch_data, switch_uuid, WIRING_SYSTEM_USER, res_uuid)
            password_keys = extract_password_keys(template_data, context)
            async with get_db_session() as db:
                try:
                    driver_path = await load_driver(
                        db, driver_id, driver_sha256, driver_filename, connection_type
                    )
                except Exception as exc:  # noqa: BLE001 - a load failure strands the switch
                    load_error, load_attempts = _wiring_load_failure(exc, switch_id)
                else:
                    # ADR 0014 addendum X-G (issue #755): read the capability
                    # claim from the metadata the load just cached, so the
                    # `virtual_router` keyword reaches only a driver that
                    # declared it. Read AFTER load_driver, never before: the
                    # cache row is what load_driver writes, and it is keyed on
                    # driver_id alone, so a pre-load read can answer from a
                    # stale SHA256's metadata.
                    metadata = await get_driver_metadata(db, driver_id)
                    supports_vrf = bool(metadata.get("supports_vrf", False))

        # Issue #1823: a stale pin the reconcile settles is parked and held here, where
        # a retry pass would claim it, so its hold starts at its own drive; the
        # deprovision removes what the parked pin records.
        if direction == "deprovision" and parks is not None and parks.planned(switch_id):
            async with get_db_session() as db:
                parked = await parks.park(db, switch_id)
            if parked is None:
                continue
            routes = parked.routes or []

        if load_error is not None or driver_path is None:
            async with get_db_session() as db:
                if direction == "reconcile":
                    await record_route_reconcile_failed(
                        db, res_uuid, switch_id, load_attempts, load_error, previous_routes
                    )
                else:
                    await record_route_failed(
                        db,
                        res_uuid,
                        switch_id,
                        union_routes(routes, residue),
                        load_attempts,
                        load_error,
                        intended=intended,
                        row_id=retry_ids.get(switch_id),
                        claims=claims,
                    )
            continue

        # The route operations this switch's drive makes between its login and logout,
        # fixed here, before the claim, so the claim is sized from the exact sequence
        # driven below (issue #1482).
        if direction == "reconcile":
            drive_sequence = [("remove_route", r) for r in remove_routes] + [
                ("configure_route", r) for r in add_routes
            ]
        else:
            drive_sequence = [("remove_route", r) for r in residue] + [(method, r) for r in routes]

        # Per-row drive claim (issue #817): an L3 row is the whole per-switch pin, so
        # the claim is taken here, immediately before this switch's first driver call,
        # and a pin the other retry channel holds is left entirely alone. The one
        # claim covers the login, every route operation, and the logout, so its
        # budget is sized for all of them (issue #1482). The claim also requires the pin
        # to still intend this item's direction (issue #1496): RELEASED for a
        # deprovision, ACTIVE for a provision. A reconcile item has no retry row id, so
        # its claim is always granted and its `intended` is never compared.
        if claims is not None:
            async with get_db_session() as db:
                if not await claims.claim(
                    db,
                    RouteAssignment,
                    retry_ids.get(switch_id),
                    intended=intended,
                    budget=l3_pin_claim_budget(len(drive_sequence)),
                ):
                    continue

        redacted = redact_context_for_logging(context, password_keys)
        async with get_db_session() as db:
            login_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "login",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            login_started = datetime.now(timezone.utc)
            login_ok, login_attempts, login_err, login_result = await _run_driver_with_retry(
                driver_path, "login", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                login_run,
                "SUCCESS" if login_ok else "FAILED",
                output=(
                    json.dumps(login_result["output"], default=str)
                    if login_ok and login_result
                    else None
                ),
                error=None if login_ok else login_err,
                started_at=login_started,
                completed_at=datetime.now(timezone.utc),
            )
            if not login_ok:
                if direction == "reconcile":
                    await record_route_reconcile_failed(
                        db,
                        res_uuid,
                        switch_id,
                        login_attempts,
                        f"driver login failed: {login_err}",
                        previous_routes,
                    )
                else:
                    await record_route_failed(
                        db,
                        res_uuid,
                        switch_id,
                        union_routes(routes, residue),
                        login_attempts,
                        f"driver login failed: {login_err}",
                        intended=intended,
                        row_id=retry_ids.get(switch_id),
                        claims=claims,
                    )
                continue

            switch_ok = True
            switch_attempts = 0
            switch_last_error: str | None = None

            # Removals that did not confirm (issue #1001): with the routes this pass
            # configured, they are what may still be installed if the switch fails.
            unremoved: list[dict] = []
            for op_method, route in drive_sequence:
                ok, attempts, err = await _drive_l3_route(
                    db,
                    switch_uuid,
                    driver_id,
                    driver_sha256,
                    driver_path,
                    op_method,
                    context,
                    password_keys,
                    redacted,
                    res_uuid,
                    route,
                    supports_vrf,
                )
                if not ok:
                    switch_ok = False
                    switch_attempts += attempts
                    switch_last_error = err
                    if op_method == "remove_route":
                        unremoved.append(route)

            logout_run = await create_execution_run(
                db,
                switch_uuid,
                driver_id,
                driver_sha256,
                "logout",
                WIRING_SYSTEM_USER,
                redacted,
                res_uuid,
                initiator=RunInitiator.WIRING,
            )
            logout_started = datetime.now(timezone.utc)
            logout_ok, _la, logout_err, logout_result = await _run_driver_with_retry(
                driver_path, "logout", context, password_keys, device_id=switch_uuid
            )
            await store_run_result(
                db,
                logout_run,
                "SUCCESS" if logout_ok else "FAILED",
                output=(
                    json.dumps(logout_result["output"], default=str)
                    if logout_ok and logout_result and logout_result.get("output")
                    else None
                ),
                error=None if logout_ok else logout_err,
                started_at=logout_started,
                completed_at=datetime.now(timezone.utc),
            )

            if direction == "reconcile":
                if switch_ok:
                    # What the switch now holds is the full target intent, or, when
                    # `frozen_now` caught the freeze at the top of this switch's
                    # processing (skipping `add_routes`), no more than the prior pin. Freeze
                    # is monotonic (never reverts), so the record then sees it too and parks
                    # the pin FAILED intended RELEASED with these routes added to its own
                    # (a superset of what is installed, which is safe: removing an
                    # already-removed route is idempotent).
                    new_pin = previous_routes if frozen_now else item.get("intent") or []
                    await record_route_reconciled(db, res_uuid, switch_id, new_pin, previous_routes)
                else:
                    # Issue #1001: what may now be on the switch is the previous pin
                    # minus the removals that confirmed, plus every route this pass
                    # tried to add.
                    removed = routes_not_in(remove_routes, unremoved)
                    await record_route_reconcile_failed(
                        db,
                        res_uuid,
                        switch_id,
                        switch_attempts or 1,
                        switch_last_error,
                        previous_routes,
                        possibly_installed=union_routes(
                            routes_not_in(previous_routes, removed), add_routes
                        ),
                    )
            elif switch_ok:
                if direction == "provision":
                    await record_route_active(db, res_uuid, switch_id, routes)
                else:
                    # Issue #1987: the pin this removal was driven for when the item
                    # names one (a pin the teardown parked, a retry's pin), so a key that
                    # also holds another pin never has that one released instead.
                    await release_route_membership(
                        db,
                        res_uuid,
                        switch_id,
                        row_id=item.get("row_id") or retry_ids.get(switch_id),
                    )
            else:
                # A failed provision keeps its own routes plus any residue whose removal
                # did not confirm (issue #1001); a failed deprovision drives no residue,
                # so this is its `routes` unchanged. Route calls before the failure may
                # have changed the switch and only this write records them, so it lands
                # as on main unless another retry pass holds a live claim (#1479).
                await record_route_failed(
                    db,
                    res_uuid,
                    switch_id,
                    union_routes(routes, unremoved if direction == "provision" else []),
                    switch_attempts or 1,
                    switch_last_error,
                    intended=intended,
                    row_id=retry_ids.get(switch_id),
                    claims=claims,
                    holder_or_unclaimed=True,
                )


def _route_set_identity_keys(routes: list[dict]) -> set[str]:
    """The shared herd_common route identity, applied to a plain route-dict list
    (ADR 0014 addendum X-E, issue #757): used to diff a pinned set against fork
    intent by identity, never by raw dict equality (key order, an absent vs. null
    `virtual_router`, etc. must not read as a difference)."""
    return {
        route_identity_key(
            r.get("destination"), r.get("interface"), r.get("next_hop"), r.get("virtual_router")
        )
        for r in routes
    }


async def _reconcile_l3_adjacency(
    reservation_id: str,
    intended_wires: list[dict],
    l3_intent: dict[str, list[dict]],
    ctx: UpstreamReader,
    get_db_session,
    *,
    holds: "ParkHolds | None" = None,
) -> None:
    """Full L3 adjacency reconcile against cabling's intended wires and routing
    intent (ADR 0009 phase 5; intent precedence and delta added ADR 0014 phase 3,
    issue #34).

    L3 adjacency is ALWAYS a full reconcile (not a per-hop delta), on every apply (delta,
    heal, or gap): many hops can imply the same switch's adjacency, so a released hop alone
    cannot prove adjacency ended; only the intended set can. Derives the intended adjacency
    (option C, widened by ADR 0014 addendum X-B when `l3_intent` names a trunk-skipped
    switch), diffs against this reservation's ACTIVE route pins, and drives
    deprovisions-then-provisions-then-reconciles through the shared _apply_l3_adjacency.
    Runs AFTER the L2 pass (Decision 4 ordering).

    Route content precedence (ADR 0014 Decision 2, addendum X2), per switch: when the
    fork carries `l3_intent` for it, that IS the route set, full stop; otherwise today's
    rule is unchanged (an existing non-RELEASED pin reused verbatim, issue #20, or the
    switch's latest config version on a genuinely fresh provision). A switch newly
    joining adjacency with intent goes through the ordinary provision path (Decision 4)
    with the route list being the intent. A switch that STAYS adjacent across this apply
    (already has an ACTIVE pin, still intended) is normally left untouched (the #20
    "pinned, never re-derived" rule) UNLESS it carries intent, in which case Decision 3's
    delta reconcile applies: `removes = pinned - intent`, `adds = intent - pinned` by
    identity, no-op when both are empty (S5's identical shape: only an actual delta pays
    for a drive). A switch whose intent was REMOVED while it stays adjacent keeps its
    currently-applied set (addendum X4): intent disappearing is not a teardown signal.

    Before any intent-driven switch is added to `provisions` or a reconcile item, its
    routes pass `_gate_l3_drive_routes` (ADR 0014 addenda X-A, X-F): a gate failure lands
    the switch FAILED with the gate's reason and drives nothing for it this pass, exactly
    like an unresolvable switch or driver load failure.

    `holds` is the pass's `wiring_claim.ParkHolds` (issue #1823), which the park of each
    stale pin records its hold in; handle_wiring_changed passes the one it clears at
    the end of the pass. Called with none, this opens and clears its own.
    """
    from app.services.route_service import (
        failed_route_assignments_for_reservation,
        get_effective_pinned_routes,
        get_route_assignments,
        park_stale_route_build,
        record_route_failed,
        record_route_reconcile_failed,
        release_unapplied_route_pin,
    )
    from app.services.wiring_claim import RemovalParks, park_holds_cleared_at_end

    if holds is None:
        async with park_holds_cleared_at_end(get_db_session) as own:
            return await _reconcile_l3_adjacency(
                reservation_id, intended_wires, l3_intent, ctx, get_db_session, holds=own
            )

    intended = await _derive_l3_adjacency(intended_wires, ctx, l3_intent)
    # ADR 0014 addendum X-K (issue #756): the same intended wires, grouped as
    # per-device port sets, so the drive-time gate can judge which PORT a route's
    # interface claims, not merely that the switch is adjacent.
    wired_ports = _wired_ports_by_device(intended_wires)

    async with get_db_session() as db:
        # FAILED first, then ACTIVE, as the L1 pass reads them: a retry's provision recorded
        # between the two reads is then in the second list.
        failed_rows = await failed_route_assignments_for_reservation(db, reservation_id)
        active_rows = await get_route_assignments(db, reservation_id)
    current: dict[str, object] = {str(row.device_id): row for row in active_rows}

    # Stale-build widening (issue #491): FAILED intended-ACTIVE pins whose switch left
    # the intended adjacency join the DEPROVISION side so the failed provision is
    # settled instead of being rebuilt forever by the retry channel. The ADD diff below
    # deliberately keeps comparing intended against ACTIVE rows ONLY: widening it would
    # make a failed-but-still-intended switch look "current" and stop being rebuilt
    # (the load-bearing asymmetry). Pinned-reason rows (switch/template/driver gone)
    # never reached a driver and stay parked; their recovery is a re-save. The #20 pin
    # lifecycle is untouched: the settlement deprovisions the row's PINNED set verbatim.
    stale_rows = [
        row
        for row in failed_rows
        if row.intended == "ACTIVE"
        and str(row.device_id) not in intended
        and str(row.device_id) not in current
        and not (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES)
    ]

    add_switches = intended - set(current.keys())
    remove_switches = set(current.keys()) - intended
    stay_switches = set(current.keys()) & intended

    provisions: list[dict] = []
    for switch_id in add_switches:
        intent_routes = l3_intent.get(switch_id)
        if intent_routes:
            clean, reason = await _gate_l3_drive_routes(
                switch_id,
                intent_routes,
                ctx,
                get_db_session,
                wired_ports=wired_ports.get(switch_id, set()),
            )
            if reason is not None:
                async with get_db_session() as db:
                    await record_route_failed(
                        db, reservation_id, switch_id, None, 0, reason, intended="ACTIVE"
                    )
                continue
            provisions.append({"device_id": switch_id, "routes": clean})
            continue
        # None also for a FAILED row that records no routes: a gate refusal recorded
        # before anything was applied is not an applied set, so it falls back to the
        # configured routes like a fresh provision (issue #1004, ADR 0014 Decision 2).
        async with get_db_session() as db:
            pinned = await get_effective_pinned_routes(db, reservation_id, switch_id)
        if pinned is None:
            try:
                detail = await ctx.get_latest_config(switch_id)
            except StoredConfigRefused:
                # Inventory refused the stored latest version (issue #1842): its routes
                # are unknown, not absent, so the switch is recorded FAILED, the way the
                # gate records an intent it cannot judge, never skipped or released as
                # having none. Nothing is driven or removed (WIRE-ORDER-14).
                async with get_db_session() as db:
                    await record_route_failed(
                        db,
                        reservation_id,
                        switch_id,
                        None,
                        0,
                        L3_SWITCH_UNCONFIGURED_REASON,
                        intended="ACTIVE",
                    )
                continue
            pinned = ((detail or {}).get("config") or {}).get("routes") or []
        if not pinned:
            logger.info(
                "L3 switch %s has no routes in its latest config version; "
                "skipping adjacency provision for reservation %s",
                switch_id,
                reservation_id,
            )
            # Nothing installed and nothing due: an unapplied refused row is settled
            # rather than left FAILED with a stale reason (issue #1004, WIRE-L3-4).
            async with get_db_session() as db:
                await release_unapplied_route_pin(db, reservation_id, switch_id)
            continue
        provisions.append({"device_id": switch_id, "routes": pinned})

    deprovisions: list[dict] = []
    for switch_id in remove_switches:
        row = current[switch_id]
        deprovisions.append({"device_id": switch_id, "routes": row.routes})
    l3_parks = RemovalParks(park_stale_route_build, WIRING_STALE_BUILD_REASON, holds)
    for row in stale_rows:
        # The pin's direction is flipped (the park) at its own step in the apply, after
        # its switch's driver load and before its login, and the park leaves it held
        # (issue #1823); remove_route then drives the routes the parked pin records,
        # and either release_route_membership flips the row RELEASED (it matches FAILED
        # rows) or a failure re-parks it FAILED intended RELEASED for the retry
        # channels, clearing the hold.
        l3_parks.plan(str(row.device_id), row.id)
        deprovisions.append({"device_id": str(row.device_id), "routes": row.routes or []})

    reconciles: list[dict] = []
    for switch_id in stay_switches:
        intent_routes = l3_intent.get(switch_id)
        if not intent_routes:
            continue  # today's rule: a config-derived switch never re-derives on a save
        row = current[switch_id]
        pinned_routes = row.routes or []
        pinned_keys = _route_set_identity_keys(pinned_routes)
        intent_keys = _route_set_identity_keys(intent_routes)
        if pinned_keys == intent_keys:
            continue  # unchanged: no drive, no bookkeeping (S5's delta-gating shape)
        clean, reason = await _gate_l3_drive_routes(
            switch_id,
            intent_routes,
            ctx,
            get_db_session,
            wired_ports=wired_ports.get(switch_id, set()),
        )
        if reason is not None:
            async with get_db_session() as db:
                await record_route_reconcile_failed(
                    db, reservation_id, switch_id, 0, reason, pinned_routes
                )
            continue
        clean_keys = {
            route_identity_key(
                r.get("destination"), r.get("interface"), r.get("next_hop"), r.get("virtual_router")
            ): r
            for r in clean
        }
        remove_routes = [
            r
            for r in pinned_routes
            if route_identity_key(
                r.get("destination"), r.get("interface"), r.get("next_hop"), r.get("virtual_router")
            )
            not in clean_keys
        ]
        add_routes = [r for key, r in clean_keys.items() if key not in pinned_keys]
        if not remove_routes and not add_routes:
            continue
        reconciles.append(
            {
                "device_id": switch_id,
                "remove_routes": remove_routes,
                "add_routes": add_routes,
                "intent": clean,
                "previous_routes": pinned_routes,
            }
        )

    if not provisions and not deprovisions and not reconciles:
        return

    await _apply_l3_adjacency(
        reservation_id,
        deprovisions,
        provisions,
        ctx,
        get_db_session,
        reconciles=reconciles,
        parks=l3_parks,
    )


# Outcomes handle_wiring_changed returns (issue #2107). The consumer ignores them; the
# wiring lag sweep logs a recovery only for WIRING_PASS_APPLIED.
WIRING_PASS_APPLIED = "applied"
WIRING_PASS_FROZEN = "frozen"
WIRING_PASS_STALE = "stale"
WIRING_PASS_IGNORED = "ignored"
# The outcome reconcile_lagging_wiring returns when another pass of the reservation
# holds its pass slot, in this process or on another replica.
WIRING_PASS_BUSY = "busy"

# One asyncio.Lock per reservation whose wiring pass runs in this process (issue
# #2107), the first half of the pass slot (`wiring_pass_slot`). Weak values: a lock
# lives only while a pass holds or waits on it. Keyed on the canonical reservation id
# (`_pass_slot_key`).
_WIRING_PASS_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()

# The second half of the pass slot: a session-level Postgres advisory lock on this
# string key plus the canonical reservation id (hashed server-side,
# herd_common.advisory_lock), shared by every replica.
WIRING_PASS_LOCK_PREFIX = "herd-execution-wiring-pass:"

# The bound on one held read of `WiringPassSlot.ensure_held` (issue #2115): a read with
# no answer within it is cut off and counted as a lost lock, like a read that raises, so
# a pass whose database stopped answering stops instead of waiting on the network.
WIRING_PASS_HELD_READ_DEADLINE_SECONDS = 5


def _pass_slot_key(reservation_id) -> str:
    """The canonical text of `reservation_id` (lower case, hyphenated) that both locks
    of the pass slot and `wiring_pass_running` key on (issue #2115), so an upper-case
    or unhyphenated form of one id meets the same locks. Raises ValueError when the id
    is not a UUID."""
    return str(uuid.UUID(str(reservation_id)))


def _wiring_pass_lock(reservation_id) -> asyncio.Lock:
    key = _pass_slot_key(reservation_id)
    lock = _WIRING_PASS_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _WIRING_PASS_LOCKS[key] = lock
    return lock


def wiring_pass_running(reservation_id) -> bool:
    """Whether a wiring pass of `reservation_id` holds or waits for its slot in this
    process now (its in-process lock is taken). False for an id that is not a UUID: no
    pass runs under one."""
    try:
        key = _pass_slot_key(reservation_id)
    except ValueError:
        return False
    lock = _WIRING_PASS_LOCKS.get(key)
    return lock is not None and lock.locked()


class WiringPassLockLost(Exception):
    """A wiring pass found its cross-replica pass lock no longer held (issue #2115):
    the lock's connection was lost (a Postgres restart or failover, a terminated
    backend, a network drop, `idle_session_timeout`), and Postgres released the lock
    with it. The pass stops before its next device write or its stamp; the consumer
    naks the event and the wiring lag sweep counts the reservation failed."""


class WiringPairHeld(TransientUpstreamError):
    """Another pass was driving an L1 pair (issue #2283) or an L2 port (WIRE-L2-9) the other
    way when a wiring_changed pass reached it (`ParkHolds.opposed`): building one the fork no
    longer asks for, or removing one it asks for. The pass left it to that drive, so once the
    drive ends the switch may not hold what the fork asks for. Raised after the pass did
    everything else and before its stamp, so the event is applied again like one whose
    upstream did not answer: nacked with the usual delays, then the lag sweep's."""


class WiringPassSlot:
    """What `wiring_pass_slot` yields: `held`, whether this pass holds the slot, and
    `ensure_held`, the check a pass makes before each layer and before its stamp."""

    def __init__(self, held: bool, conn=None, key: str | None = None) -> None:
        self.held = held
        self._conn = conn
        self._key = key

    async def ensure_held(self, reservation_id, step: str) -> None:
        """Raise WiringPassLockLost unless this pass still holds its slot: the lock
        connection's backend still holds the advisory lock (`session_lock_held`). A read
        that raises (a gone backend) counts as lost, and so does one with no answer
        within WIRING_PASS_HELD_READ_DEADLINE_SECONDS (logged as TimeoutError); a
        cancellation from outside passes through unchanged, since `asyncio.timeout`
        turns into TimeoutError only the cancellation its own deadline made. No SQL
        when no lock connection was needed (a database that is not Postgres)."""
        if not self.held:
            raise WiringPassLockLost(step)
        if self._conn is None:
            return
        try:
            async with asyncio.timeout(WIRING_PASS_HELD_READ_DEADLINE_SECONDS):
                held = await session_lock_held(self._conn, self._key)
            error_class = None
        except Exception as exc:
            held, error_class = False, type(exc).__name__
        if held:
            return
        logger.warning(
            "wiring pass lock lost; the pass stops before its next write",
            extra={
                "action": "wiring_pass_lock_lost",
                "reservation_id": str(reservation_id),
                "step": step,
                "error_class": error_class,
            },
        )
        raise WiringPassLockLost(step)


@asynccontextmanager
async def _replica_pass_lock(get_db_session, slot_key: str, *, wait: bool):
    """Yield the WiringPassSlot of the reservation's cross-replica pass lock.

    A session-level advisory lock (`session_lock` when `wait`, else `session_try_lock`)
    on a connection of its own from `herd_common.advisory_lock.dedicated_connection`
    (issue #2115): outside the service's pool, in AUTOCOMMIT mode, so the pass pins no
    pooled connection for its lock and no database transaction stays open across its
    driver and HTTP calls. Released by `session_unlock` when the block ends, then the
    connection is closed, which ends its session; if the block or the unlock raised
    (cancellation included), the connection is invalidated instead. Either way no lock
    outlives the block on a live session. Held with no SQL on a database that is not
    Postgres. `slot_key` is the canonical reservation id (`_pass_slot_key`).
    """
    async with get_db_session() as db:
        engine = getattr(db, "bind", None)
    if engine is None or not is_postgres_dialect(engine.dialect.name):
        yield WiringPassSlot(True)
        return
    key = f"{WIRING_PASS_LOCK_PREFIX}{slot_key}"
    async with dedicated_connection(engine) as conn:
        if wait:
            await session_lock(conn, key)
            held = True
        else:
            held = await session_try_lock(conn, key)
        if not held:
            yield WiringPassSlot(False)
            return
        try:
            yield WiringPassSlot(True, conn, key)
        except BaseException:
            # The pass raised: release on a live connection if it can; the
            # invalidate that follows ends the session and the lock anyway.
            with suppress(Exception):
                await session_unlock(conn, key)
            raise
        await session_unlock(conn, key)


@asynccontextmanager
async def wiring_pass_slot(get_db_session, reservation_id, *, wait: bool = True):
    """Yield the WiringPassSlot of `reservation_id`'s wiring pass slot (#2107).

    The slot is the reservation's in-process lock, then its cross-replica advisory
    lock (`_replica_pass_lock`), always taken in that order and both keyed on the
    canonical id (`_pass_slot_key`; an id that is not a UUID raises ValueError before
    either is taken). Every wiring pass holds it from its frozen and version read to
    its stamp, so no two passes of one reservation run at once on any replica: a later
    pass reads cabling's intent and the ledger only after the earlier one stamped. If
    the lock's connection is lost mid-pass (a Postgres restart, a terminated backend,
    `idle_session_timeout`), Postgres releases the lock and another pass can enter; the
    first finds out at its next `ensure_held` (before each layer and before its stamp)
    and stops there with WiringPassLockLost. With `wait` (the consumer) it waits for
    both and yields a held slot; without (the wiring lag sweep) it yields one whose
    `held` is False at once when either is taken. What it holds across the pass: one
    Postgres connection outside the service's pool, idle outside any transaction.
    """
    slot_key = _pass_slot_key(reservation_id)
    lock = _wiring_pass_lock(slot_key)
    if not wait and lock.locked():
        yield WiringPassSlot(False)
        return
    async with lock:
        async with _replica_pass_lock(get_db_session, slot_key, wait=wait) as slot:
            yield slot


async def handle_wiring_changed(
    event_data: dict,
    get_db_session,
    dedupe_key: str | None = None,
    *,
    reader: UpstreamReader | None = None,
) -> str:
    """Consume reservation.wiring_changed: ordered, connection-driven reconcile.

    Returns WIRING_PASS_APPLIED when the passes ran and the version was stamped,
    WIRING_PASS_FROZEN or WIRING_PASS_STALE for the two no-ops below, and
    WIRING_PASS_IGNORED for an event missing its reservation or version. The whole
    pass, from the frozen and version read to the stamp, runs in the reservation's
    pass slot (`wiring_pass_slot`, issue #2107), which it waits for: a pass of the same
    reservation running in this process or on another replica (another consumer, or
    the wiring lag sweep) finishes first, and this one then reads its stamp.

    The ordering decision (ADR 0007 Decision 4), against
    reservation_wiring_state.last_applied_fork_version (LA):

      - frozen reservation:            no-op ack before any driver call (Decision 7).
      - fork_version <= LA:            stale/duplicate delivery, no-op ack.
      - anything else:                 full reconcile from cabling's intended set.

    Every layer reconciles against that set, L1 too since issue #2283. The event's
    `released` and `built` are the cables a save added and dropped, for the record, and
    are not read: a line's cross-connect needs every cable of the line, and a save that
    moves one end of a line keeps the cable at the other end, so neither list holds the
    pair. The ledger says what is connected, and the set what should be.

    The version is stamped after the pass even when it left FAILED rows (the version
    was processed). An UPSTREAM cabling/inventory failure raises TransientUpstreamError
    and NAKs, and so does WiringPairHeld, a pair a retry pass was driving the other way;
    a per-connection DRIVER failure lands a FAILED row and acks (Decision 7).

    Right after the fork read, the protected ports of every device an intended wire
    names are read in one `get_protected_ports` call (BB-PROT-5), so the layers below
    find them in the reader's cache, and a cabling outage NAKs the event before any
    driver call.

    Every read goes through one UpstreamReader for the event, opened by open_reader
    from `reader` (None opens a new one; a supplied one gives a fresh() copy).
    """
    reservation_id = event_data.get("reservation_id")
    fork_version = event_data.get("fork_version")

    if reservation_id is None or fork_version is None:
        logger.warning("wiring_changed event missing reservation_id or fork_version; ignoring")
        return WIRING_PASS_IGNORED
    try:
        reservation_id = _pass_slot_key(reservation_id)
    except ValueError:
        # Issue #2115: no pass slot is taken under a key no other pass uses.
        logger.warning("wiring_changed event reservation_id is not a UUID; ignoring")
        return WIRING_PASS_IGNORED

    async with wiring_pass_slot(get_db_session, reservation_id, wait=True) as slot:
        return await _apply_wiring_changed(
            reservation_id, fork_version, get_db_session, reader, slot=slot
        )


async def _apply_wiring_changed(
    reservation_id, fork_version, get_db_session, reader, *, slot
) -> str:
    """handle_wiring_changed's pass, run under the reservation's pass lock. `slot` is
    the WiringPassSlot it runs in: the pass asks `slot.ensure_held` before each layer
    (L1, L2, L3) and right before its stamp, and stops with WiringPassLockLost there
    when its lock was lost (issue #2115)."""
    from app.services.l1_assignment_service import get_wiring_state, stamp_last_applied

    # Frozen guard (Decision 7): a wiring_changed for an ended reservation is a no-op
    # before any driver call. Read once, up front.
    async with get_db_session() as db:
        state = await get_wiring_state(db, reservation_id)
        if state is not None and state.frozen:
            logger.info(
                "wiring_changed for frozen reservation %s (version %s); no-op",
                reservation_id,
                fork_version,
            )
            return WIRING_PASS_FROZEN
        last_applied = state.last_applied_fork_version if state is not None else None

    # Stale or duplicate: the version was already applied. No-op.
    if last_applied is not None and fork_version <= last_applied:
        logger.info(
            "wiring_changed version %s <= last_applied %s for reservation %s; stale no-op",
            fork_version,
            last_applied,
            reservation_id,
        )
        return WIRING_PASS_STALE

    from app.services.wiring_claim import RemovalParks, park_holds_cleared_at_end

    # Issue #1823: the stale builds this pass settles on every layer are parked at their
    # own step and held until their removal is recorded; whatever hold is still this
    # pass's when it ends (it returned, raised, or was cancelled) is cleared here.
    async with park_holds_cleared_at_end(get_db_session) as holds, open_reader(reader) as ctx:
        # Every layer is ALWAYS a full reconcile against cabling's intended set: a
        # released hop cannot prove a membership should leave (ADR 0009 phase 4), nor
        # name the pair it was half of (issue #2283); only the intended set can. The fork
        # stores L1-hop-only rows, so this is the complete recorded-hop set that L2
        # membership is derived from too (option C). The fork's resolved L3 routing
        # intent, grouped by switch device id (ADR 0014 phase 3, issue #34), rides along
        # on the SAME fetch (ForkIntent.l3_routes), never a second HTTP call.
        desired_wires = await ctx.read_fork_intent(str(reservation_id))
        # BB-PROT-5: the protected ports of every device the pass can touch, in one
        # read before any driver call; an outage defers the whole pass (NAK).
        await ctx.get_protected_ports(_wire_device_ids(desired_wires))
        l3_intent_by_switch = getattr(desired_wires, "l3_routes", {}) or {}
        desired_by_switch, unresolvable = await _wires_to_switch_pairs(desired_wires, ctx)

        # Convergent reconcile against the current ACTIVE rows: release ACTIVE pairs
        # not desired, build desired pairs not yet ACTIVE.
        async with get_db_session() as db:
            from app.services.l1_assignment_service import (
                active_assignments_for_reservation,
                failed_assignments_for_reservation,
            )
            from app.services.l1_assignment_service import (
                canonical_port_pair as _canon,
            )

            # FAILED first, then ACTIVE: a retry's connect recorded between the two reads
            # is then in the second list, or in both.
            failed_rows = await failed_assignments_for_reservation(db, reservation_id)
            active_rows = await active_assignments_for_reservation(db, reservation_id)
        current: dict[tuple[str, str, str], None] = {}
        for row in active_rows:
            ca, cb = _canon(row.port_a, row.port_b)
            current[(str(row.switch_device_id), ca, cb)] = None
        # Stale-build widening (issue #491): FAILED intended-ACTIVE rows join the
        # RELEASE diff so a build that failed and then lost its intent (a fork
        # re-save removed the wiring) is settled instead of surviving as a row the
        # retry channel rebuilds forever. Scoped to hardware-retryable failures:
        # a pinned-reason row (unresolvable / not-a-simple-chain) never reached a
        # driver, is keyed on raw hop endpoints rather than a switch pair, and its
        # documented recovery is a re-save, so it is not a release candidate.
        failed_intended_active: dict[tuple[str, str, str], object] = {}
        for row in failed_rows:
            if row.intended != "ACTIVE":
                continue
            if (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES):
                continue
            ca, cb = _canon(row.port_a, row.port_b)
            failed_intended_active[(str(row.switch_device_id), ca, cb)] = row
        desired: dict[tuple[str, str, str], tuple[str, str, str | None]] = {}
        for switch_id, pairs in desired_by_switch.items():
            for port_a, port_b, phys in pairs:
                ca, cb = _canon(port_a, port_b)
                desired[(switch_id, ca, cb)] = (port_a, port_b, phys)

        # The asymmetry is load-bearing (issue #491): releases diff against
        # (ACTIVE UNION FAILED intended-ACTIVE) so stale failed builds are settled,
        # but builds keep diffing desired against ACTIVE rows ONLY. Widening the
        # build diff would make a failed-but-still-intended pair look "current" and
        # stop being rebuilt by the reconcile, a regression. The one exception (issue
        # #2283) is such a pair whose attempts reached the retry cap: the fork asked for it
        # already when it failed, so this version did not change it, and it waits for a
        # manual retry as it does with the tick. A pinned reason is no part of that, since
        # a re-save is its recovery.
        past_cap = {
            key
            for key, row in failed_intended_active.items()
            if row.attempts >= settings.wiring_retry_max_attempts
        }
        release_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
        build_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
        for key in current.keys() - desired.keys():
            switch_id, ca, cb = key
            release_by_switch.setdefault(switch_id, []).append((ca, cb, None))
        stale_keys = failed_intended_active.keys() - desired.keys() - current.keys()
        from app.services.l1_assignment_service import park_stale_l1_build

        l1_parks = RemovalParks(park_stale_l1_build, WIRING_STALE_BUILD_REASON, holds)
        for key in stale_keys:
            switch_id, ca, cb = key
            stale_row = failed_intended_active[key]
            # The row's direction is flipped (the park) at its own step in the
            # apply, right before the release path's pair_needs_release gate, which
            # then admits it, and the park leaves it held (issue #1823); the
            # disconnect then either flips it RELEASED (release_l1_connection
            # matches FAILED rows) or re-parks it FAILED intended RELEASED for the
            # retry channels, clearing the hold.
            l1_parks.plan(key, stale_row.id)
            release_by_switch.setdefault(switch_id, []).append((ca, cb, None))
        for key in desired.keys() - current.keys() - past_cap:
            switch_id, ca, cb = key
            build_by_switch.setdefault(switch_id, []).append(desired[key])

        await slot.ensure_held(reservation_id, "l1")
        await _apply_wiring_pairs(
            str(reservation_id),
            release_by_switch,
            build_by_switch,
            unresolvable,
            ctx,
            get_db_session,
            parks=l1_parks,
        )

        await slot.ensure_held(reservation_id, "l2")
        # L2 membership reconcile runs AFTER the L1 pass (Decision 4 ordering: L2 removes
        # land after L1 builds), always as a full reconcile against the intended wires.
        await _reconcile_l2_memberships(
            str(reservation_id), desired_wires, ctx, get_db_session, holds=holds
        )

        await slot.ensure_held(reservation_id, "l3")
        # L3 adjacency reconcile runs AFTER the L2 pass (Decision 4 ordering: L3 deprovision
        # then provision, all after L2), always a full reconcile against the SAME intended
        # wires fetched once above (derive both layers from one fetch, never fetch twice).
        # The fork's L3 routing intent (ADR 0014 phase 3) rode along on that same fetch.
        await _reconcile_l3_adjacency(
            str(reservation_id),
            desired_wires,
            l3_intent_by_switch,
            ctx,
            get_db_session,
            holds=holds,
        )
        if holds.opposed:
            raise WiringPairHeld(
                f"{len(holds.opposed)} pair(s) or port(s) of reservation {reservation_id} are "
                "being driven the other way by a retry"
            )

    # Advance the monotonic marker: the version was processed (Decision 4/6), even if
    # the pass left FAILED rows for the Decision 6 retry channel.
    async with get_db_session() as db:
        await slot.ensure_held(reservation_id, "stamp")
        await stamp_last_applied(db, reservation_id, fork_version)

    logger.info(
        "Applied wiring_changed version %s for reservation %s",
        fork_version,
        reservation_id,
    )
    return WIRING_PASS_APPLIED


# The outcome reconcile_lagging_wiring returns when reservations does not corroborate
# a wiring_changed for the reservation (the consumer's corroboration gate, section 8.2).
WIRING_PASS_UNVERIFIED = "unverified"


async def reconcile_lagging_wiring(
    reservation_id,
    fork_version: int,
    get_db_session,
    *,
    client,
    reader: UpstreamReader | None = None,
) -> str:
    """The wiring lag sweep's pass for one reservation (issue #2107).

    Tries the reservation's pass slot first (`wiring_pass_slot` without waiting) and
    returns WIRING_PASS_BUSY when another pass holds it, here or on another replica,
    with nothing read or driven. Holding it, runs the consumer's own path for a
    delta-less (heal) reservation.wiring_changed at `fork_version`: the corroboration
    gate (`_verify_reservation_event`, over `client`), then the handler's pass, whose
    frozen and version checks, full reconcile, and stamp are the consumer's. Returns
    WIRING_PASS_UNVERIFIED when reservations does not corroborate the event (nothing
    more is read or driven), else the pass's outcome. Raises what the slot, the gate,
    or the pass raises: TransientUpstreamError when an upstream gives no answer,
    PermanentEventError, or anything else. The sweep never publishes to, reads, or
    acks the dead-letter stream.
    """
    event_data = {
        "event": WIRING_CHANGED_EVENT,
        "reservation_id": str(reservation_id),
        "fork_version": fork_version,
        "released": None,
        "built": None,
    }
    async with wiring_pass_slot(get_db_session, reservation_id, wait=False) as slot:
        if not slot.held:
            return WIRING_PASS_BUSY
        verification = await _verify_reservation_event(event_data, client)
        if verification is not None and not verification.verified:
            return WIRING_PASS_UNVERIFIED
        return await _apply_wiring_changed(
            str(reservation_id), fork_version, get_db_session, reader, slot=slot
        )


async def _teardown_from_ledgers(
    reservation_id: str,
    ctx: UpstreamReader,
    get_db_session,
) -> None:
    """Release a reservation's applied wiring from the three ledgers (ADR 0009 phase 6).

    The terminal-transition teardown (cancelled/completed/failed). Instead of resolving
    teardown work from the device set (the legacy _resolve_l{1,2,3}_switch_operations
    resolvers, which keep serving provisioning until phase 7), release exactly what the
    ledgers record as applied. The reservation is ending, so every ACTIVE row is due for
    removal; the pass drives the SAME shared apply functions the wiring_changed reconcile
    and both retry channels use, so result gating, the issue #412 guard, FAILED
    intended-RELEASED rows on a driver failure (retryable through the phase-3
    direction-scoped channels, which discharges the issue #244 posture: a teardown driver
    failure is now visible and retryable instead of a silently stranded ACTIVE row),
    attempts accumulation, the L2 allocation lifecycle coupling, and the issue #20 pin
    semantics all come for free. No execution-run applied-state scan is consulted (the old
    action_succeeded_for_reservation helper was deleted in phase 7 with the legacy resolvers):
    an ACTIVE l1_connection_assignments row IS an applied pair (a connect only flips ACTIVE
    on a gated driver success), so reading the ACTIVE set gives the issue #244
    applied-state-only guarantee directly.

    A FAILED intended-ACTIVE row on any layer is a build that did not confirm, which may
    still have landed (a timed-out driver call), so it is parked intended RELEASED and
    removed with the ACTIVE rows (L3 since issue #1001, L1 and L2 since issue #1501).
    On L1 and L2, rows with a pinned reason, rows another pass holds a live claim on (an L2
    join then owes its removal), and rows whose key also has an ACTIVE row stay; an L2 row with
    a nil or dangling allocation, or an L3 pin with no routes, is released with no
    driver call (WIRE-TEARDOWN-6). Issue #2081: an L2 row of this kind, or one that
    owes the removal of a lost join (JOIN_UNDO_PENDING_REMOVAL) or of a landed one
    (LANDED_JOIN_PENDING_REMOVAL), is neither parked nor removed when an ACTIVE membership
    of any reservation on an ACTIVE allocation holds the number of the row's allocation
    on its port (`settle_removal_if_number_held`); it is released with no
    driver call while it is still FAILED on the allocation the teardown read.

    This pass drives those removals with no claim, and a parked row is FAILED intended
    RELEASED with attempts 0, the shape the retry tick selects on a frozen reservation.
    So each park keeps the row held (issue #1814, the parks' `hold`), unless another
    pass holds a live claim on it (only an L3 pin still intended ACTIVE can be parked
    so, a retry's build claim; its claim is cleared as before). An L2 row that owes a
    lost or a landed join's removal is held the same way, through the same park, before it
    is removed. While held, the tick's due selects and every claim skip it, and the manual
    retry reports it `in_progress`. A layer's rows are parked before that layer's first
    driver call (so a pass that dies before reaching a row still leaves it in the shape
    the retry channels finish on a frozen reservation), and the pass then drives the
    layer switch by switch, so a row may be reached only after every other switch of
    its layer. So the hold is kept alive one switch at a time (issue #1823): the park
    writes one switch's walk (`wiring_claim.switch_walk_budget` of the layer's largest
    switch: its login, removals, and logout at their worst case, plus two switches'
    reads and driver load), and the apply, given this pass's ledger, renews the holds
    of the rows on each switch and the switches after it at that switch's start, to
    that switch's walk (`ParkHolds.renew`, a compare-and-swap on the stamp this pass
    last wrote). A row whose renewal matches nothing is no longer this pass's (its
    hold lapsed and another pass took it, or a writer changed its stamp), and the apply
    drives and writes nothing for it (`ParkHolds.is_lost`).
    This pass's release or failure write clears the stamp; and when the pass ends, by
    returning, by an exception, or by a cancellation, `ParkHolds.clear` sets each stamp
    this pass wrote back to null where it is still that stamp
    (`park_holds_cleared_at_end`), so a row the pass did not reach (an upstream read
    that raised, the message nacked) is due for the next tick at once. Only a process
    that dies mid-pass leaves a hold, which then expires by time: at most one switch's
    walk after the start of the switch it died on (or after the park, when it died
    before its layer's first switch). GeneratorExit, KeyboardInterrupt, and SystemExit run no
    clear (the coroutine is being closed or the process is ending; nothing may be
    awaited), as in `record_l2_membership_active`'s owed-removal write.

    Ordering mirrors ADR 0009 Decision 4 in release form: L1 disconnects, then L2
    membership removes plus allocation frees, then L3 pin removals. Empty ledgers no-op
    with no driver call. The wiring freeze is deliberately NOT consulted here: the freeze
    gates a LATE wiring_changed event and build-direction retries, never the terminal
    teardown pass itself. The caller sets frozen BEFORE this pass (issue #461: freeze
    first, then tear down): driver calls run off the event loop, so the same-process
    auto-retry tick can fire mid-pass, and only a freeze that is already durable makes
    its direction-scoped build skip cover the whole teardown window. Because this pass
    ignores frozen, the reorder does not change what it releases.
    """
    from app.services.wiring_claim import park_holds_cleared_at_end

    async with park_holds_cleared_at_end(get_db_session) as holds:
        await _teardown_ledger_rows(reservation_id, ctx, get_db_session, holds)


async def _park_l2_for_teardown(
    row, vlan_id: int | None, holds: "ParkHolds", budget: timedelta, get_db_session
) -> bool:
    """The terminal teardown's step for one FAILED membership `row` before it drives the
    removals: True when the row is parked and held for this pass's removal of `vlan_id`.
    False when the pass must drive nothing for it: another pass holds its claim, a live
    membership holds the number on the port (`settle_removal_if_number_held`), or the row is
    no longer FAILED. A join another pass has started then owes the removal, under that
    pass's claim (`owe_a_started_join`)."""
    from app.services.l2_join_start import owe_a_started_join
    from app.services.l2_membership_service import (
        TEARDOWN_PENDING_VLAN_REMOVAL,
        park_stale_l2_build,
        settle_removal_if_number_held,
    )
    from app.services.wiring_claim import WiringRowClaims, write_guard

    parked = None
    async with (
        get_db_session() as db,
        write_guard(db, L2PortAssignment, row.id, WiringRowClaims()) as unclaimed_now,
    ):
        if unclaimed_now and not await settle_removal_if_number_held(db, row, vlan_id):
            parked = await park_stale_l2_build(
                db, row.id, TEARDOWN_PENDING_VLAN_REMOVAL, hold=holds, hold_budget=budget
            )
    if not unclaimed_now and row.intended == "ACTIVE":
        async with get_db_session() as db:
            await owe_a_started_join(db, row.id)
    return parked is not None and parked.status == "FAILED"


async def _teardown_ledger_rows(
    reservation_id: str,
    ctx: UpstreamReader,
    get_db_session,
    holds: "ParkHolds",
) -> None:
    """The body of `_teardown_from_ledgers`: its three layers, in order. Every park
    records the hold it wrote in `holds` (a `wiring_claim.ParkHolds`), which the
    caller clears when this returns or raises."""
    from app.services.l1_assignment_service import (
        TEARDOWN_PENDING_DISCONNECT,
        active_assignments_for_reservation,
        canonical_port_pair,
        failed_assignments_for_reservation,
        park_stale_l1_build,
    )
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        active_memberships_for_reservation,
        failed_memberships_for_reservation,
        owes_a_landed_join,
        release_l2_membership,
    )
    from app.services.route_service import (
        TEARDOWN_PENDING_REMOVAL,
        failed_route_assignments_for_reservation,
        get_effective_pinned_routes,
        get_route_assignments,
        park_stale_route_build,
        release_route_membership,
    )
    from app.services.wiring_claim import WiringRowClaims, switch_walk_budget, write_guard

    res_str = str(reservation_id)

    # L1: disconnect every ACTIVE cross-connect pair, verbatim from the ledger. A driver
    # failure lands a FAILED intended-RELEASED row (release-side of _apply_one_port_action);
    # a moved-then-stranded pair is idempotently skipped by the pair_needs_release gate.
    # Every layer reads its FAILED rows first, then its ACTIVE ones, as the reconcile does: a
    # row recorded ACTIVE between the two reads is then in the second list, or in both.
    async with get_db_session() as db:
        l1_failed = await failed_assignments_for_reservation(db, res_str)
        l1_rows = await active_assignments_for_reservation(db, res_str)
    release_by_switch: dict[str, list[tuple[str, str, str | None]]] = {}
    for row in l1_rows:
        phys = str(row.physical_connection_id) if row.physical_connection_id else None
        release_by_switch.setdefault(str(row.switch_device_id), []).append(
            (row.port_a, row.port_b, phys)
        )
    # Issue #1501, the L3 park below for L1: a FAILED intended-ACTIVE row is a connect
    # that did not confirm, and a driver call that timed out may still have landed. It
    # is parked intended RELEASED first, so pair_needs_release admits it and, should
    # the disconnect fail or this pass die, the release-direction retry channels finish
    # it; a disconnect of a pair that never connected is the idempotent no-op the #491
    # stale settlement relies on. Pinned-reason rows are left as they are, as in the
    # reconcile's stale settlement (WIRE-STALE-1): an unresolvable hop keyed on raw hop
    # endpoints, or a switch whose driver package cannot load (#1199); neither can be
    # driven. FAILED intended-RELEASED rows are already release-direction work. A row
    # whose key is in the ACTIVE list read above is not parked. Before issue #2029 that
    # was the FAILED twin of an ACTIVE row of one key, which only a concurrent-insert
    # race created; since #2029 a key holds at most one live row
    # (`uq_l1_live_per_res_switch_pair`), so the skip meets only a row recorded ACTIVE
    # between the two reads, which is disconnected with the ACTIVE ones. A row a retry
    # pass holds a live claim on is left as it is (the holder's own record settles it):
    # the park runs only inside write_guard with an empty claim ledger, which locks the
    # row only while it is unclaimed, so a claim taken after the read is respected too.
    # Issue #1814: the park leaves the row held (`hold`) until this pass's release or
    # failure write, or the caller's clear of `holds`, so the tick cannot select and
    # drive the same disconnect meanwhile. Issue #1823: the rows are parked before the
    # layer's first driver call, held for one switch's walk (`switch_walk_budget` of
    # the layer's largest switch, counted from every pair this layer may disconnect),
    # and the apply renews the holds of the rows it has not reached at the start of
    # every switch (`holds`), so a row disconnected last stays held and a process that
    # dies leaves its rows held for one switch's walk, not the layer's.
    active_l1_keys = {
        (str(row.switch_device_id), *canonical_port_pair(row.port_a, row.port_b)) for row in l1_rows
    }
    l1_to_park = [
        row
        for row in l1_failed
        if row.intended == "ACTIVE"
        and not (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES)
        and (str(row.switch_device_id), *canonical_port_pair(row.port_a, row.port_b))
        not in active_l1_keys
    ]
    l1_per_switch = Counter(str(row.switch_device_id) for row in [*l1_rows, *l1_to_park])
    l1_hold = switch_walk_budget(2 + max(l1_per_switch.values(), default=0))
    for row in l1_to_park:
        parked = None
        async with (
            get_db_session() as db,
            write_guard(db, L1ConnectionAssignment, row.id, WiringRowClaims()) as unclaimed_now,
        ):
            if unclaimed_now:
                parked = await park_stale_l1_build(
                    db, row.id, TEARDOWN_PENDING_DISCONNECT, hold=holds, hold_budget=l1_hold
                )
        if parked is None or parked.status != "FAILED":
            continue
        phys = str(parked.physical_connection_id) if parked.physical_connection_id else None
        release_by_switch.setdefault(str(parked.switch_device_id), []).append(
            (parked.port_a, parked.port_b, phys)
        )
    if release_by_switch:
        await _apply_wiring_pairs(
            res_str, release_by_switch, {}, [], ctx, get_db_session, holds=holds
        )

    # L2: remove every ACTIVE membership, then release each now-orphaned allocation. The
    # allocation coupling runs inside _apply_l2_memberships after the whole membership pass,
    # so a fabric whose last member left is freed (Decision 4) and its VLAN definition is
    # deleted from every switch create_vlan defined it on (issue #442: supersession-guarded,
    # delete-failure is log-and-continue with accepted bounded lingering).
    async with get_db_session() as db:
        all_failed = await failed_memberships_for_reservation(db, res_str)
        l2_rows = await active_memberships_for_reservation(db, res_str)
        l2_failed = [row for row in all_failed if row.intended == "ACTIVE"]
        # Issue #1413: a row that owes the removal of a lost join's add is removed here
        # too, from the released number it names (the frozen reservation's success then
        # releases it, settle_undone_join refusing a frozen row). So is one that owes the
        # removal of a landed join (issue #2176), a pending join until a pass settled it
        # or parked it, also after a removal that failed with a pinned reason: its attempts
        # start again at 0 in the park below.
        l2_owed = [
            row
            for row in all_failed
            if row.intended == "RELEASED"
            and (row.last_error == JOIN_UNDO_PENDING_REMOVAL or owes_a_landed_join(row.last_error))
        ]
    if l2_rows or l2_failed or l2_owed:
        _nil = uuid.UUID(int=0)
        remove_alloc_ids = {row.vlan_assignment_id for row in l2_rows}
        remove_alloc_ids.update(row.vlan_assignment_id for row in l2_owed)
        remove_alloc_ids.update(
            row.vlan_assignment_id
            for row in l2_failed
            if row.vlan_assignment_id is not None and row.vlan_assignment_id != _nil
        )
        vlan_by_alloc = await _vlan_ids_for(remove_alloc_ids, get_db_session)
        removes = [
            {
                "switch_device_id": str(row.switch_device_id),
                "port": row.port,
                "vlan_assignment_id": row.vlan_assignment_id,
                "vlan_id": vlan_by_alloc.get(row.vlan_assignment_id, 0),
            }
            for row in l2_rows
        ]
        active_l2_keys = {
            (str(row.switch_device_id), row.port, row.vlan_assignment_id) for row in l2_rows
        }

        def _resolvable(row) -> bool:
            va_id = row.vlan_assignment_id
            return va_id is not None and va_id != _nil and va_id in vlan_by_alloc

        # Issue #1823: every row this layer parks is held for one switch's walk and
        # renewed by the apply (as on L1), the first hold sized for the layer's largest
        # switch, counted from every remove the layer may drive (owed rows included).
        l2_to_park = [
            row
            for row in l2_failed
            if (str(row.switch_device_id), row.port, row.vlan_assignment_id) not in active_l2_keys
            and _resolvable(row)
            and not (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES)
        ]
        l2_per_switch = Counter(
            str(row.switch_device_id) for row in [*l2_rows, *l2_owed, *l2_to_park]
        )
        l2_hold = switch_walk_budget(2 + max(l2_per_switch.values(), default=0))
        # Issue #1814: an owed row is FAILED intended RELEASED, which the retry tick
        # drives on a frozen reservation, so it is held for this pass's removal as a
        # parked row is: inside write_guard with an empty claim ledger (a row a retry
        # pass holds is left to that pass, whose own record settles it), through the L2
        # park, which keeps an intended-RELEASED row's direction and reason, writes the
        # hold, and resets the attempts of a landed join's row alone. Only an admitted row
        # is removed here. Issue #2081: first, under the same lock, a row whose number a
        # live membership holds on its port is neither parked nor removed, and is released
        # with no driver call while it is still FAILED on the allocation read here
        # (settle_removal_if_number_held, the own-number check of the undo).
        for row in l2_owed:
            if not await _park_l2_for_teardown(
                row, vlan_by_alloc.get(row.vlan_assignment_id), holds, l2_hold, get_db_session
            ):
                continue
            removes.append(
                {
                    "switch_device_id": str(row.switch_device_id),
                    "port": row.port,
                    "vlan_assignment_id": row.vlan_assignment_id,
                    "vlan_id": vlan_by_alloc.get(row.vlan_assignment_id, 0),
                }
            )
        # Issue #1501, the L1 park above for L2, in the reconcile's stale-settlement
        # form (WIRE-STALE-2): a FAILED intended-ACTIVE membership with a resolvable
        # allocation is parked intended RELEASED and removed with the ACTIVE ones (its
        # allocation is then checked for release with theirs); a nil or dangling
        # allocation has no VLAN number to remove and never reached add_to_vlan, so the
        # row is released with no driver call, whatever its reason. Other pinned-reason
        # rows are left as they are, and so is a row whose (switch, port, allocation)
        # also has an ACTIVE row (that row's removal drives the same VLAN). The direct
        # release names the row and matches only a FAILED one, so an ACTIVE row of the
        # port on another allocation does not keep it from being made (issue #2176). A row
        # a retry pass holds a live claim on is left as it is, as
        # on L1 (write_guard with an empty claim ledger), and it does not itself bring
        # its allocation into the emptied-allocation check (an ACTIVE row, or a parked
        # FAILED row, of the reservation on the same allocation still does). Every row
        # left FAILED here keeps the allocation it names through that check
        # (WIRE-VLAN-4). Issue #1814: the park leaves the row held, as
        # on L1, and so does a park that finds the row already moved into the release
        # direction (it is removed below all the same). Issue #2081: before the park,
        # under the same lock, the own-number check of the owed rows above (a lost join
        # whose undo a live holder skipped is such a row, on its released allocation).
        for row in l2_failed:
            port_key = (str(row.switch_device_id), row.port)
            va_id = row.vlan_assignment_id
            if (*port_key, va_id) in active_l2_keys:
                continue
            if not _resolvable(row):
                async with (
                    get_db_session() as db,
                    write_guard(db, L2PortAssignment, row.id, WiringRowClaims()) as unclaimed_now,
                ):
                    if unclaimed_now:
                        # Issue #1413: only the row this teardown read, on its nil
                        # or dangling allocation, never one moved since.
                        await release_l2_membership(
                            db,
                            res_str,
                            row.switch_device_id,
                            row.port,
                            expected_vlan_assignment_id=row.vlan_assignment_id,
                            removal_driven=False,
                            row_id=row.id,
                        )
                continue
            if (row.last_error or "").startswith(NON_RETRYABLE_REASON_PREFIXES):
                continue
            if not await _park_l2_for_teardown(
                row, vlan_by_alloc[va_id], holds, l2_hold, get_db_session
            ):
                continue
            removes.append(
                {
                    "switch_device_id": str(row.switch_device_id),
                    "port": row.port,
                    "vlan_assignment_id": va_id,
                    "vlan_id": vlan_by_alloc[va_id],
                }
            )
        if removes:
            await _apply_l2_memberships(res_str, removes, [], ctx, get_db_session, holds=holds)
    # The reservation-wide check (issue #1497, ADR 0018 D11), run even when the ledger
    # held no L2 row: a teardown that raised after removing a membership is redelivered
    # with that membership already RELEASED, and its allocation is released here.
    await _release_reservation_orphaned_allocations(res_str, ctx, get_db_session)

    # L3: remove every ACTIVE pin using the PINNED route set verbatim (issue #20:
    # get_effective_pinned_routes, never a re-derived config). The adjacency-aware nuance
    # (a switch still serving another intended edge keeps its routes) is moot at terminal
    # time: the whole reservation ends, so every pinned switch is due for removal.
    async with get_db_session() as db:
        l3_failed = await failed_route_assignments_for_reservation(db, res_str)
        l3_rows = await get_route_assignments(db, res_str)
    deprovisions: list[dict] = []
    for row in l3_rows:
        switch_id = str(row.device_id)
        async with get_db_session() as db:
            pinned = await get_effective_pinned_routes(db, res_str, switch_id)
        deprovisions.append(
            {"device_id": switch_id, "routes": pinned if pinned is not None else row.routes}
        )
    # Issue #1001: a FAILED intended-ACTIVE pin is a provision or intent-delta reconcile
    # that did not confirm, and its `routes` are what that pass may have left on the
    # switch. It is parked intended RELEASED first, so the deprovision's
    # route_needs_remove gate admits it and, should the removal fail or this pass die,
    # the release-direction retry channels (which run while frozen) finish it. A pin
    # that records no routes has nothing on the switch and is released without a
    # driver session. FAILED intended-RELEASED rows are already release-direction work
    # for those channels and are left to them, as before, and so is a pin this pass
    # read intended ACTIVE that is intended RELEASED by the time of its park (another
    # teardown of the reservation parked it first and holds it, issue #1814): the park
    # answers None for it. Issue #1814: the park leaves the pin held for its
    # deprovision, as on L1, unless a retry pass holds a live build claim on it, whose
    # claim is cleared as before. Issue #1823: held for one switch's walk and renewed
    # by the apply at the start of every deprovision, as on L1; the first hold is sized
    # for the largest deprovision the layer may drive (its login, routes, and logout).
    # A parked pin's deprovision carries its id, so a renewal that loses the pin skips
    # exactly that deprovision.
    l3_to_park = [row for row in l3_failed if row.intended == "ACTIVE"]
    l3_routes = [len(item["routes"] or []) for item in deprovisions] + [
        len(row.routes or []) for row in l3_to_park
    ]
    l3_hold = switch_walk_budget(2 + max(l3_routes, default=0))
    for row in l3_to_park:
        async with get_db_session() as db:
            parked = await park_stale_route_build(
                db, row.id, TEARDOWN_PENDING_REMOVAL, hold=holds, hold_budget=l3_hold
            )
            if parked is None or parked.status != "FAILED":
                continue
            if not parked.routes:
                # Issue #1987: this parked pin, never an ACTIVE pin of the same key.
                await release_route_membership(db, res_str, str(row.device_id), row_id=parked.id)
                continue
        deprovisions.append(
            {"device_id": str(row.device_id), "routes": parked.routes, "row_id": parked.id}
        )
    if deprovisions:
        await _apply_l3_adjacency(res_str, deprovisions, [], ctx, get_db_session, holds=holds)


async def handle_reservation_event(
    event_data: dict,
    get_db_session,
    dedupe_key: str | None = None,
    *,
    reader: UpstreamReader | None = None,
) -> None:
    """Process a reservation lifecycle event.

    Args:
        event_data: parsed NATS message payload
        get_db_session: async context manager that yields an AsyncSession
        dedupe_key: NATS "<stream>:<sequence>" of the source message, threaded
            into execution_runs so a redelivery skips already-applied driver
            actions (issue #133). None when JetStream metadata is unavailable.
        reader: the UpstreamReader to read through, handed on to the provision and
            wiring handlers; None (the consumer's call) opens one for the event
            (open_reader). A test passes its stub here (issue #1341 step 1b).
    """
    event_type = event_data.get("event", "")

    # Dynamic-resource create (ADR 0004, issue #32) is its own event, entirely
    # separate from physical L1/L2/L3 provisioning. Inert until phase 3 publishes
    # provision_requested.
    if event_type == "reservation.provision_requested":
        await _handle_provision_requested(event_data, get_db_session, dedupe_key, reader=reader)
        return

    # Connection-driven L1 reconcile (ADR 0007, issue #345 P3b phase 3). A fork-save's
    # released/built delta (or a sweeper heal with no delta) applied hop-by-hop,
    # ordered by fork_version. Separate from device-set-driven L1/L2/L3 provisioning.
    if event_type == WIRING_CHANGED_EVENT:
        await handle_wiring_changed(event_data, get_db_session, dedupe_key, reader=reader)
        return

    if event_type not in HANDLED_RESERVATION_EVENTS:
        logger.warning("Unknown reservation event type: %s", event_type)
        return

    reservation_id = event_data.get("reservation_id")
    user_id = event_data.get("user_id")

    logger.info(
        "Processing reservation event",
        extra={
            "event": event_type,
            "reservation_id": reservation_id,
        },
    )

    # Health-poll tier transitions (issue #24): the lifecycle events move the
    # reservation's devices between the in-use and idle polling tiers. Best-effort
    # by design: the tier is a cadence hint, so a failure here must never NAK an
    # otherwise-processable message; the absolute-UPDATE transition is re-applied
    # by the next lifecycle event touching the device. This is one of the two
    # NON-wiring roles reservation.created/updated retain after ADR 0009 phase 7.
    try:
        await apply_reservation_event_tiers(get_db_session, event_type, event_data)
    except Exception:
        logger.warning(
            "health tier transition failed for reservation %s", reservation_id, exc_info=True
        )

    # No wiring is driven off the device set as of ADR 0009 phase 7. Initial
    # provisioning, adds, and removes are all reconciled from the fork through
    # reservation.wiring_changed (activation stages the fork's initial version;
    # a fork save or the sweep heal stages every later version). reservation.created
    # therefore does NO wiring work here at all; it is handled entirely by the
    # health-tier transition above. What remains below is the two non-wiring roles:
    # dynamic-instance teardown and the terminal ledger-driven wiring teardown.
    #
    # One reader, so one httpx client and one set of memoization caches, for the whole
    # event so the terminal teardown's layered passes pool connections and never
    # re-fetch a shared switch twice (issue #137).
    async with open_reader(reader) as ctx:
        if event_type in DYNAMIC_TEARDOWN_EVENTS:
            # Missing-field guard (issue #455), mirroring handle_wiring_changed's: a
            # terminal event with no reservation_id would otherwise flow str(None) into
            # _teardown_from_ledgers, where uuid.UUID("None") raises a bare ValueError
            # that the outer consumer NAKs, burning all max_deliver redeliveries before
            # the DLQ. Our own outbox producers always stamp reservation_id, so this is
            # unreachable from first-party events; the guard is cheap symmetry.
            if reservation_id is None:
                logger.warning("%s event missing reservation_id; ignoring", event_type)
                return

            # Freeze the wiring state FIRST (ADR 0007 Decision 7; reordered by issue
            # #461). Once a reservation ends, a later wiring_changed event must be a
            # no-op and build-direction retries must be refused; the frozen flag is
            # that guard. It must be durable BEFORE the ledger teardown below runs,
            # because teardown driver calls run off the event loop and the same-process
            # auto-retry tick can fire mid-pass: with the old teardown-then-freeze
            # order the tick read frozen=false, rebuilt a FAILED build row, and left an
            # ACTIVE ledger row on live hardware that nothing would ever release. The
            # teardown pass itself deliberately ignores frozen, so freezing first does
            # not change what it releases. NOT best-effort: a freeze failure raises so
            # the message NAKs and the whole (idempotent) terminal handling is
            # redelivered; proceeding to tear down unfrozen would reopen the race.
            from app.services.l1_assignment_service import freeze_reservation_wiring

            async with get_db_session() as db:
                await freeze_reservation_wiring(db, reservation_id)

            # ADR 0009 phase 6: terminal teardown (cancelled/completed/failed) releases
            # from the three wiring ledgers, not the device set. Reading the ACTIVE ledger
            # set gives the issue #244 applied-state-only guarantee directly (an ACTIVE row
            # IS an applied op), so the failed and cancelled/completed paths are one and the
            # same. As of phase 7 there is no legacy device-set provisioning path left; the
            # fork is the sole wiring source, and the ledgers record exactly what it applied.
            await _teardown_from_ledgers(reservation_id, ctx, get_db_session)

            # Dynamic-instance teardown (issue #32) runs after physical teardown
            # on complete/cancel/fail. The wiring freeze already happened above
            # (issue #461: freeze first, then tear down).
            await _execute_dynamic_teardown(reservation_id, user_id, get_db_session, ctx)
        elif event_type == "reservation.updated":
            # Device add/remove changes meaning in ADR 0009 phase 7 (Decision 6, the
            # user-visible change): an added device wires NOTHING until a fork save draws
            # its connections, and a removed device's wiring releases through the fork
            # (the reservations PATCH handler prunes the device's nodes/edges from the
            # fork through the save reconcile and stages the released delta; the sweep
            # heal covers a missed staging). So the device-set PATCH no longer drives any
            # L1/L2/L3 wiring here. It keeps its two non-wiring roles: the health-tier
            # transition above, and dynamic teardown for a removed device whose
            # materialized instance must be destroyed.
            removed_ids = event_data.get("removed_device_ids", [])
            if removed_ids:
                await _execute_dynamic_teardown(
                    reservation_id,
                    user_id,
                    get_db_session,
                    ctx,
                    removed_device_ids=removed_ids,
                )
        # reservation.created: nothing beyond the health-tier transition above. Its
        # wiring is provisioned by the activation-staged reservation.wiring_changed.

    logger.info(
        "Completed processing reservation event",
        extra={"event": event_type, "reservation_id": reservation_id},
    )


async def _publish_to_dlq(js, payload: bytes) -> None:
    """Publish a message to the reservations DLQ subject. Never raises."""
    try:
        await js.publish(NATS_DLQ_SUBJECT, payload)
    except Exception:
        logger.error("Failed to publish to NATS DLQ", exc_info=True)


async def process_reservation_message(
    msg,
    js,
    handler: Callable[..., Awaitable[None]],
    session_factory: Callable,
    *,
    max_deliver: int = NATS_MAX_DELIVER,
) -> str:
    """Process one NATS message from the herd.reservations.* stream.

    Returns 'ack', 'nak', or 'dlq'. Poison messages (undecodable JSON) are
    routed to the DLQ immediately so a single malformed event does not wedge
    the consumer. Transient handler failures (TransientUpstreamError) NAK
    with an explicit `delay=` (issue #895: a bare `msg.nak()` redelivers
    immediately, and JetStream's ConsumerConfig.backoff only ever timed
    ack-timeout redeliveries, never a NAK) so the redelivery actually waits
    NATS_NAK_BACKOFF_SECONDS[min(num_delivered - 1, ...)] seconds; the
    handler is expected to raise TransientUpstreamError on 5xx or transport
    errors, and swallow 404s as "not found". Once num_delivered reaches
    max_deliver the message is moved to the DLQ
    (herd.reservations.dlq.execution) for inspection and replay. All
    ack/nak/dlq actions are explicit; the loop does not rely on ack_wait
    timeout to drive failure handling.
    """
    # A body that is not UTF-8 JSON, or is JSON but not an object, is poison
    # (issue #1074: a non-object body used to escape unsettled).
    event_data = decode_event_object(msg.data)
    if event_data is None:
        logger.error(
            "Poison message on reservations stream; routing to DLQ",
            extra={"action": "nats_poison_message", "size": len(msg.data)},
        )
        # Undecodable messages go to DLQ immediately and are ACK'd so they don't loop.
        await _publish_to_dlq(js, msg.data)
        await msg.ack()
        return "dlq"

    try:
        # Corroborate the event against reservations' own record BEFORE any
        # handler runs (see the gate's docstring above _verify_reservation_event).
        # A TransientUpstreamError raised here (a transport error, or any answer
        # other than 200 or 404: a 5xx, and since issue #1215 a 401 or 403 during
        # an INTERNAL_API_TOKEN rotation) is caught by the generic except-Exception
        # branch below, same as a handler-raised one, so an unanswerable check NAKs
        # and retries rather than proceeding or being acked and dropped unrun.
        async with httpx.AsyncClient() as verify_client:
            verification = await _verify_reservation_event(event_data, verify_client)
        if verification is not None and not verification.verified:
            logger.warning(
                "Reservation event not corroborated by reservations service; "
                "acking without running the handler",
                extra={
                    "action": "nats_event_unverified",
                    "event": event_data.get("event"),
                    "reservation_id": event_data.get("reservation_id"),
                    "reported_status": verification.reported_status,
                    "reason": verification.reason,
                },
            )
            await msg.ack()
            return "ack"

        # Key idempotency on the stable producer-stamped event_id when present
        # (issue #21), so a relay republish under a new stream sequence still
        # dedupes; fall back to "<stream>:<sequence>" for pre-outbox events.
        await handler(event_data, session_factory, event_dedupe_key(event_data, msg))
    except PermanentEventError as exc:
        # Non-retryable (e.g. VLAN pool exhausted, or a dynamic recipe's missing
        # template/hypervisor/secret): the condition is unchanged between
        # attempts, so retrying only burns max_deliver and delays the DLQ. Route
        # to the DLQ on the FIRST delivery with a distinct phrase.
        num_delivered = getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1
        logger.error(
            "Permanent error processing NATS message; routing to DLQ on first delivery (no retry)",
            extra={
                "action": "nats_dlq_permanent",
                "delivered": num_delivered,
                "event": event_data.get("event"),
            },
            exc_info=exc,
        )
        await _publish_to_dlq(js, msg.data)
        # For a dead-lettered provision_requested, tell reservations the
        # provisioning failed so it can transition to FAILED and publish
        # reservation.failed (whose teardown handler owns instance cleanup); we
        # do NOT tear down here. No-op for every other event.
        # The reason is class-name-only (issue #870, matching the sandbox's
        # "driver raised <ClassName>" convention): str(exc) can carry foreign
        # exception text, and this reason rides all the way into reservations'
        # stored failure detail. The full text is already in this log record's
        # "exception" field via exc_info above (JSONFormatter emits exc_info;
        # the raw text stays out of `extra` because key-name redaction cannot see
        # a secret inside a string value).
        await _maybe_post_provision_failure(
            event_data, f"provisioning failed: {type(exc).__name__}"
        )
        await msg.ack()
        return "dlq"
    except Exception as exc:
        num_delivered = getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1
        if num_delivered >= max_deliver:
            # Backoff expired: move to DLQ (4-token subject sits outside the 3-token
            # consumer filter so it is not redelivered to this consumer, avoiding
            # poison loops). DLQ retention allows inspection and manual replay.
            logger.error(
                "Message exhausted max_deliver; routing to DLQ",
                extra={
                    "action": "nats_dlq_exhausted",
                    "delivered": num_delivered,
                    "event": event_data.get("event"),
                },
                exc_info=exc,
            )
            await _publish_to_dlq(js, msg.data)
            # Same failure callback as the permanent branch: a provision_requested
            # that exhausted retries reports failure so reservations fails the
            # reservation and its teardown handler cleans up. No-op otherwise.
            # Same class-name-only reason as the permanent branch above (issue
            # #870); the full text is already in this log record's "exception"
            # field via exc_info.
            await _maybe_post_provision_failure(
                event_data, f"provisioning failed: {type(exc).__name__}"
            )
            await msg.ack()
            return "dlq"
        # Transient error: NAK with an explicit delay (issue #895) so the
        # redelivery actually waits instead of coming back immediately (a bare
        # msg.nak() carries no delay and JetStream requeues it right away).
        # This signals the handler that resource contention or a service outage
        # might clear soon, so do not give up yet.
        delay = nak_delay(num_delivered, NATS_NAK_BACKOFF_SECONDS)
        logger.warning(
            "Transient error processing NATS message; NAK for retry",
            extra={
                "action": "nats_message_nak",
                "delivered": num_delivered,
                "delay_seconds": delay,
                "event": event_data.get("event"),
            },
            exc_info=exc,
        )
        await msg.nak(delay=delay)
        return "nak"

    await msg.ack()
    return "ack"


async def process_batch(msgs: list, js, session_factory: Callable) -> None:
    """Process one fetched batch with the in-progress heartbeat running (issues
    #317 and #944): every message not yet settled, the running one and any
    queued behind it, gets `in_progress` every NATS_HEARTBEAT_SECONDS, so a slow
    provisioning handler never lets JetStream redeliver a message still in
    flight here (and double-execute it, possibly on a peer replica). Settled
    messages drop out of the heartbeat. Driver calls run off-loop
    (_run_sandbox) so the heartbeat task is actually scheduled while
    provisioning runs. The consumer loop goes through here, and the shared
    helper owns the cancel handling (a cancel aimed at the loop task must never
    be swallowed while it waits for the cancelled heartbeat)."""

    async def _one(msg) -> None:
        # process_reservation_message never raises on its own; the helper logs
        # whatever ack/nak/publish failure escapes so the loop keeps draining.
        await process_reservation_message(msg, js, handle_reservation_event, session_factory)

    await process_batch_with_heartbeat(msgs, _one, NATS_HEARTBEAT_SECONDS)


async def start_nats_consumer(app) -> bool:
    """Start the NATS consumer as a background task during app lifespan.

    Subscribes to "herd.reservations.*" events with a durable consumer, configures
    bounded retry policy (max_deliver, a real ack_wait, no backoff, issue #895),
    and spins the message loop. Failed messages that exhaust retries or are poison
    (undecodable JSON) are routed to the DLQ stream for inspection and manual
    replay. The consumer survives pod restarts; restarting the service resumes
    consuming from the last ACK'd offset. `ensure_consumer` (issue #895) creates
    OR UPDATES the durable to match this config before `pull_subscribe` binds to
    it: `pull_subscribe` alone only creates a missing durable and otherwise binds
    to whatever config the server already has, so on a persistent NATS volume
    (`make prod`) a durable provisioned before this fix would silently keep its
    old `backoff` forever without the explicit update.

    Never raises an `Exception`: a failed connect, or a failed setup after a
    good connect, is logged through herd_common.jetstream's consumer warnings
    (issue #1418, WIRE-CONSUME-4) and the service keeps running; nothing
    retries either in this process. Only a failed connect leaves
    `app.state.nats` unset; after a failed setup the connection is kept, so
    the outbox relay and the stream ensures in `app.main` still use it.
    Returns True when the consumer is running and False after either failure,
    so the schema gate's line after a deferred start says which happened
    (issue #1592, OPS-SCHEMA-7).
    """
    import nats
    from nats.js.api import ConsumerConfig

    try:
        # Bounded first connect, unlimited reconnects once connected (issue
        # #1083): a broker that is down at boot raises after a few tries, so the
        # warning below is reachable and the service runs without the consumer;
        # an established connection still retries forever.
        nc = await connect_nats(settings.nats_url)
    except Exception as exc:
        log_consumer_connect_failure(logger, exc, not_running=[EXECUTION_DURABLE])
        return False
    app.state.nats = nc

    try:
        js = nc.jetstream()

        # Confirm stream exists; this consumer does not own its config (reservations
        # does, via herd_common.jetstream.ensure_stream), so it never re-declares or
        # updates it, only creates it (with no max_age) if reservations hasn't yet.
        try:
            await ensure_stream_exists(
                js,
                name=EXECUTION_STREAM,
                subjects=["herd.reservations.*"],
            )
        except Exception as exc:
            log_consumer_stream_check_failure(logger, exc, stream=EXECUTION_STREAM)

        # Durable consumer with explicit retry policy: bounded redelivery, a real
        # 30s ack_wait, no `backoff` (issue #895: `backoff` on ConsumerConfig
        # silently replaced ack_wait with backoff[0]; redelivery delay for a
        # transient error now comes from the explicit `nak(delay=...)` call in
        # process_reservation_message's transient branch, not from this config).
        # Durability persists the consumer state across restarts, so unprocessed messages
        # are not lost if the execution pod goes down. The consumer name is scoped to
        # this service so other consumers (e.g., notifications) have their own durable
        # offset. The DLQ subject (NATS_DLQ_SUBJECT) is intentionally outside this filter
        # so DLQ'd messages are not redelivered to this consumer; see NATS_DLQ_SUBJECT.
        consumer_config = ConsumerConfig(
            max_deliver=NATS_MAX_DELIVER,
            ack_wait=NATS_ACK_WAIT_SECONDS,
        )
        # Create-or-update the durable to match consumer_config BEFORE
        # pull_subscribe binds to it (issue #895; see ensure_consumer's
        # docstring for why pull_subscribe alone cannot be trusted to apply a
        # config change to an already-existing durable).
        await ensure_consumer(
            js,
            stream=EXECUTION_STREAM,
            subject="herd.reservations.*",
            durable=EXECUTION_DURABLE,
            config=consumer_config,
        )
        psub = await js.pull_subscribe(
            "herd.reservations.*",
            durable=EXECUTION_DURABLE,
            config=consumer_config,
        )

        from app.database import AsyncSessionLocal

        def _get_db_session():
            """Context manager for database sessions in the NATS consumer."""

            class _SessionCtx:
                async def __aenter__(self):
                    self._session = AsyncSessionLocal()
                    return self._session

                async def __aexit__(self, *args):
                    await self._session.close()

            return _SessionCtx()

        async def _consumer_loop():
            while True:
                try:
                    # batch is deliberately 1: nats-py's multi-message fetch holds
                    # already-received messages until the batch fills or the
                    # deadline expires, which added up to NATS_FETCH_TIMEOUT_SECONDS
                    # of latency to every event (issue #648); the batch=1 path
                    # returns the first message immediately. Do not "optimize"
                    # this back to a batch without a pull API that returns
                    # partial batches promptly.
                    msgs = await psub.fetch(1, timeout=NATS_FETCH_TIMEOUT_SECONDS)
                except asyncio.CancelledError:
                    raise
                except (nats.errors.TimeoutError, asyncio.TimeoutError):
                    # No messages this cycle; fetch again. The fetch also
                    # re-establishes delivery after a broker reconnect, which a
                    # push subscription does not do reliably (issue #21).
                    continue
                except Exception:
                    # Connection lost or reconnecting; pause then re-fetch.
                    logger.warning("NATS pull fetch failed; will retry", exc_info=True)
                    await asyncio.sleep(NATS_FETCH_TIMEOUT_SECONDS)
                    continue
                await process_batch(msgs, js, _get_db_session)

        app.state.nats_consumer_task = asyncio.create_task(_consumer_loop())
    except Exception as exc:
        log_consumer_setup_failure(
            logger,
            exc,
            durable=EXECUTION_DURABLE,
            stream=EXECUTION_STREAM,
            not_running=[EXECUTION_DURABLE],
            running=[],
        )
        return False
    logger.info("NATS consumer started")
    return True


async def stop_nats_consumer(app) -> None:
    """Stop the NATS consumer and close the connection."""
    task = getattr(app.state, "nats_consumer_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    nc = getattr(app.state, "nats", None)
    if nc:
        try:
            await nc.close()
        except Exception:
            logger.error("Error closing NATS connection", exc_info=True)
