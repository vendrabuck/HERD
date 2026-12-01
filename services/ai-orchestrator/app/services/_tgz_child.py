"""The tgz reader, and the child process that runs it under kernel limits (issue #1409).

Usage, as ``app.services.capped_child`` starts it:

    python -I -B _tgz_child.py <budget> <max_member_bytes> <address_space_bytes> \
        <cpu_seconds> <nofile>

Every uploaded tgz (and tar.gz) is read here, in a child process, never in the service
process: no byte of an upload is decompressed by gzip or parsed by tarfile in the
service. The service imports this module only for its constants and details, and the
tests import it to drive the walk directly.

The walk keeps one invariant (issues #1192, #1195, #1201): the memory it holds is
bounded by constants independent of the archive's content, for every byte sequence a
client can upload, while an honest archive (git archive output with its small pax
global header, a PAX archive with long UTF-8 paths, a GNU archive of 10,000 members, a
text member of several megabytes) extracts unchanged. The constants are the ceilings
below, each refusing the whole file with a fixed 400 detail ending "nothing was
extracted"; ``read_tgz_text`` says how they combine. Those ceilings are code, and only
as good as the code that enforces them; the child adds the kernel's ceilings behind
them, so a gzip or tarfile path the code missed costs one capped, killable process
instead of the service's memory and CPU.

The child applies its resource limits before it reads a byte of the upload, as the PDF
child does (issue #1202):

- ``RLIMIT_AS`` (address space): an allocation past it fails, which Python raises as
  MemoryError and C code may answer with an abort or a segmentation fault;
- ``RLIMIT_CPU``: soft at ``cpu_seconds`` (the kernel sends SIGXCPU, whose default
  action ends the process) and hard one second later (SIGKILL);
- ``RLIMIT_FSIZE`` 0: the child cannot write a file (a pipe is not a file);
- ``RLIMIT_NOFILE``: a few descriptors;
- ``RLIMIT_CORE`` 0: no core file.

A limit that cannot be applied, or that reads back different, ends the child before
the upload is read, with the ``limits-failed`` status: the read fails closed. The
module's imports (the standard library and ``herd_common.bounded_tar``, which imports
only the standard library) load before the limits; that is fixed work that reads no
upload byte.

The child writes the extracted text to stdout and nothing else, then exactly one status
line to stderr, ``HERD-TGZ-STATUS <word>``, and exits with the code that belongs to the
word. A ceiling's refusal is ``refused <name>``, the name from ``REFUSAL_DETAILS``; an
archive that cannot be read is ``parse-error <ClassName>``, the class name only; an
exception the walk does not name is ``failed``, never its text. The parent parses only
that line and checks the code agrees.

It is started in isolated mode (``-I``, as the execution service starts its driver
sandbox, issue #1180), so no ``PYTHON*`` variable, user site directory, or current
directory reaches the interpreter, and with ``-B`` so it writes no bytecode. It imports
nothing from the service: it must not depend on settings or on the service's
environment, which it does not get; the per-file cap it needs comes as an argument.
"""

import codecs
import gzip
import io
import os
import re
import resource
import sys
import tarfile
import zlib
from typing import IO

from herd_common.bounded_tar import (
    TAR_READ_LIMIT_TEXT,
    BoundedTarInfo,
    TarReadLimitError,
    open_bounded_tar,
)

TEXT_EXTENSIONS = (".txt", ".md", ".json", ".xml", ".log", ".cfg", ".conf", ".yaml", ".yml")

# The refusal for a tgz holding a tar header record over herd_common's
# MAX_TAR_READ_BYTES (issue #1192).
TGZ_READ_LIMIT_DETAIL = f"The tgz archive has a {TAR_READ_LIMIT_TEXT}; nothing was extracted"

# Ceilings on one uploaded tgz (issue #1195), the driver loader's values
# (MAX_ARCHIVE_ENTRIES and MAX_EXTRACTED_BYTES in execution's driver_loader.py). They
# are fixed, not settings. Nothing else stops the walk of a hostile archive: the
# character budget advances only on text members, and a tar of empty members or of
# zeros compresses several hundred to one, so an upload under the per-file cap can
# hold millions of members or gigabytes of data to pass over.
MAX_TGZ_ENTRIES = 10_000
MAX_TGZ_DECOMPRESSED_BYTES = 100 * 1024 * 1024

TGZ_ENTRY_LIMIT_DETAIL = (
    f"The tgz archive has more than {MAX_TGZ_ENTRIES} entries; nothing was extracted"
)
TGZ_BYTES_LIMIT_DETAIL = (
    f"The tgz archive extends past {MAX_TGZ_DECOMPRESSED_BYTES} bytes uncompressed; "
    "nothing was extracted"
)

# Ceilings on what tarfile builds in memory from the headers of one uploaded tgz
# (issue #1201). The two ceilings above bound how many members there are and how far
# the stream moves, not what tarfile makes of the bytes it reads: it parses a header's
# records into Python objects at several times their size, it copies the pax global
# header's records into every member, and it reads a GNU sparse map into Python lists.
# Fixed, not settings.
#
# Both ceilings count the bytes tarfile reads and parses for a header: its declared size
# rounded up to the 512-byte block (TarInfo._block), because tarfile reads the whole
# block and parses pax records until the block ends or a NUL byte, so a header declaring
# 1 byte can carry up to 511 bytes of records.
#
# The extended headers in front of one member (pax extended headers and GNU long names
# and long links) may take at most MAX_TGZ_MEMBER_HEADER_BYTES together. They are
# counted together because tarfile reads a run of them by calling itself once per
# header, so every header of the run is held in memory until the member is reached.
# An honest run is a few kilobytes at most: measured runs were 3,011 bytes (GNU tar, a
# 3,000-byte path), 3,142 bytes (GNU tar with xattrs and an ACL), and 3,167 bytes
# (tarfile's PAX writer, non-ASCII path and owner names), each rounded to blocks.
MAX_TGZ_MEMBER_HEADER_BYTES = 64 * 1024
# The pax global headers of the whole archive may take at most this many bytes
# together, counted the same way. tarfile keeps their records for the rest of the walk
# and copies them into every later member. git archive writes one of 52 bytes (a commit
# id comment), which takes one 512-byte block.
MAX_TGZ_GLOBAL_HEADER_BYTES = 4 * 1024

TGZ_MEMBER_HEADER_LIMIT_DETAIL = (
    f"The tgz archive has more than {MAX_TGZ_MEMBER_HEADER_BYTES} bytes of pax extended "
    "headers and GNU long names in front of one member; nothing was extracted"
)
TGZ_GLOBAL_HEADER_LIMIT_DETAIL = (
    f"The tgz archive has more than {MAX_TGZ_GLOBAL_HEADER_BYTES} bytes of pax global "
    "headers; nothing was extracted"
)
# A sparse member of any GNU format (the old type S member with its extension blocks,
# and the pax formats 0.0, 0.1, and 1.0) is refused: its map is read into Python lists
# whose size only the stream ceiling bounds, about 18 bytes of memory for every 2 bytes
# of a 1.0 map. So is any pax record whose keyword starts with GNU.sparse., which GNU tar
# writes only for a sparse member: tarfile converts GNU.sparse.size and .realsize with a
# bare int(), and a value that is not a number answered a 500.
TGZ_SPARSE_DETAIL = (
    "The tgz archive has a sparse member, which is not supported; nothing was extracted"
)

# Each ceiling's refusal by the name the child's status line carries (``refused
# <name>``), and its fixed 400 detail. The parent accepts no other name.
REFUSAL_DETAILS = {
    "read-limit": TGZ_READ_LIMIT_DETAIL,
    "entries": TGZ_ENTRY_LIMIT_DETAIL,
    "bytes": TGZ_BYTES_LIMIT_DETAIL,
    "member-headers": TGZ_MEMBER_HEADER_LIMIT_DETAIL,
    "global-headers": TGZ_GLOBAL_HEADER_LIMIT_DETAIL,
    "sparse": TGZ_SPARSE_DETAIL,
}


def unreadable_detail(class_name: str) -> str:
    """The 400 detail of an archive that cannot be read: the class name only."""
    return f"Failed to read tgz archive ({class_name})"


# The extended header types counted against MAX_TGZ_MEMBER_HEADER_BYTES.
_MEMBER_HEADER_TYPES = (
    tarfile.XHDTYPE,
    tarfile.SOLARIS_XHDTYPE,
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
)
# Where _BoundedTarInfo keeps its two running totals: attributes of the TarFile being
# walked, so each walk has its own and concurrent walks share nothing.
_MEMBER_HEADER_BYTES_ATTR = "_herd_member_header_bytes"
_GLOBAL_HEADER_BYTES_ATTR = "_herd_global_header_bytes"

# The largest single read of one tgz member's data. The tar is read through
# BoundedTarStream, which refuses any single read over MAX_TAR_READ_BYTES, and one
# read of a member reaches the stream as one read of up to that size; a text member
# may be as large as the per-file cap, so it is read in chunks of this size. It
# must not exceed MAX_TAR_READ_BYTES.
_MEMBER_READ_CHUNK_BYTES = 64 * 1024

# What the gzip layer raises for a body that is not gzip (BadGzipFile, an OSError),
# ends early (EOFError), holds corrupt compressed data (zlib.error), or fails its
# checksum (BadGzipFile). It reads lazily, so any of these can come from any read.
_GZIP_FAILURES = (OSError, EOFError, zlib.error)

# A lone surrogate: what tarfile leaves in a member name for each byte it could not
# decode (it decodes names with the surrogateescape error handler).
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


class TgzRefusal(Exception):
    """The walk refused the archive; ``str()`` is the fixed 400 detail."""


class TgzCeilingRefusal(TgzRefusal):
    """An uploaded tgz passed a ceiling; ``word`` is its name in REFUSAL_DETAILS."""

    def __init__(self, word: str) -> None:
        super().__init__(REFUSAL_DETAILS[word])
        self.word = word


class TgzUnreadable(TgzRefusal):
    """An archive that cannot be read: a gzip failure, a tar error, or tarfile's
    recursion through a run of headers. ``class_name`` names the error, never its text."""

    def __init__(self, class_name: str) -> None:
        super().__init__(unreadable_detail(class_name))
        self.class_name = class_name


class _CeilingStream:
    """The decompressed tgz stream, refusing to move past MAX_TGZ_DECOMPRESSED_BYTES.

    Every byte tarfile takes from the archive comes through ``read`` or is passed over
    by ``seek``: member data that is read, the data of a skipped member (tarfile skips
    it by seeking forward, which decompresses and discards it), pax extended headers
    and GNU long names (read inside tarfile and never yielded as members, so no sum of
    member sizes counts them), and padding. Bounding the position bounds all of them,
    whatever a header declares. A read or a seek that would end past the ceiling is
    refused before the stream moves, so the bytes past it are never read through this
    stream. The gzip layer below decompresses ahead of the position into its own read
    buffer (8 KiB measured); that read-ahead is not counted.

    It sits inside ``BoundedTarStream``, which has already refused an unbounded read,
    so ``read`` is always given a real size.
    """

    def __init__(self, raw: gzip.GzipFile) -> None:
        self._raw = raw

    def _refuse_past_ceiling(self, end: int) -> None:
        if end > MAX_TGZ_DECOMPRESSED_BYTES:
            raise TgzCeilingRefusal("bytes")

    def read(self, size: int) -> bytes:
        self._refuse_past_ceiling(self._raw.tell() + size)
        return self._raw.read(size)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        # tarfile seeks from the start only. Any other seek is refused, as an OSError
        # the caller reads as an unreadable archive, so no seek goes unchecked.
        if whence != io.SEEK_SET:
            raise io.UnsupportedOperation("the tgz stream seeks from the start only")
        self._refuse_past_ceiling(offset)
        return self._raw.seek(offset)

    def tell(self) -> int:
        return self._raw.tell()


class _BoundedTarInfo(BoundedTarInfo):
    """The TarInfo class the tgz walk opens its archive with (issue #1201).

    It extends herd_common's ``BoundedTarInfo`` (issue #1279), whose check that one
    extended header's record is at most MAX_TAR_READ_BYTES runs after these ceilings,
    in ``super()._proc_member``; these ceilings are lower, so they refuse first.

    tarfile builds every header through this class (``TarFile.open(tarinfo=...)``), so
    these overrides see each header before tarfile acts on it. ``_proc_member`` is the
    hook tarfile's source names for a subclass; it runs once a header's 512-byte block is
    read and before any data of that header is, so the two header ceilings refuse
    before the stream moves past the header that passes them, and an old GNU sparse
    member is refused before its extension blocks are read. The ceilings count
    ``self._block(self.size)``, the bytes tarfile reads and parses, not the size the
    header declares. The pax sparse formats are named only inside a pax header's
    records, so they are refused where tarfile hands them over, in
    ``_proc_gnusparse_00``, ``_01``, and ``_10``: after the pax header and the member's
    own header are read and before the 1.0 map in the member's data is.
    ``_apply_pax_info`` refuses any other ``GNU.sparse.`` record, from an extended or a
    global header, before tarfile converts its value. These five are private tarfile
    methods; a test fails if a Python upgrade renames them or changes how tarfile calls
    them.
    """

    def _proc_member(self, archive):
        if self.type in _MEMBER_HEADER_TYPES:
            total = getattr(archive, _MEMBER_HEADER_BYTES_ATTR, 0) + self._block(self.size)
            if total > MAX_TGZ_MEMBER_HEADER_BYTES:
                raise TgzCeilingRefusal("member-headers")
            setattr(archive, _MEMBER_HEADER_BYTES_ATTR, total)
        elif self.type == tarfile.XGLTYPE:
            total = getattr(archive, _GLOBAL_HEADER_BYTES_ATTR, 0) + self._block(self.size)
            if total > MAX_TGZ_GLOBAL_HEADER_BYTES:
                raise TgzCeilingRefusal("global-headers")
            setattr(archive, _GLOBAL_HEADER_BYTES_ATTR, total)
        elif self.type == tarfile.GNUTYPE_SPARSE:
            raise TgzCeilingRefusal("sparse")
        else:
            # A member: the run of extended headers in front of the next one starts here.
            setattr(archive, _MEMBER_HEADER_BYTES_ATTR, 0)
        return super()._proc_member(archive)

    def _apply_pax_info(self, pax_headers, encoding, errors):
        if any(keyword.startswith("GNU.sparse.") for keyword in pax_headers):
            raise TgzCeilingRefusal("sparse")
        super()._apply_pax_info(pax_headers, encoding, errors)

    def _proc_gnusparse_00(self, next_info, raw_headers):
        raise TgzCeilingRefusal("sparse")

    def _proc_gnusparse_01(self, next_info, pax_headers):
        raise TgzCeilingRefusal("sparse")

    def _proc_gnusparse_10(self, next_info, pax_headers, archive):
        raise TgzCeilingRefusal("sparse")


def extension(filename: str) -> str:
    """An upload's or a member's extension, lower case; ``.tar.gz`` is ``.tgz``."""
    lower = filename.lower()
    if lower.endswith(".tar.gz"):
        return ".tgz"
    dot = lower.rfind(".")
    return lower[dot:] if dot >= 0 else ""


def decode_text(data: bytes) -> str:
    """UTF-8, or Latin-1 when the bytes are not UTF-8: every text upload is decoded
    this way, and a tgz member read to its end decodes the same (``_read_member``)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


def _starts_a_character(tail: bytes) -> bool:
    """Whether some continuation bytes complete `tail` into one valid UTF-8 character.

    Only the byte after a lead byte has a range that depends on the lead (E0, ED, F0,
    and F4 narrow it); every later continuation byte may be any of 0x80 to 0xBF.
    """
    seconds = range(0x80, 0xC0) if len(tail) == 1 else [None]
    for second in seconds:
        start = tail if second is None else tail + bytes([second])
        for extra in range(0, 3):
            try:
                if len((start + b"\x80" * extra).decode("utf-8")) == 1:
                    return True
            except UnicodeDecodeError:
                continue
    return False


def _latin1_prefix(f: IO[bytes], read: bytes, size: int, got: int, want: int) -> str:
    """A member's first `want` bytes (all of them when it is shorter) as Latin-1, one
    character a byte. `read` is the member's bytes read so far, `got` how many there
    are; the bytes still missing are read, _MEMBER_READ_CHUNK_BYTES at a time at most."""
    head = bytearray(read[:want])
    while len(head) < want and got < size:
        chunk = f.read(min(_MEMBER_READ_CHUNK_BYTES, size - got, want - len(head)))
        if not chunk:
            break
        got += len(chunk)
        head += chunk
    return head.decode("latin-1")


def _safe_member_name(name: str) -> str:
    """A tgz member's name with each undecodable byte shown as U+FFFD (issue #1196).

    tarfile turns a name byte that is not valid UTF-8 into a lone surrogate, which
    cannot be encoded as UTF-8, so the extracted text could not be sent to a provider
    or serialized. A name that decoded cleanly holds no surrogate and is returned as
    it is.
    """
    return _LONE_SURROGATE.sub("\ufffd", name)


def _read_member(f: IO[bytes], size: int, want: int) -> str:
    """The text of one tgz member of `size` bytes, at most its first `want` characters.

    The character budget counts characters, so the member is read by characters, not
    bytes (issue #1648): _MEMBER_READ_CHUNK_BYTES at a time through an incremental
    UTF-8 decoder, stopping once `want` characters are decoded or at the member's end.
    Before, it was read to a byte count, and a member of multi-byte characters came
    back shorter than the budget left while the walk went on to the next member. What
    is held is the text kept, at most `want` characters, and the one chunk being
    decoded.

    The text decodes as ``decode_text`` decodes a whole member, UTF-8 with a Latin-1
    fallback, judged on the bytes read: an invalid sequence anywhere in them, in the
    first chunk or a later one, makes the member Latin-1, one character a byte, and
    its first `want` bytes are returned. So a member read to its end decodes exactly as
    ``decode_text`` decodes it, one ending inside a character included (the decoder's
    final call raises). A read stopped before the end can stop inside a character; the
    decoder holds those bytes back (issue #1201), and they are dropped only when they
    can start a character. Bytes that never can (a lead byte whose next byte is out of
    its range, such as a CESU-8 surrogate, which the decoder buffers instead of
    raising) make the member Latin-1, as an invalid sequence elsewhere does. Bytes past
    the last chunk read are never seen: when the bytes read are UTF-8 up to a held-back
    tail that can begin a character, the member stays UTF-8 even where the member read
    whole would be Latin-1 (an invalid byte past the last chunk read, or a held lead
    byte whose continuation there is invalid); the cut and the `truncated` flag are
    exact either way (issue #1648).
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    pieces: list[str] = []
    chars = 0
    got = 0
    while chars < want and got < size:
        chunk = f.read(min(_MEMBER_READ_CHUNK_BYTES, size - got))
        if not chunk:
            break
        got += len(chunk)
        held_before, _ = decoder.getstate()
        try:
            text = decoder.decode(chunk, final=got >= size)
        except UnicodeDecodeError:
            # Every character kept so far is all of the text decoded (fewer than
            # `want`), so its UTF-8 encoding is the member's bytes before the held ones.
            read = "".join(pieces).encode("utf-8") + held_before + chunk
            return _latin1_prefix(f, read, size, got, want)
        piece = text[: want - chars]
        pieces.append(piece)
        chars += len(piece)
    held, _ = decoder.getstate()
    if held and not _starts_a_character(held):
        # The kept text is the member's first `chars` characters: at least `want` bytes
        # when the read stopped at `want` characters, and every byte read but the held
        # ones when it did not.
        return _latin1_prefix(f, "".join(pieces).encode("utf-8") + held, size, got, want)
    return "".join(pieces)


def read_tgz_text(data: bytes, remaining_budget: int, max_member_bytes: int) -> str:
    """Extract text members from a gzipped tar, stopping when the budget runs out.

    The child's walk; the service never calls it (issue #1409). A text member is read
    only when its size is at least 1 and at most ``max_member_bytes``, the service's
    per-file cap, which the parent passes as an argument.

    The tar is opened through ``herd_common.bounded_tar.open_bounded_tar``: a pax or
    GNU long-name header declaring more than MAX_TAR_READ_BYTES is refused with
    TGZ_READ_LIMIT_DETAIL at its header block, before it is read into memory, and no
    single read from the decompressed stream exceeds that bound (issues #1192 and
    #1279). Since issue #1201 the header ceilings below, both under that bound, refuse
    such a header first, so that refusal is the second line. Opening with
    ``tarfile.open(mode="r:gz")`` instead reads through tarfile's own gzip stream,
    which that bound cannot see.
    Every failure of the gzip layer is raised as ``tarfile.ReadError``, the class
    tarfile's gzip mode gives a body that is not gzip, so it ends as a TgzUnreadable
    like any other unreadable archive.

    The walk is bounded (issue #1195). Every member ``TarFile.next`` returns is counted,
    whatever its type or extension, and the member after MAX_TGZ_ENTRIES is refused
    with TGZ_ENTRY_LIMIT_DETAIL before another header is read. ``_CeilingStream``
    refuses, with TGZ_BYTES_LIMIT_DETAIL, any read or seek that would move the
    decompressed stream past MAX_TGZ_DECOMPRESSED_BYTES. Either refusal fails the file;
    no text is kept.

    The memory the walk holds is bounded by constants, whatever the archive's bytes
    are (issue #1201). The archive is opened with ``_BoundedTarInfo``, which refuses
    more than MAX_TGZ_MEMBER_HEADER_BYTES of extended headers in front of one member,
    more than MAX_TGZ_GLOBAL_HEADER_BYTES of pax global headers in the archive, and
    every sparse member, each with its own detail and nothing extracted; both header
    ceilings count each header's declared size rounded up to 512 bytes, which is what
    tarfile reads and parses. tarfile appends every member it reads to
    ``TarFile.members``; the walk never looks back, so it empties that list after each
    step and holds one member at a time. The pax records it parses for that member come
    from at most MAX_TGZ_MEMBER_HEADER_BYTES of extended header blocks in front of it
    and MAX_TGZ_GLOBAL_HEADER_BYTES of global header blocks in the archive; besides
    them the walk keeps the text extracted so far, which the character budget bounds.

    The text is cut only at the character budget (issue #1648). ``used`` is the length
    of the text so far, separators and member headers included. A text member is read
    to at most one character past the budget left after its separator and header
    (``_read_member``; none of it when the header alone passes the budget), so a member
    the budget cuts leaves the text longer than the budget, and one that ends exactly
    at the budget does not. The walk ends at the next text member once the text is
    longer than the budget, so no member follows a cut one, and a member after an exact
    fit still adds its separator and header. The text is longer than the budget exactly
    when the text of every member read whole would be, and it is the start of that
    text as long as each member decodes as it would whole (``_read_member`` says when
    one does not).

    tarfile reads a pax extended header or a GNU long name by calling itself for the
    header that follows, so a run of a few hundred of them in a row, a kilobyte or two
    compressed, ends in ``RecursionError``. That is not a ``tarfile.TarError``; it is
    caught here by name and ends as the same TgzUnreadable as any other archive that
    cannot be read, naming its own class.

    A ceiling raises TgzCeilingRefusal, an unreadable archive TgzUnreadable (each
    chained to the error behind it); any other exception propagates unchanged.
    """
    parts: list[str] = []
    used = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
            try:
                with open_bounded_tar(_CeilingStream(gz), tarinfo=_BoundedTarInfo) as tar:
                    entries = 0
                    while (member := tar.next()) is not None:
                        # tarfile keeps every member it reads; this walk never looks back.
                        tar.members.clear()
                        entries += 1
                        if entries > MAX_TGZ_ENTRIES:
                            raise TgzCeilingRefusal("entries")
                        if not member.isfile():
                            continue
                        if extension(member.name) not in TEXT_EXTENSIONS:
                            continue
                        if member.size <= 0 or member.size > max_member_bytes:
                            continue
                        if used > remaining_budget:
                            break
                        f = tar.extractfile(member)
                        if f is None:
                            continue
                        separator = "\n\n" if parts else ""
                        header = f"--- {_safe_member_name(member.name)} ---\n"
                        # One character past the budget, so a cut text is longer than
                        # the budget and one that fits exactly is not (issue #1648).
                        want = remaining_budget + 1 - used - len(separator) - len(header)
                        text = _read_member(f, member.size, want) if want > 0 else ""
                        parts.append(header + text)
                        used += len(separator) + len(header) + len(text)
            except _GZIP_FAILURES as e:
                raise tarfile.ReadError("not a readable gzip stream") from e
    except TarReadLimitError as e:
        raise TgzCeilingRefusal("read-limit") from e
    except (tarfile.TarError, RecursionError) as e:
        raise TgzUnreadable(type(e).__name__) from e
    return "\n\n".join(parts)


# --- The child process ---

STATUS_PREFIX = "HERD-TGZ-STATUS"

# Each status word and the exit code that must come with it. The words the PDF child
# also uses keep its codes.
EXIT_CODES = {
    "ok": 0,
    "parse-error": 2,
    "memory": 3,
    "limits-failed": 4,
    "usage": 6,
    "refused": 7,
    "failed": 8,
}

_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")

# Every fixed status line, built at import: the child may reach _finish with no memory
# left, and a line built then would raise MemoryError again and end the child with no
# status at all.
_LINES = {word: f"{STATUS_PREFIX} {word}\n".encode("ascii") for word in EXIT_CODES}
_REFUSED_LINES = {
    name: f"{STATUS_PREFIX} refused {name}\n".encode("ascii") for name in REFUSAL_DETAILS
}


def _finish(word: str, detail: str | None = None) -> None:
    """Write the status line and end the process at once, without cleanup.

    ``detail`` is the refusal's name for ``refused`` and the class name for
    ``parse-error``. ``os._exit`` skips interpreter shutdown, which needs memory the
    child may not have left after a MemoryError. If even the parse-error line cannot be
    built, the allocation that failed is the outcome: the child ends with the memory
    status.
    """
    line = _LINES[word]
    if word == "refused":
        line = _REFUSED_LINES[detail]
    elif detail is not None:
        try:
            name = detail if _CLASS_NAME.fullmatch(detail) else "Exception"
            line = f"{STATUS_PREFIX} {word} {name}\n".encode("ascii")
        except MemoryError:
            word, line = "memory", _LINES["memory"]
    os.write(2, line)
    os._exit(EXIT_CODES[word])


def caused_by_memory(error: BaseException) -> bool:
    """Whether a MemoryError is `error` or in its cause or context chain, followed at
    most 16 links: a refusal or a gzip failure raised while an allocation failed is the
    memory outcome, not the refusal."""
    seen = 0
    current: BaseException | None = error
    while current is not None and seen < 16:
        if isinstance(current, MemoryError):
            return True
        current = current.__cause__ or current.__context__
        seen += 1
    return False


def apply_limits(address_space_bytes: int, cpu_seconds: int, nofile: int) -> None:
    """Set the five limits as both soft and hard (CPU: hard one second later), then read
    them back. Raises ValueError or OSError if one cannot be set or reads back different."""
    wanted = [
        (resource.RLIMIT_AS, (address_space_bytes, address_space_bytes)),
        (resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1)),
        (resource.RLIMIT_FSIZE, (0, 0)),
        (resource.RLIMIT_NOFILE, (nofile, nofile)),
        (resource.RLIMIT_CORE, (0, 0)),
    ]
    for res, limits in wanted:
        resource.setrlimit(res, limits)
    for res, limits in wanted:
        if resource.getrlimit(res) != limits:
            raise OSError("a resource limit reads back different")


def main(argv: list[str]) -> None:
    try:
        values = [int(a) for a in argv[1:]]
        if len(values) != 5 or min(values) < 1:
            raise ValueError
        budget, max_member_bytes, address_space_bytes, cpu_seconds, nofile = values
    except ValueError:
        _finish("usage")
    try:
        apply_limits(address_space_bytes, cpu_seconds, nofile)
    except (ValueError, OSError):
        _finish("limits-failed")

    # From here on every instruction runs under the limits. The reserve is a megabyte
    # of address space freed before the status is written after a failure, so the
    # child has room to report even when the walk used everything the limit allows.
    reserve: bytearray | None = bytearray(1024 * 1024)
    try:
        import warnings

        warnings.simplefilter("ignore")
        data = sys.stdin.buffer.read()
        # One character past the budget, so the parent can tell a cut text from one
        # that fits exactly.
        text = read_tgz_text(data, budget, max_member_bytes)[: budget + 1]
        sys.stdout.buffer.write(text.encode("utf-8", "surrogatepass"))
        sys.stdout.buffer.flush()
    except MemoryError:
        reserve = None
        _finish("memory")
    except Exception as e:
        reserve = None
        try:
            memory = caused_by_memory(e)
        except MemoryError:
            memory = True
        if memory:
            _finish("memory")
        if isinstance(e, TgzCeilingRefusal):
            _finish("refused", e.word)
        if isinstance(e, TgzUnreadable):
            _finish("parse-error", e.class_name)
        # An exception the walk does not name: never turned into a refusal, and its
        # text stays here.
        _finish("failed")
    del reserve
    _finish("ok")


if __name__ == "__main__":
    main(sys.argv)
