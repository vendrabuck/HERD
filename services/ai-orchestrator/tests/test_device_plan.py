"""What a plan of devices is, piece by piece: the mask, the tool and the message the model
gets, the marks, the fingerprint, the two bodies, and the judgment of each row (ADR 0020,
issue #2592)."""

import ast
import dataclasses
import json
import random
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

from tests._plan_world import (
    FROM_A_TEXT,
    FROM_A_TEXT_FINGERPRINT,
    SECTIONS,
    TEMPLATE_CREDENTIAL,
)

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


# Each pair is a value, a text, one of the kinds below, and why.
PAIRS = json.loads((Path(__file__).parent / "data" / "values_in_a_text.json").read_text())
# The person wrote the value; they did, and a mark asks them to look all the same; they did
# not; they did not, and the rule cannot tell (AI-PLAN-7 names these limits).
MARKED = {"own": False, "look": True, "not_own": True, "limit": False}


def test_a_value_is_in_the_text_only_as_it_is_written():
    """Every pair of the data file. A `not_own` pair with no mark shows an invented value as
    the person's: the rule is wrong, not the pair."""
    wrong = [
        (kind, value, text, why)
        for value, text, kind, why in PAIRS
        if KnownText(text).holds(value) is MARKED[kind]
    ]
    assert wrong == []
    assert {kind for _, _, kind, _ in PAIRS} == set(MARKED)


_PIECES = (
    *("22", "1", "500", "000", "7", "leaf-01", "leaf", "T", "pm", "a", "E3", "caf\u00e9", "\u0662"),
    *("10.0.0.1", "fe80::1", "00:11:22:33:44:55", "Ethernet1/1", "9.3(10)", "1,500", "10:22"),
    *("2026-12-31", "10-20", "/24", "0,5", " ", "\t", "\n", "\u00a0", "\u2019", "\u201c"),
    *",.:/-_=@#$%+()[]{}<>|;\"'`",
)


def _stands_alone(value: str, text: str) -> bool:
    """Whether `value` is in `text` with no letter or digit right before or right after it."""
    return any(
        text.startswith(value, at)
        and not text[max(at - 1, 0) : at].isalnum()
        and not text[at + len(value) :][:1].isalnum()
        for at in range(len(text))
    )


def test_a_value_shown_as_the_persons_own_stands_alone_in_the_text():
    """The bound any correct rule keeps, however it is written: a value with no mark is in the
    text as one run of characters, and never the middle of a word or a number.

    It is necessary and not sufficient: 1 stands alone in `1,500`, and 22 in `10:22`. The
    pairs of the data file hold the cases this bound cannot see.
    """
    draw = random.Random(2592)
    own = marked = 0
    for _ in range(1500):
        text = "".join(draw.choices(_PIECES, k=draw.randint(1, 8)))
        known = KnownText(text)
        runs = {text[at : at + draw.randint(1, 6)] for at in range(len(text))}
        for value in sorted(runs | set(draw.choices(_PIECES, k=4))):
            if known.holds(value):
                own += 1
                assert _stands_alone(value, text), (value, text)
            else:
                marked += 1
    assert own > 1000 and marked > 5000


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


# --- The cost of the marks ------------------------------------------------------------------


class _Counted(str):
    """A text that counts how often a value was looked for in it."""

    asked = 0

    def find(self, *args):
        type(self).asked += 1
        return super().find(*args)


@pytest.mark.parametrize(
    ("text", "value", "most"),
    [("a" * 20000, "a", 2), ("a-" * 10000, "a", 2), ("x " + "a" * 20000, "aa", 3)],
)
def test_a_short_value_is_not_looked_for_at_every_character(text, value, most, monkeypatch):
    """Nor twice, however often an answer holds it: 2000 choices "a" beside the first text once
    held the service for twelve seconds."""
    monkeypatch.setattr(_Counted, "asked", 0)
    known = plans.KnownText(_Counted(text))
    assert not any(known.holds(value) for _ in range(2000))
    assert _Counted.asked <= most


def test_a_value_is_found_where_a_word_begins_and_ends_with_it():
    """Against the rule read letter by letter, on short texts of every sign it knows."""
    rng = random.Random(22)
    signs = "aab1 01,.:/-'()[]\n;x"
    found = 0
    for _ in range(20000):
        text = "".join(rng.choice(signs) for _ in range(rng.randrange(24)))
        start = rng.randrange(len(text) + 1)
        value = text[start : start + rng.randrange(1, 6)]
        ends = plans.word_ends(text)
        after = plans._AFTER_AN_ADDRESS if plans.is_address(value) else plans._AFTER_A_VALUE
        expected = bool(value) and any(
            text.startswith(value, at)
            and (at == 0 or ends[at - 1])
            and ((rest := after.match(text, at + len(value)).end()) == len(text) or ends[rest])
            for at in range(len(text))
        )
        assert plans.occurs_in(text, ends, value) is bool(expected), (text, value)
        found += bool(expected)
    assert found > 2000
    # One that begins inside the one before it, which the text goes on after.
    assert plans.KnownText("a a a ").holds("a a ")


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


def test_a_plan_from_a_text_keeps_the_fingerprint_it_was_stored_with():
    """`FROM_A_TEXT` and its fingerprint as the service computed it before a plan could come
    from a table: an open plan stored then can still be confirmed."""
    content = plans.PlanContent(**FROM_A_TEXT)
    assert plans.fingerprint(content) == FROM_A_TEXT_FINGERPRINT
    tabled = dataclasses.replace(content, source_table={})
    assert plans.fingerprint(tabled) != FROM_A_TEXT_FINGERPRINT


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
    _, judged = results.results_of_import([row], httpx.Response(200, json=report))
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
        "device_plan_proposal.py",
        "device_plan_templates.py",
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
