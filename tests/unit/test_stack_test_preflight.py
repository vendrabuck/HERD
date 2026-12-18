"""Pins for two first-run messages of the stack test targets (issue #2116).

1. The test-dependency preflight. The root `pyproject.toml` sets pytest's
   `asyncio_mode` and turns every warning into an error; pytest-asyncio, which
   knows that option, comes only from the services' dev extras that `make install`
   installs. A stack suite run before `make install` used to stop at "Unknown
   config option: asyncio_mode". The Makefile's `_assert-test-deps` now runs first
   for every target in TEST_DEPS_TARGETS. These tests hold:

   - the set: a public `test-*`, `nos-test-*`, or `ai-eval` target whose help text
     names a stack (and does not say "no stack") depends on the preflight, through
     its own rule, a prerequisite, or the `$(MAKE) <target>` it runs, exactly when
     one of those recipes runs `uv run pytest`; so test-load and test-load-ui
     (locust only) do not, and a new stack suite that runs pytest must;
   - through real make, with a stub `uv` that hands `uv run python` to this
     interpreter, with or without its site-packages (`-S`, so pytest_asyncio cannot
     be found), and records every other call: before install, `make test-contract`
     prints exactly one line naming `make install` on stderr, fails, and never
     reaches pytest, and `make test-e2e` fails before it calls docker; once
     installed the preflight prints nothing and the suite's pytest runs; a `uv`
     that fails on its own keeps its message and its status and gets no install line.

2. The Playwright install line of test-smoke and the e2e run
   (PLAYWRIGHT_INSTALL_CHROMIUM). Playwright's CLI runs on the Node.js it bundles,
   which needs libatomic.so.1; without it the loader stops the command with exit
   127. On exit 127 the recipe adds one line naming libatomic1 and the
   `--with-deps` command, with Playwright's status; on any other failure it adds
   nothing; on success the run goes on to pytest.

What it cannot see: whether a real host lacks libatomic1 (the stub stands in for
Playwright); a stack suite whose help text does not name a stack; a recipe that
starts pytest any other way than the literal `uv run pytest` (`uv run --frozen
pytest`, `uv run python -m pytest`); and a target reached through `$(SUBMAKE)`
or any sub-make other than `$(MAKE) <target>`. A new stack suite of one of those
shapes passes the set test without the preflight. In the other direction, the
only help text excluded is one that says "no stack"; another wording that names
a stack to say none is needed ("no running stack") is asked for the
preflight when its recipe runs pytest.
"""

import re
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
HAS_MAKE = shutil.which("make") is not None

INSTALL_LINE = (
    "Test dependencies are not installed (pytest-asyncio is missing): run make install first."
)
LIBATOMIC_LINE = (
    "Playwright's bundled Node.js could not start (exit 127, a missing shared library). "
    "On a minimal Debian or Ubuntu host install libatomic1 first: sudo apt-get install -y "
    "libatomic1, then run uv run playwright install --with-deps chromium (it asks for sudo) "
    "for the browser's own libraries."
)
LOADER_ERROR = (
    "node: error while loading shared libraries: libatomic.so.1: "
    "cannot open shared object file: No such file or directory"
)


# -- reading the Makefile -------------------------------------------------------


def _rules() -> dict[str, tuple[list[str], list[str], str]]:
    """Explicit rules by target: (prerequisites, recipe lines, help text)."""
    rules: dict[str, tuple[list[str], list[str], str]] = {}
    current = None
    for line in MAKEFILE.read_text().splitlines():
        if line.startswith("\t"):
            if current is not None:
                rules[current][1].append(line)
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*):(?![=:])(.*)$", line)
        if match:
            head, _, help_text = match.group(2).partition("##")
            current = match.group(1)
            prereqs, recipe, old_help = rules.get(current, ([], [], ""))
            rules[current] = (prereqs + head.split(), recipe, old_help or help_text.strip())
        elif line.strip() and not line.startswith("#"):
            current = None
    return rules


def _variable(name: str) -> list[str]:
    (value,) = re.findall(rf"^{name} := (.*)$", MAKEFILE.read_text(), re.M)
    return value.split()


def _chain(target: str, rules) -> set[str]:
    """The target, its prerequisites, and the targets its recipe runs with
    `$(MAKE) <target>`, transitively."""
    seen: set[str] = set()
    todo = [target]
    while todo:
        name = todo.pop()
        if name in seen or name not in rules:
            continue
        seen.add(name)
        prereqs, recipe, _ = rules[name]
        todo.extend(prereqs)
        for line in recipe:
            todo.extend(re.findall(r"\$\(MAKE\) (\S+)", line))
    return seen


def _stack_suites(rules) -> list[str]:
    return sorted(
        name
        for name, (_, _, help_text) in rules.items()
        if re.fullmatch(r"test-[a-z0-9-]+|nos-test-[a-z0-9-]+|ai-eval", name)
        and "stack" in help_text
        and "no stack" not in help_text
    )


def test_the_preflight_is_wired_to_every_target_in_the_list():
    text = MAKEFILE.read_text()
    assert "\n$(TEST_DEPS_TARGETS): _assert-test-deps\n" in text
    assert "_assert-test-deps" in re.search(r"^\.PHONY:(?:.*\\\n)*.*$", text, re.M).group(0)


def test_a_stack_suite_depends_on_the_preflight_exactly_when_it_runs_pytest():
    rules = _rules()
    listed = set(_variable("TEST_DEPS_TARGETS"))
    suites = _stack_suites(rules)
    assert {"test-contract", "test-integration", "test-e2e", "test-smoke", "test-load"} <= set(
        suites
    ), suites
    wrong = {}
    for suite in suites:
        chain = _chain(suite, rules)
        runs_pytest = any(
            re.search(r"\buv run pytest\b", line) for name in chain for line in rules[name][1]
        )
        checked = bool(chain & listed)
        if runs_pytest != checked:
            wrong[suite] = (runs_pytest, checked)
    assert wrong == {}
    assert not (_chain("test-load", rules) | _chain("test-load-ui", rules)) & listed


def test_every_listed_target_is_a_rule():
    rules = _rules()
    assert [t for t in _variable("TEST_DEPS_TARGETS") if t not in rules] == []


# -- through real make, with a stub uv ------------------------------------------


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "herd-public"
    root.mkdir()
    shutil.copy2(MAKEFILE, root / "Makefile")
    return root


def _stub_env(
    tmp_path: Path,
    *,
    installed: bool = True,
    uv_rc: int = 0,
    playwright_rc: int = 0,
) -> tuple[dict, Path]:
    """PATH with a stub `uv` and `docker`. `uv run python ...` runs this
    interpreter (with -S when not `installed`, so its site-packages, and with them
    pytest_asyncio, are out of reach); `uv run playwright ...` prints the loader's
    error and exits `playwright_rc` when that is not 0; with `uv_rc` set every
    `uv` call fails as uv itself would. Every call is logged."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    flags = "" if installed else "-S"
    uv = bin_dir / "uv"
    uv.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            echo "uv $*" >> "{log}"
            if [ {uv_rc} -ne 0 ]; then echo "error: stub uv could not sync" >&2; exit {uv_rc}; fi
            [ "$1" = run ] && shift
            case "$1" in
                python) shift; exec "{sys.executable}" {flags} "$@" ;;
                playwright)
                    if [ {playwright_rc} -ne 0 ]; then
                        [ {playwright_rc} -eq 127 ] && echo "{LOADER_ERROR}" >&2
                        exit {playwright_rc}
                    fi ;;
            esac
            exit 0
            """
        )
    )
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "docker $*" >> "{log}"\nexit 0\n')
    for stub in (uv, docker):
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DOCKER_HOST": f"unix://{tmp_path}/no-docker.sock",
        "HERD_BUILD": "test",
        "HERD_BUILD_DATE": "",
        "HERD_BASE_URL": "https://192.0.2.10/api",
        "E2E_HOST_BASE_URL": "https://192.0.2.10",
    }
    return env, log


def _make(root: Path, target: str, env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "-s", "-C", str(root), target],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


needs_make = pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")


@needs_make
@pytest.mark.parametrize(
    "target", ["test-contract", "test-integration", "test-smoke", "ai-eval", "test-integration-ai"]
)
def test_before_install_the_target_stops_with_one_line_naming_make_install(tmp_path, target):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, installed=False)
    result = _make(root, target, env)
    assert result.returncode != 0
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines[0] == INSTALL_LINE
    where = f"Makefile:{_line_of('_assert-test-deps')}"
    assert lines[1:] == [f"make: *** [{where}: _assert-test-deps] Error 3"]
    calls = _calls(log)
    assert len(calls) == 1 and "find_spec('pytest_asyncio')" in calls[0], calls


@needs_make
def test_before_install_the_e2e_run_stops_before_docker(tmp_path):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, installed=False)
    result = _make(root, "test-e2e", env)
    assert result.returncode != 0
    assert result.stderr.splitlines()[0] == INSTALL_LINE
    assert not any(call.startswith("docker") for call in _calls(log))


@needs_make
@pytest.mark.parametrize(
    ("target", "pytest_args"),
    [
        ("test-contract", "tests/contract/"),
        ("test-integration", "tests/integration/"),
        ("test-smoke", "tests/e2e/ -m smoke"),
    ],
)
def test_once_installed_the_preflight_is_silent_and_the_suite_runs(tmp_path, target, pytest_args):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, installed=True)
    result = _make(root, target, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert INSTALL_LINE not in result.stdout + result.stderr
    calls = _calls(log)
    assert "find_spec('pytest_asyncio')" in calls[0], calls
    assert any(call.startswith(f"uv run pytest {pytest_args}") for call in calls), calls


@needs_make
def test_a_uv_failure_keeps_uvs_message_and_status(tmp_path):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, uv_rc=2)
    result = _make(root, "test-contract", env)
    assert result.returncode != 0
    assert "error: stub uv could not sync" in result.stderr
    assert INSTALL_LINE not in result.stderr
    assert "_assert-test-deps] Error 2" in result.stderr
    assert not any("pytest tests/" in call for call in _calls(log))


@needs_make
def test_the_load_targets_run_without_the_preflight(tmp_path):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, installed=False)
    (root / "tests" / "load").mkdir(parents=True)
    result = _make(root, "test-load-ui", env)
    assert result.returncode == 0, result.stderr
    assert [c for c in _calls(log)] == ["uv run locust -f locustfile.py --host https://192.0.2.10"]


def _line_of(target: str) -> int:
    for number, line in enumerate(MAKEFILE.read_text().splitlines(), start=1):
        if line.startswith(f"{target}:"):
            return number + 1
    raise AssertionError(target)


# -- the Playwright install line --------------------------------------------------


def test_both_playwright_runs_install_through_the_one_helper():
    rules = _rules()
    for target in ("test-smoke", "_test-e2e-run"):
        recipe = rules[target][1]
        assert recipe.count("\t$(PLAYWRIGHT_INSTALL_CHROMIUM)") == 1, recipe
        assert not any("playwright install" in line for line in recipe), recipe
    assert (
        sum(
            "playwright install" in line
            for line in MAKEFILE.read_text().splitlines()
            if line.startswith("\t")
        )
        == 0
    )


@needs_make
def test_exit_127_names_libatomic1_and_keeps_playwrights_status(tmp_path):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path, playwright_rc=127)
    result = _make(root, "test-smoke", env)
    assert result.returncode != 0
    lines = result.stderr.splitlines()
    assert lines[0] == LOADER_ERROR
    assert lines[1] == LIBATOMIC_LINE
    assert lines[2].endswith("test-smoke] Error 127"), lines
    assert len(lines) == 3
    assert not any("pytest tests/" in call for call in _calls(log))


@needs_make
@pytest.mark.parametrize("rc", [1, 2])
def test_another_playwright_failure_adds_no_line(tmp_path, rc):
    root = _checkout(tmp_path)
    env, _ = _stub_env(tmp_path, playwright_rc=rc)
    result = _make(root, "test-smoke", env)
    assert result.returncode != 0
    assert "libatomic1" not in result.stderr
    assert result.stderr.splitlines()[-1].endswith(f"test-smoke] Error {rc}")


@needs_make
def test_a_working_playwright_goes_on_to_the_smoke_pass(tmp_path):
    root = _checkout(tmp_path)
    env, log = _stub_env(tmp_path)
    result = _make(root, "test-smoke", env)
    assert result.returncode == 0, result.stderr
    assert "libatomic1" not in result.stdout + result.stderr
    calls = _calls(log)
    install = calls.index("uv run playwright install chromium")
    assert calls[install + 2].startswith("uv run pytest tests/e2e/ -m smoke"), calls


def test_the_documents_name_libatomic1():
    for doc in ("FRESH_SETUP.md", "docs/specs/TESTING.md", "docs/TROUBLESHOOTING.md"):
        assert "libatomic1" in (REPO_ROOT / doc).read_text(), doc
