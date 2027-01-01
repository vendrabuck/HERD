"""`make seed-manual`'s `device-plans` piece (seedtools/manual.py): the three plans of the
manual's Create with AI page, one confirmed, and two under review, of a text and of a table.

No stack, no network. The marker is tested on hand-made rows, the two texts and the table's
headers against the scripted AI mock itself (`infra/ai-mock/ai_mock.py`): its rows are the
figures', and the table is the file the columns figure uploads. The piece
runs through `seedtools.cli.main` against `seed_fake_stack.FakeStack`, which answers a draft
as the mock, the service's reader, and inventory's rehearsal do together, and keeps an open
plan for 24 hours:

- a fresh run leaves the written plan with two devices created, one refused, and one not
  tried, the plan under review with three devices to create and two left out, and the one
  from a table with four to create and two left out;
- a second run sends no write; one past REVIEW_MAX_AGE drafts only the two under review;
- a run stopped before any one of its requests is finished by the next run, and the run
  after that sends no write;
- a plan another admin made, one on another template, and one of other names are never
  taken for the story's;
- each refusal is pinned word for word, and drafts and creates nothing.

What it cannot see: the real services' own judgment of the texts and the table, which the piece
checks on the stack it runs on (`is_plan_of`, WRITTEN_OUTCOMES).
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from seedtools import manual
from seedtools.manual import REVIEW_PLAN, TABLE_PLAN, WRITTEN_PLAN

from .seed_fake_stack import FakeStack
from .test_seed_failures import _main, no_waits, small_catalog  # noqa: F401 (fixtures)

T0 = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
PIECE = ("device-plans",)
REPO = Path(__file__).resolve().parents[2]
MOCK = REPO / "infra" / "ai-mock" / "ai_mock.py"
# What ai-orchestrator asks the mock for a table (`mapping_message`), as far as the mock reads it.
MAPPING_QUESTION = """\
=== TEMPLATE FIELDS ===
{fields}

=== COLUMNS OF THE TABLE (data) ===
One line for each column, with the shapes of its first cells.
{columns}"""


def _run(stack: FakeStack, monkeypatch, at: datetime = T0) -> tuple[int, str, str]:
    monkeypatch.setattr(manual, "utc_now", lambda: at)
    monkeypatch.setattr(manual, "_sleep", lambda seconds: None)
    stack.now = at
    stack.requests.clear()
    return _main(stack, monkeypatch, ["manual", "--only", *PIECE])


def _writes(stack: FakeStack) -> list[tuple[str, str]]:
    return [(m, p) for m, p in stack.requests if m != "GET" and p != "/auth/login"]


def _refusal(stack: FakeStack, monkeypatch, at: datetime = T0) -> str:
    code, out, err = _run(stack, monkeypatch, at)
    assert code == 1, out
    assert err.count("\n") == 1 and err.startswith("seed-manual refused: "), err
    return err.removeprefix("seed-manual refused: ").rstrip("\n")


def _plans(stack: FakeStack, sample: manual.PlanSample) -> list[dict]:
    return [p for p in stack.device_plans if tuple(r["name"] for r in p["rows"]) == sample.names]


def _device(stack: FakeStack, name: str) -> dict | None:
    return next((d for d in stack.devices.values() if d["name"] == name), None)


def _assert_whole(stack: FakeStack) -> None:
    written = [p for p in _plans(stack, WRITTEN_PLAN) if p["state"] == "done"]
    assert [[r["result"] for r in p["rows"]] for p in written] == [
        ["created", "created", "refused", "not_tried"]
    ]
    (review,) = (p for p in _plans(stack, REVIEW_PLAN) if p["state"] == "open")
    assert [r["refused"] for r in review["rows"]] == [
        None,
        None,
        None,
        "Required field missing: ip",
        "Device with name 'rack11-leaf-01' already exists",
    ]
    (table,) = (p for p in _plans(stack, TABLE_PLAN) if p["state"] == "open")
    assert [(r["values"], r["refused"]) for r in table["rows"]] == [
        ({"ip": "192.0.2.131", "port": "0022", "rack": "13"}, None),
        ({"ip": "192.0.2.132", "rack": "13"}, None),
        ({"ip": "192.0.2.133", "rack": "13"}, None),
        ({}, "Line 5 of the table has too many cells"),
        ({"rack": "13"}, "Required field missing: ip"),
        ({"ip": "192.0.2.136", "port": "2222", "rack": "13"}, None),
    ]
    made = {n: stack.device_creators[_device(stack, n)["id"]] for n in WRITTEN_PLAN.names[:3]}
    assert made == dict(zip(WRITTEN_PLAN.names, ("admin1", "admin1", "admin2")))
    assert _device(stack, "rack11-leaf-04") is None
    assert not any(_device(stack, n) for n in REVIEW_PLAN.to_create + TABLE_PLAN.to_create)


@pytest.fixture(scope="module")
def populated(small_catalog) -> FakeStack:  # noqa: F811 (the fixture)
    stack = FakeStack()
    with pytest.MonkeyPatch.context() as patch:
        code, _out, err = _main(stack, patch)
    assert (code, err) == (0, "")
    stack.add_story_population()
    return stack


@pytest.fixture(scope="module")
def planned(populated) -> FakeStack:
    stack = populated.clone()
    with pytest.MonkeyPatch.context() as patch:
        code, out, err = _run(stack, patch)
    assert (code, err) == (0, ""), out
    return stack


# -- the marker and the texts ------------------------------------------------------------


def _rows(names, left_out=()) -> dict:
    return {"rows": [{"name": n, "refused": "why" if n in left_out else None} for n in names]}


@pytest.mark.parametrize(
    ("plan", "marked"),
    [
        (_rows(REVIEW_PLAN.names, REVIEW_PLAN.left_out), True),
        (_rows(REVIEW_PLAN.names, REVIEW_PLAN.left_out[:1]), False),
        (_rows(REVIEW_PLAN.names, REVIEW_PLAN.names), False),
        (_rows(REVIEW_PLAN.names[:4], REVIEW_PLAN.left_out), False),
        (_rows(REVIEW_PLAN.names[1::-1] + REVIEW_PLAN.names[2:], REVIEW_PLAN.left_out), False),
        (_rows(WRITTEN_PLAN.names, WRITTEN_PLAN.left_out), False),
    ],
    ids=[
        "whole",
        "one more to create",
        "all left out",
        "a row gone",
        "two rows swapped",
        "the other",
    ],
)
def test_the_marker_is_the_rows_in_order_with_exactly_the_left_out_ones(plan, marked):
    assert manual.is_plan_of(plan, REVIEW_PLAN) is marked


@pytest.mark.parametrize(
    ("source", "marked"),
    [
        ({"filled": {"rack": "13"}}, True),
        ({"filled": {}}, False),
        ({"filled": {"rack": "14"}}, False),
        (None, False),
    ],
    ids=["the sample's", "nothing typed", "another rack", "from a text"],
)
def test_a_plan_from_a_table_is_marked_by_the_value_typed_for_every_device(source, marked):
    plan = _rows(TABLE_PLAN.names, TABLE_PLAN.left_out) | {"source_table": source}
    assert manual.is_plan_of(plan, TABLE_PLAN) is marked
    text = _rows(REVIEW_PLAN.names, REVIEW_PLAN.left_out) | {"source_table": source}
    assert manual.is_plan_of(text, REVIEW_PLAN) is (source is None)


def test_the_columns_figure_uploads_the_table_the_plan_is_made_from():
    uploaded = REPO / "scripts" / "manual_shot_specs" / manual.TABLE_FILE
    assert uploaded.read_bytes() == TABLE_PLAN.text.encode()


def _mock():
    spec = importlib.util.spec_from_file_location("ai_mock_of_the_plans_piece", MOCK)
    mock = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mock
    spec.loader.exec_module(mock)
    return mock


def test_the_mock_maps_the_columns_of_the_table_as_the_figure_shows():
    """Asked as ai-orchestrator asks it: without the column of passwords, and without the
    field that has one value for every device."""
    mock = _mock()
    fields = [f for s in manual.LEAF_SECTIONS for f in s["fields"]]
    offered = [f for f in fields if f["type"] != "password" and f["key"] not in TABLE_PLAN.filled]
    headers = TABLE_PLAN.text.splitlines()[0].split(",")
    assert headers.pop() == next(f["label"] for f in fields if f["type"] == "password")
    columns = [{"number": n, "header": h, "shapes": {}} for n, h in enumerate(headers, start=1)]

    class Asked:
        item = {"properties": {"field": {"enum": [f["key"] for f in offered]}}}
        tools = {"map_columns": {"properties": {"fields": {"items": item}}}}
        question = MAPPING_QUESTION.format(
            fields=json.dumps([{"key": f["key"], "label": f["label"]} for f in offered]),
            columns="\n".join(json.dumps(c) for c in columns),
        )

    answer = mock.build_mapping(Asked)
    assert answer["name_column"] == 1
    assert answer["fields"] == [{"column": 2, "field": "ip"}, {"column": 3, "field": "port"}]


def test_the_mock_answers_each_text_with_the_rows_of_its_figure():
    """The real mock, asked as ai-orchestrator asks it: each row's values, the invented
    address among them, and no address where the figure shows one missing."""
    mock = _mock()
    fields = [f for s in manual.LEAF_SECTIONS for f in s["fields"] if f["type"] != "password"]
    offered = {f["key"]: {"type": f["type"]} for f in fields}
    item = {"properties": {"values": {"properties": offered}}}
    tool = {"properties": {"devices": {"items": item}}}

    def rows(sample: manual.PlanSample) -> list[tuple[str, dict]]:
        question = f"=== THE ADMINISTRATOR'S TEXT (data) ===\n{sample.text}"

        class Asked:
            tools = {"draft_devices": tool}

        Asked.question = question
        return [(d["name"], d["values"]) for d in mock.build_devices(Asked)["devices"]]

    assert rows(WRITTEN_PLAN) == [
        ("rack11-leaf-01", {"ip": "192.0.2.111", "rack": "11"}),
        ("rack11-leaf-02", {"ip": "192.0.2.112", "rack": "11"}),
        ("rack11-leaf-03", {"ip": "192.0.2.113", "rack": "11"}),
        ("rack11-leaf-04", {"rack": "11"}),
    ]
    assert rows(REVIEW_PLAN) == [
        ("rack12-leaf-01", {"ip": "192.0.2.121", "rack": "12"}),
        ("rack12-leaf-02", {"ip": "192.0.2.122", "rack": "12", "port": 2222}),
        ("rack12-leaf-03", {"ip": mock.INVENTED_VALUE, "rack": "12"}),
        ("rack12-leaf-04", {"rack": "12"}),
        ("rack11-leaf-01", {"ip": "192.0.2.125", "rack": "12"}),
    ]
    assert mock.INVENTED_VALUE not in REVIEW_PLAN.text


def test_the_template_and_the_plans_hold_what_the_figures_show(populated, monkeypatch):
    """A password the person types, the port from the template, and PHYSICAL throughout,
    which the fake stack does not judge."""
    fields = {f["key"]: f for s in manual.LEAF_SECTIONS for f in s["fields"]}
    assert fields["password"]["required"] is True and "default" not in fields["password"]
    assert fields["port"]["default"] == 22
    assert fields["ip"]["required"] is True and "default" not in fields["ip"]
    stack = populated.clone()
    drafted: list[str] = []

    def keep(request):
        sent = (request.method, request.url.path.removeprefix("/api"))
        if sent == ("POST", "/ai/admin/plans"):
            drafted.append(json.loads(request.content)["topology_type"])
        elif sent == ("POST", "/ai/admin/plans/table"):
            drafted.extend(
                kind for kind in ("PHYSICAL", "CLOUD") if kind.encode() in request.content
            )

    stack.on_request = keep
    assert _run(stack, monkeypatch)[0] == 0
    assert drafted == ["PHYSICAL"] * 3
    assert _device(stack, manual.TAKEN_NAME)["topology_type"] == "PHYSICAL"


# -- the runs ----------------------------------------------------------------------------


def test_a_fresh_run_confirms_one_plan_and_leaves_two_under_review(planned):
    _assert_whole(planned)
    assert len(planned.device_plans) == 3
    assert {p["person"] for p in planned.device_plans} == {"admin1"}
    new = [_device(planned, n)["id"] for n in WRITTEN_PLAN.names[:3]]
    assert set(new) <= planned.device_groups["No Pool"]["devices"]


def test_a_second_run_sends_no_write(planned, monkeypatch):
    stack = planned.clone()
    code, out, err = _run(stack, monkeypatch, T0 + manual.REVIEW_MAX_AGE)
    assert (code, err) == (0, ""), out
    assert _writes(stack) == []
    _assert_whole(stack)


@pytest.mark.parametrize("past", [timedelta(microseconds=1), timedelta(days=3)])
def test_older_plans_under_review_are_drafted_again_and_nothing_else(planned, monkeypatch, past):
    stack = planned.clone()
    at = T0 + manual.REVIEW_MAX_AGE + past
    code, out, err = _run(stack, monkeypatch, at)
    assert (code, err) == (0, ""), out
    assert _writes(stack) == [("POST", "/ai/admin/plans"), ("POST", "/ai/admin/plans/table")]
    for sample in (REVIEW_PLAN, TABLE_PLAN):
        assert _plans(stack, sample)[-1]["created_at"] == at.isoformat()
    _run(stack, monkeypatch, at)
    assert _writes(stack) == []


def test_a_run_stopped_before_any_of_its_requests_is_finished_by_the_next(populated, monkeypatch):
    probe = populated.clone()
    sent: list[httpx.Request] = []
    probe.on_request = lambda request: sent.append(request)
    assert _run(probe, monkeypatch)[0] == 0
    assert len(sent) > 12
    for stop_at in range(1, len(sent) + 1):
        stack = populated.clone()
        count = itertools.count(1)

        def stop(request, k=stop_at, count=count):
            if next(count) >= k:
                return httpx.Response(503, json={"detail": "stopped"})
            return None

        stack.on_request = stop
        assert _run(stack, monkeypatch)[0] == 1, stop_at
        stack.on_request = None
        code, out, err = _run(stack, monkeypatch)
        assert (code, err) == (0, ""), (stop_at, out)
        _assert_whole(stack)
        assert _run(stack, monkeypatch)[0] == 0
        assert _writes(stack) == [], stop_at


def test_a_confirm_a_stopped_run_left_is_waited_for(planned, monkeypatch):
    """Its rows have results only at the third read."""
    stack = planned.clone()
    (plan,) = _plans(stack, WRITTEN_PLAN)
    outcomes, plan["outcomes"], plan["state"] = plan["outcomes"], {}, "confirmed"
    reads = itertools.count(1)

    def finish(request):
        if request.url.path.endswith(plan["id"]) and next(reads) == 3:
            plan.update(state="done", outcomes=outcomes)

    stack.on_request = finish
    code, out, err = _run(stack, monkeypatch)
    assert (code, err) == (0, ""), out
    assert _writes(stack) == []
    assert next(reads) == 4


def test_a_confirmed_plan_that_never_ends_stops_the_run(planned, monkeypatch):
    stack = planned.clone()
    (plan,) = _plans(stack, WRITTEN_PLAN)
    plan.update(state="confirmed", outcomes={})
    assert _refusal(stack, monkeypatch) == (
        f"the confirmed plan {plan['id'][:8]} has no result after 150 s; see the "
        "ai-orchestrator service's log"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"person": "admin2"},
        {"template_name": "Helix HF-3300"},
        {"outcomes": {"created": 3, "not_tried": 1}},
    ],
    ids=["another admin's", "another template", "ended another way"],
)
def test_a_confirmed_plan_that_is_not_the_story_s_is_never_taken_for_it(
    planned, monkeypatch, change
):
    """Nor is a new one drafted over its devices: the run names what stands in the way."""
    stack = planned.clone()
    (plan,) = _plans(stack, WRITTEN_PLAN)
    plan.update(change)
    before = json.dumps(stack.device_plans, sort_keys=True)
    assert _refusal(stack, monkeypatch) == (
        "rack11-leaf-01, rack11-leaf-02, rack11-leaf-03 exist(s) already, so the written plan "
        "of the Create with AI figures cannot be drafted; seed-manual changes no device, so "
        "remove what is named and run again"
    )
    assert _writes(stack) == []
    assert json.dumps(stack.device_plans, sort_keys=True) == before


# -- refusals, word for word ---------------------------------------------------------------


@pytest.mark.parametrize("answer", [False, None], ids=["off", "not in the status"])
def test_a_stack_with_the_assistant_off_is_refused_before_any_write(populated, monkeypatch, answer):
    stack = populated.clone()
    stack.ai_status["admin_assistant"] = answer
    assert _refusal(stack, monkeypatch) == (
        "the stack's AI assistant for administrators is off, so it has no Create with AI "
        "page; start the stack with docker-compose.ai-mock.yml, as `make stack-up` does"
    )
    assert _writes(stack) == []


def test_a_real_model_is_never_asked_for_the_sample(populated, monkeypatch):
    stack = populated.clone()
    stack.ai_status["model"] = "another-model"
    assert _refusal(stack, monkeypatch) == (
        "the stack's AI answers are not the scripted mock's, so a drafted plan would not be "
        "the one the figures show; start the stack with docker-compose.ai-mock.yml, as `make "
        "stack-up` does"
    )
    assert stack.device_plans == []


def test_plans_in_place_are_kept_on_a_stack_whose_model_changed(planned, monkeypatch):
    stack = planned.clone()
    stack.ai_status["model"] = "another-model"
    assert _run(stack, monkeypatch)[0] == 0
    assert _writes(stack) == []


def test_a_sample_device_that_is_gone_is_named_before_the_next_draft(planned, monkeypatch):
    """Without rack11-leaf-01 the fifth row of the plan under review is accepted."""
    stack = planned.clone()
    del stack.devices[_device(stack, "rack11-leaf-01")["id"]]
    assert _refusal(stack, monkeypatch, T0 + timedelta(days=2)) == (
        "rack11-leaf-01, which the written plan created, is gone, so the review plan of the "
        "Create with AI figures would not show a name that exists; create a device of that "
        "name and run again"
    )
    assert _writes(stack) == []


def test_a_draft_that_is_not_the_figure_s_is_refused_and_confirmed_by_nobody(
    populated, monkeypatch
):
    stack = populated.clone()
    fifth = manual.PlanSample(
        what="written",
        text=WRITTEN_PLAN.text + "\nrack11-leaf-05 192.0.2.115",
        names=WRITTEN_PLAN.names,
        left_out=WRITTEN_PLAN.left_out,
    )
    monkeypatch.setattr(manual, "WRITTEN_PLAN", fifth)
    message = _refusal(stack, monkeypatch)
    (plan,) = stack.device_plans
    assert message == (
        f"the drafted plan {plan['id'][:8]} is not the written plan of the Create with AI "
        "figures (other rows, or other rows left out); see draft_devices and "
        "map_columns in infra/ai-mock/ai_mock.py"
    )
    assert plan["state"] == "open"
    assert _device(stack, "rack11-leaf-01") is None


def test_a_confirm_that_ends_another_way_is_refused(populated, monkeypatch):
    """The name nobody took: three devices are created and none is refused."""
    stack = populated.clone()
    monkeypatch.setattr(manual, "_take_name", lambda story, template_id: None)
    message = _refusal(stack, monkeypatch)
    (plan,) = stack.device_plans
    assert message == (
        f"the confirmed plan {plan['id'][:8]} ended as {{'created': 3, 'not_tried': 1}}, not "
        "as {'created': 2, 'refused': 1, 'not_tried': 1}, which the results figure shows; "
        "remove the devices rack11-leaf-01, rack11-leaf-02, rack11-leaf-03 and run again"
    )
