"""Static pin: every backend suite target runs pytest through scripts/run_bounded.py.

No stack, no Docker: this runs `make -n` from the repository root (make prints the
recipes without running them, as none of the targets read holds a `$(MAKE)` or `+`
line; it still runs the Makefile's read-only `$(shell ...)` assignments, such as `git
describe`) and reads the Makefile's text.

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
  them whose text holds `pytest` anywhere must have one of two shapes, read with the
  recipe scanner's tokenizer (`_shell_tokens` of tests/unit/test_pg_live_gate_wiring.py)
  after the shell's own removal of each backslash-newline outside single quotes:
  - a suite: nothing but one optional `cd DIR &&` ahead of `exec python3 -I
    <repository>/scripts/run_bounded.py [--seconds N] [--grace G] --name NAME --
    COMMAND`, with no operator after it, where COMMAND holds a pytest word (one whose
    base name is `pytest`, or `-m pytest`) and does not start with a shell;
  - a loop: the same `exec` line, with no `--seconds`, whose COMMAND is exactly a
    shell (base name `sh`, `bash`, or `dash`), one option word that ends in `c`, and a
    script, in which every word holding `pytest` lies in a subshell `( ... )` whose
    own words are a suite of the first shape (the innermost subshell around it).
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
- What follows `--` is the command each target ran before the script stood in front
  of it, byte for byte: `make -n test-root`, `make -n coverage-parallel` (with
  `COV_XML=` and with `COV_XML=1`, as CI's backend job runs it), and every
  `test-<svc>` print exactly the expected lines in make's order. Every run names
  `COV_XML` and `COV_HTML` on make's command line.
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
- Read conservatively: the text `pytest` anywhere in a printed command (an `echo`, a
  comment inside a loop's script, a file name) makes it a command to check, and an
  `exec` of another program that would itself start the script, a relative script
  path, a missing `-I`, an assignment ahead of `exec`, and a loop script with a pytest
  word outside a subshell all fail.
- The loop's option word is checked only to end in `c` (`$(.SHELLFLAGS)` is `-c`
  unless a caller changes it); a shell is recognized only by those three base names.
- Only the environments named are tried: a definition conditioned on another
  environment variable that the Makefile never names as `$(NAME)` would be missed. A
  SUITE_SECONDS that arrives in an exported MAKEFLAGS has make's command line as its
  origin, as the gate's own sub-make passes it on, so it does bound the suites; the
  workflow scan covers CI's files, and a developer's shell is not read.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, replace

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

DEFINITIONS = {
    "suite_bound": (
        "suite_bound = $(if $(1),exec python3 -I $(CURDIR)/scripts/run_bounded.py "
        "$(if $(filter command line,$(origin SUITE_SECONDS)),$(if $(SUITE_SECONDS),"
        "--seconds $(SUITE_SECONDS) ))--name $(1) -- )"
    ),
    "SUITE_BOUND": "SUITE_BOUND = $(call suite_bound,$@)",
    "SUITE_LOOP": (
        "SUITE_LOOP = exec python3 -I $(CURDIR)/scripts/run_bounded.py --grace 60 "
        "--name $@ -- $(SHELL) $(.SHELLFLAGS)"
    ),
}
_PARENT_MAKE = {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "MAKEFILES", "MAKEOVERRIDES"}
# What a suite's process gets in each place: nothing of make's; CI's runner (the job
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


def _is_pytest(words) -> bool:
    return any(posixpath.basename(w) == "pytest" for w in words) or any(
        a == "-m" and b == "pytest" for a, b in zip(words, words[1:])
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
        if is_operator or "pytest" not in word:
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
    None) for a command whose text does not hold `pytest`."""
    if "pytest" not in text:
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


def make_dry_run(*args: str, extra: dict[str, str]) -> str:
    """What `make -n ARGS` prints from the repository root, with every variable the
    Makefile expands and every variable of a parent make removed from the environment
    and `extra` added."""
    scrubbed = make_variable_names(MAKEFILE_PATH.read_text()) | _PARENT_MAKE
    env = {k: v for k, v in os.environ.items() if k not in scrubbed}
    env.update(extra)
    done = subprocess.run(
        ["make", "--no-print-directory", "-C", str(REPO_ROOT), "-n", *args],
        env=env,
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


def _bounded(cwd: str, name: str, command: str) -> str:
    prefix = f"cd {cwd} && " if cwd else ""
    return f"{prefix}exec python3 -I {ROOT}/scripts/run_bounded.py --name {name} -- {command}"


def parallel_commands(cov_xml: bool) -> list[str]:
    """What `make -n coverage-parallel` prints, in make's order (a continued line
    keeps its backslash and newline and one tab): each suite's command from before the
    script stood in front of it, behind the script."""

    def report(name: str) -> str:
        return f"--cov-report=xml:{ROOT}/coverage-{name}.xml" if cov_xml else "--cov-report=html"

    commands = [_bounded("", "test-root", "uv run pytest tests/unit/ -v")]
    for directory, package, name in (
        ("infra/restarter", "restarter", "restarter"),
        ("infra/ai-mock", "ai_mock", "ai-mock"),
    ):
        commands.append(
            _bounded(
                directory,
                f"coverage-{name}",
                f"uv run pytest tests/ -v --cov={package} --cov-report=term \\\n\t{report(name)}",
            )
        )
    for service in _services():
        package = "herd_common" if service == "common" else "app"
        commands.append(
            _bounded(
                f"services/{service}",
                f"coverage-{service}",
                f"uv run pytest tests/ -v \\\n\t--cov={package} --cov-report=term \\\n\t"
                f"{report(service)}",
            )
        )
    return commands


@pytest.mark.parametrize("where", list(ENVIRONMENTS))
def test_every_suite_runs_its_own_command_behind_the_script(where):
    # The docs-only step's `make test-root`, CI's `coverage-parallel` (with and without
    # COV_XML=1), and every test-<svc>: behind the script, each command is exactly the
    # one the target ran before it. A Makefile edit that changes a suite's arguments,
    # or puts anything else in front of a suite, changes what make prints here.
    extra = ENVIRONMENTS[where]
    printed = make_dry_run("test-root", *WITHOUT_XML, extra=extra)
    assert printed == _bounded("", "test-root", "uv run pytest tests/unit/ -v") + "\n"
    printed = make_dry_run("coverage-parallel", *WITHOUT_XML, extra=extra)
    assert printed == "\n".join(parallel_commands(False)) + "\n"
    printed = make_dry_run("coverage-parallel", *WITH_XML, extra=extra)
    assert printed == "\n".join(parallel_commands(True)) + "\n"
    targets = [_test_target(s) for s in _services()]
    printed = make_dry_run(*targets, *WITHOUT_XML, extra=extra)
    assert printed == "".join(
        _bounded(f"services/{s}", t, "uv run pytest tests/ -v") + "\n"
        for s, t in zip(_services(), targets)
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


def test_continuations_are_dropped_outside_single_quotes_only():
    assert drop_continuations("a \\\n\tb 'c \\\nd' \"e \\\nf\"") == "a \tb 'c \\\nd' \"e f\""


def test_printed_commands_joins_continued_lines():
    output = "a \\\n\tb\nc\nd 'e \\\nf'\n"
    assert printed_commands(output) == ["a \\\n\tb", "c", "d 'e \\\nf'"]
