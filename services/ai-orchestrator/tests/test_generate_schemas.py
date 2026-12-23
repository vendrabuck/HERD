"""Unit tests for the network-element additions to app.schemas.generate
(issue #632): ProposedElement/CommitElement, and the additive `elements`
fields on GenerateResponse/CommitRequest. Plain pydantic validation, no
route or DB involved.
"""

import pytest
from app.schemas.generate import (
    COMMIT_MAX_DEVICES,
    CommitDevice,
    CommitElement,
    CommitRequest,
    GenerateResponse,
    ProposedDevice,
    ProposedElement,
)
from pydantic import ValidationError


def test_generate_response_elements_defaults_to_empty():
    resp = GenerateResponse(
        purpose="p",
        devices=[ProposedDevice(role="a", template_name="EX3400")],
        edges=[],
    )
    assert resp.elements == []


def test_commit_request_elements_defaults_to_empty():
    from datetime import datetime, timedelta, timezone

    start = datetime.now(timezone.utc)
    req = CommitRequest(
        topology_name="t",
        start_time=start,
        end_time=start + timedelta(hours=1),
        devices=[CommitDevice(role="a", device_id="00000000-0000-0000-0000-000000000001")],
    )
    assert req.elements == []


def test_proposed_element_unknown_element_type_is_a_validation_error():
    with pytest.raises(ValidationError) as exc:
        ProposedElement(role="seg-a", element_type="not_a_real_type", label="Seg")
    assert "element_type" in str(exc.value)


def test_commit_element_unknown_element_type_is_a_validation_error():
    with pytest.raises(ValidationError) as exc:
        CommitElement(role="seg-a", element_type="not_a_real_type", label="Seg")
    assert "element_type" in str(exc.value)


def test_proposed_element_accepts_every_v1_element_type():
    for element_type in ("vlan_segment", "subnet", "external_cloud", "patch_trunk"):
        element = ProposedElement(role="seg-a", element_type=element_type, label="Seg")
        assert element.element_type == element_type


def test_proposed_element_attrs_defaults_to_empty_dict():
    element = ProposedElement(role="seg-a", element_type="vlan_segment", label="Seg")
    assert element.attrs == {}


def test_generate_response_with_devices_and_no_elements_still_validates():
    """A device-only response (elements key entirely absent from the payload,
    as any pre-#632 caller would send) still validates unchanged."""
    resp = GenerateResponse.model_validate(
        {
            "purpose": "device only",
            "devices": [{"role": "a", "template_name": "EX3400"}],
            "edges": [],
        }
    )
    assert resp.elements == []


def test_commit_request_with_devices_and_no_elements_still_validates():
    from datetime import datetime, timedelta, timezone

    start = datetime.now(timezone.utc)
    req = CommitRequest.model_validate(
        {
            "topology_name": "t",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
            "devices": [{"role": "a", "device_id": "00000000-0000-0000-0000-000000000001"}],
        }
    )
    assert req.elements == []


def _commit_request(topology_name: str) -> CommitRequest:
    from datetime import datetime, timedelta, timezone

    start = datetime.now(timezone.utc)
    return CommitRequest(
        topology_name=topology_name,
        start_time=start,
        end_time=start + timedelta(hours=1),
        devices=[CommitDevice(role="a", device_id="00000000-0000-0000-0000-000000000001")],
    )


def test_commit_request_topology_name_is_held_to_cablings_bound():
    """The name becomes a cabling topology's, which holds at most 100 characters
    (cabling's NAME_MAX_LENGTH); a longer one used to pass here and fail there."""
    assert _commit_request("x" * 100).topology_name == "x" * 100
    # Counted in code points, as cabling counts them: 100 characters outside the BMP.
    assert _commit_request("\U0001f600" * 100).topology_name == "\U0001f600" * 100

    with pytest.raises(ValidationError) as exc:
        _commit_request("x" * 101)
    [error] = exc.value.errors(include_input=False, include_url=False)
    assert error["loc"] == ("topology_name",)
    assert error["type"] == "string_too_long"
    assert error["msg"] == "String should have at most 100 characters"


# --- The device bound of a commit (issue #2041) ---


def _commit_of(count: int, *, same_device: bool = False) -> dict:
    return {
        "topology_name": "t",
        "start_time": "2030-01-01T00:00:00Z",
        "end_time": "2030-01-01T01:00:00Z",
        "devices": [
            {
                "role": f"d{i}",
                "device_id": f"00000000-0000-0000-0000-{0 if same_device else i:012d}",
            }
            for i in range(count)
        ],
    }


def test_a_commit_takes_as_many_devices_as_one_reservation():
    req = CommitRequest.model_validate(_commit_of(COMMIT_MAX_DEVICES))
    assert len(req.devices) == COMMIT_MAX_DEVICES == 200


@pytest.mark.parametrize("same_device", [False, True], ids=["distinct", "one device repeated"])
def test_a_commit_of_one_device_more_is_refused_at_devices(same_device):
    """Counted as sent, as reservations counts `device_ids` before it drops repeats."""
    with pytest.raises(ValidationError) as exc:
        CommitRequest.model_validate(_commit_of(COMMIT_MAX_DEVICES + 1, same_device=same_device))
    [error] = exc.value.errors()
    assert (error["type"], error["loc"]) == ("too_long", ("devices",))
