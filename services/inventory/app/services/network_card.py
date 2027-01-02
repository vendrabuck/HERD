"""The port template a dynamic instance's ports are made from (ADR 0021, issue #2653).

Every port has a port template (INV-PORT-3). A dynamic template may name the one its
instances' ports get (`port_template_id`, INV-TPL-36); when it names none they get
"Network card", a port template inventory stores itself at startup (INV-TPL-37), so that a
recipe that reports its network cards needs nothing set up first.

"Network card" is known by its fixed id, not by its name: an admin may rename it and edit
it like any port template. It cannot be deleted.
"""

import itertools
import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.template import DeviceTemplate
from app.services.db_refusal import UNIQUE_VIOLATION, sqlstate_of

logger = logging.getLogger(__name__)

NETWORK_CARD_TEMPLATE_ID = uuid.UUID("6e657477-6f72-4b20-8361-726400000001")
NETWORK_CARD_TEMPLATE_NAME = "Network card"

PORT_TEMPLATE_UNKNOWN_DETAIL = "Port template does not exist"
NOT_A_PORT_TEMPLATE_DETAIL = "port_template_id must name a port template"
NETWORK_CARD_DELETE_DETAIL = (
    "Cannot delete template: the network cards of dynamic instances are made from it when "
    "their template names no other"
)
NETWORK_CARD_MISSING_DETAIL = (
    "The port template for network cards is not stored; restart the inventory service, "
    "which stores it at startup"
)


async def ensure_network_card_template(session_factory) -> None:
    """Store "Network card" when no template has its id. Run at every startup.

    A name another template has already is left to it, and the next free one of
    "Network card (2)", "Network card (3)", and so on is taken. A replica that stored it
    first is found by the id after the refused insert."""
    async with session_factory() as db:
        for n in itertools.count(1):
            if await db.get(DeviceTemplate, NETWORK_CARD_TEMPLATE_ID) is not None:
                return
            name = NETWORK_CARD_TEMPLATE_NAME + (f" ({n})" if n > 1 else "")
            db.add(
                DeviceTemplate(
                    id=NETWORK_CARD_TEMPLATE_ID,
                    name=name,
                    template_type="port",
                    description="A network card of a dynamic instance, as its recipe reported it",
                    sections=[{"name": NETWORK_CARD_TEMPLATE_NAME, "fields": []}],
                )
            )
            try:
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                if sqlstate_of(exc) != UNIQUE_VIOLATION:
                    raise
            else:
                logger.info("Port template '%s' created.", name)
                return


async def validate_port_template(db: AsyncSession, port_template_id: uuid.UUID) -> None:
    """422 unless the id names a template of type `port`. Its row is held until the caller
    commits, so it is not deleted before the naming is stored."""
    template_type = (
        await db.execute(
            select(DeviceTemplate.template_type)
            .where(DeviceTemplate.id == port_template_id)
            .with_for_update(read=True, key_share=True)
        )
    ).scalar_one_or_none()
    if template_type is None:
        raise HTTPException(status_code=422, detail=PORT_TEMPLATE_UNKNOWN_DETAIL)
    if template_type != "port":
        raise HTTPException(status_code=422, detail=NOT_A_PORT_TEMPLATE_DETAIL)


async def port_template_for(db: AsyncSession, template: DeviceTemplate) -> DeviceTemplate:
    """The port template of the dynamic `template`'s instances, its row held until the
    caller commits. It is there: the foreign key keeps one that is named, and
    "Network card" cannot be deleted. Were it gone all the same, the answer is a 503, which
    execution tries again, and no instance is stored without its ports."""
    found = await db.execute(
        select(DeviceTemplate)
        .where(DeviceTemplate.id == (template.port_template_id or NETWORK_CARD_TEMPLATE_ID))
        .with_for_update(read=True, key_share=True, of=DeviceTemplate)
    )
    port_template = found.scalar_one_or_none()
    if port_template is None:
        raise HTTPException(status_code=503, detail=NETWORK_CARD_MISSING_DETAIL)
    return port_template
