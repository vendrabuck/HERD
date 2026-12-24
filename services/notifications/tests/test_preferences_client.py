import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.services.preferences_client import (
    PreferencesClient,
    get_preferences_client,
    set_preferences_client,
)


def _make_upstream(stored_prefs: dict | None):
    return {
        "user_id": str(uuid.uuid4()),
        "saved_filters": {},
        "page_sizes": {},
        "extras": ({"notifications": stored_prefs} if stored_prefs is not None else {}),
        "updated_at": "2026-04-20T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_get_returns_defaults_when_no_stored_prefs():
    client = PreferencesClient(ttl_seconds=60)
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(None)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(return_value=resp)
        prefs = await client.get(uuid.uuid4())

    assert prefs.channel_enabled("in_app") is True
    assert prefs.event_enabled("reservation.created") is True


@pytest.mark.asyncio
async def test_get_returns_stored_prefs():
    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=60)
    stored = {"channels": {"in_app": False}, "events": {"reservation.completed": False}}
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(stored)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(return_value=resp)
        prefs = await client.get(user_id)

    assert prefs.channel_enabled("in_app") is False
    assert prefs.event_enabled("reservation.completed") is False
    assert prefs.event_enabled("reservation.created") is True


@pytest.mark.asyncio
async def test_cache_hit_avoids_second_http_call():
    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=60)
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(None)
    get_mock = AsyncMock(return_value=resp)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = get_mock
        await client.get(user_id)
        await client.get(user_id)

    assert get_mock.await_count == 1


@pytest.mark.asyncio
async def test_invalidate_forces_refetch():
    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=60)
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(None)
    get_mock = AsyncMock(return_value=resp)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = get_mock
        await client.get(user_id)
        client.invalidate(user_id)
        await client.get(user_id)

    assert get_mock.await_count == 2


@pytest.mark.asyncio
async def test_fetch_falls_back_on_http_error():
    client = PreferencesClient(ttl_seconds=60)
    import httpx

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(side_effect=httpx.ConnectError("boom"))
        prefs = await client.get(uuid.uuid4())

    assert prefs.channel_enabled("in_app") is True
    assert prefs.event_enabled("reservation.created") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["transport", "non_200"])
async def test_failed_fetch_is_not_cached_so_an_opt_out_applies_next_call(failure):
    """Issue #1075: the defaults cover only the call that hit the failure.
    The next call asks user-profile again and honors the stored opt-out."""
    import httpx

    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=60)
    stored = {"events": {"reservation.created": False}}
    ok = AsyncMock()
    ok.status_code = 200
    ok.json = lambda **_hooks: _make_upstream(stored)
    if failure == "transport":
        first = httpx.ConnectError("boom")
    else:
        first = AsyncMock()
        first.status_code = 503
        first.json = lambda **_hooks: {}

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(side_effect=[first, ok, AssertionError("cached")])
        during = await client.get(user_id)
        after = await client.get(user_id)
        again = await client.get(user_id)

    assert during.event_enabled("reservation.created") is True
    assert after.event_enabled("reservation.created") is False
    assert again.event_enabled("reservation.created") is False
    assert inst.request.await_count == 2


@pytest.mark.asyncio
async def test_fetch_falls_back_on_non_200():
    client = PreferencesClient(ttl_seconds=60)
    resp = AsyncMock()
    resp.status_code = 503
    resp.json = lambda **_hooks: {}

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(return_value=resp)
        prefs = await client.get(uuid.uuid4())

    # Non-200 falls back to defaults (all channels/events enabled).
    assert prefs.channel_enabled("in_app") is True
    assert prefs.event_enabled("reservation.created") is True


@pytest.mark.asyncio
async def test_cache_expires_after_ttl_forces_refetch():
    """A zero TTL means every entry is already expired, forcing a re-fetch."""
    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=0)
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(None)
    get_mock = AsyncMock(return_value=resp)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = get_mock
        await client.get(user_id)
        await client.get(user_id)

    assert get_mock.await_count == 2


def test_get_preferences_client_is_lazy_singleton():
    set_preferences_client(None)
    try:
        first = get_preferences_client()
        second = get_preferences_client()
        assert isinstance(first, PreferencesClient)
        assert first is second
    finally:
        set_preferences_client(None)


@pytest.mark.asyncio
async def test_concurrent_callers_fetch_once():
    """Two cache-missing callers serialize on the lock; the second takes the
    in-lock cache-hit branch instead of fetching again."""
    user_id = uuid.uuid4()
    client = PreferencesClient(ttl_seconds=60)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def slow_get(*args, **kwargs):
        calls["n"] += 1
        started.set()
        await release.wait()
        resp = AsyncMock()
        resp.status_code = 200
        resp.json = lambda **_hooks: _make_upstream(None)
        return resp

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(side_effect=slow_get)
        first = asyncio.create_task(client.get(user_id))
        await started.wait()
        second = asyncio.create_task(client.get(user_id))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_preferences_predating_reservation_failed_read_it_as_on():
    """Issue #1077: the consumer's read path fills the new key in as on.

    The stored blob names every pre-#1077 event (some off) and not
    reservation.failed; the consumer must still deliver a failure notice.
    """
    stored = {
        "channels": {"in_app": True, "email": False, "chat": False, "webhook": False},
        "events": {
            "reservation.created": True,
            "reservation.updated": False,
            "reservation.cancelled": True,
            "reservation.completed": False,
            "device.health_transition": False,
            "reservation.expiring_soon": True,
        },
    }
    client = PreferencesClient(ttl_seconds=60)
    resp = AsyncMock()
    resp.status_code = 200
    resp.json = lambda **_hooks: _make_upstream(stored)

    with patch("herd_common.internal_client.httpx.AsyncClient") as MockClient:
        inst = MockClient.return_value.__aenter__.return_value
        inst.request = AsyncMock(return_value=resp)
        prefs = await client.get(uuid.uuid4())

    assert prefs.event_enabled("reservation.failed") is True
    assert prefs.event_enabled("reservation.updated") is False
