"""Client-side transport for one HERD service calling a sibling service.

`call_service` is THE way a converted service calls a sibling HERD service: it
builds the call, attaches the auth header, applies the caller's timeout, and
sends it on THE pooled client of the process (issue #1346). The converted
services are the `CONVERTED` set of `tests/unit/test_internal_client_wiring.py`,
which holds them to it. The other services call through `call_service` at some
sites and still build an httpx client per call at others until their
conversion; their lifespans install no pooled client, so their `call_service`
calls each open a client of their own as well.

`call_service` does not interpret the response, because the callers map
failures differently on purpose (reservations raises `RuntimeError`, inventory raises
`HTTPException` directly, the ACL helpers return `False` closed-by-default).
Interpretation stays at the call site.

`auth` selects one of two explicit variants:

    from herd_common.internal_client import InternalTokenAuth, ForwardedAuth, call_service

    # service-to-service, no acting user
    resp = await call_service(
        base_url, "GET", "/internal/admins",
        auth=InternalTokenAuth(token=settings.internal_api_token),
        timeout=5.0,
    )

    # forwards the caller's own JWT
    resp = await call_service(
        base_url, "GET", f"/groups/user/{user_id}",
        auth=ForwardedAuth(authorization=authorization),
        timeout=10.0,
    )

`InternalTokenAuth` with a missing/empty token raises `RuntimeError` (the
caller supplies the message text, since each existing call site has its own
wording); this mirrors reservations' `_cabling_fork_call` /
`_execution_wiring_call` convention. `ForwardedAuth` with a `None`
authorization is left to the caller to reject before calling `call_service`
at all (inventory's fetchers raise `HTTPException(500)` for that, a shape
this transport-only helper does not know about).

Transport errors (`httpx.HTTPError` and subclasses) propagate unchanged; a
non-2xx response is returned as-is rather than raised, so each caller keeps
its own status-code mapping.

The pooled client (issue #1346). A service's lifespan opens it with
`async with internal_client_lifespan():` around everything that may call a
sibling (its consumers included), so one process holds ONE `httpx.AsyncClient`
for every sibling call, and a second call to the same sibling reuses the
first one's connection instead of opening a new one. `call_service` takes the
installed client when it was installed on the running event loop and is still
open; otherwise (code that runs outside the lifespan: a test that calls a
service function directly, a script, a straggler after shutdown, another event
loop's thread) it opens a client for the one call and closes it after, which is
what every call did before #1346. The pooled client differs from those per-call
clients only in what pooling needs:

- connections are kept and reused, under `INTERNAL_CLIENT_LIMITS`: at most
  `MAX_CONNECTIONS` open at once, of which at most `MAX_KEEPALIVE_CONNECTIONS`
  are kept idle, each for at most `KEEPALIVE_EXPIRY_SECONDS`. A call that finds
  all `MAX_CONNECTIONS` in use waits for one, bounded by the pool part of its own
  timeout, and then raises `httpx.PoolTimeout`, an `httpx.TimeoutException`, so it
  reaches the same `except` as a connect or read timeout at every call site;
- it never stores a cookie (`_RefuseAllCookies`), so a `Set-Cookie` from one
  answer is never sent on a later call. A per-call client lived for one request
  and never sent one either.

Everything else is what a per-call `httpx.AsyncClient()` had: no default auth
or other base header (every auth header is set per call by `call_service`), no
redirect following, environment proxy and certificate settings honored
(`trust_env`, read once when the lifespan opens the client instead of at every
call; a process's environment does not change while it runs), HTTP/1.1, and no
retry. The timeout is per call: `timeout=X` bounds each of connect, read, write,
and the pool wait at X seconds, exactly as `timeout=X` did on a per-call client.

Stale connections. A sibling restarted (`make prod`, the config service's Save
and Restart) or idle past its own keep-alive closes its end of a kept
connection. httpcore drops a kept connection whose socket has become readable
(the peer's close arrived) before it hands it out, and `KEEPALIVE_EXPIRY_SECONDS`
is below uvicorn's default keep-alive timeout (5 s, which every HERD service
runs with), so an idle connection is dropped here before the sibling would close
it. A call after a restart therefore opens a new connection and succeeds or
fails as a per-call client's would. Nothing is retried: a call whose connection
dies after the request may have been received raises its `httpx` error, as a
per-call client's did, and is never sent twice.

This is the client-side counterpart to `internal_auth.internal_token_matches`,
the server-side constant-time verifier every service uses to check an inbound
`X-Internal-Token` header.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.cookiejar
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

import httpx
from pydantic import Field

# The pool of the one client (issue #1346). Every HERD service runs one uvicorn
# worker per container, and a request or a consumed event makes its sibling calls
# one after another (the one fan-out is integration's webhook delivery, which reads
# one signing key per matching subscription at once), so a process has as many
# calls in flight as it has requests and events in progress, plus that fan-out. A
# call waits for a connection only when MAX_CONNECTIONS calls of the process are
# already in flight: 100, httpx's own default, is more than six times a sibling's
# database pool (DB_POOL_SIZE + DB_MAX_OVERFLOW = 15 by default), so at that load
# the siblings are already queueing for their own database connections, and the
# wait is bounded by the call's own timeout. MAX_KEEPALIVE_CONNECTIONS (20, httpx's
# default too) caps the idle connections kept between bursts.
MAX_CONNECTIONS = 100
MAX_KEEPALIVE_CONNECTIONS = 20
# Below uvicorn's default keep-alive timeout of 5 seconds, so this side drops an
# idle connection before the sibling closes it (see the module docstring).
KEEPALIVE_EXPIRY_SECONDS = 4.0

INTERNAL_CLIENT_LIMITS = httpx.Limits(
    max_connections=MAX_CONNECTIONS,
    max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
    keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS,
)

# The type of every per-upstream `<UPSTREAM>_TIMEOUT_SECONDS` setting (issue
# #1346): a finite number of seconds above zero, so a zero, negative, or
# non-finite value stops the service at startup instead of failing every call.
UpstreamTimeoutSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class _RefuseAllCookies(http.cookiejar.DefaultCookiePolicy):
    """The pooled client's cookie policy: no cookie is ever stored or sent."""

    def set_ok(self, cookie: http.cookiejar.Cookie, request: object) -> bool:
        return False

    def return_ok(self, cookie: http.cookiejar.Cookie, request: object) -> bool:
        return False


def make_internal_client(*, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Build the pooled client `internal_client_lifespan` installs.

    `transport` is for tests (an `httpx.MockTransport`); in a service it is
    `None`, so httpx builds its own transport and, as for a per-call client,
    honors the environment's proxy settings.
    """
    return httpx.AsyncClient(
        limits=INTERNAL_CLIENT_LIMITS,
        cookies=http.cookiejar.CookieJar(policy=_RefuseAllCookies()),
        # The defaults of httpx.AsyncClient(), which every per-call client used.
        follow_redirects=False,
        trust_env=True,
        transport=transport,
    )


@dataclass(frozen=True)
class _Installed:
    client: httpx.AsyncClient
    loop: asyncio.AbstractEventLoop


_installed: _Installed | None = None


def installed_internal_client() -> httpx.AsyncClient | None:
    """The pooled client `call_service` uses now, or None.

    It is the client the innermost open `internal_client_lifespan` installed,
    provided it was installed on the running event loop and is not closed; a
    client is bound to the loop it was opened on, so code on another loop (a
    thread's, a test runner's) gets None and `call_service` uses a per-call client.
    """
    current = _installed
    if current is None or current.client.is_closed:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return current.client if loop is current.loop else None


@contextlib.asynccontextmanager
async def internal_client_lifespan(
    *, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    """Open THE pooled client for this process, install it, close it on exit.

    A service's lifespan wraps everything that may call a sibling in it, its
    consumers included, so the client closes after they stop; uvicorn runs the
    lifespan's shutdown only after the in-flight requests have finished. On exit
    the client that was installed before (normally none) is installed again, and
    then this one is closed, so a call that starts after the exit uses a
    per-call client instead of a closed one.
    """
    global _installed
    client = make_internal_client(transport=transport)
    previous = _installed
    mine = _Installed(client=client, loop=asyncio.get_running_loop())
    _installed = mine
    try:
        yield client
    finally:
        if _installed is mine:
            _installed = previous
        await client.aclose()


@dataclass(frozen=True)
class InternalTokenAuth:
    """Service-to-service auth: an `X-Internal-Token` header.

    `on_behalf_of`, when set, is the acting user's own bearer value, sent as
    `Authorization` beside the internal token so the callee can scope a read to
    that user (issue #1008: cabling redacts the fork read to the caller's device
    visibility). The internal token still authenticates the call; the callee
    decides what the forwarded identity changes.
    """

    token: str | None
    missing_token_message: str = "internal_api_token not configured"
    on_behalf_of: str | None = None


@dataclass(frozen=True)
class ForwardedAuth:
    """Forwards the caller's own bearer token as `Authorization`."""

    authorization: str


Auth = InternalTokenAuth | ForwardedAuth


async def call_service(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    timeout: float,
    auth: Auth,
) -> httpx.Response:
    """Issue one HTTP call to a sibling HERD service and return the raw response.

    `base_url` is joined with `path` verbatim (trailing/leading slashes are the
    caller's responsibility, matching every existing call site). `params`
    becomes the request's query string (e.g. inventory's device-group fetchers
    and notifications' preferences/holder lookups). `timeout` bounds each of
    connect, read, write, and the wait for a pooled connection, in seconds.
    Raises `RuntimeError` when `auth` is an `InternalTokenAuth` with no token
    configured, using `auth.missing_token_message`, before anything is sent. Any
    `httpx.HTTPError` raised by the transport (connection failure, timeout,
    `httpx.PoolTimeout` included) propagates unchanged so the caller applies its
    own mapping. A non-2xx response is returned, not raised;
    `httpx.Response.raise_for_status()` remains available to a caller that wants
    that instead. The call goes out on `installed_internal_client()`, or on a
    client opened for this call alone when there is none (see the module
    docstring).
    """
    if isinstance(auth, InternalTokenAuth):
        if not auth.token:
            raise RuntimeError(auth.missing_token_message)
        headers = {"X-Internal-Token": auth.token}
        if auth.on_behalf_of:
            headers["Authorization"] = auth.on_behalf_of
    else:
        headers = {"Authorization": auth.authorization}

    async with contextlib.AsyncExitStack() as stack:
        client = installed_internal_client()
        if client is None:
            client = await stack.enter_async_context(httpx.AsyncClient())
        return await client.request(
            method,
            f"{base_url}{path}",
            headers=headers,
            params=params,
            json=json_body,
            timeout=timeout,
        )


__all__ = [
    "INTERNAL_CLIENT_LIMITS",
    "KEEPALIVE_EXPIRY_SECONDS",
    "MAX_CONNECTIONS",
    "MAX_KEEPALIVE_CONNECTIONS",
    "Auth",
    "ForwardedAuth",
    "InternalTokenAuth",
    "UpstreamTimeoutSeconds",
    "call_service",
    "installed_internal_client",
    "internal_client_lifespan",
    "make_internal_client",
]
