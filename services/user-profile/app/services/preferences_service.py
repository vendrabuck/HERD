import uuid

from fastapi import HTTPException
from herd_common.json_depth import answerable_object
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.preferences import UserPreferences
from app.schemas.preferences import (
    NotificationSwitchesPatch,
    _validate_blob,
    _validate_page_sizes,
)

_BOOL = TypeAdapter(bool)


async def _select_prefs(db: AsyncSession, user_id: uuid.UUID) -> UserPreferences | None:
    result = await db.execute(select(UserPreferences).where(UserPreferences.user_id == user_id))
    return result.scalar_one_or_none()


async def get_or_create(db: AsyncSession, user_id: uuid.UUID) -> UserPreferences:
    """Return the user's preferences row, creating an empty one on first access.

    The create is idempotent under concurrency. user_id is the primary key, so
    two requests that both observe no row will each try to insert; the loser's
    commit raises IntegrityError (Postgres unique violation). We roll that back
    and re-read the row the winner committed, converging on the single committed
    row instead of surfacing an unhandled 500. This is dialect-agnostic and works
    on both Postgres (asyncpg) in prod and SQLite (aiosqlite) in tests.
    """
    prefs = await _select_prefs(db, user_id)
    if prefs is not None:
        return prefs
    prefs = UserPreferences(
        user_id=user_id,
        saved_filters={},
        page_sizes={},
        extras={},
    )
    db.add(prefs)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        prefs = await _select_prefs(db, user_id)
        if prefs is None:
            # The conflicting writer's row should be visible after rollback; if
            # not, the IntegrityError was not the expected PK race, so re-raise.
            raise
        return prefs
    await db.refresh(prefs)
    return prefs


async def _get_for_write(db: AsyncSession, user_id: uuid.UUID) -> UserPreferences:
    """The user's row, created when missing, locked until the transaction ends.

    A PATCH stores what it read plus what it was sent, so two at once must take turns:
    without the lock the later commit would drop the earlier one's change. The row is
    read again under the lock (`populate_existing`), never from the session's memory.
    SQLite has no row lock and ignores the clause.
    """
    locked = (
        select(UserPreferences)
        .where(UserPreferences.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    prefs = (await db.execute(locked)).scalar_one_or_none()
    if prefs is None:
        await get_or_create(db, user_id)
        prefs = (await db.execute(locked)).scalar_one()
    return prefs


async def replace(
    db: AsyncSession,
    user_id: uuid.UUID,
    saved_filters: dict,
    page_sizes: dict,
    extras: dict,
) -> UserPreferences:
    prefs = await _get_for_write(db, user_id)
    prefs.saved_filters = saved_filters
    prefs.page_sizes = page_sizes
    prefs.extras = extras
    await db.commit()
    await db.refresh(prefs)
    return prefs


async def patch(
    db: AsyncSession,
    user_id: uuid.UUID,
    saved_filters: dict | None,
    page_sizes: dict | None,
    extras: dict | None,
    saved_filter_fields: dict[str, list[str]] | None = None,
    notification_switches: NotificationSwitchesPatch | None = None,
) -> UserPreferences:
    """Shallow-merge each supplied dict into the stored one; of a page named in
    `saved_filter_fields`, change only the fields named (`_merge_filters`), and of
    `extras.notifications` only the switches in `notification_switches`
    (`_merge_switches`).

    The request schema caps only the INCOMING dict; the caps must also hold on
    the MERGED result, or repeated patches grow one JSONB row without bound
    (issue #714). Every merge is validated before any attribute is assigned,
    so a rejected PATCH leaves the row exactly as it was. The router does not
    translate a service ValueError, so the 422 is raised here explicitly.
    """
    prefs = await _get_for_write(db, user_id)
    merged_filters = _merge_filters(prefs.saved_filters, saved_filters, saved_filter_fields)
    merged_sizes = _merge(prefs.page_sizes, page_sizes)
    merged_extras = _merge(prefs.extras, extras)
    if notification_switches is not None:
        merged_extras = _merge_switches(
            prefs.extras if merged_extras is None else merged_extras, notification_switches
        )
    try:
        _validate_blob(merged_filters, "saved_filters")
        _validate_page_sizes(merged_sizes)
        _validate_blob(merged_extras, "extras")
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"merged {exc}",
        ) from exc
    if merged_filters is not None:
        prefs.saved_filters = merged_filters
    if merged_sizes is not None:
        prefs.page_sizes = merged_sizes
    if merged_extras is not None:
        prefs.extras = merged_extras
    await db.commit()
    await db.refresh(prefs)
    return prefs


def _merge(current: dict, incoming: dict | None) -> dict | None:
    """Return current updated by incoming, or None when incoming is None (no change)."""
    if incoming is None:
        return None
    merged = dict(current)
    merged.update(incoming)
    return merged


def _merge_filters(
    current: dict, incoming: dict | None, changed_fields: dict[str, list[str]] | None
) -> dict | None:
    """`_merge`, except that a page `changed_fields` names keeps its stored object and
    takes only the named fields from the incoming one: a named field the incoming object
    lacks is removed (OPS-PREF-14). The request schema has checked that `incoming` holds
    an object for each named page. A stored value that is no object, or that no read
    answers (OPS-PREF-10), counts as an empty one, so a page can always be saved again.
    """
    merged = _merge(current, incoming)
    if merged is None or not changed_fields:
        return merged
    answered, _ = answerable_object(current)
    for page, names in changed_fields.items():
        stored = answered.get(page)
        fields = dict(stored) if isinstance(stored, dict) else {}
        for name in names:
            if name in incoming[page]:
                fields[name] = incoming[page][name]
            else:
                fields.pop(name, None)
        merged[page] = fields
    return merged


def _merge_switches(extras: dict, sent: NotificationSwitchesPatch) -> dict:
    """`extras` with the changed switches put into its `notifications`, every other stored
    switch kept, and a switch that is neither set to its default (OPS-PREF-17).

    A stored value no notifications read can take (not an object, a switch that is no
    boolean, or one no read answers, OPS-PREF-10) counts as not stored: kept, it would
    make every read answer the defaults, the switches saved here included.
    """
    answered, _ = answerable_object(extras)
    stored = answered.get("notifications")
    merged = dict(stored) if isinstance(stored, dict) else {}
    for group in ("channels", "events"):
        merged[group] = {
            **getattr(sent.defaults, group),
            **_readable_switches(merged.get(group)),
            **getattr(sent.changed, group),
        }
    return {**extras, "notifications": merged}


def _readable_switches(stored: object) -> dict[str, bool]:
    """The stored switches as notifications reads them: pydantic's bool, so a stored "on"
    or 1 is a choice too."""
    switches = {}
    for name, value in stored.items() if isinstance(stored, dict) else ():
        try:
            switches[name] = _BOOL.validate_python(value)
        except ValidationError:
            continue
    return switches


async def reset(db: AsyncSession, user_id: uuid.UUID) -> UserPreferences:
    prefs = await _get_for_write(db, user_id)
    prefs.saved_filters = {}
    prefs.page_sizes = {}
    prefs.extras = {}
    await db.commit()
    await db.refresh(prefs)
    return prefs
