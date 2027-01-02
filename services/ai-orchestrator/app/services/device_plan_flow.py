"""The steps of drafting, refining, confirming, and reading a plan, in their order (ADR 0020,
issues #2592 and #2622). Drafting one from a table is in `device_plan_table_flow.py`, planning a
new template in `device_plan_template_flow.py`, and planning groups in
`device_plan_group_flow.py`; the steps that create the groups are in
`device_plan_group_steps.py`.

Each step that waits on the model or on inventory starts after `end_read_transaction`, so
no pooled database connection is held while it waits. Nothing the model answers is acted
on: it becomes the rows of a stored plan, and only `confirm`, from those stored rows, sends
a write.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from typing import Any

import httpx
from fastapi import HTTPException, status
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import UpstreamBodyUnusable
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import OPEN, DevicePlan
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services import usage_repo
from app.services.ai_client import (
    AI_PROVIDER_UNREACHABLE_DETAIL,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AIReplyCutError,
    AIReplyNotWholeError,
)
from app.services.device_plan import (
    MAX_DEVICES,
    DraftedDevice,
    KnownText,
    PlanContent,
    PlanField,
    PlanRefused,
    accepted_rows,
    answer_unreadable,
    build_draft_tool,
    fingerprint,
    masked_text,
    model_fields,
    plan_rows,
    read_answer,
    usable_template_fields,
    user_message,
    with_refusals,
)
from app.services.device_plan_bodies import confirmed_items
from app.services.device_plan_group_steps import look_again, write_groups
from app.services.device_plan_groups import (
    TEMPLATE_CHANGED_NO_GROUP_TEXT,
    TEMPLATE_UNREAD_NO_GROUP_TEXT,
    GivenGroup,
    planned_groups,
)
from app.services.device_plan_rehearsal import rehearse_devices, rehearse_template
from app.services.device_plan_results import (
    FoundDevice,
    Results,
    RowOutcome,
    StepEnd,
    changed_names,
    in_utc,
    named,
    results_of_import,
    results_of_stopped,
    settled,
)
from app.services.device_plan_steps import DEVICES, TEMPLATE, read_steps
from app.services.device_plan_template import (
    HYPERVISOR_DRIVER,
    PlannedTemplate,
    import_row,
    is_as_planned,
)
from app.services.device_plan_template_ends import (
    TEMPLATE_CHANGED_MEANWHILE_TEXT,
    TEMPLATE_GONE_TEXT,
    TEMPLATE_NOT_CHECKED_TEXT,
    FoundTemplate,
    end_of_import,
    has_changed_existing,
    is_to_be_read,
    is_untouched,
    settled_template,
    stored_template_id,
    template_now,
    why_no_device,
)
from app.services.llm_provider import Usage

logger = logging.getLogger(__name__)

# The most seconds one opening of a plan may spend reading the names of its rows that are
# not known. What it did not reach is read the next time.
SETTLE_DEADLINE_SECONDS = 30.0


@dataclass(frozen=True)
class Person:
    """Who asks, and the bearer token of this one request."""

    id: uuid.UUID
    name: str
    token: str


@dataclass(frozen=True)
class Basis:
    """What a new plan is made on: its template, the topology type, the plan it comes from, and
    the groups for its devices, which only planning them names: no other plan has any.
    Read before the model is asked: a booking of tokens that fails lets go of every row the
    session loaded (`usage_repo._book`)."""

    # None: the plan creates its template.
    template_id: uuid.UUID | None
    # As inventory answered it just now, or as the plan keeps the one it creates
    # (`PlannedTemplate.stored`).
    template: Mapping[str, Any]
    fields: list[PlanField]
    # None for a plan that holds no devices.
    topology_type: str | None
    from_plan_id: uuid.UUID | None = None
    # How the table was read and mapped, for a plan from one.
    source_table: dict[str, Any] | None = None
    groups: Sequence[GivenGroup] = ()


# --- Drafting ------------------------------------------------------------------------


async def draft(
    db: AsyncSession,
    ai: AIClient,
    person: Person,
    *,
    template_id: uuid.UUID,
    topology_type: str,
    text: str,
) -> DevicePlan:
    await usage_repo.enforce_quota(db, person.id)
    await end_read_transaction(db)
    basis = await stored_basis(person, template_id, topology_type)
    return await _draft_on(db, ai, person, basis, text)


async def draft_on_planned(
    db: AsyncSession,
    ai: AIClient,
    person: Person,
    plan_id: uuid.UUID,
    *,
    topology_type: str,
    text: str,
) -> DevicePlan:
    """A plan of the template an open plan creates, with devices on it. That plan stays."""
    basis = await planned_basis(db, person, plan_id, topology_type)
    await usage_repo.enforce_quota(db, person.id)
    return await _draft_on(db, ai, person, basis, text)


async def _draft_on(
    db: AsyncSession, ai: AIClient, person: Person, basis: Basis, text: str
) -> DevicePlan:
    shown, cut = masked_text(text)
    message = user_message(basis.template["name"], basis.fields, shown)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(text))
    return await rehearse_and_store(db, person, basis, rows, explanation, cut)


async def stored_basis(
    person: Person, template_id: uuid.UUID, topology_type: str | None = None
) -> Basis:
    """To draft devices on a stored template, as inventory answers it now."""
    template = await inventory.read_template(person.token, template_id)
    if template is None:
        raise PlanRefused(404, "template_not_found", "This template does not exist any more.")
    return Basis(template_id, template, usable_template_fields(template), topology_type)


async def planned_basis(
    db: AsyncSession, person: Person, plan_id: uuid.UUID, topology_type: str | None = None
) -> Basis:
    """To draft devices on the template an open plan creates. Ends the transaction it reads the
    plan in."""
    plan = await own_plan(db, plan_id, person)
    if plan.new_template is None:
        raise PlanRefused(
            409,
            "plan_creates_no_template",
            "This plan creates no template. Draft the devices on the stored template instead.",
        )
    _refuse_unless_open(plan)
    basis = _on_its_own_template(plan, topology_type)
    await end_read_transaction(db)
    return basis


def _on_its_own_template(plan: DevicePlan, topology_type: str | None) -> Basis:
    """THE basis of devices on a planned template: the template as the plan keeps it and the
    person reviewed it. Inventory is not asked, whatever it holds under the name by now."""
    template = plan.new_template
    return Basis(None, template, usable_template_fields(template), topology_type, plan.id)


def _refuse_unless_open(plan: DevicePlan) -> None:
    """A confirm uses a planned template up: it is a stored one then, or was refused."""
    if plan.state != OPEN:
        raise PlanRefused(
            409,
            "plan_not_open",
            "This plan is confirmed already, so no other devices are drafted on the template it "
            "creates. Plan the rest again, or draft on the stored template.",
        )


async def refine(
    db: AsyncSession, ai: AIClient, person: Person, plan_id: uuid.UUID, remark: str
) -> DevicePlan:
    """A new plan from a stored one and a remark. The stored one stays as it was, and a
    template it creates is the new one's, unchanged."""
    plan = await own_plan(db, plan_id, person)
    if plan.source_table is not None:
        raise PlanRefused(
            409,
            "made_from_a_table",
            "This plan was made from a table. Change the mapping or the table and draft it again.",
        )
    if plan.new_template is not None:
        if not plan.rows:
            raise PlanRefused(
                409,
                "plan_has_no_devices",
                "This plan creates a template and holds no devices, so there is nothing to "
                "refine. To change the template, plan it again.",
            )
        _refuse_unless_open(plan)
    await usage_repo.enforce_quota(db, person.id)
    await end_read_transaction(db)
    earlier = plan.rows
    if plan.new_template is None:
        template = await _template_of(person, plan, plan.template_id)
        basis = _on_a_stored_template(plan, plan.template_id, template)
    else:
        basis = _on_its_own_template(plan, plan.topology_type)
    shown, cut = masked_text(remark)
    message = user_message(basis.template["name"], basis.fields, shown, current_rows=earlier)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(remark, earlier))
    return await rehearse_and_store(db, person, basis, rows, explanation, cut)


async def again(db: AsyncSession, person: Person, plan_id: uuid.UUID) -> DevicePlan:
    """A new plan from the rows of a confirmed one that were refused or not tried, without
    the model."""
    plan = await own_plan(db, plan_id, person)
    results = await settle(db, plan, person)
    if results is None:
        raise PlanRefused(
            409,
            "plan_not_finished",
            "This plan is not confirmed, or its devices are still being written."
            if plan.new_template is None
            else "This plan is not confirmed, or it is still being written.",
        )
    if plan.new_template is not None and not plan.rows:
        raise PlanRefused(
            409,
            "nothing_left",
            "This plan creates a template and holds no devices to plan again. To try the "
            "template again, plan it again.",
        )
    left = [
        row
        for row in plan.rows
        if results[row["number"]].outcome in (RowOutcome.REFUSED, RowOutcome.NOT_TRIED)
    ]
    if not left:
        raise PlanRefused(409, "nothing_left", "No device of this plan was refused or not tried.")
    # A line of a table with too many cells holds no value to plan again.
    left = [row for row in left if not row.get("source", {}).get("long_line")]
    if not left:
        raise PlanRefused(
            409,
            "nothing_left",
            "All that is left of this plan are lines with more cells than their table has "
            "columns. Correct them and draft the table again.",
        )
    await end_read_transaction(db)
    basis = await _basis_to_plan_again(person, plan)
    known = {field.key for field in model_fields(basis.fields)}
    if not all(set(row["values"]) <= known for row in left):
        raise _template_changed(plan)
    devices = [DraftedDevice(name=row["name"], values=row["values"]) for row in left]
    rows = plan_rows(devices, basis.fields, KnownText("", plan.rows))
    for row, before in zip(rows, left, strict=True):
        if "source" in before:
            row["source"] = before["source"]
    return await rehearse_and_store(db, person, basis, rows, "", [])


def _on_a_stored_template(
    plan: DevicePlan, template_id: uuid.UUID, template: Mapping[str, Any]
) -> Basis:
    """A stored template as inventory answered it now, and the rest as the plan has it."""
    return Basis(
        template_id,
        template,
        usable_template_fields(template),
        plan.topology_type,
        plan.id,
        plan.source_table,
    )


async def _basis_to_plan_again(person: Person, plan: DevicePlan) -> Basis:
    """What the rest of a confirmed plan stands on. A template the plan created is a stored one
    by now and is read by its id. One that HERD has no id of is looked for by its name, and is
    planned again only where inventory has none of the name and never said that it created it."""
    template_id = stored_template_id(plan)
    if template_id is not None:
        template = await _template_of(person, plan, template_id)
        return _on_a_stored_template(plan, template_id, template)
    planned = PlannedTemplate.read(plan.new_template)
    found = await _template_named(person, planned.name)
    if found is not None:
        template = await _template_of(person, plan, found.id)
        if is_as_planned(planned, template):
            return _on_a_stored_template(plan, found.id, template)
        raise PlanRefused(
            409,
            "template_name_taken",
            f"The inventory has another template named '{planned.name}' now than the one this "
            "plan creates. Plan the template again under another name.",
        )
    if template_now(plan).outcome is RowOutcome.CREATED:
        raise PlanRefused(
            409,
            "template_gone",
            f"{TEMPLATE_GONE_TEXT} If it was renamed, draft the devices on it. Nothing was "
            "created now.",
        )
    return replace(_on_its_own_template(plan, plan.topology_type), source_table=plan.source_table)


async def _template_named(person: Person, name: str) -> FoundTemplate | None:
    """The stored template of exactly this name, or None. PlanRefused when it cannot be read."""
    try:
        return await _find_template(person, name)
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        raise inventory.not_read("template", exc) from exc


async def _ask_for_rows(
    db: AsyncSession,
    ai: AIClient,
    person: Person,
    template_fields: list[PlanField],
    message: str,
) -> tuple[list[DraftedDevice], str]:
    """One structured call and its rows."""
    answer = await answer_of_the_model(
        db,
        person,
        ai.draft_devices(message=message, tool=build_draft_tool(template_fields)),
        message,
        cut="The assistant's answer was too long and was cut off, so no plan was made. "
        f"Draft a shorter list: {MAX_DEVICES} devices with many fields may not fit in one "
        "answer.",
        not_whole=answer_unreadable(),
    )
    return read_answer(answer, template_fields)


async def answer_of_the_model(
    db: AsyncSession,
    person: Person,
    asking: Awaitable[tuple[Any, Usage]],
    message: str,
    *,
    cut: str,
    not_whole: PlanRefused,
) -> Any:
    """What the model answered `asking`, still to be judged. The tokens are booked as soon as
    it has answered, before anything that can still refuse the plan. Provider text goes
    nowhere: it can quote the person's."""
    await end_read_transaction(db)
    try:
        answer, usage = await asking
    except AIError as exc:
        logger.error("ai_devices_draft_failed", extra={"error_class": type(exc).__name__})
        await usage_repo.record_failed_usage(db, person.id, usage_repo.usage_of(exc))
        raise _model_failure(exc, cut, not_whole) from exc
    await usage_repo.record_usage(
        db, person.id, usage, fallback_text=message + json.dumps(answer, default=str)
    )
    return answer


def _model_failure(exc: AIError, cut: str, not_whole: PlanRefused) -> Exception:
    if isinstance(exc, AIProviderUnavailableError):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, AI_PROVIDER_UNREACHABLE_DETAIL)
    if isinstance(exc, AIReplyCutError):
        return PlanRefused(502, "answer_cut", cut)
    if isinstance(exc, AIReplyNotWholeError):
        return not_whole
    return PlanRefused(
        502, "assistant_failed", "The assistant did not answer, so nothing was made. Try again."
    )


# --- The rehearsal ----------------------------------------------------------------------


async def rehearse_and_store(
    db: AsyncSession,
    person: Person,
    basis: Basis,
    rows: list[dict[str, Any]],
    explanation: str,
    masked_lines: list[int],
) -> DevicePlan:
    await end_read_transaction(db)
    sent, topology_type, new_template = accepted_rows(rows), basis.topology_type, None
    if basis.template_id is None:
        new_template = basis.template
        planned = PlannedTemplate.read(new_template)
        reasons = await rehearse_template(person.token, planned, sent, topology_type)
    else:
        name = basis.template["name"]
        reasons = await rehearse_devices(person.token, sent, name, topology_type)
    rows = with_refusals(rows, reasons)
    new_groups = planned_groups(basis.groups, rows) if basis.groups else None
    plan = DevicePlan(
        person_id=person.id,
        person_name=person.name,
        from_plan_id=basis.from_plan_id,
        template_id=basis.template_id,
        template_name=basis.template["name"],
        template_updated_at=basis.template["updated_at"] if new_template is None else None,
        new_template=new_template,
        new_groups=new_groups,
        topology_type=topology_type,
        fields=[asdict(field) for field in basis.fields],
        rows=rows,
        explanation=explanation,
        masked_lines=masked_lines,
        source_table=basis.source_table,
        device_count=len(rows),
        refused_count=len(rows) - len(accepted_rows(rows)),
        group_count=len(new_groups or ()),
        state=OPEN,
    )
    plan.fingerprint = fingerprint(content_of(plan))
    return await store.insert(db, plan)


def content_of(plan: DevicePlan) -> PlanContent:
    """What the plan is, as its fingerprint covers it."""
    shown = {field.name: getattr(plan, field.name) for field in fields(PlanContent)}
    shown["template_id"] = str(plan.template_id) if plan.template_id else None
    shown["from_plan_id"] = str(plan.from_plan_id) if plan.from_plan_id else None
    return PlanContent(**shown)


# --- Confirming ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Writes:
    """How many of each kind of thing a confirm creates."""

    template: int
    devices: int
    groups: int


def writes_of(plan: DevicePlan) -> Writes:
    return Writes(
        template=0 if plan.new_template is None else 1,
        devices=len(accepted_rows(plan.rows)),
        groups=len(plan.new_groups or ()),
    )


def _refuse_unless_all_was_shown(plan: DevicePlan, shown: Writes | None) -> None:
    """A page that knows only devices would open a plan that writes more, show its devices, and
    confirm the rest unseen. So such a plan is written only for a confirm that names all of
    it. A plan of devices alone needs no count, and a wrong one refuses it too."""
    writes = writes_of(plan)
    is_devices_alone = writes == Writes(template=0, devices=writes.devices, groups=0)
    if shown == writes or (shown is None and is_devices_alone):
        return
    raise PlanRefused(
        409,
        "not_all_shown",
        f"This plan creates {_counted(writes)}, and the page that confirmed it did not say so. "
        "Nothing was created.",
    )


def _counted(writes: Writes) -> str:
    counts = [
        (writes.template, "new template"),
        (writes.devices, "device"),
        (writes.groups, "device group"),
    ]
    parts = [f"{count} {name}{'' if count == 1 else 's'}" for count, name in counts if count]
    if len(parts) > 2:
        return f"{', '.join(parts[:-1])}, and {parts[-1]}"
    return " and ".join(parts)


async def confirm(
    db: AsyncSession,
    person: Person,
    plan_id: uuid.UUID,
    *,
    shown_fingerprint: str,
    for_all: Mapping[str, str],
    for_row: Mapping[str, Mapping[str, str]],
    shown_writes: Writes | None = None,
) -> tuple[DevicePlan, Results | None]:
    """Write exactly the plan whose fingerprint was shown, once.

    In order: the fingerprint, the counts, the stored template or the new one's driver again,
    the passwords, the mark of the first step (a compare-and-swap, committed), its import, the
    results. In a plan that creates its template the devices' step is the second: it is marked
    and sent only after the template was read back as it was reviewed. The groups' steps come
    last (`write_groups`), after the template was read once more. A confirm of a plan that is
    confirmed already sends nothing and answers what became of it.
    """
    plan = await own_plan(db, plan_id, person)
    if shown_fingerprint != fingerprint(content_of(plan)):
        raise PlanRefused(
            409,
            "another_plan",
            "This is not the plan that was shown. Nothing was created. Open the plan again.",
        )
    _refuse_unless_all_was_shown(plan, shown_writes)
    if plan.state != OPEN:
        return plan, await settle(db, plan, person)
    await end_read_transaction(db)
    await refuse_if_changed(person, plan)
    rows, creates_template = plan.rows, plan.new_template is not None
    if not accepted_rows(rows) and not creates_template:
        raise PlanRefused(
            409,
            "nothing_to_create",
            "The inventory refused every device of this plan, so there is nothing to create.",
        )
    items = confirmed_items(rows, plan.template_name, plan.topology_type, for_all, for_row)
    step, seconds = DEVICES, _devices_seconds(plan)
    if creates_template:
        # What is read after its request belongs to the step.
        step, seconds = TEMPLATE, inventory.IMPORT_TIMEOUT_SECONDS + SETTLE_DEADLINE_SECONDS
    deadline = await store.mark_confirmed(
        db, plan.id, person.id, person.name, step, seconds=seconds
    )
    if deadline is None:
        plan = await own_plan(db, plan_id, person)
        return plan, await settle(db, plan, person)
    if creates_template:
        plan, deadline, template = await _write_template(
            db, person, plan, deadline, has_devices=bool(items)
        )
        if deadline is None:
            return plan, store.results_now(plan)
    else:
        template = inventory.TemplateRead(plan.template_id, plan.template_updated_at)
    plan, because = await _write_devices(db, person, plan, items, template, deadline), None
    if creates_template:
        plan, because = await _tell_of_a_changed_template(db, person, plan)
    if plan.new_groups:
        plan = await write_groups(db, person, plan, because)
        return plan, store.results_now(plan)
    return plan, await settle(db, plan, person)


def _devices_seconds(plan: DevicePlan) -> float:
    """The time of the devices' step: its import, and where groups follow what is read before the
    first of them is marked, which is the devices that had no answer, the template, and the ids."""
    reads = 3 if plan.new_groups else 0
    return inventory.IMPORT_TIMEOUT_SECONDS + reads * SETTLE_DEADLINE_SECONDS


async def refuse_if_changed(person: Person, plan: DevicePlan) -> None:
    """What the plan stands on, read again: the stored template, or the driver of a new one,
    which the import finds by its name."""
    if plan.new_template is None:
        template = await _template_of(person, plan, plan.template_id)
        shown = (plan.template_name, plan.template_updated_at)
        if (template["name"], template["updated_at"]) != shown:
            raise _template_changed(plan)
        return
    planned = PlannedTemplate.read(plan.new_template)
    driver = await inventory.read_driver(person.token, planned.driver_id)
    if driver is None or driver.name != planned.driver_name:
        raise PlanRefused(
            409,
            "driver_changed",
            f"The driver '{planned.driver_name}' was renamed or deleted since this plan was "
            "made. Nothing was created. Pick a driver and plan the template again.",
        )
    if driver.connection_type == HYPERVISOR_DRIVER:
        raise PlanRefused(
            409,
            "driver_changed",
            f"The driver '{planned.driver_name}' runs a hypervisor and no device since it was "
            "changed. Nothing was created. Pick a driver and plan the template again.",
        )


async def _write_template(
    db: AsyncSession, person: Person, plan: DevicePlan, deadline: float, *, has_devices: bool
) -> tuple[DevicePlan, float | None, inventory.TemplateRead | None]:
    """The template's step, which is marked as sent: its import, its end stored, and the
    template read back, which alone says whether anything may be made on it. Then the mark of
    the devices' step, whose deadline it returns with the template as it was read back, or
    None when no step follows: the plan is done then, and every row has its result."""
    await end_read_transaction(db)
    row, rows = import_row(PlannedTemplate.read(plan.new_template)), plan.rows
    end = await inventory.send_template_import(person.token, row, deadline=deadline)
    step_end, problem = end_of_import(row["name"], end), None
    if has_changed_existing(step_end):
        logger.error("device_plan_changed_existing_template", extra={"plan_id": str(plan.id)})
        problem = (
            "The inventory changed a template that existed already instead of refusing its "
            f"name: {row['name']}. Check it, and tell whoever runs this HERD."
        )
    ends = {TEMPLATE: step_end}
    plan = await store.store_results(db, plan.id, {}, problem, ends=ends, steps_follow=True)
    await end_read_transaction(db)
    step_end, found = await _look_for_template(plan, person)
    because, ends = why_no_device(step_end), {TEMPLATE: step_end}
    if because is not None or not has_devices:
        results = results_of_stopped(rows, devices_sent=False, because=because)
        return await store.store_results(db, plan.id, results, ends=ends), None, None
    # The template's id is stored before the devices are sent: whoever settles them needs it.
    await store.store_results(db, plan.id, {}, ends=ends, steps_follow=True)
    follows = await store.mark_step(db, plan.id, DEVICES, seconds=_devices_seconds(plan))
    if follows is None:
        # The template took all of its time, and a reader closed the plan.
        plan = await own_plan(db, plan.id, person)
        await settle(db, plan, person)
        return plan, None, None
    return plan, follows, inventory.TemplateRead(found.id, found.answer["updated_at"])


async def _write_devices(
    db: AsyncSession,
    person: Person,
    plan: DevicePlan,
    items: list[dict[str, Any]],
    template: inventory.TemplateRead,
    deadline: float,
) -> DevicePlan:
    """The devices' step, which is marked as sent: its import on `template`, which refuses each
    row once the template is not as it was read, and what became of it stored. Where groups
    follow, the devices that had no answer are looked for at once: only one that was created can
    be in a group."""
    await end_read_transaction(db)
    rows, groups_follow = plan.rows, bool(plan.new_groups)
    end = await inventory.send_import(
        person.token, items, dry_run=False, template=template, deadline=deadline
    )
    step_end, results = results_of_import(rows, end)
    changed = changed_names(rows, results)
    problem = None
    if changed:
        logger.error(
            "device_plan_changed_existing_devices",
            extra={"plan_id": str(plan.id), "rows": len(changed)},
        )
        problem = (
            "The inventory changed devices that existed already instead of refusing their "
            f"names: {named(changed)}. Check them, and tell whoever runs this HERD."
        )
    ends = {DEVICES: step_end}
    plan = await store.store_results(
        db, plan.id, results, problem, ends=ends, steps_follow=groups_follow
    )
    if not groups_follow or not _is_any_not_known(results):
        return plan
    await end_read_transaction(db)
    learned, looked_up_to = await _look_up(plan, results, person)
    return await store.store_results(
        db, plan.id, learned, looked_up_to=looked_up_to, steps_follow=True
    )


async def _tell_of_a_changed_template(
    db: AsyncSession, person: Person, plan: DevicePlan
) -> tuple[DevicePlan, str | None]:
    """The devices' import refuses a row once the template is not as it was read back. This says
    it of the new template itself, also where somebody changed it after the last row and no row
    was refused: it is read once more by its id, and where it is not as it was read back, or
    cannot be read, the plan says so. Beside the plan: why no group is created for the devices
    then."""
    await end_read_transaction(db)
    plan_id, groups_follow = str(plan.id), bool(plan.new_groups)
    try:
        async with asyncio.timeout(SETTLE_DEADLINE_SECONDS):
            template = await inventory.read_template(person.token, stored_template_id(plan))
    except (PlanRefused, TimeoutError) as exc:
        failure = type(exc.__cause__ or exc).__name__
        logger.warning(
            "device_plan_template_not_checked", extra={"plan_id": plan_id, "error_class": failure}
        )
        problem, because = TEMPLATE_NOT_CHECKED_TEXT, TEMPLATE_UNREAD_NO_GROUP_TEXT
    else:
        if template is not None and is_untouched(PlannedTemplate.read(plan.new_template), template):
            return plan, None
        logger.warning("device_plan_template_changed_meanwhile", extra={"plan_id": plan_id})
        problem, because = TEMPLATE_CHANGED_MEANWHILE_TEXT, TEMPLATE_CHANGED_NO_GROUP_TEXT
    plan = await store.store_results(db, plan.id, {}, problem, steps_follow=groups_follow)
    return plan, because


async def own_plan(db: AsyncSession, plan_id: uuid.UUID, person: Person) -> DevicePlan:
    return _found(await store.own(db, plan_id, person.id))


def _found(plan: DevicePlan | None) -> DevicePlan:
    if plan is None:
        raise PlanRefused(
            404,
            "plan_not_found",
            "There is no such plan. A plan that nobody confirms is deleted after "
            f"{store.OPEN_PLAN_HOURS} hours.",
        )
    return plan


async def _template_of(person: Person, plan: DevicePlan, template_id: uuid.UUID) -> dict[str, Any]:
    template = await inventory.read_template(person.token, template_id)
    if template is None:
        raise PlanRefused(
            409,
            "template_gone",
            f"The template '{plan.template_name}' was deleted since this plan was made. "
            "Nothing was created.",
        )
    return template


def _template_changed(plan: DevicePlan) -> PlanRefused:
    can_be_refined = plan.source_table is None and plan.new_template is None
    return PlanRefused(
        409,
        "template_changed",
        f"The template '{plan.template_name}' was changed since this plan was made. Nothing "
        f"was created. {'Refine the plan or draft' if can_be_refined else 'Draft'} it again.",
    )


# --- Reading, and settling what is not known ------------------------------------------------


async def open_plan(
    db: AsyncSession, person: Person, plan_id: uuid.UUID
) -> tuple[DevicePlan, Results | None]:
    plan = _found(await store.readable(db, plan_id, person.id))
    return plan, await settle(db, plan, person)


async def settle(db: AsyncSession, plan: DevicePlan, person: Person) -> Results | None:
    """What became of the plan's rows, after reading in inventory the name of each that is
    not known yet, the new template's too, and the groups' and their members', and storing what
    was learned. None while the plan is open or its confirm may still be writing; one that
    stopped is closed first. It only reads, and sends no step that was left.

    The first read of a plan whose confirm stopped also writes when it was done, which no confirm
    lived to write, whether or not anything was left to learn."""
    plan = await store.close_if_stopped(db, plan)
    results = store.results_now(plan)
    if results is None:
        return None
    is_row_open = _is_any_not_known(results)
    template = None if plan.new_template is None else read_steps(plan.steps).get(TEMPLATE)
    is_template_open = template is not None and is_to_be_read(template.end)
    await end_read_transaction(db)
    learned, looked_up_to, ends = results, plan.looked_up_to, {}
    if is_template_open:
        found, _ = await _look_for_template(plan, person)
        ends = {} if found == template.end else {TEMPLATE: found}
    if is_row_open:
        learned, looked_up_to = await _look_up(plan, results, person)
    ends |= await look_again(plan, person)
    is_news = learned != results or looked_up_to != plan.looked_up_to or bool(ends)
    if is_news or plan.finished_at is None:
        plan = await store.store_results(db, plan.id, learned, looked_up_to=looked_up_to, ends=ends)
    return store.results_now(plan)


def _is_any_not_known(results: Results) -> bool:
    return any(result.outcome is RowOutcome.NOT_KNOWN for result in results.values())


async def _look_for_template(
    plan: DevicePlan, person: Person
) -> tuple[StepEnd, FoundTemplate | None]:
    """What is known of the plan's own template, after reading its name where that can still say
    more, and the template that was read. One that cannot be read leaves it as it was."""
    step = read_steps(plan.steps)[TEMPLATE]
    if not is_to_be_read(step.end):
        return step.end, None
    planned = PlannedTemplate.read(plan.new_template)
    try:
        found = await _find_template(person, planned.name)
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        logger.warning("device_plan_template_not_read", extra={"error_class": type(exc).__name__})
        return step.end, None
    return settled_template(planned, step.end, found, plan.confirmed_by, step.sent_at), found


async def _find_template(person: Person, name: str) -> FoundTemplate | None:
    """`inventory.find_template` within one opening's time."""
    async with (
        asyncio.timeout(SETTLE_DEADLINE_SECONDS),
        httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
    ):
        return await inventory.find_template(client, person.token, name)


async def _look_up(plan: DevicePlan, results: Results, person: Person) -> tuple[Results, int]:
    """The results with the rows that are not known read again, and the number of the last row
    whose name was asked for.

    First the template's devices created since they were sent, which finds all the plan made in
    a request or two; then one name after the other, from the row after the one the last
    opening stopped at, so every row is reached in the end. The first name that cannot be
    read ends it: the rows after it stay as they are.
    """
    learned = dict(results)
    step = read_steps(plan.steps).get(DEVICES)
    # Confirmed before steps were recorded: the devices were sent at once.
    sent_at = step.sent_at if step else in_utc(plan.confirmed_at)
    unknown = [r for r in plan.rows if results[r["number"]].outcome is RowOutcome.NOT_KNOWN]
    begin = asked_to = plan.looked_up_to
    in_turn = [r for r in unknown if r["number"] > begin]
    in_turn += [r for r in unknown if r["number"] <= begin]

    def learn(row: dict[str, Any], found: FoundDevice | None) -> None:
        number = row["number"]
        learned[number] = settled(row["name"], results[number], found, plan.confirmed_by, sent_at)

    try:
        async with (
            asyncio.timeout(SETTLE_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
        ):
            listed = await _created_since(client, plan, person, sent_at)
            for row in unknown:
                if row["name"] in listed:
                    learn(row, listed[row["name"]])
            for row in in_turn:
                if row["name"] in listed:
                    continue
                asked_to = row["number"]
                learn(row, await inventory.find_device(client, person.token, row["name"]))
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        logger.warning("device_plan_not_settled", extra={"error_class": type(exc).__name__})
    return learned, asked_to


async def _created_since(
    client: httpx.AsyncClient, plan: DevicePlan, person: Person, since: datetime
) -> dict[str, FoundDevice]:
    """The template's devices `since` then, or none when they cannot be listed: each name is
    then read by itself."""
    try:
        return await inventory.devices_since(client, person.token, stored_template_id(plan), since)
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        logger.warning("device_plan_devices_not_listed", extra={"error_class": type(exc).__name__})
        return {}
