"""The planned template and what became of it, as functions (ADR 0020, issue #2622): which
requests are refused, that a plan has no place for a password default, which stored templates
equal a plan, and each end of a template against what a later read finds.

`tests/unit/test_planned_template_parity.py` runs the same functions beside inventory's own.
"""

import copy
import itertools
import random
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.services.committer import Outcome
from app.services.device_plan import PlanRefused
from app.services.device_plan_results import (
    DATABASE_UNAVAILABLE_REASON,
    HELD_UP_TEXT,
    NOT_SENT_TEXT,
    HeldUp,
    RowOutcome,
    RowResult,
    StepEnd,
    merged_end,
)
from app.services.device_plan_template import (
    Driver,
    PasswordField,
    PlannedTemplate,
    TemplatePlanRequest,
    import_row,
    is_as_planned,
    planned_sections,
    planned_template,
)
from app.services.device_plan_template_ends import (
    CHANGED_EXISTING_TEMPLATE_TEXT,
    LOST_TEMPLATE_TEXT,
    NO_TEMPLATE_TEXT,
    ROW,
    TEMPLATE_CHANGED_TEXT,
    TEMPLATE_DATABASE_FAILED_TEXT,
    TEMPLATE_DIFFERS_TEXT,
    TEMPLATE_GONE_TEXT,
    TEMPLATE_NOT_AS_REVIEWED_TEXT,
    TEMPLATE_NOT_KNOWN_TEXT,
    TEMPLATE_REPLACED_TEXT,
    TEMPLATE_UNSURE_TEXT,
    FoundTemplate,
    end_of_import,
    is_to_be_read,
    settled_template,
    why_no_device,
)
from pydantic import ValidationError

from tests._plan_world import given_field, given_template

DRIVER = Driver(uuid.UUID(given_template()["driver_id"]), "eos-ssh", "L2")
HIDDEN = "never-show-7c1d"


def planned(**changes) -> PlannedTemplate:
    given = TemplatePlanRequest.model_validate(given_template(**changes))
    return planned_template(given, planned_sections(given.sections), DRIVER)


def _with_fields(*fields: dict, **changes) -> dict:
    return given_template(sections=[{"name": "A", "fields": list(fields)}], **changes)


def _refusal(given: dict) -> PlanRefused:
    with pytest.raises(PlanRefused) as caught:
        planned_sections(TemplatePlanRequest.model_validate(given).sections)
    assert caught.value.status_code == 422
    return caught.value


# --- The answers, and the password field ---------------------------------------------------

KINDS = ["string", "number", "boolean", "dropdown", "password"]


@pytest.mark.parametrize("answer", ["absent", None, False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_a_field_is_planned_only_with_the_persons_answer(kind, answer):
    """Every kind with every answer: no cell stores a field the person said nothing of, but for
    a yes or no, and a "no" never comes from anybody else."""
    field = {"key": "k", "label": "K", "type": kind}
    if answer != "absent":
        field["secret"] = answer
    given = _with_fields(given_field("before"), field)
    if answer is True:
        [_, made] = planned(sections=given["sections"]).sections[0].fields
        assert made == PasswordField(key="k", label="K", required=False)
    elif kind == "boolean" or (answer is False and kind != "password"):
        [_, made] = planned(sections=given["sections"]).sections[0].fields
        assert made.type == kind
    else:
        refused = _refusal(given)
        code = "field_answers_differ" if answer is False else "field_not_answered"
        assert refused.code == code and "'k'" in refused.message and "before" not in refused.message


@pytest.mark.parametrize("answer", ["false", 0, 1, "no", "", [], {}])
def test_only_true_and_false_are_answers(answer):
    with pytest.raises(ValidationError):
        TemplatePlanRequest.model_validate(_with_fields(given_field("k", secret=answer)))


def test_the_open_fields_are_named_wherever_they_stand():
    """One unanswered field in a template of many, at every place."""
    for s, f in itertools.product(range(3), range(3)):
        sections = [
            {"name": f"S{a}", "fields": [given_field(f"k{a}{b}") for b in range(3)]}
            for a in range(3)
        ]
        del sections[s]["fields"][f]["secret"]
        message = _refusal(given_template(sections=sections)).message
        assert f"Not answered: 'k{s}{f}'. " in message
    many = [{**given_field(f"k{n}"), "secret": None} for n in range(8)]
    assert "'k0', 'k1', 'k2', 'k3', 'k4' and 3 more." in _refusal(_with_fields(*many)).message
    endless = {**given_field("k" * 5000), "secret": None}
    assert f"Not answered: '{'k' * 100}'. " in _refusal(_with_fields(endless)).message


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "value",
    [{"default": HIDDEN}, {"default": ""}, {"default": 0}, {"default": False}]
    + [{"options": [HIDDEN]}, {"options": []}],
)
def test_a_secret_with_a_default_or_with_choices_is_refused_and_not_quoted(kind, value):
    refused = _refusal(_with_fields(given_field("k", kind, **{**value, "secret": True})))
    assert refused.code == "password_field_has_a_value" and "'k'" in refused.message
    assert HIDDEN not in refused.message


@pytest.mark.parametrize("plain", [given_field("k", default=HIDDEN), given_field("k", "boolean")])
@pytest.mark.parametrize("order", [1, -1])
def test_a_key_that_is_a_secret_in_one_section_is_one_in_every_section(plain, order):
    """Inventory hides such a key everywhere, so the other field's default would be a password's."""
    sections = [{"name": "A", "fields": [given_field("k", "password")]}]
    sections = [*sections, {"name": "B", "fields": [plain]}][::order]
    refused = _refusal(given_template(sections=sections))
    assert refused.code == "field_answers_differ" and HIDDEN not in refused.message


def test_a_plan_has_no_place_for_a_password_default():
    stored = planned().stored()
    at = next(f for f in stored["sections"][0]["fields"] if f["type"] == "password")
    assert PlannedTemplate.read(stored).stored() == stored
    assert (at["default"], at["options"]) == (None, None)
    for part, value in (("default", HIDDEN), ("default", ""), ("options", []), ("value", 1)):
        broken = copy.deepcopy(stored)
        broken["sections"][0]["fields"][4][part] = value
        with pytest.raises(ValidationError):
            PlannedTemplate.read(broken)
        with pytest.raises(ValidationError):
            PasswordField(key="k", label="K", required=True, **{part: value})


@pytest.mark.parametrize("kind", ["dynamic", "port"])
def test_another_type_of_template_is_refused_for_its_type(kind):
    """Also when it has the parts such a template has, and not those of a device's."""
    for given in (given_template(), {"name": "x", "sections": [], "hypervisor_id": None}):
        with pytest.raises(ValidationError) as caught:
            TemplatePlanRequest.model_validate({**given, "template_type": kind})
        [error] = caught.value.errors()
        assert error["type"] == "device_templates_only" and "Only a device template" in error["msg"]


@pytest.mark.parametrize("key", ["icon", "poll_interval_seconds", "hypervisor_id", "secrets"])
@pytest.mark.parametrize("depth", ["template", "section", "field"])
def test_a_part_that_would_be_left_out_is_refused(key, depth):
    given = given_template()
    at = {"template": given, "section": given["sections"][0]}
    at["field"] = given["sections"][0]["fields"][0]
    at[depth][key] = None
    with pytest.raises(ValidationError) as caught:
        TemplatePlanRequest.model_validate(given)
    assert [error["type"] for error in caught.value.errors()] == ["extra_forbidden"]


def test_the_row_is_the_whole_plan_and_its_driver_by_name():
    made = planned(description="", part_number="", exclusive=False)
    row, stored = import_row(made), made.stored()
    assert set(stored) - set(row) == {"driver_id"}
    assert all(row[key] == stored[key] for key in row)
    assert (row["description"], row["part_number"], row["exclusive"]) == (None, None, False)
    assert (row["template_type"], row["driver_name"]) == ("device", "eos-ssh")


# --- The comparison ------------------------------------------------------------------------


def _answer(made: PlannedTemplate, **changes) -> dict:
    """What inventory answers of it."""
    others = {"id": str(uuid.uuid4()), "icon": None, "modified_by": None, "created_by": None}
    return {**made.stored(), **others, **changes}


def _other_values(value):
    """Values that are not `value`, near ones first."""
    if isinstance(value, bool):
        return [not value, None, int(value), str(value)]
    if isinstance(value, float):
        return [value + 1, str(value), None, bool(value)]
    if isinstance(value, str):
        return [value + " ", value.upper() + "x", "", None]
    return ["x", "", 0, False, []]


def _single_changes(part):
    """Every copy of a JSON value that differs from it at one place."""
    if isinstance(part, dict):
        for key in part:
            yield {k: v for k, v in part.items() if k != key}
            yield from ({**part, key: changed} for changed in _single_changes(part[key]))
        yield {**part, "more": None}
    elif isinstance(part, list):
        for index in range(len(part)):
            yield part[:index] + part[index + 1 :]
            yield [*part[:index], part[index], *part[index:]]
            for changed in _single_changes(part[index]):
                yield [*part[:index], changed, *part[index + 1 :]]
            if index and part[index] != part[index - 1]:
                yield [*part[: index - 1], part[index], part[index - 1], *part[index + 1 :]]
        yield [*part, "more"]
        yield None
    else:
        yield from _other_values(part)


def _generated(rng: random.Random) -> PlannedTemplate:
    def field(number):
        kind = rng.choice(KINDS)
        made = given_field(f"k{number}", kind, required=rng.random() < 0.5)
        if kind == "dropdown":
            made["options"] = ["a", "b", "c"][: rng.randrange(1, 4)]
        defaults = {"string": "x", "number": rng.choice([0, 1, 2.5]), "boolean": True}
        if kind in defaults and rng.random() < 0.6:
            made["default"] = defaults[kind]
        return made

    sections = [
        {"name": f"S{s}", "fields": [field(f"{s}{f}") for f in range(rng.randrange(4))]}
        for s in range(rng.randrange(1, 3))
    ]
    return planned(
        sections=sections,
        exclusive=rng.random() < 0.5,
        description=rng.choice([None, "text"]),
        part_number=rng.choice([None, "DCS"]),
    )


def test_every_single_changed_value_of_a_stored_template_is_seen():
    rng, seen = random.Random(2622), 0
    compared = ("name", "template_type", "driver_id", "exclusive", "description")
    compared += ("vendor", "model", "part_number", "sections")
    for _ in range(60):
        made = _generated(rng)
        answer = _answer(made)
        assert is_as_planned(made, answer)
        for part in compared:
            missing = {key: value for key, value in answer.items() if key != part}
            assert not is_as_planned(made, missing), part
            for changed in _single_changes(answer[part]):
                assert not is_as_planned(made, {**answer, part: changed}), (part, changed)
                seen += 1
        # What the plan does not hold is not compared here.
        assert is_as_planned(made, {**answer, "icon": "x", "updated_at": "later", "more": 1})
    assert seen > 5000


def test_a_number_is_compared_as_a_number():
    made = planned(sections=[{"name": "A", "fields": [given_field("n", "number", default=22)]}])
    answer = _answer(made)
    for value, equal in ((22, True), (22.0, True), (22.5, False), ("22", False), (True, False)):
        answer["sections"] = copy.deepcopy(answer["sections"])
        answer["sections"][0]["fields"][0]["default"] = value
        assert is_as_planned(made, answer) is equal, value


# --- The end of the import --------------------------------------------------------------------

CREATED = RowResult(RowOutcome.CREATED)
LOST = RowResult(RowOutcome.NOT_KNOWN, LOST_TEMPLATE_TEXT)
FAILED = RowResult(
    RowOutcome.NOT_KNOWN, TEMPLATE_DATABASE_FAILED_TEXT, rejected_with=DATABASE_UNAVAILABLE_REASON
)
UNSURE = RowResult(RowOutcome.NOT_KNOWN, TEMPLATE_UNSURE_TEXT)
CHANGED = RowResult(RowOutcome.CHANGED_EXISTING, CHANGED_EXISTING_TEMPLATE_TEXT)


def _report(action, reason=None, **parts):
    row = {"row": 0, "action": action, "identity": "T", "reason": reason, **parts}
    return httpx.Response(200, json={"dry_run": False, "rows": [row]})


@pytest.mark.parametrize(
    "answer, outcome, row",
    [
        (_report("create"), Outcome.DONE, CREATED),
        (_report("reject", "taken"), Outcome.DONE, RowResult(RowOutcome.REFUSED, "taken")),
        (_report("reject", DATABASE_UNAVAILABLE_REASON), Outcome.DONE, FAILED),
        (_report("update"), Outcome.DONE, CHANGED),
        (_report("skip"), Outcome.DONE, CHANGED),
        (_report("create", identity="other"), Outcome.NOT_KNOWN, LOST),
        (_report("create", row=1), Outcome.NOT_KNOWN, LOST),
        (_report("made"), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(200, json={"dry_run": True, "rows": []}), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(200, json={"dry_run": False, "rows": []}), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(200, text="no json"), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(200, json=[]), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(500), Outcome.NOT_KNOWN, LOST),
        (httpx.Response(302), Outcome.NOT_KNOWN, LOST),
        (httpx.ReadTimeout("x"), Outcome.NOT_KNOWN, LOST),
        (TimeoutError(), Outcome.NOT_KNOWN, LOST),
    ],
)
def test_each_end_of_the_import_has_its_word(answer, outcome, row):
    assert end_of_import("T", answer) == StepEnd(outcome, rows={ROW: row})


@pytest.mark.parametrize(
    "answer, outcome, reason",
    [
        (httpx.ConnectError("x"), Outcome.NOT_SENT, NOT_SENT_TEXT),
        (HeldUp("x"), Outcome.NOT_SENT, HELD_UP_TEXT),
        (
            httpx.Response(403, json={"detail": "Admins only"}),
            Outcome.REFUSED,
            "The inventory refused the request: Admins only",
        ),
    ],
)
def test_a_template_that_was_not_sent_or_refused_whole_was_not_tried(answer, outcome, reason):
    row = RowResult(RowOutcome.NOT_TRIED, reason)
    assert end_of_import("T", answer) == StepEnd(outcome, reason, rows={ROW: row})


# --- What a later read adds -----------------------------------------------------------------

ME, OTHER, SENT_AT = uuid.uuid4(), uuid.uuid4(), datetime(2027, 1, 1, tzinfo=UTC)
TAKEN = RowResult(RowOutcome.REFUSED, "Template with name 'Arista 7280' already exists")
REJECTED = RowResult(RowOutcome.REFUSED, DATABASE_UNAVAILABLE_REASON)
# Who made the template that is found, when after the mark (in seconds), whether it holds what
# was planned, and whether somebody has changed it: then what is said after a lost answer, and
# beside a template the report called created.
FOUND = [
    (ME, 0, True, False, CREATED, None),
    (ME, 5, True, False, CREATED, None),
    (ME, 5, True, True, CREATED, TEMPLATE_CHANGED_TEXT),
    (ME, 5, False, False, TAKEN, TEMPLATE_DIFFERS_TEXT),
    (ME, 5, False, True, UNSURE, TEMPLATE_DIFFERS_TEXT),
    (ME, -0.000001, True, False, TAKEN, TEMPLATE_REPLACED_TEXT),
    (ME, -5, False, True, TAKEN, TEMPLATE_REPLACED_TEXT),
    (OTHER, 5, True, False, TAKEN, TEMPLATE_REPLACED_TEXT),
    (OTHER, -5, True, False, TAKEN, TEMPLATE_REPLACED_TEXT),
    (None, 5, True, False, UNSURE, TEMPLATE_REPLACED_TEXT),
    (None, 0, False, True, UNSURE, TEMPLATE_REPLACED_TEXT),
    (None, -5, True, False, TAKEN, TEMPLATE_REPLACED_TEXT),
]


def _found(made, who, seconds, is_equal, is_changed) -> FoundTemplate:
    changes = {"modified_by": str(OTHER) if is_changed else None}
    answer = _answer(made, **changes, **({} if is_equal else {"vendor": "Juniper"}))
    return FoundTemplate(uuid.uuid4(), who, SENT_AT + timedelta(seconds=seconds), answer)


@pytest.mark.parametrize("who, seconds, is_equal, is_changed, after_lost, _note", FOUND)
@pytest.mark.parametrize("before", [LOST, FAILED, None])
def test_a_template_not_known_is_settled_by_who_made_it_when_and_what_it_holds(
    before, who, seconds, is_equal, is_changed, after_lost, _note
):
    made = planned()
    found = _found(made, who, seconds, is_equal, is_changed)
    end = StepEnd(Outcome.NOT_KNOWN, rows={ROW: before} if before else {})
    now = settled_template(made, end, found, ME, SENT_AT)
    # The database's failure stays the reason while nothing better is known.
    expected = FAILED if (after_lost, before) == (UNSURE, FAILED) else after_lost
    assert now.rows == {ROW: expected}
    assert now.ids == ({"template": str(found.id)} if after_lost is CREATED else {})
    may_go_on = after_lost is CREATED and not is_changed
    assert (why_no_device(now) is None) == may_go_on
    assert now.reason == (TEMPLATE_CHANGED_TEXT if after_lost is CREATED and is_changed else None)
    # Stored beside what was known, it says the same, and only a word that is known ends the search.
    assert merged_end(end, now) == now
    assert is_to_be_read(now) == (after_lost is UNSURE)


@pytest.mark.parametrize("who, seconds, is_equal, is_changed, _after_lost, note", FOUND)
def test_a_template_reported_as_created_stays_so_and_is_compared(
    who, seconds, is_equal, is_changed, _after_lost, note
):
    made = planned()
    found = _found(made, who, seconds, is_equal, is_changed)
    end = StepEnd(Outcome.DONE, rows={ROW: CREATED})
    assert is_to_be_read(end) and why_no_device(end) == TEMPLATE_NOT_AS_REVIEWED_TEXT
    now = settled_template(made, end, found, ME, SENT_AT)
    assert (now.rows, now.reason) == ({ROW: CREATED}, note)
    assert why_no_device(now) == (note and TEMPLATE_NOT_AS_REVIEWED_TEXT)
    is_theirs = note != TEMPLATE_REPLACED_TEXT
    assert now.ids == ({"template": str(found.id)} if is_theirs else {})
    assert merged_end(end, now) == now and not is_to_be_read(now)


@pytest.mark.parametrize(
    "before, after, reason, because",
    [
        (LOST, LOST, None, TEMPLATE_NOT_KNOWN_TEXT),
        (FAILED, REJECTED, None, NO_TEMPLATE_TEXT),
        (CREATED, CREATED, TEMPLATE_GONE_TEXT, TEMPLATE_NOT_AS_REVIEWED_TEXT),
    ],
)
def test_with_no_template_of_the_name_only_a_reported_failure_is_a_refusal(
    before, after, reason, because
):
    end = StepEnd(Outcome.DONE, rows={ROW: before})
    now = settled_template(planned(), end, None, ME, SENT_AT)
    assert (now.rows, now.reason, now.ids) == ({ROW: after}, reason, {})
    assert why_no_device(now) == because


@pytest.mark.parametrize("row", [TAKEN, CHANGED, RowResult(RowOutcome.NOT_TRIED, "x")])
def test_what_is_known_is_not_read_again_and_bears_no_device(row):
    end = StepEnd(Outcome.DONE, rows={ROW: row})
    assert not is_to_be_read(end) and why_no_device(end) == NO_TEMPLATE_TEXT
