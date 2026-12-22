"""The recursion census: scripts/recursion_census.py (issue #2036).

The census is an opt-in pytest plugin that `make recursion-census` loads into every
backend suite; it reports any moment within its margin of the recursion limit while
the cyclic garbage collector is on (docs/specs/TESTING.md, the rule on the collector
near the recursion limit). Each test here runs it the way the target does, in a child
pytest (`-p recursion_census`, `scripts/` on PYTHONPATH), over a small synthetic suite
written to a temporary directory, and reads its exit status and its report.

What this pins:

- A test that recurses to the limit with the collector on is reported, in the call
  phase, in MainThread, within a few frames of the limit, and the run exits 1 though
  every test passed.
- The same test with the call wrapped in `herd_common.collector_off.collector_off()`
  is not reported, and the run exits 0.
- A deep call in a worker thread is reported, under the name the thread has at that
  moment, not one its ident had earlier.
- A deep fixture is reported in the setup phase, deep code run when a test module is
  imported in the collection phase, and deep code run when the suite's conftest.py is
  imported at the session's start, before pytest is configured.
- Deep recursion of a coroutine, of a generator, of generators only resumed there
  (started inside a `collector_off()` block, resumed outside it by `next()` or
  `throw()`), of a coroutine whose task is cancelled there, through a C function that
  calls back (`sorted`'s key), in a finalizer, in a thread the `threading` module did
  not start, and after a `gc.enable()` inside a `collector_off()` block is reported; a
  test 700 frames deep, one deeper than the default limit under a raised one, one that
  closes a deep generator chain (which unwinds at the caller's depth), and one deep in C
  only (`json.dumps`) are not.
- A shallow suite exits 0 and reports nothing.
- The margin: a test that stops 200 frames under the limit is not reported at the
  default margin of 150 and is reported with `--recursion-census-margin 250`.
- The exemption: an EXEMPT entry for one test function exempts that test (listed as
  exempt, exit 0 when it is the only deep test) and no other deep test: not another
  function of the file, not a method of the same name in a class there, and not a test
  of the same name in another file. A method is named after its class.
- A run that fails for a test's own reason and has a counted moment exits 1 and prints
  both.
- Wiring: the script is in the Makefile's ROOT_PY and in both ruff steps of ci.yml.

Limits: the real suites are run under it by `make recursion-census`, not by this
module, and that target's own command is read by tests/unit/test_suite_bound_wiring.py.
The child pytest gets a generous timeout that only stops a hang.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
_HANG = 600

_HELPERS = """
import sys
import threading

import pytest
from herd_common.collector_off import collector_off


def down():
    try:
        down()
    except RecursionError:
        pass


def _frames():
    frame, count = sys._getframe(), 0
    while frame is not None:
        frame, count = frame.f_back, count + 1
    return count


def down_to(left):
    if sys.getrecursionlimit() - _frames() > left:
        down_to(left)
"""


def _census(tmp_path: Path, files: dict[str, str], *extra: str) -> subprocess.CompletedProcess:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    for name, body in files.items():
        (tmp_path / name).write_text(textwrap.dedent(body))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(SCRIPTS), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])]
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "recursion_census",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:asyncio",
            "-q",
            *extra,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_HANG,
    )


def _counted(result: subprocess.CompletedProcess) -> list[str]:
    """The lines of the report's counted moments (the ones the run fails on)."""
    lines = result.stdout.splitlines()
    out, inside = [], False
    for line in lines:
        if "with the collector on; wrap the call in" in line:
            inside = True
            continue
        if inside and line.startswith("  "):
            out.append(line.strip())
            continue
        inside = False
    return out


def _exempt(result: subprocess.CompletedProcess) -> list[str]:
    lines = result.stdout.splitlines()
    out, inside = [], False
    for line in lines:
        if line.startswith("exempt (named in EXEMPT"):
            inside = True
            continue
        if inside and line.startswith("  "):
            out.append(line.strip())
            continue
        inside = False
    return out


def _frames_left(line: str) -> int:
    return int(line.split(": ", 1)[1].split(" frames left", 1)[0])


def test_an_unwrapped_deep_test_is_reported_and_fails_the_run(tmp_path):
    result = _census(
        tmp_path,
        {"test_deep.py": _HELPERS + "\n\ndef test_deep():\n    down()\n"},
    )
    counted = _counted(result)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert len(counted) == 1
    assert counted[0].startswith("test_deep.py::test_deep [call] thread MainThread: ")
    assert "at down (" in counted[0]
    assert 0 <= _frames_left(counted[0]) <= 5
    assert "recursion census: margin 150 frames; 1 counted, 0 exempt" in result.stdout


def test_the_same_test_wrapped_in_collector_off_is_not_reported(tmp_path):
    body = "\n\ndef test_deep():\n    with collector_off():\n        down()\n"
    result = _census(tmp_path, {"test_deep.py": _HELPERS + body})
    assert result.returncode == 0, result.stdout + result.stderr
    assert _counted(result) == []
    assert "0 counted, 0 exempt, 1 (test, phase, thread) with the collector off" in result.stdout


def test_a_deep_call_in_a_worker_thread_is_reported(tmp_path):
    body = """

def test_deep_in_a_thread():
    worker = threading.Thread(target=down, name="deep-worker")
    worker.start()
    worker.join()
"""
    result = _census(tmp_path, {"test_thread.py": _HELPERS + body})
    counted = _counted(result)
    assert result.returncode == 1, result.stdout + result.stderr
    assert len(counted) == 1
    assert counted[0].startswith(
        "test_thread.py::test_deep_in_a_thread [call] thread deep-worker: "
    )


def test_a_deep_call_is_reported_under_the_name_its_thread_has_then(tmp_path):
    # The system gives a dead thread's ident to a later thread, but not on every run; one
    # thread that changes its name between two deep calls keeps its ident always.
    body = """

def test_renamed():
    def work():
        down()
        threading.current_thread().name = "beta"
        down()

    worker = threading.Thread(target=work, name="alpha")
    worker.start()
    worker.join()
"""
    result = _census(tmp_path, {"test_names.py": _HELPERS + body})
    assert "1 passed" in result.stdout, result.stdout + result.stderr
    assert sorted(line.split(": ", 1)[0] for line in _counted(result)) == [
        "test_names.py::test_renamed [call] thread alpha",
        "test_names.py::test_renamed [call] thread beta",
    ]


def test_a_deep_fixture_and_deep_import_time_code_are_reported_in_their_phase(tmp_path):
    fixture = """

@pytest.fixture
def deep():
    down()
    yield


def test_uses_it(deep):
    pass
"""
    at_import = _HELPERS + "\n\ndown()\n\n\ndef test_nothing():\n    pass\n"
    result = _census(tmp_path, {"test_fixture.py": _HELPERS + fixture, "test_import.py": at_import})
    counted = _counted(result)
    assert result.returncode == 1, result.stdout + result.stderr
    assert len(counted) == 2
    assert any(line.startswith("test_fixture.py::test_uses_it [setup] ") for line in counted)
    assert any(line.startswith("test_import.py [collection] ") for line in counted)


def test_deep_code_a_conftest_runs_at_import_is_reported(tmp_path):
    files = {
        "conftest.py": _HELPERS + "\n\ndown()\n",
        "test_nothing.py": "def test_nothing():\n    pass\n",
    }
    result = _census(tmp_path, files)
    counted = _counted(result)
    assert result.returncode == 1, result.stdout + result.stderr
    assert len(counted) == 1
    assert counted[0].startswith("<session> [session start] thread MainThread: ")


def test_every_kind_of_deep_python_call_is_reported_and_honest_depth_is_not(tmp_path):
    body = """
import _thread
import asyncio
import gc
import json


async def coroutine_down():
    try:
        await coroutine_down()
    except RecursionError:
        pass


def test_coroutine():
    asyncio.run(coroutine_down())


def generator_down():
    try:
        yield from generator_down()
    except RecursionError:
        yield


def test_generator():
    list(generator_down())


def chain(length):
    if length:
        yield from chain(length - 1)
    else:
        yield
        yield


def opened_deep():
    generators = chain(sys.getrecursionlimit() - _frames() - 50)
    with collector_off():
        next(generators)
    return generators


def test_only_resumed():
    next(opened_deep())


def test_only_thrown_into():
    with pytest.raises(ValueError):
        opened_deep().throw(ValueError())


async def wait_deep(length, never):
    if length:
        await wait_deep(length - 1, never)
    else:
        await never.wait()


def test_only_cancelled():
    async def scenario():
        with collector_off():
            length = sys.getrecursionlimit() - _frames() - 60
            task = asyncio.create_task(wait_deep(length, asyncio.Event()))
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def key_down(_):
    try:
        sorted([1], key=key_down)
    except RecursionError:
        pass
    return 0


def test_through_a_c_function():
    key_down(0)


class DeepWhenFinalized:
    def __del__(self):
        down()


def test_finalizer():
    DeepWhenFinalized()


def test_raw_thread():
    done = threading.Event()

    def work():
        down()
        done.set()

    _thread.start_new_thread(work, ())
    assert done.wait(300)


def test_enabled_inside_the_block():
    with collector_off():
        gc.enable()
        down()


def count(n):
    return 0 if n == 0 else 1 + count(n - 1)


def test_honest_closed_chain():
    # close() unwinds the innermost generator first, each on the caller's own frame.
    opened_deep().close()


def test_honest_seven_hundred_deep():
    assert count(700) == 700


def test_honest_under_a_raised_limit():
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(3000)
    try:
        assert count(1500) == 1500
    finally:
        sys.setrecursionlimit(limit)


def test_honest_deep_in_c_only():
    nested = []
    for _ in range(5000):
        nested = [nested]
    assert json.dumps(nested) == "[" * 5001 + "]" * 5001
"""
    result = _census(tmp_path, {"test_kinds.py": _HELPERS + body})
    assert result.returncode == 1, result.stdout + result.stderr
    assert "13 passed" in result.stdout
    assert sorted(line.split(" ", 1)[0] for line in _counted(result)) == [
        "test_kinds.py::test_coroutine",
        "test_kinds.py::test_enabled_inside_the_block",
        "test_kinds.py::test_finalizer",
        "test_kinds.py::test_generator",
        "test_kinds.py::test_only_cancelled",
        "test_kinds.py::test_only_resumed",
        "test_kinds.py::test_only_thrown_into",
        "test_kinds.py::test_raw_thread",
        "test_kinds.py::test_through_a_c_function",
    ]


def test_a_shallow_suite_exits_zero_and_reports_nothing(tmp_path):
    body = """

def test_shallow():
    assert sum(range(10)) == 45


def test_a_little_recursion():
    def count(n):
        return 0 if n == 0 else 1 + count(n - 1)

    assert count(200) == 200
"""
    result = _census(tmp_path, {"test_shallow.py": _HELPERS + body})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
    assert _counted(result) == []
    assert _exempt(result) == []
    assert "recursion census: margin 150 frames; 0 counted, 0 exempt, 0 " in result.stdout


def test_the_margin_decides_what_counts(tmp_path):
    body = "\n\ndef test_two_hundred_left():\n    down_to(200)\n"
    files = {"test_margin.py": _HELPERS + body}
    at_default = _census(tmp_path, files)
    assert at_default.returncode == 0, at_default.stdout + at_default.stderr
    assert _counted(at_default) == []
    wider = _census(tmp_path, files, "--recursion-census-margin", "250")
    counted = _counted(wider)
    assert wider.returncode == 1, wider.stdout + wider.stderr
    assert len(counted) == 1
    assert 190 <= _frames_left(counted[0]) <= 200


def _exempting(test_file: str, *functions: str) -> str:
    return textwrap.dedent(
        f"""
        from pathlib import Path

        import recursion_census

        recursion_census.EXEMPT = recursion_census.EXEMPT | {{
            recursion_census.exemption_key(Path(__file__).parent / {test_file!r}, function)
            for function in {functions!r}
        }}
        """
    )


def test_an_exemption_exempts_the_test_it_names_and_no_other(tmp_path):
    deep = """

def test_named():
    down()


@pytest.mark.parametrize("case", ["a", "b"])
def test_named_too(case):
    down()


def test_neighbour():
    down()


class TestInAClass:
    def test_named(self):
        down()

    @pytest.mark.parametrize("case", ["a"])
    def test_method_named(self, case):
        down()
"""
    other = "\n\ndef test_named():\n    down()\n"
    result = _census(
        tmp_path,
        {
            "conftest.py": _exempting(
                "test_deep.py", "test_named", "TestInAClass::test_method_named"
            ),
            "test_deep.py": _HELPERS + deep,
            "test_other.py": _HELPERS + other,
        },
    )
    counted = _counted(result)
    exempt = _exempt(result)
    assert result.returncode == 1, result.stdout + result.stderr
    assert sorted(line.split(" ", 1)[0] for line in exempt) == [
        "test_deep.py::TestInAClass::test_method_named[a]",
        "test_deep.py::test_named",
    ]
    assert sorted(line.split(" ", 1)[0] for line in counted) == [
        "test_deep.py::TestInAClass::test_named",
        "test_deep.py::test_named_too[a]",
        "test_deep.py::test_named_too[b]",
        "test_deep.py::test_neighbour",
        "test_other.py::test_named",
    ]


def test_an_exempt_test_alone_exits_zero_and_a_failing_run_prints_both(tmp_path):
    files = {
        "conftest.py": _exempting("test_deep.py", "test_named"),
        "test_deep.py": _HELPERS + "\n\ndef test_named():\n    down()\n",
    }
    result = _census(tmp_path, files)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_exempt(result)) == 1
    assert _counted(result) == []
    failing = _HELPERS + "\n\ndef test_deep_and_failing():\n    down()\n    assert False\n"
    result = _census(tmp_path, {"test_deep.py": failing, "conftest.py": ""})
    assert result.returncode == 1
    assert "1 failed" in result.stdout
    assert len(_counted(result)) == 1


def test_the_census_names_the_hazard_test_and_nothing_else():
    """EXEMPT names exactly the test that shows the hazard on purpose, and that test
    exists where the entry says."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        import recursion_census
    finally:
        sys.path.remove(str(SCRIPTS))
    path, function = (
        "services/common/tests/test_collector_off.py",
        "test_without_it_a_collection_at_the_limit_runs_a_finalizer_with_no_frame",
    )
    assert recursion_census.EXEMPT == frozenset({(path, function)})
    assert f"def {function}(" in (REPO_ROOT / path).read_text()


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line
        for line in (REPO_ROOT / "Makefile").read_text().splitlines()
        if line.startswith("ROOT_PY :=")
    )
    assert "scripts/recursion_census.py" in root_py.split()
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    ruff_steps = [line for line in ci.splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/recursion_census.py" in line.split() for line in ruff_steps)
