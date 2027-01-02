"""Static pin: every tracked test file is run by a phase of `make everything`, or stands
in LEFT_OUT with its reason, the decision, and the target that does run it (issue #2695).

No stack, no make, no import of a scanned file: this lists the tracked files with
`git ls-files`, reads the Makefile's text with tests/unit/_gate_phases.py, and reads
Python files with `ast`. Two tests start a program on a scratch tree, to hold the reading
against the real thing: one a pytest that only collects, one a `make` that only echoes.

Why: a test file that no phase reaches is written, reviewed, merged, and never run, and
nothing turns red. Other guards pin parts of this, each more closely than this one does:
the live PostgreSQL suites run hard-required (test_pg_live_gate_wiring.py), the NOS lab
files are each in one list (test_nos_lab_ci_wiring.py), and every browser test and every
`ai_model` test is selected by the right run (test_e2e_pass_selection.py,
test_ai_model_marker_wiring.py). This one holds the whole tree, file by file.

A test file is a tracked file a runner would collect by its name:

- pytest: `test_*.py`, `*_test.py`, and a `test*.txt` that holds a `>>>` doctest prompt;
- vitest: `*.test.*` and `*.spec.*` with a js, ts, jsx, or tsx ending (also cjs, mts, ...).

A phase runs a file when `everything` reaches, through prerequisites and sub-makes, a
command that runs it:

- a pytest command that names the file, or a folder above it with no folder between the
  two that pytest skips by name (`build`, `dist`, `venv`, `node_modules`, `*.egg`, a name
  starting with a dot, ...); that no `--ignore` or `--ignore-glob` drops; and whose
  `--deselect` options and last `-m` expression leave at least one of the file's tests, by
  the names and markers test_e2e_pass_selection.py reads;
- a whole vitest run (`npx vitest run`, or `npm test` whose package.json script is one) in
  a folder above it, `node_modules` and `.git` left out.

A command counts only when the gate cannot pass without running it and its failure fails
the gate: `[ "$$sig" = 0 ] && <command>` counts, since a false test fails the line. It does
not count behind `||`, before `;`, `|`, or `&`, on a line with a `-` prefix, after an
`exec` or an `exit` that may be 0 in the same shell, or inside an `if`, a loop, a `case`, a
`{ }` group, a function, or a `$( )`; and neither does one with an argument off a short
list (so `-k`, a node id, `--collect-only`, `--lf`, a vitest path filter, or a glob), with
PYTEST_ADDOPTS or PYTEST_PLUGINS set, or with no path. The failure lists every such command
with its reason.

What is pinned:

- every test file is run by a phase or is in LEFT_OUT, and every LEFT_OUT entry names a
  test file, is needed (no phase runs the file), is run by the target it names, by the
  same reading, and quotes words its decision document still holds;
- SERVICES names every folder under `services/` that holds a pytest file;
- nothing in the tree changes what a runner collects behind the command's back: no pytest
  setting of SELECTING_SETTINGS in any tracked pytest configuration, no conftest.py that
  ignores paths or drops collected items, no `__test__ = False` at the top of a test file,
  no vitest configuration beside `vite.config.*`, and none of SELECTING_VITEST_KEYS in the
  `test` block of that one;
- no Python file in a folder named `tests`, and no script under `frontend/src/test`, holds
  tests under a name its runner does not collect, unless a phase names that file;
- the Makefile holds nothing the reading cannot account for that could change a recipe: an
  `include`, a `define`, `.IGNORE`, `.ONESHELL`, a rule whose target names or whose
  existence only a shell can tell, and an assignment of SHELL, MAKEFLAGS,
  PYTEST_ADDOPTS, or another name of _REACHES_EVERY_RECIPE and _REACHES_EVERY_PYTEST in
  _gate_phases.py are each refused.

Limits:

- A file counts as run when a phase selects it, whatever its tests then do: a suite that
  skips in every phase counts (the live suites skip in the coverage phase too, and the
  guards above hold the runs that count). A test that a marker expression drops from a
  file whose other tests run is not reported.
- Only tracked files are seen: a new file counts once it is added to the index. Tests in
  another language or runner, the locust classes of `tests/load/`, and a check that is a
  plain script are not test files here.
- The environment is not read: an exported PYTEST_ADDOPTS or MAKEFLAGS, a variable given
  to `make everything` on its command line, an npm or uv configuration outside the
  repository. A `?=` variable has its default.
- Markers are read from the source. In a file that carries a name of the expression where
  the reading does not look (`pytest.param(..., marks=...)`, a class attribute), the run
  is taken not to select the file. A marker added by a hook is not seen.
- A hook is judged in a conftest.py only, and by the plain ways to drop an item: a store
  into or a delete from the list, a list method that removes, a `pytest_deselected` call.
- The Makefile: a make function or a `$(shell ...)` that is not read makes the value
  unread, and a command that depends on it does not count. A shell function that ends the
  shell, a `trap` with `exit 0`, and a pattern rule are not seen.
- Read conservatively, so an honest change may have to be written another way: a loop over
  suites, a pytest with no path, a phase chosen by an `if`, a runner behind a wrapper
  other than `env`, `timeout`, or the suite bound script, and a target with a variable of
  its own do not count.
- Only `everything` is judged: which files CI, the nightly, and `master` run is not.
"""

from __future__ import annotations

import ast
import fnmatch
import functools
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass

import pytest

from ._gate_phases import ROOT, Phases, PytestRun, read_makefile, read_phases
from .test_e2e_pass_selection import (
    UnreadableMarker,
    _mark_name,
    _read_marker_nodes,
    scan_e2e_sources,
    selected,
)
from .test_pg_live_gate_wiring import REPO_ROOT

GOAL = "everything"


@dataclass(frozen=True)
class LeftOut:
    """Why no phase runs a file: the reason, where that was decided (a document and words
    it holds), and the target that does run the file."""

    reason: str
    document: str
    words: str
    target: str


_A_MEASUREMENT = LeftOut(
    reason="a scored measurement of a real model (issue #826), not a test with a verdict",
    document="docs/GAPS.md",
    words="only through `make ai-eval`; both need a stack with a real provider",
    target="ai-eval",
)
_NIGHTLY_ONLY = LeftOut(
    reason="needs a running stack and the NOS lab together (issue #785), so the nightly runs it",
    document="docs/NOS_LAB.md",
    words="neither local gate runs `make nos-test-feature`",
    target="nos-test-feature",
)
LEFT_OUT = {
    "tests/ai_eval/test_generate_eval.py": _A_MEASUREMENT,
    "tests/ai_eval/test_template_proposal_eval.py": _A_MEASUREMENT,
    "tests/nos_lab/test_frr_l3_via_stack_live.py": _NIGHTLY_ONLY,
    "tests/nos_lab/test_srl_l2_via_stack_live.py": _NIGHTLY_ONLY,
}

# pytest's default `norecursedirs`.
SKIPPED_FOLDERS = (
    "*.egg",
    ".*",
    "_darcs",
    "build",
    "CVS",
    "dist",
    "node_modules",
    "venv",
    "{arch}",
)
SELECTING_SETTINGS = {
    "addopts",
    "norecursedirs",
    "python_classes",
    "python_files",
    "python_functions",
}
# A pytest configuration file that would win over the pyproject.toml beside it.
PYTEST_FILES = {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
SELECTING_VITEST_KEYS = {
    "browser",
    "changed",
    "dir",
    "exclude",
    "extends",
    "include",
    "includeSource",
    "passWithNoTests",
    "projects",
    "related",
    "root",
    "shard",
    "testNamePattern",
    "typecheck",
    "workspace",
}
_IGNORING_NAMES = {
    "collect_ignore",
    "collect_ignore_glob",
    "pytest_collect_directory",
    "pytest_collect_file",
    "pytest_ignore_collect",
    "pytest_pycollect_makeitem",
    "pytest_pycollect_makemodule",
}
_DROPPING_METHODS = {"clear", "pop", "remove", "__delitem__", "__setitem__"}
_SCRIPT = re.compile(r"\.[cm]?[jt]sx?$")
_VITEST_NAME = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
_VITEST_CALL = re.compile(r"^(?:describe|it|test)(?:\.\w+)*\(", re.MULTILINE)
_STRING_OR_COMMENT = re.compile(
    r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*.*?\*/", re.DOTALL
)


# --- The tree -------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def tracked_files() -> dict[str, str]:
    """Path to text of every tracked file this guard reads; other files map to ""."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True, text=True
    ).stdout.split("\0")
    files = {}
    for path in filter(None, listed):
        on_disk = REPO_ROOT / path
        if on_disk.is_file():
            read = path.endswith((".py", ".toml", ".ini", ".cfg", ".txt", ".md", "package.json"))
            read = read or path == "Makefile" or bool(_SCRIPT.search(path))
            files[path] = on_disk.read_text(errors="replace") if read else ""
    return files


def _name(path: str) -> str:
    return posixpath.basename(path)


def is_pytest_file(path: str, text: str) -> bool:
    name = _name(path)
    if fnmatch.fnmatchcase(name, "test*.txt"):
        return ">>>" in text
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def is_vitest_file(path: str) -> bool:
    return bool(_VITEST_NAME.search(path)) and not {"node_modules", ".git"} & set(path.split("/"))


def is_test_file(path: str, text: str) -> bool:
    return is_pytest_file(path, text) or is_vitest_file(path)


# --- Which files a run takes ----------------------------------------------------------


def _under(path: str, folder: str) -> bool:
    return folder == "." or path.startswith(f"{folder}/")


def _folders_below(path: str, folder: str) -> list[str]:
    """The names of the folders between `folder` and the file."""
    rest = path if folder == "." else path.removeprefix(f"{folder}/")
    return rest.split("/")[:-1]


@functools.lru_cache(maxsize=None)
def _tests_of(
    path: str, text: str, names: frozenset[str]
) -> tuple[tuple[str, frozenset[str]], ...] | None:
    """(node id, markers) of each test of a file, or None when one of `names` stands in the
    file as a marker this does not read. A file whose tests are not seen (imported ones, a
    doctest text) counts as one test with no marker."""
    if not path.endswith(".py"):
        return ((path, frozenset()),)
    try:
        tests = scan_e2e_sources({path: text})
    except UnreadableMarker:
        return None
    tree = ast.parse(text)
    read = _read_marker_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _mark_name(node) in names and id(node) not in read:
            return None
    return tuple((test, frozenset(marks)) for test, marks in tests.items()) or (
        (path, frozenset()),
    )


def _selects_a_test(run: PytestRun, path: str, text: str) -> bool:
    """Whether the run's marker expression and its `--deselect` prefixes leave a test."""
    if any(path.startswith(prefix) for prefix in run.deselected):
        return False
    dropped = tuple(prefix for prefix in run.deselected if prefix.startswith(f"{path}::"))
    if not run.marks.strip() and not dropped:
        return True
    names = frozenset(re.findall(r"\w+", run.marks)) - {"and", "or", "not"}
    tests = _tests_of(path, text, names)
    return tests is not None and any(
        not test.startswith(dropped) and selected(run.marks, set(marks)) for test, marks in tests
    )


def pytest_takes(run: PytestRun, path: str, text: str) -> bool:
    """Whether a pytest run collects at least one test of a file, by path and marker."""
    named = path in run.paths
    if not named and not (
        is_pytest_file(path, text)
        and any(
            _under(path, folder)
            and not any(
                fnmatch.fnmatchcase(part, pattern)
                for part in _folders_below(path, folder)
                for pattern in SKIPPED_FOLDERS
            )
            for folder in run.paths
        )
    ):
        return False
    if any(path == ignored or _under(path, ignored) for ignored in run.ignored):
        return False
    # pytest matches the glob against the file and against each folder it enters.
    parts = path.split("/")
    above = [f"{ROOT}/{'/'.join(parts[: n + 1])}" for n in range(len(parts))]
    if any(fnmatch.fnmatch(one, glob) for glob in run.ignored_globs for one in above):
        return False
    return _selects_a_test(run, path, text)


def taken_by(phases: Phases, path: str, text: str) -> bool:
    if is_vitest_file(path):
        return any(_under(path, run.directory) for run in phases.vitest)
    # The runs with no marker expression first: they need no reading of the file.
    runs = sorted(phases.pytest, key=lambda run: bool(run.marks))
    return any(pytest_takes(run, path, text) for run in runs)


# --- The checks -----------------------------------------------------------------------


def _phases(files: dict[str, str], goal: str = GOAL) -> Phases:
    return read_phases(files["Makefile"], goal, files)


def files_without_a_phase(files: dict[str, str], left_out: dict[str, LeftOut]) -> list[str]:
    """The test files no phase runs and the table does not name."""
    phases = _phases(files)
    return [
        path
        for path, text in sorted(files.items())
        if is_test_file(path, text) and path not in left_out and not taken_by(phases, path, text)
    ]


def left_out_problems(files: dict[str, str], left_out: dict[str, LeftOut]) -> list[str]:
    """What is wrong with the entries of the table."""
    phases = _phases(files)
    problems = []
    for path, entry in sorted(left_out.items()):
        text = files.get(path)
        if text is None or not is_test_file(path, text):
            problems.append(f"{path} is no tracked test file: remove the entry")
            continue
        if taken_by(phases, path, text):
            problems.append(f"{path} is run by a phase of make {GOAL}: remove the entry")
        if not taken_by(_phases(files, entry.target), path, text):
            problems.append(f"{path} is not run by make {entry.target}, the target it names")
        if not entry.reason.strip():
            problems.append(f"{path} is left out with no reason")
        document = " ".join(files.get(entry.document, "").split())
        if not entry.words.strip() or " ".join(entry.words.split()) not in document:
            problems.append(f"{path}: {entry.document} does not say {entry.words!r}")
    return problems


def services_with_tests(files: dict[str, str]) -> set[str]:
    return {
        path.split("/")[1]
        for path, text in files.items()
        if path.startswith("services/") and path.count("/") > 1 and is_pytest_file(path, text)
    }


def services_left_out(files: dict[str, str]) -> set[str]:
    """Folders of `services/` that hold tests and that SERVICES does not name."""
    named = read_makefile(files["Makefile"]).value("SERVICES").split()
    return services_with_tests(files) - set(named)


def _pytest_setting_problems(path: str, text: str) -> list[str]:
    if _name(path) in PYTEST_FILES:
        return [f"{path} is a pytest configuration this guard does not read"]
    if _name(path) in ("tox.ini", "setup.cfg"):
        found = re.search(r"^\[(?:tool:)?pytest\]", text, re.MULTILINE)
        return [f"{path} holds a pytest configuration this guard does not read"] if found else []
    table = tomllib.loads(text).get("tool", {}).get("pytest", {})
    given = {**table, **table.get("ini_options", {})}
    return [f"{path} sets pytest's {name}" for name in sorted(SELECTING_SETTINGS & set(given))]


def _drops_items(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a pytest_collection_modifyitems takes items out of the list it is given."""
    for node in ast.walk(function):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(node.value, ast.Name) and node.value.id == "items":
                return True
        elif isinstance(node, ast.Attribute):
            on_items = isinstance(node.value, ast.Name) and node.value.id == "items"
            if node.attr == "pytest_deselected" or (on_items and node.attr in _DROPPING_METHODS):
                return True
    return False


def _conftest_problems(path: str, text: str) -> list[str]:
    problems = []
    for node in ast.walk(ast.parse(text)):
        name = getattr(node, "name", None) or getattr(node, "id", None)
        if name in _IGNORING_NAMES:
            problems.append(f"{path}:{node.lineno} uses {name}, which changes what is collected")
        elif name == "pytest_collection_modifyitems" and _drops_items(node):
            problems.append(f"{path}:{node.lineno} drops collected tests")
    return problems


def _switches_itself_off(text: str) -> bool:
    """Whether a module sets `__test__` to anything but True at its top level."""
    if "__test__" not in text:
        return False
    for node in ast.parse(text).body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(t, ast.Name) and t.id == "__test__" for t in targets):
            if not (isinstance(node.value, ast.Constant) and node.value.value is True):
                return True
    return False


def vitest_config_problems(path: str, text: str) -> list[str]:
    """Why a vite.config.* may change which files vitest collects."""
    code = _STRING_OR_COMMENT.sub(lambda m: '""' if m[0][0] in "\"'`" else " ", text)
    problems = [f"{path} sets a root"] if re.search(r"\broot\s*[:,]", code) else []
    blocks = list(re.finditer(r"\btest\s*:\s*\{", code))
    if len(blocks) > 1 or len(blocks) != len(re.findall(r"\btest\s*:\s*(?![/\s])", code)):
        return [*problems, f"{path} holds a test setting that is not one {{ }} block"]
    for block in blocks:
        depth, own = 1, ""
        for ch in code[block.end() :]:
            depth -= ch in "}])"
            if depth == 0:
                break
            own += ch if depth == 1 else ""
            depth += ch in "{[("
        keys = set(re.findall(r"(?:^|[{,\s])(\w+)\s*(?=[:,(]|$)", own))
        problems += [f"{path} sets vitest's {k}" for k in sorted(keys & SELECTING_VITEST_KEYS)]
        if "..." in own:
            problems.append(f"{path} spreads another object into its test block")
    return problems


def collection_problems(files: dict[str, str]) -> list[str]:
    """Everything that changes what a runner collects, or what a recipe runs, without
    standing on a command this guard reads."""
    problems = list(_phases(files).problems)
    for path, text in sorted(files.items()):
        name = _name(path)
        if name in PYTEST_FILES | {"tox.ini", "setup.cfg", "pyproject.toml"}:
            problems += _pytest_setting_problems(path, text)
        elif name == "conftest.py":
            problems += _conftest_problems(path, text)
        elif name.endswith(".py") and is_pytest_file(path, text) and _switches_itself_off(text):
            problems.append(f"{path} sets __test__, so pytest collects nothing from it")
        elif re.match(r"vitest\.(?:config|workspace|projects)\.", name):
            problems.append(f"{path} is a vitest configuration this guard does not read")
        elif name.startswith("vite.config."):
            problems += vitest_config_problems(path, text)
    return problems


def _holds_tests(text: str) -> bool:
    """Whether pytest would find a test in a module if it collected it."""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.parse(text).body:
        members = [node]
        if isinstance(node, ast.ClassDef):
            members = node.body if node.name.startswith("Test") else []
        for member in members:
            if isinstance(member, functions) and member.name.startswith("test"):
                if not any("fixture" in ast.unparse(d) for d in member.decorator_list):
                    return True
    return False


def misnamed_test_files(files: dict[str, str]) -> list[str]:
    """Files that hold tests where tests live, under a name no runner collects."""
    phases = _phases(files)
    found = []
    for path, text in sorted(files.items()):
        if is_test_file(path, text):
            continue
        if path.endswith(".py") and "tests" in path.split("/")[:-1]:
            holds = _holds_tests(text) and not taken_by(phases, path, text)
        else:
            in_suite = path.startswith("frontend/src/test/") and _SCRIPT.search(path)
            holds = bool(in_suite and _VITEST_CALL.search(text))
        if holds:
            found.append(path)
    return found


def _told(paths: list[str], phases: Phases) -> str:
    """The failure message: the files by folder, then each command that did not count."""
    folders = defaultdict(list)
    for path in paths:
        folders[posixpath.dirname(path)].append(_name(path))
    lines = [f"no phase of make {GOAL} runs these test files:"]
    lines += [f"- {folder}: {', '.join(names)}" for folder, names in sorted(folders.items())]
    lines.append(
        "Give each a phase (for a service, its name in the Makefile's SERVICES), or add it to "
        "LEFT_OUT in this file with the reason, the decision, and the target that runs it."
    )
    refused = [r for r in phases.refused if "pytest" in r.command or "vitest" in r.command]
    refused += [r for r in phases.refused if r not in refused]
    lines += ["Commands that were reached and do not count:"] if refused else []
    lines += [f"- {' > '.join(r.via)}: `{r.command[:160]}`: {r.reason}" for r in refused]
    return "\n".join(lines)


# --- The repository -------------------------------------------------------------------


def test_every_test_file_is_run_by_a_phase_or_left_out_by_name():
    files = tracked_files()
    missing = files_without_a_phase(files, LEFT_OUT)
    assert not missing, _told(missing, _phases(files))


def test_every_left_out_entry_is_needed_and_its_target_runs_the_file():
    problems = left_out_problems(tracked_files(), LEFT_OUT)
    assert not problems, "\n".join(problems)


def test_services_names_every_service_folder_that_holds_tests():
    missing = services_left_out(tracked_files())
    assert not missing, (
        f"SERVICES in the Makefile does not name {sorted(missing)}, so no gate, no CI job, and "
        "no make test runs their tests"
    )


def test_nothing_changes_what_a_runner_collects():
    problems = collection_problems(tracked_files())
    assert not problems, "\n".join(problems)


def test_no_file_holds_tests_under_a_name_its_runner_does_not_collect():
    misnamed = misnamed_test_files(tracked_files())
    assert not misnamed, f"rename these so that their runner collects them: {misnamed}"


def test_the_scan_sees_the_tree_it_is_about():
    """A listing or a reading that came back empty would pass everything above."""
    files = tracked_files()
    python = [p for p, text in files.items() if is_pytest_file(p, text)]
    scripts = [p for p in files if is_vitest_file(p)]
    assert len(python) > 1000 and len(scripts) > 300
    assert len(services_with_tests(files)) >= 13
    assert _phases(files).pytest and _phases(files).vitest


# --- A made-up tree, and each way a file can escape or an honest change can be made ----
#
# The Makefile below has the shapes of the real one (generated rules, the suite bound
# script, a parallel sub-make, a stack line with traps, a lab list, a live suite), so a
# case here does not depend on the words of a recipe of the repository.

_TEST = "def test_x():\n    assert True\n"
_MAKEFILE = """\
# tests/test_new.py is named here, in a comment.
SERVICES := alpha beta
LAB_TESTS := \\
\ttests/lab/test_one_live.py
LAB_STACK_TESTS := tests/lab/test_two_live.py
JOBS ?= $(shell nproc)
SECONDS ?= 60
.PHONY: everything _backend parallel test-root test-contract test-integration \\
\t$(addprefix coverage-,$(SERVICES)) test-frontend lab lab-stack live measure down

suite_bound = $(if $(1),exec python3 -I '$(subst ','\\'',$(CURDIR))/scripts/run_bounded.py' \
$(if $(filter command line,$(origin SUITE_SECONDS)),--seconds $(SUITE_SECONDS) )--name $(1) -- )
SUITE_BOUND = $(call suite_bound,$@)

everything: clean  ## The gate
\t@echo ""
\tuv sync
\t$(MAKE) _backend
\t$(MAKE) lab
\t$(MAKE) test-frontend
\t@ok=0; sig=0; trap 'case $$ok in 1) ;; *) $(MAKE) down;; esac' EXIT; \\
\t\ttrap 'sig=1; $(MAKE) down' INT TERM; \\
\t\t[ "$$sig" = 0 ] && echo "" && echo "=== Contract ===" && \\
\t\t$(MAKE) test-contract && \\
\t\t[ "$$sig" = 0 ] && $(MAKE) test-integration COMPOSE_PROJECT_NAME=gate MARKS="not model" && \\
\t\t[ "$$sig" = 0 ] && $(MAKE) live && \\
\t\t[ "$$sig" = 0 ] && if [ "$(LOAD)" != "0" ]; then $(MAKE) load; else echo no; fi && \\
\t\tok=1 && if [ "$$sig" != 0 ]; then ok=0; false; fi

clean:
\trm -rf build

_backend:
\t@case '$(SECONDS)' in ''|0*) echo "bad" >&2; exit 2;; esac
\texec python3 -I $(CURDIR)/scripts/run_bounded.py --grace 60 --name $@ -- \\
\t\t$(MAKE) -j$(JOBS) -Otarget parallel SUITE_SECONDS=$(SECONDS)

parallel: test-root $(addprefix coverage-,$(SERVICES))

test-root:
\t$(SUITE_BOUND)uv run pytest tests/unit/ -v --durations=25

$(addprefix coverage-,$(SERVICES)):
\tcd services/$(@:coverage-%=%) && $(SUITE_BOUND)uv run pytest tests/ -v --cov=app \\
\t\t$(if $(XML),--cov-report=xml:$@.xml,--cov-report=term)

test-contract:
\tuv run pytest tests/contract/ -v -p no:randomly

MARKS :=
test-integration:
\tuv run pytest tests/integration/ -v --timeout=30 -x -m "$(MARKS)"

test-frontend:
\tcd frontend && npm test

lab:
\t@started=0; \\
\tif ! docker ps | grep -q lab; then started=1; $(MAKE) lab-up || exit 1; fi; \\
\tREQUIRED=1 uv run pytest $(LAB_TESTS) -v && [ "$$started" = 0 ]

lab-stack:
\tuv run pytest $(LAB_STACK_TESTS) -v

live:
\t@dsn="x"; \\
\t(cd services/alpha && DSN="$$dsn" uv run pytest tests/test_a_live_pg.py -v) && \\
\t(cd services/beta && DSN="$$dsn" uv run pytest tests/test_b_live_pg.py -v)

measure:
\tMEASURE=1 uv run pytest tests/measure/ -v -s
"""
_VITE = """\
// Vite's default. test: { include: [] } in a comment is not a setting.
export default defineConfig({
  server: { proxy: { "/api": "http://localhost" } },
  build: { groups: [{ name: "vendor", test: /[\\/]node_modules[\\/]/ }] },
  test: { environment: "jsdom", coverage: { include: ["src/**/*.{ts,tsx}"], exclude: [] } },
});
"""
_TREE = {
    "Makefile": _MAKEFILE,
    "pyproject.toml": '[tool.pytest.ini_options]\nasyncio_mode = "auto"\ntestpaths = ["tests"]\n',
    "docs/WHY.md": "The lab suites that need a stack run\nin the nightly only. Measured by hand.\n",
    "frontend/package.json": '{"scripts": {"test": "vitest run"}}',
    "frontend/vite.config.ts": _VITE,
    "frontend/src/test/lib/a.test.ts": 'it("a", () => {});\n',
    "services/alpha/tests/conftest.py": "",
    "services/alpha/tests/test_a.py": _TEST,
    "services/alpha/tests/test_a_live_pg.py": _TEST,
    "services/beta/tests/test_b.py": _TEST,
    "services/beta/tests/test_b_live_pg.py": _TEST,
    "tests/unit/test_u.py": _TEST,
    "tests/contract/test_c.py": _TEST,
    "tests/integration/test_i.py": _TEST,
    "tests/lab/test_one_live.py": _TEST,
    "tests/lab/test_two_live.py": _TEST,
    "tests/measure/test_m.py": _TEST,
}
_LEFT = {
    "tests/lab/test_two_live.py": LeftOut(
        "a stack", "docs/WHY.md", "in the nightly only", "lab-stack"
    ),
    "tests/measure/test_m.py": LeftOut("a figure", "docs/WHY.md", "Measured by hand.", "measure"),
}
_CONTRACT = "uv run pytest tests/contract/ -v -p no:randomly"
_CONTRACT_CALL = "$(MAKE) test-contract && "
_PARALLEL = "parallel: test-root $(addprefix coverage-,$(SERVICES))"
_MODEL = "import pytest\n\n\n@pytest.mark.model\n"


def _changed(added: dict[str, str | None] | None = None, *edits: tuple[str, str]):
    """The made-up tree with files added (None removes one) and the Makefile edited; each
    edit's old text must be there exactly once, so no case can quietly change nothing."""
    files = {**_TREE, **(added or {})}
    for old, new in edits:
        assert files["Makefile"].count(old) == 1, old
        files["Makefile"] = files["Makefile"].replace(old, new)
    return {path: text for path, text in files.items() if text is not None}


def _everything_wrong(files: dict[str, str], left_out: dict[str, LeftOut]) -> list[str]:
    return [
        *files_without_a_phase(files, left_out),
        *left_out_problems(files, left_out),
        *sorted(services_left_out(files)),
        *collection_problems(files),
        *misnamed_test_files(files),
    ]


def test_the_made_up_tree_is_sound():
    assert _everything_wrong(_TREE, _LEFT) == []
    # Without the table exactly its two files are reported, so nothing else is hidden.
    assert files_without_a_phase(_TREE, {}) == sorted(_LEFT)


def _contract(new: str):
    return ({}, (_CONTRACT, new)), {"tests/contract/test_c.py"}


def _call(new: str):
    return ({}, (_CONTRACT_CALL, new)), {"tests/contract/test_c.py"}


def _new(path: str, text: str = _TEST):
    return ({path: text},), {path}


_BETA = {"services/beta/tests/test_b.py"}

# name -> (what changes, exactly the files that must be reported)
NO_PHASE = {
    "a new top-level folder": _new("checks/test_new.py"),
    "a file directly under tests/": _new("tests/test_new.py"),
    "a new folder under tests/": _new("tests/smoke/test_a.py"),
    "a new folder under infra/": _new("infra/relay/tests/test_a.py"),
    "a file beside the scripts": _new("scripts/test_a.py"),
    "a file at the root": _new("test_a.py"),
    "the other name pytest collects": _new("drivers/mock_test.py"),
    "a doctest text": _new("docs/test_it.txt", ">>> 1\n1\n"),
    "a service's test outside its tests/": _new("services/alpha/app/test_a.py"),
    "a folder whose name only starts like a suite's": _new("tests/unit_more/test_a.py"),
    "a folder pytest skips by name": _new("tests/unit/build/test_a.py"),
    "a folder with a dot": _new("services/alpha/tests/.old/test_a.py"),
    "a new lab suite in no list": _new("tests/lab/test_three_live.py"),
    "a new file beside one that is left out": _new("tests/measure/test_n.py"),
    "a vitest file outside frontend/": _new("infra/relay/relay.test.mjs", ""),
    "every test dropped by the marker": _new("tests/integration/test_m.py", _MODEL + _TEST),
    "a module-level marker": _new(
        "tests/integration/test_m.py",
        "import pytest\n\npytestmark = [pytest.mark.model]\n\n\n" + _TEST,
    ),
    "a marker where it is not read": _new(
        "tests/integration/test_m.py",
        "import pytest\n\n\n"
        '@pytest.mark.parametrize("a", [pytest.param(1, marks=pytest.mark.model)])\n'
        "def test_x(a):\n    assert a\n",
    ),
    "a service SERVICES does not name": (
        ({"services/gamma/tests/test_g.py": _TEST},),
        {"services/gamma/tests/test_g.py"},
    ),
    "a service taken out of SERVICES": (
        ({}, ("SERVICES := alpha beta", "SERVICES := alpha")),
        _BETA,
    ),
    "SERVICES assigned again below": (
        ({}, ("LAB_TESTS := ", "SERVICES := alpha\nLAB_TESTS := ")),
        _BETA,
    ),
    "a suite filtered out of the parallel phase": (
        ({}, (_PARALLEL, _PARALLEL.replace("$(SERVICES)", "$(filter-out beta,$(SERVICES))"))),
        _BETA,
    ),
    "suites only a shell can name": (
        ({}, (_PARALLEL, _PARALLEL.replace("$(SERVICES)", "$(shell ls services)"))),
        _BETA | {"services/alpha/tests/test_a.py"},
    ),
    "a marker expression that selects nothing here": (
        ({}, ('MARKS="not model"', "MARKS=model")),
        {"tests/integration/test_i.py"},
    ),
    "a second marker expression": (
        ({}, ('-m "$(MARKS)"', '-m "$(MARKS)" -mmodel')),
        {"tests/integration/test_i.py"},
    ),
    "a lab file taken out of its list": (
        ({}, ("tests/lab/test_one_live.py", "tests/lab/test_gone_live.py")),
        {"tests/lab/test_one_live.py"},
    ),
    "--ignore of the file": _contract(_CONTRACT + " --ignore=tests/contract/test_c.py"),
    "--ignore of a folder, as two words": _contract(_CONTRACT + " --ignore tests/contract"),
    "--ignore-glob": _contract(_CONTRACT + " --ignore-glob='*test_c*'"),
    "--deselect of its one test": _contract(
        _CONTRACT + " --deselect tests/contract/test_c.py::test_x"
    ),
    "--deselect of the file": _contract(_CONTRACT + " --deselect tests/contract/test_c.py"),
    "-k": _contract(_CONTRACT + " -k health"),
    "-k behind another flag": _contract(_CONTRACT + " -vk health"),
    "--collect-only": _contract(_CONTRACT + " --collect-only"),
    "--last-failed": _contract(_CONTRACT + " --lf"),
    "another configuration": _contract(_CONTRACT + " -c other.ini"),
    "a node id": _contract(_CONTRACT.replace("contract/", "contract/test_c.py::test_x")),
    "only another file named": _contract(_CONTRACT.replace("contract/", "contract/test_d.py")),
    "echoed": _contract("echo " + _CONTRACT),
    "behind a comment sign": _contract("true # " + _CONTRACT),
    "failure dropped by || true": _contract(_CONTRACT + " || true"),
    "failure dropped by a semicolon": _contract(_CONTRACT + "; echo done"),
    "failure lost to a pipe": _contract(_CONTRACT + " | tee out.txt"),
    "failure ignored by make": _contract("-" + _CONTRACT),
    "negated": _contract("! " + _CONTRACT),
    "negated, in a subshell": _contract(f"! ({_CONTRACT})"),
    "behind a bare --cov, which takes the path": _contract(
        _CONTRACT.replace("pytest", "pytest --cov")
    ),
    "in the background": _contract(_CONTRACT + " & wait"),
    "only after a failure": _contract("true || " + _CONTRACT),
    "behind an exit 0": _contract('[ -n "$$CI" ] && exit 0; ' + _CONTRACT),
    "behind an exit of unknown status": _contract("exit $$rc; " + _CONTRACT),
    "behind an exec": _contract("exec true; " + _CONTRACT),
    "inside an if": _contract(f'if [ -n "$$C" ]; then echo on && {_CONTRACT}; fi'),
    "inside an else": _contract(f'if [ -n "$$C" ]; then :; else echo on && {_CONTRACT}; fi'),
    "inside a loop": _contract(f"for x in $$LIST; do {_CONTRACT} || exit 1; done"),
    "inside a case": _contract(f"case $$C in 1) {_CONTRACT};; esac"),
    "inside a function": _contract(f"run() {{ true && {_CONTRACT}; }}"),
    "inside a substitution": _contract(f"echo $$({_CONTRACT})"),
    "PYTEST_ADDOPTS on the command": _contract("PYTEST_ADDOPTS=--co " + _CONTRACT),
    "PYTEST_ADDOPTS through env": _contract("env PYTEST_ADDOPTS=--co " + _CONTRACT),
    "PYTEST_PLUGINS on the command": _contract("PYTEST_PLUGINS=drop_all " + _CONTRACT),
    "from another directory": _contract("cd services && " + _CONTRACT),
    "from a directory an if chooses": _contract("if $$x; then cd services; fi; " + _CONTRACT),
    "behind a wrapper that is not read": _contract("./maybe.sh " + _CONTRACT),
    "the phase is no longer called": _call("true && "),
    "the phase is called as a dry run": _call("$(MAKE) -n test-contract && "),
    "the phase is called in another directory": _call("$(MAKE) -C sub test-contract && "),
    "the phase is called with another shell": _call("$(MAKE) test-contract SHELL=true && "),
    "the phase is called with make's flags set": _call("MAKEFLAGS=n $(MAKE) test-contract && "),
    "the phase's failure is dropped": _call("{ $(MAKE) test-contract || true; } && "),
    "the phase is called by an if": _call('if [ "$(C)" = 1 ]; then $(MAKE) test-contract; fi && '),
    "the phase has a variable of its own": (
        ({}, ("\ntest-contract:\n", "\ntest-contract: SHELL := /bin/true\ntest-contract:\n")),
        {"tests/contract/test_c.py"},
    ),
    "a second recipe replaces the phase's": (
        ({}, ("MARKS :=\n", "test-contract:\n\t@true\n\nMARKS :=\n")),
        {"tests/contract/test_c.py"},
    ),
    "the phase's rule stands in a branch not read": (
        ({}, ("\ntest-contract:\n", "\nifeq ($(SERVICES),none)\ntest-contract:\n")),
        {"tests/contract/test_c.py", "frontend/src/test/lib/a.test.ts"}
        | {f"tests/{rest}" for rest in ("integration/test_i.py", "lab/test_one_live.py")},
    ),
    "a folder has the phase's name": (
        (
            {"test-contract/a.txt": ""},
            (" test-contract test-integration \\", " test-integration \\"),
        ),
        {"tests/contract/test_c.py"},
    ),
    "vitest given a path": (
        ({}, ("npm test", "npm test -- src/test/pages")),
        {"frontend/src/test/lib/a.test.ts"},
    ),
    "vitest left to watch": (
        ({}, ("npm test", "npx vitest")),
        {"frontend/src/test/lib/a.test.ts"},
    ),
    "the npm script given a path": (
        ({"frontend/package.json": '{"scripts": {"test": "vitest run src/test/pages"}}'},),
        {"frontend/src/test/lib/a.test.ts"},
    ),
    "the npm script no longer vitest": (
        ({"frontend/package.json": '{"scripts": {"test": "echo no tests"}}'},),
        {"frontend/src/test/lib/a.test.ts"},
    ),
    "vitest run from another folder": (
        ({}, ("cd frontend && npm test", "cd frontend/src/lib && npx vitest run")),
        {"frontend/src/test/lib/a.test.ts"},
    ),
}


@pytest.mark.parametrize("case", sorted(NO_PHASE))
def test_a_file_that_no_phase_runs_is_reported(case: str):
    change, expected = NO_PHASE[case]
    assert set(files_without_a_phase(_changed(*change), _LEFT)) == expected


def test_a_service_that_services_does_not_name_is_reported_by_its_folder():
    added = _changed({"services/gamma/tests/test_g.py": _TEST})
    assert services_left_out(added) == {"gamma"}
    assert services_left_out(_changed({}, ("SERVICES := alpha beta", "SERVICES := beta"))) == {
        "alpha"
    }
    # A folder with no test file needs no entry, and neither does a file beside the folders.
    assert services_left_out(_changed({"services/gamma/app/main.py": "", "services/t.py": ""})) == (
        set()
    )


_COMMIT = "def pytest_collection_modifyitems(config, items):\n    "
CHANGED_COLLECTION = {
    "collect_ignore": {"tests/conftest.py": 'collect_ignore = ["unit"]\n'},
    "collect_ignore_glob": {"tests/conftest.py": 'collect_ignore_glob = ["*_a.py"]\n'},
    "a hook that ignores": {
        "tests/conftest.py": "def pytest_ignore_collect(collection_path):\n    return True\n"
    },
    "a hook that keeps some": {"tests/conftest.py": _COMMIT + "items[:] = items[:1]\n"},
    "a hook that deletes some": {"tests/conftest.py": _COMMIT + "del items[1:]\n"},
    "a hook that removes one": {"tests/conftest.py": _COMMIT + "items.remove(items[0])\n"},
    "a hook that deselects": {
        "tests/conftest.py": _COMMIT + "config.hook.pytest_deselected(items=items)\n"
    },
    "a module that switches itself off": {"tests/unit/test_u.py": "__test__ = False\n" + _TEST},
    "other file names": {
        "services/beta/pyproject.toml": '[tool.pytest.ini_options]\npython_files = ["check_*.py"]\n'
    },
    "other skipped folders": {
        "pyproject.toml": '[tool.pytest.ini_options]\nnorecursedirs = ["unit"]\n'
    },
    "options for every run": {"pyproject.toml": '[tool.pytest]\naddopts = ["-k", "a"]\n'},
    "a pytest.ini": {"services/beta/pytest.ini": "[pytest]\n"},
    "a pytest section in setup.cfg": {"setup.cfg": "[tool:pytest]\naddopts = -k a\n"},
    "a vitest configuration": {"frontend/vitest.config.ts": "export default {};\n"},
    "a vitest include": {
        "frontend/vite.config.ts": _VITE.replace("test: { env", "test: { include: [], env")
    },
    "a vitest exclude": {
        "frontend/vite.config.ts": _VITE.replace('"jsdom",', '"jsdom", exclude: ["**/lib/**"],')
    },
    "vitest settings spread in": {
        "frontend/vite.config.ts": _VITE.replace("test: { env", "test: { ...shared, env")
    },
    "vitest settings by name": {
        "frontend/vite.config.ts": "export default defineConfig({ test: shared });\n"
    },
    "another vite root": {
        "frontend/vite.config.ts": _VITE.replace("  server:", '  root: "src/app",\n  server:')
    },
    "an include in the Makefile": {"Makefile": "include more.mk\n" + _MAKEFILE},
    "another shell for every recipe": {"Makefile": "SHELL := /bin/true\n" + _MAKEFILE},
    "make's flags for every recipe": {"Makefile": "export MAKEFLAGS := n\n" + _MAKEFILE},
    "pytest options for every recipe": {"Makefile": "export PYTEST_ADDOPTS = --co\n" + _MAKEFILE},
    "errors ignored everywhere": {"Makefile": ".IGNORE:\n" + _MAKEFILE},
    "a define": {"Makefile": "define SERVICES\nalpha\nendef\n" + _MAKEFILE},
    "a rule only a shell can name": {"Makefile": _MAKEFILE + "\n$(shell ls):\n\ttrue\n"},
    "a rule only a shell lets in": {
        "Makefile": _MAKEFILE + "\nifeq ($(shell id),)\nlab:\n\ttrue\nendif\n"
    },
    "a recipe with an open quote": {"Makefile": _MAKEFILE.replace("uv sync", "echo 'a")},
}


@pytest.mark.parametrize("case", sorted(CHANGED_COLLECTION))
def test_a_change_of_what_is_collected_is_reported(case: str):
    files = _changed(CHANGED_COLLECTION[case])
    assert files != _TREE
    assert collection_problems(files), case


MISNAMED = {
    "a module": {"services/alpha/tests/a_tests.py": _TEST},
    "a module named with no underscore": {"tests/unit/testing.py": "async " + _TEST},
    "a class": {"tests/unit/checks.py": "class TestA:\n    def test_a(self):\n        pass\n"},
    "a script": {"frontend/src/test/lib/b.tests.ts": 'describe("b", () => {});\n'},
}


@pytest.mark.parametrize("case", sorted(MISNAMED))
def test_tests_under_a_name_no_runner_collects_are_reported(case: str):
    added = MISNAMED[case]
    assert misnamed_test_files(_changed(added)) == list(added)


BROKEN_ENTRIES = {
    "the file is gone": ({"tests/measure/test_m.py": None}, {}, "is no tracked test file"),
    "the entry names a helper": (
        {"tests/measure/scoring.py": ""},
        {"tests/measure/scoring.py": _LEFT["tests/measure/test_m.py"]},
        "is no tracked test file",
    ),
    "a phase runs the file": (
        {},
        {"tests/unit/test_u.py": LeftOut("a", "docs/WHY.md", "by hand", "test-root")},
        "is run by a phase",
    ),
    "the target does not run it": (
        {},
        {"tests/measure/test_m.py": LeftOut("a", "docs/WHY.md", "by hand", "lab-stack")},
        "is not run by make lab-stack",
    ),
    "the target is gone": (
        {},
        {"tests/measure/test_m.py": LeftOut("a", "docs/WHY.md", "by hand", "measures")},
        "is not run by make measures",
    ),
    "there is no reason": (
        {},
        {"tests/measure/test_m.py": LeftOut(" ", "docs/WHY.md", "by hand", "measure")},
        "with no reason",
    ),
    "the decision is gone": ({"docs/WHY.md": "Nothing.\n"}, {}, "does not say"),
    "the decision is empty": (
        {},
        {"tests/measure/test_m.py": LeftOut("a", "docs/WHY.md", "", "measure")},
        "does not say",
    ),
}


@pytest.mark.parametrize("case", sorted(BROKEN_ENTRIES))
def test_a_left_out_entry_that_does_not_hold_is_reported(case: str):
    added, entries, expected = BROKEN_ENTRIES[case]
    problems = left_out_problems(_changed(added), {**_LEFT, **entries})
    assert problems and all(expected in problem for problem in problems), problems


_GAMMA = {"services/gamma/tests/test_g.py": _TEST}
_RELAY = {"infra/relay/tests/test_r.py": _TEST}
_RELAY_RULE = "\nsuite-relay:\n\tcd infra/relay && $(SUITE_BOUND)uv run pytest tests/ -v\n"

HONEST = {
    "a new file in every suite": (
        {
            "services/alpha/tests/test_new.py": _TEST,
            "services/alpha/tests/deep/er/test_new.py": _TEST,
            "tests/unit/test_new.py": _TEST,
            "tests/contract/more_test.py": _TEST,
            "tests/integration/test_new.py": _TEST,
            "frontend/src/pages/b.spec.tsx": "",
        },
    ),
    "a file with one test the marker drops": (
        {"tests/integration/test_m.py": _MODEL + _TEST + "\n\n" + _TEST.replace("_x", "_y")},
    ),
    "a new live suite, wired": (
        {"services/beta/tests/test_c_live_pg.py": _TEST},
        (
            "tests/test_b_live_pg.py -v)",
            'tests/test_b_live_pg.py -v) && \\\n\t(cd services/beta && DSN="$$dsn" '
            "uv run pytest tests/test_c_live_pg.py -v)",
        ),
    ),
    "a new lab suite in its list": (
        {"tests/lab/test_three_live.py": _TEST},
        ("tests/lab/test_one_live.py", "tests/lab/test_one_live.py tests/lab/test_three_live.py"),
    ),
    "a new service": (_GAMMA, ("SERVICES := alpha beta", "SERVICES := alpha beta gamma")),
    "a new service on a line of its own": (
        _GAMMA,
        ("SERVICES := alpha beta", "SERVICES := alpha \\\n  beta \\\n  gamma"),
    ),
    "a new service appended": (
        _GAMMA,
        ("SERVICES := alpha beta", "SERVICES := alpha beta\nSERVICES += gamma"),
    ),
    "a new suite beside the services": (
        _RELAY,
        (_PARALLEL, _PARALLEL + " suite-relay\n" + _RELAY_RULE),
    ),
    "a new suite as a phase of its own": (
        _RELAY,
        ("\t$(MAKE) lab\n", "\t$(MAKE) lab\n\t$(MAKE) suite-relay\n"),
        ("\nclean:", _RELAY_RULE + "\nclean:"),
    ),
    "a phase renamed": (
        {},
        (_CONTRACT_CALL, "$(MAKE) openapi && "),
        ("\ntest-contract:", "\nopenapi:"),
    ),
    "a phase moved into the prerequisites": (
        {},
        (_CONTRACT_CALL, ""),
        ("everything: clean", "everything: clean test-contract"),
    ),
    "a phase run in place": ({}, (_CONTRACT_CALL, _CONTRACT + " && ")),
    "two phases on one sub-make": ({}, (_CONTRACT_CALL, "$(MAKE) -k test-contract test-root && ")),
    "an honest exit ahead": (
        {},
        (_CONTRACT, 'if [ -z "$$A" ]; then echo no; exit 1; fi; ' + _CONTRACT),
    ),
    "an exit on a line of its own": ({}, (_CONTRACT, "[ -z a ] || exit 0\n\t" + _CONTRACT)),
    "an exit in a subshell that has ended": ({}, (_CONTRACT, "(exit 0) && " + _CONTRACT)),
    "a cleanup function ahead": (
        {},
        (_CONTRACT, "end() { rc=$$?; exit $$rc; }; trap end EXIT; " + _CONTRACT),
    ),
    "an ignore that holds no test file": (
        {},
        (_CONTRACT, _CONTRACT + " --ignore=tests/contract/data --ignore-glob='*/old_*'"),
    ),
    "one test of two deselected": (
        {"tests/contract/test_c.py": _TEST + "\n\n" + _TEST.replace("_x", "_y")},
        (_CONTRACT, _CONTRACT + " --deselect tests/contract/test_c.py::test_y"),
    ),
    "harmless pytest options": (
        {},
        (_CONTRACT, _CONTRACT + " -vv -rA --tb=short --maxfail 1 -W error --color=yes"),
    ),
    "python -m pytest": ({}, (_CONTRACT, _CONTRACT.replace("pytest", "python -m pytest"))),
    "a frozen environment": ({}, (_CONTRACT, _CONTRACT.replace("uv run", "uv run --frozen"))),
    "a make variable named after pytest": (
        {},
        ("MARKS :=\n", "PYTEST_FLAGS := -v\nMARKS :=\n"),
        (_CONTRACT, _CONTRACT + " $(PYTEST_FLAGS)"),
    ),
    "env and timeout in front": ({}, (_CONTRACT, "timeout 900 env -u A B=1 " + _CONTRACT)),
    "a folder with no slash, from another one": (
        {},
        (_CONTRACT, "cd tests && uv run pytest contract"),
    ),
    "a path from the checkout": (
        {},
        (_CONTRACT, "cd $(CURDIR)/tests && uv run pytest $(CURDIR)/tests/contract"),
    ),
    "a conditional the file decides": (
        {},
        (
            "SERVICES := alpha beta",
            "ifeq ($(A),)\nSERVICES := alpha beta\nelse\nSERVICES :=\nendif",
        ),
    ),
    "vitest under coverage": ({}, ("npm test", "npx vitest run --coverage")),
    "the npm script with a reporter": (
        {"frontend/package.json": '{"scripts": {"test": "vitest run --reporter=dot"}}'},
    ),
    "vitest settings that select nothing": (
        {
            "frontend/vite.config.ts": _VITE.replace(
                "test: { env", "test: { allowOnly: false, testTimeout: 9, env"
            )
        },
    ),
    "a conftest hook that only reads": (
        {"tests/conftest.py": _COMMIT + "seen.update(i.nodeid for i in items)\n"},
    ),
    "pytest settings that select nothing": (
        {"services/beta/pyproject.toml": '[tool.pytest.ini_options]\nmarkers = ["a: b"]\n'},
    ),
    "helpers beside the tests": (
        {
            "tests/unit/_helper.py": "def check():\n    pass\n",
            "tests/unit/fakes.py": "class TestServer:\n    def start(self):\n        pass\n",
            "frontend/src/test/render.tsx": "export const test = 1;\n",
            "drivers/contract.py": _TEST,
            "docs/test_notes.txt": "no prompt here\n",
        },
    ),
}


@pytest.mark.parametrize("case", sorted(HONEST))
def test_an_honest_change_passes(case: str):
    files = _changed(*HONEST[case])
    assert files != _TREE
    assert _everything_wrong(files, _LEFT) == [], case


def test_a_left_out_suite_goes_with_its_entry():
    gone = "tests/measure/test_m.py"
    files = _changed({gone: None})
    assert _everything_wrong(files, {p: e for p, e in _LEFT.items() if p != gone}) == []


def test_the_failure_names_the_file_and_the_command_that_does_not_count():
    files = _changed({}, (_CONTRACT, _CONTRACT + " -k health"))
    told = _told(files_without_a_phase(files, _LEFT), _phases(files))
    assert "- tests/contract: test_c.py" in told
    assert "everything > test-contract: `uv run pytest tests/contract/" in told
    assert "'-k'" in told and "LEFT_OUT" in told and "SERVICES" in told


# --- The reading against the real programs ----------------------------------------------


def test_pytest_collects_what_the_reading_says(tmp_path):
    """One scratch tree, several command lines: the files pytest collects from are those
    `pytest_takes` names."""
    tree = {
        "s/test_a.py": _TEST,
        "s/b_test.py": _TEST,
        "s/tests_c.py": _TEST,
        "s/deep/test_d.py": _TEST,
        "s/build/test_e.py": _TEST,
        "s/.hid/test_f.py": _TEST,
        "s/venv/test_g.py": _TEST,
        "s/test_doc.txt": ">>> 1\n1\n",
        "s/test_model.py": _MODEL + _TEST,
        "other/test_h.py": _TEST,
    }
    for path, text in tree.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    model: a\n")
    lines = [
        "s other",
        "s/build",
        "s/tests_c.py s/test_a.py",
        "s --ignore=s/deep --ignore s/test_a.py --ignore-glob=s/*_test.py",
        "s --ignore-glob=*/deep --deselect s/test_a.py",
        "s --deselect s/test_a.py::test_x --deselect=s/deep --deselect s/b_test.py::test_y",
        "s -m model -m 'not model'",
        "s -m model",
    ]
    recipe = "".join(f"\tuv run pytest {line}\n" for line in lines)
    runs = read_phases(f"all:\n{recipe}", "all").pytest
    assert len(runs) == len(lines)
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    started = [
        subprocess.Popen(
            [*command, *shlex.split(line)],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for line in lines
    ]
    printed = [process.communicate(timeout=120)[0] for process in started]
    for line, run, output in zip(lines, runs, printed, strict=True):
        collected = {row.split("::")[0] for row in output.splitlines() if "::" in row}
        assert collected, output
        assert {p for p, text in tree.items() if pytest_takes(run, p, text)} == collected, line


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_expands_what_the_reading_expands(tmp_path):
    """A scratch Makefile whose recipes only echo: each expression expands here to what
    GNU make expands it to, command-line variables included."""
    head = (
        "LIST := common auth cabling\nLATE = $(NEXT) $(1)\nNEXT := a\nNOW := $(NEXT)\nNEXT := b\n"
        "SET ?= one\nSET ?= two\nMORE := x\nMORE += $(NEXT)\n"
        "pkg = $(if $(filter common,$(1)),h,app)\n"
        "ifeq ($(NEXT),b)\nBRANCH := yes\nelse\nBRANCH := no\nendif\n"
        "ifneq ($(strip $(NONE)),)\nSKIP := yes\nelse ifdef NEXT\nSKIP := else\nendif\n"
        "GIVEN := file\noverride KEPT := file\n"
    )
    expressions = [
        "$(addprefix coverage-,$(LIST))",
        "$(addsuffix /x,$(LIST))",
        "$(filter-out auth,$(LIST))",
        "$(filter c%,$(LIST))",
        "$(LIST:c%=k%)",
        "$(LIST:ing=ed)",
        "$(@:cov-%=%)",
        "$(call pkg,common) $(call pkg,auth)",
        "$(LATE) $(NOW) $(SET) $(MORE) $(BRANCH) $(SKIP)",
        "$(GIVEN) $(KEPT) $(origin GIVEN) $(origin NONE) $(origin LIST)",
        "$(if $(filter command line,$(origin GIVEN)),given,not) $(if $(NONE),a,b)",
        "$(or $(NONE),$(NEXT),c) [$(and $(NEXT),$(NONE))] $(words $(LIST)) $(word 2,$(LIST))",
        "$(firstword $(LIST)) $(wordlist 2,3,$(LIST)) $(strip  a   b )",
        "$(foreach w,$(LIST),<$(w)>) $(subst a,A,$(LIST)) $(patsubst %h,%H,$(LIST))",
        "$(notdir services/auth) ${NEXT} $(NOTHING) $(subst ','\\'',it)",
    ]
    recipe = "".join(f'\t@echo "{expression}"\n' for expression in expressions)
    text = f"{head}\ncov-one:\n{recipe}"
    (tmp_path / "Makefile").write_text(text)
    printed = subprocess.run(
        ["make", "--no-print-directory", "-f", "Makefile", "cov-one", "GIVEN=line", "KEPT=line"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout.splitlines()
    makefile = read_makefile(text, (("GIVEN", "line"), ("KEPT", "line")))
    assert makefile.problems == []
    read = [makefile.expand(f"{expression}", {"@": "cov-one"}) for expression in expressions]
    assert read == printed
