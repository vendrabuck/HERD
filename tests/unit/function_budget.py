"""The size of every product function, and the budget no function may outgrow.

`tests/unit/test_function_budget.py` fails on what `judge` finds here, and
`make function-budget` runs `lower`. Standard library only (`ast`, `tokenize`).

The invariant. A product function within the limit stays within it. A function over
the limit is listed in `function_budget.txt` with its present numbers: it may shrink
and never grow, in either number, and after a shrink the guard fails until the file
holds the smaller numbers, so the gain is kept.

What is scanned. Every `def` and `async def` (methods and nested functions too) in every
`*.py` under `services/*/app/`, `services/common/herd_common/`, and `drivers/`. Not
scanned: tests, migrations, and the Python outside those directories (`seedtools/`,
`scripts/`, `infra/`). There is no exemption for generated code: none exists there.

Lines. The lines of the file, decorators included, that hold code. Not counted: a blank
line, a line of comment only, and a docstring (of a nested function or class too). A string,
an f-string, and a table of constants count as the one line they start on; a table is a
list, tuple, set, or dict whose keys and items are literals, `NAME`, `name.NAME`, or such
tables. A nested function counts in the function that holds it, and is judged on its own
as well.

The layout of a file is not anyone's choice here: CI runs `ruff format --check`, and ruff
refuses a line over 100 columns. Three things still move a number with no change of logic:
a trailing comma, which makes ruff split a list that would fit; a longer name, when a line
no longer fits; and a move into or out of a class, which changes the room for every line.
If such a change must land, give the entry a reason. A new line length or a ruff release
with a new style is a new recording of the whole file.

Complexity. 1, plus one for each `if`, `elif`, conditional expression, `for`, `while`,
`except`, `assert`, comprehension `for`, comprehension `if`, `and` or `or` beyond the
first operand, `case` other than a bare `case _` or `case name`, and `case` guard.
Nested functions and lambdas count in the function that holds them. Not counted: `with`,
`try`, `else`, `finally`, `break`, `return`, and a lambda itself.

Which entry is whose. An entry names a path and a qualified name (`Class.method`,
`outer.<locals>.inner`). Entries and functions are paired in three passes, and what one
pass pairs the next does not see:

1. the same path and qualified name. Several functions may share both (branches of an
   `if`, a property and its setter, overloads): largest with largest;
2. the old place is gone: an over-limit function with the same last name anywhere in the
   scanned tree, largest with largest. This is a move, or a rename of its class or module;
3. the old name is gone too: an over-limit function in the same file with exactly the
   recorded numbers. This is a rename.

An entry nothing pairs with is stale and must go, and so is a second line for a function
that has one. An over-limit function nothing pairs
with is new, also when it holds the body of a listed function that is still there.

The file. One line for each function, sorted, with a blank line between, so that two
branches that change the numbers of neighboring entries merge without a conflict:

    <path>::<qualified name> <lines> <complexity> <mark>
    <path>::<qualified name> <lines> <complexity> raised to <lines> <complexity>: <reason>

The mark is a checksum of the text before it, written by `lower`, which never writes a
larger number. So numbers typed by hand have no valid mark, and need the second form: a
reason of three words or more, which repeats the numbers so that an old reason cannot
carry a new raise. A listed function that cannot be kept in budget, and a new function
that must be over the limit, both go in that way.

What this cannot see: code outside any function (a module or class body); whether a
reason is a good one; a mark computed on purpose for a larger number, or a file recorded
afresh (both show as a larger number in the diff); a new function that takes the last
name of a listed one deleted in the same change (pass 2), or its exact numbers in the
same file (pass 3); branches written without a branch (a dict of functions, `exec`); and
whether the code is clear. Extracting a function moves lines out of one place; this says
nothing about whether it is a good place.
"""

from __future__ import annotations

import ast
import hashlib
import io
import re
import sys
import tokenize
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

MAX_LINES = 100
MAX_COMPLEXITY = 20

REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGET = Path("tests/unit/function_budget.txt")
HEADER = """\
# Product functions over the size limit, with their present lines and complexity.
# They may shrink, never grow. After a shrink, run `make function-budget`.
# How it counts, and how to raise an entry: tests/unit/function_budget.py.
"""


# --- Lines ---------------------------------------------------------------------------

_DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _is_table(node: ast.AST | None) -> bool:
    """A literal, `NAME`, `name.NAME`, or a display of nothing else."""
    if isinstance(node, ast.Name):
        return node.id.isupper()
    if isinstance(node, ast.Attribute):
        return node.attr.isupper() and isinstance(node.value, ast.Name)
    if isinstance(node, ast.UnaryOp):
        return _is_table(node.operand)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_table(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(_is_table(item) for item in [*node.keys, *node.values])
    return isinstance(node, ast.Constant)


def _code_lines(source: bytes, tree: ast.Module) -> list[int]:
    """The numbers of the lines that hold code, in order."""
    tokens = tokenize.tokenize(io.BytesIO(source).readline)
    empty = (tokenize.COMMENT, tokenize.NL)
    lines = {token.start[0] for token in tokens if token.type not in empty}
    for node in ast.walk(tree):
        if isinstance(node, _DOCUMENTED) and ast.get_docstring(node, clean=False) is not None:
            text = node.body[0]
            lines.difference_update(range(text.lineno, text.end_lineno + 1))
        elif isinstance(node, ast.JoinedStr) or _is_table(node):
            lines.difference_update(range(node.lineno + 1, node.end_lineno + 1))
    return sorted(lines)


def _line_count(function: ast.FunctionDef | ast.AsyncFunctionDef, code: list[int]) -> int:
    first = min([function.lineno, *(item.lineno for item in function.decorator_list)])
    return bisect_right(code, function.end_lineno) - bisect_left(code, first)


# --- Complexity ----------------------------------------------------------------------

_DECISIONS = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.Assert)


def _decisions(node: ast.AST) -> int:
    if isinstance(node, _DECISIONS):
        return 1
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    if isinstance(node, ast.match_case):
        catches_all = isinstance(node.pattern, ast.MatchAs) and node.pattern.pattern is None
        return (not catches_all) + (node.guard is not None)
    return 0


# --- The functions of the tree -------------------------------------------------------


@dataclass(frozen=True, order=True)
class Size:
    lines: int
    complexity: int

    def fits(self, other: Size) -> bool:
        return self.lines <= other.lines and self.complexity <= other.complexity

    def __str__(self) -> str:
        return f"{self.lines} lines, complexity {self.complexity}"


@dataclass(frozen=True, order=True)
class Function:
    path: str
    name: str
    size: Size

    @property
    def last_name(self) -> str:
        return self.name.rpartition(".")[2]

    @property
    def key(self) -> str:
        return f"{self.path}::{self.name}"


def functions_of(source: bytes, path: str) -> list[Function]:
    found = []
    tree = ast.parse(source, filename=path)
    code = _code_lines(source, tree)

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                complexity = 1 + sum(_decisions(item) for item in ast.walk(child))
                size = Size(_line_count(child, code), complexity)
                found.append(Function(path, prefix + child.name, size))
                visit(child, f"{prefix}{child.name}.<locals>.")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return found


def product_files(root: Path) -> list[Path]:
    places = [*root.glob("services/*/app"), root / "services/common/herd_common", root / "drivers"]
    return sorted(file for place in places for file in place.rglob("*.py"))


def product_functions(root: Path) -> list[Function]:
    return [
        function
        for file in product_files(root)
        for function in functions_of(file.read_bytes(), file.relative_to(root).as_posix())
    ]


# --- The budget file -----------------------------------------------------------------

_LINE = re.compile(
    r"(?P<path>\S+\.py)::(?P<name>\S+) (?P<lines>\d+) (?P<complexity>\d+) "
    r"(?:(?P<mark>[0-9a-f]{8})|raised to (?P<to>\d+ \d+): (?P<reason>\S+(?: +\S+){2,}))"
)


@dataclass(frozen=True, order=True)
class Entry(Function):
    text: str  # the line as written
    reason: str  # empty for a line that carries a mark
    vouched: bool  # its mark is valid, or its reason is for these very numbers


def _marked(function: Function) -> str:
    size = function.size
    text = f"{function.key} {size.lines} {size.complexity}"
    return f"{text} {hashlib.sha256(text.encode()).hexdigest()[:8]}"


def _raised(function: Function, reason: str) -> str:
    numbers = f"{function.size.lines} {function.size.complexity}"
    return f"{function.key} {numbers} raised to {numbers}: {reason}"


def read_budget(text: str) -> tuple[list[Entry], list[str]]:
    """The entries, and each line that is not one."""
    entries, malformed = [], []
    for line in map(str.rstrip, text.splitlines()):
        if not line or line.startswith("#"):
            continue
        match = _LINE.fullmatch(line)
        if match is None:
            malformed.append(line)
            continue
        size = Size(int(match["lines"]), int(match["complexity"]))
        function = Function(match["path"], match["name"], size)
        if match["mark"]:
            vouched = line == _marked(function)
        else:
            vouched = match["to"] == f"{size.lines} {size.complexity}"
        entries.append(
            Entry(function.path, function.name, size, line, match["reason"] or "", vouched)
        )
    return entries, malformed


def write_budget(lines: list[str]) -> str:
    return HEADER + "".join(f"\n{line}\n" for line in sorted(lines))


# --- The judgment --------------------------------------------------------------------


@dataclass
class Pairing:
    pairs: list[tuple[Entry, Function]]
    stale: list[Entry]
    new: list[Function]


def pair(entries: list[Entry], functions: list[Function], limit: Size) -> Pairing:
    """Whose entry is whose: the three passes of the module docstring."""
    pairs: list[tuple[Entry, Function]] = []

    def one_pass(entries, functions, same):
        waiting = defaultdict(list)
        for function in sorted(functions, key=lambda item: (item.size, item.key), reverse=True):
            waiting[same(function)].append(function)
        unpaired = []
        for entry in sorted(entries, key=lambda item: (item.size, item.key), reverse=True):
            if waiting[same(entry)]:
                pairs.append((entry, waiting[same(entry)].pop(0)))
            else:
                unpaired.append(entry)
        return unpaired, [function for group in waiting.values() for function in group]

    left, rest = one_pass(entries, functions, lambda item: item.key)
    present = {function.key for function in functions}
    second_lines = [entry for entry in left if entry.key in present]
    stale = [entry for entry in left if entry.key not in present]
    over = [function for function in rest if not function.size.fits(limit)]
    stale, over = one_pass(stale, over, lambda item: item.last_name)
    stale, over = one_pass(stale, over, lambda item: (item.path, item.size))
    return Pairing(pairs, sorted(stale + second_lines), sorted(over))


def judge(functions: list[Function], budget: str, limit: Size | None = None) -> list[str]:
    """Every way the tree and the budget file disagree, each with what to do about it."""
    limit = limit or Size(MAX_LINES, MAX_COMPLEXITY)
    entries, malformed = read_budget(budget)
    paired = pair(entries, functions, limit)
    problems = [
        f"This line of {BUDGET} is not an entry (a merge conflict left half resolved, or a "
        "raise with no reason, or one of fewer than three words). The two forms are in "
        f"tests/unit/function_budget.py: {line}"
        for line in malformed
    ]
    problems += [
        f"{entry.key}: its numbers in {BUDGET} were changed by hand with no reason for them. "
        "To lower an entry, put its old line back and run `make function-budget`. To raise "
        f"it, write the reason in the same line: {_raised(entry, '<reason>')}"
        for entry in entries
        if not entry.vouched
    ]
    if [entry.text for entry in entries] != sorted(entry.text for entry in entries):
        problems.append(f"{BUDGET} is not sorted: run `make function-budget`.")
    for entry, function in paired.pairs:
        if not function.size.fits(entry.size):
            problems.append(
                f"{function.key} grew: {function.size}; its budget is {entry.size}. Extract a "
                "function first, in a commit that changes no behavior, then make your change. "
                "If it must grow, replace its line with this one and say why, for the "
                f"reviewer: {_raised(function, '<reason>')}"
            )
        elif function.size.fits(limit):
            problems.append(
                f"{function.key} is within the limit now ({function.size}): run "
                "`make function-budget`, which takes it off the list, and commit the file."
            )
        elif function.size != entry.size:
            problems.append(
                f"{function.key} shrank from {entry.size} to {function.size}: run "
                "`make function-budget` to keep the gain, and commit the file."
            )
    problems += [
        f"{entry.key} is listed in {BUDGET} and is gone, or has another line: run "
        "`make function-budget`, which removes this one, and commit the file. If you renamed the "
        "function and changed it too, give its new name the line shown for it as over the limit."
        for entry in paired.stale
    ]
    problems += [
        f"{function.key} is over the limit: {function.size}; the limit is {limit}. Split it. "
        f"If it must be this large, add this line to {BUDGET} and say why, for the reviewer: "
        f"{_raised(function, '<reason>')}"
        for function in paired.new
    ]
    return problems


def lower(functions: list[Function], budget: str, limit: Size | None = None) -> str:
    """The budget with every gain recorded. No number in it is larger than it was."""
    limit = limit or Size(MAX_LINES, MAX_COMPLEXITY)
    entries, _ = read_budget(budget)
    paired = pair(entries, functions, limit)
    lines = []
    for entry, function in paired.pairs:
        if not entry.vouched or not function.size.fits(entry.size):
            lines.append(entry.text)
        elif function.size == entry.size and entry.reason:
            lines.append(_raised(function, entry.reason))
        elif not function.size.fits(limit):
            lines.append(_marked(function))
    return write_budget(lines)


def record(functions: list[Function], limit: Size | None = None) -> str:
    limit = limit or Size(MAX_LINES, MAX_COMPLEXITY)
    return write_budget([_marked(item) for item in functions if not item.size.fits(limit)])


def main(arguments: list[str], root: Path = REPO_ROOT) -> int:
    """`lower`: record what shrank, then print what is left to do. `record`: write a new
    file, for a change of the limits only; it refuses while one exists."""
    path = root / BUDGET
    if arguments not in (["lower"], ["record"]):
        print("usage: function_budget.py lower | record", file=sys.stderr)
        return 2
    functions = product_functions(root)
    if arguments == ["record"]:
        if path.exists():
            print(f"{BUDGET} exists; `record` writes a new one only.", file=sys.stderr)
            return 1
        path.write_text(record(functions), encoding="utf-8")
        return 0
    before = path.read_text(encoding="utf-8")
    if malformed := read_budget(before)[1]:
        print(f"{BUDGET} is unchanged; these lines are not entries:", *malformed, sep="\n")
        return 1
    after = lower(functions, before)
    if after != before:
        path.write_text(after, encoding="utf-8")
    print(f"{BUDGET} is {'unchanged' if after == before else 'updated: commit it'}.")
    problems = judge(functions, after)
    print(*problems, sep="\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
