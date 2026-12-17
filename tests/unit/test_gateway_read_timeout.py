"""Static pin: the gateway's HTTPS entry point has a finite, generous read timeout
(issue #2040, OPS-GUARD-20).

Traefik v3 reads a whole request, body included, under `readTimeout`, whose default is
60 seconds. A request whose body takes longer than that to arrive is cut with a 504 while
the client is still sending. Measured on 2026-12-17 on a throwaway gateway
(`traefik:v3.8.0`): a slow ANSWER is not cut (GET and POST, HTTP/1.1 and HTTP/2, up to
320 seconds), and a 75 second upload is cut at 60 seconds by the default and passes with a
larger value.

The Traefik command in `docker-compose.yml` therefore carries exactly one
`--entryPoints.websecure.transport.respondingTimeouts.readTimeout` flag, whose value is
a positive duration of at least MINIMUM_SECONDS. Zero is refused as well: it disables the
bound, and a slow client could then hold a connection for ever.

No stack, no Docker: the four root compose files are read as YAML and merged the way
`test_gateway_security_headers.py` merges them (a later `command` replaces the earlier
one). The flag must be set by the base file and by no later file, so `make prod`, which
reads the base file alone, carries it too, and no override can replace the list without
it.

Limits: the value must be written with units (`900s`, `15m`, `1h30m`, `1.5h`); a bare
number is refused even though Traefik reads one as seconds, so the unit is always in
view and a `0` cannot pass for a duration. An `env_file`, a run-time `docker run`, and a
`-f` file other than the four are not seen. That Traefik applies the value is Traefik's
behavior, shown by the measurement above, not by this guard.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.test_gateway_security_headers import (
    COMPOSE_FILES,
    _load_compose,
    merge_services,
)

FLAG = "--entryPoints.websecure.transport.respondingTimeouts.readTimeout"
# The longest bound on a HERD route: AI generation (PR #2101, 600 seconds). Config Save
# and Restart waits 720 seconds for the restarter, but its body is small and arrives at
# once; the timeout bounds how long a request takes to arrive, not how long it is
# answered.
MINIMUM_SECONDS = 600

_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}
_PART = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(ns|us|µs|ms|s|m|h)")


def parse_duration(text: str) -> float | None:
    """A Go duration string (`900s`, `1h30m`) in seconds, or None when it is not one."""
    if not re.fullmatch(r"(?:(?:\d+(?:\.\d+)?|\.\d+)(?:ns|us|µs|ms|s|m|h))+", text):
        return None
    return sum(float(n) * _UNITS[u] for n, u in _PART.findall(text))


def read_timeout_problems(services: dict[str, dict]) -> list[str]:
    traefik = services.get("traefik")
    if traefik is None or traefik["command"] is None:
        return ["the traefik service has no command"]
    problems: list[str] = []
    if traefik["command_from"] != [COMPOSE_FILES[0]]:
        problems.append(
            f"the traefik command is set by {traefik['command_from']}, not by "
            f"{COMPOSE_FILES[0]} alone"
        )
    command = traefik["command"]
    if isinstance(command, str):
        command = command.split()
    values = []
    for arg in command:
        name, _, value = str(arg).partition("=")
        if name.lower().endswith(".respondingtimeouts.readtimeout"):
            values.append((name, value))
    if len(values) != 1:
        return problems + [
            f"the traefik command has {len(values)} readTimeout flags ({values!r}), "
            f"not exactly one {FLAG}=<duration>"
        ]
    name, value = values[0]
    if name != FLAG:
        problems.append(f"the readTimeout flag is {name!r}, not {FLAG!r}")
    seconds = parse_duration(value)
    if seconds is None:
        problems.append(f"the readTimeout value {value!r} is not a duration such as 900s")
    elif seconds <= 0:
        problems.append(
            f"the readTimeout value {value!r} is not above zero: zero disables the bound and "
            f"a slow client could hold a connection for ever"
        )
    elif seconds < MINIMUM_SECONDS:
        problems.append(
            f"the readTimeout value {value!r} is {seconds:g} seconds, under the "
            f"{MINIMUM_SECONDS} seconds the longest HERD route needs"
        )
    return problems


def _services(files: tuple[str, ...]) -> dict[str, dict]:
    return merge_services([(name, _load_compose(name)) for name in files])


def _with_command(command: list[str]) -> dict[str, dict]:
    return {"traefik": {"labels": {}, "command": command, "command_from": [COMPOSE_FILES[0]]}}


def test_the_compose_files_carry_a_finite_generous_read_timeout():
    assert read_timeout_problems(_services(COMPOSE_FILES)) == []


def test_the_base_file_alone_carries_it():
    assert read_timeout_problems(_services(COMPOSE_FILES[:1])) == []


def test_the_value_is_the_one_the_docs_state():
    command = _services(COMPOSE_FILES[:1])["traefik"]["command"]
    assert f"{FLAG}=900s" in command


BASE = ["--api.dashboard=true", "--entryPoints.websecure.address=:443"]


@pytest.mark.parametrize(
    ("command", "fragment"),
    [
        (BASE, "has 0 readTimeout flags"),
        (BASE + [f"{FLAG}=0s"], "is not above zero"),
        (BASE + [f"{FLAG}=0"], "is not a duration"),
        (BASE + [f"{FLAG}=60s"], "under the 600 seconds"),
        (BASE + [f"{FLAG}=599s"], "under the 600 seconds"),
        (BASE + [f"{FLAG}=-900s"], "is not a duration"),
        (BASE + [f"{FLAG}=900"], "is not a duration"),
        (BASE + [f"{FLAG}="], "is not a duration"),
        (BASE + [f"{FLAG}=900s", f"{FLAG}=60s"], "has 2 readTimeout flags"),
        (
            BASE + ["--entryPoints.web.transport.respondingTimeouts.readTimeout=900s"],
            "the readTimeout flag is",
        ),
    ],
)
def test_a_missing_zero_short_or_malformed_value_fails(command, fragment):
    problems = read_timeout_problems(_with_command(command))
    assert any(fragment in p for p in problems), problems


@pytest.mark.parametrize("value", ["600s", "900s", "10m", "15m", "1h", "1h30m", "0.5h", "86400s"])
def test_an_honest_value_passes(value):
    assert read_timeout_problems(_with_command(BASE + [f"{FLAG}={value}"])) == []


def test_a_later_file_replacing_the_command_fails():
    services = _with_command(BASE + [f"{FLAG}=900s"])
    services["traefik"]["command_from"] = list(COMPOSE_FILES[:2])
    problems = read_timeout_problems(services)
    assert any("not by docker-compose.yml alone" in p for p in problems), problems


def test_a_string_command_is_read_too():
    services = _with_command(BASE)
    services["traefik"]["command"] = f"--api.dashboard=true {FLAG}=60s"
    assert any("under the 600 seconds" in p for p in read_timeout_problems(services))


def test_the_parser_reads_go_durations():
    assert parse_duration("900s") == 900
    assert parse_duration("1h30m") == 5400
    assert parse_duration("1m0.5s") == 60.5
    assert parse_duration("900") is None
    assert parse_duration("-1s") is None
    assert parse_duration("") is None
