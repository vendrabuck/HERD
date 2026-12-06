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

`_BOUNDS` is the class: one row per numeric setting, with the values it refuses and
the values at and just above its lower bound that it takes. `_LEFT_UNBOUNDED` names
the four settings this change leaves as they were, with the reason, and
`test_the_settings_left_unbounded_keep_their_type_and_default` pins their declared type
and literal default. `test_every_numeric_setting_is_classified` fails on a numeric
setting in neither table, so a new one cannot arrive without a decision.

What `_numeric_settings` counts as numeric: a field whose declared type, after
unwrapping `Annotated` (so an alias such as `UpstreamTimeoutSeconds`), a union (so
`int | None` and `Optional`), a `type` alias statement, and a `NewType`, is a subclass
of `int`, `float`, `Decimal`, or `timedelta` and not of `bool`; a union counts when any
member does. Which fields: every field of the class except one inherited from
`HerdBaseSettings` that no class between the two annotates again. Those
(`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `MAX_REQUEST_BODY_BYTES`, and the two booleans) are
bounded there and pinned by herd_common's tests. A redeclaration in a subclass replaces
the base field and its constraint (`db_pool_size: int = -3` loads `-3`), so it is
counted like any other field. The guard's self-tests build throwaway subclasses of
`Settings` for each shape, in both directions.

What it does not see: a number inside a container (`list[int]`, `dict[str, float]`), a
`Literal` of numbers, a type that is not a subclass of the four (`datetime`, a class of
its own), a `str` field that a validator or its reader turns into a number, a setting
read outside `Settings` (from `os.environ`), and a field added to `HerdBaseSettings`
itself. It checks that each numeric setting is classified, not that its bound is
right: the `_BOUNDS` rows are pinned by the tests that follow it.

The startup half runs `import app.main` in a subprocess, as the container's uvicorn
does, with every bounded setting set to a refused value: the process exits non-zero,
its output names every setting, and neither the refused value nor any other variable
of its environment appears in it (`HerdBaseSettings` sets `hide_input_in_errors`).

The functional half goes through `POST /` on the service's real app over the shared
in-memory harness, with a setting's value loaded by `Settings()` from the
environment and swapped into the module `settings` the routes read.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import UnionType
from typing import Annotated, NewType, Optional, TypeAliasType, Union, get_args, get_origin
from unittest.mock import AsyncMock, patch

import pytest
from app.config import Settings, settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.routers.reservations import bearer_scheme
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds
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


_NUMERIC_TYPES = (int, float, Decimal, timedelta)


def _is_numeric(annotation: object) -> bool:
    origin = get_origin(annotation)
    if origin is Annotated:
        return _is_numeric(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return any(_is_numeric(member) for member in get_args(annotation))
    if isinstance(annotation, TypeAliasType):
        return _is_numeric(annotation.__value__)
    supertype = getattr(annotation, "__supertype__", None)
    if supertype is not None:
        return _is_numeric(supertype)
    return (
        isinstance(annotation, type)
        and issubclass(annotation, _NUMERIC_TYPES)
        and not issubclass(annotation, bool)
    )


def _annotated_below_the_base(cls: type) -> set[str]:
    """Names annotated by `cls` or a class between it and `HerdBaseSettings`."""
    names: set[str] = set()
    for klass in cls.__mro__:
        if klass is HerdBaseSettings:
            break
        names.update(inspect.get_annotations(klass))
    return names


def _numeric_settings(cls: type = Settings) -> set[str]:
    redeclared = _annotated_below_the_base(cls)
    return {
        name
        for name, field in cls.model_fields.items()
        if (name not in HerdBaseSettings.model_fields or name in redeclared)
        and _is_numeric(field.annotation)
    }


def test_every_numeric_setting_is_classified():
    assert set(_BOUNDS).isdisjoint(_LEFT_UNBOUNDED)
    assert _numeric_settings() == set(_BOUNDS) | set(_LEFT_UNBOUNDED)


# Throwaway subclasses for the guard's self-tests; config.py is never edited.
type _SecondsAlias = int
_SecondsType = NewType("_SecondsType", int)


class _ProbeOptional(Settings):
    probe_optional_seconds: int | None = 5


class _ProbeTypingOptional(Settings):
    probe_typing_optional: Optional[float] = None


class _ProbeAnnotatedAlias(Settings):
    probe_alias_timeout: UpstreamTimeoutSeconds | None = None


class _ProbeTimedelta(Settings):
    probe_window: timedelta = timedelta(seconds=-5)


class _ProbeDecimal(Settings):
    probe_decimal: Decimal = Decimal("-1")


class _ProbeTypeStatement(Settings):
    probe_type_statement: _SecondsAlias = 5


class _ProbeNewType(Settings):
    probe_new_type: _SecondsType = _SecondsType(5)


class _ProbeRedeclared(Settings):
    db_pool_size: int = -3


class _ProbeBool(Settings):
    probe_flag: bool = True


class _ProbeStr(Settings):
    probe_text: str = "-1"


class _ProbeList(Settings):
    probe_items: list[str] = []


_FLAGGED_PROBES = {
    "int | None": (_ProbeOptional, "probe_optional_seconds"),
    "Optional[float]": (_ProbeTypingOptional, "probe_typing_optional"),
    "Annotated alias in a union": (_ProbeAnnotatedAlias, "probe_alias_timeout"),
    "timedelta": (_ProbeTimedelta, "probe_window"),
    "Decimal": (_ProbeDecimal, "probe_decimal"),
    "type statement": (_ProbeTypeStatement, "probe_type_statement"),
    "NewType": (_ProbeNewType, "probe_new_type"),
    "redeclared base field": (_ProbeRedeclared, "db_pool_size"),
}

_UNFLAGGED_PROBES = {"bool": _ProbeBool, "str": _ProbeStr, "list[str]": _ProbeList}


@pytest.mark.parametrize(("probe", "name"), _FLAGGED_PROBES.values(), ids=list(_FLAGGED_PROBES))
def test_the_guard_counts_a_numeric_setting_of_every_shape(probe, name):
    assert _numeric_settings(probe) - _numeric_settings() == {name}


@pytest.mark.parametrize("probe", _UNFLAGGED_PROBES.values(), ids=list(_UNFLAGGED_PROBES))
def test_the_guard_does_not_count_a_setting_that_is_not_a_number(probe):
    assert _numeric_settings(probe) == _numeric_settings()


def test_the_guard_skips_an_inherited_field_no_subclass_redeclares():
    assert _annotated_below_the_base(Settings).isdisjoint(HerdBaseSettings.model_fields)
    assert _numeric_settings().isdisjoint(HerdBaseSettings.model_fields)


def test_a_redeclared_base_field_loses_the_base_constraint(monkeypatch):
    """Why the guard counts a redeclaration: the subclass's field replaces the base
    field, `ge=1` included."""
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    assert _ProbeRedeclared().db_pool_size == -3
    monkeypatch.setenv("DB_POOL_SIZE", "0")
    with pytest.raises(ValidationError):
        Settings()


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


# The four settings left unbounded, as main declares them and compose defaults them.
_UNBOUNDED_DEFAULTS = {
    "nats_stream_max_age_seconds": (int, 604800),
    "outbox_relay_tick_seconds": (float, 5.0),
    "outbox_batch_size": (int, 100),
    "outbox_retention_seconds": (float, 604800.0),
}


def test_the_unbounded_table_names_the_same_four():
    assert set(_UNBOUNDED_DEFAULTS) == set(_LEFT_UNBOUNDED)


@pytest.mark.parametrize("name", sorted(_UNBOUNDED_DEFAULTS))
def test_the_settings_left_unbounded_keep_their_type_and_default(monkeypatch, name):
    kind, default = _UNBOUNDED_DEFAULTS[name]
    monkeypatch.delenv(name.upper(), raising=False)
    loaded = getattr(Settings(), name)
    assert Settings.model_fields[name].annotation is kind
    assert type(loaded) is kind
    assert loaded == default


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
