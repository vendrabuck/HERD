"""Tests for herd_common.internal_client.

Covers the failure modes rather than just the happy path: transport error
propagation, non-2xx passthrough, missing internal token, and that each auth
variant sets the header it claims to.
"""

import httpx
import pytest
from herd_common.internal_client import ForwardedAuth, InternalTokenAuth, call_service


@pytest.mark.asyncio
async def test_internal_token_auth_sets_x_internal_token_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)

    async def _fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return httpx.AsyncClient(*args, **kwargs)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        resp = await call_service(
            "http://svc",
            "GET",
            "/internal/thing",
            timeout=5.0,
            auth=InternalTokenAuth(token="tok"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert resp.status_code == 200
    assert seen["headers"]["x-internal-token"] == "tok"
    assert "authorization" not in seen["headers"]


@pytest.mark.asyncio
async def test_forwarded_auth_sets_authorization_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        resp = await call_service(
            "http://svc",
            "GET",
            "/groups/user/abc",
            timeout=5.0,
            auth=ForwardedAuth(authorization="Bearer jwt-here"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert resp.status_code == 200
    assert seen["headers"]["authorization"] == "Bearer jwt-here"
    assert "x-internal-token" not in seen["headers"]


@pytest.mark.asyncio
async def test_missing_internal_token_raises_runtime_error_with_caller_message():
    with pytest.raises(RuntimeError, match="cannot reach cabling forks"):
        await call_service(
            "http://cabling",
            "GET",
            "/internal/forks",
            timeout=10.0,
            auth=InternalTokenAuth(
                token="",
                missing_token_message=(
                    "internal_api_token not configured; cannot reach cabling forks"
                ),
            ),
        )


@pytest.mark.asyncio
async def test_none_internal_token_raises_runtime_error():
    with pytest.raises(RuntimeError):
        await call_service(
            "http://cabling",
            "GET",
            "/internal/forks",
            timeout=10.0,
            auth=InternalTokenAuth(token=None),
        )


@pytest.mark.asyncio
async def test_transport_error_propagates_as_httpx_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    transport = httpx.MockTransport(handler)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        with pytest.raises(httpx.HTTPError):
            await call_service(
                "http://svc",
                "GET",
                "/internal/thing",
                timeout=5.0,
                auth=InternalTokenAuth(token="tok"),
            )
    finally:
        mod.httpx.AsyncClient = orig


@pytest.mark.asyncio
async def test_non_2xx_response_returned_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    transport = httpx.MockTransport(handler)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        resp = await call_service(
            "http://svc",
            "GET",
            "/internal/thing",
            timeout=5.0,
            auth=InternalTokenAuth(token="tok"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert resp.status_code == 503
    assert resp.text == "unavailable"


@pytest.mark.asyncio
async def test_json_body_and_method_forwarded():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(201, json={"created": True})

    transport = httpx.MockTransport(handler)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        resp = await call_service(
            "http://cabling",
            "PUT",
            "/internal/forks/abc",
            json_body={"a": 1},
            timeout=10.0,
            auth=InternalTokenAuth(token="tok"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert resp.status_code == 201
    assert seen["method"] == "PUT"
    assert seen["url"] == "http://cabling/internal/forks/abc"
    assert seen["body"] == b'{"a":1}'


@pytest.mark.asyncio
async def test_params_become_query_string():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)

    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        resp = await call_service(
            "http://user-profile",
            "GET",
            "/preferences/internal",
            params={"user_id": "abc-123"},
            timeout=5.0,
            auth=InternalTokenAuth(token="tok"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert resp.status_code == 200
    assert seen["params"] == {"user_id": "abc-123"}


@pytest.mark.asyncio
async def test_internal_token_auth_on_behalf_of_adds_authorization_header():
    """Issue #1008: the acting user's bearer rides beside the internal token."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    import herd_common.internal_client as mod

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = lambda *a, **kw: orig(*a, **{**kw, "transport": transport})
    try:
        await call_service(
            "http://svc",
            "GET",
            "/internal/thing",
            timeout=5.0,
            auth=InternalTokenAuth(token="tok", on_behalf_of="Bearer user-jwt"),
        )
    finally:
        mod.httpx.AsyncClient = orig

    assert seen["headers"]["x-internal-token"] == "tok"
    assert seen["headers"]["authorization"] == "Bearer user-jwt"


# --- The pooled client (issue #1346) -----------------------------------------
#
# A service's lifespan opens THE client of the process with
# `internal_client_lifespan`; `call_service` sends on it when it was installed on
# the running loop and is open, and on a client of its own otherwise. The tests
# below open it on an httpx.MockTransport; the real-socket behavior (one connection
# for two calls, a sibling restart, the pool limit, proxies) is in
# test_internal_client_socket.py.


def _phases(seconds: float) -> dict[str, float]:
    return {"connect": seconds, "read": seconds, "write": seconds, "pool": seconds}


def _recording(seen: list, response=None):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response(request) if response else httpx.Response(200, json={"ok": True})

    return httpx.MockTransport(handler)


async def test_call_service_sends_on_the_installed_client_and_builds_no_other(monkeypatch):
    import herd_common.internal_client as mod

    seen: list[httpx.Request] = []
    async with mod.internal_client_lifespan(transport=_recording(seen)) as client:
        assert mod.installed_internal_client() is client

        def _no_new_client(*args, **kwargs):
            raise AssertionError("call_service built a client while one is installed")

        monkeypatch.setattr(mod.httpx, "AsyncClient", _no_new_client)
        for _ in range(2):
            resp = await call_service(
                "http://svc", "GET", "/x", timeout=5.0, auth=InternalTokenAuth(token="tok")
            )
            assert resp.status_code == 200
    assert len(seen) == 2


async def test_without_an_installed_client_each_call_uses_a_client_of_its_own(monkeypatch):
    """Code outside a lifespan (a test calling a service function, a script)
    still works: one client per call, opened and closed around it, as before #1346."""
    import herd_common.internal_client as mod

    assert mod.installed_internal_client() is None
    built: list[httpx.AsyncClient] = []
    orig = mod.httpx.AsyncClient

    def _factory(*args, **kwargs):
        client = orig(*args, **{**kwargs, "transport": _recording([])})
        built.append(client)
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    for _ in range(2):
        await call_service("http://svc", "GET", "/x", timeout=5.0, auth=InternalTokenAuth("t"))
    assert len(built) == 2
    assert all(client.is_closed for client in built)


async def test_the_lifespan_closes_the_client_and_uninstalls_it_on_exit():
    import herd_common.internal_client as mod

    async with mod.internal_client_lifespan(transport=_recording([])) as client:
        assert not client.is_closed
    assert client.is_closed
    assert mod.installed_internal_client() is None


async def test_the_lifespan_closes_the_client_when_startup_fails():
    import herd_common.internal_client as mod

    with pytest.raises(RuntimeError, match="startup failed"):
        async with mod.internal_client_lifespan(transport=_recording([])) as client:
            raise RuntimeError("startup failed")
    assert client.is_closed
    assert mod.installed_internal_client() is None


async def test_a_nested_lifespan_restores_the_outer_client_on_exit():
    import herd_common.internal_client as mod

    async with mod.internal_client_lifespan(transport=_recording([])) as outer:
        async with mod.internal_client_lifespan(transport=_recording([])) as inner:
            assert mod.installed_internal_client() is inner
        assert mod.installed_internal_client() is outer
    assert mod.installed_internal_client() is None


async def test_a_closed_installed_client_is_never_used():
    import herd_common.internal_client as mod

    async with mod.internal_client_lifespan(transport=_recording([])) as client:
        await client.aclose()
        assert mod.installed_internal_client() is None


def test_a_client_installed_on_another_event_loop_is_not_used():
    """A client is bound to the loop it was opened on: code on another loop (a
    thread's, a test runner's) gets None, so call_service opens its own."""
    import asyncio
    import threading

    import herd_common.internal_client as mod

    installed = threading.Event()
    release = threading.Event()
    seen_on_other_loop: list = []

    def _owner() -> None:
        async def _hold() -> None:
            async with mod.internal_client_lifespan(transport=_recording([])) as client:
                seen_on_other_loop.append(mod.installed_internal_client() is client)
                installed.set()
                await asyncio.to_thread(release.wait)

        asyncio.run(_hold())

    thread = threading.Thread(target=_owner)
    thread.start()
    try:
        assert installed.wait(timeout=30)

        async def _here():
            return mod.installed_internal_client()

        assert asyncio.run(_here()) is None
        assert mod.installed_internal_client() is None  # no running loop at all
    finally:
        release.set()
        thread.join(timeout=30)
    assert seen_on_other_loop == [True]


async def test_the_pooled_client_carries_no_auth_cookie_or_base_header():
    """The client's own headers are httpx's defaults, the ones a per-call client
    had; every auth header is set per call."""
    import herd_common.internal_client as mod

    async with mod.internal_client_lifespan(transport=_recording([])) as client:
        async with httpx.AsyncClient() as per_call:
            assert dict(client.headers) == dict(per_call.headers)
        assert client.auth is None
        assert len(client.cookies) == 0
        assert client.follow_redirects is False
        assert client.trust_env is True
        assert str(client.base_url) == ""
        assert client.params == httpx.QueryParams()


async def test_one_calls_credentials_never_reach_another_call():
    import herd_common.internal_client as mod

    seen: list[httpx.Request] = []
    async with mod.internal_client_lifespan(transport=_recording(seen)):
        await call_service(
            "http://svc", "GET", "/a", timeout=5.0, auth=ForwardedAuth(authorization="Bearer A")
        )
        await call_service(
            "http://svc", "GET", "/b", timeout=5.0, auth=InternalTokenAuth(token="tok")
        )
        await call_service(
            "http://svc",
            "GET",
            "/c",
            timeout=5.0,
            auth=InternalTokenAuth(token="tok", on_behalf_of="Bearer C"),
        )
        await call_service(
            "http://svc", "GET", "/d", timeout=5.0, auth=ForwardedAuth(authorization="Bearer D")
        )
    a, b, c, d = seen
    assert a.headers["authorization"] == "Bearer A" and "x-internal-token" not in a.headers
    assert b.headers["x-internal-token"] == "tok" and "authorization" not in b.headers
    assert c.headers["authorization"] == "Bearer C" and c.headers["x-internal-token"] == "tok"
    assert d.headers["authorization"] == "Bearer D" and "x-internal-token" not in d.headers


async def test_a_set_cookie_from_one_answer_is_never_sent_on_a_later_call():
    import herd_common.internal_client as mod

    seen: list[httpx.Request] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers=[
                ("set-cookie", "session=leaked; Path=/"),
                ("set-cookie", "other=leaked; Domain=svc; Path=/; Max-Age=3600"),
            ],
            json={"ok": True},
        )

    async with mod.internal_client_lifespan(transport=_recording(seen, _answer)) as client:
        first = await call_service(
            "http://svc", "GET", "/login", timeout=5.0, auth=ForwardedAuth("Bearer A")
        )
        # The answer still carries its own cookies; the client keeps none.
        assert first.cookies["session"] == "leaked"
        await call_service("http://svc", "GET", "/next", timeout=5.0, auth=InternalTokenAuth("t"))
        await call_service("http://other", "GET", "/x", timeout=5.0, auth=InternalTokenAuth("t"))
        assert len(client.cookies) == 0
    assert all("cookie" not in request.headers for request in seen)


@pytest.mark.parametrize("seconds", [0.25, 5.0, 10.0, 120.0])
async def test_the_timeout_bounds_every_phase_as_a_per_call_clients_did(seconds, monkeypatch):
    """`timeout=X` is X seconds for connect, read, write, and the pool wait, on
    the pooled client exactly as on a per-call client."""
    import herd_common.internal_client as mod

    pooled: list[httpx.Request] = []
    async with mod.internal_client_lifespan(transport=_recording(pooled)):
        await call_service("http://svc", "GET", "/x", timeout=seconds, auth=InternalTokenAuth("t"))

    per_call: list[httpx.Request] = []
    orig = mod.httpx.AsyncClient
    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        lambda *a, **kw: orig(*a, **{**kw, "transport": _recording(per_call)}),
    )
    await call_service("http://svc", "GET", "/x", timeout=seconds, auth=InternalTokenAuth("t"))

    assert pooled[0].extensions["timeout"] == _phases(seconds)
    assert per_call[0].extensions["timeout"] == pooled[0].extensions["timeout"]


async def test_a_pool_timeout_is_an_httpx_timeout_every_call_site_already_handles():
    """A wait for a free connection past the timeout raises httpx.PoolTimeout, which
    is an httpx.TimeoutException, an httpx.RequestError, and an httpx.HTTPError: the
    classes the call sites catch for a timeout."""
    import herd_common.internal_client as mod

    def _exhausted(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("no connection free")

    async with mod.internal_client_lifespan(transport=httpx.MockTransport(_exhausted)):
        with pytest.raises(httpx.TimeoutException) as exc_info:
            await call_service("http://svc", "GET", "/x", timeout=1.0, auth=InternalTokenAuth("t"))
    assert isinstance(exc_info.value, httpx.PoolTimeout)
    assert isinstance(exc_info.value, httpx.RequestError)
    assert isinstance(exc_info.value, httpx.HTTPError)


async def test_the_missing_token_refusal_holds_on_the_pooled_client_and_sends_nothing():
    import herd_common.internal_client as mod

    seen: list[httpx.Request] = []
    async with mod.internal_client_lifespan(transport=_recording(seen)):
        with pytest.raises(RuntimeError, match="no token here"):
            await call_service(
                "http://svc",
                "GET",
                "/x",
                timeout=5.0,
                auth=InternalTokenAuth(token="", missing_token_message="no token here"),
            )
    assert seen == []


async def test_redirects_are_returned_not_followed_on_the_pooled_client():
    import herd_common.internal_client as mod

    seen: list[httpx.Request] = []

    def _redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"location": "http://elsewhere/y"})

    async with mod.internal_client_lifespan(transport=_recording(seen, _redirect)):
        resp = await call_service(
            "http://svc", "POST", "/x", json_body={}, timeout=5.0, auth=InternalTokenAuth("t")
        )
    assert resp.status_code == 307
    assert [str(r.url) for r in seen] == ["http://svc/x"]


def test_the_pool_limits_are_the_documented_numbers():
    import uvicorn
    from herd_common.internal_client import (
        INTERNAL_CLIENT_LIMITS,
        KEEPALIVE_EXPIRY_SECONDS,
        MAX_CONNECTIONS,
        MAX_KEEPALIVE_CONNECTIONS,
        make_internal_client,
    )

    assert (MAX_CONNECTIONS, MAX_KEEPALIVE_CONNECTIONS, KEEPALIVE_EXPIRY_SECONDS) == (100, 20, 4.0)
    assert INTERNAL_CLIENT_LIMITS == httpx.Limits(
        max_connections=100, max_keepalive_connections=20, keepalive_expiry=4.0
    )
    # Below the keep-alive timeout every HERD service's uvicorn runs with (its
    # default; tests/unit/test_uvicorn_keepalive_default.py fails on a compose file,
    # service Dockerfile, Makefile line, or service module that sets it), so this side
    # drops an idle connection before the sibling closes it.
    assert KEEPALIVE_EXPIRY_SECONDS < uvicorn.Config(app=None).timeout_keep_alive
    pool = make_internal_client()._transport._pool
    assert pool._max_connections == MAX_CONNECTIONS
    assert pool._max_keepalive_connections == MAX_KEEPALIVE_CONNECTIONS
    assert pool._keepalive_expiry == KEEPALIVE_EXPIRY_SECONDS
    assert pool._retries == 0


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "ten", ""])
def test_an_upstream_timeout_setting_refuses_a_value_that_is_not_positive_and_finite(
    value, monkeypatch
):
    from herd_common.base_settings import HerdBaseSettings
    from herd_common.internal_client import UpstreamTimeoutSeconds
    from pydantic import ValidationError

    class _Settings(HerdBaseSettings):
        sibling_timeout_seconds: UpstreamTimeoutSeconds = 10.0

    monkeypatch.setenv("SIBLING_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError, match="sibling_timeout_seconds"):
        _Settings()


@pytest.mark.parametrize(("value", "expected"), [(None, 10.0), ("10", 10.0), ("0.5", 0.5)])
def test_an_upstream_timeout_setting_reads_seconds(value, expected, monkeypatch):
    from herd_common.base_settings import HerdBaseSettings
    from herd_common.internal_client import UpstreamTimeoutSeconds

    class _Settings(HerdBaseSettings):
        sibling_timeout_seconds: UpstreamTimeoutSeconds = 10.0

    if value is None:
        monkeypatch.delenv("SIBLING_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SIBLING_TIMEOUT_SECONDS", value)
    assert _Settings().sibling_timeout_seconds == expected
