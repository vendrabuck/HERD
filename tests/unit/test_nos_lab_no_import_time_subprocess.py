"""No NOS lab module starts a process at import (issue #1837).

pytest imports every module under tests/nos_lab/ when it collects them, and the
repo-root config collects `tests/` from a bare `uv run pytest`. A
`docker exec` probe at module level therefore ran on every collection, on a host
with no lab and no Docker as much as on a lab host, and its answer was as old as
the session when a test read it. Two VRF-fixture probes did exactly that
(`_VRF_FIXTURE_REASON = _vrf_fixture_reason()` in test_frr_l3_driver_live.py and
test_frr_l3_via_stack_live.py), while the via-stack module's own docstring said
its probes run "NEVER at import". They now run from a fixture, once per module,
when the first test that needs them starts.

Pure AST, no imports of the scanned code: the scan reads every `*.py` file
directly under tests/nos_lab/ and fails on a process start that runs when the
module is imported. A process start is a call of:

- `run`, `call`, `check_call`, `check_output`, `Popen`, `getoutput`, or
  `getstatusoutput` on the `subprocess` module imported under any name, or one of
  those functions imported from it bare or under an alias;
- `system`, `popen`, `posix_spawn`, or `posix_spawnp` on the `os` module
  imported under any name, or imported from it bare or under an alias;
- `create_subprocess_exec` or `create_subprocess_shell` on the `asyncio` or
  `asyncio.subprocess` module imported under any name (`asyncio.subprocess.X`
  through `import asyncio` included), or imported from either bare or under an
  alias. The call only builds a coroutine; it is flagged because import-time
  code that makes one has no reason to but to run it.

What runs at import is decided by `_import_time_nodes` of
tests/unit/test_no_import_time_clock_in_tests.py, the clock guard, and followed
the same way: every module-level statement (inside a module-level `if`, `try`,
`with`, `for`, or `while` too), class bodies, decorators (a `skipif` condition
included), default values, and comprehensions; a function body only when the
function is a module-level `def` that import-time code calls by its bare name,
and in turn every module-level `def` that one calls by bare name. Before that
walk, the body of every `if` whose test is `__name__ == "__main__"` (either
order), `TYPE_CHECKING`, or `typing.TYPE_CHECKING` is dropped and its `else`
kept, since import never runs that body.

Limits. The scan reads the source; it does not run it:

- pytest's collection hooks in a conftest or a test module
  (`pytest_configure`, `pytest_collection_modifyitems`, `pytest_generate_tests`,
  and the rest) run during collection, not at import, so a process they start
  is not seen;
- a process start reached through another name (`runner = subprocess.run`),
  through `getattr(subprocess, "run")`, as a function passed as a value, or
  inside a helper imported from another module (its body is in that module,
  which the scan reads on its own only when it lives under tests/nos_lab/) is
  not followed;
- a method called at import, or a class instantiated at import, is not followed;
- `os.exec*`, `os.spawn*`, `os.fork`, and `pty.spawn` are not in the set;
- an `if __name__ == "__main__":` or `TYPE_CHECKING` test spelled any other way
  (`not TYPE_CHECKING`, a local alias) is walked like any other `if`;
- a socket opened at import is not a process start, so the reachability probes
  some suites run at import (`_FRR_REACHABLE = _reachable(...)`) are not judged
  here;
- a star import binds no name the scan follows.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.unit.test_no_import_time_clock_in_tests import _import_time_nodes

REPO_ROOT = Path(__file__).resolve().parents[2]
NOS_LAB_DIR = REPO_ROOT / "tests" / "nos_lab"

SUBPROCESS_STARTS = {
    "run",
    "call",
    "check_call",
    "check_output",
    "Popen",
    "getoutput",
    "getstatusoutput",
}
OS_STARTS = {"system", "popen", "posix_spawn", "posix_spawnp"}
ASYNCIO_STARTS = {"create_subprocess_exec", "create_subprocess_shell"}
_STARTS_BY_MODULE = {
    "subprocess": SUBPROCESS_STARTS,
    "os": OS_STARTS,
    "asyncio": ASYNCIO_STARTS,
    "asyncio.subprocess": ASYNCIO_STARTS,
}

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _dotted(expr: ast.expr) -> str | None:
    """`a.b.c` for a chain of attribute reads on a bare name, else None."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        head = _dotted(expr.value)
        return None if head is None else f"{head}.{expr.attr}"
    return None


class _Spellings:
    """The names a module binds to the watched modules and their process starts."""

    def __init__(self, tree: ast.Module):
        self.modules: dict[str, str] = {}
        self.functions: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.modules[alias.asname] = alias.name
                    else:
                        head = alias.name.split(".")[0]
                        self.modules[head] = head
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                module = node.module or ""
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name in _STARTS_BY_MODULE.get(module, set()):
                        self.functions.add(bound)
                    elif f"{module}.{alias.name}" in _STARTS_BY_MODULE:
                        self.modules[bound] = f"{module}.{alias.name}"

    def _module_of(self, expr: ast.expr) -> str | None:
        dotted = _dotted(expr)
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        if head not in self.modules:
            return None
        return f"{self.modules[head]}.{rest}" if rest else self.modules[head]

    def is_process_start(self, call: ast.Call) -> bool:
        func = call.func
        if isinstance(func, ast.Name):
            return func.id in self.functions
        if not isinstance(func, ast.Attribute):
            return False
        module = self._module_of(func.value)
        return module is not None and func.attr in _STARTS_BY_MODULE.get(module, set())


def _never_imported_body(test: ast.expr) -> bool:
    """Whether an `if` with this test skips its body when the module is imported."""
    if isinstance(test, ast.Name | ast.Attribute) and _dotted(test) in {
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
    }:
        return True
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        sides = [test.left, test.comparators[0]]
        names = [s for s in sides if isinstance(s, ast.Name) and s.id == "__name__"]
        mains = [s for s in sides if isinstance(s, ast.Constant) and s.value == "__main__"]
        return len(names) == 1 and len(mains) == 1
    return False


class _DropNeverImportedBodies(ast.NodeTransformer):
    def visit_If(self, node: ast.If):
        self.generic_visit(node)
        if _never_imported_body(node.test):
            return node.orelse
        return node


def find_import_time_process_starts(source: str) -> list[int]:
    """Line numbers of the process starts that run when this source is imported."""
    tree = _DropNeverImportedBodies().visit(ast.parse(source))
    spellings = _Spellings(tree)
    module_defs = {node.name: node for node in tree.body if isinstance(node, _DEFS)}
    hits: set[int] = set()
    followed: set[str] = set()
    pending: list[list[ast.AST]] = [list(tree.body)]
    while pending:
        for node in _import_time_nodes(pending.pop()):
            if not isinstance(node, ast.Call):
                continue
            if spellings.is_process_start(node):
                hits.add(node.lineno)
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id in module_defs
                and node.func.id not in followed
            ):
                followed.add(node.func.id)
                pending.append(list(module_defs[node.func.id].body))
    return sorted(hits)


def test_detector_flags_every_spelling_of_a_process_start():
    src = (
        "import os\n"
        "import os as o\n"
        "import subprocess\n"
        "import subprocess as sp\n"
        "from os import popen as po, system\n"
        "from subprocess import Popen, check_output as co, run\n"
        "A = subprocess.run(['docker', 'ps'])\n"
        "B = sp.check_output(['docker', 'ps'])\n"
        "C = subprocess.call(['true'])\n"
        "D = sp.check_call(['true'])\n"
        "E = subprocess.Popen(['true'])\n"
        "F = subprocess.getoutput('true')\n"
        "G = sp.getstatusoutput('true')\n"
        "H = os.system('true')\n"
        "I = o.popen('true')\n"
        "J = run(['true'])\n"
        "K = co(['true'])\n"
        "L = Popen(['true'])\n"
        "M = system('true')\n"
        "N = po('true')\n"
    )
    assert find_import_time_process_starts(src) == list(range(7, 21))


def test_detector_flags_the_vrf_probe_shape_it_was_written_for():
    src = (
        "import subprocess\n"
        "import pytest\n"
        "def _vrf_fixture_reason():\n"
        "    links = subprocess.run(['docker', 'exec', 'nos-test-frr', 'ip', '-br', 'link'])\n"
        "    return '' if links.returncode == 0 else 'no fixture'\n"
        "_VRF_FIXTURE_REASON = _vrf_fixture_reason()\n"
        "def _probe():\n"
        "    return _inner()\n"
        "def _inner():\n"
        "    return subprocess.check_output(['docker', 'ps'])\n"
        "@pytest.mark.skipif(bool(_probe()), reason='x')\n"
        "def test_x():\n"
        "    pass\n"
        "if True:\n"
        "    T = subprocess.run(['true'])\n"
        "class C:\n"
        "    OUT = subprocess.run(['true'])\n"
        "def f(x=subprocess.run(['true'])):\n"
        "    pass\n"
        "ROWS = [subprocess.run(['true']) for _ in range(2)]\n"
    )
    assert find_import_time_process_starts(src) == [4, 10, 15, 17, 18, 20]


def test_detector_ignores_process_starts_that_run_when_a_test_runs():
    src = (
        "import functools\n"
        "import os\n"
        "import subprocess\n"
        "import pytest\n"
        "@functools.cache\n"
        "def _vrf_fixture_reason():\n"
        "    return subprocess.run(['docker', 'exec', 'nos-test-frr', 'true']).stdout\n"
        "@pytest.fixture\n"
        "def _vrf_fixture_present():\n"
        "    if _vrf_fixture_reason():\n"
        "        pytest.skip('no fixture')\n"
        "def _docker_exec(*args):\n"
        "    return subprocess.run(['docker', 'exec', *args])\n"
        "def test_body():\n"
        "    _docker_exec('nos-test-frr', 'true')\n"
        "    os.system('true')\n"
        "class TestGroup:\n"
        "    def test_method(self):\n"
        "        return subprocess.check_output(['true'])\n"
        "RUNNER = subprocess.run\n"
        "late = lambda: subprocess.run(['true'])\n"
        "def preflight(run=subprocess.run):\n"
        "    return run(['true'])\n"
        "FRR_HOST = os.getenv('HERD_TEST_FRR_HOST', '127.0.0.1')\n"
        "PATH = os.path.join('a', 'b')\n"
    )
    assert find_import_time_process_starts(src) == []


def test_detector_does_not_treat_a_relative_or_other_module_as_subprocess():
    src = (
        "from .subprocess import run\n"
        "from mylib import system\n"
        "from mylib import subprocess\n"
        "A = run(['true'])\n"
        "B = system('true')\n"
        "C = subprocess.run(['true'])\n"
    )
    assert find_import_time_process_starts(src) == []


def test_detector_flags_posix_spawn_and_asyncio_process_starts():
    src = (
        "import asyncio\n"
        "import asyncio as aio\n"
        "import asyncio.subprocess\n"
        "import asyncio.subprocess as asp\n"
        "import os\n"
        "from asyncio import create_subprocess_exec, create_subprocess_shell as css\n"
        "from asyncio import subprocess as aspx\n"
        "from asyncio.subprocess import create_subprocess_exec as cse\n"
        "from os import posix_spawn, posix_spawnp as psp\n"
        "A = os.posix_spawn('/bin/true', ['true'], {})\n"
        "B = os.posix_spawnp('true', ['true'], {})\n"
        "C = asyncio.run(asyncio.create_subprocess_exec('true'))\n"
        "D = aio.create_subprocess_shell('true')\n"
        "E = asyncio.subprocess.create_subprocess_exec('true')\n"
        "F = asp.create_subprocess_shell('true')\n"
        "G = aspx.create_subprocess_exec('true')\n"
        "H = create_subprocess_exec('true')\n"
        "I = css('true')\n"
        "J = cse('true')\n"
        "K = posix_spawn('/bin/true', ['true'], {})\n"
        "L = psp('true', ['true'], {})\n"
    )
    assert find_import_time_process_starts(src) == list(range(10, 22))


def test_detector_skips_bodies_import_never_runs_and_keeps_their_else():
    src = (
        "import subprocess\n"
        "import typing\n"
        "from typing import TYPE_CHECKING\n"
        "if __name__ == '__main__':\n"
        "    A = subprocess.run(['true'])\n"
        "if '__main__' == __name__:\n"
        "    B = subprocess.run(['true'])\n"
        "if TYPE_CHECKING:\n"
        "    C = subprocess.run(['true'])\n"
        "else:\n"
        "    D = subprocess.run(['true'])\n"
        "if typing.TYPE_CHECKING:\n"
        "    E = subprocess.run(['true'])\n"
        "if not TYPE_CHECKING:\n"
        "    F = subprocess.run(['true'])\n"
        "if __name__ != '__main__':\n"
        "    G = subprocess.run(['true'])\n"
        "if __name__ == 'tests.nos_lab.x':\n"
        "    H = subprocess.run(['true'])\n"
        "try:\n"
        "    if TYPE_CHECKING:\n"
        "        I = subprocess.run(['true'])\n"
        "except ImportError:\n"
        "    J = subprocess.run(['true'])\n"
    )
    assert find_import_time_process_starts(src) == [11, 15, 17, 19, 24]


def test_detector_does_not_treat_other_asyncio_or_os_calls_as_process_starts():
    src = (
        "import asyncio\n"
        "import os\n"
        "from asyncio import subprocess as asp\n"
        "A = asyncio.get_event_loop_policy()\n"
        "B = os.getenv('X')\n"
        "C = asp.PIPE\n"
        "D = os.path.join('a', 'b')\n"
        "async def probe():\n"
        "    return await asyncio.create_subprocess_exec('true')\n"
    )
    assert find_import_time_process_starts(src) == []


def test_the_scan_reads_every_nos_lab_module():
    names = {path.name for path in sorted(NOS_LAB_DIR.glob("*.py"))}
    assert {
        "conftest.py",
        "_frr_daemons.py",
        "_lab_ssh.py",
        "test_frr_l3_driver_live.py",
        "test_frr_l3_via_stack_live.py",
    } <= names


def test_no_nos_lab_module_starts_a_process_at_import():
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{line}"
        for path in sorted(NOS_LAB_DIR.glob("*.py"))
        for line in find_import_time_process_starts(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "These process starts run when pytest imports the module, so every "
        "collection of tests/nos_lab/ (a bare `uv run pytest` from the repo root "
        "included) shells out to Docker, and a probe's answer is as old as the "
        "session. Ask from a fixture instead, cached if it should run once "
        "(issue #1837).\n" + "\n".join(offenders)
    )
