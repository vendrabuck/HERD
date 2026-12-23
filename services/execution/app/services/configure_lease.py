"""One `configure` at a time per device (issue #2296, CFG-EXEC-22).

A real configure holds its device from before its run row is written until its driver
call has ended, by a row in `configure_leases`, so the rule holds across every execution
replica and every caller: inventory's immediate and scheduled applies, an AI commit, a
manual execute, a run retry. A configure that finds the device held is refused with 409
before anything is written or loaded. Nothing else reads this table: a health poll, a
wiring pass, a teardown, any other action, and a dry run (which changes no device)
neither wait for a lease nor are refused by one.

A stamp and not an advisory lock, for the reasons `wiring_claim` gives: a lock would pin
a connection for the length of the driver call, and would be gone with that connection
while the driver still runs.

The lease ends when the run does. When the process dies, or the request is cancelled
while its driver call runs on in a worker thread, it ends at `held_until`, which is
`configure_run_bound_seconds` after it was taken and is never moved. A driver call begins
only while it must still end before that (`latest_start`, checked by `start_by` in the
worker thread, so a wait for a thread counts), so an expired lease has no driver call
behind it.
"""

import logging
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from herd_common.configure_runs import CONFIGURE_IN_PROGRESS_ERROR, configure_run_bound_seconds
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.configure_lease import ConfigureLease
from app.services.wiring_claim import install_ms_per_action

logger = logging.getLogger(__name__)

CONFIGURE_IN_PROGRESS_DETAIL = {
    "error": CONFIGURE_IN_PROGRESS_ERROR,
    "message": (
        "Another configuration is being applied to this device, so this one was not sent. "
        "Try again when it has finished."
    ),
}

# Stored on a run whose driver call was not started because its lease could end first.
CONFIGURE_LEASE_SPENT_ERROR = (
    "not sent to the device: preparing the driver took too long; apply the configuration again"
)

# Kept free at the end of a lease for what no timer counts: starting the driver child and
# killing it at its timeout.
_CHILD_ALLOWANCE = timedelta(seconds=5)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _take(db: AsyncSession, device_id: uuid.UUID, holder: uuid.UUID) -> bool:
    """One statement, so of two contenders exactly one takes a free or expired lease."""
    now = _utc_now()
    held_until = now + timedelta(
        seconds=configure_run_bound_seconds(settings.execution_timeout_seconds)
    )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    taken = await db.scalar(
        insert(ConfigureLease)
        .values(device_id=device_id, holder=holder, held_until=held_until)
        .on_conflict_do_update(
            index_elements=["device_id"],
            set_={"holder": holder, "held_until": held_until},
            where=ConfigureLease.held_until <= now,
        )
        .returning(ConfigureLease.holder)
    )
    await db.commit()
    return taken is not None


async def _release(db: AsyncSession, device_id: uuid.UUID, holder: uuid.UUID) -> None:
    """Best effort: a lease this cannot remove ends at its `held_until`."""
    try:
        await db.execute(
            delete(ConfigureLease).where(
                ConfigureLease.device_id == device_id, ConfigureLease.holder == holder
            )
        )
        await db.commit()
    except Exception as exc:
        logger.warning(
            "Could not release the configure lease of device %s (%s); it ends by itself",
            device_id,
            type(exc).__name__,
        )


@asynccontextmanager
async def device_lease(db: AsyncSession, device_id: uuid.UUID, holder: uuid.UUID):
    """Hold the device for run `holder`, or raise the 409 that names it busy.

    A cancellation (a BaseException) does not release: the driver child may still run.
    """
    if not await _take(db, device_id, holder):
        logger.info("Configure of device %s refused: another one holds it", device_id)
        raise HTTPException(status_code=409, detail=CONFIGURE_IN_PROGRESS_DETAIL)
    try:
        yield
    except Exception:
        await _release(db, device_id, holder)
        raise
    await _release(db, device_id, holder)


class ConfigureLeaseSpent(Exception):
    """The driver call was not started: its lease is gone, or could end before it."""


async def latest_start(db: AsyncSession, device_id: uuid.UUID, holder: uuid.UUID) -> datetime:
    """The last moment at which the driver call of run `holder` ends inside its lease."""
    held_until = await db.scalar(
        select(ConfigureLease.held_until).where(
            ConfigureLease.device_id == device_id, ConfigureLease.holder == holder
        )
    )
    if held_until is None:
        raise ConfigureLeaseSpent
    if held_until.tzinfo is None:  # SQLite drops the zone
        held_until = held_until.replace(tzinfo=timezone.utc)
    return (
        held_until
        - _CHILD_ALLOWANCE
        - timedelta(
            seconds=max(1, settings.execution_timeout_seconds),
            milliseconds=install_ms_per_action(),
        )
    )


def start_by(latest: datetime, call: Callable[..., dict], **kwargs) -> dict:
    """Make the driver call, or raise when `latest` has passed. Runs in the worker thread."""
    if _utc_now() > latest:
        raise ConfigureLeaseSpent
    return call(**kwargs)
