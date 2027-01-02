"""Commits an accepted AI proposal to cabling + reservations.

The request itself is checked first, the cheapest check first, so nothing is written for
one the booking or the configuration push would refuse for what it says: its window, the
connection type of each configuration, then, when it carries a configuration, that
inventory answers the caller for each of its devices. Then:
  1. Build canvas_data from the proposal (device and network-element nodes,
     plus edges; a device-to-element edge needs a GET to inventory to pick
     the device-side port, issue #632), and judge each device's configuration
     against the registry's schema.
  2. POST /cabling/topologies to create an empty topology.
  3. PUT /cabling/topologies/{id} with the built canvas_data.
  4. POST /cabling/topologies/{id}/validate to fail fast on an unwireable
     proposal (an edge with no physical cable path) before a reservation is
     ever created (commit-side fail-fast hardening, diagnosis option 3).
  5. POST /reservations/ for the proposal's devices, tagged with topology_id.

If step 3 or 4 fails, or step 5 is refused or never sent, the topology is deleted to roll
back so the user does not end up with a dangling empty topology; when that delete does not
succeed, the answer says after the refusal that the topology may be left, by its name
(`_rolled_back`, issue #2322). A booking that may still
be running, because its request was sent and no answer came, sends no delete: the delete
could take the topology of a reservation about to be made (issue #2260). When reservations
ended the create and its answer does not say how, the delete is sent, and what became of it
says whether the reservation exists (`_booked_id`). After a booking whose answer was read,
nothing is rolled back, whatever a configuration push answers.
Every answer is read through `read_json_body` (issue #2220), and a refusal's text
reaches a person only through `_shown_reason` (issue #2224). All upstream calls use the
caller's JWT so existing RBAC and device-visibility rules apply.
"""

import asyncio
import enum
import json
import logging
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import httpx
from herd_common.upstream_body import (
    NOT_JSON,
    WRONG_FIELD,
    WRONG_TYPE,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES

from app.config import settings
from app.schemas.generate import (
    CommitDevice,
    CommitRequest,
    CommitResponse,
    DeviceConfigResult,
)
from app.services.booking_window import booking_window
from app.services.config_validator import (
    ConfigValidationError,
    judge_on_a_worker,
    registry_schema_for,
    validate_device_config,
)
from app.services.inventory_client import fetch_devices_batch
from app.services.refusal_text import SENTENCE_MAX_LENGTH, bounded, refusal_sentence

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 15.0

# Issue #2358 (AI-COMMIT-12): the longest reservations may take to answer the commit's
# create, from the bounds it sets on its own requests, each counted once at its timeout,
# and the wait for a connection where many are made at once. A create whose window starts now
# does more after its own commit, so this counts a booking that starts now, whatever the
# window. tests/unit/test_booking_wait_parity.py compares each value with reservations' code
# and fails on a request the create makes that is not counted, within the limits its docstring
# gives.
#
# One request of the create to inventory or cabling, but for the topology check.
BOOKING_REQUEST_SECONDS = 10.0
# Cabling's check of the topology, which has its own bound in reservations.
BOOKING_TOPOLOGY_CHECK_SECONDS = 20.0
# The waits between the attempts to mark the devices reserved, and between those to create
# the reservation's copy of the topology: one attempt more than there are waits.
BOOKING_RETRY_WAITS_SECONDS = (0.5, 1.0)
# For what has no bound of its own in reservations: the locks on the devices, which another
# booking holds only while it checks and commits, the database, and a slow connect.
BOOKING_MARGIN_SECONDS = 30.0

# Issue #2016 (AI-COMMIT-6): the most seconds every port read of one commit, taken
# together, may take; each read has its own HTTP_TIMEOUT. The reads are one per device
# that attaches to an element, before anything is written. A commit names at most
# 200 devices (`COMMIT_MAX_DEVICES`, AI-COMMIT-2), so this holds 200 reads at 100
# milliseconds each (12 seconds at 60 milliseconds), and it is longer than one read's
# 15-second timeout. At t seconds a read it holds 20 / t reads.
PORT_READS_DEADLINE_SECONDS = 20.0

# Issue #2042 (AI-COMMIT-16): how much longer than execution's own bound on a
# configure's driver call (EXECUTION_TIMEOUT_SECONDS, read here from the same variable)
# a configuration push waits for execution's answer. Execution answers `POST /execute`
# only once the driver call ends, and before the call it makes its own reads (the
# caller's ACL grant and reservation, 5 seconds each; the device and its template, 10
# seconds each) and loads the driver, so the answer of a configure that used its whole
# bound comes a little after it. With the default 30 the push waits 60 seconds.
CONFIGURE_PUSH_MARGIN_SECONDS = 30.0

# Issue #2042: the texts of the results a push whose outcome is not known gets
# (`unknown`), and of a device the commit's deadline left unattempted (`skipped`).
# Fixed text, with only an exception class name or a configured number in it.
PUSH_NO_ANSWER_TEXT = (
    "no answer from execution ({error_class}); the configure may still be running "
    "or may have finished"
)
PUSH_DEADLINE_IN_FLIGHT_TEXT = (
    "no answer from execution before the commit's {deadline}s configuration limit; "
    "the configure may still be running or may have finished"
)
PUSH_DEADLINE_NOT_REACHED_TEXT = (
    "not attempted: the commit's {deadline}s configuration limit passed first"
)

# Issue #2220: the text of a push execution answered with a success status and a body that
# cannot be read. The driver call has ended by then, so the device may be configured.
PUSH_ANSWER_UNREADABLE_TEXT = (
    "not confirmed: execution's answer could not be read, and the configure may have been "
    "applied; check the device"
)
# Issue #2395: the text of a push answered with a status that does not say what was done.
PUSH_ANSWER_ERROR_TEXT = (
    "not confirmed: execution answered HTTP {status}, and the configure may have been "
    "applied; check the device"
)

# The httpx errors that mean the push request never reached execution, so no
# configure can have started: the connection was refused or not made in time, no
# pooled connection came free, or the URL could not be used. Any other failure of a
# push (a read timeout, a dropped connection) may come after execution received the
# request, so its outcome is `unknown`, never `failed`. The topology create and the
# booking are judged by the same list (issues #2259 and #2260), through `outcome_of`.
PUSH_NOT_SENT_ERRORS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
)


class Outcome(enum.Enum):
    """What the end of a request says of the work it asked for (AI-COMMIT-23)."""

    DONE = "done"
    REFUSED = "refused"
    NOT_SENT = "not_sent"
    NOT_KNOWN = "not_known"


# The 5xx a service promises to answer only when it did nothing. Reservations answers 503
# for a booking it could not make (AI-COMMIT-11), and execution for a push it could not
# start, before a run is written or a driver called (CFG-EXEC-5). Cabling promises none for
# the topology create.
BOOKING_REFUSES_WITH = frozenset({503})
PUSH_REFUSES_WITH = frozenset({503})


def outcome_of(
    end: httpx.Response | Exception, *, refuses_with: frozenset[int] = frozenset()
) -> Outcome:
    """The one judgment of how a request to another service ended, from its answer or from
    the error that came in place of one (AI-COMMIT-23).

    Only a 4xx, or a status of `refuses_with`, says that nothing was done. Any other status
    that is not a success, and any error after the request may have left, is NOT_KNOWN:
    neither a failure nor a success, so a caller says what may have been done. DONE is the
    status alone: a caller that needs the body and cannot read it does not know either.
    """
    if isinstance(end, Exception):
        return Outcome.NOT_SENT if isinstance(end, PUSH_NOT_SENT_ERRORS) else Outcome.NOT_KNOWN
    if end.is_success:
        return Outcome.DONE
    if end.is_client_error or end.status_code in refuses_with:
        return Outcome.REFUSED
    return Outcome.NOT_KNOWN


def configure_push_timeout() -> httpx.Timeout:
    """The client timeout of one configuration push (AI-COMMIT-16): the commit's
    HTTP_TIMEOUT to connect, write, and take a pooled connection, and execution's
    configure bound plus CONFIGURE_PUSH_MARGIN_SECONDS to read the answer."""
    return httpx.Timeout(
        HTTP_TIMEOUT,
        read=settings.execution_timeout_seconds + CONFIGURE_PUSH_MARGIN_SECONDS,
    )


def booking_bound_seconds() -> float:
    """The longest reservations' own requests of one create may take together, each counted
    once at its timeout: 143 seconds.

    Before its commit: the devices the caller may see, the devices, and the topology check.
    After it, whether the topology is still stored, and for a window that starts now: the
    devices marked reserved and the copy of the topology, each with its attempts and waits,
    and the devices read again: the batch, and then each device the batch left out (one the
    caller can no longer see, or one deleted). Those are asked for at once, up to 200 of them,
    so one may wait for a connection as long as a request may take, and then takes that long
    itself.
    """
    before = 2 * BOOKING_REQUEST_SECONDS + BOOKING_TOPOLOGY_CHECK_SECONDS
    attempts = len(BOOKING_RETRY_WAITS_SECONDS) + 1
    retried = attempts * BOOKING_REQUEST_SECONDS + sum(BOOKING_RETRY_WAITS_SECONDS)
    again = BOOKING_REQUEST_SECONDS + 2 * BOOKING_REQUEST_SECONDS
    return before + BOOKING_REQUEST_SECONDS + 2 * retried + again


def booking_timeout() -> httpx.Timeout:
    """The client timeout of the booking (AI-COMMIT-12): the commit's HTTP_TIMEOUT to
    connect, write, and take a pooled connection, and `booking_bound_seconds` plus
    BOOKING_MARGIN_SECONDS to read the answer."""
    return httpx.Timeout(HTTP_TIMEOUT, read=booking_bound_seconds() + BOOKING_MARGIN_SECONDS)


# The canvas a commit builds is larger than the commit request that describes it (a
# node carries generated ids and fixed keys for each proposed device, an edge for each
# proposed link), so it is measured before anything is written (issue #1466): cabling
# takes the canvas PUT, a large-JSON route, at its MAX_REQUEST_BODY_BYTES plus
# LARGE_JSON_BODY_BYTES (issue #1484), the same setting this service reads, and a
# canvas over that is refused here, never there.
CANVAS_TOO_LARGE_DETAIL = (
    "The topology this commit builds is {size} bytes, over the {limit}-byte request "
    "body limit; commit fewer devices, elements, or links"
)


def canvas_put_limit() -> int:
    """Cabling's limit for the canvas PUT: the setting plus the large-JSON allowance
    its mark adds (`route_body_limit` of that route, read from the same setting)."""
    return settings.max_request_body_bytes + LARGE_JSON_BODY_BYTES


def canvas_put_bytes(canvas_data: dict[str, Any]) -> int:
    """The size of the canvas PUT body as httpx encodes it (compact, UTF-8)."""
    body = json.dumps({"canvas_data": canvas_data}, ensure_ascii=False, separators=(",", ":"))
    return len(body.encode("utf-8"))


class CommitError(Exception):
    """Raised when an upstream service rejects the commit.

    `message` is usually a plain string, but lines that cannot be wired
    (`_unwireable`) raise with a structured dict
    detail (`{"error": "topology_unwireable", ...}`) so the frontend can
    narrow it the same way it narrows other structured 4xx bodies; the route
    passes `message` straight through to `HTTPException(status_code, detail)`,
    which serializes either shape unchanged.
    """

    def __init__(self, status_code: int, message: str | dict[str, Any]) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class BookingMayBeRunning(CommitError):
    """The booking was sent and nothing says that reservations has finished with it, so the
    topology is kept (issue #2260): cabling's delete guard cannot see a reservation that is
    not committed yet."""


# Issues #2197 and #2224 (AI-COMMIT-21): what stands in for a refusal's text that holds an
# id which is not one of the commit's own devices, and for a refusal with no sentence.
REASON_NOT_SHOWN_TEXT = "the reason cannot be shown here (HTTP {status})"

# A UUID as text, with or without its hyphens.
_UUID_TEXT = re.compile(r"[0-9a-f]{8}-?(?:[0-9a-f]{4}-?){3}[0-9a-f]{12}", re.IGNORECASE)


def _roles_by_device_id(req: CommitRequest) -> dict[str, str]:
    """The proposal role of each device of the commit, by the device's id in the
    canonical form the other services answer, whatever form was sent."""
    return {str(_as_uuid(d.device_id) or d.device_id): d.role for d in req.devices}


def _shown_text(text: str, status_code: int, roles: Mapping[str, str] | None = None) -> str:
    """An upstream's text as a person may read it: never with an id in it (AI-COMMIT-21).

    Each id that names a device of the commit is replaced by its proposal role
    (`roles`, from `_roles_by_device_id`). A text holding any other id, such as a line
    the commit made, is replaced whole by REASON_NOT_SHOWN_TEXT, and the ids are logged.
    """
    others: list[str] = []

    def role(match: re.Match[str]) -> str:
        device_id = str(uuid.UUID(match.group()))
        if roles is not None and device_id in roles:
            return roles[device_id]
        others.append(device_id)
        return ""

    shown = _UUID_TEXT.sub(role, text)
    if not others:
        return shown
    logger.warning(
        "ai_commit_upstream_text_withheld",
        extra={"status_code": status_code, "ids": others[:5], "id_count": len(others)},
    )
    return REASON_NOT_SHOWN_TEXT.format(status=status_code)


def _unreadable_refusal(status_code: int, reason: str) -> None:
    """Log a refusal, or a part of one, that could not be read: its status and `reason`, a
    fixed code of `herd_common.upstream_body`, and nothing of the body."""
    logger.warning(
        "ai_commit_refusal_unreadable", extra={"status_code": status_code, "reason": reason}
    )


def _refusal_body(resp: httpx.Response) -> dict[str, Any] | None:
    """The JSON object another service refused with, or None, logged, when the body is not
    one."""
    try:
        return read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        _unreadable_refusal(resp.status_code, exc.reason)
        return None


def _shown_reason(
    body: dict[str, Any] | None, status_code: int, roles: Mapping[str, str] | None = None
) -> str:
    """The reason of a refusal as a person may read it (AI-COMMIT-21): the sentence of its
    `detail` (`refusal_sentence`), by role (`_shown_text`), then cut to its limit; else
    REASON_NOT_SHOWN_TEXT, logged here for a `detail` with no sentence and by
    `_refusal_body` for a body it could not read (None)."""
    sentence = refusal_sentence(body.get("detail")) if body is not None else None
    if sentence is None:
        if body is not None:
            _unreadable_refusal(status_code, WRONG_FIELD)
        return REASON_NOT_SHOWN_TEXT.format(status=status_code)
    text, limit = sentence
    return bounded(_shown_text(text, status_code, roles), limit)


def _refused(
    what: str,
    resp: httpx.Response,
    body: dict[str, Any] | None,
    roles: Mapping[str, str] | None = None,
) -> CommitError:
    """The refusal of one step, relayed with its status as `<what>: <reason>`. A status that
    is neither a success nor an error (a redirect, which no service answers) is a 502.
    Whether the step was refused is `outcome_of`'s to say; this only words it."""
    status_code = resp.status_code if resp.is_error else 502
    return CommitError(status_code, f"{what}: {_shown_reason(body, resp.status_code, roles)}")


# Issue #2140: the `error` of the structured 409 the commit answers when the
# reservation create lost a device to another booking in the window.
RESERVATION_WINDOW_CONFLICT_ERROR = "reservation_window_conflict"


def _is_instant(value: Any) -> bool:
    """True for a string `datetime.fromisoformat` reads, the form reservations writes."""
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _as_uuid(value: str) -> uuid.UUID | None:
    """The UUID a device id spells, or None for text that is not one."""
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _window_conflicts(body: dict[str, Any], device_ids: set[str]) -> list[dict[str, Any]] | None:
    """Return reservations' window-conflict list, rebuilt field by field, or None.

    Reservations' window-conflict 409 (RES-CONFLICT-6) carries `conflicts` beside
    its string `detail`: one `{device_id, free_at, free_at_is_lower_bound, busy}`
    per refused device, `busy` a list of `{start_time, end_time}`, or `{device_id}`
    alone for a device it gives no times of. The list is taken only when it is
    non-empty and every entry has exactly one of the two shapes: a string `device_id`
    that is a UUID naming one of this commit's own devices, and either none of the
    other three fields or times that are strings naming an instant and a boolean flag.
    Ids are compared as UUIDs, so another spelling of the same id (upper case) still
    matches; the entry keeps reservations' spelling. Each entry is rebuilt from those
    fields alone, so no other key of the upstream body is relayed. Anything else is
    None, and the caller keeps the plain text relay (AI-COMMIT-11).
    """
    own = {parsed for parsed in map(_as_uuid, device_ids) if parsed is not None}
    if not isinstance(body.get("detail"), str):
        return None
    conflicts = body.get("conflicts")
    if not isinstance(conflicts, list) or not conflicts:
        return None
    rebuilt: list[dict[str, Any]] = []
    for entry in conflicts:
        if not isinstance(entry, dict):
            return None
        device_id = entry.get("device_id")
        if not isinstance(device_id, str) or _as_uuid(device_id) not in own:
            return None
        if not entry.keys() & {"free_at", "free_at_is_lower_bound", "busy"}:
            rebuilt.append({"device_id": device_id})
            continue
        free_at = entry.get("free_at")
        lower_bound = entry.get("free_at_is_lower_bound")
        busy = entry.get("busy")
        if (
            not _is_instant(free_at)
            or not isinstance(lower_bound, bool)
            or not isinstance(busy, list)
        ):
            return None
        runs: list[dict[str, str]] = []
        for run in busy:
            if not isinstance(run, dict):
                return None
            start, end = run.get("start_time"), run.get("end_time")
            if not _is_instant(start) or not _is_instant(end):
                return None
            runs.append({"start_time": start, "end_time": end})
        rebuilt.append(
            {
                "device_id": device_id,
                "free_at": free_at,
                "free_at_is_lower_bound": lower_bound,
                "busy": runs,
            }
        )
    return rebuilt


# Splits a port name into alternating non-digit/digit runs so "eth2" sorts
# before "eth10" (issue #632, D2's natural port order). re.split with a
# capturing group always alternates str/int-able chunks at the same parity
# for any port name, so comparing two keys never hits a str-vs-int
# comparison, which sorted() would otherwise raise on.
_PORT_NAME_RUNS = re.compile(r"(\d+)")


def _natural_port_key(name: str) -> tuple[Any, ...]:
    # `isdecimal`, what `\d` matches: `isdigit` is also true of a superscript, which `int`
    # refuses.
    return tuple(int(part) if part.isdecimal() else part for part in _PORT_NAME_RUNS.split(name))


def _ports_answered(resp: httpx.Response) -> list[dict[str, Any]]:
    """Inventory's port list, each port with the `id` and `name` the canvas needs, or
    UpstreamBodyUnusable."""
    ports = read_json_body(resp, expect=list)
    for port in ports:
        if not (
            isinstance(port, dict)
            and is_uuid_text(port.get("id"))
            and isinstance(port.get("name"), str)
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    return ports


async def _fetch_device_ports(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    device_role: str,
    device_id: str,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch a device's ports, sorted in natural name order.

    CommitDevice.device (the raw inventory DeviceResponse payload the
    frontend forwards) carries no ports field (services/inventory/app/schemas
    /device.py's DeviceResponse has none), so port selection needs its own
    call to inventory's dedicated ports listing endpoint. A 404 means a
    genuinely portless device and is treated as "no ports", which the caller
    already handles by skipping the attachment. A transport failure or a 5xx
    means inventory could not answer the question at all, which is not the
    same thing: silently treating it as portless would drop a user-approved
    element attachment on a mere blip (issue #717), so it raises
    CommitError(503) instead, failing the whole commit closed before any
    topology is created. So does a 200 whose list cannot be read (issue #2220), and a
    read still in flight at `deadline`, the loop
    time `_build_canvas_data` set for every port read of the commit (issue #2016):
    the timeout's TimeoutError takes the transport failure's path.
    """
    url = f"{settings.inventory_service_url.rstrip('/')}/devices/{device_id}/ports"
    try:
        async with asyncio.timeout_at(deadline):
            resp = await client.get(url, headers=headers)
    except Exception as e:
        # Issues #1036 and #2152: the detail names the device by its proposal role,
        # never by its id, and never carries the transport error's text (which
        # names the internal URL).
        logger.warning(
            "ai_commit_device_ports_fetch_failed",
            extra={"device_id": device_id, "error_class": type(e).__name__},
        )
        raise CommitError(503, f"Failed to fetch ports for {device_role}") from e
    if resp.status_code == 404:
        return []
    outcome = outcome_of(resp)
    if outcome is not Outcome.DONE:
        logger.warning(
            "ai_commit_device_ports_fetch_failed",
            extra={"device_id": device_id, "status_code": resp.status_code},
        )
        if outcome is Outcome.REFUSED:
            return []
        raise CommitError(
            503,
            f"Failed to fetch ports for {device_role}: inventory answered HTTP {resp.status_code}",
        )
    try:
        ports = _ports_answered(resp)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "ai_commit_device_ports_fetch_failed",
            extra={
                "device_id": device_id,
                "status_code": resp.status_code,
                "reason": exc.reason,
            },
        )
        raise CommitError(
            503, f"Failed to fetch ports for {device_role}: inventory's answer could not be read"
        ) from exc
    return sorted(ports, key=lambda p: _natural_port_key(p["name"]))


async def _select_element_port(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    device_role: str,
    device_id: str,
    ports_cache: dict[str, list[dict[str, Any]]],
    claimed_ports: dict[str, set[str]],
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """Pick the next free port for one device's element attachment (D2).

    Ports come back pre-sorted in natural name order; the first one not
    already claimed by an earlier attachment of the SAME device in this
    proposal wins, so two attachments from one device to two elements land
    on two distinct ports. Cached per device role so a device with several
    attachments triggers one HTTP fetch, not one per edge.
    """
    if device_role not in ports_cache:
        ports_cache[device_role] = await _fetch_device_ports(
            client, headers, device_role, device_id, deadline
        )
    claimed = claimed_ports.setdefault(device_role, set())
    for port in ports_cache[device_role]:
        if port["id"] not in claimed:
            claimed.add(port["id"])
            return port
    return None


async def _build_canvas_data(
    client: httpx.AsyncClient, headers: dict[str, str], req: CommitRequest
) -> dict[str, Any]:
    """Build a React-Flow-compatible canvas_data from the accepted proposal.

    The frontend renders this via the standard topology load path, so the
    shape has to match what `loadCanvas` expects: nodes keyed by a canvas
    UUID with `device`/`label`/`topologyType` (or, for a network element,
    `element`), edges keyed by UUID with `layer`, referencing the node ids as
    `source`/`target`.

    Network elements (issue #632, ADR 0012) persist as one `networkElementNode`
    per proposed element, positioned in a row below the devices. A device-to-
    element edge needs a concrete device-side port, which the model never
    sees (D2: port selection is the committer's job, not the LLM's), so this
    is async and takes the caller's httpx client to fetch each attaching
    device's ports on demand.
    """
    role_to_node_id: dict[str, str] = {}
    device_node_id_by_role: dict[str, str] = {}
    device_id_by_role: dict[str, str] = {}
    element_node_id_by_role: dict[str, str] = {}
    nodes: list[dict[str, Any]] = []
    base_x, base_y, step_x = 200, 200, 220

    for idx, proposed in enumerate(req.devices):
        node_id = str(uuid.uuid4())
        role_to_node_id[proposed.role] = node_id
        device_node_id_by_role[proposed.role] = node_id
        device_id_by_role[proposed.role] = proposed.device_id
        position = proposed.position or {"x": base_x + idx * step_x, "y": base_y}
        nodes.append(
            {
                "id": node_id,
                "type": "deviceNode",
                "position": position,
                "data": {
                    "device": {"id": proposed.device_id},
                    "label": proposed.role,
                    "topologyType": "PHYSICAL",
                },
            }
        )

    element_row_y = base_y + step_x
    for idx, proposed in enumerate(req.elements):
        node_id = str(uuid.uuid4())
        role_to_node_id[proposed.role] = node_id
        element_node_id_by_role[proposed.role] = node_id
        nodes.append(
            {
                "id": node_id,
                "type": "networkElementNode",
                "position": {"x": base_x + idx * step_x, "y": element_row_y},
                "data": {
                    "element": {
                        "id": str(uuid.uuid4()),
                        "element_type": proposed.element_type,
                        "label": proposed.label,
                        "attrs": proposed.attrs,
                    }
                },
            }
        )

    edges: list[dict[str, Any]] = []
    ports_cache: dict[str, list[dict[str, Any]]] = {}
    claimed_ports: dict[str, set[str]] = {}
    # One deadline for every port read of this commit (issue #2016), set before the first.
    deadline = asyncio.get_running_loop().time() + PORT_READS_DEADLINE_SECONDS

    for edge in req.edges:
        source_is_device = edge.source_role in device_node_id_by_role
        target_is_device = edge.target_role in device_node_id_by_role
        source_is_element = edge.source_role in element_node_id_by_role
        target_is_element = edge.target_role in element_node_id_by_role

        if source_is_device and target_is_device:
            # Device-to-device: unchanged from the pre-#632 shape.
            edges.append(
                {
                    "id": str(uuid.uuid4()),
                    "source": device_node_id_by_role[edge.source_role],
                    "target": device_node_id_by_role[edge.target_role],
                    "data": {"layer": edge.layer},
                }
            )
            continue

        if (source_is_device and target_is_element) or (source_is_element and target_is_device):
            device_role = edge.source_role if source_is_device else edge.target_role
            element_role = edge.target_role if source_is_device else edge.source_role
            port = await _select_element_port(
                client,
                headers,
                device_role,
                device_id_by_role[device_role],
                ports_cache,
                claimed_ports,
                deadline,
            )
            if port is None:
                # No port left to attach with (zero ports on the device, or
                # every port already claimed by another element attachment
                # of this same device in the proposal): skip the edge rather
                # than emit an attachment with no source_port_name, which
                # cabling's classify_element_edge would reject as
                # element_edge_no_port anyway.
                logger.warning(
                    "ai_commit_element_attachment_skipped_no_port",
                    extra={"role": device_role, "device_id": device_id_by_role[device_role]},
                )
                continue
            edges.append(
                {
                    "id": str(uuid.uuid4()),
                    "source": device_node_id_by_role[device_role],
                    "target": element_node_id_by_role[element_role],
                    "data": {
                        "layer": edge.layer,
                        "source_port_id": port["id"],
                        "source_port_name": port["name"],
                    },
                }
            )
            continue

        # Neither side resolved to a device-plus-element pair: a dangling
        # role (unknown on one or both sides) or an element_to_element edge
        # (rejected upstream by the generator's validation, D4, but a direct
        # /commit caller could still send one). Both are silently dropped,
        # matching the pre-#632 dangling-role treatment.
        continue

    return {"nodes": nodes, "edges": edges, "selectedEdgeLayer": "L2"}


# Issue #2220: a create that went through, answered with a body its id cannot be read from.
# The topology has no id here, so it cannot be deleted, and the text says it may be left.
# `name` in this and the texts below is the topology's name as the commit's request gave it.
TOPOLOGY_ANSWER_UNREADABLE_TEXT = (
    "Failed to create topology: cabling's answer could not be read. Nothing was booked; an "
    'empty topology named "{name}" may be left in your topologies.'
)

# Issue #2259: a topology create with no answer, by whether its request was sent.
TOPOLOGY_NOT_SENT_TEXT = (
    "Failed to create topology: cabling could not be reached. Nothing was created and "
    "nothing was booked; you can commit again."
)
TOPOLOGY_NO_ANSWER_TEXT = (
    "Failed to create topology: no answer came from cabling. Nothing was booked; an empty "
    'topology named "{name}" may be left in your topologies.'
)
# Issue #2430: a create answered with a status that does not say what was done.
TOPOLOGY_ANSWER_ERROR_TEXT = (
    "Failed to create topology: cabling answered HTTP {status}. Nothing was booked; an empty "
    'topology named "{name}" may be left in your topologies.'
)

# A booking reservations ended with an answer that does not say how (AI-COMMIT-11), by what
# became of the topology's delete, which cabling refuses while a reservation holds the
# topology (TOPO-DEL-2). `answer` is one of the two texts after them. With no reservation id
# there is no push to make, in any of the three.
BOOKED_TEXT = (
    'The reservation was booked, but {answer}. The reservation and its topology "{name}" '
    "were kept; look for them on the Reservations page before you commit again."
)
NOT_BOOKED_TEXT = (
    "Failed to create reservation: {answer}. Nothing was booked and nothing was kept; you "
    "can commit again."
)
MAYBE_BOOKED_TEXT = (
    "The reservation may have been booked: {answer}, and HERD could not check. A topology "
    'named "{name}" may be left; look on the Reservations page before you commit again.'
)
BOOKING_ANSWER_UNREADABLE = "reservations' answer could not be read"
BOOKING_ANSWER_ERROR = "reservations answered with an error (HTTP 500)"

# Issue #2260 (AI-COMMIT-12): a booking whose request was never sent, and one that was sent
# and may still be running. Before its first commit the create waits for its own reads (30
# seconds or more, when its peers are slow) and for the locks on the devices, so the person
# is told to wait before they look.
BOOKING_NOT_SENT_TEXT = (
    "Failed to create reservation: reservations could not be reached. Nothing was booked; "
    "you can commit again."
)
BOOKING_NO_ANSWER_TEXT = (
    "The reservation may have been booked: no clear answer came from reservations, and the "
    'booking may still be running. The topology "{name}" was kept. Wait a minute, then look '
    "on the Reservations page before you commit again; if the reservation is not there, you "
    "can delete the topology."
)
NO_CONFIG_APPLIED_TEXT = " No device configuration was applied."

# Issue #2322 (AI-COMMIT-13): what follows a refusal whose rollback did not delete the
# topology. The commit dialog keeps a toast that holds the words from "could not" to
# "topologies" until it is dismissed (`TOPOLOGY_LEFT_WORDS`,
# frontend/src/lib/aiCommitFailure.ts; tests/unit/test_ai_commit_failure_words_parity.py).
TOPOLOGY_LEFT_TEXT = (
    'The new topology "{name}" could not be deleted and may be left in your topologies; you '
    "can delete it there."
)


def _answered_id(resp: httpx.Response) -> str:
    """The `id` of what a create made (`is_uuid_text`), or UpstreamBodyUnusable."""
    created = read_json_body(resp, expect=dict).get("id")
    if not is_uuid_text(created):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return created


async def _create_topology(client: httpx.AsyncClient, headers: dict[str, str], name: str) -> str:
    url = f"{settings.cabling_service_url.rstrip('/')}/topologies"
    try:
        resp = await client.post(url, json={"name": name}, headers=headers)
    except Exception as exc:
        # The class only, never the exception's text, which holds the internal URL.
        logger.warning("ai_commit_topology_no_answer", extra={"error_class": type(exc).__name__})
        not_sent = outcome_of(exc) is Outcome.NOT_SENT
        raise CommitError(
            502,
            TOPOLOGY_NOT_SENT_TEXT if not_sent else TOPOLOGY_NO_ANSWER_TEXT.format(name=name),
        ) from exc
    outcome = outcome_of(resp)
    if outcome is Outcome.REFUSED:
        raise _refused("Failed to create topology", resp, _refusal_body(resp))
    if outcome is Outcome.NOT_KNOWN:
        logger.warning("ai_commit_topology_no_answer", extra={"status_code": resp.status_code})
        raise CommitError(
            502, TOPOLOGY_ANSWER_ERROR_TEXT.format(status=resp.status_code, name=name)
        )
    try:
        return _answered_id(resp)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "ai_commit_topology_answer_unreadable",
            extra={"status_code": resp.status_code, "reason": exc.reason},
        )
        raise CommitError(502, TOPOLOGY_ANSWER_UNREADABLE_TEXT.format(name=name)) from exc


async def _update_topology_canvas(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    topology_id: str,
    canvas_data: dict[str, Any],
) -> None:
    url = f"{settings.cabling_service_url.rstrip('/')}/topologies/{topology_id}"
    # Names no `expected_revision` (TOPO-EDIT-8, issue #1813): this writes the first
    # canvas of the topology `_create_topology` just made, which cabling accepts only
    # while no canvas is stored there, and refuses with 428 (raised as a CommitError
    # like any other refusal) once one is.
    resp = await client.put(url, json={"canvas_data": canvas_data}, headers=headers)
    # A save that is not known to be stored is undone like a refused one: with its topology.
    if outcome_of(resp) is not Outcome.DONE:
        raise _refused("Failed to save canvas", resp, _refusal_body(resp))


def _unwireable(topology_id: str, invalid_edges: list[dict[str, Any]]) -> CommitError:
    """The one refusal of lines that cannot be wired (AI-COMMIT-10), whichever check
    found them: the commit's own, or reservations' (AI-COMMIT-11)."""
    logger.warning(
        "ai_commit_topology_unwireable",
        extra={"topology_id": topology_id, "invalid_edge_count": len(invalid_edges)},
    )
    return CommitError(
        422,
        {
            "error": "topology_unwireable",
            "invalid_edges": invalid_edges,
            "message": (
                f"{len(invalid_edges)} proposed connection"
                f"{'' if len(invalid_edges) == 1 else 's'} cannot be wired with the "
                "current cabling; see invalid_edges for which ones and why."
            ),
        },
    )


# What a 200 of the wireability check lacked, by the reason it could not be used; any other
# reason reads `response body could not be read`.
VALIDATE_UNREADABLE_TEXTS = {
    NOT_JSON: "response body was not JSON",
    WRONG_TYPE: "response had no boolean 'valid' field",
}


def _invalid_lines(edges: Any, roles: Mapping[str, str]) -> list[dict[str, Any]]:
    """Cabling's `invalid_edges` as the commit answers them, by proposal role, or
    UpstreamBodyUnusable when an entry is not one: `edge_id` and `reason` are text, the
    reason with no id in it, and each device id is text or absent."""
    if not isinstance(edges, list):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    lines = []
    for edge in edges:
        if not isinstance(edge, dict):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        edge_id, reason = edge.get("edge_id"), edge.get("reason")
        ends = [edge.get("source_device_id"), edge.get("target_device_id")]
        if (
            not isinstance(edge_id, str)
            or not isinstance(reason, str)
            or _UUID_TEXT.search(reason)
            or not all(end is None or isinstance(end, str) for end in ends)
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        source_role, target_role = (roles.get(end or "", "unknown") for end in ends)
        lines.append(
            {
                "edge_id": edge_id,
                "source_role": source_role,
                "target_role": target_role,
                "reason": reason,
            }
        )
    return lines


async def _validate_topology_wireable(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    topology_id: str,
    role_by_device_id: dict[str, str],
) -> None:
    """Fail fast when the just-saved canvas has no physical wiring path.

    Diagnosis option 3: before this, an edge the AI proposed between two
    devices with no cable between them surfaced only when
    `_create_reservation` called into reservations, whose
    `_validate_topology_connectivity` 422s with a single opaque STRING detail
    ("Topology has unreachable edges in the cabling graph: ...") built from
    cabling's own validate response. Calling cabling's user-facing
    `POST /topologies/{id}/validate` here, right after the canvas PUT and
    before the reservation is ever created, gets the SAME structured
    `TopologyValidationResponse` reservations computes internally, but early
    enough to report it with the proposal's ROLE names (node ids and device
    ids mean nothing to the user) instead of a generic sentence. This is the
    first line of defense; reservations' own 422 stays as the second, in case
    of a race between the two calls, and `_create_reservation` answers it with
    the same detail (issue #2197).

    A transport failure, a 5xx or a redirect, or a 200 that cannot be read (its body is
    not JSON or nested too deep, has no boolean `valid`, or has `valid: false` with
    lines not in cabling's shape; issue #2220) all mean cabling could not actually
    answer the question, which is not the same as a clean pass: every one of
    those fails closed with a 503 (the same rule `_fetch_device_ports`
    follows for issue #717, and the same rule `_fetch_fork_intended_wires`
    follows service-side). Only an explicit `valid: true` proceeds.
    """
    url = f"{settings.cabling_service_url.rstrip('/')}/topologies/{topology_id}/validate"
    try:
        resp = await client.post(url, headers=headers)
    except Exception as e:
        logger.warning(
            "ai_commit_validate_unreachable",
            extra={"topology_id": topology_id, "error_class": type(e).__name__},
        )
        raise CommitError(
            503, "Failed to validate topology wireability: cabling unreachable"
        ) from e
    outcome = outcome_of(resp)
    if outcome is Outcome.NOT_KNOWN:
        logger.warning(
            "ai_commit_validate_failed",
            extra={"topology_id": topology_id, "status_code": resp.status_code},
        )
        raise CommitError(
            503,
            f"Failed to validate topology wireability: cabling answered HTTP {resp.status_code}",
        )
    if outcome is Outcome.REFUSED:
        # Not expected against a topology this same request just created with
        # the same JWT (creator-or-admin is always satisfied), but fail
        # closed on an unexpected 4xx rather than silently proceeding.
        raise _refused("Failed to validate topology", resp, _refusal_body(resp))

    try:
        result = read_json_body(resp, expect=dict)
        if not isinstance(result.get("valid"), bool):
            raise UpstreamBodyUnusable(WRONG_TYPE)
        if result["valid"]:
            return
        invalid_edges = _invalid_lines(result.get("invalid_edges"), role_by_device_id)
    except UpstreamBodyUnusable as exc:
        # Cabling did not answer the question, which is not a pass: only an explicit
        # `valid: true` proceeds.
        logger.warning(
            "ai_commit_validate_unreadable",
            extra={"topology_id": topology_id, "reason": exc.reason},
        )
        raise CommitError(
            503,
            "Failed to validate topology wireability: "
            + VALIDATE_UNREADABLE_TEXTS.get(exc.reason, "response body could not be read"),
        ) from exc
    raise _unwireable(topology_id, invalid_edges)


async def _delete_topology(
    client: httpx.AsyncClient, headers: dict[str, str], topology_id: str
) -> httpx.Response | None:
    """Send the rollback delete; never raises. Returns cabling's answer, or None when
    there was none."""
    url = f"{settings.cabling_service_url.rstrip('/')}/topologies/{topology_id}"
    try:
        resp = await client.delete(url, headers=headers)
    except Exception:
        logger.exception("rollback_topology_delete_failed", extra={"topology_id": topology_id})
        return None
    if outcome_of(resp) is not Outcome.DONE:
        # Issue #977: cabling refuses (409 topology_in_use) while a live
        # reservation references the topology, which here means the reservation
        # create landed even though this call saw a failure. Keeping the
        # topology is then correct; log it so the leftover is not silent.
        logger.warning(
            "rollback_topology_delete_refused",
            extra={"topology_id": topology_id, "status": resp.status_code},
        )
    return resp


def _was_deleted(resp: httpx.Response | None) -> bool:
    """True for the one answer that says the topology is gone: 204, the delete's success."""
    return resp is not None and resp.status_code == 204


async def _rolled_back(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    topology_id: str,
    topology_name: str,
    refusal: CommitError,
) -> CommitError:
    """Send the topology's delete and return what the commit answers: the refusal as it is
    when the topology was deleted, else the refusal and then TOPOLOGY_LEFT_TEXT (issue
    #2322, AI-COMMIT-13). A structured refusal keeps its fields and gets the sentence as
    `topology_left`; a text is cut so that the two together stay within the length a reader
    is shown."""
    if _was_deleted(await _delete_topology(client, headers, topology_id)):
        return refusal
    left = TOPOLOGY_LEFT_TEXT.format(name=topology_name)
    if isinstance(refusal.message, dict):
        return CommitError(refusal.status_code, {**refusal.message, "topology_left": left})
    reason = bounded(refusal.message, SENTENCE_MAX_LENGTH - len(left) - 2)
    stop = "" if reason.endswith((".", "!", "?")) else "."
    return CommitError(refusal.status_code, f"{reason}{stop} {left}")


def _reservation_holds_topology(resp: httpx.Response) -> bool:
    """True for the one refusal of a topology delete that says a reservation holds the
    topology: 409 with `detail.error` `topology_in_use` (TOPO-DEL-2)."""
    if resp.status_code != 409:
        return False
    try:
        detail = read_json_body(resp, expect=dict).get("detail")
    except UpstreamBodyUnusable:
        return False
    return isinstance(detail, dict) and detail.get("error") == "topology_in_use"


def _not_found_in_inventory(status_code: int, roles: list[str]) -> CommitError:
    """The refusal of a commit whose devices, named by proposal role, inventory did not
    answer for the caller: the booking's (AI-COMMIT-11) and the commit's own
    (`_require_devices`) alike."""
    return CommitError(
        status_code, f"Failed to create reservation: {', '.join(roles)} not found in inventory"
    )


async def _require_devices(
    client: httpx.AsyncClient, headers: dict[str, str], req: CommitRequest
) -> None:
    """Refuse a commit naming a device inventory does not answer for the caller, as the
    booking would (RES-CREATE-9), before any configuration is judged or anything written.

    One batch read with the caller's JWT, so a device that does not exist and one the
    caller may not see are the same answer, a 422 naming the proposal roles. An
    inventory that cannot be asked, whatever the error of the request, or whose answer
    cannot be read, is a 503: whether the devices exist is not known. A refusal of the
    read itself is relayed.
    """
    what = "Failed to fetch devices"
    log = {"device_count": len(req.devices)}
    try:
        items = await fetch_devices_batch(client, headers, [d.device_id for d in req.devices])
        if not all(is_uuid_text(item.get("id")) for item in items):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except httpx.HTTPStatusError as exc:
        resp = exc.response
        logger.warning(
            "ai_commit_devices_fetch_failed", extra={**log, "status_code": resp.status_code}
        )
        if outcome_of(resp) is Outcome.REFUSED:
            raise _refused(what, resp, _refusal_body(resp), _roles_by_device_id(req)) from None
        raise CommitError(503, f"{what}: inventory answered HTTP {resp.status_code}") from None
    except UpstreamBodyUnusable as exc:
        logger.warning("ai_commit_devices_fetch_failed", extra={**log, "reason": exc.reason})
        raise CommitError(503, f"{what}: inventory's answer could not be read") from None
    except Exception as exc:
        # The class only (issue #1036): the error's text names the internal URL.
        logger.warning(
            "ai_commit_devices_fetch_failed", extra={**log, "error_class": type(exc).__name__}
        )
        raise CommitError(503, what) from None
    answered = {uuid.UUID(item["id"]) for item in items}
    gone = [d.role for d in req.devices if _as_uuid(d.device_id) not in answered]
    if gone:
        raise _not_found_in_inventory(422, gone)


def _roles_not_found(body: dict[str, Any], req: CommitRequest) -> list[str]:
    """The proposal roles of the devices a refused reservation says inventory did not
    find (`missing_device_ids` beside its `detail`, issue #2152), so the dialog names
    them as it proposed them; empty for any other answer."""
    missing = body.get("missing_device_ids")
    if not isinstance(missing, list):
        return []
    # Reservations answers each id in its canonical form, whatever form was sent.
    return [d.role for d in req.devices if str(_as_uuid(d.device_id)) in missing]


# Issue #2197: the reason when reservations answered `unreachable_edges` and the list
# could not be read. Fixed text: the sentence beside it names the lines by id.
LINES_NOT_WIREABLE_TEXT = (
    "one or more proposed connections cannot be wired with the current cabling"
)


def _unreachable_lines(edges: Any, roles: Mapping[str, str]) -> list[dict[str, Any]] | None:
    """Reservations' `unreachable_edges` (RES-CREATE-23) as the `invalid_edges` the
    commit's own check answers, by proposal role, or None.

    The list is taken only when it is non-empty and every entry has two string device
    ids that each name one of this commit's own devices and a non-empty string `reason`
    with no id in it. The reason is cabling's `InvalidEdge.reason`, the field the
    commit's own check relays. Reservations names no line, so `edge_id` is empty.
    """
    if not isinstance(edges, list) or not edges:
        return None
    lines: list[dict[str, Any]] = []
    for edge in edges:
        if not isinstance(edge, dict):
            return None
        source, target = edge.get("source_device_id"), edge.get("target_device_id")
        reason = edge.get("reason")
        if not (isinstance(source, str) and isinstance(target, str) and isinstance(reason, str)):
            return None
        source_role = roles.get(str(_as_uuid(source)))
        target_role = roles.get(str(_as_uuid(target)))
        if source_role is None or target_role is None:
            return None
        if not reason or _UUID_TEXT.search(reason):
            return None
        lines.append(
            {
                "edge_id": "",
                "source_role": source_role,
                "target_role": target_role,
                "reason": reason,
            }
        )
    return lines


def _booking_refusal(resp: httpx.Response, req: CommitRequest, topology_id: str) -> CommitError:
    """What the commit answers for a reservation create that was refused (AI-COMMIT-11)."""
    what = "Failed to create reservation"
    status_code = resp.status_code
    body = _refusal_body(resp)
    roles = _roles_by_device_id(req)
    # Issue #2197: a line whose cable went away after the commit's own check is answered as
    # that check answers one.
    fields = body or {}
    edges = fields.get("unreachable_edges") if status_code == 422 else None
    lines = _unreachable_lines(edges, roles)
    if lines is not None:
        return _unwireable(topology_id, lines)
    gone = _roles_not_found(fields, req)
    if gone:
        return _not_found_in_inventory(status_code, gone)
    if edges is not None:
        _unreadable_refusal(status_code, WRONG_FIELD)
        return CommitError(status_code, f"{what}: {LINES_NOT_WIREABLE_TEXT}")
    refused = _refused(what, resp, body, roles)
    # Issue #2140: a device lost to another booking is relayed with its structured list, so
    # the dialog can name each device it proposed; the sentence stays in `message`, by role,
    # for a reader of text.
    conflicts = (
        _window_conflicts(fields, {d.device_id for d in req.devices})
        if status_code == 409
        else None
    )
    if conflicts is None:
        return refused
    return CommitError(
        409,
        {
            "error": RESERVATION_WINDOW_CONFLICT_ERROR,
            "message": refused.message,
            "conflicts": conflicts,
        },
    )


async def _create_reservation(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    req: CommitRequest,
    topology_id: str,
) -> httpx.Response:
    """Book the reservation: reservations' answer to a create it ended without refusing it,
    a success or a 500, which the caller reads outside the rollback (`_booked_id`).

    Waits for the answer as long as `booking_timeout` says (issue #2358). Raises CommitError
    when the request was never sent, and when reservations refused it: no live reservation
    was or will be made. Raises BookingMayBeRunning when the request may have been sent and
    no answer came, or a status reservations itself does not send: the create may still
    commit.
    """
    url = f"{settings.reservations_service_url.rstrip('/')}/"
    body = {
        "device_ids": [d.device_id for d in req.devices],
        "topology_id": topology_id,
        "purpose": req.purpose,
        "start_time": req.start_time.isoformat(),
        "end_time": req.end_time.isoformat(),
    }
    try:
        resp = await client.post(url, json=body, headers=headers, timeout=booking_timeout())
    except Exception as exc:
        log = {"topology_id": topology_id, "error_class": type(exc).__name__}
        if outcome_of(exc) is Outcome.NOT_SENT:
            logger.warning("ai_commit_booking_not_sent", extra=log)
            raise CommitError(502, BOOKING_NOT_SENT_TEXT) from exc
        logger.warning("ai_commit_booking_no_answer", extra=log)
        raise _booking_may_be_running(req) from exc
    outcome = outcome_of(resp, refuses_with=BOOKING_REFUSES_WITH)
    # A 500 is reservations' own: the create has ended, which `_booked_id` builds on.
    if outcome is Outcome.DONE or resp.status_code == 500:
        return resp
    if outcome is Outcome.REFUSED:
        raise _booking_refusal(resp, req, topology_id)
    logger.warning(
        "ai_commit_booking_no_answer",
        extra={"topology_id": topology_id, "status_code": resp.status_code},
    )
    raise _booking_may_be_running(req)


def _booking_may_be_running(req: CommitRequest) -> BookingMayBeRunning:
    unapplied = NO_CONFIG_APPLIED_TEXT if req.apply_configs else ""
    return BookingMayBeRunning(
        502, BOOKING_NO_ANSWER_TEXT.format(name=req.topology_name) + unapplied
    )


async def _booked_id(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    resp: httpx.Response,
    topology_id: str,
    req: CommitRequest,
) -> str:
    """The id of the reservation a create booked, or the 502 for an answer it cannot be
    read from: a success whose body holds no id, or a 500, which the create may have ended
    with after it booked.

    Reservations answers a create after its own commit, so by now the reservation exists
    or never will, and cabling's delete guard can tell which. The topology's delete is
    sent and the 502 says what became of it: refused because a reservation holds the
    topology, booked; deleted (204, the route's one success), not booked; anything else,
    not known. A reservation that has already ended (cancelled in those moments) holds no
    topology, so it reads as not booked.
    """
    if outcome_of(resp) is Outcome.DONE:
        try:
            return _answered_id(resp)
        except UpstreamBodyUnusable as exc:
            answer, reason = BOOKING_ANSWER_UNREADABLE, exc.reason
    else:
        answer, reason = BOOKING_ANSWER_ERROR, "server_error"
    deleted = await _delete_topology(client, headers, topology_id)
    unapplied = NO_CONFIG_APPLIED_TEXT if req.apply_configs else ""
    name = req.topology_name
    if deleted is not None and _reservation_holds_topology(deleted):
        outcome, text = "booked", BOOKED_TEXT.format(answer=answer, name=name) + unapplied
    elif _was_deleted(deleted):
        outcome, text = "not_booked", NOT_BOOKED_TEXT.format(answer=answer)
    else:
        outcome = "unknown"
        text = MAYBE_BOOKED_TEXT.format(answer=answer, name=name) + unapplied
    logger.warning(
        "ai_commit_booking_answer_unreadable",
        extra={
            "topology_id": topology_id,
            "status_code": resp.status_code,
            "reason": reason,
            "outcome": outcome,
        },
    )
    raise CommitError(502, text)


def _push_result(
    device: CommitDevice, resp: httpx.Response, roles: Mapping[str, str]
) -> DeviceConfigResult:
    """The result of a push execution answered with a success status (AI-COMMIT-17): the
    run's own `status`, `error`, and `id`, or `unknown` with PUSH_ANSWER_UNREADABLE_TEXT."""
    try:
        run = read_json_body(resp, expect=dict)
        run_status, error, run_id = run.get("status"), run.get("error"), run.get("id")
        if (
            not isinstance(run_status, str)
            or not isinstance(error, str | None)
            or not (run_id is None or is_uuid_text(run_id))
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        logger.warning(
            "ai_commit_config_push_answer_unreadable",
            extra={
                "device_id": device.device_id,
                "status_code": resp.status_code,
                "reason": exc.reason,
            },
        )
        return DeviceConfigResult(
            role=device.role,
            device_id=device.device_id,
            status="unknown",
            error=PUSH_ANSWER_UNREADABLE_TEXT,
        )
    if error is not None:
        error = bounded(_shown_text(error, resp.status_code, roles), SENTENCE_MAX_LENGTH)
    return DeviceConfigResult(
        role=device.role,
        device_id=device.device_id,
        status="success" if run_status.upper() == "SUCCESS" else "failed",
        error=error,
        run_id=run_id,
    )


async def _push_config(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    device: CommitDevice,
    body: dict[str, Any],
    roles: Mapping[str, str],
    *,
    deadline_at: float,
    deadline_text: str,
) -> DeviceConfigResult:
    """Push one device's configuration and say what became of it; never raises.

    The push waits for execution's answer up to `configure_push_timeout()`, and no longer
    than `deadline_at`. One whose request may have reached execution and got no answer, cut
    off by its own timeout, a dropped connection, or the deadline, is `unknown`, never
    `failed`: execution may still be configuring the device (issue #2042). So is one whose
    answer does not say what was done (`outcome_of`, issue #2395).
    """

    def result(status: str, error: str) -> DeviceConfigResult:
        return DeviceConfigResult(
            role=device.role, device_id=device.device_id, status=status, error=error
        )

    url = f"{settings.execution_service_url.rstrip('/')}/execute"
    log = {"device_id": device.device_id}
    try:
        async with asyncio.timeout_at(deadline_at):
            resp = await client.post(
                url, json=body, headers=headers, timeout=configure_push_timeout()
            )
    except TimeoutError:
        logger.warning(
            "ai_commit_config_push_deadline_passed",
            extra={**log, "deadline_s": settings.ai_commit_config_deadline_s},
        )
        return result("unknown", PUSH_DEADLINE_IN_FLIGHT_TEXT.format(deadline=deadline_text))
    except Exception as exc:
        # Issue #1036: the class only, never the URL-bearing text.
        error_class = type(exc).__name__
        if outcome_of(exc) is Outcome.NOT_SENT:
            return result("failed", f"request failed ({error_class})")
        logger.warning("ai_commit_config_push_no_answer", extra={**log, "error_class": error_class})
        return result("unknown", PUSH_NO_ANSWER_TEXT.format(error_class=error_class))
    outcome = outcome_of(resp, refuses_with=PUSH_REFUSES_WITH)
    if outcome is Outcome.REFUSED:
        return result("failed", _shown_reason(_refusal_body(resp), resp.status_code, roles))
    if outcome is Outcome.NOT_KNOWN:
        logger.warning(
            "ai_commit_config_push_no_answer", extra={**log, "status_code": resp.status_code}
        )
        return result("unknown", PUSH_ANSWER_ERROR_TEXT.format(status=resp.status_code))
    return _push_result(device, resp, roles)


async def _apply_configs(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    req: CommitRequest,
    user_id: str,
    reservation_id: str,
) -> list[DeviceConfigResult]:
    """Call /execution/execute per device with config, one after another; never raises.

    Per-device failures are captured as result entries. The /execute endpoint
    admits an admin, or a non-admin holding an ACL manage grant on the device
    for the configure action; any other non-admin gets a 403 entry rather than
    a blocked commit. Config is optional, so devices without a config are marked
    'skipped'.

    Issue #2042: all pushes together end by AI_COMMIT_CONFIG_DEADLINE_S after this
    function starts. A device the deadline left unattempted is `skipped` with
    PUSH_DEADLINE_NOT_REACHED_TEXT.
    """
    deadline_s = settings.ai_commit_config_deadline_s
    deadline_at = asyncio.get_running_loop().time() + deadline_s
    deadline_text = f"{deadline_s:g}"
    roles = _roles_by_device_id(req)
    results: list[DeviceConfigResult] = []
    not_attempted: list[str] = []
    for device in req.devices:
        if not device.config:
            results.append(
                DeviceConfigResult(role=device.role, device_id=device.device_id, status="skipped")
            )
            continue
        if asyncio.get_running_loop().time() >= deadline_at:
            not_attempted.append(device.device_id)
            results.append(
                DeviceConfigResult(
                    role=device.role,
                    device_id=device.device_id,
                    status="skipped",
                    error=PUSH_DEADLINE_NOT_REACHED_TEXT.format(deadline=deadline_text),
                )
            )
            continue
        body = {
            "device_id": device.device_id,
            "action": "configure",
            "user_id": user_id,
            "reservation_id": reservation_id,
            "method_kwargs": device.config,
        }
        results.append(
            await _push_config(
                client,
                headers,
                device,
                body,
                roles,
                deadline_at=deadline_at,
                deadline_text=deadline_text,
            )
        )
    if not_attempted:
        # Ids and a count only (AI-LOG-6): which devices the deadline left
        # unconfigured, since the toast gives counts and the results are not kept.
        logger.warning(
            "ai_commit_config_not_attempted",
            extra={
                "reservation_id": reservation_id,
                "not_attempted_count": len(not_attempted),
                "device_ids": not_attempted,
                "deadline_s": deadline_s,
            },
        )
    return results


async def commit_proposal(
    req: CommitRequest,
    user_bearer_token: str,
    user_id: str,
) -> CommitResponse:
    """Commit an AI proposal: create topology + reservation, optionally run configs.

    Judges the window as the reservation create will (issue #2223), before the first call
    to another service. Reservations stays the judge: a start that passes here and is past
    the grace by the time the booking is made is refused there, and rolled back.
    Validates every device config before we write to any upstream service, so a refused
    one is a 422 with nothing to undo. This is the guardrail between LLM-proposed
    kwargs and driver method_kwargs. The judgments are the last thing before the first
    write: every check that needs none (the window, the connection types, the devices, the
    ports, the canvas's size) has passed by then. If topology creation succeeds
    but the canvas save or the wireability validate fails, or the reservation
    create is refused or never sent, the topology is deleted to roll back so the
    user does not end up with a dangling empty topology, and the answer says so
    when it could not be (`_rolled_back`); a booking that may still
    be running keeps it (issue #2260), and one that ended without saying how is told
    by what became of the delete (`_booked_id`). All upstream calls carry the user's JWT so
    existing RBAC rules apply (device visibility, admin-only config apply, etc.).
    """
    try:
        booking_window(req.start_time, req.end_time, datetime.now(timezone.utc))
    except ValueError as exc:
        raise CommitError(422, str(exc)) from None

    configured = [device for device in req.devices if device.config]
    try:
        for device in configured:
            registry_schema_for(device.connection_type, role=device.role)
    except ConfigValidationError as exc:
        raise CommitError(422, str(exc)) from exc

    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    role_by_device_id = _roles_by_device_id(req)

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        if configured:
            await _require_devices(client, headers, req)
        # Built inside the client block: an element attachment edge needs a
        # port lookup against inventory (D2), which reuses this same client.
        canvas_data = await _build_canvas_data(client, headers, req)
        size = canvas_put_bytes(canvas_data)
        canvas_limit = canvas_put_limit()
        if size > canvas_limit:
            raise CommitError(413, CANVAS_TOO_LARGE_DETAIL.format(size=size, limit=canvas_limit))
        try:
            for device in configured:
                await judge_on_a_worker(
                    validate_device_config, device.connection_type, device.config, role=device.role
                )
        except ConfigValidationError as exc:
            raise CommitError(422, str(exc)) from exc
        topology_id = await _create_topology(client, headers, req.topology_name)
        try:
            await _update_topology_canvas(client, headers, topology_id, canvas_data)
            # Commit-time fail-fast (diagnosis option 3): check wireability
            # before spending a reservation create call, and before the user
            # sees reservations' generic string-detail 422.
            await _validate_topology_wireable(client, headers, topology_id, role_by_device_id)
            booked = await _create_reservation(client, headers, req, topology_id)
        except BookingMayBeRunning:
            raise
        except CommitError as exc:
            # Canvas save or wireability validate failed, or nothing was booked:
            # delete the empty topology so the user does not end up with a
            # dangling stub. A delete that fails comes after the root cause in
            # the answer and never in its place.
            raise await _rolled_back(client, headers, topology_id, req.topology_name, exc)
        except Exception as e:
            # Never the booking's own request, whose errors `_create_reservation` judges.
            logger.exception("ai_commit_unexpected_failure")
            failure = CommitError(502, f"Unexpected upstream failure ({type(e).__name__})")
            raise await _rolled_back(
                client, headers, topology_id, req.topology_name, failure
            ) from e

        # Reservations ended the create: no failure from here on is a reason to delete the
        # topology. Only `_booked_id` sends the delete, when it cannot read the answer.
        reservation_id = await _booked_id(client, headers, booked, topology_id, req)

        config_results: list[DeviceConfigResult] = []
        if req.apply_configs:
            # Config apply is optional and never blocks the commit. Per-device
            # failures (403, 404, etc.) are captured and returned as result entries
            # so the user sees partial success (e.g., 2 of 3 configured).
            config_results = await _apply_configs(client, headers, req, user_id, reservation_id)

    logger.info(
        "ai_proposal_committed",
        extra={
            "topology_id": topology_id,
            "reservation_id": reservation_id,
            "device_count": len(req.devices),
            "apply_configs": req.apply_configs,
            "config_failures": sum(1 for r in config_results if r.status == "failed"),
            "config_unknown": sum(1 for r in config_results if r.status == "unknown"),
        },
    )
    return CommitResponse(
        topology_id=topology_id,
        reservation_id=reservation_id,
        config_results=config_results,
    )
