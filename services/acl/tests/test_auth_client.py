"""Tests for the auth_client module that fetches user groups from the auth service.

The auth service is stood in for at the transport: each test opens the service's
pooled client (`internal_client_lifespan`, issue #1346) on an `httpx.MockTransport`,
so the real `call_service` builds every request and the test reads what would go on
the wire (method, URL, headers, and the per-phase timeouts).
"""

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from app.config import settings
from app.services.auth_client import fetch_user_groups, fetch_user_groups_internal
from herd_common.internal_client import internal_client_lifespan

_user_id = uuid.uuid4()
_group_id_1 = uuid.uuid4()
_group_id_2 = uuid.uuid4()
_auth_url = "http://auth:8000"
_token = "test-bearer-token"


@contextlib.asynccontextmanager
async def _auth_answers(
    handler: Callable[[httpx.Request], httpx.Response],
) -> AsyncIterator[list[httpx.Request]]:
    """The auth service answering through the pooled client; yields every request."""
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    async with internal_client_lifespan(transport=httpx.MockTransport(_record)):
        yield seen


def _answer(status: int, body: object = None) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(status, json=body)


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def _handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return _handler


def _phases(seconds: float) -> dict[str, float]:
    return {"connect": seconds, "read": seconds, "write": seconds, "pool": seconds}


async def test_fetch_user_groups_success():
    """Successful response returns list of group UUIDs."""
    body = [
        {"id": str(_group_id_1), "name": "Group 1"},
        {"id": str(_group_id_2), "name": "Group 2"},
    ]
    async with _auth_answers(_answer(200, body)) as seen:
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == [_group_id_1, _group_id_2]
    [request] = seen
    assert request.method == "GET"
    assert str(request.url) == f"{_auth_url}/groups/user/{_user_id}"
    assert request.headers["authorization"] == f"Bearer {_token}"
    assert "x-internal-token" not in request.headers
    assert request.extensions["timeout"] == _phases(10.0)


@pytest.mark.parametrize("fetch", [fetch_user_groups, fetch_user_groups_internal])
async def test_every_auth_call_takes_its_timeout_from_auth_timeout_seconds(fetch, monkeypatch):
    """Issue #1346: AUTH_TIMEOUT_SECONDS (default 10, the literal both calls had)
    bounds every phase of both calls."""
    assert type(settings).model_fields["auth_timeout_seconds"].default == 10.0
    monkeypatch.setattr(settings, "auth_timeout_seconds", 2.5)
    async with _auth_answers(_answer(200, [])) as seen:
        await fetch(_auth_url, _user_id, _token)

    [request] = seen
    assert request.extensions["timeout"] == _phases(2.5)


async def test_fetch_user_groups_non_200_returns_empty():
    """Non-200 response (e.g. 404) returns empty list."""
    async with _auth_answers(_answer(404, {"detail": "Not Found"})):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_500_returns_empty():
    """Server error (500) returns empty list."""
    async with _auth_answers(_answer(500, {"detail": "boom"})):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_connection_error_returns_empty():
    """Connection error returns empty list."""
    async with _auth_answers(_raise(httpx.ConnectError("Connection refused"))):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_timeout_returns_empty():
    """Timeout returns empty list."""
    async with _auth_answers(_raise(httpx.ReadTimeout("Request timed out"))):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == []


@pytest.mark.parametrize("fetch", [fetch_user_groups, fetch_user_groups_internal])
async def test_no_free_pooled_connection_is_handled_as_a_timeout(fetch):
    """Issue #1346: a call that waited past its timeout for a pooled connection
    (httpx.PoolTimeout) takes the same closed-by-default branch as any timeout."""
    async with _auth_answers(_raise(httpx.PoolTimeout("no connection free"))):
        result = await fetch(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_empty_groups():
    """200 with empty list returns empty list."""
    async with _auth_answers(_answer(200, [])):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_single_group():
    """200 with one group returns list with one UUID."""
    async with _auth_answers(_answer(200, [{"id": str(_group_id_1), "name": "Only Group"}])):
        result = await fetch_user_groups(_auth_url, _user_id, _token)

    assert result == [_group_id_1]


# --- fetch_user_groups_internal (issue #704) --------------------------------


async def test_fetch_user_groups_internal_success():
    """Successful response returns list of group UUIDs, calling the
    internal-token route with X-Internal-Token, not Authorization."""
    async with _auth_answers(_answer(200, [{"id": str(_group_id_1), "name": "Group 1"}])) as seen:
        result = await fetch_user_groups_internal(_auth_url, _user_id, _token)

    assert result == [_group_id_1]
    [request] = seen
    assert request.method == "GET"
    assert str(request.url) == f"{_auth_url}/internal/users/{_user_id}/groups"
    assert request.headers["x-internal-token"] == _token
    assert "authorization" not in request.headers
    assert request.extensions["timeout"] == _phases(10.0)


async def test_fetch_user_groups_internal_404_returns_empty():
    """A deactivated or unknown user (404 from auth) returns an empty list."""
    async with _auth_answers(_answer(404, {"detail": "User not found"})):
        result = await fetch_user_groups_internal(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_internal_connection_error_returns_empty():
    async with _auth_answers(_raise(httpx.ConnectError("connection refused"))):
        result = await fetch_user_groups_internal(_auth_url, _user_id, _token)

    assert result == []


async def test_fetch_user_groups_internal_no_token_returns_empty_without_calling():
    """A missing internal token skips the HTTP call entirely (closed-by-default)."""
    async with _auth_answers(_answer(200, [{"id": str(_group_id_1), "name": "G"}])) as seen:
        result = await fetch_user_groups_internal(_auth_url, _user_id, "")

    assert result == []
    assert seen == []
