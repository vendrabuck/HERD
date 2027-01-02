"""What a make target runs, read from the Makefile's text: every pytest and vitest command
it reaches, and every command that looks like one and cannot be counted on, with the
reason. Used by tests/unit/test_every_test_file_has_a_phase.py, whose docstring states
what this reading sees and what it does not. No make, shell, or test runner starts here,
and no test lives in this module.

Two layers on top of the tokenizer of tests/unit/test_pg_live_gate_wiring.py, which reads
a recipe as written and so cannot read a generated rule
(`$(addprefix coverage-,$(SERVICES)):`) or a computed command (`$(SUITE_BOUND)uv run ...`):

- `Makefile` reads the file the way make does, top to bottom: assignments (a `:=` value
  expanded where it stands, a `=` value where it is used), conditionals, rule lines, and
  recipes. What needs a shell, or a function not in `_call_function`, becomes UNREAD, and
  nothing that holds UNREAD is trusted where it decides something.
- `read_phases` follows a goal through its prerequisites and its sub-makes, each with the
  variables its command line gives, and judges each command of each recipe line.
"""

from __future__ import annotations

import functools
import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field

from .test_pg_live_gate_wiring import (
    _ASSIGNMENT,
    _HARMLESS_MAKE_OPTION,
    _MAKE_TARGET_WORD,
    ShellCommand,
    UnreadableRecipe,
    _failure_fails_the_line,
    _pytest_invocation,
    _shell_tokens,
    _target_matches,
)

UNREAD = "__UNREAD__"
# The checkout, as $(CURDIR) expands here. No path of this host is read.
ROOT = "/checkout"
BOUND_SCRIPT = f"{ROOT}/scripts/run_bounded.py"

_VARIABLE_LINE = re.compile(
    r"^\s*((?:(?:override|export|private)\s+)*)([^\s:#=?+!$]+)\s*(:::=|::=|:=|\?=|\+=|!=|=)\s*(.*)$",
    re.DOTALL,
)
_CONDITIONAL = re.compile(r"^\s*(ifeq|ifneq|ifdef|ifndef|else|endif)\b\s*(.*)$", re.DOTALL)
_FUNCTION = re.compile(r"^([a-z][a-z-]*)\s+(.*)$", re.DOTALL)
# Assigned in the Makefile, each changes what every recipe line, or every pytest, does.
_REACHES_EVERY_RECIPE = {
    "SHELL",
    ".SHELLFLAGS",
    ".RECIPEPREFIX",
    "MAKE",
    "MAKEFLAGS",
    "GNUMAKEFLAGS",
    "MFLAGS",
    "CURDIR",
}
# Read by every pytest, whatever its command line says.
_REACHES_EVERY_PYTEST = {"PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
_MAKE_ENVIRONMENT = {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKEFILES"}
_MAKE_WORDS = {"make", "gmake"}
_MAKE_OPTION = re.compile(rf"-j{UNREAD}|-O[a-z]*|--output-sync(?:=[a-z]+)?")


# --- The Makefile ---------------------------------------------------------------------


@dataclass
class Rule:
    prerequisites: list[str] = field(default_factory=list)
    recipe: list[str] = field(default_factory=list)


def _matching(text: str, start: int) -> int:
    """The index of the bracket that closes the one at `start`, or -1."""
    opener, closer = text[start], {"(": ")", "{": "}"}[text[start]]
    depth = 0
    for index in range(start, len(text)):
        depth += (text[index] == opener) - (text[index] == closer)
        if depth == 0:
            return index
    return -1


def _split_arguments(text: str) -> list[str]:
    """A function's arguments: split at the commas outside every bracket."""
    parts, depth = [""], 0
    for ch in text:
        depth += (ch in "({") - (ch in ")}")
        if ch == "," and depth == 0:
            parts.append("")
        else:
            parts[-1] += ch
    return parts


def _stem(pattern: str, word: str) -> str | None:
    """What `%` stands for when `word` matches `pattern`; "" for a plain match."""
    if not _target_matches(pattern, word):
        return None
    head, _, tail = pattern.partition("%")
    return word[len(head) : len(word) - len(tail)] if "%" in pattern else ""


def _patsubst(pattern: str, replacement: str, text: str) -> str:
    out = []
    for word in text.split():
        stem = _stem(pattern, word)
        out.append(word if stem is None else replacement.replace("%", stem, 1))
    return " ".join(out)


class Makefile:
    """The variables and rules of a Makefile's text, for one set of command-line
    variables. `problems` names what stands in the file and is not read."""

    def __init__(self, text: str, overrides: tuple[tuple[str, str], ...] = ()):
        self.overrides = dict(overrides)
        self.rules: dict[str, Rule] = {}
        self.phony: set[str] = set()
        self.target_specific: set[str] = set()
        self.problems: list[str] = []
        # name -> (whether the value is expanded already, value)
        self._variables: dict[str, tuple[bool, str]] = {
            "MAKE": (True, "make"),
            "CURDIR": (True, ROOT),
            "SHELL": (True, "/bin/sh"),
            ".SHELLFLAGS": (True, "-c"),
            **{name: (True, value) for name, value in overrides},
        }
        self._read(text)

    def value(self, name: str) -> str:
        return self.expand(f"$({name})")

    # Reading, top to bottom.

    def _read(self, text: str) -> None:
        lines = text.splitlines()
        current: list[str] = []  # the targets whose recipe the next tab line belongs to
        fresh = False  # whether that recipe has no line yet (a second one replaces it)
        conditions: list[tuple[bool | None, bool]] = []
        index = 0
        while index < len(lines):
            number, line = index + 1, lines[index]
            index += 1
            if line.startswith("\t") and current:
                body = [line[1:]]
                while body[-1].endswith("\\") and index < len(lines):
                    body[-1] = body[-1][:-1]
                    body.append(lines[index].removeprefix("\t"))
                    index += 1
                if all(state is not False for state, _ in conditions):
                    for target in current:
                        if fresh:
                            self.rules[target].recipe = []
                        self.rules[target].recipe.append("\n".join(body))
                    fresh = False
                continue
            while line.endswith("\\") and index < len(lines):
                line = line[:-1].rstrip() + " " + lines[index].strip()
                index += 1
            line = re.sub(r"(?<!\\)#.*", "", line)
            if not line.strip():
                continue
            conditional = _CONDITIONAL.match(line)
            if conditional:
                self._condition(conditions, *conditional.groups(), number)
                continue
            if any(state is False for state, _ in conditions):
                continue
            certain = all(state for state, _ in conditions)
            variable = _VARIABLE_LINE.match(line)
            if variable:
                self._assign(*variable.groups(), number, certain)
                continue
            if re.match(r"\s*(?:export|unexport)\b", line):
                continue
            current = self._rule(line, number, certain)
            fresh = True

    def _condition(self, conditions, keyword: str, rest: str, number: int) -> None:
        """`conditions` holds, for each open conditional, (whether this branch is read,
        None when a shell decides it, and whether an earlier branch was)."""
        if keyword == "endif" or keyword == "else":
            if not conditions:
                self.problems.append(f"line {number}: a stray {keyword}")
                return
            state, taken = conditions.pop()
            if keyword == "endif":
                return
            inner = _CONDITIONAL.match(rest)
            if state is None:
                conditions.append((None, taken))
            elif state or taken:
                conditions.append((False, True))
            else:
                branch = self._holds(*inner.groups()) if inner else True
                conditions.append((branch, bool(branch)))
            return
        branch = self._holds(keyword, rest)
        conditions.append((branch, bool(branch)))

    def _holds(self, keyword: str, rest: str) -> bool | None:
        if keyword in ("ifdef", "ifndef"):
            defined = self.expand(rest).strip() in self._variables
            return defined == (keyword == "ifdef")
        rest = rest.strip()
        sides = _split_arguments(rest[1:-1]) if rest.startswith("(") else []
        if len(sides) != 2:
            return None
        left, right = (self.expand(side).strip() for side in sides)
        if UNREAD in left + right:
            return None
        return (left == right) == (keyword == "ifeq")

    def _assign(self, words, name, operator, value, number: int, certain: bool) -> None:
        if name in _REACHES_EVERY_RECIPE | _REACHES_EVERY_PYTEST:
            self.problems.append(f"line {number}: {name} is set for every recipe")
            return
        if name in self.overrides and "override" not in words.split():
            return
        if not certain or operator == "!=":
            self._variables[name] = (True, UNREAD)
        elif operator == "+=":
            simple, old = self._variables.get(name, (False, ""))
            self._variables[name] = (
                simple,
                f"{old} {self.expand(value) if simple else value}".strip(),
            )
        elif operator == "=":
            self._variables[name] = (False, value)
        elif operator != "?=":
            self._variables[name] = (True, self.expand(value))
        elif name not in self._variables:
            self._variables[name] = (False, value)

    def _rule(self, line: str, number: int, certain: bool) -> list[str]:
        """Read one rule line; the targets a recipe below it belongs to."""
        text = self.expand(line)
        heads, colon, rest = text.partition(":")
        if not colon or UNREAD in heads or re.match(r"\s*(?:-?include|sinclude|define)\b", line):
            self.problems.append(f"line {number} is not read: {line.strip()[:80]!r}")
            return []
        targets = heads.split()
        rest = rest.removeprefix(":")
        if _VARIABLE_LINE.match(rest):
            self.target_specific.update(targets)
            return []
        if {".IGNORE", ".ONESHELL"} & set(targets):
            self.problems.append(f"line {number}: {' '.join(targets)} changes how recipes run")
            return []
        if not certain:
            self.problems.append(f"line {number}: a shell decides whether this rule exists")
            return []
        prerequisites, semicolon, inline = rest.partition(";")
        names = prerequisites.replace("|", " ").split()
        if targets == [".PHONY"]:
            self.phony.update(names)
            return []
        for target in targets:
            rule = self.rules.setdefault(target, Rule())
            rule.prerequisites.extend(names)
            if semicolon:
                rule.recipe = [inline.strip()]
        return targets

    # Expansion.

    def expand(self, text: str, local: dict[str, str] | None = None, depth: int = 0) -> str:
        local = local or {}
        if depth > 60:
            return UNREAD
        out: list[str] = []
        i = 0
        while i < len(text):
            if text[i] != "$" or i + 1 == len(text):
                out.append(text[i])
                i += 1
            elif text[i + 1] in "({":
                end = _matching(text, i + 1)
                if end == -1:
                    return UNREAD
                out.append(self._reference(text[i + 2 : end], local, depth + 1))
                i = end + 1
            else:
                name = text[i + 1]
                out.append("$" if name == "$" else self._lookup(name, local, depth + 1))
                i += 2
        return "".join(out)

    def _lookup(self, name: str, local: dict[str, str], depth: int) -> str:
        if name in local:
            return local[name]
        expanded, value = self._variables.get(name, (True, ""))
        return value if expanded else self.expand(value, local, depth)

    def _reference(self, body: str, local: dict[str, str], depth: int) -> str:
        function = _FUNCTION.match(body)
        if function:
            return self._call_function(*function.groups(), local, depth)
        substitution = re.match(r"^([^:=$]+):([^=]*)=(.*)$", body, re.DOTALL)
        if substitution:
            name, pattern, replacement = substitution.groups()
            if "%" not in pattern:
                pattern, replacement = f"%{pattern}", f"%{replacement}"
            value = self._lookup(name, local, depth)
            return _patsubst(
                self.expand(pattern, local, depth), self.expand(replacement, local, depth), value
            )
        return self._lookup(self.expand(body, local, depth), local, depth)

    def _call_function(self, name: str, rest: str, local: dict[str, str], depth: int) -> str:
        arguments = _split_arguments(rest)

        def arg(index: int) -> str:
            return self.expand(arguments[index], local, depth) if index < len(arguments) else ""

        if name == "if":
            condition = arg(0).strip()
            return UNREAD if UNREAD in condition else arg(1 if condition else 2)
        if name in ("or", "and"):
            value = ""
            for index in range(len(arguments)):
                value = arg(index).strip()
                if UNREAD in value or bool(value) == (name == "or"):
                    return value
            return value
        if name == "foreach":
            variable = arg(0).strip()
            return " ".join(
                self.expand(arguments[2], {**local, variable: word}, depth)
                for word in arg(1).split()
            )
        if name == "call":
            function = arg(0).strip()
            given = {str(i): arg(i) for i in range(1, max(len(arguments), 10))}
            if function not in self._variables:
                return ""
            return self.expand(self._variables[function][1], {**local, **given}, depth)
        if name == "origin":
            variable = arg(0).strip()
            if variable in self.overrides:
                return "command line"
            return "file" if variable in self._variables else "undefined"
        values = [arg(index) for index in range(len(arguments))]
        text = values[-1]
        if name == "subst" and len(values) == 3:
            return text.replace(values[0], values[1]) if values[0] else text
        if name == "patsubst" and len(values) == 3:
            return _patsubst(values[0].strip(), values[1].strip(), text)
        if name in ("addprefix", "addsuffix") and len(values) == 2:
            prefix, suffix = (values[0], "") if name == "addprefix" else ("", values[0])
            return " ".join(f"{prefix}{word}{suffix}" for word in text.split())
        if name == "strip":
            return " ".join(text.split())
        if any(UNREAD in value for value in values):
            return UNREAD
        if name in ("filter", "filter-out") and len(values) == 2:
            patterns = values[0].split()
            return " ".join(
                word
                for word in text.split()
                if any(_stem(p, word) is not None for p in patterns) == (name == "filter")
            )
        words = text.split()
        if name == "words":
            return str(len(words))
        if name == "firstword":
            return words[0] if words else ""
        if name == "word" and len(values) == 2:
            at = int(values[0])
            return words[at - 1] if at <= len(words) else ""
        if name == "wordlist" and len(values) == 3:
            return " ".join(words[int(values[0]) - 1 : int(values[1])])
        if name == "notdir":
            return " ".join(posixpath.basename(word) for word in words)
        return UNREAD


@functools.lru_cache(maxsize=256)
def read_makefile(text: str, overrides: tuple[tuple[str, str], ...] = ()) -> Makefile:
    return Makefile(text, overrides)


# --- One recipe line ------------------------------------------------------------------


@dataclass(frozen=True)
class LineCommand:
    """A simple command of a recipe line; `refusal` is why its run proves nothing."""

    words: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    cwd: str
    refusal: str | None


_OPENERS = {"if", "for", "while", "until", "case", "{"}
_CLOSERS = {"fi", "done", "esac", "}"}
_BETWEEN = {"then", "do", "else", "elif"}


def _may_end_the_shell_well(words: list[str]) -> bool:
    """`exec`, and an `exit` whose status is not a literal other than 0."""
    if words[:1] == ["exit"]:
        return not (len(words) == 2 and words[1].isdigit() and int(words[1]) != 0)
    return words[:1] == ["exec"]


def line_commands(line: str) -> list[LineCommand]:
    """Every simple command of one expanded recipe line, in order, outside function
    bodies. Raises UnreadableRecipe on an unterminated quote."""
    prefix = re.match(r"[@+\-\s]*", line).group()
    tokens = _shell_tokens(line[len(prefix) :])
    found: list[LineCommand] = []
    # "(" is a subshell, "$(" a substitution or a negated subshell, "f" a function body.
    opened: list[str] = []
    cwd, ended = [ROOT], [False]
    start, function_at = 0, None
    for index in range(len(tokens) + 1):
        if index < len(tokens) and not tokens[index][1]:
            continue
        operator = tokens[index][0] if index < len(tokens) else None
        words = [token for token, _ in tokens[start:index]]
        if function_at is not None and operator == ")" and not words:
            start = index + 1  # the `()` of a definition; its `{` comes next
            continue
        negated = False
        while words:
            if words[0] in _OPENERS:
                word = words.pop(0)
                opened.append("f" if word == "{" and function_at is not None else word)
                if word in ("for", "case"):
                    words = []
            elif words[0] in _CLOSERS:
                words.pop(0)
                if opened:
                    opened.pop()
            elif words[0] in _BETWEEN:
                words.pop(0)
            elif words[0] == "!":
                words.pop(0)
                negated = True
            else:
                break
            function_at = None
        defines = operator == "(" and len(words) == 1 and tokens[index + 1 : index + 2]
        if defines and defines[0] == (")", True) and not words[0].endswith("$"):
            function_at = index
            start = index + 1
            continue
        env = []
        while words and _ASSIGNMENT.match(words[0]):
            env.append(_ASSIGNMENT.match(words.pop(0)).groups())
        if words and "f" not in opened:
            grouped = [o for o in opened if o != "("]
            if grouped:
                refusal = (
                    "it stands in an if, a loop, a case, a { } group, or a $( ), which may not "
                    "run it or may hide its failure"
                )
            elif negated or "-" in prefix or not _failure_fails_the_line(tokens, start, index):
                refusal = "its failure does not fail the recipe"
            elif any(ended):
                refusal = "the shell may have ended well ahead of it (exit or exec)"
            else:
                refusal = None
            found.append(LineCommand(tuple(words), tuple(env), cwd[-1], refusal))
            if words[0] == "cd" and len(words) > 1:
                cwd[-1] = (
                    UNREAD if grouped else posixpath.normpath(posixpath.join(cwd[-1], words[1]))
                )
            if _may_end_the_shell_well(words):
                ended[-1] = True
        if operator == "(":
            opened.append("$(" if negated or _substitutes(tokens, index) else "(")
            cwd.append(cwd[-1])
            ended.append(False)
        elif operator == ")" and opened and opened[-1] in ("(", "$("):
            opened.pop()
            cwd.pop()
            ended.pop()
        start = index + 1
    return found


def _substitutes(tokens, index: int) -> bool:
    """Whether the `(` at `index` follows a `$`, `<`, or `>`: its commands' status is
    not the line's."""
    before, is_operator = tokens[index - 1] if index else ("", False)
    return not is_operator and before[-1:] in ("$", "<", ">")


# --- A test command -------------------------------------------------------------------


@dataclass(frozen=True)
class PytestRun:
    """One pytest command: what it selects, by path and by mark. Paths are relative to
    the repository root."""

    via: tuple[str, ...]
    paths: tuple[str, ...]
    ignored: tuple[str, ...] = ()
    ignored_globs: tuple[str, ...] = ()
    deselected: tuple[str, ...] = ()
    marks: str = ""


@dataclass(frozen=True)
class VitestRun:
    """One whole vitest run, of every test file under `directory`."""

    via: tuple[str, ...]
    directory: str


@dataclass(frozen=True)
class Refused:
    """A command that looks like a test run or a sub-make and is not counted."""

    via: tuple[str, ...]
    command: str
    reason: str


# Options that change neither which files run nor whether a failure is told.
_HARMLESS_PYTEST = re.compile(
    r"-[vqxsl]+|-r[A-Za-z]+|-W.+|-pno:.+|--strict-markers|--strict-config|--no-cov"
    r"|--(?:tb|durations|durations-min|maxfail|color|timeout|cov|cov-report|junitxml|junit-xml)=.+"
)
_HARMLESS_PYTEST_WITH_VALUE = {
    "--tb",
    "--durations",
    "--durations-min",
    "--maxfail",
    "--color",
    "--timeout",
    "--cov-report",
    "-W",
}
_NARROWING = {"--ignore": "ignored", "--ignore-glob": "ignored_globs", "--deselect": "deselected"}
_HARMLESS_VITEST = re.compile(
    r"run|--run|--coverage(?:\.[a-zA-Z.]+)?(?:=.+)?|--reporter=.+|--silent"
)
_UV_RUN_OPTIONS = {"--frozen", "--locked", "--no-sync"}


def _from_root(cwd: str, path: str) -> str:
    """A command's path argument as a path from the repository root; "." is the root."""
    return posixpath.relpath(posixpath.join(cwd, path), ROOT)


def _read_pytest(arguments: tuple[str, ...], cwd: str, via) -> PytestRun | str:
    """The run, or the reason it is not read."""
    found: dict[str, list[str]] = {name: [] for name in ("paths", *_NARROWING.values())}
    marks: list[str] = []
    rest = list(arguments)
    while rest:
        argument = rest.pop(0)
        option, equals, value = argument.partition("=")
        if UNREAD in argument:
            return f"an argument could not be read: {argument!r}"
        if option in _NARROWING and (equals or rest):
            value = value if equals else rest.pop(0)
            kind = _NARROWING[option]
            if kind == "ignored_globs":
                value = posixpath.normpath(posixpath.join(cwd, value))
            elif kind == "deselected":
                path, colons, test = value.partition("::")
                value = posixpath.normpath(posixpath.join(cwd, path)) + colons + test
                value = value.removeprefix(f"{ROOT}/")
            else:
                value = _from_root(cwd, value)
            found[kind].append(value)
        elif argument == "-m" and rest:
            marks.append(rest.pop(0))
        elif argument.startswith("-m") and len(argument) > 2:
            marks.append(argument[2:])
        elif argument == "-p" and rest[:1] and rest[0].startswith("no:"):
            rest.pop(0)
        elif argument in _HARMLESS_PYTEST_WITH_VALUE and rest:
            rest.pop(0)
        elif _HARMLESS_PYTEST.fullmatch(argument):
            continue
        elif argument.startswith("-") or not re.fullmatch(r"[\w./-]+", argument):
            return f"an argument that may narrow the run is not read: {argument!r}"
        else:
            found["paths"].append(_from_root(cwd, argument))
    if not found["paths"]:
        return "it names no path, so what it runs depends on a setting"
    if any(UNREAD in mark for mark in marks):
        return "its mark expression could not be read"
    # pytest keeps the last -m it is given.
    return PytestRun(
        via=via,
        marks=marks[-1] if marks else "",
        **{name: tuple(values) for name, values in found.items()},
    )


def _vitest_arguments(words: tuple[str, ...], package_json: str | None) -> list[str] | str | None:
    """vitest's arguments for a command that runs it, a reason when they cannot be
    read, or None for another command."""
    if words[:2] == ("npx", "vitest"):
        return list(words[2:])
    for runner in (("npm", "test"), ("npm", "t"), ("npm", "run", "test")):
        if words[: len(runner)] == runner:
            rest = list(words[len(runner) :])
            script = json.loads(package_json or "{}").get("scripts", {}).get("test", "")
            if not re.fullmatch(r"vitest(?: [\w./:=-]+)*", script):
                return f"package.json's test script is not one plain vitest command: {script!r}"
            return shlex.split(script)[1:] + (rest[1:] if rest[:1] == ["--"] else rest)
    return None


def _unwrapped(words: tuple[str, ...]) -> tuple[str, ...]:
    """The command behind `exec` and behind the suite bound script."""
    if words[:1] == ("exec",):
        words = words[1:]
    if words[:3] == ("python3", "-I", BOUND_SCRIPT) and "--" in words:
        words = words[words.index("--") + 1 :]
    if words[:2] == ("uv", "run"):
        rest = list(words[2:])
        while rest and rest[0] in _UV_RUN_OPTIONS:
            rest.pop(0)
        words = ("uv", "run", *rest)
    return words


def _looks_like_a_test_run(words: tuple[str, ...]) -> bool:
    return words[:1] != ("echo",) and (
        any(posixpath.basename(w) in ("pytest", "py.test", "vitest") for w in words)
        or words[:2] in (("npm", "test"), ("npm", "t"))
        or words[:3] == ("npm", "run", "test")
    )


def _read_test_run(
    command: LineCommand, words: tuple[str, ...], files: dict[str, str], via: tuple[str, ...]
) -> PytestRun | VitestRun | str | None:
    """The run a command makes, the reason it does not count, or None when it starts no
    test runner."""
    if not _looks_like_a_test_run(words):
        return None
    names = {name for name, _ in command.env}
    invocation = _pytest_invocation(ShellCommand(words, command.env, command.cwd, True, False))
    vitest = _vitest_arguments(words, files.get(_from_root(command.cwd, "package.json")))
    if invocation is not None:
        names |= invocation[2]
        run = _read_pytest(invocation[1], command.cwd, via)
    elif isinstance(vitest, list):
        other = [word for word in vitest if not _HARMLESS_VITEST.fullmatch(word)]
        if other:
            run = f"an argument that may narrow the run is not read: {other[0]!r}"
        elif not {"run", "--run"} & set(vitest):
            run = "vitest is not told to run once"
        else:
            run = VitestRun(via, _from_root(command.cwd, "."))
    else:
        run = vitest or "the way it starts the runner is not read"
    if command.refusal:
        return command.refusal
    if names & _REACHES_EVERY_PYTEST:
        return f"{' and '.join(sorted(names & _REACHES_EVERY_PYTEST))} is set on the command"
    if UNREAD in command.cwd:
        return "the directory it runs in could not be read"
    return run


# --- The walk -------------------------------------------------------------------------


@dataclass
class Phases:
    """What a goal runs."""

    pytest: list[PytestRun] = field(default_factory=list)
    vitest: list[VitestRun] = field(default_factory=list)
    refused: list[Refused] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _sub_make(words: tuple[str, ...]) -> tuple[list[str], list[tuple[str, str]], str | None]:
    """(targets, variables, why the call is not followed) of a make command's words."""
    targets, variables = [], []
    for word in words[1:]:
        assignment = _ASSIGNMENT.match(word)
        if assignment:
            variables.append(assignment.groups())
        elif _HARMLESS_MAKE_OPTION.fullmatch(word) or _MAKE_OPTION.fullmatch(word):
            continue
        elif _MAKE_TARGET_WORD.fullmatch(word) and UNREAD not in word:
            targets.append(word)
        else:
            return [], [], f"a make argument that may keep a target from running: {word!r}"
    if not targets:
        return [], [], "the sub-make names no target"
    blocked = [n for n, _ in variables if n in _REACHES_EVERY_RECIPE | _MAKE_ENVIRONMENT]
    return targets, variables, f"{blocked[0]} is set on the sub-make" if blocked else None


def read_phases(makefile_text: str, goal: str, files: dict | None = None) -> Phases:
    """Every test run `make GOAL` reaches. `files` maps a tracked path to its text (only
    a package.json is read) and says which names of targets are also paths."""
    files = files or {}
    found = Phases()
    visited = set()

    def visit(target: str, overrides: tuple[tuple[str, str], ...], via: tuple[str, ...]) -> None:
        if (target, overrides) in visited:
            return
        visited.add((target, overrides))
        makefile = read_makefile(makefile_text, overrides)
        found.problems.extend(p for p in makefile.problems if p not in found.problems)
        via = (*via, target)

        def refuse(words, reason: str) -> None:
            found.refused.append(Refused(via, " ".join(words), reason))

        rule = makefile.rules.get(target)
        if rule is None:
            return refuse((target,), "the Makefile has no rule that names this target")
        if any(_target_matches(pattern, target) for pattern in makefile.target_specific):
            return refuse((target,), "the target has a variable of its own, which is not read")
        if target not in makefile.phony and any(f.split("/")[0] == target for f in files):
            return refuse((target,), "a file has the target's name and .PHONY does not name it")
        for prerequisite in rule.prerequisites:
            if prerequisite in makefile.rules:
                visit(prerequisite, overrides, via)
        for raw in rule.recipe:
            line = makefile.expand(raw, {"@": target})
            try:
                commands = line_commands(line)
            except UnreadableRecipe as error:
                found.problems.append(f"{target}: a recipe line cannot be read ({error})")
                continue
            for command in commands:
                words = _unwrapped(command.words)
                if words[:1] and words[0] in _MAKE_WORDS:
                    targets, variables, reason = _sub_make(words)
                    if _MAKE_ENVIRONMENT & {name for name, _ in command.env}:
                        reason = "make's own flags are set on the command"
                    reason = command.refusal or reason
                    if reason:
                        refuse(words, reason)
                        continue
                    merged = tuple(sorted({**dict(overrides), **dict(variables)}.items()))
                    for name in targets:
                        visit(name, merged, via)
                    continue
                run = _read_test_run(command, words, files, via)
                if isinstance(run, PytestRun):
                    found.pytest.append(run)
                elif isinstance(run, VitestRun):
                    found.vitest.append(run)
                elif run:
                    refuse(words, run)

    visit(goal, (), ())
    return found
