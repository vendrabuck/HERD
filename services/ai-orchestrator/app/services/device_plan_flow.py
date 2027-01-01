"""The steps of drafting, refining, confirming, and reading a plan, in their order (ADR 0020,
issues #2592 and #2622). Drafting one from a table is in `device_plan_table_flow.py`, and
planning a new template in `device_plan_template_flow.py`.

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
from collections.abc import Awaitable, Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any

import httpx
from fastapi import HTTPException, status
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body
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
from app.services.committer import Outcome, outcome_of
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
from app.services.device_plan_bodies import confirmed_items, rehearsal_items
from app.services.device_plan_results import (
    NOT_REHEARSED_TEXT,
    FoundDevice,
    ReportRow,
    Results,
    RowOutcome,
    StepEnd,
    changed_names,
    in_utc,
    is_database_failure,
    read_report,
    refusal_reason,
    results_of_import,
    results_of_stopped,
    settled,
)
from app.services.device_plan_steps import DEVICES, TEMPLATE, read_steps
from app.services.device_plan_template import PlannedTemplate, import_row
from app.services.device_plan_template_ends import (
    end_of_import,
    has_changed_existing,
    is_to_be_read,
    settled_template,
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
    """What a new plan is made on: the template as inventory answered it just now, the
    topology type, and the plan it comes from. Read before the model is asked: a booking of
    tokens that fails lets go of every row the session loaded (`usage_repo._book`)."""

    template_id: uuid.UUID
    template: Mapping[str, Any]
    fields: list[PlanField]
    topology_type: str
    from_plan_id: uuid.UUID | None = None
    # How the table was read and mapped, for a plan from one.
    source_table: dict[str, Any] | None = None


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
    template = await template_to_draft_on(person, template_id)
    basis = Basis(template_id, template, usable_template_fields(template), topology_type)
    shown, cut = masked_text(text)
    message = user_message(template["name"], basis.fields, shown)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(text))
    return await rehearse_and_store(db, person, basis, rows, explanation, cut)


async def template_to_draft_on(person: Person, template_id: uuid.UUID) -> dict[str, Any]:
    template = await inventory.read_template(person.token, template_id)
    if template is None:
        raise PlanRefused(404, "template_not_found", "This template does not exist any more.")
    return template


async def refine(
    db: AsyncSession, ai: AIClient, person: Person, plan_id: uuid.UUID, remark: str
) -> DevicePlan:
    """A new plan from a stored one and a remark. The stored one stays as it was."""
    plan = await _own_plan(db, plan_id, person)
    if plan.source_table is not None:
        raise PlanRefused(
            409,
            "made_from_a_table",
            "This plan was made from a table. Change the mapping or the table and draft it again.",
        )
    if plan.new_template is not None:
        raise PlanRefused(
            409,
            "plan_has_no_devices",
            "This plan creates a template and holds no devices, so there is nothing to refine. "
            "To change the template, plan it again.",
        )
    await usage_repo.enforce_quota(db, person.id)
    await end_read_transaction(db)
    basis, earlier = await _basis_of(person, plan), plan.rows
    shown, cut = masked_text(remark)
    message = user_message(basis.template["name"], basis.fields, shown, current_rows=earlier)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(remark, earlier))
    return await rehearse_and_store(db, person, basis, rows, explanation, cut)


async def again(db: AsyncSession, person: Person, plan_id: uuid.UUID) -> DevicePlan:
    """A new plan from the rows of a confirmed one that were refused or not tried, without
    the model."""
    plan = await _own_plan(db, plan_id, person)
    results = await settle(db, plan, person)
    if results is None:
        raise PlanRefused(
            409,
            "plan_not_finished",
            "This plan is not confirmed, or its devices are still being written."
            if plan.new_template is None
            else "This plan is not confirmed, or it is still being written.",
        )
    if plan.new_template is not None:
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
    basis = await _basis_of(person, plan)
    known = {field.key for field in model_fields(basis.fields)}
    if not all(set(row["values"]) <= known for row in left):
        raise _template_changed(plan)
    devices = [DraftedDevice(name=row["name"], values=row["values"]) for row in left]
    rows = plan_rows(devices, basis.fields, KnownText("", plan.rows))
    for row, before in zip(rows, left, strict=True):
        if "source" in before:
            row["source"] = before["source"]
    return await rehearse_and_store(db, person, basis, rows, "", [])


async def _basis_of(person: Person, plan: DevicePlan) -> Basis:
    template = await _template_of(person, plan)
    return Basis(
        plan.template_id,
        template,
        usable_template_fields(template),
        plan.topology_type,
        plan.id,
        plan.source_table,
    )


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
    reasons = await _rehearse(
        person, accepted_rows(rows), basis.template["name"], basis.topology_type
    )
    rows = with_refusals(rows, reasons)
    plan = DevicePlan(
        person_id=person.id,
        person_name=person.name,
        from_plan_id=basis.from_plan_id,
        template_id=basis.template_id,
        template_name=basis.template["name"],
        template_updated_at=basis.template["updated_at"],
        topology_type=basis.topology_type,
        fields=[asdict(field) for field in basis.fields],
        rows=rows,
        explanation=explanation,
        masked_lines=masked_lines,
        source_table=basis.source_table,
        device_count=len(rows),
        refused_count=len(rows) - len(accepted_rows(rows)),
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


async def _rehearse(
    person: Person, rows: list[dict[str, Any]], template_name: str, topology_type: str
) -> dict[int, str]:
    """Inventory's own dry run of the rows: the reason of each row it refused. PlanRefused
    when it did not judge the rows, or said that it would change a device."""
    items = rehearsal_items(rows, template_name, topology_type)
    end = await inventory.send_import(person.token, items, dry_run=True)
    [report] = rehearsed(end, "list", {None: [row["name"] for row in rows]})
    judged = list(zip(rows, report, strict=True))
    changed = [row["name"] for row, answer in judged if answer.action in ("update", "skip")]
    if changed:
        logger.error("device_plan_create_only_not_honored", extra={"rows": len(changed)})
        raise PlanRefused(
            502,
            "create_only_not_honored",
            "The inventory would change devices that exist instead of refusing their names: "
            f"{_named(changed)}. No plan was made and nothing was changed.",
        )
    return {
        row["number"]: NOT_REHEARSED_TEXT if is_database_failure(answer.reason) else answer.reason
        for row, answer in judged
        if answer.action == "reject"
    }


def rehearsed(
    end: httpx.Response | Exception, what: str, asked: Mapping[str | None, list[str]]
) -> list[list[ReportRow]]:
    """The reports a rehearsal answered, or PlanRefused when it did not judge the rows. `asked`
    holds the names of the rows by the part of the answer that reports them, None for the whole
    of it; `what` is what was to be checked, for the sentence."""
    outcome = outcome_of(end)
    if outcome is Outcome.REFUSED:
        raise not_checked(_why_refused(end), what)
    if outcome is not Outcome.DONE:
        raise not_checked("The inventory did not answer.", what)
    try:
        body = read_json_body(end, expect=dict)
        return [
            read_report(body if part is None else body.get(part), names, dry_run=True)
            for part, names in asked.items()
        ]
    except UpstreamBodyUnusable as exc:
        logger.warning("device_plan_rehearsal_unusable", extra={"reason": exc.reason})
        raise not_checked("The inventory's answer could not be read.", what) from exc


def _why_refused(resp: httpx.Response) -> str:
    if resp.status_code == status.HTTP_401_UNAUTHORIZED:
        return "Your sign-in ended before the check."
    reason = refusal_reason(resp)
    # `not_checked` goes on with a sentence of its own, and most of inventory's have no period.
    end = "" if reason.rstrip().endswith((".", "!", "?")) else "."
    return f"The inventory refused the check: {reason.rstrip()}{end}"


def not_checked(why: str, what: str) -> PlanRefused:
    return PlanRefused(
        502,
        "list_not_checked",
        f"{why} The {what} could not be checked, so no plan was made. Try again.",
    )


def _named(names: list[str]) -> str:
    rest = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return f"{', '.join(names[:5])}{rest}"


# --- Confirming ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Writes:
    """How many of each kind of thing a confirm creates."""

    template: int
    devices: int
    groups: int


def writes_of(plan: DevicePlan) -> Writes:
    template = 0 if plan.new_template is None else 1
    return Writes(template=template, devices=len(accepted_rows(plan.rows)), groups=0)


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
    counts = [(writes.template, "new template"), (writes.devices, "device")]
    return " and ".join(
        f"{count} {name}{'' if count == 1 else 's'}" for count, name in counts if count
    )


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
    results. A confirm of a plan that is confirmed already sends nothing and answers what
    became of it.
    """
    plan = await _own_plan(db, plan_id, person)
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
    await _refuse_if_changed(person, plan)
    rows, creates_template = plan.rows, plan.new_template is not None
    if not accepted_rows(rows) and not creates_template:
        raise PlanRefused(
            409,
            "nothing_to_create",
            "The inventory refused every device of this plan, so there is nothing to create.",
        )
    items = confirmed_items(rows, plan.template_name, plan.topology_type, for_all, for_row)
    step, seconds = DEVICES, inventory.IMPORT_TIMEOUT_SECONDS
    if creates_template:
        # What is read after its request belongs to the step.
        step, seconds = TEMPLATE, seconds + SETTLE_DEADLINE_SECONDS
    deadline = await store.mark_confirmed(
        db, plan.id, person.id, person.name, step, seconds=seconds
    )
    if deadline is None:
        plan = await _own_plan(db, plan_id, person)
        return plan, await settle(db, plan, person)
    if creates_template:
        plan = await _write_template(db, person, plan, deadline)
        return plan, store.results_now(plan)
    plan = await _write_devices(db, person, plan, items, deadline)
    return plan, await settle(db, plan, person)


async def _refuse_if_changed(person: Person, plan: DevicePlan) -> None:
    """What the plan stands on, read again: the stored template, or the driver of a new one,
    which the import finds by its name."""
    if plan.new_template is None:
        template = await _template_of(person, plan)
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


async def _write_template(
    db: AsyncSession, person: Person, plan: DevicePlan, deadline: float
) -> DevicePlan:
    """The template's step, which is marked as sent: its import, its end stored, and the
    template read back, which alone says whether anything may be made on it."""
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
    step_end = await _look_for_template(plan, person)
    # No step follows, so every row gets its result here.
    results = results_of_stopped(rows, devices_sent=False, because=why_no_device(step_end))
    return await store.store_results(db, plan.id, results, ends={TEMPLATE: step_end})


async def _write_devices(
    db: AsyncSession,
    person: Person,
    plan: DevicePlan,
    items: list[dict[str, Any]],
    deadline: float,
) -> DevicePlan:
    """The devices' step, which is marked as sent: its import, and what became of it stored."""
    await end_read_transaction(db)
    rows = plan.rows
    end = await inventory.send_import(person.token, items, dry_run=False, deadline=deadline)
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
            f"names: {_named(changed)}. Check them, and tell whoever runs this HERD."
        )
    return await store.store_results(db, plan.id, results, problem, ends={DEVICES: step_end})


async def _own_plan(db: AsyncSession, plan_id: uuid.UUID, person: Person) -> DevicePlan:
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


async def _template_of(person: Person, plan: DevicePlan) -> dict[str, Any]:
    template = await inventory.read_template(person.token, plan.template_id)
    if template is None:
        raise PlanRefused(
            409,
            "template_gone",
            f"The template '{plan.template_name}' was deleted since this plan was made. "
            "Nothing was created.",
        )
    return template


def _template_changed(plan: DevicePlan) -> PlanRefused:
    return PlanRefused(
        409,
        "template_changed",
        f"The template '{plan.template_name}' was changed since this plan was made. Nothing "
        f"was created. {'Draft' if plan.source_table else 'Refine the plan or draft'} it again.",
    )


# --- Reading, and settling what is not known ------------------------------------------------


async def open_plan(
    db: AsyncSession, person: Person, plan_id: uuid.UUID
) -> tuple[DevicePlan, Results | None]:
    plan = _found(await store.readable(db, plan_id, person.id))
    return plan, await settle(db, plan, person)


async def settle(db: AsyncSession, plan: DevicePlan, person: Person) -> Results | None:
    """What became of the plan's rows, after reading in inventory the name of each that is
    not known yet, the new template's too, and storing what was learned. None while the plan is
    open or its confirm may still be writing; one that stopped is closed first.

    The first read of a plan whose confirm stopped also writes when it was done, which no confirm
    lived to write, whether or not anything was left to learn."""
    plan = await store.close_if_stopped(db, plan)
    results = store.results_now(plan)
    if results is None:
        return None
    is_row_open = any(result.outcome is RowOutcome.NOT_KNOWN for result in results.values())
    template = None if plan.new_template is None else read_steps(plan.steps).get(TEMPLATE)
    is_template_open = template is not None and is_to_be_read(template.end)
    if not is_row_open and not is_template_open and plan.finished_at is not None:
        return results
    await end_read_transaction(db)
    learned, looked_up_to, ends = results, plan.looked_up_to, None
    if is_template_open:
        ends = {TEMPLATE: await _look_for_template(plan, person)}
    if is_row_open:
        learned, looked_up_to = await _look_up(plan, results, person)
    is_news = learned != results or looked_up_to != plan.looked_up_to
    is_news = is_news or (ends is not None and ends[TEMPLATE] != template.end)
    if is_news or plan.finished_at is None:
        plan = await store.store_results(db, plan.id, learned, looked_up_to=looked_up_to, ends=ends)
    return store.results_now(plan)


async def _look_for_template(plan: DevicePlan, person: Person) -> StepEnd:
    """What is known of the plan's own template, after reading its name where that can still say
    more. One that cannot be read leaves it as it was."""
    step = read_steps(plan.steps)[TEMPLATE]
    if not is_to_be_read(step.end):
        return step.end
    planned = PlannedTemplate.read(plan.new_template)
    try:
        async with (
            asyncio.timeout(SETTLE_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
        ):
            found = await inventory.find_template(client, person.token, planned.name)
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        logger.warning("device_plan_template_not_read", extra={"error_class": type(exc).__name__})
        return step.end
    return settled_template(planned, step.end, found, plan.confirmed_by, step.sent_at)


async def _look_up(plan: DevicePlan, results: Results, person: Person) -> tuple[Results, int]:
    """The results with the rows that are not known read again, and the number of the last row
    whose name was asked for.

    First the template's devices created since the confirm, which finds all the plan made in
    a request or two; then one name after the other, from the row after the one the last
    opening stopped at, so every row is reached in the end. The first name that cannot be
    read ends it: the rows after it stay as they are.
    """
    learned = dict(results)
    confirmed_at = in_utc(plan.confirmed_at)
    unknown = [r for r in plan.rows if results[r["number"]].outcome is RowOutcome.NOT_KNOWN]
    begin = asked_to = plan.looked_up_to
    in_turn = [r for r in unknown if r["number"] > begin]
    in_turn += [r for r in unknown if r["number"] <= begin]

    def learn(row: dict[str, Any], found: FoundDevice | None) -> None:
        number = row["number"]
        learned[number] = settled(
            row["name"], results[number], found, plan.confirmed_by, confirmed_at
        )

    try:
        async with (
            asyncio.timeout(SETTLE_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
        ):
            listed = await _created_since(client, plan, person, confirmed_at)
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
    client: httpx.AsyncClient, plan: DevicePlan, person: Person, confirmed_at: datetime
) -> dict[str, FoundDevice]:
    """The template's devices since the confirm, or none when they cannot be listed: each
    name is then read by itself."""
    try:
        return await inventory.devices_since(client, person.token, plan.template_id, confirmed_at)
    except (httpx.HTTPError, UpstreamBodyUnusable) as exc:
        logger.warning("device_plan_devices_not_listed", extra={"error_class": type(exc).__name__})
        return {}
