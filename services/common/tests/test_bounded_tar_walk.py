"""herd_common.bounded_tar.BoundedTarWalk: the ceiling walk both driver package readers
share (issue #1649).

Every archive here is built in the test. The walk reads a decompressed tar stream, so
most tests hand it one directly through ``_Counting``, which records the furthest
position any read or seek reached: a hostile archive is refused after at most a
stated number of bytes, asserted on that count, never on a clock. Small ceilings
(``SMALL``) put each boundary a few blocks away; the driver values themselves are
pinned in ``test_the_driver_package_ceilings_are_the_documented_values`` and used
wherever an archive at them is cheap. The readers' own refusals are pinned with the
readers: execution's tests/test_driver_archive_ceilings.py and inventory's
tests/test_driver_archive_ceilings.py.
"""

import gzip
import inspect
import io
import sys
import tarfile

import pytest
from herd_common.bounded_tar import (
    DRIVER_PACKAGE_CEILINGS,
    MAX_TAR_READ_BYTES,
    BoundedTarWalk,
    TarCeilingError,
    TarCeilings,
    TarReadLimitError,
    _CeilingTarInfo,
    ceiling_text,
)
from herd_common.collector_off import collector_off

SMALL = TarCeilings(
    entries=4, stream_bytes=64 * 1024, member_header_bytes=2048, global_header_bytes=1024
)
# Ceilings no test archive reaches, for measuring how far an honest walk goes.
UNBOUNDED = TarCeilings(
    entries=10**9, stream_bytes=10**15, member_header_bytes=10**12, global_header_bytes=10**12
)
END = b"\0" * 1024


class _Counting:
    """A decompressed tar stream that records the furthest position reached and the
    work a gzip layer would have done.

    ``prefix`` is served first; past it, ``fill`` repeats up to ``length`` bytes, so an
    archive of any size costs nothing to build. ``high_water`` is the furthest position
    any read or seek reached. ``work`` counts what a gzip layer would have had to
    decompress: every byte read, every byte a forward seek passed, and for a backward
    seek every byte from the start to its target, which a gzip stream decompresses
    again. For a walk that only moves forward the two are equal.
    ``work_after_backward_seeks`` holds ``work`` as each backward seek left it.
    """

    def __init__(self, prefix: bytes, length: int | None = None, fill: bytes = b"\0") -> None:
        self._prefix = prefix
        self._length = len(prefix) if length is None else length
        self._fill = fill
        self._pos = 0
        self.high_water = 0
        self.work = 0
        self.backward_seeks = 0
        self.work_after_backward_seeks: list[int] = []

    def _byte_slice(self, start: int, end: int) -> bytes:
        out = bytearray()
        if start < len(self._prefix):
            out += self._prefix[start : min(end, len(self._prefix))]
            start = len(self._prefix)
        while start < end:
            offset = (start - len(self._prefix)) % len(self._fill)
            piece = self._fill[offset : offset + (end - start)]
            out += piece
            start += len(piece)
        return bytes(out)

    def read(self, size: int = -1) -> bytes:
        end = min(self._pos + size, self._length)
        data = self._byte_slice(self._pos, end) if end > self._pos else b""
        self.work += len(data)
        self._pos = max(self._pos, end)
        self.high_water = max(self.high_water, self._pos)
        return data

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        assert whence == io.SEEK_SET
        target = min(offset, self._length)
        if offset < self._pos:
            self.backward_seeks += 1
            self.work += target
            self.work_after_backward_seeks.append(self.work)
        else:
            self.work += target - min(self._pos, self._length)
        self._pos = offset
        self.high_water = max(self.high_water, target)
        return offset

    def tell(self) -> int:
        return self._pos


def _header(name: str, size: int = 0, type_: bytes = tarfile.REGTYPE) -> bytes:
    """One 512-byte tar header declaring `size` bytes, with no data after it."""
    info = tarfile.TarInfo(name)
    info.size = size
    info.type = type_
    return info.tobuf(format=tarfile.GNU_FORMAT)


def _padded(data: bytes) -> bytes:
    return data + b"\0" * ((512 - len(data) % 512) % 512)


def _member(name: str, data: bytes = b"") -> bytes:
    return _header(name, len(data)) + _padded(data)


def _record(type_: bytes, data: bytes, name: str = "././@Header") -> bytes:
    """A header of `type_` declaring len(data) bytes, then the data, padded."""
    return _header(name, len(data), type_) + _padded(data)


def _pax_record(keyword: bytes, value: bytes) -> bytes:
    body = b" " + keyword + b"=" + value + b"\n"
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


def _pax_records_of_length(total: int, keyword: bytes = b"comment") -> bytes:
    """Pax records of exactly `total` bytes: a run of 1000-byte comments, then one more."""
    out = b""
    i = 0
    while total - len(out) > 2000:
        out += _pax_record(keyword + b"%d" % i, b"c" * (1000 - 10 - len(keyword) - len(str(i))))
        i += 1
    rest = total - len(out)
    for value_length in range(max(rest - 30, 0), rest):
        record = _pax_record(keyword + b"%d" % i, b"c" * value_length)
        if len(record) == rest:
            return out + record
    raise AssertionError(f"no records of {total} bytes")


def _names(raw, ceilings: TarCeilings = SMALL) -> list[str]:
    with BoundedTarWalk(raw, ceilings) as walk:
        return [member.name for member in walk]


def _refusal(raw, ceilings: TarCeilings = SMALL) -> TarCeilingError:
    with pytest.raises(TarCeilingError) as exc:
        _names(raw, ceilings)
    return exc.value


# --- The ceilings and their texts -------------------------------------------------------


def test_the_driver_package_ceilings_are_the_documented_values():
    assert DRIVER_PACKAGE_CEILINGS == TarCeilings(
        entries=10_000,
        stream_bytes=104_857_600,
        member_header_bytes=1_048_576,
        global_header_bytes=4096,
    )
    # One extended header could already take MAX_TAR_READ_BYTES on its own; a run of
    # them in front of one member may take no more than that together.
    assert DRIVER_PACKAGE_CEILINGS.member_header_bytes == MAX_TAR_READ_BYTES


def test_each_ceiling_has_a_fixed_text_naming_it_and_its_value():
    texts = {
        name: ceiling_text(name, DRIVER_PACKAGE_CEILINGS)
        for name in (
            "entries",
            "stream-bytes",
            "member-headers",
            "global-headers",
            "global-size",
            "sparse",
        )
    }
    assert texts == {
        "entries": "more than 10000 entries",
        "stream-bytes": "more than 104857600 bytes uncompressed, headers and padding included",
        "member-headers": (
            "more than 1048576 bytes of pax extended headers and GNU long names in front of "
            "one member"
        ),
        "global-headers": "more than 4096 bytes of pax global headers",
        "global-size": "a pax global header that sets a member size, which is not supported",
        "sparse": "a sparse member, which is not supported",
    }
    assert issubclass(TarCeilingError, ValueError)


# --- Entries ----------------------------------------------------------------------------


def test_the_entry_ceiling_passes_at_its_value_and_refuses_one_more():
    at = b"".join(_member(f"f{i}") for i in range(SMALL.entries)) + END
    assert _names(_Counting(at)) == [f"f{i}" for i in range(SMALL.entries)]

    over = _Counting(b"".join(_member(f"f{i}") for i in range(SMALL.entries + 1)) + END)
    refusal = _refusal(over)
    assert refusal.ceiling == "entries"
    assert str(refusal) == "more than 4 entries"
    # Refused at the header of the member after the ceiling, before anything past it.
    assert over.high_water == (SMALL.entries + 1) * 512


def test_the_driver_entry_ceiling_passes_at_10000_entries():
    at = b"".join(_member("f") for _ in range(DRIVER_PACKAGE_CEILINGS.entries)) + END
    assert len(_names(_Counting(at), DRIVER_PACKAGE_CEILINGS)) == 10_000


def test_a_billion_tiny_members_are_refused_after_the_ceiling_plus_one_header():
    flood = _Counting(b"", length=10**9 * 512, fill=_member("f"))
    refusal = _refusal(flood, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "entries"
    assert flood.high_water == (DRIVER_PACKAGE_CEILINGS.entries + 1) * 512


# --- The decompressed stream ------------------------------------------------------------


def _two_members() -> bytes:
    return _member("a.bin", b"a" * 1000) + _member("b.bin", b"b" * 3000) + END


def test_the_stream_ceiling_passes_at_the_bytes_the_walk_moves_and_refuses_one_less():
    """The ceiling is on the position, to the byte: measured with no ceiling, the walk
    of this archive moves exactly `moved` bytes; a ceiling of `moved` passes and a
    ceiling one byte lower refuses."""
    measured = _Counting(_two_members())
    assert _names(measured, UNBOUNDED) == ["a.bin", "b.bin"]
    moved = measured.high_water
    assert moved == 512 + 1024 + 512 + 3072 + 512
    # The walk only moved forward, so what it made the stream produce is its position.
    assert measured.backward_seeks == 0
    assert measured.work == moved

    at = TarCeilings(10, moved, 2048, 1024)
    assert _names(_Counting(_two_members()), at) == ["a.bin", "b.bin"]
    under = _Counting(_two_members())
    refusal = _refusal(under, TarCeilings(10, moved - 1, 2048, 1024))
    assert refusal.ceiling == "stream-bytes"
    assert str(refusal) == f"more than {moved - 1} bytes uncompressed, headers and padding included"
    assert under.high_water <= moved - 1


def test_header_bytes_count_against_the_stream_ceiling_not_only_member_data():
    """Members holding no data at all: only their header blocks move the stream."""
    empties = _Counting(b"".join(_member(f"f{i}") for i in range(200)) + END)
    ceilings = TarCeilings(1000, 64 * 1024, 2048, 1024)
    refusal = _refusal(empties, ceilings)
    assert refusal.ceiling == "stream-bytes"
    assert empties.high_water <= 64 * 1024


def test_a_member_declaring_a_terabyte_is_refused_before_the_stream_passes_over_it():
    huge = _Counting(_header("huge.bin", 2**40), length=2**41)
    refusal = _refusal(huge, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "stream-bytes"
    # The member's header block, and nothing of its data.
    assert huge.high_water == 512


def test_a_stream_of_concatenated_gzip_members_is_bounded_as_one_stream():
    """gzip reads concatenated members as one stream (the cheap way to send a large one):
    a member declaring 200 MiB followed by 200 gzip members of 1 MiB of zeros each."""
    data = (
        gzip.compress(_header("big.bin", 200 * 1024 * 1024))
        + gzip.compress(b"\0" * (1024 * 1024)) * 200
    )
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        with pytest.raises(TarCeilingError) as exc:
            _names(gz, DRIVER_PACKAGE_CEILINGS)
        assert exc.value.ceiling == "stream-bytes"
        assert gz.tell() <= DRIVER_PACKAGE_CEILINGS.stream_bytes


def test_a_gzip_inside_the_gzip_is_not_a_tar():
    """A tar gzipped twice: the walk sees the inner gzip's bytes, which are not a tar."""
    inner = gzip.compress(_member("driver.py", b"x") + END)
    with gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(inner)), mode="rb") as gz:
        with pytest.raises(tarfile.ReadError):
            _names(gz, DRIVER_PACKAGE_CEILINGS)


def test_a_truncated_gzip_stream_raises_its_own_error_unchanged():
    whole = gzip.compress(b"".join(_member(f"f{i}", b"x" * 700) for i in range(3)) + END)
    with gzip.GzipFile(fileobj=io.BytesIO(whole[: len(whole) // 2]), mode="rb") as gz:
        with pytest.raises(EOFError):
            _names(gz, DRIVER_PACKAGE_CEILINGS)


def test_the_stream_seeks_from_the_start_only():
    with BoundedTarWalk(_Counting(_two_members()), SMALL) as walk:
        stream = walk.tar.fileobj
        for whence in (io.SEEK_CUR, io.SEEK_END):
            with pytest.raises(io.UnsupportedOperation):
                stream.seek(0, whence)


def test_a_seek_before_the_start_is_refused_before_it_is_counted():
    """A negative target would otherwise be counted as a negative rewind, lowering the
    count, before the stream below saw it."""
    raw = _Counting(_two_members())
    with BoundedTarWalk(raw, SMALL) as walk:
        ceiling_stream = walk.tar.fileobj._raw
        work, position = ceiling_stream._work, raw.tell()
        assert work > 0
        for offset in (-1, -(10**9)):
            with pytest.raises(io.UnsupportedOperation):
                walk.tar.fileobj.seek(offset)
        assert ceiling_stream._work == work
        assert raw.tell() == position
        assert raw.backward_seeks == 0


# --- Extended headers in front of one member ---------------------------------------------


def test_a_long_name_record_at_the_member_header_ceiling_passes_and_one_byte_more_is_refused():
    at = _record(tarfile.GNUTYPE_LONGNAME, b"n" * 2048) + _member("x") + END
    assert _names(_Counting(at)) == ["n" * 2048]

    over = _Counting(_record(tarfile.GNUTYPE_LONGNAME, b"n" * 2049) + _member("x") + END)
    refusal = _refusal(over)
    assert refusal.ceiling == "member-headers"
    assert str(refusal) == (
        "more than 2048 bytes of pax extended headers and GNU long names in front of one member"
    )
    # Refused at the header block: none of the 2,049-byte record was read.
    assert over.high_water == 512


@pytest.mark.parametrize(
    "first",
    [tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK],
    ids=["x", "X", "L", "K"],
)
def test_a_run_of_extended_headers_is_counted_together(first):
    """Each type counted against one member's run: a header of `first` taking 1,024
    bytes, then a long name. At 2,048 bytes together the run passes; one byte more in
    the long name (a block more) is refused, though either header alone is under the
    ceiling."""
    if first in (tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE):
        head = _record(first, _pax_records_of_length(1024), "././@PaxHeader")
    else:
        head = _record(first, b"n" * 1024)
    at = head + _record(tarfile.GNUTYPE_LONGNAME, b"n" * 1024) + _member("x") + END
    assert _names(_Counting(at)) == ["n" * 1024]

    over = _Counting(head + _record(tarfile.GNUTYPE_LONGNAME, b"n" * 1025) + _member("x") + END)
    assert _refusal(over).ceiling == "member-headers"
    # The pax header and its record, then the long name's header block only.
    assert over.high_water == 512 + 1024 + 512


@pytest.mark.parametrize(
    ("type_", "block", "name", "ceiling"),
    [
        (tarfile.GNUTYPE_LONGNAME, b"n".ljust(512, b"\0"), "n", "member-headers"),
        (tarfile.XGLTYPE, b"\0" * 512, "x", "global-headers"),
    ],
    ids=["L", "g"],
)
def test_a_header_counts_the_block_tarfile_reads_not_the_size_it_declares(
    type_, block, name, ceiling
):
    """A header declaring 1 byte makes tarfile read, and parse, its whole 512-byte block:
    two of them take the 1,024 bytes these ceilings allow, and a third is refused,
    although the three declare 3 bytes."""
    header = _header("././@H", 1, type_) + block
    ceilings = TarCeilings(10, 10**6, 1024, 1024)
    assert _names(_Counting(header * 2 + _member("x") + END), ceilings) == [name]
    assert _refusal(_Counting(header * 3 + _member("x") + END), ceilings).ceiling == ceiling


def test_the_run_starts_again_at_each_member():
    run = _record(tarfile.GNUTYPE_LONGNAME, b"n" * 2048)
    archive = run + _member("x") + run + _member("y") + run + _member("z") + END
    assert _names(_Counting(archive)) == ["n" * 2048] * 3


def test_a_run_of_two_headers_each_under_the_read_bound_is_refused_together():
    """The driver values: two pax headers of 600 KiB each pass MAX_TAR_READ_BYTES one by
    one; together they pass the run ceiling, which is the same value."""
    pax = _pax_records_of_length(600 * 1024)
    archive = _Counting(
        _record(tarfile.XHDTYPE, pax, "././@PaxHeader")
        + _record(tarfile.XHDTYPE, pax, "././@PaxHeader")
        + _member("x")
        + END
    )
    refusal = _refusal(archive, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "member-headers"
    assert archive.high_water == 512 + 600 * 1024 + 512


def test_one_header_over_the_read_bound_is_the_read_bound_refusal_whatever_the_ceilings():
    """The check of BoundedTarInfo runs first, so a single header over MAX_TAR_READ_BYTES
    is refused as it was before the walk, with TarReadLimitError, even under ceilings
    lower than the bound."""
    for type_ in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME):
        for ceilings in (SMALL, DRIVER_PACKAGE_CEILINGS):
            raw = _Counting(_header("././@H", 8 * MAX_TAR_READ_BYTES, type_), length=2**30)
            with pytest.raises(TarReadLimitError):
                _names(raw, ceilings)
            assert raw.high_water == 512


def test_a_pax_header_just_under_the_read_bound_walks_under_the_driver_ceilings():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("driver.py")
        info.size = 1
        info.pax_headers = {"comment": "c" * (MAX_TAR_READ_BYTES - 4096)}
        tar.addfile(info, io.BytesIO(b"x"))
    assert _names(_Counting(buf.getvalue()), DRIVER_PACKAGE_CEILINGS) == ["driver.py"]


def test_a_long_run_of_empty_extended_headers_ends_in_recursion_error_unchanged():
    """A header declaring 0 bytes counts 0 against the run, so the run is bounded by
    tarfile reading it recursively: the walk lets that RecursionError through. The
    walk runs to the recursion limit, so with the collector off (issue #2036)."""
    empty_pax = _header("././@PaxHeader", 0, tarfile.XHDTYPE)
    raw = _Counting(b"", length=10**6 * 512, fill=empty_pax)
    with collector_off(), pytest.raises(RecursionError):
        _names(raw, DRIVER_PACKAGE_CEILINGS)
    # tarfile takes several frames for each header, so the run ends in fewer headers
    # than the recursion limit allows frames.
    assert raw.high_water < sys.getrecursionlimit() * 512


# --- Pax global headers -----------------------------------------------------------------


def _global(records: bytes) -> bytes:
    return _record(tarfile.XGLTYPE, records, "pax_global_header")


def test_global_headers_are_counted_over_the_whole_archive():
    one_block = _pax_record(b"comment", b"g")
    at = _global(one_block) + _member("a") + _global(one_block) + _member("b") + END
    assert _names(_Counting(at)) == ["a", "b"]

    over = _Counting(
        _global(one_block)
        + _member("a")
        + _global(one_block)
        + _member("b")
        + _global(one_block)
        + _member("c")
        + END
    )
    refusal = _refusal(over)
    assert refusal.ceiling == "global-headers"
    assert str(refusal) == "more than 1024 bytes of pax global headers"
    # Two global headers with their blocks, two members, and the third global header's
    # block, refused before its record is read.
    assert over.high_water == 2 * 1024 + 2 * 512 + 512


def test_the_driver_global_ceiling_passes_4096_bytes_and_refuses_one_byte_more():
    at = _global(_pax_records_of_length(4096)) + _member("a") + END
    assert _names(_Counting(at), DRIVER_PACKAGE_CEILINGS) == ["a"]
    over = _Counting(_global(_pax_records_of_length(4097)) + _member("a") + END)
    assert _refusal(over, DRIVER_PACKAGE_CEILINGS).ceiling == "global-headers"
    assert over.high_water == 512


def test_a_flood_of_global_headers_is_refused_after_the_ceiling():
    flood = _Counting(b"", length=10**6 * 1024, fill=_global(_pax_record(b"comment", b"g")))
    refusal = _refusal(flood, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "global-headers"
    # Eight one-block global headers fit in 4,096 bytes; the ninth header block is
    # read and refused.
    assert flood.high_water == 8 * 1024 + 512


# Global size values: tarfile reads a size with int(), which takes a sign, underscores,
# and surrounding spaces, and gives the member size 0 for a value it cannot read. The
# member after the record is refused whatever its value, so no member is walked with
# any of these sizes.
_GLOBAL_SIZES = {
    "digits": b"140000",
    "plus-sign": b"+140000",
    "underscore": b"140_000",
    "leading-space": b" 140000",
    "not-a-number": b"abc",
    "empty": b"",
}


@pytest.mark.parametrize("value", _GLOBAL_SIZES.values(), ids=_GLOBAL_SIZES)
def test_a_global_size_record_is_refused(value):
    """tarfile finds the next header from the size in a member's own header block, then
    applies the global records, so a global ``size`` would give every later member a
    size its header block did not use. The member after it is refused at its header
    block, before any of its data is read."""
    size_record = _global(_pax_record(b"size", value))
    raw = _Counting(
        _member("before.txt", b"ok")
        + size_record
        + _header("driver_metadata.json")
        + b"\0" * 140_000
        + END
    )
    refusal = _refusal(raw, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "global-size"
    assert str(refusal) == "a pax global header that sets a member size, which is not supported"
    # before.txt, the global header and its record, the member's header block.
    assert raw.high_water == 1024 + 1024 + 512
    assert raw.backward_seeks == 0


def test_a_global_record_that_does_not_set_a_size_walks():
    """Only ``size`` is refused: the other records tarfile applies to every member (here
    an owner and a time) leave the offset to the next header where it was."""
    records = _pax_record(b"uid", b"7") + _pax_record(b"mtime", b"1700000000")
    archive = _global(records) + _member("a.txt", b"alpha") + _member("b.txt", b"b") + END
    with BoundedTarWalk(_Counting(archive), SMALL) as walk:
        members = [(m.name, m.uid, m.size) for m in walk]
    assert members == [("a.txt", 7, 5), ("b.txt", 7, 1)]


_FILLER = 600 * 1024


def _rewinding_archive() -> bytes:
    """A global ``size`` of 4096, a 600 KiB member, then three members whose header
    blocks declare no data."""
    return (
        _global(_pax_record(b"size", b"4096"))
        + _header("filler.bin", _FILLER)
        + b"f" * _FILLER
        + _header("m0")
        + _header("m1")
        + _header("m2")
        + b"\0" * 8192
        + END
    )


def _read_each_m(raw, ceilings: TarCeilings) -> None:
    with BoundedTarWalk(raw, ceilings) as walk:
        for member in walk:
            if member.name.startswith("m"):
                extracted = walk.tar.extractfile(member)
                assert extracted is not None
                extracted.read(member.size)


def test_a_backward_seek_is_charged_as_a_rewind(monkeypatch):
    """With the global-size refusal taken out, the global ``size`` makes m0's data read
    end past the next header, and tarfile seeks back to it. A gzip stream does that by
    decompressing again from the start, so the stream ceiling counts the seek as every
    byte up to its target. The count at that seek is exact: a ceiling one byte under it
    refuses the seek, and a ceiling at it lets the seek pass (the one-byte read tarfile
    makes after it is then refused). The stream's position never passes 640 KiB."""
    monkeypatch.setattr(_CeilingTarInfo, "_proc_builtin", tarfile.TarInfo._proc_builtin)
    # The global header and its record, filler.bin's header, its data (passed over by a
    # forward seek), m0's header, and the 4096 bytes of m0 the caller reads.
    before_seek = 1024 + 512 + _FILLER + 512 + 4096
    # tarfile seeks to the byte before m1's header and reads it, to see that data is
    # there; a rewind to that byte decompresses every byte in front of it.
    m1_header = 1024 + 512 + _FILLER + 512
    at_the_seek = before_seek + (m1_header - 1)

    measured = _Counting(_rewinding_archive())
    _read_each_m(measured, UNBOUNDED)
    assert measured.work_after_backward_seeks[0] == at_the_seek

    under = _Counting(_rewinding_archive())
    with pytest.raises(TarCeilingError) as exc:
        _read_each_m(under, TarCeilings(10, at_the_seek - 1, 2048, 1024))
    assert exc.value.ceiling == "stream-bytes"
    # Refused before the seek: the stream never moved back.
    assert under.backward_seeks == 0
    assert under.work == before_seek
    assert under.high_water < 640 * 1024

    at = _Counting(_rewinding_archive())
    with pytest.raises(TarCeilingError) as exc:
        _read_each_m(at, TarCeilings(10, at_the_seek, 2048, 1024))
    assert exc.value.ceiling == "stream-bytes"
    # The seek passed, and the read after it was refused.
    assert at.backward_seeks == 1
    assert at.work == at_the_seek
    assert at.high_water < 640 * 1024


def test_git_archive_global_header_walks_under_the_driver_ceilings():
    """git archive writes one pax global header of 52 bytes, a commit id comment."""
    git_comment = _pax_record(b"comment", b"0" * 40)
    assert len(git_comment) == 52
    archive = _global(git_comment) + _member("driver.py", b"x") + END
    assert _names(_Counting(archive), DRIVER_PACKAGE_CEILINGS) == ["driver.py"]


# --- Sparse members ---------------------------------------------------------------------


def _old_gnu_sparse_member(extension_blocks: int) -> bytes:
    header = bytearray(_header("s.bin", 0, tarfile.GNUTYPE_SPARSE))
    header[482] = 1  # isextended
    header[148:156] = b" " * 8
    header[148:156] = b"%06o\0 " % sum(header)
    block = bytearray(512)
    for i in range(21):
        block[i * 24 : i * 24 + 24] = b"%011o\0%011o\0" % (i + 1, 1)
    more = bytes(block[:504]) + b"\1" + bytes(7)
    last = bytes(block[:504]) + b"\0" + bytes(7)
    return bytes(header) + more * (extension_blocks - 1) + last


def _pax_sparse(records: bytes, map_data: bytes = b"") -> bytes:
    return (
        _record(tarfile.XHDTYPE, records, "././@PaxHeader")
        + _header("s.bin", len(_padded(map_data)))
        + _padded(map_data)
    )


_SPARSE_10 = (
    _pax_record(b"GNU.sparse.major", b"1")
    + _pax_record(b"GNU.sparse.minor", b"0")
    + _pax_record(b"GNU.sparse.name", b"s.txt")
)

# Each sparse shape, and how far the walk reads before refusing it: the old type S
# member at its header block, before its extension blocks; the pax formats once the
# pax header and the member's own header are read, before any member data (where the
# 1.0 map is); a stray GNU.sparse record as its pax header is applied.
_SPARSE = {
    "gnu-type-S": (_old_gnu_sparse_member(3), 512),
    "pax-0.0": (
        _pax_sparse(
            _pax_record(b"GNU.sparse.size", b"10")
            + _pax_record(b"GNU.sparse.offset", b"0")
            + _pax_record(b"GNU.sparse.numbytes", b"1")
        ),
        1536,
    ),
    "pax-0.1": (
        _pax_sparse(
            _pax_record(b"GNU.sparse.size", b"10") + _pax_record(b"GNU.sparse.map", b"0,1,4,1")
        ),
        1536,
    ),
    "pax-1.0": (
        _pax_sparse(_SPARSE_10 + _pax_record(b"GNU.sparse.realsize", b"10"), b"2\n0\n1\n4\n1\n"),
        1536,
    ),
    "pax-1.0-a-terabyte": (
        _pax_sparse(
            _SPARSE_10 + _pax_record(b"GNU.sparse.realsize", b"%d" % 2**40),
            b"%d\n" % 10**6 + b"0\n1\n" * 1000,
        ),
        1536,
    ),
    "stray-record-extended": (
        _record(tarfile.XHDTYPE, _pax_record(b"GNU.sparse.name", b"s"), "././@PaxHeader")
        + _member("s.bin"),
        1536,
    ),
    "stray-record-global": (
        _global(_pax_record(b"GNU.sparse.realsize", b"x")) + _member("s.bin"),
        1536,
    ),
}


@pytest.mark.parametrize(("member", "reached"), _SPARSE.values(), ids=_SPARSE)
def test_a_sparse_member_is_refused_before_its_map_is_read(member, reached):
    raw = _Counting(_member("first.txt", b"ok") + member + _member("after.txt") + END)
    refusal = _refusal(raw, DRIVER_PACKAGE_CEILINGS)
    assert refusal.ceiling == "sparse"
    assert str(refusal) == "a sparse member, which is not supported"
    assert raw.high_water == 1024 + reached


def test_tarfile_still_has_the_methods_the_walk_overrides():
    """_CeilingTarInfo overrides private tarfile methods; a Python upgrade that renames
    one, or changes how it is called, fails here instead of dropping a refusal."""
    overridden = {
        "_proc_member": ["archive"],
        "_proc_builtin": ["archive"],
        "_apply_pax_info": ["pax_headers", "encoding", "errors"],
        "_proc_gnusparse_00": ["next_info", "raw_headers"],
        "_proc_gnusparse_01": ["next_info", "pax_headers"],
        "_proc_gnusparse_10": ["next_info", "pax_headers", "archive"],
    }
    for name, parameters in overridden.items():
        base = vars(tarfile.TarInfo).get(name)
        assert callable(base), f"tarfile.TarInfo.{name} is gone"
        assert len(inspect.signature(base).parameters) == len(parameters) + 1, name
        ours = vars(_CeilingTarInfo)[name]
        assert list(inspect.signature(ours).parameters)[1:] == parameters
    pax_source = inspect.getsource(tarfile.TarInfo._proc_pax)
    for name in ("_proc_gnusparse_00", "_proc_gnusparse_01", "_proc_gnusparse_10"):
        assert f"self.{name}(" in pax_source, name
    assert "_apply_pax_info(" in pax_source
    assert "self._block(self.size)" in pax_source
    assert "self._block(self.size)" in inspect.getsource(tarfile.TarInfo._proc_gnulong)
    # The global-size refusal guards this order: the next header's offset from the size
    # in the header block, then the global records applied to the member.
    builtin_source = inspect.getsource(tarfile.TarInfo._proc_builtin)
    assert builtin_source.index("tarfile.offset = offset") < builtin_source.index(
        "self._apply_pax_info(tarfile.pax_headers"
    )
    assert "self.members.append(tarinfo)" in inspect.getsource(tarfile.TarFile.next)


# --- One member at a time ---------------------------------------------------------------


def test_the_walk_holds_one_member_at_a_time(monkeypatch):
    held: list[int] = []
    real_next = tarfile.TarFile.next

    def recording_next(self):
        held.append(len(self.members))
        return real_next(self)

    monkeypatch.setattr(tarfile.TarFile, "next", recording_next)
    archive = b"".join(_member(f"f{i}", b"x") for i in range(500)) + END

    assert len(_names(_Counting(archive), DRIVER_PACKAGE_CEILINGS)) == 500
    assert len(held) > 500
    # tarfile.open reads the first member, which the walk's first step returns.
    assert max(held) <= 1


def test_members_tarfile_reads_ahead_are_walked_once_in_order_and_counted():
    """A caller that makes tarfile load the rest of the archive mid-walk (extractall
    does, in a link lookup for a hard or symbolic link that cannot be made on disk):
    the walk yields what tarfile read, once, in order, counts it against the entry
    ceiling, and keeps none in the list."""
    archive = b"".join(_member(f"f{i}") for i in range(6)) + END
    seen = []
    with BoundedTarWalk(_Counting(archive), TarCeilings(6, 10**6, 2048, 1024)) as walk:
        for member in walk:
            # Whatever tarfile read ahead was taken out of its list before this step.
            assert walk.tar.members == []
            seen.append(member.name)
            if member.name == "f1":
                assert len(walk.tar.getmembers()) == 4
    assert seen == [f"f{i}" for i in range(6)]

    with pytest.raises(TarCeilingError) as exc:
        with BoundedTarWalk(_Counting(archive), TarCeilings(5, 10**6, 2048, 1024)) as walk:
            for member in walk:
                if member.name == "f1":
                    walk.tar.getmembers()
    assert exc.value.ceiling == "entries"


def test_each_walk_keeps_its_own_totals():
    """Two walks at once, each at the global ceiling: neither sees the other's bytes."""
    one_block = _pax_record(b"comment", b"g")
    archive = _global(one_block) + _member("a") + _global(one_block) + _member("b") + END
    with BoundedTarWalk(_Counting(archive), SMALL) as first:
        with BoundedTarWalk(_Counting(archive), SMALL) as second:
            assert [m.name for m in first] == ["a", "b"]
            assert [m.name for m in second] == ["a", "b"]


def test_a_refusal_at_the_first_header_comes_from_the_constructor():
    raw = _Counting(_record(tarfile.GNUTYPE_LONGNAME, b"n" * 4096) + _member("x") + END)
    with pytest.raises(TarCeilingError) as exc:
        BoundedTarWalk(raw, SMALL)
    assert exc.value.ceiling == "member-headers"


def test_the_walk_reads_member_data_through_extractfile():
    archive = _member("a.txt", b"alpha") + _member("b.txt", b"beta") + END
    with BoundedTarWalk(_Counting(archive), SMALL) as walk:
        data = {}
        for member in walk:
            extracted = walk.tar.extractfile(member)
            assert extracted is not None
            data[member.name] = extracted.read(member.size)
    assert data == {"a.txt": b"alpha", "b.txt": b"beta"}
