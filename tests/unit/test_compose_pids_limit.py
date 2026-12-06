"""Compose pin for the execution container's process limit (issue #1747, CFG-SBX-4).

RLIMIT_NPROC, which the driver sandbox used to set to 1024 on every driver child, is
counted by the kernel per user id across the whole host, so load in other stacks and
host logins failed drivers. Its default is now 0 (off), and the bound on a runaway
driver is the execution container's cgroup process limit, `pids_limit` on the
`execution` service in `docker-compose.yml`, written `${EXECUTION_PIDS_LIMIT:-1024}`.
`EXECUTION_PIDS_LIMIT` is a compose-level knob, not a Settings field, so
`test_compose_settings_wiring.py` cannot see it; this file pins it the way
`test_compose_ports.py` pins `HERD_GATEWAY_BIND`.

What is checked:

- the text: the base file's `execution` service carries `pids_limit` exactly as
  `${EXECUTION_PIDS_LIMIT:-<default>}` and no `deploy.resources.limits.pids` (the other
  spelling), and no other service of any compose file names the knob or sets either
  spelling on `execution` (a later file would replace the base value);
- the rendering (`docker compose config`, which needs no daemon): every compose-file
  combination the Makefile runs (`test_compose_ports.COMBINATIONS`) renders the
  default on `execution` and no process limit on any other service, and a set
  `EXECUTION_PIDS_LIMIT` moves the rendered value;
- the documents: `.env.example`, `docs/ENV_VARS.md`, and the settings table of
  `docs/specs/device-configuration.md` state the compose default.

Limits: not seen are a value an operator sets in `.env`, a compose file passed with
`-f` from outside the repository, and whether the Docker daemon applies the limit (it
needs the cgroup `pids` controller; `docker info` shows `PidsLimit`). The size of the
default is not judged here; its arithmetic is in CFG-SBX-4.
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
    assert services["execution"]["environment"]["DRIVER_RLIMIT_NPROC"] == (
        "${DRIVER_RLIMIT_NPROC:-0}"
    )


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
                problems.append(f"{path.name}: execution sets {_pids_spellings(spec)}")
            if KNOB in json.dumps(spec, default=str):
                problems.append(f"{path.name}: service {name} names {KNOB}")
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
    assert set(limits.values()) == {None}, label
    assert rendered["execution"]["environment"]["DRIVER_RLIMIT_NPROC"] == "0", label


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize("value", ["300", "4096"])
def test_the_knob_moves_the_rendered_limit(tmp_path, value):
    label, directory, files, e2e = _REPO_COMBINATIONS[0]
    assert label == "prod"
    rendered = _render(directory, _args(files, e2e), tmp_path, {KNOB: value})["services"]
    assert rendered["execution"]["pids_limit"] == int(value)


def test_the_docs_and_env_example_state_the_compose_default():
    default = _default()
    env_example = (REPO_ROOT / ".env.example").read_text().splitlines()
    assert f"# {KNOB}={default}" in env_example
    env_vars = (REPO_ROOT / "docs" / "ENV_VARS.md").read_text().splitlines()
    assert [line for line in env_vars if line.startswith(f"| `{KNOB}` |")] == [
        line for line in env_vars if line.startswith(f"| `{KNOB}` | `{default}` |")
    ]
    assert any(line.startswith(f"| `{KNOB}` | `{default}` |") for line in env_vars)
    spec = (REPO_ROOT / "docs" / "specs" / "device-configuration.md").read_text()
    assert f"| `{KNOB}` (compose, `execution`) | `{default}` |" in spec
