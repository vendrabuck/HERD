"""Integration tests for bulk import/export across the running stack.

These exercise the real gateway routes (/api/inventory/* and /api/cabling/*),
the inventory resolve-by-name internal endpoint reached via the cabling import,
and the existing topology validator. They self-seed via the session fixtures in
conftest.py and clean up what they create.

Requires a running stack (`make test-integration`). Not run in the stack-free
unit tier.
"""

import csv
import io
import json
import uuid

import httpx
import pytest

from ._device_teardown import delete_device_checked
from ._topology_teardown import delete_topology_checked


@pytest.mark.asyncio
async def test_devices_export_json_carries_template_name(admin_client, fresh_device):
    resp = await admin_client.get("/inventory/devices/export", params={"format": "json"})
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["resource"] == "devices"
    match = [d for d in doc["items"] if d["name"] == fresh_device["name"]]
    assert match, "exported devices should include the freshly seeded device"
    assert match[0]["template_name"]
    assert "template_id" not in match[0]


@pytest.mark.asyncio
async def test_devices_export_csv_content_type(admin_client, fresh_device):
    resp = await admin_client.get("/inventory/devices/export", params={"format": "csv"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "name,template_name,topology_type" in resp.text.splitlines()[0]


@pytest.mark.asyncio
async def test_device_import_dry_run_writes_nothing(admin_client, dut_template):
    name = f"int-bulk-dry-{uuid.uuid4().hex[:8]}"
    items = [
        {
            "name": name,
            "template_name": dut_template["name"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        }
    ]
    resp = await admin_client.post(
        "/inventory/devices/import",
        params={"format": "json", "dry_run": "true"},
        files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["dry_run"] is True
    assert report["created"] == 1
    # Confirm nothing was written.
    listing = await admin_client.get("/inventory/devices", params={"search": name, "limit": 500})
    assert all(d["name"] != name for d in listing.json()["items"])


@pytest.mark.asyncio
async def test_device_import_commit_and_per_row_report(admin_client, dut_template):
    good = f"int-bulk-good-{uuid.uuid4().hex[:8]}"
    items = [
        {
            "name": good,
            "template_name": dut_template["name"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
        {
            "name": f"int-bulk-bad-{uuid.uuid4().hex[:8]}",
            "template_name": "no-such-template-xyz",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {},
        },
    ]
    created_id = None
    try:
        resp = await admin_client.post(
            "/inventory/devices/import",
            params={"format": "json"},
            files={"file": ("d.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
        assert resp.status_code == 200, resp.text
        report = resp.json()
        assert report["created"] == 1
        assert report["rejected"] == 1
        listing = await admin_client.get(
            "/inventory/devices", params={"search": good, "limit": 500}
        )
        match = [d for d in listing.json()["items"] if d["name"] == good]
        assert match, "the good row should have been created despite the bad row"
        created_id = match[0]["id"]
    finally:
        if created_id:
            await delete_device_checked(admin_client, created_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_device_import_row_that_names_another_template_is_rejected(
    admin_client, fresh_devices, dut_template, mgmt_driver, fmt
):
    """Issue #2336 through the gateway: one file with a device whose row names another
    template and a device whose row names its own. The first is rejected with both
    template names and stays as it was, the second is updated, and the dry run reports
    the same rows."""
    moved, kept = await fresh_devices(2)
    resp = await admin_client.post(
        "/inventory/templates",
        json={
            "name": f"int-bulk-other-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": mgmt_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "sections": [{"name": "General", "fields": []}],
        },
    )
    assert resp.status_code == 201, resp.text
    other = resp.json()
    rows = [
        {"name": moved["name"], "template_name": other["name"], "status": "MAINTENANCE"},
        {"name": kept["name"], "template_name": dut_template["name"], "status": "MAINTENANCE"},
    ]
    if fmt == "json":
        body = json.dumps(rows).encode()
    else:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=["name", "template_name", "status"])
        writer.writeheader()
        writer.writerows(rows)
        body = out.getvalue().encode()
    reason = (
        f"the device is on template {dut_template['name']!r} and the row names "
        f"{other['name']!r}; an import cannot move a device to another template"
    )
    try:
        before = {}
        for device in (moved, kept):
            got = await admin_client.get(f"/inventory/devices/{device['id']}")
            assert got.status_code == 200, got.text
            before[device["id"]] = got.json()
        for dry_run in ("true", "false"):
            resp = await admin_client.post(
                "/inventory/devices/import",
                params={"format": fmt, "dry_run": dry_run},
                files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
            )
            assert resp.status_code == 200, resp.text
            assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
                (moved["name"], "reject", reason),
                (kept["name"], "update", None),
            ]
            after_moved = await admin_client.get(f"/inventory/devices/{moved['id']}")
            assert after_moved.json() == before[moved["id"]]
            after_kept = (await admin_client.get(f"/inventory/devices/{kept['id']}")).json()
            assert after_kept["template_id"] == dut_template["id"]
            if dry_run == "true":
                assert after_kept == before[kept["id"]]
            else:
                assert after_kept["status"] == "MAINTENANCE"
    finally:
        gone = await admin_client.delete(f"/inventory/templates/{other['id']}")
        assert gone.status_code == 204, gone.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_devices_whose_names_differ_by_an_outer_space_keep_their_values(
    admin_client, fresh_device, dut_template, fmt
):
    """Issue #2377 through the gateway: a device whose name is another's with a space at
    the end, both exported and imported back, a dry run first. Each row updates its own
    device and no value moves. A name that matches the first one only when trimmed is
    rejected. The file holds the two devices' rows of the export, in its order, so no
    other device of the stack is written."""
    columns = ("topology_type", "status", "field_data")
    resp = await admin_client.post(
        "/inventory/devices",
        json={
            "name": fresh_device["name"] + " ",
            "template_id": dut_template["id"],
            "topology_type": "CLOUD",
            "status": "MAINTENANCE",
            "field_data": {"model": "the other one"},
        },
    )
    assert resp.status_code == 201, resp.text
    spaced = resp.json()

    async def values() -> list[dict]:
        found = []
        for device in (fresh_device, spaced):
            got = await admin_client.get(f"/inventory/devices/{device['id']}")
            assert got.status_code == 200, got.text
            found.append({key: got.json()[key] for key in ("name", *columns)})
        return found

    def report_rows(resp: httpx.Response) -> list[tuple]:
        assert resp.status_code == 200, resp.text
        return [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]]

    names = [fresh_device["name"], spaced["name"]]
    try:
        before = await values()
        assert all(before[0][key] != before[1][key] for key in columns)
        export = await admin_client.get("/inventory/devices/export", params={"format": fmt})
        assert export.status_code == 200, export.text
        if fmt == "json":
            rows = [item for item in export.json()["items"] if item["name"] in names]
            body = json.dumps(rows).encode()
        else:
            reader = csv.DictReader(io.StringIO(export.text, newline=""))
            rows = [row for row in reader if row["name"] in names]
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
            writer.writeheader()
            writer.writerows(rows)
            body = out.getvalue().encode()
        assert sorted(row["name"] for row in rows) == sorted(names)
        for dry_run in ("true", "false"):
            resp = await admin_client.post(
                "/inventory/devices/import",
                params={"format": fmt, "dry_run": dry_run},
                files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
            )
            assert report_rows(resp) == [(row["name"], "update", None) for row in rows]
            assert await values() == before

        written = " " + names[0]
        row = {"name": written, "template_name": dut_template["name"], "status": "OFFLINE"}
        resp = await admin_client.post(
            "/inventory/devices/import",
            params={"format": "json", "dry_run": "false"},
            files={"file": ("d.json", io.BytesIO(json.dumps([row]).encode()), "text/plain")},
        )
        reason = (
            f"no device is named {written!r}, but one is named {names[0]!r}, and the names "
            f"differ only by a space at the start or end; correct the name to update "
            f"{names[0]!r}, or give a new device another name"
        )
        assert report_rows(resp) == [(written, "reject", reason)]
        assert await values() == before
    finally:
        await delete_device_checked(admin_client, spaced["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_create_only_import_leaves_a_stored_device_as_it_was(
    admin_client, fresh_device, dut_template, fmt
):
    """INV-BULK-31 through the gateway: a file with a stored device's row, a new one, and
    the new one again, a dry run first. The stored device keeps every value the API
    answers, and only the new row creates. A value that is no boolean is refused before
    anything is written."""
    new = f"int-bulk-only-{uuid.uuid4().hex[:8]}"
    columns = {
        "template_name": dut_template["name"],
        "topology_type": "CLOUD",
        "status": "MAINTENANCE",
        "field_data": {"model": "from the file"},
    }
    items = [{"name": name, **columns} for name in (fresh_device["name"], new, new)]
    if fmt == "json":
        body = json.dumps(items).encode()
    else:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=["name", *columns])
        writer.writeheader()
        writer.writerows({**i, "field_data": json.dumps(i["field_data"])} for i in items)
        body = out.getvalue().encode()

    async def send(dry_run: str, create_only: str) -> httpx.Response:
        return await admin_client.post(
            "/inventory/devices/import",
            params={"format": fmt, "dry_run": dry_run, "create_only": create_only},
            files={"file": (f"d.{fmt}", io.BytesIO(body), "text/plain")},
        )

    async def stored(name: str) -> list[dict]:
        resp = await admin_client.get("/inventory/devices", params={"search": name, "limit": 500})
        assert resp.status_code == 200, resp.text
        return [d for d in resp.json()["items"] if d["name"] == name]

    def refused(name: str) -> tuple:
        return (name, "reject", f"Device with name '{name}' already exists")

    path = f"/inventory/devices/{fresh_device['id']}"
    before = (await admin_client.get(path)).json()
    assert before["topology_type"] != "CLOUD" and before["status"] != "MAINTENANCE"
    try:
        resp = await send("false", "maybe")
        assert resp.status_code == 422, resp.text
        assert await stored(new) == []
        for dry_run in ("true", "false"):
            resp = await send(dry_run, "true")
            assert resp.status_code == 200, resp.text
            report = resp.json()
            assert [(r["identity"], r["action"], r["reason"]) for r in report["rows"]] == [
                refused(fresh_device["name"]),
                (new, "create", None),
                refused(new),
            ]
            assert (report["created"], report["updated"], report["rejected"]) == (1, 0, 2)
            assert (await admin_client.get(path)).json() == before
            assert len(await stored(new)) == (0 if dry_run == "true" else 1)
    finally:
        for device in await stored(new):
            await delete_device_checked(admin_client, device["id"])


@pytest.mark.asyncio
async def test_a_file_that_names_its_template_is_written_only_while_that_has_not_changed(
    admin_client, mgmt_driver
):
    """INV-BULK-34 through the gateway, with the values exactly as `GET /templates/{id}` gives
    them: created on the template as it was read, refused once it changed, and created again
    with the new version. Half of the two values writes nothing."""
    mark = uuid.uuid4().hex[:8]
    body = {
        "name": f"int-bulk-read-{mark}",
        "template_type": "device",
        "driver_id": mgmt_driver["id"],
        "vendor": "IntegrationVendor",
        "model": "IntegrationModel",
        "sections": [
            {"name": "Site", "fields": [{"key": "rack", "label": "Rack", "type": "string"}]}
        ],
    }
    made = await admin_client.post("/inventory/templates", json=body)
    assert made.status_code == 201, made.text
    path = f"/inventory/templates/{made.json()['id']}"

    async def send(name: str, read: dict, **params) -> httpx.Response:
        row = {"name": name, "template_name": body["name"], "topology_type": "PHYSICAL"}
        both = {"template_id": read["id"], "template_updated_at": read["updated_at"]}
        return await admin_client.post(
            "/inventory/devices/import",
            params={"create_only": "true", **both, **params},
            files={"file": ("d.json", json.dumps([row]).encode(), "application/json")},
        )

    def end(resp: httpx.Response) -> tuple:
        assert resp.status_code == 200, resp.text
        [row] = resp.json()["rows"]
        return row["action"], row["reason"]

    async def stored() -> list[dict]:
        params = {"template_id": made.json()["id"], "limit": 500}
        resp = await admin_client.get("/inventory/devices", params=params)
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]

    first, second = f"int-bulk-read-{mark}-1", f"int-bulk-read-{mark}-2"
    try:
        before = (await admin_client.get(path)).json()
        assert end(await send(first, before)) == ("create", None)
        sections = [
            {"name": "Site", "fields": [{"key": "rack", "label": "The rack", "type": "string"}]}
        ]
        changed = await admin_client.put(path, json={"sections": sections})
        assert changed.status_code == 200, changed.text
        for dry_run in ("true", "false"):
            assert end(await send(second, before, dry_run=dry_run)) == (
                "reject",
                f"the row names template '{body['name']}', and the template that was read for it "
                "was changed since; plan the row again on the template as it is now",
            )
        half = await admin_client.post(
            "/inventory/devices/import",
            params={"template_id": before["id"]},
            files={"file": ("d.json", b"[]", "application/json")},
        )
        assert half.status_code == 422, half.text
        assert [device["name"] for device in await stored()] == [first]
        assert end(await send(second, changed.json())) == ("create", None)
    finally:
        for device in await stored():
            await delete_device_checked(admin_client, device["id"])
        gone = await admin_client.delete(path)
        assert gone.status_code in (200, 204), gone.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_create_only_import_leaves_a_stored_template_as_it_was(
    admin_client, mgmt_driver, fmt
):
    """INV-BULK-31 through the gateway, for templates: a file with a stored template's row,
    one whose row also names an unknown driver, a new one, and the new one again, a dry run
    first. The stored template keeps every value the API answers, `modified_by` and
    `updated_at` included, and only the new row creates. Each of the two names the account
    that created it (INV-TPL-30)."""
    tag = uuid.uuid4().hex[:8]
    held, new = f"int-bulk-held-{tag}", f"int-bulk-only-{tag}"
    sections = [{"name": "General", "fields": [{"key": "k", "label": "K", "type": "string"}]}]
    made = await admin_client.post(
        "/inventory/templates",
        json={
            "name": held,
            "template_type": "device",
            "driver_id": mgmt_driver["id"],
            "vendor": "Held",
            "model": "Held",
            "description": "held",
            "sections": sections,
        },
    )
    assert made.status_code == 201, made.text
    path = f"/inventory/templates/{made.json()['id']}"
    columns = {
        "template_type": "device",
        "driver_name": mgmt_driver["name"],
        "vendor": "File",
        "model": "File",
        "description": "from the file",
        "sections": [{"name": "File", "fields": sections[0]["fields"]}],
    }
    items = [
        {"name": held, **columns},
        {"name": held, **columns, "driver_name": f"no-such-driver-{tag}"},
        {"name": new, **columns},
        {"name": new, **columns},
    ]
    if fmt == "json":
        body = json.dumps(items).encode()
    else:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=["name", *columns])
        writer.writeheader()
        writer.writerows({**i, "sections": json.dumps(i["sections"])} for i in items)
        body = out.getvalue().encode()

    async def stored(name: str) -> list[dict]:
        resp = await admin_client.get("/inventory/templates/export", params={"format": "json"})
        assert resp.status_code == 200, resp.text
        return [t for t in resp.json()["items"] if t["name"] == name]

    def refused(name: str) -> tuple:
        return (name, "reject", f"Template with name '{name}' already exists")

    try:
        before = (await admin_client.get(path)).json()
        for dry_run in ("true", "false"):
            resp = await admin_client.post(
                "/inventory/templates/import",
                params={"format": fmt, "dry_run": dry_run, "create_only": "true"},
                files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
            )
            assert resp.status_code == 200, resp.text
            report = resp.json()
            assert [(r["identity"], r["action"], r["reason"]) for r in report["rows"]] == [
                refused(held),
                refused(held),
                (new, "create", None),
                refused(new),
            ]
            assert (report["created"], report["updated"], report["rejected"]) == (1, 0, 3)
            assert (await admin_client.get(path)).json() == before
            assert len(await stored(new)) == (0 if dry_run == "true" else 1)
        me = (await admin_client.get("/auth/me")).json()["id"]
        listed = await admin_client.get("/inventory/templates", params={"limit": 500})
        audit = {
            t["name"]: (t["created_by"], t["modified_by"])
            for t in listed.json()["items"]
            if t["name"] in (held, new)
        }
        assert audit == {held: (me, None), new: (me, None)}
    finally:
        listed = await admin_client.get("/inventory/templates", params={"limit": 500})
        for template in listed.json()["items"]:
            if template["name"] in (held, new):
                gone = await admin_client.delete(f"/inventory/templates/{template['id']}")
                assert gone.status_code == 204, gone.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_template_rows_update_only_what_they_then_hold(admin_client, mgmt_driver, fmt):
    """Issue #2397 through the gateway: a shared device template with a poll interval and
    a port template, both exported and imported back, a dry run first, are updates that
    change nothing; then a row with an unreadable `exclusive` and a row with another type
    are rejected and leave the templates as they were. The file holds the two templates'
    rows of the export, in its order, so no other template of the stack is written."""
    tag = uuid.uuid4().hex[:8]
    sections = [{"name": "General", "fields": [{"key": "k", "label": "K", "type": "string"}]}]
    bodies = [
        {
            "name": f"int-bulk-shared-{tag}",
            "template_type": "device",
            "driver_id": mgmt_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "exclusive": False,
            "poll_interval_seconds": 3600,
            "sections": sections,
        },
        {"name": f"int-bulk-port-{tag}", "template_type": "port", "sections": sections},
    ]
    created: list[dict] = []

    async def stored() -> list[dict]:
        found = []
        for template in created:
            got = await admin_client.get(f"/inventory/templates/{template['id']}")
            assert got.status_code == 200, got.text
            stamps = ("updated_at", "modified_by")
            found.append({k: v for k, v in got.json().items() if k not in stamps})
        return found

    async def import_rows(rows: list[dict], columns: list[str], dry_run: str) -> list[tuple]:
        if fmt == "json":
            body = json.dumps(rows).encode()
        else:
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
            body = out.getvalue().encode()
        resp = await admin_client.post(
            "/inventory/templates/import",
            params={"format": fmt, "dry_run": dry_run},
            files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
        )
        assert resp.status_code == 200, resp.text
        return [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]]

    try:
        for body in bodies:
            resp = await admin_client.post("/inventory/templates", json=body)
            assert resp.status_code == 201, resp.text
            created.append(resp.json())
        names = [template["name"] for template in created]
        before = await stored()
        export = await admin_client.get("/inventory/templates/export", params={"format": fmt})
        assert export.status_code == 200, export.text
        if fmt == "json":
            columns = []
            rows = [item for item in export.json()["items"] if item["name"] in names]
        else:
            reader = csv.DictReader(io.StringIO(export.text, newline=""))
            rows = [row for row in reader if row["name"] in names]
            columns = list(reader.fieldnames)
        assert sorted(row["name"] for row in rows) == sorted(names)
        wrong = [
            {"name": names[0], "exclusive": "ture", "template_type": "device"},
            {"name": names[1], "exclusive": "true", "template_type": "device"},
        ]
        for dry_run in ("true", "false"):
            assert await import_rows(rows, columns, dry_run) == [
                (row["name"], "update", None) for row in rows
            ]
            assert await stored() == before
            assert await import_rows(wrong, list(wrong[0]), dry_run) == [
                (
                    names[0],
                    "reject",
                    "exclusive: must be true, yes, y, or 1, or else false, no, n, or 0",
                ),
                (
                    names[1],
                    "reject",
                    "the template is of type 'port' and the row says 'device'; "
                    "an import cannot change a template's type",
                ),
            ]
            assert await stored() == before
    finally:
        gone = [
            await admin_client.delete(f"/inventory/templates/{template['id']}")
            for template in created
        ]
        assert [resp.status_code for resp in gone] == [204] * len(created), [r.text for r in gone]


@pytest.mark.asyncio
async def test_resolve_by_name_internal_requires_token(base_url):
    """The internal resolve-by-name endpoint is token-guarded (no JWT path)."""
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        resp = await client.post(
            f"{base_url}/inventory/devices/resolve-by-name",
            json={"names": ["anything"]},
            headers={"X-Internal-Token": "definitely-wrong"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_topology_import_rejects_unreachable_edge(admin_client, fresh_devices):
    """An imported topology whose edge has no physical path is rejected by the
    existing validator, exactly as an interactively drawn one would be."""
    devices = await fresh_devices(2)
    a, b = devices[0], devices[1]
    # No cabling connection exists between a and b, so the edge is unreachable.
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"name": a["name"]}, "label": a["name"]}},
            {"id": "n2", "data": {"device": {"name": b["name"]}, "label": b["name"]}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2", "data": {"layer": "L1"}}],
    }
    items = [{"name": f"int-bulk-topo-{uuid.uuid4().hex[:8]}", "canvas": canvas}]
    resp = await admin_client.post(
        "/cabling/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["rejected"] == 1
    # The exact reason (issue #1147): "validation failed" alone matched every
    # validator refusal, not the unreachable edge this test builds.
    # The line is named by its two devices, never by its id (issue #2152).
    named = f"topology validation failed: no_path({a['name']} to {b['name']})"
    assert report["rows"][0]["reason"] == named, report


@pytest.mark.asyncio
async def test_topology_import_rejects_unknown_device_name(admin_client):
    """A canvas referencing a device name that does not exist in this instance's
    inventory is rejected with an unresolved-name reason."""
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"name": f"ghost-{uuid.uuid4().hex}"}, "label": "g"}},
        ],
        "edges": [],
    }
    items = [{"name": f"int-bulk-ghost-{uuid.uuid4().hex[:8]}", "canvas": canvas}]
    resp = await admin_client.post(
        "/cabling/topologies/import",
        params={"format": "json"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["rejected"] == 1
    assert "unresolved device names" in report["rows"][0]["reason"]


@pytest.mark.asyncio
async def test_topology_export_roundtrips_isolated_node(admin_client, fresh_device):
    """A topology with a single device node (no edges) exports and re-imports,
    resolving the device by name on the way back in. Re-importing the exported
    file updates the original, which its id names, rather than creating a duplicate
    (issues #336 and #2382)."""
    name = f"int-bulk-rt-{uuid.uuid4().hex[:8]}"
    create = await admin_client.post("/cabling/topologies", json={"name": name})
    assert create.status_code == 201, create.text
    tid = create.json()["id"]
    canvas = {
        "nodes": [
            {
                "id": "n1",
                "data": {
                    "device": {"id": fresh_device["id"], "name": fresh_device["name"]},
                    "label": fresh_device["name"],
                },
            }
        ],
        "edges": [],
    }
    try:
        upd = await admin_client.put(f"/cabling/topologies/{tid}", json={"canvas_data": canvas})
        assert upd.status_code == 200, upd.text

        exported = await admin_client.get("/cabling/topologies/export", params={"format": "json"})
        assert exported.status_code == 200
        items = [t for t in exported.json()["items"] if t["name"] == name]
        assert items, "export should include the created topology"
        node = items[0]["canvas"]["nodes"][0]
        assert node["data"]["device"]["name"] == fresh_device["name"]
        assert "id" not in node["data"]["device"]

        resp = await admin_client.post(
            "/cabling/topologies/import",
            params={"format": "json"},
            files={
                "file": (
                    "t.json",
                    io.BytesIO(json.dumps(items).encode()),
                    "application/json",
                )
            },
        )
        assert resp.status_code == 200, resp.text
        report = resp.json()
        # The existing topology is updated, not duplicated.
        assert report["updated"] == 1
        assert report["created"] == 0
        listing = await admin_client.get("/cabling/topologies", params={"limit": 500})
        dupes = [t for t in listing.json()["items"] if t["name"] == name]
        assert len(dupes) == 1, "re-import must update the original, not duplicate it"
        assert dupes[0]["id"] == tid
    finally:
        await delete_topology_checked(admin_client, tid)


@pytest.mark.asyncio
async def test_topology_csv_roundtrip_preserves_chosen_ports(admin_client, fresh_devices):
    """Issue #1006: CSV export writes the ports the editor stored (never a React Flow
    handle id), and importing that CSV writes them back where the fork-save resolver
    reads them, so a round trip keeps every port assignment. The CSV is imported under a
    new name with no id, so what is read back was written by the import. First change
    one id in the export and check that the rejected line leaves both connections
    and the original version history intact (#2497)."""
    a, b = await fresh_devices(2)
    for port in ("eth1", "eth2"):
        cable = await admin_client.post(
            "/cabling/connections",
            json={
                "device_a_id": a["id"],
                "port_a": port,
                "device_b_id": b["id"],
                "port_b": port,
                "connection_type": "L1",
            },
        )
        assert cable.status_code == 201, cable.text
    name = f"int-bulk-ports-{uuid.uuid4().hex[:8]}"
    canvas = {
        "nodes": [
            {"id": "n1", "data": {"device": {"id": a["id"], "name": a["name"]}}},
            {"id": "n2", "data": {"device": {"id": b["id"], "name": b["name"]}}},
        ],
        "edges": [
            {
                "id": f"e-{port}",
                "source": "n1",
                "target": "n2",
                "sourceHandle": "right",
                "targetHandle": "left",
                "data": {"layer": "L1", "source_port_name": port, "target_port_name": port},
            }
            for port in ("eth1", "eth2")
        ],
    }
    copy_name = f"{name}-copy"
    create = await admin_client.post("/cabling/topologies", json={"name": name})
    assert create.status_code == 201, create.text
    tid = create.json()["id"]
    failure: BaseException | None = None
    try:
        upd = await admin_client.put(f"/cabling/topologies/{tid}", json={"canvas_data": canvas})
        assert upd.status_code == 200, upd.text

        exported = await admin_client.get("/cabling/topologies/export", params={"format": "csv"})
        assert exported.status_code == 200
        rows = [r for r in csv.DictReader(io.StringIO(exported.text)) if r["topology_name"] == name]
        assert [(r["source_port"], r["target_port"]) for r in rows] == [
            ("eth1", "eth1"),
            ("eth2", "eth2"),
        ]

        # A valid but unknown id on just the second line must not leave the first
        # as the whole stored canvas (#2497). Change no other cell of the export.
        versions_url = f"/cabling/topologies/{tid}/versions"
        before = await admin_client.get(versions_url)
        assert before.status_code == 200, before.text
        broken = io.StringIO(newline="")
        writer = csv.DictWriter(broken, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows([rows[0], {**rows[1], "topology_id": str(uuid.uuid4())}])
        refused = await admin_client.post(
            "/cabling/topologies/import",
            params={"format": "csv"},
            files={"file": ("broken.csv", broken.getvalue().encode(), "text/csv")},
        )
        assert refused.status_code == 200, refused.text
        assert [row["action"] for row in refused.json()["rows"]] == ["reject", "reject"]
        original = await admin_client.get(f"/cabling/topologies/{tid}")
        assert original.status_code == 200, original.text
        assert original.json()["canvas_data"] == upd.json()["canvas_data"]
        after = await admin_client.get(versions_url)
        assert after.status_code == 200, after.text
        assert after.json() == before.json()

        body = "topology_name,source_device,source_port,target_device,target_port,layer\n"
        body += "".join(
            f"{copy_name},{r['source_device']},{r['source_port']},{r['target_device']},"
            f"{r['target_port']},{r['layer']}\n"
            for r in rows
        )
        resp = await admin_client.post(
            "/cabling/topologies/import",
            params={"format": "csv"},
            files={"file": ("t.csv", io.BytesIO(body.encode()), "text/csv")},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] == 1, resp.text

        [copied] = await _topologies_named(admin_client, copy_name)
        detail = await admin_client.get(f"/cabling/topologies/{copied['id']}")
        edges = detail.json()["canvas_data"]["edges"]
        assert [
            (e["data"].get("source_port_name"), e["data"].get("target_port_name")) for e in edges
        ] == [("eth1", "eth1"), ("eth2", "eth2")]
    except BaseException as exc:
        failure = exc
        raise
    finally:
        await delete_topology_checked(admin_client, tid)
        await _delete_topologies_named(admin_client, copy_name, failure)


def _malformed(line: int, why: str) -> dict:
    """The 422 of a CSV that is not well formed (issue #2611)."""
    return {
        "detail": f"Invalid CSV: the row that begins on line {line} could not be read: {why}. "
        "Nothing was imported; fix the file and retry"
    }


@pytest.mark.asyncio
async def test_a_topology_csv_with_an_open_mark_is_refused_and_the_topology_kept(
    admin_client, fresh_devices
):
    """Issue #2611 through the gateway: the export of a topology with three lines, one
    quotation mark typed before one cell of each line in turn. Each file is refused, and the
    topology keeps its canvas and its versions; it was stored without its later lines."""
    a, b = await fresh_devices(2)
    name = f"int-bulk-open-mark-{uuid.uuid4().hex[:8]}"
    nodes = [
        {"id": f"n{n}", "data": {"device": {"id": device["id"], "name": device["name"]}}}
        for n, device in enumerate((a, b))
    ]
    ends = {"source": "n0", "target": "n1", "sourceHandle": "right", "targetHandle": "left"}
    edges = [{"id": f"e{n}", **ends, "data": {"layer": "L1"}} for n in range(3)]
    create = await admin_client.post("/cabling/topologies", json={"name": name})
    assert create.status_code == 201, create.text
    url = f"/cabling/topologies/{create.json()['id']}"
    try:
        canvas = {"canvas_data": {"nodes": nodes, "edges": edges}}
        saved = await admin_client.put(url, json=canvas)
        assert saved.status_code == 200, saved.text
        before = [(await admin_client.get(path)).json() for path in (url, f"{url}/versions")]
        export = await admin_client.get("/cabling/topologies/export", params={"format": "csv"})
        header, *lines = _file_of(export, "csv", {name}).decode().splitlines()
        assert len(lines) == 3
        for at in range(3):
            # Before the empty source port, whose loss the import took for an update.
            cells = lines[at].split(",")
            cells[2] = '"' + cells[2]
            typed = [header, *lines[:at], ",".join(cells), *lines[at + 1 :]]
            for dry_run in ("true", "false"):
                resp = await admin_client.post(
                    "/cabling/topologies/import",
                    params={"format": "csv", "dry_run": dry_run},
                    files={"file": ("t.csv", "\r\n".join(typed).encode(), "text/csv")},
                )
                refusal = _malformed(at + 2, "a quotation mark is opened and not closed")
                assert (resp.status_code, resp.json()) == (422, refusal)
        after = [(await admin_client.get(path)).json() for path in (url, f"{url}/versions")]
        assert after == before
    finally:
        await delete_topology_checked(admin_client, create.json()["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"])
@pytest.mark.parametrize(
    ("cells", "why"),
    [
        ('"{t},PHYSICAL', "a quotation mark is opened and not closed"),
        (
            '"{t}"x,PHYSICAL',
            "text follows a closing quotation mark on line 3, so a mark is missing or in the "
            "wrong place",
        ),
        ("{t},PHY\rSICAL", "a carriage return inside it breaks it in two"),
        ("{t},PHYSICAL,lost", "it has text in more cells than the header line has"),
    ],
    ids=["open", "text_after", "return", "too_long"],
)
async def test_a_malformed_device_csv_is_refused_and_creates_no_device(
    admin_client, dut_template, cells, why, dry_run
):
    """The import dialog's request (issue #2611): the good row before the malformed one is
    not stored either."""
    name = f"int-bulk-malformed-{uuid.uuid4().hex[:8]}"
    template = dut_template["name"]
    text = (
        f"name,template_name,topology_type\n{name}-1,{template},PHYSICAL\n"
        f"{name}-2,{cells.format(t=template)}\n{name}-3,{template},PHYSICAL\n"
    )
    resp = await admin_client.post(
        "/inventory/devices/import",
        params={"format": "csv", "dry_run": dry_run},
        files={"file": ("d.csv", text.encode(), "text/csv")},
    )
    assert (resp.status_code, resp.json()) == (422, _malformed(3, why))
    listing = await admin_client.get("/inventory/devices", params={"search": name, "limit": 500})
    assert listing.json()["items"] == []


async def _topologies_named(client, name: str) -> list[dict]:
    listing = await client.get("/cabling/topologies", params={"search": name, "limit": 500})
    assert listing.status_code == 200, listing.text
    return [t for t in listing.json()["items"] if t["name"] == name]


def _file_of(export: httpx.Response, fmt: str, names: set[str]) -> bytes:
    """The rows of the topologies with these names, as the export wrote them and in its
    order, so an import of the file writes no other topology of the stack."""
    assert export.status_code == 200, export.text
    if fmt == "json":
        doc = export.json()
        doc["items"] = [item for item in doc["items"] if item["name"] in names]
        return json.dumps(doc).encode()
    reader = csv.DictReader(io.StringIO(export.text, newline=""))
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
    writer.writeheader()
    writer.writerows(row for row in reader if row["topology_name"] in names)
    return out.getvalue().encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_topologies_of_one_name_exported_and_imported_back_keep_their_canvases(
    admin_client, user_client, fresh_devices, fmt
):
    """Issue #2382 through the gateway: two topologies of one name with two owners, and a
    third whose name has a space at the end. Their export, imported back by an admin and
    by the owner of one, a dry run first, changes no canvas, revision, or version, and
    creates nothing. The same file without its ids, as an older release wrote it, is
    refused for the shared name. The last row's canvas is then changed in the file, and
    only the topology of that row changes."""
    a, b = await fresh_devices(2)
    ports = ("eth1", "eth2", "eth3")
    for port in ports:
        ends = {"device_a_id": a["id"], "port_a": port, "device_b_id": b["id"], "port_b": port}
        cable = await admin_client.post("/cabling/connections", json=ends)
        assert cable.status_code == 201, cable.text
    name = f"int-bulk-twin-{uuid.uuid4().hex[:8]}"
    made: list[tuple] = []

    async def stored() -> list[dict]:
        found = []
        for _, tid in made:
            detail = await admin_client.get(f"/cabling/topologies/{tid}")
            versions = await admin_client.get(f"/cabling/topologies/{tid}/versions")
            assert (detail.status_code, versions.status_code) == (200, 200)
            found.append({"topology": detail.json(), "versions": versions.json()})
        return found

    async def import_as(client, body: bytes, dry_run: str) -> list[tuple]:
        resp = await client.post(
            "/cabling/topologies/import",
            params={"format": fmt, "dry_run": dry_run},
            files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
        )
        assert resp.status_code == 200, resp.text
        return [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]]

    owners = ((admin_client, name), (user_client, name), (admin_client, name + " "))
    try:
        for x, ((client, given), port) in enumerate(zip(owners, ports, strict=True)):
            created = await client.post("/cabling/topologies", json={"name": given})
            assert created.status_code == 201, created.text
            made.append((client, created.json()["id"]))
            data = {"layer": "L1", "source_port_name": port, "target_port_name": port}
            canvas = {
                "nodes": [
                    {
                        "id": node_id,
                        "position": {"x": x, "y": 40},
                        "data": {"device": {"id": device["id"], "name": device["name"]}},
                    }
                    for node_id, device in (("n1", a), ("n2", b))
                ],
                "edges": [{"id": "e1", "source": "n1", "target": "n2", "data": data}],
            }
            saved = await client.put(
                f"/cabling/topologies/{made[-1][1]}", json={"canvas_data": canvas}
            )
            assert saved.status_code == 200, saved.text

        before = await stored()
        export = await admin_client.get("/cabling/topologies/export", params={"format": fmt})
        body = _file_of(export, fmt, {name, name + " "})
        for dry_run in ("true", "false"):
            rows = await import_as(admin_client, body, dry_run)
            assert sorted(rows) == [
                ("update", name, None),
                ("update", name, None),
                ("update", name + " ", None),
            ]
            assert await stored() == before
            rows = await import_as(user_client, body, dry_run)
            assert sorted(identity for _, identity, _ in rows) == [name, name, name + " "]
            # The admin's two rows are refused; the user's own is at most a no-op.
            assert [action for action, _, _ in rows].count("reject") >= 2
            assert "create" not in {action for action, _, _ in rows}
            assert await stored() == before
        for given, count in ((name, 2), (name + " ", 1)):
            assert len(await _topologies_named(admin_client, given)) == count

        twin_ids = [tid for _, tid in made]
        if fmt == "json":
            doc = json.loads(body)
            old = [{k: v for k, v in item.items() if k != "id"} for item in doc["items"]]
            no_ids = json.dumps(old).encode()
            doc["items"][-1]["canvas"]["edges"] = []
            changed_id = doc["items"][-1]["id"]
            changed = json.dumps(doc).encode()
        else:
            table = list(csv.reader(io.StringIO(body.decode(), newline="")))
            no_ids = "".join(",".join(cells[:-1]) + "\n" for cells in table).encode()
            table[-1][2] = table[-1][4] = ""
            changed_id = table[-1][-1]
            changed = "".join(",".join(cells) + "\n" for cells in table).encode()
        refused = [r for r in await import_as(admin_client, no_ids, "false") if r[1] == name]
        assert {action for action, _, _ in refused} == {"reject"}
        assert await stored() == before

        rows = await import_as(admin_client, changed, "false")
        assert [action for action, _, _ in rows] == ["update"] * 3
        after = await stored()
        for tid, was, now in zip(twin_ids, before, after, strict=True):
            assert (was != now) == (tid == changed_id)
    finally:
        for client, tid in made:
            await delete_topology_checked(client, tid)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_after_device_renames_imported_back_changes_nothing(
    admin_client, fresh_devices, fmt
):
    """Issue #2442 through the gateway: a topology of two cabled devices is saved, one of
    them is renamed, and then its old name is given to a third device. After each rename
    the export names the devices as they are called now, and imported back, a dry run
    first, it changes no canvas, revision, or version."""
    a, b, third = await fresh_devices(3)
    ends = {"device_a_id": a["id"], "port_a": "eth1", "device_b_id": b["id"], "port_b": "eth1"}
    cable = await admin_client.post("/cabling/connections", json=ends)
    assert cable.status_code == 201, cable.text
    name = f"int-bulk-renamed-{uuid.uuid4().hex[:8]}"
    created = await admin_client.post("/cabling/topologies", json={"name": name})
    assert created.status_code == 201, created.text
    tid = created.json()["id"]

    async def rename(device: dict, new: str) -> None:
        resp = await admin_client.put(f"/inventory/devices/{device['id']}", json={"name": new})
        assert resp.status_code == 200, resp.text

    async def stored() -> tuple:
        detail = await admin_client.get(f"/cabling/topologies/{tid}")
        versions = await admin_client.get(f"/cabling/topologies/{tid}/versions")
        assert (detail.status_code, versions.status_code) == (200, 200)
        return detail.json(), versions.json()

    def device_names(body: bytes) -> list[str]:
        if fmt == "json":
            [item] = json.loads(body)["items"]
            return [n["data"]["device"]["name"] for n in item["canvas"]["nodes"]]
        [line] = csv.DictReader(io.StringIO(body.decode(), newline=""))
        return [line["source_device"], line["target_device"]]

    try:
        data = {"layer": "L1", "source_port_name": "eth1", "target_port_name": "eth1"}
        canvas = {
            "nodes": [
                {"id": n, "data": {"device": {"id": device["id"], "name": device["name"]}}}
                for n, device in (("n1", a), ("n2", b))
            ],
            "edges": [{"id": "e1", "source": "n1", "target": "n2", "data": data}],
        }
        saved = await admin_client.put(f"/cabling/topologies/{tid}", json={"canvas_data": canvas})
        assert saved.status_code == 200, saved.text
        before = await stored()
        renamed = a["name"] + "-renamed"
        for device, new in ((a, renamed), (third, a["name"])):
            await rename(device, new)
            export = await admin_client.get("/cabling/topologies/export", params={"format": fmt})
            body = _file_of(export, fmt, {name})
            assert device_names(body) == [renamed, b["name"]]
            for dry_run in ("true", "false"):
                resp = await admin_client.post(
                    "/cabling/topologies/import",
                    params={"format": fmt, "dry_run": dry_run},
                    files={"file": (f"t.{fmt}", io.BytesIO(body), "text/plain")},
                )
                assert resp.status_code == 200, resp.text
                rows = [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]]
                assert rows == [("update", name, None)]
                assert await stored() == before
    finally:
        await delete_topology_checked(admin_client, tid)


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"])
@pytest.mark.parametrize("fragment", ["deep", "long_int"])
async def test_topology_import_the_parser_refuses_is_a_fixed_422_for_a_non_admin(
    user_client, dry_run, fragment
):
    """Issue #1511: a JSON import nested past the parser's depth bound (100,000 levels,
    past every bound measured, 3.12 to 3.14) or holding a 4,301-digit integer answered
    500 through the gateway to any signed-in user. It is a 422 with a fixed detail, and
    nothing is written. The file is 200 KB at most, under the import's upload bound.

    The cleanup deletes a topology the import should never have written; when the test
    has already failed, a failing cleanup is added to that failure as a note instead of
    replacing it."""
    name = f"int-bulk-unreadable-{uuid.uuid4().hex[:8]}"
    bad = "[" * 100_000 + "]" * 100_000 if fragment == "deep" else "1" * 4301
    row = json.dumps({"name": name, "canvas": {"nodes": [], "edges": []}})
    body = ('{"items": [' + row + '], "x": ' + bad + "}").encode()
    failure: BaseException | None = None
    try:
        resp = await user_client.post(
            "/cabling/topologies/import",
            params={"format": "json", "dry_run": dry_run},
            files={"file": ("t.json", io.BytesIO(body), "application/json")},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json() == {
            "detail": (
                "Invalid JSON: the document is nested too deeply or holds a number too long to read"
            )
        }
        listing = await user_client.get("/cabling/topologies", params={"limit": 500})
        assert listing.status_code == 200, listing.text
        assert all(t["name"] != name for t in listing.json()["items"])
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            listing = await user_client.get("/cabling/topologies", params={"limit": 500})
            assert listing.status_code == 200, listing.text
            for leaked in [t for t in listing.json()["items"] if t["name"] == name]:
                await delete_topology_checked(user_client, leaked["id"])
        except Exception as cleanup_exc:
            if failure is None:
                raise
            failure.add_note(f"cleanup after this failure also failed: {cleanup_exc!r}")


async def _delete_topologies_named(client, name: str, failure: BaseException | None) -> None:
    """Delete every topology called `name`; a cleanup failure after a test failure is
    added to that failure as a note instead of replacing it."""
    try:
        listing = await client.get("/cabling/topologies", params={"limit": 500})
        assert listing.status_code == 200, listing.text
        for leaked in [t for t in listing.json()["items"] if t["name"] == name]:
            await delete_topology_checked(client, leaked["id"])
    except Exception as cleanup_exc:
        if failure is None:
            raise
        failure.add_note(f"cleanup after this failure also failed: {cleanup_exc!r}")


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", ["true", "false"])
async def test_topology_import_item_that_is_not_an_object_is_a_rejected_row_for_a_non_admin(
    user_client, dry_run
):
    """Issue #1573: an item that is not an object, or a `name` of 1, answered 500
    through the gateway to any signed-in user. Each is a rejected row with a fixed
    reason, and the good row is judged on its own."""
    name = f"int-bulk-shape-{uuid.uuid4().hex[:8]}"
    items = [1, {"name": name, "canvas": {"nodes": [], "edges": []}}, {"name": 1}]
    failure: BaseException | None = None
    try:
        resp = await user_client.post(
            "/cabling/topologies/import",
            params={"format": "json", "dry_run": dry_run},
            files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
        )
        assert resp.status_code == 200, resp.text
        assert [(r["action"], r["identity"], r["reason"]) for r in resp.json()["rows"]] == [
            ("reject", None, "row is not an object"),
            ("create", name, None),
            ("reject", None, "name: must be a string"),
        ]
        listing = await user_client.get("/cabling/topologies", params={"limit": 500})
        assert listing.status_code == 200, listing.text
        landed = [t["name"] for t in listing.json()["items"] if t["name"] == name]
        assert landed == ([] if dry_run == "true" else [name])
    except BaseException as exc:
        failure = exc
        raise
    finally:
        await _delete_topologies_named(user_client, name, failure)


@pytest.mark.asyncio
async def test_a_topology_row_with_no_canvas_leaves_the_topology_as_it_was(
    user_client, fresh_device
):
    """Issue #2443 through the gateway: a row with a topology's id and no canvas is
    rejected, in the dry run and in the commit, and the stored topology and its versions
    are what they were."""
    name = f"int-bulk-no-canvas-{uuid.uuid4().hex[:8]}"
    created = await user_client.post("/cabling/topologies", json={"name": name})
    assert created.status_code == 201, created.text
    tid = created.json()["id"]
    try:
        device = {"id": fresh_device["id"], "name": fresh_device["name"]}
        canvas = {"nodes": [{"id": "n1", "data": {"device": device}}], "edges": []}
        saved = await user_client.put(f"/cabling/topologies/{tid}", json={"canvas_data": canvas})
        assert saved.status_code == 200, saved.text

        async def stored() -> tuple:
            detail = await user_client.get(f"/cabling/topologies/{tid}")
            versions = await user_client.get(f"/cabling/topologies/{tid}/versions")
            assert (detail.status_code, versions.status_code) == (200, 200)
            return detail.json(), versions.json()

        before = await stored()
        assert len(before[0]["canvas_data"]["nodes"]) == 1
        for dry_run in ("true", "false"):
            resp = await user_client.post(
                "/cabling/topologies/import",
                params={"format": "json", "dry_run": dry_run},
                files={
                    "file": (
                        "t.json",
                        io.BytesIO(json.dumps([{"id": tid, "name": name}]).encode()),
                        "application/json",
                    )
                },
            )
            assert resp.status_code == 200, resp.text
            [row] = resp.json()["rows"]
            assert (row["action"], row["identity"]) == ("reject", name)
            assert row["reason"].startswith("the row has no canvas")
            assert await stored() == before
    finally:
        await delete_topology_checked(user_client, tid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("canvas_json", "message"),
    [
        ('{"nodes": [1], "edges": []}', "canvas_data.nodes.0: must be an object"),
        (
            '{"nodes": [{"id": "n1", "data": {"k": ' + "[" * 200 + "]" * 200 + "}}]}",
            "canvas_data.nodes.0: is nested deeper than 64 levels",
        ),
    ],
    ids=["node_not_an_object", "deep"],
)
async def test_a_canvas_without_the_shape_is_a_422_and_the_topology_exports_as_stored(
    user_client, canvas_json, message
):
    """TOPO-SHAPE-5 and TOPO-BULK-24 through the gateway, as a non-admin: the canvas
    PUT is refused with the one `canvas_shape` item and stores nothing, and the
    export, which walks every topology, answers 200 with this one in it, as stored."""
    name = f"int-canvas-shape-{uuid.uuid4().hex[:8]}"
    failure: BaseException | None = None
    try:
        created = await user_client.post("/cabling/topologies", json={"name": name})
        assert created.status_code == 201, created.text
        topology_id = created.json()["id"]
        resp = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            content='{"canvas_data": ' + canvas_json + "}",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json() == {
            "detail": [{"type": "canvas_shape", "loc": ["body", "canvas_data"], "msg": message}]
        }
        got = await user_client.get(f"/cabling/topologies/{topology_id}")
        assert got.status_code == 200, got.text
        assert got.json()["canvas_data"] is None
        export = await user_client.get("/cabling/topologies/export", params={"format": "json"})
        assert export.status_code == 200, export.text
        assert name in [item["name"] for item in export.json()["items"]]
        assert export.headers["x-export-skipped"].isdigit()
    except BaseException as exc:
        failure = exc
        raise
    finally:
        await _delete_topologies_named(user_client, name, failure)


@pytest.mark.asyncio
async def test_device_import_item_that_is_not_an_object_is_a_rejected_row(admin_client):
    """Issue #1573 on inventory: a dry run, so nothing needs cleaning up."""
    resp = await admin_client.post(
        "/inventory/devices/import",
        params={"format": "json", "dry_run": "true"},
        files={"file": ("d.json", io.BytesIO(b'[1, null, {"name": 1}]'), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    assert [(r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        ("reject", "row is not an object"),
        ("reject", "row is not an object"),
        ("reject", "name: must be a string"),
    ]


@pytest.mark.asyncio
async def test_template_import_rows_past_a_column_bound_name_the_field(admin_client):
    """INV-BULK-28 and INV-COL-1 to INV-COL-3 through the gateway, on the stack's own
    Postgres: each row past a column's bound is rejected with the schema item naming
    the field, and the response carries no value of the row. A dry run, so nothing
    needs cleaning up."""
    tag = uuid.uuid4().hex[:8]
    value = f"int-bulk-value-{uuid.uuid4().hex}"
    sections = [
        {
            "name": "G",
            "fields": [{"key": "pw", "label": "pw", "type": "password", "default": value}],
        }
    ]
    inf_sections = [
        {
            "name": "G",
            "fields": [{"key": "n", "label": "n", "type": "number", "default": float("inf")}],
        }
    ]
    base = {"template_type": "port", "vendor": "V", "model": "M", "sections": sections}
    long_name = "L" * 256 + tag
    items = [
        {**base, "name": long_name, "description": value},
        {**base, "name": f"int-bulk-nul-{tag}", "description": f"{value}\u0000"},
        {**base, "name": f"int-bulk-poll-{tag}", "poll_interval_seconds": 2**31},
        {**base, "name": f"int-bulk-inf-{tag}", "sections": inf_sections, "description": value},
        {**base, "name": f"int-bulk-word-{tag}", "poll_interval_seconds": value},
        {**base, "name": f"int-bulk-good-{tag}"},
    ]
    resp = await admin_client.post(
        "/inventory/templates/import",
        params={"format": "json", "dry_run": "true"},
        files={"file": ("t.json", io.BytesIO(json.dumps(items).encode()), "application/json")},
    )
    assert resp.status_code == 200, resp.text
    assert [(r["identity"], r["action"], r["reason"]) for r in resp.json()["rows"]] == [
        (long_name, "reject", "name: String should have at most 255 characters"),
        (
            f"int-bulk-nul-{tag}",
            "reject",
            "description: Value holds a NUL character, which no database column takes",
        ),
        (
            f"int-bulk-poll-{tag}",
            "reject",
            "poll_interval_seconds: Input should be less than or equal to 2147483647",
        ),
        (
            f"int-bulk-inf-{tag}",
            "reject",
            "sections.0.fields.0.default: Value error,"
            " must not hold a number that is not finite (NaN or Infinity)",
        ),
        (f"int-bulk-word-{tag}", "reject", "poll_interval_seconds: must be a whole number"),
        (f"int-bulk-good-{tag}", "create", None),
    ]
    assert value not in resp.text
    assert "INSERT" not in resp.text
    assert "[parameters" not in resp.text


@pytest.mark.asyncio
async def test_topology_import_of_a_cr_only_csv_imports_for_a_non_admin(user_client):
    """Issue #1574: a CSV with classic Mac line endings (bare carriage returns)
    answered 500 through the gateway. Every line is now read as a row."""
    name = f"int-bulk-cr-{uuid.uuid4().hex[:8]}"
    body = f"topology_name,source_device,source_port,target_device,target_port,layer\r{name},,,,,\r"
    failure: BaseException | None = None
    try:
        resp = await user_client.post(
            "/cabling/topologies/import",
            params={"format": "csv"},
            files={"file": ("t.csv", io.BytesIO(body.encode()), "text/csv")},
        )
        assert resp.status_code == 200, resp.text
        assert [(r["action"], r["identity"]) for r in resp.json()["rows"]] == [("create", name)]
    except BaseException as exc:
        failure = exc
        raise
    finally:
        await _delete_topologies_named(user_client, name, failure)


# The upload bound through the gateway (issue #1417) ---------------------------------
#
# A file one byte over IMPORT_UPLOAD_BYTES (10 MiB) answers the 413 naming the bound on
# every import route, and a body streamed with no Content-Length past the route's whole
# limit (MAX_REQUEST_BODY_BYTES plus 10 MiB, whatever the stack sets) answers the same
# 413 naming that limit, so neither reaches the parse. Each is a dry run refused before
# any row, so nothing needs cleaning up.

_IMPORT_UPLOAD_BYTES = 10 * 1024 * 1024
_IMPORT_ROUTES = [
    ("admin", "/inventory/devices/import"),
    ("admin", "/inventory/templates/import"),
    ("user", "/cabling/topologies/import"),
]


def _body_too_large(resp: httpx.Response) -> str:
    """The message of the body limit's one 413 item."""
    assert resp.status_code == 413, resp.text[:300]
    [item] = resp.json()["detail"]
    assert item["type"] == "body_too_large"
    assert item["loc"] == ["body"]
    return item["msg"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("who", "path"), _IMPORT_ROUTES)
async def test_an_import_file_one_byte_over_the_bound_is_413(admin_client, user_client, who, path):
    client = admin_client if who == "admin" else user_client
    resp = await client.post(
        path,
        params={"format": "json", "dry_run": "true"},
        files={
            "file": ("f.json", io.BytesIO(b" " * (_IMPORT_UPLOAD_BYTES + 1)), "application/json")
        },
    )
    assert _body_too_large(resp) == f"Request body is larger than {_IMPORT_UPLOAD_BYTES} bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize(("who", "path"), _IMPORT_ROUTES)
async def test_an_import_body_streamed_past_the_route_limit_is_413(
    admin_client, user_client, who, path
):
    client = admin_client if who == "admin" else user_client
    request = httpx.Request(
        "POST",
        "http://placeholder/",
        files={"file": ("f.json", b" " * (_IMPORT_UPLOAD_BYTES * 2), "application/json")},
    )
    body = request.read()
    headers = {"content-type": request.headers["content-type"]}

    async def chunks():
        for start in range(0, len(body), 64 * 1024):
            yield body[start : start + 64 * 1024]

    resp = await client.post(
        path, params={"format": "json", "dry_run": "true"}, content=chunks(), headers=headers
    )
    message = _body_too_large(resp)
    limit = int(message.removeprefix("Request body is larger than ").removesuffix(" bytes"))
    assert _IMPORT_UPLOAD_BYTES < limit < 2 * _IMPORT_UPLOAD_BYTES


@pytest.mark.asyncio
async def test_a_rehearsal_says_what_the_two_imports_then_say(admin_client, mgmt_driver):
    """INV-BULK-32 through the gateway: one new template and three devices on it, one of
    them without the field the template requires. Nothing is stored by the rehearsal, and
    the two create-only imports then report the same rows. A second rehearsal, with the
    template stored now, refuses the devices for their template's own row."""
    tag = uuid.uuid4().hex[:8]
    template = f"int-rehearsal-{tag}"
    field = {"key": "ip", "label": "IP", "type": "string", "required": True}
    templates = [
        {
            "name": template,
            "driver_name": mgmt_driver["name"],
            "vendor": "Rehearsed",
            "model": "Rehearsed",
            "sections": [{"name": "General", "fields": [field]}],
        }
    ]
    devices = [
        {
            "name": f"{template}-{n}",
            "template_name": template,
            "topology_type": "PHYSICAL",
            "field_data": field_data,
        }
        for n, field_data in enumerate(({"ip": "192.0.2.1"}, {}, {"ip": "192.0.2.3"}))
    ]

    async def sent(path: str, content, **params) -> dict:
        files = {"file": ("f.json", json.dumps(content).encode(), "application/json")}
        resp = await admin_client.post(f"/inventory{path}", params=params, files=files)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def stored(resource: str) -> dict[str, str]:
        listing = await admin_client.get(f"/inventory/{resource}", params={"limit": 500})
        assert listing.status_code == 200, listing.text
        return {i["name"]: i["id"] for i in listing.json()["items"] if tag in i["name"]}

    document = {"templates": templates, "devices": devices}
    rehearsal = await sent("/import/rehearsal", document)
    assert await stored("templates") == await stored("devices") == {}
    assert [r["reason"] for r in rehearsal["templates"]["rows"]] == [None]
    assert [r["reason"] for r in rehearsal["devices"]["rows"]] == [
        None,
        "Required field missing: ip",
        None,
    ]
    try:
        for kind, rows in document.items():
            report = await sent(f"/{kind}/import", rows, format="json", create_only="true")
            assert {**report, "dry_run": True} == rehearsal[kind]
        again = await sent(
            "/import/rehearsal",
            {"templates": templates, "devices": [{**devices[0], "name": f"{template}-new"}]},
        )
        assert [part["rows"][0]["reason"] for part in (again["templates"], again["devices"])] == [
            f"Template with name '{template}' already exists",
            f"its template '{template}' was refused in the same file",
        ]
    finally:
        for device_id in (await stored("devices")).values():
            await delete_device_checked(admin_client, device_id)
        for template_id in (await stored("templates")).values():
            deleted = await admin_client.delete(f"/inventory/templates/{template_id}")
            assert deleted.status_code == 204, deleted.text
