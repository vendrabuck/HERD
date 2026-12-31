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
  of the stack's files and adds only the label (on every image a service builds
  too), each service's own logging block, and a gateway port list without the
  plain-HTTP entry, so the stack it starts runs exactly what the gate stack runs
  but for that one port;
- scripts/extra_stack.sh's `owned`, `gone`, and `rmi`, against a STUB `docker`
  that answers as Docker does (`docker ps` lists stopped containers only with
  `-a`; image label filters are ANDed);
- the Makefile's STACK mode through real `make` in a scratch copy of the
  checkout with that stub on PATH and DOCKER_HOST pointed at a dead socket: the
  port table for every base, the exported project, files, and harness URLs
  beating the environment, the command line, and --eval, the refusals (a malformed
  name or base, a goal not in STACK_TARGETS, a project the marker does not cover, a
  blank STACK given in any form, a MAKECMDGOALS make did not set, an --eval) before
  any compose call, the exact calls of stack-up and stack-down, `make logs`
  following the stack's own project or stopping, never another (issue #1745), and,
  over EVERY target the Makefile defines, that none makes a state-changing docker or
  compose call, nor a compose read, outside the stack's project;
- `.env` lines in every shape compose reads give the URL make derives the port
  compose publishes (against real `docker compose config`);
- the base-to-port mapping covers every port the stack's files publish (the
  table in tests/unit/test_compose_ports.py), and every default is under 10000,
  which is what makes stacks on different bases disjoint; the OIDC test lab
  registers each base's callback;
- no stack suite probes a loopback port at a literal number.
"""

from __future__ import annotations

import ast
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
from tests.unit.test_compose_ports import PUBLISHED_PORTS, _effective_entries, _load_compose_text

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
MARKER = REPO_ROOT / "docker-compose.stack.yml"
OWNER_SCRIPT = REPO_ROOT / "scripts" / "extra_stack.sh"
SCRIPTS = (
    "check_gateway_ports_free.sh",
    "make_certs.sh",
    "extra_stack.sh",
    "check_init_files_readable.sh",
)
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
    "SEED_BASE_URL",
    "E2E_BASE_URL",
    "MANUAL_SHOTS_ARGS",
    "SEED_MANUAL_ARGS",
    "MAKEFLAGS",
    "MFLAGS",
    "MAKELEVEL",
)


def _compose_available() -> bool:
    if REAL_DOCKER is None:
        return False
    probe = subprocess.run([REAL_DOCKER, "compose", "version"], capture_output=True, timeout=30)
    return probe.returncode == 0


HAS_COMPOSE = _compose_available()


def _makefile_value(name: str) -> str:
    """The value of `NAME := ...` (or `override NAME := ...`), continuation lines
    joined."""
    lines = MAKEFILE.read_text().splitlines()
    found = []
    for i, line in enumerate(lines):
        if line.removeprefix("override ").startswith(f"{name} := "):
            value = line.removeprefix("override ").split(" := ", 1)[1]
            while value.endswith("\\"):
                i += 1
                value = value[:-1].rstrip() + " " + lines[i].strip()
            found.append(value)
    assert len(found) == 1, (name, found)
    return found[0]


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
    return _load_compose_text(MARKER.read_text())


# The services of the stack's files that build an image (the rest run a pulled
# image), checked against the rendered files below.
BUILT_SERVICES = frozenset(
    "config restarter auth inventory reservations integration secrets acl user-profile "
    "notifications cabling execution ai-orchestrator frontend ai-mock".split()
)


def test_the_marker_adds_only_the_label_and_each_services_logging():
    """Every service gets the label and its own logging block; a service that
    builds an image also labels the image (`build: labels:`); the gateway also gets
    its port list without the plain-HTTP entry (pinned in test_compose_ports.py)."""
    marker = _marker()
    for name, service in marker["services"].items():
        expected = {"logging": EXPECTED_LOGGING, "labels": {LABEL: "true"}}
        if name in BUILT_SERVICES:
            expected["build"] = {"labels": {LABEL: "true"}}
        if name == "traefik":
            expected["ports"] = service.get("ports")
            assert expected["ports"], "the marker no longer replaces the gateway's ports"
        assert service == expected, name
    for section in ("volumes", "networks"):
        for name, spec in marker[section].items():
            assert spec == {"labels": {LABEL: "true"}}, (section, name)
    assert set(marker) == {
        "x-logging",
        "x-extra-stack-label",
        "x-extra-stack-service",
        "x-extra-stack-built-service",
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
    assert {n for n, s in without["services"].items() if "build" in s} == BUILT_SERVICES
    assert set(marker["volumes"]) == set(without.get("volumes", {}))
    assert set(marker["networks"]) == set(without.get("networks", {})) - {"default"}


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
def test_the_marked_stack_runs_exactly_what_the_test_stack_runs(tmp_path):
    """Every service, volume, and network of the rendered extra stack carries the
    label, as does every image a service builds, and removing it (and the marker
    file's own `x-` anchors, which compose keeps at the top level and nothing
    reads) leaves the configuration of the three files without the marker,
    unchanged, but for the gateway's plain-HTTP port, which the marked stack does
    not publish."""
    files = _stack_files()
    marked = _render(files, tmp_path)
    plain = _render(files[:-1], tmp_path)
    for key in ("x-extra-stack-label", "x-extra-stack-service", "x-extra-stack-built-service"):
        marked.pop(key)
    for name, service in marked["services"].items():
        if "build" in service:
            assert service["build"].pop("labels") == {LABEL: "true"}, name
    plain_gateway = plain["services"]["traefik"]["ports"]
    assert [p["target"] for p in plain_gateway] == [80, 443, 8080]
    plain["services"]["traefik"]["ports"] = [p for p in plain_gateway if p["target"] != 80]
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
    containers: list[tuple] = (),
    volumes: list[tuple[str, str, str]] = (),
    networks: list[tuple[str, str, str]] = (),
    images: list[tuple[str, str, str, str]] = (),
    publish: dict[str, list[tuple[str, ...]]] | None = None,
    fail: str | None = None,
    down_clears: bool = True,
):
    """A fake `docker` that answers as Docker does. containers are (project, name,
    label value) or (project, name, label value, "exited"): `docker ps` lists the
    running ones of the project the caller filters on, `docker ps -a` every one.
    volumes and networks are (name, project label, label value), all listed, as
    Docker lists them. images are (id, repository:tag, project label, label value):
    `docker image ls` prints `<id>|<repository:tag>` for those matching EVERY label
    filter (Docker ANDs them), and `docker image rm <ref>` removes the one named by
    reference or id. `docker ps --filter publish=<port>` answers from `publish` (port
    to (project, name[, compose service])) in the guard script's field order
    (`<project>|<name>|<service>|<working dir>`). `docker compose config` prints
    `name: $COMPOSE_PROJECT_NAME`, so a test sees the project make exported, and
    `docker compose ps` lists, after a header line unless quiet (`-q`, `--quiet`),
    the running containers (every one with `-a`, `--all`; `-aq` and `-qa` count as
    both) of that project, or of the one `-p` names. A `compose ... down` empties the
    containers, volumes, and networks (never the images: `down` without `--rmi`
    keeps them) unless down_clears is false. `fail` names a subcommand (ps, volume,
    network, image) that exits 1. Every call is recorded in calls.log as its
    arguments, and in env.log as `<COMPOSE_PROJECT_NAME>|<COMPOSE_FILE>|<arguments>`."""
    stub_dir = tmp_path / "stub"
    bin_dir = stub_dir / "bin"
    bin_dir.mkdir(parents=True)
    rows = [(*c, "running")[:4] for c in containers]
    (stub_dir / "containers").write_text("".join(f"{p}|{n}|{v}|{s}\n" for p, n, v, s in rows))
    (stub_dir / "volumes").write_text("".join(f"{n}|{p}|{v}\n" for n, p, v in volumes))
    (stub_dir / "networks").write_text("".join(f"{n}|{p}|{v}\n" for n, p, v in networks))
    (stub_dir / "images").write_text("".join(f"{i}|{r}|{p}|{v}\n" for i, r, p, v in images))
    for port, held in (publish or {}).items():
        rows = [(*row, "")[:3] for row in held]
        (stub_dir / f"publish-{port}").write_text("".join(f"{p}|{n}|{s}|\n" for p, n, s in rows))
    clear = ': > "$d/containers"; : > "$d/volumes"; : > "$d/networks"' if down_clears else ":"
    stub = bin_dir / "docker"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            d="{stub_dir}"
            echo "$*" >> "$d/calls.log"
            echo "$COMPOSE_PROJECT_NAME|$COMPOSE_FILE|$*" >> "$d/env.log"
            [ "$1" = "{fail or "none"}" ] && exit 1
            case "$1" in
                ps)
                    all=no
                    for arg in "$@"; do
                        case "$arg" in
                            -a|--all) all=yes ;;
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
                    while IFS='|' read -r p n v s; do
                        [ "$p" = "$project" ] || continue
                        [ "$all" = yes ] || [ "$s" = running ] || continue
                        echo "$n|$v"
                    done < "$d/containers"
                    exit 0
                    ;;
                volume) cat "$d/volumes"; exit 0 ;;
                network) cat "$d/networks"; exit 0 ;;
                image)
                    if [ "$2" = rm ]; then
                        ref="$3"
                        grep -v -e "^$ref|" -e "^[^|]*|$ref|" "$d/images" > "$d/images.new"
                        mv "$d/images.new" "$d/images"
                        exit 0
                    fi
                    want_project=""; want_label=""
                    for arg in "$@"; do
                        case "$arg" in
                            label=com.docker.compose.project=*)
                                want_project="${{arg#label=com.docker.compose.project=}}" ;;
                            label=herd.extra-stack=*)
                                want_label="${{arg#label=herd.extra-stack=}}" ;;
                        esac
                    done
                    while IFS='|' read -r i r p v; do
                        [ -n "$want_project" ] && [ "$p" != "$want_project" ] && continue
                        [ -n "$want_label" ] && [ "$v" != "$want_label" ] && continue
                        echo "$i|$r"
                    done < "$d/images"
                    exit 0
                    ;;
                compose)
                    case " $* " in
                        *" config "*) echo "name: $COMPOSE_PROJECT_NAME"; exit 0 ;;
                        *" down "*) {clear} ;;
                        *" ps "*)
                            project="$COMPOSE_PROJECT_NAME"; all=no; quiet=no; prev=""
                            for arg in "$@"; do
                                [ "$prev" = -p ] && project="$arg"
                                case "$arg" in
                                    -a|--all) all=yes ;;
                                    -q|--quiet) quiet=yes ;;
                                    -aq|-qa) all=yes; quiet=yes ;;
                                esac
                                prev="$arg"
                            done
                            [ "$quiet" = yes ] || echo "NAME  IMAGE  SERVICE  STATUS"
                            while IFS='|' read -r p n v s; do
                                [ "$p" = "$project" ] || continue
                                [ "$all" = yes ] || [ "$s" = running ] || continue
                                echo "$n"
                            done < "$d/containers"
                            exit 0
                            ;;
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


def _images_left(calls: Path) -> list[str]:
    return (calls.parent / "images").read_text().splitlines()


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
        # A stopped container is the project's too (`down` removes it).
        (
            {"containers": [("herd-x", "herd-x-auth-1", "", "exited")]},
            1,
            "container herd-x-auth-1",
        ),
        # A project with nothing left but the images it built: a gate's after
        # `make gate-down`, say. Its images are not the extra stack's to remove.
        (
            {"images": [("sha256:aa", "herd-x-auth:latest", "herd-x", "")]},
            1,
            "image herd-x-auth:latest",
        ),
        (
            {
                "images": [
                    ("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED),
                    ("sha256:bb", "<none>:<none>", "herd-x", ""),
                ]
            },
            1,
            "image sha256:bb",
        ),
        (
            {
                "containers": [("herd-x", "herd-x-auth-1", MARKED, "exited")],
                "images": [("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED)],
            },
            0,
            None,
        ),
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
                "images": [("sha256:cc", "herd-x2-auth:latest", "herd-x2", "")],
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


@pytest.mark.parametrize("failing", ["ps", "volume", "network", "image"])
@pytest.mark.parametrize("mode", ["owned", "gone"])
def test_docker_that_cannot_answer_is_a_distinct_failure(tmp_path, failing, mode):
    env, _ = _stub_docker(tmp_path, fail=failing)
    result = _owner(env, mode, "herd-x")
    assert result.returncode == 2
    assert "Could not ask Docker" in result.stderr


def test_gone_lists_every_leftover_and_fails(tmp_path):
    env, _ = _stub_docker(
        tmp_path,
        containers=[("herd-x", "herd-x-selenium-1", MARKED, "exited")],
        volumes=[("herd-x_postgres-data", "herd-x", MARKED), ("other_v", "other", "")],
        networks=[("herd-x_herd-net", "herd-x", MARKED)],
        images=[
            ("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED),
            ("sha256:bb", "herd-x-config:latest", "herd-x", ""),
            ("sha256:cc", "other-auth:latest", "other", MARKED),
        ],
    )
    result = _owner(env, "gone", "herd-x")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "Left behind by compose project herd-x: container herd-x-selenium-1",
        "Left behind by compose project herd-x: volume herd-x_postgres-data",
        "Left behind by compose project herd-x: network herd-x_herd-net",
        "Left behind by compose project herd-x: image herd-x-auth:latest",
        "Left behind by compose project herd-x: image herd-x-config:latest",
    ]


def test_rmi_removes_only_the_images_with_both_labels(tmp_path):
    """The stack's built images go; an image of the project without the marker
    (one a gate or `make up` built under the same name), another project's marked
    image, and a pulled image stay. A dangling marked image is removed by its id."""
    env, calls = _stub_docker(
        tmp_path,
        images=[
            ("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED),
            ("sha256:dd", "<none>:<none>", "herd-x", MARKED),
            ("sha256:bb", "herd-x-config:latest", "herd-x", ""),
            ("sha256:cc", "herd-x2-auth:latest", "herd-x2", MARKED),
            ("sha256:ee", "postgres:16", "", ""),
        ],
    )
    result = _owner(env, "rmi", "herd-x")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [c for c in _calls(calls) if c.startswith("image rm")] == [
        "image rm herd-x-auth:latest",
        "image rm sha256:dd",
    ]
    assert _images_left(calls) == [
        "sha256:bb|herd-x-config:latest|herd-x|",
        "sha256:cc|herd-x2-auth:latest|herd-x2|true",
        "sha256:ee|postgres:16||",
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
        ("rmi",),
        ("rmi", "a b"),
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
    # The start targets also check the Postgres init file (issue #2117).
    init_sql = root / "infra" / "postgres" / "init.sql"
    init_sql.parent.mkdir(parents=True)
    init_sql.write_text("SELECT 1;\n")
    init_sql.chmod(0o644)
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
    "SEED_BASE_URL",
    "E2E_BASE_URL",
)


def _recipe_environment(root: Path, env, *args: str) -> dict[str, str]:
    """The environment a recipe of the checkout's Makefile sees, plus the make-level
    HERD_LOAD_RESULTS_DIR, GATEWAY_URL, and POSTGRES_HOST_PORT, from a scratch target
    in a second makefile.
    The scratch target runs as a prerequisite of `gateway-url` (a goal STACK
    allows), so the goal list make judges is the Makefile's own."""
    (root / "print.mk").write_text(
        "gateway-url: _test-print\n_test-print:\n"
        + "".join(f"\t@echo '{name}='\"$${name}\"\n" for name in PRINTED)
        + "\t@echo 'HERD_LOAD_RESULTS_DIR=$(HERD_LOAD_RESULTS_DIR)'\n"
        + "\t@echo 'GATEWAY_URL=$(GATEWAY_URL)'\n"
        + "\t@echo 'POSTGRES_HOST_PORT=$(POSTGRES_HOST_PORT)'\n"
    )
    result = _make(root, env, "-f", "Makefile", "-f", "print.mk", *args, "gateway-url")
    assert result.returncode == 0, result.stdout + result.stderr
    printed = result.stdout.splitlines()
    seen = dict(line.split("=", 1) for line in printed[:-1])
    assert printed[-1] == seen["GATEWAY_URL"], printed
    return seen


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
        "HERD_LOAD_RESULTS_DIR": f"{os.environ.get('TMPDIR') or '/tmp'}/herd-load-results-herd-x",
        "SEED_BASE_URL": f"{url}/api",
        "E2E_BASE_URL": "https://traefik",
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
        CORS_ORIGINS="https://elsewhere",
        SEED_BASE_URL="https://elsewhere/api",
        E2E_BASE_URL="https://elsewhere",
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
        "CORS_ORIGINS=https://elsewhere",
        "SEED_BASE_URL=https://elsewhere/api",
        "E2E_BASE_URL=https://elsewhere",
    )
    assert seen["COMPOSE_PROJECT_NAME"] == "herd-x"
    assert seen["COMPOSE_FILE"] == _stack_files_value()
    assert seen["HERD_GATEWAY_HTTPS_PORT"] == "20443"
    assert seen["POSTGRES_PORT"] == "25433"
    assert seen["HERD_BASE_URL"] == "https://localhost:20443/api"
    assert seen["E2E_HOST_BASE_URL"] == "https://localhost:20443"
    assert seen["NATS_URL_HOST"] == "nats://localhost:24222"
    assert seen["SELENIUM_HUB"] == "http://localhost:24444/wd/hub"
    assert seen["CORS_ORIGINS"] == "https://localhost:20443"
    assert seen["SEED_BASE_URL"] == "https://localhost:20443/api"
    assert seen["E2E_BASE_URL"] == "https://traefik"


MANUAL_TARGETS = [
    ("seed-manual", "python -m seedtools manual", "SEED_MANUAL_ARGS", "--only fork-story"),
    (
        "manual-screenshots",
        "python scripts/manual_shots.py",
        "MANUAL_SHOTS_ARGS",
        "--only user-reservations/detail-modal --only=quickstart/empty-inventory",
    ),
    (
        "manual-screenshots-check",
        "python scripts/manual_shots.py --check",
        "MANUAL_SHOTS_ARGS",
        "--only user-reservations/detail-modal",
    ),
]


def _stub_uv(calls: Path) -> Path:
    """A stub `uv` that records the three URL variables the tool sees and its
    arguments, one line per run, in uv.log beside the docker log."""
    uv = calls.parent / "bin" / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        f'echo "$SEED_BASE_URL|$HERD_BASE_URL|$E2E_HOST_BASE_URL|$*" >> "{calls.parent}/uv.log"\n'
    )
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
    return calls.parent / "uv.log"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("target", "tool", "variable", "options"), MANUAL_TARGETS)
def test_the_manual_targets_under_stack_address_only_the_stack(
    tmp_path, target, tool, variable, options
):
    """The manual's sample data and screenshots aimed at an extra stack never land on
    another stack, whatever the environment or the command line names: seedtools
    reads SEED_BASE_URL first (then HERD_BASE_URL) and scripts/manual_shots.py reads
    E2E_HOST_BASE_URL, and under STACK each is the stack's own URL; the target's own
    option variable passes its --only options through. A stub `uv` records the three
    variables and the arguments the tool sees, and docker is asked only reads."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, calls = _stub_docker(tmp_path)
    log = _stub_uv(calls)
    elsewhere = {
        "SEED_BASE_URL": "https://elsewhere/api",
        "HERD_BASE_URL": "https://elsewhere/api",
        "E2E_HOST_BASE_URL": "https://elsewhere",
    }
    env.update(elsewhere)
    given = [f"{k}={v}" for k, v in elsewhere.items()]
    args = ("STACK=herd-x", "STACK_PORT_BASE=20000", *given, f"{variable}={options}", target)
    result = _make(root, env, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    (line,) = log.read_text().splitlines()
    stack = f"https://{BOUND}:20443"
    assert line == f"{stack}/api|{stack}/api|{stack}|run {tool} {options}"
    # Docker is asked only the ownership check's reads (scripts/extra_stack.sh owned).
    docker_calls = (calls.parent / "env.log").read_text().splitlines()
    assert [c for c in docker_calls if _stray_call(c, "herd-x")] == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("target", "tool", "variable", "_options"), MANUAL_TARGETS)
@pytest.mark.parametrize(
    ("given", "refused"),
    [
        ("--base-url https://elsewhere", "--base-url https://elsewhere"),
        ("--only a --base-url=https://elsewhere", "--base-url=https://elsewhere"),
        ("--b https://elsewhere", "--b https://elsewhere"),
        ("'--base-url' elsewhere", "'--base-url'"),
        ("--only a;true", "a;true"),
        ("--specs /tmp/x", "--specs"),
    ],
    ids=[
        "--base-url",
        "--base-url=",
        "an abbreviation",
        "quoted",
        "a shell word",
        "another option",
    ],
)
def test_an_option_variable_under_stack_carries_only_only(
    tmp_path, target, tool, variable, _options, given, refused
):
    """Under STACK the targets' option variables may carry nothing that could aim a
    tool elsewhere: scripts/manual_shots.py's --base-url (in any form argparse takes)
    would beat E2E_HOST_BASE_URL. Make refuses at parse time, naming the words, before
    the tool runs and before docker is asked anything."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, calls = _stub_docker(tmp_path)
    log = _stub_uv(calls)
    result = _make(
        root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", f"{variable}={given}", target
    )
    assert result.returncode == 2
    assert (
        "STACK=herd-x takes only --only <value> in MANUAL_SHOTS_ARGS and SEED_MANUAL_ARGS, "
        f"not {refused}: another option, such as --base-url, could aim a tool at a stack "
        "other than herd-x.  Stop."
    ) in result.stderr
    assert not log.exists()
    docker_log = calls.parent / "env.log"
    assert not docker_log.exists() or docker_log.read_text() == ""


def _given_by(route: str, variable: str, value: str, env: dict) -> tuple[dict, tuple]:
    """The environment and the command-line words that hand `value` to make in
    `variable` by one route. MAKEFLAGS expands its text once while make reads it,
    so there a `$` is doubled to arrive as one, and a space is escaped."""
    if route == "command line":
        return env, (f"{variable}={value}",)
    if route == "environment":
        return {**env, variable: value}, ()
    escaped = value.replace("$", "$$").replace(" ", "\\ ")
    return {**env, "MAKEFLAGS": f" -- {variable}={escaped}"}, ()


ROUTES = ["command line", "environment", "MAKEFLAGS"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("target", "tool", "variable", "_options"), MANUAL_TARGETS)
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("given", "refused"),
    [
        (
            "$(if $@,--base-url https://elsewhere.invalid)",
            "$(if $@,--base-url https://elsewhere.invalid)",
        ),
        (
            "--only x$(if $@, --base-url https://elsewhere.invalid)",
            "x$(if $@, --base-url https://elsewhere.invalid)",
        ),
        (
            "${if $@,--base-url https://elsewhere.invalid}",
            "${if $@,--base-url https://elsewhere.invalid}",
        ),
        (
            "$(if $(GATEWAY_URL),--base-url https://elsewhere.invalid)",
            "$(if $(GATEWAY_URL),--base-url https://elsewhere.invalid)",
        ),
    ],
    ids=["$@ alone", "$@ after --only", "braces", "a variable set later"],
)
def test_make_syntax_in_an_option_variable_under_stack_is_refused_unexpanded(
    tmp_path, target, tool, variable, _options, route, given, refused
):
    """A value in make syntax can be empty where the guard reads it and an option
    where the recipe expands it: `$@` is empty while make reads the Makefile and the
    target's name in the recipe, and GATEWAY_URL is set further down the Makefile
    than the guard. Under STACK the guard judges the unexpanded text, so any `$`
    refuses the value, by every route a variable reaches make, with the same words
    and before the tool runs or docker is asked anything."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, calls = _stub_docker(tmp_path)
    log = _stub_uv(calls)
    env, words = _given_by(route, variable, given, env)
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", *words, target)
    assert result.returncode == 2, result.stdout + result.stderr
    assert (
        "STACK=herd-x takes only --only <value> in MANUAL_SHOTS_ARGS and SEED_MANUAL_ARGS, "
        f"not {refused}: another option, such as --base-url, could aim a tool at a stack "
        "other than herd-x.  Stop."
    ) in result.stderr
    assert not log.exists()
    docker_log = calls.parent / "env.log"
    assert not docker_log.exists() or docker_log.read_text() == ""


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("target", "tool", "variable", "options"), MANUAL_TARGETS)
@pytest.mark.parametrize("route", ROUTES)
def test_the_judged_option_text_is_what_the_tool_gets_by_every_route(
    tmp_path, target, tool, variable, options, route
):
    """Under STACK the guard pins the text it judged (override :=), so the tool gets
    exactly that text whichever route brought it, even past a later plain assignment
    in the Makefile (one is appended here). Without the pin that assignment would beat
    a value from the environment; a command-line or MAKEFLAGS value beats it anyway."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    with (root / "Makefile").open("a") as makefile:
        makefile.write(f"\n{variable} = --base-url https://elsewhere.invalid\n")
    env, calls = _stub_docker(tmp_path)
    log = _stub_uv(calls)
    env, words = _given_by(route, variable, options, env)
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", *words, target)
    assert result.returncode == 0, result.stdout + result.stderr
    (line,) = log.read_text().splitlines()
    assert line.split("|")[3] == f"run {tool} {options}"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_a_checkout_without_env_takes_the_stack_s_bind_address_from_the_command_line(tmp_path):
    """A worktree has no `.env`: there `make gateway-url STACK=... STACK_PORT_BASE=...`
    names localhost, an address a stack bound to one NIC never serves, and
    HERD_GATEWAY_BIND=<address> on the command line gives the stack's real URL to
    every manual target."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    log = _stub_uv(calls)
    stack = ("STACK=herd-x", "STACK_PORT_BASE=20000")
    unbound = _make(root, env, *stack, "gateway-url")
    assert (unbound.returncode, unbound.stdout) == (0, "https://localhost:20443\n")
    bound = _make(root, env, *stack, f"HERD_GATEWAY_BIND={BOUND}", "gateway-url")
    assert (bound.returncode, bound.stdout) == (0, f"https://{BOUND}:20443\n")
    result = _make(root, env, *stack, f"HERD_GATEWAY_BIND={BOUND}", "seed-manual")
    assert result.returncode == 0, result.stderr
    url = f"https://{BOUND}:20443"
    assert log.read_text().splitlines() == [
        f"{url}/api|{url}/api|{url}|run python -m seedtools manual"
    ]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_each_stack_keeps_its_e2e_artifacts_and_load_stats_apart(tmp_path):
    """Two stacks' `test-e2e` and `test-load` runs never write to one directory:
    under STACK both default to a directory named after the stack; a value the
    caller sets still wins (nightly.yml sets both)."""
    root = _checkout(tmp_path)
    env, _ = _stub_docker(tmp_path)
    tmp = os.environ.get("TMPDIR") or "/tmp"
    for stack, base in (("herd-x", 10000), ("herd-y", 20000)):
        seen = _recipe_environment(root, env, f"STACK={stack}", f"STACK_PORT_BASE={base}")
        assert seen["HERD_LOAD_RESULTS_DIR"] == f"{tmp}/herd-load-results-{stack}"
        assert seen["HERD_E2E_ARTIFACT_DIR"] == f"{tmp}/herd-e2e-artifacts-{stack}"
    chosen = _recipe_environment(
        root,
        {**env, "HERD_LOAD_RESULTS_DIR": "/srv/load", "HERD_E2E_ARTIFACT_DIR": "/srv/e2e"},
        "STACK=herd-x",
        "STACK_PORT_BASE=10000",
    )
    assert chosen["HERD_LOAD_RESULTS_DIR"] == "/srv/load"
    assert chosen["HERD_E2E_ARTIFACT_DIR"] == "/srv/e2e"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_without_stack_nothing_is_exported_for_a_stack(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    seen = _recipe_environment(root, env)
    assert seen["COMPOSE_PROJECT_NAME"] == seen["COMPOSE_FILE"] == ""
    assert seen["CORS_ORIGINS"] == seen["HERD_E2E_ARTIFACT_DIR"] == ""
    assert seen["SEED_BASE_URL"] == seen["E2E_BASE_URL"] == ""
    assert seen["HERD_GATEWAY_HTTPS_PORT"] == ""
    assert seen["GATEWAY_URL"] == "https://localhost"
    tmp = os.environ.get("TMPDIR") or "/tmp"
    assert seen["HERD_LOAD_RESULTS_DIR"] == f"{tmp}/herd-load-results"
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
    # The port settings are set from the base here, so the way out is another base.
    assert result.stdout.splitlines()[-1] == (
        "  Or give this stack another port base, one no other stack uses: make stack-up"
        " STACK=herd-x STACK_PORT_BASE=<base>. Every host port follows the base."
    )
    assert _compose_calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_a_stack_up_refusal_names_that_stacks_own_command(tmp_path):
    """Beside a gate on the same ports the remedy ends in this stack's own `make
    stack-up`, not in `make up`, which starts another stack (issue #2326)."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path, publish={"20443": [("herd-y-gate", "herd-y-gate-t-1")]})
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", "stack-up")
    assert result.returncode != 0
    assert "then run 'make stack-up STACK=herd-x STACK_PORT_BASE=20000' here." in result.stdout
    assert "'make up'" not in result.stdout
    assert _compose_calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_down_removes_exactly_the_project_and_proves_it(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path,
        containers=[
            ("herd-x", "herd-x-traefik-1", MARKED),
            ("herd-x", "herd-x-selenium-1", MARKED, "exited"),
        ],
        volumes=[("herd-x_postgres-data", "herd-x", MARKED)],
        networks=[("herd-x_herd-net", "herd-x", MARKED)],
        images=[
            ("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED),
            ("sha256:cc", "herd-x2-auth:latest", "herd-x2", MARKED),
            ("sha256:ee", "postgres:16", "", ""),
        ],
    )
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _compose_calls(calls) == [f"{STACK_COMPOSE_CALL} --profile e2e down -v --remove-orphans"]
    assert [c for c in _calls(calls) if c.startswith("image rm")] == ["image rm herd-x-auth:latest"]
    assert _images_left(calls) == [
        "sha256:cc|herd-x2-auth:latest|herd-x2|true",
        "sha256:ee|postgres:16||",
    ]
    assert (
        "extra stack herd-x removed: no container, volume, network, or image of it is left"
        in result.stdout
    )


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_down_never_removes_the_images_of_a_project_it_did_not_start(tmp_path):
    """A project with no container, volume, or network left but with images it built
    (the gate project after `make gate-down`) is refused before any call that
    changes something: no `down`, no `image rm`."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path,
        images=[
            ("sha256:aa", "herd-public-gate-auth:latest", "herd-public-gate", ""),
            ("sha256:bb", "herd-public-gate-config:latest", "herd-public-gate", ""),
        ],
    )
    result = _make(root, env, "STACK=herd-public-gate", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode != 0
    assert "its image herd-public-gate-auth:latest has no herd.extra-stack=true label" in (
        result.stderr
    )
    assert not [c for c in _calls(calls) if c.startswith(("compose", "image rm"))]
    assert len(_images_left(calls)) == 2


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


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_stack_down_fails_when_an_image_of_the_stack_is_left(tmp_path):
    """The docs promise the stack's images are removed: an image of the project
    that `rmi` could not remove fails the target."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path, images=[("sha256:aa", "herd-x-auth:latest", "herd-x", MARKED)]
    )
    stub = calls.parent / "bin" / "docker"
    removal = 'if [ "$2" = rm ]; then'
    stub.write_text(stub.read_text().replace(removal, f"{removal} exit 0;"))
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "stack-down")
    assert result.returncode != 0
    assert "Left behind by compose project herd-x: image herd-x-auth:latest" in result.stdout
    assert "removed" not in result.stdout


STACK_FILES = (
    "docker-compose.yml:docker-compose.override.yml:docker-compose.ai-mock.yml:"
    "docker-compose.stack.yml"
)
# The gate stack on 80 and 443 and another extra stack on herd-x's own gateway port:
# what `make logs` would follow without STACK, were herd-x the default stack.
OTHER_HOLDERS = {
    "80": [("herd-public-gate", "herd-public-gate-traefik-1", "traefik")],
    "443": [("herd-public-gate", "herd-public-gate-traefik-1", "traefik")],
    "10443": [("herd-y", "herd-y-traefik-1", "traefik")],
}


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("args", "services"), [((), ""), (("SERVICE=reservations",), " reservations")]
)
@pytest.mark.parametrize("state", ["running", "exited"])
def test_logs_under_stack_follows_the_stacks_own_project(tmp_path, state, args, services):
    """A container of the stack, running or stopped: its logs, and nothing printed."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path,
        containers=[("herd-x", "herd-x-traefik-1", MARKED, state)],
        publish=OTHER_HOLDERS,
    )
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", *args, "logs")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert _compose_calls(calls) == ["compose ps -aq", f"compose logs -f{services}"]
    recorded = (calls.parent / "env.log").read_text().splitlines()
    assert recorded[-1] == f"herd-x|{STACK_FILES}|compose logs -f{services}"
    assert _asked_ports(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("args", "services"), [((), ""), (("SERVICE=reservations",), " reservations")]
)
def test_logs_under_stack_with_no_container_stops_and_never_looks_elsewhere(
    tmp_path, args, services
):
    """The stack's project is empty while the gate stack and another extra stack
    hold gateway ports: make fails naming the stack and how to start it, asks
    Docker about no port, and follows no project (issue #1745: a command line that
    names STACK acts on that stack or stops). The gate's containers are not the
    stack's."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(
        tmp_path,
        containers=[("herd-public-gate", "herd-public-gate-traefik-1", "")],
        publish=OTHER_HOLDERS,
    )
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", *args, "logs")
    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr.startswith(
        "Compose project herd-x has no containers; under STACK make logs follows only that "
        "project. Start it with: make stack-up STACK=herd-x STACK_PORT_BASE=10000\n"
    )
    assert _compose_calls(calls) == ["compose ps -aq"]
    assert _asked_ports(calls) == []
    recorded = (calls.parent / "env.log").read_text().splitlines()
    assert recorded[-1] == f"herd-x|{STACK_FILES}|compose ps -aq"
    assert not [c for c in recorded if _stray_call(c, "herd-x")], recorded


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
    """The mapping names each port variable the four files publish exactly once,
    with that variable's default; a port added to the stack's files without a STACK
    mapping would keep its default on every extra stack and collide. The one
    mapped variable the stack does not publish is the gateway's plain-HTTP port
    (the marker drops that entry): base+80 stays reserved, and the gateway ports
    guard still checks it, so `.env`'s value can never make stack-up ask about 80."""
    effective = _effective_entries(_stack_files())
    published = {
        var: default for key, (_, var, default) in PUBLISHED_PORTS.items() if key in effective
    }
    assert "HERD_GATEWAY_HTTP_PORT" not in published
    assert _stack_port_map() == {**published, "HERD_GATEWAY_HTTP_PORT": 80}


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


# -- STACK runs only the targets that act on the stack ------------------------

# The targets STACK allows, each because every docker and compose call it makes
# (its recipe, its prerequisites, its sub-makes, and the test code it runs) acts on
# the stack's own project: stack-up and stack-down through STACK_COMPOSE; down,
# logs, test-e2e (and _test-e2e-run, test-e2e-seeded's sub-make), test-e2e-stop,
# migrate and migrate-<svc> through a bare `docker compose`, which takes the
# exported COMPOSE_PROJECT_NAME and COMPOSE_FILE; gateway-url, the test suites,
# the seeds (seed-manual's seedtools reads SEED_BASE_URL), and the manual's
# screenshot targets (scripts/manual_shots.py reads E2E_HOST_BASE_URL) through the
# exported URLs (their test code's `docker compose` is bare too; the seeds and the
# screenshot tool call no docker at all). The test below proves it for each with a
# stub docker, and that every other target is refused before Docker is asked anything.
ALLOWED_UNDER_STACK = frozenset(
    {
        "stack-up",
        "stack-down",
        "gateway-url",
        "down",
        "logs",
        "test-contract",
        "test-integration",
        "test-smoke",
        "test-e2e",
        "test-e2e-seeded",
        "_test-e2e-run",
        "test-e2e-stop",
        "test-load",
        "test-load-slow-drivers",
        "test-load-device-plans",
        "test-load-assistant-turns",
        "test-load-import-rehearsals",
        "seed",
        "seed-frr",
        "seed-nos",
        "seed-manual",
        "manual-screenshots",
        "manual-screenshots-check",
        "migrate",
        *(f"migrate-{svc}" for svc in _makefile_value("DB_SERVICES").split()),
    }
)
REFUSAL = "does not work with"

# Docker calls that only read.
READ_ONLY_DOCKER = {"ps", "inspect", "version", "info", "images"}
READ_ONLY_SUBCOMMAND = {("volume", "ls"), ("network", "ls"), ("image", "ls"), ("image", "inspect")}
READ_ONLY_COMPOSE = {"config", "ps", "logs", "images", "version", "ls", "top", "port"}
# docker compose's global options (before the subcommand), in every form its flag
# parser takes: `--name value`, `--name=value`, and for the short ones `-p value`,
# `-pvalue`, and `-p=value`. The value options say which project and files a call
# acts on (-p, -f) or nothing about them; the flags take no value.
COMPOSE_VALUE_OPTIONS = {
    "-p": "project",
    "--project-name": "project",
    "-f": "file",
    "--file": "file",
    "--profile": None,
    "--ansi": None,
    "--progress": None,
    "--parallel": None,
}
COMPOSE_FLAG_OPTIONS = {"--compatibility", "--dry-run", "--all-resources"}
# Options that redirect a call in a way the recorded line does not show: an env file
# can set COMPOSE_PROJECT_NAME and COMPOSE_FILE, and a project directory moves where
# `.env` and relative files are read. A state-changing call with one is stray.
COMPOSE_UNREADABLE_OPTIONS = {"--env-file", "--project-directory"}


def _compose_globals(words: list[str]) -> tuple[str | None, list[str], list[str], str | None]:
    """(project named, files named, unreadable options given, subcommand) of the
    words after `compose`; raises ValueError on an option the judge does not know
    or one that lacks its value, since its arity, and so where the subcommand
    starts, is then unknown."""
    project, files, unreadable, i = None, [], [], 0
    while i < len(words):
        word = words[i]
        if not word.startswith("-") or word == "-":
            return project, files, unreadable, word
        name, value = word, None
        if word.startswith("--"):
            if "=" in word:
                name, value = word.split("=", 1)
        elif len(word) > 2:
            name, value = word[:2], word[2:].removeprefix("=")
        if name in COMPOSE_FLAG_OPTIONS and value is None:
            i += 1
            continue
        if name not in COMPOSE_VALUE_OPTIONS and name not in COMPOSE_UNREADABLE_OPTIONS:
            raise ValueError(f"an option the judge does not know: {word}")
        if value is None:
            if i + 1 >= len(words):
                raise ValueError(f"{word} without its value")
            value, i = words[i + 1], i + 2
        else:
            i += 1
        if name in COMPOSE_UNREADABLE_OPTIONS:
            unreadable.append(name)
        elif COMPOSE_VALUE_OPTIONS[name] == "project":
            project = value
        elif COMPOSE_VALUE_OPTIONS[name] == "file":
            files.append(value)
    return project, files, unreadable, None


def _stray_call(line: str, project: str) -> str | None:
    """The reason one recorded docker call (`<COMPOSE_PROJECT_NAME>|<COMPOSE_FILE>|
    <arguments>`) is stray, or None when it is not.

    - A docker-level call whose subcommand is in READ_ONLY_DOCKER (`ps`, `inspect`,
      `version`, `info`, `images`) or READ_ONLY_SUBCOMMAND (`volume ls` and the
      like) passes, whatever it names. Any other docker-level call fails as not
      scoped to a compose project, a read included: `docker logs <container>`
      fails closed that way.
    - A compose call whose subcommand is in READ_ONLY_COMPOSE (`logs`, `ps`,
      `config`, ...) passes only when the project it names with `-p` or
      `--project-name`, or else inherits from COMPOSE_PROJECT_NAME, is `project`
      (issue #1745: `logs` of another project would show the wrong stack).
    - Any other compose call passes only when it acts on `project`, with the marker
      file among the files it names or inherits, and passes no `--env-file` or
      `--project-directory`.
    - A compose global option the judge does not know, or one without its value,
      fails the call (fail closed)."""
    env_project, env_files, args = line.split("|", 2)
    words = args.split()
    if not words:
        return "an empty docker call"
    if words[0] in READ_ONLY_DOCKER or tuple(words[:2]) in READ_ONLY_SUBCOMMAND:
        return None
    if words[0] != "compose":
        return f"`docker {args}` is not scoped to any compose project"
    try:
        named_project, files, unreadable, subcommand = _compose_globals(words[1:])
    except ValueError as error:
        return f"`docker {args}`: {error}"
    acted_on = env_project if named_project is None else named_project
    if subcommand in READ_ONLY_COMPOSE:
        if acted_on != project:
            return f"`docker {args}` reads project {acted_on or '(none)'}"
        return None
    if unreadable:
        return f"`docker {args}` passes {unreadable}, which can name another project"
    file_list = files or [f for f in env_files.split(":") if f]
    if acted_on != project:
        return f"`docker {args}` acts on project {acted_on or '(none)'}"
    if "docker-compose.stack.yml" not in file_list:
        return f"`docker {args}` reads {file_list}, without the extra-stack marker"
    return None


def _every_target(tmp_path: Path) -> list[str]:
    """Every target the Makefile defines, from make's own database (generated
    targets such as migrate-<svc> included), read without STACK."""
    root = _checkout(tmp_path / "list")
    env, _ = _stub_docker(tmp_path / "list")
    result = subprocess.run(
        ["make", "-pRrq", "-C", str(root), "-f", "Makefile", "__herd_no_such_goal__"],
        env={**env, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    targets, in_files, skip_next = [], False, False
    for line in result.stdout.splitlines():
        if line.startswith("# Files"):
            in_files = True
            continue
        if line.startswith(("# files hash-table stats", "# Finished Make data base")):
            in_files = False
        if not in_files or not line or line.startswith(("#", "\t")):
            skip_next = skip_next or line == "# Not a target:"
            continue
        match = re.match(r"^([^:=\s]+):(?!=)", line)
        if match and not skip_next and not match.group(1).startswith("."):
            targets.append(match.group(1))
        skip_next = False
    assert len(targets) > 100 and {"help", "everything", "stack-up"} <= set(targets), targets
    return sorted(set(targets))


def _stub_tool(env: dict, calls: Path, name: str) -> None:
    """A stub `name` on the stub docker's PATH that records its call and succeeds,
    so a target's recipe runs to its end without running a suite or a seed."""
    tool = calls.parent / "bin" / name
    tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls.parent}/tools.log"\nexit 0\n')
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_every_target_under_stack_is_refused_or_acts_only_on_the_stack(tmp_path):
    """Every target the Makefile defines, read from the Makefile itself (so a target
    added later is covered without editing this test), run under STACK through
    real make with a stub docker: it is refused at parse time, with no docker call
    at all, or every state-changing docker or compose call it makes names the
    stack's project and the marker file, and every compose read it makes is of
    that project. The targets that run are exactly
    ALLOWED_UNDER_STACK, so a new target is refused until someone lists it."""
    targets = _every_target(tmp_path)
    root = _checkout(tmp_path / "run", dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    (root / "tests" / "load").mkdir(parents=True)
    ran, problems = set(), []
    for target in targets:
        work = tmp_path / "calls" / target
        env, calls = _stub_docker(work)
        for tool in ("uv", "npm", "curl"):
            _stub_tool(env, calls, tool)
        result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", target)
        recorded = (calls.parent / "env.log").read_text().splitlines() if calls.exists() else []
        if REFUSAL in result.stderr:
            if recorded:
                problems.append(f"{target}: refused only after docker calls {recorded}")
            continue
        ran.add(target)
        problems.extend(
            f"{target}: {reason}"
            for reason in (_stray_call(line, "herd-x") for line in recorded)
            if reason
        )
    assert problems == []
    assert ran == ALLOWED_UNDER_STACK


@pytest.mark.parametrize(
    ("line", "stray"),
    [
        ("||ps -a --filter label=x", False),
        ("||volume ls --format x", False),
        ("||image ls --filter label=x", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --profile e2e down", False),
        ("|a.yml|compose -p herd-x -f a.yml -f docker-compose.stack.yml up -d", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose config", False),
        # A read of the stack passes; a read of another project fails, named or
        # inherited (issue #1745: `make logs` must not follow another stack).
        ("herd-x|a.yml:docker-compose.stack.yml|compose logs -f auth", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -p herd-x ps -aq", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -p herd-public-gate logs -f", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --project-name=herd-y ps", True),
        ("herd-public-gate|a.yml:docker-compose.stack.yml|compose logs -f", True),
        ("|a.yml:docker-compose.stack.yml|compose logs -f", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -p herd-public-gate down -v", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -f docker-compose.yml up -d", True),
        ("herd-public-gate|a.yml:docker-compose.stack.yml|compose exec auth sh", True),
        ("herd-x|docker-compose.yml|compose --profile e2e down", True),
        ("herd-x|a.yml:docker-compose.stack.yml|image prune -f", True),
        ("herd-x|a.yml:docker-compose.stack.yml|image rm herd-x-auth", True),
        ("herd-x|a.yml:docker-compose.stack.yml|run --rm alpine true", True),
        # A docker-level read outside the read-only lists is not scoped: it fails.
        ("herd-x|a.yml:docker-compose.stack.yml|logs -f herd-x-traefik-1", True),
        ("herd-x|a.yml:docker-compose.stack.yml|inspect herd-public-gate-traefik-1", False),
        ("herd-x|a.yml:docker-compose.stack.yml|network connect n c", True),
        # Every form of -p: another project fails though the environment names the
        # stack; the stack's own passes though the environment names another.
        *(
            (f"{env}|a.yml:docker-compose.stack.yml|compose {form} down -v", env == "herd-x")
            for env, named in (("herd-x", "herd-public-gate"), ("herd-public-gate", "herd-x"))
            for form in (
                f"-p {named}",
                f"-p{named}",
                f"-p={named}",
                f"--project-name {named}",
                f"--project-name={named}",
            )
        ),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --project-name= down", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose down -p", False),
        # Every form of -f: a list without the marker fails though the environment's
        # has it; a list with it passes though the environment's has not.
        *(
            (f"herd-x|{env}|compose {form} up -d", env == "a.yml:docker-compose.stack.yml")
            for env, named in (
                ("a.yml:docker-compose.stack.yml", "docker-compose.yml"),
                ("docker-compose.yml", "docker-compose.stack.yml"),
            )
            for form in (
                f"-f {named}",
                f"-f{named}",
                f"-f={named}",
                f"--file {named}",
                f"--file={named}",
            )
        ),
        # Options that can redirect a call out of sight fail a state-changing call,
        # in both forms, and leave a read-only one alone.
        ("herd-x|a.yml:docker-compose.stack.yml|compose --env-file x.env up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --env-file=x.env up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --project-directory /x up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --project-directory=/x down", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --env-file x.env config", False),
        # An option the judge does not know, or one without its value, fails closed.
        ("herd-x|a.yml:docker-compose.stack.yml|compose --frobnicate up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -h up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --dry-run=true up -d", True),
        ("herd-x|a.yml:docker-compose.stack.yml|compose -p", True),
        # Known value options and flags, in each form, pass on the stack.
        ("herd-x|a.yml:docker-compose.stack.yml|compose --profile=e2e --ansi never up", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --dry-run --compatibility up", False),
        ("herd-x|a.yml:docker-compose.stack.yml|compose --progress=plain --parallel 2 up", False),
    ],
)
def test_the_stray_call_judge_reads_project_files_and_subcommand(line, stray):
    """The enumeration test's judge, both directions: a scoped or read-only call
    passes, a call on another project, without the marker, or outside compose fails,
    whichever form compose's global options are written in."""
    assert (_stray_call(line, "herd-x") is not None) is stray


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("goals", "named"),
    [
        ((), "help"),
        (("stack-up", "gate-down"), "gate-down"),
        (("gate-down", "stack-down"), "gate-down"),
        (("test-contract", "master-clean", "nos-down"), "master-clean nos-down"),
    ],
)
def test_no_goal_and_every_goal_of_a_list_are_judged(tmp_path, goals, named):
    """`make` with no goal runs help, which STACK does not allow, and one refused goal
    in a list refuses the whole run before Docker is asked anything."""
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path)
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", *goals)
    assert result.returncode != 0
    assert f"STACK=herd-x {REFUSAL} {named} (" in result.stderr
    assert "the targets that work with STACK: stack-up stack-down gateway-url" in result.stderr
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_the_command_line_cannot_widen_the_targets_or_skip_the_ownership_check(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stub_docker(tmp_path, **FOREIGN)
    widened = _make(
        root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "STACK_TARGETS=gate-down", "gate-down"
    )
    assert widened.returncode != 0 and f"{REFUSAL} gate-down" in widened.stderr
    skipped = _make(
        root,
        env,
        "STACK=herd-public-gate",
        "STACK_PORT_BASE=10000",
        "STACK_OWNER_CHECK=",
        "STACK_REFUSED=",
        "stack-down",
    )
    assert skipped.returncode != 0
    assert "Refusing to act on compose project herd-public-gate" in skipped.stderr
    assert not [c for c in _calls(calls) if c.startswith("compose")]


def _stubbed(tmp_path: Path, **objects):
    """The stub docker plus stub uv, npm, and curl, so a target that make wrongly
    lets through records its calls instead of running a suite or a seed."""
    env, calls = _stub_docker(tmp_path, **objects)
    for tool in ("uv", "npm", "curl"):
        _stub_tool(env, calls, tool)
    return env, calls


def _all_calls(calls: Path) -> list[str]:
    tools = calls.parent / "tools.log"
    return _calls(calls) + (tools.read_text().splitlines() if tools.exists() else [])


BLANK = "STACK is empty or blank but STACK or STACK_PORT_BASE is given"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("args", "environment"),
    [
        (("STACK=",), {}),
        (("STACK= ",), {}),
        (("STACK=", "STACK_PORT_BASE=10000"), {}),
        (("STACK_PORT_BASE=10000",), {}),
        (("STACK_PORT_BASE=",), {}),
        (("--eval=STACK :=",), {}),
        ((), {"STACK": ""}),
        ((), {"STACK": " "}),
        ((), {"STACK_PORT_BASE": "10000"}),
        ((), {"MAKEFLAGS": "STACK="}),
        ((), {"MAKEFLAGS": "STACK_PORT_BASE=10000"}),
    ],
    ids=[
        "cli-empty",
        "cli-blank",
        "cli-empty-with-base",
        "cli-base-alone",
        "cli-empty-base",
        "eval-empty",
        "env-empty",
        "env-blank",
        "env-base-alone",
        "makeflags-empty",
        "makeflags-base-alone",
    ],
)
@pytest.mark.parametrize("target", ["down", "test-integration", "gate-down", "seed"])
def test_a_blank_stack_given_in_any_form_stops_make(tmp_path, target, args, environment):
    """`make STACK=$S down` with S unset must not act on the default project: STACK
    or STACK_PORT_BASE given anywhere, even empty, with a blank STACK stops make
    before any recipe. An empty STACK exported from a shell profile stops plain make
    too (make cannot tell it from `STACK=$S make down`)."""
    root = _checkout(tmp_path)
    env, calls = _stubbed(tmp_path)
    env.update(environment)
    result = _make(root, env, *args, target)
    assert result.returncode != 0
    assert BLANK in result.stderr
    assert _all_calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("args", "environment", "origin"),
    [
        (("MAKECMDGOALS=down",), {}, "command line"),
        ((), {"MAKECMDGOALS": "down"}, "environment"),
        ((), {"MAKEFLAGS": "MAKECMDGOALS=down"}, "command line"),
        (("--eval=MAKECMDGOALS := down",), {}, "file"),
        (("--eval=override MAKECMDGOALS := down",), {}, "override"),
    ],
    ids=["cli", "env", "makeflags", "eval", "eval-override"],
)
@pytest.mark.parametrize(
    "stack", [("STACK=herd-x", "STACK_PORT_BASE=10000"), ()], ids=["stack", "no-stack"]
)
@pytest.mark.parametrize("goal", ["gate-down", "stack-down"])
def test_a_goal_list_not_from_make_stops_make(tmp_path, args, environment, origin, stack, goal):
    """Every goal check reads MAKECMDGOALS; one given on the command line, in the
    environment, or through --eval would hide the real goal (gate-down passing as
    down, stack-down passing the need-a-STACK check), so make stops on it."""
    root = _checkout(tmp_path)
    env, calls = _stubbed(tmp_path)
    env.update(environment)
    result = _make(root, env, *stack, *args, goal)
    assert result.returncode != 0
    message = "MAKECMDGOALS is make's own list of the goals given, not a setting"
    assert f"{message} (here its origin is {origin})" in result.stderr
    assert _all_calls(calls) == []


def _state_changing_calls(calls: Path) -> list[str]:
    """Every recorded docker call that changes state, on any project (each is judged
    against a project no test names), and every uv, npm, or curl call."""
    lines = (calls.parent / "env.log").read_text().splitlines() if calls.exists() else []
    tools = calls.parent / "tools.log"
    ran = tools.read_text().splitlines() if tools.exists() else []
    return [line for line in lines if _stray_call(line, "no-such-project")] + ran


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("project", "evaluated", "goals"),
    [
        ("herd-x", "override STACK_TARGETS := gate-down", ("gate-down",)),
        ("herd-public-gate", "override STACK_OWNER_CHECK :=", ("stack-down",)),
        ("herd-public-gate", "STACK_OWNER_CHECK :=", ("stack-down",)),
        ("herd-x", "override .DEFAULT_GOAL := down", ()),
        ("herd-x", "override STACK_REFUSED :=", ("gate-down",)),
        ("herd-x", "down: gate-down", ("down",)),
    ],
    ids=["targets", "owner-check", "owner-check-plain", "default-goal", "refused", "prerequisite"],
)
def test_an_eval_cannot_widen_the_stack_mode(tmp_path, project, evaluated, goals):
    """An --eval runs before the Makefile is read, and the block's later `override`
    assignments win over it; STACK also refuses --eval outright, since one could add
    a prerequisite to an allowed target. Each is refused with no call that changes
    state; with the outright refusal removed, the first five still are."""
    root = _checkout(tmp_path)
    env, calls = _stubbed(tmp_path, **FOREIGN)
    result = _make(
        root, env, f"STACK={project}", "STACK_PORT_BASE=10000", f"--eval={evaluated}", *goals
    )
    assert result.returncode != 0
    assert _state_changing_calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_an_eval_under_stack_is_refused_before_docker_is_asked(tmp_path):
    root = _checkout(tmp_path)
    env, calls = _stubbed(tmp_path)
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=10000", "--eval=X := 1", "down")
    assert result.returncode != 0
    assert "STACK=herd-x does not work with --eval" in result.stderr
    assert _all_calls(calls) == []


# -- `.env` read the way compose reads it ---------------------------------------


@pytest.mark.skipif(not (HAS_MAKE and HAS_COMPOSE), reason="make or docker compose missing")
@pytest.mark.parametrize(
    "dotenv",
    [
        "HERD_GATEWAY_HTTPS_PORT=18443\n",
        "  HERD_GATEWAY_HTTPS_PORT=18443\n",
        "\tHERD_GATEWAY_HTTPS_PORT=18443\n",
        "HERD_GATEWAY_HTTPS_PORT = 18443\n",
        "HERD_GATEWAY_HTTPS_PORT: 18443\n",
        "HERD_GATEWAY_HTTPS_PORT:18443\n",
        "export HERD_GATEWAY_HTTPS_PORT=18443\n",
        "export  HERD_GATEWAY_HTTPS_PORT = 18443\n",
        'HERD_GATEWAY_HTTPS_PORT="18443"\n',
        "HERD_GATEWAY_HTTPS_PORT='18443' # a comment\n",
        "HERD_GATEWAY_HTTPS_PORT= 18443 \n",
        "HERD_GATEWAY_HTTPS_PORT=18443\nHERD_GATEWAY_HTTPS_PORT=28443\n",
        "HERD_GATEWAY_HTTPS_PORT=28443\n  HERD_GATEWAY_HTTPS_PORT: 18443\n",
        "HERD_GATEWAY_HTTPS_PORT=08443\n",
        "HERD_GATEWAY_HTTPS_PORT=0443\n",
        "HERD_GATEWAY_HTTPS_PORT=\n",
        "HERD_GATEWAY_HTTPS_PORTS=18443\n",
        "# HERD_GATEWAY_HTTPS_PORT=18443\n",
        "HERD_GATEWAY_BIND: 192.0.2.10\nHERD_GATEWAY_HTTPS_PORT : 18443\n",
    ],
)
def test_make_reads_a_dotenv_port_as_compose_publishes_it(tmp_path, dotenv):
    """For each `.env` shape compose reads, the URL `make gateway-url` derives has
    the host and port that real `docker compose config` publishes the gateway's
    HTTPS entry on; a port compose reads with leading zeros (08443 is 8443, 0443 is
    443) is written without them, and 443 is written as no port at all."""
    root = _checkout(tmp_path, dotenv=dotenv)
    env, _ = _stub_docker(tmp_path)
    made = _make(root, env, "gateway-url")
    assert made.returncode == 0, made.stderr
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(root / ".env"),
            "-p",
            "herd-dotenv-test",
            "-f",
            str(REPO_ROOT / "docker-compose.yml"),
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
    (https,) = [
        p for p in json.loads(result.stdout)["services"]["traefik"]["ports"] if p["target"] == 443
    ]
    host = "localhost" if https["host_ip"] == "0.0.0.0" else https["host_ip"]
    port = int(https["published"])
    assert made.stdout.strip() == f"https://{host}" + ("" if port == 443 else f":{port}")


# -- the OIDC test lab --------------------------------------------------------


def test_the_oidc_lab_registers_each_extra_stack_bases_callback():
    """dex.yaml registers the callback at https://localhost and, in its templated
    block for HERD_GATEWAY_BIND, at that address, each on the default HTTPS port
    and on base+443 for every STACK_PORT_BASE, so OIDC sign-in works on an extra
    stack whose gateway URL carries its port. Read unrendered: the template
    actions are comments, the templated entries literal strings."""
    dex = REPO_ROOT / "infra" / "oidc-test" / "dex.yaml"
    (client,) = yaml.safe_load(dex.read_text())["staticClients"]
    ports = ["", *(f":{int(b) + 443}" for b in _makefile_value("STACK_PORT_BASES").split())]
    path = "/api/auth/oidc/callback"
    assert client["redirectURIs"] == [
        *(f"https://localhost{port}{path}" for port in ports),
        *(f"https://{{{{ $bind }}}}{port}{path}" for port in ports),
    ]
    text = dex.read_text()
    block = text[text.index("# {{- if and (regexp.Match") : text.index("# {{- end }}")]
    for port in ports:
        assert f'"https://{{{{ $bind }}}}{port}{path}"' in block


# -- host-side probes read their port from the URL variable ---------------------


def test_the_nats_probe_reads_the_port_from_the_url():
    from tests.integration._nats_helpers import _nats_host_port

    assert _nats_host_port("nats://localhost:24222") == ("localhost", 24222)
    assert _nats_host_port("nats://192.0.2.10:4222") == ("192.0.2.10", 4222)
    assert _nats_host_port("nats://broker") == ("broker", 4222)


# A literal loopback URL that is a fallback after the environment variables that
# name the stack (never the value under make, which exports them).
LITERAL_URL_EXEMPT = {("seedtools/client.py", "https://localhost/api")}
_LOOPBACK_URL = re.compile(r"^(nats|https?)://(localhost|127\.0\.0\.1)(:\d+)?(/|$)")


def _literal_loopback_probes(path: Path) -> list[str]:
    return _literal_loopback_probes_text(path.read_text(), path)


def _literal_loopback_probes_text(text: str, path: Path) -> list[str]:
    tree = ast.parse(text)
    allowed = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("getenv", "get") and len(node.args) >= 2:
                allowed.add(id(node.args[1]))
        body = getattr(node, "body", None)
        if (
            isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and body
            and isinstance(body[0], ast.Expr)
        ):
            allowed.add(id(body[0].value))
    found = []
    relative = path.relative_to(REPO_ROOT).as_posix()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "create_connection"
            and node.args
            and isinstance(node.args[0], ast.Tuple)
            and len(node.args[0].elts) == 2
            and isinstance(node.args[0].elts[1], ast.Constant)
        ):
            found.append(f"{relative}:{node.lineno} connects to a literal port")
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _LOOPBACK_URL.match(node.value)
            and id(node) not in allowed
            and (relative, node.value) not in LITERAL_URL_EXEMPT
        ):
            found.append(f"{relative}:{node.lineno} names {node.value}")
    return found


def test_no_stack_suite_probes_a_loopback_port_at_a_literal_number():
    """docs/specs/TESTING.md: a host-side probe of a stack's port reads it from its
    URL variable (NATS_URL_HOST, HERD_BASE_URL, ...), never a literal default:
    another stack on the host may hold the default, and the probe would then ask
    that stack (or skip silently when nothing holds it). A literal is allowed only
    as the default of an environment read, or in a docstring."""
    roots = ("tests/integration", "tests/e2e", "tests/contract", "tests/load", "tests/nos_lab")
    files = [f for r in (*roots, "seedtools") for f in sorted((REPO_ROOT / r).rglob("*.py"))]
    assert len(files) > 50
    assert [hit for f in files for hit in _literal_loopback_probes(f)] == []


@pytest.mark.parametrize(
    ("source", "hits"),
    [
        ("import socket\nsocket.create_connection(('127.0.0.1', 4222))\n", 1),
        ("import socket\nsocket.create_connection((HOST, PORT))\n", 0),
        ("U = 'nats://localhost:4222'\n", 1),
        ("U = 'https://localhost/api'\n", 1),
        ("import os\nU = os.getenv('X', 'nats://localhost:4222')\n", 0),
        ("'''Docstring: http://localhost:4444.'''\n", 0),
        ("U = 'https://traefik'\n", 0),
    ],
)
def test_the_literal_probe_scan_flags_both_kinds(source, hits):
    found = _literal_loopback_probes_text(source, REPO_ROOT / "tests" / "unit" / "probe.py")
    assert len(found) == hits, found


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_seed_under_stack_names_the_stack_s_own_address(tmp_path):
    """`make seed` ends with the address to open (its first closing line,
    tests/unit/test_gateway_ports_guard.py pins all three): under STACK it is the
    stack's own URL, whatever HERD_BASE_URL the environment exports."""
    root = _checkout(tmp_path, dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, calls = _stub_docker(tmp_path)
    _stub_uv(calls)
    env["HERD_BASE_URL"] = "https://elsewhere/api"
    result = _make(root, env, "STACK=herd-x", "STACK_PORT_BASE=20000", "seed")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"HERD is at https://{BOUND}:20443" in result.stdout.splitlines()
    assert "elsewhere" not in result.stdout
