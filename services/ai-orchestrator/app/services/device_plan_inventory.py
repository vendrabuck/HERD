"""Every request the plans of devices send (ADR 0020, ADM-1, issues #2592 and #2622).

Each goes to inventory with the bearer token of the person whose request is being served,
so inventory judges their role again; no other credential is read or sent here. Four requests
can write, each with one caller here: `send_import` the devices', `send_template_import` the
template's, `send_group` a group's create, and `send_members` the devices put in it.
`_send_file` and `_send_json` end them by the time their step has.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime
from typing import Any, NamedTuple

import httpx
from herd_common.upstream_body import (
    LIST_UNENDED,
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    list_walk_pages,
    read_json_body,
)

from app.config import settings
from app.services.device_plan import PlanRefused
from app.services.device_plan_groups import FoundGroup, PlannedGroup, found_group
from app.services.device_plan_results import FoundDevice, HeldUp, found_device, refusal_reason
from app.services.device_plan_template import Driver
from app.services.device_plan_template_ends import FoundTemplate

logger = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 15.0
# The most one import request, dry run or not, may take from first byte to last: its rows, at
# most 500, are written one by one, and a row may wait for another request that holds its name.
IMPORT_TIMEOUT_SECONDS = 120.0
# The most one create of a group, or one request that puts up to 500 devices in it, may take.
GROUP_TIMEOUT_SECONDS = 60.0
DEVICES_PAGE_SIZE = 500
TEMPLATES_PAGE_SIZE = 500
GROUPS_PAGE_SIZE = 500


class TemplateRead(NamedTuple):
    """The template a confirm creates devices on, as HERD read it: its id, and its `updated_at`
    as inventory wrote it, which every change of it moves."""

    id: uuid.UUID
    updated_at: str


def _url(path: str) -> str:
    return settings.inventory_service_url.rstrip("/") + path


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _log_failure(operation: str, exc: Exception) -> None:
    logger.warning(
        "device_plan_inventory_call_failed",
        extra={"operation": operation, "error_class": type(exc).__name__},
    )


async def _read_one(
    token: str, path: str, what: str, texts: tuple[str, ...]
) -> dict[str, Any] | None:
    """One object of inventory's, `what` in the sentences, with a text under each of `texts`, as
    inventory answers it to the person, or None when there is none. PlanRefused when it cannot
    be read: with inventory's own 401 or 403, since the page signs in again on the first, else
    503."""
    try:
        async with httpx.AsyncClient(timeout=READ_TIMEOUT_SECONDS) as client:
            resp = await client.get(_url(path), headers=_headers(token))
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        found = read_json_body(resp, expect=dict)
        if not all(isinstance(found.get(key), str) for key in texts):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        raise not_read(what, exc) from exc
    return found


def not_read(what: str, exc: Exception) -> PlanRefused:
    """`what` could not be read, as the refusal of a plan."""
    resp = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
    if resp is not None and resp.status_code in (401, 403):
        return PlanRefused(
            resp.status_code,
            "inventory_refused",
            f"The inventory refused to show the {what}: {refusal_reason(resp)}",
        )
    _log_failure(f"{what}_read", exc)
    return PlanRefused(
        503,
        "inventory_unreachable",
        f"The {what} could not be read from the inventory. Nothing was created. Try again.",
    )


async def read_template(token: str, template_id: uuid.UUID) -> dict[str, Any] | None:
    return await _read_one(token, f"/templates/{template_id}", "template", ("name", "updated_at"))


async def read_driver(token: str, driver_id: uuid.UUID) -> Driver | None:
    found = await _read_one(token, f"/drivers/{driver_id}", "driver", ("name", "connection_type"))
    return found and Driver(driver_id, found["name"], found["connection_type"])


async def _send_file(
    token: str,
    path: str,
    content: Any,
    *,
    operation: str,
    params: dict[str, str] | None = None,
    deadline: float | None = None,
) -> httpx.Response | Exception:
    """`content` as an uploaded JSON file, sent once: how the request ended, never raised, for
    `outcome_of` to judge.

    It ends by `deadline`, a time of the event loop's clock, and is not sent after it
    (`HeldUp`): for a step of a confirm, the time up to which readers leave the plan alone."""
    file = {"file": ("import.json", json.dumps(content), "application/json")}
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
            return await client.post(_url(path), params=params, files=file, headers=_headers(token))
    except (httpx.HTTPError, TimeoutError) as exc:
        _log_failure(operation, exc)
        return exc


def _import_params(*, dry_run: bool) -> dict[str, str]:
    """Always create-only: a name inventory has is a refused row."""
    return {
        "format": "json",
        "dry_run": "true" if dry_run else "false",
        "create_only": "true",
    }


async def send_import(
    token: str,
    items: list[dict[str, Any]],
    *,
    dry_run: bool,
    template: TemplateRead | None,
    deadline: float | None = None,
) -> httpx.Response | Exception:
    """THE one import request of a plan's devices, as `_send_file` sends it. With `template`,
    which every confirm gives, inventory refuses a row whose template is another one or was
    changed since, in the transaction that creates the device (INV-BULK-34)."""
    params = _import_params(dry_run=dry_run)
    if template is not None:
        params |= {"template_id": str(template.id), "template_updated_at": template.updated_at}
    return await _send_file(
        token,
        "/devices/import",
        items,
        operation="import_dry_run" if dry_run else "import",
        params=params,
        deadline=deadline,
    )


async def send_template_import(
    token: str, row: dict[str, Any], *, deadline: float
) -> httpx.Response | Exception:
    """THE one import request of a plan's own template, as `_send_file` sends it."""
    return await _send_file(
        token,
        "/templates/import",
        [row],
        operation="template_import",
        params=_import_params(dry_run=False),
        deadline=deadline,
    )


async def send_rehearsal(
    token: str, templates: list[dict[str, Any]], devices: list[dict[str, Any]]
) -> httpx.Response | Exception:
    """The rehearsal of templates and of devices on them, which never writes (INV-BULK-32)."""
    content = {"templates": templates, "devices": devices}
    return await _send_file(token, "/import/rehearsal", content, operation="rehearsal")


def _listed(resp: httpx.Response) -> list[dict[str, Any]]:
    """The items of one page of a list."""
    resp.raise_for_status()
    items = read_json_body(resp, expect=dict).get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return items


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
    return _listed(resp)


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


async def find_template(client: httpx.AsyncClient, token: str, name: str) -> FoundTemplate | None:
    """The template of exactly this name, of any type, or None when the whole list, which is
    newest first, has none. Raises httpx.HTTPError or UpstreamBodyUnusable when that cannot be
    said."""
    for page in list_walk_pages():
        asked = {"skip": page * TEMPLATES_PAGE_SIZE, "limit": TEMPLATES_PAGE_SIZE}
        resp = await client.get(_url("/templates"), params=asked, headers=_headers(token))
        items = _listed(resp)
        for item in items:
            if item.get("name") == name:
                if not is_uuid_text(item.get("id")) or not isinstance(item.get("updated_at"), str):
                    raise UpstreamBodyUnusable(WRONG_FIELD)
                whose = found_device(item)
                return FoundTemplate(
                    uuid.UUID(item["id"]), whose.created_by, whose.created_at, item
                )
        if len(items) < TEMPLATES_PAGE_SIZE:
            return None
    raise UpstreamBodyUnusable(LIST_UNENDED)


# --- Device groups (issue #2622) ------------------------------------------------------------


async def _send_json(
    token: str, path: str, body: dict[str, Any], *, operation: str, deadline: float
) -> httpx.Response | Exception:
    """One write of a step of a confirm, sent once: how it ended, as `_send_file` has it. It ends
    by `deadline` and is not sent after it (`HeldUp`)."""
    clock = asyncio.get_running_loop().time
    try:
        async with (
            asyncio.timeout_at(min(deadline, clock() + GROUP_TIMEOUT_SECONDS)),
            httpx.AsyncClient(timeout=GROUP_TIMEOUT_SECONDS) as client,
        ):
            if clock() >= deadline:
                raise HeldUp("the time of the step was over")
            return await client.post(_url(path), json=body, headers=_headers(token))
    except (httpx.HTTPError, TimeoutError) as exc:
        _log_failure(operation, exc)
        return exc


async def send_group(
    token: str, group: PlannedGroup, *, deadline: float
) -> httpx.Response | Exception:
    """THE one create of a plan's group."""
    return await _send_json(
        token, "/device-groups", group.body(), operation="group_create", deadline=deadline
    )


async def send_members(
    token: str, group_id: str, device_ids: list[str], *, deadline: float
) -> httpx.Response | Exception:
    """THE one request that puts devices in a group. Its caller takes both from the record of the
    confirm (`device_plan_group_steps._fill`)."""
    path = f"/device-groups/{uuid.UUID(group_id)}/devices/bulk"
    body = {"device_ids": device_ids}
    return await _send_json(token, path, body, operation="group_members", deadline=deadline)


async def stored_groups(client: httpx.AsyncClient, token: str) -> dict[str, FoundGroup]:
    """Every device group, by name. Inventory has no filter by name, and its list is in the order
    of the names, so a group that is renamed during the walk can be missed. Raises
    httpx.HTTPError or UpstreamBodyUnusable when the list cannot be read to its end."""
    found: dict[str, FoundGroup] = {}
    for page in list_walk_pages():
        asked = {"skip": page * GROUPS_PAGE_SIZE, "limit": GROUPS_PAGE_SIZE}
        resp = await client.get(_url("/device-groups"), params=asked, headers=_headers(token))
        items = _listed(resp)
        for item in items:
            group = found_group(item)
            found[group.name] = group
        if len(items) < GROUPS_PAGE_SIZE:
            return found
    raise UpstreamBodyUnusable(LIST_UNENDED)


async def devices_in_group(client: httpx.AsyncClient, token: str, group_id: str) -> set[str]:
    """The ids of the devices a group holds. Raises as `stored_groups` does, for a group that is
    gone too."""
    path = f"/device-groups/{uuid.UUID(group_id)}"
    resp = await client.get(_url(path), headers=_headers(token))
    resp.raise_for_status()
    devices = read_json_body(resp, expect=dict).get("devices")
    if not isinstance(devices, list) or not all(
        isinstance(device, dict) and is_uuid_text(device.get("device_id")) for device in devices
    ):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    return {str(uuid.UUID(device["device_id"])) for device in devices}
