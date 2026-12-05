"""Pins for the isolated extra stack (`make stack-up`, `make stack-down`; the
"A second stack" section of docs/specs/DEVELOPMENT.md).

An extra stack runs beside the one on ports 80 and 443: its own compose project
(STACK), its own host ports (STACK_PORT_BASE added to every default port), its
own volumes and networks, and a teardown that removes exactly that project. The
name is typed by a person, so a mistyped STACK could be another project's (the
seeded gate stack's, a lab's); the stack targets therefore act only on a project
whose every container, volume, and network carries the `herd.extra-stack=true`
label docker-compose.stack.yml adds, or on one that has none yet. These tests pin,
without a stack and without a Docker daemon:

- docker-compose.stack.yml (the marker) names every service, volume, and network
  of the stack's files and adds only the label (and each service's own logging
  block), so the stack it starts runs exactly what the gate stack runs;
- scripts/extra_stack.sh's `owned` and `gone` checks, against a STUB `docker`;
- the Makefile's STACK mode through real `make` in a scratch copy of the
  checkout with that stub on PATH and DOCKER_HOST pointed at a dead socket: the
  port table for every base, the exported project, files, and harness URLs
  beating the environment and the command line, the refusals (a malformed name or
  base, a project the marker does not cover) before any compose call, and the
  exact compose calls of stack-up and stack-down;
- the base-to-port mapping covers every port the stack's files publish (the
  table in tests/unit/test_compose_ports.py), and every default is under 10000,
  which is what makes stacks on different bases disjoint.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from tests.unit.test_compose_capacity import EXPECTED_LOGGING
from tests.unit.test_compose_ports import PUBLISHED_PORTS

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
MARKER = REPO_ROOT / "docker-compose.stack.yml"
OWNER_SCRIPT = REPO_ROOT / "scripts" / "extra_stack.sh"
SCRIPTS = ("check_gateway_ports_free.sh", "make_certs.sh", "extra_stack.sh")
LABEL = "herd.extra-stack"
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
REAL_DOCKER = shutil.which("docker")
HAS_MAKE = shutil.which("make") is not None
BOUND = "192.0.2.10"  # TEST-NET-1, never a real host
BASES = (10000, 20000, 30000, 40000, 50000)

# Everything that steers make's view of a stack. A shell or a parent make must not
# leak any of them into a test.
LEAKY_ENV = (
    "COMPOSE_PROJECT_NAME",
    "COMPOSE_FILE",
    "STACK",
    "STACK_PORT_BASE",
    "HERD_GATE_PROJECT",
    "HERD_GATEWAY_BIND",
    "HERD_GATEWAY_HOST",
    "HERD_GATEWAY_HTTP_PORT",
    "HERD_GATEWAY_HTTPS_PORT",
    "HERD_GATEWAY_DASHBOARD_PORT",
    "POSTGRES_PORT",
    "HERD_NATS_PORT",
    "HERD_NATS_MONITOR_PORT",
    "HERD_SELENIUM_PORT",
    "HERD_SELENIUM_VNC_PORT",
    "HERD_BASE_URL",
    "E2E_HOST_BASE_URL",
    "NATS_URL_HOST",
    "SELENIUM_HUB",
    "CORS_ORIGINS",
    "HERD_E2E_ARTIFACT_DIR",
    "MAKEFLAGS",
    "MFLAGS",
)


def _compose_available() -> bool:
    if REAL_DOCKER is None:
        return False
    probe = subprocess.run([REAL_DOCKER, "compose", "version"], capture_output=True, timeout=30)
    return probe.returncode == 0


HAS_COMPOSE = _compose_available()


def _makefile_value(name: str) -> str:
    lines = [x for x in MAKEFILE.read_text().splitlines() if x.startswith(f"{name} := ")]
    assert len(lines) == 1, (name, lines)
    return lines[0].split(" := ", 1)[1]


def _stack_files() -> list[str]:
    files = _makefile_value("TEST_STACK_COMPOSE_FILE").split(":")
    assert _makefile_value("STACK_COMPOSE_FILE") == (
        "$(TEST_STACK_COMPOSE_FILE):docker-compose.stack.yml"
    )
    return [*files, "docker-compose.stack.yml"]


# -- the marker file ----------------------------------------------------------


def _render(files: list[str], tmp_path: Path) -> dict:
    env_file = tmp_path / "empty.env"
    env_file.write_text("")
    args = [arg for f in files for arg in ("-f", str(REPO_ROOT / f))]
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(env_file),
            "-p",
            "herd-marker-test",
            *args,
            "--profile",
            "e2e",
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", str(tmp_path)),
            "DOCKER_HOST": DEAD_DOCKER_HOST,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _marker() -> dict:
    return yaml.safe_load(MARKER.read_text())


def test_the_marker_adds_only_the_label_and_each_services_logging():
    marker = _marker()
    for name, service in marker["services"].items():
        assert service == {"logging": EXPECTED_LOGGING, "labels": {LABEL: "true"}}, name
    for section in ("volumes", "networks"):
        for name, spec in marker[section].items():
            assert spec == {"labels": {LABEL: "true"}}, (section, name)
    assert set(marker) == {
        "x-logging",
        "x-extra-stack-label",
        "x-extra-stack-service",
        "services",
        "volumes",
        "networks",
    }


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
def test_the_marker_names_every_service_volume_and_network_of_the_stack(tmp_path):
    """Rendered with the e2e profile, so Selenium counts: a service the stack's
    files gain later without a marker entry would start unlabelled, and the stack
    targets would then refuse the stack they started."""
    without = _render(_stack_files()[:-1], tmp_path)
    marker = _marker()
    assert set(marker["services"]) == set(without["services"])
    assert set(marker["volumes"]) == set(without.get("volumes", {}))
    assert set(marker["networks"]) == set(without.get("networks", {})) - {"default"}


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
def test_the_marked_stack_runs_exactly_what_the_test_stack_runs(tmp_path):
    """Every service, volume, and network of the rendered extra stack carries the
    label, and removing it (and the marker file's own `x-` anchors, which compose
    keeps at the top level and nothing reads) leaves the configuration of the three
    files without the marker, unchanged."""
    files = _stack_files()
    marked = _render(files, tmp_path)
    plain = _render(files[:-1], tmp_path)
    for key in ("x-extra-stack-label", "x-extra-stack-service"):
        marked.pop(key)
    for section in ("services", "volumes", "networks"):
        for name, spec in marked[section].items():
            if section == "networks" and name == "default":
                continue
            labels = spec.get("labels") or {}
            assert labels.get(LABEL) == "true", (section, name)
            del labels[LABEL]
            if not labels:
                spec.pop("labels")
    assert marked == plain


# -- scripts/extra_stack.sh -----------------------------------------------------


def _stub_docker(
    tmp_path: Path,
    *,
    containers: list[tuple[str, str, str]] = (),
    volumes: list[tuple[str, str, str]] = (),
    networks: list[tuple[str, str, str]] = (),
    publish: dict[str, list[tuple[str, str]]] | None = None,
    fail: str | None = None,
    down_clears: bool = True,
):
    """A fake `docker`. containers are (project, name, label value), filtered by
    the project label the caller asks about, as Docker filters; volumes and
    networks are (name, project label, label value), all listed, as Docker lists
    them. `docker ps --filter publish=<port>` answers from `publish` (port to
    (project, name)). `docker compose config` prints `name: $COMPOSE_PROJECT_NAME`,
    so a test sees the project make exported. A `compose ... down` empties the
    three lists unless down_clears is false. `fail` names a subcommand (ps,
    volume, network) that exits 1. Every call is recorded in calls.log."""
    stub_dir = tmp_path / "stub"
    bin_dir = stub_dir / "bin"
    bin_dir.mkdir(parents=True)
    (stub_dir / "containers").write_text("".join(f"{p}|{n}|{v}\n" for p, n, v in containers))
    (stub_dir / "volumes").write_text("".join(f"{n}|{p}|{v}\n" for n, p, v in volumes))
    (stub_dir / "networks").write_text("".join(f"{n}|{p}|{v}\n" for n, p, v in networks))
    for port, rows in (publish or {}).items():
        (stub_dir / f"publish-{port}").write_text("".join(f"{p}|{n}|\n" for p, n in rows))
    clear = ': > "$d/containers"; : > "$d/volumes"; : > "$d/networks"' if down_clears else ":"
    stub = bin_dir / "docker"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            d="{stub_dir}"
            echo "$*" >> "$d/calls.log"
            [ "$1" = "{fail or "none"}" ] && exit 1
            case "$1" in
                ps)
                    for arg in "$@"; do
                        case "$arg" in
                            publish=*)
                                f="$d/publish-${{arg#publish=}}"
                                [ -f "$f" ] && cat "$f"
                                exit 0
                                ;;
                            label=com.docker.compose.project=*)
                                project="${{arg#label=com.docker.compose.project=}}"
                                ;;
                        esac
                    done
                    while IFS='|' read -r p n v; do
                        [ "$p" = "$project" ] && echo "$n|$v"
                    done < "$d/containers"
                    exit 0
                    ;;
                volume) cat "$d/volumes"; exit 0 ;;
                network) cat "$d/networks"; exit 0 ;;
                compose)
                    case " $* " in
                        *" config "*) echo "name: $COMPOSE_PROJECT_NAME"; exit 0 ;;
                        *" down "*) {clear} ;;
                    esac
                    exit 0
                    ;;
            esac
            exit 0
            """
        )
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if k not in LEAKY_ENV}
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    return env, stub_dir / "calls.log"


def _calls(calls: Path) -> list[str]:
    return calls.read_text().splitlines() if calls.exists() else []


def _owner(env, *args) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(OWNER_SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30
    )


MARKED = "true"


@pytest.mark.parametrize(
    ("objects", "rc", "named"),
    [
        ({}, 0, None),
        (
            {
                "containers": [("herd-x", "herd-x-traefik-1", MARKED)],
                "volumes": [("herd-x_postgres-data", "herd-x", MARKED)],
                "networks": [("herd-x_herd-net", "herd-x", MARKED)],
            },
            0,
            None,
        ),
        ({"containers": [("herd-x", "herd-x-auth-1", "")]}, 1, "container herd-x-auth-1"),
        ({"containers": [("herd-x", "herd-x-auth-1", "false")]}, 1, "container herd-x-auth-1"),
        (
            {
                "containers": [
                    ("herd-x", "herd-x-traefik-1", MARKED),
                    ("herd-x", "herd-x-selenium-1", ""),
                ]
            },
            1,
            "container herd-x-selenium-1",
        ),
        ({"volumes": [("herd-x_postgres-data", "herd-x", "")]}, 1, "volume herd-x_postgres-data"),
        ({"volumes": [("herd-x_postgres-data", "", "")]}, 1, "volume herd-x_postgres-data"),
        ({"volumes": [("renamed-data", "herd-x", "")]}, 1, "volume renamed-data"),
        ({"networks": [("herd-x_herd-net", "herd-x", "")]}, 1, "network herd-x_herd-net"),
        ({"networks": [("herd-x_default", "", "")]}, 1, "network herd-x_default"),
        # Another project's objects are not this project's, whatever they carry.
        (
            {
                "containers": [("herd-x2", "herd-x2-auth-1", "")],
                "volumes": [
                    ("herd-x2_postgres-data", "herd-x2", ""),
                    ("herd-public-gate_postgres-data", "herd-public-gate", ""),
                    ("herd-xpostgres", "", ""),
                ],
                "networks": [("herd-x-net", "", ""), ("bridge", "", "")],
            },
            0,
            None,
        ),
    ],
)
def test_owned_accepts_only_a_fully_marked_or_empty_project(tmp_path, objects, rc, named):
    env, _ = _stub_docker(tmp_path, **objects)
    result = _owner(env, "owned", "herd-x")
    assert result.returncode == rc, result.stdout + result.stderr
    if named is None:
        assert result.stdout == ""
    else:
        assert result.stdout.count("\n") == 1, result.stdout
        assert result.stdout.startswith("Refusing to act on compose project herd-x: its ")
        assert f"its {named} has no {LABEL}=true label" in result.stdout


@pytest.mark.parametrize("failing", ["ps", "volume", "network"])
@pytest.mark.parametrize("mode", ["owned", "gone"])
def test_docker_that_cannot_answer_is_a_distinct_failure(tmp_path, failing, mode):
    env, _ = _stub_docker(tmp_path, fail=failing)
    result = _owner(env, mode, "herd-x")
    assert result.returncode == 2
    assert "Could not ask Docker" in result.stderr


def test_gone_lists_every_leftover_and_fails(tmp_path):
    env, _ = _stub_docker(
        tmp_path,
        containers=[("herd-x", "herd-x-selenium-1", MARKED)],
        volumes=[("herd-x_postgres-data", "herd-x", MARKED), ("other_v", "other", "")],
        networks=[("herd-x_herd-net", "herd-x", MARKED)],
    )
    result = _owner(env, "gone", "herd-x")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "Left behind by compose project herd-x: container herd-x-selenium-1",
        "Left behind by compose project herd-x: volume herd-x_postgres-data",
        "Left behind by compose project herd-x: network herd-x_herd-net",
    ]


def test_gone_is_silent_when_nothing_is_left(tmp_path):
    env, _ = _stub_docker(tmp_path, volumes=[("other_v", "other", "")])
    result = _owner(env, "gone", "herd-x")
    assert result.returncode == 0 and result.stdout == ""


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("owned",),
        ("check", "herd-x"),
        ("owned", "herd-x", "extra"),
        ("owned", ""),
        ("owned", "Herd"),
        ("owned", "-x"),
        ("owned", "_x"),
        ("owned", "a b"),
        ("owned", "a.b"),
        ("owned", "a/b"),
        ("gone", "x;y"),
    ],
)
def test_a_malformed_call_is_a_usage_error_that_asks_docker_nothing(tmp_path, args):
    env, calls = _stub_docker(tmp_path)
    result = _owner(env, *args)
    assert result.returncode == 2
    assert result.stderr
    assert _calls(calls) == []


@pytest.mark.parametrize("name", ["a", "0a", "herd-x_1", "herd-public-gate"])
def test_a_compose_project_name_is_accepted(tmp_path, name):
    env, _ = _stub_docker(tmp_path)
    assert _owner(env, "owned", name).returncode == 0


# -- the Makefile's STACK mode ------------------------------------------------


def _checkout(tmp_path: Path, dotenv: str | None = None) -> Path:
    root = tmp_path / "herd-wt"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    for name in SCRIPTS:
        shutil.copy2(REPO_ROOT / "scripts" / name, root / "scripts" / name)
    if dotenv is not None:
        (root / ".env").write_text(dotenv)
    return root


def _make(root: Path, env, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "-s", "-C", str(root), *args],
        env={**env, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )


PRINTED = (
    "HERD_GATEWAY_HTTP_PORT",
    "HERD_GATEWAY_HTTPS_PORT",
    "HERD_GATEWAY_DASHBOARD_PORT",
    "POSTGRES_PORT",
    "HERD_NATS_PORT",
    "HERD_NATS_MONITOR_PORT",
    "HERD_SELENIUM_PORT",
    "HERD_SELENIUM_VNC_PORT",
    "COMPOSE_PROJECT_NAME",
    "COMPOSE_FILE",
    "HERD_BASE_URL",
    "E2E_HOST_BASE_URL",
    "NATS_URL_HOST",
    "SELENIUM_HUB",
    "CORS_ORIGINS",
    "HERD_E2E_ARTIFACT_DIR",
)


def _recipe_environment(root: Path, env, *args: str) -> dict[str, str]:
    """The environment a recipe of the checkout's Makefile sees, plus the make-level
    GATEWAY_URL and POSTGRES_HOST_PORT, from a scratch target in a second makefile."""
    (root / "print.mk").write_text(
        "_test-print:\n"
        + "".join(f"\t@echo '{name}='\"$${name}\"\n" for name in PRINTED)
        + "\t@echo 'GATEWAY_URL=$(GATEWAY_URL)'\n"
        + "\t@echo 'POSTGRES_HOST_PORT=$(POSTGRES_HOST_PORT)'\n"
    )
    result = _make(root, env, "-f", "Makefile", "-f", "print.mk", *args, "_test-print")
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def _stack_files_value() -> str:
    return ":".join(_stack_files())


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("base", BASES)
def test_stack_mode_moves_every_port_by_its_base_and_addresses_the_stack(tmp_path, base):
    """A `.env` that names other ports (and the wired bind) is overruled for every
    port; the bind is kept, so the stack is served on the same address."""
    root = _checkout(
        tmp_path,
        dotenv=(
            f"HERD_GATEWAY_BIND={BOUND}\nHERD_GATEWAY_HTTPS_PORT=443\nPOSTGRES_PORT=5433\n"
            "HERD_NATS_PORT=4222\nCOMPOSE_PROJECT_NAME=herd-public-gate\n"
        ),
    )
    env, _ = _stub_docker(tmp_path)
    seen = _recipe_environment(root, env, "STACK=herd-x", f"STACK_PORT_BASE={base}")
    url = f"https://{BOUND}:{base + 443}"
    assert seen == {
        "HERD_GATEWAY_HTTP_PORT": str(base + 80),
        "HERD_GATEWAY_HTTPS_PORT": str(base + 443),
        "HERD_GATEWAY_DASHBOARD_PORT": str(base + 8080),
        "POSTGRES_PORT": str(base + 5433),
        "HERD_NATS_PORT": str(base + 4222),
        "HERD_NATS_MONITOR_PORT": str(base + 8222),
        "HERD_SELENIUM_PORT": str(base + 4444),
        "HERD_SELENIUM_VNC_PORT": str(base + 7900),
        "COMPOSE_PROJECT_NAME": "herd-x",
        "COMPOSE_FILE": _stack_files_value(),
        "HERD_BASE_URL": f"{url}/api",
        "E2E_HOST_BASE_URL": url,
        "NATS_URL_HOST": f"nats://localhost:{base + 4222}",
        "SELENIUM_HUB": f"http://localhost:{base + 4444}/wd/hub",
        "CORS_ORIGINS": url,
        "HERD_E2E_ARTIFACT_DIR": f"{os.environ.get('TMPDIR') or '/tmp'}/herd-e2e-artifacts-herd-x",
        "GATEWAY_URL": url,
        "POSTGRES_HOST_PORT": str(base + 5433),
    }


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_the_environment_and_the_command_line_cannot_redirect_a_stack(tmp_path):
    """The 2026-08-26 incident class: a leaked COMPOSE_PROJECT_NAME (or file list,
    or harness URL) must not send a STACK target to another project."""
    root = _checkout(tmp_path)
    env, _ = _stub_docker(tmp_path)
    env.update(
        COMPOSE_PROJECT_NAME="herd-public-gate",
        COMPOSE_FILE="docker-compose.yml",
        HERD_BASE_URL="https://elsewhere/api",
        E2E_HOST_BASE_URL="https://elsewhere",
        NATS_URL_HOST="nats://elsewhere:4222",
        SELENIUM_HUB="http://elsewhere:4444/wd/hub",
        HERD_GATEWAY_HTTPS_PORT="443",
    )
    seen = _recipe_environment(
        root,
        env,
        "STACK=herd-x",
        "STACK_PORT_BASE=20000",
        "COMPOSE_PROJECT_NAME=herd-public-gate",
        "COMPOSE_FILE=docker-compose.yml",
        "HERD_GATEWAY_HTTPS_PORT=443",
        "POSTGRES_PORT=5433",
    )
    assert seen["COMPOSE_PROJECT_NAME"] == "herd-x"
    assert seen["COMPOSE_FILE"] == _stack_files_value()
    assert seen["HERD_GATEWAY_HTTPS_PORT"] == "20443"
    assert seen["POSTGRES_PORT"] == "25433"
    assert seen["HERD_BASE_URL"] == "https://localhost:20443/api"
    assert seen["E2E_HOST_BASE_URL"] == "https://localhost:20443"
    assert seen["NATS_URL_HOST"] == "nats://localhost:24222"
    assert seen["SELENIUM_HUB"] == "http://localhost:24444/wd/hub"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_without_stack_nothing_is_exported_for_a_stack(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    seen = _recipe_environment(root, env)
    assert seen["COMPOSE_PROJECT_NAME"] == seen["COMPOSE_FILE"] == ""
    assert seen["CORS_ORIGINS"] == seen["HERD_E2E_ARTIFACT_DIR"] == ""
    assert seen["HERD_GATEWAY_HTTPS_PORT"] == ""
    assert seen["GATEWAY_URL"] == "https://localhost"
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("STACK=Herd", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=-x", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=_x", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=a b", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=a.b", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=a/b", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=a'b", "STACK_PORT_BASE=10000"), "STACK must be a compose project name"),
        (("STACK=herd-x",), "STACK_PORT_BASE must be one of"),
        (("STACK=herd-x", "STACK_PORT_BASE=0"), "STACK_PORT_BASE must be one of"),
        (("STACK=herd-x", "STACK_PORT_BASE=10001"), "STACK_PORT_BASE must be one of"),
        (("STACK=herd-x", "STACK_PORT_BASE=60000"), "STACK_PORT_BASE must be one of"),
        (("STACK=herd-x", "STACK_PORT_BASE=10000 20000"), "STACK_PORT_BASE must be one of"),
        (("STACK=herd-x", "STACK_PORT_BASE=1e4"), "STACK_PORT_BASE must be one of"),
    ],
)
@pytest.mark.parametrize("target", ["gateway-url", "stack-up", "stack-down"])
def test_a_malformed_stack_is_refused_before_docker_is_asked(tmp_path, target, args, message):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    result = _make(root, env, *args, target)
    assert result.returncode != 0
    assert message in result.stderr
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("target", ["stack-up", "stack-down"])
@pytest.mark.parametrize("args", [(), ("STACK_PORT_BASE=10000",), ("STACK=",)])
def test_the_stack_targets_need_a_stack(tmp_path, target, args):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    result = _make(root, env, *args, target)
    assert result.returncode != 0
    assert "stack-up and stack-down need STACK=<compose project>" in result.stderr
    assert _calls(calls) == []


FOREIGN = {
    "containers": [
        ("herd-public-gate", "herd-public-gate-traefik-1", ""),
        ("herd-public-gate", "herd-public-gate-postgres-1", ""),
    ],
    "volumes": [("herd-public-gate_postgres-data", "herd-public-gate", "")],
}


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    "target", ["stack-up", "stack-down", "gateway-url", "down", "test-contract", "logs"]
)
def test_a_project_stack_up_did_not_start_is_never_acted_on(tmp_path, target):
    """STACK naming the seeded gate stack: every target, not only the stack ones,
    stops before any compose call (a bare `docker compose down` under STACK would
    otherwise take down the gate stack)."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path, **FOREIGN)
    result = _make(root, env, "STACK=herd-public-gate", "STACK_PORT_BASE=10000", target)
    assert result.returncode != 0
    assert "Refusing to act on compose project herd-public-gate" in result.stderr
    assert not [c for c in _calls(calls) if c.startswith("compose")], _calls(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_docker_that_cannot_answer_refuses_a_stack(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path, fail="ps")
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode != 0
    assert "Could not ask Docker" in result.stderr
    assert not [c for c in _calls(calls) if c.startswith("compose")]


STACK_COMPOSE_CALL = (
    "compose -p herd-x -f docker-compose.yml -f docker-compose.override.yml "
    "-f docker-compose.ai-mock.yml -f docker-compose.stack.yml"
)


def _compose_calls(calls: Path) -> list[str]:
    return [c for c in _calls(calls) if c.startswith("compose") and " config" not in c]


def _asked_ports(calls: Path) -> list[str]:
    return sorted(c.split("publish=")[1].split()[0] for c in _calls(calls) if "publish=" in c)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    "objects",
    [
        {},
        {"containers": [("herd-x", "herd-x-traefik-1", MARKED)]},
    ],
)
def test_stack_up_starts_the_marked_stack_beside_a_gate_on_80_and_443(tmp_path, objects):
    """A fresh project, or one stack-up already started (a rerun), starts with the
    four files on its own ports while the gate stack holds 80 and 443."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    gate = [("herd-public-gate", "herd-public-gate-traefik-1")]
    env, calls = _stub_docker(tmp_path, publish={"80": gate, "443": gate}, **objects)
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-up")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _asked_ports(calls) == ["10080", "10443"]
    assert _compose_calls(calls) == [
        f"{STACK_COMPOSE_CALL} up -d --build --wait --wait-timeout 600"
    ]
    assert f"extra stack herd-x is up at https://{BOUND}:10443" in result.stdout
    assert (root / "infra" / "traefik" / "certs" / "server.key").is_file()


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_up_is_refused_while_another_stack_holds_its_ports(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path, publish={"20443": [("herd-y", "herd-y-traefik-1")]})
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", "stack-up")
    assert result.returncode != 0
    assert "another stack already publishes host port 20080 or 20443." in result.stdout
    assert "Held by compose project herd-y" in result.stdout
    assert _compose_calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_down_removes_exactly_the_project_and_proves_it(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path,
        containers=[
            ("herd-x", "herd-x-traefik-1", MARKED),
            ("herd-x", "herd-x-selenium-1", MARKED),
        ],
        volumes=[("herd-x_postgres-data", "herd-x", MARKED)],
        networks=[("herd-x_herd-net", "herd-x", MARKED)],
    )
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _compose_calls(calls) == [
        f"{STACK_COMPOSE_CALL} --profile e2e down -v --remove-orphans --rmi local"
    ]
    assert "extra stack herd-x removed: no container, volume, or network of it is left" in (
        result.stdout
    )


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_down_fails_when_something_of_the_stack_is_left(tmp_path):
    root = _checkout(tmp_path)
    env, _ = _stub_docker(
        tmp_path, volumes=[("herd-x_postgres-data", "herd-x", MARKED)], down_clears=False
    )
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode != 0
    assert "Left behind by compose project herd-x: volume herd-x_postgres-data" in result.stdout
    assert "removed" not in result.stdout


def _rule(target: str) -> tuple[list[str], list[str]]:
    lines = MAKEFILE.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.startswith(f"{target}:"):
            recipe = []
            for body in lines[i + 1 :]:
                if not body.startswith("\t"):
                    break
                recipe.append(body)
            return line[len(target) + 1 :].split("##")[0].split(), recipe
    raise AssertionError(f"no rule for {target}")


def test_every_compose_call_of_the_stack_targets_names_the_project_and_files():
    definition = _makefile_value("STACK_COMPOSE")
    assert definition == (
        "docker compose -p $(STACK) $(foreach f,$(subst :, ,$(STACK_COMPOSE_FILE)),-f $(f))"
    )
    for target in ("stack-up", "stack-down"):
        _, recipe = _rule(target)
        text = "\n".join(recipe)
        assert "docker compose" not in text and "COMPOSE_PROJECT_NAME" not in text, target
        assert sum("$(STACK_COMPOSE)" in line for line in recipe) == 1, target
        assert not any(line.lstrip("\t").startswith("-") for line in recipe), target
    prereqs, _ = _rule("stack-up")
    assert prereqs[0] == "_assert-gateway-ports-free", prereqs


# -- the base-to-port mapping ---------------------------------------------------


def _stack_port_map() -> dict[str, int]:
    """Variable to default port, read from the Makefile's STACK_PORTS list and the
    `override VAR := $(word N,$(STACK_PORTS))` lines."""
    defaults = re.fullmatch(
        r"\$\(foreach p,([0-9 ]+),\$\(shell echo \$\$\(\(\$\(STACK_PORT_BASE\) \+ \$\(p\)\)\)\)\)",
        _makefile_value("STACK_PORTS"),
    )
    assert defaults, _makefile_value("STACK_PORTS")
    ports = [int(p) for p in defaults.group(1).split()]
    mapping = {}
    for line in MAKEFILE.read_text().splitlines():
        match = re.fullmatch(r"override (\w+) := \$\(word (\d+),\$\(STACK_PORTS\)\)", line)
        if match:
            mapping[match.group(1)] = ports[int(match.group(2)) - 1]
    assert len(mapping) == len(ports)
    return mapping


def test_the_base_moves_every_port_the_stacks_files_publish():
    """The mapping names each port variable of the four files exactly once, with
    that variable's default; a port added to the stack's files without a STACK
    mapping would keep its default on every extra stack and collide."""
    files = set(_stack_files())
    published = {
        var: default for (path, _, _), (_, var, default) in PUBLISHED_PORTS.items() if path in files
    }
    assert _stack_port_map() == published


def test_every_default_port_is_under_the_smallest_base_so_stacks_are_disjoint():
    """With every default d < 10000 and bases multiples of 10000, base + d lies in
    [base, base + 10000): two bases give disjoint port sets, and none meets a
    default; the largest base still fits under 65536."""
    defaults = list(_stack_port_map().values())
    bases = [int(b) for b in _makefile_value("STACK_PORT_BASES").split()]
    assert tuple(bases) == BASES
    assert all(0 < d < 10000 for d in defaults), defaults
    assert all(b % 10000 == 0 for b in bases)
    assert max(bases) + max(defaults) <= 65535
    every = [b + d for b in (0, *bases) for d in defaults]
    assert len(every) == len(set(every))
