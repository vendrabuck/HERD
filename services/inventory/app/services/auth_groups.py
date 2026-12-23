"""Inventory's reads of the auth service's user groups, forwarding the caller's JWT.

The single home of the two lookups (issue #1339). They lived in
``app/routers/device_groups.py`` as private helpers, and ``device_visibility``, the
service-layer home of inventory's one non-admin visibility path, imported them from
that router inside its function bodies to dodge the import cycle the router's own
import of ``device_visibility`` created. Both the router and ``device_visibility``
now import this module, and call through it (``auth_groups.fetch_user_group_ids``),
so one patch of this module's attribute reaches every caller.

Both lookups fail closed: an unreachable auth service, a non-200 answer, or a 200
whose body is unusable (issue #1992) is a 503, never an empty result, and a missing
Authorization header is a 500 (the bearer dependency on every route guarantees one).
Every body is read through `herd_common.upstream_body.read_json_body`, and a log line
names auth's status code or the unusable body's fixed reason, never auth's body text.
The group-name walk, a sequence of reads, is bounded as a whole by
`GROUP_NAME_WALK_DEADLINE_SECONDS` (issue #2016).
"""

import asyncio
import logging
import uuid

import httpx
from fastapi import HTTPException
from herd_common import upstream_body
from herd_common.internal_client import ForwardedAuth, call_service
from herd_common.upstream_body import (
    LIST_REPEATED,
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_page_total,
    list_walk_pages,
    read_json_body,
)

from app.config import settings

logger = logging.getLogger(__name__)

# Auth's GET /groups caps `limit` at 500 (services/auth/app/routers/groups.py).
AUTH_GROUP_PAGE_SIZE = 500

# Issue #2016: the most seconds one group-name walk (every page of auth's group list
# it reads for one request) may take. The page bound (LIST_WALK_MAX_PAGES) caps the
# requests, not the time: each request has its own 10-second timeout, so 200 slow
# pages could hold the request for over half an hour. Sized from the page bound: the
# 200 pages fit in 20 seconds at up to 100 milliseconds a page (12 seconds at the 60
# milliseconds a request ai-orchestrator's summary deadline is sized at); at t seconds
# a page it holds 20 / t pages. An honest walk is one page for a few groups and two
# for 1,000. Reaching it answers the 503 of INV-GRP-11.
GROUP_NAME_WALK_DEADLINE_SECONDS = 20.0


def _auth_base() -> str:
    return settings.auth_service_url.rstrip("/")


def _group_id(item: object) -> uuid.UUID:
    """The `id` of one group in auth's answer (issue #1992). An item that is not an
    object, or whose `id` is not a UUID string, raises
    `UpstreamBodyUnusable(WRONG_FIELD)`, whose text holds nothing auth sent."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    try:
        return uuid.UUID(item["id"])
    except ValueError:
        raise UpstreamBodyUnusable(WRONG_FIELD) from None


def _unusable_body(what: str, reason: str) -> HTTPException:
    """The 503 for a 200 from auth whose body cannot be used, logged by its fixed
    reason only (issue #1992)."""
    logger.error("auth service answered a body that could not be read (%s) for %s", reason, what)
    return HTTPException(
        status_code=503, detail=f"auth service answered an unusable body when fetching {what}"
    )


async def fetch_user_group_ids(user_id: uuid.UUID, authorization: str | None) -> list[uuid.UUID]:
    """Fetch user's group IDs from the auth service, forwarding the caller JWT.

    Raises HTTPException(503) on upstream failure. Callers that want fail-open
    behavior (e.g. show-all-devices on auth outage) must wrap this call in
    their own try/except.

    A None authorization is a contract violation (the bearer dep on each route
    guarantees it's present) and raises HTTPException(500).
    """
    if authorization is None:
        raise HTTPException(
            status_code=500,
            detail="internal: missing Authorization header while resolving user groups",
        )
    try:
        resp = await call_service(
            _auth_base(),
            "GET",
            f"/groups/user/{user_id}",
            timeout=10.0,
            auth=ForwardedAuth(authorization=authorization),
        )
    except httpx.HTTPError as exc:
        logger.error("auth service unreachable while fetching groups for user %s: %s", user_id, exc)
        raise HTTPException(
            status_code=503, detail="auth service unreachable while fetching user groups"
        ) from exc

    if resp.status_code != 200:
        logger.error("auth service returned %s for user %s groups", resp.status_code, user_id)
        raise HTTPException(
            status_code=503,
            detail=f"auth service returned {resp.status_code} when fetching user groups",
        )

    try:
        return [_group_id(g) for g in read_json_body(resp, expect=list)]
    except UpstreamBodyUnusable as exc:
        raise _unusable_body("user groups", exc.reason) from None


async def fetch_user_group_names(
    user_group_ids: list[uuid.UUID],
    authorization: str | None,
) -> dict[uuid.UUID, str]:
    """Fetch user group names from the auth service. Returns a map of id to name.

    Raises HTTPException(503) on upstream failure. A None authorization raises
    HTTPException(500); the bearer dep on each route guarantees it's present.

    The walk asks for at most `LIST_WALK_MAX_PAGES` pages (`list_walk_pages`,
    issue #1991). When the last of them is full, does not reach a usable `total`,
    and some wanted group is still unnamed, it answers 503 like any other failed
    page: the groups not read cannot be told apart from groups auth no longer
    lists, so a null name there would be a wrong answer, not a known one.

    A group id the walk has already read answers 503 as an unusable body (issue #2021):
    an auth that answers its first page again would otherwise reach `total` with the
    later groups never read. Auth lists oldest first (`created_at`, then `id`), so a
    group created during the walk lands after the rows read and repeats none; the one
    honest repeat left, a group whose create began before, and committed after, creates
    already listed, is this 503 too, and the next request reads the list whole.

    The whole walk has `GROUP_NAME_WALK_DEADLINE_SECONDS` (issue #2016): a walk not
    finished by then is cancelled and answers 503 the same way, never the names read
    so far.
    """
    if not user_group_ids:
        return {}
    if authorization is None:
        raise HTTPException(
            status_code=500,
            detail="internal: missing Authorization header while resolving group names",
        )
    # Read when the walk starts, so the log line and the detail name the deadline in force.
    deadline = GROUP_NAME_WALK_DEADLINE_SECONDS
    try:
        async with asyncio.timeout(deadline):
            return await _walk_group_names(user_group_ids, authorization)
    except TimeoutError:
        logger.error(
            "auth service group list was not read within %s seconds while fetching group names",
            deadline,
        )
        raise HTTPException(
            status_code=503,
            detail=f"auth service did not answer the group list within {deadline:g} seconds "
            "when fetching group names",
        ) from None


async def _walk_group_names(
    user_group_ids: list[uuid.UUID], authorization: str
) -> dict[uuid.UUID, str]:
    """The pages of `fetch_user_group_names`, which bounds this walk by its deadline."""
    # Page through auth's group list until every wanted id is named or the list
    # ends (issue #1021). Reading one default page (50, oldest first) left every
    # later group with a null name. Auth has no by-ids lookup open to a non-admin
    # caller, so paging at auth's maximum page size is the narrowest read.
    wanted = set(user_group_ids)
    name_map: dict[uuid.UUID, str] = {}
    seen: set[uuid.UUID] = set()
    skip = 0
    for _page in list_walk_pages():
        try:
            resp = await call_service(
                _auth_base(),
                "GET",
                "/groups",
                timeout=10.0,
                auth=ForwardedAuth(authorization=authorization),
                params={"skip": skip, "limit": AUTH_GROUP_PAGE_SIZE},
            )
        except httpx.HTTPError as exc:
            logger.error("auth service unreachable while fetching group names: %s", exc)
            raise HTTPException(
                status_code=503, detail="auth service unreachable while fetching group names"
            ) from exc

        if resp.status_code != 200:
            logger.error("auth service returned %s for group names", resp.status_code)
            raise HTTPException(
                status_code=503,
                detail=f"auth service returned {resp.status_code} when fetching group names",
            )

        try:
            data = read_json_body(resp, expect=(dict, list))
            groups = data.get("items") if isinstance(data, dict) else data
            if not isinstance(groups, list):
                raise UpstreamBodyUnusable(WRONG_FIELD)
            for g in groups:
                gid = _group_id(g)
                if gid in seen:
                    raise UpstreamBodyUnusable(LIST_REPEATED)
                seen.add(gid)
                if gid in wanted:
                    if not isinstance(g.get("name"), str):
                        raise UpstreamBodyUnusable(WRONG_FIELD)
                    name_map[gid] = g["name"]
        except UpstreamBodyUnusable as exc:
            raise _unusable_body("group names", exc.reason) from None

        skip += len(groups)
        # Only a non-negative JSON integer `total` can end the walk (issue #1977):
        # a boolean (1 or 0 to Python) or a negative number would end it after the
        # first full page and leave every later group unnamed. Any other `total` is
        # ignored, so the short page ends the walk.
        total = data.get("total") if isinstance(data, dict) else None
        if (
            len(name_map) == len(wanted)
            or not isinstance(data, dict)
            or len(groups) < AUTH_GROUP_PAGE_SIZE
            or (is_page_total(total) and len(seen) >= total)
        ):
            return name_map
    # The bound in force, read from herd_common (the one place it is set) when it
    # is reached, so the log line and the detail name the number of pages asked for.
    max_pages = upstream_body.LIST_WALK_MAX_PAGES
    logger.error(
        "auth service group list did not end within %s pages while fetching group names",
        max_pages,
    )
    raise HTTPException(
        status_code=503,
        detail=f"auth service group list did not end within {max_pages} pages "
        "when fetching group names",
    )
