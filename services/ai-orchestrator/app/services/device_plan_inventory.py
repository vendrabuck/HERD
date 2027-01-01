"""Every request the plans of devices send (ADR 0020, ADM-1, issue #2592).

Each goes to inventory with the bearer token of the person whose request is being served,
so inventory judges their role again; no other credential is read or sent here. The import
is the one route that can write, and `send_import` its one caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime
from typing import Any

import httpx
from herd_common.upstream_body import (
    LIST_UNENDED,
    WRONG_FIELD,
    UpstreamBodyUnusable,
    list_walk_pages,
    read_json_body,
)

from app.config import settings
from app.services.device_plan import PlanRefused
from app.services.device_plan_results import FoundDevice, HeldUp, found_device, refusal_reason

logger = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 15.0
# The most one import request, dry run or not, may take from first byte to last: its rows, at
# most 500, are written one by one, and a row may wait for another request that holds its name.
IMPORT_TIMEOUT_SECONDS = 120.0
DEVICES_PAGE_SIZE = 500


def _url(path: str) -> str:
    return settings.inventory_service_url.rstrip("/") + path


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _log_failure(operation: str, exc: Exception) -> None:
    logger.warning(
        "device_plan_inventory_call_failed",
        extra={"operation": operation, "error_class": type(exc).__name__},
    )


def _template_unreachable() -> PlanRefused:
    return PlanRefused(
        503,
        "inventory_unreachable",
        "The template could not be read from the inventory. Nothing was created. Try again.",
    )


async def read_template(token: str, template_id: uuid.UUID) -> dict[str, Any] | None:
    """The template as inventory answers it to the person, or None when there is none.
    PlanRefused when it cannot be read: with inventory's own 401 or 403, since the page
    signs in again on the first, else 503."""
    try:
        async with httpx.AsyncClient(timeout=READ_TIMEOUT_SECONDS) as client:
            resp = await client.get(_url(f"/templates/{template_id}"), headers=_headers(token))
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise PlanRefused(
                resp.status_code,
                "inventory_refused",
                f"The inventory refused to show the template: {refusal_reason(resp)}",
            )
        resp.raise_for_status()
        template = read_json_body(resp, expect=dict)
        if not all(isinstance(template.get(key), str) for key in ("name", "updated_at")):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        _log_failure("template_read", exc)
        raise _template_unreachable() from exc
    return template


async def send_import(
    token: str, items: list[dict[str, Any]], *, dry_run: bool, deadline: float | None = None
) -> httpx.Response | Exception:
    """THE one import request: how it ended, never raised, for `outcome_of` to judge. It
    is sent once. Always create-only: a name inventory has is a refused row.

    It ends by `deadline`, a time of the event loop's clock, and is not sent after it
    (`HeldUp`): for a step of a confirm, the time up to which readers leave the plan alone."""
    file = {"file": ("devices.json", json.dumps(items), "application/json")}
    clock = asyncio.get_running_loop().time
    own_limit = clock() + IMPORT_TIMEOUT_SECONDS
    deadline = own_limit if deadline is None else min(deadline, own_limit)
    try:
        async with (
            asyncio.timeout_at(deadline),
            httpx.AsyncClient(timeout=IMPORT_TIMEOUT_SECONDS) as client,
        ):
            if clock() >= deadline:
                raise HeldUp("the time of the step was over")
            return await client.post(
                _url("/devices/import"),
                params={
                    "format": "json",
                    "dry_run": "true" if dry_run else "false",
                    "create_only": "true",
                },
                files=file,
                headers=_headers(token),
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        _log_failure("import_dry_run" if dry_run else "import", exc)
        return exc


async def _devices_page(
    client: httpx.AsyncClient, token: str, page: int, **asked: str
) -> list[dict[str, Any]]:
    """One page of inventory's list of devices, which is newest first. A page shorter than
    DEVICES_PAGE_SIZE is the last."""
    resp = await client.get(
        _url("/devices"),
        params={**asked, "skip": page * DEVICES_PAGE_SIZE, "limit": DEVICES_PAGE_SIZE},
        headers=_headers(token),
    )
    resp.raise_for_status()
    items = read_json_body(resp, expect=dict).get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return items


async def devices_since(
    client: httpx.AsyncClient, token: str, template_id: uuid.UUID, since: datetime
) -> dict[str, FoundDevice]:
    """The template's devices created from `since` on, by name. A device that is not here may
    still exist. Raises as `find_device` does."""
    found: dict[str, FoundDevice] = {}
    for page in list_walk_pages():
        items = await _devices_page(client, token, page, template_id=str(template_id))
        for item in items:
            device = found_device(item)
            if device.created_at < since:
                return found
            if not isinstance(item.get("name"), str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            found[item["name"]] = device
        if len(items) < DEVICES_PAGE_SIZE:
            return found
    raise UpstreamBodyUnusable(LIST_UNENDED)


async def find_device(client: httpx.AsyncClient, token: str, name: str) -> FoundDevice | None:
    """The device of exactly this name, or None when the whole list of names that hold it
    has none. Raises httpx.HTTPError or UpstreamBodyUnusable when that cannot be said."""
    for page in list_walk_pages():
        items = await _devices_page(client, token, page, search=name)
        for item in items:
            if item.get("name") == name:
                return found_device(item)
        if len(items) < DEVICES_PAGE_SIZE:
            return None
    raise UpstreamBodyUnusable(LIST_UNENDED)
