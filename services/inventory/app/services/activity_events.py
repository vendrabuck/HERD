"""A committed config version is a person's action on a device through HERD (issue #1945,
CFG-VER-16).

`stage_config_version_activity` stages the version's `device.activity` event, kind
`config_version`, in the caller's transaction. `_commit_new_version`
(`app.routers.device_configs`) calls it in EACH allocation attempt, before that
attempt's commit: a number collision rolls the attempt back, the staged row with it,
so exactly one event exists for the version that commits and none for a write that
is refused. The payload is the shared contract's (`herd_common.activity`): the device,
a null reservation (a version names none; reservations attributes it by device and
time, RES-ACTIVITY-3), the kind, and the version's creation instant. Never the
configuration, its description, or who wrote it.

The event travels on `CONFIG_VERSION_ACTIVITY_SUBJECT`, a subject of the
`HERD_INVENTORY` stream (`herd.inventory.*`) inventory owns and declares at startup
(`app.main`).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from herd_common.activity import ActivityKind, build_activity_event
from herd_common.outbox import enqueue_event
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox import OutboxEvent

INVENTORY_STREAM = "HERD_INVENTORY"
INVENTORY_STREAM_SUBJECTS = ("herd.inventory.*",)
CONFIG_VERSION_ACTIVITY_SUBJECT = "herd.inventory.activity"


async def stage_config_version_activity(
    db: AsyncSession, *, device_id: uuid.UUID, occurred_at: datetime
) -> uuid.UUID:
    """Stage one `device.activity` event of kind `config_version` for `device_id` in
    `db`'s transaction and return its event id. Commits nothing: the caller commits it
    with the version row. Raises ValueError for an `occurred_at` without an offset
    (`build_activity_event`)."""
    payload = build_activity_event(
        device_id=device_id,
        reservation_id=None,
        kind=ActivityKind.CONFIG_VERSION,
        occurred_at=occurred_at,
    )
    return await enqueue_event(db, OutboxEvent, CONFIG_VERSION_ACTIVITY_SUBJECT, payload)
