"""Driver uploads past herd_common's DRIVER_PACKAGE_CEILINGS, through the gateway (issue #1649).

The unit suites pin each ceiling of the driver archive walk in-process. Here the upload
goes through Traefik to the built inventory image, which reads the tar with the
herd_common installed in it: a package past a ceiling answers its fixed 422 detail and
stores nothing, an honest package uploaded after the refusals is stored with its
flags, and the inventory container is the same one, never restarted, across all of it
(same container id, restart count, and start time).

Each refused package is small compressed (the largest about 23 KB) and costs the walk
at most the stream ceiling of decompression.
"""

from __future__ import annotations

import gzip
import io
import subprocess
import tarfile
import uuid

import pytest
from conftest import REPO_ROOT

pytestmark = pytest.mark.asyncio

_END = b"\0" * 1024


def _header(name: str, size: int = 0, type_: bytes = tarfile.REGTYPE) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = size
    info.type = type_
    return info.tobuf(format=tarfile.GNU_FORMAT)


def _member(name: str, data: bytes = b"") -> bytes:
    return _header(name, len(data)) + data + b"\0" * ((512 - len(data) % 512) % 512)


def _pax_record(keyword: bytes, value: bytes) -> bytes:
    body = b" " + keyword + b"=" + value + b"\n"
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


_METADATA = _member("driver_metadata.json", b'{"supports_vrf": true}')
_DRIVER = _member("driver.py", b"class Driver:\n    pass\n")

# Each package and the detail its refusal answers.
_HOSTILE = {
    "entries": (
        gzip.compress(_DRIVER + _METADATA)
        + gzip.compress(_member("f") * 5_000) * 2
        + gzip.compress(_END),
        "Driver package has more than 10000 entries; nothing was stored",
    ),
    "stream-bytes": (
        gzip.compress(_DRIVER + _METADATA + _header("big.bin", 2**40)),
        "Driver package has more than 104857600 bytes uncompressed, headers and padding "
        "included; nothing was stored",
    ),
    "global-headers": (
        gzip.compress(
            _DRIVER
            + _METADATA
            + b"".join(
                _header("pax_global_header", 1, tarfile.XGLTYPE) + b"\0" * 512 + _member(f"g{i}")
                for i in range(9)
            )
            + _END
        ),
        "Driver package has more than 4096 bytes of pax global headers; nothing was stored",
    ),
    "global-size": (
        gzip.compress(
            _DRIVER
            + _METADATA
            + _header("pax_global_header", 15, tarfile.XGLTYPE)
            + _pax_record(b"size", b"140000").ljust(512, b"\0")
            + _header("driver_metadata.json") * 3
            + b"\0" * 140_000
            + _END
        ),
        "Driver package has a pax global header that sets a member size, which is not "
        "supported; nothing was stored",
    ),
    "sparse": (
        gzip.compress(
            _DRIVER
            + _METADATA
            + _header("././@PaxHeader", 105, tarfile.XHDTYPE)
            + (
                _pax_record(b"GNU.sparse.major", b"1")
                + _pax_record(b"GNU.sparse.minor", b"0")
                + _pax_record(b"GNU.sparse.name", b"s.bin")
                + _pax_record(b"GNU.sparse.realsize", b"%d" % 2**40)
            ).ljust(512, b"\0")
            + _member("s.bin", b"1\n0\n1\n")
            + _END
        ),
        "Driver package has a sparse member, which is not supported; nothing was stored",
    ),
}


def _inventory_state() -> str:
    """`<container id> <restart count> <start time>` of the stack's inventory.

    Bare `docker compose`, so COMPOSE_FILE and COMPOSE_PROJECT_NAME from the
    environment pick the stack, as for every other compose call the tests make."""
    try:
        cid = subprocess.run(
            ["docker", "compose", "ps", "-q", "inventory"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        state = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}} {{.RestartCount}} {{.State.StartedAt}}", cid],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        pytest.fail(f"cannot read the inventory container through docker: {exc}")
    assert cid and state.returncode == 0, (cid, state.stderr)
    return state.stdout.strip()


async def _driver_names(client) -> set[str]:
    resp = await client.get("/inventory/drivers", params={"limit": 500})
    resp.raise_for_status()
    return {d["name"] for d in resp.json()["items"]}


async def test_packages_past_a_ceiling_are_refused_and_inventory_stays_up(admin_client):
    before = _inventory_state()
    prefix = f"ceiling-{uuid.uuid4().hex[:8]}"

    for ceiling, (package, detail) in _HOSTILE.items():
        resp = await admin_client.post(
            "/inventory/drivers",
            files={"file": ("driver.tar.gz", package, "application/gzip")},
            data={"name": f"{prefix}-{ceiling}", "connection_type": "Management"},
        )
        assert resp.status_code == 422, (ceiling, resp.text)
        assert resp.json()["detail"] == detail, ceiling

    assert not {n for n in await _driver_names(admin_client) if n.startswith(prefix)}

    honest = gzip.compress(_DRIVER + _METADATA + _END)
    resp = await admin_client.post(
        "/inventory/drivers",
        files={"file": ("driver.tar.gz", io.BytesIO(honest), "application/gzip")},
        data={"name": f"{prefix}-honest", "connection_type": "Management"},
    )
    try:
        assert resp.status_code == 201, resp.text
        assert resp.json()["supports_vrf"] is True
    finally:
        if resp.status_code == 201:
            await admin_client.delete(f"/inventory/drivers/{resp.json()['id']}")

    assert _inventory_state() == before
