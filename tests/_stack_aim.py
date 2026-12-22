"""The one judgment of whether a stack suite run is aimed at a single stack.

A stack suite finds its stack through several variables: the gateway's URL, the
NATS URL, the Selenium Grid's URL, and the compose project a bare `docker compose`
acts on. `make` sets them together (with and without `STACK=`); run by hand, each one
that is not set falls back to a default of its own, which is the stack on the default
ports. So a run given one stack's gateway and nothing else would publish into, or stop
the containers of, whatever stack holds the defaults.

`judge` is that judgment as a pure function: the environment in, a verdict and its
message out. Every directory under tests/ that addresses a stack asks it before
anything runs: the pytest suites through `refuse_half_aimed_run` as the first statement
of their conftest's `pytest_configure`, tests/load through `refuse_half_aimed_load` in
its locustfile. tests/unit/test_stack_aim.py holds the table of what is refused and
allowed, and the check that every suite asks.

What it judges from, and nothing else:

- The ports. An address belongs to this environment's own stack when its port is the
  one compose would publish here (`HERD_GATEWAY_HTTPS_PORT`, `HERD_NATS_PORT`,
  `HERD_SELENIUM_PORT`, from the environment, else `.env`, else 443, 4222, 4444), and to
  the stack on base B when it is B plus the default port, B being 0 or one of the
  Makefile's `STACK_PORT_BASES`. Every address the suite reads, set or defaulted, and
  every one that is set, read or not, must belong to one and the same stack.
- Whether the aim was given. A stack that is not this environment's own must be named:
  its gateway URL has to be set, and so does `COMPOSE_PROJECT_NAME` for a suite that
  runs `docker compose` (a value that only repeats `.env`'s is this checkout's own).
- `COMPOSE_FILE`. Naming docker-compose.stack.yml, the extra-stack marker, says the
  compose project is an extra stack, so the addresses must be one's too.
- A `COMPOSE_PROJECT_NAME` that is neither `.env`'s nor derived from the checkout's
  directory (its name, or its name and `-gate`) names some other stack, so the gateway
  URL has to be set with it.
- A broker or grid on another machine must be on the gateway's machine.

What it cannot see:

- Whether a given project name is the stack at the given addresses. Set both, to two
  different stacks, and the run goes ahead; only Docker knows, and it is not asked.
- Which stack a port is that fits no base and no port variable: such a run goes ahead when
  every address it reads is given and none is a known stack's port.
- Whether the port variables are true: `HERD_GATEWAY_HTTPS_PORT=50443` with no
  `HERD_NATS_PORT` describes a stack whose broker is on 4222, as CI's really is.
- Machines, beyond the last rule above: a gateway on another machine's default port
  beside a broker on this one passes, since this host's own stack may answer at an IP
  address (`HERD_GATEWAY_BIND`) while its broker is always on loopback.
- Which stack is behind a frontend dev server (an `http://` E2E_HOST_BASE_URL).
- An address or a `docker` call written into a test instead of read from these
  variables, and the LDAP, OIDC, and NOS labs, which are one per host, not per stack.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]

GATEWAY, BROKER, GRID = "gateway", "broker", "grid"
# kind: the variable compose publishes its host port from, and that port's default.
PORTS = {
    GATEWAY: ("HERD_GATEWAY_HTTPS_PORT", 443),
    BROKER: ("HERD_NATS_PORT", 4222),
    GRID: ("HERD_SELENIUM_PORT", 4444),
}
# The Makefile's STACK_PORT_BASES, and 0 for the stack on the default ports.
EXTRA_BASES = (10000, 20000, 30000, 40000, 50000)
BASES = (0, *EXTRA_BASES)
MARKER_FILE = "docker-compose.stack.yml"
LOAD_HOST = "--host"

# Every address a stack suite reads: its kind and the default the suites repeat.
# locust's --host has no default; the locustfile passes it in under its own name.
ADDRESSES: dict[str, tuple[str, str | None]] = {
    "HERD_BASE_URL": (GATEWAY, "https://localhost/api"),
    "E2E_HOST_BASE_URL": (GATEWAY, "https://localhost"),
    "E2E_BASE_URL": (GATEWAY, "https://traefik"),
    "NATS_URL_HOST": (BROKER, "nats://localhost:4222"),
    "SELENIUM_HUB": (GRID, "http://localhost:4444/wd/hub"),
    LOAD_HOST: (GATEWAY, None),
}


@dataclass(frozen=True)
class Suite:
    """What one directory under tests/ reads, and the make target that runs it."""

    gateway: str
    reads: tuple[str, ...]
    target: str
    # Whether its tests run a bare `docker compose`; a variable's name means only
    # when that variable is 1.
    compose: bool | str = False
    takes_stack: bool = True


SUITES = {
    "integration": Suite(
        "HERD_BASE_URL", ("HERD_BASE_URL", "NATS_URL_HOST"), "test-integration", compose=True
    ),
    "contract": Suite("HERD_BASE_URL", ("HERD_BASE_URL",), "test-contract"),
    "e2e": Suite(
        "E2E_HOST_BASE_URL",
        ("E2E_HOST_BASE_URL", "E2E_BASE_URL", "SELENIUM_HUB"),
        "test-e2e",
        compose=True,
    ),
    "load": Suite(LOAD_HOST, (LOAD_HOST,), "test-load", compose="HERD_LOAD_OIDC"),
    "nos_lab": Suite("HERD_BASE_URL", ("HERD_BASE_URL",), "nos-test-feature", takes_stack=False),
    "ai_eval": Suite("HERD_BASE_URL", ("HERD_BASE_URL",), "ai-eval", takes_stack=False),
}

OWN = "own"
UNKNOWN = "unknown"
_LOOPBACK = re.compile(r"^(localhost|127\.\d+\.\d+\.\d+|::1)$")


class Verdict(NamedTuple):
    allowed: bool
    message: str = ""


class _Address(NamedTuple):
    name: str
    kind: str
    given: bool
    shown: str  # scheme, host, and port only: a URL can carry a password
    host: str
    # The stacks this port can belong to; None when it names none (a dev server).
    stacks: frozenset | None


class _Unreadable(ValueError):
    pass


def _compose_value(name: str, environ: Mapping[str, str], dotenv: Mapping[str, str]) -> str:
    """The value docker compose and make use: the environment's, else `.env`'s. A
    variable the environment sets to nothing hides `.env`'s and means the default."""
    return (environ[name] if name in environ else dotenv.get(name, "")).strip()


def _own_ports(environ: Mapping[str, str], dotenv: Mapping[str, str]) -> dict[str, int]:
    ports = {}
    for kind, (variable, default) in PORTS.items():
        value = _compose_value(variable, environ, dotenv)
        if value and not (value.isascii() and value.isdigit()):
            raise _Unreadable(f"{variable} is {value!r}, which is not a port")
        ports[kind] = int(value) if value else default
    return ports


def _read(name: str, environ: Mapping[str, str], own: Mapping[str, int]) -> list[_Address]:
    kind, default = ADDRESSES[name]
    given = name in environ
    text = environ[name] if given else default
    if text is None:
        return []
    found = []
    # nats-py takes a comma-separated list of servers; the others are one URL.
    for part in text.split(",") if kind == BROKER else [text]:
        part = part.strip()
        try:
            url = urlsplit(part if "://" in part else f"//{part}")
            host, port = url.hostname, url.port
        except ValueError:
            host = None
        if not host:
            raise _Unreadable(f"{name} is set to a value with no host in it")
        if kind == BROKER:
            port = port or 4222
        else:
            port = port or (80 if url.scheme == "http" else 443)
        if name == "E2E_BASE_URL" and host == "traefik":
            # The grid's own network: the gateway of whatever stack the grid is in.
            continue
        stacks: set | None = {base for base in BASES if port == base + PORTS[kind][1]}
        if port == own[kind]:
            stacks.add(OWN)
        if name.startswith("E2E_") and url.scheme == "http":
            stacks = None
        elif not stacks:
            stacks = {UNKNOWN}
        prefix = f"{url.scheme}://" if url.scheme else ""
        shown = f"{prefix}{f'[{host}]' if ':' in host else host}:{port}"
        found.append(
            _Address(name, kind, given, shown, host, None if stacks is None else frozenset(stacks))
        )
    return found


def _describe(address: _Address) -> str:
    if address.stacks is None:
        where = "a dev server"
    elif 0 in address.stacks:
        where = "the stack on the default ports"
    elif OWN in address.stacks:
        where = "the stack this environment's port variables describe"
    elif UNKNOWN in address.stacks:
        where = "a port of no stack known here"
    else:
        where = f"the extra stack on port base {min(address.stacks)}"
    if address.given:
        return f"{address.name} is {address.shown} ({where})"
    return f"{address.name} is not set, so its default {address.shown} is used ({where})"


def own_projects(checkout: str) -> frozenset[str]:
    """The compose projects this checkout's own stacks run in: the name compose
    derives from the directory, the Makefile's DEV_PROJECT, and each with `-gate`."""
    lowered = checkout.lower()
    compose = re.sub(r"[^a-z0-9_-]", "", lowered).lstrip("_-")
    make = re.sub(r"^[^a-z0-9]*", "", re.sub(r"[^a-z0-9-]", "-", lowered))
    return frozenset(name + suffix for name in (compose, make) for suffix in ("", "-gate"))


def judge(
    suite: str,
    environ: Mapping[str, str],
    *,
    dotenv: Mapping[str, str],
    checkout: str,
) -> Verdict:
    """Whether a run of tests/<suite> with this environment is aimed at one stack.

    `environ` is what the suite's code reads (its `.env` defaults already in it, for the
    suites that load them), `dotenv` the repo-root `.env`, which docker compose reads,
    and `checkout` the name of the repo's directory. Pure: no file, no network, no
    Docker. The module docstring has the rules and what they cannot see.
    """
    spec = SUITES[suite]
    try:
        own_ports = _own_ports(environ, dotenv)
        names = [n for n in ADDRESSES if n in spec.reads or environ.get(n, "").strip()]
        found = [address for name in names for address in _read(name, environ, own_ports)]
    except _Unreadable as exc:
        return Verdict(False, _message(suite, [f"{exc}, so the stack it means is unknown"], ()))

    composes = environ.get(spec.compose) == "1" if isinstance(spec.compose, str) else spec.compose
    project = _compose_value("COMPOSE_PROJECT_NAME", environ, dotenv)
    # A suite that loads `.env` has its value in `environ` too: that is no aim.
    project_given = bool(project) and project != dotenv.get("COMPOSE_PROJECT_NAME", "").strip()
    separator = _compose_value("COMPOSE_PATH_SEPARATOR", environ, dotenv) or ":"
    marked = any(
        file.strip().rsplit("/", 1)[-1] == MARKER_FILE
        for file in _compose_value("COMPOSE_FILE", environ, dotenv).split(separator)
    )
    gateway_given = spec.gateway in environ or ADDRESSES[spec.gateway][1] is None

    placed = [address for address in found if address.stacks is not None]
    common = frozenset((OWN, UNKNOWN, *BASES)).intersection(*(a.stacks for a in placed))
    reasons = []
    if not common:
        reasons.append("its addresses belong to different stacks")
    elif marked:
        own_is_extra = any(
            all(own_ports[kind] == base + default for kind, (_, default) in PORTS.items())
            for base in EXTRA_BASES
        )
        common &= {*EXTRA_BASES, *((OWN,) if own_is_extra else ())}
        if not common:
            reasons.append(
                f"COMPOSE_FILE names {MARKER_FILE}, so docker compose acts on an extra "
                "stack, and its addresses are not an extra stack's"
            )
    if common and OWN not in common and not gateway_given:
        reasons.append(
            f"{spec.gateway} is not set and its default is not the stack this environment's "
            "port variables describe"
        )
    if common and composes:
        if OWN not in common and not project_given:
            reasons.append(
                "its addresses are another stack's and COMPOSE_PROJECT_NAME "
                + ("is only the one .env gives" if project else "is not set")
                + ", so docker compose would act on this checkout's own project"
            )
        elif marked and not project:
            reasons.append(
                f"COMPOSE_FILE names {MARKER_FILE} and COMPOSE_PROJECT_NAME is not set, so "
                "docker compose would act on this checkout's own project"
            )
    if project_given and not gateway_given and project not in own_projects(checkout):
        reasons.append(
            f"COMPOSE_PROJECT_NAME is {project}, not this checkout's own project, and "
            f"{spec.gateway} is not set"
        )
    gateways = {address.host for address in found if address.kind == GATEWAY}
    for address in found:
        if address.kind != GATEWAY and not _LOOPBACK.match(address.host):
            if gateways and address.host not in gateways:
                reasons.append(f"{address.name} is on another machine than the gateway")
    if not reasons:
        return Verdict(True)

    state = [_describe(address) for address in found]
    if composes or project:
        if project:
            origin = "" if project_given else " (from .env)"
            state.append(f"COMPOSE_PROJECT_NAME is {project}{origin}")
        else:
            state.append("COMPOSE_PROJECT_NAME is not set")
    bases = {b for a in placed if a.given for b in a.stacks if b in EXTRA_BASES}
    return Verdict(False, _message(suite, reasons, state, bases.pop() if len(bases) == 1 else None))


def _message(suite: str, reasons: list[str], state, base: int | None = None) -> str:
    spec = SUITES[suite]
    text = (
        f"This tests/{suite} run is not aimed at one stack, so it stopped before any test: "
        f"{'; '.join(reasons)}."
    )
    if state:
        text += f" As it stands, {'; '.join(state)}."
    if spec.takes_stack:
        text += (
            f" Set them together with `make {spec.target} STACK=<compose project> "
            f"STACK_PORT_BASE={base or '<base>'}` for an extra stack, or unset them all and "
            f"run `make {spec.target}` for the default one."
        )
        if base:
            by_hand = {
                LOAD_HOST: f"--host https://<address>:{base + 443}",
                "HERD_BASE_URL": f"HERD_BASE_URL=https://<address>:{base + 443}/api",
                "E2E_HOST_BASE_URL": f"E2E_HOST_BASE_URL=https://<address>:{base + 443}",
                "NATS_URL_HOST": f"NATS_URL_HOST=nats://localhost:{base + 4222}",
                "SELENIUM_HUB": f"SELENIUM_HUB=http://localhost:{base + 4444}/wd/hub",
            }
            values = [by_hand[name] for name in spec.reads if name in by_hand]
            if spec.compose:
                values.append("COMPOSE_PROJECT_NAME=<compose project>")
            text += f" By hand, that extra stack is {' '.join(values)}."
    else:
        text += (
            f" Unset them all and run `make {spec.target}`, or set HERD_BASE_URL and every "
            "other one to the same stack."
        )
    return text + ' See docs/specs/TESTING.md, "Running stack suites against an extra stack".'


_DOTENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(.*)$")


def parse_dotenv(text: str) -> dict[str, str]:
    """`.env` as the Makefile's `dotenv_value` reads it: an `export ` prefix, `=` or
    `:`, quotes, and a trailing ` #` comment, the last line that sets a name winning."""
    values = {}
    for line in text.splitlines():
        match = _DOTENV_LINE.match(line)
        if match:
            value = re.sub(r"\s+#.*$", "", match.group(2))
            values[match.group(1)] = re.sub(r"[\"'\s]", "", value)
    return values


def judge_here(suite: str, given: Mapping[str, str] | None = None) -> Verdict:
    """`judge` for this process: its environment, the repo's `.env`, and `given`,
    values that reach the suite another way (locust's --host)."""
    env_file = REPO_ROOT / ".env"
    dotenv = parse_dotenv(env_file.read_text()) if env_file.is_file() else {}
    return judge(suite, {**os.environ, **(given or {})}, dotenv=dotenv, checkout=REPO_ROOT.name)


def refuse_half_aimed_run(suite: str) -> None:
    """End the pytest run with exit status 4 and one paragraph when it is not aimed at
    one stack. Called from `pytest_configure`, so before collection and any fixture."""
    verdict = judge_here(suite)
    if not verdict.allowed:
        import pytest

        pytest.exit(verdict.message, returncode=4)


def refuse_half_aimed_load(host: str | None) -> None:
    """The same for locust, with its --host: SystemExit, which locust's event hooks let
    through (they log and swallow an ordinary exception)."""
    verdict = judge_here("load", {LOAD_HOST: host} if host else None)
    if not verdict.allowed:
        raise SystemExit(verdict.message)
