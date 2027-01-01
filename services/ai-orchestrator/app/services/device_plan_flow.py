"""The steps of drafting, refining, confirming, and reading a plan of devices, in their
order (ADR 0020, issue #2592). Drafting one from a table is in `device_plan_table_flow.py`.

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
    Results,
    RowOutcome,
    changed_names,
    in_utc,
    is_database_failure,
    read_report,
    refusal_reason,
    results_of_import,
    settled,
)
from app.services.device_plan_steps import DEVICES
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
            "This plan is not confirmed, or its devices are still being written.",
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
    shown["template_id"] = str(plan.template_id)
    shown["from_plan_id"] = str(plan.from_plan_id) if plan.from_plan_id else None
    return PlanContent(**shown)


async def _rehearse(
    person: Person, rows: list[dict[str, Any]], template_name: str, topology_type: str
) -> dict[int, str]:
    """Inventory's own dry run of the rows: the reason of each row it refused. PlanRefused
    when it did not judge the rows, or said that it would change a device."""
    items = rehearsal_items(rows, template_name, topology_type)
    end = await inventory.send_import(person.token, items, dry_run=True)
    outcome = outcome_of(end)
    if outcome is Outcome.REFUSED:
        raise _not_checked(_why_refused(end))
    if outcome is not Outcome.DONE:
        raise _not_checked("The inventory did not answer.")
    try:
        body = read_json_body(end, expect=dict)
        report = read_report(body, [row["name"] for row in rows], dry_run=True)
    except UpstreamBodyUnusable as exc:
        logger.warning("device_plan_rehearsal_unusable", extra={"reason": exc.reason})
        raise _not_checked("The inventory's answer could not be read.") from exc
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


def _why_refused(resp: httpx.Response) -> str:
    if resp.status_code == status.HTTP_401_UNAUTHORIZED:
        return "Your sign-in ended before the check."
    reason = refusal_reason(resp)
    # `_not_checked` goes on with a sentence of its own, and most of inventory's have no period.
    end = "" if reason.rstrip().endswith((".", "!", "?")) else "."
    return f"The inventory refused the check: {reason.rstrip()}{end}"


def _not_checked(why: str) -> PlanRefused:
    return PlanRefused(
        502,
        "list_not_checked",
        f"{why} The list could not be checked, so no plan was made. Try again.",
    )


def _named(names: list[str]) -> str:
    rest = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return f"{', '.join(names[:5])}{rest}"


# --- Confirming ---------------------------------------------------------------------------


async def confirm(
    db: AsyncSession,
    person: Person,
    plan_id: uuid.UUID,
    *,
    shown_fingerprint: str,
    for_all: Mapping[str, str],
    for_row: Mapping[str, Mapping[str, str]],
) -> tuple[DevicePlan, Results | None]:
    """Write exactly the plan whose fingerprint was shown, once.

    In order: the fingerprint, the template again, the passwords, the mark of the one step
    (a compare-and-swap, committed), its import, the results. A confirm of a plan that is
    confirmed already sends nothing and answers what became of it.
    """
    plan = await _own_plan(db, plan_id, person)
    if shown_fingerprint != fingerprint(content_of(plan)):
        raise PlanRefused(
            409,
            "another_plan",
            "This is not the plan that was shown. Nothing was created. Open the plan again.",
        )
    if plan.state != OPEN:
        return plan, await settle(db, plan, person)
    await end_read_transaction(db)
    template = await _template_of(person, plan)
    if (template["name"], template["updated_at"]) != (plan.template_name, plan.template_updated_at):
        raise _template_changed(plan)
    rows = plan.rows
    if not accepted_rows(rows):
        raise PlanRefused(
            409,
            "nothing_to_create",
            "The inventory refused every device of this plan, so there is nothing to create.",
        )
    items = confirmed_items(rows, plan.template_name, plan.topology_type, for_all, for_row)
    # No step follows this one, so once its request has ended nothing is left to be sent.
    limit = inventory.IMPORT_TIMEOUT_SECONDS
    deadline = await store.mark_confirmed(
        db, plan.id, person.id, person.name, DEVICES, seconds=limit
    )
    if deadline is None:
        plan = await _own_plan(db, plan_id, person)
        return plan, await settle(db, plan, person)
    plan = await _write_devices(db, person, plan, items, deadline)
    return plan, await settle(db, plan, person)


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
    not known yet, and storing what was learned. None while the plan is open or its confirm
    may still be writing; one that stopped is closed first."""
    plan = await store.close_if_stopped(db, plan)
    results = store.results_now(plan)
    if results is None or not any(
        result.outcome is RowOutcome.NOT_KNOWN for result in results.values()
    ):
        return results
    await end_read_transaction(db)
    learned, looked_up_to = await _look_up(plan, results, person)
    if learned != results or looked_up_to != plan.looked_up_to or plan.finished_at is None:
        plan = await store.store_results(db, plan.id, learned, looked_up_to=looked_up_to)
    return store.results_now(plan)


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
