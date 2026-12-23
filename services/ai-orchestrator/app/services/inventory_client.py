"""Fetches an inventory summary the AI can reason about.

Uses the caller's JWT to respect device visibility; non-admin users only get
templates whose DUTs they can actually reserve. This matches the reservation
create path so the AI cannot propose something the user is not allowed to use.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    is_uuid_text,
    read_json_body,
)

from app.config import settings
from app.schemas.generate import GenerateWindow
from app.services.availability_client import AVAILABILITY_CHUNK, free_device_ids

logger = logging.getLogger(__name__)

TEMPLATES_PAGE_SIZE = 500
DEVICES_PAGE_SIZE = 1

# With a window (issue #1948): at most this many of a template's listable devices
# are read and judged, in inventory order, per summary count or candidate draw. A
# known limit: a template with more devices is counted over its first 500 only.
WINDOW_SCAN_LIMIT = 500

# The statuses a device may have now to be offered for a window. A window the planner
# treats as starting now (`plans_as_start_now`: within reservations' start-now grace
# plus START_NOW_REVIEW_MARGIN_SECONDS) needs AVAILABLE, as RES-CREATE-11 demands of an
# exclusive device; a later one also takes RESERVED (held now, maybe free by then) and
# never OFFLINE or MAINTENANCE. A status outside these sets is never offered.
WINDOW_STATUSES = frozenset({"AVAILABLE", "RESERVED"})
START_NOW_STATUSES = frozenset({"AVAILABLE"})

# Issue #2018: the review time the planner allows between generating a proposal and
# committing it. Reservations judges start-now with its clock at the commit, so a
# window that starts just past the grace when the plan is made can be inside it when
# the user commits, and then a device RESERVED now is refused. The planner judges
# start-now as if the commit came this long after the plan: a commit within it is never
# refused for the status of a device that was offered while RESERVED; a later one can
# still be, and a device offered AVAILABLE can still be refused when another booking
# starts meanwhile. The commit relays reservations' 422 naming the devices.
START_NOW_REVIEW_MARGIN_SECONDS = 900

# Issue #2016 (AI-GEN-21): the most seconds one summary read, every request of it, may
# take. Each request has its own 15-second timeout, so many templates read slowly but
# within it would hold the request for hours before the model is called. Sized from
# the read's own cap: TEMPLATES_PAGE_SIZE (500) templates cost at most 1 + 500 x 4 =
# 2,001 requests with a window (one `GET /templates`, then per template one
# `GET /devices` of up to WINDOW_SCAN_LIMIT devices and up to 500 / AVAILABILITY_CHUNK,
# rounded up, = 3 `POST /availability`) and 1 + 500 = 501 without, so the largest
# inventory the read accepts still answers at about 60 milliseconds a request (2,001 x
# 60 ms is about 120 seconds).
SUMMARY_DEADLINE_SECONDS = 120.0


class InventoryUnavailableError(Exception):
    """Inventory could not answer: a transport error, a non-2xx status, a body
    that is not the expected JSON shape (issues #1035, #2032: what `read_json_body`
    refuses, and a field of the wrong type), or a summary read not
    finished within SUMMARY_DEADLINE_SECONDS (issue #2016, class TimeoutError).

    Carries only the failing operation, the exception class, and the HTTP
    status (None for a transport error), never the upstream error text, whose
    str() names the internal inventory URL (issue #1036). Callers map it to a
    503 with a pinned detail.
    """

    def __init__(self, operation: str, error_class: str, status_code: int | None = None) -> None:
        super().__init__(f"inventory {operation} failed: {error_class} (status {status_code})")
        self.operation = operation
        self.error_class = error_class
        self.status_code = status_code


def _unavailable(operation: str, exc: Exception) -> InventoryUnavailableError:
    status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    logger.warning(
        "inventory_unavailable",
        extra={
            "operation": operation,
            "error_class": type(exc).__name__,
            "status_code": status_code,
            "reason": exc.reason if isinstance(exc, UpstreamBodyUnusable) else None,
        },
    )
    return InventoryUnavailableError(operation, type(exc).__name__, status_code)


def _items(resp: httpx.Response) -> list[dict[str, Any]]:
    """The objects under `items` of an inventory list answer, each with a UUID `id`, or
    `UpstreamBodyUnusable` (issue #2032). A missing `items` is unusable, not an empty
    list: read as empty, it would tell the user no device can be had."""
    items = read_json_body(resp, expect=dict).get("items")
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and is_uuid_text(item.get("id")) for item in items
    ):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return items


def _template_items(resp: httpx.Response) -> list[dict[str, Any]]:
    """`_items` of `GET /templates`, each also with a string `name` and a `vendor` and
    `model` that are strings, null, or absent: they are what the prompt shows."""
    items = _items(resp)
    if not all(
        isinstance(item.get("name"), str)
        and isinstance(item.get("vendor"), str | None)
        and isinstance(item.get("model"), str | None)
        for item in items
    ):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return items


class InventorySummary:
    """Template name -> available count, plus name -> id and name -> (vendor, model) maps.

    `window` is the generation window the counts were taken over (issue #1948), or None
    for counts of the devices AVAILABLE now.
    """

    def __init__(
        self,
        template_counts: dict[str, int],
        template_ids: dict[str, str] | None = None,
        template_identity: dict[str, tuple[str, str]] | None = None,
        window: GenerateWindow | None = None,
    ):
        self.template_counts = template_counts
        self.template_ids = template_ids or {}
        self.template_identity = template_identity or {}
        self.window = window

    @property
    def template_names(self) -> set[str]:
        return set(self.template_counts.keys())

    def to_prompt_block(self) -> str:
        """Render as a compact bulleted list for the system prompt.

        With a window, one sentence before the list says what "available" means; every
        template line keeps its `- <name>: <n> available` shape, which the model and the
        test stacks' scripted mock both read.
        """
        if not self.template_counts:
            return "(no templates available)"
        lines: list[str] = []
        if self.window is not None:
            lines.append(window_sentence(self.window))
        for name, count in sorted(self.template_counts.items()):
            identity = self.template_identity.get(name)
            if identity and identity[0] != "unknown" and identity[1] != "unknown":
                vendor, model = identity
                lines.append(f"- {name} ({vendor} {model}): {count} available")
            else:
                lines.append(f"- {name}: {count} available")
        return "\n".join(lines)


def window_sentence(window: GenerateWindow) -> str:
    """The one sentence of the system prompt that says a windowed count's meaning."""
    return (
        "Available means free for the whole requested window, "
        f"{window.start_time.isoformat()} to {window.end_time.isoformat()} (UTC)."
    )


async def fetch_inventory_summary(user_bearer_token: str) -> InventorySummary:
    """Fetch device templates and AVAILABLE DUT counts using the caller's JWT.

    Makes one /templates call and then one small /devices call per template,
    which is acceptable for the typical <100 templates. A dedicated aggregate
    endpoint can replace this later if the count becomes a bottleneck.

    Raises InventoryUnavailableError when inventory cannot answer.
    """
    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    base = settings.inventory_service_url.rstrip("/")
    template_counts: dict[str, int] = {}
    template_ids: dict[str, str] = {}
    template_identity: dict[str, tuple[str, str]] = {}

    try:
        async with (
            asyncio.timeout(SUMMARY_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=15.0) as client,
        ):
            t_resp = await client.get(
                f"{base}/templates",
                params={"template_type": "device", "limit": TEMPLATES_PAGE_SIZE},
                headers=headers,
            )
            t_resp.raise_for_status()
            templates = _template_items(t_resp)

            for tpl in templates:
                tpl_id = tpl["id"]
                tpl_name = tpl["name"]
                d_resp = await client.get(
                    f"{base}/devices",
                    params={
                        "template_id": tpl_id,
                        "status": "AVAILABLE",
                        "dut_only": "true",
                        "limit": DEVICES_PAGE_SIZE,
                    },
                    headers=headers,
                )
                d_resp.raise_for_status()
                # Issue #1990: the count is used only when it is a JSON integer at or
                # above 0; anything else, an absent `total` included, is unusable.
                total = read_json_body(d_resp, expect=dict).get("total")
                if not is_page_total(total):
                    raise UpstreamBodyUnusable(WRONG_FIELD)
                template_counts[tpl_name] = total
                template_ids[tpl_name] = tpl_id
                template_identity[tpl_name] = (
                    tpl.get("vendor") or "unknown",
                    tpl.get("model") or "unknown",
                )
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        raise _unavailable("summary", exc) from exc

    return InventorySummary(template_counts, template_ids, template_identity)


async def fetch_available_devices(
    user_bearer_token: str, template_id: str, count: int
) -> list[dict[str, Any]]:
    """Fetch up to `count` AVAILABLE DUT devices for the given template.

    Uses the caller's JWT so visibility rules apply. The returned dicts are
    the raw `DeviceResponse` payloads from the inventory service, suitable
    for rendering directly as React Flow nodes on the frontend.

    Raises InventoryUnavailableError when inventory cannot answer.
    """
    if count <= 0:
        return []

    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    base = settings.inventory_service_url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{base}/devices",
                params={
                    "template_id": template_id,
                    "status": "AVAILABLE",
                    "dut_only": "true",
                    "limit": count,
                },
                headers=headers,
            )
            resp.raise_for_status()
            return _items(resp)
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        raise _unavailable("candidates", exc) from exc


def plans_as_start_now(window: GenerateWindow, now: datetime) -> bool:
    """Whether the planner treats `window` as starting now: its start is no more than
    RESERVATION_START_GRACE_SECONDS plus START_NOW_REVIEW_MARGIN_SECONDS after `now`
    (issue #2018). Reservations' own line (create's `is_future`, RES-CREATE-11) is the
    grace alone, judged at the commit; the margin moves the planner's line out by the
    review time it allows, so a commit made within that time after `now` finds every
    window the planner did not treat as starting now still more than the grace ahead."""
    limit = settings.reservation_start_grace_seconds + START_NOW_REVIEW_MARGIN_SECONDS
    return (window.start_time - now).total_seconds() <= limit


def offered_for_window(device: dict[str, Any], start_now: bool) -> bool:
    """Whether a listed device's status now lets it be offered for the window."""
    allowed = START_NOW_STATUSES if start_now else WINDOW_STATUSES
    return device.get("status") in allowed


async def _free_devices_of_template(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    template_id: str,
    window: GenerateWindow,
    start_now: bool,
    want: int | None,
) -> list[dict[str, Any]]:
    """The template's devices that may be offered for `window`, in inventory order.

    One `GET /devices` of up to WINDOW_SCAN_LIMIT `dut_only` devices with the caller's
    JWT, filtered by status (`offered_for_window`), then reservations' availability in
    chunks of AVAILABILITY_CHUNK; only devices answered free for the whole window are
    kept. With `want`, stops asking once that many are found and returns that many. A
    `status` that is neither a string nor null makes the list unusable (issue #2032).
    """
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.get(
        f"{base}/devices",
        params={"template_id": template_id, "dut_only": "true", "limit": WINDOW_SCAN_LIMIT},
        headers=headers,
    )
    resp.raise_for_status()
    listed = _items(resp)
    if not all(isinstance(d.get("status"), str | None) for d in listed):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    offered = [d for d in listed if offered_for_window(d, start_now)]
    free: list[dict[str, Any]] = []
    for start in range(0, len(offered), AVAILABILITY_CHUNK):
        chunk = offered[start : start + AVAILABILITY_CHUNK]
        free_ids = await free_device_ids(
            client, headers, [str(d["id"]) for d in chunk], window.start_time, window.end_time
        )
        free.extend(d for d in chunk if str(d["id"]) in free_ids)
        if want is not None and len(free) >= want:
            return free[:want]
    return free


async def fetch_inventory_summary_for_window(
    user_bearer_token: str, window: GenerateWindow, *, now: datetime | None = None
) -> InventorySummary:
    """The summary for a window (issue #1948, AI-GEN-18): one `/templates` call as in
    `fetch_inventory_summary`, then per template the number of its devices that may be
    offered for the window (`_free_devices_of_template`).

    Raises InventoryUnavailableError when inventory cannot answer and
    AvailabilityUnavailableError when reservations cannot; neither falls back to the
    devices' status now.
    """
    start_now = plans_as_start_now(window, now or datetime.now(timezone.utc))
    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    base = settings.inventory_service_url.rstrip("/")
    template_counts: dict[str, int] = {}
    template_ids: dict[str, str] = {}
    template_identity: dict[str, tuple[str, str]] = {}

    try:
        async with (
            asyncio.timeout(SUMMARY_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=15.0) as client,
        ):
            t_resp = await client.get(
                f"{base}/templates",
                params={"template_type": "device", "limit": TEMPLATES_PAGE_SIZE},
                headers=headers,
            )
            t_resp.raise_for_status()
            templates = _template_items(t_resp)

            for tpl in templates:
                tpl_id = tpl["id"]
                tpl_name = tpl["name"]
                free = await _free_devices_of_template(
                    client, headers, tpl_id, window, start_now, want=None
                )
                template_counts[tpl_name] = len(free)
                template_ids[tpl_name] = tpl_id
                template_identity[tpl_name] = (
                    tpl.get("vendor") or "unknown",
                    tpl.get("model") or "unknown",
                )
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        raise _unavailable("summary", exc) from exc

    return InventorySummary(template_counts, template_ids, template_identity, window=window)


async def fetch_free_devices(
    user_bearer_token: str,
    template_id: str,
    count: int,
    window: GenerateWindow,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Up to `count` of the template's devices that may be offered for `window`, in
    inventory order (issue #1948, AI-RESOLVE-16): the resolver's candidates, drawn the
    way the windowed summary counts.

    Raises InventoryUnavailableError or AvailabilityUnavailableError, as the summary.
    """
    if count <= 0:
        return []
    start_now = plans_as_start_now(window, now or datetime.now(timezone.utc))
    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            return await _free_devices_of_template(
                client, headers, template_id, window, start_now, want=count
            )
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        raise _unavailable("candidates", exc) from exc


# Issue #2149: inventory's cap on the ids of one `POST /devices/batch` (INV-BATCH-1).
DEVICE_BATCH_MAX_IDS = 500


NOT_A_DEVICE_ID = "a device id of a batch read is not a UUID"
TOO_MANY_DEVICE_IDS = f"at most {DEVICE_BATCH_MAX_IDS} device ids per batch read"


async def fetch_devices_batch(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    device_ids: list[Any],
    *,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> list[dict[str, Any]]:
    """THE one read of several devices by id in this service (issue #2149): inventory's
    `POST /devices/batch`, sent with the headers the caller gives, which carry the
    acting person's own bearer token, so inventory applies that person's visibility
    (INV-BATCH-3, INV-BATCH-4) and answers nothing they could not read one by one.

    Sends each id in its canonical form (`str(uuid.UUID(...))`: lower case, 36
    characters), so the body is never larger than DEVICE_BATCH_MAX_IDS canonical ids.
    Before any request it raises ValueError, with fixed text and never the id, for an
    id that is not a UUID (NOT_A_DEVICE_ID) and for more than DEVICE_BATCH_MAX_IDS ids
    (TOO_MANY_DEVICE_IDS; inventory refuses more with a 422); it sends no request for
    none. `timeout` is the request's own, the client's default when not given. Returns
    the answer's `items` that are objects; raises `httpx.HTTPError` for a transport
    failure or a non-2xx answer, and `UpstreamBodyUnusable` for a body that is not an
    object holding a list under `items` (never the body's text). The caller decides
    what a failure means.
    """
    if not device_ids:
        return []
    if len(device_ids) > DEVICE_BATCH_MAX_IDS:
        raise ValueError(TOO_MANY_DEVICE_IDS)
    try:
        canonical = [str(uuid.UUID(str(device_id))) for device_id in device_ids]
    except ValueError:
        raise ValueError(NOT_A_DEVICE_ID) from None
    base = settings.inventory_service_url.rstrip("/")
    resp = await client.post(
        f"{base}/devices/batch",
        json={"device_ids": canonical},
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    body = read_json_body(resp, expect=dict)
    items = body.get("items")
    if not isinstance(items, list):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return [item for item in items if isinstance(item, dict)]
