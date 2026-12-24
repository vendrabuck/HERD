"""Pins for stack isolation on one Docker host (the 2026-10-28 gate incident).

A successful `make everything` leaves the seeded gate stack (compose project
`<dir>-gate`) serving https://localhost on host ports 80 and 443. Two things
went wrong when `make up` was then run beside it:

1. The dev stack could not bind 80/443, so its Traefik stayed Created and its
   services died on name-resolution errors.
2. The gate stack's Traefik discovered the dev stack's containers over the
   shared Docker socket (same `traefik.*` labels, no project constraint) and
   load-balanced across them, half on a network it cannot reach, so the page
   hung.

These tests pin both fixes without a stack and without a Docker daemon:

- `scripts/check_gateway_ports_free.sh` refuses when another project publishes
  host port 80 or 443, run here against a STUB `docker` on PATH;
- its refusal ends with one line that says how to start this stack beside the
  holder, the same line whoever holds the ports (issue #2326): it names the setting
  of every host port the compose files of `make prod`, `make up`, and the gate
  publish without a profile, compared here with those files as parsed (their `ports`
  and `profiles`; `include`, `extends`, host networking, and a compose file the user
  adds are not read), and under `make stack-up`, where make sets those from the base,
  it names another base instead. The line cannot promise that the ports a reader
  picks are free;
- a remedy that ends in "then run" names the make command that was refused: `make up`,
  `make dev`, `make prod`, or the gate a person ran, one to two makes above the guard
  (`make stack-up`, which names the stack too, is in tests/unit/test_extra_stack.py).
  Each gate is run here through real `make` with every other target its recipe runs
  replaced by an empty rule and stubs for the tools it calls. The targets that must
  have a name are read from the Makefile's rules (prerequisites and `$(MAKE) <target>`
  or `$(SUBMAKE) <target>`; a gate started any other way is not seen);
- `make up`, `dev`, `prod`, and the gate's `_master-stack-up` run that guard
  first, with the project name docker compose itself reports for the checkout
  (dev) or the gate project (gate); exercised through real `make` in a scratch
  copy of the checkout, so a refusal provably stops `docker compose up`, with
  DOCKER_HOST pointed at a dead socket so a call that bypassed the stub could
  not reach a real daemon;
- `make restart` recreates a Traefik that still carries the removed
  `traefik.yml` mount before restarting (restarting it would fail to start);
- the compose Traefik command constrains discovery to its own compose project
  and is the only static configuration source;
- the gateway address follows HERD_GATEWAY_BIND (issue #1256): the Makefile
  derives GATEWAY_HOST from the environment or `.env` the way compose does,
  `make gateway-url` prints it, and the guard's remedies, the `make logs` line,
  the `make everything` banner, the gate's health wait, and the load test's
  host all name it, proven through real `make` with a scratch `.env`;
- `make logs` (issue #1745) follows the stack that is running: this checkout's
  project when it has a container, running or stopped, else the one HERD stack
  (its traefik service holds the ports; the script's --list marks it) holding this
  stack's gateway ports after a line naming it, else nothing, listing each holder
  and failing, every line on stderr; SERVICE narrows every follow and is refused
  unless it is service names, as is SERVICES on the command line; the follow is
  exec'd, so docker's parent is make itself, as before;
- the gateway's host ports are HERD_GATEWAY_HTTP_PORT and HERD_GATEWAY_HTTPS_PORT
  (default 80 and 443): the guard asks Docker about exactly the two ports THIS
  stack is about to bind, so a stack on other gateway ports passes it beside a holder
  of 80 and 443 and a second stack on the same ones is refused; the Makefile reads both
  from the environment or `.env` as it reads the bind, passes them to both guards,
  and GATEWAY_URL (so every exported harness URL) carries a non-default HTTPS port;
- `make up` (and `make dev`) ends, after a successful compose up only, with one line
  naming that URL and the .env settings the superadmin came from, expanding nothing
  but GATEWAY_URL, so no password is read or printed; `make seed` ends, after a
  successful seed only, with the URL, the seeded topology to open, and the demo
  sign-in the seed's ACL fixtures create, while the gate's `_everything-seed`
  prints none of them (a stub `uv` stands in for the seed);
- every line that tells a person where to open HERD (those two, the `stack-up` and
  `everything` banners, and the dev and gate guards' "use it as is" remedy) prints
  GATEWAY_URL_TO_OPEN (issue #2116): on a loopback host (localhost, 127.*) the URL
  is followed by a hint that it works on this machine only, naming
  HERD_GATEWAY_BIND and .env.example, one wording for the default bind
  and another for a loopback bind, and on any other address by nothing; only
  gateway-url, the gate's health wait, and the three `make logs` lines still name
  the bare GATEWAY_URL in a recipe, and GATEWAY_URL itself stays bare.
"""

import os
import re
import shutil
import signal
import stat
import subprocess
import textwrap
import time
from pathlib import Path

import pytest
import yaml

from tests.unit.test_compose_ports import (
    Replaced,
    _args,
    _host_binding,
    _load_compose_text,
    _makefile_value,
    _published,
    _render,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_gateway_ports_free.sh"
CERTS_SCRIPT = REPO_ROOT / "scripts" / "make_certs.sh"
INIT_CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_init_files_readable.sh"
MAKEFILE = REPO_ROOT / "Makefile"
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
DEV_OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
STALE_STATIC_FILE = REPO_ROOT / "infra" / "traefik" / "traefik.yml"

PROJECT_INTERPOLATION = "${COMPOSE_PROJECT_NAME:?"
SEP = "|"
# The fields the script asks `docker ps` for, in the order the stub answers them.
PS_FORMAT = (
    '{{.Label "com.docker.compose.project"}}|{{.Names}}|'
    '{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project.working_dir"}}'
)
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
REAL_DOCKER = shutil.which("docker")
HAS_MAKE = shutil.which("make") is not None

# Every variable that steers the derived gateway address. A shell (or a parent
# `make test-root`, which exports the last two) must not leak them into a test.
GATEWAY_ENV = (
    "HERD_GATEWAY_BIND",
    "HERD_GATEWAY_HOST",
    "HERD_BASE_URL",
    "E2E_HOST_BASE_URL",
    "HERD_GATEWAY_HTTP_PORT",
    "HERD_GATEWAY_HTTPS_PORT",
    "HERD_GATEWAY_DASHBOARD_PORT",
    "POSTGRES_PORT",
    "HERD_NATS_PORT",
    "HERD_NATS_MONITOR_PORT",
    "HERD_SELENIUM_PORT",
    "HERD_SELENIUM_VNC_PORT",
    "NATS_URL_HOST",
    "SELENIUM_HUB",
    "STACK",
    "STACK_PORT_BASE",
    "HERD_STACK_PORT_BASE",
    "HERD_GATE_GOAL",
    "COMPOSE_FILE",
    "CORS_ORIGINS",
    "HERD_E2E_ARTIFACT_DIR",
)
BOUND = "192.0.2.10"  # TEST-NET-1, never a real host


def _compose_available() -> bool:
    if REAL_DOCKER is None:
        return False
    probe = subprocess.run([REAL_DOCKER, "compose", "version"], capture_output=True, timeout=30)
    return probe.returncode == 0


HAS_COMPOSE = _compose_available()


def _stub_docker(
    tmp_path: Path,
    holders: dict[str, list[tuple]],
    *,
    ps_rc: int = 0,
    compose_name: str | None = None,
    forward_compose_config: bool = False,
    traefik_mounts: str | None = None,
    own_containers: str | None = None,
):
    """A fake `docker`.

    - `docker ps --filter publish=<port>` answers from `holders` (port to a list
      of (compose project, container name[, working dir[, compose service]])),
      one `<project>|<name>|<service>|<working dir>` line each, the fields of
      PS_FORMAT, which the script must ask for.
    - `docker compose config` prints `name: <compose_name>`, or runs the REAL
      docker compose when `forward_compose_config` (rendering needs no daemon),
      or fails when neither is given.
    - `docker compose ps -q traefik` prints a container id when `traefik_mounts`
      is given, and `docker inspect` prints `traefik_mounts`.
    - Any other `docker compose ps` lists the checkout's own project as compose
      does: a header line unless quiet (`-q`, `--quiet`), then the one container
      when `own_containers` is `running`, or `exited` and every container is asked
      for (`-a`, `--all`); a combined `-aq` or `-qa` counts as both.
    - Everything else is recorded, one line per call, in calls.log and exits 0.
    """
    stub_dir = tmp_path / "stub"
    bin_dir = stub_dir / "bin"
    bin_dir.mkdir(parents=True)
    answers = stub_dir / "answers"
    answers.mkdir()
    for port, rows in holders.items():
        lines = []
        for row in rows:
            proj, name, workdir, service = (*row, "", "")[:4]
            lines.append(f"{proj}{SEP}{name}{SEP}{service}{SEP}{workdir}\n")
        (answers / port).write_text("".join(lines))
    if compose_name is not None:
        (stub_dir / "compose_name").write_text(compose_name)
    if traefik_mounts is not None:
        (stub_dir / "mounts").write_text(traefik_mounts)
    if own_containers is not None:
        (stub_dir / "own").write_text(own_containers)
    calls = stub_dir / "calls.log"
    forward = f'exec "{REAL_DOCKER}" "$@"' if forward_compose_config else "exit 1"
    stub = bin_dir / "docker"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            d="{stub_dir}"
            if [ "$1" = "ps" ]; then
                echo "$*" >> "$d/ps.log"
                [ {ps_rc} -eq 0 ] || exit {ps_rc}
                for arg in "$@"; do
                    case "$arg" in
                        publish=*) port="${{arg#publish=}}" ;;
                    esac
                done
                if [ -f "$d/answers/$port" ]; then cat "$d/answers/$port"; fi
                exit 0
            fi
            if [ "$1" = "inspect" ]; then
                echo "$*" >> "$d/calls.log"
                cat "$d/mounts"
                exit 0
            fi
            if [ "$1" = "compose" ]; then
                case " $* " in
                    *" config "*)
                        if [ -f "$d/compose_name" ]; then
                            echo "name: $(cat "$d/compose_name")"
                            echo "services: {{}}"
                            exit 0
                        fi
                        {forward}
                        ;;
                    *" ps -q traefik "*)
                        if [ -f "$d/mounts" ]; then echo "cafe0001"; fi
                        exit 0
                        ;;
                    *" ps "*)
                        all=no; quiet=no
                        for arg in "$@"; do
                            case "$arg" in
                                -a|--all) all=yes ;;
                                -q|--quiet) quiet=yes ;;
                                -aq|-qa) all=yes; quiet=yes ;;
                            esac
                        done
                        [ "$quiet" = yes ] || echo "NAME  IMAGE  SERVICE  STATUS"
                        if [ -f "$d/own" ]; then
                            state=$(cat "$d/own")
                            if [ "$state" = running ] || [ "$all" = yes ]; then echo "cafe0002"; fi
                        fi
                        exit 0
                        ;;
                esac
            fi
            echo "$*" >> "$d/calls.log"
            exit 0
            """
        )
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    for name in (
        "COMPOSE_PROJECT_NAME",
        "HERD_GATE_PROJECT",
        "MAKEFLAGS",
        "MFLAGS",
        "MAKELEVEL",
        *GATEWAY_ENV,
    ):
        env.pop(name, None)
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    return env, calls


def _calls(calls: Path) -> list[str]:
    return calls.read_text().splitlines() if calls.exists() else []


def _run_script(env, *args, cwd=None):
    return subprocess.run(
        ["sh", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=cwd,
    )


# -- the script ---------------------------------------------------------------


def test_ports_free_exits_zero_silently(tmp_path):
    env, _ = _stub_docker(tmp_path, {})
    result = _run_script(env, "herd-public")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_both_gateway_ports_are_asked_about_by_host_port(tmp_path):
    env, _ = _stub_docker(tmp_path, {})
    _run_script(env, "herd-public")
    asked = (tmp_path / "stub" / "ps.log").read_text().splitlines()
    filters = sorted(a.split("--filter ")[1].split()[0] for a in asked)
    assert filters == ["publish=443", "publish=80"], asked
    # The stub answers these fields in this order, so the script must ask for them.
    assert all(a.endswith(f"--format {PS_FORMAT}") for a in asked), asked


def test_this_checkouts_gate_refuses_with_both_remedies(tmp_path):
    env, _ = _stub_docker(
        tmp_path, {"443": [("herd-public-gate", "herd-public-gate-traefik-1", "/w/HERD-public")]}
    )
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    out = result.stdout
    assert "Refusing to start compose project herd-public" in out
    assert "Held by compose project herd-public-gate (started from /w/HERD-public)." in out
    assert "That is this checkout's seeded gate stack" in out and "'make everything'" in out
    assert "use it as is at https://localhost" in out
    assert (
        "run 'make gate-down' (this PURGES the gate stack's database), then run 'make up'." in out
    )


def test_gate_stack_on_80_only_also_refuses(tmp_path):
    env, _ = _stub_docker(tmp_path, {"80": [("herd-public-gate", "herd-public-gate-traefik-1")]})
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    assert "Held by compose project herd-public-gate." in result.stdout


def test_another_checkouts_gate_gets_the_exact_teardown_command(tmp_path):
    """A gate stack this checkout's `make gate-down` would not purge must not be
    called ours, even when its working directory label points here."""
    env, _ = _stub_docker(tmp_path, {"443": [("herd-other-gate", "t", str(tmp_path))]})
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    result = _run_script(env, "herd-public", cwd=tmp_path)
    assert result.returncode == 1
    out = result.stdout
    assert f"Held by compose project herd-other-gate (started from {tmp_path})." in out
    assert "'make everything' in another" in out
    assert "this checkout's" not in out
    assert "'docker compose -p herd-other-gate --profile e2e down -v --remove-orphans'" in out
    assert "then run 'make up' here." in out


def test_retry_text_is_the_callers(tmp_path):
    env, _ = _stub_docker(tmp_path, {"443": [("herd-public-gate", "t")]})
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    result = _run_script(env, "herd-x-gate", "rerun the gate")
    assert result.returncode == 1
    assert "then rerun the gate." in result.stdout
    assert "'make up'" not in result.stdout
    # An empty text, which the Makefile passes under STACK, is the default one.
    assert "then run 'make up'." in _run_script(env, "herd-x-gate", "").stdout


def test_gateway_host_names_the_address_in_both_gate_remedies(tmp_path):
    """HERD_GATEWAY_HOST (the Makefile's GATEWAY_HOST) replaces localhost in the
    'serving' and 'use it as is' lines, for this checkout's gate and another's."""
    for holder, own_gate in (("herd-public-gate", "herd-public-gate"), ("herd-x-gate", "")):
        env, _ = _stub_docker(tmp_path / holder, {"443": [(holder, "t")]})
        env["HERD_GATE_PROJECT"] = own_gate
        env["HERD_GATEWAY_HOST"] = BOUND
        result = _run_script(env, "herd-public")
        assert result.returncode == 1
        out = result.stdout
        assert f"serving https://{BOUND}" in out, out
        assert f"use it as is at https://{BOUND}, or" in out, out
        assert "localhost" not in out, out


def test_empty_gateway_host_falls_back_to_localhost(tmp_path):
    env, _ = _stub_docker(tmp_path, {"443": [("herd-public-gate", "t")]})
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    env["HERD_GATEWAY_HOST"] = ""
    result = _run_script(env, "herd-public")
    assert "use it as is at https://localhost, or" in result.stdout


def test_non_gate_project_refuses_without_gate_wording(tmp_path):
    rows = [("reportportal", "reportportal-gateway-1")]
    env, _ = _stub_docker(tmp_path, {"80": rows, "443": rows})
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    out = result.stdout
    assert out.count("Held by compose project reportportal.") == 1, out
    assert "docker compose -p reportportal down" in out
    assert "gate" not in out


def test_container_without_compose_project_refuses_by_name(tmp_path):
    env, _ = _stub_docker(tmp_path, {"443": [("", "some-proxy")]})
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    assert "Held by container some-proxy, which compose did not start." in result.stdout


PORT_SETTINGS_LINE = (
    "  Or give this stack host ports of its own: set each of HERD_GATEWAY_HTTP_PORT,"
    " HERD_GATEWAY_HTTPS_PORT, HERD_GATEWAY_DASHBOARD_PORT, POSTGRES_PORT, HERD_NATS_PORT,"
    " and HERD_NATS_MONITOR_PORT to a free port (see .env.example)."
)

HERD_HOLDER = ("herd-y", "herd-y-traefik-1", "/w/y", "traefik")


@pytest.mark.parametrize("ports", [("80",), ("443",), ("80", "443")], ids=["80", "443", "both"])
@pytest.mark.parametrize(
    "rows",
    [
        [("herd-public-gate", "herd-public-gate-traefik-1", "/w/HERD-public", "traefik")],
        [("herd-x-gate", "herd-x-gate-traefik-1", "/w/x", "traefik")],
        [HERD_HOLDER],
        [("reportportal", "reportportal-gateway-1", "/w/rp", "gateway")],
        [("", "some-proxy")],
        [HERD_HOLDER, ("", "some-proxy")],
        [("", "some-proxy"), ("reportportal", "reportportal-gateway-1"), HERD_HOLDER],
    ],
    ids=[
        "own-gate",
        "other-gate",
        "other-herd-stack",
        "other-project",
        "bare-container",
        "herd-and-container",
        "three-kinds",
    ],
)
def test_every_refusal_ends_naming_every_port_setting(tmp_path, rows, ports):
    """Whoever holds the ports, and whichever of the two is held, the last line is the
    same one, printed once: it names a setting for every host port a start publishes
    (issue #2326), so following it does not end on a port the check never looked at."""
    env, _ = _stub_docker(tmp_path, {port: rows for port in ports})
    env["HERD_GATE_PROJECT"] = "herd-public-gate"
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert lines[-1] == PORT_SETTINGS_LINE, result.stdout
    assert lines.count(PORT_SETTINGS_LINE) == 1


def test_the_gates_refusal_ends_with_the_same_line(tmp_path):
    """The gate passes its own retry text; its stack reads the same settings."""
    env, _ = _stub_docker(tmp_path, {"443": [HERD_HOLDER]})
    result = _run_script(env, "herd-public-gate", "rerun the gate")
    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == PORT_SETTINGS_LINE


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("base", ["unset", "environment", "dotenv"])
@pytest.mark.parametrize("target", ["up", "dev", "prod", "_master-stack-up"])
def test_a_start_without_a_base_ends_with_the_settings_line_through_make(tmp_path, target, base):
    """Only `make stack-up` has a base; a HERD_STACK_PORT_BASE exported in the caller's
    shell or set in `.env` must not turn another start's last line into the `stack-up`
    one."""
    dotenv = "HERD_STACK_PORT_BASE=20000\n" if base == "dotenv" else None
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, calls = _stub_docker(tmp_path, {"443": [HERD_HOLDER]}, compose_name="herd-public")
    if base == "environment":
        env["HERD_STACK_PORT_BASE"] = "20000"
    result = _make(root, target, env)
    assert result.returncode != 0
    assert result.stdout.splitlines()[-1] == PORT_SETTINGS_LINE, result.stdout
    assert "make stack-up" not in result.stdout
    assert not _ran_up(calls), _calls(calls)


# The compose files each start reads: `make prod`, `make up`, and the gate.
STARTS = {
    "prod": ["docker-compose.yml"],
    "up": ["docker-compose.yml", "docker-compose.override.yml"],
    "gate": _makefile_value("TEST_STACK_COMPOSE_FILE").split(":"),
}


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("target", "named"), [("prod", STARTS["prod"]), ("up", []), ("_master-stack-up", [])]
)
def test_the_compared_files_are_the_ones_each_start_reads(tmp_path, target, named):
    """STARTS against the `docker compose ... up` call each start makes through make:
    `make prod` names its files with `-f`; `make up` and the gate name none, so compose
    reads its default pair for the one and the gate's exported COMPOSE_FILE
    (TEST_STACK_COMPOSE_FILE, tests/unit/test_ai_mock_wiring.py) for the other."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public")
    assert _make(root, target, env).returncode == 0
    ups = [call for call in _calls(calls) if " up " in f" {call} "]
    assert len(ups) == 1, ups
    assert re.findall(r"(?<!\S)(?:-f|--file)[ =]?(\S+)", ups[0]) == named, ups


def _named_settings(line: str) -> set[str]:
    return set(re.findall(r"\b[A-Z][A-Z0-9_]*_PORT\b", line))


def _host_ports(texts: list[str], *, profiled: bool) -> set[str]:
    """What sets each host port the compose files `texts`, merged in order, publish: the
    variable's name, or the port as written when no variable sets it. Services with a
    profile, which a plain `up` does not start, count only when `profiled`. An entry
    with no host port (Docker picks a free one) cannot collide and is left out."""
    ports: dict[str, list] = {}
    profiles: dict[str, list] = {}
    for text in texts:
        for name, service in _load_compose_text(text).get("services", {}).items():
            for key, merged in (("ports", ports), ("profiles", profiles)):
                value = (service or {}).get(key) or []
                keep = [] if isinstance(value, Replaced) else merged.get(name, [])
                merged[name] = [*keep, *value]
    found: set[str] = set()
    for name, entries in ports.items():
        if profiles[name] and not profiled:
            continue
        for entry in entries:
            host_port = _host_binding(entry)[1]
            if host_port:
                names = re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", host_port)
                found.update(names or [f"{name}: {host_port}"])
    return found


def _line_against_compose(line: str, texts: list[str]) -> tuple[set[str], set[str]]:
    """(host ports a start publishes that `line` names no setting for, names in `line`
    that set no published port)."""
    named = _named_settings(line)
    return (
        _host_ports(texts, profiled=False) - named,
        named - _host_ports(texts, profiled=True),
    )


def _printed_settings_line(tmp_path: Path) -> str:
    env, _ = _stub_docker(tmp_path, {"443": [HERD_HOLDER]})
    return _run_script(env, "herd-public").stdout.splitlines()[-1]


@pytest.mark.parametrize("start", STARTS)
def test_the_line_names_every_host_port_a_start_publishes(tmp_path, start):
    """The printed line against the compose files: a host port published without a
    profile that the line does not name fails here, and so does a name that sets no
    port. A port moved under a profile stays named without harm."""
    texts = [(REPO_ROOT / name).read_text() for name in STARTS[start]]
    line = _printed_settings_line(tmp_path)
    assert _line_against_compose(line, texts) == (set(), set())


# A compose file of this test's own, publishing exactly the ports the line names, so the
# cases below judge the comparison and never fail on an edit of the real files.
SAMPLE = """\
services:
  traefik:
    image: x
    ports:
      - "${HERD_GATEWAY_BIND:-0.0.0.0}:${HERD_GATEWAY_HTTP_PORT:-80}:80"
      - "${HERD_GATEWAY_BIND:-0.0.0.0}:${HERD_GATEWAY_HTTPS_PORT:-443}:443"
      - "127.0.0.1:${HERD_GATEWAY_DASHBOARD_PORT:-8080}:8080"
  postgres:
    image: x
    ports:
      - "127.0.0.1:${POSTGRES_PORT:-5433}:5432"
  nats:
    image: x
    ports:
      - "127.0.0.1:${HERD_NATS_PORT:-4222}:4222"
      - "127.0.0.1:${HERD_NATS_MONITOR_PORT:-8222}:8222"
"""
NATS_PORT_ENTRY = '      - "127.0.0.1:${HERD_NATS_PORT:-4222}:4222"'


def _with_service(body: str) -> str:
    return SAMPLE.replace("services:\n", f"services:\n  added:\n    image: x\n{body}", 1)


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        (_with_service('    ports: ["127.0.0.1:${NEW_PORT:-9000}:9000"]\n'), {"NEW_PORT"}),
        (_with_service('    ports: ["${NEW_PORT:-9000}:9000/udp"]\n'), {"NEW_PORT"}),
        (
            _with_service('    ports: [{target: 9000, published: "${NEW_PORT:-9000}"}]\n'),
            {"NEW_PORT"},
        ),
        (_with_service('    ports: ["127.0.0.1:9000:9000"]\n'), {"added: 9000"}),
        (
            _with_service('    ports: ["${NEW_PORT:?set it}:9000"]\n    profiles: []\n'),
            {"NEW_PORT"},
        ),
        (
            SAMPLE.replace(
                NATS_PORT_ENTRY, f'{NATS_PORT_ENTRY}\n      - "${{NEW_PORT:-9000}}:9000"', 1
            ),
            {"NEW_PORT"},
        ),
        (SAMPLE.replace("${HERD_NATS_PORT:-4222}", "${BROKER_PORT:-4222}"), {"BROKER_PORT"}),
    ],
    ids=["new", "udp", "long-form", "literal", "empty-profiles", "second-entry", "renamed"],
)
def test_a_published_port_the_line_does_not_name_is_found(text, missing):
    assert text != SAMPLE
    assert _line_against_compose(PORT_SETTINGS_LINE, [text])[0] == missing


def _reordered(text: str) -> str:
    data = yaml.safe_load(text)
    data["services"] = dict(reversed(data["services"].items()))
    return yaml.safe_dump(data, sort_keys=False)


@pytest.mark.parametrize(
    "text",
    [
        _with_service('    ports: ["${NEW_PORT:-9000}:9000"]\n    profiles: [debug]\n'),
        SAMPLE.replace("\n  nats:\n", "\n  nats:\n    profiles: [broker]\n", 1),
        SAMPLE + '\n# ports: ["127.0.0.1:${NEW_PORT:-9000}:9000"]\n',
        _reordered(SAMPLE),
        SAMPLE,
        _with_service('    ports: ["9000"]\n    expose: ["9001"]\n'),
    ],
    ids=[
        "new-under-a-profile",
        "moved-under-a-profile",
        "comment",
        "reordered",
        "unchanged",
        "no-host-port",
    ],
)
def test_an_honest_compose_change_does_not_ask_for_a_new_line(text):
    assert _line_against_compose(PORT_SETTINGS_LINE, [text]) == (set(), set())


def test_a_name_that_sets_no_port_is_found():
    line = PORT_SETTINGS_LINE.replace("POSTGRES_PORT", "POSTGRESS_PORT")
    assert _line_against_compose(line, [SAMPLE]) == ({"POSTGRES_PORT"}, {"POSTGRESS_PORT"})


def test_a_later_file_can_add_a_port_or_a_profile():
    port = 'services:\n  nats:\n    ports: ["${NEW_PORT:-9000}:9000"]\n'
    assert _line_against_compose(PORT_SETTINGS_LINE, [SAMPLE, port])[0] == {"NEW_PORT"}
    both = port + "    profiles: [broker]\n"
    assert _line_against_compose(PORT_SETTINGS_LINE, [SAMPLE, both]) == (set(), set())


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize("start", STARTS)
def test_following_the_line_shares_no_host_port_with_a_stack_on_the_defaults(tmp_path, start):
    """What a person who follows the line gets, rendered by docker compose itself: with
    each named setting moved, no host port is one a HERD stack on the defaults holds."""
    args = _args(STARTS[start], False)

    def host_ports(names) -> set[str]:
        moved = {name: str(20000 + i) for i, name in enumerate(sorted(names))}
        return {port for *_, port in _published(_render(REPO_ROOT, args, tmp_path, moved))}

    held = host_ports([])
    assert {"80", "443"} <= held
    assert held & host_ports(_named_settings(_printed_settings_line(tmp_path))) == set()


def test_the_file_the_line_points_at_shows_every_setting_it_names():
    text = (REPO_ROOT / ".env.example").read_text()
    for name in _named_settings(PORT_SETTINGS_LINE):
        assert re.search(rf"^# {name}=\d+$", text, re.MULTILINE), name


@pytest.mark.parametrize("document", ["docs/TROUBLESHOOTING.md", "docs/specs/DEVELOPMENT.md"])
def test_the_documents_quote_the_line_as_printed(document):
    assert PORT_SETTINGS_LINE in (REPO_ROOT / document).read_text()


def test_an_extra_stacks_refusal_names_another_base_not_the_settings(tmp_path):
    """Under `make stack-up` make sets every port from the base, whatever .env says, so
    the settings would change nothing; the last line names what does."""
    env, _ = _stub_docker(tmp_path, {"20443": [("herd-y-gate", "t", "", "traefik")]})
    env.update(
        HERD_STACK_PORT_BASE="20000",
        HERD_GATEWAY_HTTP_PORT="20080",
        HERD_GATEWAY_HTTPS_PORT="20443",
    )
    result = _run_script(env, "herd-x")
    assert result.returncode == 1
    out = result.stdout
    assert out.splitlines()[-1] == (
        "  Or give this stack another port base, one no other stack uses: make stack-up"
        " STACK=herd-x STACK_PORT_BASE=<base>. Every host port follows the base."
    )
    assert _named_settings(out) == set()
    assert "then run 'make stack-up STACK=herd-x STACK_PORT_BASE=20000' here." in out
    assert "'make up'" not in out


def test_list_mode_and_free_ports_never_print_the_port_settings_line(tmp_path):
    env, _ = _stub_docker(tmp_path, {"443": [("reportportal", "r")]})
    listed = _run_script(env, "--list", "herd-public")
    assert listed.returncode == 0
    assert listed.stdout == "project reportportal other\n"
    env, _ = _stub_docker(tmp_path / "free", {})
    assert _run_script(env, "herd-public").stdout == ""


def test_our_own_project_holding_the_ports_is_allowed(tmp_path):
    rows = [("herd-public", "herd-public-traefik-1")]
    env, _ = _stub_docker(tmp_path, {"80": rows, "443": rows})
    result = _run_script(env, "herd-public")
    assert result.returncode == 0, result.stdout
    assert result.stdout == ""


def test_own_project_does_not_hide_another_holder(tmp_path):
    env, _ = _stub_docker(
        tmp_path,
        {"443": [("herd-public", "herd-public-traefik-1"), ("herd-public-gate", "t")]},
    )
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    assert "Held by compose project herd-public-gate." in result.stdout


def test_list_mode_prints_only_the_holders_that_are_not_ours(tmp_path):
    env, _ = _stub_docker(
        tmp_path,
        {
            "80": [("herd-public", "a"), ("", "proxy"), ("rp", "rp-gateway-1", "", "gateway")],
            "443": [("", "proxy"), ("herd-public-gate", "t", "/w", "traefik")],
        },
    )
    result = _run_script(env, "--list", "herd-public")
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "container proxy",
        "project rp other",
        "project herd-public-gate herd",
    ]


@pytest.mark.parametrize(
    ("rows", "listed"),
    [
        ({"80": [("p", "p-traefik-1", "", "traefik")]}, "project p herd"),
        ({"443": [("p", "p-traefik-1", "/w|x", "traefik")]}, "project p herd"),
        (
            {
                "80": [("p", "p-traefik-1", "", "traefik")],
                "443": [("p", "p-traefik-1", "", "traefik")],
            },
            "project p herd",
        ),
        ({"80": [("p", "p-gateway-1", "", "gateway")]}, "project p other"),
        ({"80": [("p", "p-x-1", "", "")]}, "project p other"),
        # A HERD stack's ports are all held by its traefik: one other holder of the
        # same project makes it not one, on either port.
        (
            {"80": [("p", "p-traefik-1", "", "traefik")], "443": [("p", "p-nginx-1", "", "nginx")]},
            "project p other",
        ),
        (
            {"443": [("p", "p-nginx-1", "", "nginx"), ("p", "p-traefik-1", "", "traefik")]},
            "project p other",
        ),
    ],
)
def test_list_mode_marks_a_project_whose_traefik_holds_the_ports_as_herd(tmp_path, rows, listed):
    env, _ = _stub_docker(tmp_path, rows)
    result = _run_script(env, "--list", "herd-public")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [listed]


def test_the_start_guard_reads_the_working_dir_after_the_service_field(tmp_path):
    """The start guard consumes the same `docker ps` lines: the service field sits
    before the working directory, which still comes last and may hold a `|`."""
    env, _ = _stub_docker(tmp_path, {"443": [("herd-x-gate", "t", "/w/a|b", "traefik")]})
    result = _run_script(env, "herd-public")
    assert result.returncode == 1
    assert "Held by compose project herd-x-gate (started from /w/a|b)." in result.stdout
    assert "traefik" not in result.stdout


def test_docker_unreachable_is_a_distinct_failure(tmp_path):
    env, _ = _stub_docker(tmp_path, {}, ps_rc=1)
    result = _run_script(env, "herd-public")
    assert result.returncode == 2
    assert "Could not ask Docker" in result.stderr


def test_missing_project_argument_is_a_usage_error(tmp_path):
    env, _ = _stub_docker(tmp_path, {})
    result = _run_script(env)
    assert result.returncode == 2
    assert "usage:" in result.stderr


def test_empty_project_name_fails_closed(tmp_path):
    env, _ = _stub_docker(tmp_path, {})
    result = _run_script(env, "")
    assert result.returncode == 2
    assert "Could not determine this checkout's compose project name" in result.stderr


def test_script_header_states_the_two_port_scope():
    header = SCRIPT.read_text().split("set -u", 1)[0]
    assert "Only this stack's two gateway host ports are checked, by" in header
    assert "HERD_GATEWAY_HTTP_PORT and HERD_GATEWAY_HTTPS_PORT" in header


def _asked_ports(tmp_path: Path) -> list[str]:
    asked = (tmp_path / "stub" / "ps.log").read_text().splitlines()
    return sorted(a.split("--filter publish=")[1].split()[0] for a in asked)


@pytest.mark.parametrize(
    ("variables", "asked"),
    [
        ({}, ["443", "80"]),
        ({"HERD_GATEWAY_HTTP_PORT": "", "HERD_GATEWAY_HTTPS_PORT": ""}, ["443", "80"]),
        (
            {"HERD_GATEWAY_HTTP_PORT": "10080", "HERD_GATEWAY_HTTPS_PORT": "10443"},
            ["10080", "10443"],
        ),
        ({"HERD_GATEWAY_HTTPS_PORT": "8443"}, ["80", "8443"]),
        ({"HERD_GATEWAY_HTTP_PORT": "65535", "HERD_GATEWAY_HTTPS_PORT": "1"}, ["1", "65535"]),
    ],
)
def test_the_ports_asked_about_are_this_stacks_gateway_ports(tmp_path, variables, asked):
    env, _ = _stub_docker(tmp_path, {})
    env.update(variables)
    result = _run_script(env, "herd-public")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _asked_ports(tmp_path) == asked


def test_a_stack_on_other_ports_starts_beside_the_holder_of_80_and_443(tmp_path):
    rows = [("herd-public-gate", "herd-public-gate-traefik-1")]
    env, _ = _stub_docker(tmp_path, {"80": rows, "443": rows})
    env.update(HERD_GATEWAY_HTTP_PORT="10080", HERD_GATEWAY_HTTPS_PORT="10443")
    result = _run_script(env, "herd-lanestack")
    assert result.returncode == 0, result.stdout
    assert result.stdout == ""


@pytest.mark.parametrize("held", ["10080", "10443"])
def test_a_second_stack_on_the_same_ports_is_refused_with_its_url(tmp_path, held):
    env, _ = _stub_docker(tmp_path, {held: [("herd-one-gate", "t")]})
    env.update(
        HERD_GATEWAY_HTTP_PORT="10080",
        HERD_GATEWAY_HTTPS_PORT="10443",
        HERD_GATEWAY_HOST=BOUND,
    )
    result = _run_script(env, "herd-two")
    assert result.returncode == 1
    out = result.stdout
    assert "another stack already publishes host port 10080 or 10443." in out
    assert "Held by compose project herd-one-gate." in out
    assert f"use it as is at https://{BOUND}:10443, or" in out
    assert "port 80 " not in out and "443." not in out.replace("10443.", "")


@pytest.mark.parametrize("bad", ["abc", "0", "080", "65536", "123456", "-1", "80 443", "8o", " 80"])
@pytest.mark.parametrize("variable", ["HERD_GATEWAY_HTTP_PORT", "HERD_GATEWAY_HTTPS_PORT"])
def test_a_port_that_is_not_a_port_number_is_a_usage_error(tmp_path, variable, bad):
    env, _ = _stub_docker(tmp_path, {})
    env[variable] = bad
    result = _run_script(env, "herd-public")
    assert result.returncode == 2
    assert "Not a host port number" in result.stderr
    assert not (tmp_path / "stub" / "ps.log").exists()


# -- the Makefile wiring ------------------------------------------------------


def _rule(target: str, text: str | None = None) -> tuple[list[str], list[str]]:
    """(prerequisites, recipe lines) of `target`'s rule, help comment dropped."""
    lines = (text if text is not None else MAKEFILE.read_text()).splitlines()
    for i, line in enumerate(lines):
        if line.startswith(f"{target}:") and not line.startswith(f"{target}::"):
            prereqs = line[len(target) + 1 :].split("##")[0].split()
            recipe = []
            for body in lines[i + 1 :]:
                if not body.startswith("\t"):
                    break
                recipe.append(body)
            return prereqs, recipe
    raise AssertionError(f"no rule for {target}")


def test_up_stays_an_alias_of_dev():
    prereqs, recipe = _rule("up")
    assert prereqs == ["dev"] and recipe == []


@pytest.mark.parametrize("target", ["dev", "prod"])
def test_start_targets_depend_on_the_guard(target):
    prereqs, _ = _rule(target)
    assert "_assert-gateway-ports-free" in prereqs, prereqs


def test_dev_guard_asks_compose_for_the_project_name():
    _, recipe = _rule("_assert-gateway-ports-free")
    text = "\n".join(recipe)
    assert "$$($(COMPOSE_OWN_PROJECT_CMD))" in text
    assert "scripts/check_gateway_ports_free.sh" in text
    assert 'HERD_GATEWAY_HOST="$(GATEWAY_HOST)"' in text
    assert "DEV_PROJECT" not in text
    assert "$(MAKE)" not in text and "SUBMAKE" not in text
    assert not any(line.lstrip("\t").startswith("-") for line in recipe)
    definition = [
        line
        for line in MAKEFILE.read_text().splitlines()
        if line.startswith("COMPOSE_OWN_PROJECT_CMD")
    ]
    assert definition == [
        "COMPOSE_OWN_PROJECT_CMD = docker compose config 2>/dev/null | sed -n 's/^name: //p' "
        "| head -n 1"
    ]


def test_gate_stack_up_depends_on_the_gate_guard():
    prereqs, _ = _rule("_master-stack-up")
    assert prereqs[0] == "_assert-gate-ports-free", prereqs
    _, recipe = _rule("_assert-gate-ports-free")
    assert len(recipe) == 1, recipe
    line = recipe[0]
    assert 'sh scripts/check_gateway_ports_free.sh "$(GATE_PROJECT)"' in line
    assert 'HERD_GATEWAY_HOST="$(GATEWAY_HOST)"' in line
    assert not line.lstrip("\t").startswith("-")
    for word in ("$(MAKE)", "exit", "exec"):
        assert word not in line


def _checkout(
    tmp_path: Path, dirname: str, compose: bool = False, dotenv: str | None = None
) -> Path:
    """A scratch copy of the checkout's Makefile, guard script, and the
    certificate script the start targets also run (issue #1239), the init file
    check and a readable init file (issue #2117), with a scratch `.env` holding
    `dotenv` when given."""
    root = tmp_path / dirname
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    shutil.copy2(CERTS_SCRIPT, root / "scripts" / CERTS_SCRIPT.name)
    shutil.copy2(INIT_CHECK_SCRIPT, root / "scripts" / INIT_CHECK_SCRIPT.name)
    # The start targets also check the Postgres init file (issue #2117).
    init_sql = root / "infra" / "postgres" / "init.sql"
    init_sql.parent.mkdir(parents=True)
    init_sql.write_text("SELECT 1;\n")
    init_sql.chmod(0o644)
    if compose:
        (root / "docker-compose.yml").write_text("services:\n  a:\n    image: busybox\n")
    if dotenv is not None:
        (root / ".env").write_text(dotenv)
    return root


def _make(root: Path, target: str, env, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "-s", "-C", str(root), *args, target],
        env={**env, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _ran_up(calls: Path) -> bool:
    return any(" up " in f" {c} " for c in _calls(calls))


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("target", ["up", "dev", "prod"])
def test_refusal_stops_compose_up_through_real_make(tmp_path, target):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(
        tmp_path, {"443": [("herd-public-gate", "t")]}, compose_name="herd-public"
    )
    result = _make(root, target, env)
    assert result.returncode != 0
    assert "Held by compose project herd-public-gate." in result.stdout
    assert "That is this checkout's seeded gate stack" in result.stdout
    assert not _ran_up(calls), _calls(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("target", ["dev", "prod"])
def test_free_ports_let_compose_up_run_through_real_make(tmp_path, target):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public")
    result = _make(root, target, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert any(c.startswith("compose") and "up --build -d" in c for c in _calls(calls))


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("dirname", "compose_name"),
    [("HERD_Public", "herd_public"), ("HERD.v2", "herdv2")],
)
def test_own_running_stack_is_allowed_when_compose_name_differs_from_dev_project(
    tmp_path, dirname, compose_name
):
    """DEV_PROJECT maps `_` and `.` to `-`; compose keeps `_` and drops `.`. The
    guard must judge by the name compose reports, or it refuses our own stack."""
    root = _checkout(tmp_path, dirname)
    rows = [(compose_name, f"{compose_name}-traefik-1")]
    env, calls = _stub_docker(tmp_path, {"80": rows, "443": rows}, compose_name=compose_name)
    result = _make(root, "up", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Refusing" not in result.stdout
    assert _ran_up(calls)


@pytest.mark.skipif(not (HAS_MAKE and HAS_COMPOSE), reason="make or docker compose missing")
@pytest.mark.parametrize(
    ("dirname", "compose_name"),
    [("HERD_Public", "herd_public"), ("HERD.v2", "herdv2")],
)
def test_own_stack_allowed_by_the_name_real_compose_derives(tmp_path, dirname, compose_name):
    """Same, with the name coming from the real `docker compose config` of a
    scratch project directory (rendering needs no daemon)."""
    root = _checkout(tmp_path, dirname, compose=True)
    rows = [(compose_name, f"{compose_name}-traefik-1")]
    env, calls = _stub_docker(tmp_path, {"443": rows}, forward_compose_config=True)
    result = _make(root, "up", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _ran_up(calls)
    # And a foreign holder is still refused under that name.
    env2, calls2 = _stub_docker(
        tmp_path / "second", {"443": [("herd-public-gate", "t")]}, forward_compose_config=True
    )
    refused = _make(root, "up", env2)
    assert refused.returncode != 0
    assert f"Refusing to start compose project {compose_name}:" in refused.stdout
    assert not _ran_up(calls2)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_compose_that_cannot_answer_fails_closed_through_real_make(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {})  # no compose_name, no forward: config fails
    result = _make(root, "up", env)
    assert result.returncode != 0
    assert "Could not determine this checkout's compose project name" in result.stderr
    assert not _ran_up(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_foreign_stack_stops_the_gate_stack_up_through_real_make(tmp_path):
    root = _checkout(tmp_path, "herd-wt")
    env, calls = _stub_docker(tmp_path, {"443": [("herd-public-gate", "t", "/w/HERD-public")]})
    result = _make(root, "_master-stack-up", env)
    assert result.returncode != 0
    assert "Refusing to start compose project herd-wt-gate:" in result.stdout
    assert "'docker compose -p herd-public-gate --profile e2e down -v --remove-orphans'" in (
        result.stdout
    )
    assert "then run 'make _master-stack-up' here." in result.stdout
    assert not _ran_up(calls), _calls(calls)


def _then_run(result: subprocess.CompletedProcess) -> list[str]:
    """Every command the refusal tells the reader to run once the ports are free."""
    assert "Refusing to start compose project" in result.stdout, result.stdout + result.stderr
    return re.findall(r"then (?:re)?run (.*?)(?: here)?\.$", result.stdout, re.MULTILINE)


OWN_GATE = ("herd-public-gate", "t", "/w/HERD-public", "traefik")
OTHER_GATE = ("herd-x-gate", "t", "/w/x", "traefik")


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("holder", [OWN_GATE, OTHER_GATE], ids=["own-gate", "other-gate"])
@pytest.mark.parametrize(
    ("goals", "command"),
    [
        (("up",), "make up"),
        (("dev",), "make dev"),
        (("prod",), "make prod"),
        (("prod", "seed"), "make prod"),
        (("prod", "up"), "make prod up"),
    ],
    ids=["up", "dev", "prod", "prod-then-another-goal", "two-starts"],
)
def test_a_start_refusal_names_the_start_that_was_refused(tmp_path, goals, command, holder):
    """`make prod` must not send its reader to `make up`, which starts another stack
    (issue #2326); `make stack-up` has its own test in tests/unit/test_extra_stack.py."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {"443": [holder]}, compose_name="herd-public")
    result = _make(root, goals[-1], env, *goals[:-1])
    assert result.returncode != 0
    assert _then_run(result) == [f"'{command}'"], result.stdout
    assert not _ran_up(calls), _calls(calls)


def _gate_targets() -> list[str]:
    """Every public target whose run reaches `_master-stack-up`, read from the rules: a
    recipe or prerequisite that names it, or names a target that does."""
    names = re.findall(r"^([A-Za-z][\w-]*):(?!=)", MAKEFILE.read_text(), re.MULTILINE)
    reached = {"_master-stack-up"}
    while True:
        more = {
            name
            for name in names
            if name not in reached and reached & set(_starts_of(name)) - {name}
        }
        if not more:
            return sorted(reached - {"_master-stack-up"})
        reached |= more


def _starts_of(target: str) -> list[str]:
    """The targets `target` runs: its prerequisites and its recipe's sub-makes."""
    prereqs, recipe = _rule(target)
    return prereqs + re.findall(r"\$\((?:SUB)?MAKE\) ([\w-]+)", "\n".join(recipe))


def test_every_target_that_starts_the_gate_stack_is_a_gate_make_can_name():
    """A new gate left out of GATE_TARGETS would name `_master-stack-up` instead."""
    assert _gate_targets() == sorted(_makefile_value("GATE_TARGETS").split())


def _gate_checkout(tmp_path: Path, env: dict[str, str]) -> Path:
    """A scratch checkout whose gates run for real down to the ports guard: every other
    target a gate recipe runs is an empty rule (a GNUmakefile, which make prefers, reads
    the real Makefile and then replaces them, in every sub-make too), and the tools the
    recipes call directly are stubs that do nothing."""
    root = _checkout(tmp_path, "herd-wt")
    summary = REPO_ROOT / "scripts" / "gate_summary.py"
    shutil.copy2(summary, root / "scripts" / summary.name)
    (root / "frontend").mkdir()
    gates = _makefile_value("GATE_TARGETS").split()
    others = {name for gate in gates for name in _starts_of(gate)}
    others -= {*gates, "_master-stack-up"}
    assert {"gate-clean", "_clean-images", "_master-stack-down"} <= others
    rules = "".join(f"{name}:\n\t@:\n" for name in sorted(others))
    (root / "GNUmakefile").write_text(f"include Makefile\n{rules}")
    for tool in ("uv", "npm", "npx", "git"):
        stub = tmp_path / "stub" / "bin" / tool
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return root


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("shell", ["clean", "exports-both"])
@pytest.mark.parametrize("target", _makefile_value("GATE_TARGETS").split())
def test_a_gates_refusal_names_the_gate_that_was_run(tmp_path, target, shell):
    """Each gate run through make, down to the guard one to two makes below it.
    What the caller's shell exports names neither another gate nor a port base; and with
    nothing exported there, which make would pass on by itself, the name still arrives."""
    env, calls = _stub_docker(tmp_path, {"443": [OTHER_GATE]}, compose_name="herd-wt")
    root = _gate_checkout(tmp_path, env)
    if shell == "exports-both":
        env["HERD_GATE_GOAL"] = "everything" if target == "master" else "master"
        env["HERD_STACK_PORT_BASE"] = "20000"
    result = _make(root, target, env)
    assert result.returncode != 0
    assert _then_run(result) == [f"'make {target}'"], result.stdout + result.stderr
    # The settings line closes the refusal, right after that remedy; what a gate prints
    # later (the summary) is its own.
    after_remedy = result.stdout.split(f"then run 'make {target}' here.\n", 1)[1]
    assert after_remedy.splitlines()[0] == PORT_SETTINGS_LINE, result.stdout
    assert "make stack-up" not in result.stdout
    assert not _ran_up(calls), _calls(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("level", "exported", "command"),
    [
        ("0", "master", "make _master-stack-up"),
        ("1", "master-clean", "make master-clean"),
        ("1", "$(shell echo x); echo x", "make _master-stack-up"),
    ],
    ids=["outermost-ignores-it", "inner-inherits-it", "inner-takes-gate-names-only"],
)
def test_the_gate_stack_helper_names_the_gate_it_runs_under(tmp_path, level, exported, command):
    root = _checkout(tmp_path, "herd-wt")
    env, _ = _stub_docker(tmp_path, {"443": [OTHER_GATE]})
    env.update(MAKELEVEL=level, HERD_GATE_GOAL=exported)
    assert _then_run(_make(root, "_master-stack-up", env)) == [f"'{command}'"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_free_ports_let_the_gate_stack_up_run_through_real_make(tmp_path):
    root = _checkout(tmp_path, "herd-wt")
    env, calls = _stub_docker(tmp_path, {})
    result = _make(root, "_master-stack-up", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "compose -p herd-wt-gate up -d --build" in _calls(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_restart_recreates_a_traefik_with_the_removed_mount_first(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(
        tmp_path, {}, traefik_mounts="/etc/traefik/traefik.yml /etc/traefik/certs "
    )
    result = _make(root, "restart", env)
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = [c for c in _calls(calls) if c.startswith("compose")]
    assert recorded == ["compose up -d --no-deps --force-recreate traefik", "compose restart"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("mounts", [None, "/etc/traefik/dynamic.yml /etc/traefik/certs "])
def test_restart_only_restarts_a_current_traefik(tmp_path, mounts):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, traefik_mounts=mounts)
    result = _make(root, "restart", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [c for c in _calls(calls) if c.startswith("compose")] == ["compose restart"]


# -- make logs (issue #1745) ---------------------------------------------------

# The `make logs` lines for this checkout (compose project herd-public) on the
# default ports and bind. Every one goes to stderr: stdout carries only the logs.
LOGS_FOLLOW = (
    "Compose project herd-public has no containers; following compose project {project}, "
    "the one HERD stack holding gateway port 80 or 443 (https://localhost): "
    "docker compose -p {project} logs -f{services}\n"
)
LOGS_NOTHING = (
    "Compose project herd-public has no containers and no other container holds gateway "
    "port 80 or 443 (https://localhost): no stack to follow. Start this checkout's with "
    "'make up'; 'docker compose ls' lists the projects that are running.\n"
)
LOGS_NOT_ONE = (
    "Compose project herd-public has no containers, and the holders of gateway port 80 or "
    "443 (https://localhost) are not exactly one HERD stack (a compose project whose "
    "traefik service holds the port), so make logs follows none of them. Follow one with:\n"
)
HERD_LINE = "  compose project {p}, a HERD stack: docker compose -p {p} logs -f{services}"
OTHER_LINE = (
    "  compose project {p}, not a HERD stack (no traefik service of it holds the port): "
    "docker compose -p {p} logs -f{services}"
)
CONTAINER_LINE = "  container {p}, which compose did not start: docker logs -f {p}"
# The gate stack's Traefik: a HERD stack's gateway ports are held by its traefik service.
GATE = [("herd-public-gate", "herd-public-gate-traefik-1", "", "traefik")]
# SERVICE as given on the command line, and what it appends to `logs -f`.
SERVICE_ARGS = [
    ((), ""),
    (("SERVICE=reservations",), " reservations"),
    (("SERVICE=auth  traefik",), " auth traefik"),
]
SERVICE_REFUSED = (
    "SERVICE takes compose service names: letters and digits and . _ - only and none "
    "starting with -; got '{service}'"
)


def _failed_with(result: subprocess.CompletedProcess, message: str) -> None:
    """make failed, printed nothing on stdout, and its stderr is `message` and then
    make's own one line for the failed recipe."""
    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr.startswith(message), result.stderr
    rest = result.stderr[len(message) :].splitlines()
    assert len(rest) == 1 and rest[0].endswith("logs] Error 1"), result.stderr


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("args", "services"), SERVICE_ARGS)
@pytest.mark.parametrize("holders", [{}, {"80": GATE, "443": GATE}])
@pytest.mark.parametrize("state", ["running", "exited"])
def test_logs_follows_the_own_project_when_it_has_containers(
    tmp_path, state, holders, args, services
):
    """Unchanged from before #1745: a container of this checkout's project, running
    or stopped, and `make logs` follows it, whoever holds the gateway ports, without
    asking about them."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, holders, compose_name="herd-public", own_containers=state)
    result = _make(root, "logs", env, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert _calls(calls) == [f"compose logs -f{services}"]
    assert not (tmp_path / "stub" / "ps.log").exists()


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("args", "services"), SERVICE_ARGS)
@pytest.mark.parametrize(
    ("holders", "project"),
    [
        ({"80": GATE, "443": GATE}, "herd-public-gate"),
        ({"443": GATE}, "herd-public-gate"),
        ({"80": GATE}, "herd-public-gate"),
        # Our own project on the ports does not count (it has no containers here, so
        # the row is stale, but the script excludes it by name either way).
        (
            {
                "443": [
                    ("herd-public", "herd-public-traefik-1", "", "traefik"),
                    ("herd-other", "herd-other-traefik-1", "", "traefik"),
                ]
            },
            "herd-other",
        ),
    ],
)
def test_logs_follows_the_one_herd_stack_holding_the_gateway_ports(
    tmp_path, holders, project, args, services
):
    """No container of our own, one HERD stack (a project whose traefik holds the
    ports) on port 80 or 443: one line on stderr names it and why, then its logs
    are followed, with the same services, and stdout carries nothing else."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, holders, compose_name="herd-public")
    result = _make(root, "logs", env, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""
    assert result.stderr == LOGS_FOLLOW.format(project=project, services=services)
    assert _calls(calls) == [f"compose -p {project} logs -f{services}"]
    assert _asked_ports(tmp_path) == ["443", "80"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_logs_stops_when_nothing_holds_the_gateway_ports(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public")
    result = _make(root, "logs", env)
    _failed_with(result, LOGS_NOTHING)
    assert _calls(calls) == []
    assert _asked_ports(tmp_path) == ["443", "80"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("args", "services"), SERVICE_ARGS[:2])
@pytest.mark.parametrize(
    ("holders", "listed"),
    [
        (
            {
                "80": [("herd-a", "herd-a-traefik-1", "", "traefik")],
                "443": [("herd-b", "herd-b-traefik-1", "", "traefik")],
            },
            [
                HERD_LINE.format(p="herd-a", services="{services}"),
                HERD_LINE.format(p="herd-b", services="{services}"),
            ],
        ),
        (
            {"443": [("", "unlabelled-proxy"), *GATE]},
            [
                CONTAINER_LINE.format(p="unlabelled-proxy"),
                HERD_LINE.format(p="herd-public-gate", services="{services}"),
            ],
        ),
        (
            {"80": [("", "unlabelled-proxy")]},
            [CONTAINER_LINE.format(p="unlabelled-proxy")],
        ),
        # A compose project that is not a HERD stack: its port holder is not a
        # traefik service, so it is listed and not followed, alone or beside one.
        (
            {"80": [("reportportal", "reportportal-gateway-1", "/srv/rp", "gateway")]},
            [OTHER_LINE.format(p="reportportal", services="{services}")],
        ),
        (
            {"443": [("reportportal", "reportportal-gateway-1", "", "gateway"), *GATE]},
            [
                OTHER_LINE.format(p="reportportal", services="{services}"),
                HERD_LINE.format(p="herd-public-gate", services="{services}"),
            ],
        ),
        # One project holding the ports through its traefik AND another service is
        # not a HERD stack's shape: listed, not followed.
        (
            {"80": GATE, "443": [("herd-public-gate", "herd-public-gate-nginx-1", "", "nginx")]},
            [OTHER_LINE.format(p="herd-public-gate", services="{services}")],
        ),
    ],
)
def test_logs_does_not_guess_between_holders(tmp_path, holders, listed, args, services):
    """More than one holder, a holder that is not a compose project, or a project
    that is not a HERD stack: nothing is followed; each is listed on stderr, marked
    a HERD stack or not, with the command that follows it, and make fails."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, holders, compose_name="herd-public")
    result = _make(root, "logs", env, *args)
    expected = LOGS_NOT_ONE + "".join(line.format(services=services) + "\n" for line in listed)
    _failed_with(result, expected)
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_logs_fails_with_the_scripts_message_when_docker_cannot_be_asked(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public", ps_rc=1)
    result = _make(root, "logs", env)
    assert result.returncode != 0
    assert "Could not ask Docker which containers publish port 80." in result.stderr
    assert result.stdout == ""
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_logs_on_a_checkout_compose_cannot_name_leaves_the_error_to_compose(tmp_path):
    """compose config fails, so compose's own `logs` error is the one the user
    sees; nothing else is asked or followed."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {"443": GATE})
    result = _make(root, "logs", env)
    assert _calls(calls) == ["compose logs -f"]
    assert not (tmp_path / "stub" / "ps.log").exists()
    assert result.stdout == "" and result.stderr == ""


def _record_every_call(calls: Path) -> Path:
    """Make the stub record every call, those it answers included, in any.log."""
    stub = calls.parent / "bin" / "docker"
    stub.write_text(
        stub.read_text().replace('d="', 'echo "$*" >> "$(dirname "$0")/../any.log"\nd="', 1)
    )
    return calls.parent / "any.log"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    "service",
    [
        "-p herd-public-gate",
        "auth;true",
        "auth --tail=5",
        "`id`",
        "a/b",
        "a,b",
        # The only fault is a later word that is an option.
        "auth --timestamps",
        "auth -t",
    ],
)
def test_logs_refuses_a_service_that_is_not_a_compose_service_name(tmp_path, service):
    """SERVICE reaches the shell unquoted, so make stops on anything but service
    names before the recipe asks Docker anything (not even `compose config`); an
    option, in any word, or a second project cannot ride in on it."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {"443": GATE}, compose_name="herd-public")
    asked = _record_every_call(calls)
    result = _make(root, "logs", env, f"SERVICE={service}")
    assert result.returncode != 0
    assert SERVICE_REFUSED.format(service=service) in result.stderr
    assert not asked.exists()
    # The probe records calls: without SERVICE the same stub is asked.
    assert _make(root, "logs", env).returncode == 0
    assert asked.read_text().splitlines()[0] == "compose config"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_logs_refuses_services_given_on_the_command_line(tmp_path):
    """`make logs SERVICES=auth` (a typo for SERVICE) would replace the Makefile's
    list of services and follow everything: make stops before the recipe asks
    Docker anything and names SERVICE. From the environment it changes nothing
    (the Makefile's own assignment wins), so the target runs as usual."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public", own_containers="running")
    asked = _record_every_call(calls)
    result = _make(root, "logs", env, "SERVICES=auth")
    assert result.returncode != 0
    assert (
        "make logs takes SERVICE=<service>; SERVICES (from the command line) would replace "
        "the Makefile's list of services" in result.stderr
    )
    assert not asked.exists()
    ran = _make(root, "logs", {**env, "SERVICES": "auth"})
    assert ran.returncode == 0, ran.stderr
    assert _calls(calls) == ["compose logs -f"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_logs_asks_about_this_stacks_gateway_ports_and_names_its_url(tmp_path):
    """The --list call gets the ports make derives (here from `.env`, which the
    script never reads), as the start guard does."""
    root = _checkout(tmp_path, "herd-public", dotenv=PORTS_DOTENV)
    env, calls = _stub_docker(
        tmp_path,
        {"80": GATE, "443": GATE, "10443": [("herd-y", "herd-y-traefik-1", "", "traefik")]},
        compose_name="herd-public",
    )
    result = _make(root, "logs", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _asked_ports(tmp_path) == ["10080", "10443"]
    assert result.stderr == (
        "Compose project herd-public has no containers; following compose project herd-y, "
        f"the one HERD stack holding gateway port 10080 or 10443 (https://{BOUND}:10443): "
        "docker compose -p herd-y logs -f\n"
    )
    assert _calls(calls) == ["compose -p herd-y logs -f"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("own", "holders", "call"),
    [
        ("running", {}, "compose logs -f"),
        (None, {"443": GATE}, "compose -p herd-public-gate logs -f"),
    ],
)
def test_the_follow_is_execd_so_docker_is_makes_own_child(tmp_path, own, holders, call):
    """The recipe `exec`s the follow, so docker runs in the process make started
    for the recipe and its parent is make itself, as when make ran
    `docker compose logs -f` directly before #1745: Ctrl-C then reaches docker and
    make exactly as it did. A shell left waiting between them (the same command
    without `exec`) would be docker's parent instead. The stub records its parent
    pid once it is following; the test then ends the whole process group itself,
    so nothing here depends on how make or docker handle a signal."""
    root = _checkout(tmp_path, "herd-public")
    env, calls = _stub_docker(tmp_path, holders, compose_name="herd-public", own_containers=own)
    stub = calls.parent / "bin" / "docker"
    parent = calls.parent / "parent"
    marker = 'echo "$*" >> "$d/calls.log"\nexit 0'
    text = stub.read_text()
    assert text.count(marker) == 1
    follow = f'echo "$PPID" > "{parent}.tmp"; mv "{parent}.tmp" "{parent}"; exec sleep 600'
    stub.write_text(
        text.replace(
            marker,
            f'echo "$*" >> "$d/calls.log"\ncase " $* " in *" logs "*) {follow} ;; esac\nexit 0',
        )
    )
    proc = subprocess.Popen(
        ["make", "-s", "-C", str(root), "logs"],
        env={**env, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        for _ in range(1200):
            if parent.exists() or proc.poll() is not None:
                break
            time.sleep(0.05)
        assert parent.exists(), f"the stub never started following (make ended {proc.poll()})"
        assert int(parent.read_text()) == proc.pid
        assert _calls(calls) == [call]
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=60)


def test_everything_banner_says_make_up_is_refused_while_the_gate_runs():
    _, recipe = _rule("everything")
    tail = "\n".join(recipe[-4:])
    assert "gate stack left running and seeded at $(GATEWAY_URL_TO_OPEN) ===" in tail
    assert "'make up' refuses to start the dev stack while it runs" in tail
    assert "make gate-down" in tail and "purge its database" in tail


# -- the gateway address (issue #1256) ----------------------------------------


def _print_make(root: Path, env, *lines: str, args: tuple[str, ...] = ()) -> str:
    """Run `lines` as the recipe of a scratch target in a second makefile read
    after the checkout's own, so they expand against its real variables."""
    extra = root / "print.mk"
    extra.write_text("_test-print:\n" + "".join(f"\t{line}\n" for line in lines))
    result = subprocess.run(
        ["make", "-s", "-C", str(root), "-f", "Makefile", "-f", "print.mk", *args, "_test-print"],
        env={**env, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("dotenv", "expected"),
    [
        (None, "https://localhost"),
        ("", "https://localhost"),
        ("HERD_GATEWAY_BIND=\n", "https://localhost"),
        ("HERD_GATEWAY_BIND=0.0.0.0\n", "https://localhost"),
        (f"HERD_GATEWAY_BIND={BOUND}\n", f"https://{BOUND}"),
        (f"POSTGRES_DB=herd\nHERD_GATEWAY_BIND={BOUND}\nCORS_ORIGINS=x\n", f"https://{BOUND}"),
        (f'HERD_GATEWAY_BIND="{BOUND}"\n', f"https://{BOUND}"),
        (f"export HERD_GATEWAY_BIND='{BOUND}'  # wired NIC\n", f"https://{BOUND}"),
        (f"HERD_GATEWAY_BIND=198.51.100.1\nHERD_GATEWAY_BIND={BOUND}\n", f"https://{BOUND}"),
        (f"# HERD_GATEWAY_BIND={BOUND}\n", "https://localhost"),
        (f"OTHER_HERD_GATEWAY_BIND={BOUND}\n", "https://localhost"),
    ],
)
def test_gateway_url_follows_the_dotenv_bind_through_real_make(tmp_path, dotenv, expected):
    """`.env` is read as compose reads it: the last assignment wins, quotes, an
    `export` prefix, and a trailing comment are dropped, a commented-out or
    differently named line is not the knob, and 0.0.0.0 or empty means every
    interface, addressed as localhost."""
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, calls = _stub_docker(tmp_path, {})
    result = _make(root, "gateway-url", env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected + "\n"
    assert _calls(calls) == [] and not (tmp_path / "stub" / "ps.log").exists()


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_environment_and_command_line_bind_beat_dotenv_as_in_compose(tmp_path):
    """Compose interpolation prefers the shell environment over `.env`; so does
    the Makefile, and a command-line value wins over both."""
    root = _checkout(tmp_path, "herd-public", dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, _ = _stub_docker(tmp_path, {})
    env["HERD_GATEWAY_BIND"] = "198.51.100.7"
    assert _make(root, "gateway-url", env).stdout == "https://198.51.100.7\n"
    env["HERD_GATEWAY_BIND"] = ""
    assert _make(root, "gateway-url", env).stdout == "https://localhost\n"
    del env["HERD_GATEWAY_BIND"]
    cli = _make(root, "gateway-url", env, "HERD_GATEWAY_BIND=0.0.0.0")
    assert cli.stdout == "https://localhost\n"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_gateway_url_dry_run_only_prints(tmp_path):
    """`make -n gateway-url` is safe: the recipe is a lone echo with no $(MAKE)."""
    root = _checkout(tmp_path, "herd-public", dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, calls = _stub_docker(tmp_path, {})
    result = _make(root, "gateway-url", env, "-n")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f'echo "https://{BOUND}"\n'
    _, recipe = _rule("gateway-url")
    assert recipe == ['\t@echo "$(GATEWAY_URL)"']
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_gateway_url_is_listed_by_the_bare_make_help(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, _ = _stub_docker(tmp_path, {})
    result = _make(root, "help", env)
    assert result.returncode == 0, result.stderr
    assert any(line.split()[:1] == ["gateway-url"] for line in result.stdout.splitlines())


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("dotenv", "environment", "base_url", "e2e_url"),
    [
        (None, {}, "https://localhost/api", "https://localhost"),
        (f"HERD_GATEWAY_BIND={BOUND}\n", {}, f"https://{BOUND}/api", f"https://{BOUND}"),
        (
            f"HERD_GATEWAY_BIND={BOUND}\n",
            {"HERD_BASE_URL": "https://elsewhere/api", "E2E_HOST_BASE_URL": "https://e2e"},
            "https://elsewhere/api",
            "https://e2e",
        ),
    ],
)
def test_harness_urls_are_exported_to_recipes(tmp_path, dotenv, environment, base_url, e2e_url):
    """Seed, integration, contract, Playwright, and locust read HERD_BASE_URL or
    E2E_HOST_BASE_URL from their environment; the recipe environment carries the
    derived defaults, and a value the caller exported still wins."""
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, _ = _stub_docker(tmp_path, {})
    env.update(environment)
    out = _print_make(root, env, '@printf \'%s|%s\\n\' "$$HERD_BASE_URL" "$$E2E_HOST_BASE_URL"')
    assert out == f"{base_url}|{e2e_url}\n"


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("base_url", "host"),
    [
        (None, f"https://{BOUND}"),
        ("https://localhost", "https://localhost"),
        ("https://localhost/api", "https://localhost"),
        ("https://localhost/api/", "https://localhost"),
        ("https://203.0.113.5", "https://203.0.113.5"),
    ],
)
def test_load_host_is_the_gateway_root(tmp_path, base_url, host):
    """The locustfile's paths start with /api, so test-load's --host drops a
    trailing /api from HERD_BASE_URL (the exported default has one; nightly.yml
    passes the bare https://localhost)."""
    root = _checkout(tmp_path, "herd-public", dotenv=f"HERD_GATEWAY_BIND={BOUND}\n")
    env, _ = _stub_docker(tmp_path, {})
    if base_url is not None:
        env["HERD_BASE_URL"] = base_url
    assert _print_make(root, env, "@echo '$(LOAD_HOST)'") == host + "\n"
    for target in ("test-load", "test-load-ui"):
        _, recipe = _rule(target)
        assert len(recipe) == 1 and "--host $(LOAD_HOST)" in recipe[0], recipe


def test_no_recipe_line_hard_codes_localhost():
    """Every stack-addressing recipe line goes through the derived address."""
    lines = MAKEFILE.read_text().splitlines()
    offenders = [line for line in lines if line.startswith("\t") and "https://localhost" in line]
    assert offenders == []
    _, recipe = _rule("_master-wait-healthy")
    assert any("curl -skf $(GATEWAY_URL)/api/auth/health" in line for line in recipe), recipe


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_bound_address_reaches_every_operator_message_through_real_make(tmp_path):
    """A scratch `.env` with HERD_GATEWAY_BIND set: the dev guard's refusal, the
    gate guard's refusal, the `make logs` note, and the everything banner all
    name https://<that address> and none says localhost."""
    dotenv = f"HERD_GATEWAY_BIND={BOUND}\n"
    url = f"https://{BOUND}"

    root = _checkout(tmp_path / "dev", "herd-public", dotenv=dotenv)
    env, calls = _stub_docker(
        tmp_path / "dev",
        {"443": [("herd-public-gate", "t", "", "traefik")]},
        compose_name="herd-public",
    )
    up = _make(root, "up", env)
    assert up.returncode != 0
    assert f"left it serving {url}, built from this checkout" in up.stdout
    assert f"use it as is at {url}, or" in up.stdout
    assert "localhost" not in up.stdout
    assert not _ran_up(calls)

    logs = _make(root, "logs", env)
    assert logs.returncode == 0, logs.stderr
    assert logs.stderr == (
        "Compose project herd-public has no containers; following compose project "
        f"herd-public-gate, the one HERD stack holding gateway port 80 or 443 ({url}): "
        "docker compose -p herd-public-gate logs -f\n"
    )

    _, everything = _rule("everything")
    banner = [line.lstrip("\t") for line in everything[-3:]]
    assert all(line.startswith('@echo "') for line in banner), banner
    printed = _print_make(root, env, *banner)
    assert f"gate stack left running and seeded at {url} ===" in printed
    assert "localhost" not in printed

    wt = _checkout(tmp_path / "gate", "herd-wt", dotenv=dotenv)
    env2, calls2 = _stub_docker(tmp_path / "gate", {"443": [("herd-public-gate", "t", "/w")]})
    gate = _make(wt, "_master-stack-up", env2)
    assert gate.returncode != 0
    assert f"checkout left serving {url}. Either" in gate.stdout
    assert "localhost" not in gate.stdout
    assert not _ran_up(calls2)


# -- the compose Traefik definition -------------------------------------------

EXPECTED_STATIC_FLAGS = [
    "--api.dashboard=true",
    "--api.insecure=true",
    "--entryPoints.web.address=:80",
    "--entryPoints.web.http.redirections.entryPoint.to=websecure",
    "--entryPoints.web.http.redirections.entryPoint.scheme=https",
    "--entryPoints.websecure.address=:443",
    # Issue #2040: the request read timeout (tests/unit/test_gateway_read_timeout.py pins it).
    "--entryPoints.websecure.transport.respondingTimeouts.readTimeout=300s",
    # Issue #1332: the browser security headers on every router of the HTTPS entry
    # point (tests/unit/test_gateway_security_headers.py pins what it attaches).
    "--entryPoints.websecure.http.middlewares=security-headers@file",
    # The socket proxy, not the host socket (issue #1424; tests/unit/test_socket_proxy_guard.py).
    "--providers.docker.endpoint=tcp://socket-proxy:2375",
    "--providers.docker.exposedByDefault=false",
    "--providers.file.filename=/etc/traefik/dynamic.yml",
    "--providers.file.watch=true",
    "--log.level=INFO",
    "--accessLog=true",
]
INTERPOLATED_FLAGS = ("--providers.docker.constraints=", "--providers.docker.network=")


def _traefik(path: Path) -> dict:
    return yaml.safe_load(path.read_text())["services"].get("traefik") or {}


def _flag(command: list[str], name: str) -> str:
    matches = [c for c in command if c.startswith(f"--{name}=")]
    assert len(matches) == 1, (name, command)
    return matches[0].split("=", 1)[1]


def test_traefik_static_flags_are_exactly_the_old_files_settings():
    """Every setting of the deleted traefik.yml, one for one (dashboard on 8080,
    the http to https redirect, TLS through the file provider, access log), plus
    the security headers middleware on the HTTPS entry point (issue #1332) and the
    request read timeout on it (issue #2040), with the Docker endpoint moved to the
    socket proxy since issue #1424."""
    command = _traefik(BASE_COMPOSE)["command"]
    static = [c for c in command if not c.startswith(INTERPOLATED_FLAGS)]
    assert static == EXPECTED_STATIC_FLAGS
    assert len(command) == len(EXPECTED_STATIC_FLAGS) + len(INTERPOLATED_FLAGS)


def test_traefik_discovery_is_constrained_to_its_own_compose_project():
    command = _traefik(BASE_COMPOSE)["command"]
    constraint = _flag(command, "providers.docker.constraints")
    assert constraint.startswith("Label(`com.docker.compose.project`,`" + PROJECT_INTERPOLATION)
    assert constraint.endswith("}`)"), constraint
    assert "needs Docker Compose 2.27.1 or later" in constraint


def test_traefik_network_is_its_own_projects_network():
    data = yaml.safe_load(BASE_COMPOSE.read_text())
    network = _flag(data["services"]["traefik"]["command"], "providers.docker.network")
    assert network.startswith(PROJECT_INTERPOLATION) and network.endswith("}_herd-net"), network
    assert "herd-net" in data["networks"]
    assert "herd-net" in data["services"]["traefik"]["networks"]


def test_traefik_has_no_static_configuration_file():
    """Traefik's static sources (file, flags, env) are mutually exclusive and a
    file wins, so a --configFile would silently drop the constraint flag."""
    traefik = _traefik(BASE_COMPOSE)
    assert not any(c.startswith("--configFile") for c in traefik["command"])
    assert not any("traefik.yml" in v for v in traefik.get("volumes", []))
    # A directory here is the root-owned stand-in Docker creates when a Traefik
    # container from before the removal is restarted; see docs/OPERATIONS.md.
    assert not STALE_STATIC_FILE.is_file()


def test_dev_override_does_not_replace_the_traefik_command():
    """An override's `command` REPLACES the base list, constraint included."""
    assert "command" not in _traefik(DEV_OVERRIDE)


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize("project", ["herd-public", "herd-public-gate"])
def test_compose_renders_the_project_into_the_traefik_flags(tmp_path, project):
    env = {k: v for k, v in os.environ.items() if k != "COMPOSE_PROJECT_NAME"}
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "-f",
            str(BASE_COMPOSE),
            "-p",
            project,
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    command = yaml.safe_load(result.stdout)["services"]["traefik"]["command"]
    assert (
        _flag(command, "providers.docker.constraints")
        == f"Label(`com.docker.compose.project`,`{project}`)"
    )
    assert _flag(command, "providers.docker.network") == f"{project}_herd-net"


# -- the gateway's host ports (a second stack) ---------------------------------


def test_both_guards_pass_this_stacks_gateway_ports():
    for target in ("_assert-gateway-ports-free", "_assert-gate-ports-free"):
        _, recipe = _rule(target)
        text = "\n".join(recipe)
        assert 'HERD_GATEWAY_HTTP_PORT="$(GATEWAY_HTTP_PORT)"' in text, target
        assert 'HERD_GATEWAY_HTTPS_PORT="$(GATEWAY_HTTPS_PORT)"' in text, target


PORTS_DOTENV = (
    f"HERD_GATEWAY_BIND={BOUND}\nHERD_GATEWAY_HTTP_PORT=10080\nHERD_GATEWAY_HTTPS_PORT=10443\n"
)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_up_on_other_ports_starts_beside_a_gate_on_80_and_443_through_real_make(tmp_path):
    root = _checkout(tmp_path, "herd-public", dotenv=PORTS_DOTENV)
    rows = [("herd-public-gate", "t")]
    env, calls = _stub_docker(tmp_path, {"80": rows, "443": rows}, compose_name="herd-public")
    result = _make(root, "up", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _ran_up(calls)
    assert _asked_ports(tmp_path) == ["10080", "10443"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("target", ["up", "_master-stack-up"])
def test_a_holder_of_this_stacks_ports_is_refused_through_real_make(tmp_path, target):
    root = _checkout(tmp_path, "herd-public", dotenv=PORTS_DOTENV)
    env, calls = _stub_docker(
        tmp_path, {"10443": [("herd-other-gate", "t")]}, compose_name="herd-public"
    )
    result = _make(root, target, env)
    assert result.returncode != 0
    assert "another stack already publishes host port 10080 or 10443." in result.stdout
    assert f"https://{BOUND}:10443" in result.stdout
    assert not _ran_up(calls), _calls(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("dotenv", "environment", "expected"),
    [
        (None, {}, "https://localhost"),
        ("HERD_GATEWAY_HTTPS_PORT=443\n", {}, "https://localhost"),
        ("HERD_GATEWAY_HTTPS_PORT=\n", {}, "https://localhost"),
        ("HERD_GATEWAY_HTTPS_PORT=8443\n", {}, "https://localhost:8443"),
        ("HERD_GATEWAY_HTTP_PORT=8080\n", {}, "https://localhost"),
        (PORTS_DOTENV, {}, f"https://{BOUND}:10443"),
        (
            f"HERD_GATEWAY_BIND={BOUND}\nexport HERD_GATEWAY_HTTPS_PORT='9443'  # x\n",
            {},
            f"https://{BOUND}:9443",
        ),
        (
            "HERD_GATEWAY_HTTPS_PORT=8443\nHERD_GATEWAY_HTTPS_PORT=9443\n",
            {},
            "https://localhost:9443",
        ),
        (
            "HERD_GATEWAY_HTTPS_PORT=8443\n",
            {"HERD_GATEWAY_HTTPS_PORT": "7443"},
            "https://localhost:7443",
        ),
        ("HERD_GATEWAY_HTTPS_PORT=8443\n", {"HERD_GATEWAY_HTTPS_PORT": ""}, "https://localhost"),
        (
            "HERD_GATEWAY_HTTPS_PORT=8443\n",
            {"HERD_GATEWAY_HTTPS_PORT": "443", "HERD_GATEWAY_BIND": "0.0.0.0"},
            "https://localhost",
        ),
    ],
)
def test_gateway_url_carries_a_non_default_https_port(tmp_path, dotenv, environment, expected):
    """The URL derivation table: the HTTPS port is read like the bind (environment
    first, else the last `.env` line; empty means 443) and appears in the URL only
    when it is not 443. The HTTP port never does: every harness speaks HTTPS."""
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, calls = _stub_docker(tmp_path, {})
    env.update(environment)
    result = _make(root, "gateway-url", env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected + "\n"
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("dotenv", "environment", "expected"),
    [
        (
            None,
            {},
            "https://localhost/api|https://localhost|nats://localhost:4222"
            "|http://localhost:4444/wd/hub|5433",
        ),
        (
            f"{PORTS_DOTENV}HERD_NATS_PORT=14222\nHERD_SELENIUM_PORT=14444\nPOSTGRES_PORT=15433\n",
            {},
            f"https://{BOUND}:10443/api|https://{BOUND}:10443|nats://localhost:14222"
            "|http://localhost:14444/wd/hub|15433",
        ),
        (
            "HERD_NATS_PORT=14222\nPOSTGRES_PORT=15433\n",
            {"NATS_URL_HOST": "nats://elsewhere:1", "SELENIUM_HUB": "http://hub/wd/hub"},
            "https://localhost/api|https://localhost|nats://elsewhere:1|http://hub/wd/hub|15433",
        ),
        ("POSTGRES_PORT=15433\n", {"POSTGRES_PORT": "25433"}, None),
    ],
)
def test_host_side_clients_follow_their_port_variables(tmp_path, dotenv, environment, expected):
    """HERD_BASE_URL and E2E_HOST_BASE_URL follow the HTTPS port; NATS_URL_HOST (the
    integration suite's broker), SELENIUM_HUB (the e2e WebDriver), and the
    Postgres-live phase's POSTGRES_HOST_PORT follow theirs; an exported client URL
    still wins, and POSTGRES_PORT from the environment beats `.env` as in compose."""
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, _ = _stub_docker(tmp_path, {})
    env.update(environment)
    out = _print_make(
        root,
        env,
        '@printf \'%s|%s|%s|%s|%s\\n\' "$$HERD_BASE_URL" "$$E2E_HOST_BASE_URL" '
        '"$$NATS_URL_HOST" "$$SELENIUM_HUB" "$(POSTGRES_HOST_PORT)"',
    )
    if expected is None:
        assert out.rsplit("|", 1)[1] == "25433\n"
    else:
        assert out == expected + "\n"


def test_the_postgres_live_phase_takes_its_port_from_postgres_host_port():
    _, recipe = _rule("_gate-pg-live-tests")
    text = "\n".join(recipe)
    assert "\tpgport=$(POSTGRES_HOST_PORT); \\" in recipe
    assert "@127.0.0.1:$${pgport}/" in text
    assert "POSTGRES_PORT=" not in text


# -- What `make up` and `make seed` print last (the newcomer's first hour) ------

SECRET = "not-printed-Zq7"  # a SUPERADMIN_PASSWORD the closing lines must never show

UP_LINE = (
    "HERD is starting at {url}. Sign in with SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD from "
    ".env (the setup step printed both if it wrote them). Editing them after the first "
    "start does not change the account."
)
SEED_LINES = [
    "",
    "HERD is at {url}",
    "Open first: Topology, then search for Point-to-Point Link and open it",
    "Demo sign-in: scadmin@herd.dev / scadmin123 (admin, sees all)",
]
SIGN_IN_DOTENV = f"SUPERADMIN_EMAIL=admin@localhost\nSUPERADMIN_PASSWORD={SECRET}\n"

# What follows a loopback address wherever a message tells a person to open HERD
# (GATEWAY_URL_HINT, issue #2116). HINT_ALL is for the default bind (empty or
# 0.0.0.0: the stack answers on every address of the host); HINT_LOOPBACK for a
# bind that is itself a loopback address (it answers nowhere else).
HINT_ALL = (
    "(this address works on this machine only; from another machine open "
    "https://<this machine's address>{port}, and HERD_GATEWAY_BIND in .env picks the "
    "addresses HERD answers on, as .env.example explains)"
)
HINT_LOOPBACK = (
    "(this address works on this machine only, and HERD_GATEWAY_BIND in .env limits HERD "
    "to it; to reach HERD from another machine set HERD_GATEWAY_BIND to one of this "
    "machine's addresses, as .env.example explains)"
)
# (.env, the address as printed to a person): the default bind, by absence, empty,
# and 0.0.0.0, with the default and another HTTPS port; a loopback bind; and an
# address bind, which gets no hint.
OPEN_CASES = [
    ("", "https://localhost " + HINT_ALL.format(port="")),
    ("HERD_GATEWAY_BIND=\n", "https://localhost " + HINT_ALL.format(port="")),
    ("HERD_GATEWAY_BIND=0.0.0.0\n", "https://localhost " + HINT_ALL.format(port="")),
    (
        "HERD_GATEWAY_HTTPS_PORT=10443\n",
        "https://localhost:10443 " + HINT_ALL.format(port=":10443"),
    ),
    ("HERD_GATEWAY_BIND=127.0.0.1\n", "https://127.0.0.1 " + HINT_LOOPBACK),
    ("HERD_GATEWAY_BIND=127.0.1.1\n", "https://127.0.1.1 " + HINT_LOOPBACK),
    (f"HERD_GATEWAY_BIND={BOUND}\n", f"https://{BOUND}"),
    (PORTS_DOTENV, f"https://{BOUND}:10443"),
]


def _stub_uv(tmp_path: Path, rc: int = 0) -> None:
    """A stub `uv` beside the stub docker: it records nothing and exits `rc`, so
    `make seed` runs its closing lines (or fails before them) with no stack."""
    uv = tmp_path / "stub" / "bin" / "uv"
    uv.write_text(f"#!/bin/sh\nexit {rc}\n")
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("dotenv", "url"), OPEN_CASES)
@pytest.mark.parametrize("target", ["up", "dev"])
def test_up_ends_with_the_address_and_the_account_never_a_password(tmp_path, dotenv, url, target):
    root = _checkout(tmp_path, "herd-public", dotenv=SIGN_IN_DOTENV + dotenv)
    env, calls = _stub_docker(tmp_path, {}, compose_name="herd-public")
    result = _make(root, target, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == UP_LINE.format(url=url)
    assert SECRET not in result.stdout + result.stderr
    assert _ran_up(calls)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_up_prints_no_closing_line_when_compose_up_fails(tmp_path):
    """The line follows a successful `docker compose up` only: a failed start ends
    with compose's own error, not an address that does not answer."""
    root = _checkout(tmp_path, "herd-public")
    env, _ = _stub_docker(tmp_path, {}, compose_name="herd-public")
    docker = tmp_path / "stub" / "bin" / "docker"
    docker.write_text(
        docker.read_text().replace(
            'echo "$*" >> "$d/calls.log"\n',
            'echo "$*" >> "$d/calls.log"\ncase " $* " in *" up "*) exit 1 ;; esac\n',
        )
    )
    result = _make(root, "up", env)
    assert result.returncode != 0
    assert "HERD is starting" not in result.stdout


def test_up_reads_no_setting_for_its_closing_line():
    """The closing line expands GATEWAY_URL and nothing else: no password, and no
    .env read of its own (dotenv_value, env_or_dotenv) that could pick one up."""
    _, recipe = _rule("dev")
    (closing,) = [line for line in recipe if "HERD is starting" in line]
    assert re.findall(r"\$\(([^)]*)\)", closing) == ["GATEWAY_URL_TO_OPEN"]
    assert "$$" not in closing
    # GATEWAY_URL_TO_OPEN and its hint are built from the gateway variables only.
    text = MAKEFILE.read_text()
    for name in (
        "GATEWAY_URL_TO_OPEN",
        "GATEWAY_URL_HINT",
        "GATEWAY_URL_HINT_ALL",
        "GATEWAY_URL_HINT_LOOPBACK",
    ):
        (definition,) = re.findall(rf"^{name} := (.*)$", text, re.M)
        names = set(re.findall(r"\$\(([A-Z_]+)\)", definition))
        assert names <= {
            "GATEWAY_URL",
            "GATEWAY_HOST",
            "GATEWAY_BIND",
            "GATEWAY_HTTPS_PORT",
            "GATEWAY_URL_HINT",
            "GATEWAY_URL_HINT_ALL",
            "GATEWAY_URL_HINT_LOOPBACK",
        }, (name, names)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("dotenv", "url"), OPEN_CASES)
def test_seed_ends_with_the_address_a_topology_and_a_demo_sign_in(tmp_path, dotenv, url):
    root = _checkout(tmp_path, "herd-public", dotenv=SIGN_IN_DOTENV + dotenv)
    env, calls = _stub_docker(tmp_path, {})
    _stub_uv(tmp_path)
    result = _make(root, "seed", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-4:] == [line.format(url=url) for line in SEED_LINES]
    assert SECRET not in result.stdout + result.stderr
    assert _calls(calls) == []


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_a_failed_seed_prints_no_closing_lines(tmp_path):
    root = _checkout(tmp_path, "herd-public")
    env, _ = _stub_docker(tmp_path, {})
    _stub_uv(tmp_path, rc=1)
    result = _make(root, "seed", env)
    assert result.returncode != 0
    assert "Demo sign-in" not in result.stdout and "HERD is at" not in result.stdout


def test_the_gate_seed_prints_no_closing_lines():
    """`make everything` seeds through _everything-seed, so its log keeps the seed's
    own summary as the last lines of that phase."""
    _, recipe = _rule("_everything-seed")
    assert not any("Demo sign-in" in line or "HERD is at" in line for line in recipe)


def test_the_seed_closing_lines_name_what_the_seed_makes():
    """The demo sign-in is the scadmin account the seed's ACL fixtures create, with
    the password they already print, and the topology is one the seed's first set
    always makes (it comes before VALID_TOPOLOGY_TARGET runs out)."""
    from seedtools.acl_fixtures import ACL_TEST_USERS
    from seedtools.catalog import VALID_TOPOLOGY_TARGET
    from seedtools.topologies import SHAPE_CATALOG

    (scadmin,) = [u for u in ACL_TEST_USERS if u["username"] == "scadmin"]
    assert scadmin["role"] == "admin"
    sign_in = f"{scadmin['email']} / {scadmin['password']}"
    assert SEED_LINES[3] == f"Demo sign-in: {sign_in} (admin, sees all)"
    names = [shape[0] for shape in SHAPE_CATALOG]
    assert names.index("Point-to-Point Link") < VALID_TOPOLOGY_TARGET
    assert "Point-to-Point Link" in SEED_LINES[2]


# -- The address as a message tells a person to open it (issue #2116) -----------

# Recipe lines that may still name GATEWAY_URL itself, by target: none of them
# tells a person where to open HERD. gateway-url prints the bare URL for scripts
# (nightly.yml reads it with `make -s gateway-url`); the gate's health wait is a
# curl; the three `make logs` lines name the stack whose logs are followed, by the
# gateway ports it holds.
BARE_GATEWAY_URL_LINES = {"gateway-url": 1, "_master-wait-healthy": 1, "logs": 3}


def _recipes() -> dict[str, list[str]]:
    """Every explicit rule's recipe lines, by target (the first word before `:`)."""
    recipes: dict[str, list[str]] = {}
    target = None
    for line in MAKEFILE.read_text().splitlines():
        if line.startswith("\t"):
            if target is not None:
                recipes.setdefault(target, []).append(line)
        elif re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*:(?!=)", line):
            target = line.split(":", 1)[0]
        elif line.strip() and not line.startswith("#"):
            target = None
    return recipes


def test_only_the_listed_lines_name_the_bare_gateway_url():
    found = {
        target: sum("$(GATEWAY_URL)" in line for line in lines)
        for target, lines in _recipes().items()
        if any("$(GATEWAY_URL)" in line for line in lines)
    }
    assert found == BARE_GATEWAY_URL_LINES


@pytest.mark.parametrize(
    ("target", "words"),
    [
        ("dev", "HERD is starting at $(GATEWAY_URL_TO_OPEN). Sign in"),
        ("seed", '"HERD is at $(GATEWAY_URL_TO_OPEN)"'),
        ("stack-up", "is up at $(GATEWAY_URL_TO_OPEN) (remove it with"),
        ("everything", "gate stack left running and seeded at $(GATEWAY_URL_TO_OPEN) ==="),
    ],
)
def test_each_line_telling_a_person_where_to_open_herd_prints_the_helper(target, words):
    _, recipe = _rule(target)
    assert sum(words in line for line in recipe) == 1, recipe


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("dotenv", "address"), OPEN_CASES)
def test_the_address_to_open_names_the_bind_setting_on_loopback_only(tmp_path, dotenv, address):
    """GATEWAY_URL_TO_OPEN carries the hint exactly when the host is a loopback
    name, while GATEWAY_URL (so every harness URL and `make gateway-url`) stays bare."""
    root = _checkout(tmp_path, "herd-public", dotenv=dotenv)
    env, _ = _stub_docker(tmp_path, {})
    out = _print_make(root, env, '@echo "$(GATEWAY_URL_TO_OPEN)|$(GATEWAY_URL)"')
    shown, bare = out.rstrip("\n").split("|")
    assert shown == address
    assert bare == address.split(" ", 1)[0]
    assert ("HERD_GATEWAY_BIND" in shown) == ("localhost" in bare or "127." in bare)


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_the_gate_remedy_carries_the_hint_through_real_make(tmp_path):
    """The dev guard's refusal tells the reader where to use the gate stack: on the
    default bind that line carries the hint; the 'serving' line does not."""
    root = _checkout(tmp_path, "herd-public", dotenv="")
    env, calls = _stub_docker(
        tmp_path, {"443": [("herd-public-gate", "t", "", "traefik")]}, compose_name="herd-public"
    )
    up = _make(root, "up", env)
    assert up.returncode != 0
    hint = HINT_ALL.format(port="")
    assert f"    - use it as is at https://localhost {hint}, or\n" in up.stdout
    assert up.stdout.count(hint) == 1
    assert "left it serving https://localhost, built from this checkout" in up.stdout
    assert not _ran_up(calls)


def test_an_empty_hint_leaves_the_remedy_as_it_was(tmp_path):
    env, _ = _stub_docker(tmp_path, {"443": [("herd-x-gate", "t")]})
    env["HERD_GATEWAY_URL_HINT"] = ""
    result = _run_script(env, "herd-public")
    assert "    - use it as is at https://localhost, or\n" in result.stdout
    env["HERD_GATEWAY_URL_HINT"] = "(a hint)"
    result = _run_script(env, "herd-public")
    assert "    - use it as is at https://localhost (a hint), or\n" in result.stdout


def test_both_guards_pass_the_hint():
    for target in ("_assert-gateway-ports-free", "_assert-gate-ports-free"):
        _, recipe = _rule(target)
        assert 'HERD_GATEWAY_URL_HINT="$(GATEWAY_URL_HINT)"' in "\n".join(recipe), target


def test_the_hint_points_at_a_file_that_documents_the_bind():
    """Both hints send the reader to .env.example; its HERD_GATEWAY_BIND block says
    what unset and one address do."""
    text = (REPO_ROOT / ".env.example").read_text()
    block = text[text.index("# Gateway bind address") : text.index("# HERD_GATEWAY_BIND=")]
    assert "Unset (the default) serves every IPv4 interface" in block
    assert "Set it to one address to" in block
    for hint in (HINT_ALL, HINT_LOOPBACK):
        assert hint.endswith(", as .env.example explains)")
