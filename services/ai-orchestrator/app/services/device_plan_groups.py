"""The new device groups of a plan (ADR 0020, issue #2622): what a person sends, what is planned
of it, and what became of it.

A plan puts only devices it creates into only groups it creates, so no confirm changes who sees
anything that was there before. `GroupsRequest` names devices by their row in the plan and has
no place for the id of a device or of a group. A group's id enters the record in one way, from
a group that `_is_this_plans` took for the one this confirm created; a device's in one way,
from the devices this confirm created on its template (`created_ids`).

Two steps for each group: its create, and its members. The word of each is a `RowResult`, kept
in the `rows` of its step; what was never sent has no step, and `groups_now` says why from the
rest of the record. Nothing here reads or writes.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Annotated, Any, Literal

import httpx
from herd_common.column_text import column_text
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt

from app.models.device_plan import DONE, DevicePlan
from app.services.committer import Outcome, outcome_of
from app.services.device_plan import PlanRefused, accepted_rows
from app.services.device_plan_results import (
    HELD_UP_TEXT,
    NOT_SENT_TEXT,
    FoundDevice,
    HeldUp,
    Results,
    RowOutcome,
    RowResult,
    StepEnd,
    found_device,
    named,
    refusal_reason,
)
from app.services.device_plan_steps import DEVICES, Steps, read_steps

# Proposed by the issue: each group is two more requests of one confirm.
MAX_GROUPS = 5
# Inventory's bounds (INV-GRP-2, INV-GRP-4, INV-GRP-17) and its sentence for a taken name, copies
# (tests/unit/test_planned_group_parity.py). A plan holds at most as many devices as one request.
GROUP_NAME_MAX_LENGTH = 100
GROUP_DESCRIPTION_MAX_LENGTH = 2000
GROUP_DEVICES_MAX = 500
GROUP_NAME_TAKEN_TEXT = "Device group '{name}' already exists"

# The step of a group has one row, the group, and learns one id.
ROW = 1
ID = "group"

_AGAIN = "HERD looks again each time this plan is opened."
LOST_GROUP_TEXT = (
    "The inventory gave no usable answer, so HERD does not know whether the group was created. "
    f"{_AGAIN}"
)
LOST_MEMBER_TEXT = (
    "The inventory gave no usable answer, so HERD does not know whether the device was put in the "
    f"group. {_AGAIN}"
)
GROUP_NOT_REACHED_TEXT = "HERD stopped before it came to this group, so nothing was sent."
MEMBER_NOT_REACHED_TEXT = (
    "HERD stopped before it put the devices in the group, so nothing was sent."
)
# Beside a group that was created, when no device may be put in it.
GROUP_CHANGED_TEXT = (
    "The group was created, and somebody changed it before HERD could read it, so HERD put no "
    "device in it."
)

# What the groups say when they were not tried because of the devices. The first three are kept as
# the reason of the devices' step.
DEVICES_NOT_READ_TEXT = (
    "HERD could not read the ids of the new devices from the inventory, so nothing was sent."
)
TEMPLATE_CHANGED_NO_GROUP_TEXT = (
    "The new template was changed, renamed, or deleted after HERD created it, so nothing was sent."
)
TEMPLATE_UNREAD_NO_GROUP_TEXT = (
    "HERD could not read the new template again after the devices, so nothing was sent."
)
NO_DEVICE_CREATED_TEXT = "None of its devices was created, so nothing was sent."
NO_DEVICE_FOUND_TEXT = (
    "HERD did not find the devices of this group that it knew were created, so nothing was sent."
)
NO_DEVICE_KNOWN_TEXT = (
    "When HERD came to the groups it did not know whether any device of this group was created, so "
    "nothing was sent."
)

# After the reason of a group, when a device of it may be left in No Pool.
FINISH_BY_HAND_TEXT = (
    "A device that was created is in No Pool until it is put in a group, and you can finish this "
    "group on the Device Groups page."
)
# The same for a group that was refused. It does not say "this group": the name may be another
# group's, whose people would see what is put in it.
GROUP_BY_HAND_TEXT = (
    "A device that was created is in No Pool until it is put in a group, which you can do on the "
    "Device Groups page."
)

# What a member says when it was not tried.
DEVICE_NOT_CREATED_TEXT = "The device was not created, so it was not put in the group."
DEVICE_NOT_FOUND_TEXT = (
    "HERD did not find this device on its template when it came to the groups, so it was not put "
    "in the group."
)
DEVICE_NOT_KNOWN_TEXT = (
    "When HERD came to the groups it did not know whether this device was created, so it was not "
    "put in the group."
)
NO_GROUP_TEXT = "The group was not created, so nothing was sent."
GROUP_NOT_KNOWN_TEXT = "HERD had no answer about the group, so nothing was sent."
GROUP_NOT_AS_CREATED_TEXT = "HERD did not find the group as it was created, so nothing was sent."

_LOST = RowResult(RowOutcome.NOT_KNOWN, LOST_GROUP_TEXT)
_LOST_MEMBER = RowResult(RowOutcome.NOT_KNOWN, LOST_MEMBER_TEXT)
_NOT_CREATED = (RowOutcome.REFUSED, RowOutcome.NOT_TRIED, RowOutcome.CHANGED_EXISTING)


# --- What the person sends --------------------------------------------------------------


def _trimmed(value: Any) -> Any:
    """By the rule inventory calls a name blank by (`str.strip`), before its length is judged."""
    return value.strip() if isinstance(value, str) else value


class _Given(BaseModel):
    """A part of the request. A key it does not have is refused, the id of a stored device or
    group among them."""

    model_config = ConfigDict(extra="forbid")


class GivenGroup(_Given):
    name: Annotated[
        column_text(GROUP_NAME_MAX_LENGTH), Field(min_length=1), BeforeValidator(_trimmed)
    ] = Field(description="Stored without the spaces at its ends.")
    description: column_text(GROUP_DESCRIPTION_MAX_LENGTH) | None = None
    devices: Literal["all"] | list[Annotated[StrictInt, Field(ge=1, le=GROUP_DEVICES_MAX)]] = Field(
        description="Numbers of rows of the plan, or `all` of those a confirm creates."
    )


class GroupsRequest(_Given):
    """All new groups of a plan, in the place of any it had."""

    groups: Annotated[list[GivenGroup], Field(min_length=1, max_length=MAX_GROUPS)]


# --- What is planned --------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedGroup:
    """One group a plan creates, as `DevicePlan.new_groups` keeps it: what inventory is sent, and
    the rows of its devices in their order."""

    name: str
    description: str | None
    rows: list[int]

    def body(self) -> dict[str, Any]:
        """THE body of the group's create."""
        return {"name": self.name, "description": self.description}


def planned_groups(
    given: Sequence[GivenGroup], rows: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The groups as the plan keeps them, or PlanRefused. `rows` is the plan as the rehearsal left
    it: only a row it accepted can be in a group, and in one."""
    accepted = [row["number"] for row in accepted_rows(rows)]
    made = [_planned(group, accepted) for group in given]
    names = Counter(group.name for group in made)
    numbers = Counter(number for group in made for number in group.rows)
    _refuse(
        "group_named_twice",
        "Two groups of one plan cannot have one name",
        [name for name in names if names[name] > 1],
    )
    _refuse(
        "group_without_devices",
        "A group needs a device",
        [group.name for group in made if not group.rows],
    )
    _refuse(
        "group_row_not_created",
        "The plan creates no device for these rows",
        sorted(set(numbers) - set(accepted)),
    )
    _refuse(
        "device_in_two_groups",
        "A device of a plan can be named once, in one group. Rows named again",
        sorted(number for number in numbers if numbers[number] > 1),
    )
    return [asdict(group) for group in made]


def _planned(given: GivenGroup, accepted: list[int]) -> PlannedGroup:
    """A blank description is none, as the Device Groups page sends it."""
    is_described = given.description is not None and given.description.strip()
    rows = accepted if given.devices == "all" else sorted(given.devices)
    return PlannedGroup(given.name, given.description if is_described else None, rows)


def _refuse(code: str, sentence: str, faulty: list[Any]) -> None:
    if faulty:
        shown = named([str(each) for each in faulty])
        raise PlanRefused(422, code, f"{sentence}: {shown}. No plan was made.")


def refuse_taken(given: Sequence[GivenGroup], stored: Iterable[str]) -> None:
    """PlanRefused while inventory has a group of exactly one of the names: it compares them
    letter by letter, so another case or another inner space is another name."""
    taken = {group.name for group in given} & set(stored)
    if taken:
        raise PlanRefused(
            409,
            "group_name_taken",
            f"The inventory has a device group of this name already: {named(sorted(taken))}. This "
            "page puts devices in new groups only. No plan was made.",
        )


def groups_of(plan: DevicePlan) -> list[PlannedGroup]:
    return [PlannedGroup(**group) for group in plan.new_groups or []]


def group_step(number: int) -> str:
    """The step that creates the plan's group `number`, counted from 1."""
    return f"group {number}"


def members_step(number: int) -> str:
    """The step that puts the devices of group `number` in it."""
    return f"members {number}"


# --- The ids of a member request ----------------------------------------------------------


def created_ids(
    rows: Iterable[Mapping[str, Any]],
    results: Results,
    listed: Mapping[str, FoundDevice],
    confirmed_by: uuid.UUID,
) -> dict[str, str]:
    """By row number, the id of each device this confirm created. `listed` is what stands on the
    plan's template, by name, created since the devices were sent: a device that was there
    before is not in it, and one of another person is not taken from it."""
    return {
        str(row["number"]): str(found.id)
        for row in rows
        if results[row["number"]].outcome is RowOutcome.CREATED
        and (found := listed.get(row["name"])) is not None
        and found.created_by == confirmed_by
        and found.id is not None
    }


def without_id(
    rows: Iterable[Mapping[str, Any]], results: Results, ids: Mapping[str, str]
) -> Results:
    """Beside `created_ids`: what was known then of each device that may exist and has no id. It
    is kept, since a later opening can learn of the device and not why it was left out."""
    known = {row["number"]: results[row["number"]].outcome for row in rows}
    return {
        number: RowResult(outcome)
        for number, outcome in known.items()
        if outcome not in _NOT_CREATED and str(number) not in ids
    }


def member_ids(group: PlannedGroup, steps: Steps) -> dict[int, str]:
    """By row number, the ids of the group's devices this confirm created and found."""
    end = steps[DEVICES].end if DEVICES in steps else None
    ids = end.ids if end else {}
    return {number: ids[str(number)] for number in group.rows if str(number) in ids}


# --- The create of a group -------------------------------------------------------------------


@dataclass(frozen=True)
class FoundGroup:
    """A device group as inventory answered it."""

    id: uuid.UUID
    name: str
    created_by: uuid.UUID | None
    created_at: datetime
    # With no device, no user group, and the planned description, and changed by nobody.
    answer: Mapping[str, Any]


def found_group(item: Mapping[str, Any]) -> FoundGroup:
    """What of a group's answer says which it is, or UpstreamBodyUnusable."""
    if not is_uuid_text(item.get("id")) or not isinstance(item.get("name"), str):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    whose = found_device(item)
    return FoundGroup(uuid.UUID(item["id"]), item["name"], whose.created_by, whose.created_at, item)


def _is_as_created(planned: PlannedGroup, found: FoundGroup) -> bool:
    """Whether the group is as its create left it: nobody but administrators sees what is put in
    it."""
    now = {
        key: found.answer.get(key)
        for key in ("description", "modified_by", "device_count", "user_group_count")
    }
    return now == {
        "description": planned.description,
        "modified_by": None,
        "device_count": 0,
        "user_group_count": 0,
    }


def _created(planned: PlannedGroup, end: StepEnd, found: FoundGroup) -> StepEnd:
    """A group that is this plan's."""
    reason = None if _is_as_created(planned, found) else GROUP_CHANGED_TEXT
    row = RowResult(RowOutcome.CREATED)
    return replace(end, reason=reason, ids={ID: str(found.id)}, rows={ROW: row})


def _word(outcome: Outcome, reason: str) -> StepEnd:
    """A request that was refused, or that was not sent."""
    word = RowOutcome.REFUSED if outcome is Outcome.REFUSED else RowOutcome.NOT_TRIED
    return StepEnd(outcome, reason, rows={ROW: RowResult(word, reason)})


def _not_sent_reason(end: httpx.Response | Exception) -> str:
    return HELD_UP_TEXT if isinstance(end, HeldUp) else NOT_SENT_TEXT


def end_of_create(
    planned: PlannedGroup, end: httpx.Response | Exception, confirmed_by: uuid.UUID
) -> StepEnd:
    """What became of the group's one create, from how it ended. An answer that is not this
    person's group of this name says nothing."""
    outcome = outcome_of(end)
    if outcome is Outcome.NOT_SENT:
        return _word(outcome, _not_sent_reason(end))
    if outcome is Outcome.REFUSED:
        return _word(outcome, refusal_reason(end))
    lost = StepEnd(Outcome.NOT_KNOWN, rows={ROW: _LOST})
    if outcome is Outcome.NOT_KNOWN:
        return lost
    try:
        found = found_group(read_json_body(end, expect=dict))
    except UpstreamBodyUnusable:
        return lost
    if found.name != planned.name or found.created_by != confirmed_by:
        return lost
    return _created(planned, StepEnd(outcome), found)


def _group_row(end: StepEnd) -> RowResult:
    """A step that was closed without an answer has no row."""
    return end.rows.get(ROW, _LOST)


def is_group_open(end: StepEnd) -> bool:
    return _group_row(end).outcome is RowOutcome.NOT_KNOWN


def settled_group(
    planned: PlannedGroup,
    end: StepEnd,
    found: FoundGroup | None,
    confirmed_by: uuid.UUID,
    sent_at: datetime,
) -> StepEnd:
    """A group that was not known, after the names were read: `found` is the group of exactly
    that name, or None. It is this plan's by the rule of a device (`settled`): the person who
    confirmed made it, and not before the step was marked. Any other has taken the name."""
    if found is None:
        return replace(end, rows={ROW: _group_row(end)})
    if found.created_by == confirmed_by and found.created_at >= sent_at:
        return _created(planned, end, found)
    taken = GROUP_NAME_TAKEN_TEXT.format(name=planned.name)
    return replace(end, rows={ROW: RowResult(RowOutcome.REFUSED, taken)})


def fillable_id(end: StepEnd) -> str | None:
    """The id of a group that devices may be put in: this confirm created it, and it is as it
    was created. None for every other end."""
    if _group_row(end).outcome is not RowOutcome.CREATED or end.reason is not None:
        return None
    return end.ids.get(ID)


# --- The members of a group -----------------------------------------------------------------


def end_of_add(
    ids: Mapping[int, str], names: Mapping[str, str], end: httpx.Response | Exception
) -> StepEnd:
    """What became of the one request that puts the devices `ids` in their group, which is all or
    nothing (INV-GRP-7). `names` is the name of each id, for inventory's sentence.

    Only an answer that every device was added is believed: what inventory counts as skipped
    can be a device that was in the group, or one that is not (INV-GRP-6)."""

    def every(outcome: RowOutcome, reason: str | None = None) -> Results:
        return dict.fromkeys(ids, RowResult(outcome, reason))

    outcome = outcome_of(end)
    if outcome is Outcome.NOT_SENT:
        reason = _not_sent_reason(end)
        return StepEnd(outcome, reason, rows=every(RowOutcome.NOT_TRIED, reason))
    if outcome is Outcome.REFUSED:
        reason = refusal_reason(end, names)
        return StepEnd(outcome, reason, rows=every(RowOutcome.REFUSED, reason))
    if outcome is Outcome.DONE:
        try:
            body = read_json_body(end, expect=dict)
        except UpstreamBodyUnusable:
            body = {}
        added = body.get("added")
        if type(added) is int and added == len(ids) and body.get("skipped") == 0:
            return StepEnd(outcome, rows=every(RowOutcome.CREATED))
    return StepEnd(Outcome.NOT_KNOWN, rows=every(RowOutcome.NOT_KNOWN, LOST_MEMBER_TEXT))


def open_members(ids: Mapping[int, str], end: StepEnd) -> list[int]:
    """The rows whose member request had no answer, and that are not known yet."""
    return [n for n in ids if end.rows.get(n, _LOST_MEMBER).outcome is RowOutcome.NOT_KNOWN]


def settled_members(ids: Mapping[int, str], end: StepEnd, in_group: set[str]) -> StepEnd:
    """The members that were not known, after the group was read: one that is in it is a member,
    and one that is not stays not known, since inventory may still be working on it."""
    learned = {
        number: RowResult(RowOutcome.CREATED) if ids[number] in in_group else _LOST_MEMBER
        for number in open_members(ids, end)
    }
    return replace(end, rows={**end.rows, **learned})


# --- What the record says -------------------------------------------------------------------


@dataclass(frozen=True)
class GroupNow:
    """What is known of one group of a plan that is done: its word, its id, and the word of each
    of its rows as a member."""

    result: RowResult
    id: uuid.UUID | None
    members: Results


def why_not_tried(group: PlannedGroup, results: Results, steps: Steps) -> str | None:
    """Why no request is sent for a group, or None when one may be: the one condition of its
    step, for the confirm and for every reader after it."""
    if all(results[number].outcome in _NOT_CREATED for number in group.rows):
        return NO_DEVICE_CREATED_TEXT
    end = steps[DEVICES].end if DEVICES in steps else None
    if end is None or not (end.ids or end.rows):
        return (end and end.reason) or GROUP_NOT_REACHED_TEXT
    if member_ids(group, steps):
        return None
    left_out = [end.rows[number].outcome for number in group.rows if number in end.rows]
    return NO_DEVICE_FOUND_TEXT if RowOutcome.CREATED in left_out else NO_DEVICE_KNOWN_TEXT


def _group_now(number: int, group: PlannedGroup, results: Results, steps: Steps) -> GroupNow:
    step = steps.get(group_step(number))
    if step is None:
        why = why_not_tried(group, results, steps) or GROUP_NOT_REACHED_TEXT
        not_tried = RowResult(RowOutcome.NOT_TRIED, why)
        members = _members_now(number, group, results, steps, None)
        return GroupNow(_told(not_tried, results, members), None, members)
    end = step.end or StepEnd(Outcome.NOT_KNOWN)
    row = _group_row(end)
    if row.outcome is RowOutcome.CREATED:
        row = replace(row, reason=end.reason)
    made = uuid.UUID(end.ids[ID]) if end.ids else None
    members = _members_now(number, group, results, steps, end)
    return GroupNow(_told(row, results, members), made, members)


def _told(group: RowResult, results: Results, members: Results) -> RowResult:
    """The word of a group, with what is left to do by hand where a device of it that may exist is
    not known to be in it: stopped, or refused by inventory."""
    is_left = any(
        results[row].outcome not in _NOT_CREATED and member.outcome is not RowOutcome.CREATED
        for row, member in members.items()
    )
    if not is_left:
        return group
    by_hand = GROUP_BY_HAND_TEXT if group.outcome is RowOutcome.REFUSED else FINISH_BY_HAND_TEXT
    # Inventory's sentence of a refusal has no full stop.
    why = group.reason and group.reason.removesuffix(".") + "."
    return replace(group, reason=f"{why} {by_hand}" if why else by_hand)


def _members_now(
    number: int, group: PlannedGroup, results: Results, steps: Steps, made: StepEnd | None
) -> Results:
    ids, step = member_ids(group, steps), steps.get(members_step(number))
    now: Results = {}
    for row in group.rows:
        if results[row].outcome in _NOT_CREATED:
            now[row] = RowResult(RowOutcome.NOT_TRIED, DEVICE_NOT_CREATED_TEXT)
        elif ids and row not in ids:
            # None in a record of this branch before it kept what was known then.
            was = steps[DEVICES].end.rows.get(row)
            is_not_known = was is not None and was.outcome is RowOutcome.NOT_KNOWN
            why = DEVICE_NOT_KNOWN_TEXT if is_not_known else DEVICE_NOT_FOUND_TEXT
            now[row] = RowResult(RowOutcome.NOT_TRIED, why)
        elif step is None:
            now[row] = RowResult(RowOutcome.NOT_TRIED, _why_no_member(made))
        else:
            now[row] = (step.end.rows if step.end else {}).get(row, _LOST_MEMBER)
    return now


def _why_no_member(made: StepEnd | None) -> str:
    """Why the members of a group were never sent, from the end of the group's own step."""
    if made is None or _group_row(made).outcome in _NOT_CREATED:
        return NO_GROUP_TEXT
    if made.reason is not None:
        return GROUP_NOT_AS_CREATED_TEXT
    return GROUP_NOT_KNOWN_TEXT if made.outcome is Outcome.NOT_KNOWN else MEMBER_NOT_REACHED_TEXT


def groups_now(plan: DevicePlan, results: Results | None) -> list[GroupNow] | None:
    """What is known of each group of the plan, or None while the plan is open or its confirm may
    still be writing. Every group and every one of its rows has a word."""
    if results is None or plan.state != DONE:
        return None
    steps = read_steps(plan.steps)
    return [
        _group_now(number, group, results, steps)
        for number, group in enumerate(groups_of(plan), start=1)
    ]
