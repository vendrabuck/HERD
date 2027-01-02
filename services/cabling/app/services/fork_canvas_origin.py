"""Whether the person who commits a canvas could see what it would release (issue #2387,
TOPO-ORDER-4).

`version_seen` is the ONE reading of which version a canvas was made from, for a draft, a
restore, and a save. `refuse_unseen_wiring` is the ONE judgment of a save: it runs under
the fork's row lock, in the save's own transaction.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass

from fastapi import HTTPException
from herd_common.fork_canvas_origin import FORK_VERSION_CHANGED_ERROR, CanvasOrigin
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fork import ForkVersion
from app.services.canvas_lines import device_lines, link_identity, link_paths_from_json
from app.services.canvas_shape import readable_canvas_or_none
from app.services.l3_intent import RouteSpec, merge_candidates_by_device, walk_l3_nodes

FORK_VERSION_CHANGED_MESSAGE = (
    "A newer version of this reservation's wiring was committed after this canvas was made, so "
    "nothing was stored. Read the newer version, or save again naming it to replace it."
)

Route = tuple[str, str]


@dataclass(frozen=True)
class Wiring:
    """What a canvas asks for: its lines by `link_identity`, and its routes."""

    lines: frozenset[tuple]
    routes: dict[Route, RouteSpec]

    def among(self, members: Collection[str]) -> "Wiring":
        """Without what ends on a device outside `members`: Edit Resources released that
        itself, and a save cannot bring it back."""
        return Wiring(
            frozenset(line for line in self.lines if all(end[0] in members for end in line)),
            {key: route for key, route in self.routes.items() if key[0] in members},
        )


def drawn_by(canvas: dict | None) -> Wiring:
    candidates, _malformed = walk_l3_nodes(canvas)
    return Wiring(
        frozenset(link_identity(*info[:4]) for _idx, info in device_lines(canvas)),
        {
            (str(device_id), route.route_key): route
            for device_id, routes in merge_candidates_by_device(candidates).items()
            for route in routes
        },
    )


def _wired_of(version: ForkVersion, drawn: Wiring) -> frozenset[tuple]:
    """The lines of a version that got a cable. A version from before paths were stored
    does not say, so each line it draws counts."""
    paths = link_paths_from_json(version.link_paths)
    return drawn.lines if paths is None else drawn.lines & paths.keys()


async def version_seen(
    db: AsyncSession, fork_id: uuid.UUID, made_from: CanvasOrigin | None
) -> int | None:
    """The newest version whose wiring the person has seen: the one the canvas names, or a
    later one saved from the same canvas. None when the caller names none."""
    if made_from is None:
        return None
    if made_from.canvas_id is None:
        return made_from.version
    own = await db.scalar(
        select(func.max(ForkVersion.version_number)).where(
            ForkVersion.fork_id == fork_id, ForkVersion.canvas_id == made_from.canvas_id
        )
    )
    return max(made_from.version, own or 0)


async def refuse_unseen_wiring(
    db: AsyncSession,
    fork_id: uuid.UUID,
    made_from: CanvasOrigin | None,
    canvas: dict,
    member_device_ids: Collection[uuid.UUID],
) -> None:
    """Refuse a save when a version newer than the one it names wired something else.

    The caller holds the fork's row lock, so no version can be added before it commits. A
    save that names no version is not judged. The 409 lists the lines and the routes the
    save would release, so that the person can decide on them by name.
    """
    seen = await version_seen(db, fork_id, made_from)
    if seen is None:
        return
    newest = await db.scalar(
        select(func.max(ForkVersion.version_number)).where(ForkVersion.fork_id == fork_id)
    )
    if newest is None or newest == seen:
        return
    versions = {
        version.version_number: version
        for version in await db.scalars(
            select(ForkVersion).where(
                ForkVersion.fork_id == fork_id, ForkVersion.version_number.in_((seen, newest))
            )
        )
    }
    members = {str(device_id) for device_id in member_device_ids}
    latest = versions[newest]
    now = drawn_by(await _readable(latest)).among(members)
    wired = _wired_of(latest, now)
    sent = drawn_by(canvas)
    before = versions.get(seen)
    if before is not None:
        base = drawn_by(await _readable(before)).among(members)
        base_wired = _wired_of(before, base)
        if (
            wired <= base.lines
            # One that version drew without a cable was on no list of what goes.
            and wired - sent.lines <= base_wired
            and base_wired <= now.lines
            and now.routes.keys() == base.routes.keys()
        ):
            return
    raise HTTPException(
        status_code=409,
        detail={
            "error": FORK_VERSION_CHANGED_ERROR,
            "message": FORK_VERSION_CHANGED_MESSAGE,
            "current_version": newest,
            "current_version_id": str(latest.id),
            "released_lines": [
                {
                    "device_a_id": a[0],
                    "port_a": a[1] or None,
                    "device_b_id": b[0],
                    "port_b": b[1] or None,
                }
                for a, b in sorted(wired - sent.lines)
            ],
            "released_routes": [
                {"device_id": key[0], "destination": now.routes[key].destination}
                for key in sorted(now.routes.keys() - sent.routes.keys())
            ],
        },
    )


async def _readable(version: ForkVersion) -> dict | None:
    return await readable_canvas_or_none(
        version.canvas_data, kind="fork_version", row_id=version.id
    )
