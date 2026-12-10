"""Which runs are a person's action on a device through HERD (issue #1944, CFG-RUN-11).

`INITIATOR_KINDS` classifies every `RunInitiator`: a counted initiator maps to the
`device.activity` kind its run is reported as, an initiator HERD acts on by itself maps
to None. `create_execution_run` classifies the initiator with `activity_kind` before it
adds the run row to the session, then calls `stage_run_activity` with the kind before
its commit, so a counted run's event is an outbox row in the same transaction as the
run row: the run row and its event commit together or not at all.

Counted: a run a person started (`user`, which covers inventory's immediate apply and
the AI commit's configure step, both of which forward the caller's token), one started
with an API token, a scheduled apply firing, and an admin's retry. Not counted: the
health poll, the device check, the wiring reconcile (the echo of a fork save), a
dynamic-instance recipe step (provisioning), and `unknown`, which no writer names.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from herd_common.activity import ACTIVITY_SUBJECT, ActivityKind, build_activity_event
from herd_common.outbox import enqueue_event
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_run import RunInitiator
from app.models.outbox import OutboxEvent

INITIATOR_KINDS: dict[RunInitiator, ActivityKind | None] = {
    RunInitiator.USER: ActivityKind.RUN_USER,
    RunInitiator.API_TOKEN: ActivityKind.RUN_API_TOKEN,
    RunInitiator.SCHEDULED_APPLY: ActivityKind.RUN_SCHEDULED_APPLY,
    RunInitiator.RETRY: ActivityKind.RUN_RETRY,
    RunInitiator.HEALTH_POLL: None,
    RunInitiator.DEVICE_CHECK: None,
    RunInitiator.WIRING: None,
    RunInitiator.DYNAMIC_INSTANCE: None,
    RunInitiator.UNKNOWN: None,
}


def activity_kind(initiator: RunInitiator) -> ActivityKind | None:
    """The kind a run of `initiator` is counted as, or None when it is not counted.

    Raises KeyError for an initiator the table does not classify;
    `create_execution_run` calls it before it adds the run row to the session, so a
    value added to `RunInitiator` writes no run, and leaves none pending in the
    caller's session, until it is classified here."""
    return INITIATOR_KINDS[RunInitiator(initiator)]


async def stage_run_activity(
    db: AsyncSession,
    *,
    kind: ActivityKind | None,
    device_id: uuid.UUID,
    reservation_id: uuid.UUID | None,
    occurred_at: datetime,
) -> uuid.UUID | None:
    """Stage the run's `device.activity` event of `kind` (the run initiator's
    `activity_kind`) in `db`'s transaction; returns the event id, or None when `kind`
    is None (the run is not counted) and nothing was staged. Commits nothing."""
    if kind is None:
        return None
    payload = build_activity_event(
        device_id=device_id, reservation_id=reservation_id, kind=kind, occurred_at=occurred_at
    )
    return await enqueue_event(db, OutboxEvent, ACTIVITY_SUBJECT, payload)
