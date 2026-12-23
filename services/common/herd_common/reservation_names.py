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
- `NamesReadPause`: for a caller that works through a queue, no read for a short time
  after one that got no answer, so a queue never waits out the deadline for each item.
- `may_see_reservation`: who may read the purpose and owner of a reservation, the
  calendar's rule (RES-CAL-3) widened to the caller's own. It FAILS CLOSED: an empty or
  unknown visible set names no other user's reservation.
- `name_blocking_reservations`: the two together, over the reservations a refusal
  lists. One the caller may not see is described by its status only.

The route's answer is unfiltered. A service that shows any of it to a person asks
`may_see_reservation` first, or shows it to the reservation's own owner.
"""

import asyncio
import logging
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable

import httpx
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
# Seconds a `NamesReadPause` makes no read after one that got no answer.
NAMES_READ_PAUSE_SECONDS = 30.0

# The most characters (code points) of a purpose a sentence holds, the marker included.
PURPOSE_NAME_MAX_LENGTH = 120
CUT_PURPOSE_MARKER = "..."

# The explicit direction controls: embeddings and overrides (U+202A to U+202E) and
# isolates (U+2066 to U+2069). Left in, one could reorder the sentence around it.
_DIRECTION_CONTROLS = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))


def purpose_as_name(purpose: str | None) -> str | None:
    """`purpose` as part of a sentence, or None when nothing of it would show.

    Every run of white space, line breaks included, becomes one space; control
    characters and explicit direction controls are dropped; and a result longer than
    PURPOSE_NAME_MAX_LENGTH is cut so that, with CUT_PURPOSE_MARKER after it, it is at
    most that long. A result whose kept characters are all white space or format
    characters (Unicode category Cf: zero-width characters, direction marks) is None;
    beside any other character a format character stays, as an emoji or a script that
    joins its letters needs it.
    """
    kept = "".join(
        c
        for c in " ".join((purpose or "").split())
        if unicodedata.category(c) != "Cc" and c not in _DIRECTION_CONTROLS
    )
    text = " ".join(kept.split())
    marker = ""
    if len(text) > PURPOSE_NAME_MAX_LENGTH:
        marker = CUT_PURPOSE_MARKER
        text = text[: PURPOSE_NAME_MAX_LENGTH - len(marker)].rstrip()
    if all(c.isspace() or unicodedata.category(c) == "Cf" for c in text):
        return None
    return text + marker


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


class NamesReadPause:
    """No names read for `seconds` after one that got no answer (a timeout, or a
    connection that failed or broke).

    Held by a caller that handles its work one item at a time and passes it to every
    `fetch_reservation_names`: while reservations does not answer, the first read costs
    at most NAMES_READ_DEADLINE_SECONDS and the items after it none, until the pause
    ends and one read tries again. Any answer, an error status included, starts no
    pause. It lives in the process, so a restart forgets it. `clock` is a monotonic
    clock in seconds, first read when a pause starts.
    """

    def __init__(
        self,
        seconds: float = NAMES_READ_PAUSE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._seconds = seconds
        self._clock = clock
        self._until: float | None = None

    def start(self) -> None:
        self._until = self._clock() + self._seconds

    def active(self) -> bool:
        return self._until is not None and self._clock() < self._until


async def fetch_reservation_names(
    base_url: str,
    token: str,
    reservation_ids: Iterable[uuid.UUID],
    *,
    pause: NamesReadPause | None = None,
) -> dict[uuid.UUID, ReservationName]:
    """The names of the first NAMES_MAX_IDS distinct `reservation_ids`, by id.

    One request, or none for no ids. An id reservations does not hold is absent. Any
    failure (no token, a transport error, the deadline, a non-200, an answer of
    another shape) is `{}` and one warning holding the class name or status only. With
    a `pause`, a read that got no answer starts it, and while it is active this is `{}`
    with no request and no warning.
    """
    wanted = list(dict.fromkeys(reservation_ids))[:NAMES_MAX_IDS]
    if not wanted or (pause is not None and pause.active()):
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
        if pause is not None and isinstance(exc, (TimeoutError, httpx.TransportError)):
            pause.start()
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
    own_ids: Collection[str] = frozenset(),
    visible_device_ids: Callable[[], Awaitable[Collection[uuid.UUID]]] | None = None,
) -> list[dict]:
    """`rows` (each holding a reservation's `id`) as the caller may read them, in the
    same order.

    One the caller may see keeps its keys and gains `purpose` and `owner_name`. One the
    caller may not see, or that a non-admin cannot be shown to be allowed to see (its
    name or the caller's visibility could not be read), is its `status` only. An
    admin's rows, and those whose `id` is in `own_ids` (the caller's own, as the route
    already knows), keep their keys even when no name could be read.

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
        elif not is_admin and row.get("id") not in own_ids:
            row = {"status": row.get("status")}
        named.append(row)
    return named


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None
