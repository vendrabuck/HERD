"""Signal gathering for lab purpose classification (issue #646 phase 2,
ADR 0013 points 8 to 11).

Two independent gatherers, one per pass:

- `gather_preview_signals`: the creation-pass preview endpoint's signals
  (purpose text, the topology's device names/templates and wiring shape via
  cabling + inventory using the caller's forwarded JWT, dynamic template
  names via inventory).
- `gather_internal_signals`: the end-of-reservation pass's signals (the
  same device/template/wiring/dynamic-template signals fetched through
  inventory's and cabling's internal-token endpoints, since this pass has
  no forwarded user JWT, plus duration and terminal status, config-apply
  job names and counts, the fork version count, and, when
  `settings.ai_purpose_include_transcripts` is true, this service's own
  reservation-assistant transcripts).

Every external fetch is independently wrapped: a failure (a non-2xx
response, a transport error, or a malformed body) is logged as a warning
and simply drops that signal from both the rendered prompt block and the
returned `signals_used` list. Per the fixed contract, a signal-fetch
failure must never fail the classification request.

The generation prompt for AI-built topologies is deliberately NOT a signal
here: nothing in this service or in cabling's Topology model persists the
prompt once a topology is committed (`app/services/committer.py` builds
canvas_data on the fly and never writes the prompt anywhere durable), so
there is nothing to fetch. See docs/AI_PURPOSE_CLASSIFICATION.md.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any, TypeVar

import httpx
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    read_json_body,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.schemas.purpose import DynamicRequestItem
from app.services.inventory_client import fetch_devices_batch

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 15.0
TRANSCRIPT_CHAR_BUDGET = 12_000
# Row bound on the transcript read (issue #712): the newest rows across the
# reservation's conversations are fetched, then the character budget above
# trims from the front. A conversation is capped at 40 turns, so 200 rows
# spans more than one full conversation; the bound exists so the read is
# never proportional to the table.
TRANSCRIPT_ROW_CAP = 200
# The most seconds the transcript read may take, a wait for a pooled connection included: the
# caller waits for the whole answer no longer than SQLAlchemy does for that connection.
TRANSCRIPT_TIMEOUT_S = 5.0
APPLY_JOB_NAME_DISPLAY_CAP = 20
# Per-item fetches (one inventory call per device or template) run
# concurrently under this bound (issue #709): the internal pass at the
# 200-device schema cap was 401 strictly sequential calls, each with its own
# 15 s ceiling inside the caller's 30 s budget. Eight keeps a burst well
# inside inventory's pool while collapsing the wall-clock to a few
# round-trips.
FANOUT_CONCURRENCY = 8

# The exceptions a single signal fetch may raise and be dropped for (a
# non-2xx response, a transport error, or a malformed body, which includes the
# shared helper's fixed-text `UpstreamBodyUnusable`). Anything else is a
# programming error and still propagates, exactly as it did when the fetches ran
# in a sequential loop.
_TOLERATED_FETCH_ERRORS = (httpx.HTTPError, ValueError, UpstreamBodyUnusable)

_T = TypeVar("_T")
_R = TypeVar("_R")

# Canonical signal names surfaced on PurposeClassification.signals_used.
SIGNAL_PURPOSE_TEXT = "purpose_text"
SIGNAL_TOPOLOGY = "topology"
SIGNAL_DYNAMIC_TEMPLATES = "dynamic_templates"
SIGNAL_CONFIG_APPLY_JOBS = "config_apply_jobs"
SIGNAL_FORK = "fork"
SIGNAL_DURATION_STATUS = "duration_status"
SIGNAL_TRANSCRIPTS = "transcripts"


# The word a device line uses for a device with no name, and a config-apply job line
# for a device whose read gave none (issue #2149): never its id.
UNNAMED_DEVICE = "unknown"


def _device_name(device: dict[str, Any] | None) -> str:
    """The name the prompt calls a device by: its `name`, or UNNAMED_DEVICE when the
    read gave no device or no name (a name that is not a string, or is empty or only
    whitespace, as find_path's hop names judge it). Never the device's id (issue
    #2149)."""
    name = (device or {}).get("name")
    return name if isinstance(name, str) and name.strip() else UNNAMED_DEVICE


def _text(value: object) -> str:
    """`value` when it is a string, else the empty string: a field of a peer's record
    that is not text never reaches the prompt (issue #2032)."""
    return value if isinstance(value, str) else ""


def _device_line(device: dict[str, Any]) -> str:
    name = _device_name(device)
    template = _text(device.get("template_name")) or "unknown"
    vendor = _text(device.get("template_vendor"))
    model = _text(device.get("template_model"))
    identity = f" ({vendor} {model})".rstrip() if vendor or model else ""
    return f"  - {name}: template={template}{identity}"


def _objects(value: object) -> list[dict[str, Any]]:
    """`value` as a list of objects, null or absent being none; `UpstreamBodyUnusable`
    for anything else (issue #2032)."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return value


def _object(value: object) -> dict[str, Any]:
    """`value` as an object, null or absent being an empty one; `UpstreamBodyUnusable`
    for anything else."""
    if not isinstance(value, dict | None):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return value or {}


def _layer(value: object) -> str:
    """A wire's layer, null, absent, or empty being `unknown`; `UpstreamBodyUnusable` for
    anything but a string."""
    if not isinstance(value, str | None):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return value or "unknown"


def _layer_counts_block(layers: list[str]) -> str:
    if not layers:
        return "0 connections"
    counts: dict[str, int] = {}
    for layer in layers:
        counts[layer] = counts.get(layer, 0) + 1
    parts = ", ".join(f"{layer}: {n}" for layer, n in sorted(counts.items()))
    return f"{len(layers)} connections ({parts})"


def _device_ids_from_canvas(canvas_data: dict[str, Any] | None) -> list[str]:
    if not canvas_data:
        return []
    ids: list[str] = []
    for node in _objects(canvas_data.get("nodes")):
        device = _object(_object(node.get("data")).get("device"))
        device_id = device.get("id")
        if device_id:
            ids.append(str(device_id))
    return ids


def _layers_from_canvas(canvas_data: dict[str, Any] | None) -> list[str]:
    if not canvas_data:
        return []
    return [
        _layer(_object(edge.get("data")).get("layer"))
        for edge in _objects(canvas_data.get("edges"))
    ]


async def _bounded_map(
    fn: Callable[[_T], Awaitable[_R]], items: Iterable[_T]
) -> list[_R | BaseException]:
    """Apply `fn` to every item concurrently, at most FANOUT_CONCURRENCY at a
    time, returning results in input order. A raised exception becomes the
    exception object in its slot (`return_exceptions=True`) so a caller can
    keep the per-item drop-on-failure contract; `asyncio.gather` preserves
    order, so rendering is unchanged from the sequential loops it replaces.
    """
    semaphore = asyncio.Semaphore(FANOUT_CONCURRENCY)

    async def _one(item: _T) -> _R:
        async with semaphore:
            return await fn(item)

    return await asyncio.gather(*(_one(item) for item in items), return_exceptions=True)


def _failure_reason(exc: Exception) -> str:
    """What a log line says of a dropped signal (issue #2032): the shared reader's fixed
    reason, `status <code>` for a non-2xx, else the class name. Never the exception's
    text, which for a non-2xx names the internal URL and the record's id."""
    if isinstance(exc, UpstreamBodyUnusable):
        return exc.reason
    if isinstance(exc, httpx.HTTPStatusError):
        return f"status {exc.response.status_code}"
    return type(exc).__name__


def _dropped(result: object, event: str) -> bool:
    """True when `result` is a tolerated fetch failure (logged and dropped).
    Any other exception is re-raised: it is not a signal-fetch failure but a
    defect, and the sequential loops never swallowed those either."""
    if isinstance(result, _TOLERATED_FETCH_ERRORS):
        logger.warning("%s: %s", event, _failure_reason(result))
        return True
    if isinstance(result, BaseException):
        raise result
    return False


class _SignalBuilder:
    """Accumulates rendered blocks and the signal names that produced them."""

    def __init__(self) -> None:
        self.blocks: list[str] = []
        self.used: list[str] = []

    def add(self, name: str, block: str | None) -> None:
        if block is None:
            return
        self.used.append(name)
        self.blocks.append(block)

    def render(self) -> str:
        return "\n\n".join(self.blocks)


# --- Preview pass (creation, forwarded user JWT) ---


async def _fetch_topology_preview(
    client: httpx.AsyncClient, token: str, topology_id: uuid.UUID
) -> dict[str, Any]:
    base = settings.cabling_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/topologies/{topology_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    resp.raise_for_status()
    return read_json_body(resp, expect=dict)


async def _fetch_template_preview(
    client: httpx.AsyncClient, token: str, template_id: uuid.UUID
) -> dict[str, Any]:
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/templates/{template_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    resp.raise_for_status()
    return read_json_body(resp, expect=dict)


async def _gather_topology_block_preview(
    client: httpx.AsyncClient,
    token: str,
    *,
    topology_id: uuid.UUID | None,
    device_ids: list[uuid.UUID] | None,
) -> str | None:
    canvas_device_ids: list[str] = []
    layers: list[str] | None = None
    if topology_id is not None:
        try:
            topology = await _fetch_topology_preview(client, token, topology_id)
            canvas_data = topology.get("canvas_data")
            if canvas_data is not None:
                canvas_data = _object(canvas_data)
                # Both are read before either is kept: a canvas is used whole or not at all.
                canvas_device_ids, layers = (
                    _device_ids_from_canvas(canvas_data),
                    _layers_from_canvas(canvas_data),
                )
        except _TOLERATED_FETCH_ERRORS as exc:
            logger.warning("purpose_signal_topology_fetch_failed: %s", _failure_reason(exc))

    all_device_ids = list(dict.fromkeys(canvas_device_ids + [str(d) for d in (device_ids or [])]))
    if not all_device_ids:
        return None

    try:
        devices = await fetch_devices_batch(
            client, {"Authorization": f"Bearer {token}"}, all_device_ids
        )
    except _TOLERATED_FETCH_ERRORS as exc:
        logger.warning("purpose_signal_devices_fetch_failed: %s", _failure_reason(exc))
        return None

    if not devices:
        return None

    lines = ["<topology>", "  devices:"]
    lines.extend(_device_line(d) for d in devices)
    if layers is not None:
        lines.append(f"  wiring: {_layer_counts_block(layers)}")
    lines.append("</topology>")
    return "\n".join(lines)


async def _gather_dynamic_templates_block(
    fetch_template: Any,
    dynamic_requests: list[DynamicRequestItem] | None,
) -> str | None:
    if not dynamic_requests:
        return None
    # Dedupe by template id before fetching (issue #709): one fetch per
    # distinct template, in first-seen order. Counts for a repeated template
    # are summed, matching reservations' own semantic that N entries of one
    # template request N instances of it (its ReservationCreate has no
    # per-entry count), so the rendered "x<count>" stays truthful.
    counts: dict[uuid.UUID, int] = {}
    for item in dynamic_requests:
        counts[item.template_id] = counts.get(item.template_id, 0) + item.count
    template_ids = list(counts)

    results = await _bounded_map(fetch_template, template_ids)

    lines = ["<dynamic_templates>"]
    any_resolved = False
    for template_id, template in zip(template_ids, results, strict=True):
        if _dropped(template, "purpose_signal_dynamic_template_fetch_failed"):
            continue
        if not template:
            continue
        # Issue #2149: a template with no name is "unknown", never its id.
        name = _device_name(template)
        lines.append(f"  - {name} x{counts[template_id]}")
        any_resolved = True
    if not any_resolved:
        return None
    lines.append("</dynamic_templates>")
    return "\n".join(lines)


async def gather_preview_signals(
    *,
    token: str,
    purpose: str | None,
    topology_id: uuid.UUID | None,
    device_ids: list[uuid.UUID] | None,
    dynamic_requests: list[DynamicRequestItem] | None,
) -> tuple[str, list[str]]:
    """Assemble the creation-pass prompt block and its signals_used list."""
    builder = _SignalBuilder()
    if purpose:
        builder.add(SIGNAL_PURPOSE_TEXT, f"<purpose_text>{purpose}</purpose_text>")

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        topology_block = await _gather_topology_block_preview(
            client, token, topology_id=topology_id, device_ids=device_ids
        )
        builder.add(SIGNAL_TOPOLOGY, topology_block)

        async def _fetch_template(template_id: uuid.UUID) -> dict[str, Any] | None:
            return await _fetch_template_preview(client, token, template_id)

        dynamic_block = await _gather_dynamic_templates_block(_fetch_template, dynamic_requests)
        builder.add(SIGNAL_DYNAMIC_TEMPLATES, dynamic_block)

    return builder.render(), builder.used


# --- Internal pass (end of reservation, X-Internal-Token) ---


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": settings.internal_api_token}


async def _fetch_device_internal(
    client: httpx.AsyncClient, device_id: uuid.UUID
) -> dict[str, Any] | None:
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/devices/{device_id}/internal",
        headers=_internal_headers(),
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return read_json_body(resp, expect=dict)


async def _fetch_template_internal(
    client: httpx.AsyncClient, template_id: uuid.UUID
) -> dict[str, Any] | None:
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/templates/{template_id}/internal",
        headers=_internal_headers(),
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return read_json_body(resp, expect=dict)


async def _fetch_apply_jobs_summary_internal(
    client: httpx.AsyncClient, device_id: uuid.UUID
) -> dict[str, Any] | None:
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/devices/{device_id}/apply-jobs/internal",
        headers=_internal_headers(),
    )
    resp.raise_for_status()
    # Issue #1990: the job count reaches the prompt only when it is a JSON integer
    # at or above 0, and the names only as an array of strings (absent or null is
    # none); any other body leaves the device's line out (AI-PURPOSE-7).
    summary = read_json_body(resp, expect=dict)
    names = summary.get("names")
    if not is_page_total(summary.get("count")) or not (
        names is None or (isinstance(names, list) and all(isinstance(n, str) for n in names))
    ):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return summary


async def _fetch_fork_internal(
    client: httpx.AsyncClient, reservation_id: uuid.UUID
) -> dict[str, Any] | None:
    base = settings.cabling_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/internal/forks/{reservation_id}",
        headers=_internal_headers(),
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return read_json_body(resp, expect=dict)


async def _read_devices_internal(
    client: httpx.AsyncClient, device_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """The reservation's devices, read once for the end pass, keyed by id in the order
    asked; a device whose read failed or answered 404 is left out. The topology block
    and the config-apply job lines both read them (issue #2149), so naming a job's
    device costs no further inventory call."""

    async def _fetch(device_id: uuid.UUID) -> dict[str, Any] | None:
        return await _fetch_device_internal(client, device_id)

    results = await _bounded_map(_fetch, device_ids)
    devices: dict[uuid.UUID, dict[str, Any]] = {}
    for device_id, device in zip(device_ids, results, strict=True):
        if _dropped(device, "purpose_signal_device_fetch_failed"):
            continue
        if device:
            devices[device_id] = device
    return devices


def _topology_block_internal(devices: dict[uuid.UUID, dict[str, Any]]) -> str | None:
    if not devices:
        return None
    lines = ["<topology>", "  devices:"]
    lines.extend(_device_line(d) for d in devices.values())
    lines.append("</topology>")
    return "\n".join(lines)


async def _gather_dynamic_templates_block_internal(
    client: httpx.AsyncClient, dynamic_requests: list[DynamicRequestItem] | None
) -> str | None:
    async def _fetch(template_id: uuid.UUID) -> dict[str, Any] | None:
        return await _fetch_template_internal(client, template_id)

    return await _gather_dynamic_templates_block(_fetch, dynamic_requests)


async def _gather_config_apply_jobs_block(
    client: httpx.AsyncClient,
    device_ids: list[uuid.UUID],
    devices: dict[uuid.UUID, dict[str, Any]],
) -> str | None:
    """One line per device with jobs, naming the device as the topology block does
    (`devices` is that block's read; issue #2149), never by its id."""

    async def _fetch(device_id: uuid.UUID) -> dict[str, Any] | None:
        return await _fetch_apply_jobs_summary_internal(client, device_id)

    results = await _bounded_map(_fetch, device_ids)
    lines = ["<config_apply_jobs>"]
    any_job = False
    for device_id, summary in zip(device_ids, results, strict=True):
        if _dropped(summary, "purpose_signal_apply_jobs_fetch_failed"):
            continue
        if not summary or not summary.get("count"):
            continue
        any_job = True
        names = summary.get("names") or []
        names_display = ", ".join(names[:APPLY_JOB_NAME_DISPLAY_CAP]) or "(unnamed)"
        name = _device_name(devices.get(device_id))
        lines.append(f"  - {name}: {summary['count']} jobs; names: {names_display}")
    if not any_job:
        return None
    lines.append("</config_apply_jobs>")
    return "\n".join(lines)


async def _gather_fork_block(client: httpx.AsyncClient, reservation_id: uuid.UUID) -> str | None:
    try:
        fork = await _fetch_fork_internal(client, reservation_id)
        if fork is None:
            return None
        layers = [_layer(c.get("layer")) for c in _objects(fork.get("connections"))]
        versions = _objects(fork.get("versions"))
    except _TOLERATED_FETCH_ERRORS as exc:
        logger.warning("purpose_signal_fork_fetch_failed: %s", _failure_reason(exc))
        return None
    return (
        "<fork>\n"
        f"  wiring: {_layer_counts_block(layers)}\n"
        f"  version_count: {len(versions)}\n"
        "</fork>"
    )


def _duration_status_block(*, start_time: datetime, end_time: datetime, status: str) -> str:
    duration_hours = max(0.0, (end_time - start_time).total_seconds() / 3600.0)
    return (
        "<duration_status>\n"
        f"  status: {status}\n"
        f"  duration_hours: {duration_hours:.2f}\n"
        "</duration_status>"
    )


async def _gather_transcripts_block(db: AsyncSession, reservation_id: uuid.UUID) -> str | None:
    """Reservation-assistant transcripts for this reservation, oldest first,
    truncated to TRANSCRIPT_CHAR_BUDGET keeping the most recent turns.

    Only USER and ASSISTANT text is included; TOOL-role echo messages and
    ToolUseBlock/ToolResultBlock content are skipped, since a tool call's
    raw arguments/results are not the human-authored signal this feature
    wants and may carry device data better summarized elsewhere.
    """
    # Two-step bounded read (issue #712). Step 1 resolves the reservation's
    # conversation ids through ix_assistant_conversations_reservation_created;
    # step 2 pulls only the newest TRANSCRIPT_ROW_CAP rows for those ids,
    # ordered newest-first by (conversation created_at, position) and reversed
    # in Python back to chronological order. `position` resets per
    # conversation, so a bare ORDER BY position DESC LIMIT would interleave
    # conversations wrongly; the conversation ordering must lead. The id
    # tiebreaks make equal created_at values deterministic in both steps.
    conv_stmt = (
        select(AssistantConversation.id)
        .where(AssistantConversation.reservation_id == reservation_id)
        .order_by(AssistantConversation.created_at, AssistantConversation.id)
    )
    conversation_ids = list((await db.execute(conv_stmt)).scalars().all())
    if not conversation_ids:
        return None

    msg_stmt = (
        select(AssistantMessage.role, AssistantMessage.content_blocks, AssistantMessage.position)
        .join(AssistantConversation, AssistantMessage.conversation_id == AssistantConversation.id)
        .where(AssistantMessage.conversation_id.in_(conversation_ids))
        .order_by(
            AssistantConversation.created_at.desc(),
            AssistantConversation.id.desc(),
            AssistantMessage.position.desc(),
        )
        .limit(TRANSCRIPT_ROW_CAP)
    )
    rows = list(reversed((await db.execute(msg_stmt)).all()))

    lines: list[str] = []
    for row in rows:
        if row.role not in (MessageRole.USER, MessageRole.ASSISTANT):
            continue
        text_parts = [
            block.get("text", "")
            for block in (row.content_blocks or [])
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
        ]
        text = " ".join(text_parts).strip()
        if not text:
            continue
        role_label = "user" if row.role == MessageRole.USER else "assistant"
        lines.append(f"[{role_label}] {text}")

    if not lines:
        return None

    # Keep the most recent turns within budget, dropping from the front.
    kept: list[str] = []
    total = 0
    for line in reversed(lines):
        total += len(line) + 1
        if total > TRANSCRIPT_CHAR_BUDGET and kept:
            break
        kept.append(line)
    kept.reverse()

    return "<assistant_transcripts>\n" + "\n".join(kept) + "\n</assistant_transcripts>"


async def gather_internal_signals(
    db: AsyncSession,
    *,
    reservation_id: uuid.UUID,
    purpose: str | None,
    device_ids: list[uuid.UUID],
    dynamic_requests: list[DynamicRequestItem] | None,
    start_time: datetime,
    end_time: datetime,
    status: str,
) -> tuple[str, list[str]]:
    """Assemble the end-of-reservation prompt block and its signals_used list."""
    builder = _SignalBuilder()
    if purpose:
        builder.add(SIGNAL_PURPOSE_TEXT, f"<purpose_text>{purpose}</purpose_text>")

    await end_read_transaction(db)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        devices = await _read_devices_internal(client, device_ids)
        builder.add(SIGNAL_TOPOLOGY, _topology_block_internal(devices))
        builder.add(
            SIGNAL_DYNAMIC_TEMPLATES,
            await _gather_dynamic_templates_block_internal(client, dynamic_requests),
        )
        builder.add(
            SIGNAL_CONFIG_APPLY_JOBS,
            await _gather_config_apply_jobs_block(client, device_ids, devices),
        )
        builder.add(SIGNAL_FORK, await _gather_fork_block(client, reservation_id))

    builder.add(
        SIGNAL_DURATION_STATUS,
        _duration_status_block(start_time=start_time, end_time=end_time, status=status),
    )

    if settings.ai_purpose_include_transcripts:
        try:
            async with asyncio.timeout(TRANSCRIPT_TIMEOUT_S):
                transcripts_block = await _gather_transcripts_block(db, reservation_id)
                await end_read_transaction(db)
        except Exception as exc:
            logger.warning("purpose_signal_transcripts_fetch_failed: %s", _failure_reason(exc))
            transcripts_block = None
            # A lost connection leaves a transaction that cannot be committed.
            await db.rollback()
        builder.add(SIGNAL_TRANSCRIPTS, transcripts_block)

    return builder.render(), builder.used
