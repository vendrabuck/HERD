"""No product function outgrows its budget: the ratchet of tests/unit/function_budget.py.

That module's docstring states what is scanned, how lines and complexity are counted,
whose entry is whose after a move or a rename, the budget file's two line forms, and what
the guard cannot see. This one holds:

- the guard: the real tree and `function_budget.txt` agree, and every service, the shared
  package, and the drivers are scanned;
- its cases, each a small tree and a budget file judged by the same code: the changes it
  must refuse, with what the message tells the reader to do, and the changes it must
  pass. They use a limit of 6 lines and complexity 3 so that a case fits on the screen;
  one test pins the real limits;
- the two counts on source written out here;
- `lower` and `record`, directly and through `make function-budget`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit import function_budget as fb
from tests.unit.function_budget import Size

REPO_ROOT = Path(__file__).resolve().parents[2]
LIMIT = Size(6, 3)
A = "services/x/app/a.py"
B = "services/x/app/b.py"


# --- The guard ------------------------------------------------------------------------


def test_every_product_function_is_within_the_limit_or_its_budget():
    budget = (REPO_ROOT / fb.BUDGET).read_text(encoding="utf-8")
    problems = fb.judge(fb.product_functions(REPO_ROOT), budget)
    assert not problems, "\n\n" + "\n\n".join(problems)


def test_every_service_the_shared_package_and_the_drivers_are_scanned():
    scanned = {file.relative_to(REPO_ROOT).parts[:3] for file in fb.product_files(REPO_ROOT)}
    services = {file.parent.name for file in REPO_ROOT.glob("services/*/pyproject.toml")}
    assert len(services) > 10
    for service in services - {"common"}:
        assert ("services", service, "app") in scanned
    assert ("services", "common", "herd_common") in scanned
    drivers = {file.parent.name for file in REPO_ROOT.glob("drivers/*/driver.py")}
    assert drivers and all(("drivers", name, "driver.py") in scanned for name in drivers)


# --- Its cases ------------------------------------------------------------------------


def _function(lines: int, name: str = "f") -> str:
    """A function of that many lines and complexity 1."""
    return f"def {name}():\n" + "    work()\n" * (lines - 1)


def _branches(complexity: int, name: str = "f", calls: int = 0) -> str:
    """A function of that complexity on 2 lines, plus `calls`."""
    test = " or ".join("abcdefgh"[:complexity])
    return f"def {name}():\n    return {test}\n" + "    work()\n" * calls


def _functions(tree: dict[str, str]) -> list[fb.Function]:
    return [
        item for path, source in tree.items() for item in fb.functions_of(source.encode(), path)
    ]


def _budget(tree: dict[str, str]) -> str:
    return fb.record(_functions(tree), LIMIT)


def _judge(tree: dict[str, str], budget: str) -> list[str]:
    return fb.judge(_functions(tree), budget, LIMIT)


BEFORE = {A: _function(10)}
IN_CLASS = "class C:\n    def f(self):\n" + "        work()\n" * 9


@pytest.mark.parametrize(
    ("before", "after", "says"),
    [
        pytest.param({}, {A: _function(7)}, [f"{A}::f is over the limit: 7 lines"], id="new-lines"),
        pytest.param(
            {}, {A: _branches(4)}, [f"{A}::f is over the limit: 2 lines, complexity 4"], id="new-cc"
        ),
        pytest.param(
            {A: _function(6)}, {A: _function(7)}, [f"{A}::f is over the limit"], id="crossed"
        ),
        pytest.param(BEFORE, {A: _function(11)}, [f"{A}::f grew: 11 lines"], id="grew-one-line"),
        pytest.param(
            {A: _branches(5)},
            {A: _branches(6)},
            [f"{A}::f grew: 2 lines, complexity 6; its budget is 2 lines, complexity 5"],
            id="grew-one-branch",
        ),
        pytest.param(
            {A: _branches(5)},
            {A: _branches(5, calls=1)},
            [f"{A}::f grew: 3 lines, complexity 5"],
            id="listed-for-complexity-grew-in-lines",
        ),
        pytest.param(
            {A: _branches(6)},
            {A: _branches(5, calls=1)},
            [f"{A}::f grew: 3 lines, complexity 5; its budget is 2 lines, complexity 6"],
            id="one-number-down-one-up",
        ),
        pytest.param(
            BEFORE, {A: _function(9)}, [f"{A}::f shrank from 10 lines"], id="shrink-not-recorded"
        ),
        pytest.param(BEFORE, {A: _function(6)}, [f"{A}::f is within the limit now"], id="within"),
        pytest.param(BEFORE, {A: "x = 1\n"}, [f"{A}::f is listed in"], id="gone"),
        pytest.param(
            BEFORE,
            {A: _function(2) + _function(10, "g")},
            [f"{A}::f is within the limit now", f"{A}::g is over the limit"],
            id="body-taken-by-a-new-name",
        ),
        pytest.param(
            BEFORE,
            {A: _function(10), B: _function(10)},
            [f"{B}::f is over the limit"],
            id="copied-with-the-old-place-still-there",
        ),
        pytest.param(BEFORE, {B: _function(11)}, [f"{B}::f grew: 11 lines"], id="moved-and-grew"),
        pytest.param(
            BEFORE,
            {A: _function(11, "g")},
            [f"{A}::f is listed in", f"{A}::g is over the limit"],
            id="renamed-and-grew",
        ),
        pytest.param(
            BEFORE,
            {B: _function(10, "g")},
            [f"{A}::f is listed in", f"{B}::g is over the limit"],
            id="renamed-and-moved",
        ),
        pytest.param(
            {A: _branches(5)},
            {A: _branches(6, "g")},
            [f"{A}::f is listed in", f"{A}::g is over the limit"],
            id="renamed-and-grew-in-complexity",
        ),
        pytest.param(
            {},
            {A: "def f():\n    return join(" + "'some text', call(a),\n" * 20 + ").DONE\n"},
            [f"{A}::f is over the limit"],
            id="a-call-that-ends-in-an-upper-case-name-is-no-constant",
        ),
        pytest.param(
            {},
            {A: "def f():\n    return {" + "call_number_one(a): 'some text',\n" * 20 + "}\n"},
            [f"{A}::f is over the limit"],
            id="a-dict-with-computed-keys-is-no-table",
        ),
        pytest.param(
            {A: _function(10) + _function(8)},
            {A: _function(9) + _function(9)},
            [f"{A}::f shrank from 10", f"{A}::f grew: 9 lines"],
            id="two-of-one-name-do-not-share-a-budget",
        ),
        pytest.param(
            {},
            {A: "def outer():\n" + "    " + _function(7, "inner").replace("\n    ", "\n        ")},
            [f"{A}::outer is over the limit", f"{A}::outer.<locals>.inner is over the limit"],
            id="nested-counts-in-both",
        ),
        pytest.param({}, {A: "async " + _function(7)}, [f"{A}::f is over"], id="async"),
        pytest.param({}, {A: IN_CLASS}, [f"{A}::C.f is over the limit"], id="method"),
        pytest.param({}, {A: "if x:\n" + "    " + _function(7).replace("\n    ", "\n        ")},
            [f"{A}::f is over the limit"], id="under-an-if"),
    ],
)  # fmt: skip
def test_a_change_that_must_fail(before, after, says):
    problems = _judge(after, _budget(before))
    assert len(problems) == len(says), problems
    for problem, start in zip(problems, says, strict=True):
        assert problem.startswith(start)


COMMENTED = '''\
def f():
    """A docstring

    of several lines.
    """

    # A comment.
    work()  # another

''' + "    work()\n" * 8  # fmt: skip


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(BEFORE, BEFORE, id="nothing-changed"),
        pytest.param({}, {A: _function(6) + _branches(3, "g")}, id="new-at-the-limit"),
        pytest.param(BEFORE, {A: COMMENTED}, id="comment-docstring-blank-line"),
        pytest.param(BEFORE, {B: _function(10)}, id="moved-to-another-module"),
        pytest.param(BEFORE, {A: IN_CLASS}, id="moved-into-a-class"),
        pytest.param(BEFORE, {B: IN_CLASS}, id="moved-into-a-class-elsewhere"),
        pytest.param({A: IN_CLASS}, {A: IN_CLASS.replace("C", "D")}, id="its-class-renamed"),
        pytest.param(BEFORE, {A: _function(10, "g" * 70)}, id="renamed"),
        pytest.param(
            {A: _function(10) + _function(8)}, {A: _function(8) + _function(10)}, id="reordered"
        ),
        pytest.param(
            {A: _function(10), B: _function(8)},
            {"services/y/app/p.py": _function(8), "services/y/app/q.py": _function(10)},
            id="two-of-one-name-moved",
        ),
        pytest.param(
            BEFORE, {A: _function(3) + _function(10)}, id="a-small-sibling-of-the-same-name"
        ),
        pytest.param(
            {}, {A: "def f():\n    return {" + "'key': [1, -2, N.MAX],\n" * 90 + "}\n"}, id="table"
        ),
        pytest.param({}, {A: "TABLE = {" + "'key': 'value',\n" * 90 + "}\n"}, id="module-table"),
    ],
)
def test_a_change_that_must_pass(before, after):
    assert _judge(after, _budget(before)) == []


def test_only_product_code_is_scanned(tmp_path):
    outside = [
        "services/x/tests/test_a.py",
        "services/x/conftest.py",
        "services/x/migrations/versions/0001_a.py",
        "services/common/tests/test_b.py",
        "tests/unit/test_c.py",
        "scripts/d.py",
        "seedtools/e.py",
    ]
    inside = ["drivers/d/driver.py", "services/common/herd_common/deep/g.py", A]
    for name in outside + inside:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(_function(101))
    assert [item.path for item in fb.product_functions(tmp_path)] == inside


def test_the_limits_are_100_lines_and_complexity_20():
    # A change of either is the owner's decision; the budget is then recorded afresh.
    assert (fb.MAX_LINES, fb.MAX_COMPLEXITY) == (100, 20)
    assert fb.judge(_functions({A: _function(100)}), "") == []
    (line,) = fb.judge(_functions({A: _function(101)}), "")
    assert "101 lines, complexity 1; the limit is 100 lines, complexity 20" in line
    ifs = "    if x: pass\n"
    assert fb.judge(_functions({A: "def f():\n" + ifs * 19}), "") == []
    (line,) = fb.judge(_functions({A: "def f():\n" + ifs * 20}), "")
    assert "complexity 21" in line


# --- Raising an entry -----------------------------------------------------------------


def _suggested(problem: str) -> str:
    """The line the message offers: the last thing in it."""
    return f"{A}::f " + problem.rpartition(f"{A}::f ")[2]


@pytest.mark.parametrize("before", [BEFORE, {}])
def test_a_raise_with_a_reason_in_the_line_passes_as_the_message_says_it(before):
    after = {A: _function(11)}
    (problem,) = _judge(after, _budget(before))
    line = _suggested(problem)
    assert line == f"{A}::f 11 1 raised to 11 1: <reason>"
    assert _judge(after, line.replace("<reason>", "one more device kind")) == []


@pytest.mark.parametrize(
    ("line", "says"),
    [
        (f"{A}::f 11 1", "is not an entry"),
        (f"{A}::f 11 1 raised to 11 1:", "is not an entry"),
        (f"{A}::f 11 1 raised to 11 1: needed it", "is not an entry"),
        (f"{A}::f 11 1 raised to 10 1: one more device kind", "changed by hand with no reason"),
        (fb._marked(_functions({A: _function(10)})[0]).replace(" 10 ", " 11 "), "by hand"),
        ("<<<<<<< HEAD", "is not an entry"),
    ],
)
def test_a_raise_without_a_reason_for_its_numbers_fails(line, says):
    problems = _judge({A: _function(11)}, line)
    assert says in problems[0]


def test_a_line_written_twice_gives_no_room_to_a_copy_of_the_function():
    twice = _budget(BEFORE) + _budget(BEFORE)
    problems = _judge({A: _function(10), B: _function(10)}, twice)
    assert [problem.split(" is ")[0] for problem in problems] == [f"{A}::f", f"{B}::f"]
    assert fb.lower(_functions(BEFORE), twice, LIMIT) == _budget(BEFORE)


def test_an_unsorted_file_fails():
    tree = {A: _function(8), B: _function(10)}
    budget = _budget(tree)
    first, second = [line for line in budget.splitlines() if line.startswith("services")]
    (problem,) = _judge(tree, f"{second}\n{first}\n")
    assert "is not sorted" in problem
    assert fb.lower(_functions(tree), f"{second}\n{first}\n", LIMIT) == budget


# --- The two counts -------------------------------------------------------------------


def _size(source: str) -> Size:
    return _functions({A: source})[0].size


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        ("    pass\n", 2),
        ("    if a:\n        b()\n    elif c:\n        d()\n    else:\n        e()\n", 7),
        ("    call(\n        a,\n        b,\n    )\n", 5),
        ("    # one\n\n    a()  # two\n\n    # three\n", 2),
        ("    a = \\\n        b\n", 3),
        ("    with a:\n\n        class B(C):\n            '''Text,\n\n            more.'''\n"
         "            d = 1\n", 4),
        ("    @a\n    def g():\n        '''Text.'''\n        b()\n", 4),
        ("    a = '''one\n\n    # two\n    '''\n    b()\n", 3),
        ("    a = (\n        'one'\n        'two'\n    )\n", 4),
        ("    a = (\n        f'{b}'\n        'two'\n    )\n", 4),
        ("    a = [\n        ONE,\n        'two',\n        x.THREE,\n        (-4, 5),\n    ]\n", 2),
        ("    a = {\n        'b': 1,\n        C: {2, 3},\n    }\n    d()\n", 3),
        ("    a = [\n        one,\n        'two',\n    ]\n", 5),
        ("    a = {\n        **b,\n        'c': 1,\n    }\n", 5),
        ("    a = {\n        b(): 1,\n    }\n", 4),
        ("    a = b(\n        c,\n    ).D\n", 4),
    ],
)  # fmt: skip
def test_lines(body, lines):
    assert _size("def f():\n" + body).lines == lines
    assert _size("# above\n\nasync def f():\n" + body + "\n\nafter()\n").lines == lines


def test_lines_of_a_signature_and_a_decorator():
    assert (
        _size("@decorate(\n    a,\n)\n@b\n# c\ndef f(\n    d,\n    e=1,\n):\n    pass\n").lines == 9
    )


@pytest.mark.parametrize(
    ("body", "complexity"),
    [
        ("pass", 1),
        ("if a: b()\n    elif c: d()\n    else: e()", 3),
        ("return a if b else c", 2),
        ("for a in b: pass\n    else: c()", 2),
        ("while a: pass", 2),
        ("try: a()\n    except B: c()\n    except D: e()\n    else: f()\n    finally: g()", 3),
        ("assert a and b", 3),
        ("return a and b or c", 3),
        ("return a and b and c", 3),
        ("return [a for b in c for d in e if f if g]", 5),
        ("return {a: b for a in c}", 2),
        ("with a: b()", 1),
        ("return lambda: a or b", 2),
        ("def g():\n        if a: b()", 2),
        ("match a:\n        case 1: b()\n        case [2, _]: c()\n        case _: d()", 3),
        ("match a:\n        case 1 if b: c()\n        case d if e: f()\n        case g: h()", 4),
    ],
)
def test_complexity(body, complexity):
    assert _size(f"def f():\n    {body}\n").complexity == complexity
    assert _size(f"async def f():\n    {body}\n").complexity == complexity


def test_async_loops_and_comprehensions_count():
    body = "    async for a in b: pass\n    return [c async for c in d]\n"
    assert _size("async def f():\n" + body).complexity == 3


# --- Lowering and recording -----------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after", "recorded"),
    [
        pytest.param(BEFORE, {A: _function(8)}, {A: _function(8)}, id="shrink"),
        pytest.param(BEFORE, {A: _function(6)}, {}, id="within-the-limit"),
        pytest.param(BEFORE, {}, {}, id="gone"),
        pytest.param(BEFORE, {B: _function(8)}, {B: _function(8)}, id="moved-and-shrank"),
        pytest.param(BEFORE, {A: _function(10, "g")}, {A: _function(10, "g")}, id="renamed"),
        pytest.param(BEFORE, {A: _function(11)}, BEFORE, id="never-raises"),
        pytest.param(
            {A: _branches(6)},
            {A: _branches(5, calls=1)},
            {A: _branches(6)},
            id="one-number-down-one-up",
        ),
        pytest.param({}, BEFORE, {}, id="never-adds"),
    ],
)
def test_lower_records_a_gain_and_nothing_else(before, after, recorded):
    lowered = fb.lower(_functions(after), _budget(before), LIMIT)
    assert lowered == _budget(recorded)
    assert fb.lower(_functions(after), lowered, LIMIT) == lowered


def test_lower_keeps_a_reason_until_the_number_falls():
    line = f"{A}::f 10 1 raised to 10 1: one more device kind"
    kept = fb.lower(_functions(BEFORE), line, LIMIT)
    assert kept == fb.write_budget([line])
    assert fb.lower(_functions({B: _function(10)}), line, LIMIT) == kept.replace(A, B)
    assert fb.lower(_functions({A: _function(9)}), line, LIMIT) == _budget({A: _function(9)})


def test_lower_does_not_give_a_mark_to_numbers_typed_by_hand():
    typed = _budget(BEFORE).replace(" 10 1 ", " 12 1 ")
    for lines in (9, 12):
        assert fb.lower(_functions({A: _function(lines)}), typed, LIMIT) == typed


def test_neighboring_entries_have_a_line_between_them():
    # Without it git reports a conflict when two branches lower neighbors.
    lines = _budget({A: _function(10), B: _function(8)}).splitlines()
    assert [bool(line) for line in lines[-4:]] == [False, True, False, True]


@pytest.fixture
def root(tmp_path) -> Path:
    for name in (A, fb.BUDGET):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / A).write_text(_function(120))
    return tmp_path


def test_the_command_records_once_then_only_lowers(root, capsys):
    budget = root / fb.BUDGET
    assert fb.main(["record"], root) == 0
    assert f"{A}::f 120 1 " in budget.read_text()
    assert fb.main(["record"], root) == 1

    (root / A).write_text(_function(110))
    assert fb.main(["lower"], root) == 0
    assert f"{A}::f 110 1 " in (lowered := budget.read_text())
    assert "updated: commit it" in capsys.readouterr().out

    (root / A).write_text(_function(111))
    assert fb.main(["lower"], root) == 1
    assert budget.read_text() == lowered
    assert "f grew: 111 lines" in capsys.readouterr().out

    budget.write_text(broken := lowered + "=======\n")
    assert fb.main(["lower"], root) == 1
    assert budget.read_text() == broken
    assert "=======" in capsys.readouterr().out
    assert fb.main([], root) == 2


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_function_budget_lowers_the_file(root):
    """The real recipe in a scratch tree; `uv run --frozen python` is this interpreter."""
    shutil.copy2(REPO_ROOT / "Makefile", root / "Makefile")
    shutil.copy2(fb.__file__, root / "tests/unit/function_budget.py")
    assert fb.main(["record"], root) == 0
    (root / A).write_text(_function(110))
    (root / "bin").mkdir()
    uv = root / "bin/uv"
    uv.write_text(f'#!/bin/sh\n[ "$1 $2 $3" = "run --frozen python" ] || exit 9\nshift 3\n'
                  f'exec "{sys.executable}" "$@"\n')  # fmt: skip
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
    env["PATH"] = f"{root / 'bin'}{os.pathsep}{env['PATH']}"
    done = subprocess.run(
        ["make", "-s", "-C", str(root), "function-budget"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert f"{A}::f 110 1 " in (root / fb.BUDGET).read_text()
