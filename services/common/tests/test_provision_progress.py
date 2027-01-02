"""The `provision.progress` contract (issue #2584, DYN-SIGN-1): what one service builds
the other reads, and anything else is refused with one fixed text."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from herd_common.provision_progress import (
    CLOSED_STAGES,
    PROVISION_PROGRESS_EVENT,
    PROVISION_PROGRESS_SUBJECT,
    REFUSED,
    ProvisionProgressRefused,
    ProvisionStage,
    build_provision_progress,
    parse_provision_progress,
)
from pydantic import ValidationError

RID = uuid.uuid4()
AT = datetime(2027, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)


def _payload(**changes):
    built = build_provision_progress(
        reservation_id=RID, stage=ProvisionStage.MAKING, made=2, occurred_at=AT
    )
    return built | {"event_id": str(uuid.uuid4())} | changes


@pytest.mark.parametrize("stage", list(ProvisionStage))
def test_a_sign_of_a_reservation_is_read_as_it_was_built(stage):
    built = build_provision_progress(reservation_id=RID, stage=stage, made=50, occurred_at=AT)
    read = parse_provision_progress(json.loads(json.dumps(built)))
    assert built["event"] == PROVISION_PROGRESS_EVENT
    assert (read.reservation_id, read.stage, read.made, read.occurred_at) == (RID, stage, 50, AT)


def test_a_sign_of_other_work_names_nothing():
    built = build_provision_progress(reservation_id=None, stage=None, made=None, occurred_at=AT)
    assert {k for k, v in built.items() if v is not None} == {"event", "occurred_at"}
    assert parse_provision_progress(built).reservation_id is None


def test_another_offset_is_read_as_the_instant():
    local = AT.astimezone(timezone(timedelta(hours=-8))).isoformat()
    assert parse_provision_progress(_payload(occurred_at=local)).occurred_at == AT


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        _payload(event="device.activity"),
        _payload(reservation_id="not an id"),
        _payload(reservation_id=None),
        _payload(stage=None),
        _payload(stage="working"),
        _payload(made=None),
        _payload(made=-1),
        _payload(made=True),
        _payload(made="2"),
        _payload(occurred_at="2027-01-02T03:04:05"),
        _payload(occurred_at="0001-01-01T00:00:00+14:00"),
        _payload(error="a driver's text"),
        {k: v for k, v in _payload().items() if k != "made"},
    ],
)
def test_anything_else_is_refused_without_its_content(payload):
    with pytest.raises(ProvisionProgressRefused) as refused:
        parse_provision_progress(payload)
    assert str(refused.value) == REFUSED


def test_a_sign_with_half_a_reservation_cannot_be_built():
    with pytest.raises(ValidationError):
        build_provision_progress(reservation_id=RID, stage=None, made=1, occurred_at=AT)


def test_the_subject_is_one_executions_stream_and_its_consumer_carry():
    assert PROVISION_PROGRESS_SUBJECT.split(".")[:2] == ["herd", "execution"]
    assert len(PROVISION_PROGRESS_SUBJECT.split(".")) == 3


def test_only_a_request_nobody_works_on_is_closed():
    assert set(ProvisionStage) - CLOSED_STAGES == {ProvisionStage.MAKING, ProvisionStage.RETRYING}
