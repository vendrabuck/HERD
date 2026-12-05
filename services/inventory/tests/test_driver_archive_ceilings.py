"""The driver upload's tar read under herd_common's DRIVER_PACKAGE_CEILINGS (issue #1649).

Before #1649 ``_parse_driver_metadata`` found driver_metadata.json with
``TarFile.getmember``, which reads every member of the archive into memory before it
answers, and no ceiling bounded the entries, the decompressed stream, or the extended
and global header bytes in front of a member. Now it walks the archive through
``herd_common.bounded_tar.BoundedTarWalk``, holding one member at a time, and a package
past a ceiling is refused with a fixed 422 naming the ceiling, on create and on file
replace, before anything is stored. The metadata it reads is still the last entry of
that name, the one execution's extraction leaves on disk.

Archives are built in the tests; a large decompressed stream is built from gzip members
compressed once and repeated, which gzip reads as one stream. The walk's own
boundaries, to the byte, are pinned in services/common/tests/test_bounded_tar_walk.py.
"""

import gzip
import io
import json
import tarfile
from unittest.mock import patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.driver_package import DriverPackage
from app.services import driver_service
from app.services.driver_service import _parse_driver_metadata
from fastapi import HTTPException
from herd_common.bounded_tar import DRIVER_PACKAGE_CEILINGS
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

REFUSALS = {
    "entries": "Driver package has more than 10000 entries; nothing was stored",
    "stream-bytes": (
        "Driver package has more than 104857600 bytes uncompressed, headers and padding "
        "included; nothing was stored"
    ),
    "member-headers": (
        "Driver package has more than 1048576 bytes of pax extended headers and GNU long "
        "names in front of one member; nothing was stored"
    ),
    "global-headers": (
        "Driver package has more than 4096 bytes of pax global headers; nothing was stored"
    ),
    "global-size": (
        "Driver package has a pax global header that sets a member size, which is not "
        "supported; nothing was stored"
    ),
    "sparse": "Driver package has a sparse member, which is not supported; nothing was stored",
}

_storage: dict[str, bytes] = {}


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


def _override_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _storage.clear()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _override_admin
    with (
        patch.object(driver_service, "upload_object", side_effect=_storage.__setitem__),
        patch.object(driver_service, "delete_object", side_effect=_storage.pop),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


async def _stored_rows() -> list[DriverPackage]:
    async with TestSessionLocal() as db:
        return list((await db.execute(select(DriverPackage))).scalars().all())


async def _row_count() -> int:
    async with TestSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(DriverPackage))).scalar()


async def _upload(client, data: bytes, name: str = "D"):
    return await client.post(
        "/drivers",
        data={"name": name, "connection_type": "Management"},
        files={"file": ("driver.tar.gz", io.BytesIO(data), "application/octet-stream")},
    )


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


_END = b"\0" * 1024
_METADATA = _member("driver_metadata.json", b'{"supports_vrf": true}')


def _tgz(*pieces: bytes) -> bytes:
    """A gzip'd tar of `pieces` and the end of the archive."""
    return gzip.compress(b"".join(pieces) + _END)


def _repeated(piece: bytes, times: int) -> bytes:
    """driver_metadata.json, then `piece` `times` times, then the end: each part
    compressed once and the gzip member repeated."""
    return gzip.compress(_METADATA) + gzip.compress(piece) * times + gzip.compress(_END)


# One package for each ceiling, each refused by that ceiling alone. In each, the
# metadata comes first, so a read that stopped at the first metadata entry would never
# see what follows it.
_HOSTILE = {
    "entries": _repeated(_member("f") * 5_000, 2),
    # A hundred and one members, each behind its own pax header of just under 1 MiB.
    "stream-bytes": _repeated(
        _record(tarfile.XHDTYPE, _pax_records_of_block_size(2047), "././@PaxHeader")
        + _member("p.txt", b"x"),
        101,
    ),
    "member-headers": _tgz(
        _METADATA,
        _record(tarfile.XHDTYPE, _pax_records_of_block_size(1200), "././@PaxHeader"),
        _record(tarfile.XHDTYPE, _pax_records_of_block_size(1200), "././@PaxHeader"),
        _member("driver.py", b"class Driver:\n    pass\n"),
    ),
    "global-headers": _tgz(
        _METADATA,
        *(
            _record(tarfile.XGLTYPE, _pax_record(b"comment", b"g"), "pax_global_header")
            + _member(f"g{i}.txt")
            for i in range(9)
        ),
    ),
    # A pax global header setting size=140000, then three empty metadata entries and
    # the 140,000 bytes the global size would have each of them read.
    "global-size": _tgz(
        _METADATA,
        _record(tarfile.XGLTYPE, _pax_record(b"size", b"140000"), "pax_global_header"),
        _header("driver_metadata.json") * 3,
        b"\0" * 140_000,
    ),
    "sparse": _tgz(
        _METADATA,
        _record(
            tarfile.XHDTYPE,
            _pax_record(b"GNU.sparse.major", b"1")
            + _pax_record(b"GNU.sparse.minor", b"0")
            + _pax_record(b"GNU.sparse.name", b"s.bin")
            + _pax_record(b"GNU.sparse.realsize", b"%d" % 2**40),
            "././@PaxHeader",
        ),
        _member("s.bin", b"1\n0\n1\n"),
    ),
}


@pytest.fixture
def stream_reached(monkeypatch):
    """How far the read moved each decompressed stream it opened: the stream's position
    when it was closed. It only records; the stream reads as it always does."""
    reached: list[int] = []

    class _RecordingGzipFile(gzip.GzipFile):
        def close(self):
            if self.fileobj is not None:
                reached.append(self.tell())
            super().close()

    monkeypatch.setattr(gzip, "GzipFile", _RecordingGzipFile)
    return reached


# --- The refusals, through the routes ------------------------------------------------------


@pytest.mark.parametrize("ceiling", _HOSTILE)
async def test_a_package_past_a_ceiling_is_refused_on_upload_and_nothing_is_stored(client, ceiling):
    resp = await _upload(client, _HOSTILE[ceiling])

    assert resp.status_code == 422
    assert resp.json()["detail"] == REFUSALS[ceiling]
    assert _storage == {}
    assert await _row_count() == 0


@pytest.mark.parametrize("ceiling", _HOSTILE)
async def test_a_package_past_a_ceiling_on_file_replace_leaves_the_stored_file(client, ceiling):
    created = await _upload(client, _tgz(_member("driver.py", b"class Driver:\n    pass\n")))
    assert created.status_code == 201
    driver_id = created.json()["id"]
    stored_before = dict(_storage)
    before = [(r.sha256, r.storage_key, r.size_bytes) for r in await _stored_rows()]

    resp = await client.put(
        f"/drivers/{driver_id}/file",
        files={"file": ("other.tar.gz", io.BytesIO(_HOSTILE[ceiling]), "application/gzip")},
    )

    assert resp.status_code == 422
    assert resp.json()["detail"] == REFUSALS[ceiling]
    assert _storage == stored_before
    assert [(r.sha256, r.storage_key, r.size_bytes) for r in await _stored_rows()] == before


@pytest.mark.parametrize(
    ("ceiling", "reached"),
    [
        # The metadata member, the 10,000 after it... the 10,000th entry is the 9,999th
        # f; the header of the next one is read and refused.
        ("entries", 1024 + 9_999 * 512 + 512),
        # The metadata, the first pax header and its record, the second header's block.
        ("member-headers", 1024 + 512 + 1200 * 512 + 512),
        # The metadata, eight global headers with records and members, the ninth block.
        ("global-headers", 1024 + 8 * (1024 + 512) + 512),
        # The metadata, the global header and its record, the next member's header.
        ("global-size", 1024 + 1024 + 512),
        # The metadata, the pax header and its record, the member's header; no map.
        ("sparse", 1024 + 512 + 512 + 512),
    ],
)
def test_a_refused_package_is_read_no_further_than_its_ceiling(stream_reached, ceiling, reached):
    with pytest.raises(HTTPException) as exc:
        _parse_driver_metadata("d.tar.gz", _HOSTILE[ceiling])

    assert exc.value.detail == REFUSALS[ceiling]
    assert stream_reached == [reached]


def test_the_stream_ceiling_stops_the_read_at_100_mib(stream_reached):
    with pytest.raises(HTTPException) as exc:
        _parse_driver_metadata("d.tar.gz", _HOSTILE["stream-bytes"])

    assert exc.value.detail == REFUSALS["stream-bytes"]
    assert len(stream_reached) == 1
    assert stream_reached[0] <= DRIVER_PACKAGE_CEILINGS.stream_bytes


def test_a_member_declaring_a_terabyte_is_refused_before_the_read_passes_over_it(
    stream_reached,
):
    with pytest.raises(HTTPException) as exc:
        _parse_driver_metadata("d.tar.gz", _tgz(_METADATA, _header("big.bin", 2**40)))

    assert exc.value.detail == REFUSALS["stream-bytes"]
    # The metadata, and the big member's header block; none of its data.
    assert stream_reached == [1024 + 512]


async def test_a_global_size_record_is_refused_at_upload(client, monkeypatch):
    """tarfile would give each metadata entry after the global header 140,000 bytes its
    header block did not declare, so reading one would leave the stream past the next
    header and tarfile would seek back, which a gzip stream does by decompressing again
    from its start. The upload is refused at the first entry after the global header,
    and the gzip stream is never rewound."""
    rewinds = []
    real_rewind = gzip._GzipReader._rewind

    def counting_rewind(self):
        rewinds.append(self)
        return real_rewind(self)

    monkeypatch.setattr(gzip._GzipReader, "_rewind", counting_rewind)

    resp = await _upload(client, _HOSTILE["global-size"])

    assert resp.status_code == 422
    assert resp.json()["detail"] == REFUSALS["global-size"]
    assert rewinds == []
    assert _storage == {}
    assert await _row_count() == 0


# --- Honest packages, at the ceilings --------------------------------------------------------


async def test_a_package_at_every_ceiling_uploads_with_its_flags(client):
    """Exactly 10,000 entries, a run of extended headers of exactly 1 MiB in front of a
    member, and exactly 4,096 bytes of pax global headers, with the metadata last."""
    run = _record(tarfile.XHDTYPE, _pax_records_of_block_size(2047), "././@PaxHeader") + _record(
        tarfile.GNUTYPE_LONGNAME, b"lib/" + b"n" * 150 + b".py"
    )
    globals_ = _record(tarfile.XGLTYPE, _pax_records_of_block_size(8), "pax_global_header")
    pieces = [globals_, run + _member("replaced", b"y = 2\n")]
    pieces += [_member(f"e/f{i}") for i in range(DRIVER_PACKAGE_CEILINGS.entries - 2)]
    pieces.append(_member("driver_metadata.json", b'{"supports_dry_run": true}'))

    resp = await _upload(client, _tgz(*pieces))

    assert resp.status_code == 201, resp.text
    assert resp.json()["supports_dry_run"] is True
    assert resp.json()["supports_vrf"] is False


async def test_one_entry_past_the_ceiling_is_refused_even_after_the_metadata(client):
    pieces = [_METADATA] + [_member(f"e/f{i}") for i in range(DRIVER_PACKAGE_CEILINGS.entries)]

    resp = await _upload(client, _tgz(*pieces))

    assert resp.status_code == 422
    assert resp.json()["detail"] == REFUSALS["entries"]


def test_the_read_holds_one_member_at_a_time(monkeypatch):
    held: list[int] = []
    real_next = tarfile.TarFile.next

    def recording_next(self):
        held.append(len(self.members))
        return real_next(self)

    monkeypatch.setattr(tarfile.TarFile, "next", recording_next)
    package = _tgz(*(_member(f"lib/f{i}.py", b"x = 1\n") for i in range(300)), _METADATA)

    assert _parse_driver_metadata("d.tar.gz", package) == {"supports_vrf": True}
    assert len(held) > 300
    assert max(held) <= 1


# --- Which metadata entry is read ------------------------------------------------------------


def _metadata(flags: dict) -> bytes:
    return _member("driver_metadata.json", json.dumps(flags).encode())


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (
            [_metadata({"supports_vrf": True}), _metadata({"supports_dry_run": True})],
            {"supports_dry_run": True},
        ),
        (
            [_metadata({"supports_dry_run": True}), _metadata({"supports_vrf": True})],
            {"supports_vrf": True},
        ),
        # An earlier entry over the bound is passed over, as getmember passed it over.
        (
            [
                _header("driver_metadata.json", 2 * 1024 * 1024) + b"\0" * (2 * 1024 * 1024),
                _metadata({"supports_vrf": True}),
            ],
            {"supports_vrf": True},
        ),
        # The last entry a directory or a link: no metadata, flags closed.
        (
            [
                _metadata({"supports_vrf": True}),
                _header("driver_metadata.json", 0, tarfile.DIRTYPE),
            ],
            {},
        ),
    ],
    ids=["dry-run-last", "vrf-last", "oversized-then-small", "directory-last"],
)
def test_the_last_entry_of_the_name_is_the_one_read(entries, expected):
    """The last, as execution's extraction leaves it on disk and as getmember read it."""
    package = _tgz(_member("driver.py", b"class Driver: pass\n"), *entries)
    assert _parse_driver_metadata("d.tar.gz", package) == expected


def test_a_last_entry_over_the_bound_is_refused_after_a_small_one():
    package = _tgz(
        _metadata({"supports_vrf": True}),
        _header("driver_metadata.json", 2 * 1024 * 1024) + b"\0" * (2 * 1024 * 1024),
    )
    with pytest.raises(HTTPException) as exc:
        _parse_driver_metadata("d.tar.gz", package)
    assert exc.value.detail == (
        "driver_metadata.json is larger than 1048576 bytes; nothing was stored"
    )


@pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE], ids=["sym", "hard"])
def test_a_link_named_driver_metadata_reads_as_no_metadata(link_type):
    """Only a regular file is read: following a link would take tarfile back through
    members the walk no longer holds. The flags are closed, the safe side."""
    link = tarfile.TarInfo("driver_metadata.json")
    link.type = link_type
    link.linkname = "real_metadata.json"
    package = _tgz(
        _member("real_metadata.json", b'{"supports_vrf": true}'),
        link.tobuf(format=tarfile.GNU_FORMAT),
    )
    assert _parse_driver_metadata("d.tar.gz", package) == {}


@pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE], ids=["sym", "hard"])
def test_a_link_named_driver_metadata_is_passed_over_by_a_later_file(link_type):
    """The walk goes on past the link and reads the regular file after it."""
    link = tarfile.TarInfo("driver_metadata.json")
    link.type = link_type
    link.linkname = "real_metadata.json"
    package = _tgz(
        _member("real_metadata.json", b'{"supports_vrf": true}'),
        link.tobuf(format=tarfile.GNU_FORMAT),
        _metadata({"supports_dry_run": True}),
    )
    assert _parse_driver_metadata("d.tar.gz", package) == {"supports_dry_run": True}


# --- Archives that cannot be read are no metadata, as before ---------------------------------


async def test_a_truncated_package_uploads_with_its_flags_closed(client):
    whole = _tgz(_METADATA, *(_member(f"f{i}", b"x" * 700) for i in range(20)))

    resp = await _upload(client, whole[: len(whole) // 2])

    assert resp.status_code == 201
    assert resp.json()["supports_vrf"] is False


async def test_a_package_gzipped_twice_uploads_with_its_flags_closed(client):
    resp = await _upload(client, gzip.compress(_tgz(_METADATA)))

    assert resp.status_code == 201
    assert resp.json()["supports_vrf"] is False
