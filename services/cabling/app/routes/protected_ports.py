"""GET /internal/protected-ports (ADR 0019 phase 1, BB-PROT-1).

Execution asks this before it drives a port: a port that is an end of a `shared`
connection is a backbone port HERD must never configure. Guarded by the internal
token, like every internal route.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from herd_common.internal_auth import internal_token_matches
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.connection import SHARING_SHARED, Connection
from app.schemas.connection import ProtectedPortsEntry, ProtectedPortsResponse

router = APIRouter(prefix="/internal", tags=["internal"])

PROTECTED_PORTS_MAX_DEVICES = 100


@router.get("/protected-ports", response_model=ProtectedPortsResponse)
async def get_protected_ports_internal(
    device_id: Annotated[
        list[uuid.UUID], Query(min_length=1, max_length=PROTECTED_PORTS_MAX_DEVICES)
    ],
    x_internal_token: str = Header(..., alias="X-Internal-Token"),
    db: AsyncSession = Depends(get_db),
):
    """The protected ports of 1 to 100 devices.

    One entry per distinct id asked for, in the order first asked, with the device's
    ports that are an end of a `shared` connection, distinct and sorted by name; an
    empty list when it has none (an unknown device included). No ids, or more than
    100, is 422; a wrong token 403 `Invalid internal token`.
    """
    if not internal_token_matches(x_internal_token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")
    asked = list(dict.fromkeys(device_id))
    ports: dict[uuid.UUID, set[str]] = {d: set() for d in asked}
    rows = (
        await db.execute(
            select(
                Connection.device_a_id,
                Connection.port_a,
                Connection.device_b_id,
                Connection.port_b,
            ).where(
                Connection.sharing == SHARING_SHARED,
                or_(Connection.device_a_id.in_(asked), Connection.device_b_id.in_(asked)),
            )
        )
    ).all()
    for da, pa, db_dev, pb in rows:
        for device, port in ((da, pa), (db_dev, pb)):
            if device in ports:
                ports[device].add(port)
    return ProtectedPortsResponse(
        devices=[ProtectedPortsEntry(device_id=d, ports=sorted(ports[d])) for d in asked]
    )
