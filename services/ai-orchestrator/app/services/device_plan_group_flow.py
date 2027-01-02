"""The steps of planning device groups for the devices of a plan, in their order (ADR 0020, issue
#2622).

The groups are added to an open plan of the person's, as it was shown: the plan they make holds
the same template and devices, which are rehearsed again, and names the one it came from. No
model is asked. Inventory has no rehearsal of a group: what HERD can check is that no group has
the name now. The confirm is `device_plan_flow.confirm`, and its steps for the groups are in
`device_plan_group_steps.py`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence

import httpx
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import UpstreamBodyUnusable
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import OPEN, DevicePlan
from app.services import device_plan_inventory as inventory
from app.services.device_plan import PlanField, PlanRefused, accepted_rows
from app.services.device_plan_flow import (
    Basis,
    Person,
    own_plan,
    refuse_if_changed,
    rehearse_and_store,
)
from app.services.device_plan_group_steps import READ_DEADLINE_SECONDS
from app.services.device_plan_groups import GivenGroup, planned_groups, refuse_taken


async def plan_groups(
    db: AsyncSession, person: Person, plan_id: uuid.UUID, given: Sequence[GivenGroup]
) -> DevicePlan:
    """The plan with these groups in the place of any it had, or PlanRefused. That plan stays."""
    plan = await own_plan(db, plan_id, person)
    if plan.state != OPEN:
        raise PlanRefused(
            409,
            "plan_not_open",
            "This plan is confirmed already, so no groups are planned for its devices. Put them "
            "in a group on the Device Groups page.",
        )
    if not accepted_rows(plan.rows):
        raise PlanRefused(
            409,
            "plan_has_no_devices",
            "This plan creates no device, so there is nothing to put in a group.",
        )
    planned_groups(given, plan.rows)
    await end_read_transaction(db)
    await refuse_if_changed(person, plan)
    refuse_taken(given, await _stored_names(person))
    rows, explanation, masked_lines = plan.rows, plan.explanation, plan.masked_lines
    return await rehearse_and_store(
        db, person, _as_shown(plan, given), rows, explanation, masked_lines
    )


def _as_shown(plan: DevicePlan, given: Sequence[GivenGroup]) -> Basis:
    """What the plan stands on, as it was reviewed: inventory has the same template still."""
    return Basis(
        plan.template_id,
        plan.new_template or {"name": plan.template_name, "updated_at": plan.template_updated_at},
        [PlanField(**field) for field in plan.fields],
        plan.topology_type,
        plan.id,
        plan.source_table,
        given,
    )


async def _stored_names(person: Person) -> Sequence[str]:
    try:
        async with (
            asyncio.timeout(READ_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
        ):
            return list(await inventory.stored_groups(client, person.token))
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        raise inventory.not_read("list of device groups", exc) from exc
