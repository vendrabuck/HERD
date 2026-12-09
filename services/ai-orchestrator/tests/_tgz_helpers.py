"""Shared helpers for the tgz reader's tests (issue #1409).

Every uploaded tgz is read in a capped child (``_tgz_child.py``), so a patch made in
the pytest process (a ceiling lowered, the gzip stream recorded, tracemalloc) never
reaches the read the service does. The helpers here give the tests three ways in:

- ``read_in_child``: the production read, ``extractor._extract_tgz``, on a loop of its
  own;
- ``walk``: the same walk (``_tgz_child.read_tgz_text``) in this process, its refusals
  raised as the ExtractionError the parent maps them to, for the tests that instrument
  the walk;
- ``read_both_ways``: both, asserting they agree, for every test that patches nothing;
- ``child_wrapper``: a script that loads the real child as a module, lets a test patch
  it from inside the child process, and then runs its ``main``.

``address_space_past_the_childs_start`` gives the tests that lower the child's address
space a limit derived from the interpreter running them (issue #1894).
"""

import asyncio
import functools
import os
import subprocess
import sys

from app import config as config_module
from app.services import _tgz_child, extractor
from app.services.extractor import ExtractionError


def run(coro):
    """Run `coro` on a loop of its own. Not asyncio.run, which sets and then clears
    the thread's current loop and so leaves a later caller of get_event_loop an
    unclosed loop."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def read_in_child(data: bytes, remaining_budget: int) -> str:
    """The production read: the tgz walked in the capped child, its text cut one
    character past the budget, a refusal raised as its ExtractionError."""
    return run(extractor._extract_tgz(data, remaining_budget))


def walk(data: bytes, remaining_budget: int) -> str:
    """The child's walk run in this process, with the per-file cap the parent passes,
    its refusals raised as the ExtractionError the parent raises for them and chained to
    the error behind the refusal. Any other exception propagates unchanged."""
    try:
        return _tgz_child.read_tgz_text(
            data, remaining_budget, config_module.settings.upload_max_file_bytes
        )
    except _tgz_child.TgzRefusal as e:
        raise ExtractionError(str(e)) from e.__cause__


def read_both_ways(data: bytes, remaining_budget: int) -> str:
    """The tgz read through the capped child and walked in this process. Asserts the
    two agree, the child's text being the walk's cut one character past the budget and
    a refusal having the same detail, and returns the walk's answer, so a test also sees
    what the walk read past the budget and what a recording fixture saw of the walk."""
    try:
        child = read_in_child(data, remaining_budget)
    except ExtractionError as e:
        child = e
    try:
        walked = walk(data, remaining_budget)
    except ExtractionError as e:
        assert isinstance(child, ExtractionError), child
        assert type(child) is ExtractionError, type(child)
        assert str(child) == str(e)
        raise
    assert child == walked[: remaining_budget + 1]
    return walked


def child_wrapper(tmp_path, prelude: str) -> str:
    """A script that loads the real tgz child as a module named ``child``, runs
    `prelude` (which may patch ``child``), then runs ``child.main`` with the arguments
    the parent passed: the walk and its status protocol as shipped, with the patch made
    inside the child process."""
    path = tmp_path / "tgz_wrapper.py"
    child_path = extractor._TGZ_CHILD_PATH
    path.write_text(
        "import importlib.util, os, resource, signal, sys, time\n"
        f"spec = importlib.util.spec_from_file_location('tgz_child', {child_path!r})\n"
        "child = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(child)\n"
        + prelude
        + f"\nchild.main([{child_path!r}] + sys.argv[1:])\n"
    )
    return str(path)


_MIB = 1024 * 1024

# What a lowered limit leaves the walk above the child's start (issue #1894). Measured
# on four interpreters, uv's 3.12.12 and 3.14.0 and the distribution's 3.12.3 among
# them: an honest read to the default character budget needs about 2.4 to 2.9 MiB above
# the start, the child's own 1 MiB reserve included, while the three-member
# wide-character walk of the address-space tests, with the budget raised to ten million
# characters, needs about 34 MiB above it (it peaks about 33 MiB above). 16 MiB leaves
# about 13 MiB of room on the read side and about 18 MiB on the walk side.
WALK_MARGIN_BYTES = 16 * _MIB

# The start of the tgz child as the parent runs it (``capped_child.run_capped_child``):
# the same interpreter and flags, an empty environment, cwd "/", and the child's module
# loaded with every import it makes before it applies its limits. Prints VmPeak in KiB.
_START_PROBE = """
import importlib.util
spec = importlib.util.spec_from_file_location("tgz_child", %(path)r)
child = importlib.util.module_from_spec(spec)
spec.loader.exec_module(child)
with open("/proc/self/status") as status:
    print(next(int(line.split()[1]) for line in status if line.startswith("VmPeak:")))
"""


@functools.cache
def childs_start_bytes() -> int:
    """The tgz child's address space once its imports are loaded, on the interpreter
    running the tests: VmPeak of the probe above, so the transient peaks of the start
    count too. uv's interpreter builds map more than the distribution's (39 MiB on uv's
    3.12.12 and 43 MiB on its 3.14.0 against 22 MiB on the distribution's 3.12.3, issue
    #1894), so a limit fixed in MiB that one build's child starts under stops another's
    before it reads a byte."""
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _START_PROBE % {"path": os.path.abspath(_tgz_child.__file__)},
        ],
        capture_output=True,
        timeout=30,
        env={},
        cwd="/",
        check=True,
    )
    return int(done.stdout) * 1024


def address_space_past_the_childs_start() -> int:
    """An address-space limit for the tgz child that its start and an honest read to the
    default budget fit under and the raised-budget wide-character walk does not: the
    start measured here plus WALK_MARGIN_BYTES. Asserted under the shipped limit, so the
    tests that set it really lower it."""
    limit = childs_start_bytes() + WALK_MARGIN_BYTES
    assert limit < extractor.TGZ_ADDRESS_SPACE_BYTES, limit
    return limit
