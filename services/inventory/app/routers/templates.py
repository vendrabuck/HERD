import logging
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from herd_common.auth import caller_id
from herd_common.column_text import ColumnText
from herd_common.internal_auth import internal_token_matches
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.models.template import DeviceTemplate
from app.schemas.template import (
    PaginatedTemplateResponse,
    TemplateCreate,
    TemplateRecipeHoldResponse,
    TemplateResponse,
    TemplateUpdate,
)
from app.services.device_visibility import (
    dynamic_template_visible,
    dynamic_templates_exist,
    resolve_visible_dynamic_hypervisor_ids,
)
from app.services.field_redaction import answerable_sections, redact_template_sections
from app.services.live_ledger import RECIPE_HOLD_BUSY_DETAIL, hold_recipe, is_lock_timeout
from app.services.template_service import (
    create_template,
    delete_template,
    get_template,
    list_templates,
    update_template,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["templates"])


def _template_to_response(template: DeviceTemplate, *, redact: bool) -> TemplateResponse:
    """Build a template response.

    ``redact`` is required at every call site: a non-admin read passes True so
    each password field's default is masked (INV-RED-5); admin-only and
    internal reads pass False and return the sections as stored. A stored value
    that is not a list of objects, which this response cannot carry, is answered
    as no sections (INV-TPL-34).
    """
    if redact:
        sections = redact_template_sections(template.sections)
    else:
        sections = answerable_sections(template.sections)
    return TemplateResponse(
        id=template.id,
        name=template.name,
        template_type=template.template_type,
        driver_id=template.driver_id,
        driver_name=template.driver.name if template.driver else None,
        driver_sha256=template.driver.sha256 if template.driver else None,
        driver_filename=template.driver.filename if template.driver else None,
        hypervisor_id=template.hypervisor_id,
        port_template_id=template.port_template_id,
        connection_type=template.driver.connection_type if template.driver else None,
        exclusive=template.exclusive,
        icon=template.icon,
        description=template.description,
        vendor=template.vendor,
        model=template.model,
        part_number=template.part_number,
        sections=sections,
        created_at=template.created_at,
        updated_at=template.updated_at,
        created_by=template.created_by,
        modified_by=template.modified_by,
        poll_interval_seconds=template.poll_interval_seconds,
    )


@router.get("/templates", response_model=PaginatedTemplateResponse)
async def get_templates(
    template_type: ColumnText | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """List templates. Available to all authenticated users.

    A non-admin read masks each password field's non-empty default (INV-RED-5).

    A non-admin sees a dynamic template only when it is visible to them through
    its hypervisor's device group (issue #1053); every other template is listed
    for everyone. The visibility lookup runs only when the listing can contain a
    dynamic template (the type filter allows one and at least one exists), and
    it fails closed (503) when auth cannot answer.
    """
    # The same admin test the device reads use for INV-RED-1.
    redact = payload.get("role", "user") not in ("admin", "superadmin")
    visible_hv = None
    if template_type in (None, "dynamic") and await dynamic_templates_exist(db):
        visible_hv = await resolve_visible_dynamic_hypervisor_ids(db, payload, authorization)
    templates, total = await list_templates(
        db,
        template_type=template_type,
        skip=skip,
        limit=limit,
        visible_dynamic_hypervisor_ids=visible_hv,
    )
    return PaginatedTemplateResponse(
        items=[_template_to_response(t, redact=redact) for t in templates],
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/templates/{template_id}", response_model=TemplateResponse)
async def get_template_by_id(
    template_id: uuid.UUID,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(get_current_user_payload),
):
    """Get a single template. Available to all authenticated users.

    A non-admin read masks each password field's non-empty default (INV-RED-5).

    A dynamic template hidden from a non-admin (issue #1053) answers the same
    404 and detail as an unknown id, so this read cannot tell the two apart; a
    reservation naming it is refused as not found for the same reason.
    """
    template = await get_template(db, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    if template.template_type == "dynamic":
        visible_hv = await resolve_visible_dynamic_hypervisor_ids(db, payload, authorization)
        if not dynamic_template_visible(template, visible_hv):
            raise HTTPException(status_code=404, detail="Template not found")
    redact = payload.get("role", "user") not in ("admin", "superadmin")
    return _template_to_response(template, redact=redact)


@router.get("/templates/{template_id}/internal", response_model=TemplateResponse)
async def get_template_by_id_internal(
    template_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Get a single template. Internal service-to-service endpoint, guarded by token."""
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    template = await get_template(db, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    return _template_to_response(template, redact=False)


@router.get(
    "/templates/{template_id}/recipe-hold/{hypervisor_id}/internal",
    response_model=TemplateRecipeHoldResponse,
)
async def get_template_recipe_hold_internal(
    template_id: uuid.UUID,
    hypervisor_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    x_internal_token: str = Header(...),
):
    """Execution's hold read of a dynamic instance's create (DYN-HOLD-3, issues #2004
    and #2005). Internal service-to-service endpoint, guarded by token.

    Takes the template row, then the hypervisor row `hypervisor_id`, `FOR SHARE` for
    the request's transaction (`live_ledger.hold_recipe`), so it waits for an admin
    write that holds either locked across its ask of execution, and answers whether the
    template exists (`template_found`), its `driver_id` and `hypervisor_id`, and whether
    that hypervisor exists. An unknown template is a 200 with `template_found` false,
    never a 404: execution reads only this route's own answer as "gone", and any 404
    (an inventory without this route answers one) as a failure to retry. A lock wait
    past `RECIPE_HOLD_LOCK_TIMEOUT_MS` answers 503 `RECIPE_HOLD_BUSY_DETAIL`.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    try:
        hold = await hold_recipe(db, template_id, hypervisor_id)
    except DBAPIError as exc:
        if is_lock_timeout(exc):
            raise HTTPException(status_code=503, detail=RECIPE_HOLD_BUSY_DETAIL) from exc
        raise
    return TemplateRecipeHoldResponse(**hold)


@router.post(
    "/templates",
    response_model=TemplateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_new_template(
    body: TemplateCreate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Create a device template. Admin or superadmin only."""
    template = await create_template(db, body, created_by=caller_id(payload))
    logger.info(
        "Template created: %s",
        template.name,
        extra={"action": "template_create", "template_id": str(template.id)},
    )
    return _template_to_response(template, redact=False)


@router.put("/templates/{template_id}", response_model=TemplateResponse)
async def update_template_by_id(
    template_id: uuid.UUID,
    body: TemplateUpdate,
    db: AsyncSession = Depends(get_db),
    payload: dict = Depends(require_admin),
):
    """Update a device template. Admin or superadmin only."""
    template = await update_template(db, template_id, body, modified_by=uuid.UUID(payload["sub"]))
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    logger.info(
        "Template updated: %s",
        template_id,
        extra={"action": "template_update", "template_id": str(template_id)},
    )
    return _template_to_response(template, redact=False)


@router.delete("/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template_by_id(
    template_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """Delete a device template. Admin or superadmin only. Fails if devices reference it."""
    deleted = await delete_template(db, template_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Template not found")
    logger.info(
        "Template deleted: %s",
        template_id,
        extra={"action": "template_delete", "template_id": str(template_id)},
    )
