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
from app.services.auth_client import (
    GroupsUnavailable,
    fetch_user_groups,
    fetch_user_groups_internal,
)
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


# Each read, and the one status by which auth says the account itself is refused: the
# caller's own token on the first route, the asked-about account on the second.
_READS = [(fetch_user_groups, 401), (fetch_user_groups_internal, 404)]


@pytest.mark.parametrize("fetch,refused", _READS)
async def test_an_account_auth_refuses_has_no_groups(fetch, refused):
    async with _auth_answers(_answer(refused, {"detail": "refused"})):
        assert await fetch(_auth_url, _user_id, _token) == []


@pytest.mark.parametrize(
    "fetch,status",
    [
        (fetch, status)
        for fetch, refused in _READS
        for status in (204, 302, 401, 403, 404, 429, 500, 502, 503)
        if status != refused
    ],
)
async def test_any_other_status_is_not_an_answer(fetch, status):
    """Issue #2254: auth did not say which groups the user is in, so the read raises
    instead of answering that there are none."""
    async with _auth_answers(_answer(status, [{"id": str(_group_id_1)}])):
        with pytest.raises(GroupsUnavailable) as failed:
            await fetch(_auth_url, _user_id, _token)
    assert failed.value.reason == f"status {status}"


@pytest.mark.parametrize("fetch,_refused", _READS)
@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("Connection refused"),
        httpx.ReadTimeout("Request timed out"),
        # Issue #1346: no pooled connection came free within the timeout.
        httpx.PoolTimeout("no connection free"),
    ],
    ids=lambda exc: type(exc).__name__,
)
async def test_a_transport_failure_is_not_an_answer(fetch, _refused, exc):
    async with _auth_answers(_raise(exc)):
        with pytest.raises(GroupsUnavailable) as failed:
            await fetch(_auth_url, _user_id, _token)
    assert failed.value.reason == type(exc).__name__


@pytest.mark.parametrize("fetch,_refused", _READS)
@pytest.mark.parametrize(
    "content,reason",
    [
        (b"<p>marker-2254</p>", "not_json"),
        (b"[" * 100_000 + b"]" * 100_000, "too_deep"),
        (b'{"id": "marker-2254"}', "wrong_type"),
        (b"null", "wrong_type"),
        (b'["marker-2254"]', "wrong_field"),
        (b'[{"name": "marker-2254"}]', "wrong_field"),
        (b'[{"id": "marker-2254"}]', "wrong_field"),
        (b'[{"id": 5}]', "wrong_field"),
        (b'[{"id": null}]', "wrong_field"),
    ],
    ids=["html", "too deep", "object", "null", "not objects", "no id", "not a uuid", "int", "none"],
)
async def test_a_body_that_cannot_be_read_is_not_an_answer(
    fetch, _refused, content, reason, caplog
):
    async with _auth_answers(lambda _request: httpx.Response(200, content=content)):
        with pytest.raises(GroupsUnavailable) as failed:
            await fetch(_auth_url, _user_id, _token)
    assert failed.value.reason == reason
    assert "marker-2254" not in caplog.text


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


async def test_fetch_user_groups_internal_without_a_token_asks_nobody():
    """A missing internal token skips the HTTP call, so the groups are not known."""
    async with _auth_answers(_answer(200, [{"id": str(_group_id_1), "name": "G"}])) as seen:
        with pytest.raises(GroupsUnavailable):
            await fetch_user_groups_internal(_auth_url, _user_id, "")

    assert seen == []
