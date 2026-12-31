"""The steps of drafting, refining, confirming, and reading a plan of devices, in their
order (ADR 0020, issue #2592).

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
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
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
    template = await inventory.read_template(person.token, template_id)
    if template is None:
        raise PlanRefused(404, "template_not_found", "This template does not exist any more.")
    basis = Basis(template_id, template, usable_template_fields(template), topology_type)
    shown, cut = masked_text(text)
    message = user_message(template["name"], basis.fields, shown)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(text))
    return await _rehearse_and_store(db, person, basis, rows, explanation, cut)


async def refine(
    db: AsyncSession, ai: AIClient, person: Person, plan_id: uuid.UUID, remark: str
) -> DevicePlan:
    """A new plan from a stored one and a remark. The stored one stays as it was."""
    plan = await _own_plan(db, plan_id, person)
    await usage_repo.enforce_quota(db, person.id)
    await end_read_transaction(db)
    basis, earlier = await _basis_of(person, plan), plan.rows
    shown, cut = masked_text(remark)
    message = user_message(basis.template["name"], basis.fields, shown, current_rows=earlier)
    devices, explanation = await _ask_for_rows(db, ai, person, basis.fields, message)
    rows = plan_rows(devices, basis.fields, KnownText(remark, earlier))
    return await _rehearse_and_store(db, person, basis, rows, explanation, cut)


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
        DraftedDevice(name=row["name"], values=row["values"])
        for row in plan.rows
        if results[row["number"]].outcome in (RowOutcome.REFUSED, RowOutcome.NOT_TRIED)
    ]
    if not left:
        raise PlanRefused(409, "nothing_left", "No device of this plan was refused or not tried.")
    await end_read_transaction(db)
    basis = await _basis_of(person, plan)
    known = {field.key for field in model_fields(basis.fields)}
    if not all(set(device.values) <= known for device in left):
        raise _template_changed(plan)
    rows = plan_rows(left, basis.fields, KnownText("", plan.rows))
    return await _rehearse_and_store(db, person, basis, rows, "", [])


async def _basis_of(person: Person, plan: DevicePlan) -> Basis:
    template = await _template_of(person, plan)
    return Basis(
        plan.template_id, template, usable_template_fields(template), plan.topology_type, plan.id
    )


async def _ask_for_rows(
    db: AsyncSession,
    ai: AIClient,
    person: Person,
    template_fields: list[PlanField],
    message: str,
) -> tuple[list[DraftedDevice], str]:
    """One structured call and its rows. The tokens are booked as soon as the model has
    answered, before anything that can still refuse the plan. Provider text goes nowhere:
    it can quote the person's."""
    await end_read_transaction(db)
    try:
        answer, usage = await ai.draft_devices(
            message=message, tool=build_draft_tool(template_fields)
        )
    except AIError as exc:
        logger.error("ai_devices_draft_failed", extra={"error_class": type(exc).__name__})
        await usage_repo.record_failed_usage(db, person.id, usage_repo.usage_of(exc))
        raise _model_failure(exc) from exc
    await usage_repo.record_usage(
        db, person.id, usage, fallback_text=message + json.dumps(answer, default=str)
    )
    return read_answer(answer, template_fields)


def _model_failure(exc: AIError) -> Exception:
    if isinstance(exc, AIProviderUnavailableError):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, AI_PROVIDER_UNREACHABLE_DETAIL)
    if isinstance(exc, AIReplyCutError):
        return PlanRefused(
            502,
            "answer_cut",
            "The assistant's answer was too long and was cut off, so no plan was made. "
            f"Draft a shorter list: {MAX_DEVICES} devices with many fields may not fit in one "
            "answer.",
        )
    if isinstance(exc, AIReplyNotWholeError):
        return answer_unreadable()
    return PlanRefused(
        502, "assistant_failed", "The assistant did not answer, so no plan was made. Try again."
    )


# --- The rehearsal ----------------------------------------------------------------------


async def _rehearse_and_store(
    db: AsyncSession,
    person: Person,
    basis: Basis,
    rows: list[dict[str, Any]],
    explanation: str,
    masked_lines: list[int],
) -> DevicePlan:
    await end_read_transaction(db)
    reasons = await _rehearse(person, rows, basis.template["name"], basis.topology_type)
    plan = DevicePlan(
        person_id=person.id,
        person_name=person.name,
        from_plan_id=basis.from_plan_id,
        template_id=basis.template_id,
        template_name=basis.template["name"],
        template_updated_at=basis.template["updated_at"],
        topology_type=basis.topology_type,
        fields=[asdict(field) for field in basis.fields],
        rows=with_refusals(rows, reasons),
        explanation=explanation,
        masked_lines=masked_lines,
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
        report = read_report(end, [row["name"] for row in rows], dry_run=True)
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
    return f"The inventory refused the check: {refusal_reason(resp)}"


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

    In order: the fingerprint, the template again, the passwords, the mark (a
    compare-and-swap, committed), one import, the results. A confirm of a plan that is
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
    confirmed_at = await store.mark_confirmed(db, plan.id, person.id, person.name)
    if confirmed_at is None:
        plan = await _own_plan(db, plan_id, person)
        return plan, await settle(db, plan, person)

    end = await inventory.send_import(person.token, items, dry_run=False)
    results = results_of_import(rows, end)
    changed = changed_names(rows, results)
    problem = None
    if changed:
        logger.error(
            "device_plan_changed_existing_devices",
            extra={"plan_id": str(plan_id), "rows": len(changed)},
        )
        problem = (
            "The inventory changed devices that existed already instead of refusing their "
            f"names: {_named(changed)}. Check them, and tell whoever runs this HERD."
        )
    plan = await store.store_results(db, plan_id, results, problem)
    return plan, await settle(db, plan, person)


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
        "was created. Refine the plan or draft it again.",
    )


# --- Reading, and settling what is not known ------------------------------------------------


async def open_plan(
    db: AsyncSession, person: Person, plan_id: uuid.UUID
) -> tuple[DevicePlan, Results | None]:
    plan = _found(await store.readable(db, plan_id, person.id))
    return plan, await settle(db, plan, person)


async def settle(db: AsyncSession, plan: DevicePlan, person: Person) -> Results | None:
    """What became of the plan's rows, after reading in inventory the name of each that is
    not known yet, and storing what was learned. None while the plan is open or its import
    may still be running."""
    results = store.results_now(plan)
    if results is None or not any(
        result.outcome is RowOutcome.NOT_KNOWN for result in results.values()
    ):
        return results
    await end_read_transaction(db)
    learned = await _look_up(plan, results, person)
    if learned != results or plan.results is None:
        plan = await store.store_results(db, plan.id, learned)
    return store.results_now(plan)


async def _look_up(plan: DevicePlan, results: Results, person: Person) -> Results:
    """The results with each row that is not known read again, one name after the other. The
    first read that fails ends it: the rows after it stay as they are."""
    learned = dict(results)
    confirmed_at = in_utc(plan.confirmed_at)
    try:
        async with (
            asyncio.timeout(SETTLE_DEADLINE_SECONDS),
            httpx.AsyncClient(timeout=inventory.READ_TIMEOUT_SECONDS) as client,
        ):
            for row in plan.rows:
                before = learned[row["number"]]
                if before.outcome is not RowOutcome.NOT_KNOWN:
                    continue
                found = await inventory.find_device(client, person.token, row["name"])
                learned[row["number"]] = settled(
                    row["name"], before, found, plan.confirmed_by, confirmed_at
                )
    except (httpx.HTTPError, UpstreamBodyUnusable, TimeoutError) as exc:
        logger.warning("device_plan_not_settled", extra={"error_class": type(exc).__name__})
    return learned
