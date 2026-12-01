"""Text extraction for user-uploaded context files.

Supported types: .pdf, .txt, .md, .json, .xml, .tgz (tech support bundles).
No persistent storage: files are read into memory, extracted, and discarded.
Per-file and aggregate size caps defend against oversized uploads and
runaway token costs.

The PDF and tgz readers keep one invariant (issues #1202 and #1409): no upload of
either type, whatever its bytes, can make this process use memory or CPU past fixed
ceilings, because the parse never runs here. Each PDF is read in a child process
(``_pdf_child.py``) and each tgz or tar.gz in another (``_tgz_child.py``), both started
through ``capped_child.run_capped_child``; each child sets RLIMIT_AS, RLIMIT_CPU,
RLIMIT_FSIZE, RLIMIT_NOFILE, and RLIMIT_CORE on itself before it reads the upload, so the
kernel enforces them on every code path of the parser. This process bounds what it keeps
of a child's output, kills the child's process group at a wall-clock deadline, and runs
at most MAX_CONCURRENT_PDF_READS PDF children and MAX_CONCURRENT_FILE_READS reads of
every other type at once. The tgz walk also keeps its own code ceilings (issues #1192,
#1195, #1201; ``_tgz_child.read_tgz_text`` says how they combine), which give the fixed
400 details; the kernel's ceilings are the backstop behind them.

JSON is parsed and pretty-printed here, with two bounds of its own (issue #1202): the
pretty-printing stops once it passes the character budget, and a document nested too
deep to parse or print is returned as its raw text.
"""

import asyncio
import contextvars
import functools
import json
import logging
import os
from dataclasses import dataclass

from app.config import settings
from app.schemas.generate import ExtractedFile
from app.services import _pdf_child, _tgz_child
from app.services._tgz_child import decode_text as _decode_text
from app.services._tgz_child import extension as _extension
from app.services.capped_child import (
    Outcome,
    ReaderBusy,
    acquire,
    acquire_slot,
    run_capped_child,
)

logger = logging.getLogger(__name__)


SUPPORTED_EXTENSIONS = (".pdf", ".txt", ".md", ".json", ".xml", ".tgz", ".tar.gz")

# The PDF reader's ceilings (issue #1202). Fixed, not settings: each is set from
# measurement (docs/specs/ai-features.md, AI-UPLOAD-19 to AI-UPLOAD-22, has the
# numbers), and the compose memory limit is sized from them.
#
# The child's address space (RLIMIT_AS). Python with pdfplumber imported maps 47 MiB
# (VmPeak); 60 real PDFs of 100 KB to 28 MB read to the default character budget
# peaked at 202 MiB VmPeak, 187 MiB VmHWM (125 MiB VmPeak for the ones under the 5 MiB
# upload cap), so this is 2.5 times the largest honest peak measured.
PDF_ADDRESS_SPACE_BYTES = 512 * 1024 * 1024
# CPU seconds the child may use (RLIMIT_CPU soft; the hard limit is one second later).
# The slowest honest read under the upload cap took 5.05 CPU seconds (a 4 MB manual
# read to the budget); four times that.
PDF_CPU_SECONDS = 20
# Wall-clock seconds from the child's start to its end, the kill included: the CPU
# limit plus room for a loaded host.
PDF_WALL_SECONDS = 30
# Open descriptors in the child; enough for the imports, which open one file at a time.
PDF_NOFILE = 32
# PDF children running at once, service-wide, and how long a read waits for a slot.
MAX_CONCURRENT_PDF_READS = 2
PDF_SLOT_WAIT_SECONDS = 30
# Reads that may wait for a PDF slot at once; one more is refused at once. A waiting
# request holds its uploads (up to 25 MiB) in memory, so the line is bounded too.
MAX_PDF_READ_WAITERS = 8
# The reads of every other type get a pool of their own with the same shape, so no
# upload of another type can hold a PDF slot. A tgz is read in a capped child under a
# slot of this pool (issue #1409); the rest (JSON, text) run in this process, in a
# worker thread, so their memory is not under a kernel limit. A 5 MiB JSON array of
# small arrays grew the process by 159 MiB, measured.
MAX_CONCURRENT_FILE_READS = 2
FILE_SLOT_WAIT_SECONDS = 30
MAX_FILE_READ_WAITERS = 8
# Charged against the caller's daily AI token quota (when one is set) for a PDF or tgz
# read that ends at a resource limit (memory, the kernel's kill, CPU, or the deadline),
# so a user cannot hold the readers with hostile files for free: 20,000 tokens is the
# chars/4 estimate of the full default character budget (80,000 characters), what
# the largest honest upload could put in front of the model.
LIMIT_REFUSAL_CHARGE_TOKENS = 20_000

# The tgz reader's kernel ceilings (issue #1409). Fixed, not settings, each set from
# measurement (docs/specs/ai-features.md, AI-UPLOAD-26, has the numbers). They sit
# behind the walk's own code ceilings (_tgz_child.py), which refuse every hostile
# memory shape known with their own details first; the CPU an archive inside those
# ceilings can cost is bounded only by the byte ceiling, and so by these limits.
#
# The child's address space (RLIMIT_AS). The interpreter with the walk's modules
# imported maps 23 MiB (VmPeak); honest archives under the 5 MiB upload cap peaked at
# 27 MiB with the default character budget and 106 MiB with it raised to 10 million
# characters (ten million four-byte characters across nine members of a 43 KB upload,
# read whole; one such member read whole needs 31 MiB). 192 MiB is over 1.8 times the
# larger, and is what the compose memory arithmetic (AI-UPLOAD-22) already allows each
# read of the file pool, so moving the tgz walk into a child adds nothing to it.
TGZ_ADDRESS_SPACE_BYTES = 192 * 1024 * 1024
# CPU seconds the child may use (RLIMIT_CPU soft; the hard limit is one second later).
# The slowest honest walk measured, 10,000 PAX members with long UTF-8 names, took
# 0.51 CPU seconds; about ten times that.
TGZ_CPU_SECONDS = 5
# Wall-clock seconds from the child's start to its end, the kill included: the CPU
# limit plus room for a loaded host, as for the PDF child.
TGZ_WALL_SECONDS = 15
# Open descriptors in the child: its three pipes, and room for a lazy import.
TGZ_NOFILE = 16

PDF_MEMORY_DETAIL = (
    "The PDF needs more memory to read than the reader allows; nothing was extracted"
)
PDF_KILLED_DETAIL = (
    "The PDF reader was ended by the kernel (memory or hard CPU limit); nothing was extracted"
)
PDF_READER_FAILED_DETAIL = "The PDF reader failed; nothing was extracted"
PDF_READER_BUSY_DETAIL = "The PDF reader is busy; try again shortly"
FILE_READER_BUSY_DETAIL = "The file reader is busy; try again shortly"
PDF_UNAVAILABLE_DETAIL = "PDF extraction not available: pdfplumber is not installed"

TGZ_MEMORY_DETAIL = (
    "The tgz archive needs more memory to read than the reader allows; nothing was extracted"
)
TGZ_KILLED_DETAIL = (
    "The tgz reader was ended by the kernel (memory or hard CPU limit); nothing was extracted"
)
TGZ_READER_FAILED_DETAIL = "The tgz reader failed; nothing was extracted"

_PDF_CHILD_PATH = os.path.abspath(_pdf_child.__file__)
_TGZ_CHILD_PATH = os.path.abspath(_tgz_child.__file__)


def pdf_cpu_detail() -> str:
    return (
        f"The PDF needs more than {PDF_CPU_SECONDS} seconds of processing to read; "
        "nothing was extracted"
    )


def pdf_deadline_detail() -> str:
    return f"The PDF took longer than {PDF_WALL_SECONDS} seconds to read; nothing was extracted"


def tgz_cpu_detail() -> str:
    return (
        f"The tgz archive needs more than {TGZ_CPU_SECONDS} seconds of processing to read; "
        "nothing was extracted"
    )


def tgz_deadline_detail() -> str:
    return (
        f"The tgz archive took longer than {TGZ_WALL_SECONDS} seconds to read; "
        "nothing was extracted"
    )


class ExtractionError(Exception):
    """Raised for invalid, oversized, or unparsable files."""


class LimitRefusal(ExtractionError):
    """A read in a capped child that ended at a resource limit: memory, the kernel's
    kill, CPU, or the deadline. Still the 400 with its fixed detail; the route also
    charges LIMIT_REFUSAL_CHARGE_TOKENS against the caller's quota."""


class PdfLimitRefusal(LimitRefusal):
    """A PDF read that ended at a resource limit."""


class TgzLimitRefusal(LimitRefusal):
    """A tgz read that ended at a resource limit."""


class ExtractionBusy(Exception):
    """No reader slot came free in time, the waiting line is full, or the caller
    already holds a slot of the same pool (the route's 503)."""


class ExtractionUnavailable(Exception):
    """A reader itself failed: its child could not start, could not apply its limits,
    or broke the protocol, or (tgz) the walk raised an error it does not name (the
    route's 500)."""


@dataclass
class _Raw:
    filename: str
    data: bytes


async def _extract_pdf(data: bytes, budget: int, owner: object | None = None) -> str:
    """The PDF's text, read in a capped child, at most ``budget + 1`` characters.

    The child returns the text the reader before issue #1202 returned, cut one
    character past the budget, so ``extract_files`` sets the truncated flag exactly as
    before. Every other ending is a fixed refusal, logged by its outcome word only.
    ``owner`` (the caller's user id) may hold or wait for one PDF slot at a time.
    """
    try:
        async with acquire_slot(
            "pdf",
            MAX_CONCURRENT_PDF_READS,
            PDF_SLOT_WAIT_SECONDS,
            MAX_PDF_READ_WAITERS,
            owner=owner,
        ):
            result = await run_capped_child(
                _PDF_CHILD_PATH,
                [str(budget), str(PDF_ADDRESS_SPACE_BYTES), str(PDF_CPU_SECONDS), str(PDF_NOFILE)],
                data,
                wall_seconds=PDF_WALL_SECONDS,
                # An honest child writes at most budget + 1 characters of UTF-8 (four
                # bytes at most each, a lone surrogate three); a byte more is malformed.
                max_stdout_bytes=4 * (budget + 1),
                status_prefix=_pdf_child.STATUS_PREFIX,
                exit_codes=_pdf_child.EXIT_CODES,
            )
    except ReaderBusy as e:
        logger.warning("pdf read refused", extra={"outcome": "busy"})
        raise ExtractionBusy(PDF_READER_BUSY_DETAIL) from e

    outcome = result.outcome
    if outcome is Outcome.OK:
        try:
            return result.stdout.decode("utf-8", "surrogatepass")
        except UnicodeDecodeError:
            outcome = Outcome.MALFORMED
    logger.warning("pdf read refused", extra={"outcome": outcome.value})
    if outcome is Outcome.PARSE_ERROR:
        # Issue #1036: the parser's own text stays out of the 400 detail.
        raise ExtractionError(f"Failed to parse PDF ({result.class_name})")
    if outcome is Outcome.MEMORY:
        raise PdfLimitRefusal(PDF_MEMORY_DETAIL)
    if outcome is Outcome.KILLED:
        raise PdfLimitRefusal(PDF_KILLED_DETAIL)
    if outcome is Outcome.CPU:
        raise PdfLimitRefusal(pdf_cpu_detail())
    if outcome is Outcome.DEADLINE:
        raise PdfLimitRefusal(pdf_deadline_detail())
    if outcome is Outcome.UNAVAILABLE:
        raise ExtractionError(PDF_UNAVAILABLE_DETAIL)
    raise ExtractionUnavailable(PDF_READER_FAILED_DETAIL)


async def _extract_in_thread(raw: "_Raw", budget: int) -> str:
    """``_extract_one`` in a worker thread, holding a slot of the in-process pool until
    the thread itself ends. A cancelled request does not stop a thread, so the slot is
    given back by the thread's own completion, never by the cancellation: at most
    MAX_CONCURRENT_FILE_READS such reads run at once, whatever is cancelled."""
    try:
        release = await acquire(
            "file", MAX_CONCURRENT_FILE_READS, FILE_SLOT_WAIT_SECONDS, MAX_FILE_READ_WAITERS
        )
    except ReaderBusy as e:
        logger.warning("file read refused", extra={"outcome": "busy"})
        raise ExtractionBusy(FILE_READER_BUSY_DETAIL) from e
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    try:
        future = loop.run_in_executor(
            None, functools.partial(context.run, _extract_one, raw, budget)
        )
    except BaseException:
        release()
        raise

    def finished(done: asyncio.Future) -> None:
        release()
        # Retrieved here, so a read whose caller was cancelled logs nothing.
        if not done.cancelled():
            done.exception()

    future.add_done_callback(finished)
    return await asyncio.shield(future)


def _extract_json(data: bytes, budget: int) -> str:
    """Pretty-printed JSON, the output ``json.dumps(indent=2, sort_keys=True)`` gives,
    built one piece at a time and stopped once it passes ``budget`` characters (issue
    #1202): indentation grows with depth, so a 92 KB upload of nested arrays printed
    to 83 million characters. A document that is not JSON, or nested too deep to parse
    or print (RecursionError), is returned as its raw text."""
    text = _decode_text(data)
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return text
    parts: list[str] = []
    used = 0
    try:
        for chunk in json.JSONEncoder(indent=2, sort_keys=True).iterencode(parsed):
            parts.append(chunk)
            used += len(chunk)
            if used > budget:
                break
    except RecursionError:
        return text
    return "".join(parts)


async def _extract_tgz(data: bytes, budget: int, owner: object | None = None) -> str:
    """The tgz's text, read in a capped child (issue #1409), at most ``budget + 1``
    characters.

    No byte of the upload is decompressed or parsed in this process: the child runs
    ``_tgz_child.read_tgz_text``, the walk that ran here before, and returns its text
    cut one character past the budget, so ``extract_files`` sets the truncated flag
    exactly as before. The walk's own refusals come back by name and keep their fixed
    400 details; every other ending is a fixed answer, logged by its outcome word only.
    The read holds a slot of the ``file`` pool, at most one at a time per ``owner``
    (the caller's user id).
    """
    try:
        async with acquire_slot(
            "file",
            MAX_CONCURRENT_FILE_READS,
            FILE_SLOT_WAIT_SECONDS,
            MAX_FILE_READ_WAITERS,
            owner=owner,
        ):
            result = await run_capped_child(
                _TGZ_CHILD_PATH,
                [
                    str(budget),
                    str(settings.upload_max_file_bytes),
                    str(TGZ_ADDRESS_SPACE_BYTES),
                    str(TGZ_CPU_SECONDS),
                    str(TGZ_NOFILE),
                ],
                data,
                wall_seconds=TGZ_WALL_SECONDS,
                # An honest child writes at most budget + 1 characters of UTF-8, four
                # bytes at most each; a byte more is malformed.
                max_stdout_bytes=4 * (budget + 1),
                status_prefix=_tgz_child.STATUS_PREFIX,
                exit_codes=_tgz_child.EXIT_CODES,
                refusals=frozenset(_tgz_child.REFUSAL_DETAILS),
            )
    except ReaderBusy as e:
        logger.warning("tgz read refused", extra={"outcome": "busy"})
        raise ExtractionBusy(FILE_READER_BUSY_DETAIL) from e

    outcome = result.outcome
    if outcome is Outcome.OK:
        try:
            return result.stdout.decode("utf-8", "surrogatepass")
        except UnicodeDecodeError:
            outcome = Outcome.MALFORMED
    logger.warning("tgz read refused", extra={"outcome": outcome.value})
    if outcome is Outcome.REFUSED:
        raise ExtractionError(_tgz_child.REFUSAL_DETAILS[result.refusal])
    if outcome is Outcome.PARSE_ERROR:
        raise ExtractionError(_tgz_child.unreadable_detail(result.class_name))
    if outcome is Outcome.MEMORY:
        raise TgzLimitRefusal(TGZ_MEMORY_DETAIL)
    if outcome is Outcome.KILLED:
        raise TgzLimitRefusal(TGZ_KILLED_DETAIL)
    if outcome is Outcome.CPU:
        raise TgzLimitRefusal(tgz_cpu_detail())
    if outcome is Outcome.DEADLINE:
        raise TgzLimitRefusal(tgz_deadline_detail())
    raise ExtractionUnavailable(TGZ_READER_FAILED_DETAIL)


def _extract_one(raw: _Raw, remaining_budget: int) -> str:
    ext = _extension(raw.filename)
    if ext not in SUPPORTED_EXTENSIONS:
        raise ExtractionError(
            f"Unsupported file type '{ext}' for {raw.filename}. "
            f"Accepted: {', '.join(SUPPORTED_EXTENSIONS)}"
        )

    if ext == ".pdf":
        raise AssertionError("a PDF is read by _extract_pdf, in a capped child")
    if ext == ".tgz":
        raise AssertionError("a tgz is read by _extract_tgz, in a capped child")
    if ext == ".json":
        return _extract_json(raw.data, remaining_budget)
    return _decode_text(raw.data)


async def extract_files(
    uploads: list[tuple[str, bytes]], owner: object | None = None
) -> list[ExtractedFile]:
    """Extract text from each already-fully-read upload.

    A PDF is read in a capped child process (``_extract_pdf``), at most one at a time
    per ``owner``, and so is a tgz or tar.gz (``_extract_tgz``, issue #1409) under the
    ``file`` pool; every other type is extracted in a worker thread (issue #1195),
    under the same ``file`` pool (``_extract_in_thread``), so no extraction runs on the
    event loop and stalls every other request to the service, ``/health`` included.

    Re-checks the file-count and per-file size caps here as defense in
    depth. The caller is expected to have already enforced both, incrementally,
    while reading the request body (routes/generate.py's chunked
    `_read_uploads`, issue #705), so an oversized or excessive upload is
    rejected before it is ever fully buffered in memory; this function does
    not defend against that on its own, since by the time it runs, every
    upload in `uploads` is already fully read into memory.
    """
    if len(uploads) > settings.upload_max_files:
        raise ExtractionError(
            f"Too many files: limit is {settings.upload_max_files}, got {len(uploads)}"
        )

    results: list[ExtractedFile] = []
    remaining = settings.upload_max_extracted_chars

    for filename, data in uploads:
        if len(data) > settings.upload_max_file_bytes:
            raise ExtractionError(
                f"File '{filename}' is {len(data)} bytes, exceeds limit "
                f"of {settings.upload_max_file_bytes}"
            )
        if remaining <= 0:
            results.append(ExtractedFile(filename=filename, text="", truncated=True))
            continue

        ext = _extension(filename)
        if ext == ".pdf":
            text = await _extract_pdf(data, remaining, owner)
        elif ext == ".tgz":
            text = await _extract_tgz(data, remaining, owner)
        else:
            text = await _extract_in_thread(_Raw(filename=filename, data=data), remaining)
        truncated = False
        if len(text) > remaining:
            text = text[:remaining]
            truncated = True
        remaining -= len(text)
        results.append(ExtractedFile(filename=filename, text=text, truncated=truncated))

    return results


def render_file_context(files: list[ExtractedFile]) -> str:
    """Build a labeled block of extracted text to feed alongside the prompt."""
    if not files:
        return ""
    sections: list[str] = []
    for f in files:
        suffix = " (truncated)" if f.truncated else ""
        sections.append(f"=== FILE: {f.filename}{suffix} ===\n{f.text}")
    return "\n\n".join(sections)
