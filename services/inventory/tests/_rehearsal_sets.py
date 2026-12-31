"""Generated files of templates and of devices that use them, and what a rehearsal of
both has to say of each row (issue #2610, INV-BULK-32). Used by `test_bulk_rehearsal.py`
(SQLite) and `test_bulk_rehearsal_live_pg.py` (PostgreSQL).

`seeded` stores a lab, `generated` makes one document from a
random generator, and `compared` rehearses it through the real route, then runs the two
real create-only imports of the same rows on the same database, and holds the rehearsal
to their reports row by row.

The one difference a rehearsal must have is made visible to the imports instead of being
taken out of the comparison: where a device row names a template whose own row the
template import rejected, the device import is sent the same row naming `UNKNOWN`. That
row then ends exactly where the rehearsal ends it, and its reason, translated, is the
rehearsal's. Every other row is sent as it is.
"""

import json
import random
import uuid
from collections import Counter

from app.database import Base
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from sqlalchemy import select

UNKNOWN = "no template of this name"
_FIELDS = [
    {"key": "ip", "label": "IP", "type": "string", "required": True},
    {"key": "slots", "label": "Slots", "type": "number"},
]
SECTIONS = [{"name": "General", "fields": _FIELDS}]


async def seeded(session_factory) -> None:
    """Empty every table, then store four device templates, two of them named apart by a
    space alone and one without a vendor, a port and a dynamic template, two devices, two
    drivers, and a hypervisor."""
    async with session_factory() as db:
        for table in reversed(Base.metadata.sorted_tables):
            await db.execute(table.delete())
        db.add(DeviceGroup(name="No Pool"))
        drivers = [
            DriverPackage(
                name=name,
                connection_type=connection_type,
                filename="d.zip",
                storage_key=name,
                size_bytes=1,
                sha256="0" * 64,
                uploaded_by="seed",
            )
            for name, connection_type in (("Drv", "Management"), ("Recipe", "Hypervisor"))
        ]
        hypervisor = Hypervisor(
            name="hv", endpoint="e", hypervisor_type="proxmox", secret_id=uuid.uuid4()
        )
        db.add_all([*drivers, hypervisor])
        await db.flush()
        on_driver = {"driver_id": drivers[0].id, "vendor": "V", "model": "M"}
        # A stored template requires no field, so a row judged on it, and not on the
        # document's template of the name, would be a create.
        fields = [{**field, "required": False} for field in _FIELDS]
        stored = {
            "Stored": on_driver,
            "Twin": on_driver,
            "Twin ": on_driver,
            "NoVendor": {"driver_id": drivers[0].id},
            "Port": {"template_type": "port", "vendor": "V", "model": "M"},
            "Dyn": {
                "template_type": "dynamic",
                "driver_id": drivers[1].id,
                "hypervisor_id": hypervisor.id,
                "vendor": "V",
                "model": "M",
            },
        }
        templates = {
            name: DeviceTemplate(
                name=name,
                sections=[{"name": "General", "fields": fields}],
                **more,
            )
            for name, more in stored.items()
        }
        db.add_all(templates.values())
        await db.flush()
        db.add_all(
            Device(
                name=name,
                template_id=templates["Stored"].id,
                topology_type="PHYSICAL",
                field_data={"ip": name},
            )
            for name in ("held", "held ")
        )
        await db.commit()


async def tables(session_factory) -> dict[str, list[dict]]:
    """Every column of every row of every table, a table's rows in a fixed order."""
    async with session_factory() as db:
        return {
            table.name: sorted(
                (dict(row) for row in (await db.execute(select(table))).mappings()), key=repr
            )
            for table in Base.metadata.sorted_tables
        }


# Names of template rows and of the templates device rows name: new ones, stored ones, and
# ones that differ from another entry only by a space or by case.
_TEMPLATE_NAMES = (
    *("New", "New ", " New", "new", "Other", "Third", "Fourth"),
    *("Stored", " Stored", "Stored ", "stored", "Twin", "Twin ", "Twin  ", "Port", "Dyn"),
)
_DEVICE_NAMES = ("a", "b", "c", "d", "e", "f", "g", "a ", " b", "A", "held", "held ", " held")
_NOT_ROWS = (None, 7, "text", [], True)


def _template_kinds() -> list[dict]:
    device = {"template_type": "device", "driver_name": "Drv"}
    port = {"template_type": "port", "driver_name": None}
    dynamic = {
        "template_type": "dynamic",
        "driver_name": "Recipe",
        "hypervisor_name": "hv",
    }
    return [device] * 6 + [port, dynamic]


def _template_changes() -> list[dict]:
    """Cells that change a good template row; most of them make it a bad one."""
    values = {
        "name": (None, "", "   ", 5, ["x"], "nul\x00", "n" * 256),
        "template_type": ("switch", 3, "port", "dynamic", "", None),
        "driver_name": ("Nope", 5, "Recipe", "Drv", "", None, "  "),
        "hypervisor_name": ("Nope", ["x"], "hv", " "),
        "exclusive": ("maybe", "no", 0, 2),
        "vendor": ("v" * 256, "", "unknown", None, "v\x00", 4),
        "model": ("m" * 256, " ", None),
        "part_number": ("p" * 256, "", "P"),
        "icon": ("i\x00", "chip"),
        "description": (["d"], "text"),
        "sections": (
            *("{oops", '["\\ud800"]', "[" * 100_000, "1" * 5000, "7", "[]", "null", ""),
            *(7, {}, [], None, [{"name": "S"}], json.dumps(SECTIONS)),
            [{"name": "S", "fields": [_FIELDS[0], _FIELDS[0]]}],
            [{"name": "S", "fields": [_FIELDS[0], {**_FIELDS[0], "key": "IP"}]}],
            [{"name": "S", "fields": [{**_FIELDS[0], "key": "two words"}]}],
            [{"name": "S", "fields": [{**_FIELDS[0], "type": "colour"}]}],
            [{"name": "S", "fields": [{"key": "pw", "label": "P", "type": "password"}]}],
        ),
        "poll_interval_seconds": ("often", 1, 90, "90", 1.5, 10**12, True),
    }
    return [{column: value} for column, cells in values.items() for value in cells]


def _device_changes() -> list[dict]:
    values = {
        "name": (None, "", "  ", 5, {}, "nul\x00", "n" * 256),
        "template_name": (None, "", "  ", 5, ["x"], "Nope", "NoVendor"),
        "topology_type": (None, "", "MOON", 1, "CLOUD"),
        "status": ("", None, "BAD", 0, "OFFLINE", "IN_USE"),
        "field_data": (
            *({}, None, "", [], 7, "{oops", '{"ip": "\\ud800"}', "[" * 100_000, "[1]"),
            *({"ip": 5}, {"slots": 1}, {"ip": "x", "slots": "many"}, {"ip": "x", "other": 1}),
            *({"ip": "a\x00"}, {"ip": "x", "slots": 2}, '{"ip": "text"}', {"pw": "s"}),
        ),
        "poll_interval_seconds": ("often", 1, 90, "90", 1.5, 10**12),
    }
    return [{column: value} for column, cells in values.items() for value in cells]


def generated(rng: random.Random) -> tuple[list, list]:
    """The template rows and the device rows of one document. About a third of the template
    rows and of the device rows carry one or two changed cells."""

    def changed(row: dict, changes: list[dict]) -> dict:
        for _ in range(rng.choice((0, 0, 0, 0, 1, 2))):
            row = {**row, **rng.choice(changes)}
        return {k: v for k, v in row.items() if k == "name" or rng.random() > 0.02}

    templates: list = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(_template_kinds())
        row = {"name": rng.choice(_TEMPLATE_NAMES), "vendor": "V", "model": "M"}
        templates.append(changed({**row, "sections": SECTIONS, **kind}, _template_changes()))
    planned = [row["name"] for row in templates if isinstance(row["name"], str)]
    devices: list = []
    for _ in range(rng.randint(0, 9)):
        template = rng.choice(planned if planned and rng.random() < 0.7 else _TEMPLATE_NAMES)
        if rng.random() < 0.15:
            template = rng.choice((template.strip(), f" {template}", f"{template} "))
        row = {
            "name": rng.choice(_DEVICE_NAMES),
            "template_name": template,
            "topology_type": "PHYSICAL",
            "field_data": {"ip": "192.0.2.1"},
        }
        devices.append(changed(row, _device_changes()))
    for rows in (templates, devices):
        if rng.random() < 0.1:
            rows.insert(rng.randint(0, len(rows)), rng.choice(_NOT_ROWS))
    return templates, devices


def _file(document) -> dict:
    return {"file": ("f.json", json.dumps(document).encode(), "application/json")}


async def rehearsed(client, templates: list, devices: list) -> dict:
    document = {"templates": templates, "devices": devices}
    resp = await client.post("/import/rehearsal", files=_file(document))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def imported(client, resource: str, rows: list, **params) -> dict:
    params = {"create_only": "true", **params}
    resp = await client.post(f"/{resource}/import", params=params, files=_file(rows))
    assert resp.status_code == 200, resp.text
    return resp.json()


def refused_name(row, refused: set[str], stored: set[str]) -> str | None:
    """The rejected template a device row names, read as INV-BULK-9 reads the cell: as
    written when a template of the file or a stored one has exactly that name, and without
    its outer spaces otherwise."""
    written = row.get("template_name") if isinstance(row, dict) else None
    if not isinstance(written, str):
        return None
    name = written if written in refused | stored else written.strip()
    return name if name in refused else None


async def compared(client, session_factory, templates: list, devices: list) -> Counter:
    """Hold the rehearsal of one document to the two imports, which stay committed. The
    count of rows by what became of them, for the caller to see that every case came up."""
    before = await tables(session_factory)
    joint = await rehearsed(client, templates, devices)
    assert await tables(session_factory) == before
    already = {row["name"] for row in before["device_templates"]}

    first = await imported(client, "templates", templates)
    created, rejected = (
        {row["identity"] for row in first["rows"] if row["action"] == action}
        for action in ("create", "reject")
    )
    refused = rejected - created - {None}
    stored = already | created
    named = [refused_name(row, refused, stored) for row in devices]
    sent = [
        row if name is None else {**row, "template_name": UNKNOWN}
        for row, name in zip(devices, named, strict=True)
    ]
    second = await imported(client, "devices", sent)
    seen = Counter()
    for row, name in zip(second["rows"], named, strict=True):
        if row["reason"] == f"template not found by name: {UNKNOWN!r}":
            row["reason"] = f"its template {name!r} was refused in the same file"
            seen["refused with its template"] += 1
            seen["refused with its template, which is stored"] += name in already
    assert joint == {
        "templates": {**first, "dry_run": True},
        "devices": {**second, "dry_run": True},
    }
    seen.update(f"templates {row['action']}" for row in first["rows"])
    seen.update(f"devices {row['action']}" for row in second["rows"])
    seen["devices created on a template of the document"] += sum(
        row["action"] == "create" and item["template_name"] in created
        for row, item in zip(second["rows"], devices, strict=True)
    )
    return seen
