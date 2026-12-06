"""Static pin: every e2e test runs in at least one e2e pass of each gate (issue #1307).

No stack, no browser: this parses `tests/e2e/` with `ast`, the root `pyproject.toml`
with `tomllib`, `.github/workflows/nightly.yml` with `yaml`, and the Makefile with
the recipe scanner of tests/unit/test_pg_live_gate_wiring.py (`recipe_commands`),
and judges each selection with pytest's own mark-expression evaluator.

Why: the nightly and `make everything` run e2e twice, once on the unseeded stack and
once after `make seed`. Since issue #1307 the unseeded pass selects only the tests
marked `@pytest.mark.empty_stack` (`make test-e2e E2E_MARK_EXPR=empty_stack`), and
every other test runs once, in the seeded pass. A test that no pass selects would be
written, reviewed, merged, and never run; a seeded pass narrowed by mistake would
drop every unmarked test the same quiet way.

What it pins:

- `empty_stack` is registered under `[tool.pytest.ini_options] markers` in the root
  `pyproject.toml`, and at least one e2e test carries it (`pytest -m empty_stack`
  that selects nothing exits 5 and fails the pass).
- A test is a `test*` function at module level or in a module-level `Test*` class of
  a `tests/e2e/test_*.py` file. Its markers are the names of its own decorators, its
  class's decorators, and a module-level `pytestmark` (one value, a list, or a tuple)
  that are `pytest.mark.<name>` or `mark.<name>`, called or not.
- The Makefile: `E2E_MARK_EXPR` is assigned empty with `:=` at make level (so the
  environment cannot set it); `_test-e2e-run` holds exactly one pytest command over
  `tests/e2e/`, and its only selecting argument is `-m "$(E2E_MARK_EXPR)"`: any other
  `-m`, a `-k`, a `--deselect`, an `--ignore`, a node id or file, or an option off a
  short allowlist (`-v`, `-q`, `--tb`, `-p no:<plugin>`) is refused. `test-e2e` runs
  `_test-e2e-run` as its prerequisite with no recipe of its own; `test-e2e-seeded`
  runs it through `$(MAKE) _test-e2e-run E2E_MARK_EXPR=` (empty, so the seeded pass is
  the whole suite whatever the caller passed).
- A pass's selection is the `E2E_MARK_EXPR=<value>` its caller puts on the make
  command line (none means empty, every test): the sub-makes of `master` and
  `everything` that name `test-e2e` or `test-e2e-seeded`, and the nightly steps whose
  `run` is `make test-e2e...` or `make test-e2e-seeded...`.
- In each of `master`, `everything`, and nightly.yml, every e2e test is selected by
  at least one pass. In `everything` and nightly.yml the pass before the seed
  (`_everything-seed`, `make seed`) selects with exactly `empty_stack`, and the pass
  after it is `test-e2e-seeded`; `master` has no seed and its one pass selects every
  test.
- The scan fails rather than guesses: a file that mentions `empty_stack` anywhere but
  in a marker it reads (a `pytest.param(..., marks=...)`, an alias, a string) is
  reported as unreadable.

Limits:

- A marker added at collection time (a conftest hook, `request.applymarker`) or on
  one parametrized case through `pytest.param` is not seen; the second is refused as
  unreadable. A class-level `pytestmark` attribute is not read.
- The Makefile reading is the scanner's (its Limits in test_pg_live_gate_wiring.py
  apply: a later second definition of a target, `.IGNORE`, a global `SHELL`, an
  `include`, `MAKEFLAGS` set in the Makefile are not seen). `PYTEST_ADDOPTS`, a
  conftest that deselects, and `-c` pointing at another configuration are not read.
- The nightly reading takes a step's `run` text as one command line split like a
  shell (`shlex`); a multi-line `run` is read line by line, and only lines that
  start with `make` count as passes.
- Whether a test SHOULD carry `empty_stack` is a judgment this guard does not make;
  docs/specs/TESTING.md states the rule.
"""

from __future__ import annotations

import ast
import re
import shlex
import tomllib
from dataclasses import dataclass

import pytest
import yaml
from _pytest.mark.expression import Expression

from .test_pg_live_gate_wiring import (
    _ASSIGNMENT,
    MAKEFILE_PATH,
    REPO_ROOT,
    _pytest_invocation,
    recipe_commands,
    recipe_lines,
)

MARKER = "empty_stack"
VARIABLE = "E2E_MARK_EXPR"
E2E_DIR = REPO_ROOT / "tests" / "e2e"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
NIGHTLY_PATH = REPO_ROOT / ".github" / "workflows" / "nightly.yml"
RUN_TARGET = "_test-e2e-run"
UNSEEDED_TARGET = "test-e2e"
SEEDED_TARGET = "test-e2e-seeded"
E2E_PATHS = {"tests/e2e", "tests/e2e/"}
_MAKE_WORDS = {"${MAKE}", "${SUBMAKE}", "make"}
_ALLOWED_RUN_FLAGS = {"-v", "-q", "-vv"}
_SEED_STEPS = {"gate": "_everything-seed", "nightly": "seed"}


class UnreadableMarker(ValueError):
    """A file mentions the marker in a form the scan does not read."""


# --- The tests and their markers ------------------------------------------------------


def _mark_name(node: ast.expr) -> str | None:
    """`pytest.mark.<name>` or `mark.<name>`, called or not; else None."""
    if isinstance(node, ast.Call):
        node = node.func
    if not isinstance(node, ast.Attribute):
        return None
    owner = node.value
    if isinstance(owner, ast.Attribute) and owner.attr == "mark":
        return node.attr
    if isinstance(owner, ast.Name) and owner.id == "mark":
        return node.attr
    return None


def _module_marks(tree: ast.Module) -> set[str]:
    marks: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets = [statement.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            continue
        value = statement.value
        values = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        marks.update(name for name in map(_mark_name, values) if name)
    return marks


def _read_marker_nodes(tree: ast.Module) -> set[int]:
    """Ids of the nodes this scan reads as markers (decorators and pytestmark values)."""
    read: set[int] = set()

    def note(node: ast.expr) -> None:
        # Only the marker's own name chain counts as read, never its arguments:
        # a marker inside parametrize's pytest.param(..., marks=...) is not read.
        if _mark_name(node) is not None:
            chain = node.func if isinstance(node, ast.Call) else node
            read.update(id(n) for n in ast.walk(chain))

    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in statement.decorator_list:
                note(decorator)
            if isinstance(statement, ast.ClassDef):
                for member in statement.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for decorator in member.decorator_list:
                            note(decorator)
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
                value = statement.value
                for v in value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]:
                    note(v)
    return read


def scan_e2e_sources(sources: dict[str, str]) -> dict[str, set[str]]:
    """`<file>::<test>` to its marker names, for a mapping of file name to source.

    Raises UnreadableMarker when a file mentions MARKER outside a marker it reads.
    """
    tests: dict[str, set[str]] = {}
    for name, source in sorted(sources.items()):
        tree = ast.parse(source, filename=name)
        read = _read_marker_nodes(tree)
        for node in ast.walk(tree):
            mentions = (
                (isinstance(node, ast.Attribute) and node.attr == MARKER)
                or (isinstance(node, ast.Name) and node.id == MARKER)
                or (isinstance(node, ast.Constant) and node.value == MARKER)
            )
            if mentions and id(node) not in read:
                raise UnreadableMarker(
                    f"{name}:{node.lineno} mentions {MARKER} outside a decorator or a "
                    "module-level pytestmark; mark the test function itself"
                )
        module = _module_marks(tree)
        for statement in tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if statement.name.startswith("test"):
                    own = {m for m in map(_mark_name, statement.decorator_list) if m}
                    tests[f"{name}::{statement.name}"] = module | own
            elif isinstance(statement, ast.ClassDef) and statement.name.startswith("Test"):
                outer = {m for m in map(_mark_name, statement.decorator_list) if m}
                for member in statement.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if member.name.startswith("test"):
                            own = {m for m in map(_mark_name, member.decorator_list) if m}
                            key = f"{name}::{statement.name}::{member.name}"
                            tests[key] = module | outer | own
    return tests


def e2e_sources() -> dict[str, str]:
    return {f"tests/e2e/{p.name}": p.read_text() for p in sorted(E2E_DIR.glob("test_*.py"))}


def selected(expression: str, marks: set[str]) -> bool:
    """Whether `pytest -m <expression>` selects a test with these markers; an empty
    expression selects every test, as pytest does."""
    if not expression.strip():
        return True
    return Expression.compile(expression).evaluate(lambda name, **_: name in marks)


def registered_markers(pyproject_text: str) -> set[str]:
    data = tomllib.loads(pyproject_text)
    entries = data["tool"]["pytest"]["ini_options"].get("markers", [])
    return {entry.split(":", 1)[0].split("(", 1)[0].strip() for entry in entries}


# --- The Makefile ---------------------------------------------------------------------


@dataclass(frozen=True)
class Pass:
    """One e2e pass of a gate: the target it runs and the expression it selects with."""

    target: str
    expression: str


def _assigned(words: tuple[str, ...], name: str) -> str | None:
    for word in words:
        match = _ASSIGNMENT.match(word)
        if match and match.group(1) == name:
            return match.group(2)
    return None


def run_problems(makefile_text: str) -> list[str]:
    """Why the e2e targets do not select the way the module docstring says; [] when
    they do."""
    problems = []
    if not re.search(rf"^{VARIABLE}\s*:=\s*$", makefile_text, re.MULTILINE):
        problems.append(f"the Makefile does not assign {VARIABLE} empty with := at make level")
    runs = []
    for command in recipe_commands(makefile_text, RUN_TARGET):
        invocation = _pytest_invocation(command)
        if invocation is not None:
            runs.append((command, invocation[1]))
    if len(runs) != 1:
        return problems + [f"{RUN_TARGET} holds {len(runs)} pytest commands, expected 1"]
    command, arguments = runs[0]
    paths = [a for a in arguments if not a.startswith("-")]
    expressions: list[str] = []
    refused: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "-m" and index + 1 < len(arguments):
            expressions.append(arguments[index + 1])
            index += 2
            continue
        if argument.startswith("-m"):
            expressions.append(argument[2:])
        elif argument == "-p" and index + 1 < len(arguments):
            if not arguments[index + 1].startswith("no:"):
                refused.append(f"-p {arguments[index + 1]}")
            index += 2
            continue
        elif argument.startswith("--tb"):
            pass
        elif argument.startswith("-") and argument not in _ALLOWED_RUN_FLAGS:
            refused.append(argument)
        elif not argument.startswith("-") and argument not in E2E_PATHS:
            refused.append(argument)
        index += 1
    if not set(paths) & E2E_PATHS:
        problems.append(f"{RUN_TARGET}'s pytest does not run tests/e2e/")
    if expressions != [f"${{{VARIABLE}}}"]:
        problems.append(
            f"{RUN_TARGET}'s pytest mark expressions are {expressions}, expected exactly "
            f'[-m "$({VARIABLE})"]'
        )
    if refused:
        problems.append(f"{RUN_TARGET}'s pytest carries arguments that may narrow it: {refused}")
    if not command.failure_fails_the_recipe or command.after_an_exit:
        problems.append(f"{RUN_TARGET}'s pytest failure does not fail the recipe")
    if recipe_lines(makefile_text, UNSEEDED_TARGET):
        problems.append(f"{UNSEEDED_TARGET} has a recipe of its own; it must only run {RUN_TARGET}")
    if not re.search(rf"^{UNSEEDED_TARGET}\s*:\s*{RUN_TARGET}\b", makefile_text, re.MULTILINE):
        problems.append(f"{UNSEEDED_TARGET} does not have {RUN_TARGET} as its prerequisite")
    seeded_calls = [
        c
        for c in recipe_commands(makefile_text, SEEDED_TARGET)
        if c.words[:1] and c.words[0] in _MAKE_WORDS and RUN_TARGET in c.words[1:]
    ]
    if len(seeded_calls) != 1 or _assigned(seeded_calls[0].words, VARIABLE) != "":
        problems.append(
            f"{SEEDED_TARGET} does not run {RUN_TARGET} exactly once with {VARIABLE}= (empty)"
        )
    return problems


def pass_expression(makefile_text: str, target: str, caller_value: str | None) -> str:
    """The mark expression `target` runs `_test-e2e-run` with, given the value its
    caller put on the make command line (None for none): `test-e2e` runs it as a
    prerequisite under the caller's value; `test-e2e-seeded` under the value its own
    sub-make assigns, else the caller's. Unset means empty: every test."""
    if target == SEEDED_TARGET:
        for command in recipe_commands(makefile_text, SEEDED_TARGET):
            words = command.words
            if words[:1] and words[0] in _MAKE_WORDS and RUN_TARGET in words[1:]:
                own = _assigned(words, VARIABLE)
                if own is not None:
                    return own
    return caller_value or ""


def gate_passes(makefile_text: str, gate: str) -> tuple[list[Pass], bool, int | None]:
    """(the gate's e2e passes in order, whether it seeds, the index in that list of
    the first pass after the seed or None)."""
    passes: list[Pass] = []
    seed_after: int | None = None
    seeds = False
    for command in recipe_commands(makefile_text, gate):
        words = command.words
        if not words or words[0] not in _MAKE_WORDS:
            continue
        if _SEED_STEPS["gate"] in words[1:]:
            seeds = True
            seed_after = len(passes)
        for target in (UNSEEDED_TARGET, SEEDED_TARGET):
            if target in words[1:]:
                caller = _assigned(words, VARIABLE)
                passes.append(Pass(target, pass_expression(makefile_text, target, caller)))
    return passes, seeds, seed_after


def nightly_passes(workflow_text: str, makefile_text: str) -> tuple[list[Pass], bool, int | None]:
    data = yaml.safe_load(workflow_text)
    passes: list[Pass] = []
    seed_after: int | None = None
    seeds = False
    for job in data["jobs"].values():
        for step in job["steps"]:
            for line in str(step.get("run", "")).splitlines():
                if line.split()[:1] != ["make"]:
                    continue
                words = tuple(shlex.split(line, comments=True))
                if _SEED_STEPS["nightly"] in words[1:]:
                    seeds = True
                    seed_after = len(passes)
                for target in (UNSEEDED_TARGET, SEEDED_TARGET):
                    if target in words[1:]:
                        caller = _assigned(words, VARIABLE)
                        expression = pass_expression(makefile_text, target, caller)
                        passes.append(Pass(target, expression))
    return passes, seeds, seed_after


def coverage_problems(
    name: str,
    passes: list[Pass],
    seeds: bool,
    seed_after: int | None,
    tests: dict[str, set[str]],
) -> list[str]:
    problems = []
    if not passes:
        return [f"{name} runs no e2e pass"]
    nowhere = sorted(
        t for t, marks in tests.items() if not any(selected(p.expression, marks) for p in passes)
    )
    if nowhere:
        problems.append(f"{name} selects these e2e tests in no pass: {nowhere}")
    if seeds:
        before = passes[:seed_after] if seed_after is not None else passes
        after = passes[seed_after:] if seed_after is not None else []
        if [p.expression for p in before] != [MARKER]:
            problems.append(
                f"{name}'s pass before the seed selects with {[p.expression for p in before]}, "
                f"expected exactly [{MARKER!r}]"
            )
        if [p.target for p in after] != [SEEDED_TARGET]:
            problems.append(f"{name}'s pass after the seed is not exactly {SEEDED_TARGET}")
    elif any(p.expression for p in passes):
        problems.append(f"{name} has no seed phase, so its e2e pass must select every test")
    return problems


def all_problems(makefile_text: str, workflow_text: str, tests: dict[str, set[str]]) -> list[str]:
    problems = run_problems(makefile_text)
    for gate in ("master", "everything"):
        problems += coverage_problems(gate, *gate_passes(makefile_text, gate), tests)
    problems += coverage_problems(
        "nightly.yml", *nightly_passes(workflow_text, makefile_text), tests
    )
    return problems


# --- The real tree --------------------------------------------------------------------


def test_the_marker_is_registered():
    assert MARKER in registered_markers(PYPROJECT_PATH.read_text()), (
        f"register `{MARKER}` under [tool.pytest.ini_options] markers in pyproject.toml; "
        'filterwarnings = ["error"] makes an unregistered marker a collection error'
    )


def test_the_unseeded_pass_selects_at_least_one_test():
    tests = scan_e2e_sources(e2e_sources())
    assert any(MARKER in marks for marks in tests.values()), (
        f"no e2e test carries @pytest.mark.{MARKER}, so the unseeded pass selects nothing "
        "and pytest exits 5"
    )


def test_every_e2e_test_runs_in_a_pass_of_every_gate():
    tests = scan_e2e_sources(e2e_sources())
    problems = all_problems(MAKEFILE_PATH.read_text(), NIGHTLY_PATH.read_text(), tests)
    assert not problems, problems


# --- Detector tests: the scans on synthetic input ---------------------------------------

_MAKEFILE = """\
E2E_MARK_EXPR :=

_test-e2e-run:
\t-docker compose --profile e2e rm -fsv selenium
\tuv run pytest tests/e2e/ -v --tb=short -p no:randomly -m "$(E2E_MARK_EXPR)"

test-e2e: _test-e2e-run  ## e2e

test-e2e-seeded:  ## seeded
\tHERD_E2E_REQUIRE_NO_SKIP=1 $(MAKE) _test-e2e-run E2E_MARK_EXPR={seeded}

master: gate-clean
\t@sig=0; \\
\t\t$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT){master} && \\
\t\t[ "$$sig" = 0 ]

everything: gate-clean
\t@ok=0; \\
\t\t$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT){unseeded} && \\
\t\t$(MAKE) _everything-seed && \\
\t\t$(MAKE) test-e2e-seeded COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \\
\t\tok=1
"""

_NIGHTLY = """\
jobs:
  full-stack:
    steps:
      - name: E2E
        run: make test-e2e{unseeded}
      - name: Seed
        run: make seed
      - name: Seeded E2E
        run: make test-e2e-seeded
"""

_TESTS = {
    "tests/e2e/test_a.py": """
import pytest

@pytest.mark.empty_stack
def test_empty_state():
    pass

def test_own_data():
    pass
""",
}


def _makefile(seeded: str = "", master: str = "", unseeded: str = " E2E_MARK_EXPR=empty_stack"):
    return _MAKEFILE.format(seeded=seeded, master=master, unseeded=unseeded)


def _nightly(unseeded: str = " E2E_MARK_EXPR=empty_stack") -> str:
    return _NIGHTLY.format(unseeded=unseeded)


def _problems(makefile: str | None = None, nightly: str | None = None, sources=None):
    tests = scan_e2e_sources(sources or _TESTS)
    return all_problems(makefile or _makefile(), nightly or _nightly(), tests)


def test_the_sound_wiring_reads_clean():
    assert _problems() == []


def test_an_honest_new_unmarked_test_is_in_the_seeded_pass():
    sources = {**_TESTS, "tests/e2e/test_new.py": "def test_new_feature():\n    pass\n"}
    assert _problems(sources=sources) == []


def test_an_honest_new_empty_stack_test_is_in_both_passes():
    sources = {
        **_TESTS,
        "tests/e2e/test_new.py": (
            "import pytest\n\n\nclass TestEmpty:\n"
            "    @pytest.mark.empty_stack\n    def test_list_is_empty(self):\n        pass\n"
        ),
    }
    assert _problems(sources=sources) == []


def test_a_seeded_pass_narrowed_to_the_marker_leaves_unmarked_tests_in_no_pass():
    problems = _problems(makefile=_makefile(seeded="empty_stack"))
    assert any("tests/e2e/test_a.py::test_own_data" in p for p in problems), problems
    assert any(f"{SEEDED_TARGET} does not run" in p for p in problems), problems


def test_a_master_pass_narrowed_to_the_marker_fails():
    problems = _problems(makefile=_makefile(master=" E2E_MARK_EXPR=empty_stack"))
    assert any(p.startswith("master selects these e2e tests in no pass") for p in problems)
    assert any("master has no seed phase" in p for p in problems)


@pytest.mark.parametrize("spelling", ["", " E2E_MARK_EXPR=", " E2E_MARK_EXPR=smoke"])
def test_an_unseeded_pass_that_is_not_exactly_the_marker_fails(spelling: str):
    gate = _problems(makefile=_makefile(unseeded=spelling))
    nightly = _problems(nightly=_nightly(unseeded=spelling))
    assert any(p.startswith("everything's pass before the seed") for p in gate), gate
    assert any(p.startswith("nightly.yml's pass before the seed") for p in nightly), nightly


def test_a_nightly_without_the_seeded_pass_leaves_unmarked_tests_out():
    nightly = _nightly().replace("run: make test-e2e-seeded", "run: echo skipped")
    problems = _problems(nightly=nightly)
    assert any("nightly.yml selects these e2e tests in no pass" in p for p in problems)


@pytest.mark.parametrize(
    "line",
    [
        'uv run pytest tests/e2e/ -v -p no:randomly -m "$(E2E_MARK_EXPR)" -k login',
        'uv run pytest tests/e2e/ -v -p no:randomly -m "$(E2E_MARK_EXPR)" -m smoke',
        'uv run pytest tests/e2e/ -v -p no:randomly -m "$(E2E_MARK_EXPR)" --deselect x',
        'uv run pytest tests/e2e/ -v -p no:randomly -m "$(E2E_MARK_EXPR)" --ignore=tests/e2e/a',
        'uv run pytest tests/e2e/test_a.py -v -p no:randomly -m "$(E2E_MARK_EXPR)"',
        "uv run pytest tests/e2e/ -v -p no:randomly -m empty_stack",
        "uv run pytest tests/e2e/ -v -p no:randomly",
        'uv run pytest tests/e2e/ -v -p no:randomly -m "$(E2E_MARK_EXPR)" || true',
    ],
    ids=["-k", "second -m", "--deselect", "--ignore", "a file", "fixed -m", "no -m", "|| true"],
)
def test_a_run_recipe_that_could_narrow_or_hide_the_run_fails(line: str):
    makefile = _makefile().replace(
        '\tuv run pytest tests/e2e/ -v --tb=short -p no:randomly -m "$(E2E_MARK_EXPR)"',
        f"\t{line}",
    )
    assert run_problems(makefile), line


def test_an_environment_settable_variable_fails():
    makefile = _makefile().replace("E2E_MARK_EXPR :=\n", "E2E_MARK_EXPR ?=\n")
    assert any(":= at make level" in p for p in run_problems(makefile))


@pytest.mark.parametrize(
    ("source", "marks"),
    [
        ("@pytest.mark.empty_stack\ndef test_x():\n    pass\n", {"empty_stack"}),
        ("@pytest.mark.empty_stack()\ndef test_x():\n    pass\n", {"empty_stack"}),
        ("from pytest import mark\n@mark.empty_stack\ndef test_x():\n    pass\n", {"empty_stack"}),
        ("pytestmark = pytest.mark.empty_stack\ndef test_x():\n    pass\n", {"empty_stack"}),
        (
            "pytestmark = [pytest.mark.smoke, pytest.mark.empty_stack]\ndef test_x():\n    pass\n",
            {"smoke", "empty_stack"},
        ),
        (
            "@pytest.mark.empty_stack\nclass TestX:\n    def test_x(self):\n        pass\n",
            {"empty_stack"},
        ),
        ("def test_x():\n    pass\n", set()),
    ],
)
def test_the_scan_reads_every_marker_spelling(source: str, marks: set[str]):
    found = scan_e2e_sources({"t.py": "import pytest\n" + source})
    assert list(found.values()) == [marks]


@pytest.mark.parametrize(
    "source",
    [
        "import pytest\n@pytest.mark.parametrize('a', "
        "[pytest.param(1, marks=pytest.mark.empty_stack)])\ndef test_x(a):\n    pass\n",
        "import pytest\nEMPTY = pytest.mark.empty_stack\n@EMPTY\ndef test_x():\n    pass\n",
        "def test_x(request):\n    request.applymarker('empty_stack')\n",
    ],
    ids=["pytest.param", "an alias", "applymarker"],
)
def test_the_scan_refuses_a_marker_it_cannot_read(source: str):
    with pytest.raises(UnreadableMarker):
        scan_e2e_sources({"t.py": source})


@pytest.mark.parametrize(
    ("expression", "marks", "expected"),
    [
        ("", set(), True),
        ("", {"empty_stack"}, True),
        ("empty_stack", set(), False),
        ("empty_stack", {"empty_stack"}, True),
        ("not empty_stack", {"empty_stack"}, False),
        ("smoke or empty_stack", {"empty_stack"}, True),
    ],
)
def test_selection_follows_pytest(expression: str, marks: set[str], expected: bool):
    assert selected(expression, marks) is expected
