"""A new device template from a description: the route that proposes one (ADR 0020, issue
#2622). It asks the model, stores nothing, and sends inventory nothing: a proposal is not a
plan, and no plan is made of it here.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.routes.device_plans import (
    refusal_of,
    require_admin_assistant,
    require_provider,
    the_person,
)
from app.schemas.device_plan_proposal import (
    TemplateProposalRequest,
    TemplateProposalResponse,
    proposal_response,
)
from app.services.ai_client import AIClient, get_ai_client
from app.services.device_plan import PlanRefused
from app.services.device_plan_flow import Person
from app.services.device_plan_proposal import propose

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
