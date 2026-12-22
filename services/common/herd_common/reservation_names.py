"""A reservation's name: its purpose and its owner (issue #2153).

A reservation has no name column, so a sentence that names one says its purpose and
its owner, with the first characters of its id only as a reference. This module is the
ONE place the services share for that:

- `purpose_as_name`: a purpose as part of a sentence, one line of bounded length.
- `ReservationName`: one row of reservations' `POST /internal/names`, whose purpose is
  already in that form, so no reader of the route holds the whole text.
- `fetch_reservation_names`: the read of that route. It FAILS OPEN: a name is a
  courtesy on a notification or a refusal that stands without it, so any failure is an
  empty answer and one warning, within `NAMES_READ_DEADLINE_SECONDS`, never retried.
- `may_see_reservation`: who may read the purpose and owner of a reservation, the
  calendar's rule (RES-CAL-3) widened to the caller's own. It FAILS CLOSED: an empty or
  unknown visible set names no other user's reservation.
- `name_blocking_reservations`: the two together, over the reservations a refusal
  lists.

The route's answer is unfiltered. A service that shows any of it to a person asks
`may_see_reservation` first, or shows it to the reservation's own owner.
"""

import asyncio
import logging
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable

from pydantic import BaseModel, Field, field_validator

from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import read_json_body

logger = logging.getLogger(__name__)

NAMES_PATH = "/internal/names"
# The most reservations one read names. A refusal that lists more leaves the rest
# unnamed; the interface shows the first few and counts the others.
NAMES_MAX_IDS = 100
# Seconds one read may take in all: connect, wait for a pooled connection, and body.
NAMES_READ_DEADLINE_SECONDS = 2.0

# The most characters (code points) of a purpose a sentence holds, the marker included.
PURPOSE_NAME_MAX_LENGTH = 120
CUT_PURPOSE_MARKER = "..."

# The explicit direction controls: embeddings and overrides (U+202A to U+202E) and
# isolates (U+2066 to U+2069). Left in, one could reorder the sentence around it.
_DIRECTION_CONTROLS = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))


def purpose_as_name(purpose: str | None) -> str | None:
    """`purpose` as part of a sentence, or None when nothing readable is left.

    Every run of white space, line breaks included, becomes one space; control
    characters and explicit direction controls are dropped; and a result longer than
    PURPOSE_NAME_MAX_LENGTH is cut so that, with CUT_PURPOSE_MARKER after it, it is at
    most that long.
    """
    kept = "".join(
        c
        for c in " ".join((purpose or "").split())
        if unicodedata.category(c) != "Cc" and c not in _DIRECTION_CONTROLS
    )
    text = " ".join(kept.split())
    if len(text) > PURPOSE_NAME_MAX_LENGTH:
        cut = text[: PURPOSE_NAME_MAX_LENGTH - len(CUT_PURPOSE_MARKER)]
        text = cut.rstrip() + CUT_PURPOSE_MARKER
    return text or None


class ReservationName(BaseModel):
    """What names one reservation, and the two facts that decide who may read it."""

    id: uuid.UUID
    user_id: uuid.UUID
    owner_name: str
    purpose: str | None
    device_ids: list[uuid.UUID]

    @field_validator("purpose")
    @classmethod
    def _purpose_as_name(cls, value: str | None) -> str | None:
        return purpose_as_name(value)


class ReservationNamesRequest(BaseModel):
    """Body of `POST /internal/names`."""

    reservation_ids: list[uuid.UUID] = Field(min_length=1, max_length=NAMES_MAX_IDS)


async def fetch_reservation_names(
    base_url: str, token: str, reservation_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, ReservationName]:
    """The names of the first NAMES_MAX_IDS distinct `reservation_ids`, by id.

    One request, or none for no ids. An id reservations does not hold is absent. Any
    failure (no token, a transport error, the deadline, a non-200, an answer of
    another shape) is `{}` and one warning holding the class name or status only.
    """
    wanted = list(dict.fromkeys(reservation_ids))[:NAMES_MAX_IDS]
    if not wanted:
        return {}
    try:
        async with asyncio.timeout(NAMES_READ_DEADLINE_SECONDS):
            resp = await call_service(
                base_url.rstrip("/"),
                "POST",
                NAMES_PATH,
                json_body={"reservation_ids": [str(i) for i in wanted]},
                timeout=NAMES_READ_DEADLINE_SECONDS,
                auth=InternalTokenAuth(token=token),
            )
        if resp.status_code != 200:
            return _unnamed(f"status {resp.status_code}")
        rows = [ReservationName.model_validate(r) for r in read_json_body(resp, expect=list)]
    except Exception as exc:
        return _unnamed(type(exc).__name__)
    return {row.id: row for row in rows}


def _unnamed(reason: str) -> dict[uuid.UUID, ReservationName]:
    logger.warning(
        "Reservation names not read (%s); the text goes out without them",
        reason,
        extra={"action": "reservation_names_unavailable", "reason": reason},
    )
    return {}


def may_see_reservation(
    *,
    owner_id: uuid.UUID,
    device_ids: Iterable[uuid.UUID],
    caller_id: uuid.UUID | None,
    is_admin: bool,
    visible_device_ids: Collection[uuid.UUID],
) -> bool:
    """Whether the caller may read a reservation's purpose and owner.

    An admin may read every one; anyone may read their own; a non-admin may read
    another user's when every device of it is visible to them (RES-CAL-3). An empty
    visible set sees no other user's reservation, even one with no devices, as the
    calendar shows none.
    """
    if is_admin or owner_id == caller_id:
        return True
    return bool(visible_device_ids) and all(d in visible_device_ids for d in device_ids)


async def name_blocking_reservations(
    rows: list[dict],
    *,
    base_url: str,
    token: str,
    is_admin: bool,
    caller_id: uuid.UUID | None = None,
    visible_device_ids: Callable[[], Awaitable[Collection[uuid.UUID]]] | None = None,
) -> list[dict]:
    """`rows` (each holding a reservation's `id`) with `purpose` and `owner_name` added
    to every one the caller may see, in the same order; a row that is not named is
    returned as it was, so its reader can tell only that it is not theirs to read.

    `visible_device_ids` is awaited at most once, and only when a non-admin's row is
    another user's. When it is missing or raises, no other user's row is named, so an
    admin-only route passes `is_admin` alone.
    """
    names = await fetch_reservation_names(
        base_url, token, [i for i in (_as_uuid(r.get("id")) for r in rows) if i is not None]
    )
    visible: Collection[uuid.UUID] = frozenset()
    others = any(n.user_id != caller_id for n in names.values())
    if visible_device_ids is not None and not is_admin and others:
        try:
            visible = await visible_device_ids()
        except Exception as exc:
            logger.warning(
                "Visible devices not read (%s); no other user's reservation is named",
                type(exc).__name__,
                extra={
                    "action": "reservation_names_visibility_unavailable",
                    "error_class": type(exc).__name__,
                },
            )
    named: list[dict] = []
    for row in rows:
        name = names.get(_as_uuid(row.get("id")))
        if name is not None and may_see_reservation(
            owner_id=name.user_id,
            device_ids=name.device_ids,
            caller_id=caller_id,
            is_admin=is_admin,
            visible_device_ids=visible,
        ):
            row = {**row, "purpose": name.purpose, "owner_name": name.owner_name}
        named.append(row)
    return named


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None
