"""A new device template (ADR 0020, issue #2622): the route that proposes one from a
description, and the route that plans one.

The first asks the model, stores nothing, and sends inventory nothing. The second asks no
model: it takes the whole template from the person, as they corrected it, and nothing of a
proposal reaches it in another way.
"""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.routes.device_plans import (
    refusal_of,
    require_admin_assistant,
    require_provider,
    the_person,
)
from app.schemas.device_plan import PlanResponse, plan_response
from app.schemas.device_plan_proposal import (
    TemplateProposalRequest,
    TemplateProposalResponse,
    proposal_response,
)
from app.services.ai_client import AIClient, get_ai_client
from app.services.device_plan import PlanRefused
from app.services.device_plan_flow import Person
from app.services.device_plan_proposal import propose
from app.services.device_plan_template import TemplatePlanRequest
from app.services.device_plan_template_flow import plan_template

router = APIRouter(
    prefix="/admin/plans/template",
    tags=["admin-plans"],
    dependencies=[Depends(require_admin_assistant)],
)


@router.post("/proposal", response_model=TemplateProposalResponse)
async def propose_template(
    body: TemplateProposalRequest,
    person: Person = Depends(the_person),
    _provider: None = Depends(require_provider),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> TemplateProposalResponse:
    """Propose the sections and fields of a new device template from a text, for the caller to
    correct. Stores nothing and creates no template."""
    try:
        proposal = await propose(db, ai, person, body.text)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return proposal_response(proposal)


@router.post("", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def plan_new_template(
    body: TemplatePlanRequest,
    person: Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Plan a new device template as the caller gives it, with an answer for each field whether
    it holds a secret. Checked against the inventory without storing anything there. Creates no
    template: the caller confirms the plan."""
    try:
        plan = await plan_template(db, person, body)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)
