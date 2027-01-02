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
the values at and just above its lower bound that it takes, then, for a setting with an
upper bound, the value at it. `test_every_numeric_setting_is_classified`
fails on a numeric setting not in it, so a new one cannot arrive without a decision.

Four of the rows are settings execution reads from the same variables
(`NATS_STREAM_MAX_AGE_SECONDS` and the three `OUTBOX_*` numbers, issue #1762): their
types are herd_common's, which execution's Settings declare too
(`tests/unit/test_outbox_settings_wiring.py` pins that), and their rows list every
refused shape (each side of each bound, NaN, both infinities, text that is not a
number, the empty string), since those types are new here. Execution's own
`tests/test_outbox_settings_bounds.py` enumerates the same values against its class.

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
from herd_common import config_loader
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds
from herd_common.jetstream import MAX_STREAM_MAX_AGE_SECONDS
from herd_common.outbox import MAX_OUTBOX_RETENTION_SECONDS, _check_relay_arguments
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from tests._harness import override_bearer, override_get_db

SERVICE_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _environment_only(monkeypatch, tmp_path):
    """Every `Settings` here reads the environment the test set: `_env_file=None` at
    each call, every spelling of each `_BOUNDS` name removed first, and the HERD config
    file pointed at a path that does not exist, so a file another test left
    `config_loader.CONFIG_FILE` naming is not read."""
    monkeypatch.setattr(config_loader, "CONFIG_FILE", str(tmp_path / "absent.json"))
    _scrub(monkeypatch)


# Non-integer and non-number text is refused by the field's type alone; the rows list
# the values each bound adds.
_NON_NEGATIVE = (["-1", "-86400"], [("0", 0), ("1", 1)])
_POSITIVE = (["0", "-1"], [("1", 1), ("2", 2)])
# The shared types of issue #1762 list every refused shape.
_NOT_A_NUMBER = ["nan", "inf", "-inf", "ten", ""]

# setting: (refused env values, [(accepted env value, loaded value), ...], default)
_BOUNDS: dict[str, tuple[list[str], list[tuple[str, object]], object]] = {
    "expiration_interval_seconds": (*_POSITIVE, 60),
    "expiry_reminder_lead_seconds": (*_NON_NEGATIVE, 3600),
    "provision_timeout_seconds": (*_NON_NEGATIVE, 900),
    "provision_queue_limit_seconds": (*_POSITIVE, 24 * 3600),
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
    "nats_stream_max_age_seconds": (
        ["-1", "-5", "1.5", str(MAX_STREAM_MAX_AGE_SECONDS + 1), *_NOT_A_NUMBER],
        [("0", 0), ("1", 1), (str(MAX_STREAM_MAX_AGE_SECONDS), MAX_STREAM_MAX_AGE_SECONDS)],
        7 * 24 * 3600,
    ),
    "outbox_relay_tick_seconds": (
        ["0.009999", "1e-9", "5e-324", "0", "-0.0", "-1", *_NOT_A_NUMBER],
        [("0.01", 0.01), ("5", 5.0)],
        5.0,
    ),
    "outbox_batch_size": (["0", "-1", "1.5", *_NOT_A_NUMBER], [("1", 1), ("2", 2)], 100),
    # The activity consumer's ack_wait (issue #1944), the shared validator's minimum 2.
    "nats_ack_wait_seconds": (["1", "0", "-1", "1.5", "ten", ""], [("2", 2), ("3", 3)], 30),
    "outbox_retention_seconds": (
        ["-1", "-0.001", str(MAX_OUTBOX_RETENTION_SECONDS + 1), *_NOT_A_NUMBER],
        [
            ("0", 0.0),
            ("0.001", 0.001),
            (str(MAX_OUTBOX_RETENTION_SECONDS), float(MAX_OUTBOX_RETENTION_SECONDS)),
        ],
        float(7 * 24 * 3600),
    ),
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
    assert _numeric_settings() == set(_BOUNDS)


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
    assert _ProbeRedeclared(_env_file=None).db_pool_size == -3
    monkeypatch.setenv("DB_POOL_SIZE", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


# -- Unit: each bound, on both sides ---------------------------------------------------


@pytest.mark.parametrize(("name", "raw"), _REFUSED)
def test_a_value_outside_the_bound_stops_settings_from_loading(monkeypatch, name, raw):
    monkeypatch.setenv(name.upper(), raw)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    assert [e["loc"] for e in excinfo.value.errors()] == [(name,)]


@pytest.mark.parametrize(("name", "raw", "value"), _ACCEPTED)
def test_a_value_inside_the_bound_is_taken_as_written(monkeypatch, name, raw, value):
    monkeypatch.setenv(name.upper(), raw)
    assert getattr(Settings(_env_file=None), name) == value


@pytest.mark.parametrize("name", list(_BOUNDS))
def test_the_default_is_inside_the_bound(monkeypatch, name):
    """Settings validate their defaults (pydantic-settings sets `validate_default`),
    so loading with the variable unset proves the default is inside the bound."""
    default = _BOUNDS[name][2]
    monkeypatch.delenv(name.upper(), raising=False)
    loaded = getattr(Settings(_env_file=None), name)
    assert loaded == default
    assert type(loaded) is type(default)


_RELAY_ARGUMENTS = {
    "batch_size": "outbox_batch_size",
    "tick_seconds": "outbox_relay_tick_seconds",
    "retention_seconds": "outbox_retention_seconds",
}


@pytest.mark.parametrize("end", [None, 0, -1], ids=["defaults", "first accepted", "last accepted"])
def test_the_loaded_values_pass_the_relays_strict_check(monkeypatch, end):
    """`app/main.py` hands these three Settings values to `run_outbox_relay`, which
    checks their types strictly; Settings deliver them as the types it takes."""
    if end is not None:
        for name in _RELAY_ARGUMENTS.values():
            monkeypatch.setenv(name.upper(), _BOUNDS[name][1][end][0])
    loaded = Settings(_env_file=None)
    _check_relay_arguments(
        **{argument: getattr(loaded, name) for argument, name in _RELAY_ARGUMENTS.items()}
    )


# -- Startup: the service does not start, and says which setting ---------------------

_REFUSED_TEXT = "-73311"
_DSN_SENTINEL = "dsn-sentinel-4a1f"
_STARTUP = "import app.main\nprint('STARTED', flush=True)\n"


def _start(tmp_path: Path, values: dict[str, str]) -> subprocess.CompletedProcess:
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "VIRTUAL_ENV" and key.lower() not in _BOUNDS
    }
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


def test_the_service_starts_with_every_setting_at_its_last_accepted_value(tmp_path):
    """The last accepted value of each row: the upper bound where a setting has one
    (`NATS_STREAM_MAX_AGE_SECONDS`, `OUTBOX_RETENTION_SECONDS`)."""
    highest = {name: accepted[-1][0] for name, (_, accepted, _) in _BOUNDS.items()}
    result = _start(tmp_path, highest)
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    assert result.stdout.splitlines()[-1] == "STARTED"


def _scrub(monkeypatch) -> None:
    """Remove every spelling of each `_BOUNDS` name from the environment: Settings
    read names case-insensitively, so a lowercase `outbox_batch_size` is read too."""
    for key in list(os.environ):
        if key.lower() in _BOUNDS:
            monkeypatch.delenv(key)


def test_the_scrub_removes_every_spelling_of_a_setting(monkeypatch):
    for spelling in ("outbox_batch_size", "Outbox_Batch_Size", "OUTBOX_BATCH_SIZE"):
        monkeypatch.setenv(spelling, "0")
    _scrub(monkeypatch)
    assert Settings(_env_file=None).outbox_batch_size == 100


def test_the_start_helper_ignores_every_spelling_of_a_setting(tmp_path, monkeypatch):
    for spelling in ("outbox_batch_size", "Outbox_Batch_Size", "OUTBOX_BATCH_SIZE"):
        monkeypatch.setenv(spelling, "0")
    result = _start(tmp_path, {})
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]


def test_the_service_starts_with_the_defaults(tmp_path):
    result = _start(tmp_path, {})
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
    monkeypatch.setattr(settings, name, getattr(Settings(_env_file=None), name))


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
