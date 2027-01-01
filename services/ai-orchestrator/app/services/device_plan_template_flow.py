"""The steps of planning a new template, in their order (ADR 0020, issue #2622).

The person's whole template, with an answer for each field, is judged, its driver read, and
what would be written rehearsed, before a plan is stored. No model is asked. A template the
rehearsal refused makes no plan, so no stored plan holds one. The confirm is
`device_plan_flow.confirm`.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict

from herd_common.read_transaction import end_read_transaction
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import OPEN, DevicePlan
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan import PlanRefused, fingerprint, template_fields
from app.services.device_plan_flow import Person, content_of, not_checked, rehearsed
from app.services.device_plan_results import is_database_failure
from app.services.device_plan_template import (
    HYPERVISOR_DRIVER,
    Driver,
    PlannedTemplate,
    TemplatePlanRequest,
    import_row,
    planned_sections,
    planned_template,
)
from app.services.refusal_text import SENTENCE_MAX_LENGTH, bounded

logger = logging.getLogger(__name__)


async def plan_template(db: AsyncSession, person: Person, given: TemplatePlanRequest) -> DevicePlan:
    """A plan that creates this template, or PlanRefused."""
    await end_read_transaction(db)
    sections = planned_sections(given.sections)
    planned = planned_template(given, sections, await _driver(person, given.driver_id))
    await _rehearse(person, planned)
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


async def _rehearse(person: Person, planned: PlannedTemplate) -> None:
    """Inventory's rehearsal of the template. It returns only when inventory would create it."""
    end = await inventory.send_rehearsal(person.token, [import_row(planned)], [])
    asked = {"templates": [planned.name], "devices": []}
    [[answer], _no_device] = rehearsed(end, "template", asked)
    if answer.action == "create":
        return
    if answer.action != "reject":
        logger.error("device_plan_create_only_not_honored", extra={"rows": 1})
        raise PlanRefused(
            502,
            "create_only_not_honored",
            "The inventory would change a template that exists instead of refusing its name: "
            f"{planned.name}. No plan was made and nothing was changed.",
        )
    if is_database_failure(answer.reason):
        raise not_checked("The inventory could not finish the check.", "template")
    reason = bounded(answer.reason, SENTENCE_MAX_LENGTH)
    raise PlanRefused(
        422,
        "template_refused",
        f"The inventory refused the template, so no plan was made: {reason}",
    )
