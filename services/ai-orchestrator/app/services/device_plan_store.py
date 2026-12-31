"""The one place that reads and writes stored plans of devices (ADR 0020, issue #2592).

What the review shows is inserted once. After that only two writes exist: the confirm's
compare-and-swap (`mark_confirmed`), which also removes the assistant's explanation, and the
results (`store_results`), which only ever add.
Every function that writes ends its transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.models.device_plan import CONFIRMED, DONE, OPEN, DevicePlan
from app.services.device_plan_inventory import IMPORT_TIMEOUT_SECONDS
from app.services.device_plan_results import (
    LOST_ANSWER_TEXT,
    Results,
    RowOutcome,
    RowResult,
    in_utc,
    merged,
    not_sent_rows,
    outcome_counts,
)

# How long a plan nobody confirmed is kept. A confirmed one is kept (ADR 0020).
OPEN_PLAN_HOURS = 24


# What the list shows of a plan. Everything else, its rows and results first, can be large and
# is not read: touching it on a plan of the list raises.
_OF_THE_LIST = (
    DevicePlan.id,
    DevicePlan.person_id,
    DevicePlan.person_name,
    DevicePlan.from_plan_id,
    DevicePlan.template_name,
    DevicePlan.topology_type,
    DevicePlan.state,
    DevicePlan.device_count,
    DevicePlan.refused_count,
    DevicePlan.outcome_counts,
    DevicePlan.created_at,
    DevicePlan.confirmed_by_name,
    DevicePlan.confirmed_at,
    DevicePlan.finished_at,
)


def _oldest_open() -> datetime:
    return datetime.now(UTC) - timedelta(hours=OPEN_PLAN_HOURS)


def _kept():
    """An open plan past its day is gone, whether or not the sweeper has been by."""
    return or_(DevicePlan.state != OPEN, DevicePlan.created_at >= _oldest_open())


def _may_read(person_id: uuid.UUID):
    """A person's own plans, and what became of every confirmed one."""
    return or_(DevicePlan.person_id == person_id, DevicePlan.state != OPEN)


async def insert(db: AsyncSession, plan: DevicePlan) -> DevicePlan:
    db.add(plan)
    await db.flush()
    await db.refresh(plan)
    await db.commit()
    return plan


async def readable(db: AsyncSession, plan_id: uuid.UUID, person_id: uuid.UUID) -> DevicePlan | None:
    query = select(DevicePlan).where(DevicePlan.id == plan_id, _kept(), _may_read(person_id))
    return (await _fresh(db, query)).scalar_one_or_none()


async def own(db: AsyncSession, plan_id: uuid.UUID, person_id: uuid.UUID) -> DevicePlan | None:
    """The plan when this person made it: only they refine it, confirm it, or make another
    from it."""
    query = select(DevicePlan).where(
        DevicePlan.id == plan_id, _kept(), DevicePlan.person_id == person_id
    )
    return (await _fresh(db, query)).scalar_one_or_none()


async def _fresh(db: AsyncSession, query):
    return await db.execute(query.execution_options(populate_existing=True))


async def page(
    db: AsyncSession, person_id: uuid.UUID, *, skip: int, limit: int
) -> tuple[list[DevicePlan], int]:
    """The plans this person may read, newest first, without their rows and results
    (`_OF_THE_LIST`), and how many there are."""
    where = and_(_kept(), _may_read(person_id))
    total = (await db.execute(select(func.count()).select_from(DevicePlan).where(where))).scalar()
    query = (
        select(DevicePlan)
        .options(load_only(*_OF_THE_LIST, raiseload=True))
        .where(where)
        .order_by(DevicePlan.created_at.desc(), DevicePlan.id)
        .offset(skip)
        .limit(limit)
    )
    return list((await _fresh(db, query)).scalars().all()), total or 0


async def mark_confirmed(
    db: AsyncSession, plan_id: uuid.UUID, person_id: uuid.UUID, person_name: str
) -> datetime | None:
    """THE compare-and-swap of a confirm: when it was confirmed, or None when another
    confirm was first (or the plan is gone). Committed before the caller sends anything.
    It removes the assistant's explanation, whose words nobody judged and which can repeat
    a password the person pasted: from here on every admin reads the plan, and it is kept.

    The time is the database's own, the clock inventory's `created_at` comes from.
    """
    swap = (
        update(DevicePlan)
        .where(
            DevicePlan.id == plan_id, DevicePlan.person_id == person_id, DevicePlan.state == OPEN
        )
        .values(
            state=CONFIRMED,
            confirmed_by=person_id,
            confirmed_by_name=person_name,
            confirmed_at=func.now(),
            explanation="",
        )
        .returning(DevicePlan.confirmed_at)
        .execution_options(synchronize_session=False)
    )
    confirmed_at = (await db.execute(swap)).scalar_one_or_none()
    await db.commit()
    return in_utc(confirmed_at) if confirmed_at else None


def _answer_was_lost(plan: DevicePlan) -> bool:
    """Whether a confirm left no result within the import's own timeout: it stopped, or lost
    the answer, so the rows it sent are not known."""
    if plan.state != CONFIRMED:
        return False
    waited = datetime.now(UTC) - in_utc(plan.confirmed_at)
    return waited >= timedelta(seconds=IMPORT_TIMEOUT_SECONDS)


def outcomes_now(plan: DevicePlan) -> dict[str, int] | None:
    """The counts of `results_now`, from a plan of the list, which has no rows."""
    if plan.outcome_counts is not None:
        return {o.value: plan.outcome_counts[o] for o in RowOutcome if o in plan.outcome_counts}
    if not _answer_was_lost(plan):
        return None
    sent = plan.device_count - plan.refused_count
    lost = {RowOutcome.NOT_KNOWN: sent, RowOutcome.NOT_TRIED: plan.refused_count}
    return {outcome.value: count for outcome, count in lost.items() if count}


def results_now(plan: DevicePlan) -> Results | None:
    """What is known of the plan's rows, or None while nothing is: it is open, or its
    import may still be running."""
    if plan.results is not None:
        return {int(number): RowResult.read(stored) for number, stored in plan.results.items()}
    if not _answer_was_lost(plan):
        return None
    lost = RowResult(RowOutcome.NOT_KNOWN, LOST_ANSWER_TEXT)
    return {row["number"]: lost for row in plan.rows} | not_sent_rows(plan.rows)


async def store_results(
    db: AsyncSession,
    plan_id: uuid.UUID,
    results: Results,
    problem: str | None = None,
    looked_up_to: int | None = None,
) -> DevicePlan:
    """Add what was learned to what is stored (`merged`), under the plan's row lock, so a
    reader that settles a plan and the confirm that wrote it can end in either order."""
    query = select(DevicePlan).where(DevicePlan.id == plan_id).with_for_update()
    plan = (await _fresh(db, query)).scalar_one()
    stored = {
        int(number): RowResult.read(result) for number, result in (plan.results or {}).items()
    }
    together = merged(stored, results)
    plan.results = {str(number): together[number].stored() for number in sorted(together)}
    plan.outcome_counts = outcome_counts(result.outcome for result in together.values())
    if looked_up_to is not None:
        plan.looked_up_to = looked_up_to
    plan.state = DONE
    plan.finished_at = plan.finished_at or datetime.now(UTC)
    plan.problem = plan.problem or problem
    await db.commit()
    return plan


async def delete_expired(db: AsyncSession) -> int:
    """Delete the plans nobody confirmed within their day; how many there were."""
    gone = await db.execute(
        delete(DevicePlan)
        .where(DevicePlan.state == OPEN, DevicePlan.created_at < _oldest_open())
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return gone.rowcount
