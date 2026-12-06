"""The shared types of the four outbox and stream settings refuse every value that
stops the relay, runs it without pause, makes every prune pass fail, or stops a stream
from being created (issue #1762).

`OUTBOX_BATCH_SIZE`, `OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_RETENTION_SECONDS`, and
`NATS_STREAM_MAX_AGE_SECONDS` are read by reservations and by execution from the same
variables, so each is one type in herd_common (`herd_common.outbox`,
`herd_common.jetstream`) that both services' Settings declare; the repo-root guard
`tests/unit/test_outbox_settings_wiring.py` pins that they do.

`_ROWS` is the class: one row per type, with the environment text it refuses (the
values on the wrong side of each bound, NaN and both infinities, text that is not a
number, and the empty string) and the text it takes at and next to each bound. The
tick's floor is `MIN_OUTBOX_RELAY_TICK_SECONDS` (0.01), so values above 0 and below it
(0.009999, 1e-9, 5e-324) are refused rows. The
model each test loads is a plain `pydantic_settings.BaseSettings` with no env file
and no HERD config file source, so what it reads is the environment the test set and
nothing else (in particular not `herd_common.config_loader.CONFIG_FILE`, which other
tests in this process point at their own files).

The relay half: `run_outbox_relay` holds its own arguments to the same types, strictly,
so a caller that does not load Settings cannot start a relay with a batch size below 1
(the loop that runs without pause), a tick below 0.01 seconds or not finite, a
retention below 0, above `MAX_OUTBOX_RETENTION_SECONDS`, or not finite, or any of the
three as a value of another type (text, bytes, a bool, a float for the batch size),
which the relay would otherwise hold unconverted. It raises before it reads the broker
client or opens a session.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from herd_common.jetstream import MAX_STREAM_MAX_AGE_SECONDS, StreamMaxAgeSeconds
from herd_common.outbox import (
    MAX_OUTBOX_RETENTION_SECONDS,
    OutboxBatchSize,
    OutboxMixin,
    OutboxRelayTickSeconds,
    OutboxRetentionSeconds,
    run_outbox_relay,
)
from nats.js.api import StreamConfig
from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.orm import DeclarativeBase

_NOT_A_NUMBER = ["nan", "inf", "-inf", "ten", ""]

# type: (refused environment text, [(accepted environment text, loaded value), ...])
_ROWS: dict[str, tuple[object, list[str], list[tuple[str, object]]]] = {
    "batch_size": (
        OutboxBatchSize,
        ["0", "-1", "-100", "1.5", *_NOT_A_NUMBER],
        [("1", 1), ("2", 2), ("100", 100)],
    ),
    "tick_seconds": (
        OutboxRelayTickSeconds,
        ["0.009999", "1e-9", "5e-324", "0", "-0.0", "-1", *_NOT_A_NUMBER],
        [("0.01", 0.01), ("0.010001", 0.010001), ("5", 5.0)],
    ),
    "retention_seconds": (
        OutboxRetentionSeconds,
        [
            "-1",
            "-0.001",
            f"{MAX_OUTBOX_RETENTION_SECONDS}.001",
            str(MAX_OUTBOX_RETENTION_SECONDS + 1),
            *_NOT_A_NUMBER,
        ],
        [
            ("0", 0.0),
            ("0.001", 0.001),
            ("604800", 604800.0),
            (str(MAX_OUTBOX_RETENTION_SECONDS), float(MAX_OUTBOX_RETENTION_SECONDS)),
        ],
    ),
    "stream_max_age_seconds": (
        StreamMaxAgeSeconds,
        ["-1", "-5", "1.5", str(MAX_STREAM_MAX_AGE_SECONDS + 1), *_NOT_A_NUMBER],
        [
            ("0", 0),
            ("1", 1),
            ("604800", 604800),
            (str(MAX_STREAM_MAX_AGE_SECONDS), MAX_STREAM_MAX_AGE_SECONDS),
        ],
    ),
}

_REFUSED = [(row, raw) for row, (_, refused, _) in _ROWS.items() for raw in refused]
_ACCEPTED = [
    (row, raw, value) for row, (_, _, accepted) in _ROWS.items() for raw, value in accepted
]


def _model(row: str) -> type[BaseSettings]:
    """A Settings model with one field of the row's type, read from the environment
    only: no env file, and the default sources, so no HERD config file."""
    kind = _ROWS[row][0]

    class _Probe(BaseSettings):
        model_config = SettingsConfigDict(env_file=None, case_sensitive=False)
        probe_value: kind  # type: ignore[valid-type]

    return _Probe


@pytest.mark.parametrize(("row", "raw"), _REFUSED)
def test_a_value_outside_the_bound_stops_the_model_from_loading(monkeypatch, row, raw):
    monkeypatch.setenv("PROBE_VALUE", raw)
    with pytest.raises(ValidationError) as excinfo:
        _model(row)()
    assert [e["loc"] for e in excinfo.value.errors()] == [("probe_value",)]


@pytest.mark.parametrize(("row", "raw", "value"), _ACCEPTED)
def test_a_value_inside_the_bound_loads_as_written(monkeypatch, row, raw, value):
    monkeypatch.setenv("PROBE_VALUE", raw)
    loaded = _model(row)().probe_value
    assert loaded == value
    assert type(loaded) is type(value)


def test_the_retention_maximum_keeps_the_cutoff_a_valid_date_from_the_epoch_on():
    """The maximum is a fixed bound, the seconds from 0001-01-01 to the Unix epoch: at
    the epoch, the time minus it is 0001-01-01, the first date `datetime` holds, and one
    second more is not a date; at any later time it leaves room. Today the threshold
    at which a prune fails is higher (it grows with the date), so one second past the
    maximum is still a valid cutoff now: the bound is the one that holds from 1970 on,
    not today's limit."""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    first = datetime.min.replace(tzinfo=timezone.utc)
    assert epoch - timedelta(seconds=MAX_OUTBOX_RETENTION_SECONDS) == first
    with pytest.raises(OverflowError):
        epoch - timedelta(seconds=MAX_OUTBOX_RETENTION_SECONDS + 1)
    now = datetime.now(timezone.utc)
    assert now - timedelta(seconds=MAX_OUTBOX_RETENTION_SECONDS) > first
    assert now - timedelta(seconds=MAX_OUTBOX_RETENTION_SECONDS + 1) >= first


def test_the_stream_max_age_maximum_is_the_last_one_whose_nanoseconds_fit_64_bits():
    """The client sends `max_age` as whole nanoseconds; the maximum is the last whole
    second that fits a signed 64-bit duration, and the next one does not."""
    int64_max = 2**63 - 1
    fits = StreamConfig(name="s", max_age=MAX_STREAM_MAX_AGE_SECONDS).as_dict()["max_age"]
    past = StreamConfig(name="s", max_age=MAX_STREAM_MAX_AGE_SECONDS + 1).as_dict()["max_age"]
    assert fits <= int64_max < past


# -- The relay refuses the same values when called directly ---------------------------


class _Base(DeclarativeBase):
    pass


class _OutboxEvent(OutboxMixin, _Base):
    __tablename__ = "outbox"


class _Started(BaseException):
    """Raised by a relay that started: a BaseException, so the relay's per-tick
    `except Exception` does not turn it into a failed tick and a backoff."""


def _never_called(*_args, **_kwargs):
    raise _Started("the relay started before refusing its arguments")


# argument: [(value, exact message), ...]
_RELAY_REFUSED: dict[str, list[tuple[object, str]]] = {
    "batch_size": [
        (0, "Input should be greater than or equal to 1"),
        (-1, "Input should be greater than or equal to 1"),
        ("5", "Input should be a valid integer"),
        (5.0, "Input should be a valid integer"),
        (True, "Input should be a valid integer"),
        (None, "Input should be a valid integer"),
    ],
    "tick_seconds": [
        (0.009999, "Input should be greater than or equal to 0.01"),
        (1e-9, "Input should be greater than or equal to 0.01"),
        (5e-324, "Input should be greater than or equal to 0.01"),
        (0, "Input should be greater than or equal to 0.01"),
        (-1.0, "Input should be greater than or equal to 0.01"),
        (float("nan"), "Input should be a finite number"),
        (float("inf"), "Input should be a finite number"),
        ("5", "Input should be a valid number"),
        (True, "Input should be a valid number"),
    ],
    "retention_seconds": [
        (-1.0, "Input should be greater than or equal to 0"),
        ("604800", "Input should be a valid number"),
        (b"5", "Input should be a valid number"),
        (True, "Input should be a valid number"),
        (
            MAX_OUTBOX_RETENTION_SECONDS + 1,
            f"Input should be less than or equal to {MAX_OUTBOX_RETENTION_SECONDS}",
        ),
        (float("nan"), "Input should be a finite number"),
        (float("inf"), "Input should be a finite number"),
    ],
}


@pytest.mark.parametrize(
    ("argument", "value", "message"),
    [(arg, value, msg) for arg, rows in _RELAY_REFUSED.items() for value, msg in rows],
)
async def test_the_relay_refuses_an_argument_outside_its_type_before_starting(
    argument, value, message
):
    with pytest.raises(ValueError) as excinfo:
        await run_outbox_relay(_never_called, _never_called, _OutboxEvent, **{argument: value})
    assert str(excinfo.value) == f"run_outbox_relay {argument}: {message}"


@pytest.mark.parametrize(
    "arguments",
    [
        {"batch_size": 1, "tick_seconds": 0.01, "retention_seconds": 0},
        {"batch_size": 1, "tick_seconds": 5.0, "retention_seconds": MAX_OUTBOX_RETENTION_SECONDS},
        {"batch_size": 100, "tick_seconds": 5, "retention_seconds": 604800.0},
    ],
    ids=["lowest", "highest retention", "ints for the seconds"],
)
async def test_the_relay_starts_with_every_argument_at_its_bound(arguments):
    """The relay's check is the type's, not stricter: at each bound, and with an int
    for a float argument, it starts, asks for the broker client, and waits a tick (cut
    short here)."""
    asked: list[int] = []

    def get_nats():
        asked.append(1)
        return None

    async def stop(_seconds):
        raise asyncio.CancelledError()

    with patch("herd_common.outbox.asyncio.sleep", new=stop):
        with pytest.raises(asyncio.CancelledError):
            await run_outbox_relay(_never_called, get_nats, _OutboxEvent, **arguments)
    assert asked == [1]
