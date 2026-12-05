"""Upstream reads for execution's event handlers (issue #1341 step 1).

The errors that classify an inventory, cabling, reservations, or secrets answer
(TransientUpstreamError NAKs the message, PermanentEventError dead-letters it), the
one internal GET helper and its status judges, the inventory, cabling, hypervisor, and
secret fetchers, ForkIntent, and the per-event _FetchContext with its release-pass view
_ReleasePassReads. Moved here unchanged from `app.services.nats_consumer`, which
re-exports every name for one release.

A test that stands in for one of these functions patches it where the calling code
looks it up: here for a read through _FetchContext (its get_device, get_template, and
get_latest_config call _fetch_device, _fetch_template, and _fetch_latest_config from
this module), and on nats_consumer for a call nats_consumer makes itself.
`tests/unit/test_patch_targets_are_live.py` refuses a patch on a module that only
re-exports the name.
"""

import asyncio

import httpx

from app.config import settings


class TransientUpstreamError(RuntimeError):
    """An inventory/cabling call failed in a way that may succeed on retry.

    Raised on a 5xx response or a transport error (connect failure, timeout).
    Propagating it out of the event handler lets process_reservation_message
    NAK the message so JetStream retries with backoff, instead of the fetch
    helper swallowing the failure as "not found" and silently half-provisioning.
    A genuine 404 is NOT transient: helpers still return None/[] for that.
    Since issue #1203 the switch device and template reads (_fetch_device and
    _fetch_template, through _inventory_record_or_none) also raise it on every
    OTHER non-200 (a 401 or 403 during an INTERNAL_API_TOKEN rotation, a 409,
    a 422), because their None pins the switch's wiring rows as unresolvable,
    and since issue #1215 so does the event corroboration check. Since issue
    #1216 the latest-config, hypervisor, and secret reads raise it on a 401 or
    403 too (_raise_if_token_refused), and still read every other answer below
    500 as absent.
    """


class PermanentEventError(RuntimeError):
    """A reservation event failed in a way that retry cannot fix.

    Sibling of TransientUpstreamError. Raised for non-retryable conditions
    (e.g. a fabric's VLAN pool is exhausted: the in-use set is unchanged
    between delivery attempts, so backoff-and-retry only wastes max_deliver
    attempts before DLQ'ing). process_reservation_message routes this straight
    to the DLQ on the FIRST delivery, with a distinct log phrase, rather than
    NAK'ing through the full backoff schedule like a transient failure.
    """


# The total time one _get_internal read may take, connect to last byte (issue #1498).
# Its callers pass httpx's per-phase timeout (10 seconds for each of connect, each
# read, write, and pool), which a response that drips a byte at least every 10 seconds
# never trips. A constant by decision, beside the per-phase literals it bounds, not a
# setting.
INTERNAL_READ_DEADLINE_SECONDS = 20.0


async def _get_internal(client, url, *, what, **kwargs):
    """GET an internal service URL, raising TransientUpstreamError on a failure
    that retry might fix (5xx or transport error). Returns the httpx.Response
    so the caller can handle 404 / other non-200 statuses itself.

    The read runs under INTERNAL_READ_DEADLINE_SECONDS in total; past it the
    request is cancelled and this raises the transport-error form,
    "<what>: transport error: TimeoutError", so every caller takes the path it
    already takes for a transport error (issue #1498).
    """
    try:
        async with asyncio.timeout(INTERNAL_READ_DEADLINE_SECONDS):
            resp = await client.get(url, **kwargs)
    except httpx.HTTPError as exc:
        raise TransientUpstreamError(f"{what}: transport error: {exc}") from exc
    except TimeoutError as exc:
        raise TransientUpstreamError(f"{what}: transport error: {type(exc).__name__}") from exc
    if resp.status_code >= 500:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")
    return resp


def _internal_record_found(resp, *, what: str) -> bool:
    """Judge an internal read's status: True on a 200, False on a 404, the ONLY
    answer that means the record is absent; every other status raises
    TransientUpstreamError with the "<what>: upstream <status>" text _get_internal
    uses for a 5xx. The rule of the switch device and template reads (issue #1203,
    through _inventory_record_or_none) and of the event corroboration check (issue
    #1215), whose answer decides a whole switch's rows or a whole event.

    The services answer a wrong X-Internal-Token with 403 "Invalid internal token",
    so a 401 or 403 (an INTERNAL_API_TOKEN rotation), a 409, or a 422 says nothing
    about whether the record exists. Raising NAKs the message so it is retried once
    the peer answers, and a persistent answer is dead-lettered after the normal
    backoff and can be replayed. Every caller passes the response _get_internal
    returned, so a 5xx never reaches here.
    """
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")
    return True


# The statuses an internal endpoint answers when it refuses the caller's
# X-Internal-Token (every service answers a wrong token with 403 "Invalid internal
# token"); during an INTERNAL_API_TOKEN rotation they say nothing about the record.
_TOKEN_REFUSED_STATUSES = (401, 403)


def _raise_if_token_refused(resp, *, what: str) -> None:
    """Raise TransientUpstreamError ("<what>: upstream <status>") on a 401 or 403
    (issue #1216); return for any other answer, which the caller judges as before.

    For the latest-config, hypervisor, and secret reads, which deliberately keep
    reading every other answer below 500 that is not a 200 as absent: a misread
    there degrades one connection, not a whole desired set, so they are not moved
    to the 404-only rule of _internal_record_found. A token refusal is the one
    answer that is common (every rotation) and stranding: read as absent it
    leaves a dynamic instance running after teardown, dead-letters a create as a
    missing config, or leaves an L3 switch's routes uninstalled while the fork
    version is stamped.
    """
    if resp.status_code in _TOKEN_REFUSED_STATUSES:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")


class _AsyncNullCtx:
    """Async context manager that yields a pre-existing object without closing it.

    Lets fetch helpers write `async with _client_ctx(client) as c:` uniformly
    whether they own a freshly-opened client (which must be closed) or are
    reusing a per-event client owned by the caller (which must NOT be closed
    here). This abstraction enables per-event client pooling (issue #137):
    one httpx.AsyncClient for the whole event, reused across many fetches,
    versus the prior per-call behavior (open, use, close every fetch).
    """

    def __init__(self, obj):
        self._obj = obj

    async def __aenter__(self):
        return self._obj

    async def __aexit__(self, *args):
        return False


def _client_ctx(client):
    """Return an async context manager yielding an httpx client.

    When `client` is None the helper opens (and closes) its own AsyncClient,
    preserving the standalone per-call behavior. When a client is supplied the
    caller owns its lifecycle, so we yield it without closing: this is how a
    single per-event client gets reused across many fetches (issue #137).
    """
    if client is None:
        return httpx.AsyncClient()
    return _AsyncNullCtx(client)


def _inventory_record_or_none(resp, *, what: str) -> dict | None:
    """Judge inventory's answer to a device or template read (issue #1203).

    A 200 whose body is a JSON object returns that object; a 404 returns None,
    the ONLY answer that means "not in inventory". Every other status raises
    TransientUpstreamError with the same "<what>: upstream <status>" text
    _get_internal uses for a 5xx (_internal_record_found), and a 200 whose body is not a JSON object
    (`null`, a list, unparseable text) raises it with "<what>: upstream answered
    with a malformed body", the rule execution_service._fetch_inventory_internal
    applies to the same routes. A None here makes the wiring layers pin the
    switch's rows as unresolvable with no attempt counted, so a 401 or 403 (an
    INTERNAL_API_TOKEN rotation) or any other answer about an existing switch
    must NAK and be driven again once inventory answers, never pin.
    _fetch_device and _fetch_template both judge through this one function so
    the two cannot drift.
    """
    if not _internal_record_found(resp, what=what):
        return None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise TransientUpstreamError(f"{what}: upstream answered with a malformed body")
    return body


async def _fetch_device(device_id: str, client=None) -> dict | None:
    """Fetch device details from inventory service.

    Returns None only on a 404. Raises TransientUpstreamError on a transport
    error and on every other non-200 (a 5xx, and since issue #1203 a 401, 403,
    409, 422, and so on) so the message NAKs and retries; see
    _inventory_record_or_none.

    When `client` is provided it is reused (per-event connection pooling, issue
    #137); when None a fresh client is opened for this one call as before.
    """
    url = f"{settings.inventory_service_url}/devices/{device_id}/internal"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch device {device_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        return _inventory_record_or_none(resp, what=f"fetch device {device_id}")


async def _fetch_template(template_id: str, client=None) -> dict | None:
    """Fetch template details from inventory service.

    Returns None only on a 404. Raises TransientUpstreamError on a transport
    error and on every other non-200 (a 5xx, and since issue #1203 a 401, 403,
    409, 422, and so on) so the message NAKs and retries; see
    _inventory_record_or_none.

    When `client` is provided it is reused (per-event connection pooling, issue
    #137); when None a fresh client is opened for this one call as before.
    """
    url = f"{settings.inventory_service_url}/templates/{template_id}/internal"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch template {template_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        return _inventory_record_or_none(resp, what=f"fetch template {template_id}")


async def _fetch_latest_config(device_id: str, client=None) -> dict | None:
    """Fetch a device's latest config version from the inventory service.

    Feeds L3 route provisioning (issue #20): the consumer has no acting user,
    so it reads the X-Internal-Token endpoint added for this purpose. Raises
    TransientUpstreamError on a 5xx or transport error, and since issue #1216 on
    a 401 or 403 (_raise_if_token_refused), so the message NAKs and retries; any
    other non-200 below 500 (no versions, unknown device) returns None, which
    the caller treats as "no routes to provision" (or `l3_switch_unconfigured`
    on the intent gate).

    When `client` is provided it is reused (per-event connection pooling, issue
    #137); when None a fresh client is opened for this one call as before.
    """
    url = f"{settings.inventory_service_url}/devices/{device_id}/config-versions/latest/internal"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch latest config for device {device_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch latest config for device {device_id}")
        if resp.status_code != 200:
            return None
        return resp.json()


async def _fetch_hypervisor(hypervisor_id: str, client=None) -> dict | None:
    """Fetch a hypervisor's internal record from the inventory service (issue #32).

    Raises TransientUpstreamError on a 5xx or transport error, and since issue
    #1216 on a 401 or 403 (_raise_if_token_refused), so the message NAKs and
    retries; any other non-200 below 500 (a genuine 404) returns None, which the
    create flow treats as a permanent config error and teardown as
    `recipe_config_missing`.
    """
    url = f"{settings.inventory_service_url}/hypervisors/{hypervisor_id}/internal"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch hypervisor {hypervisor_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch hypervisor {hypervisor_id}")
        if resp.status_code != 200:
            return None
        return resp.json()


async def _fetch_secret_value(secret_id: str, client=None) -> dict | None:
    """Fetch a secret's decrypted data dict from the secrets service (issue #32).

    Reads GET /internal/secrets/{id}/value (X-Internal-Token) and returns the
    `data` mapping of secret key-values. Raises TransientUpstreamError on a 5xx
    or transport error, and since issue #1216 on a 401 or 403, which the secrets
    service answers for a wrong internal token (_raise_if_token_refused), so the
    message NAKs and retries; any other non-200 below 500 (a genuine 404)
    returns None (a permanent config error to the create flow,
    `recipe_config_missing` to teardown).
    """
    url = f"{settings.secrets_service_url}/internal/secrets/{secret_id}/value"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch secret {secret_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch secret {secret_id}")
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data.get("data", {}) if isinstance(data, dict) else {}


class ForkIntent(list):
    """A fork's intended L1 wiring, exactly as before (ADR 0014 phase 3, issue #34,
    addendum X1: "a small frozen dataclass ForkIntent(wires, l3_routes) or a
    second return value; keep every existing caller's behavior").

    Subclasses ``list`` rather than adding a wrapper type, so this instance IS the
    L1 wires list every caller before phase 3 already expected:
    ``fork_intent == []``, ``for wire in fork_intent``, ``[w["x"] for w in
    fork_intent]``, and every existing test double
    (``AsyncMock(return_value=<plain list>)``, or a bare ``[]`` literal) keep
    working unchanged. The fork's resolved L3 routing intent
    (ADR 0014 phase 1's additive ``l3_routes`` on the internal fork GET) rides
    along as the ``.l3_routes`` attribute, grouped by switch device id (a string,
    matching every other device-id key this module already uses); a switch with
    no intent is simply absent from the map. New L3 code reads
    ``getattr(fork_intent, "l3_routes", {})`` rather than ``.l3_routes`` directly,
    so a caller that still passes a bare list through (an old test double)
    degrades to "no intent" instead of raising AttributeError.
    """

    def __init__(self, wires, l3_routes=None):
        super().__init__(wires)
        self.l3_routes: dict[str, list[dict]] = l3_routes or {}


async def _fetch_fork_intended_wires(reservation_id: str, client=None) -> ForkIntent:
    """Fetch a reservation fork's full intended L1 wiring, plus its resolved L3
    routing intent, from cabling (ADR 0007; L3 intent added ADR 0014 phase 3,
    issue #34).

    The desired set for the gap/heal full-reconcile path (Decision 4): cabling's
    internal fork GET returns every fork_connections row, the intended wiring as the
    human reviewed and saved it. Raises TransientUpstreamError on a 5xx or transport
    error so the message NAKs (an UPSTREAM failure, Decision 7); a 404 (no fork yet)
    returns an empty ForkIntent so the reconcile converges the applied set to empty.
    Any OTHER non-200 (a 403 during an INTERNAL_API_TOKEN rotation is the realistic
    case) also raises TransientUpstreamError (issue #460): this is the DESIRED set
    the L1/L2/L3 full reconciles converge live wiring toward, so misreading an auth
    or shape error as "empty" would tear down a live reservation's entire wiring and
    then stamp the version so nothing re-applies it. Unreadable intent must defer
    convergence (ADR 0007), never destroy state. The switch device and template reads
    (_fetch_device, _fetch_template) follow the same 404-only rule since issue #1203,
    because their None pins every pair on the switch; the other sibling _fetch_*
    helpers above (_fetch_latest_config, _fetch_hypervisor, _fetch_secret_value)
    keep the non-200-means-absent reading, which only degrades one connection, except
    that since issue #1216 a 401 or 403 (a token rotation) raises there too; do
    not "symmetrize" those with this branch. Only L1 rows are
    returned in the wires list; phase 1 wiring is L1 by construction, and a stray
    non-L1 row is ignored. The ``l3_routes`` field is additive on cabling's payload
    (ADR 0014 phase 1): a cabling image that predates it, or a response with no such
    key, means no intent for every switch, not an error.
    """
    url = f"{settings.cabling_service_url}/internal/forks/{reservation_id}"
    async with _client_ctx(client) as c:
        resp = await _get_internal(
            c,
            url,
            what=f"fetch fork wiring for reservation {reservation_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        if resp.status_code == 404:
            return ForkIntent([])
        if resp.status_code != 200:
            raise TransientUpstreamError(
                f"fetch fork wiring for reservation {reservation_id}: "
                f"unexpected status {resp.status_code}"
            )
        data = resp.json()
        connections = data.get("connections", []) if isinstance(data, dict) else []
        wires = [c for c in connections if (c.get("layer") or "L1") == "L1"]
        l3_routes: dict[str, list[dict]] = {}
        raw_routes = data.get("l3_routes") or [] if isinstance(data, dict) else []
        for route in raw_routes:
            device_id = str(route.get("device_id"))
            l3_routes.setdefault(device_id, []).append(route)
        return ForkIntent(wires, l3_routes)


class _FetchContext:
    """Per-event fetch context: one shared httpx client plus memoization caches.

    Created once per reservation lifecycle event (issue #137) so the layered
    wiring reconcile and terminal teardown passes reuse a single connection pool
    and never re-fetch the same switch device or the same latest-config twice.
    This is a performance critical optimization: dense topologies resolve many
    hops to a handful of switches, and without memoization each switch would be
    fetched N times. The caches map:
      - device_cache: device_id -> device dict | None
      - config_cache: device_id -> latest config version dict | None

    A None entry in device_cache or config_cache is a real cached "not found"
    (404), so a missing far end or config is classified at most once per
    event. The client is owned by the caller (handle_reservation_event); these
    helpers never close it.

    A read that raises is NOT remembered here: the next read of that record requests
    it again. The context outlives a single decision (in the retry tick one context
    serves every reservation of a layer and the release of superseded rows), and a
    failure remembered across those would turn one reservation's retryable blip into
    another allocation's permanent skip. The one place that remembers failures is a
    release pass, through its own _ReleasePassReads view (issue #1358).
    """

    def __init__(self, client):
        self._client = client
        self._device_cache: dict[str, dict | None] = {}
        self._config_cache: dict[str, dict | None] = {}
        self._template_cache: dict[str, dict | None] = {}

    @property
    def client(self):
        return self._client

    async def _read_once(self, key: str, cache: dict, fetch) -> dict | None:
        """Return cache[key], fetching it until a read answers (a 404 included)."""
        if key not in cache:
            cache[key] = await fetch(key, self._client)
        return cache[key]

    async def get_device(self, device_id: str) -> dict | None:
        """Return a far-end device, classifying it at most once per event."""
        return await self._read_once(device_id, self._device_cache, _fetch_device)

    async def get_latest_config(self, device_id: str) -> dict | None:
        """Return a device's latest config version, fetching at most once per event."""
        return await self._read_once(device_id, self._config_cache, _fetch_latest_config)

    async def get_template(self, template_id: str) -> dict | None:
        """Return a switch template, fetching it at most once per event."""
        return await self._read_once(template_id, self._template_cache, _fetch_template)


class _ReleasePassReads:
    """One allocation release pass's view of a _FetchContext (issue #1358).

    _release_orphaned_allocations builds a new one on every call. Reads go through
    the context, so the context's caches of answered reads are shared, but this view
    keeps its OWN map of reads that raised TransientUpstreamError, empty when the pass
    starts. Within the pass a remembered switch or template read is not requested
    again: the later read raises a new error of the same class with the same
    arguments, chained to the first, so an inventory outage costs one read timeout per
    switch per pass instead of one per allocation on that switch.

    The map is never written to the context and never read from it, so a failure from
    outside the pass (an apply's read, another reservation's read in the same retry
    tick) is never consulted here, and none is carried to the next pass, even one
    that shares the same context object. In a release pass a skipped delete_vlan is
    never re-driven (WIRE-VLAN-12), so a remembered failure must not outlive the pass
    that saw it. Any other exception is not remembered.
    """

    def __init__(self, ctx: _FetchContext):
        self._ctx = ctx
        self._failed: dict[tuple[str, str], TransientUpstreamError] = {}

    @property
    def client(self):
        return self._ctx.client

    async def _read(self, kind: str, key: str, read) -> dict | None:
        failed = self._failed.get((kind, key))
        if failed is not None:
            raise type(failed)(*failed.args) from failed
        try:
            return await read(key)
        except TransientUpstreamError as exc:
            self._failed[(kind, key)] = exc
            raise

    async def get_device(self, device_id: str) -> dict | None:
        return await self._read("device", device_id, self._ctx.get_device)

    async def get_template(self, template_id: str) -> dict | None:
        return await self._read("template", template_id, self._ctx.get_template)
