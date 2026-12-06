"""Compose pins for the execution container's process limit and its init (issue #1747,
CFG-SBX-4, CFG-SBX-5).

RLIMIT_NPROC, which the driver sandbox used to set to 1024 on every driver child, is
counted by the kernel per user id across the whole host, so load in other stacks and
host logins failed drivers. Its default is now 0 (off), and the bound on a runaway
driver is the execution container's cgroup process limit, `pids_limit` on the
`execution` service in `docker-compose.yml`, written `${EXECUTION_PIDS_LIMIT:-1024}`.
The same variable reaches the service as its `execution_pids_limit` setting, so the
startup line can say which bound is in force (CFG-SBX-11);
`test_compose_settings_wiring.py` pins that environment line like any setting's, and
this file pins `pids_limit` itself the way `test_compose_ports.py` pins
`HERD_GATEWAY_BIND`.

The limit counts a process until it is reaped. A process a driver (or an
ai-orchestrator reader child) started that outlives its parent is handed to the
container's PID 1 and killed with the group; only `init: true` makes PID 1 an init that
reaps it. Without it PID 1 is the service, which never does, and every such process
holds a slot of the limit for the container's life.

What is checked:

- the text: the base file's `execution` service carries `pids_limit` exactly as
  `${EXECUTION_PIDS_LIMIT:-<default>}`, no `deploy.resources.limits.pids` (the other
  spelling), and the environment line with the same default; no other service of any
  compose file names the knob or sets either spelling on `execution` (a later file
  would replace the base value); the base file gives `init: true` to every service of
  INIT_SERVICES and no other compose file sets `init` on them;
- the rendering (`docker compose config`, which needs no daemon): every compose-file
  combination the Makefile runs (`test_compose_ports.COMBINATIONS`) renders the
  default on `execution` and no process limit on any other service, and `init: true`
  on every service of INIT_SERVICES; a set `EXECUTION_PIDS_LIMIT` moves the rendered
  limit and the setting together, and 0 drops the limit;
- the documents: `.env.example` (the knob only as a comment, never assigned),
  `docs/ENV_VARS.md`, and the settings table of `docs/specs/device-configuration.md`
  state the compose default.

Limits: not seen are a value an operator sets in `.env`, a compose file passed with
`-f` from outside the repository, and whether the Docker daemon applies the limit (it
needs the cgroup `pids` controller; `docker info` shows `PidsLimit`; the service logs
what it reads at startup, CFG-SBX-11). The size of the default is not judged here; its
arithmetic is in CFG-SBX-4.
"""

from __future__ import annotations

import json
import re

import pytest
import yaml

from tests.unit.test_compose_ports import (
    BASE_COMPOSE,
    COMBINATIONS,
    HAS_COMPOSE,
    REPO_ROOT,
    _args,
    _load_compose_text,
    _render,
)
from tests.unit.test_image_pins import compose_files

KNOB = "EXECUTION_PIDS_LIMIT"

# The services whose process can be handed processes it did not start: each runs a
# child in a process group of its own and kills the group once the child exits.
INIT_SERVICES = ("execution", "ai-orchestrator")
_WRITTEN = re.compile(r"\$\{EXECUTION_PIDS_LIMIT:-(?P<default>[1-9][0-9]*)\}")


def _base_services() -> dict:
    return yaml.safe_load(BASE_COMPOSE.read_text())["services"]


def _default() -> int:
    written = _base_services()["execution"].get("pids_limit")
    m = _WRITTEN.fullmatch(str(written))
    assert m, f"execution's pids_limit is {written!r}, expected ${{{KNOB}:-<default>}}"
    return int(m.group("default"))


def _pids_spellings(spec: dict) -> list[str]:
    found = []
    if "pids_limit" in (spec or {}):
        found.append("pids_limit")
    limits = (((spec or {}).get("deploy") or {}).get("resources") or {}).get("limits") or {}
    if "pids" in limits:
        found.append("deploy.resources.limits.pids")
    return found


def test_execution_carries_the_process_limit_knob():
    services = _base_services()
    assert _default() == 1024
    assert _pids_spellings(services["execution"]) == ["pids_limit"]
    environment = services["execution"]["environment"]
    assert environment["DRIVER_RLIMIT_NPROC"] == "${DRIVER_RLIMIT_NPROC:-0}"
    # The service reads the limit compose applied: the same variable and default.
    assert environment[KNOB] == f"${{{KNOB}:-{_default()}}}"


def test_the_services_that_hand_processes_to_pid_1_run_an_init():
    """`init: true` on every service of INIT_SERVICES in the base file, and no other
    compose file sets `init` on them (a later file's value would replace it)."""
    services = _base_services()
    assert {name: services[name].get("init") for name in INIT_SERVICES} == {
        name: True for name in INIT_SERVICES
    }
    problems = []
    for path in compose_files():
        if path == BASE_COMPOSE:
            continue
        for name, spec in (_load_compose_text(path.read_text()).get("services") or {}).items():
            if name in INIT_SERVICES and "init" in (spec or {}):
                problems.append(
                    f"{path.name}: {name} sets init; only docker-compose.yml may, so "
                    "every combination keeps the init that reaps what PID 1 is handed"
                )
    assert problems == []


def test_no_other_compose_file_sets_a_process_limit():
    """Only the base file's `execution` entry sets a process limit or names the knob:
    another file's entry for `execution` would replace it, and the knob on another
    service would move that service's limit with execution's."""
    problems = []
    for path in compose_files():
        services = _load_compose_text(path.read_text()).get("services") or {}
        for name, spec in services.items():
            if path == BASE_COMPOSE and name == "execution":
                continue
            if name == "execution" and _pids_spellings(spec):
                problems.append(
                    f"{path.name}: execution sets {_pids_spellings(spec)}; only "
                    f"docker-compose.yml may, as ${{{KNOB}:-<default>}}, or this file "
                    "replaces the limit"
                )
            if KNOB in json.dumps(spec, default=str):
                problems.append(
                    f"{path.name}: service {name} names {KNOB}, which sets the "
                    "execution container's limit only"
                )
    assert problems == []


_REPO_COMBINATIONS = [c for c in COMBINATIONS if c[1] == REPO_ROOT]


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize(
    ("label", "directory", "files", "e2e"),
    _REPO_COMBINATIONS,
    ids=[c[0] for c in _REPO_COMBINATIONS],
)
def test_every_combination_renders_the_default_limit_on_execution_alone(
    tmp_path, label, directory, files, e2e
):
    rendered = _render(directory, _args(files, e2e), tmp_path, {})["services"]
    limits = {name: spec.get("pids_limit") for name, spec in rendered.items()}
    assert limits.pop("execution") == _default(), label
    others = {name: limit for name, limit in limits.items() if limit is not None}
    assert others == {}, (
        f"{label}: a process limit on another service than execution: {others}; "
        f"{KNOB} and pids_limit belong to execution alone"
    )
    assert rendered["execution"]["environment"]["DRIVER_RLIMIT_NPROC"] == "0", label
    assert rendered["execution"]["environment"][KNOB] == str(_default()), label
    inits = {name: rendered[name].get("init") for name in INIT_SERVICES}
    assert inits == {name: True for name in INIT_SERVICES}, (
        f"{label}: every service that hands processes to PID 1 must render init: true"
    )


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize("value", ["300", "4096"])
def test_the_knob_moves_the_rendered_limit(tmp_path, value):
    label, directory, files, e2e = _REPO_COMBINATIONS[0]
    assert label == "prod"
    rendered = _render(directory, _args(files, e2e), tmp_path, {KNOB: value})["services"]
    assert rendered["execution"]["pids_limit"] == int(value)
    assert rendered["execution"]["environment"][KNOB] == value


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize(("value", "limit"), [("0", None), ("-1", -1)])
def test_zero_or_minus_one_removes_the_limit(tmp_path, value, limit):
    """What the documents say of 0 and -1: compose drops `pids_limit` for 0 and
    renders -1, Docker's "no limit"; either way the service sees the value."""
    label, directory, files, e2e = _REPO_COMBINATIONS[0]
    rendered = _render(directory, _args(files, e2e), tmp_path, {KNOB: value})["services"]
    assert rendered["execution"].get("pids_limit") == limit
    assert rendered["execution"]["environment"][KNOB] == value


def test_the_docs_and_env_example_state_the_compose_default():
    default = _default()
    env_example = (REPO_ROOT / ".env.example").read_text().splitlines()
    assert f"# {KNOB}={default}" in env_example
    # Only as a comment: an assignment there would be copied into every new `.env`.
    assigned = [line for line in env_example if re.match(rf"\s*(export\s+)?{KNOB}\s*=", line)]
    assert assigned == [], f".env.example assigns {KNOB}; it may only show the default"
    env_vars = (REPO_ROOT / "docs" / "ENV_VARS.md").read_text().splitlines()
    assert [line for line in env_vars if line.startswith(f"| `{KNOB}` |")] == [
        line for line in env_vars if line.startswith(f"| `{KNOB}` | `{default}` |")
    ]
    assert any(line.startswith(f"| `{KNOB}` | `{default}` |") for line in env_vars)
    spec = (REPO_ROOT / "docs" / "specs" / "device-configuration.md").read_text()
    assert f"| `{KNOB}` (compose, `execution`) | `{default}` |" in spec
