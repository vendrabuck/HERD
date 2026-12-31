"""What a plan of devices is, piece by piece: the mask, the tool and the message the model
gets, the marks, the fingerprint, the two bodies, and the judgment of each row (ADR 0020,
issue #2592)."""

import ast
import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from app.services import device_plan as plans
from app.services import device_plan_bodies as bodies
from app.services import device_plan_results as results
from app.services.device_plan import DraftedDevice, KnownText, PlanRefused
from app.services.device_plan_results import RowOutcome, RowResult
from app.tasks import conversation_sweeper
from herd_common.upstream_body import UpstreamBodyUnusable

from tests._plan_world import SECTIONS, TEMPLATE_CREDENTIAL

FIELDS = plans.template_fields(SECTIONS)
APP = Path(__file__).resolve().parents[1] / "app"


# --- The mask -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "shown", "cut"),
    [
        ("leaf-01 10.0.0.1", "leaf-01 10.0.0.1", []),
        # An address after the credential on its line is lost with it.
        ("leaf-01 password X 10.0.0.1", "leaf-01 password [redacted]", [1]),
        ("leaf-01 10.0.0.1 password X", "leaf-01 10.0.0.1 password [redacted]", [1]),
        ("a\r\nsecret=Y\r\nb", "a\r\nsecret=[redacted]\nb", [2]),
        ("a\n\ntoken: Z\n", "a\n\ntoken: [redacted]\n", [3]),
        # The known gap: a password column of a table is not masked, and no line is named.
        ("name,password,ip\nleaf-01,X,10.0.0.1", "name,password,ip\nleaf-01,X,10.0.0.1", []),
        ("name\tpassword\tip\nleaf-01\tX\t10.0.0.1", None, [1]),
    ],
)
def test_the_mask_cuts_from_a_credential_to_the_end_of_its_line(text, shown, cut):
    masked, lines = plans.masked_text(text)
    assert lines == cut
    if shown is not None:
        assert masked == shown


# --- What the model is given ----------------------------------------------------------


def test_the_model_never_hears_of_a_password_field_or_of_a_default():
    tool = plans.build_draft_tool(FIELDS)
    message = plans.user_message("Leaf Switch", FIELDS, "leaf-01")
    row = tool.input_schema["properties"]["devices"]["items"]["properties"]
    assert row["values"]["properties"] == {
        "ip": {"type": "string"},
        "port": {"type": "number"},
        "role": {"type": "string", "enum": ["leaf", "spine"]},
    }
    assert row["values"]["additionalProperties"] is False
    described = json.loads(message.split("=== TEMPLATE FIELDS ===\n")[1].split("\n\n")[0])
    assert [field["key"] for field in described] == ["ip", "port", "role"]
    assert [field["filled_by_template"] for field in described] == [False, True, False]
    everything = json.dumps(tool.input_schema) + message + plans.DEVICE_DRAFT_SYSTEM_PROMPT
    assert TEMPLATE_CREDENTIAL not in everything and "Enable Password" not in everything
    assert "22" not in message


@pytest.mark.parametrize("kind", ["password", "secret", None, 7])
def test_a_field_of_no_known_type_counts_as_a_password(kind):
    sections = [{"name": "s", "fields": [{"key": "a", "label": "A", "type": kind, "default": "d"}]}]
    [field] = plans.template_fields(sections)
    assert (field.type, field.default, field.has_default) == ("password", None, True)


def test_a_field_of_two_sections_is_one_field_and_a_password_if_either_is():
    def section(**field):
        return {"name": "s", "fields": [{"key": "a", "label": "", "type": "string", **field}]}

    [field] = plans.template_fields([section(type="password"), section(required=1, default="d")])
    assert dataclasses.asdict(field) == {
        "key": "a",
        "label": "a",
        "type": "password",
        "required": True,
        "options": None,
        "default": None,
        "has_default": True,
    }


@pytest.mark.parametrize(("default", "has"), [(None, False), ("", False), (0, True), (False, True)])
def test_a_default_counts_as_inventory_counts_it(default, has):
    sections = [{"name": "s", "fields": [{"key": "a", "type": "number", "default": default}]}]
    assert plans.template_fields(sections)[0].has_default is has


# --- The answer -------------------------------------------------------------------------


def test_null_and_empty_values_are_no_values():
    answer = {
        "devices": [{"name": "a1", "values": {"ip": None, "role": "", "port": 0}}],
        "explanation": 5,
    }
    assert plans.read_answer(answer, FIELDS) == ([DraftedDevice("a1", {"port": 0})], "")


def test_a_long_explanation_is_cut_and_a_value_of_the_wrong_kind_is_kept():
    answer = {
        "devices": [{"name": "a1", "values": {"port": "many", "role": "core"}}],
        "explanation": "x" * 5000,
    }
    [drafted], explanation = plans.read_answer(answer, FIELDS)
    assert drafted.values == {"port": "many", "role": "core"}
    assert len(explanation) == plans.EXPLANATION_MAX_LENGTH and explanation.endswith("...")


# --- The marks -------------------------------------------------------------------------


HELD = [
    # White space, signs, brackets, and quotation marks end a word.
    *((text, 22) for text in ("22", "a 22 b", "a\t22\tb", "a\r\n22\r\nb", "a\u00a022", "a,22,b")),
    *((text, 22) for text in ("a;22;b", "a|22|b", "port=22", "port:22", "port: 22", "<22>")),
    *((text, 22) for text in ("(22)", "[22]", "{22}", "'22'", '"22"', "`22`", "\u201c22\u201d")),
    # So does the end of a sentence.
    *((text, 22) for text in ("x 22.", "is it 22?", "22!", "22...", "22, 23", "22: ssh")),
    ("port 22", 22.0),
    ("port 22.5", 22.5),
    ("offset -1", -1),
    ("say true", True),
    # A value may hold any of them itself.
    ("cfg /etc/herd/x.conf", "/etc/herd/x.conf"),
    ("name leaf_01.lab-2", "leaf_01.lab-2"),
    ("rack A 12 here", "rack A 12"),
    ("Ethernet1/1", "Ethernet1/1"),
    ("a (b) c", "(b)"),
    ("leaf(1", "leaf(1"),
    ("a(1)b", "(1)"),
    ("O'Brien", "O'Brien"),
    ("caf\u00e9 x", "caf\u00e9"),
    ("at 10.0.0.1:22", "10.0.0.1:22"),
    ("00:11:22:33:44:55", "00:11:22:33:44:55"),
    ("leaf-01,10.0.0.1,22,admin", "leaf-01"),
    ("leaf-01,10.0.0.1,22,admin", 22),
    ("- leaf-01 - 10.0.0.1 -", "leaf-01"),
    ("leaf-01(10.0.0.1)", "10.0.0.1"),
    ("leaf-01:10.0.0.1", "leaf-01"),
    # An address stands before a port, and before the length of its prefix.
    ("leaf-01: 10.0.0.1:22", "10.0.0.1"),
    ("leaf-01: 10.0.0.1:22", 22),
    ("[fe80::1]:22", "fe80::1"),
    ("[fe80::1]:22", 22),
    ("leaf-01 10.0.0.1/24.", "10.0.0.1"),
    ("leaf-01 fe80::1/64, up", "fe80::1"),
    # A list of cells, though digits stand on both sides of a comma or a colon.
    ("10,200,leaf-01", 200),
    ("1,192.168.0.1", "192.168.0.1"),
    ("1,00:11:22:33:44:55", "00:11:22:33:44:55"),
    ("1,0a:11:22:33:44:55", "0a:11:22:33:44:55"),
    ("22,1/1", 22),
    ("10.100.200.100,22", 22),
    ("vlans 5,10,15-20", 10),
    ("22:10.0.0.1", "10.0.0.1"),
    ("eth1/1:leaf-02", "leaf-02"),
    ("vlan:22,port:23", 22),
    # A number, a time, and a quoted word as a whole.
    ("mtu 1,500, vlan 20", "1,500"),
    ("at 10:22, then", "10:22"),
    ("'10:22'", "10:22"),
    ("leaf[22]", 22),
    # The first place is a part of a word and a later one is not.
    ("leaf-22 port 22", 22),
]
NOT_HELD = [
    # A part of a longer word, number, or range.
    *((text, 22) for text in ("leaf-22", "sw_22", "leaf.22", "22-leaf", "eth1/22", "tcp/22")),
    *((text, 22) for text in ("22/tcp", "122", "221", "022", "22.0", "0.22", "-22", "+22", "22%")),
    *((text, 22) for text in ("22ms", "#22", "*22*", "22-24", "22..24", "22,000", "22\u0662")),
    *((text, "leaf-01") for text in ("leaf-01-old", "old-leaf-01", "leaf-01x", "leaf-01.lab")),
    *((text, "leaf") for text in ("leaf_01", "\u00e9leaf", "leaf\u00e9", "\u4e2dleaf", "leaf@lab")),
    ("vlan-10", 10),
    ("1,000 of them", 1),
    # A part of a number with a sign, a unit, or a mark beside it.
    *((text, 1) for text in ("mtu 1,500, vlan 20", "1,500: mtu", "1,500.50", "1,500MB", "1,500%")),
    *(
        (text, 1)
        for text in ("1,500-byte", "1,500-9,000", "1,500/9,000", "1,500\u2019s", "'1,500'")
    ),
    *((text, 1) for text in ("1\u00a0500", "1\u202f500")),
    *((text, 500) for text in ("$1,500", "-1,500", "~1,500", "mtu:1,500", "(1,500)", "1,500*")),
    *((text, "000") for text in ("1,500-9,000", "1,500/9,000", "1,500\u20139,000")),
    ("0,5mm", 0),
    ("1.500,50", 50),
    ("rack 4,000, row 2", "rack 4"),
    ("/etc/herd/conf", "herd"),
    ("O'Brien", "Brien"),
    ("O`Brien", "Brien"),
    ("leaf[01-40]", "leaf"),
    ("leaf[01:40]", "leaf"),
    ("spine{1..4}", "spine"),
    ("spine-[1,2]", "spine-"),
    ("cafe\u0301", "cafe"),
    ("leaf\u200b-01", "leaf"),
    # A part of an address, a hardware address, or a time.
    *((text, 22) for text in ("10.0.22.1", "00:11:22:33:44:55", "mac:00:11:22:33:44:55")),
    *((text, 22) for text in ("a,00:11:22:33:44:55,b", "fe80::22", "fe80::22,up", "at 10:22")),
    *((text, 10) for text in ("10:22pm", "'10:22'", "10:22/tcp", "10:22-11:30", "1:10.5")),
    ("10:22-11:30", 30),
    ("2026-12-31T10:22", 22),
    ("2026-12-31T10:22Z", "2026-12-31T10"),
    ("Ethernet1/1:3", 3),
    ("Ethernet1/1:3", "Ethernet1/1"),
    ("10.0.0.1/24:22", "10.0.0.1"),
    *((text, "10.0.0.1") for text in ("10.0.0.12", "110.0.0.1", "10.0.0.1.5", "::ffff:10.0.0.1")),
    ("10.0.0.1-10.0.0.9", "10.0.0.1"),
    ("10.0.0.1-10.0.0.9", "10.0.0.9"),
    ("10.0.0.1", "10.0.0"),
    ("10.0.0.1/24", 24),
    ("22/24", 22),
    ("fe80::1:5", "fe80::1"),
    ("fe80::1", "::1"),
    ("fe80:: x", "fe80"),
    # Another case, another form, another spacing, and nothing.
    ("Leaf-01", "leaf-01"),
    ("cafe\u0301", "caf\u00e9"),
    ("10-0-0-1", "10.0.0.1"),
    ("a.b", "a+b"),
    ("leaf-\n01", "leaf-01"),
    ("rack  A", "rack A"),
    ("leaf-01", "-01"),
    ("say 1", True),
    ("untrue", True),
    ("", "leaf-01"),
    ("leaf-01", ""),
]


@pytest.mark.parametrize(
    ("text", "value", "held"),
    [(*pair, True) for pair in HELD] + [(*pair, False) for pair in NOT_HELD],
)
def test_a_value_is_in_the_text_only_as_it_is_written(text, value, held):
    assert KnownText(text).holds(value) is held


def test_a_refinement_knows_what_either_text_held():
    drafted = [DraftedDevice("leaf-01", {"ip": "10.0.0.1", "port": 830})]
    earlier = plans.plan_rows(drafted, FIELDS, KnownText("leaf-01 10.0.0.1"))
    assert earlier[0]["marks"]["values"] == {"port": ["not_in_text"]}
    # Known from the first text, though the remark does not say them.
    unsaid = KnownText("10.0.0.9", earlier)
    assert [unsaid.holds(value) for value in ("leaf-01", "10.0.0.1", "10.0.0.9")] == [True] * 3
    # In neither, until the remark writes it.
    assert not unsaid.holds("10.0.0.8") and not unsaid.holds(830)
    assert KnownText("yes, 830", earlier).holds(830)


def test_a_value_the_text_held_anywhere_stays_known():
    rows = [
        {"name": "a", "values": {"x": "v"}, "marks": {"name": [], "values": {}}},
        {
            "name": "b",
            "values": {"x": "v"},
            "marks": {"name": [], "values": {"x": ["not_in_text"]}},
        },
    ]
    assert KnownText("", rows).holds("v") and KnownText("", rows[::-1]).holds("v")


@pytest.mark.parametrize(
    ("value", "marks"),
    [
        ("leaf 01", []),
        (" leaf", ["outer_space"]),
        ("leaf\t", ["outer_space", "hidden_characters"]),
        ("le\u200baf", ["hidden_characters"]),
        ("le\u00a0af", ["hidden_characters"]),
        ("le\u202eaf", ["hidden_characters"]),
        ("le\naf", ["hidden_characters"]),
        ("caf\u00e9", []),
        (22, []),
    ],
)
def test_spaces_at_the_ends_and_characters_that_do_not_show_are_marked(value, marks):
    assert plans.value_marks(value, KnownText(str(value))) == marks


def test_a_row_names_what_the_template_fills_what_is_missing_and_what_waits():
    [row] = plans.plan_rows([DraftedDevice("a1", {"port": 1})], FIELDS, KnownText("a1 1"))
    assert row["waits_for"] == ["password"]
    assert row["marks"]["from_template"] == ["enable"]
    assert row["marks"]["missing"] == ["ip"]
    optional = [dataclasses.replace(field, required=False) for field in FIELDS]
    [row] = plans.plan_rows([DraftedDevice("a1", {})], optional, KnownText("a1"))
    assert (row["waits_for"], row["marks"]["missing"]) == ([], [])


# --- The fingerprint ---------------------------------------------------------------------

CONTENT = plans.PlanContent(
    template_id="t",
    template_name="n",
    template_updated_at="u",
    topology_type="PHYSICAL",
    fields=[dataclasses.asdict(field) for field in FIELDS],
    rows=plans.plan_rows([DraftedDevice("a1", {"ip": "i"})], FIELDS, KnownText("a1")),
    masked_lines=[1],
    from_plan_id=None,
)


def test_the_fingerprint_changes_with_every_part_of_the_content_and_every_part_of_a_row():
    changed = [
        dataclasses.replace(CONTENT, **{field.name: ["other"]})
        for field in dataclasses.fields(CONTENT)
    ]
    [row] = CONTENT.rows
    changed += [dataclasses.replace(CONTENT, rows=[{**row, key: "other"}]) for key in row]
    prints = {plans.fingerprint(content) for content in (CONTENT, *changed)}
    assert len(prints) == len(changed) + 1
    assert plans.fingerprint(dataclasses.replace(CONTENT)) == plans.fingerprint(CONTENT)


# --- The two bodies ----------------------------------------------------------------------


def _rows(*names, refused=()):
    drafted = [DraftedDevice(name, {"ip": "i"}) for name in names]
    rows = plans.plan_rows(drafted, FIELDS, KnownText(""))
    return plans.with_refusals(rows, dict.fromkeys(refused, "no"))


def test_the_stand_in_is_put_into_a_copy_for_the_rehearsal_only():
    rows = _rows("a1", "a2")
    before = json.dumps(rows)
    sent = bodies.rehearsal_items(rows, "T", "CLOUD")
    assert [item["field_data"] for item in sent] == [{"ip": "i", "password": bodies._STAND_IN}] * 2
    assert json.dumps(rows) == before and bodies._STAND_IN not in before
    source = ast.parse((APP / "services/device_plan_bodies.py").read_text())
    users = {
        function.name
        for function in ast.walk(source)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and node.id == "_STAND_IN"
    }
    assert users == {"rehearsal_items"}
    others = [
        path.name
        for path in APP.rglob("*.py")
        if path.name != "device_plan_bodies.py"
        and ("_STAND_IN" in path.read_text() or bodies._STAND_IN in path.read_text())
    ]
    assert others == []


def test_no_write_is_built_while_a_password_is_missing():
    rows = _rows("a1", "a2", "a3", refused=[2])
    sent = bodies.confirmed_items(
        rows, "T", "CLOUD", {}, {"1": {"password": "x"}, "3": {"password": "y"}}
    )
    assert [(item["name"], item["field_data"]["password"]) for item in sent] == [
        ("a1", "x"),
        ("a3", "y"),
    ]
    with pytest.raises(PlanRefused) as refused:
        bodies.confirmed_items(rows, "T", "CLOUD", {}, {"1": {"password": "x"}})
    assert refused.value.message == (
        "Type the missing passwords first: password (row 3). Nothing was created."
    )
    with pytest.raises(PlanRefused) as refused:
        bodies.confirmed_items(_rows(*"abcde"), "T", "CLOUD", {"password": ""}, {})
    assert "password (row 3) and 2 more. Nothing" in refused.value.message


# --- The judgment of the rows ----------------------------------------------------------


def test_what_is_known_is_never_replaced_and_a_reason_is_never_lost():
    created, refused = RowResult(RowOutcome.CREATED), RowResult(RowOutcome.REFUSED, "r")
    lost = RowResult(RowOutcome.NOT_KNOWN, "lost")
    rejected = RowResult(RowOutcome.NOT_KNOWN, "looked", rejected_with="db")
    table = [
        (created, lost, created),
        (lost, created, created),
        (refused, created, refused),
        (lost, rejected, rejected),
        (rejected, lost, rejected),
        (rejected, refused, refused),
        (rejected, created, created),
    ]
    for stored, new, kept in table:
        assert results.merged({1: stored}, {1: new}) == {1: kept}
    assert results.merged({1: created}, {2: lost}) == {1: created, 2: lost}


def test_a_device_counts_as_created_only_for_the_person_and_from_the_confirm_on():
    person, at = uuid.uuid4(), datetime(2026, 12, 30, tzinfo=UTC)
    lost = RowResult(RowOutcome.NOT_KNOWN, "lost")

    def outcome(by, when):
        found = results.FoundDevice(by, when)
        return results.settled("a1", lost, found, person, at).outcome

    second = timedelta(seconds=1)
    assert outcome(person, at + second) is outcome(person, at) is RowOutcome.CREATED
    assert outcome(person, at - second) is RowOutcome.REFUSED
    assert outcome(uuid.uuid4(), at + second) is outcome(None, at + second) is RowOutcome.REFUSED


@pytest.mark.parametrize(
    ("reason", "failure"),
    [
        (results.DATABASE_REFUSED_REASON, True),
        (f"{results.DATABASE_REFUSED_REASON}: a required value is missing", True),
        (f"{results.DATABASE_REFUSED_REASON} politely", False),
        (results.DATABASE_UNAVAILABLE_REASON, True),
        (results.ROW_UNEXPECTED_REASON, True),
        ("Device with name 'a' already exists", False),
    ],
)
def test_only_inventorys_own_words_mean_a_failure_of_its_database(reason, failure):
    assert results.is_database_failure(reason) is failure


@pytest.mark.parametrize(
    ("created_by", "created_at"),
    [
        (None, "2026-12-30T10:00:00"),
        (None, "yesterday"),
        (None, 7),
        (7, "2026-12-30T10:00:00Z"),
        ("ada", "2026-12-30T10:00:00Z"),
    ],
)
def test_a_device_whose_maker_or_time_cannot_be_read_settles_nothing(created_by, created_at):
    with pytest.raises(UpstreamBodyUnusable):
        results.found_device({"created_by": created_by, "created_at": created_at})


def test_a_reason_is_never_longer_than_its_limit():
    [row] = _rows("a1")
    report = {
        "dry_run": False,
        "rows": [{"row": 0, "identity": "a1", "action": "reject", "reason": "x" * 5000}],
    }
    judged = results.results_of_import([row], httpx.Response(200, json=report))
    assert len(judged[1].reason) == 1000


# --- The modules ----------------------------------------------------------------------------


def test_no_module_of_the_plans_reads_the_internal_token_or_names_its_header():
    """ADM-1, by the source. The scan sees the names of `app/**/device_plan*.py`: a name, an
    attribute, an import, and a text. It does not see one built at run time; the functional
    test of the sent headers covers what is really sent."""
    modules = sorted(APP.rglob("device_plan*.py"))
    assert {path.name for path in modules} >= {
        "device_plans.py",
        "device_plan_flow.py",
        "device_plan_inventory.py",
    }
    found = []
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text())):
            words = [
                getattr(node, "id", None),
                getattr(node, "attr", None),
                getattr(node, "module", None),
                getattr(node, "name", None),
                getattr(node, "value", None),
            ]
            found += [
                (path.name, word)
                for word in words
                if isinstance(word, str)
                and any(
                    part in word.lower().replace("-", "_")
                    for part in ("internal_api_token", "x_internal_token", "internal_auth")
                )
            ]
    assert found == []


async def test_a_failed_sweep_of_plans_is_logged_by_its_class_and_ends_quietly(monkeypatch, caplog):
    async def broken(_db):
        raise RuntimeError("at postgres://host")

    monkeypatch.setattr(conversation_sweeper.device_plan_store, "delete_expired", broken)
    await conversation_sweeper._sweep_plans()
    assert [(r.message, r.error_class) for r in caplog.records] == [
        ("device_plan_sweeper_failed", "RuntimeError")
    ]
    assert "postgres" not in caplog.text
