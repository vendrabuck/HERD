"""Integration: two sessions of one account save filters of one list, and each keeps
what the other changed (issue #2271, OPS-PREF-3, OPS-PREF-14).

Through the gateway, against the running user-profile service and its Postgres. Each
request sends what a browser tab sends: the page's whole filter object as that tab holds
it, and in `saved_filter_fields` the fields the person changed. The preference belongs to
the shared integration user, so every test writes under a page key of its own and puts
back what the row held.
"""

import asyncio
import uuid

import pytest

pytestmark = pytest.mark.asyncio

PATH = "/user-profile/preferences"


@pytest.fixture
async def page_key(user_client):
    """A page key no page uses; the user's preferences are put back afterwards."""
    before = (await user_client.get(PATH)).json()
    yield f"it-2271-{uuid.uuid4().hex[:8]}"
    # A PATCH removes no page, so only a PUT takes this test's key out again.
    body = {name: before[name] for name in ("saved_filters", "page_sizes", "extras")}
    resp = await user_client.put(PATH, json=body)
    assert resp.status_code == 200, resp.text


async def _save(client, page: str, shown: dict, *changed: str) -> None:
    body = {"saved_filters": {page: shown}, "saved_filter_fields": {page: list(changed)}}
    resp = await client.patch(PATH, json=body)
    assert resp.status_code == 200, resp.text


async def _stored(client, page: str) -> dict:
    return (await client.get(PATH)).json()["saved_filters"][page]


async def test_a_session_that_read_earlier_keeps_what_the_other_saved(user_client, page_key):
    # Not named: the stored object is replaced whole, as an older browser tab saves.
    seeded = await user_client.patch(PATH, json={"saved_filters": {page_key: {"search": "r"}}})
    assert seeded.status_code == 200, seeded.text

    await _save(user_client, page_key, {"search": "r", "status": "OFFLINE"}, "status")
    # The second session still shows no status.
    await _save(user_client, page_key, {"search": "r", "topology_type": "CLOUD"}, "topology_type")
    both = {"search": "r", "status": "OFFLINE", "topology_type": "CLOUD"}
    assert await _stored(user_client, page_key) == both

    # The first session clears its own filter; the second one's stays.
    await _save(user_client, page_key, {"search": "r"}, "status")
    assert await _stored(user_client, page_key) == {"search": "r", "topology_type": "CLOUD"}


async def test_saves_sent_at_the_same_moment_all_land(user_client, page_key):
    fields = [f"field-{n}" for n in range(8)]
    # Without the row lock every round of such saves lost one (60 of 60 on a stack).
    for value in ("first", "second", "third"):
        await asyncio.gather(
            *(_save(user_client, page_key, {field: value}, field) for field in fields)
        )
        assert await _stored(user_client, page_key) == dict.fromkeys(fields, value)
