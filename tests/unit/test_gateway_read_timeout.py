"""Static pin: the gateway's HTTPS entry point reads a request for a finite, bounded time
(issue #2040, OPS-GUARD-20).

Traefik v3 reads a whole request, body included, under `readTimeout`, whose default is
60 seconds, and cuts a request whose body takes longer to arrive. The Traefik command in
`docker-compose.yml` therefore carries exactly one
`--entryPoints.websecure.transport.respondingTimeouts.readTimeout` flag, written as
a whole number and one of `s`, `m`, `h`, whose value lies between MINIMUM_SECONDS and
MAXIMUM_SECONDS. Both limits come from body size and from how long a slow client may hold
a request read open, not from how long any route takes to answer (the timeout does not
bound an answer):

- Floor, 120 seconds: the largest body a route takes at its defaults is AI generate's,
  5 files of 5 MiB plus 256 KiB, 26,476,544 bytes. In 120 seconds that needs
  26,476,544 x 8 / 120 = 1.77 Mbit/s; a lower value would cut an upload from any link
  slower than that.
- Ceiling, 600 seconds: the value is how long a slow client may hold one request read
  open. At 600 seconds the largest body needs 353 kbit/s (26,476,544 x 8 / 600); a longer
  value only lengthens the time a slow client can hold the read. Zero disables the bound
  and is refused with every value above the ceiling.

The value shipped is 300 seconds (706 kbit/s for the largest body).

No stack, no Docker: `docker-compose.yml` is read as YAML. Limits: that the flag is set by
the base file alone is `test_gateway_security_headers.py`'s check and that the list is
exact is `test_gateway_ports_guard.py`'s; a static `traefik.yml` mounted, or `--configFile`
given, by a LATER compose file would silence every flag and no guard here sees it; an
`env_file` and a run-time `docker run` are not seen either. A bare number is refused even
though Traefik reads one as seconds, so the unit is always in view and `0` cannot pass.
That Traefik applies the value is Traefik's behavior, shown by measurement, not by this
guard.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.test_gateway_security_headers import COMPOSE_FILES, _load_compose

FLAG = "--entryPoints.websecure.transport.respondingTimeouts.readTimeout"
MINIMUM_SECONDS = 120
MAXIMUM_SECONDS = 600
_UNITS = {"s": 1, "m": 60, "h": 3600}


def read_timeout_problems(command: list[str]) -> list[str]:
    flags = [str(a).partition("=") for a in command]
    flags = [(n, v) for n, _, v in flags if n.lower().endswith(".respondingtimeouts.readtimeout")]
    if len(flags) != 1:
        return [f"the traefik command has {len(flags)} readTimeout flags, not exactly one"]
    name, value = flags[0]
    if name != FLAG:
        return [f"the readTimeout flag is {name!r}, not {FLAG!r}"]
    match = re.fullmatch(r"(\d+)([smh])", value)
    if match is None:
        return [f"the readTimeout value {value!r} is not a whole number with s, m, or h"]
    seconds = int(match.group(1)) * _UNITS[match.group(2)]
    if seconds == 0:
        return [f"the readTimeout value {value!r} is zero, which disables the bound"]
    if not MINIMUM_SECONDS <= seconds <= MAXIMUM_SECONDS:
        return [
            f"the readTimeout value {value!r} is {seconds} seconds, outside "
            f"{MINIMUM_SECONDS} to {MAXIMUM_SECONDS}"
        ]
    return []


BASE = ["--api.dashboard=true", "--entryPoints.websecure.address=:443"]


def test_the_base_compose_file_carries_a_value_in_range():
    command = _load_compose(COMPOSE_FILES[0])["services"]["traefik"]["command"]
    assert read_timeout_problems(command) == []


@pytest.mark.parametrize(
    ("command", "fragment"),
    [
        (BASE, "has 0 readTimeout flags"),
        (BASE + [f"{FLAG}=0s"], "is zero"),
        (BASE + [f"{FLAG}=60s"], "outside 120 to 600"),
        (BASE + [f"{FLAG}=601s"], "outside 120 to 600"),
        (BASE + [f"{FLAG}=100000h"], "outside 120 to 600"),
        (BASE + [f"{FLAG}=300"], "not a whole number with s, m, or h"),
        (BASE + [f"{FLAG}=300s", f"{FLAG}=60s"], "has 2 readTimeout flags"),
    ],
)
def test_a_missing_zero_out_of_range_or_malformed_value_fails(command, fragment):
    problems = read_timeout_problems(command)
    assert len(problems) == 1 and fragment in problems[0], problems


@pytest.mark.parametrize("value", ["120s", "300s", "600s"])
def test_an_honest_value_passes(value):
    assert read_timeout_problems(BASE + [f"{FLAG}={value}"]) == []
