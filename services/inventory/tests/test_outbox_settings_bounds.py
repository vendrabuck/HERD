"""Inventory refuses at startup every outbox and stream setting value reservations and
execution refuse (issues #1762 and #1945).

Inventory became an outbox producer in issue #1945 and reads
`NATS_STREAM_MAX_AGE_SECONDS`, `OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_BATCH_SIZE`, and
`OUTBOX_RETENTION_SECONDS` from the same variables as reservations and execution, each
declared with the one herd_common type (`StreamMaxAgeSeconds`,
`OutboxRelayTickSeconds`, `OutboxBatchSize`, `OutboxRetentionSeconds`), so a value
outside its bound stops all three services, not one. The repo-root guard
`tests/unit/test_outbox_settings_wiring.py` pins that every reader uses the shared
types; this file pins what inventory's own class does with each value, with the same
rows as execution's `tests/test_outbox_settings_bounds.py`.

`_BOUNDS` is the class: one row per setting, with the environment text it refuses
(each side of each bound, NaN, both infinities, text that is not a number, the empty
string), the text it takes at and next to each bound, and its default. Each
`Settings` here reads only the environment the test set: `_env_file=None`, and the
HERD config file pointed at a path that does not exist.

The startup half runs `import app.main` in a subprocess, as the container's uvicorn
does: with every setting refused, the process exits non-zero and its output names each
setting and neither the refused value nor the database URL (`HerdBaseSettings` sets
`hide_input_in_errors`); with every setting at either end of its accepted rows, or at
its default, it starts.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from app.config import Settings
from herd_common import config_loader
from herd_common.jetstream import MAX_STREAM_MAX_AGE_SECONDS
from herd_common.outbox import MAX_OUTBOX_RETENTION_SECONDS, _check_relay_arguments
from pydantic import ValidationError

SERVICE_DIR = Path(__file__).resolve().parents[1]

_NOT_A_NUMBER = ["nan", "inf", "-inf", "ten", ""]

# setting: (refused env values, [(accepted env value, loaded value), ...], default)
_BOUNDS: dict[str, tuple[list[str], list[tuple[str, object]], object]] = {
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


@pytest.fixture(autouse=True)
def _environment_only(monkeypatch, tmp_path):
    monkeypatch.setattr(config_loader, "CONFIG_FILE", str(tmp_path / "absent.json"))
    _scrub(monkeypatch)


def _load() -> Settings:
    return Settings(_env_file=None)


# -- Unit: each bound, on both sides ---------------------------------------------------


@pytest.mark.parametrize(("name", "raw"), _REFUSED)
def test_a_value_outside_the_bound_stops_settings_from_loading(monkeypatch, name, raw):
    monkeypatch.setenv(name.upper(), raw)
    with pytest.raises(ValidationError) as excinfo:
        _load()
    assert [e["loc"] for e in excinfo.value.errors()] == [(name,)]


@pytest.mark.parametrize(("name", "raw", "value"), _ACCEPTED)
def test_a_value_inside_the_bound_is_taken_as_written(monkeypatch, name, raw, value):
    monkeypatch.setenv(name.upper(), raw)
    loaded = getattr(_load(), name)
    assert loaded == value
    assert type(loaded) is type(value)


@pytest.mark.parametrize("name", list(_BOUNDS))
def test_the_default_is_inside_the_bound(name):
    """Settings validate their defaults (pydantic-settings sets `validate_default`),
    so loading with the variable unset proves the default is inside the bound."""
    default = _BOUNDS[name][2]
    loaded = getattr(_load(), name)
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
    loaded = _load()
    _check_relay_arguments(
        **{argument: getattr(loaded, name) for argument, name in _RELAY_ARGUMENTS.items()}
    )


# -- Startup: the service does not start, and says which setting ---------------------

_REFUSED_TEXT = "-73311"
_DSN_SENTINEL = "dsn-sentinel-7c2e"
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


@pytest.mark.parametrize("end", [0, -1], ids=["first accepted", "last accepted"])
def test_the_service_starts_with_every_setting_at_either_end_of_its_rows(tmp_path, end):
    values = {name: accepted[end][0] for name, (_, accepted, _) in _BOUNDS.items()}
    result = _start(tmp_path, values)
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
