"""Tests for the device.health_transition path through event_router.

iter 2 fans these events out to admins + active reservation holders,
deduped. The recipient resolver is mocked at the module level so these
tests focus on the renderer + fan-out + dedup logic, not the HTTP plumbing.
Plumbing tests live in test_health_recipients.py.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.services import event_router


def _health_event(*, transition_kind: str = "bad_news") -> dict:
    return {
        "event": "device.health_transition",
        "device_id": str(uuid.uuid4()),
        "device_name": "ex-01",
        "old_status": "HEALTHY" if transition_kind == "bad_news" else "UNREACHABLE",
        "new_status": "UNREACHABLE" if transition_kind == "bad_news" else "HEALTHY",
        "transition_kind": transition_kind,
        "consecutive_failures": 3 if transition_kind == "bad_news" else 0,
        "last_run_id": str(uuid.uuid4()),
        "timestamp": "2026-05-26T12:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_bad_news_event_fans_out_to_all_recipients():
    recipients = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    event = _health_event(transition_kind="bad_news")
    with patch(
        "app.services.event_router.resolve_health_recipients",
        new=AsyncMock(return_value=recipients),
    ):
        messages = await event_router.build_messages(event)
    assert len(messages) == 3
    recipient_ids = {m.user_id for m in messages}
    assert recipient_ids == set(recipients)
    for msg in messages:
        assert msg.event_type == "device.health_transition"
        assert "unhealthy" in msg.title.lower()
        assert "3 consecutive" in msg.body


@pytest.mark.asyncio
async def test_recovery_event_uses_different_renderer():
    recipients = [uuid.uuid4()]
    event = _health_event(transition_kind="recovery")
    with patch(
        "app.services.event_router.resolve_health_recipients",
        new=AsyncMock(return_value=recipients),
    ):
        messages = await event_router.build_messages(event)
    assert len(messages) == 1
    msg = messages[0]
    assert "recovered" in msg.title.lower()
    assert "returned to HEALTHY" in msg.body


@pytest.mark.asyncio
async def test_empty_recipient_list_produces_no_messages():
    """If the resolver can't reach auth and reservations, drop silently."""
    event = _health_event()
    with patch(
        "app.services.event_router.resolve_health_recipients",
        new=AsyncMock(return_value=[]),
    ):
        messages = await event_router.build_messages(event)
    assert messages == []


@pytest.mark.asyncio
async def test_event_missing_device_id_is_skipped():
    event = _health_event()
    del event["device_id"]
    # Resolver should never be called when device_id is missing.
    mock_resolver = AsyncMock(return_value=[uuid.uuid4()])
    with patch("app.services.event_router.resolve_health_recipients", new=mock_resolver):
        messages = await event_router.build_messages(event)
    assert messages == []
    mock_resolver.assert_not_called()


@pytest.mark.asyncio
async def test_event_invalid_device_id_is_skipped():
    event = _health_event()
    event["device_id"] = "not-a-uuid"
    mock_resolver = AsyncMock(return_value=[uuid.uuid4()])
    with patch("app.services.event_router.resolve_health_recipients", new=mock_resolver):
        messages = await event_router.build_messages(event)
    assert messages == []
    mock_resolver.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name_shape", ["absent", "null"])
async def test_event_missing_device_name_falls_back(name_shape):
    """`device_name` is best-effort; falls back to 'device' if missing.

    Exact strings (issue #1135): the template's fixed "Device" prefix would satisfy
    a substring check even with no fallback ("Device None unhealthy").
    """
    event = _health_event()
    if name_shape == "absent":
        del event["device_name"]
    else:
        event["device_name"] = None
    recipients = [uuid.uuid4()]
    with patch(
        "app.services.event_router.resolve_health_recipients",
        new=AsyncMock(return_value=recipients),
    ):
        messages = await event_router.build_messages(event)
    assert len(messages) == 1
    assert messages[0].title == "Device device unhealthy"
    assert messages[0].body == (
        "device is now UNREACHABLE after 3 consecutive failed health checks."
    )


@pytest.mark.asyncio
async def test_event_with_one_message_per_recipient_carries_event_data():
    """The full event payload is attached as `data` so the frontend can show details."""
    recipients = [uuid.uuid4()]
    event = _health_event()
    with patch(
        "app.services.event_router.resolve_health_recipients",
        new=AsyncMock(return_value=recipients),
    ):
        messages = await event_router.build_messages(event)
    assert messages[0].data == event


# --- issue #1822: the title fits notifications.title for every device name ---------

_TITLE_COLUMN = 256  # notifications.title, varchar(256); TITLE_MAX_LENGTH is read from it
# Inventory holds a device name to 255 characters (devices.name); the walk below goes
# well past it, so a longer name from any producer still fits.
_DEVICE_NAME_MAX = 255
_KINDS = [("bad_news", "unhealthy"), ("recovery", "recovered")]


def _title(name: str, kind: str) -> str:
    event = _health_event(transition_kind=kind)
    event["device_name"] = name
    return event_router._render_health_transition(event)[0]


def test_title_width_is_read_from_the_model():
    from app.models.notification import Notification

    assert event_router.TITLE_MAX_LENGTH == Notification.__table__.c.title.type.length
    assert event_router.TITLE_MAX_LENGTH == _TITLE_COLUMN


@pytest.mark.parametrize(("kind", "verb"), _KINDS)
def test_every_device_name_length_gives_a_title_within_the_column(kind, verb):
    for length in range(1, 2 * _DEVICE_NAME_MAX + 1):
        title = _title("n" * length, kind)
        assert len(title) <= _TITLE_COLUMN, (length, len(title))
        assert title.startswith("Device ")
        assert title.endswith(f" {verb}")


@pytest.mark.parametrize(("kind", "verb"), _KINDS)
def test_a_name_that_fits_is_kept_whole_and_one_longer_is_cut_with_the_marker(kind, verb):
    budget = _TITLE_COLUMN - len(f"Device  {verb}")
    assert budget == 239
    fits = "a" * (budget - 1) + "Z"
    assert _title(fits, kind) == f"Device {fits} {verb}"
    assert len(_title(fits, kind)) == _TITLE_COLUMN

    over = "a" * budget + "Z"
    cut = _title(over, kind)
    assert cut == f"Device {'a' * (budget - 3)}... {verb}"
    assert len(cut) == _TITLE_COLUMN

    longest = "b" * _DEVICE_NAME_MAX
    assert _title(longest, kind) == f"Device {'b' * (budget - 3)}... {verb}"


@pytest.mark.parametrize(("kind", "verb"), _KINDS)
def test_a_cut_never_splits_a_character_outside_the_basic_plane(kind, verb):
    # Each U+1F600 is one character to Python and to PostgreSQL's varchar(n), and two
    # UTF-16 code units: a cut by code units would leave half a surrogate pair.
    name = "\U0001f600" * _DEVICE_NAME_MAX
    title = _title(name, kind)
    assert len(title) == _TITLE_COLUMN
    assert title == f"Device {chr(0x1F600) * 236}... {verb}"
    assert title.encode("utf-8").decode("utf-8") == title
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in title)
    whole = "\U0001f600" * 239
    assert _title(whole, kind) == f"Device {whole} {verb}"
