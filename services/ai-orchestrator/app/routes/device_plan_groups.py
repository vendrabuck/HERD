"""New device groups for the devices of a plan (ADR 0020, issue #2622).

The person names the groups and says which rows of the plan go in each. No model is asked. The
groups are created by the confirm of the plan, after its devices.
"""

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.routes.device_plans import refusal_of, require_admin_assistant, the_person
from app.schemas.device_plan import PlanResponse, plan_response
from app.services.device_plan import PlanRefused
from app.services.device_plan_flow import Person
from app.services.device_plan_group_flow import plan_groups
from app.services.device_plan_groups import GroupsRequest

router = APIRouter(
    prefix="/admin/plans", tags=["admin-plans"], dependencies=[Depends(require_admin_assistant)]
)


@router.post("/{plan_id}/groups", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def plan_new_groups(
    plan_id: uuid.UUID,
    body: GroupsRequest,
    person: Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Plan new device groups for the devices one of the caller's open plans creates. Makes a new
    plan of both and creates nothing. The old one stays. A new group has no user group, so only
    administrators see its devices."""
    try:
        plan = await plan_groups(db, person, plan_id, body.groups)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)
