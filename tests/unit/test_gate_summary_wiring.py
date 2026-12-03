"""Static pin: `make everything-withsummary` wraps `everything`, and the summary's phase
table matches the phases `everything` prints (issue #1664).

No stack, no Docker, no gate run: this parses the Makefile, in the style of
tests/unit/test_pg_live_gate_wiring.py, whose `recipe_lines` and `recipe_commands` it
reuses, so a commented-out line, a `-` or `@` prefix, and a make variable read the
same way in both guards.

scripts/gate_summary.py names each phase by the `=== <title> ===` header the
`everything` recipe echoes when the phase starts (GATE_HEADERS). A header the table
lacks would fold that phase's results into the phase before it; an entry the recipe
no longer prints would show a phase as `not run` on every green run. So:

- the `=== ... ===` headers echoed by the `everything` recipe, in recipe order, equal
  the GATE_HEADERS titles in table order. A header counts when a simple command of the
  recipe is `echo` (after any `then`, `else`, `elif`, `do`, `{`, or `!` that opens it)
  and its arguments, joined by single spaces, read `=== <title> ===`. A table title is
  compared after the same reading the recipe gets (`$(NAME)` becomes `${NAME}`, `$$`
  becomes `$`), so a header that holds a make expression matches an entry spelled as
  in the Makefile;
- each `load_skip_prefix` in the table starts a header the `_gate-oidc-stack-tests`
  recipe echoes, read the same way;
- `everything-withsummary` has exactly one rule line, with no prerequisite and a `## `
  help comment; it is listed in `.PHONY`; no target-specific variable is set for it;
  and its recipe is one logical line holding one simple command, exactly `python3 -I
  scripts/gate_summary.py run -- $(SUBMAKE) everything`, whose failure fails the
  recipe (no `-` prefix, nothing after it). That pins, among others, no `uv` word, no
  `$(MAKE)` literal (so `make -n` starts nothing), no copy of a gate command, and no
  variable assigned on the call;
- the `everything` and `everything-noload` recipes do not mention gate_summary, so
  `make everything` alone stays as it was;
- scripts/gate_summary.py is in the Makefile's ROOT_PY and in both ruff steps of
  .github/workflows/ci.yml.

The detector tests below feed broken and honest variants of the real Makefile to the
same scans.

Limits. The shell is read by the pg-live guard's scanner, not a shell:

- not seen: a header printed by anything but `echo` (`printf`, a script, a sub-make's
  own recipe), a header inside a shell variable or a function body called later, a
  header behind a condition that is never true, and the order in which a
  multi-branch `if` prints its headers at run time (the branches are read in source
  order, so the skip header must stay right after the load header in the table);
- not checked: which results each phase prints (the table's `expects`), and that a
  header's run-time text matches its title once make expands it (the unit tests in
  tests/unit/test_gate_summary.py run the parser over recorded gate output for that);
- read conservatively: an `@` prefix on the wrapper's line is accepted (it only stops
  make echoing the command), any other change to the command's words is refused,
  including a harmless one such as `python3 -I ./scripts/gate_summary.py`.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.test_gate_summary import gs
from tests.unit.test_pg_live_gate_wiring import (
    MAKEFILE_PATH,
    REPO_ROOT,
    recipe_commands,
    recipe_lines,
)

CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
GATE = "everything"
WRAPPER = "everything-withsummary"
SCRIPT = "scripts/gate_summary.py"
# The one command the wrapper's recipe runs, as recipe_commands reads it.
WRAPPER_WORDS = ("python3", "-I", SCRIPT, "run", "--", "${SUBMAKE}", GATE)

_OPENING_WORDS = {"then", "else", "elif", "do", "{", "!"}
_HEADER = re.compile(r"=== (.+) ===")
_WRAPPER_RULE = re.compile(rf"^{re.escape(WRAPPER)}\s*:(?!=)(.*)$")
_TARGET_SPECIFIC = re.compile(
    rf"^{re.escape(WRAPPER)}\s*::?\s*(?:(?:export|override|private)\s+)*"
    r"[A-Za-z_.][A-Za-z0-9_.-]*\s*(?:::=|:::=|:=|\+=|\?=|!=|=)"
)


def recipe_headers(makefile_text: str, target: str) -> list[str]:
    """The titles of the `=== <title> ===` headers a target's recipe echoes, in order."""
    titles = []
    for command in recipe_commands(makefile_text, target):
        words = list(command.words)
        while words and words[0] in _OPENING_WORDS:
            words.pop(0)
        if words[:1] == ["echo"]:
            header = _HEADER.fullmatch(" ".join(words[1:]))
            if header:
                titles.append(header.group(1))
    return titles


def as_scanned(title: str) -> str:
    """A table title as the recipe scan reads it, through the very same scan."""
    return recipe_headers(f'_title:\n\t@echo "=== {title} ==="\n', "_title")[0]


def phase_table_problems(makefile_text: str, headers=gs.GATE_HEADERS) -> list[str]:
    recipe = recipe_headers(makefile_text, GATE)
    table = [as_scanned(h.title) for h in headers]
    problems = [
        f"the {GATE} recipe prints '{title}' and the phase table has no entry for it"
        for title in recipe
        if title not in table
    ]
    problems += [
        f"the phase table lists '{title}' and the {GATE} recipe does not print it"
        for title in table
        if title not in recipe
    ]
    if not problems and recipe != table:
        problems.append(f"the phase table's order differs from the {GATE} recipe's: {recipe}")
    oidc = recipe_headers(makefile_text, "_gate-oidc-stack-tests")
    for entry in headers:
        if entry.load_skip_prefix and not any(
            title.startswith(entry.load_skip_prefix) for title in oidc
        ):
            problems.append(
                f"no header of _gate-oidc-stack-tests starts with '{entry.load_skip_prefix}'"
            )
    return problems


def _phony_words(makefile_text: str) -> set[str]:
    words: set[str] = set()
    logical = makefile_text.replace("\\\n", " ").splitlines()
    for line in logical:
        if line.startswith(".PHONY:"):
            words.update(line[len(".PHONY:") :].split())
    return words


def wrapper_problems(makefile_text: str) -> list[str]:
    lines = makefile_text.splitlines()
    rules = [
        line for line in lines if _WRAPPER_RULE.match(line) and not _TARGET_SPECIFIC.match(line)
    ]
    if len(rules) != 1:
        return [f"{WRAPPER} has {len(rules)} rule lines, not one"]
    problems = []
    after_colon = _WRAPPER_RULE.match(rules[0]).group(1)
    prerequisites, _, help_text = after_colon.partition("##")
    if prerequisites.strip():
        problems.append(f"{WRAPPER} has a prerequisite ({prerequisites.strip()})")
    if not help_text.startswith(" ") or not help_text.strip():
        problems.append(f"{WRAPPER} has no `## ` help comment on its rule line")
    if WRAPPER not in _phony_words(makefile_text):
        problems.append(f"{WRAPPER} is not listed in .PHONY")
    specific = [line for line in lines if _TARGET_SPECIFIC.match(line)]
    if specific:
        problems.append(f"a target-specific variable is set for {WRAPPER}: {specific}")
    recipe = recipe_lines(makefile_text, WRAPPER)
    commands = recipe_commands(makefile_text, WRAPPER)
    words = [word for command in commands for word in command.words]
    if "uv" in words:
        problems.append(f"the {WRAPPER} recipe holds a `uv` word")
    if "${MAKE}" in words or "make" in words:
        problems.append(f"the {WRAPPER} recipe holds `$(MAKE)` or `make`, not `$(SUBMAKE)`")
    if (
        len(recipe) != 1
        or len(commands) != 1
        or commands[0].words != WRAPPER_WORDS
        or commands[0].env
        or not commands[0].failure_fails_the_recipe
    ):
        problems.append(
            f"the {WRAPPER} recipe is not the one command "
            f"`python3 -I {SCRIPT} run -- $(SUBMAKE) {GATE}` whose failure fails it: {recipe}"
        )
    for gate in (GATE, "everything-noload"):
        if any("gate_summary" in line for line in recipe_lines(makefile_text, gate)):
            problems.append(f"the {gate} recipe mentions gate_summary")
    return problems


def lint_scope_problems(makefile_text: str, ci_text: str) -> list[str]:
    problems = []
    root_py = next(line for line in makefile_text.splitlines() if line.startswith("ROOT_PY :="))
    if SCRIPT not in root_py.split():
        problems.append(f"{SCRIPT} is not in the Makefile's ROOT_PY")
    for step in ("uv run ruff check ", "uv run ruff format --check "):
        runs = [line for line in ci_text.splitlines() if line.strip().startswith(f"run: {step}")]
        if len(runs) != 1 or SCRIPT not in runs[0].split():
            problems.append(f"{SCRIPT} is not in ci.yml's `{step.strip()}` step")
    return problems


MAKEFILE = MAKEFILE_PATH.read_text()


# --- The real tree --------------------------------------------------------------


def test_the_phase_table_matches_the_headers_everything_prints():
    assert phase_table_problems(MAKEFILE) == []


def test_the_wrapper_is_one_command_over_the_same_gate():
    assert wrapper_problems(MAKEFILE) == []


def test_the_script_is_linted_locally_and_in_ci():
    assert lint_scope_problems(MAKEFILE, CI_PATH.read_text()) == []


# --- Detectors: the phase table -------------------------------------------------

LINT_FRONTEND = (
    '\t@echo "=== Linting frontend ==="\n\tcd frontend && npx eslint src --max-warnings 0\n'
)


def _with(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _gate_with(old: str, new: str, text: str = MAKEFILE) -> str:
    """The Makefile with one edit inside the `everything` rule and its recipe only."""
    start = text.index("\neverything: gate-clean")
    end = text.index("\neverything-noload:")
    return text[:start] + _with(text[start:end], old, new) + text[end:]


def _table_with(entry: gs.Header, after: str) -> tuple:
    headers = list(gs.GATE_HEADERS)
    index = next(i for i, h in enumerate(headers) if h.title == after)
    return tuple(headers[: index + 1] + [entry] + headers[index + 1 :])


def test_a_new_recipe_header_without_an_entry_fails():
    text = _gate_with(
        LINT_FRONTEND, LINT_FRONTEND + '\t@echo "=== Checking the moon ==="\n\ttrue\n'
    )
    assert phase_table_problems(text) == [
        "the everything recipe prints 'Checking the moon' and the phase table has no entry for it"
    ]


def test_a_new_phase_added_with_its_entry_passes():
    text = _gate_with(
        LINT_FRONTEND, LINT_FRONTEND + '\t@echo "=== Checking the moon ==="\n\ttrue\n'
    )
    headers = _table_with(gs.Header("Checking the moon"), after="Linting frontend")
    assert phase_table_problems(text, headers) == []


def test_a_new_header_holding_make_expressions_passes_with_its_entry_spelled_as_in_the_makefile():
    title = "Checking $(words $(SERVICES)) moons at $(GATEWAY_URL) for $$HOME"
    text = _gate_with(LINT_FRONTEND, LINT_FRONTEND + f'\t@echo "=== {title} ==="\n\ttrue\n')
    headers = _table_with(gs.Header(title), after="Linting frontend")
    assert phase_table_problems(text, headers) == []
    # The same entry still fails when the recipe spells it differently.
    other = _table_with(gs.Header("Checking $(words $(SERVICES)) moons"), after="Linting frontend")
    assert len(phase_table_problems(text, other)) == 2
    # And the script reads the expanded header as that phase.
    assert gs.title_pattern(title).fullmatch("Checking 13 moons at https://localhost for $HOME")


def test_a_stale_entry_whose_header_the_recipe_no_longer_prints_fails():
    text = _gate_with(LINT_FRONTEND, "\tcd frontend && npx eslint src --max-warnings 0\n")
    assert phase_table_problems(text) == [
        "the phase table lists 'Linting frontend' and the everything recipe does not print it"
    ]


@pytest.mark.parametrize(
    "commented",
    [
        '\t@# echo "=== Linting frontend ==="\n',
        '# @echo "=== Linting frontend ==="\n',
        '\ttrue # echo "=== Linting frontend ==="\n',
    ],
)
def test_a_header_only_in_a_comment_does_not_count(commented):
    text = _gate_with('\t@echo "=== Linting frontend ==="\n', commented)
    assert phase_table_problems(text) == [
        "the phase table lists 'Linting frontend' and the everything recipe does not print it"
    ]


def test_headers_in_the_wrong_order_fail():
    python, frontend = (
        '@echo "=== Installing Python dependencies ==="',
        '@echo "=== Installing frontend dependencies ==="',
    )
    gate = MAKEFILE[MAKEFILE.index("\neverything: gate-clean") :]
    swapped_gate = gate.replace(python, "@@").replace(frontend, python).replace("@@", frontend)
    text = MAKEFILE.replace(gate, swapped_gate)
    problems = phase_table_problems(text)
    assert len(problems) == 1 and problems[0].startswith("the phase table's order differs")


def test_a_dropped_skip_header_and_a_reworded_oidc_skip_header_fail():
    text = _with(
        MAKEFILE,
        '\t\t\techo "" && echo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \\\n',
        '\t\t\techo ""; \\\n',
    )
    assert phase_table_problems(text) == [
        "the phase table lists 'Skipping load tests (EVERYTHING_LOAD=0)' and the everything "
        "recipe does not print it"
    ]
    text = _with(
        MAKEFILE, "=== Skipping the OIDC sign-in load", "=== Not running the OIDC sign-in load"
    )
    assert phase_table_problems(text) == [
        "no header of _gate-oidc-stack-tests starts with 'Skipping the OIDC sign-in load'"
    ]


def test_a_reworded_comment_around_the_gate_recipe_passes():
    text = _with(
        MAKEFILE,
        "# Everything stops on first failure; failure teardown is trapped.",
        "# The first failure stops everything; the teardown is trapped.",
    )
    text = _gate_with(LINT_FRONTEND, "\t@# Lint the frontend sources.\n" + LINT_FRONTEND, text)
    assert phase_table_problems(text) == []


# --- Detectors: the wrapper -----------------------------------------------------

RULE = (
    "everything-withsummary:  ## everything, then a summary of each phase (tests, wall time), "
    "the load figures, and the total time\n"
)
RUN = "python3 -I scripts/gate_summary.py run -- "
COMMAND = f"\t{RUN}$(SUBMAKE) everything\n"


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (COMMAND, "\tuv lock --check\n" + COMMAND, "is not the one command"),
        (COMMAND, f"\tuv run {RUN}$(SUBMAKE) everything\n", "holds a `uv` word"),
        (COMMAND, f"\t{RUN}$(MAKE) everything\n", "holds `$(MAKE)`"),
        (COMMAND, f"\t{RUN}make everything\n", "holds `$(MAKE)`"),
        (COMMAND, f"\t-{RUN}$(SUBMAKE) everything\n", "is not the one command"),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything || true\n", "is not the one command"),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything EVERYTHING_LOAD=0\n", "is not the one command"),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything-noload\n", "is not the one command"),
        (COMMAND, f"\tFOO=1 {RUN}$(SUBMAKE) everything\n", "is not the one command"),
        (COMMAND, f"\t# {RUN}$(SUBMAKE) everything\n", "is not the one command"),
        (RULE, RULE.replace(":  ##", ": gate-clean  ##"), "has a prerequisite (gate-clean)"),
        (RULE, RULE.split("  ##")[0] + "\n", "has no `## ` help comment"),
        (
            RULE,
            "everything-withsummary: export PYTEST_ADDOPTS = -k nothing\n" + RULE,
            "a target-specific variable",
        ),
        (
            " everything-noload everything-withsummary \\\n",
            " everything-noload \\\n",
            "is not listed in .PHONY",
        ),
    ],
)
def test_a_wrapper_that_is_not_one_command_over_the_gate_fails(old, new, problem):
    problems = wrapper_problems(_with(MAKEFILE, old, new))
    assert any(problem in p for p in problems), problems


def test_a_gate_recipe_that_mentions_the_summary_script_fails():
    tail = next(
        line for line in MAKEFILE.splitlines(keepends=True) if "make gate-down   stop" in line
    )
    text = _with(MAKEFILE, tail, tail + "\tpython3 -I scripts/gate_summary.py summarize gate.txt\n")
    assert wrapper_problems(text) == ["the everything recipe mentions gate_summary"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (COMMAND, COMMAND.replace("\tpython3", "\t@python3")),
        (
            "# The release gate plus a summary (issue #1664).",
            "# The release gate, then its summary (issue #1664).",
        ),
    ],
)
def test_an_honest_change_to_the_wrapper_passes(old, new):
    assert wrapper_problems(_with(MAKEFILE, old, new)) == []


def test_a_script_missing_from_root_py_or_from_a_ci_ruff_step_fails():
    ci = CI_PATH.read_text()
    assert lint_scope_problems(MAKEFILE.replace(f" {SCRIPT}", "", 1), ci) == [
        f"{SCRIPT} is not in the Makefile's ROOT_PY"
    ]
    check, fmt = (line for line in ci.splitlines() if " ruff " in line and "run:" in line)
    assert lint_scope_problems(MAKEFILE, ci.replace(fmt, fmt.replace(f" {SCRIPT}", ""))) == [
        f"{SCRIPT} is not in ci.yml's `uv run ruff format --check` step"
    ]
    assert lint_scope_problems(MAKEFILE, ci.replace(check, check.replace(f" {SCRIPT}", ""))) == [
        f"{SCRIPT} is not in ci.yml's `uv run ruff check` step"
    ]


def test_a_header_echoed_right_after_then_or_else_still_counts():
    text = _gate_with(
        '\t\t\techo "" && echo "=== Load / stress tests ===" && \\\n',
        '\t\t\techo "=== Load / stress tests ===" && \\\n',
    )
    text = _gate_with(
        '\t\t\techo "" && echo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \\\n',
        '\t\t\techo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \\\n',
        text,
    )
    assert phase_table_problems(text) == []
