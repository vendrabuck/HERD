"""The steps of a confirm that create a plan's device groups, and every later read of them (ADR
0020, issue #2622).

They come after the devices, one group after the other, each with its create and then its
members. A group is not sent side by side with another: each request writes the memberships of
`No Pool` too, so inventory would only make one wait for the other, and one after the other
leaves one request at most without an answer. A group that was refused or is not known does not
stop the next.

Each step is marked before its request and settled at once. What a request names comes from the
record (`device_plan_groups.py`), never from a request, a name, or the plan. What a later
opening does is `look_again`, which only reads.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import UpstreamBodyUnusable
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import DevicePlan
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan_groups import (
    DEVICES_NOT_READ_TEXT,
    ID,
    PlannedGroup,
    created_ids,
    end_of_add,
    end_of_create,
    fillable_id,
    group_step,
    groups_of,
    is_group_open,
    member_ids,
    members_step,
    open_members,
    settled_group,
    settled_members,
    why_not_tried,
    without_id,
)
from app.services.device_plan_results import RowOutcome, StepEnd
from app.services.device_plan_steps import DEVICES, Steps, read_steps
from app.services.device_plan_template_ends import stored_template_id

if TYPE_CHECKING:
    from app.services.device_plan_flow import Person

logger = logging.getLogger(__name__)

# The most one reading of inventory for the groups may take, all its requests together.
READ_DEADLINE_SECONDS = 30.0
# What a step may take: its request, and the reading that settles it before the next is marked.
STEP_SECONDS = inventory.GROUP_TIMEOUT_SECONDS + READ_DEADLINE_SECONDS

_UNREAD = (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError)


def _reading() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS)


def _log_unread(what: str, exc: Exception) -> None:
    logger.warning(
        "device_plan_groups_not_read", extra={"read": what, "error_class": type(exc).__name__}
    )


async def write_groups(
    db: AsyncSession, person: Person, plan: DevicePlan, because: str | None
) -> DevicePlan:
    """Every group of the plan, after its devices. `because` is why none may be created, of
    something the confirm learned before. The plan is done when this returns: by its last
    `store_results`, or because a reader closed it."""
    plan = await _store_ids(db, person, plan, because)
    for number, group in enumerate(groups_of(plan), start=1):
        if why_not_tried(group, store.results_so_far(plan), read_steps(plan.steps)) is not None:
            continue
        for write in (_create, _fill):
            written = await write(db, person, plan, number, group)
            if written is None:
                # The step took all of its time, and a reader closed the plan: nothing is sent
                # any more.
                return await store.store_results(db, plan.id, {})
            plan = written
    return await store.store_results(db, plan.id, {})


async def _store_ids(
    db: AsyncSession, person: Person, plan: DevicePlan, because: str | None
) -> DevicePlan:
    """The ids of the devices this confirm created, on record before the first group is marked:
    whoever settles a member needs them. Beside them what was known of a device that has none;
    or why none was read."""
    step = read_steps(plan.steps)[DEVICES]
    ids, left_out = {}, {}
    if because is None:
        ids, because = await _read_ids(db, person, plan)
    if because is None:
        left_out = without_id(plan.rows, store.results_so_far(plan), ids)
    learned = replace(step.end, ids=ids, rows=left_out, reason=because)
    return await store.store_results(db, plan.id, {}, ends={DEVICES: learned}, steps_follow=True)


async def _read_ids(
    db: AsyncSession, person: Person, plan: DevicePlan
) -> tuple[dict[str, str], str | None]:
    results = store.results_so_far(plan)
    if all(result.outcome is not RowOutcome.CREATED for result in results.values()):
        return {}, None
    await end_read_transaction(db)
    sent_at = read_steps(plan.steps)[DEVICES].sent_at
    try:
        async with asyncio.timeout(READ_DEADLINE_SECONDS), _reading() as client:
            listed = await inventory.devices_since(
                client, person.token, stored_template_id(plan), sent_at
            )
    except _UNREAD as exc:
        _log_unread("devices", exc)
        return {}, DEVICES_NOT_READ_TEXT
    return created_ids(plan.rows, results, listed, plan.confirmed_by), None


async def _create(
    db: AsyncSession, person: Person, plan: DevicePlan, number: int, group: PlannedGroup
) -> DevicePlan | None:
    """The step of one group: its create, and the group looked for when that had no answer. None
    when the step may not be sent."""
    name = group_step(number)
    deadline = await store.mark_step(db, plan.id, name, seconds=STEP_SECONDS)
    if deadline is None:
        return None
    await end_read_transaction(db)
    sent = await inventory.send_group(person.token, group, deadline=deadline)
    return await _store_end(db, person, plan, name, end_of_create(group, sent, person.id))


async def _fill(
    db: AsyncSession, person: Person, plan: DevicePlan, number: int, group: PlannedGroup
) -> DevicePlan | None:
    """The step of one group's members, when this confirm created the group and it is as it was
    created. Both ids of the request are the record's: the group's from its own step, and each
    device's from the devices' step."""
    steps = read_steps(plan.steps)
    group_id, ids = fillable_id(steps[group_step(number)].end), member_ids(group, steps)
    if group_id is None:
        return plan
    name = members_step(number)
    deadline = await store.mark_step(db, plan.id, name, seconds=STEP_SECONDS)
    if deadline is None:
        return None
    await end_read_transaction(db)
    sent = await inventory.send_members(
        person.token, group_id, list(ids.values()), deadline=deadline
    )
    names = {ids[row["number"]]: row["name"] for row in plan.rows if row["number"] in ids}
    return await _store_end(db, person, plan, name, end_of_add(ids, names, sent))


async def _store_end(
    db: AsyncSession, person: Person, plan: DevicePlan, name: str, end: StepEnd
) -> DevicePlan:
    """The end of a step stored, and what one look in inventory adds to it."""
    plan = await store.store_results(db, plan.id, {}, ends={name: end}, steps_follow=True)
    await end_read_transaction(db)
    learned = await look_again(plan, person)
    if not learned:
        return plan
    return await store.store_results(db, plan.id, {}, ends=learned, steps_follow=True)


# --- Reading ------------------------------------------------------------------------------------


async def look_again(plan: DevicePlan, person: Person) -> dict[str, StepEnd]:
    """What inventory adds to the steps of the plan's groups that had no answer, by step, and
    only what is news. It sends nothing. What cannot be read stays as it is."""
    steps, learned = read_steps(plan.steps), {}
    groups = list(enumerate(groups_of(plan), start=1))
    created = [(n, group) for n, group in groups if _is_open(steps, group_step(n))]
    filled = [(n, ids) for n, group in groups if (ids := _open_fill(steps, n, group))]
    if not created and not filled:
        return {}
    try:
        async with asyncio.timeout(READ_DEADLINE_SECONDS), _reading() as client:
            if created:
                stored = await inventory.stored_groups(client, person.token)
                for number, group in created:
                    name, found = group_step(number), stored.get(group.name)
                    sent_at, end = steps[name].sent_at, steps[name].end
                    learned[name] = settled_group(group, end, found, plan.confirmed_by, sent_at)
            for number, ids in filled:
                name, group_id = members_step(number), steps[group_step(number)].end.ids[ID]
                inside = await inventory.devices_in_group(client, person.token, group_id)
                learned[name] = settled_members(ids, steps[name].end, inside)
    except _UNREAD as exc:
        _log_unread("groups", exc)
    return {name: end for name, end in learned.items() if end != steps[name].end}


def _is_open(steps: Steps, name: str) -> bool:
    return name in steps and is_group_open(steps[name].end)


def _open_fill(steps: Steps, number: int, group: PlannedGroup) -> dict[int, str]:
    """The ids of a member request that had no answer, while one of them is not known."""
    name, ids = members_step(number), member_ids(group, steps)
    return ids if name in steps and open_members(ids, steps[name].end) else {}
