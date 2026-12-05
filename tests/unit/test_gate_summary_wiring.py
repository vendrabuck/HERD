"""Static pin: `make everything-withsummary` wraps `everything`, and the summary's phase
table matches the phases `everything` prints (issue #1664).

No stack, no Docker, no gate run: this parses the Makefile, in the style of
tests/unit/test_pg_live_gate_wiring.py, whose `recipe_lines`, `recipe_commands`, and
target-specific variable reading it reuses, so a commented-out line, a `-` or `@`
prefix, and a make variable read the same way in both guards.

scripts/gate_summary.py names each phase by the `=== <title> ===` header the
`everything` recipe echoes when the phase starts (GATE_HEADERS). A header the table
lacks would fold that phase's results into the phase before it; an entry the recipe
no longer prints would show a phase as `not run` on every green run. So:

- the `=== ... ===` headers echoed by the `everything` recipe, in recipe order, equal
  the GATE_HEADERS titles in table order. A header counts when a simple command of the
  recipe is `echo` (after any `then`, `else`, `elif`, `do`, `{`, or `!` that opens it)
  and its arguments, joined by single spaces, read `=== <title> ===`. A table title is
  compared after the same reading the recipe gets (`$(NAME)` becomes `${NAME}`), so a
  header that holds a make expression matches an entry spelled as in the Makefile;
- a header whose printed text the shell decides at run time (a `$$` or a backtick in
  the Makefile, so a shell variable or command substitution) fails, and so does a
  table title holding a `$` that is not a `$(...)` or `${...}` make expression or
  holding a backtick: the summary could not know such a header's text statically;
- each `load_skip_prefix` in the table starts a header the `_gate-oidc-stack-tests`
  recipe echoes, read the same way;
- `everything-withsummary` has exactly one rule line, with no prerequisite and a help
  comment that `make help` lists (the help target's own pattern: `## ` with a space,
  then text). Every make-level logical line (continuations joined, comments cut off)
  is read as a rule when it has targets, then `:` or `::` that does not start an
  assignment operator (`:=`, `::=`, `:::=`); the
  wrapper may be among the targets, read after expanding make-level variables, of
  that one line only, and that line must read `everything-withsummary:` and nothing
  more, because make merges the prerequisites of every rule line naming a target
  (`help everything-withsummary: gate-clean` adds `gate-clean`). A pattern rule
  (`%-withsummary: gate-clean`) is not read as naming it: make never applies one to
  a target with a recipe of its own. It is listed in `.PHONY`; no target-specific
  variable is set for it, by name or by a `%` pattern that matches it (so no `SHELL`
  or `.SHELLFLAGS` of its own); `.IGNORE` neither names it nor stands bare (which
  ignores every error); and its recipe is one logical line that reads, byte for
  byte, `python3 -I scripts/gate_summary.py run -- $(SUBMAKE) everything`, or the
  same behind one `@` (which only stops make echoing it). That pins, among others,
  no `+` (which would run the gate under `make -n`), no `-` (which would hide its
  failure), no `uv` word, no `$(MAKE)` literal (so `make -n` starts nothing), no copy
  of a gate command, and no variable assigned on the call;
- `SUBMAKE`'s make-level value (the last assignment, `+=` appending and `?=` setting
  it only while unset) is `$(MAKE)` or `${MAKE}`, so the wrapper
  runs the gate with the make that runs the wrapper (`SUBMAKE := true` would report a
  green gate after running nothing);
- the `everything` and `everything-noload` recipes do not mention gate_summary, read
  after expanding every make variable the Makefile assigns at make level except
  `ROOT_PY` (the lint list, which names the script as a file to lint), so a variable
  holding the script's path does not hide a call; `make everything` alone runs no
  summary;
- scripts/gate_summary.py is in the Makefile's ROOT_PY and in both ruff steps of
  .github/workflows/ci.yml.

The detector tests below feed broken and honest variants of the real Makefile to the
same scans.

Limits. The shell is read by the pg-live guard's scanner, not a shell, and this
guard inherits that scanner's documented limits (its module docstring): not seen are
`.ONESHELL`, a global `SHELL` or `.SHELLFLAGS`, a changed `.RECIPEPREFIX`, `MAKEFLAGS`
set in the Makefile, an `include`d makefile, and variables from the environment or
the command line; `.IGNORE` is the one of those this guard reads, for the wrapper.
Beyond those:

- not seen: a header printed by anything but `echo` (`printf`, a script, a sub-make's
  own recipe), a header inside a shell variable or a function body called later, a
  header behind a condition that is never true, and the order in which a
  multi-branch `if` prints its headers at run time (the branches are read in source
  order, so the skip header must stay right after the load header in the table);
  the script run by a target that `everything` calls or lists as a prerequisite
  (only the two gate recipes are read); a variable assigned by `define`, by a
  pattern-specific or target-specific assignment, or by `$(eval ...)` (the lines of
  a `define` ... `endef` block are not read as assignments either, the way make
  reads them), which also means a rule line that `$(eval ...)` makes from a
  variable's value (`$(eval $(RULE))`) or a target list using a function
  (`$(addprefix ...)`) is not read as naming the wrapper. A line that spells a rule
  out is read as one wherever it stands: `$(eval everything-withsummary: gate-clean)`
  is a rule line whose first target is the word `$(eval`, and a rule-shaped line in
  the body of a `define` block is read as a rule line too (whether or not anything
  evaluates the block), so either fails when it names the wrapper;
- not checked: which results each phase prints (the table's `expects`), and that a
  header's run-time text matches its title once make expands it (the unit tests in
  tests/unit/test_gate_summary.py run the parser over recorded gate output for that);
- read conservatively: any change to the wrapper's recipe text but one `@` is
  refused, including a harmless one such as `python3 -I ./scripts/gate_summary.py`.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.test_gate_summary import gs
from tests.unit.test_pg_live_gate_wiring import (
    _TARGET_SPECIFIC,
    MAKEFILE_PATH,
    REPO_ROOT,
    _make_lines,
    _target_matches,
    recipe_commands,
    recipe_lines,
)

CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
GATE = "everything"
WRAPPER = "everything-withsummary"
SCRIPT = "scripts/gate_summary.py"
# The wrapper's one recipe line, byte for byte (an `@` in front is also accepted).
WRAPPER_COMMAND = f"python3 -I {SCRIPT} run -- $(SUBMAKE) {GATE}"

_OPENING_WORDS = {"then", "else", "elif", "do", "{", "!"}
_HEADER = re.compile(r"=== (.+) ===")
_WRAPPER_RULE = re.compile(rf"^{re.escape(WRAPPER)}\s*::?(?![=:])(.*)$")
# A make-level rule line: its targets, then `:` or `::` that does not start an
# assignment operator (`:=`, `::=`, `:::=`).
_RULE_LINE = re.compile(r"^([^:=#\t][^:=#]*?)\s*::?(?![=:])")
# The help target's awk: a rule line it lists, and the text it prints for it.
_HELP_LINE = re.compile(r"^[a-zA-Z0-9_-]+:.*## (.*)$")
# Stands in for `$$` while a recipe is scanned, so a shell expansion stays visible.
_SHELL_DOLLAR = "\x00"
_MAKE_ASSIGNMENT = re.compile(
    r"^(?:(?:export|override)\s+)*([A-Za-z_][A-Za-z0-9_]*)\s*(::?=|:::=|\?=|\+=|!=|=)\s*(.*)$"
)
# A `define` that opens a block at make level, behind any `export`, `override`, or
# `private` (`define := x` assigns a variable named `define`); inside a block, a bare
# `define` that nests and the `endef` that closes.
_DEFINE = re.compile(
    r"^\s*(?:(?:export|override|private)\s+)*define(?:[ \t]|$)(?!\s*(?:::?=|:::=|[?+!]?=))"
)
_DEFINE_IN_BODY = re.compile(r"^\s*define(?:[ \t]|$)")
_ENDEF = re.compile(r"^\s*endef(?:[ \t]|$)")


def recipe_headers(makefile_text: str, target: str) -> list[str]:
    """The titles of the `=== <title> ===` headers a target's recipe echoes, in order.
    A `$$` in the Makefile reads as the stand-in _SHELL_DOLLAR, not as `$`."""
    titles = []
    for command in recipe_commands(makefile_text.replace("$$", _SHELL_DOLLAR), target):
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


def _decided_at_run_time(title: str) -> bool:
    return _SHELL_DOLLAR in title or "`" in title


def _table_title_problem(title: str) -> bool:
    without_make_expressions = re.sub(r"\$[({]", "", title)
    return "$" in without_make_expressions or "`" in title


def phase_table_problems(makefile_text: str, headers=gs.GATE_HEADERS) -> list[str]:
    recipe = recipe_headers(makefile_text, GATE)
    problems = [
        f"the {GATE} recipe prints a header whose text the shell decides at run time "
        f"('{title.replace(_SHELL_DOLLAR, '$$')}'); the summary cannot know it statically"
        for title in recipe
        if _decided_at_run_time(title)
    ]
    problems += [
        f"the phase table entry '{h.title}' holds a shell expansion; the summary cannot "
        "know its text statically"
        for h in headers
        if _table_title_problem(h.title)
    ]
    if problems:
        return problems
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


def _logical_make_lines(makefile_text: str) -> list[str]:
    """Make-level lines (not recipe lines), with backslash continuations joined and
    make comments cut off."""
    joined = makefile_text.replace("\\\n", " ")
    return [line for _, line in _make_lines(joined)]


def _phony_words(makefile_text: str) -> set[str]:
    words: set[str] = set()
    for line in _logical_make_lines(makefile_text):
        if line.startswith(".PHONY:"):
            words.update(line[len(".PHONY:") :].split())
    return words


def _ignore_problems(makefile_text: str) -> list[str]:
    problems = []
    for line in _logical_make_lines(makefile_text):
        if re.match(r"^\.IGNORE\s*:(?!=)", line):
            names = line.split(":", 1)[1].split()
            if not names or WRAPPER in names:
                problems.append(f"`.IGNORE` ignores the errors of {WRAPPER}: {line.strip()}")
    return problems


def _target_specific_lines(makefile_text: str) -> list[str]:
    """Target-specific variable lines whose targets (names or `%` patterns) include
    the wrapper."""
    found = []
    for _, line in _make_lines(makefile_text):
        match = _TARGET_SPECIFIC.match(line)
        if match and any(_target_matches(p, WRAPPER) for p in match.group(1).split()):
            found.append(line.strip())
    return found


def wrapper_problems(makefile_text: str) -> list[str]:
    lines = makefile_text.splitlines()
    rules = [
        line for line in lines if _WRAPPER_RULE.match(line) and not _TARGET_SPECIFIC.match(line)
    ]
    problems = wrapper_rule_line_problems(makefile_text)
    if len(rules) != 1:
        problems.append(f"{WRAPPER} has {len(rules)} rule lines, not one")
    else:
        after_colon = _WRAPPER_RULE.match(rules[0]).group(1)
        prerequisites = after_colon.partition("#")[0]
        if prerequisites.strip():
            problems.append(f"{WRAPPER} has a prerequisite ({prerequisites.strip()})")
        help_line = _HELP_LINE.match(rules[0])
        if not help_line or not help_line.group(1).strip():
            problems.append(
                f"{WRAPPER} has no help comment that `make help` lists (`## ` and text)"
            )
    problems += submake_problems(makefile_text)
    if WRAPPER not in _phony_words(makefile_text):
        problems.append(f"{WRAPPER} is not listed in .PHONY")
    specific = _target_specific_lines(makefile_text)
    if specific:
        problems.append(f"a target-specific variable is set for {WRAPPER}: {specific}")
    problems += _ignore_problems(makefile_text)
    recipe = recipe_lines(makefile_text, WRAPPER)
    words = [word for command in recipe_commands(makefile_text, WRAPPER) for word in command.words]
    if "uv" in words:
        problems.append(f"the {WRAPPER} recipe holds a `uv` word")
    if "${MAKE}" in words or "make" in words:
        problems.append(f"the {WRAPPER} recipe holds `$(MAKE)` or `make`, not `$(SUBMAKE)`")
    if recipe not in ([WRAPPER_COMMAND], ["@" + WRAPPER_COMMAND]):
        problems.append(
            f"the {WRAPPER} recipe is not the one line `{WRAPPER_COMMAND}` (an `@` in front "
            f"aside): {recipe}"
        )
    for gate in (GATE, "everything-noload"):
        if any("gate_summary" in line for line in expanded_recipe(makefile_text, gate)):
            problems.append(f"the {gate} recipe mentions gate_summary")
    return problems


def _outside_define_blocks(makefile_text: str) -> list[str]:
    """The logical make-level lines that are not in a `define` ... `endef` block, whose
    body make stores as a variable's text and never reads as assignments. GNU make's
    own reading of a body (read.c, `do_define`): a line that starts with a tab is
    neither; a first word of exactly `define` nests one level, so its `endef` does not
    end the block, while a prefixed `override define` or `export define` in a body
    does not nest; `endef` is matched before comments are cut, so `endef#x` ends
    nothing."""
    joined = makefile_text.replace("\\\n", " ")
    raw = joined.splitlines()
    kept, depth = [], 0
    for number, line in _make_lines(joined):
        if depth:
            if _DEFINE_IN_BODY.match(raw[number - 1]):
                depth += 1
            elif _ENDEF.match(raw[number - 1]):
                depth -= 1
        elif _DEFINE.match(line):
            depth = 1
        else:
            kept.append(line)
    return kept


def make_variables(makefile_text: str) -> dict[str, str]:
    """The make-level variable assignments of a Makefile (`+=` appends, `?=` sets only
    an unset variable), by name. A line inside a `define` block is not one."""
    values: dict[str, str] = {}
    for line in _outside_define_blocks(makefile_text):
        if _TARGET_SPECIFIC.match(line):
            continue
        match = _MAKE_ASSIGNMENT.match(line)
        if match:
            name, operator, value = match.groups()
            if operator == "?=" and name in values:
                continue
            if operator == "+=" and name in values:
                values[name] += " " + value
            else:
                values[name] = value
    return values


def expand(text: str, values: dict[str, str], keep: frozenset = frozenset(), depth: int = 0) -> str:
    """`text` with every `$(NAME)` or `${NAME}` of a variable in `values` expanded
    (repeatedly, for a variable that names another), except those in `keep`."""
    if depth > 20:
        return text

    def one(match: re.Match) -> str:
        name = match.group(1)
        if name in keep or name not in values:
            return match.group(0)
        return expand(values[name], values, keep, depth + 1)

    return re.sub(r"(?<!\$)\$[({]([A-Za-z_][A-Za-z0-9_]*)[)}]", one, text)


def expanded_recipe(makefile_text: str, target: str, keep: frozenset = frozenset({"ROOT_PY"})):
    """A target's recipe lines with every make-level variable expanded but those in
    `keep`."""
    values = make_variables(makefile_text)
    return [expand(line, values, keep) for line in recipe_lines(makefile_text, target)]


def wrapper_rule_line_problems(makefile_text: str) -> list[str]:
    """Every make-level rule line whose targets, read after expanding make variables,
    include the wrapper: make merges the prerequisites of all of them, so the one
    allowed is the wrapper's own rule, `everything-withsummary:` with nothing after
    the colon once the comment is cut off."""
    values = make_variables(makefile_text)
    found = []
    for line in _logical_make_lines(makefile_text):
        rule = _RULE_LINE.match(line)
        if rule and WRAPPER in expand(rule.group(1), values).split():
            found.append(line.strip())
    if found == [f"{WRAPPER}:"]:
        return []
    return [f"rule lines other than its own one name {WRAPPER} as a target: {found}"]


def submake_problems(makefile_text: str) -> list[str]:
    """The wrapper runs `$(SUBMAKE) everything`: SUBMAKE must be the make that runs it."""
    value = make_variables(makefile_text).get("SUBMAKE")
    if value is None or value.strip() not in ("$(MAKE)", "${MAKE}"):
        return [f"SUBMAKE is {value!r}, not `$(MAKE)`, so the wrapper would not run the gate"]
    return []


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
    '\t@echo "=== Linting frontend ==="\n\tcd frontend && npx eslint src tooling --max-warnings 0\n'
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
    title = "Checking $(words $(SERVICES)) moons at $(GATEWAY_URL) for ${USER_NAME}"
    text = _gate_with(LINT_FRONTEND, LINT_FRONTEND + f'\t@echo "=== {title} ==="\n\ttrue\n')
    headers = _table_with(gs.Header(title), after="Linting frontend")
    assert phase_table_problems(text, headers) == []
    # The same entry still fails when the recipe spells it differently.
    other = _table_with(gs.Header("Checking $(words $(SERVICES)) moons"), after="Linting frontend")
    assert len(phase_table_problems(text, other)) == 2
    # And the script reads the expanded header as that phase.
    assert gs.title_pattern(title).fullmatch("Checking 13 moons at https://localhost for ann")


@pytest.mark.parametrize(
    "title",
    [
        "Checking moons for $$HOME",
        "Checking $${COUNT} moons",
        "Checking $$(date) moons",
        "Checking `date` moons",
    ],
)
def test_a_header_whose_text_the_shell_decides_at_run_time_fails(title):
    # The shell expands `$HOME` inside double quotes: neither the guard nor the
    # summary can know the printed text, whatever the table says.
    text = _gate_with(LINT_FRONTEND, LINT_FRONTEND + f'\t@echo "=== {title} ==="\n\ttrue\n')
    for spelled in (title, title.replace("$$", "$")):
        headers = _table_with(gs.Header(spelled), after="Linting frontend")
        problems = phase_table_problems(text, headers)
        assert problems and all("cannot know" in p for p in problems), problems
        assert any(
            p.startswith("the everything recipe prints a header whose text") for p in problems
        )


@pytest.mark.parametrize("title", ["Checking $HOME", "Checking $$HOME", "Checking `date`"])
def test_a_table_title_holding_a_shell_expansion_fails(title):
    headers = _table_with(gs.Header(title), after="Linting frontend")
    assert phase_table_problems(MAKEFILE, headers) == [
        f"the phase table entry '{title}' holds a shell expansion; the summary cannot know "
        "its text statically"
    ]


def test_a_stale_entry_whose_header_the_recipe_no_longer_prints_fails():
    text = _gate_with(LINT_FRONTEND, "\tcd frontend && npx eslint src tooling --max-warnings 0\n")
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
NOT_ONE_LINE = "is not the one line"
NO_HELP = "has no help comment that `make help` lists"


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (COMMAND, "\tuv lock --check\n" + COMMAND, NOT_ONE_LINE),
        (COMMAND, f"\tuv run {RUN}$(SUBMAKE) everything\n", "holds a `uv` word"),
        (COMMAND, f"\t{RUN}$(MAKE) everything\n", "holds `$(MAKE)`"),
        (COMMAND, f"\t{RUN}make everything\n", "holds `$(MAKE)`"),
        (COMMAND, f"\t-{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        # `+` makes make run the line under `make -n`: a dry run would start the gate.
        (COMMAND, f"\t+{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t@+{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t+@{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t@-{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t@@{RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything || true\n", NOT_ONE_LINE),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything EVERYTHING_LOAD=0\n", NOT_ONE_LINE),
        (COMMAND, f"\t{RUN}$(SUBMAKE) everything-noload\n", NOT_ONE_LINE),
        (COMMAND, f"\tFOO=1 {RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (COMMAND, f"\t# {RUN}$(SUBMAKE) everything\n", NOT_ONE_LINE),
        (RULE, RULE.replace(":  ##", ": gate-clean  ##"), "has a prerequisite (gate-clean)"),
        (RULE, RULE.split("  ##")[0] + "\n", NO_HELP),
        # `make help` lists only `## ` followed by a space (its awk), never a tab.
        (RULE, RULE.replace("## ", "##\t"), NO_HELP),
        (RULE, RULE.split("## ")[0] + "## \n", NO_HELP),
        (
            RULE,
            "everything-withsummary: export PYTEST_ADDOPTS = -k nothing\n" + RULE,
            "a target-specific variable",
        ),
        (RULE, "%-withsummary: SHELL = /bin/true\n" + RULE, "a target-specific variable"),
        (RULE, "everything-%: .SHELLFLAGS = -c true\n" + RULE, "a target-specific variable"),
        (RULE, ".IGNORE: everything-withsummary\n" + RULE, "`.IGNORE` ignores the errors"),
        (RULE, ".IGNORE:\n" + RULE, "`.IGNORE` ignores the errors"),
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


TAIL = next(line for line in MAKEFILE.splitlines(keepends=True) if "make gate-down   stop" in line)
NOLOAD = "\t$(MAKE) everything EVERYTHING_LOAD=0\n"


@pytest.mark.parametrize(
    ("old", "new", "gate"),
    [
        (TAIL, TAIL + f"\tpython3 -I {SCRIPT} summarize gate.txt\n", "everything"),
        (NOLOAD, NOLOAD + f"\tpython3 -I {SCRIPT} summarize gate.txt\n", "everything-noload"),
        # Through a variable, and through a variable that names another.
        (TAIL, TAIL + "\tpython3 -I $(GATE_SUMMARY) summarize gate.txt\n", "everything"),
        (TAIL, TAIL + "\tpython3 -I ${SUMMARY_RUN} summarize gate.txt\n", "everything"),
        (NOLOAD, NOLOAD + "\t$(SUMMARY_RUN) summarize gate.txt\n", "everything-noload"),
    ],
)
def test_a_gate_recipe_that_mentions_the_summary_script_fails(old, new, gate):
    variables = f"GATE_SUMMARY := {SCRIPT}\nSUMMARY_RUN = python3 -I $(GATE_SUMMARY)\n"
    text = variables + _with(MAKEFILE, old, new)
    assert wrapper_problems(text) == [f"the {gate} recipe mentions gate_summary"]


def test_the_lint_list_naming_the_script_in_the_gate_recipe_is_not_a_mention():
    # `everything` runs ruff over $(ROOT_PY), which lists the script as a file to lint.
    assert any("$(ROOT_PY)" in line for line in recipe_lines(MAKEFILE, "everything"))
    assert not any("gate_summary" in line for line in expanded_recipe(MAKEFILE, "everything"))
    assert any(
        "gate_summary" in line for line in expanded_recipe(MAKEFILE, "everything", keep=frozenset())
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (COMMAND, COMMAND.replace("\tpython3", "\t@python3")),
        (RULE, RULE.replace(":  ##", ":\t## ")),
        (
            "# The release gate plus a summary (issue #1664).",
            "# The release gate, then its summary (issue #1664).",
        ),
        # A target-specific variable or `.IGNORE` for other targets is not the wrapper's.
        (RULE, "master-%: SHELL = /bin/sh\n.IGNORE: some-other-target\n" + RULE),
    ],
)
def test_an_honest_change_to_the_wrapper_passes(old, new):
    assert wrapper_problems(_with(MAKEFILE, old, new)) == []


TAIL_OF_MAKEFILE = "\n# appended by the test\n"
OTHER_RULES = "rule lines other than its own one name everything-withsummary as a target"


@pytest.mark.parametrize(
    "added",
    [
        # make merges the prerequisites of every rule line that names a target.
        "help everything-withsummary: gate-clean\n",
        "everything-withsummary help: gate-clean\n",
        "everything-noload \\\n\teverything-withsummary: gate-clean\n",
        "help everything-withsummary: | gate-clean\n",
        "help everything-withsummary:\n",
        "WRAPPED := everything-withsummary\nhelp $(WRAPPED): gate-clean\n",
        "everything-withsummary: %-withsummary: gate-%\n",
        # make adds the prerequisite of a rule an `$(eval ...)` spells out; the scan
        # reads the line as a rule whose first target is the word `$(eval`.
        "$(eval everything-withsummary: gate-clean)\n",
        "$(eval help everything-withsummary: gate-clean)\n",
        # A rule-shaped line in a `define` body is read as one, evaluated or not.
        "define WRAPPED_RULE\neverything-withsummary: gate-clean\nendef\n$(eval $(WRAPPED_RULE))\n",
    ],
)
def test_another_rule_line_naming_the_wrapper_among_its_targets_fails(added):
    problems = wrapper_problems(MAKEFILE + TAIL_OF_MAKEFILE + added)
    assert any(p.startswith(OTHER_RULES) for p in problems), problems


def test_the_rule_line_scan_allows_only_the_wrapper_s_own_bare_rule():
    # The other wrapper checks also refuse a lone rule line of another form; the scan
    # refuses it by itself.
    assert wrapper_rule_line_problems(MAKEFILE) == []
    for rule in (
        "everything-withsummary: gate-clean",
        "everything-withsummary:: ",
        "help everything-withsummary:",
    ):
        text = _with(MAKEFILE, RULE, rule + "  ## help text\n")
        assert wrapper_rule_line_problems(text) == [
            f"rule lines other than its own one name everything-withsummary as a target: "
            f"[{rule.strip()!r}]"
        ]


@pytest.mark.parametrize(
    "added",
    [
        # A pattern rule never adds prerequisites to a target with its own recipe.
        "%-withsummary: gate-clean\n",
        "# help everything-withsummary: gate-clean\n",
        "NOTE := everything-withsummary: gate-clean\n",
        "foo bar: everything-withsummary\n",
        "_note:\n\t@echo help everything-withsummary: gate-clean\n",
        # An assignment to a variable that make lets carry the wrapper's name.
        "everything-withsummary ::= gate-clean\n",
    ],
)
def test_text_that_only_mentions_the_wrapper_is_not_a_rule_for_it(added):
    assert wrapper_problems(MAKEFILE + TAIL_OF_MAKEFILE + added) == []


@pytest.mark.parametrize(
    ("added", "value"),
    [
        ("SUBMAKE := true\n", "true"),
        ("override SUBMAKE = /bin/true\n", "/bin/true"),
        ("SUBMAKE += -k\n", "$(MAKE) -k"),
        ("SUBMAKE := $(MAKE) -i\n", "$(MAKE) -i"),
        # `?=` sets only an unset variable: make keeps `true`.
        ("SUBMAKE := true\nSUBMAKE ?= $(MAKE)\n", "true"),
        # A `define` body is a variable's text, never an assignment: make keeps `true`,
        # behind any prefix, through a nested block, and past an `endef` make does not
        # read as one (a tab in front, or `#` right after the word).
        ("SUBMAKE := true\ndefine NOTE\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        ("SUBMAKE := true\noverride define NOTE\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        ("SUBMAKE := true\nexport define NOTE =\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        ("SUBMAKE := true\nprivate define NOTE\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        (
            "SUBMAKE := true\ndefine OUTER\ndefine INNER\nendef\nSUBMAKE := $(MAKE)\nendef\n",
            "true",
        ),
        ("SUBMAKE := true\ndefine NOTE\n\tendef\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        ("SUBMAKE := true\ndefine NOTE\nendef#x\nSUBMAKE := $(MAKE)\nendef\n", "true"),
        # A prefixed `define` in a body does not nest, so the first `endef` ends the
        # block; `define := 3` assigns a variable named `define` and opens no block.
        ("define OUTER\nexport define INNER\nendef\nSUBMAKE := true\n", "true"),
        ("define := 3\nSUBMAKE := true\n", "true"),
        # Honest spellings of the same make, and a `?=` that changes nothing.
        ("SUBMAKE ?= true\n", None),
        ("SUBMAKE = $(MAKE)\n", None),
        ("SUBMAKE := ${MAKE}\n", None),
        # An honest `define` block elsewhere, whatever its body says.
        ("define NOTE\nSUBMAKE := true\nendef\n", None),
        ("export define NOTE\nSUBMAKE := true\nendef\n", None),
        ("override define NOTE :=\nSUBMAKE := true\nendef\n", None),
        ("define OUTER\ndefine INNER\nendef\nSUBMAKE := true\nendef\n", None),
        ("  define NOTE # a note\nSUBMAKE := true\n  endef # done\n", None),
    ],
)
def test_submake_must_be_the_make_that_runs_the_wrapper(added, value):
    # `SUBMAKE := true` would make the wrapper report a green gate after running nothing.
    problems = wrapper_problems(MAKEFILE + TAIL_OF_MAKEFILE + added)
    expected = (
        []
        if value is None
        else [f"SUBMAKE is {value!r}, not `$(MAKE)`, so the wrapper would not run the gate"]
    )
    assert problems == expected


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
