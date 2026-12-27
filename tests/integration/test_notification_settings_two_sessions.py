"""Integration: two sessions of one account save notification settings, and each keeps
what the other changed (issue #2385, INTEG-PREFS-4, INTEG-PREFS-5, OPS-PREF-17).

Through the gateway, against the running notifications and user-profile services and
their Postgres. Each request names only the switches one session changed, as the Settings
page sends them. The settings belong to the shared integration user, so a fixture puts
back what user-profile held.
"""

import asyncio

import pytest

pytestmark = pytest.mark.asyncio

PATH = "/notifications/notifications/preferences"
PROFILE_PATH = "/user-profile/preferences"

# One switch of each kind the page has, and more than two of each group.
SWITCHES = [
    ("channels", "in_app"),
    ("channels", "email"),
    ("channels", "chat"),
    ("channels", "webhook"),
    ("events", "reservation.created"),
    ("events", "reservation.completed"),
    ("events", "reservation.failed"),
    ("events", "device.health_transition"),
]


@pytest.fixture
async def all_on(user_client):
    """Every switch of SWITCHES stored on; what the user had is put back afterwards."""
    before = (await user_client.get(PROFILE_PATH)).json()
    body = {"channels": {}, "events": {}}
    for group, name in SWITCHES:
        body[group][name] = True
    resp = await user_client.put(PATH, json=body)
    try:
        assert resp.status_code == 200, resp.text
        yield
    finally:
        # A PATCH removes no key, so only a PUT of the whole row puts it back.
        body = {name: before[name] for name in ("saved_filters", "page_sizes", "extras")}
        restored = await user_client.put(PROFILE_PATH, json=body)
        assert restored.status_code == 200, restored.text


async def _save(client, group: str, name: str, value: bool) -> dict:
    resp = await client.put(PATH, json={group: {name: value}})
    assert resp.status_code == 200, resp.text
    assert resp.json()[group][name] is value
    return resp.json()


async def _stored(client) -> list[bool]:
    stored = (await client.get(PATH)).json()
    return [stored[group][name] for group, name in SWITCHES]


async def test_each_of_two_saves_keeps_what_the_other_stored(user_client, all_on):
    await _save(user_client, "channels", "in_app", False)
    await _save(user_client, "events", "reservation.completed", False)
    await _save(user_client, "channels", "webhook", False)
    answered = await _save(user_client, "events", "reservation.created", False)
    off = {("channels", "in_app"), ("channels", "webhook")} | {
        ("events", "reservation.completed"),
        ("events", "reservation.created"),
    }
    expected = [switch not in off for switch in SWITCHES]
    assert await _stored(user_client) == expected
    # The last answer already shows what the earlier saves stored.
    assert [answered[group][name] for group, name in SWITCHES] == expected


async def test_saves_sent_at_the_same_moment_all_land(user_client, all_on):
    for value in (False, True) * 5:
        await asyncio.gather(*(_save(user_client, group, name, value) for group, name in SWITCHES))
        assert await _stored(user_client) == [value] * len(SWITCHES)
