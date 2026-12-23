"""Static pin: every backend suite target runs pytest through scripts/run_bounded.py.

No stack, no Docker: this runs `make -n` from the repository root (make prints the
recipes without running them; it is given no target with a `$(MAKE)` or `+` line, nor
one that reaches such a target through its prerequisites, and still runs the
Makefile's read-only `$(shell ...)` assignments, such as `git describe`), `make -pq`
for a goal no rule makes (make reads the Makefile, prints its database, and runs no
recipe), and reads the Makefile's text.

Why (issue #1742): GNU make sends a SIGTERM it gets on to the shell of the recipe it
is running and to nothing below it. A recipe shell that runs `uv run pytest ...` as a
child dies of the signal and leaves the suite running, reparented to init, still
writing its `.coverage` file and using whatever its tests use. A recipe that `exec`s
scripts/run_bounded.py puts the script where that shell was; the script sends the
signal on to its suite's process group and ends what the suite left there. A loop
cannot `exec` (it has more suites to start), so the `test` and `coverage` loops run
as a shell of their own under the script, which sends the signal on to that shell and
to each suite's own script.

What it pins:

- The targets read: `test`, `coverage`, `coverage-parallel`, every `test-<svc>`
  (`test-integration-service` for integration) and `coverage-<svc>` of the Makefile's
  `SERVICES`, and the prerequisites make prints with them (test-root, test-restarter,
  test-ai-mock, coverage-restarter, coverage-ai-mock). Every command make prints for
  them whose text holds `pytest` or `py.test` anywhere must have one of two shapes,
  read with the recipe scanner's tokenizer (`_shell_tokens` of
  tests/unit/test_pg_live_gate_wiring.py) after the shell's own removal of each
  backslash-newline outside single quotes:
  - a suite: nothing but one optional `cd DIR &&` ahead of `exec python3 -I
    <repository>/scripts/run_bounded.py [--seconds N] [--grace G] --name NAME --
    COMMAND`, with no operator after it, where COMMAND holds a pytest word (one whose
    base name is `pytest` or `py.test`, or either after `-m`) and its first word is
    not a shell, `setsid`, or `nohup` (by base name; the last two would take the suite
    out of the process group the script signals);
  - a loop: the same `exec` line, with no `--seconds`, whose COMMAND is exactly a
    shell (base name `sh`, `bash`, or `dash`), one option word that ends in `c`, and a
    script, in which every word holding `pytest` or `py.test` lies in a subshell
    `( ... )` whose own words are a suite of the first shape (the innermost subshell
    around it).
  The suites found are exactly the targets above, by `--name`; the loops are `test`,
  whose suites are named `test-$svc` and run each `test-<svc>` target's own command in
  `services/$svc`, and `coverage`, whose suites are named `coverage-$svc`.
- No suite has a bound unless `SUITE_SECONDS` is on make's command line: with the
  environment controlled (every variable the Makefile expands, `$(NAME)` or `${NAME}`,
  and MAKEFLAGS, MFLAGS, GNUMAKEFLAGS, MAKELEVEL, MAKEFILES, and MAKEOVERRIDES removed,
  then none, CI's `CI=true GITHUB_ACTIONS=true COV_XML=1`, or a gate suite's
  `COV_HTML=0 SUITE_SECONDS=1800 GATE_SUITE_SECONDS=1800` added), every suite runs the
  script with no option and each loop with `--grace 60` only. With `SUITE_SECONDS=7`
  on make's command line, every suite (a loop's included) runs it with `--seconds 7`
  and each loop still with `--grace 60` only.
- What follows `--` is the suite's pytest command, byte for byte as this file spells it
  (test-root and every coverage suite, the `coverage` loop's included, with
  `--durations=25`, issue #1773; no other), for every suite this file names: `make -n` of test-root,
  test-restarter and test-ai-mock, every `test-<svc>`, coverage-restarter and
  coverage-ai-mock, every `coverage-<svc>`, `coverage-parallel`, `test`, and
  `coverage` (each coverage target with `COV_XML=` and with `COV_XML=1`, as CI's
  backend shards run them) prints exactly the expected lines in make's order, the loops'
  scripts whole. The script's path is printed single-quoted (`'<repository>/...'`,
  each `'` in it written `'\\''`), and inside a loop's single-quoted script quoted
  once more, so a checkout path with a space or a quote stays one word; that such a
  path runs is proven by tests/unit/test_gate_summary.py. Every run names `COV_XML`
  and `COV_HTML` on make's command line.
- `recursion-census` (issue #2036) is a third loop of the second shape, read on its
  own: its suites are named `recursion-census-$suite`, run in `$dir`, and carry a bound
  only with `SUITE_SECONDS` on make's command line; the loop goes once over the directory
  of every suite `make coverage-parallel` runs, the target the gate's
  `_gate-backend-coverage` runs, read from what make prints for it; and its
  one suite command loads the plugin (`-p recursion_census`, this repository's
  `scripts/` on PYTHONPATH) in file order (`-p no:randomly`). No target has it as a
  prerequisite, no other recipe line names it, and no workflow file does.
- Every target of the Makefile whose recipe names `pytest` or `py.test` is one this
  file checks (the suites and loops above) or is in NOT_BEHIND_THE_SCRIPT with its
  reason, and every entry there names such a target (a stale entry fails). The targets
  are those of make's database (`make -pq`, with built-in rules, special targets, and
  pattern rules left out). A target is read by its own lines of `make -n -B --trace
  TARGET` (those after make's trace line naming it, so a prerequisite's commands count
  for the prerequisite), except one that is in GATES, starts with `_gate-`, has a
  recipe line make may run even under `-n` (one starting with `+` behind any `@` and
  `-`, or naming `$(MAKE)` or `${MAKE}` itself or in the value of a variable it names,
  at any depth), or reaches such a target through its prerequisites: such a target is
  never given to `make -n`. Its recipe text, and that of a target whose `make -n` fails
  (stack-up and stack-down stop unless STACK is given), is read as written instead,
  followed by the values of the variables it names, at any depth.
- The Makefile holds exactly one line, outside comments, that names each of
  `suite_bound`, `SUITE_BOUND`, and `SUITE_LOOP` other than as a reference
  (`$(NAME)`, `${NAME}`, or `$(call NAME,...)`), and it equals the expected
  definition (so a second, `override`, `export`, target-specific, pattern-specific,
  `define`, `undefine`, or `$(eval ...)` definition fails); `suite_bound` reads
  SUITE_SECONDS only when its origin is make's command line. No file under `.github/`
  contains the text `SUITE_SECONDS`, so no CI step bounds a suite.

Limits:

- It reads what make prints, not what the shell then does; that a SIGTERM to make
  alone leaves no suite running is proven over stub suites by
  tests/unit/test_gate_summary.py, which runs the real Makefile.
- Read conservatively: the text `pytest` or `py.test` anywhere in a printed command
  (an `echo`, a comment inside a loop's script, a file name) makes it a command to
  check, and an `exec` of another program that would itself start the script, a
  relative script path, a missing `-I`, an assignment ahead of `exec`, and a loop
  script with a pytest word outside a subshell all fail. A pytest started some other
  way (`python -c "import pytest; ..."`) holds the text and fails as not a pytest
  command; one whose text holds neither name (a wrapper script of another name) is
  not seen.
- `setsid` and `nohup` are refused only as the first word after `--`; one further in
  (`-- env setsid ...`) is not seen.
- The loop's option word is checked only to end in `c` (`$(.SHELLFLAGS)` is `-c`
  unless a caller changes it); a shell is recognized only by those three base names.
- A target read as text is judged by its recipe and its variables' values as
  written: a function that builds the name (`$(subst X,py,Xtest)`) is not seen. A
  `$(shell ...)` written in a recipe line of a target given to `make -n` would run,
  as make expands the line to print it; no recipe of the Makefile holds one, directly
  or through a variable.
- Only the environments named are tried: a definition conditioned on another
  environment variable that the Makefile never names as `$(NAME)` would be missed. A
  SUITE_SECONDS that arrives in an exported MAKEFLAGS has make's command line as its
  origin, as the gate's own sub-make passes it on, so it does bound the suites; the
  workflow scan covers CI's files, and a developer's shell is not read.
"""

from __future__ import annotations

import functools
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from tests.unit.test_pg_live_gate_wiring import (
    MAKEFILE_PATH,
    REPO_ROOT,
    UnreadableRecipe,
    _shell_tokens,
)

ROOT = os.path.realpath(REPO_ROOT)
SHELLS = {"sh", "bash", "dash"}
LOOP_OPTIONS = ("--grace", "60")
LOOPS = {"test", "coverage", "recursion-census"}

SHELL_ESCAPED_SCRIPT = "'$(subst ','\\'',$(CURDIR))/scripts/run_bounded.py'"
DEFINITIONS = {
    "suite_bound": (
        f"suite_bound = $(if $(1),exec python3 -I {SHELL_ESCAPED_SCRIPT} "
        "$(if $(filter command line,$(origin SUITE_SECONDS)),$(if $(SUITE_SECONDS),"
        "--seconds $(SUITE_SECONDS) ))--name $(1) -- )"
    ),
    "SUITE_BOUND": "SUITE_BOUND = $(call suite_bound,$@)",
    "SUITE_LOOP": (
        f"SUITE_LOOP = exec python3 -I {SHELL_ESCAPED_SCRIPT} --grace 60 "
        "--name $@ -- $(SHELL) $(.SHELLFLAGS)"
    ),
}
# Commands run in place of a pytest command, which take it out of the process group
# the script signals and waits for.
DETACHING = {"setsid", "nohup"}
_PARENT_MAKE = {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "MAKEFILES", "MAKEOVERRIDES"}
# What a suite's process gets in each place: nothing of make's; CI's runner (a shard job
# sets no `env:`; COV_XML=1 comes from its make command line); and a suite of the
# gate's own phase (COV_HTML=0 and SUITE_SECONDS from the phase's sub-make, which make
# exports to its recipes). An exported SUITE_SECONDS above all must bound nothing.
ENVIRONMENTS = {
    "developer": {},
    "CI": {"CI": "true", "GITHUB_ACTIONS": "true", "COV_XML": "1"},
    "gate suite": {"COV_HTML": "0", "SUITE_SECONDS": "1800", "GATE_SUITE_SECONDS": "1800"},
}
WITHOUT_XML = ("COV_XML=", "COV_HTML=1")
WITH_XML = ("COV_XML=1", "COV_HTML=1")


# --- Reading a printed command ------------------------------------------------------


@dataclass(frozen=True)
class Suite:
    """A command that execs the script: the directory its `cd` changed into, the
    script's options before `--name`, the name, the command after `--`, and for a loop
    the suites its script starts."""

    cwd: str
    options: tuple[str, ...]
    name: str
    command: tuple[str, ...]
    suites: tuple[Suite, ...] = ()


def drop_continuations(text: str) -> str:
    """The text with each backslash-newline outside single quotes removed, as the
    shell removes it before it reads the words."""
    out: list[str] = []
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            quote = None if ch == "'" else quote
            out.append(ch)
            i += 1
        elif ch == "\\" and i + 1 < len(text):
            if text[i + 1] != "\n":
                out.append(text[i : i + 2])
            i += 2
        else:
            if ch == '"':
                quote = None if quote == '"' else '"'
            elif ch == "'" and quote is None:
                quote = "'"
            out.append(ch)
            i += 1
    return "".join(out)


PYTEST_NAMES = ("pytest", "py.test")


def names_pytest(text: str) -> bool:
    """Whether the text holds `pytest` or `py.test` anywhere."""
    return any(name in text for name in PYTEST_NAMES)


def _is_pytest(words) -> bool:
    return any(posixpath.basename(w) in PYTEST_NAMES for w in words) or any(
        a == "-m" and b in PYTEST_NAMES for a, b in zip(words, words[1:])
    )


def _read_exec(tokens, root: str, problems: list[str]) -> Suite | None:
    """The suite a token list starts, when it is `[cd DIR &&] exec python3 -I
    ROOT/scripts/run_bounded.py [OPTIONS] --name NAME -- COMMAND` and nothing else."""
    cwd = ""
    if (
        len(tokens) > 3
        and tokens[0] == ("cd", False)
        and not tokens[1][1]
        and tokens[2] == ("&&", True)
    ):
        cwd, tokens = tokens[1][0], tokens[3:]
    if any(is_operator for _, is_operator in tokens):
        problems.append(
            "something other than one `cd DIR &&` runs ahead of the script, or a command follows it"
        )
        return None
    words = [word for word, _ in tokens]
    head = ["exec", "python3", "-I", f"{root}/scripts/run_bounded.py"]
    if words[:4] != head:
        problems.append(f"it does not `exec python3 -I {root}/scripts/run_bounded.py`")
        return None
    at, options = 4, []
    while words[at : at + 1] in (["--seconds"], ["--grace"]) and at + 1 < len(words):
        options += words[at : at + 2]
        at += 2
    if words[at : at + 1] != ["--name"] or words[at + 2 : at + 3] != ["--"]:
        problems.append("the script's arguments are not `[OPTIONS] --name NAME -- COMMAND`")
        return None
    if not words[at + 3 :]:
        problems.append("the script is given no command")
        return None
    return Suite(cwd, tuple(options), words[at + 1], tuple(words[at + 3 :]))


def _read_suite(tokens, root: str, problems: list[str]) -> Suite | None:
    """A suite of the first shape, or None with the reason in `problems`."""
    suite = _read_exec(tokens, root, problems)
    if suite is None:
        return None
    if posixpath.basename(suite.command[0]) in SHELLS:
        problems.append(f"{suite.name}: a suite's own script starts a shell, not pytest")
        return None
    if posixpath.basename(suite.command[0]) in DETACHING:
        problems.append(f"{suite.name}: the script starts {suite.command[0]}, not the suite")
        return None
    if not _is_pytest(suite.command):
        problems.append(f"{suite.name}: the command the script runs is not pytest")
        return None
    return suite


def _enclosing_group(tokens, index: int) -> tuple[int, int] | None:
    """(the index of the `(` and of its `)`) of the innermost subshell around a token."""
    depth, start = 0, None
    for at in range(index - 1, -1, -1):
        if tokens[at] == (")", True):
            depth += 1
        elif tokens[at] == ("(", True):
            if depth == 0:
                start = at
                break
            depth -= 1
    if start is None:
        return None
    depth = 0
    for at in range(index + 1, len(tokens)):
        if tokens[at] == ("(", True):
            depth += 1
        elif tokens[at] == (")", True):
            if depth == 0:
                return start, at
            depth -= 1
    return None


def _loop_suites(script: str, root: str, problems: list[str]) -> list[Suite]:
    try:
        tokens = _shell_tokens(drop_continuations(script))
    except UnreadableRecipe as error:
        problems.append(f"the loop's script cannot be read ({error})")
        return []
    suites, seen = [], set()
    for index, (word, is_operator) in enumerate(tokens):
        if is_operator or not names_pytest(word):
            continue
        group = _enclosing_group(tokens, index)
        if group is None:
            problems.append(f"the loop's script names pytest outside a subshell: {word!r}")
            continue
        if group in seen:
            continue
        seen.add(group)
        suite = _read_suite(tokens[group[0] + 1 : group[1]], root, problems)
        if suite is not None:
            suites.append(suite)
    return suites


def check_command(text: str, root: str = ROOT) -> tuple[list[str], Suite | None]:
    """(why the printed command breaks the rule, the suite or loop it starts); ([],
    None) for a command whose text holds neither `pytest` nor `py.test`."""
    if not names_pytest(text):
        return [], None
    try:
        tokens = _shell_tokens(drop_continuations(text))
    except UnreadableRecipe as error:
        return [f"it cannot be read ({error})"], None
    problems: list[str] = []
    started = _read_exec(tokens, root, problems)
    if started is None:
        return problems, None
    if posixpath.basename(started.command[0]) not in SHELLS:
        return problems, _read_suite(tokens, root, problems)
    if len(started.command) != 3 or not re.fullmatch(r"-[A-Za-z]*c", started.command[1]):
        problems.append(f"{started.name}: the shell is not started as `SHELL -c SCRIPT`")
    if "--seconds" in started.options:
        problems.append(f"{started.name}: a loop carries --seconds; the bound is per suite")
    suites = _loop_suites(started.command[-1], root, problems)
    if not suites:
        problems.append(f"{started.name}: the loop starts no suite through the script")
    return problems, replace(started, suites=tuple(suites))


def printed_commands(output: str) -> list[str]:
    """The commands `make -n` printed, a continued line joined to the next."""
    commands, pending = [], []
    for line in output.splitlines():
        pending.append(line)
        if not line.endswith("\\"):
            commands.append("\n".join(pending))
            pending = []
    return commands + (["\n".join(pending)] if pending else [])


# --- Running make -------------------------------------------------------------------


def make_variable_names(makefile: str) -> set[str]:
    """Every name the Makefile expands as `$(NAME)` or `${NAME}` (a shell's `$${NAME}`
    in a recipe is not make's)."""
    return set(re.findall(r"(?<!\$)\$[({]([A-Za-z_][A-Za-z0-9_]*)[)}]", makefile))


def controlled_environment(extra: dict[str, str], makefile: Path = MAKEFILE_PATH) -> dict[str, str]:
    """This process's environment with every variable the Makefile expands and every
    variable of a parent make removed, and `extra` added."""
    scrubbed = make_variable_names(makefile.read_text()) | _PARENT_MAKE
    env = {k: v for k, v in os.environ.items() if k not in scrubbed}
    env.update(extra)
    return env


def make_dry_run(*args: str, extra: dict[str, str]) -> str:
    """What `make -n ARGS` prints from the repository root, with every variable the
    Makefile expands and every variable of a parent make removed from the environment
    and `extra` added."""
    done = subprocess.run(
        ["make", "--no-print-directory", "-C", str(REPO_ROOT), "-n", *args],
        env=controlled_environment(extra),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _services() -> list[str]:
    return re.search(r"^SERVICES := (.+)$", MAKEFILE_PATH.read_text(), re.M)[1].split()


def _test_target(service: str) -> str:
    return "test-integration-service" if service == "integration" else f"test-{service}"


def _targets() -> list[str]:
    services = _services()
    return [
        "test",
        "coverage",
        "coverage-parallel",
        *(_test_target(s) for s in services),
        *(f"coverage-{s}" for s in services),
    ]


def _expected_suites() -> set[str]:
    services = _services()
    return {
        "test-root",
        "test-restarter",
        "test-ai-mock",
        "coverage-restarter",
        "coverage-ai-mock",
        *(_test_target(s) for s in services),
        *(f"coverage-{s}" for s in services),
    }


def _read_targets(*args: str, extra: dict[str, str]) -> dict[str, Suite]:
    """Every suite and loop the targets print, by name; fails on any broken command."""
    found: dict[str, Suite] = {}
    broken = []
    for command in printed_commands(make_dry_run(*_targets(), *args, extra=extra)):
        problems, suite = check_command(command)
        if problems:
            broken.append(f"{command!r}: {'; '.join(problems)}")
        if suite is not None:
            assert suite.name not in found, f"{suite.name} is printed twice"
            found[suite.name] = suite
    assert not broken, "\n".join(broken)
    return found


# --- The real Makefile ----------------------------------------------------------------


@pytest.mark.parametrize("where", list(ENVIRONMENTS))
def test_every_suite_runs_through_the_script_with_no_bound(where):
    makefile = MAKEFILE_PATH.read_text()
    # The recipes' own variables are among those the environment loses.
    assert {"COV_XML", "COV_HTML", "SUITE_SECONDS", "CURDIR"} <= make_variable_names(makefile)
    found = _read_targets(*WITHOUT_XML, extra=ENVIRONMENTS[where])
    assert set(found) == _expected_suites() | {"test", "coverage"}
    for name, suite in found.items():
        if name in ("test", "coverage"):
            assert suite.options == LOOP_OPTIONS, suite
            assert [s.name for s in suite.suites] == [f"{name}-$svc"], suite
            assert [s.cwd for s in suite.suites] == ["services/$svc"], suite
            assert [s.options for s in suite.suites] == [()], suite
        else:
            assert suite.options == () and suite.suites == (), suite
    # The test loop runs each service's suite with the command its test-<svc> runs.
    commands = {found[_test_target(s)].command for s in _services()}
    assert commands == {found["test"].suites[0].command}, commands


def test_suite_seconds_on_make_s_command_line_bounds_each_suite_and_no_loop():
    found = _read_targets(*WITHOUT_XML, "SUITE_SECONDS=7", extra={})
    assert set(found) == _expected_suites() | {"test", "coverage"}
    for name, suite in found.items():
        if name in ("test", "coverage"):
            assert suite.options == LOOP_OPTIONS, suite
            assert [s.options for s in suite.suites] == [("--seconds", "7")], suite
        else:
            assert suite.options == ("--seconds", "7"), suite


def _gate_suite_directories() -> list[str]:
    """The directory of each suite of the gate's coverage phase, sorted: the one its
    `cd` names, or the test path of a suite run from the root."""
    rules, _ = make_database(MAKEFILE_PATH)
    assert "coverage-parallel" in " ".join(rules["_gate-backend-coverage"].recipe).split()
    directories = []
    for command in printed_commands(make_dry_run("coverage-parallel", *WITHOUT_XML, extra={})):
        problems, suite = check_command(command)
        assert problems == [] and suite is not None, command
        paths = [w.rstrip("/") for w in suite.command if w.endswith("/")]
        directories.append(suite.cwd or paths[0])
    return sorted(directories)


def test_the_recursion_census_loop_covers_every_suite_and_nothing_runs_it():
    for bound, options in (((), ()), (("SUITE_SECONDS=7",), ("--seconds", "7"))):
        [command] = printed_commands(make_dry_run("recursion-census", *bound, extra={}))
        problems, loop = check_command(command)
        assert problems == []
        assert loop.name == "recursion-census" and loop.options == LOOP_OPTIONS
        [suite] = loop.suites
        assert (suite.name, suite.cwd) == ("recursion-census-$suite", "$dir")
        assert suite.options == options
        assert suite.command == (
            "env",
            f"PYTHONPATH={ROOT}/scripts${{PYTHONPATH:+:$PYTHONPATH}}",
            *"uv run --frozen pytest -p recursion_census -p no:randomly -q $tests".split(),
        )
        covered = re.search(r"for suite in ([^;]+);", loop.command[-1])[1].split()
        assert sorted(covered) == _gate_suite_directories(), (
            "make recursion-census must run every suite of the gate's coverage phase"
        )
    rules, _ = make_database(MAKEFILE_PATH)
    named_by = {
        name
        for name, rule in rules.items()
        if name != "recursion-census"
        and "recursion-census" in " ".join([*rule.prerequisites, *rule.recipe])
    }
    assert named_by <= {".PHONY"}
    for workflow in (REPO_ROOT / ".github").rglob("*.y*ml"):
        assert "recursion-census" not in workflow.read_text(), workflow


def _escaped(text: str) -> str:
    """`text` as it stands inside a single-quoted shell word: each `'` as `'\\''`."""
    return text.replace("'", "'\\''")


# The script's path as the Makefile prints it: single-quoted, so a space or a quote in
# the checkout's path stays one word.
SCRIPT_WORD = f"'{_escaped(ROOT + '/scripts/run_bounded.py')}'"


def _bounded(cwd: str, name: str, command: str) -> str:
    prefix = f"cd {cwd} && " if cwd else ""
    return f"{prefix}exec python3 -I {SCRIPT_WORD} --name {name} -- {command}"


TEST_ROOT = _bounded("", "test-root", "uv run pytest tests/unit/ -v --durations=25")


def _report(name: str, cov_xml: bool) -> str:
    return f"--cov-report=xml:{ROOT}/coverage-{name}.xml" if cov_xml else "--cov-report=html"


def infra_coverage_commands(cov_xml: bool) -> list[str]:
    """What `make -n coverage-restarter coverage-ai-mock` prints."""
    return [
        _bounded(
            directory,
            f"coverage-{name}",
            f"uv run pytest tests/ -v --durations=25 --cov={package} --cov-report=term \\\n\t"
            f"{_report(name, cov_xml)}",
        )
        for directory, package, name in (
            ("infra/restarter", "restarter", "restarter"),
            ("infra/ai-mock", "ai_mock", "ai-mock"),
        )
    ]


def service_coverage_commands(cov_xml: bool) -> list[str]:
    """What `make -n` of every coverage-<svc>, in SERVICES order, prints."""
    return [
        _bounded(
            f"services/{service}",
            f"coverage-{service}",
            "uv run pytest tests/ -v --durations=25 \\\n\t"
            f"--cov={'herd_common' if service == 'common' else 'app'} --cov-report=term "
            f"\\\n\t{_report(service, cov_xml)}",
        )
        for service in _services()
    ]


def loop_command(name: str) -> str:
    """What make prints for the `test` or `coverage` loop: the shell under the script,
    and in its single-quoted script each suite's own `exec` of the script, whose quoted
    path has each `'` escaped once more."""
    inner = f"exec python3 -I {_escaped(SCRIPT_WORD)} --name {name}-$svc -- uv run pytest tests/ -v"
    if name == "test":
        body = f'\techo ">>> test $svc"; \\\n\t(cd services/$svc && {inner}) || exit $?; \\\n'
    else:
        body = (
            '\tpkg=app; [ "$svc" = "common" ] && pkg=herd_common; \\\n'
            '\techo ">>> coverage $svc ($pkg)"; \\\n'
            '\txml=; [ -n "$COV_XML" ] && '
            f'xml="--cov-report=xml:{_escaped(ROOT)}/coverage-$svc.xml"; \\\n'
            f"\t(cd services/$svc && {inner} --durations=25 --cov=$pkg --cov-report=term $xml) "
            "|| exit $?; \\\n"
        )
    return (
        f"exec python3 -I {SCRIPT_WORD} --grace 60 --name {name} -- /bin/sh -c "
        f"'for svc in {' '.join(_services())}; do \\\n{body}done'"
    )


def parallel_commands(cov_xml: bool) -> list[str]:
    """What `make -n coverage-parallel` prints, in make's order (a continued line
    keeps its backslash and newline and one tab): each suite's command behind the
    script."""

    return [
        TEST_ROOT,
        *infra_coverage_commands(cov_xml),
        *service_coverage_commands(cov_xml),
    ]


def _lines(commands: list[str]) -> str:
    return "".join(command + "\n" for command in commands)


@pytest.mark.parametrize("where", list(ENVIRONMENTS))
def test_every_suite_runs_its_own_command_behind_the_script(where):
    # Every suite target the guard names, alone, and both loops: behind the script,
    # each command is exactly the one spelled above (the docs-only step's `make
    # test-root`, and `coverage-parallel`, whose suites CI's shards run, with and without
    # COV_XML=1). A Makefile
    # edit that changes a suite's arguments (a `-k` that narrows it to nothing), or puts
    # anything else in front of a suite, changes what make prints here.
    extra = ENVIRONMENTS[where]
    infra_tests = [
        _bounded("", "test-restarter", "uv run pytest infra/restarter/tests/ -v"),
        _bounded("", "test-ai-mock", "uv run pytest infra/ai-mock/tests/ -v"),
    ]
    printed = make_dry_run("test-root", *WITHOUT_XML, extra=extra)
    assert printed == _lines([TEST_ROOT])
    printed = make_dry_run("test-restarter", "test-ai-mock", *WITHOUT_XML, extra=extra)
    assert printed == _lines(infra_tests)
    targets = [_test_target(s) for s in _services()]
    printed = make_dry_run(*targets, *WITHOUT_XML, extra=extra)
    assert printed == _lines(
        [
            _bounded(f"services/{s}", t, "uv run pytest tests/ -v")
            for s, t in zip(_services(), targets)
        ]
    )
    printed = make_dry_run("test", *WITHOUT_XML, extra=extra)
    assert printed == _lines([TEST_ROOT, *infra_tests, loop_command("test")])
    for cov_xml, xml_args in ((False, WITHOUT_XML), (True, WITH_XML)):
        printed = make_dry_run("coverage-parallel", *xml_args, extra=extra)
        assert printed == _lines(parallel_commands(cov_xml))
        printed = make_dry_run("coverage-restarter", "coverage-ai-mock", *xml_args, extra=extra)
        assert printed == _lines(infra_coverage_commands(cov_xml))
        coverage = [f"coverage-{s}" for s in _services()]
        printed = make_dry_run(*coverage, *xml_args, extra=extra)
        assert printed == _lines(service_coverage_commands(cov_xml))
        printed = make_dry_run("coverage", *xml_args, extra=extra)
        assert printed == _lines(
            [TEST_ROOT, *infra_coverage_commands(cov_xml), loop_command("coverage")]
        )


def definitions(makefile: str, name: str) -> list[str]:
    """Every line outside a comment that names `name` other than as a `$(name)`,
    `${name}`, or `$(call name,...)` reference: a plain, `override`, `export`,
    target-specific, or pattern-specific assignment, a `define` or `undefine`, or an
    `$(eval ...)`."""
    found = []
    for line in makefile.splitlines():
        if line.lstrip().startswith("#"):
            continue
        rest = re.sub(rf"\$[({{](?:call\s+)?{re.escape(name)}(?=[)}},])", "", line)
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", rest):
            found.append(line)
    return found


def test_each_name_has_one_definition_and_no_workflow_sets_suite_seconds():
    makefile = MAKEFILE_PATH.read_text()
    for name, line in DEFINITIONS.items():
        assert definitions(makefile, name) == [line], name
    named = [
        str(path.relative_to(REPO_ROOT))
        for path in sorted((REPO_ROOT / ".github").rglob("*"))
        if path.is_file() and "SUITE_SECONDS" in path.read_text(errors="replace")
    ]
    assert named == [], named


@pytest.mark.parametrize("name", list(DEFINITIONS))
@pytest.mark.parametrize(
    "line",
    [
        "{n} := exit 0;",
        "override {n} = exit 0;",
        "export {n}",
        "test-root: {n} = exit 0;",
        "coverage-%: {n} += exit 0;",
        "define {n}",
        "undefine {n}",
        "\t$(eval {n} = exit 0;)",
        "{n}=exit 0;",
    ],
)
def test_the_definition_scan_sees_every_way_to_set_a_name(name, line):
    line = line.format(n=name)
    text = f"# {name} = a comment\n\tcd x && $({name})uv\n\t$(call {name},x)uv\n{line}\n"
    assert definitions(text, name) == [line]


# --- Every target that runs pytest is checked or listed ------------------------------

# The gate targets this file never gives to `make -n` (under `-n` make still runs a
# recipe line that names `$(MAKE)`): their recipes, and those of every `_gate-*` target,
# are read as text instead.
GATES = {"master", "master-quick", "everything", "everything-noload"}

# Every target whose recipe runs pytest without the script, deliberately: the owner's
# decision for issue #1742 puts `test`, `coverage`, and the per-suite targets behind it,
# and these suites run against something outside the checkout.
NOT_BEHIND_THE_SCRIPT = {
    "_gate-ldap-stack-tests": "a gate phase: suites against the gate's stack in LDAP mode",
    "_gate-oidc-stack-tests": "a gate phase: suites against the gate's stack in OIDC mode",
    "_gate-pg-live-tests": "a gate phase: the *_live_pg.py suites against a live Postgres",
    "_test-e2e-run": "the browser end-to-end suite (make test-e2e), against a running stack",
    "_assert-test-deps": "runs no pytest: the stack suites' preflight looks pytest_asyncio up",
    "ai-eval": "the opt-in AI measurement, against a seeded stack and an AI provider",
    "clean": "runs no pytest: its find removes .pytest_cache directories",
    "nos-test-dialect": "the NOS lab's dialect suites, against the lab",
    "nos-test-feature": "the NOS lab's feature suites, against a running stack and the lab",
    "test-auth-ldap": "the live-LDAP suite, against a running LDAP server",
    "test-auth-oidc": "the live OIDC suite, against a running Dex",
    "test-contract": "the OpenAPI contract suite, against a running stack",
    "test-integration": "the cross-service suite, against a running stack",
    "test-integration-ai": "the real-model AI suite, against a stack with a real AI provider",
    "test-smoke": "the Playwright smoke pass, against a running stack",
}

_NO_GOAL = "__suite_bound_wiring_no_such_target__"
_REFERENCE = re.compile(r"(?<!\$)\$[({](?:call\s+)?([A-Za-z_][A-Za-z0-9_.-]*)")
_TRACE = re.compile(r"^.+:\d+: (?:update )?target '([^']+)'(?: does not exist| due to: .*)$")


@dataclass(frozen=True)
class Rule:
    """A target's prerequisites and its recipe lines as the Makefile writes them."""

    prerequisites: tuple[str, ...]
    recipe: tuple[str, ...]


def make_database(makefile: Path) -> tuple[dict[str, Rule], dict[str, str]]:
    """Every target of the Makefile with its rule, and every variable with its value as
    written (expanded for a `:=` one), from the database `make -pq` prints for a goal
    no rule makes: make reads the Makefile, prints the database, and stops at the goal,
    so no recipe runs. Built-in rules, special targets (a leading `.`), and pattern
    rules are left out."""
    done = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-C",
            str(REPO_ROOT),
            "-f",
            str(makefile),
            "-pq",
            _NO_GOAL,
        ],
        env=controlled_environment({}, makefile),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert f"No rule to make target '{_NO_GOAL}'" in done.stderr, done.stderr
    head, files = done.stdout.split("\n# Files\n", 1)
    variables = dict(
        re.findall(r"^([A-Za-z_][A-Za-z0-9_.-]*) (?:::|:|\?|\+|!)?= ?(.*)$", head, re.M)
    )
    variables.update(
        re.findall(r"^define ([A-Za-z_][A-Za-z0-9_.-]*)\n(.*?)\nendef$", head, re.M | re.S)
    )
    rules = {}
    for entry in files.split("\n\n"):
        lines = entry.strip("\n").splitlines()
        if not lines or lines[0].startswith("# Not a target"):
            continue
        head_line = re.match(r"^([^:#\s][^:]*?)::?(?!=)\s*(.*)$", lines[0])
        if head_line is None or head_line[1].startswith(".") or "%" in head_line[1]:
            continue
        prerequisites = tuple(head_line[2].split("|")[0].split())
        recipe = tuple(line[1:] for line in lines if line.startswith("\t"))
        rules[head_line[1]] = Rule(prerequisites, recipe)
    return rules, variables


def with_values(text: str, variables: dict[str, str]) -> str:
    """The text followed by the value of every variable it names (`$(NAME)`, `${NAME}`,
    or `$(call NAME,...)`), and of every variable those values name, each once."""
    parts, pending, seen = [text], [text], set()
    while pending:
        for name in _REFERENCE.findall(pending.pop()):
            if name in variables and name not in seen:
                seen.add(name)
                parts.append(variables[name])
                pending.append(variables[name])
    return "\n".join(parts)


def _runs_under_dry_run(line: str, variables: dict[str, str]) -> bool:
    """Whether make may run the recipe line even under `-n`: it starts with `+` behind
    any `@` and `-`, or it, or the value of a variable it names at any depth, names
    `$(MAKE)` or `${MAKE}`."""
    return bool(
        re.match(r"\s*[@-]*\+", line) or re.search(r"\$[({]MAKE[)}]", with_values(line, variables))
    )


def read_as_text(rules: dict[str, Rule], variables: dict[str, str]) -> set[str]:
    """The targets never given to `make -n`: GATES, every `_gate-*` target, every
    target with a recipe line make may run under `-n`, and every target that has one
    of those among its prerequisites, at any depth."""
    unsafe = {
        name
        for name, rule in rules.items()
        if name in GATES
        or name.startswith("_gate-")
        or any(_runs_under_dry_run(line, variables) for line in rule.recipe)
    }

    def reaches(name: str, seen: set[str]) -> bool:
        for prerequisite in rules.get(name, Rule((), ())).prerequisites:
            if prerequisite in unsafe:
                return True
            if prerequisite not in seen:
                seen.add(prerequisite)
                if reaches(prerequisite, seen):
                    return True
        return False

    return unsafe | {name for name in rules if reaches(name, set())}


def own_commands(makefile: Path, target: str) -> list[str] | None:
    """The lines `make -n -B --trace TARGET` prints for the target's own recipe (after
    make's trace line naming it, before the next such line), or None when make fails."""
    done = subprocess.run(
        ["make", "--no-print-directory", "-C", str(REPO_ROOT), "-f", str(makefile)]
        + ["-n", "-B", "--trace", target],
        env=controlled_environment({}, makefile),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if done.returncode != 0:
        return None
    current, own = None, []
    for line in done.stdout.splitlines():
        traced = _TRACE.match(line)
        if traced:
            current = traced[1]
        elif current == target:
            own.append(line)
    return own


def targets_that_run_pytest(makefile: Path, among: set[str] | None = None) -> dict[str, str]:
    """Each target of the Makefile (or of `among`) whose recipe names pytest, with how
    it was read: `make -n` (its own lines of `make -n -B --trace TARGET`), or `text`
    (a target of read_as_text, or one whose `make -n` fails: its recipe as written,
    with the values of the variables it names)."""
    rules, variables = make_database(makefile)
    unsafe = read_as_text(rules, variables)
    found = {}
    for name in sorted(rules if among is None else among & set(rules)):
        printed = None if name in unsafe else own_commands(makefile, name)
        if printed is None:
            if names_pytest(with_values("\n".join(rules[name].recipe), variables)):
                found[name] = "text"
        elif names_pytest("\n".join(printed)):
            found[name] = "make -n"
    return found


@functools.cache
def _real_targets_that_run_pytest() -> dict[str, str]:
    return targets_that_run_pytest(MAKEFILE_PATH)


def unchecked(runs: dict[str, str], listed: dict[str, str]) -> tuple[list[str], list[str]]:
    """(the targets that run pytest and are neither checked nor listed, the listed
    targets that run no pytest)."""
    checked = _expected_suites() | LOOPS
    return sorted(set(runs) - checked - set(listed)), sorted(set(listed) - set(runs))


def test_every_target_that_runs_pytest_is_checked_or_listed_with_its_reason():
    runs = _real_targets_that_run_pytest()
    checked = _expected_suites() | LOOPS
    # The scan sees every target this file checks, by make -n.
    assert {name: runs.get(name) for name in checked} == dict.fromkeys(checked, "make -n")
    assert not checked & set(NOT_BEHIND_THE_SCRIPT)
    assert all(NOT_BEHIND_THE_SCRIPT.values())
    assert unchecked(runs, NOT_BEHIND_THE_SCRIPT) == ([], [])
    # The gate's own phases are read as text, never given to make -n.
    assert {name for name, how in runs.items() if how == "text"} == {
        "_gate-ldap-stack-tests",
        "_gate-oidc-stack-tests",
        "_gate-pg-live-tests",
    }


def test_a_listed_target_that_runs_no_pytest_is_stale():
    runs = _real_targets_that_run_pytest()
    assert unchecked(runs, {**NOT_BEHIND_THE_SCRIPT, "lint": "a stale entry"}) == ([], ["lint"])
    runs = {k: v for k, v in runs.items() if k != "test-smoke"}
    assert unchecked(runs, NOT_BEHIND_THE_SCRIPT) == ([], ["test-smoke"])


# (the text appended to the real Makefile, the new target, how the scan reads it)
NEW_TARGETS = {
    "a new bare suite": (
        "test-newsuite:\n\tcd services/acl && uv run pytest tests/ -v\n",
        "test-newsuite",
        "make -n",
    ),
    "a new bare py.test": ("t-new:\n\tuv run py.test tests/unit/ -v\n", "t-new", "make -n"),
    "a suite in a variable": (
        "NEW_RUN = uv run pytest\nt-new:\n\t$(NEW_RUN) tests/ -v\n",
        "t-new",
        "make -n",
    ),
    "a suite behind a prerequisite": (
        "t-new: test-root\n\tuv run pytest tests/ -v\n",
        "t-new",
        "make -n",
    ),
    "a recursive target": ("t-new:\n\t$(MAKE) lint\n\tuv run pytest tests/ -v\n", "t-new", "text"),
    "a recursive target's variable": (
        "NEW_RUN = uv run pytest\nt-new:\n\t$(MAKE) lint && $(NEW_RUN) tests/\n",
        "t-new",
        "text",
    ),
    "a new gate phase": ("_gate-new:\n\tuv run pytest tests/ -v\n", "_gate-new", "text"),
    "on a gate's prerequisite": (
        "t-new: master-quick\n\tuv run pytest tests/ -v\n",
        "t-new",
        "text",
    ),
}


@pytest.mark.parametrize("case", sorted(NEW_TARGETS))
def test_a_new_target_that_runs_pytest_unlisted_fails(case, tmp_path):
    text, name, how = NEW_TARGETS[case]
    makefile = tmp_path / "Makefile"
    makefile.write_text(MAKEFILE_PATH.read_text() + "\n" + text)
    assert name in make_database(makefile)[0]
    runs = targets_that_run_pytest(makefile, among={name})
    assert runs == {name: how}
    assert unchecked(runs, NOT_BEHIND_THE_SCRIPT)[0] == [name]
    assert unchecked(runs, {**NOT_BEHIND_THE_SCRIPT, name: "listed"})[0] == []


@pytest.mark.parametrize(
    "text",
    [
        "t-new:\n\techo nothing\n",
        "t-new:\n\t$(MAKE) lint\n",
        "t-new:\n\tfind . -name '*.py'\n",
        # Only the target's own lines count: test-root's run under its own name.
        "t-new: test-root\n\techo after\n",
        "t-new: test-root\n",
    ],
)
def test_a_new_target_that_runs_no_pytest_needs_no_entry(text, tmp_path):
    makefile = tmp_path / "Makefile"
    makefile.write_text(MAKEFILE_PATH.read_text() + "\n" + text)
    assert "t-new" in make_database(makefile)[0]
    assert targets_that_run_pytest(makefile, among={"t-new"}) == {}


def test_read_as_text_takes_gates_recursive_recipes_and_what_reaches_them():
    rules = {
        "master": Rule((), ("echo",)),
        "_gate-x": Rule((), ("echo",)),
        "plus": Rule((), ("@+echo",)),
        "dash-plus": Rule((), ("-@+echo",)),
        "recursive": Rule((), ("cd x && ${MAKE} y",)),
        "on-master": Rule(("plain",), ()),
        "deep": Rule(("on-gate",), ()),
        "on-gate": Rule(("_gate-x",), ()),
        "plain": Rule((), ("echo $(MAKEFLAGS) +x $(PLAIN)",)),
        "via-variable": Rule((), ("$(SUB) y",)),
    }
    rules["on-master"] = Rule(("plain", "master"), ())
    variables = {"SUB": "$(DEEPER)", "DEEPER": "cd x && $(MAKE)", "PLAIN": "make"}
    assert read_as_text(rules, variables) == set(rules) - {"plain"}


def test_with_values_follows_variables_and_calls_but_not_the_shell_s():
    variables = {"A": "$(B) x", "B": "${C}", "C": "pytest", "D": "py.test", "E": "no"}
    assert names_pytest(with_values("$(A)", variables))
    assert names_pytest(with_values("$(call D,1)", variables))
    assert not names_pytest(with_values("$(E) $$(C) $$C", variables))


# --- The rule itself, on synthetic commands -----------------------------------------

R = "/repo"
SCRIPT = f"exec python3 -I {R}/scripts/run_bounded.py"
LOOP_BODY = (
    'for svc in a b; do \\\n\techo ">>> test $svc"; \\\n'
    f"\t(cd services/$svc && {SCRIPT} --name test-$svc -- uv run pytest tests/ -v) "
    "|| exit $?; \\\ndone"
)

HONEST = {
    "a suite at the root": f"{SCRIPT} --name test-root -- uv run pytest tests/unit/ -v",
    "a suite in its directory": f"cd services/a && {SCRIPT} --name test-a -- uv run pytest "
    "tests/ -v",
    "a bounded suite": f"cd services/a && {SCRIPT} --seconds 9 --name coverage-a -- uv run "
    "pytest tests/ -v \\\n\t--cov=app",
    "python -m pytest": f"cd infra/x && {SCRIPT} --name x -- uv run python -m pytest tests/",
    "the loop": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '{LOOP_BODY}'",
    "the loop under bash": f"{SCRIPT} --grace 60 --name test -- /bin/bash -ec '{LOOP_BODY}'",
    "a loop of bounded suites": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c "
    f"'{LOOP_BODY.replace('--name test-$svc', '--seconds 5 --name test-$svc')}'",
    "no pytest at all": 'echo ">>> nothing to run"',
    "py.test": f"cd infra/x && {SCRIPT} --name x -- uv run py.test tests/",
    "python -m py.test": f"{SCRIPT} --name x -- uv run python -m py.test tests/",
}


@pytest.mark.parametrize("case", sorted(HONEST))
def test_the_rule_accepts_an_honest_command(case):
    problems, _ = check_command(HONEST[case], R)
    assert problems == [], (case, problems)


BROKEN = {
    "a bare suite": "uv run pytest tests/unit/ -v",
    "a bare suite in its directory": "cd services/a && uv run pytest tests/ -v",
    "the script not exec'd": f"cd services/a && python3 -I {R}/scripts/run_bounded.py "
    "--name a -- uv run pytest tests/",
    "the script without -I": f"exec python3 {R}/scripts/run_bounded.py --name a -- uv run "
    "pytest tests/",
    "a relative script path": "cd services/a && exec python3 -I scripts/run_bounded.py "
    "--name a -- uv run pytest tests/",
    "another script": f"exec python3 -I {R}/scripts/other.py --name a -- uv run pytest tests/",
    "exec of a wrapper": f"exec env X=1 python3 -I {R}/scripts/run_bounded.py --name a -- "
    "uv run pytest tests/",
    "an assignment ahead": f"X=1 {SCRIPT} --name a -- uv run pytest tests/",
    "two cd": f"cd a && cd b && {SCRIPT} --name a -- uv run pytest tests/",
    "pytest ahead of the script": f"uv run pytest tests/ && {SCRIPT} --name a -- true",
    "pytest after the script": f"{SCRIPT} --name a -- true; uv run pytest tests/",
    "the script runs something else": f"{SCRIPT} --name a -- true pytest-free",
    "no name": f"{SCRIPT} -- uv run pytest tests/",
    "no separator": f"{SCRIPT} --name a uv run pytest tests/",
    "an unknown option": f"{SCRIPT} --bound 9 --name a -- uv run pytest tests/",
    "the loop without the script": LOOP_BODY,
    "the loop's suite not exec'd": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    + LOOP_BODY.replace(f"&& {SCRIPT}", f"&& python3 -I {R}/scripts/run_bounded.py")
    + "'",
    "the loop's suite bare": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    "for s in a; do (cd services/$s && uv run pytest tests/) || exit $?; done'",
    "the loop's pytest outside a subshell": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    "for s in a; do uv run pytest tests/ || exit $?; done'",
    "a bare pytest beside a bounded suite": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    + LOOP_BODY.replace("done", "uv run pytest tests/ || exit $?; done")
    + "'",
    "the loop bounded as a whole": f"{SCRIPT} --seconds 60 --name test -- /bin/sh -c '{LOOP_BODY}'",
    "the loop's script not after -c": f"{SCRIPT} --grace 60 --name test -- /bin/sh -x "
    f"'{LOOP_BODY}'",
    "a suite that starts a shell": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    f'for s in a; do (cd x && {SCRIPT} --name t -- sh -c "uv run pytest"); done\'',
    "an echo of a bare run": 'echo "uv run pytest tests/"',
    "an unreadable command": "uv run pytest 'tests/",
    "a bare py.test": "uv run py.test tests/unit/ -v",
    "the loop's bare py.test": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    "for s in a; do (cd services/$s && uv run py.test tests/) || exit $?; done'",
    "setsid after the separator": f"{SCRIPT} --name a -- setsid uv run pytest tests/",
    "nohup after the separator": f"cd a && {SCRIPT} --name a -- nohup uv run pytest tests/",
    "a full path to setsid": f"{SCRIPT} --name a -- /usr/bin/setsid uv run py.test tests/",
    "the loop under setsid": f"{SCRIPT} --grace 60 --name test -- setsid /bin/sh -c '{LOOP_BODY}'",
    "the loop's suite under nohup": f"{SCRIPT} --grace 60 --name test -- /bin/sh -c '"
    + LOOP_BODY.replace("-- uv run pytest", "-- nohup uv run pytest")
    + "'",
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_the_rule_refuses_a_broken_command(case):
    problems, _ = check_command(BROKEN[case], R)
    assert problems != [], case


def test_the_rule_reads_names_directories_options_and_the_loop_s_suites():
    _, suite = check_command(HONEST["a bounded suite"], R)
    assert suite == Suite(
        "services/a",
        ("--seconds", "9"),
        "coverage-a",
        ("uv", "run", "pytest", "tests/", "-v", "--cov=app"),
    )
    _, loop = check_command(HONEST["the loop"], R)
    assert (loop.name, loop.options, loop.command[:2]) == (
        "test",
        ("--grace", "60"),
        ("/bin/sh", "-c"),
    )
    assert loop.suites == (
        Suite("services/$svc", (), "test-$svc", ("uv", "run", "pytest", "tests/", "-v")),
    )


def test_the_rule_reads_a_quoted_script_path_holding_a_space_and_a_quote():
    # The Makefile single-quotes the script's path; a checkout path with a space and a
    # quote reads as the one word the shell gives python3.
    root = "/a b'c"
    word = "'/a b'\\''c/scripts/run_bounded.py'"
    problems, suite = check_command(f"exec python3 -I {word} --name x -- uv run pytest t/", root)
    assert (problems, suite.name) == ([], "x")
    loop = (
        f"exec python3 -I {word} --grace 60 --name test -- /bin/sh -c 'for s in a; do "
        f"(cd s && exec python3 -I {_escaped(word)} --name t -- uv run pytest t/) || exit $?; "
        "done'"
    )
    problems, suite = check_command(loop, root)
    assert (problems, [s.name for s in suite.suites]) == ([], ["t"])


def test_continuations_are_dropped_outside_single_quotes_only():
    assert drop_continuations("a \\\n\tb 'c \\\nd' \"e \\\nf\"") == "a \tb 'c \\\nd' \"e f\""


def test_printed_commands_joins_continued_lines():
    output = "a \\\n\tb\nc\nd 'e \\\nf'\n"
    assert printed_commands(output) == ["a \\\n\tb", "c", "d 'e \\\nf'"]
