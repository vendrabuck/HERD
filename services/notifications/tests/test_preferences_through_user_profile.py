"""Saves of the notification settings through the real routes of both services: this one's
`PUT /notifications/preferences` and user-profile's `PATCH /preferences`, which stores
them (issue #2385, INTEG-PREFS-4, INTEG-PREFS-5, OPS-PREF-17).

user-profile runs as it is, in a process of its own (both packages are named `app`), on a
file-backed SQLite database and a loopback port it picks, so a request one service sends
and the other does not take fails here. That two saves sent at the same moment both land
is user-profile's `test_preferences_concurrent_live_pg.py`: SQLite has no row lock.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import jwt
import pytest
from app.config import settings
from app.main import app
from app.schemas.preferences import DEFAULT_EVENT_TYPES
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient

USER_PROFILE_DIR = Path(__file__).resolve().parents[2] / "user-profile"
PATH = "/notifications/preferences"

_SERVE = """
import socket

import app.main
import uvicorn

listener = socket.create_server(("127.0.0.1", 0))
print(f"PORT {listener.getsockname()[1]}", flush=True)
config = uvicorn.Config(app.main.app, log_level="warning", ws="none")
uvicorn.Server(config).run(sockets=[listener])
"""


@pytest.fixture(scope="module")
def user_profile(tmp_path_factory):
    """The base URL of a running user-profile. A request sent before it serves waits in
    the listener's backlog."""
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path_factory.mktemp('profile')}/db.sqlite",
        "DB_SCHEMA": "",
        "HERD_CONFIG_FILE": os.devnull + ".none",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _SERVE], cwd=USER_PROFILE_DIR, env=env, stdout=subprocess.PIPE
    )
    try:
        for line in process.stdout:
            if line.startswith(b"PORT "):
                break
        else:
            pytest.fail(f"user-profile ended with status {process.wait()} before it served")
        yield f"http://127.0.0.1:{int(line.split()[1])}"
    finally:
        process.kill()
        process.communicate()


@pytest.fixture
async def client(user_profile, monkeypatch):
    """This service's client for a new user; `client.stored()` is what user-profile holds
    under `extras`, and `client.store(extras)` puts it there."""
    monkeypatch.setattr(settings, "user_profile_service_url", user_profile)
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "user"}, settings.secret_key, settings.algorithm
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        internal_client_lifespan(),
        AsyncClient(base_url=user_profile, headers=headers) as profile,
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as ac,
    ):

        async def stored() -> dict:
            return (await profile.get("/preferences")).json()["extras"]

        async def store(extras: dict) -> None:
            resp = await profile.put("/preferences", json={"extras": extras})
            assert resp.status_code == 200, resp.text

        ac.stored, ac.store = stored, store
        yield ac


async def _save(client, body: dict) -> dict:
    resp = await client.put(PATH, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


ALL_CHANNELS = {"in_app": False, "email": True, "chat": True, "webhook": False}
ALL_EVENTS = {name: n % 2 == 0 for n, name in enumerate(DEFAULT_EVENT_TYPES)}
DEFAULTS = {
    "channels": {"in_app": True, "email": False, "chat": False, "webhook": False},
    "events": dict.fromkeys(DEFAULT_EVENT_TYPES, True),
}
FILLED = {"channels": ALL_CHANNELS, "events": ALL_EVENTS}


@pytest.mark.parametrize("start", [None, FILLED], ids=["nothing-stored", "all-stored"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("channels", "email"), ("events", "reservation.created")),
        (("events", "reservation.completed"), ("channels", "in_app")),
        (("channels", "email"), ("channels", "webhook")),
        (("events", "reservation.completed"), ("events", "reservation.created")),
    ],
    ids=["channel-event", "event-channel", "channel-channel", "event-event"],
)
async def test_two_saves_from_one_old_copy_are_both_stored(client, start, first, second):
    if start:
        await client.store({"notifications": start})
    read = (await client.get(PATH)).json()
    wanted = {group: dict(read[group]) for group in ("channels", "events")}
    for group, name in (first, second):
        change = {name: not read[group][name]}
        wanted[group] |= change
        assert await _save(client, {group: change}) == wanted
    assert (await client.stored())["notifications"] == wanted
    assert (await client.get(PATH)).json() == wanted


@pytest.mark.parametrize("start", [None, FILLED], ids=["nothing-stored", "all-stored"])
async def test_a_caller_that_sends_every_switch_stores_exactly_what_it_sent(client, start):
    """As before the merge moved: the answer and the stored row are the body."""
    if start:
        await client.store({"notifications": start, "other": {"kept": 1}})
    body = {
        "channels": {name: not value for name, value in ALL_CHANNELS.items()},
        "events": {name: not value for name, value in ALL_EVENTS.items()},
    }
    assert await _save(client, body) == body
    stored = await client.stored()
    assert stored.pop("notifications") == body
    assert stored == ({"other": {"kept": 1}} if start else {})


@pytest.mark.parametrize(
    "body",
    [{"channels": ALL_CHANNELS}, {"channels": ALL_CHANNELS, "events": None}],
    ids=["left-out", "null"],
)
async def test_a_caller_that_sends_every_channel_and_no_event(client, body):
    wanted = {**DEFAULTS, "channels": ALL_CHANNELS}
    assert await _save(client, body) == wanted
    assert await client.stored() == {"notifications": wanted}


@pytest.mark.parametrize("body", [{}, {"channels": {}, "events": {}}, {"channels": None}])
async def test_a_save_that_names_no_switch_changes_no_choice(client, body):
    await client.store({"notifications": {"channels": {"email": True}, "events": {}}})
    wanted = {**DEFAULTS, "channels": {**DEFAULTS["channels"], "email": True}}
    assert await _save(client, body) == wanted
    assert (await client.get(PATH)).json() == wanted


async def test_a_name_that_is_no_channel_is_ignored_and_one_that_is_no_event_is_stored(client):
    answer = await _save(client, {"channels": {"pager": True}, "events": {"no.such_event": False}})
    wanted = {**DEFAULTS, "events": {**DEFAULTS["events"], "no.such_event": False}}
    assert answer == wanted
    assert await client.stored() == {"notifications": wanted}


async def test_put_preferences_predating_failed_writes_it_on(client):
    """Issue #1077: a save over preferences that predate reservation.failed stores it on."""
    older = {name: value for name, value in ALL_EVENTS.items() if name != "reservation.failed"}
    await client.store({"notifications": {"channels": ALL_CHANNELS, "events": older}})
    wanted = {
        "channels": ALL_CHANNELS,
        "events": {**older, "reservation.failed": True, "reservation.updated": True},
    }
    assert await _save(client, {"events": {"reservation.updated": True}}) == wanted
    assert await client.stored() == {"notifications": wanted}


@pytest.mark.parametrize(
    "broken",
    [
        "text",
        {"channels": "text", "events": {}},
        {"channels": {"email": "text"}, "events": {}},
        {"channels": {}, "events": {"reservation.failed": None}},
    ],
    ids=["no-object", "no-group", "no-choice-in-channels", "no-choice-in-events"],
)
async def test_a_save_over_stored_settings_no_read_answers_takes_effect(client, broken):
    """Such a value reads as the defaults (INTEG-PREFS-2), and would go on doing so."""
    await client.store({"notifications": broken})
    assert (await client.get(PATH)).json() == DEFAULTS
    wanted = {**DEFAULTS, "channels": {**DEFAULTS["channels"], "chat": True}}
    assert await _save(client, {"channels": {"chat": True}}) == wanted
    assert (await client.get(PATH)).json() == wanted


async def test_a_save_that_grows_the_row_past_its_cap_is_refused_and_changes_nothing(client):
    await client.store({"notifications": FILLED, "other": "x" * 60_000})
    resp = await client.put(PATH, json={"events": {"e" * 6_000: False}})
    assert (resp.status_code, resp.json()) == (503, {"detail": "user-profile error: 422"})
    assert (await client.get(PATH)).json() == FILLED
