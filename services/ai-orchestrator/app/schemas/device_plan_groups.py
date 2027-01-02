"""The new device groups in the answer of a plan (ADR 0020, issue #2622). The request is
`GroupsRequest` in `app/services/device_plan_groups.py`.
"""

import uuid

from pydantic import BaseModel, Field

from app.models.device_plan import DevicePlan
from app.services.device_plan_groups import groups_now, groups_of
from app.services.device_plan_results import Results, RowOutcome

# What is true of each new group: a plan gives nobody access, and a device joins `No Pool` when it
# is created and leaves it when it joins another group (INV-DEV-4, INV-GRP-5).
WHO_SEES_TEXT = (
    "A new group has no user group, so only administrators see its devices until somebody gives "
    "a user group access on the Device Groups page. HERD creates the devices first: until they "
    "are put in this group they are in No Pool, and people who have access to No Pool can see "
    "them. A device that is put in no group stays there."
)


class NewGroupMember(BaseModel):
    """A device of the plan that is to be in the group."""

    row: int = Field(description="The number of its row in the plan.")
    result: RowOutcome | None = Field(
        description="`created` once it is in the group. Null until the confirm ended."
    )
    reason: str | None


class NewGroup(BaseModel):
    """A device group the plan creates, as it will be stored, and what became of it."""

    name: str
    description: str | None
    who_sees: str = Field(description="What to say of who sees its devices.")
    members: list[NewGroupMember]
    result: RowOutcome | None = Field(description="Null until the confirm ended.")
    reason: str | None = Field(
        description="Why it is not created or not known; beside `created`, why no device was put "
        "in it. Where a device may be left out, it ends with what to do by hand."
    )
    group_id: uuid.UUID | None = Field(description="The stored group, once HERD knows it.")


def new_groups(plan: DevicePlan, results: Results | None) -> list[NewGroup] | None:
    if plan.new_groups is None:
        return None
    planned = groups_of(plan)
    answers = []
    for group, now in zip(planned, groups_now(plan, results) or [None] * len(planned), strict=True):
        ends = now.members if now else {}
        answers.append(
            NewGroup(
                name=group.name,
                description=group.description,
                who_sees=WHO_SEES_TEXT,
                members=[
                    NewGroupMember(
                        row=row,
                        result=ends[row].outcome if now else None,
                        reason=ends[row].reason if now else None,
                    )
                    for row in group.rows
                ],
                result=now.result.outcome if now else None,
                reason=now.result.reason if now else None,
                group_id=now.id if now else None,
            )
        )
    return answers
