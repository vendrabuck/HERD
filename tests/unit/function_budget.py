"""The size of every product function, and the budget no function may outgrow.

`tests/unit/test_function_budget.py` fails on what `judge` finds here, and
`make function-budget` runs `lower`. Standard library only (`ast`).

The invariant. A product function within the limit stays within it. A function over
the limit is listed in `function_budget.txt` with its present numbers: it may shrink
and never grow, in either number, and after a shrink the guard fails until the file
holds the smaller numbers, so the gain is kept.

What is scanned. Every `def` and `async def` (methods and nested functions too) in every
`*.py` under `services/*/app/`, `services/common/herd_common/`, and `drivers/`. Not
scanned: tests, migrations, and the Python outside those directories (`seedtools/`,
`scripts/`, `infra/`). There is no exemption for generated code: none exists there.

Lines. The number is the code lines the function takes when laid out at WIDTH columns,
computed from its syntax tree and never read from the file. Comments, blank lines,
quotes, redundant parentheses, and trailing commas are not in the tree, so a reformat
does not change it. The layout:

- each statement and each `else`, `except`, `finally`, `case`, and decorator is one line,
  more when it does not fit; `elif` is not a deeper level; a docstring is none;
- a call, a display, a comprehension, or a parameter list that does not fit takes its
  opening line, its contents (one line if they fit there, else each item in turn by this
  rule), and its closing line; a dict key shares its value's line, and a default its
  parameter's. Any other expression that does not fit takes the lines of its parts, and
  a parenthesis line above and below when it stands in the statement itself;
- a table of constants is one line however long: a list, tuple, set, or dict whose keys
  and items are literals, upper-case names, or such tables. So is a string or an f-string;
- a function is laid out as if it stood at the left margin, and its own name takes no
  width, so moving or renaming it changes nothing. A nested function counts in the
  function that holds it, and is judged on its own as well.

Widths are estimated from the tree, so the number is close to what an editor shows, not
equal to it: text counts one line here and several there.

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

An entry nothing pairs with is stale and must go. An over-limit function nothing pairs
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
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

MAX_LINES = 100
MAX_COMPLEXITY = 20

WIDTH = 100  # ruff's line-length in pyproject.toml
INDENT = 4
REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGET = Path("tests/unit/function_budget.txt")
HEADER = """\
# Product functions over the size limit, with their present lines and complexity.
# They may shrink, never grow. After a shrink, run `make function-budget`.
# How it counts, and how to raise an entry: tests/unit/function_budget.py.
"""


# --- Lines ---------------------------------------------------------------------------

_WIDTHLESS = (ast.expr_context, ast.operator, ast.boolop, ast.cmpop, ast.unaryop)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_BLOCKS = ("body", "handlers", "cases", "orelse", "finalbody")


def _width(node: ast.AST) -> int:
    """About how many columns the node takes on one line."""
    if isinstance(node, ast.Constant):
        text = isinstance(node.value, (str, bytes))
        return len(node.value) + 2 if text else len(repr(node.value))
    gap = 1 if isinstance(node, (ast.Attribute, ast.keyword)) else 2
    total = 0
    for _, value in ast.iter_fields(node):
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str):
                total += len(item)
            elif isinstance(item, ast.AST) and not isinstance(item, _WIDTHLESS):
                total += _width(item) + gap
    return total


def _is_table(node: ast.AST | None) -> bool:
    """A literal, an upper-case name, or a display of nothing else."""
    if isinstance(node, ast.Name):
        return node.id.isupper()
    if isinstance(node, ast.Attribute):
        return node.attr.isupper()
    if isinstance(node, ast.UnaryOp):
        return _is_table(node.operand)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_table(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(_is_table(item) for item in [*node.keys, *node.values])
    return isinstance(node, ast.Constant)


def _contents(node: ast.AST) -> tuple[ast.AST | None, list[ast.AST], bool]:
    """What stands before the node's bracket, what it holds, and whether it has one."""
    if isinstance(node, ast.Call):
        return node.func, [*node.args, *node.keywords], True
    if isinstance(node, ast.Subscript):
        return node.value, [node.slice], True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None, node.elts, True
    if isinstance(node, ast.Dict):
        return None, node.values, True
    if isinstance(node, ast.arguments):
        stars = [arg for arg in (node.vararg, node.kwarg) if arg]
        return None, [*node.posonlyargs, *node.args, *node.kwonlyargs, *stars], True
    kinds = (ast.expr, ast.keyword, ast.comprehension)
    parts = [child for child in ast.iter_child_nodes(node) if isinstance(child, kinds)]
    return None, parts, isinstance(node, _COMPREHENSIONS)


def _layout(node: ast.AST, room: int, taken: int = 0, in_statement: bool = False) -> int:
    """Lines the node takes in `room` columns, `taken` of them used on its first line."""
    if taken + _width(node) <= room or _is_table(node) or isinstance(node, ast.JoinedStr):
        return 1
    head, parts, bracketed = _contents(node)
    if not bracketed:
        if len(parts) < 2:
            return _layout(parts[0], room, taken, in_statement) if parts else 1
        if not in_statement:
            return sum(_layout(part, room) for part in parts)
    opening = _layout(head, room, taken) if head else 1
    if not parts:
        return opening
    inner = room - INDENT
    if sum(_width(part) + 2 for part in parts) - 2 <= inner:
        return opening + 2
    return opening + sum(_layout(part, inner) for part in parts) + 1


def _import_lines(node: ast.Import | ast.ImportFrom, room: int) -> int:
    names = sum(_width(name) + 2 for name in node.names) - 2
    if names + len(getattr(node, "module", None) or "") + len("from  import ") <= room:
        return 1
    return 3 if names <= room - INDENT else len(node.names) + 2


def _statement_lines(node: ast.AST, depth: int) -> int:
    """Lines of a statement (or an `except` or `case` clause) and everything under it."""
    room = WIDTH - INDENT * depth
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return _import_lines(node, room)
    parts: list[ast.AST] = []
    total = 1
    for field, value in ast.iter_fields(node):
        items = value if isinstance(value, list) else [value]
        if field == "decorator_list":
            total += sum(_layout(item, room) for item in items)
        elif field not in _BLOCKS:
            kinds = (ast.expr, ast.arguments, ast.withitem, ast.keyword)
            parts += [item for item in items if isinstance(item, kinds)]
    widths = [_width(part) + 2 for part in parts]
    header = sum(widths) + INDENT
    if header > room:
        for part, width in zip(parts, widths, strict=True):
            is_target = isinstance(getattr(part, "ctx", None), ast.Store)  # its value splits first
            taken = 0 if is_target else header - width
            total += _layout(part, room, taken, in_statement=True) - 1
    return total + _block_lines(node, depth)


def _block_lines(node: ast.AST, depth: int) -> int:
    body = getattr(node, "body", [])
    if isinstance(node, _DEFS) and ast.get_docstring(node, clean=False) is not None:
        body = body[1:]
    clauses = [*getattr(node, "handlers", []), *getattr(node, "cases", [])]
    clause_depth = depth + 1 if isinstance(node, ast.Match) else depth
    total = sum(_statement_lines(item, depth + 1) for item in body)
    total += sum(_statement_lines(item, clause_depth) for item in clauses)
    orelse = getattr(node, "orelse", [])
    if isinstance(node, ast.If) and len(orelse) == 1 and isinstance(orelse[0], ast.If):
        return total + _statement_lines(orelse[0], depth)
    for block in (orelse, getattr(node, "finalbody", [])):
        if block:
            total += 1 + sum(_statement_lines(item, depth + 1) for item in block)
    return total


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


def functions_of(source: str | bytes, path: str) -> list[Function]:
    found = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                complexity = 1 + sum(_decisions(item) for item in ast.walk(child))
                size = Size(_statement_lines(child, 0), complexity)
                found.append(Function(path, prefix + child.name, size))
                visit(child, f"{prefix}{child.name}.<locals>.")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(ast.parse(source, filename=path), "")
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

    stale, rest = one_pass(entries, functions, lambda item: item.key)
    over = [function for function in rest if not function.size.fits(limit)]
    stale, over = one_pass(stale, over, lambda item: item.last_name)
    stale, over = one_pass(stale, over, lambda item: (item.path, item.size))
    return Pairing(pairs, sorted(stale), sorted(over))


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
        f"{entry.key} is listed in {BUDGET} and is gone: run `make function-budget`, which "
        "removes the line, and commit the file. If you renamed the function and changed it "
        "too, give its new name the line shown for it as over the limit."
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
