"""Execution's driver extraction under herd_common's DRIVER_PACKAGE_CEILINGS (issue #1649).

Before #1649 the tar branch counted entries and summed ``member.size``: pax extended
headers, pax global headers, and GNU long names are read inside tarfile and are not
members, so no ceiling counted their bytes beyond one record's MAX_TAR_READ_BYTES, and
the scan kept every member it had read. Now both passes (the check, then the
extraction) walk the archive through ``herd_common.bounded_tar.BoundedTarWalk``: the
member after the entry ceiling, more than 100 MiB of decompressed stream with its
headers and padding, more than 1 MiB of extended headers in front of one member, more
than 4 KiB of pax global headers, a pax global header that sets a member size, and a
sparse member are each refused with PackageLimitError before anything is written, and
the walk of an honest package holds one member at a time.

Archives are built in the tests. A large decompressed stream is built from gzip members
compressed once and repeated (gzip reads concatenated members as one stream), so no
test compresses a hundred megabytes. The walk's own boundaries, to the byte, are pinned
in services/common/tests/test_bounded_tar_walk.py; here each refusal is pinned through
the loader's entry points: ``extract_driver_package``, ``load_driver``, and the package
validator with its internal route.
"""

import base64
import dataclasses
import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.main import app
from app.services import driver_loader
from app.services.driver_loader import (
    NEGATIVE_SIZE_REFUSAL,
    DriverPackageError,
    PackageLimitError,
    driver_load_failure_text,
    extract_driver_package,
    load_driver,
)
from app.services.driver_structure import MISSING_DRIVER_PY, driver_structure_errors
from app.services.package_validator import validate_package
from herd_common.bounded_tar import DRIVER_PACKAGE_CEILINGS, MAX_TAR_READ_BYTES
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_MIB = 1024 * 1024

VALID_L1_DRIVER = b"""
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def connect_ports(self, a, b): return {"success": True}
    def disconnect_ports(self, a, b): return {"success": True}
    def status(self): return {"reachable": True}
"""

REFUSALS = {
    "entries": "Driver package has more than 10000 entries; nothing was extracted",
    "stream-bytes": (
        "Driver package has more than 104857600 bytes uncompressed, headers and padding "
        "included; nothing was extracted"
    ),
    "member-headers": (
        "Driver package has more than 1048576 bytes of pax extended headers and GNU long "
        "names in front of one member; nothing was extracted"
    ),
    "global-headers": (
        "Driver package has more than 4096 bytes of pax global headers; nothing was extracted"
    ),
    "global-size": (
        "Driver package has a pax global header that sets a member size, which is not "
        "supported; nothing was extracted"
    ),
    "sparse": "Driver package has a sparse member, which is not supported; nothing was extracted",
}


# --- Archive builders ---------------------------------------------------------------------


def _header(name: str, size: int = 0, type_: bytes = tarfile.REGTYPE) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = size
    info.type = type_
    return info.tobuf(format=tarfile.GNU_FORMAT)


def _padded(data: bytes) -> bytes:
    return data + b"\0" * ((512 - len(data) % 512) % 512)


def _member(name: str, data: bytes = b"") -> bytes:
    return _header(name, len(data)) + _padded(data)


def _record(type_: bytes, data: bytes, name: str = "././@Header") -> bytes:
    return _header(name, len(data), type_) + _padded(data)


def _pax_record(keyword: bytes, value: bytes) -> bytes:
    body = b" " + keyword + b"=" + value + b"\n"
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


def _pax_records_of_block_size(blocks: int) -> bytes:
    """Pax comment records that take exactly `blocks` 512-byte blocks."""
    total = blocks * 512
    out = b""
    i = 0
    while total - len(out) > 2000:
        out += _pax_record(b"c%d" % i, b"c" * (1000 - 5 - len(str(i))))
        i += 1
    rest = total - len(out)
    for value_length in range(max(rest - 30, 0), rest):
        record = _pax_record(b"c%d" % i, b"c" * value_length)
        if len(record) == rest:
            return out + record
    raise AssertionError(f"no records of {total} bytes")


_DRIVER = _member("driver.py", VALID_L1_DRIVER)
_END = b"\0" * 1024


def _tgz(*pieces: bytes) -> bytes:
    """A gzip'd tar of driver.py, then `pieces`, then the end of the archive."""
    return gzip.compress(_DRIVER + b"".join(pieces) + _END)


def _repeated(piece: bytes, times: int, *, after: bytes = _END) -> bytes:
    """driver.py, then `piece` `times` times, then `after`: each part compressed once and
    the gzip member repeated, which a reader sees as one stream."""
    return gzip.compress(_DRIVER) + gzip.compress(piece) * times + gzip.compress(after)


def _pax_member(name: str, records: bytes) -> bytes:
    return _record(tarfile.XHDTYPE, records, "././@PaxHeader") + _member(name, b"x")


# One package for each ceiling, each refused by that ceiling alone.
_HOSTILE = {
    # 10,001 members after driver.py: 20,000 empty members compressed once, repeated.
    "entries": _repeated(_member("f") * 5_000, 2),
    # A hundred and one members, each behind its own 1 MiB pax header: every member and
    # every header passes on its own, and the members hold one byte each, so the
    # members' declared sizes sum to 101 bytes; the headers take the stream past 100 MiB.
    "stream-bytes": _repeated(_pax_member("p.txt", _pax_records_of_block_size(2047)), 101),
    # Two pax headers of 600 KiB in front of one member.
    "member-headers": _tgz(
        _record(tarfile.XHDTYPE, _pax_records_of_block_size(1200), "././@PaxHeader")
        + _record(tarfile.XHDTYPE, _pax_records_of_block_size(1200), "././@PaxHeader")
        + _member("lib/x.py", b"x = 1\n")
    ),
    # Nine one-block pax global headers, each in front of its own member.
    "global-headers": _tgz(
        *(
            _record(tarfile.XGLTYPE, _pax_record(b"comment", b"g"), "pax_global_header")
            + _member(f"g{i}.txt")
            for i in range(9)
        )
    ),
    # A pax global header setting size=140000, then three empty members and the 140,000
    # bytes the global size would have each of them extract.
    "global-size": _tgz(
        _record(tarfile.XGLTYPE, _pax_record(b"size", b"140000"), "pax_global_header"),
        _header("lib/a.py") * 3,
        b"\0" * 140_000,
    ),
    # A GNU sparse 1.0 member claiming a terabyte.
    "sparse": _tgz(
        _record(
            tarfile.XHDTYPE,
            _pax_record(b"GNU.sparse.major", b"1")
            + _pax_record(b"GNU.sparse.minor", b"0")
            + _pax_record(b"GNU.sparse.name", b"s.bin")
            + _pax_record(b"GNU.sparse.realsize", b"%d" % 2**40),
            "././@PaxHeader",
        )
        + _member("s.bin", b"1\n0\n1\n")
    ),
}


@pytest.fixture
def stream_reached(monkeypatch):
    """How far extraction moved each decompressed stream it opened: the stream's position
    when it was closed. It only records; the stream reads as it always does."""
    reached: list[int] = []

    class _RecordingGzipFile(gzip.GzipFile):
        def close(self):
            if self.fileobj is not None:
                reached.append(self.tell())
            super().close()

    monkeypatch.setattr(gzip, "GzipFile", _RecordingGzipFile)
    return reached


# --- extract_driver_package ----------------------------------------------------------------


def test_the_extraction_ceilings_are_herd_commons_driver_ceilings():
    assert driver_loader.MAX_ARCHIVE_ENTRIES == DRIVER_PACKAGE_CEILINGS.entries == 10_000
    assert DRIVER_PACKAGE_CEILINGS.stream_bytes == driver_loader.MAX_EXTRACTED_BYTES


@pytest.mark.parametrize("ceiling", _HOSTILE)
def test_a_package_past_a_ceiling_is_refused_before_anything_is_written(tmp_path, ceiling):
    dest = tmp_path / "driver"

    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_HOSTILE[ceiling], "pkg.tar.gz", dest)

    assert str(exc.value) == REFUSALS[ceiling]
    assert not dest.exists()


def test_a_global_size_record_is_refused_by_the_check_pass(tmp_path, monkeypatch, stream_reached):
    """The extraction pass would write 140,000 bytes for each member, past the next
    header, and tarfile would seek back, which a gzip stream does by decompressing
    again from its start. The check pass refuses the package at the first member after
    the global header: nothing is written and the stream is never rewound."""
    rewinds = []
    real_rewind = gzip._GzipReader._rewind

    def counting_rewind(self):
        rewinds.append(self)
        return real_rewind(self)

    monkeypatch.setattr(gzip._GzipReader, "_rewind", counting_rewind)
    dest = tmp_path / "driver"

    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_HOSTILE["global-size"], "pkg.tar.gz", dest)

    assert str(exc.value) == REFUSALS["global-size"]
    assert not dest.exists()
    assert rewinds == []
    # One stream opened, the check pass's.
    assert stream_reached == [_REACHED["global-size"]]


def test_header_bytes_count_toward_the_stream_ceiling(tmp_path):
    """The stream-bytes package's members declare 101 bytes in total, far under
    MAX_EXTRACTED_BYTES, so only its header bytes can be what refuses it."""
    sizes = []
    with gzip.GzipFile(fileobj=io.BytesIO(_HOSTILE["stream-bytes"]), mode="rb") as gz:
        with tarfile.open(fileobj=gz, mode="r:") as tar:
            while (member := tar.next()) is not None:
                sizes.append(member.size)
                tar.members.clear()
    assert len(sizes) == 102
    assert sum(sizes) < 1024 < driver_loader.MAX_EXTRACTED_BYTES

    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_HOSTILE["stream-bytes"], "pkg.tgz", tmp_path / "d")
    assert str(exc.value) == REFUSALS["stream-bytes"]


# Where each package's refusal leaves the decompressed stream: driver.py (its header and
# one data block), then
_REACHED = {
    # the 10,000 members after it, and the header of the one past the ceiling;
    "entries": len(_DRIVER) + DRIVER_PACKAGE_CEILINGS.entries * 512,
    # the first pax header and its record, then the second header's block only;
    "member-headers": len(_DRIVER) + 512 + 1200 * 512 + 512,
    # eight global headers with their records and members, then the ninth header's block;
    "global-headers": len(_DRIVER) + 8 * (1024 + 512) + 512,
    # the global header and its record, then the next member's header block;
    "global-size": len(_DRIVER) + 1024 + 512,
    # the pax header, its record, and the member's header; none of the member's map.
    "sparse": len(_DRIVER) + 512 + 512 + 512,
}


@pytest.mark.parametrize("ceiling", _HOSTILE)
def test_a_refused_package_is_read_no_further_than_its_ceiling(tmp_path, stream_reached, ceiling):
    """Only the check pass runs: a refused package is never opened a second time."""
    assert len(_DRIVER) == 1024

    with pytest.raises(PackageLimitError):
        extract_driver_package(_HOSTILE[ceiling], "pkg.tar.gz", tmp_path / "d")

    assert len(stream_reached) == 1
    if ceiling == "stream-bytes":
        assert stream_reached[0] <= DRIVER_PACKAGE_CEILINGS.stream_bytes
    else:
        assert stream_reached[0] == _REACHED[ceiling]


def test_a_member_declaring_a_terabyte_is_refused_on_its_declared_size(tmp_path, stream_reached):
    """The members' declared sizes are summed as before (issue #1115), at the member's
    header, so the stream never passes over the data."""
    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_tgz(_header("big.bin", 2**40)), "pkg.tgz", tmp_path / "d")
    assert str(exc.value) == (
        f"Driver package declares more than {driver_loader.MAX_EXTRACTED_BYTES} bytes "
        "uncompressed; nothing was extracted"
    )
    assert stream_reached == [1024 + 512]


def _monkeypatch_ceilings(monkeypatch, **changes):
    monkeypatch.setattr(
        driver_loader,
        "DRIVER_PACKAGE_CEILINGS",
        dataclasses.replace(DRIVER_PACKAGE_CEILINGS, **changes),
    )


def test_the_stream_ceiling_counts_from_herd_commons_value_not_max_extracted_bytes(
    tmp_path, monkeypatch
):
    """The two byte ceilings are separate: lowering the stream ceiling refuses a package
    whose declared sizes MAX_EXTRACTED_BYTES passes."""
    package = _tgz(*(_member(f"f{i}.txt", b"x") for i in range(40)))
    _monkeypatch_ceilings(monkeypatch, stream_bytes=10 * 1024)

    with pytest.raises(PackageLimitError, match="more than 10240 bytes uncompressed"):
        extract_driver_package(package, "pkg.tgz", tmp_path / "d")


def test_a_package_at_every_driver_ceiling_extracts(tmp_path):
    """Exactly 10,000 entries, a run of extended headers of exactly 1 MiB in front of a
    member, and exactly 4,096 bytes of pax global headers: each at its ceiling, none
    past it, so the package extracts."""
    long_name = "lib/" + "n" * 150 + ".py"
    # 2,047 blocks of pax records and one block of long name: 1,048,576 bytes.
    run = _record(tarfile.XHDTYPE, _pax_records_of_block_size(2047), "././@PaxHeader") + _record(
        tarfile.GNUTYPE_LONGNAME, long_name.encode()
    )
    globals_ = _record(tarfile.XGLTYPE, _pax_records_of_block_size(8), "pax_global_header")
    pieces = [globals_, run + _member("replaced-by-the-long-name", b"y = 2\n")]
    # driver.py, the long-named member, and these: 10,000 entries.
    pieces += [_member(f"e/f{i}") for i in range(DRIVER_PACKAGE_CEILINGS.entries - 2)]
    package = _tgz(*pieces)
    dest = tmp_path / "driver"

    extract_driver_package(package, "pkg.tar.gz", dest)

    assert (dest / "driver.py").read_bytes() == VALID_L1_DRIVER
    assert (dest / long_name).read_bytes() == b"y = 2\n"
    assert len(list((dest / "e").iterdir())) == DRIVER_PACKAGE_CEILINGS.entries - 2


def test_one_more_entry_than_the_ceiling_is_refused(tmp_path):
    package = _tgz(*(_member(f"f{i}") for i in range(DRIVER_PACKAGE_CEILINGS.entries)))
    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(package, "pkg.tar.gz", tmp_path / "d")
    assert str(exc.value) == REFUSALS["entries"]


def test_a_large_honest_package_extracts_unchanged(tmp_path):
    """A few hundred files in nested directories, a 5 MiB data file, long PAX paths, a
    hard link, and a symlink inside the package: everything the plain extractall wrote
    before #1649 is written the same."""
    buf = io.BytesIO()
    blob = bytes(range(256)) * (5 * _MIB // 256)
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:

        def add(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

        add("driver.py", VALID_L1_DRIVER)
        add("driver_metadata.json", json.dumps({"supports_dry_run": True}).encode())
        for i in range(300):
            add(f"lib/pkg{i % 7}/" + "m" * 150 + f"_{i}.py", f"VALUE = {i}\n".encode())
        add("data/blob.bin", blob)
        link = tarfile.TarInfo("data/blob-link.bin")
        link.type = tarfile.LNKTYPE
        link.linkname = "data/blob.bin"
        tar.addfile(link)
        sym = tarfile.TarInfo("data/latest")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "blob.bin"
        tar.addfile(sym)

    walked = tmp_path / "walked"
    extract_driver_package(buf.getvalue(), "pkg.tar.gz", walked)
    plain = tmp_path / "plain"
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r:gz") as tar:
        tar.extractall(plain, filter="data")

    def tree(root: Path) -> dict[str, bytes | str]:
        out: dict[str, bytes | str] = {}
        for path in sorted(root.rglob("*")):
            key = str(path.relative_to(root))
            if path.is_symlink():
                out[key] = "link to " + str(path.readlink())
            elif path.is_file():
                out[key] = path.read_bytes()
            else:
                out[key] = "dir"
        return out

    assert tree(walked) == tree(plain)
    assert len(tree(walked)) > 300
    assert (walked / "data" / "blob-link.bin").stat().st_ino == (
        walked / "data" / "blob.bin"
    ).stat().st_ino


_DRIVERS = Path(__file__).parents[3] / "drivers"


def _driver_packages(root: Path) -> list[str]:
    """The driver packages directly under ``root``: the folders that hold a driver.py, as
    ``driver_structure_errors`` asks. Any other entry is not one (issue #2266): importing
    drivers/layer2_contract.py leaves a ``__pycache__`` folder beside the packages."""
    return sorted(path.parent.name for path in root.glob("*/driver.py"))


def test_a_listing_of_drivers_takes_only_driver_packages(tmp_path):
    (tmp_path / "real_l1").mkdir()
    (tmp_path / "real_l1" / "driver.py").write_bytes(VALID_L1_DRIVER)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "layer2_contract.cpython-312.pyc").write_bytes(b"\0")
    (tmp_path / ".cache").mkdir()
    (tmp_path / "notes").mkdir()
    (tmp_path / "layer2_contract.py").write_text("VALUE = 1\n")
    (tmp_path / "driver.py").write_bytes(VALID_L1_DRIVER)
    (tmp_path / "README.txt").write_text("not a package\n")

    assert _driver_packages(tmp_path) == ["real_l1"]
    assert "mock_l1" in _driver_packages(_DRIVERS)
    # The product's own check draws the same line, entry by entry, in both folders.
    for root in (tmp_path, _DRIVERS):
        assert _driver_packages(root) == sorted(
            entry.name
            for entry in root.iterdir()
            if driver_structure_errors(entry, "Layer 1 Switch") != [MISSING_DRIVER_PY]
        )


@pytest.mark.parametrize("tar_format", [tarfile.PAX_FORMAT, tarfile.GNU_FORMAT], ids=["pax", "gnu"])
@pytest.mark.parametrize("package", _driver_packages(_DRIVERS))
def test_every_checked_in_driver_package_extracts_byte_for_byte(tmp_path, package, tar_format):
    source = _DRIVERS / package
    files = {
        str(path.relative_to(source)): path.read_bytes()
        for path in sorted(source.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert "driver.py" in files
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tar_format) as tar:
        tar.add(source, arcname=".", filter=lambda i: None if "__pycache__" in i.name else i)
    dest = tmp_path / "driver"

    extract_driver_package(buf.getvalue(), f"{package}.tar.gz", dest)

    extracted = {
        str(path.relative_to(dest)): path.read_bytes()
        for path in sorted(dest.rglob("*"))
        if path.is_file()
    }
    assert extracted == files


def test_both_passes_hold_one_member_at_a_time(tmp_path, monkeypatch):
    held: list[int] = []
    real_next = tarfile.TarFile.next

    def recording_next(self):
        held.append(len(self.members))
        return real_next(self)

    monkeypatch.setattr(tarfile.TarFile, "next", recording_next)
    package = _tgz(*(_member(f"lib/f{i}.py", b"x = 1\n") for i in range(200)))

    extract_driver_package(package, "pkg.tar.gz", tmp_path / "d")

    assert len(list((tmp_path / "d" / "lib").iterdir())) == 200
    # Two passes of 201 members each, plus the end of each.
    assert len(held) >= 2 * 201
    assert max(held) <= 1


def test_a_hard_link_to_a_missing_file_fails_as_the_plain_extraction_did(tmp_path):
    link = tarfile.TarInfo("lib/l.py")
    link.type = tarfile.LNKTYPE
    link.linkname = "lib/missing.py"
    package = _tgz(link.tobuf(format=tarfile.GNU_FORMAT), _member("lib/after.py", b"x"))

    with pytest.raises(KeyError):
        with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
            tar.extractall(tmp_path / "plain", filter="data")
    # tarfile looks the target up among the members before the link, which the walk no
    # longer holds: the lookup fails on its own starting point instead of on the name,
    # so the class differs, and the package still fails to extract.
    with pytest.raises(ValueError) as walked:
        extract_driver_package(package, "pkg.tar.gz", tmp_path / "walked")
    assert not isinstance(walked.value, PackageLimitError)


def _symlink_over_a_directory(filler_members: int) -> bytes:
    """driver.py, a directory ``d``, a symbolic link also named ``d`` (to ``e``),
    `filler_members` members of 4 KiB, and a directory ``e``. The check pass passes over
    it once. In the extraction pass tarfile cannot make the link, ``d`` being a
    directory on disk, so it looks ``e`` up in the archive, reading the rest of it
    ahead, extracts ``e`` in the link's place, and then seeks back to the data of the
    members it read ahead."""
    link = tarfile.TarInfo("d")
    link.type = tarfile.SYMTYPE
    link.linkname = "e"
    return _tgz(
        _header("d", 0, tarfile.DIRTYPE),
        link.tobuf(format=tarfile.GNU_FORMAT),
        *(_member(f"f{i}.bin", b"z" * 4096) for i in range(filler_members)),
        _header("e", 0, tarfile.DIRTYPE),
    )


# Under this stream ceiling the check pass of _symlink_over_a_directory(20) passes (its
# stream ends under 100 KiB), and the extraction pass, which reads the archive ahead and
# then seeks back, is refused.
_LOW_STREAM_CEILING = 128 * 1024
_EXTRACTION_STOPPED = (
    "Driver package has more than 131072 bytes uncompressed, headers and padding "
    "included; extraction stopped"
)


def test_a_refusal_in_the_extraction_pass_does_not_say_nothing_was_extracted(
    tmp_path, monkeypatch, stream_reached
):
    """The extraction pass reads the same bytes as the check pass unless tarfile reads
    ahead during a link lookup and seeks back; then it can be refused at the stream
    ceiling the check pass was under, after files were written. Its text ends
    differently from a check-pass refusal and claims nothing about what is on disk;
    extract_driver_package leaves the directory to its caller."""
    package = _symlink_over_a_directory(20)
    whole = tmp_path / "whole"
    extract_driver_package(package, "pkg.tar.gz", whole)
    assert sorted(p.name for p in whole.iterdir()) == sorted(
        ["driver.py", "d", "e"] + [f"f{i}.bin" for i in range(20)]
    )
    check_pass, _ = stream_reached
    assert check_pass < 100 * 1024 < _LOW_STREAM_CEILING
    stream_reached.clear()
    _monkeypatch_ceilings(monkeypatch, stream_bytes=_LOW_STREAM_CEILING)
    dest = tmp_path / "driver"

    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(package, "pkg.tar.gz", dest)

    assert str(exc.value) == _EXTRACTION_STOPPED
    # Both passes ran, and the extraction pass wrote files before it was refused.
    assert len(stream_reached) == 2
    assert (dest / "driver.py").read_bytes() == VALID_L1_DRIVER


def test_a_refusal_in_the_check_pass_keeps_its_text_under_the_same_ceiling(tmp_path, monkeypatch):
    """The control: the same lowered ceiling, an archive the check pass is refused at."""
    _monkeypatch_ceilings(monkeypatch, stream_bytes=_LOW_STREAM_CEILING)
    dest = tmp_path / "driver"
    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_symlink_over_a_directory(40), "pkg.tar.gz", dest)
    assert str(exc.value) == (
        "Driver package has more than 131072 bytes uncompressed, headers and padding "
        "included; nothing was extracted"
    )
    assert not dest.exists()


def _with_header_size(header: bytes, size_field: bytes) -> bytes:
    """`header` with its 12-byte size field replaced and its checksum made right again."""
    block = bytearray(header[:512])
    block[124:136] = size_field
    block[148:156] = b" " * 8
    block[148:155] = b"%06o\0" % sum(block)
    return bytes(block) + header[512:]


def _symlink_header(name: str) -> bytes:
    link = tarfile.TarInfo(name)
    link.type = tarfile.SYMTYPE
    link.linkname = "driver.py"
    return link.tobuf(format=tarfile.GNU_FORMAT)


def _pax_size(value: bytes) -> bytes:
    return _record(tarfile.XHDTYPE, _pax_record(b"size", value), "././@PaxHeader")


# A member that is not a regular file, with a negative size: tarfile does not use the
# size to find the next header for these, so it hands the member over as it is.
_NEGATIVE_SIZES = {
    "directory-pax-size": _pax_size(b"-99999999999") + _header("lib", 0, tarfile.DIRTYPE),
    "directory-header-size": _with_header_size(_header("lib", 0, tarfile.DIRTYPE), b"\xff" * 12),
    "symbolic-link-pax-size": _pax_size(b"-1") + _symlink_header("lib/link"),
}


@pytest.mark.parametrize("member", _NEGATIVE_SIZES.values(), ids=_NEGATIVE_SIZES)
def test_a_member_with_a_negative_size_is_refused_by_the_check_pass(tmp_path, member):
    """The check pass sums declared sizes against MAX_EXTRACTED_BYTES and refuses a
    member whose declared size is negative, of any type tarfile hands over with one."""
    dest = tmp_path / "driver"
    with pytest.raises(PackageLimitError) as exc:
        extract_driver_package(_tgz(member, _member("lib/a.py", b"x")), "pkg.tar.gz", dest)
    assert str(exc.value) == NEGATIVE_SIZE_REFUSAL
    assert str(exc.value) == (
        "Driver package has a member with a negative size, which is not supported; "
        "nothing was extracted"
    )
    assert not dest.exists()


@pytest.mark.parametrize(
    "member",
    [
        _pax_size(b"-1") + _header("lib/neg.py"),
        _with_header_size(_header("lib/neg.py"), b"\xff" * 12),
    ],
    ids=["pax-size", "header-size"],
)
def test_a_regular_member_with_a_negative_size_ends_the_archive_in_tarfile(tmp_path, member):
    """tarfile uses a regular member's size to find the next header and refuses a
    negative one there, which it reads as the end of the archive: the member never
    reaches the size sum, and nothing from it on is written."""
    dest = tmp_path / "driver"
    extract_driver_package(_tgz(member, _member("lib/after.py", b"x")), "pkg.tar.gz", dest)
    assert sorted(p.name for p in dest.iterdir()) == ["driver.py"]


# --- load_driver --------------------------------------------------------------------------

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture
async def db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with TestSessionLocal() as session:
        yield session
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _load(db, package: bytes, cache_root: Path, driver_id: uuid.UUID) -> str:
    with (
        patch(
            "app.services.driver_loader.download_driver_package",
            new=AsyncMock(return_value=package),
        ),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        mock_settings.driver_cache_path = str(cache_root)
        mock_settings.inventory_service_url = "http://test"
        mock_settings.internal_api_token = "token"
        return await load_driver(
            db, driver_id, hashlib.sha256(package).hexdigest(), "driver.tar.gz", "Layer 1 Switch"
        )


@pytest.mark.parametrize("ceiling", _HOSTILE)
async def test_load_driver_records_a_refused_package_by_class_name_only(
    db, tmp_path, caplog, ceiling
):
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    with caplog.at_level("ERROR"):
        with pytest.raises(DriverPackageError) as exc:
            await _load(db, _HOSTILE[ceiling], cache_root, driver_id)

    assert str(exc.value) == f"Failed to extract driver {driver_id}: PackageLimitError"
    assert driver_load_failure_text(exc.value) == "driver load failed: PackageLimitError"
    assert list(cache_root.iterdir()) == []
    # The refusal's own text goes to the log message, not to the row.
    assert any(REFUSALS[ceiling] in record.getMessage() for record in caplog.records)


async def test_load_driver_removes_the_directory_after_a_refusal_in_the_extraction_pass(
    db, tmp_path, monkeypatch, caplog
):
    _monkeypatch_ceilings(monkeypatch, stream_bytes=_LOW_STREAM_CEILING)
    driver_id = uuid.uuid4()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    with caplog.at_level("ERROR"):
        with pytest.raises(DriverPackageError) as exc:
            await _load(db, _symlink_over_a_directory(20), cache_root, driver_id)

    assert str(exc.value) == f"Failed to extract driver {driver_id}: PackageLimitError"
    assert driver_load_failure_text(exc.value) == "driver load failed: PackageLimitError"
    # The files the extraction pass wrote are gone with the directory.
    assert list(cache_root.iterdir()) == []
    assert any(_EXTRACTION_STOPPED in record.getMessage() for record in caplog.records)


async def test_load_driver_loads_a_package_with_a_large_pax_header(db, tmp_path):
    """A pax header just under MAX_TAR_READ_BYTES in front of driver.py, and a 3 MiB data
    file: large, but under every ceiling, so the load succeeds as before."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("driver.py")
        info.size = len(VALID_L1_DRIVER)
        info.pax_headers = {"comment": "c" * (MAX_TAR_READ_BYTES - 4096)}
        tar.addfile(info, io.BytesIO(VALID_L1_DRIVER))
        data = b"d" * (3 * _MIB)
        blob = tarfile.TarInfo("data.bin")
        blob.size = len(data)
        tar.addfile(blob, io.BytesIO(data))
    cache_root = tmp_path / "cache"
    cache_root.mkdir()

    path = Path(await _load(db, buf.getvalue(), cache_root, uuid.uuid4()))

    assert (path / "driver.py").read_bytes() == VALID_L1_DRIVER
    assert (path / "data.bin").stat().st_size == 3 * _MIB


# --- The package validator and its internal route -----------------------------------------


def _b64(package: bytes) -> str:
    return base64.b64encode(package).decode()


@pytest.mark.parametrize("ceiling", _HOSTILE)
def test_the_validator_reports_a_refused_package_by_class_name_only(ceiling):
    report = validate_package(_b64(_HOSTILE[ceiling]), "package.tar.gz", "Hypervisor")

    assert report["valid"] is False
    assert report["structural"] == {
        "passed": False,
        "errors": ["Failed to extract package: PackageLimitError"],
    }
    assert REFUSALS[ceiling] not in json.dumps(report)


def test_the_validator_removes_its_directory_after_a_refusal_in_the_extraction_pass(
    tmp_path, monkeypatch
):
    _monkeypatch_ceilings(monkeypatch, stream_bytes=_LOW_STREAM_CEILING)
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    made: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        made.append(Path(real_mkdtemp(*args, **kwargs)))
        return str(made[-1])

    monkeypatch.setattr(tempfile, "mkdtemp", recording_mkdtemp)

    report = validate_package(_b64(_symlink_over_a_directory(20)), "package.tar.gz", "Hypervisor")

    assert report["structural"] == {
        "passed": False,
        "errors": ["Failed to extract package: PackageLimitError"],
    }
    assert "extraction stopped" not in json.dumps(report)
    # The validator extracted into a directory of its own here and removed it.
    assert [path.parent for path in made] == [temp_root]
    assert list(temp_root.iterdir()) == []


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "test-internal-token")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def test_the_validate_route_answers_a_refused_package_with_its_report(client, monkeypatch):
    package = _HOSTILE["global-headers"]
    monkeypatch.setattr(settings, "validate_package_max_bytes", len(package) + 1)

    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": _b64(package), "filename": "package.tar.gz"},
        headers={"X-Internal-Token": "test-internal-token"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert body["structural"]["errors"] == ["Failed to extract package: PackageLimitError"]
