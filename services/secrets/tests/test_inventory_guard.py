"""Transport-level tests for the issue #456 inventory reference guard.

Inventory is stood in for at the transport: each test opens the service's pooled
client (`internal_client_lifespan`, issue #1346) on an `httpx.MockTransport` and
drives the 200 / transport-error / 5xx branches through the real `call_service`.
The router-level 409/503 behavior is pinned in test_api.py.
"""

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from app.config import settings
from app.services.inventory_guard import (
    INVENTORY_TIMEOUT_SECONDS,
    UPSTREAM_ERROR_DETAIL,
    find_hypervisors_referencing_secret,
)
from fastapi import HTTPException
from herd_common.internal_client import internal_client_lifespan

UNREACHABLE_DETAIL = "inventory service unreachable while checking secret references"


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "test-internal-token")
    monkeypatch.setattr(settings, "inventory_service_url", "http://inventory:8000/")


@contextlib.asynccontextmanager
async def _inventory_answers(
    handler: Callable[[httpx.Request], httpx.Response],
) -> AsyncIterator[list[httpx.Request]]:
    """Inventory answering through the pooled client; yields every request."""
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    async with internal_client_lifespan(transport=httpx.MockTransport(_record)):
        yield seen


def _answer(response: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: response


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def _handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return _handler


async def test_returns_reference_list_on_200():
    refs = [{"id": str(uuid.uuid4()), "name": "Proxmox A"}]
    secret_id = uuid.uuid4()
    async with _inventory_answers(_answer(httpx.Response(200, json=refs))) as seen:
        result = await find_hypervisors_referencing_secret(secret_id)
    assert result == refs
    # The lookup goes to inventory's internal route with the internal token, the
    # base URL's trailing slash dropped, within 5 seconds a phase.
    [request] = seen
    assert request.method == "GET"
    assert str(request.url) == (f"http://inventory:8000/hypervisors/by-secret/{secret_id}/internal")
    assert request.headers["x-internal-token"] == "test-internal-token"
    assert "authorization" not in request.headers
    assert INVENTORY_TIMEOUT_SECONDS == 5.0
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 5.0)


async def test_empty_reference_list_passes_through():
    async with _inventory_answers(_answer(httpx.Response(200, json=[]))):
        assert await find_hypervisors_referencing_secret(uuid.uuid4()) == []


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("boom"),
        httpx.ReadTimeout("slow"),
        httpx.PoolTimeout("no pooled connection free"),
    ],
    ids=["connect-error", "read-timeout", "pool-timeout"],
)
async def test_transport_error_fails_closed_503(exc):
    """A transport failure, a wait for a pooled connection past the timeout
    (issue #1346) included, is the fail-closed 503."""
    async with _inventory_answers(_raise(exc)):
        with pytest.raises(HTTPException) as exc_info:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == UNREACHABLE_DETAIL


async def test_upstream_error_fails_closed_503():
    async with _inventory_answers(_answer(httpx.Response(500))):
        with pytest.raises(HTTPException) as exc_info:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == UPSTREAM_ERROR_DETAIL


async def test_unset_internal_token_fails_closed_503_without_calling(monkeypatch):
    """Issue #1346: with INTERNAL_API_TOKEN unset the guard answers the 503 that
    inventory's refusal of an empty token (403) produced, without the call."""
    monkeypatch.setattr(settings, "internal_api_token", "")
    async with _inventory_answers(_answer(httpx.Response(200, json=[]))) as seen:
        with pytest.raises(HTTPException) as exc_info:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert seen == []
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == UPSTREAM_ERROR_DETAIL


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"<html>proxy error</html>"),
        httpx.Response(200, json={"error": "gateway"}),
        httpx.Response(200, json=["hv-1", "hv-2"]),
        httpx.Response(200, json=None),
        httpx.Response(200, json=[{"id": "a", "name": "ok"}, 5]),
    ],
    ids=["non-json", "json-object", "list-of-strings", "json-null", "mixed-list"],
)
async def test_malformed_200_fails_closed_503(response):
    """Issue #1084: a 200 the guard cannot read is the same fail-closed 503 as
    a 5xx, never an unhandled 500 (JSONDecodeError or AttributeError)."""
    async with _inventory_answers(_answer(response)):
        with pytest.raises(HTTPException) as exc_info:
            await find_hypervisors_referencing_secret(uuid.uuid4())
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == UPSTREAM_ERROR_DETAIL
