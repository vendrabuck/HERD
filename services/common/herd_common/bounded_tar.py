"""The one bounded reader of an uploaded tar: a header check and a read bound.

A pax extended header (types x and g, and Solaris X) or a GNU long name or long link
(types L and K) carries its record in the data that follows its 512-byte header block,
and tarfile reads that data before the member it describes exists to be checked
against any ceiling. A small, highly compressible archive can declare such a record of
hundreds of megabytes, and the reader would allocate all of it. A real pax header or
long name is well under a kilobyte. Two guards bound it (issues #1179, #1180, #1192,
and #1279):

- ``BoundedTarInfo`` refuses, with ``TarReadLimitError``, any such header whose
  declared size rounded up to the 512-byte block (``_block(size)``, the bytes tarfile
  reads for it) is over MAX_TAR_READ_BYTES. It runs in ``_proc_member``, once the
  header block is read and before any of the record is, so it does not depend on how
  tarfile reads the record. This is the bound since #1279: Python 3.13.18 reads an
  extended header's record in 1 MiB chunks (tarfile's ``_safe_read``, gh-151497)
  instead of in one read, and every chunk passes a per-read bound of 1 MiB.
- ``BoundedTarStream`` refuses any single read over MAX_TAR_READ_BYTES, and an
  unbounded read. On a tarfile that reads the record in one call (3.12, and 3.13
  before 3.13.18) it refused the same headers on its own; it stays as the second
  line, and it is what bounds a caller's own member reads (below).

Every reader of an uploaded tar opens it through ``open_bounded_tar``::

    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as raw:
        tf = open_bounded_tar(raw)

which is ``tarfile.open(fileobj=BoundedTarStream(raw), mode="r:", tarinfo=...)`` with
``BoundedTarInfo`` or a subclass of it, and maps ``TarReadLimitError`` to its own
refusal: execution's driver loader to its ``PackageLimitError``, inventory's driver
upload to a 422, ai-orchestrator's context file extractor to its ``ExtractionError``
(a 400). ai-orchestrator passes its own subclass, whose ceilings run first. Opening
with ``tarfile.open(mode="r:gz")`` instead reads through tarfile's own gzip stream,
which the read bound cannot see, so do not swap it back.

The stream bounds one read, not how far the stream goes: many reads under the bound
can still pass over any amount of data. ``BoundedTarWalk`` (below, issue #1649) bounds
that and the rest of one walk with ceilings its caller passes: the entries, the bytes
the decompressed stream produces (a backward seek counted as reading again from the
start), the extended header bytes in front of one member, and the pax global header
bytes; it refuses sparse members and a pax global header that sets a member size, and
it holds one member at a time (see its docstring for what tarfile reads ahead). The
two driver package readers walk through it with ``DRIVER_PACKAGE_CEILINGS``:
execution's extraction (``driver_loader._extract_tar_gz``) and inventory's metadata
read (``driver_service._read_tar_metadata``). ai-orchestrator's extractor keeps its own
walk of the same shape in its capped child, with its own position ceiling
(``_CeilingStream``, issue #1195) and header ceilings (``_BoundedTarInfo``, issue
#1201).

That mode also turned a body that is not gzip into ``tarfile.ReadError`` at the open. A
hand-opened ``GzipFile`` reads lazily and raises its own errors at whichever read first
meets the fault: ``BadGzipFile`` (an ``OSError``) for a body that is not gzip or fails
its checksum, ``EOFError`` for a stream that ends early, ``zlib.error`` for corrupt
data. Each reader decides what those become: execution re-raises an ``OSError`` from
the open as ``tarfile.ReadError`` and its load path treats any extraction failure as a
broken package, inventory's metadata read takes any failure as no metadata, and
ai-orchestrator's extractor raises all three as ``tarfile.ReadError``.

The read bound relies on tarfile's other read sizes: a header block is 512 bytes and
member data is copied in chunks of at most 16 KiB, so a well-formed package never
reaches it. If a future tarfile read member data in one call, a member larger than the
bound would be refused; execution's ``test_member_data_larger_than_the_read_bound_extracts``
and the long-name tests fail if that ever changes. A caller that reads a member itself
passes its read size through to this stream: ``extractfile(member).read(n)`` reaches it
as one read of up to ``n`` bytes, and ``read()`` as one read of the member's whole size.
Such a caller must either bound the member at or under MAX_TAR_READ_BYTES first, as
inventory's metadata read does, or read the member in chunks of at most
MAX_TAR_READ_BYTES, as ai-orchestrator's extractor does for a text member that may be
several megabytes.

Limits. ``BoundedTarInfo`` overrides tarfile's private ``_proc_member`` and uses its
private ``_block``; both are the same in 3.12 to 3.14, and
``test_tarfile_still_has_the_methods_bounded_tar_info_uses`` fails if an upgrade
renames them. The header check bounds one extended header, not a run of them in front
of one member (each passes on its own; ``BoundedTarWalk`` and ai-orchestrator's
subclass bound the run) and not what tarfile builds from a record it read. A tarfile
that read a record by some path other than ``_proc_member`` would bypass the header
check and meet only the stream's per-read bound.
"""

import io
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

MAX_TAR_READ_BYTES = 1024 * 1024

# The HERD-authored description of a refused read; each caller wraps it in its own
# sentence (execution: "Driver package has a <this>; nothing was extracted").
TAR_READ_LIMIT_TEXT = (
    f"tar header record over {MAX_TAR_READ_BYTES} bytes (a pax extended header or GNU long name)"
)


class TarReadLimitError(ValueError):
    """A tar header record, or a single read from the stream, over MAX_TAR_READ_BYTES.

    The message is ``TAR_READ_LIMIT_TEXT``, HERD-authored, with no path in it.
    """


class _Readable(Protocol):
    def read(self, size: int = -1) -> bytes: ...

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int: ...

    def tell(self) -> int: ...


class BoundedTarStream:
    """The decompressed tar stream, refusing any single read over MAX_TAR_READ_BYTES.

    The second line behind ``BoundedTarInfo``: a tarfile that reads a pax or GNU
    long-name header's whole declared size in one call is refused at that call before
    anything is decompressed into memory for it. Every other read tarfile makes is a
    512-byte header block or a data chunk of at most its 16 KiB copy buffer, so a
    well-formed package never reaches the bound. An unbounded read (``read()`` or a
    negative size) is refused as well.
    """

    def __init__(self, raw: _Readable) -> None:
        self._raw = raw

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0 or size > MAX_TAR_READ_BYTES:
            raise TarReadLimitError(TAR_READ_LIMIT_TEXT)
        return self._raw.read(size)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()


# The header types whose record tarfile reads from the data after the header block:
# pax extended (x), pax global (g), Solaris extended (X), GNU long name (L), and GNU
# long link (K).
EXTENDED_HEADER_TYPES = frozenset(
    {
        tarfile.XHDTYPE,
        tarfile.XGLTYPE,
        tarfile.SOLARIS_XHDTYPE,
        tarfile.GNUTYPE_LONGNAME,
        tarfile.GNUTYPE_LONGLINK,
    }
)


class BoundedTarInfo(tarfile.TarInfo):
    """The TarInfo class every uploaded tar is opened with (issue #1279).

    tarfile builds every header through this class (``tarfile.open(tarinfo=...)``) and
    calls ``_proc_member`` once a header's 512-byte block is read and before any data
    of that header is. An extended header (``EXTENDED_HEADER_TYPES``) whose record,
    rounded up to the block tarfile reads, is over MAX_TAR_READ_BYTES is refused there,
    whatever size of reads tarfile would make for it. A subclass that adds its own
    checks runs them and then calls ``super()._proc_member``.
    """

    def _proc_member(self, archive):
        _refuse_an_oversized_record(self)
        return super()._proc_member(archive)


def _refuse_an_oversized_record(info: tarfile.TarInfo) -> None:
    """BoundedTarInfo's check: an extended header whose record, rounded up to the block
    tarfile reads for it, is over MAX_TAR_READ_BYTES raises TarReadLimitError."""
    if info.type in EXTENDED_HEADER_TYPES and info._block(info.size) > MAX_TAR_READ_BYTES:
        raise TarReadLimitError(TAR_READ_LIMIT_TEXT)


def open_bounded_tar(
    raw: _Readable, *, tarinfo: type[BoundedTarInfo] = BoundedTarInfo
) -> tarfile.TarFile:
    """Open the decompressed tar stream `raw` for reading through both guards.

    `tarinfo` must be ``BoundedTarInfo`` or a subclass of it; anything else is a
    ``TypeError``, so no caller can open an uploaded tar without the header check.
    """
    if not (isinstance(tarinfo, type) and issubclass(tarinfo, BoundedTarInfo)):
        raise TypeError("tarinfo must be BoundedTarInfo or a subclass of it")
    return tarfile.open(fileobj=BoundedTarStream(raw), mode="r:", tarinfo=tarinfo)


# --- The ceiling walk (issue #1649) ---
#
# open_bounded_tar bounds one header record and one read. It does not bound how many
# members an archive has, how many bytes the decompressed stream produces, how many
# extended header bytes come in front of one member, how many pax global header bytes
# the archive has, or what tarfile keeps of the members it has passed. BoundedTarWalk
# bounds all five with ceilings a caller passes. The stream ceiling counts every byte
# the stream below produces for the walk, a backward seek counted as reading again from
# the start; only the read-ahead the gzip layer keeps in its own buffer is not counted.


@dataclass(frozen=True)
class TarCeilings:
    """The ceilings of one BoundedTarWalk.

    - ``entries``: members the walk yields; the member after the last one allowed is
      refused before it is yielded.
    - ``stream_bytes``: the bytes the decompressed tar stream may produce for the walk:
      each byte read, each byte a forward seek passes over, and for a backward seek
      every byte from the start of the stream to its target, which a gzip stream
      decompresses again. Header blocks, extended headers, member data, and padding all
      count. A walk that only moves forward, and asks for nothing past the end of the
      stream, counts each byte once, so its count is its position.
    - ``member_header_bytes``: the pax extended headers (types x and X) and GNU long
      names and long links (L and K) in front of one member, together.
    - ``global_header_bytes``: the pax global headers (type g) of the whole archive,
      together.

    Both header ceilings count each header's declared size rounded up to the 512-byte
    block (``TarInfo._block``), the bytes tarfile reads and parses for it.
    """

    entries: int
    stream_bytes: int
    member_header_bytes: int
    global_header_bytes: int


# The ceilings both driver package readers walk with: inventory's read of
# driver_metadata.json at upload and execution's extraction at load. Fixed, not
# settings. The entry ceiling and the stream ceiling are execution's MAX_ARCHIVE_ENTRIES
# and its MAX_EXTRACTED_BYTES value, which ai-orchestrator's tgz reader also uses for
# both. A run of extended headers in front of one member may take what one such header
# could already take on its own (MAX_TAR_READ_BYTES), so the run ceiling refuses only a
# run of several. The pax global headers may take 4 KiB, ai-orchestrator's value:
# tarfile applies their records to every later member, so their size multiplies the
# walk's work by the entry count. git archive writes one of 52 bytes, which takes one
# block. An honest driver package (a few files, kilobytes) is far under every ceiling.
DRIVER_PACKAGE_CEILINGS = TarCeilings(
    entries=10_000,
    stream_bytes=100 * 1024 * 1024,
    member_header_bytes=MAX_TAR_READ_BYTES,
    global_header_bytes=4 * 1024,
)


class TarCeilingError(ValueError):
    """A BoundedTarWalk refused the archive at one of its ceilings.

    ``ceiling`` names it: ``entries``, ``stream-bytes``, ``member-headers``,
    ``global-headers``, ``global-size``, or ``sparse``. The message is HERD-authored,
    names the ceiling and, where it has one, its value, holds nothing from the archive,
    and reads after "Driver package has" (for example ``more than 10000 entries``); each
    caller wraps it in its own sentence.
    """

    def __init__(self, ceiling: str, text: str) -> None:
        super().__init__(text)
        self.ceiling = ceiling


def ceiling_text(ceiling: str, ceilings: TarCeilings) -> str:
    """The message a TarCeilingError for `ceiling` carries under `ceilings`."""
    texts = {
        "entries": f"more than {ceilings.entries} entries",
        "stream-bytes": (
            f"more than {ceilings.stream_bytes} bytes uncompressed, headers and padding included"
        ),
        "member-headers": (
            f"more than {ceilings.member_header_bytes} bytes of pax extended headers and "
            "GNU long names in front of one member"
        ),
        "global-headers": f"more than {ceilings.global_header_bytes} bytes of pax global headers",
        "global-size": "a pax global header that sets a member size, which is not supported",
        "sparse": "a sparse member, which is not supported",
    }
    return texts[ceiling]


class _WalkState:
    """One walk's ceilings and the running totals its TarInfo class keeps."""

    def __init__(self, ceilings: TarCeilings) -> None:
        self.ceilings = ceilings
        self.member_header_bytes = 0
        self.global_header_bytes = 0

    def refuse(self, ceiling: str) -> TarCeilingError:
        return TarCeilingError(ceiling, ceiling_text(ceiling, self.ceilings))


class _CeilingStream:
    """The decompressed tar stream, refusing to produce more than
    ``ceilings.stream_bytes`` for one walk.

    Every byte tarfile takes from the archive comes through ``read`` or is passed over
    by ``seek``: member data, the data of a member skipped by seeking forward (which
    gzip decompresses and discards), extended headers (read inside tarfile and never
    yielded as members), and padding. ``_work`` counts them: a read counts the bytes
    it asks for, a forward seek the bytes it passes over, and a backward seek every
    byte from the start of the stream to its target, because a gzip stream seeks
    backward by decompressing again from its start (counted so even when the gzip
    layer could serve the seek from its buffer). A read or a seek that would take the
    count past the ceiling is refused before the stream moves; a seek that is not from
    the start, or to a position before it, is refused before it is counted.

    A walk that only moves forward, and asks for nothing past the end of the stream,
    counts each byte once, so its count is its position. tarfile seeks backward when a
    caller reads data the stream has already passed, and when its offset to the next
    header and the stream disagree: after a caller has made it read to the end of the
    archive (it then reads the end block again), or when a member's size is not the one
    it used to find the next header (a pax global ``size`` record, which
    ``_CeilingTarInfo`` refuses first). The gzip layer below decompresses ahead of the
    position into its own read buffer; that read-ahead is not counted. It sits inside
    ``BoundedTarStream``, which has already refused an unbounded read.
    """

    def __init__(self, raw: _Readable, state: _WalkState) -> None:
        self._raw = raw
        self._state = state
        self._work = 0

    def _charge(self, size: int) -> None:
        if self._work + size > self._state.ceilings.stream_bytes:
            raise self._state.refuse("stream-bytes")
        self._work += size

    def read(self, size: int = -1) -> bytes:
        self._charge(size)
        return self._raw.read(size)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        # tarfile seeks from the start only, to a position at or after it. Any other seek
        # is refused, as an OSError (io.UnsupportedOperation), before anything is
        # counted, so no seek goes unchecked and none lowers the count.
        if whence != io.SEEK_SET:
            raise io.UnsupportedOperation("the tar stream seeks from the start only")
        if offset < 0:
            raise io.UnsupportedOperation("the tar stream seeks to the start or after it")
        here = self._raw.tell()
        self._charge(offset - here if offset >= here else offset)
        return self._raw.seek(offset)

    def tell(self) -> int:
        return self._raw.tell()


# The extended header types counted against member_header_bytes; the pax global header
# (g) is counted against global_header_bytes.
_MEMBER_HEADER_TYPES = EXTENDED_HEADER_TYPES - {tarfile.XGLTYPE}


class _CeilingTarInfo(BoundedTarInfo):
    """The TarInfo class of a BoundedTarWalk; each walk uses a subclass of its own that
    carries the walk's state in ``_herd_walk`` (``_tarinfo_class``).

    tarfile builds every header through this class and calls ``_proc_member`` once a
    header's 512-byte block is read and before any of its data is. The check of
    ``BoundedTarInfo`` runs first, so a single extended header over MAX_TAR_READ_BYTES
    is refused with TarReadLimitError as it is without the walk; then the two header
    ceilings and the old GNU sparse type. ``_proc_builtin``, which tarfile calls for
    every member once its header is read, refuses the member while the archive's pax
    global headers hold a ``size`` record: tarfile finds the next header from the size
    in the member's own header block and then applies the global ``size`` to the
    member, so reading that member's data would leave the stream elsewhere than the
    next header, and tarfile would seek back to it. Of the records tarfile applies to
    every member, only ``size`` and the ``GNU.sparse.`` sizes change a member's size.
    The pax sparse formats are named only inside a pax header's records, so they are
    refused where tarfile hands them over
    (``_proc_gnusparse_00``, ``_01``, ``_10``), and ``_apply_pax_info`` refuses any
    other ``GNU.sparse.`` record, from an extended or a global header, before tarfile
    converts its value: a sparse map is read into Python lists that only the stream
    ceiling bounds, and GNU tar writes such records only for a sparse member. These
    are private tarfile methods, overridden as ai-orchestrator's tgz reader overrides
    them; a test fails if a Python upgrade renames them.
    """

    _herd_walk: _WalkState

    def _proc_member(self, archive):
        _refuse_an_oversized_record(self)
        walk = self._herd_walk
        if self.type in _MEMBER_HEADER_TYPES:
            walk.member_header_bytes += self._block(self.size)
            if walk.member_header_bytes > walk.ceilings.member_header_bytes:
                raise walk.refuse("member-headers")
        elif self.type == tarfile.XGLTYPE:
            walk.global_header_bytes += self._block(self.size)
            if walk.global_header_bytes > walk.ceilings.global_header_bytes:
                raise walk.refuse("global-headers")
        elif self.type == tarfile.GNUTYPE_SPARSE:
            raise walk.refuse("sparse")
        else:
            # A member: the run of extended headers in front of the next one starts here.
            walk.member_header_bytes = 0
        return super()._proc_member(archive)

    def _proc_builtin(self, archive):
        if "size" in archive.pax_headers:
            raise self._herd_walk.refuse("global-size")
        return super()._proc_builtin(archive)

    def _apply_pax_info(self, pax_headers, encoding, errors):
        if any(keyword.startswith("GNU.sparse.") for keyword in pax_headers):
            raise self._herd_walk.refuse("sparse")
        super()._apply_pax_info(pax_headers, encoding, errors)

    def _proc_gnusparse_00(self, next_info, raw_headers):
        raise self._herd_walk.refuse("sparse")

    def _proc_gnusparse_01(self, next_info, pax_headers):
        raise self._herd_walk.refuse("sparse")

    def _proc_gnusparse_10(self, next_info, pax_headers, archive):
        raise self._herd_walk.refuse("sparse")


def _tarinfo_class(state: _WalkState) -> type[_CeilingTarInfo]:
    return type("_WalkTarInfo", (_CeilingTarInfo,), {"_herd_walk": state})


class BoundedTarWalk:
    """One walk of a decompressed tar stream under TarCeilings (issue #1649).

    Usage::

        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as raw:
            with BoundedTarWalk(raw, DRIVER_PACKAGE_CEILINGS) as walk:
                for member in walk:
                    ...  # walk.tar.extractfile(member), or walk.tar.extractall(members=walk)

    The tar is opened through ``open_bounded_tar`` (so MAX_TAR_READ_BYTES still bounds
    one header record and one read) on ``_CeilingStream`` and with the walk's own
    ``_CeilingTarInfo``. Iterating yields each member once, in archive order, and
    refuses with TarCeilingError:

    - the member after ``ceilings.entries``, before it is yielded (``entries``);
    - a read or seek that would take the bytes the decompressed stream produces past
      ``ceilings.stream_bytes``, a backward seek counted as reading again from the
      start (``stream-bytes``);
    - more than ``ceilings.member_header_bytes`` of extended headers in front of one
      member (``member-headers``), or more than ``ceilings.global_header_bytes`` of pax
      global headers in the archive (``global-headers``), at the header block that
      passes it, before its record is read;
    - a member read while the pax global headers hold a ``size`` record
      (``global-size``), at the member's header block;
    - a sparse member, of any GNU format (``sparse``).

    tarfile appends every member it reads to ``TarFile.members``; the walk empties that
    list at each step, so it holds one member at a time, except in one case. When the
    caller makes tarfile read ahead during a step (``extractall``, in a link lookup for
    a hard or symbolic link that cannot be made on disk, loads the rest of the archive
    into that list), the members read ahead are taken out of the list and yielded in
    order, counted the same way; tarfile read them together, so the walk holds them
    until each is yielded, and the stream and header ceilings bound that read as they
    bound the walk. Reading the data of a member read ahead seeks back to it, which the
    stream ceiling counts as reading again from the start. The entry ceiling counts
    them only as they are yielded, so a caller that can make tarfile read ahead walks
    an archive it has already walked once, as execution's check pass does.
    ``extractall`` also keeps the directory members it extracted until it sets their
    attributes at the end, at most the entry ceiling of them.

    Errors other than the ceilings propagate unchanged: ``TarReadLimitError``, tarfile's
    own errors, and whatever the stream below raises (a gzip stream's ``BadGzipFile``,
    ``EOFError``, or ``zlib.error``); each caller decides what those become. Opening
    reads the first header, so a refusal or an error can come from the constructor.
    """

    def __init__(self, raw: _Readable, ceilings: TarCeilings) -> None:
        self.ceilings = ceilings
        self.entries = 0
        state = _WalkState(ceilings)
        self.tar = open_bounded_tar(_CeilingStream(raw, state), tarinfo=_tarinfo_class(state))

    def _count(self) -> None:
        self.entries += 1
        if self.entries > self.ceilings.entries:
            raise TarCeilingError("entries", ceiling_text("entries", self.ceilings))

    def __iter__(self) -> Iterator[tarfile.TarInfo]:
        tar = self.tar
        while (member := tar.next()) is not None:
            tar.members.clear()
            self._count()
            yield member
            if tar.members:
                ahead = list(tar.members)
                tar.members.clear()
                for member in ahead:
                    self._count()
                    yield member

    def __enter__(self) -> "BoundedTarWalk":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.tar.close()
