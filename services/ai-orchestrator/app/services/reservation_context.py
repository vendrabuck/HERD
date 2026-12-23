"""Gather a thin seed view of a reservation for the AI assistant.

Calls the reservations, inventory, and cabling services with the caller's JWT so RBAC
and device visibility apply normally. Returns a typed seed plus a pure render
function so tests can assert structure and snapshot the rendered prompt.

The seed is the opening user message for the iter-2 agentic loop: reservation
metadata, the topology's name included, plus a flat list of devices with (id, name, template_name,
template_vendor, template_model, status).
Per-device detail, current configs, ports, execution-run history, and
pathfind answers are pulled by the model on demand via the ToolDispatcher.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings
from app.services.cabling_client import fetch_topology_name

logger = logging.getLogger(__name__)


DEVICE_FETCH_CONCURRENCY = 8
GATHER_DEADLINE_SECONDS = 30.0
HTTP_TIMEOUT_SECONDS = 15.0
# The topology's name is read beside the devices and only decorates the seed (issue
# #2178), so it has its own short bound and fails open: a slow cabling costs the name.
TOPOLOGY_NAME_TIMEOUT_SECONDS = 5.0
UNNAMED_TOPOLOGY_DESCRIPTION = "a topology HERD could not name"
# The seed's status of a device inventory no longer answers the caller (issue #2150).
# Inventory never tells a deleted device from a hidden one, so neither does this.
GONE_DEVICE_STATUS = "deleted, or no longer visible to the user"

_SEED_RESERVATION_FIELDS = (
    "id",
    "status",
    "start_time",
    "end_time",
    "topology_id",
    "topology_type",
    "purpose",
    "owner_name",
)
# What render_seed_block writes: the fields above, with the topology's name, or the words
# for a topology that has none, right after its id. Both are the seed's own keys, never
# taken from the reservation's answer.
_SEED_RENDERED_FIELDS = tuple(
    rendered
    for name in _SEED_RESERVATION_FIELDS
    for rendered in (
        (name, "topology_name", "topology_description") if name == "topology_id" else (name,)
    )
)
_SEED_DEVICE_FIELDS = (
    "id",
    "name",
    "template_name",
    "template_vendor",
    "template_model",
    "status",
)


class ContextError(Exception):
    """Base for context-gathering errors mapped to HTTP responses by the route."""


class ContextDeadlineExceededError(ContextError):
    pass


class ReservationNotFoundError(ContextError):
    pass


class ContextUpstreamUnavailableError(ContextError):
    """Reservations or inventory could not answer the seed read: a transport
    error, a non-2xx other than 404, or a body it cannot use (issues #1035, #2249).
    Carries only the service, the exception class, and the status, never the
    upstream error text (issue #1036)."""

    def __init__(self, service: str, error_class: str, status_code: int | None = None) -> None:
        super().__init__(f"{service} seed read failed: {error_class} (status {status_code})")
        self.service = service
        self.error_class = error_class
        self.status_code = status_code


async def _get_record(
    client: httpx.AsyncClient,
    service: str,
    url: str,
    token: str,
    usable: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """GET `url` and return the record it answers, or None on a 404 and on nothing else.
    A body that is not an object `usable` accepts, `null` and an empty object among them,
    is an answer that cannot be used, never "not found". Every failure but the 404 raises
    ContextUpstreamUnavailableError."""
    status_code: int | None = None
    try:
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        status_code = resp.status_code
        if status_code == 404:
            return None
        resp.raise_for_status()
        record = read_json_body(resp, expect=dict)
        if not usable(record):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        return record
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        logger.warning(
            "assistant_seed_upstream_unavailable",
            extra={
                "service": service,
                "error_class": type(exc).__name__,
                "status_code": status_code,
                "reason": exc.reason if isinstance(exc, UpstreamBodyUnusable) else None,
            },
        )
        raise ContextUpstreamUnavailableError(service, type(exc).__name__, status_code) from exc


@dataclass
class ReservationSeed:
    """Thin opening context: reservation metadata + flat device list.

    Per-device detail, current configs, ports, executions, and pathfind
    answers are pulled by the model on demand via the ToolDispatcher.
    """

    reservation: dict[str, Any]
    devices: list[dict[str, Any]] = field(default_factory=list)


def _whitelist(raw: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    return {k: raw[k] for k in allowed if k in raw}


async def _fetch_reservation(
    client: httpx.AsyncClient, token: str, reservation_id: uuid.UUID
) -> dict[str, Any]:
    base = settings.reservations_service_url.rstrip("/")

    def usable(record: dict[str, Any]) -> bool:
        device_ids = record.get("device_ids")
        return (
            record.get("id") == str(reservation_id)
            and isinstance(device_ids, list)
            and all(is_uuid_text(device_id) for device_id in device_ids)
        )

    body = await _get_record(client, "reservations", f"{base}/{reservation_id}", token, usable)
    if body is None:
        raise ReservationNotFoundError(str(reservation_id))
    return body


async def _fetch_device(
    client: httpx.AsyncClient,
    token: str,
    device_id: str,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any] | None:
    base = settings.inventory_service_url.rstrip("/")
    async with semaphore:
        return await _get_record(
            client,
            "inventory",
            f"{base}/devices/{device_id}",
            token,
            lambda record: record.get("id") == device_id,
        )


async def _name_topology(client: httpx.AsyncClient, token: str, topology_id: Any) -> dict[str, str]:
    """The seed's entry for the topology's name: `topology_name`, or
    `topology_description` when the read does not name it, fails, or is not answered in
    TOPOLOGY_NAME_TIMEOUT_SECONDS. Empty, with no read, for a reservation without a
    topology. Never raises for a failed read; it is logged by class and status."""
    if topology_id is None:
        return {}
    name: str | None = None
    try:
        async with asyncio.timeout(TOPOLOGY_NAME_TIMEOUT_SECONDS):
            name = await fetch_topology_name(
                client,
                {"Authorization": f"Bearer {token}"},
                uuid.UUID(str(topology_id)),
                timeout=TOPOLOGY_NAME_TIMEOUT_SECONDS,
            )
    except (httpx.HTTPError, UpstreamBodyUnusable, ValueError, TimeoutError) as exc:
        logger.warning(
            "assistant_seed_topology_name_unavailable",
            extra={
                "error_class": type(exc).__name__,
                "status_code": (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                ),
                "reason": exc.reason if isinstance(exc, UpstreamBodyUnusable) else None,
            },
        )
    if name is None:
        return {"topology_description": UNNAMED_TOPOLOGY_DESCRIPTION}
    return {"topology_name": name}


async def gather_reservation_seed(token: str, reservation_id: uuid.UUID) -> ReservationSeed:
    """Fetch the thin seed bundle for the agentic assistant loop.

    Raises ReservationNotFoundError if the caller cannot read the reservation.
    Raises ContextDeadlineExceededError if the gather exceeds GATHER_DEADLINE_SECONDS.
    Raises ContextUpstreamUnavailableError if reservations or inventory cannot
    answer (transport error, non-2xx other than 404, or a body that cannot be used).
    The topology is read for its name only, beside the devices, and that read never
    fails the gather (`_name_topology`); the model retrieves topology details through
    the find_path tool.
    """
    try:
        async with asyncio.timeout(GATHER_DEADLINE_SECONDS):
            return await _gather_seed_inner(token, reservation_id)
    except asyncio.TimeoutError as exc:
        raise ContextDeadlineExceededError(
            f"reservation seed gather exceeded {GATHER_DEADLINE_SECONDS}s"
        ) from exc


async def _gather_seed_inner(token: str, reservation_id: uuid.UUID) -> ReservationSeed:
    semaphore = asyncio.Semaphore(DEVICE_FETCH_CONCURRENCY)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        reservation_raw = await _fetch_reservation(client, token, reservation_id)
        reservation = _whitelist(reservation_raw, _SEED_RESERVATION_FIELDS)

        device_ids = reservation_raw["device_ids"]
        device_tasks = [_fetch_device(client, token, str(did), semaphore) for did in device_ids]
        # return_exceptions=True so one failed device read waits for its
        # siblings instead of leaving them running against a closed client;
        # the first failure is then raised.
        topology_task = _name_topology(client, token, reservation.get("topology_id"))
        results = await asyncio.gather(topology_task, *device_tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        topology_entry, *device_raws = results
        reservation.update(topology_entry)
        kept_names = reservation_raw.get("device_names")
        kept_names = kept_names if isinstance(kept_names, dict) else {}
        devices = []
        for did, device in zip(device_ids, device_raws):
            if device is not None:
                devices.append(_whitelist(device, _SEED_DEVICE_FIELDS))
            elif name := kept_names.get(str(did)):
                # An ended reservation keeps its devices' names for its owner, the one
                # caller this read answers (RES-VIEW-10).
                devices.append({"id": did, "name": name, "status": GONE_DEVICE_STATUS})

    return ReservationSeed(reservation=reservation, devices=devices)


def _seed_line_text(name: str) -> str:
    """A topology's name as one line of the seed that cannot close its block. Any
    signed-in user can name a topology, not only the reservation's owner, so a line break
    in it must not start a line of its own and a tag in it must not read as the seed's:
    runs of whitespace become one space, and angle brackets their HTML entities. The base
    system prompt tells the model to write the plain characters when it uses the name."""
    return " ".join(name.split()).replace("<", "&lt;").replace(">", "&gt;")


def render_seed_block(seed: ReservationSeed) -> str:
    """Render the seed as XML-delimited blocks for the opening user message.

    No size ceiling: the seed is bounded by the device count times a small
    constant (~40 chars per device), so even hundreds of devices fit well
    inside the model's context window.
    """
    parts: list[str] = []

    parts.append("<reservation>")
    for key in _SEED_RENDERED_FIELDS:
        if key in seed.reservation:
            value = seed.reservation[key]
            parts.append(f"  {key}: {_seed_line_text(value) if key == 'topology_name' else value}")
    parts.append("</reservation>")

    parts.append("<devices>")
    if not seed.devices:
        parts.append("  (no devices)")
    for dev in seed.devices:
        fields_str = ", ".join(f"{k}={dev[k]}" for k in _SEED_DEVICE_FIELDS if k in dev)
        parts.append(f"  - {fields_str}")
    parts.append("</devices>")

    return "\n".join(parts)
