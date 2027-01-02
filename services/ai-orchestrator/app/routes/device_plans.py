"""The administrator's assistant: plans of devices, and drafting one from a description, on a
stored template or on the one a plan creates (ADR 0020, #2592, #2622). Drafting one from a table
is in `device_plan_tables.py`, and planning a new template in `device_plan_templates.py`.

Every route is refused while `ai_admin_assistant_enabled` is off, then needs the admin
role. Drafting and refining ask the model, so they need a configured provider and count
against the caller's daily tokens; reading, confirming, and planning the rest again do not.
Each call to inventory carries the caller's own bearer token. A refusal's `detail` is
`{code, message}`, but for the fixed texts the other AI routes share.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from herd_common.auth import make_auth_dependencies
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.routes.bearer import bearer_token
from app.schemas.device_plan import (
    ConfirmPlanRequest,
    DraftDevicesRequest,
    DraftPlanRequest,
    PlanPage,
    PlanResponse,
    RefinePlanRequest,
    plan_response,
    plan_summary,
)
from app.services import device_plan_flow as flow
from app.services import device_plan_store as store
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AIClient,
    ai_is_configured,
    get_ai_client,
)
from app.services.device_plan import PlanRefused

ADMIN_ASSISTANT_DISABLED_DETAIL = "The AI assistant for administrators is disabled"

_get_current_user, require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)


def require_admin_assistant() -> None:
    """The default-off setting, enforced at the route and not only hidden on the page."""
    if not settings.ai_admin_assistant_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, ADMIN_ASSISTANT_DISABLED_DETAIL)


def require_provider() -> None:
    if not ai_is_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, AI_NOT_CONFIGURED_DETAIL)


async def the_person(
    admin: dict = Depends(require_admin), token: str = Depends(bearer_token)
) -> flow.Person:
    return flow.Person(id=uuid.UUID(admin["sub"]), name=admin.get("username") or "", token=token)


router = APIRouter(
    prefix="/admin/plans", tags=["admin-plans"], dependencies=[Depends(require_admin_assistant)]
)


def refusal_of(exc: PlanRefused) -> HTTPException:
    return HTTPException(exc.status_code, {"code": exc.code, "message": exc.message})


@router.post("", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def draft_plan(
    body: DraftPlanRequest,
    person: flow.Person = Depends(the_person),
    _provider: None = Depends(require_provider),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Draft up to 50 devices from a text, check them against the inventory without storing
    anything there, and store the plan. Creates no device."""
    try:
        plan = await flow.draft(
            db,
            ai,
            person,
            template_id=body.template_id,
            topology_type=body.topology_type,
            text=body.text,
        )
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)


@router.post("/{plan_id}/devices", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def draft_devices_on_new_template(
    plan_id: uuid.UUID,
    body: DraftDevicesRequest,
    person: flow.Person = Depends(the_person),
    _provider: None = Depends(require_provider),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Draft up to 50 devices from a text on the template one of the caller's open plans creates.
    Makes a new plan of both and creates nothing. The old one stays."""
    try:
        plan = await flow.draft_on_planned(
            db, ai, person, plan_id, topology_type=body.topology_type, text=body.text
        )
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)


@router.post("/{plan_id}/refine", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def refine_plan(
    plan_id: uuid.UUID,
    body: RefinePlanRequest,
    person: flow.Person = Depends(the_person),
    _provider: None = Depends(require_provider),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Make a new plan from one of the caller's and a remark. The old one stays."""
    try:
        plan = await flow.refine(db, ai, person, plan_id, body.remark)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)


@router.post("/{plan_id}/again", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def plan_again(
    plan_id: uuid.UUID,
    person: flow.Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Make a new plan from the devices of a confirmed one that were refused or not tried,
    without the model."""
    try:
        plan = await flow.again(db, person, plan_id)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)


@router.post("/{plan_id}/confirm", response_model=PlanResponse)
async def confirm_plan(
    plan_id: uuid.UUID,
    body: ConfirmPlanRequest,
    person: flow.Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Create what the plan whose fingerprint was shown holds, once, as the caller. A plan that
    creates more than devices needs `writes`, the counts of what was shown. A plan that is
    confirmed already answers what became of it and creates nothing."""
    try:
        plan, results = await flow.confirm(
            db,
            person,
            plan_id,
            shown_fingerprint=body.fingerprint,
            for_all=body.passwords,
            for_row=body.row_passwords,
            shown_writes=body.writes and flow.Writes(**body.writes.model_dump()),
        )
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, results, person.id)


@router.get("", response_model=PlanPage)
async def list_plans(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    person: flow.Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanPage:
    """The caller's own plans and every confirmed one, newest first."""
    plans, total = await store.page(db, person.id, skip=skip, limit=limit)
    items = [plan_summary(plan, store.outcomes_now(plan), person.id) for plan in plans]
    return PlanPage(items=items, total=total, skip=skip, limit=limit)


@router.get("/{plan_id}", response_model=PlanResponse)
async def get_plan(
    plan_id: uuid.UUID,
    person: flow.Person = Depends(the_person),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """One plan. Reading one with devices of unknown outcome looks for them again."""
    try:
        plan, results = await flow.open_plan(db, person, plan_id)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, results, person.id)
