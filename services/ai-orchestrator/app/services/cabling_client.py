"""Cabling-service reads used by the topology generator and the assistant's seed.

`fetch_topology_name` (issue #2178) is the seed's read of one topology's name; its
caller decides what a failure means. The rest of this docstring is about the batch
pathfinder: the generator asks cabling which candidate device pairs the cable graph
can actually connect before it commits a proposal to concrete devices.

It fails CLOSED by design. A transport error or any non-200 raises
`CablingUnavailableError` instead of returning a partial answer, because the
only alternative reading of a missing result is "not reachable", and that
would silently turn a cabling outage into a stream of bogus
`topology_unconnectable` refusals. This is the same discipline as execution's
`_fetch_fork_intended_wires`: unreadable intent defers, it never resolves
against an empty set.
"""

import asyncio
import logging
import uuid
from typing import Any

import httpx
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings

logger = logging.getLogger(__name__)

# Cabling's own per-request cap is MAX_BATCH_PAIRS = 2000
# (services/cabling/app/schemas/pathfind.py), enforced by the request schema
# with a 422. Chunking well under it keeps each request's payload and BFS
# work small; the whole batch shares one adjacency-graph build per request.
PATHFIND_BATCH_CHUNK = 200

PATHFIND_TIMEOUT_SECONDS = 20.0

# Issue #2016 (AI-RESOLVE-7): the most seconds every chunk of one batch pathfind, taken
# together, may take; each request has its own PATHFIND_TIMEOUT_SECONDS. A proposal has
# no maximum number of roles, so at t seconds a chunk the deadline holds 60 / t chunks
# of PATHFIND_BATCH_CHUNK pairs: 60 chunks (12,000 pairs) at one second. For example, an
# honest proposal is one or two chunks, and ten roles at eight candidates each ask at
# most 80 x 79 / 2 = 3,160 pairs, 16 chunks, 3.75 seconds each.
PATHFIND_DEADLINE_SECONDS = 60.0


class CablingUnavailableError(Exception):
    """The cabling service could not answer, so reachability is unknown."""


async def fetch_pathfind_batch(
    user_bearer_token: str,
    pairs: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Resolve every (source, target) device pair through cabling's batch pathfinder.

    The caller's JWT is forwarded, so device-group visibility applies exactly
    as it does everywhere else in the AI path: a pair naming a device the
    caller cannot see comes back with the per-pair `error` field set
    (issue #763), which the resolver reads as "no path" rather than as a
    distinguishable refusal.

    Returns the concatenated per-pair result objects, in request order. A 200 whose
    body `_chunk_results` cannot use raises `CablingUnavailableError` too.
    """
    if not pairs:
        return []

    headers = {"Authorization": f"Bearer {user_bearer_token}"}
    url = f"{settings.cabling_service_url.rstrip('/')}/pathfind/batch"
    results: list[dict[str, Any]] = []

    # One deadline for every chunk's request (issue #2016), set before the first.
    deadline = asyncio.get_running_loop().time() + PATHFIND_DEADLINE_SECONDS
    async with httpx.AsyncClient(timeout=PATHFIND_TIMEOUT_SECONDS) as client:
        for start in range(0, len(pairs), PATHFIND_BATCH_CHUNK):
            chunk = pairs[start : start + PATHFIND_BATCH_CHUNK]
            body = {
                "pairs": [
                    {"source_device_id": source, "target_device_id": target}
                    for source, target in chunk
                ]
            }
            try:
                async with asyncio.timeout_at(deadline):
                    resp = await client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                logger.warning("pathfind_batch_transport_error: %s", type(e).__name__)
                raise CablingUnavailableError("pathfind request failed") from e
            except TimeoutError:
                logger.warning("pathfind_batch_deadline_passed")
                raise CablingUnavailableError(
                    "pathfind did not finish within its deadline"
                ) from None
            if resp.status_code != 200:
                logger.warning("pathfind_batch_status: %s", resp.status_code)
                raise CablingUnavailableError(f"pathfind returned HTTP {resp.status_code}")
            try:
                results.extend(_chunk_results(resp, chunk))
            except UpstreamBodyUnusable as e:
                logger.warning("pathfind_batch_bad_body: %s", e.reason)
                raise CablingUnavailableError("pathfind returned an unusable body") from e

    return results


def _chunk_results(resp: httpx.Response, chunk: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The results cabling answered for one chunk, or `UpstreamBodyUnusable`.

    Usable means one object under `results` for each pair asked, in the order asked
    (TOPO-PATH-7), each echoing its pair, with a boolean `reachable` and an `error` that
    is text or null. A result left out would otherwise read as "not reachable".
    """
    results = read_json_body(resp, expect=dict).get("results")
    if not isinstance(results, list) or len(results) != len(chunk):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    for result, pair in zip(results, chunk, strict=True):
        if (
            not isinstance(result, dict)
            or (result.get("source_device_id"), result.get("target_device_id")) != pair
            or not isinstance(result.get("reachable"), bool)
            or not isinstance(result.get("error"), str | None)
        ):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    return results


async def fetch_topology_name(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    topology_id: uuid.UUID,
    *,
    timeout: float,
) -> str | None:
    """The name of one topology as the acting person's own token reads it, or None when
    the answer does not name it (issue #2178, AI-CONV-2).

    Asks cabling's list for that one id (`GET /topologies?id=`), not
    `GET /topologies/{id}`: the list answers a topology's metadata without its canvas, so
    the answer is small whatever the canvas holds, and it names a topology whose stored
    canvas the single read refuses with a 409 (TOPO-SHAPE-6). Only an item that carries
    the id asked about names it. Raises `httpx.HTTPError` for a transport failure or a
    non-2xx answer, and `UpstreamBodyUnusable` for a body that is not an object holding a
    list under `items`.
    """
    resp = await client.get(
        f"{settings.cabling_service_url.rstrip('/')}/topologies",
        params={"id": str(topology_id), "limit": 1},
        headers=headers,
        timeout=timeout,
    )
    resp.raise_for_status()
    items = read_json_body(resp, expect=dict).get("items")
    if not isinstance(items, list):
        raise UpstreamBodyUnusable(WRONG_FIELD)
    for item in items:
        if isinstance(item, dict) and str(item.get("id")).lower() == str(topology_id):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                return name
    return None
