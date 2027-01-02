"""
Reservation service: core business logic.

Key rules enforced here:
1. All requested devices must exist in the inventory service.
2. All devices must share the same topology_type (no mixing PHYSICAL + CLOUD).
3. No time-window overlap with existing active reservations for the same devices.
4. On success, emit a NATS event to notify downstream services.
5. On create/cancel/release, update device statuses in inventory (best-effort).
"""

import asyncio
import logging
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import httpx
from herd_common import advisory_lock
from herd_common.fork_parent import FORK_PARENT_VERSION_GONE_ERROR
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.outbox import enqueue_event
from herd_common.pagination import paginate
from herd_common.read_transaction import end_read_transaction
from herd_common.retry import retry_with_backoff
from herd_common.timeutil import to_utc_instant
from herd_common.upstream_body import (
    LIST_REPEATED,
    LIST_UNENDED,
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    list_walk_pages,
    read_json_body,
)
from sqlalchemy import (
    String,
    and_,
    cast,
    exists,
    false,
    func,
    literal,
    null,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    ENDED_STATUSES,
    WIRING_REFUSAL_DEVICE_NOT_IN_RESERVATION,
    WIRING_REFUSAL_MAX_PORTS,
    WIRING_REFUSAL_OTHER,
    WIRING_REFUSAL_PORT_CLAIMED,
    WIRING_REFUSAL_PORT_MAX_LENGTH,
    WIRING_REFUSAL_TOPOLOGY_GONE,
    Reservation,
    ReservationDevice,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
    usable_device_name,
    wiring_refusal_retrying,
)
from app.schemas.reservation import (
    ReservationCreate,
    ReservationUpdate,
    check_max_duration,
)
from app.services import owed_release, status_number
from app.services.fork_device_set import (
    DEVICE_SET_TRIES,
    DeviceSet,
    for_device_set,
    told_number,
)
from app.services.fork_instances import (
    HeldInstances,
    held_instances,
    note_instances_told,
)
from app.services.owed_release import Debt
from app.services.purpose_service import (
    stamp_purpose_classify_requested,
    validate_purpose_category,
)
from app.services.upstream_failure import (
    UpstreamUnavailable,
    answered,
    failure_label,
    traceback_for,
    unreachable,
)

logger = logging.getLogger(__name__)

# httpx's own default, built once. A client that is given none loads the certificate store
# again, some 4 milliseconds, and a release makes one client to read its devices and one to
# write them.
_TLS = httpx.create_ssl_context()

# S13 review fix, round 2: `_validate_topology_connectivity`'s call to cabling's
# validate/internal needs headroom over cabling's own L3 pass budget
# (`l3_validation._L3_PASS_DEADLINE_SECONDS`, 12s), or this timeout could fire
# first and misreport a slow-but-answering cabling as a transport failure.
_VALIDATE_TOPOLOGY_TIMEOUT_SECONDS = 20.0

# How long a booking waits to hear whether its topology is still stored. Cabling answers
# once no delete of it is under way, and one holds the topology for at most the 5 seconds of
# its own question to this service (`reservation_guard.TOPOLOGY_DELETE_CHECK_SECONDS`).
TOPOLOGY_STORED_TIMEOUT_SECONDS = 10.0

# How long cabling may take to start the commit of a canvas forwarded to it (issue #2425,
# RES-FORK-26). Cabling carries on when this service stops waiting, so each forward names
# the moment its commit must start by (`apply_by`), and cabling refuses it after that.
# A save needs headroom over cabling's L3 pass (issue #759: `gate_l3_intent` runs up to
# the 12s `l3_validation._L3_PASS_DEADLINE_SECONDS`); a draft or a restore calls nothing.
FORK_SAVE_APPLY_SECONDS = 20.0
FORK_DRAFT_APPLY_SECONDS = 10.0
# How much longer than that this service waits for the answer. It covers cabling's commit,
# its answer's way back, and how far the two services' clocks may differ.
FORK_WRITE_MARGIN_SECONDS = 3.0

# Test-only fault-injection seam (issue #573), mirroring inventory's
# HERD_FAULT_INJECTION convention (services/inventory/app/routers/devices.py).
# Double-gated: active only when HERD_FAULT_INJECTION is set (dev/test compose
# override; never in `make prod`) AND the reservation's purpose carries the
# sentinel. Lets integration tests force the initial activation-time
# reservation.wiring_changed staging to fail on demand, so the delta-less sweep
# heal (_heal_wiring_staging) is the only path that ever wires the reservation.
_FAULT_STAGE_WIRING_SENTINEL = "__herd_fault_stage_wiring__"


def _fault_injection_enabled() -> bool:
    return os.environ.get("HERD_FAULT_INJECTION", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# Issue #1577: the fixed 503 detail for an inventory answer that cannot be used.
INVENTORY_ANSWER_UNUSABLE = "Inventory service returned an answer that could not be read"

# Issue #1577: the fixed 503 detail for a cabling validate answer that cannot be used.
CABLING_VALIDATION_ANSWER_UNUSABLE = "Cabling validation returned an answer that could not be read"

# The fixed 503 detail for a booking that names the revision of the topology its caller saw
# while cabling's answer names none it judged, as one from before the field does (RES-TOPO-8).
CABLING_TOPOLOGY_READ_UNUSABLE = "Cabling's answer about the topology could not be read"
CABLING_JUDGED_NO_REVISION = (
    "Cabling validation did not say which revision of the topology it judged"
)

# The fixed 503 detail for a create whose inventory flip exhausted its attempts
# (RES-CREATE-15); the failed devices and the cause go to the log, not the answer.
INVENTORY_RESERVE_FAILED = "Failed to reserve devices in inventory after retries"

_TOPOLOGY_TYPE_VALUES = frozenset(t.value for t in TopologyType)


class UpstreamAnswerUnusable(UpstreamUnavailable):
    """A 2xx from inventory or cabling whose body cannot be used (issue #1577).

    A RuntimeError (through `UpstreamUnavailable`), so the create and PATCH routes
    answer it as 503 with its message, which is always one of the fixed constants
    above, never body or decoder text. The wrappers that turn other exceptions into
    `Failed to contact inventory service: <label>` re-raise this type unchanged.
    """


def _log_unusable_answer(action: str, exc: UpstreamBodyUnusable, **fields: str) -> None:
    """One WARNING for an upstream answer that could not be used: a fixed action
    and the helper's fixed reason, never body or exception text (issue #1577)."""
    logger.warning(
        "An upstream answer could not be read (%s, %s)",
        action,
        exc.reason,
        extra={"action": action, "reason": exc.reason, **fields},
    )


def _is_uuid_text(value: object) -> bool:
    """True for a string the stdlib UUID parser accepts."""
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _is_json_integer(value: object) -> bool:
    """True for an int that is not a bool (JSON true and false load as bools)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_list_of(value: object, item_type: type) -> bool:
    """True for an absent or null list, or a list whose every entry is `item_type`."""
    return value is None or (
        isinstance(value, list) and all(isinstance(v, item_type) for v in value)
    )


def _usable_device_record(entry: object) -> bool:
    """Whether one device record from inventory carries every field the create and
    PATCH checks read, each of the declared type (`DeviceResponse`): `id` a UUID
    string, `topology_type` a known topology type, `name` and `status` strings,
    `exclusive`, when present, a boolean (issue #1577), and `request_id`, when present,
    null or a UUID string (issue #1964)."""
    if not isinstance(entry, dict):
        return False
    topology_type = entry.get("topology_type")
    request_id = entry.get("request_id")
    return (
        _is_uuid_text(entry.get("id"))
        and isinstance(topology_type, str)
        and topology_type in _TOPOLOGY_TYPE_VALUES
        and isinstance(entry.get("name"), str)
        and isinstance(entry.get("status"), str)
        and isinstance(entry.get("exclusive", True), bool)
        and (request_id is None or _is_uuid_text(request_id))
    )


def _instance_request_ids(devices: Iterable[dict]) -> dict[str, uuid.UUID]:
    """The dynamic-request id of each instance device among `devices` (inventory
    records, checked by `_usable_device_record`), keyed by the device id's text as
    inventory wrote it; a device without one is left out (RES-CONFLICT-9)."""
    return {str(d["id"]): uuid.UUID(d["request_id"]) for d in devices if d.get("request_id")}


def _device_names(devices: Iterable[dict]) -> dict[uuid.UUID, str]:
    """The name each device record from inventory gives its device, for the memberships
    to keep (RES-CREATE-24); a device with no usable name is left out."""
    names = {uuid.UUID(str(d["id"])): usable_device_name(d.get("name")) for d in devices}
    return {device_id: name for device_id, name in names.items() if name is not None}


class RefusalNamingIds(ValueError):
    """A refusal whose sentence names things by their ids, for machine readers, with
    the same ids as data (issue #2152).

    A plain ValueError to every caller that wants only the sentence. The routes answer
    `beside` as fields next to `detail`, as a window conflict's `conflicts` are, so the
    web app can write its own sentence with names. The ids are the caller's own input or
    their topology's, never one the caller did not send, and nothing says whether a
    device that was not found is deleted or only hidden from the caller.
    """

    def __init__(self, sentence: str, **beside: list | str):
        super().__init__(sentence)
        self.beside = beside


class DevicesNotAnswered(RefusalNamingIds):
    """Inventory's batch answer left out devices that were asked for: each is gone, or
    hidden from the caller, and the answer does not say which. `missing` and `answered`
    are for a caller that can go on without some of them (`_fetch_devices_for_edit`)."""

    def __init__(self, missing: list[uuid.UUID], answered: list[dict]):
        super().__init__(
            f"Device {missing[0]} not found in inventory",
            missing_device_ids=[str(did) for did in missing],
        )
        self.missing = missing
        self.answered = answered


def _read_device_batch(resp) -> list[dict]:
    """The device list of inventory's `POST /devices/batch` answer, or
    UpstreamAnswerUnusable (503) for a body that is not an object holding an
    `items` list of usable device records (issue #1577)."""
    try:
        body = read_json_body(resp, expect=dict)
        items = body.get("items")
        if not isinstance(items, list) or not all(_usable_device_record(d) for d in items):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        _log_unusable_answer("inventory_device_batch_unusable", exc)
        raise UpstreamAnswerUnusable(INVENTORY_ANSWER_UNUSABLE) from None
    return items


async def _fetch_devices(device_ids: list[uuid.UUID], token: str) -> list[dict]:
    """Fetch device info from Inventory service in a single batch call (issue #314).

    Replaces the previous one-GET-per-id asyncio.gather fan-out with inventory's
    POST /devices/batch (issue #250). Preserves the prior all-or-nothing
    semantics exactly: the batch endpoint silently omits ids that are missing or
    not visible to the caller (mirroring the per-id route's 404/403), so a
    request id absent from the response is detected here and raised the same
    way a per-id 404 used to.
    """
    if not device_ids:
        return []

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{settings.inventory_service_url}/devices/batch",
            json={"device_ids": [str(did) for did in device_ids]},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        resp.raise_for_status()
    devices = _read_device_batch(resp)

    found_ids = {uuid.UUID(str(d["id"])) for d in devices}
    missing = [did for did in device_ids if did not in found_ids]
    if missing:
        raise DevicesNotAnswered(missing, devices)

    return devices


async def _fetch_devices_for_edit(
    device_ids: list[uuid.UUID], held_ids: set[str], token: str
) -> tuple[list[dict], list[dict]]:
    """The device records an edit that adds devices is judged by (RES-PATCH-6): those the
    caller's own read answers, and those of the devices the reservation already holds
    that it left out, read as the system.

    An added device the caller's read left out refuses the edit, naming the added ones
    alone. A held one does not (RES-PATCH-7, issue #2281): it may stay whether or not
    the caller can see it. Its record is needed for the type rule only and is answered
    apart, since nothing in it is the caller's to read; one that no longer exists has no
    type and is left out, and one that cannot be read refuses the edit.
    """
    try:
        return await _fetch_devices(device_ids, token), []
    except DevicesNotAnswered as exc:
        added = [d for d in exc.missing if str(d) not in held_ids]
        if added:
            raise DevicesNotAnswered(added, exc.answered) from None
        answered, hidden = exc.answered, exc.missing
    kept: list[dict] = []
    for result in await _fetch_devices_best_effort(hidden):
        if isinstance(result, _DeviceGoneFromInventory):
            continue
        if isinstance(result, BaseException):
            raise result
        if not _usable_device_record(result):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        kept.append(result)
    return answered, kept


async def _names_for_nameless(
    reservation: Reservation, kept_ids: list[uuid.UUID], token: str
) -> dict[uuid.UUID, str]:
    """The names of the devices in `kept_ids` that the reservation holds without one, as
    its owner reads them now, for an edit of theirs that adds nothing and so reads no
    other device (RES-CREATE-24). A device the read leaves out, and every device when it
    fails, stays nameless. Nothing is read when none is nameless."""
    nameless = [
        m.device_id
        for m in reservation.devices
        if m.device_name is None and m.device_id in kept_ids
    ]
    try:
        return _device_names(await _fetch_devices(nameless, token))
    except DevicesNotAnswered as exc:
        return _device_names(exc.answered)
    except Exception as exc:
        logger.warning(
            "Reservation %s: the names its devices lack could not be read (%s)",
            reservation.id,
            failure_label(exc),
            extra={
                "action": "reservation_update_names_unread",
                "reservation_id": str(reservation.id),
            },
        )
        return {}


class _DeviceGoneFromInventory(ValueError):
    """Raised by _fetch_devices_best_effort's per-device fetch when inventory
    answers 404 (issue #716).

    A distinct type from the transport/5xx failures asyncio.gather also
    collects here: a 404 is inventory affirmatively saying the device is
    gone (e.g. execution's teardown already deleted a dynamic-only
    booking's materialized device), not a fetch that could not be
    completed. _release_exclusive_devices_best_effort tells the two apart:
    a genuinely-gone device drops out of the exclusive set instead of being
    assumed exclusive, since a gone device cannot be orphaned RESERVED.
    """


async def _fetch_devices_best_effort(
    device_ids: list[uuid.UUID],
) -> list[dict | BaseException]:
    """Fetch device info concurrently via the internal-token route, returning
    per-device successes or the exception that interrupted that device's
    fetch. Used by cancel/release/auto-expire which all act as the system
    rather than as the user (the user's permission was checked upstream when
    they invoked the cancel/release; the actual device-release work is
    service-to-service). A 404 is returned as _DeviceGoneFromInventory rather
    than a generic ValueError so callers can distinguish "confirmed gone"
    from "could not be asked" (issue #716).
    """
    if not settings.internal_api_token:
        # Without an internal token, callers should fall back to treating
        # every device as exclusive. Return an empty list to keep the type
        # consistent; the callers' zip() over (ids, results) handles short
        # lists by yielding no entries, which the caller treats as "no info,
        # assume exclusive".
        return [
            RuntimeError("internal_api_token not configured; cannot fetch device info")
            for _ in device_ids
        ]

    async with httpx.AsyncClient(verify=_TLS) as client:

        async def fetch_one(device_id: uuid.UUID) -> dict:
            resp = await client.get(
                f"{settings.inventory_service_url}/devices/{device_id}/internal",
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
            if resp.status_code == 404:
                raise _DeviceGoneFromInventory(f"Device {device_id} not found in inventory")
            resp.raise_for_status()
            # Issue #1577: a body that is not an object, or whose `exclusive` is not
            # a boolean, raises UpstreamBodyUnusable, which gather collects like any
            # other failed fetch, so every reader treats it as a device it could not read.
            body = read_json_body(resp, expect=dict)
            if not isinstance(body.get("exclusive", True), bool):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            return body

        return await asyncio.gather(*[fetch_one(did) for did in device_ids], return_exceptions=True)


async def _fetch_dynamic_templates(template_ids: list[uuid.UUID], token: str) -> list[dict]:
    """Fetch template info from the inventory service concurrently (ADR 0004).

    All-or-nothing, mirroring _fetch_devices: templates referenced by dynamic
    requests are validated at the service boundary before booking, so a missing
    template raises ValueError (422) and a transport failure bubbles up for the
    caller to convert to RuntimeError (503).
    """
    async with httpx.AsyncClient() as client:

        async def fetch_one(template_id: uuid.UUID) -> dict:
            resp = await client.get(
                f"{settings.inventory_service_url}/templates/{template_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
            if resp.status_code == 404:
                raise RefusalNamingIds(
                    f"Template {template_id} not found in inventory",
                    missing_template_ids=[str(template_id)],
                )
            resp.raise_for_status()
            try:
                body = read_json_body(resp, expect=dict)
                if not _usable_template_record(body):
                    raise UpstreamBodyUnusable(WRONG_FIELD)
            except UpstreamBodyUnusable as exc:
                _log_unusable_answer("inventory_template_unusable", exc)
                raise UpstreamAnswerUnusable(INVENTORY_ANSWER_UNUSABLE) from None
            return body

        return await asyncio.gather(*[fetch_one(tid) for tid in template_ids])


def _usable_template_record(body: dict) -> bool:
    """Whether a template record from inventory carries the fields the dynamic
    check reads, each of the declared type (`TemplateResponse`): `id` a UUID
    string, `template_type` a string, `hypervisor_id` absent, null, or a UUID
    string, and `name` absent, null, or a string (issue #1577)."""
    hypervisor_id = body.get("hypervisor_id")
    name = body.get("name")
    return (
        _is_uuid_text(body.get("id"))
        and isinstance(body.get("template_type"), str)
        and (hypervisor_id is None or _is_uuid_text(hypervisor_id))
        and (name is None or isinstance(name, str))
    )


HYPERVISOR_CHECK_UNAVAILABLE = (
    "Failed to contact inventory service while checking the hypervisor of a dynamic template"
)

# Issue #2016 (RES-DYN-10): the most seconds the hypervisor reads of one create, taken
# together, may take; each read has its own 10-second timeout. The reads are one per
# distinct hypervisor, one after another, before anything is written; a create names at
# most 50 dynamic requests, so at most 50 hypervisors. At t seconds a read this holds
# 10 / t reads: all 50 at 200 milliseconds each, and it is no shorter than one read's
# own timeout.
HYPERVISOR_CHECKS_DEADLINE_SECONDS = 10.0


async def _fetch_hypervisor_internal(hypervisor_id: str) -> dict | None:
    """Read one hypervisor's internal record from inventory (issue #1033).

    The user-facing hypervisor routes are admin-only, so the booking reads the
    internal route with the internal token. Returns None on a 404. Fails closed:
    no internal token, a transport error, a non-200 other than 404, or a body
    without a boolean `enabled` all raise RuntimeError (503), since a booking
    whose hypervisor cannot be checked must not go through.
    """
    if not settings.internal_api_token:
        raise UpstreamUnavailable(HYPERVISOR_CHECK_UNAVAILABLE)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{settings.inventory_service_url}/hypervisors/{hypervisor_id}/internal",
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
    except httpx.HTTPError as exc:
        raise UpstreamUnavailable(HYPERVISOR_CHECK_UNAVAILABLE) from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise UpstreamUnavailable(HYPERVISOR_CHECK_UNAVAILABLE)
    try:
        body = read_json_body(resp, expect=dict)
        name = body.get("name")
        if not isinstance(body.get("enabled"), bool) or not (name is None or isinstance(name, str)):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        _log_unusable_answer("inventory_hypervisor_unusable", exc)
        raise UpstreamUnavailable(HYPERVISOR_CHECK_UNAVAILABLE) from None
    return body


def _shown_name(record: dict) -> str:
    """The name of a template or hypervisor in a refusal's sentence: words where the
    record holds none, never its id (issue #2152)."""
    return str(record.get("name") or "unnamed")


async def _validate_dynamic_requests(dynamic_requests, token: str) -> None:
    """Validate every dynamic request's template, then its hypervisor.

    The template is read with the caller's JWT, so a dynamic template hidden
    from a non-admin (issue #1053: visible only through its hypervisor's device
    group) answers 404 exactly like an unknown id and is refused with the same
    `Template <id> not found in inventory`. A non-dynamic template is refused
    next. Then each distinct hypervisor is read once through the internal route
    and a disabled one is refused, naming the hypervisor and the templates that
    point at it (issue #1033); the visibility check runs first, so a hidden
    template never reveals its hypervisor's name.

    Raises ValueError (422) for a missing, hidden, wrong-type, or disabled
    template and RuntimeError (503) when inventory is unreachable, matching the
    device-validation error-code conventions on the create path. The hypervisor
    reads together have one deadline, `HYPERVISOR_CHECKS_DEADLINE_SECONDS` (issue
    #2016); a read still in flight then is a check that cannot be answered, the same
    503.
    """
    unique_ids = list(dict.fromkeys(req.template_id for req in dynamic_requests))
    try:
        templates = await _fetch_dynamic_templates(unique_ids, token)
    except (ValueError, UpstreamAnswerUnusable):
        raise
    except Exception as exc:
        raise unreachable("inventory", exc) from exc

    non_dynamic = [_shown_name(t) for t in templates if t.get("template_type") != "dynamic"]
    if non_dynamic:
        raise ValueError(
            f"The following templates are not dynamic templates: {', '.join(non_dynamic)}"
        )

    by_hypervisor: dict[str, list[dict]] = {}
    for template in templates:
        hypervisor_id = template.get("hypervisor_id")
        if hypervisor_id:
            by_hypervisor.setdefault(str(hypervisor_id), []).append(template)
    # One deadline for every hypervisor read (issue #2016), set before the first.
    deadline = asyncio.get_running_loop().time() + HYPERVISOR_CHECKS_DEADLINE_SECONDS
    for hypervisor_id, hv_templates in by_hypervisor.items():
        try:
            async with asyncio.timeout_at(deadline):
                hypervisor = await _fetch_hypervisor_internal(hypervisor_id)
        except TimeoutError:
            logger.warning(
                "inventory hypervisor checks were not answered within their deadline",
                extra={"action": "hypervisor_checks_deadline_passed"},
            )
            raise UpstreamUnavailable(HYPERVISOR_CHECK_UNAVAILABLE) from None
        names = ", ".join(_shown_name(t) for t in hv_templates)
        if hypervisor is None:
            raise ValueError(f"The hypervisor of these dynamic templates no longer exists: {names}")
        if hypervisor["enabled"] is not True:
            raise ValueError(
                f"Hypervisor '{_shown_name(hypervisor)}' is disabled; "
                f"these dynamic templates cannot be booked until an admin enables it: {names}"
            )


def _shared_topology_type(devices: list[dict]) -> str | None:
    """The one topology type of a booked device set, or None for no devices. Physical and
    cloud devices never mix in one: more than one type is a ValueError."""
    topology_types = {d["topology_type"] for d in devices}
    if len(topology_types) > 1:
        raise ValueError(
            f"All devices must share the same topology type. Found: {', '.join(topology_types)}"
        )
    return next(iter(topology_types), None)


def _refuse_unavailable_devices(devices: list[dict], exclusive_ids: set[str]) -> None:
    """Refuse a "start now" booking of a device that is not free as it reads now: an
    exclusive one must be AVAILABLE, any other AVAILABLE or RESERVED. The exclusive ones
    are named first."""
    bad_exclusive = [
        d["name"] for d in devices if str(d["id"]) in exclusive_ids and d["status"] != "AVAILABLE"
    ]
    bad_non_exclusive = [
        d["name"]
        for d in devices
        if str(d["id"]) not in exclusive_ids and d["status"] not in ("AVAILABLE", "RESERVED")
    ]
    unavailable = bad_exclusive + bad_non_exclusive
    if unavailable:
        raise ValueError(f"The following devices are not available: {', '.join(unavailable)}")


class TopologyNotAsSeen(Exception):
    """The topology is not at the revision the booking names, or is gone (RES-TOPO-7,
    RES-TOPO-10).

    `detail` is the 409's whole detail: a stable `error`, a `message` a person can read,
    and the stored revision, null when nothing is stored any more."""

    def __init__(self, error: str, message: str, current_revision: int | None):
        super().__init__(message)
        self.detail = {
            "error": error,
            "message": message,
            "current_revision": current_revision,
        }


class TopologyGone(TopologyNotAsSeen):
    """Cabling answered that the topology a booking names is not stored."""

    def __init__(self):
        super().__init__(
            "topology_gone",
            "The topology was deleted after it was read, so nothing was booked",
            None,
        )


class TopologyDeviceNotMember(ValueError):
    """Raised when topology_id's canvas names a device outside the reservation's
    device_ids (issue #701 phase 2, the early-refusal companion to the fork-save
    membership check).

    Without this, a reservation of one device could reference a topology naming
    other devices, and the activation-time fork create/save membership check
    (D2/D4 of the same fix) would then be the FIRST time the mismatch surfaced,
    after the reservation already exists. Checking it here refuses the booking
    itself, before any row is written. A plain ValueError subclass so a caller
    that does not care about the structured detail still catches it as a 422;
    the router catches this type first to attach the pinned dict detail.
    """

    def __init__(self, device_ids: list[str]):
        super().__init__(f"topology references device(s) not in device_ids: {device_ids}")
        self.device_ids = device_ids


async def _validate_topology_connectivity(
    topology_id: uuid.UUID,
    device_ids: list[uuid.UUID],
    *,
    check_routes: bool = True,
    seen_revision: int | None = None,
    version_id: uuid.UUID | None = None,
    gone_is_nothing_to_judge: bool = False,
) -> str | None:
    """Reject the reservation when the referenced topology has unreachable edges,
    or when its canvas names a device outside ``device_ids``.

    The cabling service walks the physical Connection graph and returns a list of
    edges with no path between endpoints (e.g., devices in physically isolated
    fabrics). Server-side enforcement is the authority; the editor's red lines
    are informational.

    ``device_ids`` is the reservation's own booked device set (issue #701 phase 2):
    the same call's additive ``device_ids`` field (the canvas's device nodes) is
    compared against it, and any canvas device outside the booking raises
    TopologyDeviceNotMember rather than silently letting the reservation later
    drive provisioning against a device it never booked. Riding the existing
    validate/internal response keeps this one cabling round trip rather than two.

    ``check_routes=False`` (R11 review fix, ADR 0014 phase 1, issue #34) passes
    ``l3=0`` to cabling's validate/internal, skipping its L3 routing-intent pass
    entirely: the device-set PATCH of a reservation without a fork (the #701
    membership check in ``update_reservation``) uses this, since a device-set edit
    judges only physical connectivity for the revised membership, and the topology's
    routing intent was already judged valid at create time. The create path leaves
    this True.

    ``seen_revision`` is the revision of the topology the caller saw (RES-TOPO-7). When it
    is named, a topology at another revision raises TopologyNotAsSeen, before the canvas is
    judged, and the id of the version that holds the canvas judged is returned, for the fork
    to be made from. Without it nothing of the stored state is compared, and None is returned.

    A topology that is gone raises TopologyGone. ``gone_is_nothing_to_judge`` is the
    device-set edit's: a reservation that exists already is not refused an edit for it.

    ``version_id`` names the version cabling judges in place of what the topology holds now:
    the one a reservation with no fork yet will have its fork made from. When that version is
    gone no fork will be made (RES-TOPO-9), and as for a topology that is gone there is
    nothing to judge.

    Authenticated as a service-to-service call via X-Internal-Token rather than
    forwarding the booking user's JWT: the booking user does not necessarily
    own the topology they're reserving, so JWT-forward would 403 against the
    cabling RBAC check.

    Timeout is 20s, not the usual 10s (S13 review fix, round 2): when
    ``check_routes`` is True, cabling's own L3 pass can itself run for up to its
    12s ``_L3_PASS_DEADLINE_SECONDS`` budget before it fails closed with a 503,
    so this call's timeout must comfortably exceed that or a slow-but-answering
    cabling would be cut off here first, misreporting a transport failure
    (RuntimeError) instead of relaying cabling's own 503.
    """
    params = {} if check_routes else {"l3": "0"}
    if version_id is not None:
        params["version_id"] = str(version_id)
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                f"{settings.cabling_service_url}/topologies/{topology_id}/validate/internal",
                headers={"X-Internal-Token": settings.internal_api_token},
                params=params or None,
                timeout=_VALIDATE_TOPOLOGY_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise unreachable("cabling", exc) from exc

    if resp.status_code == 404 and gone_is_nothing_to_judge:
        return None
    if _says_not_found(resp, CABLING_NO_TOPOLOGY_DETAIL):
        raise TopologyGone()
    if resp.status_code >= 400:
        raise answered("Cabling validation", resp.status_code)
    body = _read_validation_answer(resp)
    judged_version = None
    if seen_revision is not None:
        judged_version = _version_at_the_revision_seen(body, seen_revision)
    _judge_validation_answer(body, device_ids)
    return judged_version


async def _judge_booked_topology(data: ReservationCreate) -> str | None:
    """Judge the topology a booking references: every line maps to a real path in the
    cabling graph, every canvas device is in the booking (issue #701 phase 2), and it is
    at the revision the booking names, if it names one. Returns the version that was judged
    (``_validate_topology_connectivity``), for `_version_to_book`. A booking without a
    topology asks nothing."""
    if data.topology_id is None:
        return None
    return await _validate_topology_connectivity(
        data.topology_id, data.device_ids, seen_revision=data.topology_revision
    )


async def require_stored_topology(topology_id: uuid.UUID) -> None:
    """Have cabling say that the topology of a reservation stored already is there to stay
    (RES-TOPO-10). Asked with the row committed and no transaction open: a delete that asks
    this service from then on finds the reservation and is refused, and cabling answers only
    when one that asked before has ended.

    Raises TopologyGone by cabling's own 404 alone, and UpstreamUnavailable for anything else
    that is not a usable answer: not knowing is not "gone", and not "there" either.
    """
    try:
        async with asyncio.timeout(TOPOLOGY_STORED_TIMEOUT_SECONDS):
            resp = await call_service(
                settings.cabling_service_url,
                "GET",
                f"/topologies/{topology_id}/stored/internal",
                timeout=TOPOLOGY_STORED_TIMEOUT_SECONDS,
                auth=InternalTokenAuth(token=settings.internal_api_token),
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        raise unreachable("cabling", exc) from exc
    if _says_not_found(resp, CABLING_NO_TOPOLOGY_DETAIL):
        raise TopologyGone()
    if resp.status_code != 200:
        raise answered("Cabling topology read", resp.status_code)
    try:
        if read_json_body(resp, expect=dict).get("topology_id") != str(topology_id):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        _log_unusable_answer("cabling_topology_read_unusable", exc, topology_id=str(topology_id))
        raise UpstreamAnswerUnusable(CABLING_TOPOLOGY_READ_UNUSABLE) from None


def _version_to_book(judged_version: str | None, status: ReservationStatus) -> uuid.UUID | None:
    """THE answer to which topology version a reservation's fork is made from, given once,
    when the booking is stored (`Reservation.booked_topology_version_id`): the version it was
    judged by when it names a revision and starts at once, or None, and cabling then takes
    the topology's newest at the moment the fork is made (RES-TOPO-9). A scheduled booking,
    stored PENDING, has none: its drawing is the topology as stored at its start."""
    if judged_version is None or status == ReservationStatus.PENDING:
        return None
    return uuid.UUID(judged_version)


def _version_at_the_revision_seen(body: dict, seen_revision: int) -> str | None:
    """The version that holds the canvas a validation answer judged (None for a topology
    with no version), when the answer says it judged ``seen_revision``.

    TopologyNotAsSeen for another revision. UpstreamAnswerUnusable (503) for an answer
    that does not say, which nothing can be compared with (RES-TOPO-8)."""
    revision, version_id = body.get("revision"), body.get("version_id")
    if type(revision) is not int or not (version_id is None or _is_uuid_text(version_id)):
        _log_unusable_answer(
            "cabling_validation_names_no_revision", UpstreamBodyUnusable(WRONG_FIELD)
        )
        raise UpstreamAnswerUnusable(CABLING_JUDGED_NO_REVISION)
    if revision != seen_revision:
        raise TopologyNotAsSeen(
            "topology_changed",
            f"The topology '{_shown_name(body)}' was changed after it was read, so nothing "
            "was booked; read it again and book what it holds now",
            revision,
        )
    return version_id


# Cabling's 404 details: on a fork route of a reservation with no fork
# (`services/cabling/app/routes/forks.py`, `_load_fork`), and on the internal validate of a
# topology that is not stored (`routes/topologies.py`, `validate_topology_internal`).
CABLING_NO_FORK_DETAIL = "Fork not found"
CABLING_NO_TOPOLOGY_DETAIL = "Topology not found"


async def _validate_fork_connectivity(
    reservation_id: uuid.UUID, device_ids: list[uuid.UUID], *, adds_devices: bool
) -> bool:
    """Judge a device-set change of an ACTIVE reservation by its fork (issue #2240,
    RES-PATCH-8). True when the reservation has a fork; False when cabling answers that
    it has none (`_says_no_fork`), and the parent topology, which the fork will still be
    copied from, is then the one to ask.

    Raises UpstreamUnavailable (503) when cabling cannot be asked, answers any other
    error, another 404 included, or answers a body that cannot be used: whether a fork
    exists is then not known, and the edit is refused rather than judged by neither
    canvas. The one exception is its 409, a fork whose saved canvas cannot be read: that
    says there is a fork, which is all an edit that adds nothing asks.

    An edit that only takes devices off passes whatever the lines say: the fork save or
    the prune takes their lines off, and nothing about the devices kept has changed. One
    that adds is refused when a line the fork wires between two devices of the new set
    no longer has a cable path, as the parent check refuses it. Cabling leaves out the devices
    outside ``device_ids``, so one being removed is never the reason, and the lines the
    fork holds no wiring for, which a save accepts and leaves unwired.
    """
    resp = await _cabling_fork_call(
        "POST",
        f"/internal/forks/{reservation_id}/validate",
        json_body={"member_device_ids": [str(d) for d in device_ids]},
        timeout=_VALIDATE_TOPOLOGY_TIMEOUT_SECONDS,
    )
    if _says_no_fork(resp):
        return False
    if resp.status_code == 409 and not adds_devices:
        return True
    if resp.status_code >= 400:
        raise answered("Cabling validation", resp.status_code)
    body = _read_validation_answer(resp)
    if adds_devices:
        _judge_validation_answer(body, device_ids, of_the_reservation=True)
    return True


def _says_no_fork(resp: httpx.Response) -> bool:
    """Whether cabling answered that the reservation has no fork."""
    return _says_not_found(resp, CABLING_NO_FORK_DETAIL)


def _says_not_found(resp: httpx.Response, detail: str) -> bool:
    """Whether cabling answered that what was asked about is not stored: its own 404, by
    its ``detail``. A 404 of a gateway, or of a cabling without the route, says nothing
    about what is stored."""
    if resp.status_code != 404:
        return False
    try:
        return read_json_body(resp, expect=dict).get("detail") == detail
    except UpstreamBodyUnusable:
        return False


def _read_validation_answer(resp: httpx.Response) -> dict:
    """The body of a cabling validation answer, of a topology or of a fork, or
    UpstreamAnswerUnusable (503) for one that cannot be read (issue #1577)."""
    try:
        body = read_json_body(resp, expect=dict)
        if not _usable_validation_answer(body):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        _log_unusable_answer("cabling_validation_unusable", exc)
        raise UpstreamAnswerUnusable(CABLING_VALIDATION_ANSWER_UNUSABLE) from None
    return body


def _judge_validation_answer(
    body: dict, device_ids: list[uuid.UUID], *, of_the_reservation: bool = False
) -> None:
    """Refuse a device set by a usable validation answer: TopologyDeviceNotMember for a
    canvas device outside it, else a ValueError naming the lines or routes cabling
    reports invalid. ``of_the_reservation`` says the lines are its fork's, not the
    topology's: the sentence and ``wiring_of`` beside it then say so, since the repair is
    a live edit and not an edit of the topology."""
    booked_ids = {str(d) for d in device_ids}
    canvas_device_ids = set(body.get("device_ids") or [])
    offending = sorted(canvas_device_ids - booked_ids)
    if offending:
        raise TopologyDeviceNotMember(offending)

    if body.get("valid"):
        return

    invalid = body.get("invalid_edges") or []
    edge_summaries = []
    for entry in invalid:
        edge_id = entry.get("edge_id") or "?"
        reason = entry.get("reason") or "invalid"
        edge_summaries.append(f"{edge_id} ({reason})")

    # ADR 0014 phase 1 (issue #34), R7 review fix on 2ade362c: fold invalid_routes
    # into a SEPARATE sentence rather than the edges-only prefix, so an edge-only
    # failure's message (and the tests pinning it) is byte-for-byte unchanged, a
    # routes-only failure reads as its own claim, and a combined failure joins
    # both sentences. Carries the node_id (not a truncated device id), matching
    # what the editor's canvas actually shows the user.
    invalid_routes = body.get("invalid_routes") or []
    route_summaries = []
    for entry in invalid_routes:
        node_id = entry.get("node_id") or "?"
        index = entry.get("index")
        index_str = str(index) if index is not None else "-"
        reason = entry.get("reason") or "invalid"
        route_summaries.append(f"{node_id}[{index_str}] ({reason})")

    if not edge_summaries and not route_summaries:
        # valid=False with both lists empty: cabling answered but named nothing
        # specific (should not happen in practice, but must not raise an
        # uninformative empty message, S8 review fix, round 2).
        raise ValueError("Topology failed validation (no details reported)")

    sentences: list[str] = []
    if edge_summaries:
        subject = "The reservation's wiring" if of_the_reservation else "Topology"
        sentences.append(
            f"{subject} has unreachable edges in the cabling graph: " + _summarize(edge_summaries)
        )
    if route_summaries:
        sentences.append("Topology has invalid routing intent: " + _summarize(route_summaries))
    message = "; ".join(sentences)

    # S8 review fix, round 2: a routes failure (alone, or combined with edges)
    # raises the structured TopologyRoutingIntentInvalid, carrying the RAW
    # invalid_routes list so the router can answer a 422 with machine-readable
    # detail instead of only a message string; an edges-only failure keeps its
    # sentence as the detail, with each edge's two devices beside it (issue #2152).
    if route_summaries:
        raise TopologyRoutingIntentInvalid(invalid_routes, message)
    # Every device id below is in the caller's own device set: the membership check
    # above refused any canvas device outside it.
    raise RefusalNamingIds(
        message,
        unreachable_edges=[
            {
                "source_device_id": entry.get("source_device_id"),
                "target_device_id": entry.get("target_device_id"),
                "reason": entry.get("reason") or "invalid",
            }
            for entry in invalid
        ],
        **({"wiring_of": "reservation"} if of_the_reservation else {}),
    )


def _usable_validation_answer(body: dict) -> bool:
    """Whether cabling's validate answer carries the fields the topology check
    reads, each of the declared type (`TopologyValidationResponse`): `valid` a
    boolean, `device_ids` a list of strings, and `invalid_edges` and
    `invalid_routes` lists of objects; the three lists may be absent or null
    (issue #1577)."""
    return (
        isinstance(body.get("valid"), bool)
        and _optional_list_of(body.get("device_ids"), str)
        and _optional_list_of(body.get("invalid_edges"), dict)
        and _optional_list_of(body.get("invalid_routes"), dict)
    )


def _summarize(entries: list[str], *, limit: int = 5) -> str:
    """Join up to `limit` summary strings with a "and N more" suffix (S10 review
    fix, round 2): the one helper both the edge and route summary sections use."""
    shown = entries[:limit]
    extra = "" if len(entries) <= limit else f" and {len(entries) - limit} more"
    return ", ".join(shown) + extra


class TopologyRoutingIntentInvalid(ValueError):
    """Raised by `_validate_topology_connectivity` when cabling's validate/internal
    response reports one or more `invalid_routes` (S8 review fix, round 2, ADR
    0014 phase 1, issue #34). A `ValueError` subclass so any caller that only
    catches `ValueError` (existing behavior) still catches this; carries the RAW
    `invalid_routes` list additionally, so the router can answer a structured 422
    (`{"error": "topology_routing_intent_invalid", "invalid_routes": [...],
    "message": ...}`) instead of only a message string.
    """

    def __init__(self, invalid_routes: list[dict], message: str):
        super().__init__(message)
        self.invalid_routes = invalid_routes


class ForkMembershipRefused(Exception):
    """Cabling refused a fork create with a definitive 409 or 422 (D2/D3 of the
    2026-09-04 fork endpoint-membership fix, generalized to any 409 by issue
    #721; scoped to exactly {409, 422} by the S2 review fix, round 2 on
    2ade362c, after the R4 review fix briefly over-widened it to any 4xx).

    Originally raised only for the endpoint-membership shape
    (``fork_device_not_member``); issue #721 (ADR 0006 Decision 4's activation-path
    port-claim check) generalized this to ANY 409 cabling's fork-create route
    returns, membership or a cross-reservation port claim alike. ADR 0014 phase 1
    removed cabling's L3 gate from fork create entirely, so the only refusals
    cabling's fork-create route can still raise for a genuinely bad canvas are
    those two 409s and a request-shape 422; all three are cabling's definitive
    answer that THIS canvas cannot be forked as submitted, not a transient
    failure, so none of them must ever be retried the way a transport error or
    a 5xx is. Every OTHER 4xx (403 from a rotated or misconfigured internal
    token, 404 from a mid-deploy route gap) is a caller/environment problem
    that can resolve itself, so it stays a plain RuntimeError: retried by
    ``retry_with_backoff``, then healed by the expiration sweep's backstop on
    exhaustion, never permanently disabling fork creation for the rest of the
    process's lifetime the way treating it as definitive would.
    ``device_ids`` is populated only for the membership shape (empty for a
    port-claim conflict or a 422, which carry their own detail shapes instead),
    and holds only the entries that are UUID strings; ``detail`` carries whatever
    structured detail body cabling actually returned, for a caller that wants the
    full shape regardless of which of the two it was. The message is fixed text and
    the status code, never the detail: neither the message nor a log line holds
    text cabling sent.

    ``refusal`` is the record the reservation stores (RES-FORK-21), built from the
    status and the detail by ``_wiring_refusal_record``: a fixed reason and the
    validated conflicting ports, never cabling's text. A port claim
    (``port_claimed``) is not final: cabling would accept the create once the other
    booking lets the port go, so the expiration sweep asks again every tick
    (RES-FORK-2). Within one call it is still not retried with backoff.
    """

    def __init__(
        self,
        device_ids: list[str],
        detail: dict | str | None = None,
        *,
        status_code: int | None = None,
        refusal: dict | None = None,
    ):
        super().__init__(
            "Cabling refused the fork create"
            + (f" with {status_code}" if status_code is not None else "")
        )
        self.device_ids = device_ids
        self.detail = detail
        self.status_code = status_code
        self.refusal = (
            refusal if refusal is not None else _wiring_refusal_record(status_code, detail)
        )

    @property
    def reason(self) -> str:
        """The refusal's fixed reason code (RES-FORK-21)."""
        return self.refusal["reason"]

    @property
    def final(self) -> bool:
        """Whether the sweep stops asking cabling: every refusal but a port claim."""
        return self.reason != WIRING_REFUSAL_PORT_CLAIMED


def _claimed_ports(conflicts: object) -> list[dict] | None:
    """The ports of cabling's port-claim conflicts list, or None when it is not a
    non-empty list of well-formed entries: each an object whose `device_id` is a UUID
    string and whose `port` is a non-empty string of at most
    WIRING_REFUSAL_PORT_MAX_LENGTH characters. Each pair appears once, its device id
    in canonical form, sorted, so the same conflicts always give the same list. The
    entry's `reservation_id`, the other booking, is never read."""
    if not isinstance(conflicts, list) or not conflicts:
        return None
    pairs: set[tuple[str, str]] = set()
    for entry in conflicts:
        if not isinstance(entry, dict):
            return None
        device_id = entry.get("device_id")
        port = entry.get("port")
        if (
            not _is_uuid_text(device_id)
            or not isinstance(port, str)
            or not port
            or len(port) > WIRING_REFUSAL_PORT_MAX_LENGTH
        ):
            return None
        pairs.add((str(uuid.UUID(device_id)), port))
    return [{"device_id": device_id, "port": port} for device_id, port in sorted(pairs)]


def _wiring_refusal_record(status_code: int | None, detail: object) -> dict:
    """The record a reservation stores for a fork-create refusal (RES-FORK-21).

    `port_claimed` for a 409 whose detail is an object with a non-empty `conflicts`
    list of well-formed entries (`_claimed_ports`), keeping at most
    WIRING_REFUSAL_MAX_PORTS ports and counting the rest in `ports_omitted`;
    `device_not_in_reservation` for a 409 whose detail is cabling's
    `fork_device_not_member` object; `topology_gone` for a 409 whose detail is cabling's
    `fork_parent_version_gone` object; `other` for every other refusal, a 422, a body
    that could not be read, and a conflicts list with any malformed entry included.
    """
    if status_code == 409 and isinstance(detail, dict):
        if detail.get("error") == "fork_device_not_member":
            return {
                "reason": WIRING_REFUSAL_DEVICE_NOT_IN_RESERVATION,
                "ports": [],
                "ports_omitted": 0,
            }
        if detail.get("error") == FORK_PARENT_VERSION_GONE_ERROR:
            return {"reason": WIRING_REFUSAL_TOPOLOGY_GONE, "ports": [], "ports_omitted": 0}
        ports = _claimed_ports(detail.get("conflicts"))
        if ports is not None:
            kept = ports[:WIRING_REFUSAL_MAX_PORTS]
            return {
                "reason": WIRING_REFUSAL_PORT_CLAIMED,
                "ports": kept,
                "ports_omitted": len(ports) - len(kept),
            }
    return {"reason": WIRING_REFUSAL_OTHER, "ports": [], "ports_omitted": 0}


def _fork_create_refused(resp: httpx.Response) -> ForkMembershipRefused:
    """The refusal of a fork create cabling answered 409 or 422 (RES-FORK-2).

    device_ids is populated only when the detail is the fork_device_not_member
    shape; anything else still refuses, with an empty list, and the raw detail is
    carried alongside for a caller that wants it. A body that cannot be read is a
    refusal all the same, with an empty detail and the reason `other` (issue #1577).
    """
    try:
        detail = read_json_body(resp, expect=dict).get("detail") or {}
    except UpstreamBodyUnusable:
        detail = {}
    device_ids: list[str] = []
    if isinstance(detail, dict) and detail.get("error") == "fork_device_not_member":
        named = detail.get("device_ids")
        device_ids = [d for d in named if _is_uuid_text(d)] if isinstance(named, list) else []
    return ForkMembershipRefused(device_ids, detail, status_code=resp.status_code)


# What _record_wiring_refusal did: wrote the row, found the same value stored, found
# the row not ACTIVE (or gone), or failed.
_REFUSAL_WRITTEN = "written"
_REFUSAL_UNCHANGED = "unchanged"
_REFUSAL_NOT_ACTIVE = "not_active"
_REFUSAL_RECORD_FAILED = "failed"

# The event that tells a reservation's owner its wiring was refused (RES-FORK-23).
# Consumed by notifications only; integration's webhooks cannot subscribe to it.
WIRING_REFUSED_EVENT = "reservation.wiring_refused"
WIRING_REFUSED_SUBJECT = "herd.reservations.wiring_refused"


# The event that tells a reservation's owner a stored refusal was cleared because
# cabling's fork now exists (RES-FORK-25). Consumed by notifications only, under the
# owner's `reservation.wiring_refused` preference; integration's webhooks cannot
# subscribe to it.
WIRING_UNBLOCKED_EVENT = "reservation.wiring_unblocked"
WIRING_UNBLOCKED_SUBJECT = "herd.reservations.wiring_unblocked"


def _wiring_unblocked_event(reservation_id: uuid.UUID, user_id: uuid.UUID) -> dict:
    """The reservation.wiring_unblocked payload (RES-FORK-25): the reservation and its
    owner. Nothing else: no reason, no port, no device, no other booking, never
    cabling's text. enqueue_event stamps event_id."""
    return {
        "event": WIRING_UNBLOCKED_EVENT,
        "reservation_id": str(reservation_id),
        "user_id": str(user_id),
    }


def _wiring_refused_event(
    reservation_id: uuid.UUID, user_id: uuid.UUID, reason: str, retrying: bool
) -> dict:
    """The reservation.wiring_refused payload (RES-FORK-23): the reservation, its
    owner, the fixed reason, and whether the sweep asks again, the same `retrying`
    the owner's `wiring_refusal` answer carries. Nothing else: no port, no device, no
    other booking, never cabling's text. enqueue_event stamps event_id."""
    return {
        "event": WIRING_REFUSED_EVENT,
        "reservation_id": str(reservation_id),
        "user_id": str(user_id),
        "reason": reason,
        "retrying": retrying,
    }


async def _record_wiring_refusal(reservation_id: uuid.UUID, record: dict | None) -> str:
    """Store a fork-create refusal record on the reservation, or clear it with None
    (RES-FORK-21). Returns one of the `_REFUSAL_*` outcomes.

    Its own session and transaction, so a caller's open session is never touched.
    The row is written only when it is ACTIVE and the stored value differs, so the
    sweep asking again every tick and hearing the same answer writes nothing and
    leaves `updated_at` alone; a real change moves `updated_at` (the model's
    `onupdate`), since the reservation's answer changed. A record is stamped with
    `wiring_refused_at`; a clear stores SQL NULL in both. Both a record and a clear
    read the stored value under a row lock (`SELECT ... FOR UPDATE` on PostgreSQL), so
    two writers (the sweep and a lazy create on read) and a status compare-and-swap
    take turns: the second reads what the first committed. The clear's read asks only
    for an ACTIVE row with something stored, so a row with nothing stored, or one that
    ended meanwhile, is not written. Every UPDATE also applies only to a row still
    ACTIVE, and a clear's only to one with something stored.

    A record whose reason differs from the stored one (nothing stored, a clear since,
    or another reason) stages one `reservation.wiring_refused` event in the same
    transaction as the write (RES-FORK-23), so the owner is told once per refusal: a
    repeat of the stored refusal writes nothing and stages nothing, and a new list of
    held ports under the same reason is written without an event.

    Every caller clears because cabling's fork now exists (RES-FORK-21), so a clear
    that writes a row whose stored value is an object, the shape the answer shows as
    a refusal, stages one `reservation.wiring_unblocked` event in the same transaction
    (RES-FORK-25). A clear that writes nothing stages nothing, and a stored value of
    another shape, never shown as a refusal, is cleared without one.

    Best-effort: any failure is logged at ERROR with `action`
    `reservation_wiring_refusal_record_failed` and returns `_REFUSAL_RECORD_FAILED`,
    never raising into activation, the sweep, or the fork read; the write and its
    event then both roll back.
    """
    try:
        async with AsyncSessionLocal() as db:
            live = and_(
                Reservation.id == reservation_id,
                Reservation.status == ReservationStatus.ACTIVE,
            )
            if record is None:
                held = and_(live, Reservation.wiring_refusal_record.is_not(None))
                cleared = (
                    await db.execute(
                        select(Reservation.user_id, Reservation.wiring_refusal_record)
                        .where(held)
                        .with_for_update()
                    )
                ).one_or_none()
                if cleared is None:
                    return _REFUSAL_UNCHANGED
                result = await db.execute(
                    update(Reservation)
                    .where(held)
                    .values(
                        {
                            Reservation.wiring_refusal_record: null(),
                            Reservation.wiring_refused_at: None,
                        }
                    )
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    await db.rollback()
                    return _REFUSAL_UNCHANGED
                if isinstance(cleared.wiring_refusal_record, dict):
                    await enqueue_event(
                        db,
                        OutboxEvent,
                        WIRING_UNBLOCKED_SUBJECT,
                        _wiring_unblocked_event(reservation_id, cleared.user_id),
                    )
                await db.commit()
                return _REFUSAL_WRITTEN
            stored = (
                await db.execute(
                    select(
                        Reservation.status,
                        Reservation.user_id,
                        Reservation.topology_id,
                        Reservation.wiring_refusal_record,
                    )
                    .where(Reservation.id == reservation_id)
                    .with_for_update()
                )
            ).one_or_none()
            if stored is None or stored.status != ReservationStatus.ACTIVE:
                return _REFUSAL_NOT_ACTIVE
            if stored.wiring_refusal_record == record:
                return _REFUSAL_UNCHANGED
            stored_reason = (
                stored.wiring_refusal_record.get("reason")
                if isinstance(stored.wiring_refusal_record, dict)
                else None
            )
            result = await db.execute(
                update(Reservation)
                .where(live)
                .values(
                    {
                        Reservation.wiring_refusal_record: record,
                        Reservation.wiring_refused_at: datetime.now(timezone.utc),
                    }
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                return _REFUSAL_NOT_ACTIVE
            reason = record["reason"]
            if reason != stored_reason:
                await enqueue_event(
                    db,
                    OutboxEvent,
                    WIRING_REFUSED_SUBJECT,
                    _wiring_refused_event(
                        reservation_id,
                        stored.user_id,
                        reason,
                        wiring_refusal_retrying(reason, stored.topology_id),
                    ),
                )
            await db.commit()
            return _REFUSAL_WRITTEN
    except Exception as exc:
        logger.error(
            "Recording the wiring refusal failed for reservation %s",
            reservation_id,
            extra={
                "action": "reservation_wiring_refusal_record_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=exc,
        )
        return _REFUSAL_RECORD_FAILED


# Per-process, in-memory set of reservations whose fork create cabling refused with
# a final answer (D3): a refusal other than a port claim (RES-FORK-2) does not
# resolve itself, so once seen the backstop stops re-attempting it every tick, unlike
# the bounded-retry give-up counter (_fork_backstop_attempts in tasks/expiration.py)
# that exists for genuinely transient failures. A port claim is never added: the
# sweep asks again each tick until the port is free. Cleared by a process restart, by
# the reservation leaving the backstop's ACTIVE-with-topology row set (see
# prune_fork_membership_refused, called from the same prune site as the attempts
# counter), or once its stored refusal is a port claim (clear_fork_membership_refused).
_fork_membership_refused: set[uuid.UUID] = set()


def is_fork_membership_refused(reservation_id: uuid.UUID) -> bool:
    """Whether this reservation's fork create was already refused with a final
    answer (not a port claim) and should not be retried this process lifetime."""
    return reservation_id in _fork_membership_refused


def clear_fork_membership_refused(reservation_id: uuid.UUID) -> None:
    """Let the sweep ask again for a reservation whose refusal is now a port claim."""
    _fork_membership_refused.discard(reservation_id)


def prune_fork_membership_refused(current_ids: set[uuid.UUID]) -> None:
    """Drop refusal entries for reservations no longer in the backstop's row set.

    Mirrors the _fork_backstop_attempts prune in _backstop_missing_forks: a
    reservation that ends before its membership conflict is ever resolved must not
    leak its entry for the life of the process.
    """
    for stale_id in _fork_membership_refused - current_ids:
        _fork_membership_refused.discard(stale_id)


# What one try of a fork create may take, a call sent again for a newer device set included,
# so that a booking takes no longer than its caller waits for it (AI-COMMIT-12).
_FORK_CREATE_TIMEOUT_SECONDS = 10.0


def _fork_create_body(
    reservation_id: uuid.UUID,
    topology_id: uuid.UUID | None,
    created_by: str | None,
    devices: DeviceSet,
    instances: HeldInstances,
) -> dict:
    """The body of every fork create this service sends cabling, whichever step sends it.

    ``parent_version_id`` is the version stored with the booking (`_version_to_book`), read
    here and passed on by no step, so none can name another one or forget it. Null when the
    booking stored none: cabling then pins the parent's newest version itself."""
    booked = devices.booked_version_id
    named = {"instances": list(instances.devices)} if instances.devices else {}
    return {
        "reservation_id": str(reservation_id),
        "parent_topology_id": str(topology_id) if topology_id else None,
        "parent_version_id": str(booked) if booked else None,
        "created_by": created_by,
        **devices.as_fields(),
        **named,
    }


async def _send_fork_create(
    reservation_id: uuid.UUID,
    post: Callable[[DeviceSet, HeldInstances], Awaitable[httpx.Response]],
) -> httpx.Response:
    """Have `post` send a fork create for the reservation's present device set and the
    instances in it (RES-FORK-29). Cabling draws them, in a fork that exists too."""
    instances = HeldInstances()

    async def send(devices: DeviceSet) -> httpx.Response:
        nonlocal instances
        instances = await held_instances(
            devices, _fetch_devices_best_effort, _DeviceGoneFromInventory
        )
        return await post(devices, instances)

    resp, devices = await for_device_set(reservation_id, send)
    if resp.status_code < 400 and devices.books_instances and instances.complete:
        note_instances_told(reservation_id, devices, instances)
    return resp


async def _create_reservation_fork(
    reservation_id: uuid.UUID,
    topology_id: uuid.UUID | None,
    created_by: str | None = None,
) -> int | None:
    """Create the editable per-reservation fork in cabling at activation (issue #25).

    Cabling owns the fork (deep-copies the parent canvas, snapshots its relevant
    physical wiring, writes fork_versions v1), from the version stored with the booking
    when there is one (`_fork_create_body`, RES-TOPO-9). Without one, cabling pins the
    parent's current max TopologyVersion itself (Decision 3 Case B): provisioning already
    runs at activation against current inventory, so the wiring is pinned to the same
    instant.

    Authenticated as a service-to-service call via X-Internal-Token: the booking
    user does not necessarily own the parent topology.

    The reservation's device set (D5, the 2026-09-04 fork endpoint-membership fix) and
    its number are read for each try, and go as cabling's ``member_device_ids`` and
    ``device_set_number`` (`for_device_set`, RES-FORK-28). The reads and every call of one
    try share `_FORK_CREATE_TIMEOUT_SECONDS`.

    Returns the created fork's version_number (v1 for a fresh fork; the current max
    for an idempotent re-create), which the caller uses to stage the initial
    reservation.wiring_changed reconcile (ADR 0009 phase 7). Returns None when no
    fork was created (no internal token).

    Fail-open for transient failures: a transport error or a 5xx must NOT strand a
    successfully-provisioned reservation. The caller wraps this in retry_with_backoff
    (retryable only on RuntimeError/httpx.HTTPError) and, on exhaustion, logs and
    continues, leaving fork_id null. A 409 or 422 (ForkMembershipRefused; S2 review
    fix, round 2, scoped this to exactly those two statuses) is different: it is
    cabling's refusal of the canvas as things stand, whether the canvas names a
    foreign device, claims a port another ACTIVE fork already holds, or is shaped
    wrong, not a transient failure, so it is raised as a type retry_with_backoff's
    retryable tuple deliberately excludes, and propagates on the first attempt with
    no retry (the sweep alone asks again for a port claim, RES-FORK-2). Every
    OTHER 4xx (403, 404) stays a plain RuntimeError instead, since a rotated token
    or a mid-deploy route gap can resolve itself and must not permanently disable
    fork creation for the process lifetime.
    """
    if not settings.internal_api_token:
        logger.warning(
            "internal_api_token not configured; skipping fork creation for %s",
            reservation_id,
        )
        return None

    async def post(devices: DeviceSet, instances: HeldInstances) -> httpx.Response:
        async with httpx.AsyncClient() as client:
            return await client.post(
                f"{settings.cabling_service_url}/internal/forks",
                headers={"X-Internal-Token": settings.internal_api_token},
                json=_fork_create_body(reservation_id, topology_id, created_by, devices, instances),
                timeout=_FORK_CREATE_TIMEOUT_SECONDS,
            )

    try:
        async with asyncio.timeout(_FORK_CREATE_TIMEOUT_SECONDS):
            resp = await _send_fork_create(reservation_id, post)
    except TimeoutError as exc:
        raise unreachable("cabling", exc) from exc
    if resp.status_code in (409, 422):
        # Generalized by issue #721 to any 409; scoped to exactly {409, 422} by
        # the S2 review fix (round 2 on 2ade362c): cabling's fork-create route
        # is now a pure snapshot (ADR 0014 phase 1 removed its L3 gate
        # entirely), so the only refusals it can still raise for a genuinely
        # bad canvas are the endpoint-membership 409, the port-claim 409, or a
        # request-shape 422; all three are cabling's answer about this canvas as
        # things stand, not a transient failure, so none is retried within this
        # call. The membership 409 and the 422 do not resolve themselves; the port
        # claim does once the other booking lets the port go, so the sweep alone
        # asks again for it, once a tick (RES-FORK-2). A 403
        # (rotated/misconfigured internal token) or 404 (mid-deploy route gap) is
        # a caller/environment problem that CAN resolve itself, so it falls
        # through to the plain RuntimeError branch below instead: retried, then
        # healed by the sweep backstop, never permanently disabling fork creation
        # for the process lifetime.
        raise _fork_create_refused(resp)
    if resp.status_code >= 400:
        raise answered("Cabling fork-create", resp.status_code)
    # Issue #1577: a 2xx whose body is not an object with an integer
    # version_number raises UpstreamBodyUnusable, which is not retryable here.
    body = read_json_body(resp, expect=dict)
    version_number = body.get("version_number")
    if not _is_json_integer(version_number):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return version_number


def _log_fork_create_refused(
    reservation_id: uuid.UUID,
    topology_id: uuid.UUID | None,
    exc: ForkMembershipRefused,
    recorded: str,
) -> None:
    """Log a refused fork create with `action` `reservation_fork_membership_refused`:
    the status, the reason, whether the sweep asks again, and the UUID device ids,
    never cabling's detail. WARNING when the stored record changed or could not be
    written, INFO when it was already stored (a repeat) or the row is no longer
    ACTIVE (RES-FORK-21)."""
    level = (
        logging.WARNING if recorded in (_REFUSAL_WRITTEN, _REFUSAL_RECORD_FAILED) else logging.INFO
    )
    logger.log(
        level,
        "Fork creation refused for reservation %s (cabling %s, %s, %s): device_ids=%s",
        reservation_id,
        exc.status_code,
        exc.reason,
        "final" if exc.final else "asked again each tick",
        exc.device_ids,
        extra={
            "action": "reservation_fork_membership_refused",
            "reservation_id": str(reservation_id),
            "topology_id": str(topology_id) if topology_id is not None else None,
            "device_ids": exc.device_ids,
            "status_code": exc.status_code,
            "reason": exc.reason,
            "final": exc.final,
            "recorded": recorded,
        },
    )


async def _create_reservation_fork_best_effort(
    reservation_id: uuid.UUID,
    topology_id: uuid.UUID | None,
    created_by: str | None = None,
    *,
    holds_instances: bool = False,
    attempts: int = 3,
    deadline_seconds: float | None = None,
) -> bool:
    """Create the fork with bounded retry, then stage the initial wiring reconcile.

    A reservation with no topology gets its fork here only when it holds instances, which
    the fork draws (`holds_instances`, RES-FORK-1). Any other waits for its first read
    (Decision 3 Case A) rather than getting an empty one.

    `attempts` is how many times the create is tried (3 at activation, with 0.5 s
    and then 1 s between tries); `deadline_seconds`, when set, bounds each try's
    whole cabling call, and a try past it is cancelled and is a failed try like a
    transport error (`Failed to contact cabling service: TimeoutError`). The sweep's
    missing-fork backstop passes one attempt and a deadline (RES-FORK-14).

    Fork creation is best-effort at activation (issue #25): it must never raise
    out of create_reservation and strand a provisioned reservation. Exhausted
    retries are logged as structured errors and swallowed, leaving the
    reservation ACTIVE with fork_id null. The reservation is still usable on
    the bench; the fork is created lazily on first edit.

    Returns True unless the create itself exhausted its retries (the genuine
    failure case) or answered a 2xx it cannot read, so a caller that wants to
    notice repeated failure, like the expiration sweep's fork backstop, can (issue
    #448 item 1). A null topology_id
    (Decision 3 Case A) is a deliberate skip, not a failure, and still returns
    True; only two branches return False: the retry-exhausted except branch, and a
    2xx whose answer cannot be read (UpstreamBodyUnusable, issue #1577). The best-effort
    wiring_changed staging that follows a successful create is itself independently
    best-effort and does not affect this return value.

    D3 of the 2026-09-04 fork endpoint-membership fix, generalized to ANY 409 by
    issue #721: a cabling 409 or 422 (ForkMembershipRefused) is caught separately,
    BEFORE the generic except, and not retried within this call, whichever refusal
    it was. It creates no fork and leaves the reservation ACTIVE unwired, exactly
    like the existing "fork creation failed" posture, and its record is stored on
    the reservation (``_record_wiring_refusal``, RES-FORK-21) so the owner can see
    why. It is logged with the status, the reason, and the UUID device ids, never
    cabling's detail: at WARNING when the stored record changed (the first refusal,
    or a different one) or could not be written, at INFO when cabling repeated what
    is already stored, so the sweep asking every tick does not warn every tick. A
    final refusal (anything but a port claim) marks the reservation in the
    process-local ``_fork_membership_refused`` set so the expiration sweep's backstop
    (``_backstop_missing_forks``) stops re-attempting it; a port claim is not
    marked, so the backstop asks cabling again every tick until the other booking
    lets the port go (RES-FORK-2). Returns True either way (not the retry-exhausted
    False): a refusal is cabling's answer, not a failure, so it never spends the
    give-up counter; the marker is what stops the backstop, not this return value.

    A successful create clears the stored record (an ACTIVE reservation with a fork
    has no refusal to show), and a refusal it clears tells the owner once
    (``reservation.wiring_unblocked``, RES-FORK-25).

    ADR 0009 phase 7 unifies initial provisioning through the fork: instead of the
    execution service driving legacy device-set resolvers off reservation.created,
    activation stages a reservation.wiring_changed for the fork's initial version so
    the consumer's ordered layered reconcile provisions the initial wiring. The heal
    (delta-less) form is used: released/built are None, which routes the consumer to a
    full reconcile against cabling's intended set, and for a fresh fork that intended
    set IS the initial wiring. A delta form is unnecessary here (there is no prior
    applied state to diff against) and the heal form is exactly what the sweep already
    stages, so the two initial-provision paths converge on one code path.

    Failure interplay (pinned by unit test): the wiring_changed is staged ONLY after a
    successful fork create, so the ordering is create-fork then stage-wiring. If fork
    creation fails here, no wiring_changed is staged and the fork_wiring_ledger is not
    advanced. The backstop is the expiration sweep (_backstop_missing_forks): it
    fork-creates for any ACTIVE topology-carrying reservation cabling has no fork for,
    through this same helper, so the staging follows; the owner's first GET/edit
    (_lazy_create_reservation_fork) plus the sweep's wiring heal (_heal_wiring_staging,
    which sees cabling's latest_fork_version exceed the un-advanced ledger) cover the
    same gap sooner if the user gets there first. A fork-create failure therefore
    delays initial provisioning at most one sweep interval, and never drops it.

    The wiring_changed staging is itself best-effort and its own atomic commit (the
    stage_wiring_changed outbox+ledger invariant, mirroring the fork-save path); a
    staging failure leaves the ledger un-advanced so the same sweep heal covers it.
    The staging is ledger-guarded: a version already staged (a racing sweep backstop,
    or an idempotent re-create of a fork that already has saves) stages nothing, so
    the consumer never sees a duplicate beyond a true photo-finish race, which its
    stale-version no-op absorbs.
    """
    if topology_id is None and not holds_instances:
        return True

    async def _one_try() -> int | None:
        create = _create_reservation_fork(reservation_id, topology_id, created_by)
        if deadline_seconds is None:
            return await create
        try:
            async with asyncio.timeout(deadline_seconds):
                return await create
        except TimeoutError as exc:
            raise unreachable("cabling", exc) from exc

    try:
        fork_version = await retry_with_backoff(
            _one_try,
            attempts=attempts,
            initial_delay=0.5,
            factor=2.0,
            max_delay=5.0,
            # Excludes ForkMembershipRefused deliberately (D3): it is not a
            # RuntimeError or an httpx transport/status error, so it is never caught
            # here and propagates on the first attempt with no retry, straight to
            # the dedicated except clause below.
            retryable=(RuntimeError, httpx.HTTPError),
        )
    except UpstreamBodyUnusable as exc:
        # Issue #1577: cabling answered 2xx, so the fork likely exists, but its
        # answer could not be read, so there is no version to stage. Counted as a
        # failed create; once the active-fork listing shows the fork, the sweep's
        # wiring heal (RES-FORK-13) stages it and the backstop leaves it alone.
        _log_unusable_answer(
            "reservation_fork_create_answer_unusable",
            exc,
            reservation_id=str(reservation_id),
            topology_id=str(topology_id),
        )
        return False
    except ForkMembershipRefused as exc:
        recorded = await _record_wiring_refusal(reservation_id, exc.refusal)
        _log_fork_create_refused(reservation_id, topology_id, exc, recorded)
        if exc.final:
            _fork_membership_refused.add(reservation_id)
        return True
    except Exception as exc:
        logger.error(
            "Fork creation failed for reservation %s; leaving fork_id null",
            reservation_id,
            extra={
                "action": "reservation_fork_create_failed",
                "reservation_id": str(reservation_id),
                "topology_id": str(topology_id),
            },
            exc_info=traceback_for(exc),
        )
        return False

    if fork_version is None:
        return True

    # The fork exists, so the reservation has no refusal to show (RES-FORK-21).
    await _record_wiring_refusal(reservation_id, None)

    # Stage the initial reservation.wiring_changed (delta-less heal) for the fresh
    # fork so execution provisions the initial wiring off the fork (ADR 0009 phase 7).
    # Its own atomic outbox+ledger commit; best-effort, the sweep heal is the backstop.
    # Ledger-guarded: skip when this version (or a later one) was already staged, so
    # the sweep backstop re-running this helper against an existing fork is a no-op.
    try:
        async with AsyncSessionLocal() as db:
            ledger = await db.get(ForkWiringLedger, reservation_id)
            if ledger is not None and ledger.last_staged_fork_version >= fork_version:
                return True
            # Test-only fault-injection seam (issue #573): with HERD_FAULT_INJECTION
            # set and this reservation's purpose carrying the sentinel, raise before
            # staging so the except branch below runs exactly as a real staging
            # failure would, leaving the reservation ACTIVE with the ledger
            # un-advanced for the sweep's delta-less heal to cover.
            if _fault_injection_enabled():
                reservation = await db.get(Reservation, reservation_id)
                if reservation is not None and _FAULT_STAGE_WIRING_SENTINEL in (
                    reservation.purpose or ""
                ):
                    raise RuntimeError(
                        "fault injection: simulated initial wiring_changed staging failure"
                    )
            await stage_wiring_changed(
                db,
                reservation_id,
                fork_version,
                released=None,
                built=None,
            )
    except Exception:
        logger.error(
            "Initial wiring_changed staging failed for reservation %s; sweep heal will cover it",
            reservation_id,
            extra={
                "action": "reservation_initial_wiring_stage_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=True,
        )

    return True


# Outcomes of one prune call (issue #459/#462). CONVERGED means the marker may clear
# for the pruned ids: the release landed (and staged, or the sweep heal covers the
# staging gap), there was nothing to release, or the fork is ARCHIVED (terminal
# teardown owns the release). NO_FORK means cabling answered that it has no fork
# (`_says_no_fork`); whether that converges depends on whether a fork can still appear
# (see the best-effort wrapper).
_PRUNE_OUTCOME_CONVERGED = "converged"
_PRUNE_OUTCOME_NO_FORK = "no_fork"


def _prune_outcome_without_a_fork_to_prune(
    reservation_id: uuid.UUID, resp: httpx.Response
) -> str | None:
    """The outcome of a prune cabling answered with "no fork" or "archived", else None."""
    if _says_no_fork(resp):
        return _PRUNE_OUTCOME_NO_FORK
    if resp.status_code == 409:
        logger.info(
            "Fork prune for reservation %s found the fork ARCHIVED; teardown owns the release",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_archived",
                "reservation_id": str(reservation_id),
            },
        )
        return _PRUNE_OUTCOME_CONVERGED
    return None


# How long an edit of an ACTIVE reservation's devices waits for cabling to take the number
# of the new set (RES-FORK-27). Short, because the edit holds the device locks and its
# reservation's row lock meanwhile.
_TELL_DEVICE_SET_TIMEOUT_SECONDS = 5.0


async def _tell_device_set(reservation: Reservation) -> None:
    """Tell cabling the number of the device set this edit is about to commit (RES-FORK-27).

    The last step before the commit, under the row lock: from cabling's answer on, no call
    made for an earlier set changes the fork, and none can be made for this one until the
    commit. When cabling was told a higher number already, by an edit that never committed,
    this edit takes the next one after it. Raises UpstreamUnavailable (the edit's 503)
    unless cabling takes the number within `_TELL_DEVICE_SET_TIMEOUT_SECONDS`, all told.
    """
    try:
        async with asyncio.timeout(_TELL_DEVICE_SET_TIMEOUT_SECONDS):
            for _ in range(DEVICE_SET_TRIES):
                resp = await _cabling_fork_call(
                    "PUT",
                    f"/internal/forks/{reservation.id}/device-set",
                    json_body={"device_set_number": reservation.device_set_number},
                )
                told = told_number(resp)
                if told is None:
                    break
                reservation.device_set_number = told + 1
    except TimeoutError as exc:
        raise unreachable("cabling", exc) from exc
    if resp.status_code != 204:
        raise answered("Cabling device set", resp.status_code)


async def _devices_marked_for_a_prune(reservation_id: uuid.UUID) -> set[uuid.UUID]:
    async with AsyncSessionLocal() as db:
        return _marked_device_ids(
            await db.scalar(
                select(Reservation.pending_fork_prune_device_ids).where(
                    Reservation.id == reservation_id
                )
            )
        )


def _log_devices_spared(reservation_id: uuid.UUID, spared: list[uuid.UUID]) -> None:
    if not spared:
        return
    logger.info(
        "Fork prune for reservation %s leaves out %d devices the reservation holds",
        reservation_id,
        len(spared),
        extra={
            "action": "reservation_fork_prune_spared_booked",
            "reservation_id": str(reservation_id),
            "device_ids": [str(d) for d in spared],
        },
    )


async def _prune_removed_devices_from_fork(
    reservation_id: uuid.UUID,
) -> tuple[str, list[uuid.UUID], int]:
    """Release removed devices' wiring via cabling's intended-set prune (Decision 6).

    An attempt is at every device the marker names, whatever its caller removed or read,
    less those the reservation holds. A held device is never pruned (RES-FORK-27, issue
    #2379), however late the prune is carried out: it carries the number of the set it was
    judged against (`for_device_set`), and an edit that adds a device told cabling a higher
    one before it committed (`_tell_device_set`).

    The REMOVE half of the ADR 0009 phase 7 device-set semantics, redesigned for
    issue #459: one call to cabling's POST /internal/forks/{id}/prune-devices, which
    releases the removed devices' rows from fork_connections (the fork's saved
    INTENDED set) and never treats the draft canvas as wiring intent, so an unsaved
    draft edit is neither built nor released by a device removal. Cabling scrubs the
    removed devices from the stored draft (all other draft content survives), bumps
    the fork version with a snapshot of the pruned SAVED canvas, and returns the
    released delta, which is staged via stage_wiring_changed (atomic outbox+ledger)
    so the release rides the normal reconcile apply with release-direction
    retryable rows. A prune may append a version and release nothing (TOPO-FVER-4); it is
    staged all the same. A pure release builds nothing and checks no port claims, so a
    concurrent draft can no longer 409 the release (issue #462's no-outage trigger).

    Returns the outcome, the ids it settles (every one the marker named: pruned, held, or
    with no fork to prune them from), and the number of the device set they were judged
    against. The outcome is _PRUNE_OUTCOME_CONVERGED or _PRUNE_OUTCOME_NO_FORK
    (cabling's own "no fork", `_says_no_fork`: PENDING, or Case A before lazy-create, or a
    failed activation-time fork create). With nothing to prune, cabling is asked nothing.
    A 409 is ARCHIVED-only for this endpoint, once `for_device_set` has dealt with a refused
    number, and converges: the reservation ended and the terminal teardown releases from
    execution's ledgers. Raises on a transport failure and on every other error answer,
    another 404 included, so the callers' retry loops can see it: such an answer says
    nothing about the fork. Idempotent: a replay releases nothing, reports changed false,
    and stages nothing.
    """
    marked: set[uuid.UUID] = set()

    async def send(devices: DeviceSet) -> httpx.Response | None:
        nonlocal marked
        marked = await _devices_marked_for_a_prune(reservation_id)
        due = marked - set(devices.device_ids)
        if not due:
            return None
        return await _cabling_fork_call(
            "POST",
            f"/internal/forks/{reservation_id}/prune-devices",
            json_body={
                "device_ids": sorted(str(d) for d in due),
                "device_set_number": devices.number,
            },
        )

    resp, devices = await for_device_set(reservation_id, send)
    _log_devices_spared(reservation_id, sorted(marked & set(devices.device_ids)))
    settled = sorted(marked)
    if resp is None:
        return _PRUNE_OUTCOME_CONVERGED, settled, devices.number
    outcome = _prune_outcome_without_a_fork_to_prune(reservation_id, resp)
    if outcome is not None:
        return outcome, settled, devices.number
    if resp.status_code >= 400:
        raise answered("Cabling fork prune", resp.status_code)
    # Issue #1577: a 2xx whose body is not the declared shape raises
    # UpstreamBodyUnusable; the marker is kept and the wrapper logs it.
    data = read_json_body(resp, expect=dict)
    changed = data.get("changed")
    if not isinstance(changed, bool):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    if not changed:
        return _PRUNE_OUTCOME_CONVERGED, settled, devices.number
    if not _is_json_integer(data.get("version_number")) or not _optional_list_of(
        data.get("released"), dict
    ):
        raise UpstreamBodyUnusable(WRONG_FIELD)

    # Stage the released delta exactly as the user save handler does; its own atomic
    # outbox+ledger commit. A staging failure leaves cabling's committed version
    # ahead of the ledger, so the sweep's delta-less heal fires; the prune itself
    # converged, so the marker may still clear.
    try:
        async with AsyncSessionLocal() as db:
            await stage_wiring_changed(
                db,
                reservation_id,
                int(data["version_number"]),
                released=data.get("released") or [],
                built=[],
            )
    except Exception:
        logger.error(
            "Fork prune staging failed for reservation %s; the sweep's delta-less heal covers it",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_stage_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=True,
        )
    return _PRUNE_OUTCOME_CONVERGED, settled, devices.number


async def _clear_pending_fork_prune(
    reservation_id: uuid.UUID,
    pruned_device_ids: list,
    device_set_number: int | None = None,
) -> None:
    """Remove converged ids from the pending-prune marker (issue #462).

    Set-difference under a row lock, not a blind null-out: a concurrent device-set
    PATCH may have unioned NEW removed ids into the marker while this prune ran, and
    those must survive for the sweep to retry. Clearing is best-effort: a failure
    here leaves the marker set, and the sweep's next prune replay is an idempotent
    no-op that reaches this clear again.

    `device_set_number` is that of the set the ids were judged against. Nothing is cleared
    when the reservation's is another one by now (RES-FORK-27): a device settled here may
    have been added and removed again since, and is owed a new prune. The next attempt
    settles what is left. The sweep's two clears that follow no attempt give none: the
    marker of a reservation that has ended, and entries that name no device.

    Entries are matched by identity, never spelling (issue #1554): a stored entry is
    removed when its text parses to one of the pruned UUIDs, whatever its case,
    braces, `urn:uuid:` prefix, or dashes. An entry that does not parse (the
    reconciler's bad-entry clear, or a terminal row's whole marker) is matched by its
    text, as before. A stored marker that is not a non-empty list is left for the
    reconciler's heal.
    """
    pruned_ids: set[uuid.UUID] = set()
    pruned_unparsed: set[str] = set()
    for entry in pruned_device_ids:
        parsed = _parse_prune_marker_entry(entry)
        if parsed is None:
            pruned_unparsed.add(str(entry))
        else:
            pruned_ids.add(parsed)

    def _is_cleared(stored: object) -> bool:
        parsed = _parse_prune_marker_entry(stored)
        if parsed is None:
            return str(stored) in pruned_unparsed
        return parsed in pruned_ids

    try:
        async with AsyncSessionLocal() as db:
            res = (
                (
                    await db.execute(
                        select(Reservation)
                        .where(Reservation.id == reservation_id)
                        .with_for_update()
                    )
                )
                .scalars()
                .first()
            )
            if res is None or not _prune_marker_actionable(res.pending_fork_prune_device_ids):
                return
            if device_set_number is not None and res.device_set_number != device_set_number:
                return
            remaining = [d for d in res.pending_fork_prune_device_ids if not _is_cleared(d)]
            res.pending_fork_prune_device_ids = remaining or None
            await db.commit()
    except Exception:
        logger.error(
            "Clearing the pending fork-prune marker failed for reservation %s",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_marker_clear_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=True,
        )


def _prune_marker_actionable(marker: object) -> bool:
    """Whether a pending fork-prune marker holds something to prune: a non-empty list.

    The ONE predicate for "this marker is pending" beside the column's SQL NULL. Every
    other stored value (the JSON "null" a writer older than issue #1522 stored, an
    empty list, any non-list shape) holds nothing to retry and is healed to SQL NULL by
    `_heal_non_actionable_prune_marker`.
    """
    return isinstance(marker, list) and len(marker) > 0


def _parse_prune_marker_entry(entry: object) -> uuid.UUID | None:
    """The ONE parse of a pending fork-prune marker entry: its text as a UUID, or None.

    Shared by the reconciler (which prunes the parsed ids and clears the entries that
    do not parse), the clear (which matches by parsed id, issue #1554), and the
    device-set PATCH union (which keeps only parsed ids, in canonical form). Two
    spellings of one id parse to one value.
    """
    try:
        return uuid.UUID(str(entry))
    except (ValueError, TypeError):
        return None


def _marked_device_ids(stored: object) -> set[uuid.UUID]:
    """The device ids a stored pending fork-prune marker names."""
    if not _prune_marker_actionable(stored):
        return set()
    return {parsed for e in stored if (parsed := _parse_prune_marker_entry(e)) is not None}


def _union_prune_marker(
    stored: object, removed_ids: list[uuid.UUID], held_ids: set[uuid.UUID]
) -> tuple[list[str], str | None, int | None]:
    """The marker a device-set PATCH stores: the stored ids plus the removed ones, less
    every device the reservation holds after the edit (`held_ids`, RES-FORK-27).

    Returns (marker, discarded_type, discarded_entries). The stored value counts only
    when `_prune_marker_actionable` says it is a non-empty list, and then only its
    entries that parse as UUIDs, written back in canonical form, so two spellings of
    one id become one entry (issue #1554). Any other stored value is treated as empty.
    `discarded_type` names the stored value's type when something corrupt was
    discarded (a non-list value, or list entries that do not parse); it is None for a
    marker that was absent (SQL NULL or a JSON null) or an empty list.
    `discarded_entries` counts the list entries that did not parse; it is None when
    the whole stored value was discarded (not a list) or nothing was.
    """
    kept: set[uuid.UUID] = set(removed_ids)
    discarded_type: str | None = None
    discarded_entries: int | None = None
    if _prune_marker_actionable(stored):
        unparsed = 0
        for entry in stored:
            parsed = _parse_prune_marker_entry(entry)
            if parsed is None:
                unparsed += 1
            else:
                kept.add(parsed)
        if unparsed:
            discarded_type = type(stored).__name__
            discarded_entries = unparsed
    elif stored is not None and stored != []:
        discarded_type = type(stored).__name__
    return sorted(str(d) for d in kept - held_ids), discarded_type, discarded_entries


async def _heal_non_actionable_prune_marker(reservation_id: uuid.UUID) -> bool:
    """Store SQL NULL for a marker that holds nothing actionable (issue #1522).

    The pending-prune reconciler selects `IS NOT NULL` markers, so a JSON "null", an
    empty list, or a corrupt non-list value stays in its oldest-first batch forever
    unless something writes SQL NULL. Current writers never store those forms and
    migration 0018 repaired the stored ones once; this repairs any the reconciler
    still selects (a process on the previous code, an image rollback, a hand edit).

    Under the row lock the marker is read again, and nulled only if it is still not
    actionable: a device-set PATCH may have unioned real ids into it since the
    reconciler's SELECT, and those must survive. The write is a Core UPDATE of
    `sql.null()` guarded by `IS NOT NULL`, never an attribute assignment: a JSON
    "null" loads as None, so assigning None is no change and the ORM would emit no
    UPDATE at all. Returns True when it nulled the marker. Best-effort like the clear:
    a failure is logged and the next tick retries.
    """
    col = Reservation.pending_fork_prune_device_ids
    try:
        async with AsyncSessionLocal() as db:
            current = (
                await db.execute(
                    select(col).where(Reservation.id == reservation_id).with_for_update()
                )
            ).first()
            if current is None or _prune_marker_actionable(current[0]):
                return False
            result = await db.execute(
                update(Reservation)
                .where(Reservation.id == reservation_id, col.is_not(None))
                .values(pending_fork_prune_device_ids=null())
            )
            await db.commit()
            return result.rowcount == 1
    except Exception:
        logger.error(
            "Healing the pending fork-prune marker failed for reservation %s",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_marker_heal_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=True,
        )
        return False


async def _stamp_pending_prune_attempt(reservation_id: uuid.UUID, attempted_at: datetime) -> bool:
    """Record that the pending-prune reconciler took this row in a batch (issue #1528).

    The reconciler orders its batch by `pending_fork_prune_attempted_at`, never-stamped
    rows first, and calls this on each row it selects BEFORE it handles the row, so a
    row whose prune keeps failing, raises, or never returns goes to the back of the
    queue whatever happens next: stamped after the attempt, a row whose attempt raised
    out of the tick or crashed the process would stay at the head and starve the rest
    again.

    A Core UPDATE keyed by id that sets the stamp and nothing else. `updated_at` is
    assigned to itself only to suppress the model's `onupdate`: the stamp must not move
    it (updated_at is the last change a user could see, which option 2 of the issue
    would have broken). Neither the status nor the marker is read or written, so a
    concurrent status compare-and-swap or device-set PATCH is never overwritten or
    undone: on Postgres the UPDATE waits for that writer's row lock and then applies to
    the row version it committed, and `updated_at = updated_at` keeps the value that
    writer stored. Its own transaction commits before the prune's HTTP call, so no lock
    is held across it. Best-effort like the clear and the heal: a failure is logged and
    the reconciler goes on with the row. Returns True when it wrote one row.
    """
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                update(Reservation)
                .where(Reservation.id == reservation_id)
                .values(
                    pending_fork_prune_attempted_at=attempted_at,
                    updated_at=Reservation.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            return result.rowcount == 1
    except Exception:
        logger.error(
            "Stamping the pending fork-prune attempt failed for reservation %s",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_attempt_stamp_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=True,
        )
        return False


async def _fork_may_still_appear(reservation_id: uuid.UUID) -> bool:
    """Whether cabling's "no fork" is temporary for this reservation.

    An ACTIVE reservation WITH a parent topology can still grow a fork without user
    action: the sweep's missing-fork backstop (or a lazy-create) will build it from
    the parent canvas, removed devices included, so the pending prune must survive to
    scrub them once it exists. Without a topology only an empty lazy-created fork can
    ever appear (ADR 0001 Case A), which holds nothing for a removed device, so the
    answer is final and the marker may clear. Fails closed (True) on a DB error: keeping
    the marker one tick longer is idempotent, dropping it wrongly is issue #462.
    """
    try:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(Reservation.status, Reservation.topology_id).where(
                        Reservation.id == reservation_id
                    )
                )
            ).first()
    except Exception:
        return True
    return (
        row is not None and row.status == ReservationStatus.ACTIVE and row.topology_id is not None
    )


async def _prune_removed_devices_from_fork_best_effort(
    reservation_id: uuid.UUID,
    removed_device_ids: list[uuid.UUID],
    *,
    attempts: int = 3,
) -> None:
    """Prune with bounded retry; durable convergence is the marker's job (issue #462).

    The device-set PATCH writes the removed ids into
    pending_fork_prune_device_ids in the SAME transaction as the committed edit, so
    a prune that fails or crashes here is durably visible. This call is the fast
    path: on a converged outcome it clears the ids it settled from the marker; on exhausted
    retries the marker stays and the expiration sweep's pending-prune reconciler
    retries every tick until cabling converges or the reservation goes terminal
    (where ledger teardown owns the release and the sweep drops the marker). "No fork"
    keeps the marker only while a fork can still appear for this reservation (the
    missing-fork backstop builds it from the parent canvas, removed devices
    included); otherwise that is final and the ids clear.

    The committed edit is never unwound by a cabling outage, mirroring
    _create_reservation_fork_best_effort.
    """
    if not removed_device_ids:
        return
    if not settings.internal_api_token:
        return
    try:
        outcome, settled, number = await retry_with_backoff(
            lambda: _prune_removed_devices_from_fork(reservation_id),
            attempts=attempts,
            initial_delay=0.5,
            factor=2.0,
            max_delay=5.0,
        )
    except UpstreamBodyUnusable as exc:
        # Issue #1577: cabling answered 2xx with a body that could not be read.
        # The marker stays, so the sweep retries it like any other failed prune.
        _log_unusable_answer(
            "reservation_fork_prune_answer_unusable",
            exc,
            reservation_id=str(reservation_id),
        )
        return
    except Exception as exc:
        logger.error(
            "Fork prune failed for reservation %s; removed-device wiring not yet released, "
            "the pending-prune marker keeps the sweep retrying it",
            reservation_id,
            extra={
                "action": "reservation_fork_prune_failed",
                "reservation_id": str(reservation_id),
                "removed_device_ids": [str(d) for d in removed_device_ids],
            },
            exc_info=traceback_for(exc),
        )
        return
    if outcome == _PRUNE_OUTCOME_NO_FORK and await _fork_may_still_appear(reservation_id):
        return
    if settled:
        await _clear_pending_fork_prune(reservation_id, settled, number)


# The fixed 503 details of a fork or wiring call made without an internal token.
_CABLING_FORKS_NO_TOKEN = "internal_api_token not configured; cannot reach cabling forks"
_EXECUTION_NO_TOKEN = "internal_api_token not configured; cannot reach execution"


async def _cabling_fork_call(
    method: str,
    path: str,
    json_body: dict | None = None,
    *,
    timeout: float = 10.0,
    on_behalf_of: str | None = None,
) -> httpx.Response:
    """Issue one X-Internal-Token call to a cabling fork endpoint (issue #25 P3a).

    The single transport used by every reservations-side fork interaction: the
    user-facing GET/PUT/save forwarders, the lazy-create on GET-miss, the teardown
    archive, and the reconciler's active-fork listing. Raises RuntimeError on a
    transport failure (the router/caller maps that to 503, the issue #131
    upstream-unreachable convention); a returned Response carries cabling's own
    status and body so a 4xx (409 port conflict, ARCHIVED refusal, 404) can be
    relayed to the user verbatim.

    Authenticated service-to-service, exactly like _create_reservation_fork: the
    booking owner does not necessarily own the parent topology, so a JWT-forward
    would 403 against cabling's fork routes.

    `timeout` defaults to 10s, plenty for GET and archive, neither of which fans out to
    inventory. The user's canvas writes (draft, save, restore) pass one that outlasts the
    `apply_by` they carry (the router's `_cabling_canvas_write`). The fork validation of a
    device-set PATCH passes `_VALIDATE_TOPOLOGY_TIMEOUT_SECONDS`, the parent check's own.

    `on_behalf_of` (issue #1008) is the acting user's ``Bearer <token>``, sent beside
    the internal token on the user-facing fork READ only, so cabling redacts hops on
    devices outside that user's visibility. Every other caller leaves it unset and
    gets the unredacted service view.
    """
    if not settings.internal_api_token:
        raise UpstreamUnavailable(_CABLING_FORKS_NO_TOKEN)
    try:
        return await call_service(
            settings.cabling_service_url,
            method,
            path,
            json_body=json_body,
            timeout=timeout,
            auth=InternalTokenAuth(
                token=settings.internal_api_token,
                missing_token_message=_CABLING_FORKS_NO_TOKEN,
                on_behalf_of=on_behalf_of,
            ),
        )
    except httpx.HTTPError as exc:
        raise unreachable("cabling", exc) from exc


async def _execution_wiring_call(
    method: str,
    path: str,
    json_body: dict | None = None,
) -> httpx.Response:
    """Issue one X-Internal-Token call to an execution wiring endpoint (ADR 0007 P3b).

    The transport for the reservations-side wiring-status and manual-retry proxies
    (issue #345 phase 4). Mirrors _cabling_fork_call exactly: authenticated
    service-to-service (the booking owner does not own execution's internal surface,
    so a JWT-forward would not authenticate), raises RuntimeError on a transport
    failure so the router maps it to 503 (the issue #131 upstream-unreachable
    convention), and returns execution's own Response so a 4xx/409 (frozen refusal) or
    a structured 200 relays to the user verbatim.
    """
    if not settings.internal_api_token:
        raise UpstreamUnavailable(_EXECUTION_NO_TOKEN)
    try:
        return await call_service(
            settings.execution_service_url,
            method,
            path,
            json_body=json_body,
            timeout=30.0,
            auth=InternalTokenAuth(
                token=settings.internal_api_token,
                missing_token_message=_EXECUTION_NO_TOKEN,
            ),
        )
    except httpx.HTTPError as exc:
        raise unreachable("execution", exc) from exc


async def _lazy_create_reservation_fork(
    reservation_id: uuid.UUID,
    topology_id: uuid.UUID | None,
    created_by: str,
) -> None:
    """Create the fork on a GET-miss for an ACTIVE reservation (ADR 0006 Decision 2), or
    have the instances drawn in the one there is (RES-FORK-29).

    Distinct from _create_reservation_fork_best_effort, which SKIPS a null parent
    topology at activation (Case A deferral). This lazy path DOES create a fork even
    with no parent topology: a read/edit of the bench is exactly ADR 0001 Decision 3
    Case A's "start wiring this reservation" trigger. Same idempotent
    POST /internal/forks; cabling builds a null-canvas fork when parent_topology_id
    is null. Raises RuntimeError on a transport failure or a cabling error (including
    a 409 endpoint-membership refusal, D5 of the 2026-09-04 fix: this path sends the
    reservation's device set (`for_device_set`), so cabling's check runs, but its own
    error mapping stays the existing generic one) so the caller maps it to 503. Not
    best-effort: the user asked to see the fork, so a creation failure must surface,
    not silently yield a 404.

    A 409 or 422 is also stored on the reservation and logged exactly as at
    activation (RES-FORK-21), before the error is raised; the in-process final set
    is left alone, as before. A create cabling accepts clears the stored record, and
    a refusal it clears tells the owner once (RES-FORK-25). Both writes are
    best-effort and never change what the caller is answered.
    """

    async def post(devices: DeviceSet, instances: HeldInstances) -> httpx.Response:
        return await _cabling_fork_call(
            "POST",
            "/internal/forks",
            json_body=_fork_create_body(
                reservation_id, topology_id, created_by, devices, instances
            ),
        )

    resp = await _send_fork_create(reservation_id, post)
    if resp.status_code in (409, 422):
        refused = _fork_create_refused(resp)
        recorded = await _record_wiring_refusal(reservation_id, refused.refusal)
        _log_fork_create_refused(reservation_id, topology_id, refused, recorded)
    if resp.status_code >= 400:
        raise answered("Cabling fork-create", resp.status_code)
    await _record_wiring_refusal(reservation_id, None)


async def _archive_reservation_fork(reservation_id: uuid.UUID) -> None:
    """Freeze a reservation's fork as its as-built record (ADR 0006 Decision 5).

    POSTs cabling's idempotent archive: 200 on an already-ARCHIVED fork, 204 on a
    reservation that never had a fork, so a retried call is safe. Raises RuntimeError
    on a transport failure or a cabling error status so the best-effort wrapper's
    retry loop can see it.
    """
    resp = await _cabling_fork_call("POST", f"/internal/forks/{reservation_id}/archive")
    if resp.status_code >= 400:
        raise answered("Cabling fork-archive", resp.status_code)


async def _archive_reservation_fork_best_effort(reservation_id: uuid.UUID) -> None:
    """Archive the fork with bounded retry and log-and-continue (ADR 0006 Decision 5).

    Mirrors _create_reservation_fork_best_effort's fail-open posture: an archive
    failure must NEVER strand a teardown. Called AFTER the status-transition
    transaction commits, from every teardown path (release, cancel, auto-complete,
    the provision-result FAILED branch, and the timeout-backstop FAILED transition).
    A FAILED reservation still archives: the fork records intended wiring even when
    provisioning failed. Exhausted retries are structured-logged and swallowed; the
    standing reconciler picks up any fork left ACTIVE.
    """
    if not settings.internal_api_token:
        return
    try:
        await retry_with_backoff(
            lambda: _archive_reservation_fork(reservation_id),
            attempts=3,
            initial_delay=0.5,
            factor=2.0,
            max_delay=5.0,
        )
    except Exception as exc:
        logger.error(
            "Fork archive failed for reservation %s; as-built record not frozen",
            reservation_id,
            extra={
                "action": "reservation_fork_archive_failed",
                "reservation_id": str(reservation_id),
            },
            exc_info=traceback_for(exc),
        )


def _usable_active_fork_entry(entry: object) -> bool:
    """Whether one entry of cabling's active-fork listing is an object with a UUID
    string `reservation_id` and a JSON integer `latest_fork_version` (issue #1577)."""
    return (
        isinstance(entry, dict)
        and _is_uuid_text(entry.get("reservation_id"))
        and _is_json_integer(entry.get("latest_fork_version"))
    )


async def _fetch_active_forks() -> list[tuple[uuid.UUID, int]]:
    """Return (reservation_id, latest_fork_version) for every ACTIVE fork, paging fully.

    The single read the standing reconciler makes per tick (ADR 0006 Decision 5 for
    the archive step, ADR 0007 Decision 2 for the wiring-staging heal). Walks cabling's
    paginated GET /internal/forks until the whole ACTIVE set is drained, reading the
    additive `forks` array that pairs each reservation_id with its latest fork_version.
    One round-trip feeds both concerns: archive terminal-status forks, and heal an
    ACTIVE fork whose latest version outran its wiring ledger. Raises on a transport or
    error status; the caller treats a fetch failure as non-fatal to the rest of the
    sweep.

    Stops on a short page (fewer rows than requested) as well as on reading
    `total` distinct forks (issue #710): a short page is definitive proof no more rows exist,
    cheaper than one extra round-trip to confirm it via `total`, and does not
    depend on `total` staying consistent across pages for a set that a concurrent
    save or archive can mutate mid-walk. A `total` that is present but is not a
    non-negative JSON integer (`is_page_total`) is an unusable answer (issue #1977):
    a negative one would otherwise end the walk after the first full page. An
    absent `total` leaves only a short page to end the walk (it used to stand in as
    the count read so far, which ended the walk after the first full page too).

    A page whose `forks` is missing or is not a list is an unusable answer as well
    (`wrong_field`, issue #2021), never an empty page: cabling's response model always
    sends the key, and an absent one read as empty would end the walk with the forks of
    the later pages missing. An honest empty page (`"forks": []`) ends the walk.

    The walk asks for at most `LIST_WALK_MAX_PAGES` pages (`list_walk_pages`, issue
    #1991). When the last of them is full and does not reach a `total`, it raises
    the unusable-answer type with `list_unended`: a listing cut there and read as
    the whole ACTIVE set would hide the forks on the pages not read, so the tick's
    archive, heal, and missing-fork backstop are skipped (RES-FORK-15), never run
    against part of the set.

    A reservation id the walk has already read raises the unusable-answer type with
    `list_repeated` (issue #2021): a cabling that answers its first page again would
    otherwise reach `total` with the later forks never read. Cabling lists oldest first
    (`created_at`, then `id`), so a fork created during the walk lands after the rows
    read and repeats none. The one honest repeat left is a fork whose create began
    before, and committed after, creates already listed; it costs that tick's reconcile,
    which the next tick runs.
    """
    if not settings.internal_api_token:
        return []
    forks: list[tuple[uuid.UUID, int]] = []
    seen: set[uuid.UUID] = set()
    skip = 0
    limit = 200
    async with httpx.AsyncClient() as client:
        for _page in list_walk_pages():
            resp = await client.get(
                f"{settings.cabling_service_url}/internal/forks",
                params={"skip": skip, "limit": limit},
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
            resp.raise_for_status()
            # Issue #1577: an unusable body raises; the caller skips the tick's
            # fork reconcile (RES-FORK-15), as for any other failure here.
            # Every field is checked before it is converted, so a wrong one raises
            # the helper's fixed-text exception, never a conversion error that
            # quotes the value into the caller's exc_info log.
            body = read_json_body(resp, expect=dict)
            entries = body.get("forks")
            if not isinstance(entries, list) or not all(
                _usable_active_fork_entry(entry) for entry in entries
            ):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            page = [
                (uuid.UUID(entry["reservation_id"]), entry["latest_fork_version"])
                for entry in entries
            ]
            for reservation_id, _version in page:
                if reservation_id in seen:
                    raise UpstreamBodyUnusable(LIST_REPEATED)
                seen.add(reservation_id)
            forks.extend(page)
            has_total = "total" in body
            total = body.get("total")
            if has_total and not is_page_total(total):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            skip += limit
            if not page or len(page) < limit or (has_total and len(seen) >= total):
                break
        else:
            raise UpstreamBodyUnusable(LIST_UNENDED)
    return forks


WIRING_CHANGED_SUBJECT = "herd.reservations.wiring_changed"
WIRING_CHANGED_EVENT = "reservation.wiring_changed"


def _wiring_changed_payload(
    reservation_id: uuid.UUID,
    fork_version: int,
    released: list[dict] | None,
    built: list[dict] | None,
) -> dict:
    """Build the reservation.wiring_changed payload (ADR 0007 Decision 3).

    released/built are the per-wire dicts cabling returned from the save (each carrying
    device_a_id, port_a, device_b_id, port_b, layer, physical_connection_id, and the
    nullable edge_key, the key of the line the wire served), passed through verbatim as
    the record of what the save changed. A heal event (ADR 0007 Decision 2) carries them
    as None: nothing is known of the change it stands for. The consumer reads neither; it
    reconciles against the fork's intended set at every new version (issue #2283).
    enqueue_event stamps event_id.
    """
    return {
        "event": WIRING_CHANGED_EVENT,
        "reservation_id": str(reservation_id),
        "fork_version": fork_version,
        "released": released,
        "built": built,
    }


async def _upsert_wiring_ledger(
    db: AsyncSession, reservation_id: uuid.UUID, fork_version: int
) -> None:
    """Advance (or create) the fork_wiring_ledger row to fork_version. No commit."""
    row = await db.get(ForkWiringLedger, reservation_id)
    if row is None:
        db.add(
            ForkWiringLedger(
                reservation_id=reservation_id,
                last_staged_fork_version=fork_version,
            )
        )
    else:
        row.last_staged_fork_version = fork_version


async def stage_wiring_changed(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    fork_version: int,
    *,
    released: list[dict] | None,
    built: list[dict] | None,
) -> None:
    """Stage the wiring_changed event and advance the ledger in ONE commit (ADR 0007).

    The atomicity anchor (Decision 2): the outbox enqueue and the ledger upsert are one
    transaction and one commit, so the event exists if and only if the ledger advanced.
    A failure between the two writes commits neither. Used by both the save handler
    (released/built are the cabling delta arrays) and the sweeper heal (both None).
    """
    await enqueue_event(
        db,
        OutboxEvent,
        WIRING_CHANGED_SUBJECT,
        _wiring_changed_payload(reservation_id, fork_version, released, built),
    )
    await _upsert_wiring_ledger(db, reservation_id, fork_version)
    await db.commit()


# The statuses in which a reservation holds its window against an exclusive device
# (RES-CONFLICT-1): PENDING_PROVISION as well as ACTIVE, so a second create during the
# provisioning window is refused, and PENDING, so a future booking holds its window.
_WINDOW_HOLDING_STATUSES = (
    ReservationStatus.ACTIVE,
    ReservationStatus.PENDING,
    ReservationStatus.PENDING_PROVISION,
)


@dataclass(frozen=True)
class HoldingWindow:
    """One reservation's window on one device, its bounds aware UTC instants."""

    device_id: uuid.UUID
    reservation_id: uuid.UUID
    start_time: datetime
    end_time: datetime


@dataclass(frozen=True)
class HeldRun:
    """Holding windows of one device joined into one span: overlapping or back-to-back
    windows (half-open, so [a, b) and [b, c) join into [a, c)). `reservation_ids` are
    the holders in the order their windows start."""

    start_time: datetime
    end_time: datetime
    reservation_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True)
class DeviceHolds:
    """What holds one requested device over a window (issue #1939).

    `busy` is every run that meets the window, in time order, joined from the holding
    windows the span read returns (`_holding_windows`); it is empty for a non-exclusive
    device (RES-CONFLICT-3) and for a device the overlap read did not name. The device
    is free exactly when it is empty, and `free_at` is then None; otherwise it is the
    end of the last run, which may be after the window's end, and from it to the
    window's end no holding window exists.

    The span read reaches `read_until` (None when it is unbounded). When
    `free_at_is_lower_bound` is false, `free_at` is exact: the last run ends before
    `read_until`, so it ends there in truth, or the span has no end. When it is true,
    the last run reaches `read_until` and may or may not go on past what was read, so
    `free_at` is only a lower bound on when the device is free again.
    """

    device_id: uuid.UUID
    exclusive: bool
    busy: tuple[HeldRun, ...]
    read_until: datetime | None = None

    @property
    def free(self) -> bool:
        return not self.busy

    @property
    def free_at(self) -> datetime | None:
        return self.busy[-1].end_time if self.busy else None

    @property
    def free_at_is_lower_bound(self) -> bool:
        return bool(self.busy) and self.read_until is not None and self.free_at >= self.read_until


def held_runs(windows: Iterable[HoldingWindow], start: datetime, end: datetime) -> list[HeldRun]:
    """Join one device's holding windows into runs and keep those that meet
    [start, end), unclipped, in time order.

    A run meets the window when it overlaps it (run start before `end`, run end after
    `start`), which is exactly when one of its windows does, since a run is the union
    of its windows with no gap; so, given every holding window that overlaps the
    window, a device has a run here exactly when the conflict predicate names it.

    A sort, then one pass: each window either extends the current run in place (its
    end, and its id list appended to, never copied) or starts a new run, so a run of N
    windows costs the sort and then O(N).
    """
    runs: list[tuple[datetime, datetime, list[uuid.UUID]]] = []
    for w in sorted(windows, key=lambda w: (w.start_time, w.end_time, str(w.reservation_id))):
        if runs and w.start_time <= runs[-1][1]:
            run_start, run_end, ids = runs[-1]
            ids.append(w.reservation_id)
            if w.end_time > run_end:
                runs[-1] = (run_start, w.end_time, ids)
        else:
            runs.append((w.start_time, w.end_time, [w.reservation_id]))
    return [HeldRun(s, e, tuple(ids)) for s, e, ids in runs if s < end and e > start]


def holding_read_range(
    start_time: datetime, end_time: datetime
) -> tuple[datetime | None, datetime | None]:
    """The span `device_holds` reads for the window [start_time, end_time):
    [start_time - H, end_time + H), H being RESERVATION_MAX_DURATION_SECONDS, the cap
    create and a PATCH of the end time enforce (issue #1939). It bounds the cost of the
    read; it does not bound every window judged (a PATCH that only adds a device judges
    the reservation's remaining window without the cap, RES-PATCH-9).

    A bound is None where the read has none: both when the cap is 0 (disabled, so no
    horizon is known) or too large for a timedelta, and the one side whose instant
    would fall outside the datetime range. The span always contains the window, so
    every holding window that overlaps the window is read whatever H is; H only sets
    how far a run of back-to-back windows is followed on each side.
    """
    try:
        reach = timedelta(seconds=settings.reservation_max_duration_seconds)
    except OverflowError:
        return None, None
    if not reach:
        return None, None
    try:
        read_from: datetime | None = start_time - reach
    except OverflowError:
        read_from = None
    try:
        read_until: datetime | None = end_time + reach
    except OverflowError:
        read_until = None
    return read_from, read_until


async def _overlapping_device_ids(
    db: AsyncSession,
    device_ids: Iterable[uuid.UUID],
    start_time: datetime,
    end_time: datetime,
    *,
    exclude_id: uuid.UUID | None = None,
) -> set[uuid.UUID]:
    """The conflict predicate (RES-CONFLICT-1), the first of `device_holds`'s
    statements (RES-CONFLICT-7, issue #1939): those of `device_ids` that belong to a
    reservation in PENDING, PENDING_PROVISION, or ACTIVE (not `exclude_id`) whose
    window overlaps the half-open [start_time, end_time).

    One statement, not recursive, over the reservation_devices join, the conflict
    query as it was before #1939 (DISTINCT device ids, the window's own bounds), so a
    device that is free costs what it cost then. Callers pass only the devices to judge
    (the exclusive ones, RES-CONFLICT-3).
    """
    requested = sorted({uuid.UUID(str(d)) for d in device_ids}, key=str)
    if not requested:
        return set()
    query = (
        select(ReservationDevice.device_id)
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(
            ReservationDevice.device_id.in_(requested),
            Reservation.status.in_(_WINDOW_HOLDING_STATUSES),
            Reservation.start_time < end_time,
            Reservation.end_time > start_time,
        )
        .distinct()
    )
    if exclude_id is not None:
        query = query.where(Reservation.id != exclude_id)
    return {uuid.UUID(str(d)) for d in (await db.execute(query)).scalars().all()}


async def _holding_windows(
    db: AsyncSession,
    device_ids: Iterable[uuid.UUID],
    read_from: datetime | None,
    read_until: datetime | None,
    *,
    exclude_id: uuid.UUID | None = None,
) -> list[HoldingWindow]:
    """The span read under the conflict check, the last of `device_holds`'s
    statements (RES-CONFLICT-7, issue #1939).

    One statement, not recursive: every window of one of `device_ids` held by a
    reservation in PENDING, PENDING_PROVISION, or ACTIVE (not `exclude_id`) that
    intersects the half-open [read_from, read_until) (a None bound is no bound), over
    the reservation_devices join, the shape of `_overlapping_device_ids` with the read
    span in place of the window, so the same indexes are available to it (device_id on
    reservation_devices; start_time, end_time, and status on reservations). What it
    returns is bounded by the devices asked and the span; unlike a recursive read, it
    never follows a run past the span. `device_holds` passes only the devices the
    overlap read or the instance read named busy.
    """
    requested = sorted({uuid.UUID(str(d)) for d in device_ids}, key=str)
    if not requested:
        return []
    query = (
        select(
            ReservationDevice.device_id,
            Reservation.id.label("reservation_id"),
            Reservation.start_time,
            Reservation.end_time,
        )
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(
            ReservationDevice.device_id.in_(requested),
            Reservation.status.in_(_WINDOW_HOLDING_STATUSES),
        )
    )
    if read_until is not None:
        query = query.where(Reservation.start_time < read_until)
    if read_from is not None:
        query = query.where(Reservation.end_time > read_from)
    if exclude_id is not None:
        query = query.where(Reservation.id != exclude_id)
    rows = (await db.execute(query)).all()
    return [
        HoldingWindow(
            device_id=row.device_id,
            reservation_id=row.reservation_id,
            start_time=to_utc_instant(row.start_time),
            end_time=to_utc_instant(row.end_time),
        )
        for row in rows
    ]


async def _instance_holding_windows(
    db: AsyncSession,
    instance_request_ids: Mapping[uuid.UUID, uuid.UUID],
    read_from: datetime | None,
    read_until: datetime | None,
    *,
    exclude_id: uuid.UUID | None = None,
) -> list[HoldingWindow]:
    """The holds instance devices have before their provision result attaches them
    (RES-CONFLICT-9, issue #1964): one window per entry of `instance_request_ids`
    (device id to the dynamic-request id inventory answered for it) whose request
    belongs to a reservation in PENDING, PENDING_PROVISION, or ACTIVE (not
    `exclude_id`) whose window intersects the half-open [read_from, read_until) (a
    None bound is no bound): that reservation's window, on that device.

    One statement over the reservation_dynamic_requests join to reservations, its
    primary key and the reservations indexes available to it, however many devices
    are asked about. A request whose reservation has ended, or that no reservation
    has, gives no window.
    """
    by_request = {request: device for device, request in instance_request_ids.items()}
    if not by_request:
        return []
    query = (
        select(
            ReservationDynamicRequest.id.label("request_id"),
            Reservation.id.label("reservation_id"),
            Reservation.start_time,
            Reservation.end_time,
        )
        .join(Reservation, Reservation.id == ReservationDynamicRequest.reservation_id)
        .where(
            ReservationDynamicRequest.id.in_(sorted(by_request, key=str)),
            Reservation.status.in_(_WINDOW_HOLDING_STATUSES),
        )
    )
    if read_until is not None:
        query = query.where(Reservation.start_time < read_until)
    if read_from is not None:
        query = query.where(Reservation.end_time > read_from)
    if exclude_id is not None:
        query = query.where(Reservation.id != exclude_id)
    rows = (await db.execute(query)).all()
    return [
        HoldingWindow(
            device_id=by_request[uuid.UUID(str(row.request_id))],
            reservation_id=row.reservation_id,
            start_time=to_utc_instant(row.start_time),
            end_time=to_utc_instant(row.end_time),
        )
        for row in rows
    ]


async def device_holds(
    db: AsyncSession,
    device_ids: list[uuid.UUID],
    start_time: datetime,
    end_time: datetime,
    *,
    exclusive_device_ids: set[str] | None,
    exclude_id: uuid.UUID | None = None,
    instance_request_ids: Mapping[str, uuid.UUID] | None = None,
) -> list[DeviceHolds]:
    """What holds each requested device over [start_time, end_time), one entry per
    distinct device in request order (issue #1939).

    The ONE answer the conflict check, the 409's `conflicts` list, and
    `POST /availability` all read (RES-CONFLICT-7). Only the devices in
    `exclusive_device_ids` are judged (every device when it is None); a non-exclusive
    device is never busy (RES-CONFLICT-3).

    A judged device named in `instance_request_ids` (its id's text to the
    dynamic-request id inventory answered for it) is also held by the reservation
    that request belongs to, over that reservation's window, while it is in
    RES-CONFLICT-1's statuses and is not `exclude_id`, whether or not its provision
    result has attached the device yet (RES-CONFLICT-9, issue #1964). Those windows
    join the device's ledger windows; one reservation's window is counted once.

    At most two statements, neither recursive, however many devices are asked about,
    and one more when a judged device carries a dynamic-request id. The first,
    `_overlapping_device_ids`, is the conflict predicate itself and names the busy
    devices. When a judged device carries a request id, `_instance_holding_windows`
    reads the windows those requests hold over the span `holding_read_range` gives,
    and names busy every device whose window there overlaps the window. When neither
    names a device, the answer is every device free and nothing else is read, so a
    free device costs what the conflict check cost before #1939. The last,
    `_holding_windows`, reads the ledger windows of the named devices only, over the
    same span, and the windows are joined into runs. The span contains the window, so
    a named device has a run that meets the window unless the ledger changed between
    the statements.

    It can: each statement sees what was committed when it began (READ COMMITTED). The
    booking writers (create, PATCH-add, the PATCH extension, and the provision result
    attaching instance devices) hold the devices' advisory locks
    (`_claim_device_windows`), so no other of those writers books or widens a hold on
    them in between, but nothing stops a holding reservation from being cancelled or
    ending meanwhile, and `POST /availability` holds no device lock at all. A named
    device whose last read finds no window that meets the window is answered free,
    with no runs, as a single read after the change would answer it. A device the
    first reads did not name is answered free whatever was committed after them.

    Inside the span the runs are exact: a run that meets the window ends where it ends
    in truth when that is before the span's end (a window that continued it would
    start at or before that end, inside the span, and be read), and starts where it
    starts in truth when that is after the span's start (the same argument mirrored).
    A last run that reaches the span's end is reported with `free_at_is_lower_bound`;
    a first run that starts at or before the span's start may have begun earlier than
    its `start_time`.
    """
    ordered = list(dict.fromkeys(uuid.UUID(str(d)) for d in device_ids))
    exclusive = [
        d for d in ordered if exclusive_device_ids is None or str(d) in exclusive_device_ids
    ]
    named = await _overlapping_device_ids(
        db, exclusive, start_time, end_time, exclude_id=exclude_id
    )
    read_from, read_until = holding_read_range(start_time, end_time)
    instance_requests = {
        d: instance_request_ids[str(d)]
        for d in exclusive
        if instance_request_ids and str(d) in instance_request_ids
    }
    instance_windows = (
        await _instance_holding_windows(
            db, instance_requests, read_from, read_until, exclude_id=exclude_id
        )
        if instance_requests
        else []
    )
    named |= {
        w.device_id for w in instance_windows if w.start_time < end_time and w.end_time > start_time
    }
    windows: dict[uuid.UUID, list[HoldingWindow]] = {}
    busy_devices = [d for d in exclusive if d in named]
    if busy_devices:
        counted: set[tuple[uuid.UUID, uuid.UUID]] = set()
        ledger = await _holding_windows(
            db, busy_devices, read_from, read_until, exclude_id=exclude_id
        )
        for w in [*ledger, *(w for w in instance_windows if w.device_id in named)]:
            # A request's reservation that already holds the device in the ledger is
            # one holder, not two.
            if (w.device_id, w.reservation_id) not in counted:
                counted.add((w.device_id, w.reservation_id))
                windows.setdefault(w.device_id, []).append(w)
    judged = set(exclusive)
    return [
        DeviceHolds(
            device_id=d,
            exclusive=d in judged,
            busy=tuple(held_runs(windows.get(d, ()), start_time, end_time)),
            read_until=read_until,
        )
        for d in ordered
    ]


async def _check_conflicts(
    db: AsyncSession,
    device_ids: list[uuid.UUID],
    start_time: datetime,
    end_time: datetime,
    exclude_id: uuid.UUID | None = None,
    exclusive_device_ids: set[str] | None = None,
    instance_request_ids: Mapping[str, uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """Return the requested device ids, in request order, that a booking of
    [start_time, end_time) conflicts on: the devices `device_holds` answers as busy.

    Only exclusive devices are checked when exclusive_device_ids is provided;
    non-exclusive devices may overbuild and so are never conflict-checked.
    """
    holds = await device_holds(
        db,
        device_ids,
        start_time,
        end_time,
        exclusive_device_ids=exclusive_device_ids,
        exclude_id=exclude_id,
        instance_request_ids=instance_request_ids,
    )
    return [h.device_id for h in holds if not h.free]


@dataclass(frozen=True)
class JudgedDevices:
    """What a window judgement needs to know about its devices from inventory: which
    are exclusive (RES-CONFLICT-3) and the dynamic-request id of each instance device
    (RES-CONFLICT-9); which the caller's own read answered, whose entries in a
    refusal have booked times for any caller (RES-CONFLICT-6); and which no read
    answered, each judged exclusive."""

    exclusive_device_ids: set[str]
    instance_request_ids: dict[str, uuid.UUID]
    answered_device_ids: set[str]
    unread_device_ids: set[str]


async def judged_devices_or_all_exclusive(device_ids: list[uuid.UUID], token: str) -> JudgedDevices:
    """The exclusive devices among `device_ids` and the instance devices' request ids,
    each device judged by its own record (RES-PATCH-4): the one inventory's batch
    answers with the caller's token, and for a device that answer leaves out the one
    read as the system (`_judged_as_system`). A device neither read answers, and every
    device when the batch itself fails, is judged exclusive with no request id known, so
    none is judged non-exclusive on a guess (issue #1939).

    Up to two rounds of inventory calls: the caller ends its read transaction first."""
    asked = {str(d) for d in device_ids}
    left_out: list[uuid.UUID] = []
    try:
        devices = await _fetch_devices(device_ids, token)
    except DevicesNotAnswered as exc:
        devices, left_out = exc.answered, exc.missing
    except Exception:
        return JudgedDevices(asked, {}, set(), asked)
    exclusive, unread, request_ids = set(), set(), {}
    if left_out:
        exclusive, unread, request_ids, _ = await _judged_as_system(left_out)
    return JudgedDevices(
        {str(d["id"]) for d in devices if d.get("exclusive", True)} | exclusive | unread,
        {**_instance_request_ids(devices), **request_ids},
        asked - {str(d) for d in left_out},
        unread,
    )


def _devices_gone(resp, sent: list[uuid.UUID]) -> set[uuid.UUID]:
    """The ids an inventory 404 on the status batch names as having no device, or an
    empty set when the answer is not that route's own refusal
    (`{"detail": {"error": "devices_not_found", "device_ids": [...]}}`) naming only
    ids this call sent. An empty set makes the 404 a failure like any other."""
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable:
        return set()
    detail = body.get("detail")
    if not isinstance(detail, dict) or detail.get("error") != "devices_not_found":
        return set()
    named = detail.get("device_ids")
    if not isinstance(named, list) or not named or not all(_is_uuid_text(i) for i in named):
        return set()
    gone = {uuid.UUID(i) for i in named}
    return gone if gone <= set(sent) else set()


# How many held devices the sweep asks inventory about in one call (its batch takes 500).
HELD_DEVICES_BATCH = 500


class DeviceStatusWriteFailed(RuntimeError):
    """Inventory did not take a status write, or a debt is left to the next try. `answered`
    says whether inventory answered the call, whatever it answered: False when no connection
    was made or no answer came."""

    def __init__(self, message: str, *, answered: bool = False) -> None:
        super().__init__(message)
        self.answered = answered


class StatusWriteOutrun(DeviceStatusWriteFailed):
    """Inventory left a device as it is because a write with the higher number `newer` had
    come to it first."""

    def __init__(self, newer: int) -> None:
        super().__init__(f"inventory has applied status write {newer}", answered=True)
        self.newer = newer


class StatusWriteUnconfirmed(DeviceStatusWriteFailed):
    """Inventory took a status write and did not say that it judged the write's number, as an
    inventory of an earlier release does. The statuses are written, and a write that is still
    on its way can change them again."""


# The one status each write changes (INV-STATUS-14). So reservations never changes a status
# an admin has set, MAINTENANCE or OFFLINE, whether a hold begins or ends.
_CHANGES_ONLY = {"RESERVED": "AVAILABLE", "AVAILABLE": "RESERVED"}


def _check_status_answer(resp: httpx.Response, status: str, sent: list[uuid.UUID], number: int):
    """What inventory's 200 to a status batch says about the write's number (INV-STATUS-15).
    Raises `StatusWriteOutrun` or `StatusWriteUnconfirmed`; else the write is the newest one
    of every device it lists, and stays that until a higher number comes."""
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable:
        body = {}
    newer = body.get("newer_number")
    if body.get("write_number") != number or not (newer is None or _is_json_integer(newer)):
        logger.warning(
            "Inventory did not confirm the number of a device status write; an inventory of "
            "an earlier release does not, and the write is made again until one does",
            extra={"action": "device_status_write_unconfirmed", "write_number": number},
        )
        raise StatusWriteUnconfirmed("inventory did not confirm the write", answered=True)
    if newer is not None:
        raise StatusWriteOutrun(newer)
    at_status = body.get("device_ids")
    left = [str(d) for d in sent if isinstance(at_status, list) and str(d) not in at_status]
    if left and status == "RESERVED":
        logger.warning(
            "%d device(s) of a reservation keep the status an admin has set",
            len(left),
            extra={"action": "hold_leaves_admin_status", "device_ids": left},
        )


async def _update_device_statuses(device_ids: list[uuid.UUID], status: str, number: int) -> None:
    """Set the devices of `device_ids` that are at the one status `status` follows
    (`_CHANGES_ONLY`) to `status` in inventory, with ONE call to `POST /devices/status/batch`
    (issue #1351), which applies the whole list in one transaction or none of it. Inventory
    leaves a device at any other status as it is, and one that a write with a higher number
    than `number` has come to first (INV-STATUS-14, INV-STATUS-15).

    `write_device_statuses` is the one caller: it draws the number and knows which status is
    each device's. Raises `DeviceStatusWriteFailed` when inventory did not take the call or
    its answer says less than that the write stands; the failures are logged here.

    A device inventory has no row for counts as released when status is "AVAILABLE"
    (issue #716, RES-HOLD-6): a device execution already deleted (a dynamic-only
    booking's materialized device torn down between the reservation's own commit and
    this release) cannot be orphaned RESERVED. Inventory refuses such a batch whole
    with a 404 naming every missing id, so this drops those ids and sends the rest
    again. Each such 404 drops at least one id, so this makes at most one call per
    distinct id, and fails closed should those calls ever run out. A 404 on the
    RESERVED direction is a failure: inventory not recognizing a device being booked
    IS a real failure.
    """
    if not settings.internal_api_token or not device_ids:
        return
    remaining = list(dict.fromkeys(device_ids))
    write = {"status": status, "only_from": _CHANGES_ONLY[status], "write_number": number}
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            # At most one call per distinct id: each 404 that drops ids drops at
            # least one, so running out of calls means a 404 dropped none, and that
            # fails closed instead of sending forever.
            for _ in range(len(remaining)):
                resp = await client.post(
                    f"{settings.inventory_service_url}/devices/status/batch",
                    json={"device_ids": [str(d) for d in remaining], **write},
                    headers={"X-Internal-Token": settings.internal_api_token},
                    timeout=10.0,
                )
                gone = (
                    _devices_gone(resp, remaining)
                    if resp.status_code == 404 and status == "AVAILABLE"
                    else set()
                )
                if not gone:
                    resp.raise_for_status()
                    break
                for did in remaining:
                    if did in gone:
                        logger.info(
                            "Device %s already gone from inventory during release to "
                            "AVAILABLE; treating as success",
                            did,
                        )
                remaining = [d for d in remaining if d not in gone]
                if not remaining:
                    return
            else:
                raise RuntimeError("inventory's not-found answers dropped no device")
    except Exception as exc:
        logger.error(
            "Failed to set %d device(s) status to %s (%s)",
            len(remaining),
            status,
            failure_label(exc),
            extra={
                "action": "device_status_batch_failed",
                "device_ids": [str(d) for d in remaining],
            },
            exc_info=traceback_for(exc),
        )
        failure = DeviceStatusWriteFailed(
            f"inventory status update failed for {len(remaining)} device(s): "
            f"{[str(d) for d in remaining]}",
            answered=not isinstance(exc, httpx.TransportError),
        )
    else:
        _check_status_answer(resp, status, remaining, number)
        return
    # Raised outside the except block, so the HTTP error (which can quote the
    # inventory URL) is not chained onto it (RES-UPSTREAM-3).
    raise failure


async def write_device_statuses(db: AsyncSession, device_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """THE write of exclusive devices' statuses, for a hold that begins and for one that ends
    (RES-HOLD-14, issue #2533): RESERVED for each device a reservation in {PENDING_PROVISION,
    ACTIVE} has now, AVAILABLE for each other one. Returns those a reservation has.

    A caller never says which status it wants. What it knows may be out of date by the time
    inventory applies the write, so who has the devices is read here, after a number has been
    drawn that is above every one before it (`status_number.draw`), and inventory leaves out a
    write that comes after one with a higher number. So once a write made after a change has
    been answered, no write made before it can undo that, however late it is applied, and no
    lock and no connection is held while inventory answers.

    A write inventory has left out for a higher number is always to be made again: that
    number may be an old one, from before this database was restored (`status_number.catch_up`).

    This commits `db` before anything else, so a caller has uncommitted only what stands
    whatever comes of the write. Raises `DeviceStatusWriteFailed` when a write is to be made
    again, and whatever the database raises.
    """
    number = await status_number.draw(db)
    held = await _devices_a_reservation_holds(db, device_ids)
    await db.commit()
    reserved = [d for d in device_ids if d in held]
    free = [d for d in device_ids if d not in held]
    # Started together: they list different devices, and a caller waits for one time-out.
    writes = []
    if reserved:
        writes.append(_update_device_statuses(reserved, "RESERVED", number))
    if free:
        writes.append(_update_device_statuses(free, "AVAILABLE", number))
    ended = await asyncio.gather(*writes, return_exceptions=True)
    failed = [e for e in ended if isinstance(e, BaseException)]
    for failure in failed:
        if isinstance(failure, StatusWriteOutrun):
            await status_number.catch_up(db, failure.newer)
    if failed:
        # Unconfirmed last: it is the one that says the statuses are written.
        raise min(failed, key=lambda e: isinstance(e, StatusWriteUnconfirmed))
    return held


async def reserve_devices(db: AsyncSession, device_ids: list[uuid.UUID]) -> None:
    """Set the exclusive devices a reservation has just come to hold RESERVED, three attempts.
    Each is a write of its own (`write_device_statuses`), so one made after a cancel has ended
    the hold reserves nothing. Raises what the last attempt did."""

    async def attempt() -> None:
        try:
            await write_device_statuses(db, device_ids)
        except StatusWriteUnconfirmed:
            pass  # taken; the sweep looks again at every device a reservation has

    await retry_with_backoff(attempt, attempts=3, initial_delay=0.5, factor=2.0, max_delay=5.0)


async def _acquire_device_locks(db: AsyncSession, device_ids: list[uuid.UUID]) -> None:
    """Acquire PostgreSQL advisory locks for each device before conflict checking.

    `_claim_device_windows` (issue #1952), the gate every booking writer passes, calls
    it to serialize concurrent writers of the same device: without it both see no
    conflict (the other's row is not yet committed), and both commit. No status write takes
    them: those are ordered by their numbers (`write_device_statuses`).

    One lock per distinct device, taken in ascending order of the id's string form, so
    two callers whose device sets cross cannot deadlock. Locks auto-release when the
    transaction ends. No-op on SQLite (integration tests run in-memory without advisory
    lock support): xact_locks' own dialect gate covers it, so this needs no gate of
    its own (issue #513 item 5, ported onto the herd_common.advisory_lock helper shared
    with auth's session-scoped lock; key derivation is byte-identical to the formula this
    replaces).
    """
    await advisory_lock.xact_locks(
        db,
        [advisory_lock.advisory_key_from_string(d) for d in sorted({str(d) for d in device_ids})],
    )


@dataclass(frozen=True)
class WindowClaim:
    """One hold a booking writer is about to create or widen: `device_ids` over the
    half-open [start_time, end_time), judged as `_assert_no_window_conflicts` judges
    it (issue #1952), with the instance devices' request ids inventory answered
    (RES-CONFLICT-9, issue #1964). `answered_device_ids` are those of its devices that
    the acting user's own read of inventory answered (RES-CONFLICT-6)."""

    device_ids: list[uuid.UUID]
    start_time: datetime
    end_time: datetime
    exclusive_device_ids: set[str] | None
    exclude_id: uuid.UUID | None = None
    window_label: str = "requested window"
    instance_request_ids: Mapping[str, uuid.UUID] | None = None
    answered_device_ids: set[str] = field(kw_only=True)


async def _claim_device_windows(db: AsyncSession, claims: list[WindowClaim]) -> None:
    """The ONE gate of the booking writers (RES-CONFLICT-4, issues #1952 and #1964):
    create, PATCH-add, the PATCH end-time extension, and `apply_provision_result`
    attaching a dynamic booking's materialized instance devices to its row. No other
    writer creates or widens a hold.

    First the advisory lock of every device any claim names, in ONE sorted pass
    (`_acquire_device_locks`); then each claim is judged in order by
    `_assert_no_window_conflicts`, the first refusal raising `WindowConflict`. The
    locks are held until the caller's transaction ends, so the caller makes every
    HTTP call before this and commits the rows it judged in the same transaction:
    no other writer of those devices reads the ledger between this check and that
    commit. One pass over the union keeps the order global: two passes (an
    extension's devices, then an add's) could each wait on a device the other pass
    of a crossing writer holds. Every caller takes this before any reservation row
    lock of its own (a PATCH's re-read, a status compare-and-swap), so no transaction
    waits on a device lock while it holds a row lock.
    """
    await _acquire_device_locks(db, [d for claim in claims for d in claim.device_ids])
    for claim in claims:
        await _assert_no_window_conflicts(
            db,
            claim.device_ids,
            claim.start_time,
            claim.end_time,
            exclusive_device_ids=claim.exclusive_device_ids,
            exclude_id=claim.exclude_id,
            window_label=claim.window_label,
            instance_request_ids=claim.instance_request_ids,
            answered_device_ids=claim.answered_device_ids,
        )


async def _end_read_transaction(db: AsyncSession) -> None:
    """Give a request's connection back to the pool (`end_read_transaction`) before a step
    that takes one of its own (issue #2013), so the request never waits for a second pooled
    connection while its session holds the first idle in a transaction.

    Raises no `Exception`: the caller's writes are committed, so a connection lost since
    they were must not skip a step the caller still owes or change its answer. The failure
    is logged at WARNING with its class name. It leaves the session unusable, so the
    caller sends no further statement on it.
    """
    try:
        await end_read_transaction(db)
    except Exception as exc:
        logger.warning(
            "Could not end a request's read transaction before its next step (%s)",
            type(exc).__name__,
            extra={"action": "read_transaction_end_failed", "error_class": type(exc).__name__},
        )


async def _report_overlaps_after_exclusive_flip(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    claims: list[WindowClaim],
    read_exclusive: Callable[[list[uuid.UUID]], Awaitable[tuple[set[str], set[str]]]],
) -> None:
    """After a booking writer committed, report every hold it may have made over
    another reservation's on a device that became exclusive after the writer read it
    as shared (RES-CONFLICT-10, issue #1965). Advice about a commit that already
    happened: it changes no row and raises no `Exception`.

    Each writer reads which devices are exclusive before it takes their locks, so it
    can judge shared a device made exclusive since, and commit a window over another
    writer's. The devices each claim judged shared are read again (`read_exclusive`
    answers the ids inventory now calls exclusive and the ids it could not read).
    For each claim, every device now read exclusive is looked up in the ledger over
    the claim's window, and each other reservation in RES-CONFLICT-1's statuses
    holding it there is logged at WARNING as `reservation_exclusive_hold_overlap`,
    naming both reservations and the device. Nothing is undone. A device the read
    again could not read is not judged: when `read_exclusive` raises an `Exception`
    (every asked device is then unread) or answers some devices unread, one WARNING
    record `reservation_exclusive_recheck_failed` carries `reservation_id` and
    `device_ids`, the unread devices' ids, and no `error_class`. A claim that judged
    every device exclusive reads nothing.

    Each writer calls this as its LAST step, after every step it owes (a create's
    inventory status write, activation, and fork; a PATCH's added-device hold,
    removed-device release, and fork prune; the provision result's fork), so nothing
    here can skip one. Any other `Exception` raised in it (the ledger lookup's, a log
    call's) is caught and logged once at WARNING as
    `reservation_exclusive_recheck_failed` with a fixed message naming the reservation
    and the exception's class name, and with `reservation_id` and `error_class` (that
    class name): nothing else of the exception. The writer's answer stands. A
    cancellation (`asyncio.CancelledError`, not an `Exception`) propagates as it
    always does; since every step of the writer is already done, it can only cut the
    report short. The lookup runs in a session of
    its own on the writer's bind, never the writer's session: a failed statement
    cannot leave the writer's session unusable or expire the row it answers with, and
    the `async with` block closes that session, ending its transaction, on every exit.
    That session takes a connection from the same pool, so before the devices are read
    again the writer's own transaction, which its refresh after the commit opened, is
    ended (`_end_read_transaction`) and its connection is back in the pool: a writer
    holds one connection at a time (issue #2013). The caller must have no uncommitted
    write on `db`.

    Why the writer that commits second is the one that sees the pair: two writers of
    one device serialize on its lock, so the second takes it after the first
    committed. A second writer that read the device exclusive judges it under the
    lock and refuses the first's window; so a pair that stands was committed second
    by a writer that read the device shared, and its read again, made after both
    commits and after the device became exclusive, finds the device exclusive and the
    other window in the ledger.
    """
    try:
        await _report_overlaps(db, reservation_id, claims, read_exclusive)
    except Exception as exc:
        logger.warning(
            "Reservation %s: the check for holds over a device made exclusive after it "
            "was judged shared did not complete (%s)",
            reservation_id,
            type(exc).__name__,
            extra={
                "action": "reservation_exclusive_recheck_failed",
                "reservation_id": str(reservation_id),
                "error_class": type(exc).__name__,
            },
        )


async def _report_overlaps(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    claims: list[WindowClaim],
    read_exclusive: Callable[[list[uuid.UUID]], Awaitable[tuple[set[str], set[str]]]],
) -> None:
    """The body of `_report_overlaps_after_exclusive_flip`, which guards it."""
    judged_shared = [
        (
            claim,
            [
                d
                for d in dict.fromkeys(claim.device_ids)
                if claim.exclusive_device_ids is not None
                and str(d) not in claim.exclusive_device_ids
            ],
        )
        for claim in claims
    ]
    asked = list(dict.fromkeys(d for _, shared in judged_shared for d in shared))
    if not asked:
        return
    await _end_read_transaction(db)
    try:
        exclusive_now, unread = await read_exclusive(asked)
    except Exception:
        exclusive_now, unread = set(), {str(d) for d in asked}
    if unread:
        logger.warning(
            "Reservation %s: could not read again whether %d device(s) it judged shared "
            "are now exclusive",
            reservation_id,
            len(unread),
            extra={
                "action": "reservation_exclusive_recheck_failed",
                "reservation_id": str(reservation_id),
                "device_ids": sorted(unread),
            },
        )
    lookups = [
        (claim, flipped)
        for claim, shared in judged_shared
        if (flipped := [d for d in shared if str(d) in exclusive_now and str(d) not in unread])
    ]
    if not lookups:
        return
    async with AsyncSession(db.bind, expire_on_commit=False) as own:
        windows = [
            w
            for claim, flipped in lookups
            for w in await _holding_windows(
                own, flipped, claim.start_time, claim.end_time, exclude_id=reservation_id
            )
        ]
    for w in windows:
        logger.warning(
            "Reservation %s and reservation %s hold device %s over overlapping "
            "windows: the device became exclusive after reservation %s judged it shared",
            reservation_id,
            w.reservation_id,
            w.device_id,
            reservation_id,
            extra={
                "action": "reservation_exclusive_hold_overlap",
                "reservation_id": str(reservation_id),
                "other_reservation_id": str(w.reservation_id),
                "device_id": str(w.device_id),
            },
        )


def _exclusive_read_with_token(
    token: str,
) -> Callable[[list[uuid.UUID]], Awaitable[tuple[set[str], set[str]]]]:
    """The read again of `_report_overlaps_after_exclusive_flip` for a writer acting
    for a user, each device by its own record as the writer judged it
    (`judged_devices_or_all_exclusive`). A failed batch leaves every asked device
    unread."""

    async def read(device_ids: list[uuid.UUID]) -> tuple[set[str], set[str]]:
        judged = await judged_devices_or_all_exclusive(device_ids, token)
        return judged.exclusive_device_ids - judged.unread_device_ids, judged.unread_device_ids

    return read


async def _judged_as_system(
    device_ids: list[uuid.UUID],
) -> tuple[set[str], set[str], dict[str, uuid.UUID], dict[uuid.UUID, str]]:
    """Which of `device_ids` inventory calls exclusive, which could not be read, and
    the dynamic-request id (RES-CONFLICT-9) and the name of each instance device among
    them, read with the internal token one device at a time
    (`_fetch_devices_best_effort`). A device is unread on any failure of its read, a
    device gone included, and when its answer carries a `request_id` that is neither
    null nor a UUID string.

    Only an instance device's name is answered. This read knows nothing of who may see
    a device, and an instance device is the one kind inventory shows to the owner of
    the live reservation that holds it, so its name may be kept on that reservation
    (RES-CREATE-24)."""
    results = await _fetch_devices_best_effort(device_ids)
    exclusive: set[str] = set()
    unread = {str(d) for d in device_ids}
    request_ids: dict[str, uuid.UUID] = {}
    names: dict[uuid.UUID, str] = {}
    for device_id, result in zip(device_ids, results):
        if not isinstance(result, dict):
            continue
        request_id = result.get("request_id")
        if request_id is not None and not _is_uuid_text(request_id):
            continue
        unread.discard(str(device_id))
        if result.get("exclusive", True):
            exclusive.add(str(device_id))
        if request_id is not None:
            request_ids[str(device_id)] = uuid.UUID(request_id)
            name = usable_device_name(result.get("name"))
            if name is not None:
                names[device_id] = name
    return exclusive, unread, request_ids, names


# The most nameless memberships one tick of the sweep asks inventory about.
DEVICE_NAME_FILL_BATCH = 50


async def name_live_instance_devices(
    after: tuple[uuid.UUID, uuid.UUID] | None,
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """One batch of RES-SWEEP-12: store the name of each instance device that a live
    reservation holds without one. Returns where the next call goes on from, None once
    the last batch was reached.

    A membership has no name when it was written before migration 0026 or by a replica
    that predates it, or when its device could not be read at the attach. Only a
    reservation that holds its devices (PENDING_PROVISION or ACTIVE) and booked an
    instance is read, and only an instance device is named (`_judged_as_system`): that
    is the one kind of device whose current name this service, which reads as the
    system, knows the owner may read. Every other nameless device stays nameless, so
    the batches go through the memberships by key and one that cannot be named never
    holds the place of one that can.

    The write touches only a membership still without a name, and never the
    reservation's own row, so `updated_at` stays where it is.
    """
    key = (ReservationDevice.reservation_id, ReservationDevice.device_id)
    stmt = (
        select(*key)
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(
            Reservation.status.in_(_DEVICE_HOLDING_STATUSES),
            Reservation.dynamic_requests.any(),
            ReservationDevice.device_name.is_(None),
        )
        .order_by(*key)
        .limit(DEVICE_NAME_FILL_BATCH)
    )
    if after is not None:
        stmt = stmt.where(or_(key[0] > after[0], and_(key[0] == after[0], key[1] > after[1])))
    async with AsyncSessionLocal() as db:
        rows = [(row[0], row[1]) for row in (await db.execute(stmt)).all()]
    if not rows:
        return None
    _, _, _, names = await _judged_as_system(list(dict.fromkeys(did for _, did in rows)))
    named = [(rid, did) for rid, did in rows if did in names]
    if named:
        async with AsyncSessionLocal() as db:
            for rid, did in named:
                await db.execute(
                    update(ReservationDevice)
                    .where(key[0] == rid, key[1] == did, ReservationDevice.device_name.is_(None))
                    .values(device_name=names[did])
                )
            await db.commit()
        logger.info(
            "Stored the names of %d instance device(s) of live reservations",
            len(named),
            extra={"action": "instance_device_names_stored", "count": len(named)},
        )
    return rows[-1] if len(rows) == DEVICE_NAME_FILL_BATCH else None


async def _exclusive_read_as_system(device_ids: list[uuid.UUID]) -> tuple[set[str], set[str]]:
    """Which of `device_ids` inventory calls exclusive and which could not be read, as
    `_judged_as_system` reads them."""
    exclusive, unread, _, _ = await _judged_as_system(device_ids)
    return exclusive, unread


def _reservation_created_event(reservation: Reservation) -> dict:
    """Build the reservation.created NATS payload from a provisioned reservation.

    Shared by the immediate create path and the scheduled-activation path (issue
    #132) so both emit byte-identical events: execution provisions and
    notifications render an activated scheduled booking exactly like a start-now one.
    """
    return {
        "event": "reservation.created",
        "reservation_id": str(reservation.id),
        "user_id": str(reservation.user_id),
        "device_ids": [str(d) for d in reservation.device_ids],
        "topology_id": str(reservation.topology_id) if reservation.topology_id else None,
        "topology_type": reservation.topology_type.value,
        "start_time": reservation.start_time.isoformat(),
        "end_time": reservation.end_time.isoformat(),
        "purpose_category": reservation.purpose_category,
    }


def _provision_requested_event(reservation: Reservation) -> dict:
    """Build the reservation.provision_requested payload (ADR 0004, issue #32).

    Field names are pinned by the execution consumer's _handle_provision_requested:
    it reads reservation_id, user_id, and dynamic_requests entries as
    {"id", "template_id"}, where id is the ledger request_id its create
    idempotency keys on. enqueue_event stamps event_id.
    """
    return {
        "event": "reservation.provision_requested",
        "reservation_id": str(reservation.id),
        "user_id": str(reservation.user_id),
        "device_ids": [str(d) for d in reservation.device_ids],
        "topology_id": str(reservation.topology_id) if reservation.topology_id else None,
        "topology_type": reservation.topology_type.value,
        "dynamic_requests": [
            {"id": str(r.id), "template_id": str(r.template_id)}
            for r in reservation.dynamic_requests
        ],
        "purpose_category": reservation.purpose_category,
    }


def _reservation_failed_event(reservation: Reservation) -> dict:
    """Build the reservation.failed payload, shared by every FAILED transition.

    Same shape as the create-path inventory-flip failure so the execution
    teardown consumer and webhooks handle a callback failure or a timeout
    backstop identically.
    """
    return {
        "event": "reservation.failed",
        "reservation_id": str(reservation.id),
        "user_id": str(reservation.user_id),
        "device_ids": [str(d) for d in reservation.device_ids],
        "topology_id": str(reservation.topology_id) if reservation.topology_id else None,
        "topology_type": reservation.topology_type.value,
        "purpose_category": reservation.purpose_category,
    }


_TERMINAL_STATUSES = ENDED_STATUSES

# Invariant (issues #897, #898, #899): an exclusive device is RESERVED in inventory
# if and only if some reservation in {PENDING_PROVISION, ACTIVE} holds it. A PENDING
# reservation holds nothing (since #132 a future booking touches no inventory status
# until activation), so no transition of a PENDING row may write inventory status.
_DEVICE_HOLDING_STATUSES = (ReservationStatus.PENDING_PROVISION, ReservationStatus.ACTIVE)


async def _devices_a_reservation_holds(
    db: AsyncSession, device_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The devices of `device_ids` that some reservation in {PENDING_PROVISION, ACTIVE}
    has (issue #898). Reads only reservations' own relation, never a cross-schema one."""
    if not device_ids:
        return set()
    result = await db.execute(
        select(ReservationDevice.device_id)
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(
            ReservationDevice.device_id.in_(device_ids),
            Reservation.status.in_(_DEVICE_HOLDING_STATUSES),
        )
        .distinct()
    )
    return {uuid.UUID(str(d)) for d in result.scalars().all()}


class _OwedDevices(NamedTuple):
    """The debts of one release by what inventory answers about each device. `settled` needs
    no write, whoever has the device. `answered` is False when inventory gave no answer at
    all about one of `unread`."""

    settled: list[Debt]
    to_write: list[Debt]
    unread: list[Debt]
    answered: bool


async def _judge_owed_devices(debts: list[Debt], *, context_label: str) -> _OwedDevices:
    """Read each device of `debts` in inventory and sort the debts by the answer.

    Settled: a device inventory has no row for (issue #716: execution's teardown deletes a
    dynamic booking's devices), since it cannot be left RESERVED; and one that is not
    exclusive (RES-HOLD-2). The status it reads decides nothing: what is there when a write
    is applied does, and inventory judges that.
    """
    records = await _fetch_devices_best_effort([d.device_id for d in debts])
    judged = _OwedDevices([], [], [], not any(isinstance(r, httpx.TransportError) for r in records))
    for debt, record in zip(debts, records):
        if isinstance(record, _DeviceGoneFromInventory):
            logger.info(
                "Device %s not found in inventory during %s; dropping from release set",
                debt.device_id,
                context_label,
            )
            judged.settled.append(debt)
        elif isinstance(record, BaseException):
            logger.warning(
                "Could not fetch device %s during %s; leaving its status as it is (%s)",
                debt.device_id,
                context_label,
                failure_label(record),
                exc_info=traceback_for(record),
            )
            # Without the internal token no status is written at all, so no next try could
            # do more and the debt ends with this one (RES-HOLD-8).
            (judged.unread if settings.internal_api_token else judged.settled).append(debt)
        else:
            (judged.to_write if record.get("exclusive", True) else judged.settled).append(debt)
    return judged


async def release_owed_devices(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    device_ids: list[uuid.UUID],
    *,
    context_label: str,
) -> None:
    """Carry out what `reservation_id` still owes about `device_ids` (RES-HOLD-12, issue
    #2384): give each the status that is true of it now (`write_device_statuses`), and settle
    the debt once inventory has confirmed that. Every path that ends a hold stores the debt
    first (`owe`) and comes here, right after its commit through
    `_release_exclusive_devices_best_effort`, and again from the sweep.

    A device a reservation has by now is not released. That may be the one that owes it, put
    back to PENDING and claimed again since, or one the sweep found AVAILABLE under it.

    `db` is a session of this call's own, and holds no connection while inventory answers.
    Raises `DeviceStatusWriteFailed` when inventory did not take a write or a debt is left to
    the next try, and whatever the database raises; every debt it did not settle stays.
    """
    debts = await owed_release.read(db, reservation_id, device_ids)
    await db.commit()
    if not debts:
        return
    judged = await _judge_owed_devices(debts, context_label=context_label)
    await owed_release.settle(db, judged.settled)
    if judged.to_write:
        held = await write_device_statuses(db, [d.device_id for d in judged.to_write])
        for device_id in sorted(held, key=str):
            logger.info(
                "Reservation %s: not releasing device %s, a reservation holds it",
                reservation_id,
                device_id,
                extra={
                    "action": "release_skipped_device_held",
                    "reservation_id": str(reservation_id),
                    "device_id": str(device_id),
                },
            )
        await owed_release.settle(db, judged.to_write)
    await db.commit()
    if judged.unread:
        raise DeviceStatusWriteFailed(
            f"the release of {len(judged.unread)} device(s) is left to the next try",
            answered=judged.answered,
        )


async def owe_held_devices_shown_available(db: AsyncSession) -> None:
    """Store as owed every exclusive device that a reservation in {PENDING_PROVISION, ACTIVE}
    has and that inventory shows AVAILABLE, so that the sweep sets it RESERVED (RES-HOLD-15,
    issue #2532). A hold needs no row of its own to be remembered by: the reservation that has
    the device is one, so this asks inventory for the status of each device so held, one call
    for `HELD_DEVICES_BATCH` of them.

    It asks nobody why the status is wrong: the write of an edit was not taken, a process
    stopped before it, a write of an inventory that does not judge numbers came late, or an
    admin set AVAILABLE. A device whose write is under way right now is written once more,
    which changes nothing.

    Raises `DeviceStatusWriteFailed` at the first call without a usable answer; what the calls
    before it found is stored.
    """
    if not settings.internal_api_token:
        return
    rows = await db.execute(
        select(ReservationDevice.device_id, Reservation.id)
        .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
        .where(Reservation.status.in_(_DEVICE_HOLDING_STATUSES))
    )
    holders = {device_id: reservation_id for device_id, reservation_id in rows}
    await db.commit()
    device_ids = sorted(holders)
    for start in range(0, len(device_ids), HELD_DEVICES_BATCH):
        shown = await _devices_shown_available(device_ids[start : start + HELD_DEVICES_BATCH])
        for device_id in shown:
            logger.warning(
                "Reservation %s has device %s, which inventory shows AVAILABLE; "
                "setting it RESERVED",
                holders[device_id],
                device_id,
                extra={
                    "action": "held_device_shown_available",
                    "reservation_id": str(holders[device_id]),
                    "device_id": str(device_id),
                },
            )
        await owed_release.owe_unless_owed(db, [(holders[d], d) for d in shown])
        await db.commit()


async def _devices_shown_available(device_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Those of `device_ids` that inventory's batch read shows AVAILABLE and exclusive."""
    try:
        resp = await call_service(
            settings.inventory_service_url,
            "POST",
            "/internal/devices/batch",
            json_body={"device_ids": [str(d) for d in device_ids]},
            timeout=10.0,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
        resp.raise_for_status()
        shown = set()
        for entry in read_json_body(resp, expect=list):
            if not isinstance(entry, dict) or not _is_uuid_text(entry.get("id")):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            if entry.get("status") == "AVAILABLE" and entry.get("exclusive", True):
                shown.add(uuid.UUID(entry["id"]))
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        logger.warning(
            "Could not read the statuses of %d held device(s) (%s); the next tick reads them",
            len(device_ids),
            failure_label(exc),
            extra={"action": "held_devices_read_failed"},
            exc_info=traceback_for(exc),
        )
        answered = not isinstance(exc, httpx.TransportError)
    else:
        return [d for d in device_ids if d in shown]
    raise DeviceStatusWriteFailed("the held devices could not be read", answered=answered)


async def _release_exclusive_devices_best_effort(
    reservation_id: uuid.UUID,
    device_ids: list[uuid.UUID],
    log_action: str,
    *,
    context_label: str = "provision failure",
    user_id: uuid.UUID | None = None,
    db: AsyncSession | None = None,
) -> None:
    """The first try of a release, right after the commit that stored it as owed: one
    attempt, never raising. What it does not settle stays owed, and the sweep repeats it
    (RES-HOLD-7), so a caller waits for no retry of its own.

    `context_label` names the caller's operation in the log lines, `log_action` is the
    action of the one logged when the try fails, and `user_id`, when given, is on it. The
    transaction of `db`, a request's session, is ended first (RES-POOL-1).
    """
    if not device_ids:
        return
    if db is not None:
        await _end_read_transaction(db)
    own = AsyncSessionLocal() if db is None else AsyncSession(db.bind, expire_on_commit=False)
    try:
        async with own:
            await release_owed_devices(own, reservation_id, device_ids, context_label=context_label)
    except Exception as exc:
        extra = {
            "action": log_action,
            "reservation_id": str(reservation_id),
            "device_ids": [str(d) for d in device_ids],
        }
        if user_id is not None:
            extra["user_id"] = str(user_id)
        logger.error(
            "Reservation %s: inventory release not done for %s; the sweep repeats it (%s)",
            context_label,
            reservation_id,
            failure_label(exc),
            extra=extra,
            exc_info=traceback_for(exc),
        )


async def end_fork_and_release_devices(
    reservation_id: uuid.UUID,
    device_ids: list[uuid.UUID],
    log_action: str,
    *,
    context_label: str = "provision failure",
    user_id: uuid.UUID | None = None,
    db: AsyncSession | None = None,
) -> None:
    """What every path that ends a reservation owes after its commit, in this order (issue
    #2282, RES-HOLD-16): freeze the fork as the as-built record (ADR 0006 Decision 5), which
    gives up the ports it claims, then release the devices. So a device shown AVAILABLE has
    no port left claimed by the reservation that had it.

    Neither raises. A fork that cabling does not archive holds no device back: the release
    follows at once, and the sweep repeats each by itself. Only what is owed of `device_ids`
    is released, so nothing for a reservation that held none. The transaction of `db`, a
    request's session, is ended first (RES-POOL-1).
    """
    if db is not None:
        await _end_read_transaction(db)
    await _archive_reservation_fork_best_effort(reservation_id)
    await _release_exclusive_devices_best_effort(
        reservation_id,
        device_ids,
        log_action,
        context_label=context_label,
        user_id=user_id,
        db=db,
    )


async def _stage_start(db: AsyncSession, reservation: Reservation) -> None:
    """Stage, in the caller's transaction, the event of a booking that starts: the request
    for its instances when it has any (ADR 0004), and their result then starts it, else
    reservation.created. So the event exists iff the start committed (issue #21)."""
    if reservation.dynamic_requests:
        subject, build = "herd.reservations.provision_requested", _provision_requested_event
    else:
        subject, build = "herd.reservations.created", _reservation_created_event
    await enqueue_event(db, OutboxEvent, subject, build(reservation))


async def _start_stored_booking(db: AsyncSession, reservation: Reservation) -> bool:
    """Start a booking stored PENDING_PROVISION once nothing it waited for is left: ACTIVE,
    or still PENDING_PROVISION for its instances, with the event of its start in the same
    transaction. False, with nothing done, when a cancel took the row first.

    The transition is a compare-and-swap, the one into the same status too (issue #899): a
    cancel that committed while the create waited never gets an event, a fork, or instances
    requested for it.
    """
    target = (
        ReservationStatus.PENDING_PROVISION
        if reservation.dynamic_requests
        else ReservationStatus.ACTIVE
    )
    if not await _claim_provision_transition(db, reservation.id, target):
        return False
    if target == ReservationStatus.ACTIVE:
        # Re-read so the payload reflects the committed row (issue #899).
        await db.refresh(reservation)
    await _stage_start(db, reservation)
    await db.commit()
    await db.refresh(reservation)
    return True


async def _lost_activation_race(db: AsyncSession, reservation: Reservation) -> Reservation:
    """Clean loser path for create_reservation's status CAS (issue #899): no event, no fork,
    and the row as the winner left it.

    Nothing is taken back. The winner stored that its row's devices are owed, and gives each
    the status that is true after its commit. A write of this create with a higher number than
    the winner's has read that too, and one with a lower number changes nothing after it
    (RES-HOLD-14).
    """
    logger.warning(
        "Reservation %s left PENDING_PROVISION before it was started; not activating",
        reservation.id,
        extra={"action": "reservation_create_lost_race", "reservation_id": str(reservation.id)},
    )
    await db.refresh(reservation)
    return reservation


async def fail_before_its_start(
    db: AsyncSession,
    reservation: Reservation,
    device_ids: list[uuid.UUID],
    log_action: str,
    *,
    tell_owner: bool,
    context_label: str = "provision failure",
) -> bool:
    """End a reservation that no other service was told of as booked: FAILED, from the status
    it was read with, and `device_ids` released. False, with nothing done, when another writer
    moved the row first.

    `tell_owner` stages reservation.failed in the same transaction (issue #21), which
    notifications and webhooks deliver. Left out only where the owner has the answer of the
    request that booked it.
    """
    # Compare-and-swap (issue #899): the steps before this take seconds, and a cancel
    # committed meanwhile owns the row.
    if not await _claim_status_transition(
        db,
        reservation.id,
        (reservation.status,),
        ReservationStatus.FAILED,
        ended_at=datetime.now(timezone.utc),
    ):
        return False
    await db.refresh(reservation)
    # A terminal-transition site (ADR 0013 point 8): mark the row eligible for background
    # purpose classification in the same transaction as the FAILED write (issue #996).
    stamp_purpose_classify_requested(reservation)
    if tell_owner:
        await enqueue_event(
            db,
            OutboxEvent,
            "herd.reservations.failed",
            _reservation_failed_event(reservation),
        )
    await db.commit()
    await db.refresh(reservation)
    # A FAILED row holds nothing (RES-HOLD-1), so devices left RESERVED would be orphaned
    # and unbookable (issues #996, #1351).
    await _release_exclusive_devices_best_effort(
        reservation.id, device_ids, log_action, context_label=context_label, db=db
    )
    return True


async def _fail_create_after_its_flip(
    db: AsyncSession,
    reservation: Reservation,
    device_ids: list[uuid.UUID],
    user_id: uuid.UUID,
    exc: Exception,
) -> bool:
    """End a create whose exclusive devices, `device_ids`, inventory did not set RESERVED:
    the row lands FAILED with its event, the signal that provisioning gave up (issue #33),
    and they are released. False, with nothing done, when a cancel took the row first.
    """
    if not await fail_before_its_start(
        db, reservation, device_ids, "reservation_provision_revert_failed", tell_owner=True
    ):
        return False
    logger.error(
        "Reservation provisioning failed: %s",
        reservation.id,
        extra={
            "action": "reservation_provision_failed",
            "reservation_id": str(reservation.id),
            "user_id": str(user_id),
        },
        exc_info=traceback_for(exc),
    )
    return True


async def _keep_if_its_topology_stays(db: AsyncSession, reservation: Reservation) -> bool:
    """Ask cabling whether the topology of a booking just stored is still there, and refuse the
    booking when it is not or cabling does not say: the row is taken back and TopologyGone or
    UpstreamUnavailable raised (RES-TOPO-10). A booking without a topology asks nothing.

    False when cabling did not say and another writer has moved the row to a live status
    meanwhile, which is the sweep: it asks for itself (`_activate_pending_reservation`), and
    the booking is its to start or to end.
    """
    if reservation.topology_id is None:
        return True
    topology_id = reservation.topology_id
    await _end_read_transaction(db)
    if not db.is_active:
        # The connection was lost since the row was committed. The booking is not at its end,
        # so unlike the other callers this one goes on, on a new connection.
        await db.rollback()
        await db.refresh(reservation)
        await _end_read_transaction(db)
    try:
        await require_stored_topology(topology_id)
    except (TopologyGone, UpstreamUnavailable) as exc:
        # It stages no event: the caller is told by the answer, and no other service was told
        # that it was booked. The sweep sets a device RESERVED that it finds AVAILABLE under a
        # row that holds it (RES-HOLD-15), so what the claim owes is released all the same.
        taken_back = await fail_before_its_start(
            db,
            reservation,
            list(reservation.device_ids),
            "reservation_take_back_release_failed",
            tell_owner=False,
            context_label="refused booking",
        )
        logger.warning(
            "Reservation %s refused after it was stored: %s",
            reservation.id,
            "its topology was deleted" if isinstance(exc, TopologyGone) else failure_label(exc),
            extra={
                "action": "reservation_refused_for_its_topology",
                "reservation_id": str(reservation.id),
                "topology_id": str(topology_id),
                "taken_back": taken_back,
            },
        )
        if taken_back or isinstance(exc, TopologyGone):
            raise
        await db.refresh(reservation)
        if reservation.status in _TERMINAL_STATUSES:
            raise
        return False
    return True


async def _make_fork_of_started_booking(db: AsyncSession, reservation: Reservation) -> None:
    """Create the editable per-reservation fork in cabling when the booking is ACTIVE
    (issue #25). Best-effort: a fork-create failure must not strand the provisioned
    reservation, so this never raises. Skipped when there is no parent topology and no
    instance (Case A lazy-create). A dynamic-carrying reservation is still
    PENDING_PROVISION when it is booked; the provision-result callback calls this when it
    activates."""
    if reservation.status != ReservationStatus.ACTIVE:
        return
    # The fork create stores its outcome in sessions of its own (issue #2013).
    await _end_read_transaction(db)
    await _create_reservation_fork_best_effort(
        reservation.id,
        reservation.topology_id,
        created_by=str(reservation.user_id),
        holds_instances=bool(reservation.dynamic_requests),
    )


def _starts_later(data: ReservationCreate) -> bool:
    """Whether the booking is scheduled, not started: its start_time is more than the
    start-grace ahead of now. Within the grace (the same "start now" tolerance the request
    validator allows for past skew) it is immediate, so a start-now click is not made to
    wait for the next activation tick."""
    ahead = data.start_time - datetime.now(timezone.utc)
    return ahead.total_seconds() > settings.reservation_start_grace_seconds


def _status_to_store(*, is_future: bool, waits: bool) -> ReservationStatus:
    """The status a booking is stored with. A scheduled one is PENDING: it holds the window
    (the row is visible to _check_conflicts), and the activation cycle does the rest at
    start_time. One that starts now is ACTIVE at once only when it waits for nothing. Dynamic
    requests are waited for too: the provision-result callback activates it (ADR 0004)."""
    if is_future:
        return ReservationStatus.PENDING
    return ReservationStatus.PENDING_PROVISION if waits else ReservationStatus.ACTIVE


async def create_reservation(
    db: AsyncSession,
    data: ReservationCreate,
    user_id: uuid.UUID,
    token: str,
    username: str = "",
) -> Reservation:
    # 0. Validate the purpose category against the configured taxonomy (issue
    # #646 phase 1) before doing any inventory work, so a bad value fails fast.
    validate_purpose_category(data.purpose_category)

    # 1. Fetch all devices from inventory (concurrently)
    try:
        devices = await _fetch_devices(data.device_ids, token)
    except (ValueError, UpstreamAnswerUnusable):
        raise
    except Exception as exc:
        raise unreachable("inventory", exc) from exc

    # 2. Derive topology_type. A dynamic-only booking has no physical devices to
    # read it from, so it is CLOUD by construction (ADR 0004 materializes dynamic
    # instances as CLOUD inventory devices); issue #274. With physical devices the
    # existing all-or-nothing uniformity rule stands.
    topology_type = TopologyType(_shared_topology_type(devices) or TopologyType.CLOUD)

    # 2b. Judge the referenced topology, if any, against this booking.
    judged_version = await _judge_booked_topology(data)

    # 2c. Validate dynamic requests against inventory (ADR 0004): every
    # template must exist and be a dynamic template. Reservations without
    # dynamic requests are unaffected.
    has_dynamic = bool(data.dynamic_requests)
    if has_dynamic:
        await _validate_dynamic_requests(data.dynamic_requests, token)

    exclusive_ids = {str(d["id"]) for d in devices if d.get("exclusive", True)}

    # A scheduled booking is created PENDING and provisioned by the expiration task at
    # start_time (issue #132), so none of the immediate-provisioning steps below run now.
    # Asked once: a second reading of the clock could answer otherwise.
    is_future = _starts_later(data)

    # 3. Check current availability for an immediate ("start now") booking only:
    #    exclusive devices must be AVAILABLE, non-exclusive accept AVAILABLE/RESERVED.
    #    A future booking is gated solely by time-window conflict detection (step 5),
    #    not by what the devices happen to be doing right now, so it can reserve a
    #    device that is busy now but free in the requested window.
    if not is_future:
        _refuse_unavailable_devices(devices, exclusive_ids)

    # 4 and 5. Lock every requested device, then check time-window conflicts (only
    # for exclusive devices), through the one gate every booking writer passes. An
    # instance device of another live booking is held by it from the moment it
    # exists (RES-CONFLICT-9).
    claims = [
        WindowClaim(
            data.device_ids,
            data.start_time,
            data.end_time,
            exclusive_ids,
            instance_request_ids=_instance_request_ids(devices),
            # The read above refuses a create that names a device it did not answer.
            answered_device_ids={str(d) for d in data.device_ids},
        )
    ]
    await _claim_device_windows(db, claims)

    # 6. Create reservation as PENDING_PROVISION and commit. The row is visible to
    #    _check_conflicts (step 5 in concurrent creates) immediately, which closes the
    #    double-booking race while we talk to inventory below.
    exclusive_uuid_ids = [d for d in data.device_ids if str(d) in exclusive_ids]
    # What a booking that starts now has to wait for before it may start: the flip of its
    # exclusive devices, and cabling's answer that its topology stays (RES-TOPO-10).
    waits = bool(exclusive_uuid_ids) or data.topology_id is not None
    initial_status = _status_to_store(is_future=is_future, waits=waits or has_dynamic)
    booked_at = datetime.now(timezone.utc)
    reservation = Reservation(
        user_id=user_id,
        owner_name=username,
        topology_id=data.topology_id,
        booked_topology_version_id=_version_to_book(judged_version, initial_status),
        topology_type=topology_type,
        purpose=data.purpose,
        purpose_category=data.purpose_category,
        purpose_category_set_by=user_id if data.purpose_category is not None else None,
        purpose_category_set_at=booked_at if data.purpose_category is not None else None,
        start_time=data.start_time,
        end_time=data.end_time,
        status=initial_status,
        # The provisioning backstops' clock (issue #997), set in the same INSERT
        # that enters PENDING_PROVISION.
        provision_started_at=(
            booked_at if initial_status == ReservationStatus.PENDING_PROVISION else None
        ),
    )
    reservation.add_devices(data.device_ids, _device_names(devices))
    reservation.dynamic_requests = [
        ReservationDynamicRequest(template_id=req.template_id) for req in data.dynamic_requests
    ]
    db.add(reservation)
    # The cascaded reservation_devices rows flush in this same commit, so the
    # PENDING_PROVISION reservation and its device memberships become visible
    # together: exactly what _check_conflicts needs to reject a concurrent create.
    if not is_future and not waits:
        # Nothing to wait for, so the start is staged atomically with the booking (issue
        # #21). With exclusive devices or a topology it is staged only once the flip and
        # cabling's answer below are in, so execution never creates instances for a booking
        # that is about to land in FAILED. flush() first to populate the python-side uuid
        # default used in the payload and to materialize the device memberships.
        await db.flush()
        # A dynamic-only booking (empty device_ids) never populated the `devices`
        # collection in-memory, so refresh it before the payload builder reads the
        # device_ids association proxy: an unloaded selectin collection would
        # otherwise lazy-load in the sync builder and raise MissingGreenlet (#274).
        # A booking with physical devices already has the collection materialized by
        # `add_devices`, so it needs no refresh.
        if not data.device_ids:
            await db.refresh(reservation)
        await _stage_start(db, reservation)
    await db.commit()
    # expire_on_commit=False keeps the eager-loaded devices collection populated
    # across the commit; a full refresh reloads the scalar columns.
    await db.refresh(reservation)

    logger.info(
        "Reservation created: %s",
        reservation.id,
        extra={
            "action": "reservation_create",
            "reservation_id": str(reservation.id),
            "user_id": str(user_id),
            "initial_status": initial_status.value,
        },
    )
    # Nothing is done for a booking before its topology is known to stay.
    if not await _keep_if_its_topology_stays(db, reservation):
        return reservation

    # Scheduled-future booking: stop here. No inventory flip, no fork, no
    # reservation.created. The expiration task's activation cycle runs all of
    # that when start_time arrives (issue #132). The committed hold is reported on
    # as the last step (RES-CONFLICT-10).
    if is_future:
        await _report_overlaps_after_exclusive_flip(
            db, reservation.id, claims, _exclusive_read_with_token(token)
        )
        return reservation

    # 7. Mark exclusive devices as RESERVED in inventory with retry; non-exclusive
    #    devices stay AVAILABLE so no inventory call is needed. On exhausted retries
    #    the reservation is flipped to FAILED and a reservation.failed event is
    #    staged in the same transaction (issue #33).
    if exclusive_uuid_ids:
        # One all-or-nothing batch (issue #1351): after it either every exclusive
        # device is RESERVED or none changed, so no attempt leaves a partial flip.
        try:
            await reserve_devices(db, exclusive_uuid_ids)
        except Exception as exc:
            if not await _fail_create_after_its_flip(
                db, reservation, exclusive_uuid_ids, user_id, exc
            ):
                return await _lost_activation_race(db, reservation)
            raise UpstreamUnavailable(INVENTORY_RESERVE_FAILED) from exc

    if waits and not await _start_stored_booking(db, reservation):
        return await _lost_activation_race(db, reservation)

    # 8. A started booking gets its fork in cabling.
    await _make_fork_of_started_booking(db, reservation)

    # 9. The last step, after every step this create owes: the devices read as shared
    #    before the lock are read again and a hold over another reservation's on one
    #    made exclusive since is reported (RES-CONFLICT-10). A create that ended FAILED
    #    or lost its activation to a cancel returned above: its row holds nothing.
    await _report_overlaps_after_exclusive_flip(
        db, reservation.id, claims, _exclusive_read_with_token(token)
    )
    return reservation


CLAIM_TERMINAL_NEEDS_ENDED_AT = "a transition into a terminal status needs ended_at"
CLAIM_LIVE_TAKES_NO_ENDED_AT = "only a transition into a terminal status takes ended_at"


async def _claim_status_transition(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    expected: Iterable[ReservationStatus],
    new_status: ReservationStatus,
    *,
    ended_at: datetime | None = None,
) -> bool:
    """Compare-and-swap a reservation's status (issues #276, #897, #898, #899).

    Every reservation status transition is a compare-and-swap on the status it
    expects to leave: a conditional UPDATE ... WHERE id = :id AND status IN
    (:expected) whose rowcount decides which writer performs the side effects
    (event staging, inventory flips, fork calls). Returns True iff this call
    performed the transition; a False return is the loser and MUST be a clean
    no-op (no event, no inventory flip, no fork call, no teardown).

    Why it is needed: the paths that move a row read its status, do slow work
    (inventory HTTP calls take seconds), and then write. An ORM attribute set
    writes an UPDATE keyed by id alone, so a writer that lost the race to a
    concurrent cancel, release, callback, or backstop would overwrite the
    winner's terminal status and stage a second, contradictory event. Under
    READ COMMITTED a concurrent second UPDATE blocks on the winner's row lock
    and then re-evaluates the predicate, so exactly one writer sees rowcount 1.

    synchronize_session is off, so a lost CAS never mutates the caller's
    in-memory object; a winner re-reads via db.refresh where it needs the new
    status. A conditional UPDATE is enforceable on both Postgres and the
    in-memory SQLite used by unit tests, where SELECT ... FOR UPDATE is a silent
    no-op.

    The real end (issue #1938, RES-STATUS-4): a claim into COMPLETED, CANCELLED, or
    FAILED must pass `ended_at`, the clock its caller read before the claim, and
    the same UPDATE writes it beside the status; a claim into any other status
    must not pass it and writes none. Either mistake raises ValueError before any
    statement is sent. This is the one writer of `ended_at`, so a lost claim
    writes nothing and a terminal row, which no claim matches again, keeps the
    value its winning transition wrote.

    What it leaves owed (issue #2384, RES-HOLD-12): a claim out of a status that holds
    devices into one that holds none stores, in the same transaction, that the release of
    the row's devices is owed. Always, whatever the caller knows of its own writes: a
    release settled because this row had a device relies on it.
    """
    expected = tuple(expected)
    values: dict[str, object] = {"status": new_status}
    if new_status in _TERMINAL_STATUSES:
        if ended_at is None:
            raise ValueError(CLAIM_TERMINAL_NEEDS_ENDED_AT)
        values["ended_at"] = ended_at
    elif ended_at is not None:
        raise ValueError(CLAIM_LIVE_TAKES_NO_ENDED_AT)
    result = await db.execute(
        update(Reservation)
        .where(
            Reservation.id == reservation_id,
            Reservation.status.in_(expected),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return False
    held = not set(expected).isdisjoint(_DEVICE_HOLDING_STATUSES)
    if held and new_status not in _DEVICE_HOLDING_STATUSES:
        await owed_release.owe(db, reservation_id)
    return True


async def _claim_provision_transition(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    new_status: ReservationStatus,
    *,
    ended_at: datetime | None = None,
) -> bool:
    """Atomically move a reservation out of PENDING_PROVISION (issue #276).

    A thin wrapper over _claim_status_transition with the expected set fixed to
    {PENDING_PROVISION}: of the writers that can leave this state (the
    provision-result callback, the expiration task's timeout backstops, and the
    create and scheduled activation paths), exactly one finds the row still
    PENDING_PROVISION and performs the transition. `ended_at` is passed through
    unchanged: required for FAILED, refused for any other target.
    """
    return await _claim_status_transition(
        db, reservation_id, (ReservationStatus.PENDING_PROVISION,), new_status, ended_at=ended_at
    )


_PROVISION_ERROR_FORM = re.compile(r"provisioning failed: ([A-Za-z_][A-Za-z0-9_]{0,99})")


def _provision_error_class(error: object) -> str | None:
    """The class name in a provision-result `error` of execution's documented form,
    `provisioning failed: <ClassName>`, else None (any other text is not logged)."""
    if not isinstance(error, str):
        return None
    match = _PROVISION_ERROR_FORM.fullmatch(error)
    return match.group(1) if match else None


async def apply_provision_result(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    *,
    succeeded: bool,
    device_ids: list[uuid.UUID],
    error: str | None = None,
) -> tuple[Reservation | None, bool]:
    """Apply the execution service's provision-result callback (ADR 0004).

    Returns (reservation, applied). None means the reservation does not exist.
    applied=False means the callback was a no-op: only a reservation still in
    PENDING_PROVISION transitions, so a duplicate callback, or one arriving
    after the timeout backstop failed the reservation or the user cancelled it,
    never resurrects or re-transitions the row.

    Success attaches the materialized device ids, activates, and stages the
    existing reservation.created event, so physical L1/L2/L3 provisioning and
    notifications run exactly as today, after the dynamic devices exist; the
    editable fork is created best-effort like every other activation path.
    Failure lands FAILED and stages reservation.failed, whose execution-side
    consumer owns dynamic-instance teardown; the exclusive physical devices are
    released back to AVAILABLE here (the create path's orphaned-RESERVED
    discipline).

    Attaching is a booking write (RES-CONFLICT-4, RES-DYN-11, issue #1964): before
    its status claim, a success with device ids reads which of them are exclusive
    and each one's dynamic-request id (the internal route, `_judged_as_system`; a
    device it cannot read is judged exclusive with no request id) and passes the
    one gate, `_claim_device_windows`, with the reported ids over the reservation's
    window, the reservation itself excluded, and those request ids. The device locks
    come before the row lock the status claim takes. A reported device another
    reservation in RES-CONFLICT-1's statuses holds over an overlapping window, in
    the ledger or because the device's request id names one of that reservation's
    dynamic requests (RES-CONFLICT-9), turns the success into the failure branch:
    FAILED, nothing attached, reservation.failed staged (so execution tears the
    instances down), the physical devices released, the fork archived, and
    `reservation_provision_result_conflict` logged; the answer is applied=True with
    status FAILED. Under RES-CONFLICT-9 no booking writer can commit a ledger hold of
    an instance device once it exists, so the ledger case is the backstop for one
    committed before that rule shipped.

    The report of RES-CONFLICT-10 is the success branch's last step, after the fork.
    """
    reservation = await db.get(Reservation, reservation_id)
    if reservation is None:
        return None, False
    if reservation.status != ReservationStatus.PENDING_PROVISION:
        # Already terminal: a duplicate or late callback, a user cancel, or the
        # timeout backstop that already moved the row on. No transition, no event.
        return reservation, False

    claims: list[WindowClaim] = []
    conflict: WindowConflict | None = None
    attach = list(dict.fromkeys(device_ids)) if succeeded else []
    names: dict[uuid.UUID, str] = {}
    if attach:
        # Every HTTP call before the gate, which holds the device locks to the commit.
        exclusive_now, unread, request_ids, names = await _judged_as_system(attach)
        claims = [
            WindowClaim(
                attach,
                to_utc_instant(reservation.start_time),
                to_utc_instant(reservation.end_time),
                exclusive_now | unread,
                exclude_id=reservation.id,
                window_label="reservation's window",
                instance_request_ids=request_ids,
                answered_device_ids=set(),  # read as the system; no user is answered
            )
        ]
        try:
            await _claim_device_windows(db, claims)
        except WindowConflict as exc:
            conflict = exc

    activate = succeeded and conflict is None
    target = ReservationStatus.ACTIVE if activate else ReservationStatus.FAILED
    # Compare-and-swap the transition (issue #276). If the timeout backstop (or a
    # concurrent callback) committed a terminal status between the db.get above
    # and here, this claim matches zero rows and we lose: reload the winner's
    # status and no-op with applied=False, emitting no event and touching no
    # devices, so we never resurrect or double-transition the row. A failure is
    # terminal and records the callback's clock as the real end (RES-STATUS-4).
    if not await _claim_provision_transition(
        db,
        reservation_id,
        target,
        ended_at=None if activate else datetime.now(timezone.utc),
    ):
        # Ends the transaction, so the device locks the gate took are let go now.
        await db.rollback()
        await db.refresh(reservation)
        return reservation, False

    if activate:
        # Identity is the UUID, never its spelling (issue #1552): the request
        # schema parses each id, so two spellings of one id, or a spelling of an
        # id the row already holds, attach it at most once.
        reservation.add_devices(attach, names)
        # The CAS already wrote ACTIVE; stage reservation.created in the same
        # transaction so the event commits atomically with the transition.
        await enqueue_event(
            db,
            OutboxEvent,
            "herd.reservations.created",
            _reservation_created_event(reservation),
        )
        await db.commit()
        await db.refresh(reservation)
        logger.info(
            "Reservation activated by provision result: %s",
            reservation_id,
            extra={
                "action": "reservation_provision_result_success",
                "reservation_id": str(reservation_id),
            },
        )
        await _make_fork_of_started_booking(db, reservation)
        # The last step, after the fork: the devices read as shared before the lock,
        # read again now the attachment is committed (RES-CONFLICT-10).
        await _report_overlaps_after_exclusive_flip(
            db, reservation.id, claims, _exclusive_read_as_system
        )
        return reservation, True

    # The CAS already wrote FAILED; stage reservation.failed in the same
    # transaction so the event commits atomically with the transition. Also
    # stamp the purpose-classification marker in this transaction (issue #646
    # phase 2, ADR 0013 point 8): one of the terminal-transition sites listed in
    # stamp_purpose_classify_requested's docstring.
    stamp_purpose_classify_requested(reservation)
    await enqueue_event(
        db,
        OutboxEvent,
        "herd.reservations.failed",
        _reservation_failed_event(reservation),
    )
    await db.commit()
    await db.refresh(reservation)
    if conflict is not None:
        # Ids only: the devices refused and the reservations holding them.
        logger.error(
            "Reservation %s failed by its provision result: %d reported device(s) are "
            "held by another reservation over its window",
            reservation_id,
            len(conflict.conflicts),
            extra={
                "action": "reservation_provision_result_conflict",
                "reservation_id": str(reservation_id),
                "device_ids": [str(h.device_id) for h in conflict.conflicts],
                "holder_reservation_ids": sorted(
                    {
                        str(holder)
                        for held in conflict.conflicts
                        for run in held.busy
                        for holder in run.reservation_ids
                    }
                ),
            },
        )
    else:
        # Execution's `error` is logged only as the class name its documented form
        # carries (`provisioning failed: <ClassName>`), never as the text it sent.
        error_class = _provision_error_class(error)
        logger.error(
            "Reservation failed by provision result: %s (%s)",
            reservation_id,
            error_class or "no class name reported",
            extra={
                "action": "reservation_provision_result_failed",
                "reservation_id": str(reservation_id),
                "error_class": error_class,
            },
        )
    # The fork is archived on failure too: it captures intended wiring regardless of the
    # provisioning outcome. The success branch does NOT archive: it activates and
    # (re)creates the fork.
    await end_fork_and_release_devices(
        reservation.id,
        list(reservation.device_ids),
        "reservation_provision_failed_release",
        db=db,
    )
    return reservation, True


# Sortable fields for the reservations list (issue #844): an explicit allowlist,
# enforced at the router boundary by a Literal query param (an out-of-list value
# 422s before it ever reaches this module). The router also resolves the caller's
# visibility (the `all` gate, and the owner filter below) before any of these
# functions run, so a sort can never surface a row the caller could not already see.
_SORTABLE_FIELDS = {
    "start_time": Reservation.start_time,
    "end_time": Reservation.end_time,
    "status": Reservation.status,
    "purpose_category": Reservation.purpose_category,
    "user_id": Reservation.user_id,
    "created_at": Reservation.created_at,
}

# Today's ordering, unchanged: newest created first. Kept as the default for
# both sort_by and sort_dir so an existing caller that never sends either param
# sees the exact same order it always has.
DEFAULT_RESERVATION_SORT_BY = "created_at"
DEFAULT_RESERVATION_SORT_DIR = "desc"


def _reservation_order_by(sort_by: str, sort_dir: str):
    """Build the ORDER BY clause for the reservations list.

    Always tiebreaks on Reservation.id (bare column, i.e. ascending) after the
    requested primary field, regardless of the primary field's own direction.
    Without a tiebreak, rows that tie on the primary field (two reservations
    created in the same instant, sharing a status, etc.) have no defined
    relative order, so the same query re-run mid-pagination (or a second page
    of the same request) can duplicate or skip a row. The id tiebreak is
    arbitrary but stable, which is all pagination needs. This is a new
    guarantee: the previous single-key `created_at.desc()` order had the same
    tie-ordering gap, just narrower (only exact-timestamp ties), so the
    default's *row order* is unchanged while previously-undefined ties are now
    deterministic.
    """
    column = _SORTABLE_FIELDS[sort_by]
    if sort_by == "status":
        # Issue #902: on Postgres the column is a native enum, which sorts in
        # storage order (declaration order, or a different order on a stack
        # migrated in place by ADD VALUE). Cast so every dialect sorts
        # alphabetically by the status name, as the SQLite VARCHAR column does.
        column = cast(column, String)
    primary = column.asc() if sort_dir == "asc" else column.desc()
    return primary, Reservation.id


# The purpose_category filter value that selects rows with NO category (issue #959).
# A configured category literally named "none" would be shadowed by this sentinel;
# the default taxonomy has no such entry.
PURPOSE_CATEGORY_NONE = "none"

# A search term is also tried as a reservation id prefix (issue #959) when, with any
# hyphens removed, it is at least this many hex digits: the 8-character short form the
# list shows, or any longer prefix up to the full id. Shorter hex-looking words ("bad",
# "face") stay purpose-only so a plain word search does not pull in random ids.
ID_PREFIX_MIN_HEX = 8
_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class ReservationListFilters:
    """Optional narrowing for the reservations list (issue #959).

    Every field is ANDed onto the statement AFTER the caller's visibility clause
    (the owner filter, or none for the admin all-view), so a filter can only shrink
    the row set the caller may already see. Time bounds are half-open: an `*_after`
    bound is inclusive (>=) and a `*_before` bound is exclusive (<), so the three
    period views upcoming, current, and past partition the rows at one instant.
    """

    search: str | None = None
    statuses: tuple[ReservationStatus, ...] = ()
    purpose_category: str | None = None
    starts_after: datetime | None = None
    starts_before: datetime | None = None
    ends_after: datetime | None = None
    ends_before: datetime | None = None
    # Exact ids (issue #2164, RES-LIST-16): only rows whose id is one of these.
    ids: tuple[uuid.UUID, ...] = ()


def _id_prefix_term(term: str) -> str | None:
    """Return the hyphen-free lowercase hex prefix `term` names, else None."""
    compact = term.replace("-", "").lower()
    if len(compact) < ID_PREFIX_MIN_HEX or len(compact) > 32:
        return None
    if not set(compact) <= _HEX_DIGITS:
        return None
    return compact


def _apply_list_filters(stmt, filters: ReservationListFilters | None):
    if filters is None:
        return stmt
    term = (filters.search or "").strip()
    if term:
        # icontains renders ILIKE on Postgres and lower(x) LIKE lower(y) on SQLite;
        # autoescape makes % and _ in the term literal on both.
        clause = Reservation.purpose.icontains(term, autoescape=True)
        prefix = _id_prefix_term(term)
        if prefix is not None:
            # The id column is a native uuid on Postgres (text form hyphenated) and a
            # 32-char hex string on SQLite; stripping hyphens gives the same text on
            # both, and the prefix is pure hex so it carries no LIKE metacharacter.
            id_text = func.replace(cast(Reservation.id, String), "-", "")
            clause = or_(clause, id_text.like(prefix + "%"))
        stmt = stmt.where(clause)
    if filters.ids:
        # Equality on the id column, never a text match: a row is kept only when its
        # id is exactly one named (RES-LIST-16).
        stmt = stmt.where(Reservation.id.in_(set(filters.ids)))
    if filters.statuses:
        stmt = stmt.where(Reservation.status.in_(filters.statuses))
    if filters.purpose_category == PURPOSE_CATEGORY_NONE:
        stmt = stmt.where(Reservation.purpose_category.is_(None))
    elif filters.purpose_category is not None:
        stmt = stmt.where(Reservation.purpose_category == filters.purpose_category)
    if filters.starts_after is not None:
        stmt = stmt.where(Reservation.start_time >= filters.starts_after)
    if filters.starts_before is not None:
        stmt = stmt.where(Reservation.start_time < filters.starts_before)
    if filters.ends_after is not None:
        stmt = stmt.where(Reservation.end_time >= filters.ends_after)
    if filters.ends_before is not None:
        stmt = stmt.where(Reservation.end_time < filters.ends_before)
    return stmt


async def list_user_reservations(
    db: AsyncSession,
    user_id: uuid.UUID,
    skip: int = 0,
    limit: int = 50,
    sort_by: str = DEFAULT_RESERVATION_SORT_BY,
    sort_dir: str = DEFAULT_RESERVATION_SORT_DIR,
    filters: ReservationListFilters | None = None,
) -> tuple[list[Reservation], int]:
    stmt = select(Reservation).where(Reservation.user_id == user_id)
    stmt = _apply_list_filters(stmt, filters).order_by(*_reservation_order_by(sort_by, sort_dir))
    return await paginate(db, stmt, skip=skip, limit=limit)


async def list_all_reservations(
    db: AsyncSession,
    skip: int = 0,
    limit: int = 50,
    sort_by: str = DEFAULT_RESERVATION_SORT_BY,
    sort_dir: str = DEFAULT_RESERVATION_SORT_DIR,
    filters: ReservationListFilters | None = None,
) -> tuple[list[Reservation], int]:
    """Return every reservation across all users, paginated (issue #340).

    Admin-only: the router gates the caller's role before invoking this, so the
    owner filter that list_user_reservations applies is deliberately absent here.
    Ordering mirrors list_user_reservations (same default, same allowlist, same
    id tiebreak) so the admin and self views paginate identically.
    """
    stmt = _apply_list_filters(select(Reservation), filters)
    stmt = stmt.order_by(*_reservation_order_by(sort_by, sort_dir))
    return await paginate(db, stmt, skip=skip, limit=limit)


async def list_calendar_reservations(
    db: AsyncSession,
    range_start: datetime,
    range_end: datetime,
    status_filter: list[ReservationStatus] | None = None,
    device_id: uuid.UUID | None = None,
    visible_device_ids: set[str] | None = None,
) -> list[Reservation]:
    """Return all reservations overlapping the given time range (cross-user).
    If visible_device_ids is provided, only include reservations where ALL devices are visible.

    Raises ValueError (422 at the router) when the requested window's span
    exceeds calendar_max_span_days (issue #315): the endpoint has no LIMIT and
    no pagination, so an unbounded client-controlled window would otherwise
    load and hold an unbounded result set in memory. 0 disables the cap.
    """
    max_span_days = settings.calendar_max_span_days
    if max_span_days > 0 and (range_end - range_start) > timedelta(days=max_span_days):
        raise ValueError(
            f"Calendar window cannot exceed {max_span_days} days "
            f"(requested {range_start.isoformat()} to {range_end.isoformat()})"
        )

    query = select(Reservation).where(
        and_(
            Reservation.start_time < range_end,
            Reservation.end_time > range_start,
        )
    )
    if status_filter:
        query = query.where(Reservation.status.in_(status_filter))

    # Device filters as indexed EXISTS subqueries over reservation_devices.
    # Portable across Postgres and SQLite, so there is no dialect split.
    if device_id is not None:
        query = query.where(
            exists().where(
                and_(
                    ReservationDevice.reservation_id == Reservation.id,
                    ReservationDevice.device_id == device_id,
                )
            )
        )

    if visible_device_ids is not None:
        if not visible_device_ids:
            # The user can see no devices, so no reservation has all-visible devices.
            query = query.where(false())
        else:
            visible_uuids = [uuid.UUID(v) for v in visible_device_ids]
            # Include a reservation only when NO device on it falls outside the
            # visible set (i.e. device_ids is a subset of visible_device_ids).
            query = query.where(
                ~exists().where(
                    and_(
                        ReservationDevice.reservation_id == Reservation.id,
                        ReservationDevice.device_id.notin_(visible_uuids),
                    )
                )
            )

    query = query.order_by(Reservation.start_time.asc())

    result = await db.execute(query)
    return list(result.scalars().all())


async def get_reservation(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID
) -> Reservation | None:
    result = await db.execute(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_reservation_owned_or_admin(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID, *, is_admin: bool
) -> Reservation | None:
    """Load a reservation for its owner, or for an admin over any owner.

    The ONE answer to "may this caller act on this reservation" for every route that
    lets an admin act on another user's reservation (issue #2164): the edit (PATCH),
    the release, the cancel, the fork and wiring routes, the cable far-end names, and
    the activity read. The owner-filtered load comes first, so an owner's own action
    is unchanged; only when it misses and the caller is an admin or superadmin is the
    row loaded by id alone. A caller who is neither misses and gets None, which every
    route answers with the 404 an unknown id gets, never a 403 that would tell them
    the reservation exists.

    The one route an admin may use on another user's reservation that does not load
    through here is `PATCH /{id}/purpose-category` (`set_purpose_category`): it loads
    by id alone and answers anyone who is neither the owner nor an admin with its own
    403, by RES-PURPOSE-2.
    """
    reservation = await get_reservation(db, reservation_id, user_id)
    if reservation is None and is_admin:
        result = await db.execute(select(Reservation).where(Reservation.id == reservation_id))
        reservation = result.scalar_one_or_none()
    return reservation


async def reservations_by_ids(
    db: AsyncSession, reservation_ids: set[uuid.UUID]
) -> dict[uuid.UUID, Reservation]:
    """The reservations among `reservation_ids` that exist, by id, whoever owns
    them; an id with no row is left out. The caller decides what of each one a
    caller may see (issue #2068: the port-claim 409 names a holder only under the
    calendar's visibility rule)."""
    if not reservation_ids:
        return {}
    result = await db.execute(select(Reservation).where(Reservation.id.in_(reservation_ids)))
    return {r.id: r for r in result.scalars().all()}


class ReservationStatusChanged(LookupError):
    """A PATCH lost its status guard to a concurrent transition (issue #994).

    The edit read the row in `observed`, did its checks (seconds of inventory and
    cabling HTTP), and found at commit that a cancel, release, auto-complete, or
    the sweep's activation claim had moved the row on. Nothing of the edit is kept:
    no device-set change, no event, no inventory write. A LookupError, so the
    router answers 409 like every other "the state moved under you" refusal.
    """

    def __init__(self, observed: ReservationStatus, current: ReservationStatus | None):
        self.observed = observed
        self.current = current
        now = current.value if current is not None else "gone"
        super().__init__(
            f"Reservation changed status during the update ({observed.value} to {now}); "
            "nothing was changed"
        )


# The editor compares this sentence to offer a retry (frontend `deviceSetAfterSave.ts`).
RESERVATION_CHANGED_DURING_EDIT = (
    "Reservation was changed by another edit during the update; nothing was changed"
)

# RES-PATCH-7's owner rule (issue #2164): an admin's PATCH of another user's
# reservation adds only devices that reservation's owner can see.
OWNER_CANNOT_SEE_ADDED_DEVICES = (
    "The reservation's owner does not have access to one or more of the devices being added"
)
OWNER_VISIBILITY_UNAVAILABLE = (
    "Could not verify the reservation owner's device access; the reservation was not "
    "changed. Retry the request."
)

# Reads the device ids a user can see (`_fetch_visible_device_ids_strict` in the
# router), raising when inventory cannot answer.
OwnerVisibleDeviceIds = Callable[[uuid.UUID], Awaitable[set[str]]]


class AddedDevicesNotVisibleToOwner(Exception):
    """An admin's PATCH of another user's reservation names an added device the
    owner cannot see (RES-PATCH-7, issue #2164); the router answers 403."""

    def __init__(self) -> None:
        super().__init__(OWNER_CANNOT_SEE_ADDED_DEVICES)


# Reads the device ids the caller can see (the router's `_fetch_visible_device_ids`), None
# when inventory cannot answer.
CallerVisibleDeviceIds = Callable[[], Awaitable[set[str] | None]]


class AddedDevicesNotVisible(Exception):
    """A regular user's PATCH adds a device they cannot see, or that does not exist
    (RES-PATCH-7); the router answers 403 without naming it."""


class OwnerVisibilityUnavailable(Exception):
    """The owner's role or device visibility could not be read for an admin's edit of
    their reservation, so the add is refused (RES-PATCH-7, issue #2164) and the
    owner-device-access route has no answer (RES-PATCH-16); the router answers 503."""

    def __init__(self) -> None:
        super().__init__(OWNER_VISIBILITY_UNAVAILABLE)


# The bound on auth's admin list read for another user's reservation (RES-PATCH-7,
# RES-PATCH-16).
OWNER_ROLE_READ_TIMEOUT_SECONDS = 5.0


async def _owner_is_admin(owner_id: uuid.UUID) -> bool:
    """Whether the reservation's owner is an active admin or superadmin, read from
    auth's `GET /internal/admins` with the internal token (the one cross-service
    answer to "which users are admins", which notifications' admin fan-out reads
    too), raising `OwnerVisibilityUnavailable` when that cannot be answered (no
    token, a transport error, a non-200, or a body that is not a list of ids).
    """
    if not settings.internal_api_token:
        logger.warning(
            "No internal token configured; the owner's role cannot be read",
            extra={"action": "owner_role_unavailable", "reason": "no_token"},
        )
        raise OwnerVisibilityUnavailable()
    try:
        resp = await call_service(
            settings.auth_service_url,
            "GET",
            "/internal/admins",
            timeout=OWNER_ROLE_READ_TIMEOUT_SECONDS,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "auth's admin list could not be read for an admin's edit of another's reservation",
            extra={"action": "owner_role_unavailable", "reason": failure_label(exc)},
        )
        raise OwnerVisibilityUnavailable() from None
    if resp.status_code != 200:
        logger.warning(
            "auth's admin list answered %s for an admin's edit of another's reservation",
            resp.status_code,
            extra={"action": "owner_role_unavailable", "reason": "status"},
        )
        raise OwnerVisibilityUnavailable()
    try:
        data = read_json_body(resp, expect=list)
        admin_ids = {uuid.UUID(str(item)) for item in data}
    except (UpstreamBodyUnusable, ValueError, TypeError):
        logger.warning(
            "auth's admin list answered a body that could not be read",
            extra={"action": "owner_role_unavailable", "reason": "body"},
        )
        raise OwnerVisibilityUnavailable() from None
    return uuid.UUID(str(owner_id)) in admin_ids


async def owner_device_access(
    reservation: Reservation,
    user_id: uuid.UUID,
    owner_visible_device_ids: OwnerVisibleDeviceIds | None,
) -> set[str] | None:
    """The device ids an add to this reservation by `user_id` is judged against, or None
    when no add of theirs is judged (RES-PATCH-7, RES-PATCH-16).

    THE one answer to "which devices may this caller add for the owner": the save's judge
    (`_judge_added_devices_for_owner`) and the route the page marks devices from
    (`GET /{id}/owner-device-access`, issue #2169) both take it from here, so what the
    page marks and what the save refuses cannot drift apart. None for the owner's own
    reservation, with nothing read; None for an owner who is an active admin or
    superadmin, who sees every device by role, with only the role read
    (`_owner_is_admin`); otherwise the owner's visible ids, read through
    `owner_visible_device_ids`. A role or visibility read that cannot be answered, or no
    reader at all, raises `OwnerVisibilityUnavailable`. The caller has loaded the
    reservation through `get_reservation_owned_or_admin`, so a `user_id` who is not the
    owner is an admin or superadmin.
    """
    if reservation.user_id == user_id:
        return None
    if await _owner_is_admin(reservation.user_id):
        return None
    if owner_visible_device_ids is None:
        raise OwnerVisibilityUnavailable()
    try:
        return await owner_visible_device_ids(reservation.user_id)
    except Exception as exc:
        logger.warning(
            "Owner device visibility could not be read for an admin's edit of their reservation",
            extra={"action": "owner_visibility_unavailable", "reason": failure_label(exc)},
        )
        raise OwnerVisibilityUnavailable() from None


async def _judge_added_devices_for_owner(
    reservation: Reservation,
    user_id: uuid.UUID,
    device_ids: list[uuid.UUID] | None,
    owner_visible_device_ids: OwnerVisibleDeviceIds | None,
) -> None:
    """Refuse an admin's add to another user's reservation of a device its owner
    cannot see (RES-PATCH-7, issue #2164).

    Runs only when the caller is not the owner (the loader admits that caller only
    when they are an admin or superadmin) and the body adds at least one device; only
    the ADDED ids are judged, against `owner_device_access`: a device already on the
    reservation is not judged again, and nothing is judged for an owner who is an active
    admin or superadmin. A role or visibility read that cannot be answered refuses the
    add (`OwnerVisibilityUnavailable`). The PATCH (`update_reservation`) and the fork
    canvas PUT (`judge_fork_canvas_devices_for_owner`) both judge through this function.
    """
    if device_ids is None or reservation.user_id == user_id:
        return
    added = {str(d) for d in device_ids} - {str(d) for d in reservation.device_ids}
    if not added:
        return
    visible = await owner_device_access(reservation, user_id, owner_visible_device_ids)
    if visible is not None and not added <= visible:
        raise AddedDevicesNotVisibleToOwner()


async def _judge_added_devices_for_caller(
    db: AsyncSession,
    reservation: Reservation,
    device_ids: list[uuid.UUID] | None,
    caller_visible_device_ids: CallerVisibleDeviceIds | None,
) -> None:
    """Refuse a regular user's add to their own reservation of a device they cannot see
    (RES-PATCH-7). Only the ADDED ids are judged (issue #2281): a device the reservation
    already holds may stay, and any may leave, whatever the caller can see now, so an
    edit that adds nothing asks nothing.

    An unreadable visibility refuses nothing here: the device read that follows leaves
    out a device the caller cannot see, and the edit is refused for it there. The read
    transaction is ended first, since inventory asks this service for the caller's held
    devices to answer, which takes a pooled connection of its own (RES-POOL-1).
    """
    if device_ids is None or caller_visible_device_ids is None:
        return
    added = {str(d) for d in device_ids} - {str(d) for d in reservation.device_ids}
    if not added:
        return
    await db.commit()
    visible = await caller_visible_device_ids()
    if visible is not None and not added <= visible:
        raise AddedDevicesNotVisible()


def fork_canvas_device_ids(canvas_data: object) -> list[uuid.UUID]:
    """The device ids a fork canvas names: each node's `data.device.id` that parses as
    a UUID, in node order, duplicates kept, the field cabling's `node_to_device_map`
    reads a node's device from. A canvas that is not an object, a `nodes` that is not
    a list, a node or `data` or `data.device` that is not an object, and an id that is
    absent, not text, or not a UUID name no device.
    """
    if not isinstance(canvas_data, dict):
        return []
    nodes = canvas_data.get("nodes")
    if not isinstance(nodes, list):
        return []
    ids: list[uuid.UUID] = []
    for node in nodes:
        data = node.get("data") if isinstance(node, dict) else None
        device = data.get("device") if isinstance(data, dict) else None
        raw = device.get("id") if isinstance(device, dict) else None
        if not isinstance(raw, str):
            continue
        try:
            ids.append(uuid.UUID(raw))
        except ValueError:
            continue
    return ids


async def judge_fork_canvas_devices_for_owner(
    reservation: Reservation,
    user_id: uuid.UUID,
    canvas_data: object,
    owner_visible_device_ids: OwnerVisibleDeviceIds | None,
) -> None:
    """Refuse an admin's fork canvas draft for another user's reservation that names a
    device, not already on the reservation, the owner cannot see (RES-FORK-4, issue
    #2164): the device ids of `fork_canvas_device_ids` judged by
    `_judge_added_devices_for_owner`, the PATCH's rule. The owner's own draft, an
    admin's draft of their own reservation, and a draft whose devices are all on the
    reservation read nothing."""
    await _judge_added_devices_for_owner(
        reservation,
        user_id,
        fork_canvas_device_ids(canvas_data),
        owner_visible_device_ids,
    )


class ReservationChangedDuringEdit(LookupError):
    """A PATCH that sets the end time or changes the device set found, under the row's
    lock, that another edit of the same reservation had committed a different end time
    or device set since this one read it (issue #1952).

    The edit was judged against the row it read (its conflict checks, and whether it
    widens at all), so that judgement does not cover the row as it now stands;
    nothing of the edit is kept. A LookupError, so the router answers 409 like every
    other "the state moved under you" refusal.
    """

    def __init__(self) -> None:
        super().__init__(RESERVATION_CHANGED_DURING_EDIT)


class WindowConflict(LookupError):
    """A booking or an edit refused because an exclusive device is held over its window
    (RES-CONFLICT-1, issue #1939).

    Its text is the refusal sentence every reader of the 409's `detail` has always
    read; `conflicts` carries what holds each refused device (`DeviceHolds`, in
    request order), which the routes answer beside it as `conflicts`, each entry built
    with `answered_device_ids` (RES-CONFLICT-6). A LookupError, so any caller that
    catches LookupError still catches it.
    """

    def __init__(
        self, conflicts: list[DeviceHolds], window_label: str, answered_device_ids: set[str]
    ):
        self.conflicts = conflicts
        self.answered_device_ids = answered_device_ids
        # The refusal sentence, built here from device ids and a fixed label; the routes
        # answer this attribute as the 409's `detail`.
        self.detail = (
            f"Time conflict: devices {[str(h.device_id) for h in conflicts]} already reserved "
            f"in the {window_label}"
        )
        super().__init__(self.detail)


async def _assert_no_window_conflicts(
    db: AsyncSession,
    device_ids: list[uuid.UUID],
    start_time: datetime,
    end_time: datetime,
    *,
    exclusive_device_ids: set[str] | None,
    exclude_id: uuid.UUID | None = None,
    window_label: str = "requested window",
    instance_request_ids: Mapping[str, uuid.UUID] | None = None,
    answered_device_ids: set[str],
) -> None:
    """Refuse with WindowConflict (409) when an exclusive device is booked over the window.

    The ONE window-conflict refusal shared by create, PATCH-add, the PATCH end-time
    extension (issue #999), and the provision result (issue #1964): the edit of a
    device set applies exactly the rule a new booking applies, with the same wording.
    It reads `device_holds`, the answer `POST /availability` gives, so the two cannot
    disagree (issue #1939). Every
    booking writer reaches it only through `_claim_device_windows`, under the devices'
    advisory locks (issue #1952).
    """
    holds = await device_holds(
        db,
        device_ids,
        start_time,
        end_time,
        exclusive_device_ids=exclusive_device_ids,
        exclude_id=exclude_id,
        instance_request_ids=instance_request_ids,
    )
    conflicting = [h for h in holds if not h.free]
    if conflicting:
        raise WindowConflict(conflicting, window_label, answered_device_ids)


async def _hold_added_devices_after_edit(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    device_ids: list[uuid.UUID],
    user_id: uuid.UUID,
) -> None:
    """Set devices a committed PATCH added to an ACTIVE row to RESERVED (issue #994).

    Runs AFTER the edit committed, so a failed commit never touches inventory. A write that
    fails three times is logged (`reservation_update_hold_failed`) and the edit stands, by
    decision: the edit already committed and the conflict check reads reservations' own rows,
    so no double booking follows, and reverting a committed device-set change from here would
    race the owner's next edit. The sweep finds the device AVAILABLE and sets it (RES-HOLD-15).

    A cancel, an auto-complete, or a later edit that takes one of these devices off meanwhile
    needs nothing from here: a write of this edit with a higher number than its own has read
    that change, and one with a lower number changes nothing (RES-HOLD-14). The transaction of
    `db`, the request's session, is ended first and the write has a session of its own, so a
    connection the request has lost does not stop it, and none is held while inventory
    answers (RES-POOL-1).
    """
    if not device_ids:
        return
    await _end_read_transaction(db)
    try:
        async with AsyncSession(db.bind, expire_on_commit=False) as own:
            await reserve_devices(own, device_ids)
    except Exception as exc:
        logger.error(
            "Reservation %s: inventory hold of added devices failed after retries; "
            "the sweep repeats it",
            reservation_id,
            extra={
                "action": "reservation_update_hold_failed",
                "reservation_id": str(reservation_id),
                "user_id": str(user_id),
                "device_ids": [str(d) for d in device_ids],
            },
            exc_info=traceback_for(exc),
        )


def _held_instance_device_ids(
    reservation: Reservation, devices: list[dict], held_ids: set[str]
) -> set[str]:
    """The instance devices among `devices` that this reservation already holds.

    An instance device is the device a dynamic instance is materialized as; a
    dynamic template materializes nothing else, so a device the reservation
    already holds whose template is one of its dynamic requests' templates is
    one of its instances (issue #1030). A device not yet held is never counted,
    so a PATCH cannot pass a foreign device through this exemption.
    """
    dynamic_template_ids = {str(r.template_id) for r in reservation.dynamic_requests}
    if not dynamic_template_ids:
        return set()
    return {
        str(d["id"])
        for d in devices
        if str(d["id"]) in held_ids and str(d.get("template_id")) in dynamic_template_ids
    }


async def _lose_edit_race(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    observed_status: ReservationStatus,
) -> ReservationStatusChanged:
    """Roll the edit back and build the refusal for a row whose status moved during
    the PATCH (issue #994): logged as `reservation_update_lost_race`."""
    # rollback() expires the instance, so only the plain reservation_id is
    # read from here on.
    await db.rollback()
    current = (
        await db.execute(select(Reservation.status).where(Reservation.id == reservation_id))
    ).scalar_one_or_none()
    logger.warning(
        "Reservation %s changed status during the update; edit discarded",
        reservation_id,
        extra={
            "action": "reservation_update_lost_race",
            "reservation_id": str(reservation_id),
            "user_id": str(user_id),
        },
    )
    return ReservationStatusChanged(observed_status, current)


async def _assert_row_as_read(
    db: AsyncSession,
    reservation: Reservation,
    user_id: uuid.UUID,
    observed_status: ReservationStatus,
    observed_end: datetime,
    observed_device_ids: set[uuid.UUID],
) -> None:
    """Lock the reservation's row (`FOR UPDATE`) and refuse unless it still has the
    status, end time, and device set this PATCH read (issue #1952).

    Called by every PATCH that sets the end time or changes the device set, after
    `_claim_device_windows` when the edit widens a hold, before anything on the row
    changes. The edit judged the row as read; another edit of the same row can have
    committed since (one adding a device while this one extends, or one shortening
    further while this one shortens less), and what this edit writes is then not
    what it judged: a shortening of a stale end can lengthen the committed row. The
    row lock is the one every PATCH's status compare-and-swap UPDATE takes and keeps
    to its commit, so the edit that waits here reads the other's committed result,
    and under it a shortening judged against the confirmed row is truly a narrowing.
    A moved status is the lost race of RES-PATCH-10 (ReservationStatusChanged), a
    moved end or device set is ReservationChangedDuringEdit; either way nothing is
    kept. On SQLite the row lock is a no-op and the comparison still runs.

    The number of the device set is read onto `reservation` here, since the edit raises it
    and a refused call may have raised it since the first read (`device_set_to_send`).
    """
    reservation_id = reservation.id
    row = (
        await db.execute(
            select(Reservation.status, Reservation.end_time)
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None or row.status != observed_status:
        raise await _lose_edit_race(db, reservation_id, user_id, observed_status)
    held = {
        uuid.UUID(str(d))
        for d in (
            await db.execute(
                select(ReservationDevice.device_id).where(
                    ReservationDevice.reservation_id == reservation_id
                )
            )
        ).scalars()
    }
    if to_utc_instant(row.end_time) == observed_end and held == observed_device_ids:
        await db.refresh(reservation, ["device_set_number"])
        return
    await db.rollback()
    logger.warning(
        "Reservation %s was changed by another edit during the update; edit discarded",
        reservation_id,
        extra={
            "action": "reservation_update_concurrent_edit",
            "reservation_id": str(reservation_id),
            "user_id": str(user_id),
        },
    )
    raise ReservationChangedDuringEdit()


def _claim_for_added_devices(
    reservation: Reservation,
    observed_status: ReservationStatus,
    added_ids: list[uuid.UUID],
    new_devices: list[dict],
    new_end: datetime | None,
) -> tuple[WindowClaim, list[uuid.UUID]]:
    """The hold an edit takes on the devices it adds, for `_claim_device_windows` to judge
    (RES-PATCH-9), and which of them are exclusive. `new_devices` are inventory's records
    of the edit's devices, `new_end` the end time it sets, if any.

    Raises ValueError when the reservation holds devices now and an added exclusive one is
    not AVAILABLE.
    """
    added_devices = [d for d in new_devices if str(d["id"]) in {str(a) for a in added_ids}]
    added_exclusive = {str(d["id"]) for d in added_devices if d.get("exclusive", True)}

    # Current status matters only for a row that is about to HOLD the device (issue #999,
    # decided 2026-10-05): an ACTIVE row needs it AVAILABLE now. A PENDING row holds
    # nothing until activation, so, exactly like a create for a future window
    # (RES-CREATE-12), the window conflict check of the claim is the only gate.
    if observed_status in _DEVICE_HOLDING_STATUSES:
        bad = [
            d["name"]
            for d in added_devices
            if str(d["id"]) in added_exclusive and d["status"] != "AVAILABLE"
        ]
        if bad:
            raise ValueError(f"The following devices are not available: {', '.join(bad)}")

    # The window [max(now, start), end) as aware UTC instants, the end the new one when
    # this edit sets it. A naive value bound to a timestamptz is read in the process's
    # local zone, so none is bound here.
    check_end = to_utc_instant(new_end if new_end is not None else reservation.end_time)
    check_start = max(datetime.now(timezone.utc), to_utc_instant(reservation.start_time))
    claim = WindowClaim(
        added_ids,
        check_start,
        check_end,
        added_exclusive,
        exclude_id=reservation.id,
        instance_request_ids=_instance_request_ids(added_devices),
        # An added device the caller's read left out was refused above.
        answered_device_ids={str(a) for a in added_ids},
    )
    return claim, [d for d in added_ids if str(d) in added_exclusive]


async def _write_prunes_owed_after_edit(
    db: AsyncSession,
    reservation: Reservation,
    device_ids: list[uuid.UUID],
    removed_ids: list[uuid.UUID],
) -> tuple[str | None, int | None]:
    """Write which fork prunes an ACTIVE reservation owes once this edit of its device set
    commits: the marker, on the row the caller has locked (RES-FORK-27).

    The removed devices join the ids an earlier failed prune left pending (issue #462), in
    the transaction of the edit, so a prune that fails or never runs stays visible and the
    expiration sweep retries it until it converges. Every device the reservation holds
    after the edit (`device_ids`) leaves them (issue #2379): its wires and its place on
    the draft stay as they are.

    Returns what `_union_prune_marker` discarded of a corrupt stored marker, for the caller
    to log once the edit stands.
    """
    held_ids = {uuid.UUID(str(d)) for d in device_ids}
    # As committed under the row lock, never as first read.
    await db.refresh(reservation, ["pending_fork_prune_device_ids"])
    marked_and_held = held_ids & _marked_device_ids(reservation.pending_fork_prune_device_ids)
    if not (removed_ids or marked_and_held):
        return None, None
    marker, discarded_type, discarded_entries = _union_prune_marker(
        reservation.pending_fork_prune_device_ids, removed_ids, held_ids
    )
    reservation.pending_fork_prune_device_ids = marker or None
    return discarded_type, discarded_entries


def _log_discarded_prune_marker(
    reservation_id: uuid.UUID, discarded_type: str | None, discarded_entries: int | None
) -> None:
    """Log what `_union_prune_marker` discarded of a corrupt stored marker, if anything,
    once the edit that replaced it stands."""
    if discarded_type is None:
        return
    logger.error(
        "Reservation %s held a corrupt pending fork-prune marker of type %s; the "
        "device-set edit kept only its UUID entries and added the removed devices",
        reservation_id,
        discarded_type,
        extra={
            "action": "pending_prune_corrupt_marker_discarded",
            "reservation_id": str(reservation_id),
            "marker_type": discarded_type,
            # A count for a partly bad list; None when the whole value went.
            "discarded_entries": discarded_entries,
        },
    )


async def _commit_reservation_edit(
    db: AsyncSession,
    reservation: Reservation,
    *,
    added_ids: list[uuid.UUID],
    removed_ids: list[uuid.UUID],
    end_time_changed: bool,
) -> None:
    """The last steps of `update_reservation`, once its status guard holds: stage
    `reservation.updated`, store that the release of the devices taken off is owed
    (RES-HOLD-12), tell cabling the number of the new device set when an `ACTIVE`
    reservation's changed, commit, and read the row again. When cabling does not take the
    number nothing is kept, and the failure is raised (`_tell_device_set`)."""
    # Stage reservation.updated in the same transaction as the edit (issue #21),
    # atomically with the device membership diff. Inventory is written only after
    # this commit (issue #994).
    await enqueue_event(
        db,
        OutboxEvent,
        "herd.reservations.updated",
        {
            "event": "reservation.updated",
            "reservation_id": str(reservation.id),
            # The OWNER, not the acting caller, so notification fan-out reaches the
            # owner when an admin edits their reservation (issue #2164), as the
            # cancel event does; on the owner's own edit the two are the same.
            "user_id": str(reservation.user_id),
            "device_ids": [str(d) for d in reservation.device_ids],
            "added_device_ids": [str(d) for d in added_ids],
            "removed_device_ids": [str(d) for d in removed_ids],
            # Only signal the end time when it actually changed. A metadata-only
            # edit (e.g. purpose) must not advertise an unchanged "ends <time>".
            "end_time_changed": end_time_changed,
            "end_time": reservation.end_time.isoformat() if end_time_changed else None,
            "purpose_category": reservation.purpose_category,
        },
    )
    if removed_ids and reservation.status in _DEVICE_HOLDING_STATUSES:
        await owed_release.owe(db, reservation.id, removed_ids)
    if (added_ids or removed_ids) and reservation.status == ReservationStatus.ACTIVE:
        try:
            await _tell_device_set(reservation)
        except Exception:
            await db.rollback()
            raise
    await db.commit()
    await db.refresh(reservation)


async def _judge_device_set_by_its_canvas(
    db: AsyncSession,
    reservation: Reservation,
    observed_status: ReservationStatus,
    device_ids: list[uuid.UUID],
    *,
    adds_devices: bool,
) -> None:
    """Judge a reservation's new device set against the canvas that decides its wiring
    (RES-PATCH-8). A reservation without a topology is judged by no canvas.

    Once an ACTIVE reservation has its fork, that is the fork (issue #2240): a removed
    device is pruned from it, so the parent topology still drawing it is no reason to
    refuse. Before that, on a PENDING reservation or an ACTIVE one whose fork does not exist
    yet, activation or the sweep will copy the parent, so the parent judges, at the version
    the fork will be made from when the booking stored one, and a canvas device outside the
    new set is refused (issue #701 phase 2). A fork never goes away, so one created between
    this read and the commit only means the stricter check ran. check_routes=False (R11
    review fix, ADR 0014 phase 1, issue #34): a device-set edit judges only physical
    connectivity; the routing intent was judged at create time.
    """
    if reservation.topology_id is None:
        return
    if observed_status == ReservationStatus.ACTIVE:
        # Nothing is written yet, so this commit only ends the reads' transaction: no
        # pooled connection waits on cabling.
        await db.commit()
        if await _validate_fork_connectivity(reservation.id, device_ids, adds_devices=adds_devices):
            return
    await _validate_topology_connectivity(
        reservation.topology_id,
        device_ids,
        check_routes=False,
        version_id=reservation.booked_topology_version_id,
        gone_is_nothing_to_judge=True,
    )


async def update_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    data: ReservationUpdate,
    token: str = "",
    *,
    is_admin: bool = False,
    owner_visible_device_ids: OwnerVisibleDeviceIds | None = None,
    caller_visible_device_ids: CallerVisibleDeviceIds | None = None,
) -> Reservation | None:
    """Update an ACTIVE or PENDING reservation (end_time, purpose, device_ids).

    Caller rule (issue #2164, RES-PATCH-2): the owner, or an admin or superadmin on
    any owner's reservation, through `get_reservation_owned_or_admin`; anyone else
    gets None (404). `modified_by` names the caller who acted; the
    `reservation.updated` event names the owner, who is the one notified. An admin
    who adds devices to another user's reservation adds only devices the owner can
    see, read through `owner_visible_device_ids` right after the status check and
    before any other call (`_judge_added_devices_for_owner`, RES-PATCH-7). A regular
    user's own add is judged there too, by what they can see
    (`_judge_added_devices_for_caller`); the router passes `caller_visible_device_ids`
    for them alone.

    Hold rule (issues #897, #994): a PENDING row holds nothing, so an edit of it
    writes no inventory status. On an ACTIVE row the device-set change commits
    first, under a status guard (the status this call read must still hold at
    commit, else ReservationStatusChanged and nothing is kept); only then are the
    added exclusive devices set RESERVED (three attempts) and the removed ones
    released, which the edit's transaction stored as owed. An inventory failure after
    the commit is logged and the edit stands; the sweep repeats the release.

    Window rule (issue #1952): an edit makes every inventory and cabling call first.
    One that extends the end time or adds a device then passes the one booking gate,
    `_claim_device_windows`, with both of its claims at once (one sorted lock pass
    over the reservation's devices when it extends and the added ones). Every edit
    that sets the end time or changes the device set, widening or not, then locks
    the row and re-reads it (`_assert_row_as_read`), so it writes against the row as
    confirmed under that lock, not as first read; only then does the row change.
    Every lock holds to the commit. One call is made under them, for at most
    `_TELL_DEVICE_SET_TIMEOUT_SECONDS`: an edit of an ACTIVE reservation's devices tells
    cabling the number of the new set as its last step, and keeps nothing when cabling does
    not take it (`_tell_device_set`, RES-FORK-27). An edit that
    widens no hold takes no device lock; a purpose-only edit also skips the re-read (its
    status compare-and-swap still takes the row lock).
    """
    reservation = await get_reservation_owned_or_admin(
        db, reservation_id, user_id, is_admin=is_admin
    )
    if not reservation:
        return None

    if reservation.status not in (ReservationStatus.ACTIVE, ReservationStatus.PENDING):
        raise ValueError(f"Cannot update a {reservation.status.value} reservation")
    await _judge_added_devices_for_owner(
        reservation, user_id, data.device_ids, owner_visible_device_ids
    )
    await _judge_added_devices_for_caller(
        db, reservation, data.device_ids, caller_visible_device_ids
    )
    observed_status = reservation.status
    observed_end = to_utc_instant(reservation.end_time)
    observed_device_ids = {uuid.UUID(str(d)) for d in reservation.device_ids}

    # Every hold this edit creates or widens, judged together under the device locks
    # once every HTTP call below is done. Nothing on the row changes before then.
    claims: list[WindowClaim] = []

    end_time_changed = False
    if data.end_time is not None:
        # Every comparison and the write below use instants: ReservationUpdate has
        # already converted the new end to UTC (an offset converted, naive taken as
        # UTC), and the stored bounds are read the same way (SQLite returns them
        # naive). The bounds are compared as instants.
        new_end = data.end_time
        start = to_utc_instant(reservation.start_time)
        old_end = observed_end

        if new_end <= start:
            raise ValueError("end_time must be after start_time")

        if new_end <= datetime.now(timezone.utc):
            raise ValueError("end_time must be in the future")

        # The duration cap applies to the EFFECTIVE window after the edit, with
        # create's own check and wording (issue #995). Only a PATCH that sets the
        # end time is judged, so a row already longer than the cap stays editable
        # in its other fields.
        check_max_duration(start, new_end)

        # If extending, the extended window is claimed for the booked devices
        if new_end > old_end:
            device_ids = [uuid.UUID(str(d)) for d in reservation.device_ids]
            # Nothing is written yet, so this commit only ends the reads' transaction: no
            # pooled connection waits on inventory (RES-POOL-1).
            await db.commit()
            judged = await judged_devices_or_all_exclusive(device_ids, token)
            claims.append(
                WindowClaim(
                    device_ids,
                    old_end,
                    new_end,
                    judged.exclusive_device_ids,
                    exclude_id=reservation.id,
                    window_label="extended window",
                    instance_request_ids=judged.instance_request_ids,
                    answered_device_ids=judged.answered_device_ids,
                )
            )

        end_time_changed = new_end != old_end

    added_ids: list[uuid.UUID] = []
    removed_ids: list[uuid.UUID] = []
    added_exclusive_uuids: list[uuid.UUID] = []
    new_devices: list[dict] = []
    names: dict[uuid.UUID, str] = {}
    device_set_changed = False

    if data.device_ids is not None:
        old_set = {str(d) for d in reservation.device_ids}
        new_set = {str(d) for d in data.device_ids}

        added_ids = [d for d in data.device_ids if str(d) not in old_set]
        removed_ids = [uuid.UUID(d) for d in old_set if d not in new_set]

        if added_ids or removed_ids:
            device_set_changed = True
            if added_ids:
                # Fetch all new devices to validate. Only an edit that adds needs them:
                # taking devices off breaks no rule about the set, so an inventory
                # that cannot answer refuses no removal (issue #2281).
                try:
                    new_devices, kept_unseen = await _fetch_devices_for_edit(
                        data.device_ids, old_set, token
                    )
                except (ValueError, UpstreamAnswerUnusable):
                    raise
                except UpstreamBodyUnusable as exc:
                    _log_unusable_answer("inventory_device_unusable", exc)
                    raise UpstreamAnswerUnusable(INVENTORY_ANSWER_UNUSABLE) from None
                except Exception as exc:
                    raise unreachable("inventory", exc) from exc
                # Never from the devices read as the system: a kept name is answered to
                # the owner once the reservation ends, and these are hidden from them.
                names = _device_names(new_devices)

                # Validate topology_type uniformity over the booked set only (issue
                # #1030, decision A(a)): an instance device this reservation already
                # holds is CLOUD by construction, and a booking of physical devices
                # plus instances is intended, so instance devices are left out of
                # the check exactly as create derives the type from the booked
                # devices alone.
                judged_devices = [*new_devices, *kept_unseen]
                instance_ids = _held_instance_device_ids(reservation, judged_devices, old_set)
                _shared_topology_type(
                    [d for d in judged_devices if str(d["id"]) not in instance_ids]
                )
            elif user_id == reservation.user_id:
                names = await _names_for_nameless(reservation, data.device_ids, token)

            # Before any inventory write, so a refusal has nothing to unwind.
            await _judge_device_set_by_its_canvas(
                db, reservation, observed_status, data.device_ids, adds_devices=bool(added_ids)
            )

            # Check added exclusive devices are available and have no conflicts
            if added_ids:
                claim, added_exclusive_uuids = _claim_for_added_devices(
                    reservation, observed_status, added_ids, new_devices, data.end_time
                )
                claims.append(claim)

    if claims:
        # The extension's devices and the added ones, locked in one sorted pass, then
        # the extension judged first and the added devices second. Held to the commit
        # below.
        await _claim_device_windows(db, claims)
    if data.end_time is not None or device_set_changed:
        # Every write of the end time or the device set is made against the row as
        # confirmed under its own lock, widening or not: a shortening judged against
        # an earlier read can lengthen the committed row when another edit shortened
        # it further meanwhile, and a removal can remove a membership another edit
        # already removed. Held to the commit below. A purpose-only edit writes
        # neither and needs no confirmation.
        await _assert_row_as_read(
            db, reservation, user_id, observed_status, observed_end, observed_device_ids
        )

    # The fork prunes the reservation owes after this edit, written with it. ACTIVE only,
    # like the prune below: PENDING has no fork to prune. A discard is logged after the
    # commit, so a lost status guard (which keeps nothing) logs nothing.
    discarded_marker_type: str | None = None
    discarded_marker_entries: int | None = None
    if device_set_changed and observed_status == ReservationStatus.ACTIVE:
        discarded_marker_type, discarded_marker_entries = await _write_prunes_owed_after_edit(
            db, reservation, data.device_ids, removed_ids
        )

    if data.end_time is not None:
        reservation.end_time = data.end_time

    if data.purpose is not None:
        reservation.purpose = data.purpose

    if device_set_changed:
        # Departed devices are removed, new ones inserted with their names, and a kept
        # device keeps the name it joined with; all flushed in the single commit below.
        # The names were read with the caller's token. An added device is one the owner
        # can see (RES-PATCH-7), but a kept one may be hidden from them by now, so only
        # the owner's own edit names a kept device that has no name (RES-CREATE-24).
        reservation.replace_devices(
            data.device_ids,
            names,
            name_kept=user_id == reservation.user_id,
        )

    reservation.modified_by = user_id

    # Status guard (issue #994): the edit commits only while the row is still in
    # the status this call read. A self-transition compare-and-swap through the
    # ONE status helper; a cancel, release, auto-complete, or activation claim
    # that committed during the checks above wins, and this call keeps nothing.
    if not await _claim_status_transition(db, reservation.id, (observed_status,), observed_status):
        raise await _lose_edit_race(db, reservation_id, user_id, observed_status)

    await _commit_reservation_edit(
        db,
        reservation,
        added_ids=added_ids,
        removed_ids=removed_ids,
        end_time_changed=end_time_changed,
    )

    _log_discarded_prune_marker(reservation.id, discarded_marker_type, discarded_marker_entries)

    # Inventory follows the committed edit, and only on a row that holds devices
    # (RES-HOLD-1). PENDING_PROVISION is refused above, so that means ACTIVE.
    if observed_status in _DEVICE_HOLDING_STATUSES:
        await _hold_added_devices_after_edit(db, reservation.id, added_exclusive_uuids, user_id)

    # Decision 6 REMOVE half (ADR 0009 phase 7): a device removed from an ACTIVE
    # reservation releases its wiring through the fork's saved INTENDED set (cabling's
    # prune-devices endpoint, issue #459), staging the released delta; best-effort
    # after the committed edit, exactly like fork creation at activation. The marker
    # written above makes this durable: a failure here is retried by the expiration
    # sweep until it converges (issue #462). PENDING reservations have no fork (the
    # prune 404s to a no-op) and are skipped outright; the ADD half deliberately
    # wires nothing until a fork save.
    if removed_ids and observed_status == ReservationStatus.ACTIVE:
        # The prune stores its outcome in sessions of its own (issue #2013).
        await _end_read_transaction(db)
        await _prune_removed_devices_from_fork_best_effort(reservation.id, removed_ids)
        # Then the devices, so that one shown AVAILABLE has no wire left in this fork
        # (issue #2282). A prune that failed holds no device back: the sweep repeats both.
        await _release_exclusive_devices_best_effort(
            reservation.id,
            removed_ids,
            "reservation_update_release_failed",
            context_label="device removal",
            user_id=user_id,
            db=db,
        )

    logger.info(
        "Reservation updated: %s",
        reservation.id,
        extra={
            "action": "reservation_update",
            "reservation_id": str(reservation.id),
            "user_id": str(user_id),
        },
    )

    # The last step, after every step this edit owes (the added-device hold, the
    # removed-device release, the fork prune): the devices read as shared before the
    # lock, read again now the edit is committed (RES-CONFLICT-10).
    await _report_overlaps_after_exclusive_flip(
        db, reservation.id, claims, _exclusive_read_with_token(token)
    )
    return reservation


async def set_purpose_category(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    purpose_category: str | None,
) -> tuple[Reservation | None, bool]:
    """Set or clear a reservation's purpose_category (issue #646 phase 1).

    Owner or admin, allowed in any status including terminal (unlike most
    mutations here, which are gated to a live reservation): classification is
    metadata about what the reservation was for, not a change to what it
    provisions, so it stays editable after the reservation ends.

    Returns (reservation, forbidden). reservation is None for an unknown id
    (the router maps that to 404). forbidden is True when the reservation
    exists but the caller is neither its owner nor an admin: unlike the fork
    routes' existence-hiding _load_owned_or_admin idiom, this endpoint's
    contract pins a distinct 403 for a wrong-owner caller, so the lookup here
    is by id alone and ownership is checked separately.

    A null purpose_category clears the classification and its set_by/set_at
    together; a non-null value is validated against the configured taxonomy
    (ValueError, mapped to 422 by the router) before anything is written, so
    a bad value never partially applies.
    """
    validate_purpose_category(purpose_category)

    result = await db.execute(select(Reservation).where(Reservation.id == reservation_id))
    reservation = result.scalar_one_or_none()
    if reservation is None:
        return None, False
    if reservation.user_id != user_id and role not in ("admin", "superadmin"):
        return reservation, True

    reservation.purpose_category = purpose_category
    reservation.purpose_category_set_by = user_id if purpose_category is not None else None
    reservation.purpose_category_set_at = (
        datetime.now(timezone.utc) if purpose_category is not None else None
    )
    await db.commit()
    await db.refresh(reservation)
    return reservation, False


# The statuses in which the holder may declare or clear a long-running test
# (RES-LONGRUN-2), the same two a PATCH may edit: before the row is provisioning and
# while it is live, never once it has ended.
LONG_RUNNING_STATUSES = frozenset({ReservationStatus.PENDING, ReservationStatus.ACTIVE})
LONG_RUNNING_STATUS_REFUSAL = "Only a pending or active reservation can declare a long-running test"
# How many times one request runs its conditional UPDATE when the read after a miss
# finds the caller's row in one of LONG_RUNNING_STATUSES again (it was passing
# through PENDING_PROVISION while the UPDATE ran).
_LONG_RUNNING_WRITE_ATTEMPTS = 3


class LongRunningStatusRefused(LookupError):
    """The caller's reservation is not in one of LONG_RUNNING_STATUSES when the write
    runs (RES-LONGRUN-2); nothing was written. A LookupError, so the router answers
    409 like every other "the state moved under you" refusal."""

    def __init__(self) -> None:
        super().__init__(LONG_RUNNING_STATUS_REFUSAL)


def stored_long_running_note(note: str | None) -> str | None:
    """The note as stored (RES-LONGRUN-3): None for no note, an empty one, or one
    holding only whitespace (`str.strip` leaves nothing), else the note exactly as
    given, never trimmed."""
    if note is None or not note.strip():
        return None
    return note


async def _write_long_running(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID, values: dict
) -> bool:
    """Write the long-running columns of the caller's reservation (RES-LONGRUN-4).

    ONE conditional UPDATE keyed by the id, the owner, and the status, never a read
    followed by an ORM set: it writes the two declaration columns and nothing else
    (`updated_at` is assigned to itself to keep the model's `onupdate` from moving
    it, so a clear of an undeclared row changes nothing), and so it cannot put back
    a status a concurrent compare-and-swap moved or undo a concurrent PATCH's
    columns. On
    Postgres a status writer that holds the row makes it wait, and it then judges
    the row that writer committed: a release, cancel, or auto-complete that commits
    first leaves it matching nothing. Returns True when it wrote the row, False when
    no row of that id belongs to the caller (the router's 404), and raises
    LongRunningStatusRefused when the caller's row is in no status of
    LONG_RUNNING_STATUSES. The miss is decided by one read after it; a read that
    finds the row back in one of those statuses (the sweep's activation moves a
    PENDING row through PENDING_PROVISION) runs the UPDATE again, up to
    _LONG_RUNNING_WRITE_ATTEMPTS times in all, and then refuses.
    """
    for _ in range(_LONG_RUNNING_WRITE_ATTEMPTS):
        result = await db.execute(
            update(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.user_id == user_id,
                Reservation.status.in_(LONG_RUNNING_STATUSES),
            )
            .values(**values, updated_at=Reservation.updated_at)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            return True
        row = (
            await db.execute(
                select(Reservation.user_id, Reservation.status).where(
                    Reservation.id == reservation_id
                )
            )
        ).one_or_none()
        if row is None or row.user_id != user_id:
            return False
        if row.status not in LONG_RUNNING_STATUSES:
            raise LongRunningStatusRefused()
    raise LongRunningStatusRefused()


async def _commit_long_running(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    values: dict,
    action: str,
) -> Reservation | None:
    """Run `_write_long_running` and commit, answering the row as written, or None
    for the 404. The row is read inside the write's transaction, while the UPDATE
    still holds it, so the answer is the row this write produced. Logs `action`
    with the ids only, never the note."""
    try:
        wrote = await _write_long_running(db, reservation_id, user_id, values)
    except LongRunningStatusRefused:
        await db.rollback()
        raise
    if not wrote:
        await db.rollback()
        return None
    reservation = (
        await db.execute(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    await db.commit()
    logger.info(
        "Reservation long-running test %s: %s",
        "declared" if action == "reservation_long_running_declared" else "cleared",
        reservation_id,
        extra={
            "action": action,
            "reservation_id": str(reservation_id),
            "user_id": str(user_id),
        },
    )
    return reservation


async def declare_long_running(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID, note: str | None
) -> Reservation | None:
    """The holder declares, or re-declares, a long-running test (RES-LONGRUN-3):
    `long_running_declared_at` becomes this request's clock when it was null and
    keeps its time when it was set, and the note is replaced (None, an empty note,
    or a whitespace-only one clear it)."""
    now = datetime.now(timezone.utc)
    declared_at = Reservation.long_running_declared_at
    return await _commit_long_running(
        db,
        reservation_id,
        user_id,
        {
            "long_running_declared_at": func.coalesce(declared_at, literal(now, declared_at.type)),
            "long_running_note": stored_long_running_note(note),
        },
        "reservation_long_running_declared",
    )


async def clear_long_running(
    db: AsyncSession, reservation_id: uuid.UUID, user_id: uuid.UUID
) -> Reservation | None:
    """The holder clears the declaration (RES-LONGRUN-5): both columns become null,
    also when nothing was declared."""
    return await _commit_long_running(
        db,
        reservation_id,
        user_id,
        {"long_running_declared_at": None, "long_running_note": None},
        "reservation_long_running_cleared",
    )


async def cancel_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    token: str = "",
    *,
    is_admin: bool = False,
) -> Reservation | None:
    # Owner path first: the owner-filtered load keeps self-cancel byte-for-byte
    # unchanged (including cancelled_by staying NULL). Only when the owner lookup
    # misses AND the caller is an admin do we fall back to an id-only load, which
    # is the admin-cancel-any override (issue #340). A non-admin cancelling a
    # reservation they do not own still misses here and returns None -> 404.
    # The load is the ONE owner-or-admin loader (issue #2164).
    reservation = await get_reservation_owned_or_admin(
        db, reservation_id, user_id, is_admin=is_admin
    )
    if not reservation:
        return None
    admin_override = reservation.user_id != user_id
    # FAILED is terminal here too: a FAILED reservation already released its
    # devices, and those devices may now be held by a newer ACTIVE reservation.
    # Running the release path would flip that newer reservation's devices to
    # AVAILABLE and emit reservation.cancelled, causing the execution consumer
    # to tear down the newer reservation's live L1/VLAN wiring. No release, no
    # event; FAILED stays FAILED for audit.
    if reservation.status in (
        ReservationStatus.COMPLETED,
        ReservationStatus.CANCELLED,
        ReservationStatus.FAILED,
    ):
        return reservation
    # Compare-and-swap out of the status the row is LEAVING (issue #899). That
    # status also decides what is owed: only a PENDING_PROVISION or ACTIVE
    # row holds its exclusive devices (issue #897), a PENDING row holds nothing.
    # The expected status is exact so the pre-status is known precisely; if the row
    # moved since it was loaded (e.g. PENDING to PENDING_PROVISION) re-read it and
    # try again, and if it went terminal a concurrent writer already ended it: a
    # clean no-op with no event and no release, like the early return above.
    # The real end (RES-STATUS-4): the request's clock, read once before the first
    # claim, so it is never later than the transition whichever attempt wins.
    cancelled_at = datetime.now(timezone.utc)
    for _ in range(3):
        leaving = reservation.status
        if await _claim_status_transition(
            db, reservation.id, (leaving,), ReservationStatus.CANCELLED, ended_at=cancelled_at
        ):
            break
        await db.refresh(reservation)
        if reservation.status in _TERMINAL_STATUSES:
            return reservation
    else:
        # Three lost CASes on a row that stayed non-terminal: leave it as is, but
        # never silently.
        logger.warning(
            "Reservation %s: cancel gave up after repeated lost status CAS attempts",
            reservation.id,
            extra={
                "action": "reservation_cancel_cas_exhausted",
                "reservation_id": str(reservation.id),
                "status": reservation.status.value,
            },
        )
        return reservation
    await db.refresh(reservation)
    reservation.modified_by = user_id
    # Record the acting admin only when this is a cross-owner override; an owner
    # self-cancel leaves cancelled_by NULL (issue #340 audit invariant).
    if admin_override:
        reservation.cancelled_by = user_id
    # A terminal-transition site (issue #646 phase 2, ADR 0013 point 8; the
    # full list is in stamp_purpose_classify_requested's docstring): marks the
    # row eligible for background purpose classification.
    stamp_purpose_classify_requested(reservation)
    # Stage reservation.cancelled in the same transaction that lands CANCELLED
    # (issue #21). The inventory device release below is best-effort and runs
    # after the commit; the event is durable regardless of NATS availability.
    # The payload's user_id is the reservation OWNER (not the acting caller) so
    # notification fan-out reaches the owner even on an admin override. On the
    # owner path reservation.user_id == user_id, so this is byte-for-byte
    # identical to the prior behavior.
    await enqueue_event(
        db,
        OutboxEvent,
        "herd.reservations.cancelled",
        {
            "event": "reservation.cancelled",
            "reservation_id": str(reservation.id),
            "user_id": str(reservation.user_id),
            "device_ids": [str(d) for d in reservation.device_ids],
            "topology_id": str(reservation.topology_id) if reservation.topology_id else None,
            "topology_type": reservation.topology_type.value,
            "purpose_category": reservation.purpose_category,
        },
    )
    await db.commit()
    await db.refresh(reservation)

    logger.info(
        "Reservation cancelled: %s",
        reservation_id,
        extra={
            "action": "reservation_cancel",
            "reservation_id": str(reservation_id),
            "user_id": str(user_id),
        },
    )

    # The booking is already CANCELLED at this point, and its transaction stored that the
    # release of its devices is owed, if it held them. A release that fails here changes
    # nothing about the cancel: the expiration sweep repeats it until inventory takes it
    # (RES-HOLD-12).
    await end_fork_and_release_devices(
        reservation.id,
        list(reservation.device_ids),
        "reservation_cancel_release_failed",
        context_label="cancel",
        user_id=user_id,
        db=db,
    )

    return reservation


async def release_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    user_id: uuid.UUID,
    token: str = "",
    *,
    is_admin: bool = False,
) -> Reservation | None:
    """End an ACTIVE reservation early as COMPLETED (RES-RELEASE-1 to RES-RELEASE-4).

    The owner, or an admin or superadmin on any owner's reservation (issue #2164),
    through `get_reservation_owned_or_admin`; anyone else gets None (404).
    `modified_by` names the caller who acted; the `reservation.completed` event names
    the owner, as the sweep's completion does.
    """
    reservation = await get_reservation_owned_or_admin(
        db, reservation_id, user_id, is_admin=is_admin
    )
    if not reservation:
        return None
    if reservation.status != ReservationStatus.ACTIVE:
        return reservation
    # Compare-and-swap out of ACTIVE (issue #899): the auto-complete sweep or a
    # cancel may have ended the row since it was loaded; the loser stages no
    # event and releases nothing. The request's clock is the real end
    # (RES-STATUS-4).
    if not await _claim_status_transition(
        db,
        reservation.id,
        (ReservationStatus.ACTIVE,),
        ReservationStatus.COMPLETED,
        ended_at=datetime.now(timezone.utc),
    ):
        await db.refresh(reservation)
        return reservation
    await db.refresh(reservation)
    reservation.modified_by = user_id
    # A terminal-transition site (issue #646 phase 2, ADR 0013 point 8; the
    # full list is in stamp_purpose_classify_requested's docstring): marks the
    # row eligible for background purpose classification.
    stamp_purpose_classify_requested(reservation)
    # Stage reservation.completed in the same transaction that lands COMPLETED
    # (issue #21), mirroring the auto-expiry path. Inventory device release below
    # is best-effort; the event is durable regardless of NATS availability.
    await enqueue_event(
        db,
        OutboxEvent,
        "herd.reservations.completed",
        {
            "event": "reservation.completed",
            "reservation_id": str(reservation.id),
            # The owner, as on the sweep's completion and on cancel (issue #2164):
            # an admin's release notifies the owner, not the admin.
            "user_id": str(reservation.user_id),
            "device_ids": [str(d) for d in reservation.device_ids],
            "topology_id": str(reservation.topology_id) if reservation.topology_id else None,
            "topology_type": reservation.topology_type.value,
            "purpose_category": reservation.purpose_category,
        },
    )
    await db.commit()
    await db.refresh(reservation)

    logger.info(
        "Reservation released: %s",
        reservation_id,
        extra={
            "action": "reservation_release",
            "reservation_id": str(reservation_id),
            "user_id": str(user_id),
        },
    )

    # As on a cancel: the reservation stays COMPLETED even if this fails, and the sweep
    # repeats the release.
    await end_fork_and_release_devices(
        reservation.id,
        list(reservation.device_ids),
        "reservation_release_inventory_failed",
        context_label="release",
        user_id=user_id,
        db=db,
    )

    return reservation
