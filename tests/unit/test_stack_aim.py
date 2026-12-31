"""A stack suite run whose addresses name different stacks refuses to start
(tests/_stack_aim.py; docs/specs/TESTING.md, "Running stack suites against an extra
stack"). No stack, no network, and no Docker daemon here:

- the pure function `judge`, both ways: a table of runs it must refuse, with what the
  message must say, and a table of honest runs it must allow;
- the honest runs `make`, ci.yml, and nightly.yml really produce: the Makefile's own
  targets, with and without STACK, and every workflow step that runs pytest on a stack
  suite without make, run for real in a scratch checkout with a stub `uv` that records
  the environment and a stub `docker`, put through the suite's
  own `.env` loader, and judged;
- the wiring: every directory under tests/ but `unit` asks before anything else. This is
  an AST check, so it sees the shape of the call and not whether something ran before it:
  module-level code of a conftest runs first, as does a hook of a pytest plugin given
  with `-p`; it refuses a second `pytest_configure`, a decorated one, and the hooks
  pytest calls earlier, but reads no import. It does not see a locust listener added by a
  plain `add_listener(...)` call, a second locustfile, or a test file or conftest.py put
  directly under tests/ and not in a directory;
- the table of addresses in tests/_stack_aim.py against the suites: every environment
  read whose default is a URL or a loopback host, with the same default. It reads
  literal names and defaults only, so a name held in a constant is not seen;
- a real pytest process for each suite, and a real locust process: a mis-aimed one ends
  with the message and nothing collected, a well-aimed one collects, and both do so in a
  copy of the suites beside a `.env` of each shape make and compose read. Every address
  is a port of 127.9.9.9, where nothing listens.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests._stack_aim import (
    ADDRESSES,
    COMPOSE_VARIABLES,
    EXTRA_BASES,
    LOAD_HOST,
    MARKER_FILE,
    SUITES,
    judge,
    judged_environment,
    own_projects,
    parse_dotenv,
)
from tests.unit.test_extra_stack import (
    BOUND,
    HAS_MAKE,
    LEAKY_ENV,
    _checkout,
    _make,
    _makefile_value,
    _stub_docker,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS = REPO_ROOT / "tests"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
STACK_FILES = f"docker-compose.yml:docker-compose.override.yml:{MARKER_FILE}"
TEST_FILES = "docker-compose.yml:docker-compose.override.yml:docker-compose.ai-mock.yml"


def _judge(suite, environ, dotenv=None, checkout="HERD-public"):
    return judge(suite, environ, dotenv=dotenv or {}, checkout=checkout)


def _extra(base, project="herd-x", host="localhost"):
    return {
        "HERD_BASE_URL": f"https://{host}:{base + 443}/api",
        "E2E_HOST_BASE_URL": f"https://{host}:{base + 443}",
        "NATS_URL_HOST": f"nats://localhost:{base + 4222}",
        "SELENIUM_HUB": f"http://localhost:{base + 4444}/wd/hub",
        **({"COMPOSE_PROJECT_NAME": project} if project else {}),
    }


def _without(environ, *names):
    return {k: v for k, v in environ.items() if k not in names}


MOVED = {
    "HERD_GATEWAY_HTTPS_PORT": "10443",
    "HERD_NATS_PORT": "14222",
    "HERD_SELENIUM_PORT": "14444",
}
CI_PORTS = {"HERD_GATEWAY_HTTP_PORT": "10080", "HERD_GATEWAY_HTTPS_PORT": "10443"}
AT_50443 = {"HERD_BASE_URL": "https://localhost:50443/api"}
# What make exports to every recipe, `make test-root` (CI's backend-guards job) included, with
# no `.env`; a pytest that a unit test starts inherits it.
MAKE_EXPORTS = {
    "HERD_BASE_URL": "https://localhost/api",
    "E2E_HOST_BASE_URL": "https://localhost",
    "NATS_URL_HOST": "nats://localhost:4222",
    "SELENIUM_HUB": "http://localhost:4444/wd/hub",
}
# A gateway where nothing answers, as a unit test gives an inner run of tests/nos_lab.
NO_STACK = {"HERD_BASE_URL": "https://127.0.0.1:38437/api"}
EXTRA_DOTENV = {**MOVED, "COMPOSE_PROJECT_NAME": "lab", "COMPOSE_FILE": STACK_FILES}

ALLOWED = {
    "integration: nothing set": ("integration", {}, {}),
    "contract: nothing set": ("contract", {}, {}),
    "e2e: nothing set": ("e2e", {}, {}),
    "nos_lab: nothing set": ("nos_lab", {}, {}),
    "ai_eval: nothing set": ("ai_eval", {}, {}),
    "load: the default stack": ("load", {LOAD_HOST: "https://localhost"}, {}),
    "load: no host yet": ("load", {}, {}),
    "a base URL with no port": ("integration", {"HERD_BASE_URL": "https://localhost/api"}, {}),
    "a base URL that spells 443": (
        "integration",
        {"HERD_BASE_URL": "https://localhost:443/api"},
        {},
    ),
    "the default stack at an IP address": (
        "integration",
        {"HERD_BASE_URL": f"https://{BOUND}/api"},
        {"HERD_GATEWAY_BIND": BOUND},
    ),
    "the default stack at an IP address, from a worktree with no .env": (
        "integration",
        {"HERD_BASE_URL": f"https://{BOUND}/api"},
        {},
    ),
    "nothing set where .env binds an IP address": (
        "integration",
        {"HERD_GATEWAY_BIND": BOUND},
        {"HERD_GATEWAY_BIND": BOUND},
    ),
    "e2e at an IP address": ("e2e", {"E2E_HOST_BASE_URL": f"https://{BOUND}"}, {}),
    "CI: only the gateway's port moved, the broker on its default": (
        "integration",
        {**CI_PORTS, "HERD_BASE_URL": "https://localhost:10443/api"},
        {},
    ),
    "CI: a zero-padded port": (
        "integration",
        {"HERD_GATEWAY_HTTPS_PORT": "08443", "HERD_BASE_URL": "https://localhost:8443/api"},
        {},
    ),
    "the gate's project on the default ports": (
        "integration",
        {
            "HERD_BASE_URL": "https://localhost/api",
            "NATS_URL_HOST": "nats://localhost:4222",
            "COMPOSE_PROJECT_NAME": "herd-public-gate",
            "COMPOSE_FILE": TEST_FILES,
        },
        {},
    ),
    "this checkout's own project, exported": (
        "integration",
        {"COMPOSE_PROJECT_NAME": "herd-public"},
        {},
    ),
    "the gate's project, exported": ("e2e", {"COMPOSE_PROJECT_NAME": "herd-public-gate"}, {}),
    ".env's own project name": ("integration", {}, {"COMPOSE_PROJECT_NAME": "lab"}),
    ".env's own project name, exported": (
        "integration",
        {"COMPOSE_PROJECT_NAME": "lab"},
        {"COMPOSE_PROJECT_NAME": "lab"},
    ),
    "an extra stack, its project exported and in .env": (
        "integration",
        _extra(50000, project="lab"),
        {"COMPOSE_PROJECT_NAME": "lab"},
    ),
    "an extra stack whose project and files .env names": (
        "integration",
        _extra(50000, project=None),
        {"COMPOSE_PROJECT_NAME": "lab", "COMPOSE_FILE": STACK_FILES},
    ),
    "a blank port variable hides .env's and means the default": (
        "contract",
        {"HERD_GATEWAY_HTTPS_PORT": ""},
        {"HERD_GATEWAY_HTTPS_PORT": "10443"},
    ),
    "a 127.0.0.1 broker beside a gateway at an IP address": (
        "integration",
        {"HERD_BASE_URL": f"https://{BOUND}/api", "NATS_URL_HOST": "nats://127.0.0.1:4222"},
        {},
    ),
    "a foreign project with its gateway given": (
        "integration",
        {"COMPOSE_PROJECT_NAME": "herd", "HERD_BASE_URL": "https://localhost/api"},
        {},
    ),
    "ports moved in .env, addresses given": (
        "integration",
        {**MOVED, **_extra(10000, project=None)},
        MOVED,
    ),
    "the default stack, named from a checkout whose .env moved": (
        "integration",
        {**MOVED, **_extra(0, project="other")},
        MOVED,
    ),
    "contract needs only its base URL": ("contract", AT_50443, {}),
    "contract at a port of no known stack": (
        "contract",
        {"HERD_BASE_URL": "https://localhost:8443/api"},
        {},
    ),
    "nos_lab: a gateway that is no stack's, and nothing else": ("nos_lab", NO_STACK, {}),
    "nos_lab: the same, blank variables hiding a .env for an extra stack": (
        "nos_lab",
        {**NO_STACK, **dict.fromkeys(COMPOSE_VARIABLES, "")},
        EXTRA_DOTENV,
    ),
    "every address given at ports of no known stack": (
        "integration",
        {
            "HERD_BASE_URL": "https://localhost:8443/api",
            "NATS_URL_HOST": "nats://localhost:4333",
            "COMPOSE_PROJECT_NAME": "other",
        },
        {},
    ),
    "load needs only its host": ("load", {LOAD_HOST: "https://localhost:50443"}, {}),
    "OIDC load with its project": (
        "load",
        {
            LOAD_HOST: "https://localhost:50443",
            "HERD_LOAD_OIDC": "1",
            "COMPOSE_PROJECT_NAME": "herd-x",
        },
        {},
    ),
    "Playwright against a frontend dev server": (
        "e2e",
        {"E2E_HOST_BASE_URL": "http://localhost:5173"},
        {},
    ),
    "a broker with no scheme": ("integration", {"NATS_URL_HOST": "localhost:4222"}, {}),
    "a broker and gateway on one other machine": (
        "integration",
        {"HERD_BASE_URL": "https://lab.example/api", "NATS_URL_HOST": "nats://lab.example"},
        {},
    ),
    "a blank variable the suite does not read": ("contract", {"NATS_URL_HOST": ""}, {}),
    **{
        f"{suite}: every variable on base {base}": (
            suite,
            {
                **_extra(base),
                "COMPOSE_FILE": STACK_FILES,
                "E2E_BASE_URL": "https://traefik",
                **({LOAD_HOST: f"https://localhost:{base + 443}"} if suite == "load" else {}),
            },
            {},
        )
        for suite in SUITES
        for base in EXTRA_BASES
    },
}

# name: suite, environment, .env, what the message must hold.
REFUSED = {
    "an extra stack's gateway, the default broker (the incident)": (
        "integration",
        AT_50443,
        {},
        ["HERD_BASE_URL is https://localhost:50443", "NATS_URL_HOST is not set"],
    ),
    "the same with the project named": (
        "integration",
        {**AT_50443, "COMPOSE_PROJECT_NAME": "herd-x"},
        {},
        ["NATS_URL_HOST is not set, so its default nats://localhost:4222 is used"],
    ),
    "the same at an IP address": (
        "integration",
        {"HERD_BASE_URL": f"https://{BOUND}:50443/api"},
        {"HERD_GATEWAY_BIND": BOUND},
        [f"HERD_BASE_URL is https://{BOUND}:50443 (the extra stack on port base 50000)"],
    ),
    "an extra stack's gateway and broker, no project": (
        "integration",
        _extra(50000, project=None),
        {},
        ["COMPOSE_PROJECT_NAME is not set, so docker compose would act on this checkout's"],
    ),
    "an extra stack's gateway and broker, .env's project": (
        "integration",
        _extra(50000, project=None),
        {"COMPOSE_PROJECT_NAME": "lab"},
        ["COMPOSE_PROJECT_NAME is not exported, only given by .env"],
    ),
    "an extra stack's files exported, .env's project": (
        "integration",
        {**_extra(50000, project=None), "COMPOSE_FILE": STACK_FILES},
        {"COMPOSE_PROJECT_NAME": "lab"},
        ["COMPOSE_PROJECT_NAME is not exported, only given by .env"],
    ),
    "an extra stack's files, named with another path separator": (
        "integration",
        {
            **_extra(0),
            "COMPOSE_PATH_SEPARATOR": ";",
            "COMPOSE_FILE": f"docker-compose.yml;{MARKER_FILE};extra.yml",
        },
        {},
        [f"COMPOSE_FILE names {MARKER_FILE}"],
    ),
    "an extra stack's files, named with a path": (
        "integration",
        {**_extra(0), "COMPOSE_FILE": f"/srv/herd/docker-compose.yml:/srv/herd/{MARKER_FILE}"},
        {},
        [f"COMPOSE_FILE names {MARKER_FILE}"],
    ),
    "an extra stack's files where only the gateway's port moved": (
        "integration",
        {
            **CI_PORTS,
            "HERD_BASE_URL": "https://localhost:10443/api",
            "COMPOSE_PROJECT_NAME": "herd-x",
            "COMPOSE_FILE": STACK_FILES,
        },
        {},
        [f"COMPOSE_FILE names {MARKER_FILE}"],
    ),
    "the gateway's plain-http port, which only redirects": (
        "integration",
        {"HERD_BASE_URL": "http://localhost/api"},
        {},
        ["HERD_BASE_URL is http://localhost:80 (a port of no stack known here)"],
    ),
    "integration through a frontend dev server, the default broker": (
        "integration",
        {"HERD_BASE_URL": "http://localhost:5173/api"},
        {},
        ["HERD_BASE_URL is http://localhost:5173 (a port of no stack known here)"],
    ),
    "from a container on the stack's own network": (
        "integration",
        {"HERD_BASE_URL": "https://traefik/api", "NATS_URL_HOST": "nats://nats:4222"},
        {},
        ["the host of NATS_URL_HOST, nats, is neither loopback nor the gateway's host"],
    ),
    "the default gateway, an extra stack's broker": (
        "integration",
        {"NATS_URL_HOST": "nats://localhost:54222"},
        {},
        ["HERD_BASE_URL is not set", "NATS_URL_HOST is nats://localhost:54222"],
    ),
    "the default gateway given, an extra stack's broker": (
        "integration",
        {
            "HERD_BASE_URL": "https://localhost/api",
            "NATS_URL_HOST": "nats://localhost:54222",
            "COMPOSE_PROJECT_NAME": "herd-x",
        },
        {},
        ["different stacks"],
    ),
    "the default addresses, another stack's project": (
        "integration",
        {"COMPOSE_PROJECT_NAME": "herd-x"},
        {},
        ["COMPOSE_PROJECT_NAME is herd-x, not this checkout's own project"],
    ),
    "the default addresses, another stack's project, e2e": (
        "e2e",
        {"COMPOSE_PROJECT_NAME": "herd-x"},
        {},
        ["E2E_HOST_BASE_URL is not set"],
    ),
    "the default addresses given, an extra stack's files": (
        "integration",
        {**_extra(0), "COMPOSE_FILE": STACK_FILES},
        {},
        [f"COMPOSE_FILE names {MARKER_FILE}"],
    ),
    "an extra stack's files with no project": (
        "integration",
        {**_extra(20000, project=None), "COMPOSE_FILE": STACK_FILES},
        {},
        ["COMPOSE_PROJECT_NAME is not set"],
    ),
    "make's STACK environment without its project": (
        "integration",
        {
            "HERD_GATEWAY_HTTPS_PORT": "20443",
            "HERD_NATS_PORT": "24222",
            "HERD_SELENIUM_PORT": "24444",
            **_extra(20000, project=None),
            "COMPOSE_FILE": STACK_FILES,
        },
        {},
        [f"COMPOSE_FILE names {MARKER_FILE} and COMPOSE_PROJECT_NAME is not set"],
    ),
    "two extra stacks": (
        "integration",
        {**_extra(10000), "NATS_URL_HOST": "nats://localhost:24222"},
        {},
        ["port base 10000", "port base 20000"],
    ),
    "CI's gateway without its port variable": (
        "integration",
        {"HERD_BASE_URL": "https://localhost:10443/api", "COMPOSE_PROJECT_NAME": "herd"},
        {},
        ["different stacks"],
    ),
    "a gateway at a port of no known stack, the default broker": (
        "integration",
        {"HERD_BASE_URL": "https://localhost:8443/api"},
        {},
        ["a port of no stack known here"],
    ),
    "ports moved in .env, nothing given": (
        "integration",
        MOVED,
        MOVED,
        ["HERD_BASE_URL is not set and its default is not the stack"],
    ),
    "only the gateway's port moved in .env, nothing given": (
        "contract",
        {},
        {"HERD_GATEWAY_HTTPS_PORT": "10443"},
        ["HERD_BASE_URL is not set and its default is not the stack"],
    ),
    "ports moved in .env, a lab test that needs no stack": (
        "nos_lab",
        {},
        MOVED,
        ["HERD_BASE_URL is not set and its default is not the stack"],
    ),
    "ports moved in .env, an e2e test that needs no stack": (
        "e2e",
        {},
        MOVED,
        ["E2E_HOST_BASE_URL is not set and its default is not the stack"],
    ),
    "ports moved in .env, the broker forgotten": (
        "integration",
        {**MOVED, "HERD_BASE_URL": "https://localhost:10443/api"},
        MOVED,
        ["NATS_URL_HOST is not set"],
    ),
    "e2e: an extra stack's gateway, the default grid": (
        "e2e",
        {"E2E_HOST_BASE_URL": "https://localhost:50443", "COMPOSE_PROJECT_NAME": "herd-x"},
        {},
        ["SELENIUM_HUB is not set, so its default http://localhost:4444 is used"],
    ),
    "e2e: the default gateway, an extra stack's grid": (
        "e2e",
        {"SELENIUM_HUB": "http://localhost:54444/wd/hub"},
        {},
        ["E2E_HOST_BASE_URL is not set"],
    ),
    "e2e: the integration suite's variable, which e2e does not read": (
        "e2e",
        AT_50443,
        {},
        ["HERD_BASE_URL is https://localhost:50443", "E2E_HOST_BASE_URL is not set"],
    ),
    "e2e: the browser sent to another stack": (
        "e2e",
        {"E2E_BASE_URL": f"https://{BOUND}:50443"},
        {},
        [f"E2E_BASE_URL is https://{BOUND}:50443"],
    ),
    "integration: e2e's variable, which integration does not read": (
        "integration",
        {"E2E_HOST_BASE_URL": "https://localhost:50443"},
        {},
        ["HERD_BASE_URL is not set"],
    ),
    "contract: e2e's variable": (
        "contract",
        {"E2E_HOST_BASE_URL": "https://localhost:50443"},
        {},
        ["HERD_BASE_URL is not set"],
    ),
    "nos_lab: an extra stack's project alone": (
        "nos_lab",
        {"COMPOSE_PROJECT_NAME": "herd-x"},
        {},
        ["HERD_BASE_URL is not set", "make nos-test-feature"],
    ),
    "nos_lab: a gateway that is no stack's, beside what make exports": (
        "nos_lab",
        {**MAKE_EXPORTS, **NO_STACK},
        {},
        [
            "HERD_BASE_URL is https://127.0.0.1:38437 (a port of no stack known here)",
            "E2E_HOST_BASE_URL is https://localhost:443 (the stack on the default ports)",
        ],
    ),
    "nos_lab: an extra stack's gateway, beside what make exports": (
        "nos_lab",
        {**MAKE_EXPORTS, **AT_50443},
        {},
        ["HERD_BASE_URL is https://localhost:50443 (the extra stack on port base 50000)"],
    ),
    "nos_lab: a gateway that is no stack's, a .env for an extra stack": (
        "nos_lab",
        NO_STACK,
        EXTRA_DOTENV,
        [f"COMPOSE_FILE names {MARKER_FILE}"],
    ),
    "load: one stack's host, another's base URL": (
        "load",
        {LOAD_HOST: "https://localhost", **AT_50443},
        {},
        ["--host is https://localhost:443"],
    ),
    "OIDC load on an extra stack, no project": (
        "load",
        {LOAD_HOST: "https://localhost:50443", "HERD_LOAD_OIDC": "1"},
        {},
        ["COMPOSE_PROJECT_NAME is not set"],
    ),
    "a broker at another host than the gateway": (
        "integration",
        {"NATS_URL_HOST": "nats://lab.example:4222"},
        {},
        ["the host of NATS_URL_HOST, lab.example, is neither loopback nor the gateway's host"],
    ),
    "one of two brokers on another stack": (
        "integration",
        {"NATS_URL_HOST": "nats://localhost:4222,nats://localhost:54222"},
        {},
        ["different stacks"],
    ),
    "a blank broker": (
        "integration",
        {"NATS_URL_HOST": ""},
        {},
        ["NATS_URL_HOST is set to a value that names no host and port. Correct it, or unset"],
    ),
    "a port that is not a number": (
        "contract",
        {"HERD_BASE_URL": "https://localhost:x/api"},
        {},
        ["HERD_BASE_URL is set to a value that names no host and port. Correct it, or unset"],
    ),
    "a port variable that is not a port": (
        "contract",
        {"HERD_GATEWAY_HTTPS_PORT": "https"},
        {},
        ["HERD_GATEWAY_HTTPS_PORT is 'https', which is not a port. Correct it in the environment"],
    ),
    **{
        f"base {base}: {name} left at its default": (
            "integration" if name == "NATS_URL_HOST" else "e2e",
            _without(_extra(base), name),
            {},
            [f"{name} is not set"],
        )
        for base in EXTRA_BASES
        for name in ("NATS_URL_HOST", "SELENIUM_HUB")
    },
}


@pytest.mark.parametrize(("suite", "environ", "dotenv"), ALLOWED.values(), ids=ALLOWED)
def test_an_honest_run_is_allowed(suite, environ, dotenv):
    verdict = _judge(suite, environ, dotenv)
    assert verdict.allowed, verdict.message
    assert verdict.message == ""


@pytest.mark.parametrize(("suite", "environ", "dotenv", "says"), REFUSED.values(), ids=REFUSED)
def test_a_half_aimed_run_is_refused_and_says_why(suite, environ, dotenv, says):
    verdict = _judge(suite, environ, dotenv)
    assert not verdict.allowed
    for text in (f"This tests/{suite} run", *says):
        assert text in verdict.message
    # A value to correct is named alone: running the make target would not help.
    unreadable = "Correct it" in verdict.message
    assert (f"make {SUITES[suite].target}" in verdict.message) is not unreadable
    assert "\n" not in verdict.message


def test_the_whole_message_of_the_incident_s_run():
    assert _judge("integration", AT_50443).message == (
        "This tests/integration run is not aimed at one stack, so it stopped before any test: "
        "its addresses belong to different stacks. As it stands, HERD_BASE_URL is "
        "https://localhost:50443 (the extra stack on port base 50000); NATS_URL_HOST is not "
        "set, so its default nats://localhost:4222 is used (the stack on the default ports); "
        "COMPOSE_PROJECT_NAME is not set. Set them together with `make test-integration "
        "STACK=<compose project> STACK_PORT_BASE=50000` for an extra stack, or unset them all "
        "and run `make test-integration` for the default one. By hand, that extra stack is "
        "HERD_BASE_URL=https://<address>:50443/api NATS_URL_HOST=nats://localhost:54222 "
        "COMPOSE_PROJECT_NAME=<compose project>, exported or on the command line. "
        'See docs/specs/TESTING.md, "Running stack '
        'suites against an extra stack".'
    )


@pytest.mark.parametrize("oidc", ["0", "1"])
def test_a_load_message_asks_for_a_project_only_for_the_oidc_load(oidc):
    environ = {LOAD_HOST: "https://localhost:50443", "HERD_BASE_URL": "https://localhost/api"}
    verdict = _judge("load", {**environ, "HERD_LOAD_OIDC": oidc})
    assert not verdict.allowed
    assert ("COMPOSE_PROJECT_NAME=" in verdict.message) == (oidc == "1")


def test_the_message_never_prints_a_password_from_a_url():
    verdict = _judge("integration", {**AT_50443, "NATS_URL_HOST": "nats://u:hunter2@localhost"})
    assert not verdict.allowed and "nats://localhost:4222" in verdict.message
    assert "hunter2" not in verdict.message


@pytest.mark.parametrize(
    ("checkout", "names"),
    [
        ("HERD-public", {"herd-public", "herd-public-gate"}),
        # Compose drops a dot or space and keeps `_`; the Makefile writes `-` for each.
        ("_My_Herd.x", {"my_herdx", "my_herdx-gate", "my-herd-x", "my-herd-x-gate"}),
    ],
)
def test_the_checkout_s_own_projects(checkout, names):
    assert own_projects(checkout) == names


def test_dotenv_lines_are_read_as_the_makefile_reads_them():
    text = "# X=1\nA=1\nexport B = '2' # note\nC: \"3\"\nA=4\nnot a line\nD=\n"
    assert parse_dotenv(text) == {"A": "4", "B": "2", "C": "3", "D": ""}


# -- the honest runs make and the workflows produce -------------------------------


def _record_uv(tmp_path: Path, calls: Path) -> Path:
    """A stub `uv` that keeps the environment and arguments of each pytest or locust
    run it is asked for, one file per run."""
    runs = tmp_path / "runs"
    runs.mkdir()
    uv = calls.parent / "bin" / "uv"
    uv.write_text(
        '#!/bin/sh\ncase "$2" in pytest|locust) ;; *) exit 0 ;; esac\n'
        f'n=$(ls "{runs}" | wc -l)\n'
        f'{{ env -0; printf "ARGS=%s\\0" "$*"; }} > "{runs}/$n"\n'
    )
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
    return runs


LOADERS = {"integration": "conftest.py", "e2e": "conftest.py", "load": "locustfile.py"}


def _load_dotenv(suite: str, root: Path, environ: dict[str, str]) -> dict[str, str]:
    """`environ` after the suite's own `_load_repo_env`, taken from its file and run as if
    the file were in the checkout at `root`. ai_eval imports the integration conftest;
    contract and nos_lab load no `.env`."""
    suite = "integration" if suite == "ai_eval" else suite
    if suite not in LOADERS:
        return environ
    path = TESTS / suite / LOADERS[suite]
    (loader,) = [
        node
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "_load_repo_env"
    ]
    loaded = dict(environ)
    namespace = {
        "__file__": str(root / "tests" / suite / path.name),
        "REPO_ROOT": root,
        "Path": Path,
        "os": SimpleNamespace(environ=loaded),
    }
    exec(compile(ast.Module([loader], []), str(path), "exec"), namespace)
    namespace["_load_repo_env"]()
    return loaded


def _judge_recorded(root: Path, runs: Path) -> list[tuple[str, str]]:
    """Judge each recorded run as its suite would: (suite, refusal message or ""), in
    order."""
    dotenv_file = root / ".env"
    dotenv = parse_dotenv(dotenv_file.read_text()) if dotenv_file.is_file() else {}
    judged = []
    for i in range(len(list(runs.iterdir()))):
        fields = (runs / str(i)).read_text().rstrip("\0").split("\0")
        environ = dict(field.split("=", 1) for field in fields)
        args = environ.pop("ARGS")
        if " locust " in args:
            suite = "load"
            environ[LOAD_HOST] = re.search(r"--host (\S+)", args).group(1)
        else:
            suite = re.search(r"\btests/(\w+)/", args).group(1)
        exported = environ.keys()
        environ = judged_environment(_load_dotenv(suite, root, environ), exported)
        verdict = judge(suite, environ, dotenv=dotenv, checkout=root.name)
        assert verdict.allowed == (verdict.message == "")
        judged.append((suite, verdict.message))
    return judged


def _job_env(workflow: str, job: str) -> dict[str, str]:
    env = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["env"]
    return {k: str(v) for k, v in env.items() if "${{" not in str(v)}


def _scratch(tmp_path, dotenv):
    root = _checkout(tmp_path, dotenv=dotenv)
    (root / "tests" / "load").mkdir(parents=True)
    env, calls = _stub_docker(tmp_path)
    return root, env, _record_uv(tmp_path, calls)


STACK_GOALS = "test-integration test-contract test-smoke test-e2e test-e2e-seeded test-load".split()
PLAIN_GOALS = [
    *STACK_GOALS,
    "test-integration-ai",
    "ai-eval",
    "test-load-ui",
    "test-load-slow-drivers",
    "test-load-device-plans",
    "test-load-assistant-turns",
    "test-load-import-rehearsals",
]
MOVED_DOTENV = "".join(f"{k}={v}\n" for k, v in MOVED.items())
# What a `.env` line for a port can look like and make and compose still read: the text,
# and the port it sets.
DOTENV_SHAPES = {
    "a trailing comment": ("HERD_GATEWAY_HTTPS_PORT=10443 # the lab\n", 10443),
    "set twice": ("HERD_GATEWAY_HTTPS_PORT=443\nHERD_GATEWAY_HTTPS_PORT=10443\n", 10443),
    "double quotes": ('HERD_GATEWAY_HTTPS_PORT="10443"\n', 10443),
    "single quotes and a comment": ("HERD_GATEWAY_HTTPS_PORT='10443' # the lab\n", 10443),
    "an export prefix": ("export HERD_GATEWAY_HTTPS_PORT=10443\n", 10443),
    "a blank value": ("HERD_GATEWAY_HTTPS_PORT=\n", 443),
    "a comment on the default": ("HERD_GATEWAY_HTTPS_PORT=443 # the default\n", 443),
    "a comment after the project": ("COMPOSE_PROJECT_NAME=lab # this host\n", 443),
}
MAKE_RUNS = {
    **{f".env: {name}": (text, {}, PLAIN_GOALS) for name, (text, _) in DOTENV_SHAPES.items()},
    "no .env": (None, {}, PLAIN_GOALS),
    "bound to an IP address": (f"HERD_GATEWAY_BIND={BOUND}\n", {}, PLAIN_GOALS),
    "ports moved in .env": (MOVED_DOTENV, {}, PLAIN_GOALS),
    "a project named in .env": ("COMPOSE_PROJECT_NAME=lab\n", {}, PLAIN_GOALS),
    "a project in the environment": (None, {"COMPOSE_PROJECT_NAME": "lab"}, PLAIN_GOALS),
    "ci.yml's integration job": (None, _job_env("ci.yml", "integration"), PLAIN_GOALS),
    "nightly.yml's full-stack job": (None, _job_env("nightly.yml", "full-stack"), PLAIN_GOALS),
    # What master and everything pass their test phases.
    "a gate": (
        None,
        {"COMPOSE_FILE": TEST_FILES},
        [*STACK_GOALS, "COMPOSE_PROJECT_NAME=herd-wt-gate"],
    ),
    **{
        f"STACK on base {base}": (
            f"HERD_GATEWAY_BIND={BOUND}\n",
            {},
            [*STACK_GOALS, "STACK=herd-x", f"STACK_PORT_BASE={base}"],
        )
        for base in EXTRA_BASES
    },
}


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("dotenv", "extra", "args"), MAKE_RUNS.values(), ids=MAKE_RUNS)
def test_every_run_make_starts_is_allowed(tmp_path, dotenv, extra, args):
    root, env, runs = _scratch(tmp_path, dotenv)
    result = _make(root, {**env, **extra}, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    # test-smoke, test-e2e, and test-e2e-seeded are the three e2e runs.
    expected = ["integration", "contract", "e2e", "e2e", "e2e", "load"]
    if "ai-eval" in args:
        expected += ["integration", "ai_eval", *["load"] * 5]
    assert _judge_recorded(root, runs) == [(suite, "") for suite in expected]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_a_half_aimed_make_run_is_refused(tmp_path):
    """make lets a value in the environment win over the one it derives, so one
    exported variable half-aims a make run as well."""
    root, env, runs = _scratch(tmp_path, None)
    result = _make(root, {**env, **AT_50443}, "test-integration")
    assert result.returncode == 0, result.stdout + result.stderr
    ((suite, message),) = _judge_recorded(root, runs)
    assert suite == "integration"
    assert "its addresses belong to different stacks" in message
    assert "NATS_URL_HOST is nats://localhost:4222" in message


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_what_make_exports_to_the_unit_tests(tmp_path):
    """Of the variables the guard judges, exactly MAKE_EXPORTS: one more would reach the
    inner runs of tests/unit under make and in no run by hand."""
    root, env, runs = _scratch(tmp_path, None)
    shutil.copy2(REPO_ROOT / "scripts" / "run_bounded.py", root / "scripts")
    result = _make(root, env, "test-root")
    assert result.returncode == 0, result.stdout + result.stderr
    (run,) = runs.iterdir()
    environ = dict(field.split("=", 1) for field in run.read_text().rstrip("\0").split("\0"))
    assert "pytest tests/unit/" in environ["ARGS"]
    judged = ADDRESSES.keys() | COMPOSE_VARIABLES
    assert {k: v for k, v in environ.items() if k in judged} == MAKE_EXPORTS


def _bare_pytest_steps() -> dict[str, tuple[dict[str, str], str]]:
    """Every workflow step that runs pytest on a suite under tests/ without make."""
    steps = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps", []):
                if re.search(r"\bpytest\b.*\btests/(?!unit\b|test_)\w+/", step.get("run", "")):
                    env = _job_env(path.name, name) if "env" in job else {}
                    env |= {k: str(v) for k, v in step.get("env", {}).items()}
                    steps[f"{path.name}: {step['name']}"] = (env, step["run"])
    return steps


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_every_bare_pytest_step_of_the_workflows_is_allowed(tmp_path):
    steps = _bare_pytest_steps()
    assert len(steps) >= 2, "nightly.yml ran the integration suite and one e2e test bare"
    for i, (name, (extra, run)) in enumerate(steps.items()):
        (tmp_path / str(i)).mkdir()
        root, env, runs = _scratch(tmp_path / str(i), "POSTGRES_USER=herd\n")
        result = subprocess.run(
            ["bash", "-c", run],
            cwd=root,
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (name, result.stdout + result.stderr)
        assert [message for _, message in _judge_recorded(root, runs)] == [""], name


def test_the_guard_s_arithmetic_and_targets_are_the_makefile_s():
    """test_every_run_make_starts_is_allowed proves the ports of each base; this pins
    the list of bases, and that the message names a target that takes STACK."""
    assert list(EXTRA_BASES) == [int(b) for b in _makefile_value("STACK_PORT_BASES").split()]
    takes_stack = _makefile_value("STACK_TARGETS").split()
    text = (REPO_ROOT / "Makefile").read_text()
    for name, suite in SUITES.items():
        assert re.search(rf"^{re.escape(suite.target)}:", text, re.M), name
        assert suite.takes_stack == (suite.target in takes_stack), name


# -- the wiring --------------------------------------------------------------------

# Hooks pytest calls before pytest_configure.
EARLIER_HOOKS = {
    "pytest_addhooks",
    "pytest_addoption",
    "pytest_cmdline_main",
    "pytest_cmdline_parse",
    "pytest_load_initial_conftests",
    "pytest_plugin_registered",
}


def _suite_directories(tests: Path) -> list[str]:
    """Every directory under tests/ that holds Python, but `unit`, which starts no
    stack and addresses none. A suite added later is one of these."""
    return sorted(
        d.name
        for d in tests.iterdir()
        if d.is_dir() and d.name not in ("unit", "__pycache__") and any(d.rglob("*.py"))
    )


def _first_call(function: ast.FunctionDef) -> str:
    body = function.body
    if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return ast.unparse(body[0]) if body else ""


def _imports_guard(tree: ast.Module, name: str) -> bool:
    imported = any(
        isinstance(node, ast.ImportFrom)
        and (node.module, node.level) == ("tests._stack_aim", 0)
        and any(alias.name == name and alias.asname is None for alias in node.names)
        for node in tree.body
    )
    rebound = any(
        (isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load))
        or (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        )
        for node in ast.walk(tree)
    )
    return imported and not rebound


def _conftest_problem(text: str, suite: str) -> str | None:
    tree = ast.parse(text)
    if not _imports_guard(tree, "refuse_half_aimed_run"):
        return "does not import refuse_half_aimed_run from tests._stack_aim"
    named = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    earlier = sorted({n.name for n in named} & EARLIER_HOOKS)
    if earlier:
        return f"defines {earlier}, which pytest calls before the guard"
    hooks = [n for n in named if n.name == "pytest_configure"]
    if len(hooks) != 1 or hooks[0] not in tree.body or hooks[0].decorator_list:
        return "does not define one plain module-level pytest_configure"
    if _first_call(hooks[0]) != f"refuse_half_aimed_run('{suite}')":
        return f"pytest_configure does not begin with refuse_half_aimed_run({suite!r})"
    return None


def _locustfile_problem(text: str) -> str | None:
    tree = ast.parse(text)
    if not _imports_guard(tree, "refuse_half_aimed_load"):
        return "does not import refuse_half_aimed_load from tests._stack_aim"
    for event in ("events.init", "events.test_start"):
        listeners = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and f"{event}.add_listener" in [ast.unparse(d) for d in node.decorator_list]
        ]
        if not listeners or _first_call(listeners[0]) != "refuse_half_aimed_load(environment.host)":
            return f"the first {event} listener does not begin with refuse_half_aimed_load"
    return None


def _wiring_problems(tests: Path) -> list[str]:
    problems = []
    for suite in _suite_directories(tests):
        if suite not in SUITES:
            problems.append(f"tests/{suite} is not in SUITES (tests/_stack_aim.py)")
        file, problem_of = (
            ("locustfile.py", _locustfile_problem)
            if suite == "load"
            else ("conftest.py", lambda text, suite=suite: _conftest_problem(text, suite))
        )
        path = tests / suite / file
        problem = problem_of(path.read_text()) if path.is_file() else "does not exist"
        if problem:
            problems.append(f"tests/{suite}/{file} {problem}")
    return problems


def test_every_stack_suite_asks_before_anything_else():
    assert _suite_directories(TESTS) == sorted(SUITES)
    assert _wiring_problems(TESTS) == []


def test_a_suite_directory_without_the_call_fails(tmp_path):
    for name in ("unit", "brand_new"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "test_x.py").write_text("")
    assert _wiring_problems(tmp_path) == [
        "tests/brand_new is not in SUITES (tests/_stack_aim.py)",
        "tests/brand_new/conftest.py does not exist",
    ]


GUARD_IMPORT = "from tests._stack_aim import refuse_half_aimed_run\n"
HOOK = "def pytest_configure(config):\n"
CALL = "    refuse_half_aimed_run('e2e')\n"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (GUARD_IMPORT + HOOK + "    '''Doc.'''\n" + CALL + "    more()\n", None),
        (GUARD_IMPORT, "one plain module-level"),
        (GUARD_IMPORT + HOOK + "    pass\n", "does not begin"),
        (GUARD_IMPORT + HOOK + "    '''Doc.'''\n", "does not begin"),
        (GUARD_IMPORT + HOOK + "    probe()\n" + CALL, "does not begin"),
        (GUARD_IMPORT + HOOK + "    if X:\n    " + CALL, "does not begin"),
        (GUARD_IMPORT + HOOK + CALL.replace("e2e", "contract"), "does not begin"),
        (GUARD_IMPORT + HOOK + CALL + HOOK + "    pass\n", "one plain module-level"),
        (GUARD_IMPORT + "if X:\n    " + HOOK + "    " + CALL, "one plain module-level"),
        (GUARD_IMPORT + "@hookimpl(trylast=True)\n" + HOOK + CALL, "one plain module-level"),
        (HOOK + CALL, "does not import"),
        (GUARD_IMPORT + "refuse_half_aimed_run = print\n" + HOOK + CALL, "does not import"),
        (GUARD_IMPORT + "def refuse_half_aimed_run(x): ...\n" + HOOK + CALL, "does not import"),
        (GUARD_IMPORT + "def pytest_addoption(parser): ...\n" + HOOK + CALL, "before the guard"),
    ],
)
def test_the_conftest_check_reads_the_call(text, problem):
    found = _conftest_problem(text, "e2e")
    assert (found is None) if problem is None else (problem in (found or ""))


LOAD_IMPORT = "from tests._stack_aim import refuse_half_aimed_load\n"
LISTENER = (
    "@events.init.add_listener\n@events.test_start.add_listener\n"
    "def guard(environment, **kwargs):\n    refuse_half_aimed_load(environment.host)\n"
)
OTHER = "@events.test_start.add_listener\ndef other(environment, **kwargs):\n    login()\n"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (LOAD_IMPORT + LISTENER + OTHER, None),
        (LOAD_IMPORT + OTHER + LISTENER, "first events.test_start listener"),
        (LOAD_IMPORT + LISTENER.split("\n", 1)[1], "first events.init listener"),
        (LISTENER, "does not import"),
    ],
)
def test_the_locustfile_check_reads_the_listener(text, problem):
    found = _locustfile_problem(text)
    assert (found is None) if problem is None else (problem in (found or ""))


# -- the table of addresses against the suites --------------------------------------

# Labs and their nodes: one per host, on fixed ports, belonging to no stack.
LAB_HOSTS = {"HERD_TEST_LDAP_HOST", "HERD_TEST_SRL_HOST", "HERD_TEST_FRR_HOST"}
_AN_ADDRESS = re.compile(r"://|^(localhost|127\.0\.0\.1)\b")


def _address_reads(text: str) -> set[tuple[str, str]]:
    """(variable, default) of each environment read whose default is an address."""
    found = set()
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) in ("os.getenv", "getenv", "os.environ.get", "environ.get")
            and len(node.args) == 2
            and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in node.args)
            and _AN_ADDRESS.search(node.args[1].value)
        ):
            found.add((node.args[0].value, node.args[1].value))
    return found


def test_every_address_a_suite_reads_is_in_the_table_with_its_default():
    seen = {name: set() for name in SUITES}
    for suite in SUITES:
        for path in (TESTS / suite).rglob("*.py"):
            for variable, default in _address_reads(path.read_text()):
                if variable in LAB_HOSTS:
                    continue
                where = path.relative_to(REPO_ROOT)
                assert variable in SUITES[suite].reads, f"{where} reads {variable}"
                assert default == ADDRESSES[variable][1], f"{where} defaults {variable}"
                seen[suite].add(variable)
    # Every address the table says a suite reads is read there; locust's --host is an
    # option, and ai_eval takes its base URL from the integration conftest.
    for suite in SUITES.keys() - {"load", "ai_eval"}:
        assert seen[suite] == set(SUITES[suite].reads), suite


def test_the_nats_default_is_written_once():
    """No other module holds a NATS URL as a string of its own (a docstring that names one
    does not begin with it), however it would read the environment around it."""
    holders = [
        path.name
        for path in sorted((TESTS / "integration").glob("*.py"))
        if any(
            isinstance(node, ast.Constant) and str(node.value).startswith("nats://")
            for node in ast.walk(ast.parse(path.read_text()))
        )
    ]
    assert holders == ["_nats_helpers.py"]


def test_only_the_suites_marked_so_run_docker_compose():
    """`compose` in SUITES decides whether COMPOSE_PROJECT_NAME must be given. A
    `docker`, `compose` pair in one list or call is what every such call looks like."""
    pair = re.compile(r"[\"']docker[\"'],\s*[\"']compose[\"']")
    for suite, spec in SUITES.items():
        runs = any(pair.search(p.read_text()) for p in (TESTS / suite).rglob("*.py"))
        assert runs == bool(spec.compose), suite


# -- real processes ------------------------------------------------------------------

DEAD = "127.9.9.9"  # loopback on Linux; nothing listens there
WELL_AIMED = {
    **_extra(50000, host=DEAD),
    "NATS_URL_HOST": f"nats://{DEAD}:54222",
    "SELENIUM_HUB": f"http://{DEAD}:54444/wd/hub",
}
MIS_AIMED = {**WELL_AIMED, "NATS_URL_HOST": f"nats://{DEAD}:44222"}


def _run(argv: list[str], extra: dict[str, str], tmp_path: Path, cwd: Path = REPO_ROOT):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/docker.log"\nexit 1\n')
    docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in LEAKY_ENV and k not in ADDRESSES}
    env |= {"PATH": f"{bin_dir}{os.pathsep}{env['PATH']}", "PYTHONDONTWRITEBYTECODE": "1", **extra}
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert not (tmp_path / "docker.log").exists(), (tmp_path / "docker.log").read_text()
    return result


PYTEST_SUITES = sorted(SUITES.keys() - {"load"})
PYTEST = [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "no:cacheprovider"]


@pytest.mark.parametrize("suite", PYTEST_SUITES)
def test_a_mis_aimed_pytest_process_ends_before_collection(suite, tmp_path):
    result = _run([*PYTEST, f"tests/{suite}"], MIS_AIMED, tmp_path)
    assert result.returncode == 4, result.stdout + result.stderr
    assert result.stdout.strip() == ""
    (line,) = result.stderr.strip().splitlines()
    assert line.startswith(f"Exit: This tests/{suite} run is not aimed at one stack")


@pytest.mark.parametrize("suite", PYTEST_SUITES)
def test_a_well_aimed_pytest_process_collects(suite, tmp_path):
    result = _run([*PYTEST, f"tests/{suite}"], WELL_AIMED, tmp_path)
    # 5 is pytest's "no tests collected": ai_eval skips as a module unless opted in.
    assert result.returncode == (5 if suite == "ai_eval" else 0), result.stdout + result.stderr
    assert "not aimed at one stack" not in result.stdout + result.stderr


def test_a_mis_aimed_run_of_all_suites_collects_none_of_the_stack_suites(tmp_path):
    """Given tests/ itself, pytest meets the suites' conftests while it collects, so the
    refusal is a collection error for each suite, and no test runs."""
    result = _run([*PYTEST, "tests", "--ignore=tests/unit"], MIS_AIMED, tmp_path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "This tests/contract run is not aimed at one stack" in result.stdout
    assert "::" not in result.stdout


@pytest.mark.skipif(shutil.which("locust") is None, reason="locust is not installed")
def test_a_mis_aimed_locust_process_ends_before_a_user_starts(tmp_path):
    argv = ["locust", "-f", "locustfile.py", "--host", f"https://{DEAD}:50443", "--headless"]
    argv += ["-u", "1", "--run-time", "1s"]
    result = _run(argv, {"HERD_BASE_URL": f"https://{DEAD}/api"}, tmp_path, TESTS / "load")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "This tests/load run is not aimed at one stack" in result.stderr
    assert "Traceback" not in result.stderr
    assert "/api/auth/login" not in result.stdout + result.stderr


def _checkout_with(dotenv: str, tmp_path: Path) -> Path:
    """The stack suites and the guard, copied beside a `.env` of their own."""
    root = tmp_path / "checkout"
    shutil.copytree(TESTS, root / "tests", ignore=shutil.ignore_patterns("unit", "__pycache__"))
    shutil.copy2(REPO_ROOT / "pyproject.toml", root / "pyproject.toml")
    (root / ".env").write_text(dotenv)
    return root


# One module of each suite that loads `.env`, and all of ai_eval, which loads it through
# the integration conftest. None of them connects while it is imported.
LOADING = ("tests/integration/test_acl_flow.py", "tests/e2e/test_about_page_playwright.py")


def _at(port: int) -> dict[str, str]:
    """The gateway at this port and the broker and grid at their defaults, as in CI: one
    stack only for a run that reads the gateway's port out of `.env`."""
    return {
        "HERD_BASE_URL": f"https://{DEAD}:{port}/api",
        "E2E_HOST_BASE_URL": f"https://{DEAD}:{port}",
        "NATS_URL_HOST": f"nats://{DEAD}:4222",
        "SELENIUM_HUB": f"http://{DEAD}:4444/wd/hub",
    }


@pytest.mark.parametrize(("dotenv", "port"), DOTENV_SHAPES.values(), ids=DOTENV_SHAPES)
def test_a_dotenv_of_each_shape_is_read_as_make_reads_it(dotenv, port, tmp_path):
    """The suites' loaders put `.env`'s raw text in the environment before the guard is
    asked; the guard judges what make and compose read."""
    root = _checkout_with(dotenv, tmp_path)
    argv = [*PYTEST, *LOADING, "tests/ai_eval"]
    honest = _run(argv, _at(port), tmp_path, root)
    assert honest.returncode == 0, honest.stdout + honest.stderr
    assert "test_acl_flow.py::" in honest.stdout and "test_about_page" in honest.stdout
    elsewhere = {**_at(port), "HERD_BASE_URL": f"https://{DEAD}:50443/api"}
    half_aimed = _run(argv, elsewhere, tmp_path, root)
    assert half_aimed.returncode == 4, half_aimed.stdout + half_aimed.stderr
    assert "its addresses belong to different stacks" in half_aimed.stderr
    assert "::" not in half_aimed.stdout


@pytest.mark.parametrize("exported", [True, False], ids=["exported", "only in .env"])
def test_a_project_in_dotenv_is_an_aim_only_when_it_is_exported_too(exported, tmp_path):
    root = _checkout_with("COMPOSE_PROJECT_NAME=lab\n", tmp_path)
    environ = _without(WELL_AIMED, "COMPOSE_PROJECT_NAME")
    if exported:
        environ["COMPOSE_PROJECT_NAME"] = "lab"
    result = _run([*PYTEST, *LOADING], environ, tmp_path, root)
    assert result.returncode == (0 if exported else 4), result.stdout + result.stderr
    said = "COMPOSE_PROJECT_NAME is not exported, only given by .env" in result.stderr
    assert said is not exported


@pytest.mark.skipif(shutil.which("locust") is None, reason="locust is not installed")
def test_a_well_aimed_locust_process_starts_beside_a_commented_dotenv(tmp_path):
    root = _checkout_with(DOTENV_SHAPES["a trailing comment"][0], tmp_path)
    argv = ["locust", "-f", "locustfile.py", "--host", f"https://{DEAD}:10443", "--headless"]
    argv += ["-u", "1", "--run-time", "1s"]
    result = _run(argv, _at(10443), tmp_path, root / "tests" / "load")
    assert "not aimed at one stack" not in result.stdout + result.stderr
    assert "Run time limit set to 1 seconds" in result.stderr
