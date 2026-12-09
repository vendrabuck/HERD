"""Issue #1872: NATS_NAK_BACKOFF_SECONDS given a value that is not text (only a
hand-edited config.json, or a constructor argument, can hand one over) refuses to load
with a ValidationError located at the setting (OPS-NATS-17), and every documented
text form still loads to the schedule it always did (OPS-NATS-9)."""

import json
import subprocess
import sys

import pytest
from app.config import Settings
from pydantic import ValidationError

from tests._fresh_process import clean_environment

FIELD = "nats_nak_backoff_seconds"

NOT_TEXT = [5, 5.0, True, [1, 5, 15], {"1": 5}, None]
NOT_TEXT_IDS = ["int", "float", "bool", "list", "dict", "none"]


@pytest.mark.parametrize("value", NOT_TEXT, ids=NOT_TEXT_IDS)
def test_a_value_that_is_not_text_refuses_to_load_naming_the_setting(value):
    with pytest.raises(ValidationError) as exc:
        Settings(nats_nak_backoff_seconds=value)

    assert [(e["loc"], e["type"], e["msg"]) for e in exc.value.errors()] == [
        ((FIELD,), "string_type", "Input should be a valid string")
    ]
    text = str(exc.value)
    assert f"\n{FIELD}\n  Input should be a valid string [type=string_type]" in text
    for leak in ("Traceback", "AttributeError", "split"):
        assert leak not in text


@pytest.mark.parametrize(
    "raw,stored",
    [
        ("1,5,15,60,120", "1,5,15,60,120"),
        ("0,1,1,1,1", "0,1,1,1,1"),
        (" 1 , 5 ,15", "1,5,15"),
        ("30", "30"),
        ("007,0", "7,0"),
    ],
)
def test_every_documented_text_form_loads_from_the_environment(monkeypatch, raw, stored):
    monkeypatch.setenv("NATS_NAK_BACKOFF_SECONDS", raw)

    assert Settings().nats_nak_backoff_seconds == stored


def test_the_default_schedule_is_unchanged(monkeypatch):
    monkeypatch.delenv("NATS_NAK_BACKOFF_SECONDS", raising=False)

    assert Settings().nats_nak_backoff_seconds == "1,5,15,60,120"


@pytest.mark.parametrize(
    "raw,message",
    [
        ("", "NATS NAK backoff schedule must be a non-empty comma-separated list"),
        ("1,,5", "NATS NAK backoff schedule must be a non-empty comma-separated list"),
        ("1,x,5", "NATS NAK backoff schedule entry 'x' is not an integer"),
        ("1,-5,15", "NATS NAK backoff schedule entry '-5' must be non-negative"),
    ],
)
def test_a_malformed_text_value_refuses_to_load_naming_the_entry(raw, message):
    with pytest.raises(ValidationError) as exc:
        Settings(nats_nak_backoff_seconds=raw)

    errors = exc.value.errors()
    assert [(e["loc"], e["type"]) for e in errors] == [((FIELD,), "value_error")]
    assert errors[0]["msg"].startswith(f"Value error, {message}")


_PRINT_SCHEDULE = "from app.config import settings; print(settings.nats_nak_backoff_seconds)"


def _boot_with_config_file(tmp_path, value) -> subprocess.CompletedProcess:
    """Import the service's settings in a fresh process whose HERD_CONFIG_FILE holds
    `value` for the key, the way the service loads it at start."""
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"NATS_NAK_BACKOFF_SECONDS": value}))
    return subprocess.run(
        [sys.executable, "-c", _PRINT_SCHEDULE],
        cwd=tmp_path,
        env=clean_environment(tmp_path, HERD_CONFIG_FILE=str(config_file)),
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    "value", [5, 5.5, True, [1, 5, 15], {"1": 5}], ids=["int", "float", "bool", "list", "dict"]
)
def test_a_config_file_value_that_is_not_text_stops_the_service_naming_the_setting(tmp_path, value):
    result = _boot_with_config_file(tmp_path, value)

    assert result.returncode == 1
    assert "AttributeError" not in result.stderr
    tail = result.stderr.strip().splitlines()[-4:]
    assert tail[:3] == [
        "pydantic_core._pydantic_core.ValidationError: 1 validation error for Settings",
        FIELD,
        "  Input should be a valid string [type=string_type]",
    ]


@pytest.mark.parametrize(
    "value,stored",
    [("2, 4,8", "2,4,8"), (None, "1,5,15,60,120")],
    ids=["text", "null-is-unset"],
)
def test_a_config_file_text_value_loads_and_null_leaves_the_default(tmp_path, value, stored):
    result = _boot_with_config_file(tmp_path, value)

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == stored
