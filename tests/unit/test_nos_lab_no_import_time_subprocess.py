"""No NOS lab module starts a process at import (issue #1837).

pytest imports every module under tests/nos_lab/ when it collects them, and the
repo-root config collects `tests/` from a bare `uv run pytest`. A
`docker exec` probe at module level therefore ran on every collection, on a host
with no lab and no Docker as much as on a lab host, and its answer was as old as
the session when a test read it. Two VRF-fixture probes did exactly that
(`_VRF_FIXTURE_REASON = _vrf_fixture_reason()` in test_frr_l3_driver_live.py and
test_frr_l3_via_stack_live.py), while the via-stack module's own docstring said
its probes run "NEVER at import". They now run from a fixture, once, when the
first test that needs them starts.

Pure AST, no imports of the scanned code: the scan reads every `*.py` file
directly under tests/nos_lab/ and fails on a process start that runs when the
module is imported. A process start is a call of:

- `run`, `call`, `check_call`, `check_output`, `Popen`, `getoutput`, or
  `getstatusoutput` on the `subprocess` module imported under any name, or one of
  those functions imported from it bare or under an alias;
- `system` or `popen` on the `os` module imported under any name, or imported
  from it bare or under an alias.

What runs at import is decided by `_import_time_nodes` of
tests/unit/test_no_import_time_clock_in_tests.py, the clock guard, and followed
the same way: every module-level statement (inside a module-level `if`, `try`,
`with`, `for`, or `while` too), class bodies, decorators (a `skipif` condition
included), default values, and comprehensions; a function body only when the
function is a module-level `def` that import-time code calls by its bare name,
and in turn every module-level `def` that one calls by bare name.

Limits. The scan reads the source; it does not run it:

- a process start reached through another name (`runner = subprocess.run`), a
  function passed as a value, or a helper imported from another module (its
  body is in that module, which the scan reads on its own only when it lives
  under tests/nos_lab/) is not followed;
- a method called at import, or a class instantiated at import, is not followed;
- `os.exec*`, `os.spawn*`, `os.fork`, `pty.spawn`, and `asyncio`'s process
  functions are not in the set;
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
OS_STARTS = {"system", "popen"}
_STARTS_BY_MODULE = {"subprocess": SUBPROCESS_STARTS, "os": OS_STARTS}

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _Spellings:
    """The names a module binds to `subprocess`, `os`, and their process starts."""

    def __init__(self, tree: ast.Module):
        self.modules: dict[str, set[str]] = {}
        self.functions: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in _STARTS_BY_MODULE:
                        self.modules[alias.asname or alias.name] = _STARTS_BY_MODULE[alias.name]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                starts = _STARTS_BY_MODULE.get(node.module or "", set())
                for alias in node.names:
                    if alias.name in starts:
                        self.functions.add(alias.asname or alias.name)

    def is_process_start(self, call: ast.Call) -> bool:
        func = call.func
        if isinstance(func, ast.Name):
            return func.id in self.functions
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.attr in self.modules.get(func.value.id, set())
        )


def find_import_time_process_starts(source: str) -> list[int]:
    """Line numbers of the process starts that run when this source is imported."""
    tree = ast.parse(source)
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
