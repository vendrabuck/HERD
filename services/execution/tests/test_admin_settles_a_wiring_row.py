"""An admin settles by hand one wiring row of an ended reservation that no channel drives
(issues #2177 and #2191, WIRE-RETRY-27 to WIRE-RETRY-30, WIRE-STATUS-14).

Every test runs beside reservation E, whose rows and allocations a settle would also take
and which must stay as they are. The stage, and the three kinds of row, are in
_settle_stage.py, which the live-Postgres suite runs too.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.schemas.wiring_settle import WiringRowSettleRequest
from app.services import nats_consumer, wiring_settle
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    record_l2_membership_active,
)
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_settle import (
    ALREADY_RELEASED,
    CHANGED,
    CHECK_FAILED_ACTION,
    CLAIMED,
    CUT_MARK,
    NOT_ENDED,
    NOT_FAILED,
    NOT_FOUND,
    SETTLE_MODELS,
    SETTLED_ACTION,
    SETTLED_BY_HAND_PREFIX,
    SETTLED_TEXT_MAX_LENGTH,
    SettleRefused,
    settle_token,
    settled_text,
)
from herd_common.logging import JSONFormatter
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2, P3
from tests._raised_apply_stage import V_VLAN as landed_on
from tests._raised_apply_stage import RaisedApplyStage
from tests._settle_stage import KINDS, OLD, REASON, SettleStage, auth

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)
VLAN, V_VLAN = 300, 301
NIL = uuid.UUID(int=0)
LAYERS = list(SETTLE_MODELS)
FAR = datetime(2999, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
async def stage():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    staged = SettleStage(TestSessionLocal, VLAN)
    await staged.seed_n1()
    await staged.seed_foreign()
    yield staged
    assert await staged.foreign() == staged.foreign_before
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _columns(stage, layer, row_id) -> tuple:
    row = await stage.read(layer, row_id)
    return tuple(str(getattr(row, c.key)) for c in type(row).__table__.c)


# --- the rows no channel drives get an ending ---


@pytest.mark.parametrize("kind", KINDS)
async def test_an_l2_row_no_channel_drives_is_settled_and_its_number_freed(stage, kind):
    rid, intended = await KINDS[kind](stage)
    await stage.drive_every_channel()
    assert await stage.row(rid) == ("FAILED", intended, stage.n1)
    await stage.check(held=True)
    assert await stage.unsettled() == {"l1": 0, "l2": 1, "l2_allocation": 1, "l3": 0}

    resp = await stage.settle("l2", rid)

    assert await stage.row(rid) == ("RELEASED", "RELEASED", stage.n1)
    await stage.check(held=False)
    assert sum((await stage.unsettled()).values()) == 0
    assert resp.status_code == 200, resp.text
    assert (resp.json()["outcome"], resp.json()["allocation_check"]) == ("settled", "done")
    assert stage.driven == [("delete_vlan", None, VLAN)]


@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
@pytest.mark.parametrize("layer", ["l1", "l3"])
async def test_an_l1_or_l3_row_is_settled_with_no_allocation_check(stage, layer, intended):
    await stage.end()
    rid = await stage.layer_row(layer, intended=intended)
    n1_before = await stage.n1_status()
    await stage.drive_every_channel()
    assert (await stage.unsettled())[layer] == 1

    resp = await stage.settle(layer, rid)

    row = await stage.read(layer, rid)
    assert (row.status, row.intended) == ("RELEASED", "RELEASED")
    assert (await stage.unsettled())[layer] == 0
    assert resp.json() == {
        "reservation_id": stage.a,
        "layer": layer,
        "id": str(rid),
        "status": "RELEASED",
        "outcome": "settled",
        "allocation_check": "not_applicable",
        "allocations": [],
    }
    assert stage.driven == [] and await stage.n1_status() == n1_before


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_row_records_who_settled_it_why_and_what_it_was(stage, layer):
    await stage.end()
    rid = await stage.layer_row(layer, claimed_until=OLD)
    before = await stage.read(layer, rid)
    await stage.settle(layer, rid, reason=f"  {REASON} ")
    row = await stage.read(layer, rid)
    assert row.last_error == (
        f"settled by an admin, HERD drove no removal; user {stage.admin}; reason: {REASON}; "
        f"it was a removal that was owed; last error: {before.last_error}"
    )
    assert row.attempts == 3 and row.claimed_until is None and row.released_at is not None


def test_only_the_earlier_error_is_cut():
    user, reason = uuid.uuid4(), "r" * 500
    whole = settled_text(reason, user, "ACTIVE", "boom")
    assert whole.endswith("; it was a build that was not confirmed; last error: boom")
    head = whole.removesuffix("boom")
    for size, cut in ((SETTLED_TEXT_MAX_LENGTH - len(head), False), (9000, True)):
        text = settled_text(reason, user, "ACTIVE", "e" * size)
        assert len(text) == SETTLED_TEXT_MAX_LENGTH and text.startswith(head)
        assert text.endswith(CUT_MARK) is cut
    assert settled_text(reason, user, "ACTIVE", None).endswith("not confirmed")


async def test_the_reason_reaches_no_log_line_and_the_admin_s_id_does(stage, caplog):
    caplog.set_level(logging.DEBUG)
    await stage.end()
    rid = await stage.layer_row("l2")
    await stage.settle("l2", rid)
    # Not the database driver's own DEBUG lines, which carry every bound value.
    service = [r for r in caplog.records if r.name.startswith(("app.", "herd."))]
    lines = [JSONFormatter("execution").format(r) for r in service]
    assert lines and not [line for line in lines if REASON in line]
    (record,) = [r for r in caplog.records if getattr(r, "action", "") == SETTLED_ACTION]
    assert (record.actor_id, record.row_id, record.layer) == (stage.admin, str(rid), "l2")


# --- refusals: nothing is written ---


async def _not_ended(stage, layer, rid):
    async with stage.sessions() as s:
        await s.execute(
            update(ReservationWiringState)
            .where(ReservationWiringState.reservation_id == uuid.UUID(stage.a))
            .values(frozen=False)
        )
        await s.commit()


async def _no_state(stage, layer, rid):
    async with stage.sessions() as s:
        await s.delete(await s.get(ReservationWiringState, uuid.UUID(stage.a)))
        await s.commit()


def _written(**values):
    async def _write(stage, layer, rid):
        await stage.write(layer, rid, **values)

    return _write


REFUSALS = {
    "not_ended": (_not_ended, NOT_ENDED),
    "no_wiring_state": (_no_state, NOT_ENDED),
    "active": (_written(status="ACTIVE"), NOT_FAILED),
    "released_by_herd": (_written(status="RELEASED", last_error=None), ALREADY_RELEASED),
    "released_with_a_reason": (_written(status="RELEASED"), ALREADY_RELEASED),
    "claimed": (
        _written(claimed_until=FAR),
        CLAIMED,
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
@pytest.mark.parametrize("layer", LAYERS)
async def test_a_row_that_may_not_be_settled_is_refused_and_left_as_it_is(stage, layer, case):
    await stage.end()
    rid = await stage.layer_row(layer)
    stage_it, detail = REFUSALS[case]
    await stage_it(stage, layer, rid)
    before = await _columns(stage, layer, rid)
    # The row's own token, so that only the case under test can refuse it.
    token = settle_token(layer, await stage.read(layer, rid))
    resp = await stage.settle(layer, rid, token=token)
    assert (resp.status_code, resp.json()["detail"]) == (409, detail)
    assert await _columns(stage, layer, rid) == before
    assert await stage.n1_status() == "ACTIVE" and stage.driven == []


@pytest.mark.parametrize("layer", LAYERS)
async def test_a_row_of_another_layer_or_reservation_or_none_is_not_found(stage, layer):
    await stage.end()
    rid = await stage.layer_row(layer)
    other_layer = LAYERS[(LAYERS.index(layer) + 1) % 3]
    async with stage.sessions() as s:
        model = SETTLE_MODELS[layer]
        foreign = await s.scalar(select(model.id).where(model.reservation_id == uuid.UUID(stage.e)))
    token = await stage.token(rid)
    for asked_layer, row_id in ((other_layer, rid), (layer, uuid.uuid4()), (layer, foreign)):
        resp = await stage.settle(asked_layer, row_id, token=token)
        assert (resp.status_code, resp.json()["detail"]) == (404, NOT_FOUND)
    assert (await stage.read(layer, rid)).status == "FAILED"


CHANGES = {
    "shared": {"intended": "ACTIVE", "attempts": 4, "last_error": "another"},
    "l1": {"switch_device_id": uuid.uuid4(), "port_a": "x", "port_b": "x"}
    | {"physical_connection_id": uuid.uuid4()},
    "l2": {"switch_device_id": uuid.uuid4(), "port": "x", "vlan_assignment_id": uuid.uuid4()},
    "l3": {"device_id": uuid.uuid4(), "routes": [{"destination": "10.1.0.0/24"}]},
}
CHANGED_FIELDS = [
    (layer, name) for layer in LAYERS for name in (*CHANGES["shared"], *CHANGES[layer])
]


@pytest.mark.parametrize(("layer", "field"), CHANGED_FIELDS)
async def test_a_row_that_changed_since_it_was_read_is_refused(stage, layer, field):
    await stage.end()
    rid = await stage.layer_row(layer)
    read = await stage.token(rid)
    await stage.write(layer, rid, **{field: (CHANGES["shared"] | CHANGES[layer])[field]})
    before = await _columns(stage, layer, rid)
    resp = await stage.settle(layer, rid, token=read)
    assert (resp.status_code, resp.json()["detail"]) == (409, CHANGED)
    assert await _columns(stage, layer, rid) == before


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_token_covers_every_column_but_the_ones_no_check_depends_on(stage, layer):
    """A column added to a ledger must be put in the token or named here."""
    await stage.end()
    covered = {*wiring_settle._SHARED_FACTS, *wiring_settle._LAYER_FACTS[layer]}
    columns = {c.key for c in SETTLE_MODELS[layer].__table__.c}
    assert columns - covered == {"created_at", "released_at", "claimed_until"}
    token = await stage.token(await stage.layer_row(layer))
    assert len(token) == 64 and int(token, 16)


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_token_is_a_keyed_digest_of_the_row_s_facts(stage, layer):
    """HMAC-SHA256 under the service's key, with the purpose label first."""
    rid = await stage.layer_row(layer)
    row = await stage.read(layer, rid)
    names = (*wiring_settle._SHARED_FACTS, *wiring_settle._LAYER_FACTS[layer])
    facts = {"layer": layer} | {name: getattr(row, name) for name in names}
    canonical = json.dumps(facts, sort_keys=True, default=str).encode()
    message = b"wiring-settle-token:" + canonical
    key = settings.secret_key.encode()
    token = await stage.token(rid)
    assert token == hmac.new(key, message, hashlib.sha256).hexdigest()
    assert token != hmac.new(key, canonical, hashlib.sha256).hexdigest()
    assert token not in {hashlib.sha256(text).hexdigest() for text in (canonical, message)}


async def test_two_rows_that_differ_only_in_their_routes_have_different_tokens(stage):
    """One row read twice, its routes replaced in between."""
    rid = await stage.layer_row("l3")
    first = (await stage.status_rows())[str(rid)]
    await stage.write("l3", rid, routes=[{"destination": "10.9.0.0/24", "next_hop": "10.0.0.1"}])
    second = (await stage.status_rows())[str(rid)]
    assert first.pop("settle_token") != second.pop("settle_token")
    assert first == second


async def test_a_token_made_under_another_key_is_refused_as_changed(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    before = await _columns(stage, "l2", rid)
    with patch.object(settings, "secret_key", "k" * 40):
        earlier = await stage.token(rid)
    resp = await stage.settle("l2", rid, token=earlier)
    assert (resp.status_code, resp.json()["detail"]) == (409, CHANGED)
    assert await _columns(stage, "l2", rid) == before
    assert (await stage.settle("l2", rid)).status_code == 200


@pytest.mark.parametrize("case", ["zeros", "not_ascii", "last_digit", "first_digit"])
async def test_a_token_that_is_no_digest_of_the_row_is_refused_as_changed(stage, case):
    await stage.end()
    rid = await stage.layer_row("l2")
    own = await stage.token(rid)
    token = {
        "zeros": "0" * 64,
        "not_ascii": "\u00e9" * 64,
        "last_digit": own[:-1] + ("0" if own[-1] != "0" else "1"),
        "first_digit": ("0" if own[0] != "0" else "1") + own[1:],
    }[case]
    resp = await stage.settle("l2", rid, token=token)
    assert (resp.status_code, resp.json()["detail"]) == (409, CHANGED)
    assert (await stage.read("l2", rid)).status == "FAILED"


STALE = {
    "status": {"status": "ACTIVE"},
    "intended": {"intended": "ACTIVE"},
    "attempts": {"attempts": 9},
    "last_error": {"last_error": None},
    "allocation": {"vlan_assignment_id": NIL},
    "claim": {"claimed_until": FAR},
}


@pytest.mark.parametrize("change", [*STALE, "freeze"])
async def test_the_write_itself_refuses_a_row_changed_after_it_was_judged(stage, change):
    await stage.end()
    rid = await stage.layer_row("l2")
    judged = await stage.read("l2", rid)
    if change == "freeze":
        await _no_state(stage, "l2", rid)
    else:
        await stage.write("l2", rid, **STALE[change])
    before = await _columns(stage, "l2", rid)
    async with stage.sessions() as db:
        with pytest.raises(SettleRefused) as refused:
            await wiring_settle._write_settled(db, L2PortAssignment, judged, "text")
    assert (refused.value.status_code, refused.value.detail) == (409, CHANGED)
    assert await _columns(stage, "l2", rid) == before


@pytest.mark.parametrize(
    ("headers", "status", "detail"),
    [
        ({}, 401, "Not authenticated"),
        (auth("user"), 403, "Admin or superadmin role required"),
    ],
)
async def test_only_an_admin_settles(stage, headers, status, detail):
    await stage.end()
    rid = await stage.layer_row("l2")
    resp = await stage.settle("l2", rid, headers=headers)
    assert (resp.status_code, resp.json()["detail"]) == (status, detail)
    assert (await stage.read("l2", rid)).status == "FAILED"


@pytest.mark.parametrize(
    "body",
    [
        {"reason": ""},
        {"reason": "   "},
        {"reason": "r" * 501},
        {"reason": "a\x00b"},
        {"reason": "a\nb"},
        {"reason": "a\u2028b"},
        {"reason": "a\u2029b"},
        {"settle_token": "short"},
        {"settle_token": "0" * 65},
        {"checked_vlan_ids": [4095]},
        {"checked_vlan_ids": [True]},
        {"checked_vlan_ids": ["300"]},
        {"checked_vlan_ids": [300.0]},
        {"checked_vlan_ids": [0]},
        {"checked_vlan_ids": [5] * 101},
    ],
    ids=str,
)
async def test_a_body_outside_the_bounds_is_422(stage, body):
    await stage.end()
    rid = await stage.layer_row("l2")
    resp = await stage.settle("l2", rid, **{"token": None, **body})
    assert resp.status_code == 422, resp.text
    assert (await stage.read("l2", rid)).status == "FAILED"


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "r" * 500},
        {"reason": "a \u202e b"},
        {"checked_vlan_ids": [1, 4094]},
        {"checked_vlan_ids": [5] * 100},
    ],
    ids=str,
)
async def test_a_body_at_its_bounds_is_accepted(stage, body):
    """The longest reason, a format character, the lowest and highest numbers, and the most
    numbers, repeated ones included."""
    await stage.end()
    rid = await stage.layer_row("l2")
    resp = await stage.settle("l2", rid, **body)
    assert resp.status_code == 200, resp.text
    assert body.get("reason", REASON) in (await stage.read("l2", rid)).last_error


async def test_a_token_whose_subject_is_no_user_id_is_401(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    resp = await stage.settle("l2", rid, headers=auth(user="not-an-id"))
    assert (resp.status_code, resp.json()["detail"]) == (401, "Invalid subject in token")
    assert (await stage.read("l2", rid)).status == "FAILED"


@pytest.mark.parametrize("layer", ["l1", "l3"])
async def test_checked_numbers_have_no_effect_on_l1_and_l3(stage, layer):
    """N1 has no row, so an L2 settle that sent its number would release it."""
    await stage.end()
    rid = await stage.layer_row(layer)
    resp = await stage.settle(layer, rid, checked_vlan_ids=[VLAN])
    assert (resp.status_code, resp.json()["allocations"]) == (200, [])
    assert await stage.n1_status() == "ACTIVE" and stage.driven == []


# --- the allocation ---


@pytest.mark.parametrize(
    ("status", "intended"), [("ACTIVE", "ACTIVE"), ("FAILED", "ACTIVE"), ("FAILED", "RELEASED")]
)
async def test_a_number_another_row_names_is_kept(stage, status, intended):
    await stage.end()
    rid = await stage.layer_row("l2")
    other = await stage.layer_row("l2", port=P2, status=status, intended=intended)
    resp = await stage.settle("l2", rid)
    assert (await stage.read("l2", rid)).status == "RELEASED"
    assert await stage.n1_status() == "ACTIVE" and stage.driven == []
    assert [a["released"] for a in resp.json()["allocations"]] == [False]
    if status == "FAILED":
        resp = await stage.settle("l2", other)
        assert [a["released"] for a in resp.json()["allocations"]] == [True]
        await stage.check(held=False)


async def test_a_deleted_switch_keeps_no_number_and_is_named_in_the_answer(stage):
    rid, _ = await KINDS["switch_gone"](stage)
    resp = await stage.settle("l2", rid)
    assert resp.json()["allocations"] == [
        {"id": str(stage.n1), "vlan_id": VLAN, "released": True, "defined_on": [stage.s1]}
    ]
    assert await stage.n1_status() == "RELEASED"


async def test_a_switch_read_that_fails_leaves_the_row_settled_and_the_number_released(stage):
    await stage.end()
    rid = await stage.layer_row("l2")

    async def _down(device_id, client=None):
        raise TransientUpstreamError("inventory device: HTTP 503")

    with patch.object(stage, "_device", _down):
        resp = await stage.settle("l2", rid)
    assert resp.json()["allocation_check"] == "done" and stage.driven == []
    assert sorted(resp.json()["allocations"][0]["defined_on"]) == sorted([stage.s1, stage.s2])
    assert (await stage.read("l2", rid)).status == "RELEASED"
    assert await stage.n1_status() == "RELEASED"


async def test_an_owed_row_on_a_released_allocation_stops_holding_the_number(stage):
    """No allocation is written: the picker alone held the number for the owed row."""
    await stage.end()
    rid = await stage.layer_row("l2")
    async with stage.sessions() as s:
        va = await s.get(wiring_settle.VlanAssignment, stage.n1)
        va.status = "RELEASED"
        await s.commit()
    assert await stage.pick() != VLAN
    await stage.settle("l2", rid)
    await stage.check(held=False)


async def test_the_answer_names_every_confirmed_number_and_where_each_is_defined(stage):
    """A confirmed number that another row names is listed and kept. `defined_on` holds a
    switch where the VLAN was there before HERD, which no delete was driven on."""
    await stage.end()
    rid = await stage.layer_row("l2")
    other = await stage.allocation(stage.a, V_VLAN)
    await stage.layer_row("l2", port=P3, vlan_assignment_id=other)
    async with stage.sessions() as s:
        va = await s.get(wiring_settle.VlanAssignment, stage.n1)
        va.created_switch_ids = [stage.s2]
        await s.commit()
    resp = await stage.settle("l2", rid, checked_vlan_ids=[V_VLAN])
    assert resp.json()["allocations"] == [
        {"id": str(stage.n1), "vlan_id": VLAN, "released": True, "defined_on": [stage.s1]},
        {"id": str(other), "vlan_id": V_VLAN, "released": False, "defined_on": [stage.s1]},
    ]


# --- a number a port may be in with no row naming it ---


async def _asked_for(stage, rid, *vlans) -> None:
    """The settle is refused naming `vlans`, with nothing written."""
    before = await _columns(stage, "l2", rid)
    for sent in ([], vlans[:-1], [4000]):
        resp = await stage.settle("l2", rid, checked_vlan_ids=list(sent))
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert detail["error"] == "vlan_numbers_not_checked"
        assert detail["message"] == (
            "Check on the switches that no port of this reservation is in these VLANs, then "
            "send the numbers in checked_vlan_ids"
        )
        assert detail["vlan_ids"] == sorted(set(vlans) - set(sent))
        assert await _columns(stage, "l2", rid) == before and stage.driven == []


async def test_a_number_no_row_names_is_released_only_once_confirmed(stage):
    """Another row of the reservation is settled: V, which a join may have landed on with no
    record, is not among the row's own, and the status answer does not show it."""
    await stage.end()
    v = await stage.allocation(stage.a, V_VLAN)
    rid = await stage.layer_row("l2")
    await _asked_for(stage, rid, V_VLAN)
    assert await stage.va_status(v) == "ACTIVE"
    resp = await stage.settle("l2", rid, checked_vlan_ids=[V_VLAN])
    assert [(a["vlan_id"], a["released"]) for a in resp.json()["allocations"]] == [
        (VLAN, True),
        (V_VLAN, True),
    ]


@pytest.mark.parametrize("names", ["none", "released"])
async def test_a_join_that_may_have_landed_elsewhere_asks_for_every_number(stage, names):
    """The join's row names no ACTIVE allocation, so its port may be in N1, which another
    row names, or in V, which none does."""
    await stage.end()
    await stage.allocation(stage.a, V_VLAN)
    await stage.layer_row("l2")
    own = NIL if names == "none" else await stage.allocation(stage.a, 302, "RELEASED")
    join = await stage.layer_row("l2", port=P3, intended="ACTIVE", vlan_assignment_id=own)
    await _asked_for(stage, join, VLAN, V_VLAN)
    resp = await stage.settle("l2", join, checked_vlan_ids=[VLAN, V_VLAN])
    assert resp.status_code == 200
    assert await stage.n1_status() == "ACTIVE", "a FAILED row still names N1"


@pytest.mark.parametrize("settled", ["the_join", "another_row"])
async def test_a_join_that_landed_with_no_record_is_named_before_its_number_is_freed(settled):
    """The real retry pass: P1's add landed on V, its record raised as the reservation was
    ending, and its row names no allocation (WIRE-RETRY-26). Once the claim has run out, a
    settle of either row of the reservation names V before anything is written."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    raised = RaisedApplyStage(TestSessionLocal)
    await raised.seed_batch()
    await raised.seed_landed_join("none")
    with raised.unrecorded_join(freeze=True, claim_expires=True):
        await raised.tick(*raised.wired)
    await raised.check_the_landed_join_keeps_its_number()
    other = await raised.failed_row(raised.a, raised.s2, P2, "RELEASED", raised.va_a2, age=9)

    stage = SettleStage(TestSessionLocal, V_VLAN)
    stage.a, stage.s1, stage.s2, stage.fabric = raised.a, raised.s1, raised.s2, raised.fabric
    rid = raised.raised if settled == "the_join" else other
    resp = await stage.settle("l2", rid)
    assert resp.status_code == 409 and landed_on in resp.json()["detail"]["vlan_ids"]
    assert (await stage.read("l2", rid)).status == "FAILED"
    assert await stage.va_status(raised.va_v) == "ACTIVE" and stage.driven == []
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def test_the_row_s_own_number_is_asked_for_while_such_a_join_is_unsettled(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    join = await stage.layer_row("l2", port=P3, intended="ACTIVE", vlan_assignment_id=NIL)
    await _asked_for(stage, rid, VLAN)
    await stage.settle("l2", join, checked_vlan_ids=[VLAN])
    resp = await stage.settle("l2", rid)
    assert resp.status_code == 200
    await stage.check(held=False)


async def test_a_join_on_its_own_active_number_asks_for_nothing_more(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    await stage.layer_row("l2", port=P3, intended="ACTIVE")
    assert (await stage.settle("l2", rid)).status_code == 200


async def test_a_row_that_is_not_failed_asks_for_nothing(stage):
    """Only a FAILED row is a pending join (WIRE-RETRY-29). No writer leaves this ACTIVE row:
    it is written by hand to show that the row's status is read."""
    await stage.end()
    rid = await stage.layer_row("l2")
    released = await stage.allocation(stage.a, 302, "RELEASED")
    values = {"status": "ACTIVE", "intended": "ACTIVE", "vlan_assignment_id": released}
    await stage.layer_row("l2", port=P3, **values)
    assert (await stage.settle("l2", rid)).status_code == 200


async def test_another_reservation_s_pending_join_asks_for_nothing(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    await stage.layer_row("l2", stage.e, port=P3, intended="ACTIVE", vlan_assignment_id=NIL)
    stage.foreign_before = await stage.foreign()
    assert (await stage.settle("l2", rid)).status_code == 200


@pytest.mark.parametrize("settled", ["the_owed_row", "another_row"])
async def test_an_owed_row_on_a_released_allocation_asks_for_nothing(stage, settled):
    """Only a pending join asks for a number (WIRE-RETRY-29)."""
    await stage.end()
    released = await stage.allocation(stage.a, 302, "RELEASED")
    owed = await stage.layer_row("l2", port=P3, vlan_assignment_id=released)
    other = await stage.layer_row("l2")
    resp = await stage.settle("l2", owed if settled == "the_owed_row" else other)
    assert resp.status_code == 200, resp.text


async def test_a_number_that_lost_its_last_row_after_the_confirmation_is_kept(stage):
    """The check after the settle releases only the numbers the settle was answered for."""
    await stage.end()
    rid = await stage.layer_row("l2")
    v = await stage.allocation(stage.a, V_VLAN)
    last = await stage.layer_row("l2", port=P3, vlan_assignment_id=v)
    real = wiring_settle._write_settled

    async def _and_the_other_row_goes(db, *args):
        await real(db, *args)
        await stage.write("l2", last, status="RELEASED")

    with patch.object(wiring_settle, "_write_settled", _and_the_other_row_goes):
        resp = await stage.settle("l2", rid)
    assert [a["vlan_id"] for a in resp.json()["allocations"]] == [VLAN]
    assert await stage.n1_status() == "RELEASED" and await stage.va_status(v) == "ACTIVE"


# --- the same call again ---


async def _repeat(stage, rid, **body):
    """The same call by another admin: nothing of the row changes."""
    before = await _columns(stage, "l2", rid)
    stage.admin = str(uuid.uuid4())
    resp = await stage.settle("l2", rid, token="0" * 64, reason="again", **body)
    assert await _columns(stage, "l2", rid) == before
    return resp


async def test_a_repeated_call_writes_nothing_and_can_be_made_any_number_of_times(stage):
    await stage.end()
    rid = await stage.layer_row("l2")
    await stage.settle("l2", rid)
    for _ in range(2):
        resp = await _repeat(stage, rid)
        assert (resp.status_code, resp.json()["outcome"]) == (200, "already_settled")
        assert [a["released"] for a in resp.json()["allocations"]] == [True]
        assert stage.driven == []


async def test_a_check_that_raises_leaves_the_row_settled_and_the_repeat_finishes(stage, caplog):
    await stage.end()
    rid = await stage.layer_row("l2")
    broken = RuntimeError("password=hunter2")
    with patch.object(wiring_settle, "_check_allocations", side_effect=broken):
        resp = await stage.settle("l2", rid)
    assert (resp.status_code, resp.json()["allocation_check"]) == (200, "failed")
    assert await stage.row(rid) == ("RELEASED", "RELEASED", stage.n1)
    assert await stage.n1_status() == "ACTIVE"
    (record,) = [r for r in caplog.records if getattr(r, "action", "") == CHECK_FAILED_ACTION]
    assert record.error_class == "RuntimeError"
    assert "hunter2" not in JSONFormatter("execution").format(record)
    await stage.drive_every_channel()
    assert await stage.n1_status() == "ACTIVE", "no channel finishes it"
    assert (await _repeat(stage, rid)).json()["allocation_check"] == "done"
    await stage.check(held=False)


async def test_a_live_claim_elsewhere_keeps_the_number_until_the_call_is_repeated(stage):
    held = datetime.now(timezone.utc) + timedelta(hours=1)
    await stage.end()
    rid = await stage.layer_row("l2")
    join = await stage.layer_row(
        "l2", port=P3, intended="ACTIVE", vlan_assignment_id=NIL, claimed_until=held
    )
    resp = await stage.settle("l2", rid, checked_vlan_ids=[VLAN])
    assert [a["released"] for a in resp.json()["allocations"]] == [False]
    assert await stage.n1_status() == "ACTIVE" and stage.driven == []
    refused = await stage.settle("l2", join, checked_vlan_ids=[VLAN])
    assert refused.json()["detail"] == CLAIMED
    await stage.write("l2", join, claimed_until=OLD)
    assert (await _repeat(stage, rid)).status_code == 409, "the join's port may be in it"
    assert await stage.n1_status() == "ACTIVE"
    await _repeat(stage, rid, checked_vlan_ids=[VLAN])
    assert await stage.n1_status() == "RELEASED"


async def test_a_claim_taken_after_the_check_read_its_candidates_keeps_the_number(stage):
    """A pending join comes under a live claim between the read of the orphans and the
    release: the release itself judges the reservation's joins again."""
    await stage.end()
    rid = await stage.layer_row("l2")
    join = await stage.layer_row("l2", port=P3, intended="ACTIVE", vlan_assignment_id=NIL)
    real = nats_consumer._release_orphaned_allocations
    read = []

    async def _claimed_first(candidates, *args, **kwargs):
        read.extend(candidates)
        await stage.write("l2", join, claimed_until=FAR)
        await real(candidates, *args, **kwargs)

    with patch.object(nats_consumer, "_release_orphaned_allocations", _claimed_first):
        resp = await stage.settle("l2", rid, checked_vlan_ids=[VLAN])
    assert read == [stage.n1]
    assert [a["released"] for a in resp.json()["allocations"]] == [False]
    assert await stage.n1_status() == "ACTIVE" and stage.driven == []


async def test_a_call_cancelled_after_the_settle_is_finished_by_a_second_one(stage):
    """A real cancellation, between the row's commit and the release of its number."""
    await stage.end()
    rid = await stage.layer_row("l2")
    inside, real = asyncio.Event(), nats_consumer._release_orphaned_allocations

    async def _hangs(*args, **kwargs):
        inside.set()
        await asyncio.Event().wait()
        await real(*args, **kwargs)

    with patch.object(nats_consumer, "_release_orphaned_allocations", _hangs):
        call = asyncio.create_task(stage.settle("l2", rid))
        await asyncio.wait_for(inside.wait(), 10)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert await stage.row(rid) == ("RELEASED", "RELEASED", stage.n1)
    assert await stage.n1_status() == "ACTIVE"
    resp = await _repeat(stage, rid)
    assert resp.json()["outcome"] == "already_settled"
    assert stage.driven == [("delete_vlan", None, VLAN)]
    await stage.check(held=False)


async def test_a_cancelled_check_is_not_answered_as_failed(stage):
    """settle_wiring_row itself lets a cancellation through, with the row settled."""
    await stage.end()
    rid = await stage.layer_row("l2")
    body = WiringRowSettleRequest(reason=REASON, settle_token=await stage.token(rid))
    with patch.object(wiring_settle, "_check_allocations", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await wiring_settle.settle_wiring_row(
                uuid.UUID(stage.a), "l2", rid, uuid.uuid4(), body, stage.factory()
            )
    assert (await stage.read("l2", rid)).status == "RELEASED"


# --- beside the other writers ---


async def test_a_settle_between_the_freeze_and_the_teardown_leaves_nothing_to_drive(stage):
    """Settled too early: the teardown would have removed the port, and now does not."""
    await stage.end()
    rid = await stage.seed_row(P1, status="FAILED", last_error="add_to_vlan failed: boom")
    assert (await stage.settle("l2", rid)).status_code == 200
    settled = await _columns(stage, "l2", rid)
    assert await stage.teardown() == []
    await stage.drive_every_channel()
    assert await _columns(stage, "l2", rid) == settled


async def test_a_teardown_that_read_the_row_before_the_settle_drives_nothing_for_it(stage):
    from app.services import l2_membership_service

    await stage.end()
    rid = await stage.seed_row(P1, status="FAILED", last_error="add_to_vlan failed: boom")
    real = l2_membership_service.active_memberships_for_reservation
    text = f"{SETTLED_BY_HAND_PREFIX}; settled in the window"

    async def _settled_after_the_failed_read(db, res):
        await stage.write("l2", rid, status="RELEASED", intended="RELEASED", last_error=text)
        return await real(db, res)

    with patch.object(
        l2_membership_service, "active_memberships_for_reservation", _settled_after_the_failed_read
    ):
        ops = await stage.teardown()
    assert [op for op in ops if op[0] != "delete_vlan"] == []
    assert (await stage.read("l2", rid)).last_error == text


async def test_a_join_that_lands_after_the_settle_is_recorded_as_a_removal_owed(stage):
    """A holder that outlived its claim: its port is tracked again, on a row of its own."""
    await stage.end()
    await stage.layer_row("l2", port=P2)
    rid = await stage.layer_row("l2", intended="ACTIVE", claimed_until=OLD)
    await stage.settle("l2", rid)
    settled = await _columns(stage, "l2", rid)
    async with stage.sessions() as db:
        late = await record_l2_membership_active(db, stage.a, stage.n1, stage.s1, P1, row_id=rid)
    assert late.id != rid
    assert (late.status, late.intended, late.last_error) == (
        "FAILED",
        "RELEASED",
        FROZEN_JOIN_PENDING_REMOVAL,
    )
    assert await _columns(stage, "l2", rid) == settled


# --- the status answer ---


@pytest.mark.parametrize("layer", LAYERS)
async def test_the_status_answer_tells_a_settled_row_from_a_removed_one(stage, layer):
    await stage.end()
    rid = await stage.layer_row(layer)
    text = f"x {SETTLED_BY_HAND_PREFIX}"
    removed = await stage.layer_row(layer, status="RELEASED", last_error=None)
    folded = await stage.layer_row(layer, status="RELEASED", last_error=text)
    failed = (await stage.status_rows())[str(rid)]
    assert failed["settle_token"] and failed["settled_by_hand"] is False
    await stage.settle(layer, rid)
    rows = await stage.status_rows()
    assert rows[str(rid)]["settled_by_hand"] is True
    assert rows[str(rid)]["last_error"].startswith(SETTLED_BY_HAND_PREFIX)
    assert [rows[str(r)]["settled_by_hand"] for r in (removed, folded)] == [False, False]
    assert {row["settle_token"] for row in rows.values()} == {None}


async def test_a_failed_row_that_quotes_the_prefix_is_not_read_as_settled(stage):
    rid = await stage.layer_row("l2", last_error=f"{SETTLED_BY_HAND_PREFIX}: a driver's text")
    row = (await stage.status_rows())[str(rid)]
    assert row["settled_by_hand"] is False and row["settle_token"]
