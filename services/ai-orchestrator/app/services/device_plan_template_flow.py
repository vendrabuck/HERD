"""The steps of planning a new template, in their order (ADR 0020, issue #2622).

The person's whole template, with an answer for each field, is judged, its driver read, and
what would be written rehearsed (`device_plan_rehearsal.py`), before a plan is stored. No model
is asked. The confirm is `device_plan_flow.confirm`.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict

from herd_common.read_transaction import end_read_transaction
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import OPEN, DevicePlan
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan import PlanRefused, fingerprint, template_fields
from app.services.device_plan_flow import Person, content_of
from app.services.device_plan_rehearsal import rehearse_template
from app.services.device_plan_template import (
    HYPERVISOR_DRIVER,
    Driver,
    TemplatePlanRequest,
    planned_sections,
    planned_template,
)


async def plan_template(db: AsyncSession, person: Person, given: TemplatePlanRequest) -> DevicePlan:
    """A plan that creates this template, or PlanRefused."""
    await end_read_transaction(db)
    sections = planned_sections(given.sections)
    planned = planned_template(given, sections, await _driver(person, given.driver_id))
    await rehearse_template(person.token, planned)
    stored = planned.stored()
    plan = DevicePlan(
        person_id=person.id,
        person_name=person.name,
        template_name=planned.name,
        new_template=stored,
        fields=[asdict(field) for field in template_fields(stored["sections"])],
        rows=[],
        explanation="",
        masked_lines=[],
        device_count=0,
        refused_count=0,
        state=OPEN,
    )
    plan.fingerprint = fingerprint(content_of(plan))
    return await store.insert(db, plan)


async def _driver(person: Person, driver_id: uuid.UUID) -> Driver:
    driver = await inventory.read_driver(person.token, driver_id)
    if driver is None:
        raise PlanRefused(
            404, "driver_not_found", "This driver does not exist any more. No plan was made."
        )
    if driver.connection_type == HYPERVISOR_DRIVER:
        raise PlanRefused(
            422,
            "driver_not_usable",
            f"The driver '{driver.name}' runs a hypervisor and no device. Pick a driver for the "
            "device. No plan was made.",
        )
    return driver
