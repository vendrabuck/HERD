"""Static pin: stack, Postgres-live, and lab pytest runs stay ordered; unit runs shuffle.

No stack, no Docker: this parses the Makefile and `.github/workflows/*.yml` and
`*.yaml` with the recipe scanner of tests/unit/test_pg_live_gate_wiring.py
(`recipe_commands`), so a name in a comment or an `echo` is read the same way here as
there, and the root and service `pyproject.toml` files with `tomllib`.

Why (issue #1568): `pytest-randomly` is in the root dev dependency group, so it loads
by entry point into every pytest run of the workspace's one virtual environment and
shuffles the order of modules, classes, and tests from a seed it prints in the run's
header (`Using --randomly-seed=N`). The unit suites are meant to run that way, so a
test that passes only because of its position or of state an earlier test left is
caught. The stack suites (integration, contract, e2e, AI eval), the Postgres-live
suites, and the lab suites (NOS lab, live LDAP and OIDC) stay in file and definition
order by the owner's decision of 2026-11-29: they fail fast, seed session state, share
the Selenium session cap, and draw throwaway lab values from the global `random`,
which the plugin reseeds. Each of their commands carries `-p no:randomly`.

What it pins:

- Every pytest invocation is found and classified. An invocation is a command (in a
  Makefile recipe, or in a workflow step's `run:`) holding a word whose base name is
  `pytest`, or the words `-m pytest`, that is not an `echo` or `printf`; wrappers
  (`uv run` with options, `env`, `timeout`, `python -m`) are read through. Its test
  paths (the arguments that are not options, `::` node ids cut off) are resolved
  against the directory the command runs in (a `cd` in its shell or subshell, plus a
  step's `working-directory`), and a make variable the Makefile assigns with `:=` is
  expanded first. Each path is classified by the most specific entry of `SUITES`
  below, the guard's own table. An invocation with no test path, with a path no entry
  matches, or with paths of two kinds fails: a new suite cannot be added without a
  decision. An entry no invocation uses fails too (stale).
- A stack, Postgres-live, or lab invocation carries `-p no:randomly` or `-pno:randomly`
  with no later `-p randomly` or `-p pytest_randomly` (the last one wins, measured).
  `-p no:pytest_randomly` does not count: it blocks the module name only, and the
  plugin loads under its entry point name `randomly` (measured on 5.1.0).
- A unit invocation is shuffled unless its suite is listed in `ORDERED_UNIT_SUITES`
  with what remains: an unlisted suite's invocation carries none of `-p no:randomly`,
  `--randomly-dont-reorganize`, and `--randomly-seed` (a fixed seed would replay one
  order forever), and a listed suite's invocation carries `-p no:randomly`. A suite
  path whose service name is a variable (a `for svc in $(SERVICES)` loop, the
  generated `test-<svc>` and `coverage-<svc>` targets) stands for every service in
  the Makefile's `SERVICES` list, and fails when those services' decisions differ.
  The Makefile's own `test`, `coverage`, and `recursion-census` loops are not seen
  (each runs as the quoted script of a shell under scripts/run_bounded.py, issue #1742;
  see Limits): tests/unit/test_suite_bound_wiring.py pins that the census runs the unit
  suites in file order (`-p no:randomly`, issue #2036), so its report repeats;
  tests/unit/test_suite_bound_wiring.py pins that the `test` loop runs each
  `test-<svc>` target's command, and tests/unit/test_gate_summary.py that `make
  coverage` starts every suite `coverage-parallel` starts with the same arguments.
- `PYTEST_ADDOPTS` is assigned, exported, or written to `$GITHUB_ENV` by no command of
  any recipe or step, is in no workflow, job, or step `env:` block, and is on no
  make-level line of the Makefile: it would reach every pytest run after it.
- `pytest-randomly` is in the root `[dependency-groups] dev`, and no
  `[tool.pytest.ini_options] addopts` (root or service) names `randomly`.

Limits (the scanner's own Limits in test_pg_live_gate_wiring.py apply too):

- Only the Makefile and the workflows are read. A pytest run started from a Python
  test (a subprocess of `sys.executable -m pytest`), from a script under `scripts/`
  or `demo/`, or by hand is not seen; such an inner run inherits the plugin and
  passes `-p no:randomly` itself when it models an ordered suite
  (tests/unit/test_e2e_failure_artifacts.py does).
- A pytest inside `sh -c` or `bash -c` is not seen: the quoted command is one word,
  read as a pytest word only when its text after the last `/` is exactly `pytest`
  (`sh -c pytest`, `sh -c 'cd x && .venv/bin/pytest'`), and then the shell's own
  words after it are misread as pytest's arguments.
- pytest named through a variable (`$(PYTEST) tests/e2e/`) is not seen at all; a
  make function in a recipe (`$(if ...)`, `$(@:test-%=%)`) is read as one opaque word,
  so a test path built by one is classified by its literal text.
- A word that still holds a variable after `:=` expansion (`$$TESTS`, `$(FILES)`
  assigned with `=`, a make function) is not read as a test path; a run whose only
  paths are such words fails as unclassified (read conservatively), and one with a
  literal path beside them is classified by the literal path alone.
- A loop variable or a make function as a service name is taken to mean every entry
  of `SERVICES`; which list the loop iterates is not read.
- A word that only mentions pytest (`grep -r pytest`, `pip install pytest`) is read
  as an invocation and fails as unclassified (a false red, read conservatively).
- `-c`, `--override-ini`, `-o addopts=...`, a conftest that loads or blocks plugins,
  `PYTEST_PLUGINS`, and variables from the caller's environment are not read.
"""

from __future__ import annotations

import posixpath
import re
import tomllib
from dataclasses import dataclass
from fnmatch import fnmatchcase

import pytest
import yaml

from .test_pg_live_gate_wiring import (
    _ASSIGNMENT,
    MAKEFILE_PATH,
    REPO_ROOT,
    ShellCommand,
    addopts_lines,
    recipe_commands,
)

WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
PLUGIN = "pytest-randomly"

UNIT = "unit"
STACK = "stack"
PG_LIVE = "Postgres-live"
LAB = "lab"

# The guard's table: a suite path pattern (fnmatch per path component; a `.py` entry
# matches the files it names at its own depth, any other entry matches the directory
# and everything under it) and its kind. The most specific match (the most components)
# decides.
SUITES = {
    "tests/unit": UNIT,
    "infra/restarter/tests": UNIT,
    "infra/ai-mock/tests": UNIT,
    "services/*/tests": UNIT,
    "services/*/tests/*_live_pg.py": PG_LIVE,
    "services/*/tests/*_live.py": LAB,
    "tests/nos_lab": LAB,
    "tests/integration": STACK,
    "tests/contract": STACK,
    "tests/e2e": STACK,
    "tests/ai_eval": STACK,
}

# Unit suites that are not shuffled yet: suite path to what remains (issue #1568).
# Every other unit suite runs shuffled.
ORDERED_UNIT_SUITES: dict[str, str] = {}

_ECHO_WORDS = {"echo", "printf"}
_KEYWORDS = {"then", "do", "else", "elif", "!", "{"}
_SIMPLE_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:{1,3}=\s*(.*)$")


# --- Reading the Makefile ----------------------------------------------------------


def _opaque_make_functions(line: str) -> str:
    """Replace each `$(...)` or `${...}` that is not a plain variable name (a make
    function or substitution reference) by one opaque word, so the shell scanner does
    not read its parentheses as a subshell. `$$` (a literal dollar) is left alone."""
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        if line.startswith("$$", i):
            out.append("$$")
            i += 2
            continue
        if line[i] == "$" and i + 1 < n and line[i + 1] in "({":
            close = ")" if line[i + 1] == "(" else "}"
            depth, j = 0, i + 1
            while j < n:
                if line[j] == line[i + 1]:
                    depth += 1
                elif line[j] == close:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= n:
                out.append(line[i:])
                break
            inner = line[i + 2 : j]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", inner):
                out.append(line[i : j + 1])
            else:
                out.append("${MAKE_FUNCTION}")
            i = j + 1
            continue
        out.append(line[i])
        i += 1
    return "".join(out)


_RULE = re.compile(r"^([^\s#:=][^#:=]*?)\s*::?(?!=)")
_TARGET_VARIABLE = re.compile(
    r"^[^\t#:=][^:=#]*?\s*::?(?!=)\s*(?:(?:export|override|private)\s+)*"
    r"[A-Za-z_.][A-Za-z0-9_.-]*\s*(?:::=|:::=|:=|\+=|\?=|!=|=)"
)


def makefile_variables(text: str) -> dict[str, list[str]]:
    """Every make-level `NAME := words` (continuation lines joined), as its words."""
    variables: dict[str, list[str]] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        joined = line
        while joined.endswith("\\") and index + 1 < len(lines):
            index += 1
            joined = joined[:-1] + " " + lines[index]
        match = _SIMPLE_ASSIGNMENT.match(joined)
        if match and not line.startswith("\t"):
            variables[match.group(1)] = match.group(2).split("#")[0].split()
        index += 1
    return variables


def makefile_rules(text: str) -> list[tuple[str, list[ShellCommand]]]:
    """(rule head as written, the simple commands of its recipe) for every rule."""
    lines = [_opaque_make_functions(line) for line in text.splitlines()]
    original = text.splitlines()
    rules = []
    for index, line in enumerate(lines):
        if line.startswith("\t") or (index and lines[index - 1].endswith("\\")):
            continue
        match = _RULE.match(line)
        if not match or _TARGET_VARIABLE.match(line):
            continue
        head = (_RULE.match(original[index]) or match).group(1).strip()
        body = "_rule:\n" + "\n".join(lines[index + 1 :]) + "\n"
        rules.append((head, recipe_commands(body, "_rule")))
    return rules


# --- Reading the workflows ---------------------------------------------------------


def workflow_steps(text: str):
    """(job id, step name, working directory, run text, env names on the path to the
    step) for every step with a `run:` of a workflow file."""
    data = yaml.safe_load(text) or {}
    top_env = set((data.get("env") or {}).keys())
    for job_id, job in (data.get("jobs") or {}).items():
        job_env = set((job.get("env") or {}).keys())
        job_dir = ((job.get("defaults") or {}).get("run") or {}).get("working-directory", "")
        for number, step in enumerate(job.get("steps") or [], start=1):
            env = top_env | job_env | set((step.get("env") or {}).keys())
            name = step.get("name") or f"step {number}"
            directory = step.get("working-directory", job_dir) or ""
            yield job_id, name, directory, str(step.get("run", "")), env


def shell_commands(run: str) -> list[ShellCommand]:
    """The simple commands of a workflow `run:` block, each physical line read as a
    recipe line (a backslash continuation joins as it does in a recipe)."""
    body = "\n".join(f"\t{line}" for line in run.strip().splitlines())
    return recipe_commands(f"_step:\n{body}\n", "_step")


# --- Invocations -------------------------------------------------------------------


@dataclass(frozen=True)
class PytestRun:
    """One pytest invocation: where it is written, its directory, its arguments, and
    the variables assigned on it (directly or by an `env` wrapper)."""

    where: str
    cwd: str
    arguments: tuple[str, ...]
    assigned: frozenset[str]


def pytest_run(command: ShellCommand, where: str, base: str = "") -> PytestRun | None:
    """The invocation a command makes, or None when it starts no pytest."""
    words = list(command.words)
    while words and words[0] in _KEYWORDS:
        words.pop(0)
    if not words or words[0] in _ECHO_WORDS:
        return None
    assigned = {name for name, _ in command.env}
    for index, word in enumerate(words):
        start = None
        if posixpath.basename(word) == "pytest":
            start = index + 1
        elif word == "-m" and words[index + 1 : index + 2] == ["pytest"]:
            start = index + 2
        if start is None:
            continue
        assigned |= {_ASSIGNMENT.match(w).group(1) for w in words[:index] if _ASSIGNMENT.match(w)}
        cwd = posixpath.normpath(posixpath.join(base, command.cwd)) if base or command.cwd else ""
        return PytestRun(
            where=where,
            cwd="" if cwd == "." else cwd,
            arguments=tuple(words[start:]),
            assigned=frozenset(assigned),
        )
    return None


def _names_addopts(command: ShellCommand) -> bool:
    """Whether a command assigns or exports PYTEST_ADDOPTS (`export`, `env`, an
    assignment on it, or a `NAME=value` word written to `$GITHUB_ENV`)."""
    names = {name for name, _ in command.env}
    words = {word.split("=")[0] for word in command.words}
    return "PYTEST_ADDOPTS" in names | words


def makefile_runs(text: str) -> list[PytestRun]:
    return makefile_scan(text)[0]


def makefile_scan(text: str) -> tuple[list[PytestRun], list[str]]:
    """(the pytest invocations of the Makefile, the targets whose recipe sets
    PYTEST_ADDOPTS on any command)."""
    runs, addopts = [], []
    for head, commands in makefile_rules(text):
        for command in commands:
            if _names_addopts(command):
                addopts.append(f"Makefile target {head}")
            run = pytest_run(command, f"Makefile target {head}")
            if run is not None:
                runs.append(run)
    return runs, addopts


def workflow_runs(name: str, text: str) -> tuple[list[PytestRun], list[str]]:
    """(the pytest invocations of one workflow file, the steps that set
    PYTEST_ADDOPTS in an `env:` block on their path or in their `run:`)."""
    runs, addopts = [], []
    for job_id, step, directory, run_text, env in workflow_steps(text):
        where = f"{name} job {job_id} step {step!r}"
        commands = shell_commands(run_text)
        if "PYTEST_ADDOPTS" in env or any(_names_addopts(c) for c in commands):
            addopts.append(where)
        for command in commands:
            run = pytest_run(command, where, directory)
            if run is not None:
                runs.append(run)
    return runs, addopts


def real_runs() -> tuple[list[PytestRun], list[str]]:
    makefile_text = MAKEFILE_PATH.read_text()
    runs, addopts = makefile_scan(makefile_text)
    addopts += [f"Makefile line {n}" for n in addopts_lines(makefile_text)]
    found, env_addopts = workflows_scan(WORKFLOWS_DIR)
    return runs + found, addopts + env_addopts


def workflow_files(directory) -> list:
    """Every workflow file of a directory, `.yml` and `.yaml` alike (GitHub reads
    both), sorted and each once."""
    return sorted(set(directory.glob("*.yml")) | set(directory.glob("*.yaml")))


def workflows_scan(directory) -> tuple[list[PytestRun], list[str]]:
    """(the pytest invocations of every workflow file of a directory, the steps that
    set PYTEST_ADDOPTS)."""
    runs, addopts = [], []
    for path in workflow_files(directory):
        found, env_addopts = workflow_runs(path.name, path.read_text())
        runs += found
        addopts += env_addopts
    return runs, addopts


# --- Classification and the rules ---------------------------------------------------


_VALUE_OPTIONS = {
    "-p",
    "-m",
    "-k",
    "-c",
    "-o",
    "-W",
    "--tb",
    "--timeout",
    "--cov",
    "--cov-report",
    "--durations",
    "--maxfail",
    "--color",
    "--deselect",
    "--ignore",
    "--randomly-seed",
}


def suite_paths(run: PytestRun, variables: dict[str, list[str]]) -> list[str]:
    """The run's test paths, repo-relative, with `:=` make variables expanded. A word
    still holding a variable or a make function (`$$xml`, `$(if ...)`) is not read as a
    path."""
    expanded: list[str] = []
    for argument in run.arguments:
        match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", argument)
        expanded += variables.get(match.group(1), [argument]) if match else [argument]
    paths, skip = [], False
    for argument in expanded:
        if skip:
            skip = False
        elif argument.startswith("-"):
            skip = argument in _VALUE_OPTIONS
        elif not argument.startswith("$"):
            path = argument.split("::")[0]
            paths.append(posixpath.normpath(posixpath.join(run.cwd, path)))
    return paths


def _matches(pattern: str, path: str) -> bool:
    want, have = pattern.split("/"), path.split("/")
    if pattern.endswith(".py") and len(have) != len(want):
        return False
    return len(have) >= len(want) and all(map(fnmatchcase, have, want))


def suite_of(path: str, suites: dict[str, str]) -> str | None:
    """The most specific table entry that matches a path, or None."""
    found = [pattern for pattern in suites if _matches(pattern, path)]
    return max(found, key=lambda p: (p.count("/"), p.endswith(".py")), default=None)


def randomly_blocked(arguments: tuple[str, ...]) -> bool:
    """Whether pytest runs with the plugin blocked: the last `-p` naming it wins."""
    blocked = False
    for index, argument in enumerate(arguments):
        if argument == "-p":
            value = arguments[index + 1] if index + 1 < len(arguments) else ""
        elif argument.startswith("-p") and not argument.startswith("--"):
            value = argument[2:]
        else:
            continue
        if value == "no:randomly":
            blocked = True
        elif value in ("randomly", "pytest_randomly"):
            blocked = False
    return blocked


def unit_suites(path: str, pattern: str, services: list[str]) -> list[str]:
    """The unit suites a path stands for: its service's suite, or every service in
    SERVICES when the service name is a variable or a make function."""
    if pattern != "services/*/tests":
        return [pattern]
    service = path.split("/")[1]
    if "$" in service:
        return [f"services/{name}/tests" for name in services]
    return [f"services/{service}/tests"]


def run_problems(
    run: PytestRun,
    variables: dict[str, list[str]],
    suites: dict[str, str] = SUITES,
    ordered: dict[str, str] | None = None,
) -> list[str]:
    """Why a run breaks the rules of the module docstring, or an empty list."""
    ordered = ORDERED_UNIT_SUITES if ordered is None else ordered
    problems = []
    if "PYTEST_ADDOPTS" in run.assigned:
        problems.append("PYTEST_ADDOPTS is assigned on the command")
    paths = suite_paths(run, variables)
    if not paths:
        return problems + ["it names no test path, so it cannot be classified"]
    patterns = [suite_of(path, suites) for path in paths]
    unknown = [path for path, pattern in zip(paths, patterns) if pattern is None]
    if unknown:
        return problems + [
            f"no entry of the guard's SUITES table classifies {', '.join(unknown)}: decide "
            "whether it is a unit suite (shuffled) or a stack, Postgres-live, or lab "
            "suite (ordered) and add it"
        ]
    kinds = {suites[pattern] for pattern in patterns}
    if len(kinds) > 1:
        return problems + [f"it mixes suites of different kinds ({', '.join(sorted(kinds))})"]
    kind = kinds.pop()
    blocked = randomly_blocked(run.arguments)
    if kind != UNIT:
        if not blocked:
            problems.append(f"a {kind} run must carry -p no:randomly (issue #1568)")
        return problems
    services = variables.get("SERVICES", [])
    covered = sorted(
        {s for path, p in zip(paths, patterns) for s in unit_suites(path, p, services)}
    )
    decisions = {suite in ordered for suite in covered}
    if len(decisions) > 1:
        return problems + [
            "it runs unit suites with different shuffle decisions in one command "
            f"(ordered: {', '.join(s for s in covered if s in ordered)})"
        ]
    if decisions.pop():
        if not blocked:
            problems.append("an ordered unit suite (ORDERED_UNIT_SUITES) must carry -p no:randomly")
        return problems
    if blocked:
        problems.append(
            "a shuffled unit suite carries -p no:randomly; list it in ORDERED_UNIT_SUITES "
            "with what remains, or remove the flag"
        )
    if any(a.startswith("--randomly-dont-reorganize") for a in run.arguments):
        problems.append("a shuffled unit suite carries --randomly-dont-reorganize")
    if any(a.startswith("--randomly-seed") for a in run.arguments):
        problems.append("a shuffled unit suite carries a fixed --randomly-seed")
    return problems


# --- The real tree ------------------------------------------------------------------


def _variables() -> dict[str, list[str]]:
    return makefile_variables(MAKEFILE_PATH.read_text())


def test_every_pytest_run_follows_its_order_decision():
    runs, _ = real_runs()
    variables = _variables()
    broken = [
        f"{run.where} (cd {run.cwd or '.'}; pytest {' '.join(run.arguments)}): "
        + "; ".join(problems)
        for run in runs
        if (problems := run_problems(run, variables))
    ]
    assert not broken, "\n".join(broken)


def test_the_scan_sees_every_kind_of_run():
    """A floor under the scan: if it stopped finding the runs it exists for, every
    other test here would pass on an empty list."""
    runs, _ = real_runs()
    variables = _variables()
    kinds = {
        SUITES[suite_of(path, SUITES)]
        for run in runs
        for path in suite_paths(run, variables)
        if suite_of(path, SUITES)
    }
    assert kinds == {UNIT, STACK, PG_LIVE, LAB}
    assert any("nightly.yml" in run.where for run in runs)
    assert len(runs) >= 40, len(runs)


def test_every_table_entry_classifies_a_run():
    runs, _ = real_runs()
    variables = _variables()
    used = {suite_of(path, SUITES) for run in runs for path in suite_paths(run, variables)}
    stale = sorted(set(SUITES) - used)
    assert not stale, f"these SUITES entries classify no pytest run: {stale}"


def test_ordered_unit_suites_are_real_unit_suites_with_a_reason():
    services = _variables()["SERVICES"]
    real = {"tests/unit", "infra/restarter/tests", "infra/ai-mock/tests"} | {
        f"services/{s}/tests" for s in services
    }
    for suite, remains in ORDERED_UNIT_SUITES.items():
        assert suite in real, suite
        assert remains.strip(), f"{suite} is listed with no reason"


def test_pytest_addopts_is_set_nowhere():
    _, addopts = real_runs()
    assert not addopts, f"PYTEST_ADDOPTS is set here: {addopts}"


def _pyprojects():
    yield REPO_ROOT / "pyproject.toml"
    yield from sorted((REPO_ROOT / "services").glob("*/pyproject.toml"))


def test_the_plugin_is_a_root_dev_dependency_and_no_config_turns_it_off():
    root = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    dev = root["dependency-groups"]["dev"]
    assert any(re.match(rf"{PLUGIN}\b", spec) for spec in dev), dev
    for path in _pyprojects():
        options = tomllib.loads(path.read_text()).get("tool", {}).get("pytest", {})
        addopts = options.get("ini_options", {}).get("addopts", "")
        text = addopts if isinstance(addopts, str) else " ".join(addopts)
        assert "randomly" not in text, f"{path} addopts: {text}"


# --- The scan itself, on synthetic input -------------------------------------------

_VARIABLES = {"SERVICES": ["alpha", "beta"], "LAB_TESTS": ["tests/nos_lab/test_x_live.py"]}


def _one_run(makefile: str) -> PytestRun:
    runs = makefile_runs(makefile)
    assert len(runs) == 1, runs
    return runs[0]


def _problems(recipe: str, ordered: dict[str, str] | None = None) -> list[str]:
    return run_problems(_one_run(f"some-target:\n{recipe}\n"), _VARIABLES, ordered=ordered or {})


SOUND = {
    "stack run with the flag": "\tuv run pytest tests/integration/ -v -x -p no:randomly",
    "the attached spelling": "\tuv run pytest tests/contract/ -pno:randomly",
    "the flag ahead of the path": "\tuv run pytest -p no:randomly tests/e2e/ -m smoke",
    "a node id": "\tuv run pytest tests/e2e/test_a.py::test_b -p no:randomly",
    "pg-live from its service": "\t(cd services/a && HERD_TEST_PG_REQUIRED=1 \\\n"
    "\t\tuv run pytest tests/test_x_live_pg.py -v -p no:randomly)",
    "a new pg-live suite": "\tcd services/z && uv run pytest tests/test_new_live_pg.py "
    "-p no:randomly",
    "a lab run through a := variable": "\tuv run pytest $(LAB_TESTS) -v -p no:randomly",
    "a new lab suite in a service": "\tcd services/auth && uv run pytest "
    "tests/test_new_live.py -v -p no:randomly",
    "a shuffled unit suite": "\tuv run pytest tests/unit/ -v",
    "a shuffled service suite": "\tcd services/alpha && uv run pytest tests/ -v",
    "a new service suite": "\tcd services/gamma && uv run pytest tests/ -v",
    "the service loop": "\t@for svc in $(SERVICES); do \\\n"
    "\t\t(cd services/$$svc && uv run pytest tests/ -v) || exit $$?; \\\n\tdone",
    "a generated service target": "\tcd services/$(@:test-%=%) && uv run pytest tests/ -v "
    "$(if $(COV_XML),--cov-report=xml:x.xml,--cov-report=html)",
    "uv run with options": "\tuv run --frozen --python 3.12 pytest tests/e2e/ -p no:randomly",
    "python -m pytest behind env": "\tenv -u VIRTUAL_ENV uv run python -m pytest "
    "tests/integration/ -p no:randomly",
    "inside an if": "\tif true; then uv run pytest tests/e2e/ -p no:randomly; fi",
}


@pytest.mark.parametrize("case", sorted(SOUND))
def test_scan_accepts_an_honest_run(case: str):
    assert _problems(SOUND[case]) == [], case


BROKEN = {
    "stack run without the flag": "\tuv run pytest tests/integration/ -v -x",
    "the flag in a trailing comment": "\tuv run pytest tests/e2e/ -v  # -p no:randomly",
    "the flag on another command": "\techo -p no:randomly && uv run pytest tests/e2e/",
    "the module name only": "\tuv run pytest tests/e2e/ -p no:pytest_randomly",
    "loaded again after the block": "\tuv run pytest tests/e2e/ -p no:randomly -p randomly",
    "loaded again by module name": "\tuv run pytest tests/e2e/ -p no:randomly -p pytest_randomly",
    "a lab file in a service": "\tcd services/auth && uv run pytest "
    "tests/test_ldap_service_live.py",
    "pg-live without the flag": "\tcd services/a && uv run pytest tests/test_x_live_pg.py",
    "a new lab suite in a service without the flag": "\tcd services/auth && uv run pytest "
    "tests/test_new_live.py -v",
    "lab through a variable": "\tuv run pytest $(LAB_TESTS) -v",
    "uv run with options": "\tuv run --frozen pytest tests/e2e/",
    "timeout and env wrappers": "\ttimeout 900 env -u X uv run python3 -m pytest tests/e2e/",
    "a bare pytest path": "\t.venv/bin/pytest tests/contract/",
    "inside a loop": "\tfor f in a; do uv run pytest tests/e2e/; done",
    "an unknown suite": "\tuv run pytest tests/newsuite/ -p no:randomly",
    "a path outside every suite": "\tcd scripts && uv run pytest test_x.py",
    "no test path": "\tcd services/alpha && uv run pytest -v",
    "unit and stack in one run": "\tuv run pytest tests/unit/ tests/integration/ -p no:randomly",
    "a shuffled unit suite ordered": "\tuv run pytest tests/unit/ -v -p no:randomly",
    "a shuffled service suite ordered": "\tcd services/alpha && uv run pytest tests/ -pno:randomly",
    "the loop ordered": "\tfor svc in $(SERVICES); do (cd services/$$svc && uv run pytest "
    "tests/ -p no:randomly); done",
    "a unit suite with its order kept": "\tuv run pytest tests/unit/ --randomly-dont-reorganize",
    "a unit suite on a fixed seed": "\tuv run pytest tests/unit/ --randomly-seed=1",
    "PYTEST_ADDOPTS on the command": "\tPYTEST_ADDOPTS=-pno:randomly uv run pytest tests/unit/",
    "PYTEST_ADDOPTS through env": "\tenv PYTEST_ADDOPTS=x uv run pytest tests/e2e/ -p no:randomly",
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_scan_flags_a_broken_run(case: str):
    assert _problems(BROKEN[case]) != [], case


@pytest.mark.parametrize(
    ("path", "entry"),
    [
        ("services/auth/tests/test_new_live.py", "services/*/tests/*_live.py"),
        ("services/auth/tests/test_ldap_service_live.py", "services/*/tests/*_live.py"),
        ("services/a/tests/test_x_live_pg.py", "services/*/tests/*_live_pg.py"),
        ("services/a/tests/test_x.py", "services/*/tests"),
        # A `.py` entry here names files directly under a service's tests/ only.
        ("services/a/tests/integration/test_x_live.py", "services/*/tests"),
    ],
)
def test_the_most_specific_entry_classifies_a_path(path: str, entry: str):
    assert suite_of(path, SUITES) == entry


def test_scan_does_not_see_a_pytest_inside_sh_c():
    """Pins the Limits sentence: the quoted command is one word."""
    for recipe in (
        "\tsh -c 'uv run pytest tests/e2e/'",
        '\tbash -c "cd services/a && uv run pytest tests/"',
        "\tbash -ec 'python -m pytest tests/e2e/'",
    ):
        assert makefile_runs(f"some-target:\n{recipe}\n") == [], recipe
    for recipe, arguments in (
        ("\tsh -c pytest", ()),
        ("\tsh -c 'cd x && .venv/bin/pytest' tests/e2e/", ("tests/e2e/",)),
    ):
        assert _one_run(f"some-target:\n{recipe}\n").arguments == arguments, recipe


def test_scan_reads_the_ordered_unit_table_both_ways():
    ordered = {"services/beta/tests": "two order-dependent tests remain"}
    assert _problems("\tcd services/beta && uv run pytest tests/ -p no:randomly", ordered) == []
    assert _problems("\tcd services/beta && uv run pytest tests/", ordered) != []
    assert _problems("\tcd services/alpha && uv run pytest tests/", ordered) == []
    loop = "\tfor svc in $(SERVICES); do (cd services/$$svc && uv run pytest tests/); done"
    assert "different shuffle decisions" in _problems(loop, ordered)[0]


@pytest.mark.parametrize(
    "recipe",
    [
        '\techo "uv run pytest tests/e2e/"',
        "\tprintf 'pytest tests/e2e/'",
        "\tfind . -name .pytest_cache -exec rm -rf {} +",
        "\t# uv run pytest tests/e2e/",
        "\tuv run playwright install chromium",
    ],
)
def test_scan_finds_no_run_where_none_starts(recipe: str):
    assert makefile_runs(f"some-target:\n{recipe}\n") == []


def test_scan_reads_every_rule_and_skips_make_level_lines():
    text = (
        "SERVICES := alpha beta\n"
        "X ?= $(if $(Y),a,b)\n"
        "one: two  ## help text: with a colon\n"
        "\tuv run pytest tests/unit/\n"
        "\n# a comment: between rules\n"
        "$(addprefix test-,$(filter-out beta,$(SERVICES))):\n"
        "\tcd services/$(@:test-%=%) && uv run pytest tests/\n"
        "three: export FOO := 1\n"
        "three:\n"
        "\tuv run pytest tests/e2e/\n"
    )
    runs = makefile_runs(text)
    assert [(run.where, run.cwd) for run in runs] == [
        ("Makefile target one", ""),
        (
            "Makefile target $(addprefix test-,$(filter-out beta,$(SERVICES)))",
            "services/${MAKE_FUNCTION}",
        ),
        ("Makefile target three", ""),
    ]


_WORKFLOW = """
on: push
jobs:
  job:
    steps:
      - name: Stack
        run: uv run pytest tests/integration/ -v{flag}
      - name: Unit in a directory
        working-directory: services/alpha
        run: |
          echo start
          uv run pytest tests/ -v
"""


def test_scan_reads_workflow_steps():
    sound, addopts = workflow_runs("w.yml", _WORKFLOW.format(flag=" -p no:randomly"))
    assert addopts == []
    assert [(run.where, run.cwd) for run in sound] == [
        ("w.yml job job step 'Stack'", ""),
        ("w.yml job job step 'Unit in a directory'", "services/alpha"),
    ]
    assert [run_problems(run, _VARIABLES, ordered={}) for run in sound] == [[], []]
    broken, _ = workflow_runs("w.yml", _WORKFLOW.format(flag=""))
    assert run_problems(broken[0], _VARIABLES, ordered={}) != []


def test_scan_reads_yml_and_yaml_workflow_files(tmp_path):
    (tmp_path / "a.yml").write_text(_WORKFLOW.format(flag=" -p no:randomly"))
    (tmp_path / "b.yaml").write_text(_WORKFLOW.format(flag=""))
    (tmp_path / "c.txt").write_text(_WORKFLOW.format(flag=""))
    assert [path.name for path in workflow_files(tmp_path)] == ["a.yml", "b.yaml"]
    runs, _ = workflows_scan(tmp_path)
    broken = {
        run.where: problems
        for run in runs
        if (problems := run_problems(run, _VARIABLES, ordered={}))
    }
    assert list(broken) == ["b.yaml job job step 'Stack'"], broken
    assert broken["b.yaml job job step 'Stack'"] == [
        "a stack run must carry -p no:randomly (issue #1568)"
    ]


@pytest.mark.parametrize(
    "where",
    [
        "env:\n  PYTEST_ADDOPTS: -p no:randomly\n",
        "",
    ],
)
def test_scan_finds_pytest_addopts_in_a_workflow_env(where: str):
    text = where + _WORKFLOW.format(flag=" -p no:randomly")
    if not where:
        text = text.replace(
            "      - name: Stack\n",
            "      - name: Stack\n        env:\n          PYTEST_ADDOPTS: x\n",
        )
    _, addopts = workflow_runs("w.yml", text)
    assert addopts, text


def test_randomly_blocked_reads_the_last_word():
    assert randomly_blocked(("-p", "no:randomly"))
    assert randomly_blocked(("-p", "randomly", "-p", "no:randomly"))
    assert not randomly_blocked(("-p", "no:randomly", "-prandomly"))
    assert not randomly_blocked(("-p", "no:pytest_randomly"))
    assert not randomly_blocked(("--pdb",))
    assert not randomly_blocked(("-p", "no:cacheprovider"))


@pytest.mark.parametrize(
    "recipe",
    [
        "\texport PYTEST_ADDOPTS=-prandomly; uv run pytest tests/e2e/ -p no:randomly",
        "\tPYTEST_ADDOPTS=x; export PYTEST_ADDOPTS; true",
        "\tenv PYTEST_ADDOPTS=x true",
    ],
)
def test_scan_finds_pytest_addopts_in_a_recipe(recipe: str):
    assert set(makefile_scan(f"some-target:\n{recipe}\n")[1]) == {"Makefile target some-target"}


def test_scan_finds_pytest_addopts_written_to_github_env():
    step = '          echo "PYTEST_ADDOPTS=-p randomly" >> "$GITHUB_ENV"\n'
    text = _WORKFLOW.format(flag="").replace("          echo start\n", step)
    assert workflow_runs("w.yml", text)[1] == ["w.yml job job step 'Unit in a directory'"]
