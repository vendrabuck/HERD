import copy
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from herd_common.validation_errors import LARGE_JSON_BODY_BYTES, extends_body_limit
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user_payload
from app.models.template import TopologyTemplate
from app.models.topology import Topology, TopologyVersion
from app.schemas.template import (
    InstantiateRequest,
    PaginatedTemplateResponse,
    TemplateCreate,
    TemplateDetail,
    TemplateFromTopologyRequest,
    TemplateUpdate,
)
from app.schemas.topology import TopologyDetail
from app.services.canvas_nodes import is_device_node, is_element_node, strip_device_nodes
from app.services.canvas_shape import require_readable_canvas

router = APIRouter(prefix="/templates", tags=["topology-templates"])


def _is_admin(payload: dict) -> bool:
    return payload.get("role") in ("admin", "superadmin")


def _can_manage(template: TopologyTemplate, payload: dict) -> bool:
    if _is_admin(payload):
        return True
    return str(template.created_by) == payload["sub"]


def _duplicate_name(name: str | None) -> HTTPException:
    """The one 409 every template write route answers for a name collision."""
    return HTTPException(status_code=409, detail=f"Template name {name!r} already exists")


async def _commit_template(
    db: AsyncSession, template: TopologyTemplate, name: str | None
) -> TopologyTemplate:
    """Commit a template write and read the row back; a taken name is `_duplicate_name`."""
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _duplicate_name(name)
    await db.refresh(template)
    return template


def _without_stray_device(node: dict[str, Any]) -> dict[str, Any]:
    """Copy of an element node with any ``data.device`` removed (issue #1005).

    Template saves before #1005 wrote ``device: {role: ...}`` onto element nodes; an
    element is never a role, so every template read and write drops that key.
    """
    n = copy.deepcopy(node)
    data = n.get("data")
    if isinstance(data, dict):
        data.pop("device", None)
    return n


def _normalize_template_canvas(canvas_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop stray ``data.device`` keys from element nodes; everything else untouched."""
    if not isinstance(canvas_data, dict):
        return canvas_data
    nodes = canvas_data.get("nodes")
    if not isinstance(nodes, list):
        return canvas_data
    if not any(
        is_element_node(n) and isinstance(n.get("data"), dict) and "device" in n["data"]
        for n in nodes
    ):
        return canvas_data
    return {
        **canvas_data,
        "nodes": [_without_stray_device(n) if is_element_node(n) else n for n in nodes],
    }


def _extract_role_template(canvas_data: dict[str, Any]) -> dict[str, Any]:
    """Walk the canvas and replace each device id with an inferred role label.

    Roles are derived from `node.data.device.template_name` plus a counter, so
    repeated templates produce stable `<template>-1`, `<template>-2`, etc.
    Only device nodes (``is_device_node``, the same shape test the rest of cabling
    uses) become roles; network elements and any other node pass through untouched
    (issue #1005), an element losing only a stray ``data.device``. Edges are kept
    verbatim, so element attachments survive the round trip.
    """
    if not canvas_data:
        return {"nodes": [], "edges": []}

    nodes = canvas_data.get("nodes") or []
    edges = canvas_data.get("edges") or []

    counters: dict[str, int] = {}
    new_nodes: list[dict[str, Any]] = []
    for node in nodes:
        if is_element_node(node):
            new_nodes.append(_without_stray_device(node))
            continue
        if not is_device_node(node):
            new_nodes.append(copy.deepcopy(node))
            continue
        n = copy.deepcopy(node)
        data = n["data"]
        device = data["device"]
        template_name = (
            device.get("template_name") or data.get("label") or "device"
        ).strip().lower().replace(" ", "-") or "device"
        counters[template_name] = counters.get(template_name, 0) + 1
        role = f"{template_name}-{counters[template_name]}"
        data["device"] = {"role": role}
        new_nodes.append(n)

    return {"nodes": new_nodes, "edges": copy.deepcopy(edges)}


def _instantiate_canvas(
    canvas_data: dict[str, Any], role_assignments: dict[str, uuid.UUID]
) -> dict[str, Any]:
    """Build a fresh canvas where each role is replaced by the assigned device id."""
    if not canvas_data:
        return {"nodes": [], "edges": []}

    new_nodes: list[dict[str, Any]] = []
    for node in canvas_data.get("nodes") or []:
        if is_element_node(node):
            # A stored pre-#1005 template may carry a role on an element node;
            # an element is never a role, so it is neither demanded nor assigned.
            new_nodes.append(_without_stray_device(node))
            continue
        if not is_device_node(node):
            new_nodes.append(copy.deepcopy(node))
            continue
        n = copy.deepcopy(node)
        device = n["data"]["device"]
        role = device.get("role")
        if not role:
            new_nodes.append(n)
            continue
        if role not in role_assignments:
            raise HTTPException(
                status_code=422,
                detail=f"missing assignment for role {role!r}",
            )
        device_data = n.setdefault("data", {}).setdefault("device", {})
        device_data["id"] = str(role_assignments[role])
        new_nodes.append(n)

    return {
        "nodes": new_nodes,
        "edges": copy.deepcopy(canvas_data.get("edges") or []),
    }


@router.get("", response_model=PaginatedTemplateResponse)
async def list_templates(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    total = (await db.execute(select(func.count()).select_from(TopologyTemplate))).scalar() or 0
    rows = (
        (
            await db.execute(
                select(TopologyTemplate)
                # Most recently updated first, then id ascending (issue #1589).
                .order_by(TopologyTemplate.updated_at.desc(), TopologyTemplate.id)
                .offset(skip)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return PaginatedTemplateResponse(items=list(rows), total=total, skip=skip, limit=limit)


@router.post("", response_model=TemplateDetail, status_code=status.HTTP_201_CREATED)
# A template carries a canvas: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def create_template(
    body: TemplateCreate,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    template = TopologyTemplate(
        name=body.name,
        description=body.description,
        # A caller-authored template canvas is raw input like any other write
        # boundary: strip before it is ever stored.
        canvas_data=None
        if body.canvas_data is None
        else strip_device_nodes(_normalize_template_canvas(body.canvas_data)),
        created_by=uuid.UUID(payload["sub"]),
        owner_name=payload.get("username", ""),
    )
    db.add(template)
    return await _commit_template(db, template, body.name)


@router.post(
    "/from-topology/{topology_id}",
    response_model=TemplateDetail,
    status_code=status.HTTP_201_CREATED,
)
async def create_template_from_topology(
    topology_id: uuid.UUID,
    body: TemplateFromTopologyRequest,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    topology = await db.get(Topology, topology_id)
    if not topology:
        raise HTTPException(status_code=404, detail="Topology not found")
    await require_readable_canvas(topology.canvas_data, kind="topology", row_id=topology.id)

    # _extract_role_template already reduces every device dict to {"role": ...},
    # a minimal shape with nothing outside the allowlist by construction; strip
    # again anyway (cheap, idempotent) since this canvas becomes its own stored
    # row.
    role_canvas = strip_device_nodes(_extract_role_template(topology.canvas_data or {}))
    template = TopologyTemplate(
        name=body.name,
        description=body.description,
        canvas_data=role_canvas,
        created_by=uuid.UUID(payload["sub"]),
        owner_name=payload.get("username", ""),
    )
    db.add(template)
    return await _commit_template(db, template, body.name)


@router.get("/{template_id}", response_model=TemplateDetail)
async def get_template(
    template_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    template = await db.get(TopologyTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    await require_readable_canvas(template.canvas_data, kind="template", row_id=template.id)
    # Read-side strip (belt and braces, see routes/topologies.py's
    # get_topology): never mutates the ORM object, only the response value.
    detail = TemplateDetail.model_validate(template)
    # Also drop a stray pre-#1005 role off element nodes, so a stored legacy
    # template never lists an element as a role to assign.
    detail.canvas_data = strip_device_nodes(_normalize_template_canvas(detail.canvas_data))
    return detail


@router.put("/{template_id}", response_model=TemplateDetail)
# A template carries a canvas: a large JSON body (issue #1484).
@extends_body_limit(lambda: LARGE_JSON_BODY_BYTES)
async def update_template(
    template_id: uuid.UUID,
    body: TemplateUpdate,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    template = await db.get(TopologyTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    if not _can_manage(template, payload):
        raise HTTPException(status_code=403, detail="Not authorized to modify this template")
    if body.canvas_data is None:
        # As a topology PUT: the answer carries the stored canvas.
        await require_readable_canvas(template.canvas_data, kind="template", row_id=template.id)

    if body.name is not None:
        template.name = body.name
    if body.description is not None:
        template.description = body.description
    if body.canvas_data is not None:
        template.canvas_data = strip_device_nodes(_normalize_template_canvas(body.canvas_data))
    return await _commit_template(db, template, body.name)


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(
    template_id: uuid.UUID,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    template = await db.get(TopologyTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    if not _can_manage(template, payload):
        raise HTTPException(status_code=403, detail="Not authorized to delete this template")
    await db.delete(template)
    await db.commit()


@router.post(
    "/{template_id}/instantiate",
    response_model=TopologyDetail,
    status_code=status.HTTP_201_CREATED,
)
async def instantiate_template(
    template_id: uuid.UUID,
    body: InstantiateRequest,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncSession = Depends(get_db),
):
    template = await db.get(TopologyTemplate, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    await require_readable_canvas(template.canvas_data, kind="template", row_id=template.id)

    role_assignments = body.role_assignments or {}
    # This creates a real Topology/TopologyVersion row directly, bypassing
    # routes/topologies.py's own create path, so it is its own write boundary.
    new_canvas = strip_device_nodes(
        _instantiate_canvas(template.canvas_data or {}, role_assignments)
    )

    topology = Topology(
        name=body.name,
        created_by=uuid.UUID(payload["sub"]),
        owner_name=payload.get("username", ""),
        canvas_data=new_canvas,
    )
    db.add(topology)
    await db.flush()

    snapshot = TopologyVersion(
        topology_id=topology.id,
        version_number=1,
        canvas_data=new_canvas,
        name=topology.name,
        description=f"Instantiated from template {template.name}",
        created_by=uuid.UUID(payload["sub"]),
        author_name=payload.get("username", ""),
    )
    db.add(snapshot)

    await db.commit()
    await db.refresh(topology)
    return topology
