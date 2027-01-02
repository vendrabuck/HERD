"""What became of the template a plan creates (ADR 0020, ADM-6, issue #2622).

The end of its one request (`end_of_import`), what a later read of inventory adds
(`settled_template`), what that means for the devices that wait for it (`why_no_device`), and
how the record reads (`template_now`). The word of the template is a `RowResult`, like a
device's, kept in the `rows` of the step `TEMPLATE`. Nothing here reads or writes.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body

from app.models.device_plan import DONE, DevicePlan
from app.services.committer import Outcome, outcome_of
from app.services.device_plan_results import (
    HELD_UP_TEXT,
    NOT_SENT_TEXT,
    HeldUp,
    RowOutcome,
    RowResult,
    StepEnd,
    is_database_failure,
    read_report,
    refusal_reason,
)
from app.services.device_plan_steps import TEMPLATE, read_steps
from app.services.device_plan_template import PlannedTemplate, is_as_planned
from app.services.refusal_text import SENTENCE_MAX_LENGTH, bounded

# The step has one row, the template, and learns one id.
ROW = 1
ID = "template"

# Inventory's sentence for a taken name, a copy (tests/unit/test_planned_template_parity.py).
TEMPLATE_NAME_TAKEN_TEXT = "Template with name '{name}' already exists"

_AGAIN = "HERD looks again each time this plan is opened."
LOST_TEMPLATE_TEXT = (
    "The inventory's answer did not arrive, so HERD does not know whether the template was "
    f"created. {_AGAIN}"
)
TEMPLATE_DATABASE_FAILED_TEXT = (
    "The inventory's database failed on the template, so HERD does not know whether it was "
    f"created all the same. {_AGAIN}"
)
TEMPLATE_UNSURE_TEXT = (
    "A template of this name was created since the confirm, and HERD cannot say whether it is "
    f"this plan's. {_AGAIN}"
)
CHANGED_EXISTING_TEMPLATE_TEXT = (
    "The inventory changed the template that already had this name, which this page never "
    "asks for. Check that template."
)
TEMPLATE_NOT_REACHED_TEXT = "HERD stopped before it came to the template, so nothing was sent."

# Beside a template that was created, when nothing may be made on it.
TEMPLATE_CHANGED_TEXT = "The template was created, and somebody changed it since."
TEMPLATE_DIFFERS_TEXT = (
    "The template was created, but the inventory has something else under its name now than what "
    "was reviewed."
)
TEMPLATE_REPLACED_TEXT = (
    "The template was created, but HERD cannot say that the template with its name now is the "
    "same one."
)
TEMPLATE_GONE_TEXT = (
    "The template was created, but the inventory does not have it under its name any more."
)
TEMPLATE_UNREAD_TEXT = (
    "The template was created, but HERD could not read it back to compare it with the plan. "
    f"{_AGAIN}"
)

# What the plan says beside its devices when the template did not stay as it was read back. The
# import has refused every row that came after the change.
TEMPLATE_CHANGED_MEANWHILE_TEXT = (
    "Somebody changed, renamed, or deleted the new template after HERD created it. This plan "
    "created no device on it after that. Check the template and the devices this plan created "
    "on it before you plan more."
)

TEMPLATE_NOT_CHECKED_TEXT = (
    "HERD could not read the new template again after the step of the devices, so it cannot say "
    "whether somebody changed it meanwhile. Check the template and these devices."
)

# What the devices of the plan say when they were not tried because of their template.
NO_TEMPLATE_TEXT = "The template was not created, so nothing was sent."
TEMPLATE_NOT_KNOWN_TEXT = "HERD did not know whether the template was created, so nothing was sent."
TEMPLATE_NOT_AS_REVIEWED_TEXT = (
    "HERD did not find the template stored as it was reviewed, so nothing was sent."
)

_LOST = RowResult(RowOutcome.NOT_KNOWN, LOST_TEMPLATE_TEXT)


@dataclass(frozen=True)
class FoundTemplate:
    """The template of exactly the planned name, as inventory answered it."""

    id: uuid.UUID
    created_by: uuid.UUID | None
    created_at: datetime
    answer: Mapping[str, Any]


def _row(end: StepEnd) -> RowResult:
    """A step that was closed without an answer has no row."""
    return end.rows.get(ROW, _LOST)


def _with(end: StepEnd, row: RowResult, **learned: Any) -> StepEnd:
    return replace(end, rows={ROW: row}, **learned)


def end_of_import(name: str, end: httpx.Response | Exception) -> StepEnd:
    """What became of the template's one import request, from how it ended. `outcome_of` judges
    the request and the report its row, as for the devices (`results_of_import`)."""
    outcome = outcome_of(end)
    if outcome is Outcome.NOT_SENT:
        reason = HELD_UP_TEXT if isinstance(end, HeldUp) else NOT_SENT_TEXT
        return _with(StepEnd(outcome, reason), RowResult(RowOutcome.NOT_TRIED, reason))
    if outcome is Outcome.REFUSED:
        reason = f"The inventory refused the request: {refusal_reason(end)}"
        return _with(StepEnd(outcome, reason), RowResult(RowOutcome.NOT_TRIED, reason))
    if outcome is Outcome.DONE:
        try:
            [answer] = read_report(read_json_body(end, expect=dict), [name], dry_run=False)
        except UpstreamBodyUnusable:
            return StepEnd(Outcome.NOT_KNOWN, rows={ROW: _LOST})
        return StepEnd(outcome, rows={ROW: _reported(answer.action, answer.reason)})
    return StepEnd(Outcome.NOT_KNOWN, rows={ROW: _LOST})


def _reported(action: str, reason: str) -> RowResult:
    if action == "create":
        return RowResult(RowOutcome.CREATED)
    if action != "reject":
        return RowResult(RowOutcome.CHANGED_EXISTING, CHANGED_EXISTING_TEMPLATE_TEXT)
    shown = bounded(reason, SENTENCE_MAX_LENGTH)
    if is_database_failure(reason):
        return RowResult(RowOutcome.NOT_KNOWN, TEMPLATE_DATABASE_FAILED_TEXT, rejected_with=shown)
    return RowResult(RowOutcome.REFUSED, shown)


def has_changed_existing(end: StepEnd) -> bool:
    return _row(end).outcome is RowOutcome.CHANGED_EXISTING


def is_to_be_read(end: StepEnd) -> bool:
    """Whether a read of inventory can still say more: of a template that is not known, and of
    one that was created and not compared yet."""
    outcome = _row(end).outcome
    return outcome is RowOutcome.NOT_KNOWN or (
        outcome is RowOutcome.CREATED and not end.ids and end.reason is None
    )


def settled_template(
    planned: PlannedTemplate,
    end: StepEnd,
    found: FoundTemplate | None,
    confirmed_by: uuid.UUID,
    sent_at: datetime,
) -> StepEnd:
    """What was known of the template, after its name was read: `found` is the template of
    exactly that name, or None when there is none.

    Only a template the confirming person created, and not before the step was marked, can be
    the plan's. One without a creator is never theirs. One of theirs that holds something else
    counts only where inventory had reported the create: the person can have made it by hand.
    """
    before = _row(end)
    is_reported = before.outcome is RowOutcome.CREATED
    if found is None:
        if is_reported:
            return _with(end, before, reason=TEMPLATE_GONE_TEXT)
        if before.rejected_with is not None:
            return _with(end, RowResult(RowOutcome.REFUSED, before.rejected_with))
        return _with(end, before)
    is_since = found.created_at >= sent_at
    if found.created_by == confirmed_by and is_since:
        reason = _difference(planned, found)
        if is_reported or reason in (None, TEMPLATE_CHANGED_TEXT):
            created = RowResult(RowOutcome.CREATED)
            return _with(end, created, ids={ID: str(found.id)}, reason=reason)
        can_be_ours = found.answer.get("modified_by") is not None
    elif is_reported:
        return _with(end, before, reason=TEMPLATE_REPLACED_TEXT)
    else:
        can_be_ours = found.created_by is None and is_since
    if can_be_ours:
        # A failure of the database is the better reason, and the record keeps it.
        unsure = RowResult(RowOutcome.NOT_KNOWN, TEMPLATE_UNSURE_TEXT)
        return _with(end, unsure if before.rejected_with is None else before)
    taken = TEMPLATE_NAME_TAKEN_TEXT.format(name=planned.name)
    return _with(end, RowResult(RowOutcome.REFUSED, taken))


def _difference(planned: PlannedTemplate, found: FoundTemplate) -> str | None:
    """Why nothing is made on a template of the person's, or None when it is as it was reviewed
    and nobody has touched it: who changed its icon or its poll interval is in `modified_by`."""
    if not is_as_planned(planned, found.answer):
        return TEMPLATE_DIFFERS_TEXT
    return TEMPLATE_CHANGED_TEXT if found.answer.get("modified_by") is not None else None


def is_untouched(planned: PlannedTemplate, stored: Mapping[str, Any]) -> bool:
    """Whether a stored template is as it was reviewed and nobody has changed it since."""
    return is_as_planned(planned, stored) and stored.get("modified_by") is None


def why_no_device(end: StepEnd) -> str | None:
    """Why no device may be created on the template, or None when it was read back and is as it
    was reviewed: the one condition a later step asks for."""
    outcome = _row(end).outcome
    if outcome is RowOutcome.NOT_KNOWN:
        return TEMPLATE_NOT_KNOWN_TEXT
    if outcome is not RowOutcome.CREATED:
        return NO_TEMPLATE_TEXT
    return None if end.ids and end.reason is None else TEMPLATE_NOT_AS_REVIEWED_TEXT


@dataclass(frozen=True)
class TemplateNow:
    outcome: RowOutcome
    reason: str | None
    id: uuid.UUID | None


def template_now(plan: DevicePlan) -> TemplateNow | None:
    """What is known of the template the plan creates, or None while the plan is open or its
    confirm may still be writing, as `results_now` has it for the rows."""
    if plan.new_template is None or plan.state != DONE:
        return None
    step = read_steps(plan.steps).get(TEMPLATE)
    if step is None:
        return TemplateNow(RowOutcome.NOT_TRIED, TEMPLATE_NOT_REACHED_TEXT, None)
    end = step.end or StepEnd(Outcome.NOT_KNOWN)
    row = _row(end)
    reason = row.reason
    if row.outcome is RowOutcome.CREATED:
        reason = end.reason if end.ids or end.reason else TEMPLATE_UNREAD_TEXT
    return TemplateNow(row.outcome, reason, uuid.UUID(end.ids[ID]) if end.ids else None)


def stored_template_id(plan: DevicePlan) -> uuid.UUID | None:
    """The stored template the devices of a confirmed plan are on: the one it was made on, or the
    one its own confirm created and read back. None while HERD has not found that one."""
    if plan.new_template is None:
        return plan.template_id
    step = read_steps(plan.steps).get(TEMPLATE)
    found = step.end.ids.get(ID) if step and step.end else None
    return uuid.UUID(found) if found else None
