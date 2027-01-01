"""`make seed-manual` (seedtools/manual.py): the manual's sample data, its rule, its refusals.

The invariant: after any run that exits 0, user2 holds exactly one usable ACTIVE
reservation the piece marks (owner user2, purpose "HA failover regression", every
dynamic request on the module's own `client-vm` template), with a day or more left; a
run touches no reservation the marker does not name; and a stack the piece cannot
use stops the run with exit 1 and one plain sentence on stderr.

Two layers. `plan_detail_reservation` is pure and is tested over hand-made rows at
the time rule's edges. The whole subcommand runs through `cli.main` against the
in-memory FakeStack (tests/unit/seed_fake_stack.py) seeded by a real `full` run on
the small catalog of test_seed_failures.py, with the clock set by the test, so a run
"a day later" or "six and a half days later" is a run whose clock says so. The audit
of every request and judgment is in test_seed_failures.py (`Audited`). The run
against a real stack is the functional and integration level (the PR shows it).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from seedtools import cli, manual
from seedtools.manual import (
    CATEGORY,
    NOTE,
    PURPOSE,
    ManualSeedRefused,
    Story,
    is_marked,
    plan_detail_reservation,
    run_story,
)

from .seed_fake_stack import FakeStack
from .test_seed_failures import _main, no_waits, small_catalog  # noqa: F401 (fixtures)

T0 = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
OWNER = "owner-id"
TEMPLATE = "template-id"


def _row(rid: str, status: str = "ACTIVE", start: datetime = T0, days: float = 7, **extra) -> dict:
    row = {
        "id": rid,
        "user_id": OWNER,
        "purpose": PURPOSE,
        "status": status,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(days=days)).isoformat(),
        "dynamic_requests": [{"id": "d1", "template_id": TEMPLATE}],
    }
    row.update(extra)
    return row


# -- the marker -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "marked"),
    [
        ({}, True),
        ({"user_id": "someone-else"}, False),
        ({"purpose": PURPOSE + " "}, False),
        ({"purpose": "HA failover regression, rerun"}, False),
        ({"dynamic_requests": []}, False),
        ({"dynamic_requests": None}, False),
        ({"dynamic_requests": [{"template_id": "another-template"}]}, False),
        (
            {"dynamic_requests": [{"template_id": TEMPLATE}, {"template_id": "another-template"}]},
            False,
        ),
        ({"dynamic_requests": [{"template_id": TEMPLATE}, {"template_id": TEMPLATE}]}, True),
    ],
    ids=[
        "the sample",
        "another owner",
        "purpose with a trailing space",
        "another purpose",
        "no dynamic request",
        "dynamic requests null",
        "another template",
        "one foreign template among ours",
        "two of ours",
    ],
)
def test_the_marker_needs_owner_purpose_and_only_our_template(change, marked):
    assert is_marked(_row("r", **change), OWNER, TEMPLATE) is marked


# -- the time rule ----------------------------------------------------------------------


def test_no_reservation_means_book_one():
    plan = plan_detail_reservation([], OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release, plan.cancel, plan.create) == (None, (), (), True)


@pytest.mark.parametrize(
    ("later", "reused"),
    [
        (timedelta(0), True),
        (timedelta(days=1), True),
        (timedelta(days=6), True),
        (timedelta(days=6, microseconds=1), False),
        (timedelta(days=6, hours=12), False),
    ],
    ids=["same run", "a day later", "exactly one day left", "just under a day left", "day 6.5"],
)
def test_reuse_while_a_day_or_more_is_left_else_release_and_book(later, reused):
    row = _row("r")
    plan = plan_detail_reservation([row], OWNER, TEMPLATE, T0 + later)
    if reused:
        assert (plan.reuse, plan.release, plan.create) == (row, (), False)
    else:
        assert (plan.reuse, plan.release, plan.create) == (None, (row,), True)
    assert plan.cancel == ()


@pytest.mark.parametrize("status", ["PENDING", "PENDING_PROVISION"])
def test_a_booking_left_unfinished_is_cancelled_and_replaced(status):
    row = _row("r", status=status)
    plan = plan_detail_reservation([row], OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release, plan.cancel, plan.create) == (None, (), (row,), True)


@pytest.mark.parametrize("status", ["COMPLETED", "CANCELLED", "FAILED"])
def test_ended_rows_are_left_alone(status):
    plan = plan_detail_reservation([_row("r", status=status)], OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release, plan.cancel, plan.create) == (None, (), (), True)


def test_of_several_usable_the_newest_start_is_kept_and_the_rest_released():
    old = _row("a", start=T0 - timedelta(days=2))
    new = _row("b", start=T0 - timedelta(days=1))
    stale = _row("c", status="PENDING_PROVISION")
    plan = plan_detail_reservation([old, stale, new], OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release, plan.cancel) == (new, (old,), (stale,))


def test_the_newest_start_wins_even_with_the_smaller_id():
    old = _row("b", start=T0 - timedelta(days=2))
    new = _row("a", start=T0 - timedelta(days=1))
    plan = plan_detail_reservation([old, new], OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release) == (new, (old,))


def _device(name: str, status: str = "AVAILABLE", kind: str = "PHYSICAL") -> dict:
    return {"id": name, "name": name, "status": status, "topology_type": kind}


def test_pick_devices_takes_the_first_available_physical_ones_by_name():
    devices = [
        _device("LAB-SW - c"),
        _device("LAB-FW - c"),
        _device("AAA-FW - cloud firewall", kind="CLOUD"),
        _device("LAB-FW - a", status="RESERVED"),
        _device("LAB-SW - a"),
        _device("LAB-FW - b"),
        _device("LAB-SW - b"),
        _device("LAB-FW - d"),
        _device("LAB-RTR - a"),
    ]
    assert manual.pick_devices(devices) == ["LAB-FW - b", "LAB-FW - c", "LAB-SW - a", "LAB-SW - b"]


def test_a_device_without_a_topology_type_counts_as_physical():
    devices = [{"id": n, "name": n, "status": "AVAILABLE"} for n in ("X-FW - 1", "X-FW - 2")]
    devices += [_device("X-SW - 1"), _device("X-SW - 2")]
    assert manual.pick_devices(devices) == ["X-FW - 1", "X-FW - 2", "X-SW - 1", "X-SW - 2"]


def test_an_account_signs_in_once_per_run():
    calls: list[str] = []

    def connect(username: str) -> httpx.Client:
        calls.append(username)
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))

    story = Story(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))), connect
    )
    first = story.account("user2")
    assert story.account("user2") is first
    story.account("user3")
    assert calls == ["user2", "user3"]


def test_rows_the_marker_does_not_name_are_never_planned():
    foreign = [
        _row("other-owner", user_id="someone-else", days=0.1),
        _row("other-purpose", purpose="Spine-leaf burn-in", days=0.1),
        _row("no-dynamic", dynamic_requests=[], days=0.1),
        _row("other-template", dynamic_requests=[{"template_id": "x"}], status="PENDING"),
    ]
    plan = plan_detail_reservation(foreign, OWNER, TEMPLATE, T0)
    assert (plan.reuse, plan.release, plan.cancel, plan.create) == (None, (), (), True)


# -- the subcommand against the fake stack ---------------------------------------------


# The piece this module pins; the story's later pieces are pinned in
# test_seed_manual_story.py.
DETAIL_ONLY = ("manual", "--only", "reservation-detail")


@pytest.fixture(scope="module")
def seeded() -> FakeStack:
    stack = FakeStack()
    with pytest.MonkeyPatch.context() as patch:
        code, _out, err = _main(stack, patch)
    assert (code, err) == (0, "")
    return stack


def _run(stack: FakeStack, monkeypatch, at: datetime = T0, argv=DETAIL_ONLY):
    monkeypatch.setattr(manual, "utc_now", lambda: at)
    monkeypatch.setattr(manual, "_sleep", lambda seconds: None)
    return _main(stack, monkeypatch, list(argv))


def _samples(stack: FakeStack) -> list[dict]:
    return stack.reservations_with_purpose(PURPOSE)


def _usable_active(stack: FakeStack, at: datetime) -> list[dict]:
    return [
        r
        for r in _samples(stack)
        if r["status"] == "ACTIVE"
        and manual.parse_time(r["end_time"]) - at >= manual.REUSE_MIN_REMAINING
    ]


def _summary(out: str) -> str:
    return out.strip().splitlines()[-1].strip()


def test_a_fresh_run_books_the_sample_complete(seeded, monkeypatch):
    stack = seeded.clone()
    code, out, err = _run(stack, monkeypatch)
    assert (code, err) == (0, "")
    (sample,) = _samples(stack)
    user2 = stack.users["user2"]
    template = stack.templates[manual.DYNAMIC_TEMPLATE_NAME]
    assert sample["user_id"] == user2["id"]
    assert sample["status"] == "ACTIVE"
    assert (sample["purpose_category"], sample["long_running_note"]) == (CATEGORY, NOTE)
    assert [d["template_id"] for d in sample["dynamic_requests"]] == [template["id"]] * 2
    assert manual.parse_time(sample["start_time"]) == T0
    assert manual.parse_time(sample["end_time"]) == T0 + manual.WINDOW
    # Four booked devices plus the two instances the provisioning attached.
    assert len(sample["device_ids"]) == 6
    booked = [stack.devices[d]["name"] for d in sample["device_ids"][:4]]
    assert [name.split(" - ")[0][-2:] for name in booked] == ["FW", "FW", "SW", "SW"]
    hypervisor = stack.hypervisors[manual.HYPERVISOR_NAME]
    assert template["hypervisor_id"] == hypervisor["id"]
    assert hypervisor["device_group_id"] == stack.device_groups["Lab Bravo"]["id"]
    assert hypervisor["secret_id"] == stack.secrets[manual.HV_LOGIN_NAME]["id"]
    assert _summary(out).startswith(
        f"reservation-detail: created reservation {sample['id'][:8]} for user2: ACTIVE, "
        "6 devices, 2 dynamic requests, ends "
    )


SIGN_IN = ("POST", "/auth/login")


def _writes(stack: FakeStack) -> list[tuple[str, str]]:
    """Every request the run sent that is not a read or a sign-in, in order."""
    return [r for r in stack.requests if r[0] != "GET" and r != SIGN_IN]


def _count_sign_ins(stack: FakeStack, username: str) -> list[int]:
    email = stack.users[username]["email"].encode()
    seen = [0]

    def count(request: httpx.Request):
        if request.url.path.endswith("/auth/login") and email in request.content:
            seen[0] += 1
        return None

    stack.on_request = count
    return seen


def test_a_first_run_sends_exactly_the_creates_it_needs(seeded, monkeypatch):
    stack = seeded.clone()
    stack.requests.clear()
    user2_sign_ins = _count_sign_ins(stack, "user2")
    assert _run(stack, monkeypatch)[0] == 0
    (sample,) = _samples(stack)
    assert _writes(stack) == [
        ("POST", "/inventory/drivers"),
        ("POST", "/secrets/secrets"),
        ("POST", "/inventory/hypervisors"),
        ("POST", "/inventory/templates"),
        ("POST", "/reservations/"),
        ("PUT", f"/reservations/{sample['id']}/long-running"),
    ]
    # The superadmin and user2, once each.
    assert stack.requests.count(SIGN_IN) == 2
    assert user2_sign_ins == [1]


def test_a_run_a_day_later_reuses_and_sends_no_write(seeded, monkeypatch):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (first,) = _samples(stack)
    stack.requests.clear()
    user2_sign_ins = _count_sign_ins(stack, "user2")
    later = T0 + timedelta(days=1)
    code, out, err = _run(stack, monkeypatch, at=later)
    assert (code, err) == (0, "")
    assert _samples(stack) == [first] and first["status"] == "ACTIVE"
    assert _writes(stack) == []
    assert stack.requests.count(SIGN_IN) == 2
    assert user2_sign_ins == [1]
    for line in (
        "Exists driver: Manual Sample Hypervisor Driver",
        "Exists hypervisor login: manual-sample-hypervisor-login",
        "Exists hypervisor: Manual sample hypervisor",
        "Exists dynamic template: client-vm",
    ):
        assert line in out, line
    assert _summary(out).startswith(f"reservation-detail: reused reservation {first['id'][:8]} ")
    assert [r["id"] for r in _usable_active(stack, later)] == [first["id"]]


def test_a_reuse_that_ends_a_stale_booking_says_so(seeded, monkeypatch):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (first,) = _samples(stack)
    stale = dict(first, id=stack.new_id(), status="PENDING_PROVISION")
    stack.reservations[stale["id"]] = stale
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1))
    assert (code, err) == (0, "")
    assert stale["status"] == "CANCELLED" and first["status"] == "ACTIVE"
    assert _summary(out) == (
        f"reservation-detail: reused reservation {first['id'][:8]} for user2: ACTIVE, "
        f"6 devices, 2 dynamic requests, ends {first['end_time']}, ended 1 earlier"
    )


def test_a_run_near_the_end_releases_the_old_sample_and_books_a_new_one(seeded, monkeypatch):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (first,) = _samples(stack)
    later = T0 + timedelta(days=6, hours=12)
    code, out, err = _run(stack, monkeypatch, at=later)
    assert (code, err) == (0, "")
    assert first["status"] == "COMPLETED"
    (second,) = _usable_active(stack, later)
    assert second["id"] != first["id"]
    assert manual.parse_time(second["end_time"]) == later + manual.WINDOW
    assert f"Released reservation {first['id'][:8]} (ends within 1 day)" in out
    assert _summary(out).startswith(f"reservation-detail: replaced reservation {second['id'][:8]} ")


def test_a_replace_touches_no_reservation_the_marker_does_not_name(seeded, monkeypatch):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (first,) = _samples(stack)
    user2 = stack.users["user2"]["id"]
    near = (T0 + timedelta(hours=1)).isoformat()
    lookalikes = {
        # user2's own, same purpose, booked by hand without the sample template
        "hand-made": dict(first, id=stack.new_id(), dynamic_requests=[], end_time=near),
        # user2's own, the sample template, another purpose
        "other-purpose": dict(
            first, id=stack.new_id(), purpose="Spine-leaf burn-in", end_time=near
        ),
        # user2's own, same purpose, a template of someone else's
        "other-template": dict(
            first,
            id=stack.new_id(),
            status="PENDING",
            dynamic_requests=[{"id": "x", "template_id": stack.new_id()}],
        ),
        # another account's exact copy of the sample
        "other-owner": dict(
            first, id=stack.new_id(), user_id=stack.users["user3"]["id"], end_time=near
        ),
    }
    stack.reservations.update({r["id"]: r for r in lookalikes.values()})
    before = {name: dict(r) for name, r in lookalikes.items()}
    code, _out, err = _run(stack, monkeypatch, at=T0 + timedelta(days=6, hours=12))
    assert (code, err) == (0, "")
    assert first["status"] == "COMPLETED"
    assert {name: stack.reservations[r["id"]] for name, r in lookalikes.items()} == before
    assert user2 == first["user_id"]


def test_a_booking_a_stopped_run_left_is_cancelled_and_replaced(seeded, monkeypatch):
    stack = seeded.clone()
    stack.provision_outcome = "PENDING_PROVISION"
    code, _out, err = _run(stack, monkeypatch)
    (stuck,) = _samples(stack)
    assert code == 1
    assert err == (
        f"seed-manual refused: reservation {stuck['id'][:8]} is still PENDING_PROVISION after "
        "180 s; the next run cancels it and books again\n"
    )
    stack.provision_outcome = "ACTIVE"
    code, out, err = _run(stack, monkeypatch)
    assert (code, err) == (0, "")
    assert stuck["status"] == "CANCELLED"
    assert (
        f"Cancelled reservation {stuck['id'][:8]} (left PENDING_PROVISION by an earlier run)" in out
    )
    assert len(_usable_active(stack, T0)) == 1
    assert _summary(out).startswith("reservation-detail: replaced reservation ")


def test_the_wait_for_provisioning_polls_until_its_deadline(seeded, monkeypatch):
    stack = seeded.clone()
    stack.provision_outcome = "PENDING_PROVISION"
    slept: list[float] = []
    monkeypatch.setattr(manual, "utc_now", lambda: T0)
    monkeypatch.setattr(manual, "_sleep", slept.append)
    assert _main(stack, monkeypatch, list(DETAIL_ONLY))[0] == 1
    polls = manual.PROVISION_WAIT_SECONDS // manual.POLL_SECONDS
    assert slept == [manual.POLL_SECONDS] * polls
    assert stack.requests.count(("GET", f"/reservations/{_samples(stack)[0]['id']}")) == polls


@pytest.mark.parametrize(
    "damage",
    [{"long_running_note": "another note"}, {"long_running_declared_at": None}],
    ids=["only the note changed", "only the declaration cleared"],
)
def test_a_repair_declares_again_when_either_half_of_the_declaration_differs(
    seeded, monkeypatch, damage
):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (sample,) = _samples(stack)
    sample.update(damage)
    stack.requests.clear()
    code, out, _err = _run(stack, monkeypatch)
    assert code == 0
    assert sample["long_running_note"] == NOTE and sample["long_running_declared_at"]
    assert "Declared the long-running test" in out
    assert _writes(stack) == [("PUT", f"/reservations/{sample['id']}/long-running")]


def test_a_repair_sets_the_category_and_the_declaration_back(seeded, monkeypatch):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    (sample,) = _samples(stack)
    sample.update(purpose_category="other", long_running_declared_at=None, long_running_note=None)
    code, out, _err = _run(stack, monkeypatch)
    assert code == 0
    assert (sample["purpose_category"], sample["long_running_note"]) == (CATEGORY, NOTE)
    assert "Set the purpose category to qa_regression" in out
    assert "Declared the long-running test" in out


# -- refusals, word for word ------------------------------------------------------------


def _refusal(stack: FakeStack, monkeypatch) -> str:
    code, _out, err = _run(stack, monkeypatch)
    assert code == 1
    assert err.count("\n") == 1 and err.startswith("seed-manual refused: ")
    return err.removeprefix("seed-manual refused: ").rstrip("\n")


def test_an_unseeded_stack_is_refused_before_anything_is_written(monkeypatch):
    stack = FakeStack()
    assert _refusal(stack, monkeypatch) == (
        "the stack is not seeded: it has no device group 'Lab Bravo'; run `make seed` first"
    )
    assert [r for r in stack.requests if r[0] != "GET" and r[1] != "/auth/login"] == []


def test_a_refused_sign_in_as_user2_is_refused_plainly(seeded, monkeypatch):
    stack = seeded.clone()
    email = stack.users["user2"]["email"]

    def refuse_user2(request: httpx.Request):
        if request.url.path.endswith("/auth/login") and email.encode() in request.content:
            return httpx.Response(401, json={"detail": "Invalid credentials"})
        return None

    stack.on_request = refuse_user2
    assert _refusal(stack, monkeypatch) == (
        "user2 could not sign in (POST /api/auth/login answered 401); is the stack seeded? "
        "Run `make seed` first"
    )
    assert _samples(stack) == []


def test_a_failed_provisioning_is_refused(seeded, monkeypatch):
    stack = seeded.clone()
    stack.provision_outcome = "FAILED"
    message = _refusal(stack, monkeypatch)
    (failed,) = _samples(stack)
    assert message == (
        f"reservation {failed['id'][:8]} ended FAILED instead of turning ACTIVE; its dynamic "
        "instances were not provisioned (see the execution service's log)"
    )


VALIDATION_ERRORS = [
    {"loc": ["body", "start_time"], "msg": "SECRET-TEXT start in the past", "type": "x"},
    {"loc": ["body", "dynamic_requests", 0, "template_id"], "msg": "SECRET-TEXT", "type": "x"},
    {"loc": ["body", "start_time"], "msg": "again", "type": "x"},
    {"loc": ["body", "driver_said_SECRET"], "msg": "SECRET-TEXT", "type": "x"},
    {"loc": "not a list", "msg": "SECRET-TEXT"},
    "SECRET-TEXT",
]


@pytest.mark.parametrize(
    ("status", "detail", "sentence"),
    [
        (
            409,
            "SECRET-TEXT conflict",
            "a chosen device may be booked by someone else within the next 7 days",
        ),
        (
            422,
            VALIDATION_ERRORS,
            "the stack found the request invalid in start_time, dynamic_requests: the start "
            "time may be behind the stack's clock, or the purpose category 'qa_regression' "
            "may be missing from its taxonomy",
        ),
        (
            422,
            "SECRET-TEXT unknown purpose category",
            "the stack found the request invalid: the start time may be behind the stack's "
            "clock, or the purpose category 'qa_regression' may be missing from its taxonomy",
        ),
        (503, "SECRET-TEXT", "see the reservations service's log"),
        (403, "SECRET-TEXT", "see the reservations service's log"),
    ],
    ids=["409 conflict", "422 field errors", "422 sentence", "503", "403"],
)
def test_a_refused_booking_is_refused_by_its_status(seeded, monkeypatch, status, detail, sentence):
    stack = seeded.clone()

    def refuse(request: httpx.Request):
        if request.method == "POST" and request.url.path.endswith("/reservations/"):
            return httpx.Response(status, json={"detail": detail})
        return None

    stack.on_request = refuse
    message = _refusal(stack, monkeypatch)
    assert message == (
        f"booking the sample reservation was refused (POST /api/reservations/ answered "
        f"{status}); {sentence}"
    )
    assert "SECRET" not in message


def test_a_422_that_is_not_json_names_no_field():
    request = httpx.Request("POST", "https://h/api/reservations/")
    response = httpx.Response(422, text="<html>proxy page</html>", request=request)
    assert manual.invalid_fields(response, {"start_time": 1}) == []


def test_too_few_available_devices_is_refused(seeded, monkeypatch):
    stack = seeded.clone()
    firewalls = sorted(
        (d for d in stack.devices.values() if "-FW - " in d["name"]), key=lambda d: d["name"]
    )
    for device in firewalls[1:]:
        device["status"] = "RESERVED"
    assert _refusal(stack, monkeypatch) == (
        "user2 can see 1 AVAILABLE firewall(s) and the sample needs 2; is the stack seeded, "
        "or are they all reserved?"
    )
    assert _samples(stack) == []


def test_a_client_vm_template_that_is_not_ours_is_never_booked(seeded, monkeypatch):
    stack = seeded.clone()
    foreign = {
        "id": stack.new_id(),
        "name": "client-vm",
        "template_type": "dynamic",
        "hypervisor_id": stack.new_id(),
        "icon": None,
    }
    stack.templates["client-vm"] = dict(foreign)
    assert _refusal(stack, monkeypatch) == (
        "a template named 'client-vm' exists and is not a dynamic template on "
        "'Manual sample hypervisor'; seed-manual books only a template it created, so rename "
        "or remove that template"
    )
    # Refused before the icon fill: a null icon on someone else's template stays null.
    assert stack.templates["client-vm"] == foreign
    assert _samples(stack) == []


@pytest.mark.parametrize(
    "change", [{"enabled": False}, {"device_group_id": "elsewhere"}], ids=["disabled", "group"]
)
def test_an_unusable_sample_hypervisor_is_refused_not_changed(seeded, monkeypatch, change):
    stack = seeded.clone()
    assert _run(stack, monkeypatch)[0] == 0
    hypervisor = stack.hypervisors["Manual sample hypervisor"]
    hypervisor.update(change)
    before = dict(hypervisor)
    assert _refusal(stack, monkeypatch) == (
        "the hypervisor 'Manual sample hypervisor' is disabled or not in 'Lab Bravo', so user2 "
        "cannot book its templates; enable it and set its device group, or remove it and run "
        "again"
    )
    assert stack.hypervisors["Manual sample hypervisor"] == before


def test_an_unknown_piece_is_refused_before_anything_is_sent():
    def no_account(username):  # pragma: no cover - must not be called
        raise AssertionError(username)

    story = Story(httpx.Client(transport=httpx.MockTransport(no_account)), no_account)
    with pytest.raises(ManualSeedRefused) as info:
        run_story(story, only=["reservation-detail", "calendar"])
    assert str(info.value) == (
        "no piece named calendar; the pieces are accounts-and-prefs, device-plans, fork-story, "
        "held-port, notifications, purpose-queue, reservation-detail, reservation-variety, "
        "sample-gear, story-topologies"
    )


SPEC_DIR = Path(__file__).resolve().parents[2] / "scripts" / "manual_shot_specs"


@pytest.mark.parametrize("piece", manual.STORY, ids=[p.name for p in manual.STORY])
def test_every_figure_a_piece_names_has_a_spec(piece):
    # The run prints these ids; one with no spec misleads whoever reads the log.
    for figure in piece.figures:
        page, _, name = figure.partition("/")
        found = (
            list((SPEC_DIR / page).glob("*.toml"))
            if name == "*"
            else [SPEC_DIR / page / f"{name}.toml"]
        )
        assert found and all(f.is_file() for f in found), figure


def test_the_two_pieces_likeliest_to_stop_run_last():
    """device-plans stops on every stack without the scripted AI mock, so it skips no piece
    there; held-port, with the most ways to stop, skips only that one."""
    assert [piece.name for piece in manual.STORY[-2:]] == ["held-port", "device-plans"]


def test_the_cli_offers_each_piece_by_name():
    parser = cli.build_parser()
    assert parser.parse_args(["manual", "--only", "reservation-detail"]).only == [
        "reservation-detail"
    ]
    assert parser.parse_args(["manual", "--only", "notifications"]).only == ["notifications"]
    with pytest.raises(SystemExit):
        parser.parse_args(["manual", "--only", "calendar"])
