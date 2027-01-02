"""Devices from a table, through the gateway, with the real inventory (ADR 0020, issue
#2608): the model maps the columns, HERD copies the cells, and what inventory stores after
the confirm is compared with the table cell by cell.

On the AI mock stack (docker-compose.ai-mock.yml) the mapping comes from the scripted
`map_columns` answer, which reads the headers. A real model's mapping is judged by no test
here. The refusal while the setting is off is in test_admin_assistant_devices.py.
"""

import asyncio
import json
import uuid

import pytest

from ._ai_helpers import AI_MOCK_REQUIRED_REASON, ai_mock_active
from ._device_teardown import delete_device_checked

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not ai_mock_active(), reason=AI_MOCK_REQUIRED_REASON),
]

TABLES = "/ai/admin/plans/table"
TYPED = f"typed-{uuid.uuid4().hex}"
IN_THE_TABLE = f"cell-{uuid.uuid4().hex}"


@pytest.fixture
async def template(admin_client, mgmt_driver):
    """A device template with one field of each kind a cell is read for."""

    def field(key, label, kind, **more):
        return {"key": key, "label": label, "type": kind, **more}

    payload = {
        "name": f"int-table-template-{uuid.uuid4().hex[:8]}",
        "template_type": "device",
        "driver_id": mgmt_driver["id"],
        "vendor": "IntegrationVendor",
        "model": "IntegrationModel",
        "sections": [
            {
                "name": "Login",
                "fields": [
                    field("ip", "IP Address", "string", required=True),
                    field("port", "Port", "number", default=22),
                    field("managed", "Managed", "boolean"),
                    field("note", "Note", "string"),
                    field("password", "Password", "password", required=True),
                ],
            }
        ],
    }
    resp = await admin_client.post("/inventory/templates", json=payload)
    assert resp.status_code == 201, resp.text
    made = resp.json()
    try:
        yield made
    finally:
        for device in await _devices(admin_client, made):
            await delete_device_checked(admin_client, device["id"])
        gone = await admin_client.delete(f"/inventory/templates/{made['id']}")
        assert gone.status_code in (200, 204), gone.text


async def _devices(admin_client, template) -> list[dict]:
    resp = await admin_client.get(
        "/inventory/devices", params={"template_id": template["id"], "limit": 500}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def _sent(template, table: str | bytes, **parts) -> dict:
    raw = table.encode() if isinstance(table, str) else table
    data = {"template_id": template["id"], "topology_type": "PHYSICAL", **parts}
    return {"files": {"file": ("devices.csv", raw, "text/csv")}, "data": data, "timeout": 120}


async def _columns(client, template, table, **parts):
    """The first route, which takes no topology type."""
    sent = _sent(template, table, **parts)
    del sent["data"]["topology_type"]
    return await client.post(f"{TABLES}/columns", **sent)


async def _drafted(client, template, table, **parts):
    return await client.post(TABLES, **_sent(template, table, **parts))


async def _planned(admin_client, template, table, **parts) -> dict:
    resp = await _drafted(admin_client, template, table, **parts)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _confirm(admin_client, plan) -> dict:
    body = {"fingerprint": plan["fingerprint"], "passwords": {"password": TYPED}}
    resp = await admin_client.post(f"/ai/admin/plans/{plan['id']}/confirm", json=body, timeout=120)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_a_user_reads_no_table(user_client, template):
    table = "name,ip\nx,1\n"
    drafted = await user_client.post(TABLES, **_sent(template, table, header_line="1"))
    for resp in (drafted, await _columns(user_client, template, table)):
        assert resp.status_code == 403, resp.text


@pytest.mark.timeout(240)
async def test_five_hundred_rows_are_stored_as_the_table_wrote_them(admin_client, template):
    mark = uuid.uuid4().hex[:8]
    rows = [
        (
            f"int-table-{mark}-{n:03}",
            f"192.0.{n // 250}.{n % 250}",
            str(1000 + n) if n % 3 else "",
            ("yes", "No", "TRUE")[n % 3],
            f'rack "{n}", row {n % 7}' if n % 5 else "",
        )
        for n in range(500)
    ]
    quoted = [
        ",".join(
            [
                *row[:4],
                '"{}"'.format(row[4].replace('"', '""')),
                IN_THE_TABLE,
            ]
        )
        for row in rows
    ]
    table = "Name,IP Address,Port,Managed,Note,Login PW\r\n" + "\r\n".join(quoted) + "\r\n"

    shown = await _columns(admin_client, template, table)
    assert shown.status_code == 200, shown.text
    assert (shown.json()["rows"], mark in shown.text) == (500, False)
    assert IN_THE_TABLE not in shown.text
    assert [c["held_back"] for c in shown.json()["columns"]] == [None] * 5 + ["credential_name"]
    assert [c["shapes"] for c in shown.json()["columns"]] == [
        {"one word": 5},
        {"IPv4 address": 5},
        {"empty": 2, "whole number": 3},
        {"yes or no": 5},
        {"empty": 1, "several words": 4},
        {},
    ]

    plan = await _planned(admin_client, template, table, header_line="1")
    assert (plan["devices"], plan["refused"]) == (500, 0), plan["rows"][0]["refused"]
    assert plan["source_table"]["mapped_by"] == "assistant"
    assert IN_THE_TABLE not in json.dumps(plan)
    assert await _devices(admin_client, template) == []

    done = await _confirm(admin_client, plan)
    assert done["outcomes"] == {"created": 500}
    assert TYPED not in json.dumps(done)
    stored = {d["name"]: d["field_data"] for d in await _devices(admin_client, template)}
    assert len(stored) == 500
    for name, ip, port, managed, note in rows:
        expected = {
            "ip": ip,
            "port": int(port) if port else 22,
            "managed": managed != "No",
            "password": TYPED,
        } | ({"note": note} if note else {})
        assert stored[name] == expected, name
    read = await admin_client.get(f"/ai/admin/plans/{plan['id']}")
    assert read.json() == done


@pytest.mark.timeout(240)
async def test_a_template_changed_while_its_devices_are_written_gets_no_more_of_them(
    admin_client, template
):
    """INV-BULK-34 through both services: the change is sent once the first device is stored,
    some seconds before the last would be. Every row up to it is on the template, every row
    after it is refused with the reason, and what is left is planned again on the template as
    it is then."""
    mark = uuid.uuid4().hex[:8]
    rows = [f"int-table-{mark}-{n:03},192.0.2.{n % 250}" for n in range(500)]
    table = "\n".join(["Name,IP Address", *rows]) + "\n"
    plan = await _planned(admin_client, template, table, header_line="1")
    confirming = asyncio.create_task(_confirm(admin_client, plan))
    while not await _devices(admin_client, template):
        assert not confirming.done(), confirming.result()
        await asyncio.sleep(0.02)
    path = f"/inventory/templates/{template['id']}"
    changed = await admin_client.put(path, json={"description": "changed"})
    assert changed.status_code == 200, changed.text
    done = await confirming
    created = done["outcomes"]["created"]
    assert done["outcomes"] == {"created": created, "refused": 500 - created}
    assert 0 < created < 500
    refused = (
        "refused",
        f"the row names template '{template['name']}', and the template that was read for it was "
        "changed since; plan the row again on the template as it is now",
    )
    ends = [(row["result"], row["reason"]) for row in done["rows"]]
    assert ends == [("created", None)] * created + [refused] * (500 - created)
    stored = {device["name"] for device in await _devices(admin_client, template)}
    assert stored == {row["name"] for row in done["rows"][:created]}

    again = await admin_client.post(f"/ai/admin/plans/{plan['id']}/again", timeout=120)
    assert again.status_code == 201, again.text
    rest = await _confirm(admin_client, again.json())
    assert rest["outcomes"] == {"created": 500 - created}


async def test_a_semicolon_file_with_a_mark_at_its_start_and_an_odd_row(admin_client, template):
    mark = uuid.uuid4().hex[:8]
    first, long, short = (f"int-table-{mark}-{n}" for n in range(3))
    table = (
        f"\ufeffhostname; ip address;port;note\n{first};192.0.2.1;0022; r1 \n"
        f"{long};192.0.2.2;22;a;b\n\n{short};192.0.2.3\n"
    )
    asked = await admin_client.post(TABLES, **_sent(template, table, header_line="1"))
    assert asked.json()["detail"]["code"] == "separator_unclear"
    parts = {"separator": "semicolon", "header_line": "1"}
    plan = await _planned(admin_client, template, table, **parts)
    values = [row["values"] for row in plan["rows"]]
    assert values == [{"ip": "192.0.2.1", "port": 22, "note": "r1"}, {}, {"ip": "192.0.2.3"}]
    assert plan["rows"][0]["source"]["written"] == {"port": "0022"}
    assert plan["rows"][1]["refused"].startswith("Line 3 ")
    assert (plan["source_table"]["empty_lines"], plan["refused"]) == (1, 1)
    assert (await _confirm(admin_client, plan))["outcomes"] == {"created": 2, "not_tried": 1}
    assert {d["name"] for d in await _devices(admin_client, template)} == {first, short}


async def test_a_name_taken_between_the_review_and_the_confirm_keeps_its_device(
    admin_client, template
):
    mark = uuid.uuid4().hex[:8]
    taken, free = f"int-table-{mark}-1", f"int-table-{mark}-2"
    mapping = {"name_column": 1, "fields": [{"column": 2, "field": "ip"}]}
    plan = await _planned(
        admin_client,
        template,
        f"n\ti\n{taken}\t192.0.2.1\n{free}\t192.0.2.2\n",
        header_line="1",
        mapping=json.dumps(mapping),
        fill=json.dumps({"note": "new"}),
    )
    assert plan["source_table"]["mapped_by"] == "person"
    own = {
        "name": taken,
        "template_id": template["id"],
        "topology_type": "PHYSICAL",
        "field_data": {"ip": "198.51.100.7", "password": "by-hand"},
    }
    made = await admin_client.post("/inventory/devices", json=own)
    assert made.status_code == 201, made.text
    done = await _confirm(admin_client, plan)
    assert [row["result"] for row in done["rows"]] == ["refused", "created"]
    stored = {d["name"]: d["field_data"] for d in await _devices(admin_client, template)}
    assert stored[taken]["ip"] == "198.51.100.7"
    assert (stored[free]["ip"], stored[free]["note"]) == ("192.0.2.2", "new")
    # A plan from a table is not refined, and the rest of it is planned again as it was read.
    refined = await admin_client.post(
        f"/ai/admin/plans/{plan['id']}/refine", json={"remark": "x"}, timeout=120
    )
    assert refined.json()["detail"]["code"] == "made_from_a_table"
    again = await admin_client.post(f"/ai/admin/plans/{plan['id']}/again", timeout=120)
    assert again.status_code == 201, again.text
    assert [row["name"] for row in again.json()["rows"]] == [taken]


@pytest.mark.parametrize(
    ("directive", "code"),
    [
        ("map-twice", "mapping_unreadable"),
        ("map-unknown", "mapping_unreadable"),
        ("map-forbidden", "mapping_unreadable"),
        ("add-values", "mapping_unreadable"),
        ("no-name", "no_name_column"),
    ],
)
async def test_an_answer_outside_the_rules_makes_no_plan(admin_client, template, directive, code):
    table = f"name,ip,herd-ai-mock:{directive}\nint-table-x,192.0.2.1,x\n"
    resp = await admin_client.post(TABLES, **_sent(template, table, header_line="1"))
    assert resp.json()["detail"]["code"] == code, resp.text
    assert await _devices(admin_client, template) == []


async def test_no_plan_is_made_until_the_person_names_the_line_of_the_headers(
    admin_client, template
):
    name = f"int-table-{uuid.uuid4().hex[:8]}"
    table = f"Inventory export,,,\nname,ip,password,note\n{name},192.0.2.1,{IN_THE_TABLE},x\n"
    shown = await _columns(admin_client, template, table)
    assert (shown.json()["header_line"], shown.json()["lines_like_headers"]) == (1, [2])
    assert IN_THE_TABLE not in shown.text
    # Neither of this table nor of one whose first line does hold the headers, whoever maps it.
    by_hand = {"mapping": json.dumps({"name_column": 1, "fields": []})}
    for open_line in (table, table.split("\n", 1)[1]):
        for parts in ({}, by_hand):
            asked = await admin_client.post(TABLES, **_sent(template, open_line, **parts))
            assert asked.status_code == 422, asked.text
            assert asked.json()["detail"]["code"] == "header_line_needed"
    opened = await _columns(admin_client, template, table, header_line="2")
    assert name not in opened.text
    assert [(c["header"], c["held_back"], c["shapes"]) for c in opened.json()["columns"]] == [
        ("name", None, {"one word": 1}),
        ("ip", None, {"IPv4 address": 1}),
        ("password", "password_field", {}),
        ("note", None, {"one word": 1}),
    ]
    plan = await _planned(admin_client, template, table, header_line="2")
    assert [(row["name"], row["values"]) for row in plan["rows"]] == [
        (name, {"ip": "192.0.2.1", "note": "x"})
    ]
    assert plan["source_table"]["columns"][2] == {
        **{"number": 3, "use": "held_back", "header": None},
        **{"is_name": False, "fields": [], "trimmed": 0},
    }


async def test_a_row_over_two_lines_is_no_header_and_is_marked_as_a_device(admin_client, template):
    first, last = (f"int-table-{uuid.uuid4().hex[:8]}" for _ in range(2))
    devices = f'{first},192.0.2.1,"upper\r\nhalf"\r\n{last},192.0.2.2,x\r\n'
    # The inch mark of the first device closes a mark left open among the headers.
    open_mark = f'name,ip,"note\r\n{first},192.0.2.1,19"\r\n{last},192.0.2.2,x\r\n'
    for ask in (_columns, _drafted):
        resp = await ask(admin_client, template, open_mark, header_line="1", separator="comma")
        assert (resp.status_code, resp.json()["detail"]["code"]) == (422, "header_over_lines")
        assert "192.0.2.1" not in resp.text and first not in resp.text
    table = f"name,ip,note\r\n{devices}"
    shown = await _columns(admin_client, template, table, header_line="1")
    assert (shown.json()["rows_over_lines"], shown.json()["rows"]) == ([2], 2)
    plan = await _planned(admin_client, template, table, header_line="1")
    assert [(row["source"]["line"], row["source"]["last_line"]) for row in plan["rows"]] == [
        *((2, 3), (4, 4)),
    ]
    assert (await _confirm(admin_client, plan))["outcomes"] == {"created": 2}
    stored = {d["name"]: d["field_data"]["note"] for d in await _devices(admin_client, template)}
    assert stored == {first: "upper\r\nhalf", last: "x"}


async def test_two_files_in_one_request_are_refused(admin_client, template):
    sent = _sent(template, "name,ip\nint-table-x,192.0.2.1\n", header_line="1")
    sent["files"] = [("file", sent["files"]["file"])] * 2
    drafted = await admin_client.post(TABLES, **sent)
    del sent["data"]["topology_type"]
    for resp in (drafted, await admin_client.post(f"{TABLES}/columns", **sent)):
        assert (resp.status_code, resp.json()["detail"]["code"]) == (422, "part_repeated")


async def test_a_misspelt_part_is_refused_and_no_column_is_left_open(admin_client, template):
    table = "name,ip,zone\nint-table-x,192.0.2.1,x\n"
    parts = {"held-back": "3", "header_line": "1"}
    resp = await admin_client.post(TABLES, **_sent(template, table, **parts))
    assert (resp.status_code, resp.json()["detail"]["code"]) == (422, "part_unknown")
    assert "'held-back'" in resp.json()["detail"]["message"]
