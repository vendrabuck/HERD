"""The one place that reads and writes stored plans of devices (ADR 0020, issue #2592).

What the review shows is inserted once. After that three writes exist:

- THE mark of a step, committed before the step's request is sent. `mark_confirmed` marks the
  first step, which confirms the plan; `mark_step` marks each later one.
- The results (`store_results`), which only ever add.
- THE close of a plan whose confirm stopped (`close_if_stopped`), which every reader goes
  through.

"Not tried" is a fact because a mark and the close exclude each other. Both change the plan
under its row lock, a mark only while the plan is `confirmed`, and the close makes it `done`.
So of the two one wins: after a close no step is marked, and no step is sent without its
mark. And a step that is marked tells readers how long to leave the plan alone
(`Step.runs_until`), so a confirm that is slow but alive is not closed.
Every function that writes ends its transaction.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from herd_common.read_transaction import end_read_transaction
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.models.device_plan import CONFIRMED, DONE, OPEN, DevicePlan
from app.services.device_plan_inventory import IMPORT_TIMEOUT_SECONDS
from app.services.device_plan_results import (
    Results,
    RowOutcome,
    RowResult,
    StepEnd,
    in_utc,
    merged,
    outcome_counts,
    results_of_stopped,
)
from app.services.device_plan_steps import (
    DEVICES,
    Step,
    Steps,
    closed,
    ended,
    read_steps,
    stored_steps,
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
    DevicePlan.template_id,
    DevicePlan.template_name,
    DevicePlan.topology_type,
    DevicePlan.state,
    DevicePlan.device_count,
    DevicePlan.refused_count,
    DevicePlan.group_count,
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
    (`_OF_THE_LIST`), and how many there are. One whose confirm stopped is closed."""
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
    plans = (await _fresh(db, query)).scalars().all()
    return [await close_if_stopped(db, plan) for plan in plans], total or 0


async def mark_confirmed(
    db: AsyncSession,
    plan_id: uuid.UUID,
    person_id: uuid.UUID,
    person_name: str,
    step: str,
    *,
    seconds: float,
) -> float | None:
    """THE compare-and-swap of a confirm, and the mark of its first step: as `mark_step`, and
    None also when another confirm was first (or the plan is gone).

    It removes the assistant's explanation, whose words nobody judged and which can repeat
    a password the person pasted: from here on every admin reads the plan, and it is kept.
    """
    return await _mark(
        db,
        plan_id,
        step,
        seconds,
        and_(DevicePlan.person_id == person_id, DevicePlan.state == OPEN),
        state=CONFIRMED,
        confirmed_by=person_id,
        confirmed_by_name=person_name,
        explanation="",
    )


async def mark_step(
    db: AsyncSession, plan_id: uuid.UUID, step: str, *, seconds: float
) -> float | None:
    """Mark the next step of a confirmed plan as sent, before its request.

    Returns the time of the event loop's clock at which the step's time is over, and None
    when it may not be sent: a reader closed the plan, or the step was marked before. The
    caller sends the request only after this, and nothing of the step after that time.
    `seconds` is all the time the step may take: its request's own limit and, where another
    step follows, whatever the confirm does before it marks that one.
    """
    return await _mark(db, plan_id, step, seconds, DevicePlan.state == CONFIRMED)


async def _mark(
    db: AsyncSession, plan_id: uuid.UUID, step: str, seconds: float, allowed, **confirms
) -> float | None:
    """One UPDATE that asks for `allowed`, committed. The first one also writes `confirms`, and
    its own time as `confirmed_at`.

    The record is read under the plan's row lock, which the UPDATE keeps: it writes the whole
    record, so a mark or an end that was stored between the two would be lost.

    The times of the record are the database's own, the clock inventory's `created_at` comes
    from. The step's time is counted here from before that clock is read, in a transaction
    that starts here, so it is over for the confirm before it is for any reader.
    """
    deadline = asyncio.get_running_loop().time() + seconds
    await end_read_transaction(db)
    query = select(func.now(), DevicePlan.steps).where(DevicePlan.id == plan_id)
    now, stored = (await db.execute(query.with_for_update())).one_or_none() or (None, None)
    steps = read_steps(stored)
    marked = None
    if now is not None and step not in steps:
        now = in_utc(now)
        if confirms:
            confirms["confirmed_at"] = now
        steps[step] = Step(now, now + timedelta(seconds=seconds))
        swap = (
            update(DevicePlan)
            .where(DevicePlan.id == plan_id, allowed)
            .values(steps=stored_steps(steps), **confirms)
            .returning(DevicePlan.id)
            .execution_options(synchronize_session=False)
        )
        marked = (await db.execute(swap)).scalar_one_or_none()
    await db.commit()
    return deadline if marked else None


def _runs_until(steps: Steps, confirmed_at: datetime) -> datetime:
    """When the confirm of a plan can no longer be busy with any step it marked. Two that were
    sent side by side may have different times, and the one marked last the shorter."""
    if steps:
        return max(step.runs_until for step in steps.values())
    # Confirmed before steps were recorded: the import, sent at the confirm, was all.
    return in_utc(confirmed_at) + timedelta(seconds=IMPORT_TIMEOUT_SECONDS)


async def close_if_stopped(db: AsyncSession, plan: DevicePlan) -> DevicePlan:
    """The plan, closed when its confirm stopped: no step of it is sent any more, one that
    was marked and has no answer is not known, and one that was not marked was not tried.

    A confirm stopped when every step it marked is past its time (`Step.runs_until`). That is
    asked first without a lock, and again under it, with the time read before: a step
    marked since then keeps the plan from being closed.
    """
    if plan.state != CONFIRMED:
        return plan
    query = select(func.now(), DevicePlan.steps).where(DevicePlan.id == plan.id)
    now, stored = (await db.execute(query)).one()
    now = in_utc(now)
    if now < _runs_until(read_steps(stored), plan.confirmed_at):
        return plan
    plan = await _locked(db, plan.id)
    steps = read_steps(plan.steps)
    if plan.state == CONFIRMED and now >= _runs_until(steps, plan.confirmed_at):
        sent = DEVICES in steps or not steps
        _add_results(plan, results_of_stopped(plan.rows, devices_sent=sent))
        plan.steps = stored_steps(closed(steps)) or None
        plan.state = DONE
    await db.commit()
    return plan


async def _locked(db: AsyncSession, plan_id: uuid.UUID) -> DevicePlan:
    """The plan as it is stored now, with its row locked until the transaction ends."""
    query = select(DevicePlan).where(DevicePlan.id == plan_id).with_for_update()
    return (await _fresh(db, query)).scalar_one()


def outcomes_now(plan: DevicePlan) -> dict[str, int] | None:
    """The counts of `results_now`, from a plan of the list, which has no rows."""
    if plan.state != DONE:
        return None
    return {o.value: plan.outcome_counts[o] for o in RowOutcome if o in plan.outcome_counts}


def results_so_far(plan: DevicePlan) -> Results:
    """What is stored of the plan's rows, for its own confirm, which writes it. A reader asks
    `results_now`."""
    return {int(number): RowResult.read(stored) for number, stored in (plan.results or {}).items()}


def results_now(plan: DevicePlan) -> Results | None:
    """What is known of the plan's rows, or None while it is open or its confirm may still be
    writing."""
    return results_so_far(plan) if plan.state == DONE else None


def _add_results(plan: DevicePlan, results: Results) -> None:
    together = merged(results_so_far(plan), results)
    plan.results = {str(number): together[number].stored() for number in sorted(together)}
    plan.outcome_counts = outcome_counts(result.outcome for result in together.values())


async def store_results(
    db: AsyncSession,
    plan_id: uuid.UUID,
    results: Results,
    problem: str | None = None,
    looked_up_to: int | None = None,
    *,
    ends: Mapping[str, StepEnd] | None = None,
    steps_follow: bool = False,
) -> DevicePlan:
    """Add what was learned of the rows and of whole steps to what is stored (`merged`,
    `merged_end`), under the plan's row lock, so a reader that settles a plan and the confirm
    that wrote it can end in either order. The plan is done with it, unless `steps_follow`:
    its confirm goes on to another step. By the last one every row has a result."""
    plan = await _locked(db, plan_id)
    _add_results(plan, results)
    if ends:
        plan.steps = stored_steps(ended(read_steps(plan.steps), ends))
    if looked_up_to is not None:
        plan.looked_up_to = looked_up_to
    plan.problem = plan.problem or problem
    if not steps_follow:
        plan.state = DONE
        plan.finished_at = plan.finished_at or datetime.now(UTC)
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
