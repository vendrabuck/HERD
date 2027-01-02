"""What inventory's answers say of a plan's rows (ADR 0020, ADM-6, issue #2592).

One reader of an import report (`read_report`), used for the rehearsal and for the
confirmed write; the judgment of each row after a confirm (`results_of_import`) and after
one that stopped (`results_of_stopped`); and the one way a row that is not known is settled by
a later read (`settled`) and added to what is stored (`merged`, and `merged_end` for a whole
step). Nothing here reads or writes.
"""

from __future__ import annotations

import enum
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.services.committer import Outcome, outcome_of
from app.services.device_plan import accepted_rows
from app.services.refusal_text import SENTENCE_MAX_LENGTH, bounded, refusal_sentence

# Inventory's words for a row its database refused or could not finish, copies of the
# constants of the same names in services/inventory/app/services/bulk_service.py
# (tests/unit/test_import_database_reasons_parity.py keeps them equal). A device and its
# default group are one transaction there, so a row rejected with one of these is stored only
# when the connection was lost while that transaction was committed: rare, and this side
# cannot tell, so the name is read again. In a dry run it says nothing about the row.
DATABASE_REFUSED_REASON = "the database refused the row"
DATABASE_UNAVAILABLE_REASON = "the database was unavailable or busy; run the import again"
ROW_UNEXPECTED_REASON = "the row could not be imported"

REASON_NOT_READ_TEXT = "The inventory gave no reason HERD can show (HTTP {status})."
NAME_TAKEN_TEXT = "Device with name '{name}' already exists"


class RowOutcome(enum.StrEnum):
    CREATED = "created"
    REFUSED = "refused"
    NOT_KNOWN = "not_known"
    NOT_TRIED = "not_tried"
    # The create-only mode was not honored: a device that was there before was changed.
    CHANGED_EXISTING = "changed_existing"


LOST_ANSWER_TEXT = (
    "The inventory's answer did not arrive, so HERD does not know whether this device was "
    "created. HERD looks for it again each time this plan is opened."
)
NOT_LOOKED_UP_TEXT = (
    "The inventory's database failed on this device, and HERD could not look whether it was "
    "created all the same. HERD looks again each time this plan is opened."
)
NOT_SENT_TEXT = "The inventory could not be reached, so nothing was sent."
HELD_UP_TEXT = (
    "HERD was held up for too long before it could send the request, so nothing was sent."
)
NOT_REACHED_TEXT = "HERD stopped before it came to this device, so nothing was sent."
CHANGED_EXISTING_TEXT = (
    "The inventory changed the device that already had this name, which this page never "
    "asks for. Check that device."
)
NOT_REHEARSED_TEXT = (
    "This device could not be checked: the inventory could not finish the check, for example "
    "because its database was busy. It is not created from this plan. Draft or refine again "
    "in a moment."
)


@dataclass(frozen=True)
class RowResult:
    outcome: RowOutcome
    reason: str | None = None
    # Inventory's reason for a row that is not known because its database failed on it:
    # what the row is refused with once no device of the name is found. Never shown before.
    rejected_with: str | None = None

    def stored(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "rejected_with": self.rejected_with,
        }

    @classmethod
    def read(cls, stored: Mapping[str, Any]) -> RowResult:
        return cls(RowOutcome(stored["outcome"]), stored["reason"], stored["rejected_with"])


# By row number.
Results = dict[int, RowResult]


@dataclass(frozen=True)
class StepEnd:
    """How one step of a confirm ended (`device_plan_steps.Step`): what the end of its
    request says of it, and what was learned."""

    outcome: Outcome
    reason: str | None = None
    # What the step created, by a name of the step's own choice, to the id inventory gave it.
    ids: Mapping[str, str] = field(default_factory=dict)
    # What of rows is not in `DevicePlan.results`: for the steps of a template, a group, and members
    # their ends; for the devices' step what was known of some when the groups began.
    rows: Results = field(default_factory=dict)


class HeldUp(httpx.ConnectTimeout):
    """What a request of a step ends with when the step's time was over before it was sent: no
    connection was made for it, so `outcome_of` judges it as not sent."""


@dataclass(frozen=True)
class ReportRow:
    action: str
    reason: str


_NO_NAMES: Mapping[str, str] = {}
_ACTIONS = frozenset({"create", "update", "skip", "reject"})


def read_report(body: Any, names: Sequence[str], *, dry_run: bool) -> list[ReportRow]:
    """The rows of one import report that answers exactly the rows sent, in their order, or
    UpstreamBodyUnusable. `body` is the whole answer of an import, or one half of the answer of
    a rehearsal of templates and devices together. A report with another number of rows, a row
    out of its place or under another name, or of the other kind of run answers some other
    request: none of it is used."""
    rows = body.get("rows") if isinstance(body, dict) else None
    if not isinstance(rows, list) or body.get("dry_run") is not dry_run or len(rows) != len(names):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    report = []
    for index, (row, name) in enumerate(zip(rows, names, strict=True)):
        if (
            not isinstance(row, dict)
            or type(row.get("row")) is not int
            or row["row"] != index
            or not isinstance(row.get("action"), str)
            or row["action"] not in _ACTIONS
            or row.get("identity") not in (name, None)
            or (row["action"] != "reject" and row.get("identity") is None)
            or not isinstance(row.get("reason"), str | None)
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
        reason = row.get("reason") or ""
        if row["action"] == "reject" and not reason.strip():
            raise UpstreamBodyUnusable(WRONG_FIELD)
        report.append(ReportRow(row["action"], reason))
    return report


def is_database_failure(reason: str) -> bool:
    """Whether a rejected row's reason is a failure of inventory's database, or of no kind
    inventory could name, rather than a judgment of the row."""
    return (
        reason in (DATABASE_UNAVAILABLE_REASON, DATABASE_REFUSED_REASON, ROW_UNEXPECTED_REASON)
    ) or reason.startswith(f"{DATABASE_REFUSED_REASON}: ")


def refusal_reason(resp: httpx.Response, names: Mapping[str, str] = _NO_NAMES) -> str:
    """The sentence of a request inventory refused whole, never more than its limit. Each id of
    `names` in it reads as the name it stands for, put in before the cut."""
    try:
        sentence = refusal_sentence(read_json_body(resp, expect=dict).get("detail"))
    except UpstreamBodyUnusable:
        sentence = None
    if sentence is None:
        return REASON_NOT_READ_TEXT.format(status=resp.status_code)
    text, limit = sentence
    for an_id, name in names.items():
        text = text.replace(an_id, name)
    return bounded(text, limit)


def _of_every_row(rows: Sequence[Mapping[str, Any]], result: RowResult) -> Results:
    return {row["number"]: result for row in rows}


def not_sent_rows(rows: Sequence[dict[str, Any]]) -> Results:
    """The rows the rehearsal refused: never sent, with its reason."""
    return {
        row["number"]: RowResult(RowOutcome.NOT_TRIED, row["refused"])
        for row in rows
        if row["refused"] is not None
    }


def results_of_import(
    rows: list[dict[str, Any]], end: httpx.Response | Exception
) -> tuple[StepEnd, Results]:
    """What became of the one import request of a confirmed plan, and of each row, from how
    the request ended.

    `outcome_of` judges the request; the report judges its rows, but for a row rejected for
    a failure of the database, which is not known until its name was read again.
    """
    sent = accepted_rows(rows)
    unsent = not_sent_rows(rows)
    lost = StepEnd(Outcome.NOT_KNOWN), results_of_stopped(rows, devices_sent=True)
    outcome = outcome_of(end)
    if outcome is Outcome.NOT_SENT:
        reason = HELD_UP_TEXT if isinstance(end, HeldUp) else NOT_SENT_TEXT
        not_sent = RowResult(RowOutcome.NOT_TRIED, reason)
        return StepEnd(outcome, reason), unsent | _of_every_row(sent, not_sent)
    if outcome is Outcome.NOT_KNOWN or isinstance(end, Exception):
        return lost
    if outcome is Outcome.REFUSED:
        reason = f"The inventory refused the request: {refusal_reason(end)}"
        not_tried = RowResult(RowOutcome.NOT_TRIED, reason)
        return StepEnd(outcome, reason), unsent | _of_every_row(sent, not_tried)
    try:
        body = read_json_body(end, expect=dict)
        report = read_report(body, [row["name"] for row in sent], dry_run=False)
    except UpstreamBodyUnusable:
        return lost
    judged = zip(sent, report, strict=True)
    return StepEnd(outcome), unsent | {row["number"]: _reported(answer) for row, answer in judged}


def results_of_stopped(
    rows: list[dict[str, Any]], *, devices_sent: bool, because: str | None = None
) -> Results:
    """What is known of each row when a confirm stopped with no answer of its import, or
    before the import was marked as sent: `because` of something the confirm learned, or
    because it came no further."""
    left = RowResult(RowOutcome.NOT_TRIED, because or NOT_REACHED_TEXT)
    if devices_sent:
        left = RowResult(RowOutcome.NOT_KNOWN, LOST_ANSWER_TEXT)
    return not_sent_rows(rows) | _of_every_row(accepted_rows(rows), left)


def _reported(answer: ReportRow) -> RowResult:
    if answer.action == "create":
        return RowResult(RowOutcome.CREATED)
    if answer.action != "reject":
        return RowResult(RowOutcome.CHANGED_EXISTING, CHANGED_EXISTING_TEXT)
    reason = bounded(answer.reason, SENTENCE_MAX_LENGTH)
    if is_database_failure(answer.reason):
        return RowResult(RowOutcome.NOT_KNOWN, NOT_LOOKED_UP_TEXT, rejected_with=reason)
    return RowResult(RowOutcome.REFUSED, reason)


def outcome_counts(outcomes: Iterable[RowOutcome]) -> dict[str, int]:
    """How many rows ended each way, in the order of `RowOutcome`, without the zeros."""
    times = Counter(outcomes)
    return {outcome.value: times[outcome] for outcome in RowOutcome if times[outcome]}


def changed_names(rows: Sequence[Mapping[str, Any]], results: Results) -> list[str]:
    return [
        row["name"] for row in rows if results[row["number"]].outcome is RowOutcome.CHANGED_EXISTING
    ]


def named(names: list[str]) -> str:
    rest = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return f"{', '.join(names[:5])}{rest}"


# --- Settling a row that is not known --------------------------------------------------


def in_utc(value: datetime) -> datetime:
    """SQLite, in the tests, gives a stored time back without its zone."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class FoundDevice:
    """A device of exactly a row's name, as inventory answered it."""

    created_by: uuid.UUID | None
    created_at: datetime
    # None where the answer names none.
    id: uuid.UUID | None = None


def found_device(item: Mapping[str, Any]) -> FoundDevice:
    """The two fields of a device answer that say whose it is, or UpstreamBodyUnusable, and its
    id."""
    created_by, created_at = item.get("created_by"), item.get("created_at")
    if not (created_by is None or is_uuid_text(created_by)) or not isinstance(created_at, str):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    try:
        at = datetime.fromisoformat(created_at)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise UpstreamBodyUnusable(WRONG_FIELD)
    an_id = uuid.UUID(item["id"]) if is_uuid_text(item.get("id")) else None
    return FoundDevice(uuid.UUID(created_by) if created_by else None, at, an_id)


def settled(
    name: str,
    before: RowResult,
    found: FoundDevice | None,
    confirmed_by: uuid.UUID,
    confirmed_at: datetime,
) -> RowResult:
    """A row that was not known, after its name was read: `found` is the device of exactly
    that name, or None when there is none.

    A device counts as this plan's only when the person who confirmed made it, and after
    the confirm. With no device, a row the report rejected is refused with its reason; one
    whose answer was lost stays not known, since inventory may still be working on it.
    """
    if found is not None:
        if found.created_by == confirmed_by and found.created_at >= confirmed_at:
            return RowResult(RowOutcome.CREATED)
        return RowResult(RowOutcome.REFUSED, NAME_TAKEN_TEXT.format(name=name))
    if before.rejected_with is not None:
        return RowResult(RowOutcome.REFUSED, before.rejected_with)
    return before


def merged(stored: Results, new: Results) -> Results:
    """What is stored and what was learned since, whichever of two writers of one plan ends
    first: a row that is known keeps its result, and one that is not known keeps
    inventory's reason for it once there is one."""
    kept = {
        number: result
        for number, result in stored.items()
        if number not in new
        or result.outcome is not RowOutcome.NOT_KNOWN
        or (result.rejected_with is not None and new[number].outcome is RowOutcome.NOT_KNOWN)
    }
    return new | kept


def merged_end(stored: StepEnd | None, new: StepEnd) -> StepEnd:
    """The same for a whole step: an end that is known is kept, and a reason, an id, or a row
    that is known is never lost."""
    if stored is None:
        return new
    outcome, reason = stored.outcome, stored.reason
    if new.outcome is outcome:
        reason = reason or new.reason
    elif outcome is Outcome.NOT_KNOWN:
        outcome, reason = new.outcome, new.reason
    return StepEnd(outcome, reason, {**new.ids, **stored.ids}, merged(stored.rows, new.rows))
