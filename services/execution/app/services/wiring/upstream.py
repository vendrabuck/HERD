"""Upstream reads for execution's event handlers (issue #1341 step 1).

The errors that classify an inventory, cabling, reservations, or secrets answer
(TransientUpstreamError NAKs the message, PermanentEventError dead-letters it), the
one internal GET helper and its status judges, the inventory, cabling, hypervisor, and
secret fetchers, cabling's protected-port read (fetch_protected_ports,
ProtectedPortsUnavailable), ForkIntent, the UpstreamReader every layer reads through with its
release-pass view ReleasePassReads, and open_reader, which the entry points open a
reader with. Moved here from `app.services.nats_consumer`, which re-exports the moved
names for one release; the reader was the private _FetchContext until step 1b. The
names another app module uses are public (get_internal, internal_record_found, and
ReleasePassReads were private until the end of step 1); the fetchers and the helpers
only this module calls stay private. Every module imports these names from here,
never through nats_consumer.

The dynamic-instance and wiring layers call no fetcher: they read through the
UpstreamReader they were given (the event corroboration check in nats_consumer still
calls get_internal itself), so a test hands the code it calls a stub reader
(tests/_upstream_stub.py) instead of patching a fetcher. A test that pins a fetcher
itself, or the reader's own memoization, patches the fetcher here, where
UpstreamReader's read_* methods look it up. `tests/unit/test_patch_targets_are_live.py`
refuses a patch on a module that only re-exports the name.
"""

import asyncio
import contextlib
import copy
import uuid

import httpx
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)

from app.config import settings
from app.services.protected_ports import ProtectedPorts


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
    500 as absent, except the latest-config read's 409 (StoredConfigRefused,
    issue #1842).
    """


class PermanentEventError(RuntimeError):
    """A reservation event failed in a way that retry cannot fix.

    Sibling of TransientUpstreamError. Raised for non-retryable conditions
    (e.g. a dynamic recipe's template is missing: the answer is unchanged
    between delivery attempts, so backoff-and-retry only wastes max_deliver
    attempts before DLQ'ing). process_reservation_message routes this straight
    to the DLQ on the FIRST delivery, with a distinct log phrase, rather than
    NAK'ing through the full backoff schedule like a transient failure.
    """


class StoredConfigRefused(RuntimeError):
    """Inventory refused to answer a device's latest config version (issue #1842).

    Raised by _fetch_latest_config on a 409, which the internal latest read answers
    for a version stored nested deeper than inventory's bound (CFG-VER-3). It is its
    own outcome, distinct from both of the others: not "no config version" (None, a
    404), which would skip or release the switch as having no routes, and not
    TransientUpstreamError, since a retry gets the same answer until someone creates
    a new version. Every caller refuses the switch with `l3_switch_unconfigured` and
    loads no driver, and none reads it as a switch with no routes (WIRE-ORDER-14).
    """


# The total time one get_internal read may take, connect to last byte (issue #1498).
# Its callers pass httpx's per-phase timeout (10 seconds for each of connect, each
# read, write, and pool), which a response that drips a byte at least every 10 seconds
# never trips. A constant by decision, beside the per-phase literals it bounds, not a
# setting.
INTERNAL_READ_DEADLINE_SECONDS = 20.0


async def get_internal(client, url, *, what, **kwargs):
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


def internal_record_found(resp, *, what: str) -> bool:
    """Judge an internal read's status: True on a 200, False on a 404, the ONLY
    answer that means the record is absent; every other status raises
    TransientUpstreamError with the "<what>: upstream <status>" text get_internal
    uses for a 5xx. The rule of the switch device and template reads (issue #1203,
    through _inventory_record_or_none) and of the event corroboration check (issue
    #1215), whose answer decides a whole switch's rows or a whole event.

    The services answer a wrong X-Internal-Token with 403 "Invalid internal token",
    so a 401 or 403 (an INTERNAL_API_TOKEN rotation), a 409, or a 422 says nothing
    about whether the record exists. Raising NAKs the message so it is retried once
    the peer answers, and a persistent answer is dead-lettered after the normal
    backoff and can be replayed. Every caller passes the response get_internal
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
    reading every other answer below 500 that is not a 200 as absent (but for the
    latest-config read's 409, StoredConfigRefused, issue #1842): a misread
    there degrades one connection, not a whole desired set, so they are not moved
    to the 404-only rule of internal_record_found. A token refusal is the one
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


def _malformed(what: str, reason: str) -> str:
    """The text of a TransientUpstreamError for a body a read cannot use: `reason` is
    `read_json_body`'s fixed code, never anything the peer sent (issue #2032)."""
    return f"{what}: upstream answered with a malformed body ({reason})"


def _object_body(resp, *, what: str) -> dict:
    """The JSON object a peer's 200 holds, read through `read_json_body`; any other body
    raises TransientUpstreamError (`_malformed`), so the message NAKs or the retry tick
    leaves its rows for a later one: a body that cannot be read says nothing about the
    record, so it is never read as absent or as empty (issue #2032)."""
    try:
        return read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        raise TransientUpstreamError(_malformed(what, exc.reason)) from None


def _inventory_record_or_none(resp, *, what: str) -> dict | None:
    """Judge inventory's answer to a device or template read (issue #1203).

    A 200 whose body is a JSON object returns that object; a 404 returns None,
    the ONLY answer that means "not in inventory". Every other status raises
    TransientUpstreamError with the same "<what>: upstream <status>" text
    get_internal uses for a 5xx (internal_record_found), and a 200 whose body is not a JSON object
    (`null`, a list, unparseable or too deeply nested text) raises it with "<what>:
    upstream answered with a malformed body (<reason>)", the rule
    execution_service._fetch_inventory_internal applies to the same routes. A None
    here makes the wiring layers pin the
    switch's rows as unresolvable with no attempt counted, so a 401 or 403 (an
    INTERNAL_API_TOKEN rotation) or any other answer about an existing switch
    must NAK and be driven again once inventory answers, never pin.
    _fetch_device and _fetch_template both judge through this one function so
    the two cannot drift.
    """
    if not internal_record_found(resp, what=what):
        return None
    return _object_body(resp, what=what)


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
        resp = await get_internal(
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
        resp = await get_internal(
            c,
            url,
            what=f"fetch template {template_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        return _inventory_record_or_none(resp, what=f"fetch template {template_id}")


def _recipe_hold_or_none(resp, *, what: str) -> dict | None:
    """Judge inventory's answer to a hold read (DYN-HOLD-3, issues #2004 and #2005).

    Only the hold route's own answer is read: a 200 whose body is a JSON object holding
    `template_found` and `hypervisor_found` (each a boolean) and `driver_id` and
    `hypervisor_id` (each a string or null). `template_found` false returns None (the
    template is gone); true returns the body. Every other answer raises
    TransientUpstreamError: "<what>: upstream <status>" for any status but 200, and
    "<what>: upstream answered with a malformed body (<reason>)" for any other 200.

    A 404 is one of those other answers, whatever its body. The hold route says a
    template is gone only inside its 200 body and never answers 404, so a 404 comes
    from a server that does not have the route (an inventory older than it answers
    FastAPI's `{"detail": "Not Found"}`, the gateway its own text) and says nothing
    about the template. Read as gone, it would retire an unstarted row and dead-letter
    every dynamic create while such an inventory runs; read as transient, the event is
    redelivered with nothing run.
    """
    if resp.status_code != 200:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")
    body = _object_body(resp, what=what)
    readable = (
        isinstance(body.get("template_found"), bool)
        and isinstance(body.get("hypervisor_found"), bool)
        and all(
            key in body and (body[key] is None or isinstance(body[key], str))
            for key in ("driver_id", "hypervisor_id")
        )
    )
    if not readable:
        raise TransientUpstreamError(_malformed(what, WRONG_FIELD))
    return body if body["template_found"] else None


# The client's per-phase timeout of a hold read (issues #2004, #2005). Inventory's hold
# route waits for two row locks in turn, the template's and then the hypervisor's, each
# for at most `RECIPE_HOLD_LOCK_TIMEOUT_MS` (8 seconds), so it answers within 16 seconds
# plus its own statements; 18 seconds is above that, so a hold read that waits out both
# locks is answered (a 200, or inventory's 503) rather than cut off by the client, and
# below INTERNAL_READ_DEADLINE_SECONDS (20 seconds), which still bounds the whole read.
# tests/unit/test_recipe_hold_timeouts.py pins all three relations.
RECIPE_HOLD_READ_TIMEOUT_SECONDS = 18.0


async def _fetch_recipe_hold(template_id: str, hypervisor_id: str, client=None) -> dict | None:
    """Read a dynamic template's recipe again under inventory's shared row locks.

    `GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal` takes the
    template row and the hypervisor row `FOR SHARE`, so it waits for an admin write
    that holds either one locked across its ask of execution, and answers whether the
    template exists (`template_found`), its `driver_id` and `hypervisor_id`, and whether
    the hypervisor exists (DYN-HOLD-3). Judged by `_recipe_hold_or_none`: None only when
    the route answers `template_found` false.
    """
    url = (
        f"{settings.inventory_service_url}/templates/{template_id}"
        f"/recipe-hold/{hypervisor_id}/internal"
    )
    what = f"hold template {template_id}"
    async with _client_ctx(client) as c:
        resp = await get_internal(
            c,
            url,
            what=what,
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=RECIPE_HOLD_READ_TIMEOUT_SECONDS,
        )
        return _recipe_hold_or_none(resp, what=what)


async def _fetch_latest_config(device_id: str, client=None) -> dict | None:
    """Fetch a device's latest config version from the inventory service.

    Feeds L3 route provisioning (issue #20): the consumer has no acting user,
    so it reads the X-Internal-Token endpoint added for this purpose. Raises
    TransientUpstreamError on a 5xx or transport error, and since issue #1216 on
    a 401 or 403 (_raise_if_token_refused), so the message NAKs and retries.
    Raises StoredConfigRefused on a 409 (issue #1842: inventory refuses a latest
    version stored nested past its bound), which every caller records as
    `l3_switch_unconfigured`. Any other non-200 below 500 (no versions, unknown
    device) returns None, which the caller treats as "no routes to provision" (or
    `l3_switch_unconfigured` on the intent gate). A 200 whose body is not a JSON object
    with an object `config` is neither, and raises TransientUpstreamError (issue #2032):
    read as no routes, it would leave the switch's routes out with the version stamped.

    When `client` is provided it is reused (per-event connection pooling, issue
    #137); when None a fresh client is opened for this one call as before.
    """
    url = f"{settings.inventory_service_url}/devices/{device_id}/config-versions/latest/internal"
    async with _client_ctx(client) as c:
        resp = await get_internal(
            c,
            url,
            what=f"fetch latest config for device {device_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch latest config for device {device_id}")
        if resp.status_code == 409:
            raise StoredConfigRefused(
                f"fetch latest config for device {device_id}: stored config refused (409)"
            )
        if resp.status_code != 200:
            return None
        version = _object_body(resp, what=f"fetch latest config for device {device_id}")
        if not isinstance(version.get("config"), dict):
            raise TransientUpstreamError(
                _malformed(f"fetch latest config for device {device_id}", WRONG_FIELD)
            )
        return version


async def _fetch_hypervisor(hypervisor_id: str, client=None) -> dict | None:
    """Fetch a hypervisor's internal record from the inventory service (issue #32).

    Raises TransientUpstreamError on a 5xx or transport error, and since issue
    #1216 on a 401 or 403 (_raise_if_token_refused), so the message NAKs and
    retries; any other non-200 below 500 (a genuine 404) returns None, which the
    create flow treats as a permanent config error and teardown as
    `recipe_config_missing`. A 200 whose body is not a JSON object raises
    TransientUpstreamError too (issue #2032).
    """
    url = f"{settings.inventory_service_url}/hypervisors/{hypervisor_id}/internal"
    async with _client_ctx(client) as c:
        resp = await get_internal(
            c,
            url,
            what=f"fetch hypervisor {hypervisor_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch hypervisor {hypervisor_id}")
        if resp.status_code != 200:
            return None
        return _object_body(resp, what=f"fetch hypervisor {hypervisor_id}")


async def _fetch_secret_value(secret_id: str, client=None) -> dict | None:
    """Fetch a secret's decrypted data dict from the secrets service (issue #32).

    Reads GET /internal/secrets/{id}/value (X-Internal-Token) and returns the
    `data` mapping of secret key-values. Raises TransientUpstreamError on a 5xx
    or transport error, and since issue #1216 on a 401 or 403, which the secrets
    service answers for a wrong internal token (_raise_if_token_refused), so the
    message NAKs and retries; any other non-200 below 500 (a genuine 404)
    returns None (a permanent config error to the create flow,
    `recipe_config_missing` to teardown). A 200 whose body is not a JSON object with an
    object `data` whose values are all strings raises TransientUpstreamError too (issue
    #2032); only an empty `data` object is "no keys".
    """
    url = f"{settings.secrets_service_url}/internal/secrets/{secret_id}/value"
    async with _client_ctx(client) as c:
        resp = await get_internal(
            c,
            url,
            what=f"fetch secret {secret_id}",
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        _raise_if_token_refused(resp, what=f"fetch secret {secret_id}")
        if resp.status_code != 200:
            return None
        data = _object_body(resp, what=f"fetch secret {secret_id}").get("data")
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise TransientUpstreamError(_malformed(f"fetch secret {secret_id}", WRONG_FIELD))
        return data


class ProtectedPortsUnavailable(TransientUpstreamError):
    """Cabling's protected-port read gave no usable answer (BB-PROT-5).

    Raised by fetch_protected_ports on a transport error, any status but 200 (a 404
    included: a cabling without the route says nothing about which ports are
    protected), and a 200 whose body does not hold exactly one entry, with a list of
    port names, for each device asked. A TransientUpstreamError, so wiring NAKs and is
    driven again later, a retry tick skips the reservation's builds, and the manual
    wiring retry answers 503; never read as "nothing protected".
    """


# The most device ids one protected-port read names (cabling refuses more with 422).
PROTECTED_PORTS_BATCH = 100


def _protected_ports_body(resp, asked: list[str], *, what: str) -> dict[str, frozenset[str]]:
    """Judge cabling's answer to one protected-port read of the ids in `asked`."""
    if resp.status_code != 200:
        raise ProtectedPortsUnavailable(f"{what}: upstream {resp.status_code}")
    try:
        devices = read_json_body(resp, expect=dict).get("devices")
    except UpstreamBodyUnusable as exc:
        raise ProtectedPortsUnavailable(_malformed(what, exc.reason)) from None
    answer: dict[str, frozenset[str]] = {}
    malformed = ProtectedPortsUnavailable(_malformed(what, WRONG_FIELD))
    if not isinstance(devices, list):
        raise malformed
    for entry in devices:
        if not isinstance(entry, dict):
            raise malformed
        device_id, ports = entry.get("device_id"), entry.get("ports")
        if not isinstance(device_id, str) or not isinstance(ports, list):
            raise malformed
        if not all(isinstance(port, str) for port in ports):
            raise malformed
        try:
            key = str(uuid.UUID(device_id))
        except ValueError:
            raise malformed from None
        if key in answer:
            raise malformed
        answer[key] = frozenset(ports)
    if set(answer) != set(asked):
        raise malformed
    return answer


async def fetch_protected_ports(device_ids, client=None) -> dict[str, frozenset[str]]:
    """Read the protected ports of `device_ids` from cabling (ADR 0019, BB-PROT-5).

    `GET /internal/protected-ports?device_id=...` with X-Internal-Token, at most
    PROTECTED_PORTS_BATCH ids per request, so a set of N distinct devices costs
    ceil(N / 100) requests and an empty set none. Returns each device's canonical id
    mapped to the names of its protected ports (empty when it has none). Raises
    ProtectedPortsUnavailable, a TransientUpstreamError, when any request gets no usable
    answer (`_protected_ports_body`); nothing is returned for part of the set.
    """
    asked = list(dict.fromkeys(str(uuid.UUID(str(d))) for d in device_ids))
    result: dict[str, frozenset[str]] = {}
    url = f"{settings.cabling_service_url}/internal/protected-ports"
    async with _client_ctx(client) as c:
        for start in range(0, len(asked), PROTECTED_PORTS_BATCH):
            batch = asked[start : start + PROTECTED_PORTS_BATCH]
            what = f"fetch protected ports of {len(batch)} device(s)"
            try:
                resp = await get_internal(
                    c,
                    url,
                    what=what,
                    params=[("device_id", d) for d in batch],
                    headers={"X-Internal-Token": settings.internal_api_token},
                    timeout=10.0,
                )
            except ProtectedPortsUnavailable:
                raise
            except TransientUpstreamError as exc:
                raise ProtectedPortsUnavailable(*exc.args) from exc
            result.update(_protected_ports_body(resp, batch, what=what))
    return result


# Cabling's 404 detail on a fork route of a reservation with no fork
# (`services/cabling/app/routes/forks.py`, `_load_fork`), the one answer read as "no wires".
CABLING_NO_FORK_DETAIL = "Fork not found"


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


def _fork_intent(body: dict, *, what: str) -> ForkIntent:
    """The ForkIntent of cabling's fork answer, or TransientUpstreamError (issue #2032).

    `wires_keyed_by_line` must be true: each wire's `edge_key` is then the key of the line
    it serves (TOPO-FORK-27), which is what the hops are paired by. A cabling from before
    issue #2283 does not send it and answers stored keys, under which a line's hops may not
    pair; what the ledger holds for that line would then be released.

    `connections` must be a list of objects; each one's `layer` a string, null, or
    absent; each L1 one's `device_a_id` and `device_b_id` a UUID and its `port_a` and
    `port_b` a string. `l3_routes` must be null, absent, or a list of objects with a UUID
    `device_id` and a string `destination` and `interface`. Anything else is not
    readable intent: a hop or a route left out for its shape would be released from live
    wiring, so nothing is kept of such an answer.
    """
    if body.get("wires_keyed_by_line") is not True:
        raise TransientUpstreamError(f"{what}: cabling does not key the wires by line")
    connections, raw_routes = body.get("connections"), body.get("l3_routes")
    if not isinstance(connections, list) or not all(_usable_hop(c) for c in connections):
        raise TransientUpstreamError(_malformed(what, WRONG_FIELD))
    if raw_routes is None:
        raw_routes = []
    if not isinstance(raw_routes, list) or not all(_usable_route(r) for r in raw_routes):
        raise TransientUpstreamError(_malformed(what, WRONG_FIELD))
    l3_routes: dict[str, list[dict]] = {}
    for route in raw_routes:
        l3_routes.setdefault(route["device_id"], []).append(route)
    return ForkIntent([c for c in connections if (c.get("layer") or "L1") == "L1"], l3_routes)


def _usable_hop(row: object) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("layer"), str | None):
        return False
    if (row.get("layer") or "L1") != "L1":
        return True  # never used: only L1 rows are hops
    return all(is_uuid_text(row.get(key)) for key in ("device_a_id", "device_b_id")) and all(
        isinstance(row.get(key), str) for key in ("port_a", "port_b")
    )


def _usable_route(row: object) -> bool:
    return (
        isinstance(row, dict)
        and is_uuid_text(row.get("device_id"))
        and all(isinstance(row.get(key), str) for key in ("destination", "interface"))
    )


def _says_no_fork(resp) -> bool:
    """Whether cabling answered that the reservation has no fork: its own 404, by its
    detail. Any other 404 says nothing about the fork."""
    if resp.status_code != 404:
        return False
    try:
        return read_json_body(resp, expect=dict).get("detail") == CABLING_NO_FORK_DETAIL
    except UpstreamBodyUnusable:
        return False


async def _fetch_fork_intended_wires(reservation_id: str, client=None) -> ForkIntent:
    """Fetch a reservation fork's full intended L1 wiring, plus its resolved L3
    routing intent, from cabling (ADR 0007; L3 intent added ADR 0014 phase 3,
    issue #34).

    The desired set of every wiring pass (Decision 4 as amended): cabling's internal fork
    GET returns every fork_connections row, the intended wiring as the human reviewed and
    saved it. All three layers release what it does not hold, so only an answer that
    positively says what the fork holds is read as intent. That is a 200 with the shape
    `_fork_intent` requires, or cabling's own "no fork" (`_says_no_fork`), which returns an
    empty ForkIntent, so the reconcile converges the applied set to empty. Everything else
    raises TransientUpstreamError, so the message NAKs and nothing is driven or stamped
    (Decision 7): a 5xx or transport error, a 403 during an INTERNAL_API_TOKEN rotation or
    any other non-200 (issue #460), a 404 that is not cabling's own (a missing route, a
    gateway's page, issue #2283), and a 200 whose body is not the required shape (issue
    #2032). Unreadable intent must defer convergence (ADR 0007), never destroy state.

    The switch device and template reads (_fetch_device, _fetch_template) read only a 404
    as absent since issue #1203, because their None pins every pair on the switch; the
    other sibling _fetch_* helpers above (_fetch_latest_config, _fetch_hypervisor,
    _fetch_secret_value) keep the non-200-means-absent reading, which only degrades one
    connection, except that since issue #1216 a 401 or 403 (a token rotation) raises there
    too, and since issue #1842 the latest-config read's 409 raises StoredConfigRefused; do
    not "symmetrize" those with this read. Only L1 rows are returned in the wires list;
    phase 1 wiring is L1 by construction, and a stray non-L1 row is ignored. The
    ``l3_routes`` field is additive on cabling's payload (ADR 0014 phase 1): a response
    with no such key means no intent for every switch, not an error.
    """
    url = f"{settings.cabling_service_url}/internal/forks/{reservation_id}"
    async with _client_ctx(client) as c:
        what = f"fetch fork wiring for reservation {reservation_id}"
        resp = await get_internal(
            c,
            url,
            what=what,
            headers={"X-Internal-Token": settings.internal_api_token},
            timeout=10.0,
        )
        if _says_no_fork(resp):
            return ForkIntent([])
        if resp.status_code != 200:
            raise TransientUpstreamError(f"{what}: unexpected status {resp.status_code}")
        return _fork_intent(_object_body(resp, what=what), what=what)


class UpstreamReader:
    """The reads one reservation event, or one layer's pass of a retry, makes of
    inventory, cabling, and the secrets service (issue #137; public since issue #1341
    step 1b, before that the private _FetchContext).

    Every layer that reads upstream state (the dynamic-instance create and teardown,
    the L1, L2, and L3 applies and reconciles, the retry channels' reattempts, and the
    ledger teardown) receives one as a parameter from its caller and reads through
    it; only the entry points open one, through open_reader. A test hands an entry
    point or a layer its own reader (tests/_upstream_stub.py) instead of patching the
    module a read is written in.

    The read_* methods are the one seam where the reader sends a request: each call
    is one read through the fetcher of this module (_fetch_device, _fetch_template,
    _fetch_recipe_hold, _fetch_latest_config, _fetch_hypervisor, _fetch_secret_value,
    _fetch_fork_intended_wires, fetch_protected_ports) over the reader's client, and
    that fetcher decides what each answer means (a record, None,
    TransientUpstreamError, for the latest config StoredConfigRefused, for protected
    ports ProtectedPortsUnavailable); nothing is remembered. The get_* methods memoize
    on top of read_device, read_latest_config, read_template, and read_protected_ports:
    dense topologies resolve many hops to a handful of switches, and without
    memoization each switch would be read once per hop. The caches map:
      - device_cache: device_id to device dict | None
      - config_cache: device_id to latest config version dict | None
      - template_cache: template_id to template dict | None
      - protected_cache: device_id to its protected port names (ADR 0019)

    A None entry in a cache is a real cached "not found" (404), so a missing far end,
    config, or template is classified at most once per reader. The client is owned by
    whoever opened it (open_reader); the reader never closes it.

    A read that raises is NOT remembered here: the next read of that record requests
    it again. A reader outlives a single decision (in the retry tick one reader serves
    every reservation of a layer and the release of superseded rows), and a failure
    remembered across those would turn one reservation's retryable blip into another
    allocation's permanent skip. The one place that remembers failures is a release
    pass, through its own ReleasePassReads view (issue #1358).
    """

    def __init__(self, client):
        self._client = client
        self._device_cache: dict[str, dict | None] = {}
        self._config_cache: dict[str, dict | None] = {}
        self._template_cache: dict[str, dict | None] = {}
        self._protected_cache: dict[str, frozenset[str]] = {}

    @property
    def client(self):
        return self._client

    def fresh(self) -> "UpstreamReader":
        """A reader of the same class over the same client with empty caches.

        Every other attribute is shared with this reader (a shallow copy), so a test's
        stub keeps its tables and its record of reads. open_reader gives each pass of
        an entry point one of these when the entry point's caller supplied a reader.
        """
        other = copy.copy(self)
        other._device_cache = {}
        other._config_cache = {}
        other._template_cache = {}
        other._protected_cache = {}
        return other

    async def _read_once(self, key: str, cache: dict, read) -> dict | None:
        """Return cache[key], reading it until a read answers (a 404 included)."""
        if key not in cache:
            cache[key] = await read(key)
        return cache[key]

    async def get_device(self, device_id: str) -> dict | None:
        """Return a far-end device, classifying it at most once per reader."""
        return await self._read_once(device_id, self._device_cache, self.read_device)

    async def get_latest_config(self, device_id: str) -> dict | None:
        """Return a device's latest config version, reading it at most once per reader."""
        return await self._read_once(device_id, self._config_cache, self.read_latest_config)

    async def get_template(self, template_id: str) -> dict | None:
        """Return a switch template, reading it at most once per reader."""
        return await self._read_once(template_id, self._template_cache, self.read_template)

    async def get_protected_ports(self, device_ids) -> ProtectedPorts:
        """The protected ports of `device_ids` (BB-PROT-5), each device read at most once
        per reader: the devices not yet answered are read in ONE read_protected_ports
        call (one request per 100 of them), and an answered device is remembered. A
        failed read raises ProtectedPortsUnavailable and remembers nothing. The answer
        covers exactly the devices asked."""
        asked = list(dict.fromkeys(str(uuid.UUID(str(d))) for d in device_ids))
        missing = [d for d in asked if d not in self._protected_cache]
        if missing:
            answer = await self.read_protected_ports(missing)
            for device_id in missing:
                if device_id not in answer:
                    raise ProtectedPortsUnavailable(
                        f"fetch protected ports: no entry for device {device_id}"
                    )
                self._protected_cache[device_id] = frozenset(answer[device_id])
        return ProtectedPorts({d: self._protected_cache[d] for d in asked})

    async def read_device(self, device_id: str) -> dict | None:
        """One read of a device (_fetch_device), not remembered."""
        return await _fetch_device(device_id, self._client)

    async def read_template(self, template_id: str) -> dict | None:
        """One read of a template (_fetch_template), not remembered."""
        return await _fetch_template(template_id, self._client)

    async def read_recipe_hold(self, template_id: str, hypervisor_id: str) -> dict | None:
        """One hold read of a dynamic template and a hypervisor (_fetch_recipe_hold)."""
        return await _fetch_recipe_hold(template_id, hypervisor_id, self._client)

    async def read_latest_config(self, device_id: str) -> dict | None:
        """One read of a device's latest config version (_fetch_latest_config)."""
        return await _fetch_latest_config(device_id, self._client)

    async def read_hypervisor(self, hypervisor_id: str) -> dict | None:
        """One read of a hypervisor's internal record (_fetch_hypervisor)."""
        return await _fetch_hypervisor(hypervisor_id, self._client)

    async def read_secret_value(self, secret_id: str) -> dict | None:
        """One read of a secret's data mapping (_fetch_secret_value)."""
        return await _fetch_secret_value(secret_id, self._client)

    async def read_fork_intent(self, reservation_id: str) -> ForkIntent:
        """One read of a reservation fork's intended wiring (_fetch_fork_intended_wires)."""
        return await _fetch_fork_intended_wires(reservation_id, self._client)

    async def read_protected_ports(self, device_ids: list[str]) -> dict[str, frozenset[str]]:
        """One read of the protected ports of `device_ids` (fetch_protected_ports)."""
        return await fetch_protected_ports(device_ids, self._client)


@contextlib.asynccontextmanager
async def open_reader(reader: UpstreamReader | None = None):
    """Open the UpstreamReader for one event, or for one layer's pass of a retry.

    With no reader, opens one httpx client for the block, yields a new UpstreamReader
    over it, and closes the client when the block ends, also when the block raises.
    Before issue #1341 step 1b each event handler opened its client inline, and each
    retry pass opened its own partway through the pass; an entry point of the retry
    service now opens one around a layer's whole pass. With a reader (the entry
    point's caller supplied one), yields reader.fresh(), a reader of the same class
    over the same client with empty caches, and closes nothing, so each pass memoizes
    on its own either way.
    """
    if reader is not None:
        yield reader.fresh()
        return
    async with httpx.AsyncClient() as client:
        yield UpstreamReader(client)


class ReleasePassReads:
    """One allocation release pass's view of an UpstreamReader (issue #1358).

    _release_orphaned_allocations builds a new one on every call. Reads go through
    the reader, so the reader's caches of answered reads are shared, but this view
    keeps its OWN map of reads that raised TransientUpstreamError, empty when the pass
    starts. Within the pass a remembered switch or template read is not requested
    again: the later read raises a new error of the same class with the same
    arguments, chained to the first, so an inventory outage costs one read timeout per
    switch per pass instead of one per allocation on that switch.

    The map is never written to the reader and never read from it, so a failure from
    outside the pass (an apply's read, another reservation's read in the same retry
    tick) is never consulted here, and none is carried to the next pass, even one
    that shares the same reader object. In a release pass a skipped delete_vlan is
    never re-driven (WIRE-VLAN-12), so a remembered failure must not outlive the pass
    that saw it. Any other exception is not remembered.
    """

    def __init__(self, ctx: UpstreamReader):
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
