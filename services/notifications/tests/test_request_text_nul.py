"""Every request string the notifications service takes is classified, and each one
bound for a text or jsonb column refuses a NUL character (issue #1764, INTEG-PREFS-10).

The preference update writes the event names it is sent, as keys, into user-profile's
`extras`, a jsonb column that refuses a NUL (SQLSTATE 22P05). Before issue #1764 that
write failed in user-profile with a 500, which this route reports as the 503
`user-profile error: 500`; user-profile now refuses it with a 422, which this route
would report the same way, so the refusal is here, before any call.
`CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid

import jwt
import pytest
from app.main import app
from app.routers import notifications as notifications_router
from herd_common.column_text import (
    JSONB_COLUMN,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    classification_problems,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient

SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"

CLASSIFICATION = {
    "NotificationPreferencesUpdate.events{key}": (
        JSONB_COLUMN,
        "written as keys into user-profile's user_preferences.extras",
    ),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


@pytest.mark.parametrize("key", ["\x00", "reservation.created\x00", "\x00reservation.created"])
async def test_an_event_name_holding_a_nul_is_a_422_before_any_call(monkeypatch, key):
    calls = []

    async def _no_call(*args, **kwargs):
        calls.append(args)
        raise AssertionError("a refused update calls no service")

    monkeypatch.setattr(notifications_router, "call_service", _no_call)
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": "user"}, SECRET_KEY, algorithm="HS256")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            "/notifications/preferences",
            json={"events": {key: False}},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 422, resp.text
    assert [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["body", "events", key, "[key]"], NUL_TEXT_MESSAGE)
    ]
    assert calls == []
