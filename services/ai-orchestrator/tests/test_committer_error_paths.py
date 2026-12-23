"""Error-path coverage for the AI commit flow (app/services/committer.py).

test_commit.py covers the happy path and the CommitError rollbacks through the
ASGI route. This module pins the remaining error branches by calling the
committer helpers directly with hand-built httpx stubs: the _detail body
parser, the canvas edge-skip on a dangling role, the rollback-delete that
swallows its own failure, the per-device apply branches (request exception and
malformed JSON), and the unexpected-non-CommitError rollback in
commit_proposal.
"""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from app import config as config_module
from app.schemas.generate import CommitDevice, CommitEdge, CommitElement, CommitRequest
from app.services import committer
from app.services.committer import (
    CommitError,
    _apply_configs,
    _build_canvas_data,
    _delete_topology,
    _detail,
    _fetch_device_ports,
)

CABLING_URL = config_module.settings.cabling_service_url.rstrip("/")
RESERVATIONS_URL = config_module.settings.reservations_service_url.rstrip("/")
EXECUTION_URL = config_module.settings.execution_service_url.rstrip("/")

TOPOLOGY_ID = "11111111-1111-1111-1111-111111111111"
RESERVATION_ID = "22222222-2222-2222-2222-222222222222"
DEVICE_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def _req(**overrides) -> CommitRequest:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(hours=4)
    base = dict(
        topology_name="t",
        purpose="p",
        start_time=start,
        end_time=end,
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        edges=[],
    )
    base.update(overrides)
    return CommitRequest(**base)


# --- _detail: response-body parsing (lines 45-51) ---


def test_detail_non_json_body_falls_back_to_text():
    resp = httpx.Response(500, text="raw server error")
    assert _detail(resp) == "raw server error"


def test_detail_empty_non_json_body_falls_back_to_status():
    resp = httpx.Response(503, content=b"")
    # No text and not JSON: the f-string fallback wins.
    assert _detail(resp) == "HTTP 503"


def test_detail_dict_body_uses_detail_key():
    resp = httpx.Response(409, json={"detail": "conflict here"})
    assert _detail(resp) == "conflict here"


def test_detail_reads_a_window_conflict_409_as_its_sentence():
    """Issue #1939: reservations' window-conflict 409 carries `conflicts` beside its
    string `detail`; the commit's message still reads the sentence alone."""
    sentence = f"Time conflict: devices ['{DEVICE_A}'] already reserved in the requested window"
    resp = httpx.Response(
        409,
        json={
            "detail": sentence,
            "conflicts": [
                {
                    "device_id": DEVICE_A,
                    "free_at": "2030-01-07T12:00:00Z",
                    "busy": [
                        {"start_time": "2030-01-07T10:00:00Z", "end_time": "2030-01-07T12:00:00Z"}
                    ],
                }
            ],
        },
    )
    assert _detail(resp) == sentence


def test_detail_non_dict_json_body_stringifies():
    resp = httpx.Response(400, json=["a", "b"])
    assert _detail(resp) == "['a', 'b']"


# --- _build_canvas_data: dangling edge role is skipped (line 88) ---


async def test_build_canvas_skips_edge_with_unknown_role():
    req = _req(
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        edges=[CommitEdge(source_role="fw-a", target_role="does-not-exist", layer="L2")],
    )
    async with httpx.AsyncClient() as client:
        canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)
    # One node, but the edge references a role with no node, so it is dropped.
    # No element in this proposal, so no ports HTTP call ever fires (proven by
    # the bare client above having no respx mock registered).
    assert len(canvas["nodes"]) == 1
    assert canvas["edges"] == []


# --- _build_canvas_data: network elements (issue #632) -----------------


def _ports_route(mock, device_id: str, ports: list[dict]):
    """Register a respx route for GET /devices/{device_id}/ports on `mock`."""
    url = f"{config_module.settings.inventory_service_url.rstrip('/')}/devices/{device_id}/ports"
    return mock.get(url).respond(200, json=ports)


async def test_build_canvas_device_to_device_path_is_byte_for_byte_unchanged():
    """Pins the pre-#632 device-to-device edge shape exactly."""
    req = _req(
        devices=[
            CommitDevice(role="fw-a", device_id=DEVICE_A, position={"x": 1.0, "y": 2.0}),
            CommitDevice(role="fw-b", device_id="cccccccc-cccc-cccc-cccc-cccccccccccc"),
        ],
        edges=[CommitEdge(source_role="fw-a", target_role="fw-b", layer="L3")],
    )
    async with httpx.AsyncClient() as client:
        canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)
    assert canvas["selectedEdgeLayer"] == "L2"
    assert len(canvas["nodes"]) == 2
    node_a = next(n for n in canvas["nodes"] if n["data"]["device"]["id"] == DEVICE_A)
    assert node_a["type"] == "deviceNode"
    assert node_a["position"] == {"x": 1.0, "y": 2.0}
    assert node_a["data"] == {
        "device": {"id": DEVICE_A},
        "label": "fw-a",
        "topologyType": "PHYSICAL",
    }
    assert len(canvas["edges"]) == 1
    edge = canvas["edges"][0]
    assert set(edge.keys()) == {"id", "source", "target", "data"}
    assert edge["data"] == {"layer": "L3"}


async def test_build_canvas_element_node_shape():
    req = _req(
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        elements=[
            CommitElement(
                role="mgmt-seg",
                element_type="vlan_segment",
                label="Mgmt VLAN",
                attrs={"vlan_id": 100},
            )
        ],
        edges=[],
    )
    async with httpx.AsyncClient() as client:
        canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)
    element_nodes = [n for n in canvas["nodes"] if n["type"] == "networkElementNode"]
    assert len(element_nodes) == 1
    node = element_nodes[0]
    uuid.UUID(node["id"])  # a real uuid4 canvas node id
    element = node["data"]["element"]
    assert set(element.keys()) == {"id", "element_type", "label", "attrs"}
    uuid.UUID(element["id"])  # a real uuid4 element id, distinct from node id
    assert element["id"] != node["id"]
    assert element["element_type"] == "vlan_segment"
    assert element["label"] == "Mgmt VLAN"
    assert element["attrs"] == {"vlan_id": 100}


async def test_build_canvas_attachment_edge_has_device_as_source_with_chosen_port():
    req = _req(
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        elements=[
            CommitElement(role="mgmt-seg", element_type="vlan_segment", label="Mgmt", attrs={})
        ],
        edges=[CommitEdge(source_role="fw-a", target_role="mgmt-seg", layer="L2")],
    )
    ports = [
        {"id": "port-10", "name": "eth10"},
        {"id": "port-2", "name": "eth2"},
    ]
    with respx.mock(assert_all_called=True) as mock:
        _ports_route(mock, DEVICE_A, ports)
        async with httpx.AsyncClient() as client:
            canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)

    assert len(canvas["edges"]) == 1
    edge = canvas["edges"][0]
    device_node = next(n for n in canvas["nodes"] if n["type"] == "deviceNode")
    element_node = next(n for n in canvas["nodes"] if n["type"] == "networkElementNode")
    assert edge["source"] == device_node["id"]
    assert edge["target"] == element_node["id"]
    # Natural port order picks eth2 before eth10, not lexicographic order
    # (which would put "eth10" before "eth2").
    assert edge["data"] == {
        "layer": "L2",
        "source_port_id": "port-2",
        "source_port_name": "eth2",
    }


async def test_build_canvas_two_attachments_from_one_device_get_distinct_ports():
    req = _req(
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        elements=[
            CommitElement(role="mgmt-seg", element_type="vlan_segment", label="Mgmt", attrs={}),
            CommitElement(role="data-seg", element_type="subnet", label="Data", attrs={}),
        ],
        edges=[
            CommitEdge(source_role="fw-a", target_role="mgmt-seg", layer="L2"),
            CommitEdge(source_role="fw-a", target_role="data-seg", layer="L2"),
        ],
    )
    ports = [{"id": "port-1", "name": "eth1"}, {"id": "port-2", "name": "eth2"}]
    with respx.mock(assert_all_called=True) as mock:
        route = _ports_route(mock, DEVICE_A, ports)
        async with httpx.AsyncClient() as client:
            canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)
    # Ports are cached per device: one attaching device with two attachments
    # triggers exactly one fetch, not two.
    assert route.call_count == 1

    assert len(canvas["edges"]) == 2
    used_ports = {edge["data"]["source_port_name"] for edge in canvas["edges"]}
    assert used_ports == {"eth1", "eth2"}


async def test_build_canvas_device_with_no_ports_skips_attachment_with_warning(caplog):
    import logging

    req = _req(
        devices=[CommitDevice(role="fw-a", device_id=DEVICE_A)],
        elements=[
            CommitElement(role="mgmt-seg", element_type="vlan_segment", label="Mgmt", attrs={})
        ],
        edges=[CommitEdge(source_role="fw-a", target_role="mgmt-seg", layer="L2")],
    )
    with respx.mock(assert_all_called=True) as mock:
        _ports_route(mock, DEVICE_A, [])
        with caplog.at_level(logging.WARNING):
            async with httpx.AsyncClient() as client:
                canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)

    # The element node still exists (it just has no attachment), but the
    # edge is dropped rather than emitted with an empty source_port_name.
    assert any(n["type"] == "networkElementNode" for n in canvas["nodes"])
    assert canvas["edges"] == []
    assert any(r.message == "ai_commit_element_attachment_skipped_no_port" for r in caplog.records)


# --- _fetch_device_ports: fail closed on an unanswerable question (#717) ---

AUTH = {"Authorization": "Bearer t"}


async def test_fetch_device_ports_404_is_treated_as_no_ports():
    """A genuine 404 means the device has no ports: not an error."""
    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            f"{config_module.settings.inventory_service_url.rstrip('/')}/devices/{DEVICE_A}/ports"
        ).respond(404, json={"detail": "not found"})
        async with httpx.AsyncClient() as client:
            ports = await _fetch_device_ports(
                client, {"Authorization": "Bearer t"}, "fw-a", DEVICE_A
            )
    assert ports == []


async def test_fetch_device_ports_5xx_raises_commit_error(caplog):
    """A 5xx from inventory means it could not answer the question at all,
    which is not the same as a portless device: it must fail the whole
    commit closed rather than silently drop the attachment."""
    import logging

    with respx.mock(assert_all_called=True) as mock:
        mock.get(
            f"{config_module.settings.inventory_service_url.rstrip('/')}/devices/{DEVICE_A}/ports"
        ).respond(503, json={"detail": "inventory unavailable"})
        with caplog.at_level(logging.WARNING):
            async with httpx.AsyncClient() as client:
                with pytest.raises(CommitError) as exc_info:
                    await _fetch_device_ports(
                        client, {"Authorization": "Bearer t"}, "fw-a", DEVICE_A
                    )
    assert exc_info.value.status_code == 503
    assert exc_info.value.message.startswith("Failed to fetch ports for fw-a")
    assert any(r.message == "ai_commit_device_ports_fetch_failed" for r in caplog.records)


async def test_fetch_device_ports_transport_failure_raises_commit_error(caplog):
    """An unreachable inventory is the same failure class as a 5xx: fail
    closed, do not treat it as a portless device."""
    import logging

    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.get(
                f"{config_module.settings.inventory_service_url.rstrip('/')}"
                f"/devices/{DEVICE_A}/ports"
            ).mock(side_effect=httpx.ConnectError("inventory unreachable"))
            with caplog.at_level(logging.WARNING):
                with pytest.raises(CommitError) as exc_info:
                    await _fetch_device_ports(
                        client, {"Authorization": "Bearer t"}, "fw-a", DEVICE_A
                    )
    assert exc_info.value.status_code == 503
    assert exc_info.value.message.startswith("Failed to fetch ports for fw-a")
    assert any(r.message == "ai_commit_device_ports_fetch_failed" for r in caplog.records)


# --- issue #2016: one deadline over every port read of a commit (AI-COMMIT-6) ---


def _attaching_req(count: int) -> CommitRequest:
    """`count` devices, each attached to one shared element, so the canvas build reads
    `count` devices' ports one after another."""
    devices = [
        CommitDevice(role=f"dev-{i:02d}", device_id=str(uuid.UUID(int=i + 1))) for i in range(count)
    ]
    return _req(
        devices=devices,
        elements=[CommitElement(role="seg", element_type="vlan_segment", label="S", attrs={})],
        edges=[CommitEdge(source_role=d.role, target_role="seg", layer="L2") for d in devices],
    )


def _slow_ports(mock, req: CommitRequest, delay: float, asked: list[str]) -> None:
    """Every device's ports answered after `delay` seconds, each read recorded in
    `asked` by device id as it arrives."""
    import asyncio

    base = config_module.settings.inventory_service_url.rstrip("/")
    for device in req.devices:

        async def _answer(request: httpx.Request, device_id: str = device.device_id):
            asked.append(device_id)
            await asyncio.sleep(delay)
            return httpx.Response(200, json=[{"id": f"port-{device_id}", "name": "eth1"}])

        mock.get(f"{base}/devices/{device.device_id}/ports").mock(side_effect=_answer)


def test_the_port_reads_deadline_is_twenty_seconds():
    """AI-COMMIT-6 (issue #2016): 200 reads (the most devices a reservation books) at
    100 ms each, and longer than one read's 15-second timeout."""
    assert committer.PORT_READS_DEADLINE_SECONDS == 20.0
    assert committer.HTTP_TIMEOUT < committer.PORT_READS_DEADLINE_SECONDS


@pytest.mark.timeout(30)
async def test_port_reads_past_their_deadline_fail_the_commit_closed(monkeypatch, caplog):
    """AI-COMMIT-6 (issue #2016): ten attaching devices, each port read answered after
    20 ms; with the deadline set to 100 ms the build stops after at most
    100 / 20 + 1 = 6 reads (the last one in flight; under load fewer) and raises the
    transport failure's 503 for the device whose read was in flight, never a canvas
    of the devices read so far. Without the deadline all ten are read; a read run
    again after the deadline makes more than 6 or asks one device twice."""
    import logging

    monkeypatch.setattr(committer, "PORT_READS_DEADLINE_SECONDS", 0.1)
    req = _attaching_req(10)
    asked: list[str] = []
    with respx.mock(assert_all_called=False) as mock, caplog.at_level(logging.WARNING):
        _slow_ports(mock, req, 0.02, asked)
        async with httpx.AsyncClient() as client:
            with pytest.raises(CommitError) as exc:
                await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)

    assert 1 <= len(asked) <= 6
    # Each device is asked once: a read run again after the deadline asks one twice.
    assert len(set(asked)) == len(asked)
    assert exc.value.status_code == 503
    # The device's proposal role, never its id (issue #2152).
    role = next(d.role for d in req.devices if d.device_id == asked[-1])
    assert exc.value.message == f"Failed to fetch ports for {role}"
    failures = [r for r in caplog.records if r.message == "ai_commit_device_ports_fetch_failed"]
    assert [r.error_class for r in failures] == ["TimeoutError"]


@pytest.mark.timeout(30)
async def test_port_reads_under_their_deadline_are_unchanged():
    """The control (issue #2016): the same ten reads answered at once, under the default
    deadline, each give their device its attachment."""
    req = _attaching_req(10)
    asked: list[str] = []
    with respx.mock(assert_all_called=True) as mock:
        _slow_ports(mock, req, 0, asked)
        async with httpx.AsyncClient() as client:
            canvas = await _build_canvas_data(client, {"Authorization": "Bearer t"}, req)

    assert asked == [d.device_id for d in req.devices]
    assert len(canvas["edges"]) == 10


# --- _delete_topology: rollback delete swallows its own failure (127-128) ---


async def test_delete_topology_swallows_exception(caplog):
    import logging

    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(
                side_effect=httpx.ConnectError("cabling down")
            )
            with caplog.at_level(logging.ERROR):
                # Must NOT raise: a failed rollback only logs.
                await _delete_topology(client, {"Authorization": "Bearer t"}, TOPOLOGY_ID)
    assert any(r.message == "rollback_topology_delete_failed" for r in caplog.records)


async def test_delete_topology_logs_a_refused_rollback(caplog):
    """Issue #977: a 409 topology_in_use rollback is logged, never raised."""
    import logging

    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(
                return_value=httpx.Response(
                    409,
                    json={"detail": {"error": "topology_in_use", "reservation_ids": ["r1"]}},
                )
            )
            with caplog.at_level(logging.WARNING):
                await _delete_topology(client, {"Authorization": "Bearer t"}, TOPOLOGY_ID)
    refused = [r for r in caplog.records if r.message == "rollback_topology_delete_refused"]
    assert len(refused) == 1
    assert refused[0].status == 409


async def test_delete_topology_success_logs_nothing(caplog):
    import logging

    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(
                return_value=httpx.Response(204)
            )
            with caplog.at_level(logging.WARNING):
                await _delete_topology(client, {"Authorization": "Bearer t"}, TOPOLOGY_ID)
    assert not [r for r in caplog.records if r.message.startswith("rollback_topology")]


# --- _apply_configs: per-device failure branches (182-191, 204-205) ---


async def test_apply_configs_records_request_exception_as_failed():
    req = _req(
        devices=[
            CommitDevice(
                role="fw-a", device_id=DEVICE_A, config={"vlan": 10}, connection_type="Management"
            )
        ],
        apply_configs=True,
    )
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(
                side_effect=httpx.ConnectError("execution unreachable")
            )
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert len(results) == 1
    assert results[0].status == "failed"
    # Issue #1036: the class only, never the transport error's text.
    assert results[0].error == "request failed (ConnectError)"
    assert "execution unreachable" not in results[0].error


async def test_apply_configs_handles_non_json_success_body():
    """A 200 with a non-JSON body defaults run_status to FAILED (payload={}).

    Issue #870, mirroring issue #720's rule on inventory's apply scheduler: a
    response with no status is never a success, so a malformed or status-less
    200 body cannot be silently counted as applied.
    """
    req = _req(
        devices=[
            CommitDevice(
                role="fw-a", device_id=DEVICE_A, config={"vlan": 10}, connection_type="Management"
            )
        ],
        apply_configs=True,
    )
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").respond(200, text="not json")
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert len(results) == 1
    # payload={} so status defaults to FAILED (fail closed), run_id None.
    assert results[0].status == "failed"
    assert results[0].run_id is None
    assert results[0].error is None


async def test_apply_configs_non_success_status_marks_failed():
    """A 200 whose JSON status is not SUCCESS is recorded as failed."""
    req = _req(
        devices=[
            CommitDevice(
                role="fw-a", device_id=DEVICE_A, config={"vlan": 10}, connection_type="Management"
            )
        ],
        apply_configs=True,
    )
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").respond(
                200, json={"id": "run-1", "status": "FAILURE", "error": "driver refused"}
            )
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert results[0].status == "failed"
    assert results[0].error == "driver refused"
    assert results[0].run_id == "run-1"


# --- _apply_configs: execution's #870 configure gate reported in plain words ---


async def test_apply_configs_driver_cannot_configure_reports_plain_message():
    """A 409 driver_cannot_configure from execution (issue #870: a Layer 3
    Switch's contract has no configure) is reported with the structured
    detail's `message`, not _detail's stringified-whole-dict fallback, and is
    NOT counted as applied (status stays "failed")."""
    req = _req(
        devices=[
            CommitDevice(
                role="l3-a",
                device_id=DEVICE_A,
                config={"routes": []},
                connection_type="Layer 3 Switch",
            )
        ],
        apply_configs=True,
    )
    message = (
        "This device's driver implements the Layer 3 Switch contract, which "
        "has no configure method, so a config apply cannot run. Config "
        "versions on this device store intent only."
    )
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").respond(
                409,
                json={
                    "detail": {
                        "error": "driver_cannot_configure",
                        "connection_type": "Layer 3 Switch",
                        "driver": "frr_l3",
                        "message": message,
                    }
                },
            )
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert len(results) == 1
    assert results[0].status == "failed"
    assert results[0].error == message
    # Plain words, not a Python-dict repr of the structured detail.
    assert "driver_cannot_configure" not in results[0].error


async def test_apply_configs_device_has_no_driver_reports_plain_message():
    """A 409 device_has_no_driver from execution (issue #870) is likewise
    reported with the structured detail's `message`."""
    req = _req(
        devices=[
            CommitDevice(
                role="fw-a", device_id=DEVICE_A, config={"vlan": 10}, connection_type="Management"
            )
        ],
        apply_configs=True,
    )
    message = "Device fw-a has no driver assigned, so no action can run against it."
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").respond(
                409,
                json={"detail": {"error": "device_has_no_driver", "message": message}},
            )
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert len(results) == 1
    assert results[0].status == "failed"
    assert results[0].error == message


async def test_apply_configs_other_409_falls_back_to_generic_detail():
    """A 409 that is NOT one of execution's #870 structured shapes (e.g. a
    plain string detail from some other guard) keeps the existing generic
    _detail(resp) rendering; only the two known error codes get the
    plain-words treatment."""
    req = _req(
        devices=[
            CommitDevice(
                role="fw-a", device_id=DEVICE_A, config={"vlan": 10}, connection_type="Management"
            )
        ],
        apply_configs=True,
    )
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").respond(409, json={"detail": "conflict"})
            results = await _apply_configs(
                client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
            )
    assert len(results) == 1
    assert results[0].status == "failed"
    assert results[0].error == "conflict"


# --- commit_proposal: unexpected non-CommitError triggers rollback (244-246) ---


async def test_commit_unexpected_error_rolls_back_and_wraps_502(monkeypatch):
    """If a step raises something other than CommitError (e.g. a KeyError on a
    malformed upstream body), commit_proposal deletes the topology and re-raises
    as a 502 CommitError, never leaking the raw exception as a 500.
    """
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}/validate").respond(
            200, json={"valid": True, "invalid_edges": []}
        )
        # Reservation responds 201 but with NO "id" key: _create_reservation does
        # resp.json()["id"], raising KeyError, which is the non-CommitError branch.
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={})
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        with pytest.raises(CommitError) as exc:
            await committer.commit_proposal(_req(), "user-bearer", "user-1")

    assert exc.value.status_code == 502
    # Issue #1036: the class only, never the exception's text.
    assert exc.value.message == "Unexpected upstream failure (KeyError)"
    assert rollback.called


# --- _validate_topology_wireable: fail CLOSED on an unanswerable 200 -------
#
# A 200 is not automatically a pass: cabling could return one with a body
# that is not valid JSON, or valid JSON with no boolean `valid` key at all
# (a malformed or unexpected response shape). Both mean the question was
# never actually answered, so both must fail closed with a 503, the same as
# a transport failure or a 5xx, not be read as an implicit "valid: true".


async def test_commit_validate_non_json_200_body_fails_closed_with_503():
    """A 200 whose body is not valid JSON is not a pass: fail closed rather
    than silently proceeding to create a reservation for an unchecked canvas."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}/validate").respond(200, text="not json")
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        with pytest.raises(CommitError) as exc:
            await committer.commit_proposal(_req(), "user-bearer", "user-1")

    assert exc.value.status_code == 503
    assert "Failed to validate topology wireability" in exc.value.message
    assert rollback.called


@pytest.mark.parametrize(
    "body",
    [{}, {"valid": "true"}, {"valid": 1}, []],
    ids=["empty-object", "string-true", "integer-one", "json-array"],
)
async def test_commit_validate_body_missing_valid_key_fails_closed_with_503(body):
    """A 200 with valid JSON but no BOOLEAN `valid` key is likewise an
    unanswerable question, not an implicit pass. The truthy non-booleans
    ("true", 1) are the cases a presence or truthiness check would wave
    through, and the array is not an object at all; each must stop before
    the reservation is created and roll the topology back."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}/validate").respond(200, json=body)
        reserve = mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": "res-1"})
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        with pytest.raises(CommitError) as exc:
            await committer.commit_proposal(_req(), "user-bearer", "user-1")

    assert exc.value.status_code == 503
    assert exc.value.message == (
        "Failed to validate topology wireability: response had no boolean 'valid' field"
    )
    assert not reserve.called
    assert rollback.called


# --- the canvas is measured before anything is written (issue #1466) ---


def _many_edges_req(count: int) -> CommitRequest:
    """Two devices and `count` links between them: the canvas grows by a generated id
    and fixed keys per link, far faster than the request does."""
    return _req(
        devices=[
            CommitDevice(role="a", device_id=DEVICE_A),
            CommitDevice(role="b", device_id=str(uuid.uuid4())),
        ],
        edges=[CommitEdge(source_role="a", target_role="b") for _ in range(count)],
    )


# Cabling takes the canvas PUT at MAX_REQUEST_BODY_BYTES plus LARGE_JSON_BODY_BYTES (its
# large-JSON mark, issue #1484); the allowance is shrunk here to keep the canvases small.
_SMALL_ALLOWANCE = 1_000


@respx.mock
async def test_a_canvas_over_the_limit_is_refused_before_anything_is_written(monkeypatch):
    """The commit request is far under the limit, the canvas it builds is not: the 413
    names both numbers, the limit being the setting plus the large-JSON allowance, and
    cabling, reservations, and execution see no call at all."""
    monkeypatch.setattr(config_module.settings, "max_request_body_bytes", 65_536)
    monkeypatch.setattr(committer, "LARGE_JSON_BODY_BYTES", _SMALL_ALLOWANCE)
    req = _many_edges_req(1_000)
    assert len(req.model_dump_json()) < 65_536
    calls = respx.route(host__regex=".*").mock(return_value=httpx.Response(500))
    with pytest.raises(CommitError) as refused:
        await committer.commit_proposal(req, "tok", str(uuid.uuid4()))
    assert refused.value.status_code == 413
    assert "over the 66536-byte request body limit" in str(refused.value.message)
    assert calls.call_count == 0


async def _canvas_bytes(req: CommitRequest) -> int:
    async with httpx.AsyncClient() as client:
        canvas = await _build_canvas_data(client, {}, req)
    # Every generated id has the same length, so the committer's canvas measures the same.
    return committer.canvas_put_bytes(canvas)


@respx.mock
async def test_a_canvas_at_or_under_the_limit_goes_on_to_cabling(monkeypatch):
    """The measure is the PUT body's own encoding: a canvas of exactly the setting plus
    the allowance is sent."""
    req = _many_edges_req(10)
    size = await _canvas_bytes(req)
    monkeypatch.setattr(committer, "LARGE_JSON_BODY_BYTES", _SMALL_ALLOWANCE)
    monkeypatch.setattr(config_module.settings, "max_request_body_bytes", size - _SMALL_ALLOWANCE)
    respx.post(f"{CABLING_URL}/topologies").mock(
        return_value=httpx.Response(201, json={"id": TOPOLOGY_ID})
    )
    put = respx.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(
        return_value=httpx.Response(413, json={"detail": "too large"})
    )
    respx.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(return_value=httpx.Response(204))
    with pytest.raises(CommitError) as failed:
        await committer.commit_proposal(req, "tok", str(uuid.uuid4()))
    assert put.called
    assert failed.value.status_code == 413  # cabling's own refusal, relayed as a 4xx
    sent = put.calls.last.request
    assert len(sent.content) == size == committer.canvas_put_limit()


@respx.mock
async def test_a_canvas_one_byte_over_the_limit_is_refused(monkeypatch):
    req = _many_edges_req(10)
    size = await _canvas_bytes(req)
    monkeypatch.setattr(committer, "LARGE_JSON_BODY_BYTES", _SMALL_ALLOWANCE)
    monkeypatch.setattr(
        config_module.settings, "max_request_body_bytes", size - _SMALL_ALLOWANCE - 1
    )
    calls = respx.route(host__regex=".*").mock(return_value=httpx.Response(500))
    with pytest.raises(CommitError) as refused:
        await committer.commit_proposal(req, "tok", str(uuid.uuid4()))
    assert refused.value.status_code == 413
    assert f"is {size} bytes, over the {size - 1}-byte request body limit" in str(
        refused.value.message
    )
    assert calls.call_count == 0


def test_the_canvas_limit_is_the_setting_plus_the_large_json_allowance():
    """Cabling's canvas PUT is marked with `LARGE_JSON_BODY_BYTES`, which adds to the
    setting both services read; at the defaults a canvas well over the default limit
    (a 1,000-device canvas in the editor's shape is 2361613 bytes) is not refused here."""
    from herd_common.validation_errors import (
        DEFAULT_MAX_REQUEST_BODY_BYTES,
        LARGE_JSON_BODY_BYTES,
    )

    assert committer.LARGE_JSON_BODY_BYTES == LARGE_JSON_BODY_BYTES
    assert committer.canvas_put_limit() == (
        config_module.settings.max_request_body_bytes + LARGE_JSON_BODY_BYTES
    )
    assert committer.canvas_put_limit() > 3 * 1024 * 1024 + DEFAULT_MAX_REQUEST_BODY_BYTES


def test_canvas_put_bytes_is_the_httpx_encoding():
    canvas = {"nodes": [{"label": "café", "n": 1.5}], "edges": []}
    request = httpx.Request("PUT", "http://x", json={"canvas_data": canvas})
    assert committer.canvas_put_bytes(canvas) == len(request.read())
