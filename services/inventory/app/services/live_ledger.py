"""Execution's live dynamic-instance ledger rows, asked before inventory lets go of what
they need (issues #2004 and #2005).

Teardown of a dynamic instance reads its ledger row's template (the recipe driver and
the sections) and the hypervisor the row names, and every recipe step of an instance
must run with the driver and the hypervisor it was created with. Inventory cannot read
execution's ledger, and a live row (`CREATING` or `ACTIVE`) can exist with no instance
device, so five admin writes ask execution first: a change of a dynamic template's
`driver_id` or `hypervisor_id` (INV-TPL-33), a delete of a dynamic template
(INV-TPL-19), a hypervisor delete (INV-HYP-7), and a change of the switch device a
hypervisor names (INV-HYP-19). Each holds the template's row
`FOR UPDATE`, or the hypervisor's `FOR NO KEY UPDATE`, from before the ask until it
commits (`set_lock_timeout` with ADMIN_LOCK_TIMEOUT_MS bounds every lock wait of it),
and execution's create reads both rows again `FOR SHARE` after it commits its ledger
row (`hold_recipe`, behind the internal route
`GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal`). So a create
either is counted by the ask or sees the committed write before any recipe step
(DYN-HOLD-2, DYN-HOLD-3 in `docs/specs/dynamic-resources.md`).

The ask fails closed. Only a 200 whose body is a JSON object holding `live_rows` as a
non-negative integer is a count: 0 lets the write go on, and any other count refuses it
with that write's 409. Every other outcome (a transport error, a timeout, any status but
200, a body `read_json_body` refuses, a count that is missing or not such an integer)
answers 503 `LIVE_ROWS_UNKNOWN_DETAIL` and changes nothing. A log line names the
status, the reason code, or the exception class, never the upstream's text.
"""

import asyncio
import logging
import uuid

import httpx
from fastapi import HTTPException
from herd_common.db_refusal import sqlstate_of
from herd_common.upstream_body import UpstreamBodyUnusable, is_page_total, read_json_body
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate

logger = logging.getLogger(__name__)

# The whole ask, connect to last byte, is cancelled past this many seconds and answers
# 503. It is the longest part of the time a write holds its row locked.
LIVE_ROWS_ASK_TIMEOUT_SECONDS = 3.0

# How long an admin write that asks waits for its template's or hypervisor's row lock,
# and for each later lock in its transaction (the foreign key checks of its UPDATE or
# DELETE), before it gives up with 409 `ROW_BUSY_DETAIL`: so a second admin write never
# queues behind one that is asking. A Postgres `lock_timeout`, set for the transaction.
ADMIN_LOCK_TIMEOUT_MS = 1000

# How long the hold read waits for EACH of its two shared row locks (the template's,
# then the hypervisor's) before it answers 503. A write holds its row at most
# LIVE_ROWS_ASK_TIMEOUT_SECONDS plus two lock waits of ADMIN_LOCK_TIMEOUT_MS plus its own
# statements, about 5 seconds, so a hold read that starts while a write asks waits for
# that write to commit and does not time out. The two waits together take at most
# 16 seconds, under execution's per-phase timeout of the hold read (18 seconds,
# RECIPE_HOLD_READ_TIMEOUT_SECONDS in its wiring/upstream.py), so the client hears the
# answer; tests/unit/test_recipe_hold_timeouts.py pins these relations.
RECIPE_HOLD_LOCK_TIMEOUT_MS = 8000

# Postgres's SQLSTATE for a lock wait that reached `lock_timeout`.
LOCK_NOT_AVAILABLE = "55P03"

# The answers. Fixed text: no upstream text, no driver, hypervisor, or template name.
LIVE_ROWS_UNKNOWN_DETAIL = (
    "The execution service could not say whether a dynamic instance still depends on "
    "this; nothing was changed. Try again once the execution service answers"
)
ROW_BUSY_DETAIL = (
    "Another change to this template or hypervisor is in progress; nothing was changed. Try again"
)
DRIVER_LIVE_ROWS_DETAIL = (
    "The driver of a dynamic template cannot be changed while execution still tracks an "
    "instance of the template (one being created, or one whose teardown has not "
    "finished); wait for it to be torn down, then edit the template"
)
HYPERVISOR_LIVE_ROWS_DETAIL = (
    "The hypervisor of a dynamic template cannot be changed while execution still "
    "tracks an instance of the template (one being created, or one whose teardown has "
    "not finished); wait for it to be torn down, then edit the template"
)
TEMPLATE_LIVE_ROWS_DETAIL = (
    "Cannot delete template: execution still tracks an instance of it (one being "
    "created, or one whose teardown has not finished)"
)
RECIPE_HOLD_BUSY_DETAIL = (
    "The template or the hypervisor is held by a change in progress; try again"
)
HYPERVISOR_DELETE_LIVE_ROWS_DETAIL = (
    "Cannot delete hypervisor: execution still tracks an instance on it (one being "
    "created, or one whose teardown has not finished)"
)
HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL = (
    "The switch device of a hypervisor cannot be changed or cleared while execution "
    "still tracks an instance on it (one being created, or one whose teardown has not "
    "finished); wait for it to be torn down, then edit the hypervisor"
)


def _is_postgres(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "postgresql"


async def set_lock_timeout(db: AsyncSession, milliseconds: int) -> None:
    """Bound every lock wait of the open transaction to `milliseconds` (Postgres
    `SET LOCAL lock_timeout`; it ends with the transaction). SQLite has no row locks
    and nothing is set."""
    if _is_postgres(db):
        await db.execute(text(f"SET LOCAL lock_timeout = '{int(milliseconds)}ms'"))


def is_lock_timeout(exc: BaseException) -> bool:
    """Whether `exc` is a lock wait that reached `lock_timeout` (SQLSTATE 55P03)."""
    return isinstance(exc, DBAPIError) and sqlstate_of(exc) == LOCK_NOT_AVAILABLE


async def refuse_lock_timeout(db: AsyncSession, exc: BaseException) -> None:
    """Answer 409 `ROW_BUSY_DETAIL`, after a rollback, when `exc` is a lock wait that
    reached the transaction's `lock_timeout`; return for any other error, which the
    caller re-raises. The one mapping of the lock timeout of the admin writes; a deadlock
    is answered for all of them by `db_refusal.answer_deadlock`."""
    if is_lock_timeout(exc):
        await db.rollback()
        raise HTTPException(status_code=409, detail=ROW_BUSY_DETAIL) from exc


async def live_rows(*, template_id: uuid.UUID | None = None, hypervisor_id=None) -> int:
    """Ask execution how many live ledger rows name `template_id` or `hypervisor_id`
    (exactly one is given). Raises HTTPException 503 `LIVE_ROWS_UNKNOWN_DETAIL` on any
    answer that is not a usable count (see the module docstring)."""
    if template_id is not None:
        name, key = "template_id", template_id
    else:
        name, key = "hypervisor_id", hypervisor_id
    url = f"{settings.execution_service_url.rstrip('/')}/internal/dynamic-instances/live-count"
    problem: str
    try:
        async with asyncio.timeout(LIVE_ROWS_ASK_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(timeout=LIVE_ROWS_ASK_TIMEOUT_SECONDS) as client:
                resp = await client.get(
                    url,
                    params={name: str(key)},
                    headers={"X-Internal-Token": settings.internal_api_token},
                )
    except (httpx.HTTPError, TimeoutError) as exc:
        problem = type(exc).__name__
    else:
        if resp.status_code != 200:
            problem = f"status {resp.status_code}"
        else:
            try:
                body = read_json_body(resp, expect=dict)
            except UpstreamBodyUnusable as exc:
                problem = exc.reason
            else:
                count = body.get("live_rows")
                if is_page_total(count):
                    return count
                problem = "wrong_field"
    logger.warning(
        "execution did not answer the live ledger row count for a %s (%s); refused",
        name.removesuffix("_id"),
        problem,
        extra={"action": "live_ledger_rows_unknown", name: str(key), "problem": problem},
    )
    raise HTTPException(status_code=503, detail=LIVE_ROWS_UNKNOWN_DETAIL)


async def refuse_while_live_rows(
    detail: str, *, template_id: uuid.UUID | None = None, hypervisor_id=None
) -> None:
    """409 `detail` when execution counts a live ledger row naming the key; 503 when it
    cannot answer (`live_rows`); nothing when the count is 0."""
    if await live_rows(template_id=template_id, hypervisor_id=hypervisor_id):
        raise HTTPException(status_code=409, detail=detail)


async def hold_recipe(db: AsyncSession, template_id: uuid.UUID, hypervisor_id: uuid.UUID) -> dict:
    """Whether the template exists (`template_found`), its `driver_id` and
    `hypervisor_id` (both None when it does not), and whether the hypervisor
    `hypervisor_id` exists, read with both rows held `FOR SHARE`, template first
    (DYN-HOLD-3).

    "Gone" is said in this answer, never by a 404, so execution cannot mistake a route
    that is not there (an older inventory's 404) for a deleted template. The locks wait
    for an admin write that holds either row locked across its ask of execution, at
    most RECIPE_HOLD_LOCK_TIMEOUT_MS each, so the read waits at most twice that; they
    end with the request's transaction. A wait past the bound raises the lock timeout
    (`is_lock_timeout`), which the route answers 503. SQLite has no row locks and
    ignores the clause.
    """
    await set_lock_timeout(db, RECIPE_HOLD_LOCK_TIMEOUT_MS)
    template = (
        await db.execute(
            select(DeviceTemplate.driver_id, DeviceTemplate.hypervisor_id)
            .where(DeviceTemplate.id == template_id)
            .with_for_update(read=True)
        )
    ).one_or_none()
    hypervisor = (
        await db.execute(
            select(Hypervisor.id).where(Hypervisor.id == hypervisor_id).with_for_update(read=True)
        )
    ).one_or_none()
    return {
        "template_found": template is not None,
        "driver_id": None if template is None else template.driver_id,
        "hypervisor_id": None if template is None else template.hypervisor_id,
        "hypervisor_found": hypervisor is not None,
    }
