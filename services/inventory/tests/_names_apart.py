"""Stored names that an import could take for one another, and a database holding a
device, a template, a driver, and a hypervisor of each (issue #2377).

`NAMES` puts together, under one visible name or one CSV cell, every way two different
names met in the importer's reading or could meet in a looser one: a blank character of
each kind `str.strip` removes at either end, nothing but blanks, upper and lower case, the
composed and the decomposed form of one letter, a character that shows as nothing, the two
line endings, and apostrophes before a formula character. No two entries are equal.
Each row's values differ from every other row's in every column that has room for it, so a
row written over another shows. Used by `test_bulk.py` (SQLite) and
`test_bulk_round_trip_live_pg.py` (PostgreSQL)."""

import io
import uuid
from unittest.mock import AsyncMock, patch

from app.models.hypervisor import Hypervisor

NAMES = (
    "X",
    " X",
    "X ",
    "X  ",
    "X\t",
    "X\n",
    "X\r",
    "X\x1f",
    "X\x85",
    "\u00a0X",
    "X\u2009",
    "X\u3000",
    "\u200bX",
    "\ufeffX",
    "x",
    " ",
    "  ",
    "caf\u00e9",
    "cafe\u0301",
    "a\nb",
    "a\r\nb",
    '"X"',
    "=x",
    " =x",
    "'=x",
    "''=x",
    "' =x",
    "\t",
    "'\t",
    "'x",
)
_STATUSES = ("AVAILABLE", "OFFLINE", "MAINTENANCE")


def before_blank_names_were_refused():
    """The routes as they were before issue #2407: a device, a template, and a driver could
    be stored under a name of nothing but blanks, and such a row is still there."""
    return patch("app.schemas.column_bounds.is_blank", return_value=False)


async def _ok(response) -> dict:
    assert response.status_code in (200, 201), response.text
    return response.json()


async def add_driver(client, name: str, connection_type: str = "Management") -> str:
    files = {"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")}
    data = {"name": name, "connection_type": connection_type}
    with before_blank_names_were_refused():
        return (await _ok(await client.post("/drivers", data=data, files=files)))["id"]


async def add_hypervisor(session_factory, name: str) -> str:
    async with session_factory() as db:
        row = Hypervisor(name=name, endpoint="e", hypervisor_type="proxmox", secret_id=uuid.uuid4())
        db.add(row)
        await db.commit()
        return str(row.id)


async def add_template(client, name: str, driver_id: str, mark: str = "1", **more) -> dict:
    """A template whose every free-text column holds `mark`."""
    body = {
        "name": name,
        "driver_id": driver_id,
        "vendor": f"{mark}v",
        "model": f"{mark}m",
        "part_number": f"{mark}p",
        "description": mark,
        "icon": mark,
        "sections": [
            {"name": f"S{mark}", "fields": [{"key": "k", "label": "K", "type": "string"}]}
        ],
        **more,
    }
    with before_blank_names_were_refused():
        return await _ok(await client.post("/templates", json=body))


async def add_device(client, name: str, template_id: str, n: int = 0) -> dict:
    body = {
        "name": name,
        "template_id": template_id,
        "topology_type": ("PHYSICAL", "CLOUD")[n % 2],
        "status": _STATUSES[n % 3],
        "field_data": {"k": f"value {n}"},
        "poll_interval_seconds": 60 + n,
    }
    with before_blank_names_were_refused():
        return await _ok(await client.post("/devices", json=body))


async def seed_every_name(client, session_factory) -> None:
    """For each name: a driver, a hypervisor, a device template of that name on that
    driver, a dynamic template on that hypervisor, and a device of that name on that
    template. The hypervisor route refuses a name of nothing but blanks, so those
    hypervisors have another."""
    recipe = await add_driver(client, "Recipe", "Hypervisor")
    for n, name in enumerate(NAMES):
        poll = {"poll_interval_seconds": 100 + n, "exclusive": bool(n % 2)}
        driver = await add_driver(client, name)
        template = await add_template(client, name, driver, name, **poll)
        await add_device(client, name, template["id"], n)
        hypervisor = await add_hypervisor(session_factory, name if name.strip() else f"blank {n}")
        dynamic = {"template_type": "dynamic", "hypervisor_id": hypervisor}
        await add_template(client, f"dynamic {n}", recipe, name, **dynamic, **poll)


async def import_file(client, kind: str, content: bytes, fmt: str, dry_run: bool) -> list[dict]:
    """The report's rows. Execution's answer about live instances, asked only when a
    dynamic template's hypervisor would change, is "none", so nothing but the row's own
    reading keeps the stored one."""
    with patch("app.services.template_service.refuse_while_live_rows", new=AsyncMock()):
        response = await client.post(
            f"/{kind}/import",
            params={"format": fmt, "dry_run": "true" if dry_run else "false"},
            files={"file": (f"x.{fmt}", io.BytesIO(content), "text/plain")},
        )
    return (await _ok(response))["rows"]


async def assert_round_trip_changes_nothing(client, stored_rows, kind, fmt, dry_run) -> None:
    """The export of `kind`, imported back as it is: one `update` per stored row, under
    its own name, every stored column but the update's stamps what it was (a dry run
    leaves those too), and the next export the same bytes. `stored_rows()` reads every
    column of every row of the kind, in id order."""
    before = await stored_rows()
    exported = await client.get(f"/{kind}/export", params={"format": fmt})
    assert exported.status_code == 200, exported.text
    rows = await import_file(client, kind, exported.content, fmt, dry_run)
    assert [(r["action"], r["reason"]) for r in rows] == [("update", None)] * len(before)
    assert sorted(r["identity"] for r in rows) == sorted(r["name"] for r in before)
    after = await stored_rows()
    if not dry_run:
        # What an update records about itself (INV-DEV-10), which a no-op one does too.
        stamps = {"modified_by", "modified_by_name", "updated_at"}
        before, after = (
            [{k: v for k, v in row.items() if k not in stamps} for row in stored]
            for stored in (before, after)
        )
    assert after == before
    again = await client.get(f"/{kind}/export", params={"format": fmt})
    assert again.content == exported.content
