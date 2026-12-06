"""Every numeric setting of the reservations service refuses at startup a value it
cannot honor (issue #1736, RES-CONFIG-1).

A negative `RESERVATION_MAX_DURATION_SECONDS` used to load and then refuse every
create and every PATCH that set an `end_time`; a negative start grace refused every
start earlier than now plus its absolute value. The same block held settings that a
value below their range turned into a loop without pause (an interval of 0 or less),
a sweep that never classifies (a batch or attempt cap below 1, a classify timeout of 0
or less), or a protective cap that silently switched off (a negative span, lead, or
provisioning timeout). Each is now bounded in `Settings`, so `settings = Settings()`
in `app/config.py` raises and the service does not start.

`_BOUNDS` is the class: one row per numeric setting declared on `Settings` itself, with
the values it refuses and the values at and just above its lower bound that it takes.
`_LEFT_UNBOUNDED` names the settings this change leaves as they were, with the reason;
`test_every_numeric_setting_is_classified` fails on a numeric setting in neither, so a
new one cannot arrive without a decision. The settings `HerdBaseSettings` declares
(`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `MAX_REQUEST_BODY_BYTES`) are bounded there and
pinned by herd_common's tests.

The startup half runs `import app.main` in a subprocess, as the container's uvicorn
does, with every bounded setting set to a refused value: the process exits non-zero,
its output names every setting, and neither the refused value nor any other variable
of its environment appears in it (`HerdBaseSettings` sets `hide_input_in_errors`).

The functional half goes through `POST /` on the service's real app over the shared
in-memory harness, with a setting's value loaded by `Settings()` from the
environment and swapped into the module `settings` the routes read.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.config import Settings, settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.routers.reservations import bearer_scheme
from herd_common.base_settings import HerdBaseSettings
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from tests._harness import override_bearer, override_get_db

SERVICE_DIR = Path(__file__).resolve().parents[1]

# Non-integer and non-number text is refused by the field's type alone; the rows list
# the values each bound adds.
_NON_NEGATIVE = (["-1", "-86400"], [("0", 0), ("1", 1)])
_POSITIVE = (["0", "-1"], [("1", 1), ("2", 2)])

# setting: (refused env values, [(accepted env value, loaded value), ...], default)
_BOUNDS: dict[str, tuple[list[str], list[tuple[str, object]], object]] = {
    "expiration_interval_seconds": (*_POSITIVE, 60),
    "expiry_reminder_lead_seconds": (*_NON_NEGATIVE, 3600),
    "provision_timeout_seconds": (*_NON_NEGATIVE, 900),
    "reservation_start_grace_seconds": (*_NON_NEGATIVE, 300),
    "reservation_max_duration_seconds": (*_NON_NEGATIVE, 30 * 24 * 3600),
    "reservation_max_start_ahead_seconds": (*_NON_NEGATIVE, 365 * 24 * 3600),
    "calendar_max_span_days": (*_NON_NEGATIVE, 366),
    "utilization_max_span_days": (*_NON_NEGATIVE, 366),
    "purpose_classify_interval_seconds": (*_POSITIVE, 60),
    "purpose_classify_batch_size": (*_POSITIVE, 20),
    "purpose_classify_max_attempts": (*_POSITIVE, 3),
    "purpose_classify_timeout_seconds": (
        ["0", "-1", "-0.5", "nan", "inf", "-inf"],
        [("0.001", 0.001), ("0.5", 0.5), ("30", 30.0)],
        30.0,
    ),
}

# Read by execution too, from the same variable (docs/ENV_VARS.md): a bound here alone
# would make one .env value stop reservations and not execution.
_LEFT_UNBOUNDED = {
    "nats_stream_max_age_seconds": "shared with execution",
    "outbox_relay_tick_seconds": "shared with execution",
    "outbox_batch_size": "shared with execution",
    "outbox_retention_seconds": "shared with execution",
}

_REFUSED = [(name, raw) for name, (refused, _, _) in _BOUNDS.items() for raw in refused]
_ACCEPTED = [
    (name, raw, value) for name, (_, accepted, _) in _BOUNDS.items() for raw, value in accepted
]


def _numeric_settings() -> set[str]:
    inherited = set(HerdBaseSettings.model_fields)
    return {
        name
        for name, field in Settings.model_fields.items()
        if name not in inherited and field.annotation in (int, float)
    }


def test_every_numeric_setting_is_classified():
    assert set(_BOUNDS).isdisjoint(_LEFT_UNBOUNDED)
    assert _numeric_settings() == set(_BOUNDS) | set(_LEFT_UNBOUNDED)


# -- Unit: each bound, on both sides ---------------------------------------------------


@pytest.mark.parametrize(("name", "raw"), _REFUSED)
def test_a_value_below_the_bound_stops_settings_from_loading(monkeypatch, name, raw):
    monkeypatch.setenv(name.upper(), raw)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert [e["loc"] for e in excinfo.value.errors()] == [(name,)]


@pytest.mark.parametrize(("name", "raw", "value"), _ACCEPTED)
def test_a_value_at_or_above_the_bound_is_taken_as_written(monkeypatch, name, raw, value):
    monkeypatch.setenv(name.upper(), raw)
    assert getattr(Settings(), name) == value


@pytest.mark.parametrize("name", list(_BOUNDS))
def test_the_default_is_inside_the_bound(monkeypatch, name):
    monkeypatch.delenv(name.upper(), raising=False)
    assert getattr(Settings(), name) == _BOUNDS[name][2]


@pytest.mark.parametrize("name", sorted(_LEFT_UNBOUNDED))
def test_a_setting_left_unbounded_still_loads_its_default(monkeypatch, name):
    """The rows this change does not bound keep their type and default."""
    monkeypatch.delenv(name.upper(), raising=False)
    assert getattr(Settings(), name) == Settings.model_fields[name].default


# -- Startup: the service does not start, and says which setting ---------------------

_REFUSED_TEXT = "-73311"
_DSN_SENTINEL = "dsn-sentinel-4a1f"
_STARTUP = "import app.main\nprint('STARTED', flush=True)\n"


def _start(tmp_path: Path, values: dict[str, str]) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    for name in list(_BOUNDS) + list(_LEFT_UNBOUNDED):
        env.pop(name.upper(), None)
    env.update(
        {
            "DATABASE_URL": f"postgresql+asyncpg://probe:{_DSN_SENTINEL}@127.0.0.1:9/probe",
            "HERD_CONFIG_FILE": str(tmp_path / "absent.json"),
        }
    )
    env.update({name.upper(): raw for name, raw in values.items()})
    return subprocess.run(
        [sys.executable, "-c", _STARTUP],
        cwd=SERVICE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_service_does_not_start_and_names_every_refused_setting(tmp_path):
    result = _start(tmp_path, {name: _REFUSED_TEXT for name in _BOUNDS})
    output = result.stdout + result.stderr
    assert result.returncode != 0, output[-3000:]
    assert "STARTED" not in result.stdout
    assert f"{len(_BOUNDS)} validation errors for Settings" in output, output[-3000:]
    for name in _BOUNDS:
        assert f"\n{name}\n" in output, name
    assert _REFUSED_TEXT not in output
    assert _DSN_SENTINEL not in output


def test_the_service_starts_with_every_setting_at_its_lower_bound(tmp_path):
    lowest = {name: accepted[0][0] for name, (_, accepted, _) in _BOUNDS.items()}
    result = _start(tmp_path, lowest)
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    assert result.stdout.splitlines()[-1] == "STARTED"


# -- Functional: a loaded value through the create route -----------------------------

USER_ID = str(uuid.uuid4())
DEVICE = str(uuid.uuid4())


def _auth():
    return {"sub": USER_ID, "username": "boundsuser", "role": "user"}


def _device() -> dict:
    stamp = datetime.now(timezone.utc).isoformat()
    return {
        "id": DEVICE,
        "name": "device-bounds",
        "template_id": str(uuid.uuid4()),
        "template_name": "Firewall",
        "template_icon": None,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {},
        "exclusive": True,
        "created_at": stamp,
        "updated_at": stamp,
    }


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = _auth
    app.dependency_overrides[bearer_scheme] = override_bearer
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value={DEVICE}),
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=lambda *_a, **_k: [_device()]),
        ),
        patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


def _load(monkeypatch, name: str, raw: str) -> None:
    """Load `raw` through Settings() and put the loaded value where the routes read it."""
    monkeypatch.setenv(name.upper(), raw)
    monkeypatch.setattr(settings, name, getattr(Settings(), name))


@contextmanager
def _frozen_clock(instant: datetime):
    """Make the create schema read `instant` as now."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    with patch("app.schemas.reservation.datetime", _Clock):
        yield


def _body(start: datetime, end: datetime) -> dict:
    return {
        "device_ids": [DEVICE],
        "purpose": "settings bounds",
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
    }


async def test_a_duration_cap_loaded_as_zero_accepts_a_window_of_any_length(client, monkeypatch):
    _load(monkeypatch, "reservation_max_duration_seconds", "0")
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    resp = await client.post("/", json=_body(start, start + timedelta(days=1000)))
    assert resp.status_code == 201, resp.text


async def test_a_duration_cap_loaded_as_one_second_refuses_two_and_accepts_one(client, monkeypatch):
    _load(monkeypatch, "reservation_max_duration_seconds", "1")
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    refused = await client.post("/", json=_body(start, start + timedelta(seconds=2)))
    accepted = await client.post("/", json=_body(start, start + timedelta(seconds=1)))
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["msg"] == (
        "Value error, reservation duration exceeds the maximum of 1s"
    )
    assert accepted.status_code == 201, accepted.text


async def test_a_grace_loaded_as_zero_refuses_a_start_before_now_and_accepts_now(
    client, monkeypatch
):
    _load(monkeypatch, "reservation_start_grace_seconds", "0")
    now = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    with _frozen_clock(now):
        refused = await client.post(
            "/", json=_body(now - timedelta(microseconds=1), now + timedelta(hours=1))
        )
        accepted = await client.post("/", json=_body(now, now + timedelta(hours=1)))
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["msg"] == (
        "Value error, start_time is too far in the past (more than 0s before now)"
    )
    assert accepted.status_code == 201, accepted.text
