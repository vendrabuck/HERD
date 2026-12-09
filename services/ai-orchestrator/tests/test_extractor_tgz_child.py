"""The tgz reader in a kernel-capped child process (issue #1409).

Sections, in order: no byte of a tgz is decompressed or parsed in the service process,
on any path into the extractor; the child's kernel limits end a read with a fixed
refusal (address space, a kill, CPU, the deadline) while this process survives
unchanged and no child is left; every other way the child can end maps to a fixed
answer with no file or exception text in it or in the log; the limits are in force
before the upload is read; refusals that need a ceiling raised still reach the parent
by name; honest archives read through the child exactly as the walk reads them, the
truncated flag included; and the reads hold a slot of the ``file`` pool, one per user,
never a PDF slot.

The parent-side protections shared with the PDF child (output caps, the group kill,
the empty environment, cancellation) are pinned in test_extractor_pdf.py against
``capped_child.run_capped_child`` itself.
"""

import asyncio
import gzip
import io
import logging
import os
import signal
import subprocess
import sys
import tarfile
import time
import uuid
import zlib

import pytest
from app import config as config_module
from app.services import _tgz_child, extractor
from app.services.capped_child import Outcome, classify, pool_state
from app.services.extractor import (
    FILE_READER_BUSY_DETAIL,
    TGZ_KILLED_DETAIL,
    TGZ_MEMORY_DETAIL,
    TGZ_READER_FAILED_DETAIL,
    ExtractionBusy,
    ExtractionError,
    ExtractionUnavailable,
    TgzLimitRefusal,
    _Raw,
    extract_files,
)
from herd_common.bounded_tar import MAX_TAR_READ_BYTES

from tests._tgz_helpers import address_space_past_the_childs_start, child_wrapper, walk
from tests.test_extractor_pdf import (
    _PARENT_GROWTH_KIB,
    _reset_peak,
    _vm_hwm_kib,
    _wait_gone,
    live_children,
)

pytestmark = pytest.mark.timeout(120)

_MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def no_child_outlives_the_test():
    """Kill, with its whole group, any child a test leaves behind, so a regression in
    the parent's own kill fails one test instead of leaking processes into the next."""
    before = live_children()
    yield
    for pid in live_children() - before:
        for kill in (os.killpg, os.kill):
            try:
                kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


# --- Archive builders ---


def _member(name: str, content: bytes, type_: bytes = tarfile.REGTYPE) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    info.type = type_
    return info.tobuf(format=tarfile.GNU_FORMAT) + content + b"\0" * (-len(content) % 512)


def _tgz(*members: bytes) -> bytes:
    return gzip.compress(b"".join(members) + b"\0" * 1024)


def _tarfile_tgz(members: list[tuple[str, bytes]], tar_format: int = tarfile.GNU_FORMAT) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tar_format) as tar:
        for name, content in members:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


_NOTES = _member("notes.txt", b"hello")
# Three members of four bytes a character, 1.2 million of them each, in a 15 KB upload.
# Read whole under a raised budget, the walk needs about 34 MiB above the child's start
# (measured on uv's 3.12.12 and 3.14.0 and the distribution's 3.12.3, whose starts are
# 39, 43, and 22 MiB); under the default budget it reads one character past the budget
# of the first (about 320 KB) and needs about 2.4 to 2.9 MiB above the start, 1 MiB of
# it the child's own reserve.
_WIDE_CHARS = 1_200_000
_WIDE_MEMBERS = 3
_WIDE = _tgz(
    *(_member(f"wide-{k}.log", "\U0001f600".encode() * _WIDE_CHARS) for k in range(_WIDE_MEMBERS))
)


# --- Nothing of a tgz is read in the service process ---


def _honest_and_refused() -> dict[str, tuple[str, bytes, str]]:
    """(upload name, bytes, the text or refusal detail the read must give)."""
    return {
        "honest": ("bundle.tgz", _tgz(_NOTES), "--- notes.txt ---\nhello"),
        "tar.gz-suffix": ("bundle.tar.gz", _tgz(_NOTES), "--- notes.txt ---\nhello"),
        "upper-case-suffix": ("BUNDLE.TGZ", _tgz(_NOTES), "--- notes.txt ---\nhello"),
        "pax-written-by-tarfile": (
            "bundle.tgz",
            _tarfile_tgz([("caf\u00e9/" * 60 + "n.txt", b"pax")], tarfile.PAX_FORMAT),
            "--- " + "caf\u00e9/" * 60 + "n.txt ---\npax",
        ),
        "entry-ceiling": (
            "bundle.tgz",
            gzip.compress(tarfile.TarInfo("a.bin").tobuf(format=tarfile.GNU_FORMAT) * 10_001),
            _tgz_child.TGZ_ENTRY_LIMIT_DETAIL,
        ),
        "not-gzip": ("bundle.tgz", b"not a real tgz", "Failed to read tgz archive (ReadError)"),
    }


async def test_no_tgz_byte_is_decompressed_or_parsed_in_the_service_process(monkeypatch):
    """Every way this process could decompress or parse a tgz is made to fail here:
    gzip's file and one-shot decompress, zlib's decompressor, tarfile's open and its
    TarFile, and the walk itself. Honest archives, under every name the dispatch knows
    a tgz by, still extract, and each refusal keeps its detail, so all of it ran in the
    child."""
    cases = _honest_and_refused()

    def refuse(*_args, **_kwargs):
        raise AssertionError("a tgz was read in the service process")

    monkeypatch.setattr(gzip.GzipFile, "__init__", refuse)
    monkeypatch.setattr(gzip, "decompress", refuse)
    monkeypatch.setattr(zlib, "decompressobj", refuse)
    monkeypatch.setattr(zlib, "decompress", refuse)
    monkeypatch.setattr(tarfile, "open", refuse)
    monkeypatch.setattr(tarfile.TarFile, "__init__", refuse)
    monkeypatch.setattr(_tgz_child, "read_tgz_text", refuse)

    for case, (name, data, expected) in cases.items():
        try:
            (got,) = await extract_files([(name, data)])
            answer = got.text
        except ExtractionError as e:
            answer = str(e)
        assert answer == expected, case


def test_the_in_process_dispatch_refuses_a_tgz():
    """The worker-thread path cannot read a tgz even if a caller sends one there."""
    with pytest.raises(AssertionError, match="capped child"):
        extractor._extract_one(_Raw("bundle.tgz", _tgz(_NOTES)), 1000)
    with pytest.raises(AssertionError, match="capped child"):
        extractor._extract_one(_Raw("bundle.tar.gz", _tgz(_NOTES)), 1000)


async def test_nested_archives_and_pdfs_in_a_tgz_are_not_read(monkeypatch):
    """A member that is itself a tgz, a tar.gz, or a PDF has no text extension, so the
    walk passes over it unread: nothing of it is decompressed or parsed, in the child or
    here, and no PDF child is started for it."""
    inner = _tgz(_member("inner.txt", b"INNER TEXT"))
    data = _tgz(
        _member("nested.tgz", inner),
        _member("nested.tar.gz", inner),
        _member("doc.pdf", b"%PDF-1.4 INNER TEXT"),
        _NOTES,
    )
    (got,) = await extract_files([("bundle.tgz", data)])
    assert got.text == "--- notes.txt ---\nhello"
    assert pool_state("pdf") is None


# --- The kernel's limits end a read with a fixed refusal ---


async def test_a_tgz_past_the_address_space_limit_is_refused_and_this_process_survives(
    monkeypatch,
):
    """The address space is lowered to the child's start on this interpreter plus a
    margin (issue #1894) and the character budget raised, so the walk of an honest
    wide-character archive needs more than the child may map. It ends with the fixed
    memory refusal, this process's resident peak does not move by the walk's size, and
    no child is left. The same archive under the same limit with the default budget
    extracts: that catches a child that starts but cannot finish an honest read under the
    limit; a child that cannot start already fails the refusal assertion above, which
    names the memory detail, not the reader failure."""
    monkeypatch.setattr(extractor, "TGZ_ADDRESS_SPACE_BYTES", address_space_past_the_childs_start())
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 10_000_000)
    children = live_children()
    base = _reset_peak()

    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("wide.tgz", _WIDE)])

    assert str(exc.value) == TGZ_MEMORY_DETAIL
    assert _vm_hwm_kib() - base < _PARENT_GROWTH_KIB
    assert live_children() == children

    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 80_000)
    (got,) = await extract_files([("wide.tgz", _WIDE)])
    # The member is read by characters (AI-UPLOAD-9, issue #1648): the file's text is
    # the budget's 80,000 characters, the header's 19 and 79,981 of the member's, cut.
    assert got.text == "--- wide-0.log ---\n" + "\U0001f600" * (80_000 - 19)
    assert got.truncated is True


async def test_the_shipped_address_space_reads_the_widest_honest_walk():
    """The control for the test above: under the shipped limit, the same walk with the
    budget raised extracts whole."""
    content = "\U0001f600" * _WIDE_CHARS
    text = await extractor._extract_tgz(_WIDE, 10_000_000)
    assert text == "\n\n".join(f"--- wide-{k}.log ---\n{content}" for k in range(_WIDE_MEMBERS))


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGSEGV], ids=["SIGKILL", "SIGSEGV"])
async def test_a_child_killed_mid_read_is_the_fixed_refusal(tmp_path, monkeypatch, sig):
    """The child is killed while it reads a member (the kernel's out-of-memory killer
    or the hard CPU limit sends SIGKILL; C code whose allocation failed may end with
    SIGSEGV): the read is the fixed "ended by the kernel" 400, and the child is gone.
    The child sets the signal to its default action and unblocks it before sending it
    (SIGKILL cannot be caught, ignored, or blocked), so the result does not depend on
    the disposition or the signal mask the test process passed on."""
    reset = (
        ""
        if sig == signal.SIGKILL
        else f"    signal.signal({int(sig)}, signal.SIG_DFL)\n"
        f"    signal.pthread_sigmask(signal.SIG_UNBLOCK, [{int(sig)}])\n"
    )
    prelude = (
        f"def die(*a, **k):\n{reset}    os.kill(os.getpid(), {int(sig)})\n"
        "child._read_member = die\n"
    )
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    children = live_children()
    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == TGZ_KILLED_DETAIL
    assert live_children() == children


async def test_a_walk_past_the_cpu_limit_is_the_fixed_refusal(tmp_path, monkeypatch):
    """A walk that spins is ended by the kernel at the CPU limit, lowered to one
    second here, with the fixed CPU 400 naming the limit. The wall clock is far above
    it, so a starved child on a busy host still meets the CPU limit first."""
    prelude = "def spin(*a, **k):\n    while True:\n        pass\nchild._read_member = spin\n"
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    monkeypatch.setattr(extractor, "TGZ_CPU_SECONDS", 1)
    monkeypatch.setattr(extractor, "TGZ_WALL_SECONDS", 60)
    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == (
        "The tgz archive needs more than 1 seconds of processing to read; nothing was extracted"
    )


async def test_a_walk_past_the_deadline_is_killed_with_the_fixed_refusal(tmp_path, monkeypatch):
    """A walk that waits without using CPU is killed at the wall-clock deadline, lowered
    to one second here, with the fixed deadline 400; the child is gone."""
    prelude = "def wait(*a, **k):\n    time.sleep(600)\nchild._read_member = wait\n"
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    monkeypatch.setattr(extractor, "TGZ_WALL_SECONDS", 1)
    children = live_children()
    start = time.monotonic()
    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == (
        "The tgz archive took longer than 1 seconds to read; nothing was extracted"
    )
    # The kill came at the lowered deadline, not at a longer one (ten times its margin).
    assert time.monotonic() - start < 10
    assert live_children() == children


def test_the_shipped_kernel_ceilings_are_the_pinned_values():
    assert extractor.TGZ_ADDRESS_SPACE_BYTES == 192 * _MIB
    assert extractor.TGZ_CPU_SECONDS == 5
    assert extractor.TGZ_WALL_SECONDS == 15
    assert extractor.TGZ_NOFILE == 16
    assert extractor.tgz_cpu_detail() == (
        "The tgz archive needs more than 5 seconds of processing to read; nothing was extracted"
    )
    assert extractor.tgz_deadline_detail() == (
        "The tgz archive took longer than 15 seconds to read; nothing was extracted"
    )


# --- Every other ending is a fixed answer with no file or exception text ---


async def test_an_error_the_walk_does_not_name_is_the_reader_failure_and_logs_no_text(
    tmp_path, monkeypatch, caplog
):
    """An exception the walk does not name, here a KeyError carrying text, is never
    turned into a refusal: the child reports only ``failed``, the request is the
    reader-failure 500, and neither the answer nor the log holds the text."""
    prelude = (
        "def broken(*a, **k):\n    raise KeyError('SECRETFILETEXT')\n"
        "child._safe_member_name = broken\n"
    )
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ExtractionUnavailable) as exc:
        await extract_files([("bundle.tgz", _tgz(_member("SECRETFILETEXT.txt", b"x")))])
    assert str(exc.value) == TGZ_READER_FAILED_DETAIL
    assert all("SECRETFILETEXT" not in r.getMessage() for r in caplog.records)
    refusals = [r for r in caplog.records if r.getMessage() == "tgz read refused"]
    assert [r.outcome for r in refusals] == ["failed"]


async def test_a_memory_error_in_the_walk_is_the_memory_refusal(tmp_path, monkeypatch):
    """In the service a MemoryError out of the walk propagated (AI-UPLOAD-10); in the
    child it is the limit doing its work, the fixed memory 400."""
    prelude = "def broken(*a, **k):\n    raise MemoryError\nchild._safe_member_name = broken\n"
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == TGZ_MEMORY_DETAIL


async def test_a_memory_error_behind_a_named_error_is_the_memory_refusal(tmp_path, monkeypatch):
    """A ReadError the walk names, raised while an allocation failed, is the memory
    limit's 400 and not the archive's parse error: the child follows the cause chain."""
    prelude = (
        "import tarfile\n"
        "def broken(*a, **k):\n"
        "    raise tarfile.ReadError('x') from MemoryError()\n"
        "child._safe_member_name = broken\n"
    )
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    with pytest.raises(TgzLimitRefusal) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == TGZ_MEMORY_DETAIL


def _raised_from(outer: BaseException, cause: BaseException) -> BaseException:
    outer.__cause__ = cause
    return outer


def _raised_during(outer: BaseException, context: BaseException) -> BaseException:
    outer.__context__ = context
    return outer


def _a_cycle() -> BaseException:
    first, second = ValueError("a"), KeyError("b")
    first.__cause__ = second
    second.__cause__ = first
    return first


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (MemoryError(), True),
        (_raised_from(ValueError("w"), MemoryError()), True),
        (_raised_during(ValueError("w"), MemoryError()), True),
        (_raised_from(KeyError("w"), _raised_from(ValueError("m"), MemoryError())), True),
        (_raised_from(KeyError("w"), ValueError("m")), False),
        (KeyError("x"), False),
        (_a_cycle(), False),
    ],
    ids=["direct", "cause", "context", "nested", "no-memory-chain", "lone", "cycle"],
)
def test_caused_by_memory_follows_the_chain(error, expected):
    """A MemoryError anywhere in the cause or context chain, to 16 links, is the
    memory outcome; a chain without one, or a cycle, ends and is not."""
    assert _tgz_child.caused_by_memory(error) is expected


async def test_a_refusal_logs_its_outcome_word_and_no_file_text(caplog):
    data = _tgz(_member("SECRETFILETEXT.txt", b"SECRETFILETEXT"), _member("s", b"", b"S"))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ExtractionError) as exc:
        await extract_files([("bundle.tgz", data)])
    assert str(exc.value) == _tgz_child.TGZ_SPARSE_DETAIL
    assert all("SECRETFILETEXT" not in r.getMessage() for r in caplog.records)
    refusals = [r for r in caplog.records if r.getMessage() == "tgz read refused"]
    assert [r.outcome for r in refusals] == ["refused"]


def _stand_in(tmp_path, body: str) -> str:
    path = tmp_path / "stand_in.py"
    path.write_text("import os, sys, time\nsys.stdin.buffer.read()\n" + body)
    return str(path)


_STAND_INS = {
    "a-refusal-by-name": (
        "os.write(2, b'HERD-TGZ-STATUS refused bytes\\n')\nos._exit(7)\n",
        ExtractionError,
        _tgz_child.TGZ_BYTES_LIMIT_DETAIL,
    ),
    "a-parse-error-by-class": (
        "os.write(2, b'HERD-TGZ-STATUS parse-error ReadError\\n')\nos._exit(2)\n",
        ExtractionError,
        "Failed to read tgz archive (ReadError)",
    ),
    "a-refusal-name-not-listed": (
        "os.write(2, b'HERD-TGZ-STATUS refused something-else\\n')\nos._exit(7)\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "a-refusal-with-the-wrong-exit-code": (
        "os.write(2, b'HERD-TGZ-STATUS refused bytes\\n')\nos._exit(2)\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "the-pdf-childs-word": (
        "os.write(2, b'HERD-TGZ-STATUS unavailable\\n')\nos._exit(5)\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "the-pdf-childs-prefix": (
        "os.write(2, b'HERD-PDF-STATUS ok\\n')\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "text-past-the-output-cap": (
        "os.write(1, b'x' * 4100)\nos.write(2, b'HERD-TGZ-STATUS ok\\n')\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "text-that-is-not-utf8": (
        "os.write(1, b'\\xff')\nos.write(2, b'HERD-TGZ-STATUS ok\\n')\n",
        ExtractionUnavailable,
        TGZ_READER_FAILED_DETAIL,
    ),
    "no-status": ("pass\n", ExtractionUnavailable, TGZ_READER_FAILED_DETAIL),
}


@pytest.mark.parametrize(("body", "raised", "detail"), _STAND_INS.values(), ids=_STAND_INS)
async def test_each_way_a_child_can_end_has_one_fixed_answer(
    tmp_path, monkeypatch, body, raised, detail
):
    """A stand-in child ends each way: a refusal is accepted only by a name the tgz
    child lists and with its exit code, a class name only as an identifier, and
    anything else, output past the cap (4 bytes a character of a 1,024-character
    budget) included, is the reader failure."""
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", _stand_in(tmp_path, body))
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 1023)
    with pytest.raises(raised) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert type(exc.value) is raised
    assert str(exc.value) == detail


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    [
        (7, b"FAKE-STATUS refused bytes\n", (Outcome.REFUSED, "bytes")),
        (7, b"FAKE-STATUS refused read-limit\n", (Outcome.REFUSED, "read-limit")),
        (7, b"FAKE-STATUS refused unknown\n", (Outcome.MALFORMED, None)),
        (7, b"FAKE-STATUS refused Bytes\n", (Outcome.MALFORMED, None)),
        (7, b"FAKE-STATUS refused bytes extra\n", (Outcome.MALFORMED, None)),
        (7, b"FAKE-STATUS refused\n", (Outcome.MALFORMED, None)),
        (2, b"FAKE-STATUS refused bytes\n", (Outcome.MALFORMED, None)),
        (8, b"FAKE-STATUS failed\n", (Outcome.FAILED, None)),
        (8, b"FAKE-STATUS failed KeyError\n", (Outcome.MALFORMED, None)),
        (0, b"FAKE-STATUS failed\n", (Outcome.MALFORMED, None)),
        (2, b"FAKE-STATUS parse-error RecursionError\n", (Outcome.PARSE_ERROR, "RecursionError")),
        (5, b"FAKE-STATUS unavailable\n", (Outcome.MALFORMED, None)),
    ],
)
def test_the_tgz_status_is_read_strictly(returncode, stderr, expected):
    refusals = frozenset(_tgz_child.REFUSAL_DETAILS)
    assert classify(returncode, stderr, "FAKE-STATUS", _tgz_child.EXIT_CODES, refusals) == expected


def test_the_pdf_child_cannot_report_a_refusal_or_a_failure():
    """The new words are the tgz child's: under the PDF child's exit codes, or with no
    refusal names allowed, they are malformed."""
    from app.services import _pdf_child

    for line, code in ((b"S refused bytes\n", 7), (b"S failed\n", 8)):
        assert classify(code, line, "S", _pdf_child.EXIT_CODES) == (Outcome.MALFORMED, None)
    no_names = classify(7, b"S refused bytes\n", "S", _tgz_child.EXIT_CODES)
    assert no_names == (Outcome.MALFORMED, None)


def test_every_refusal_has_a_fixed_status_line_and_detail():
    for name, detail in _tgz_child.REFUSAL_DETAILS.items():
        assert _tgz_child._REFUSED_LINES[name] == f"HERD-TGZ-STATUS refused {name}\n".encode()
        assert str(_tgz_child.TgzCeilingRefusal(name)) == detail
        assert detail.endswith("; nothing was extracted")


def test_a_child_given_the_wrong_arguments_reads_nothing():
    """The child refuses an argument list it cannot use with the usage status before it
    applies a limit or reads a byte."""
    for argv in ([], ["1", "2", "3", "4"], ["1", "2", "3", "4", "x"], ["1", "2", "3", "4", "0"]):
        done = subprocess.run(
            [sys.executable, "-I", "-B", extractor._TGZ_CHILD_PATH, *argv],
            input=b"",
            capture_output=True,
            timeout=30,
            env={},
            cwd="/",
        )
        assert (done.returncode, done.stderr) == (6, b"HERD-TGZ-STATUS usage\n"), argv
        assert done.stdout == b""


# --- The limits are in force before the upload is read ---

_LIMITS_GUARD = """
def limits_in_force():
    return (
        resource.getrlimit(resource.RLIMIT_AS) == (%(as_)d, %(as_)d)
        and resource.getrlimit(resource.RLIMIT_CPU) == (%(cpu)d, %(cpu)d + 1)
        and resource.getrlimit(resource.RLIMIT_FSIZE) == (0, 0)
        and resource.getrlimit(resource.RLIMIT_NOFILE) == (%(nofile)d, %(nofile)d)
        and resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    )

class GuardedStdin:
    def __init__(self, real):
        self._real = real

    @property
    def buffer(self):
        if not limits_in_force():
            raise RuntimeError("the upload was read before the limits")
        return self._real.buffer

real_walk = child.read_tgz_text

def guarded_walk(*args):
    if not limits_in_force():
        raise RuntimeError("the walk ran before the limits")
    return real_walk(*args)

assert not limits_in_force()
sys.stdin = GuardedStdin(sys.stdin)
child.read_tgz_text = guarded_walk
"""


async def test_the_child_applies_every_limit_before_it_reads_the_upload(tmp_path, monkeypatch):
    """The wrapper refuses to hand over the upload, and to walk it, unless all five
    limits are in force at the values the parent passed: an honest read through it
    succeeds only if the child applies them first."""
    guard = _LIMITS_GUARD % {
        "as_": extractor.TGZ_ADDRESS_SPACE_BYTES,
        "cpu": extractor.TGZ_CPU_SECONDS,
        "nofile": extractor.TGZ_NOFILE,
    }
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, guard))
    (got,) = await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert got.text == "--- notes.txt ---\nhello"


@pytest.mark.parametrize(
    "prelude",
    [
        "def refuse(*a):\n    raise OSError('no')\nresource.setrlimit = refuse\n",
        "resource.getrlimit = lambda r: (1, 1)\n",
    ],
    ids=["setrlimit-fails", "limit-reads-back-different"],
)
async def test_a_child_that_cannot_apply_its_limits_reads_nothing(tmp_path, monkeypatch, prelude):
    """Fail closed: a limit that cannot be set, or reads back different, ends the child
    before the upload is read; the request is the reader failure, never a read without
    limits."""
    # A walk would answer text, so a child that went on without its limits would be a
    # 200, not the same 500 as the refusal.
    prelude += (
        "def not_read(*a):\n    return 'walked without limits'\nchild.read_tgz_text = not_read\n"
    )
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, prelude))
    with pytest.raises(ExtractionUnavailable) as exc:
        await extract_files([("bundle.tgz", _tgz(_NOTES))])
    assert str(exc.value) == TGZ_READER_FAILED_DETAIL


# --- Refusals that need a ceiling raised still reach the parent by name ---

_RAISED_HEADER_CEILINGS = (
    f"child.MAX_TGZ_MEMBER_HEADER_BYTES = {64 * MAX_TAR_READ_BYTES}\n"
    f"child.MAX_TGZ_GLOBAL_HEADER_BYTES = {64 * MAX_TAR_READ_BYTES}\n"
)


async def test_the_read_bound_refusal_comes_back_from_the_child(tmp_path, monkeypatch):
    """No upload reaches herd_common's read bound with the shipped header ceilings
    (AI-UPLOAD-8), so they are raised inside the child: the bound's refusal still comes
    back by name with its detail."""
    header = tarfile.TarInfo("././@header")
    header.type = tarfile.XHDTYPE
    header.size = 8 * MAX_TAR_READ_BYTES
    data = gzip.compress(
        header.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * header.size + _NOTES + b"\0" * 1024
    )
    monkeypatch.setattr(
        extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, _RAISED_HEADER_CEILINGS)
    )
    with pytest.raises(ExtractionError) as exc:
        await extract_files([("bundle.tgz", data)])
    assert type(exc.value) is ExtractionError
    assert str(exc.value) == _tgz_child.TGZ_READ_LIMIT_DETAIL


async def test_the_recursion_refusal_comes_back_from_the_child(tmp_path, monkeypatch):
    record = _member("././@PaxHeader", b"13 comment=x\n", tarfile.XHDTYPE)
    data = _tgz(record * sys.getrecursionlimit(), _NOTES)
    monkeypatch.setattr(
        extractor, "_TGZ_CHILD_PATH", child_wrapper(tmp_path, _RAISED_HEADER_CEILINGS)
    )
    with pytest.raises(ExtractionError) as exc:
        await extract_files([("bundle.tgz", data)])
    assert str(exc.value) == "Failed to read tgz archive (RecursionError)"


# --- Honest archives read through the child exactly as the walk reads them ---


def _honest_archives() -> dict[str, bytes]:
    return {
        "one-member": _tgz(_NOTES),
        "mixed-members": _tgz(
            _member("a.txt", b"alpha\n"),
            _member("skip.bin", b"\x00\x01"),
            _member("empty.txt", b""),
            _member("sub/b.log", b"beta"),
            _member("c.yaml", "caf\u00e9: 1\n".encode()),
            _member("latin.cfg", b"r\xe9seau"),
        ),
        "wide-characters": _tgz(_member("w.txt", "\u65e5\u672c\U0001f600".encode() * 3000)),
        "many-members": _tgz(*(_member(f"d/m{i}.conf", b"line %d\n" % i) for i in range(400))),
        "pax-utf8-paths": _tarfile_tgz(
            [("donn\u00e9es/" * 40 + f"c{i}.txt", f"config {i}\n".encode()) for i in range(20)],
            tarfile.PAX_FORMAT,
        ),
        "large-member": _tgz(_member("big.log", b"0123456789abcdef\n" * 200_000)),
        "empty-archive": gzip.compress(b"\0" * 1024),
    }


@pytest.mark.parametrize("name", sorted(_honest_archives()))
async def test_honest_archives_read_through_the_child_as_the_walk_reads_them(name, monkeypatch):
    """For each archive and a budget past its text, at its text exactly, one short, and
    small: the text and the truncated flag extract_files gives through the child are
    the walk's text cut to the budget and whether the walk passed it, byte for byte."""
    data = _honest_archives()[name]
    full = walk(data, 10**9)
    for budget in sorted({10**9, max(len(full), 1), max(len(full) - 1, 1), 7}):
        monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", budget)
        (got,) = await extract_files([("bundle.tgz", data)])
        walked = walk(data, budget)
        assert (got.text, got.truncated) == (walked[:budget], len(walked) > budget), budget
        assert got.text.encode("utf-8") == walked[:budget].encode("utf-8")


async def test_a_second_file_gets_what_the_first_left(monkeypatch):
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", 20)
    data = _tgz(_NOTES)
    first, second, third = await extract_files(
        [("a.tgz", data), ("b.tar.gz", data), ("c.tgz", data)]
    )
    assert (first.text, first.truncated) == ("--- notes.txt ---\nhe", True)
    assert (second.text, second.truncated) == ("", True)
    assert (third.text, third.truncated) == ("", True)


# --- The reads hold a slot of the file pool, one per user ---


def _sleeping_child(tmp_path, seconds: float) -> str:
    return _stand_in(
        tmp_path,
        f"time.sleep({seconds})\nos.write(1, b'done')\nos.write(2, b'HERD-TGZ-STATUS ok\\n')\n",
    )


async def _until(predicate, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.005)


def _holds(owner) -> bool:
    state = pool_state("file")
    return state is not None and owner in state[3]


@pytest.mark.timeout(30)
async def test_one_tgz_read_at_a_time_per_user_and_never_a_pdf_slot(tmp_path, monkeypatch):
    """A user with a tgz read in flight who starts another is refused at once with the
    file reader's busy answer, while another user reads beside them; the PDF pool is
    never touched, so tgz uploads cannot hold PDF reads; once the first read ends the
    same user reads again and the pool is whole."""
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", _sleeping_child(tmp_path, 1))
    alice, bob = uuid.uuid4(), uuid.uuid4()
    first = asyncio.ensure_future(extract_files([("a.tgz", b"x")], owner=alice))
    await _until(lambda: _holds(alice))

    start = time.monotonic()
    with pytest.raises(ExtractionBusy) as exc:
        await extract_files([("b.tgz", b"x")], owner=alice)
    assert str(exc.value) == FILE_READER_BUSY_DETAIL
    assert time.monotonic() - start < 0.5

    other = await extract_files([("c.tar.gz", b"x")], owner=bob)
    assert other[0].text == "done"
    assert (await first)[0].text == "done"
    assert pool_state("pdf") is None
    assert pool_state("file") == (2, 2, 0, frozenset())
    assert (await extract_files([("d.tgz", b"x")], owner=alice))[0].text == "done"
    assert pool_state("file") == (2, 2, 0, frozenset())


@pytest.mark.timeout(60)
async def test_at_most_the_cap_of_tgz_children_run_at_once(tmp_path, monkeypatch):
    """Five reads at once, of five users, with the cap of two and a line of eight: no
    more than two children ever exist, every read waits its turn and reads, and no
    child or slot is left after."""
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", _sleeping_child(tmp_path, 0.5))
    children = live_children()
    reads = [
        asyncio.ensure_future(extract_files([(f"d{i}.tgz", b"x")], owner=uuid.uuid4()))
        for i in range(5)
    ]
    most = 0
    while not all(r.done() for r in reads):
        most = max(most, len(live_children() - children))
        await asyncio.sleep(0.01)
    results = await asyncio.gather(*reads)
    assert most == 2
    assert [r[0].text for r in results] == ["done"] * 5
    assert pool_state("file") == (2, 2, 0, frozenset())
    assert live_children() == children


@pytest.mark.timeout(30)
async def test_cancelling_a_tgz_read_kills_the_child_and_gives_back_the_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(extractor, "_TGZ_CHILD_PATH", _sleeping_child(tmp_path, 600))
    owner = uuid.uuid4()
    children = live_children()
    task = asyncio.ensure_future(extract_files([("a.tgz", b"x")], owner=owner))
    await _until(lambda: bool(live_children() - children))
    (pid,) = live_children() - children
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _wait_gone(pid)
    assert live_children() == children
    assert pool_state("file") == (2, 2, 0, frozenset())
