"""Unit tests for the AI commit flow.

respx is used to stub httpx calls to cabling and reservations. The tests
drive the endpoint through the real committer to verify happy path,
rollback on canvas save failure, and rollback on reservation failure.
"""

import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
import respx
from app import config as config_module
from app.main import app
from app.schemas.generate import COMMIT_MAX_DEVICES
from herd_common.logging import RESERVED_LOG_RECORD_ATTRS
from httpx import ASGITransport, AsyncClient

from tests._json_depth import deep_array, past_the_parser_here

CABLING_URL = config_module.settings.cabling_service_url.rstrip("/")
RESERVATIONS_URL = config_module.settings.reservations_service_url.rstrip("/")
EXECUTION_URL = config_module.settings.execution_service_url.rstrip("/")
INVENTORY_URL = config_module.settings.inventory_service_url.rstrip("/")

TOPOLOGY_ID = "11111111-1111-1111-1111-111111111111"
RESERVATION_ID = "22222222-2222-2222-2222-222222222222"
DEVICE_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
DEVICE_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

VALIDATE_URL = f"{CABLING_URL}/topologies/{TOPOLOGY_ID}/validate"


def _mock_valid_validate(mock):
    """Register a passing commit-time wireability-validate response.

    Every test below that reaches _create_reservation now also crosses the
    new POST /topologies/{id}/validate call first (issue diagnosis option
    3); this stubs it as valid so the existing happy-path assertions are
    unaffected. respx's assert_all_called=True means a route registered but
    never hit fails the test, so this must NOT be added to a test whose flow
    never reaches the validate call (canvas-save failure, topology-create
    failure, or a pre-topology 503).
    """
    return mock.post(VALIDATE_URL).respond(200, json={"valid": True, "invalid_edges": []})


def _mock_devices_found(mock):
    """Inventory's batch read answering every device it is asked for: a commit that
    carries a configuration makes it before any other call (AI-COMMIT-22)."""

    def _found(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["device_ids"]
        return httpx.Response(200, json={"items": [{"id": device_id} for device_id in ids]})

    return mock.post(f"{INVENTORY_URL}/devices/batch").mock(side_effect=_found)


def _user_token() -> str:
    payload = {
        "sub": "8c67a6b0-000a-4000-8000-000000000001",
        "username": "tester",
        "role": "user",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    return jwt.encode(
        payload,
        config_module.settings.secret_key,
        algorithm=config_module.settings.algorithm,
    )


@pytest.fixture
def async_client():
    transport = ASGITransport(app=app)
    return AsyncClient(transport=transport, base_url="http://test")


def _commit_body(**overrides):
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(hours=4)
    body = {
        "topology_name": "AI proposal test",
        "purpose": "HA pair demo",
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "devices": [
            {"role": "fw-a", "device_id": DEVICE_A, "position": {"x": 100, "y": 100}},
            {"role": "fw-b", "device_id": DEVICE_B, "position": {"x": 300, "y": 100}},
        ],
        "edges": [{"source_role": "fw-a", "target_role": "fw-b", "layer": "L2"}],
    }
    body.update(overrides)
    return body


async def test_commit_requires_auth(async_client):
    async with async_client as client:
        resp = await client.post("/commit", json=_commit_body())
    assert resp.status_code == 401


async def test_commit_rejects_missing_devices(async_client):
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/commit", json=_commit_body(devices=[]), headers=headers)
    assert resp.status_code == 422


def _devices(count: int) -> list[dict]:
    return [{"role": f"d{i}", "device_id": str(uuid.UUID(int=i))} for i in range(count)]


async def test_commit_of_more_devices_than_a_reservation_takes_calls_no_service(async_client):
    """Issue #2041: 201 devices are refused at `devices` before the first upstream call.
    The element edge would make the port read of inventory the first one."""
    body = _commit_body(
        devices=_devices(COMMIT_MAX_DEVICES + 1),
        elements=[{"role": "seg", "element_type": "vlan_segment", "label": "Seg"}],
        edges=[{"source_role": "d0", "target_role": "seg", "layer": "L2"}],
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    with respx.mock(assert_all_mocked=False) as mock:
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
        assert mock.calls.call_count == 0
    assert resp.status_code == 422
    assert [(e["type"], e["loc"]) for e in resp.json()["detail"]] == [
        ("too_long", ["body", "devices"])
    ]


async def test_commit_of_as_many_devices_as_a_reservation_takes_books_them_all(async_client):
    devices = _devices(COMMIT_MAX_DEVICES)
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        booked = mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post(
                "/commit", json=_commit_body(devices=devices, edges=[]), headers=headers
            )
    assert resp.status_code == 200, resp.text
    sent = json.loads(booked.calls[0].request.content)["device_ids"]
    assert sent == [d["device_id"] for d in devices]


async def test_commit_rejects_end_before_start(async_client):
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    end = start - timedelta(hours=1)
    body = _commit_body(start_time=start.isoformat(), end_time=end.isoformat())
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422


# (start form, end form): a naive time against an aware one in both directions, both
# naive, and a non-UTC offset against a naive time. A naive time names UTC.
_PAIRS = [("naive", "Z"), ("Z", "naive"), ("naive", "naive"), ("+05:30", "naive")]
_TZ = {"naive": None, "Z": timezone.utc, "+05:30": timezone(timedelta(hours=5, minutes=30))}


def _written(instant: datetime, form: str) -> str:
    tz = _TZ[form]
    if tz is None:
        return instant.replace(tzinfo=None).isoformat()
    text = instant.astimezone(tz).isoformat()
    return text.replace("+00:00", "Z") if form == "Z" else text


@pytest.mark.parametrize(("start_form", "end_form"), _PAIRS)
@pytest.mark.parametrize("gap", [timedelta(0), -timedelta(microseconds=1)], ids=["equal", "before"])
async def test_commit_compares_the_instants_whatever_the_forms(
    async_client, start_form, end_form, gap
):
    """An end at or before the start is refused for every pair of forms, never a 500."""
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    body = _commit_body(
        start_time=_written(start, start_form), end_time=_written(start + gap, end_form)
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422, resp.text
    assert [e["msg"] for e in resp.json()["detail"]] == [
        "Value error, end_time must be after start_time"
    ]


@pytest.mark.parametrize(("start_form", "end_form"), _PAIRS)
async def test_commit_forwards_the_times_as_written_whatever_the_forms(
    async_client, start_form, end_form
):
    """An end one microsecond after the start passes, and reservations receives each
    time as the caller wrote it (a naive one still naive): reservations converts them."""
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    texts = (_written(start, start_form), _written(start + timedelta(microseconds=1), end_form))
    captured: dict = {}

    def _capture_reservation(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured.update(_json.loads(request.content))
        return httpx.Response(201, json={"id": RESERVATION_ID})

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(
            201, json={"id": TOPOLOGY_ID, "name": "AI proposal test"}
        )
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(
            200, json={"id": TOPOLOGY_ID, "canvas_data": {}}
        )
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").mock(side_effect=_capture_reservation)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        body = _commit_body(start_time=texts[0], end_time=texts[1])
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200, resp.text
    assert (captured["start_time"], captured["end_time"]) == tuple(
        datetime.fromisoformat(t).isoformat() for t in texts
    )
    assert [
        datetime.fromisoformat(captured[k]).tzinfo is None for k in ("start_time", "end_time")
    ] == [
        start_form == "naive",
        end_form == "naive",
    ]


async def test_commit_happy_path_creates_topology_and_reservation(async_client):
    captured_canvas: dict = {}

    def _capture_canvas(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured_canvas.update(_json.loads(request.content))
        return httpx.Response(200, json={"id": TOPOLOGY_ID, "canvas_data": {}})

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(
            201, json={"id": TOPOLOGY_ID, "name": "AI proposal test"}
        )
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(side_effect=_capture_canvas)
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["topology_id"] == TOPOLOGY_ID
    assert body["reservation_id"] == RESERVATION_ID
    assert body["config_results"] == []

    # Canvas includes a node per proposed device and one edge with the chosen layer
    canvas = captured_canvas["canvas_data"]
    assert len(canvas["nodes"]) == 2
    assert {n["data"]["device"]["id"] for n in canvas["nodes"]} == {DEVICE_A, DEVICE_B}
    assert len(canvas["edges"]) == 1
    assert canvas["edges"][0]["data"]["layer"] == "L2"


async def test_commit_with_element_produces_canvas_with_element_and_attachment(async_client):
    """A request carrying an element results in a canvas PUT whose body
    includes the element node and a device-sourced attachment edge (issue
    #632). The committer fetches the device's ports from inventory to pick
    the attachment port (D2)."""
    captured_canvas: dict = {}

    def _capture_canvas(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured_canvas.update(_json.loads(request.content))
        return httpx.Response(200, json={"id": TOPOLOGY_ID, "canvas_data": {}})

    body = _commit_body(
        devices=[{"role": "fw-a", "device_id": DEVICE_A, "position": {"x": 100, "y": 100}}],
        elements=[
            {
                "role": "mgmt-seg",
                "element_type": "vlan_segment",
                "label": "Mgmt VLAN",
                "attrs": {"vlan_id": 100},
            }
        ],
        edges=[{"source_role": "fw-a", "target_role": "mgmt-seg", "layer": "L2"}],
    )
    inventory_url = config_module.settings.inventory_service_url.rstrip("/")

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{inventory_url}/devices/{DEVICE_A}/ports").respond(
            200, json=[{"id": "00000000-0000-4000-8000-000000000001", "name": "eth1"}]
        )
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").mock(side_effect=_capture_canvas)
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200, resp.text

    canvas = captured_canvas["canvas_data"]
    element_nodes = [n for n in canvas["nodes"] if n["type"] == "networkElementNode"]
    device_nodes = [n for n in canvas["nodes"] if n["type"] == "deviceNode"]
    assert len(element_nodes) == 1
    assert len(device_nodes) == 1
    assert element_nodes[0]["data"]["element"]["element_type"] == "vlan_segment"
    assert element_nodes[0]["data"]["element"]["label"] == "Mgmt VLAN"

    assert len(canvas["edges"]) == 1
    edge = canvas["edges"][0]
    assert edge["source"] == device_nodes[0]["id"]
    assert edge["target"] == element_nodes[0]["id"]
    assert edge["data"]["source_port_name"] == "eth1"
    assert edge["data"]["source_port_id"] == "00000000-0000-4000-8000-000000000001"


async def test_commit_rolls_back_topology_when_canvas_save_fails(async_client):
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(500, json={"detail": "db boom"})
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 500
    assert "db boom" in resp.json()["detail"]
    assert rollback.called


async def test_commit_rolls_back_topology_when_reservation_fails(async_client):
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(
            409, json={"detail": "conflicts with another reservation"}
        )
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 409
    assert "conflicts" in resp.json()["detail"]
    assert rollback.called


# --- A reservation lost to another booking in the window (issue #2140) ------
#
# Reservations' window-conflict 409 names devices by id in its sentence and
# carries the structured `conflicts` beside it (RES-CONFLICT-6). The commit
# relays the list, rebuilt field by field, so the dialog names each device it
# proposed; the sentence stays in `message`, with the proposal role in place of a
# device's id (issue #2197).

_SENTENCE = f"Time conflict: devices ['{DEVICE_B}'] already reserved in the requested window"
_SENTENCE_BY_ROLE = _SENTENCE.replace(DEVICE_B, "fw-b")


def _conflict_entry(**overrides):
    entry = {
        "device_id": DEVICE_B,
        "free_at": "2030-01-07T12:00:00Z",
        "free_at_is_lower_bound": False,
        "busy": [{"start_time": "2030-01-07T10:00:00Z", "end_time": "2030-01-07T12:00:00Z"}],
    }
    entry.update(overrides)
    return entry


async def _commit_against_reservations_answer(async_client, status, body, commit_body=None):
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        answer = {"content": body} if isinstance(body, bytes) else {"json": body}
        mock.post(f"{RESERVATIONS_URL}/").respond(status, **answer)
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=commit_body or _commit_body(), headers=headers)
    assert rollback.called
    return resp


def _only_record(caplog, event):
    """(the one record of `event`, its `extra` fields), with nothing beside the name in
    its message."""
    [record] = [r for r in caplog.records if r.msg == event]
    assert not record.args
    assert record.exc_info is None
    return record, {k: v for k, v in vars(record).items() if k not in RESERVED_LOG_RECORD_ATTRS}


async def test_commit_relays_a_window_conflict_as_its_structured_list(async_client):
    """The 409 keeps its status and answers `{error, message, conflicts}`: each
    entry has only the four fields it is checked for, so a key reservations might
    add (a holder, a reservation id) is never relayed."""
    entry = _conflict_entry(owner_name="mallory", reservation_id="r-secret")
    entry["busy"][0]["holder"] = "mallory"
    resp = await _commit_against_reservations_answer(
        async_client,
        409,
        {"detail": _SENTENCE, "conflicts": [entry], "holders": ["mallory"]},
    )
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": {
            "error": "reservation_window_conflict",
            "message": f"Failed to create reservation: {_SENTENCE_BY_ROLE}",
            "conflicts": [_conflict_entry()],
        }
    }
    assert "mallory" not in resp.text
    assert "r-secret" not in resp.text


async def test_commit_relays_every_conflict_in_reservations_order(async_client):
    later = _conflict_entry(
        device_id=DEVICE_A,
        free_at="2030-01-09T08:30:00Z",
        free_at_is_lower_bound=True,
        busy=[],
    )
    resp = await _commit_against_reservations_answer(
        async_client, 409, {"detail": _SENTENCE, "conflicts": [_conflict_entry(), later]}
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["conflicts"] == [_conflict_entry(), later]


async def test_commit_relays_an_entry_of_the_device_id_alone_beside_one_with_times(async_client):
    """Reservations gives no times of a device in an entry that holds its id alone; any
    other key of it is not relayed, and the entry beside it keeps its times."""
    alone = {"device_id": DEVICE_A, "owner_name": "mallory"}
    resp = await _commit_against_reservations_answer(
        async_client, 409, {"detail": _SENTENCE, "conflicts": [alone, _conflict_entry()]}
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "reservation_window_conflict"
    assert resp.json()["detail"]["conflicts"] == [{"device_id": DEVICE_A}, _conflict_entry()]


@pytest.mark.parametrize(
    ("proposed", "refused"),
    [
        (DEVICE_B.upper(), DEVICE_B),
        (DEVICE_B, DEVICE_B.upper()),
    ],
    ids=["the commit spells it in upper case", "reservations spells it in upper case"],
)
async def test_commit_matches_a_device_spelled_another_way_as_the_same_uuid(
    async_client, proposed, refused
):
    """A device id is compared as a UUID, so a second spelling of one of the
    commit's own devices still gets the structured relay, in reservations' spelling."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(
            409,
            json={"detail": _SENTENCE, "conflicts": [_conflict_entry(device_id=refused)]},
        )
        mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        body = _commit_body()
        body["devices"][1]["device_id"] = proposed
        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "reservation_window_conflict"
    assert resp.json()["detail"]["conflicts"] == [_conflict_entry(device_id=refused)]


@pytest.mark.parametrize(
    ("case", "body"),
    [
        ("no conflicts list", {"detail": _SENTENCE}),
        ("an empty conflicts list", {"detail": _SENTENCE, "conflicts": []}),
        ("a conflicts value that is not a list", {"detail": _SENTENCE, "conflicts": {}}),
        ("an entry that is not an object", {"detail": _SENTENCE, "conflicts": ["x"]}),
        (
            "a device this commit did not propose",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(device_id="cccccccc-0000")]},
        ),
        (
            "a device id that is not a UUID",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(device_id="fw-b")]},
        ),
        (
            "a device id that is not text",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(device_id=7)]},
        ),
        ("no free_at", {"detail": _SENTENCE, "conflicts": [_conflict_entry(free_at=None)]}),
        (
            "a free_at that names no instant",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(free_at="soon")]},
        ),
        (
            "a run time that names no instant",
            {
                "detail": _SENTENCE,
                "conflicts": [
                    _conflict_entry(busy=[{"start_time": "x", "end_time": "2030-01-07T12:00:00Z"}])
                ],
            },
        ),
        (
            "a flag that is not a boolean",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(free_at_is_lower_bound="no")]},
        ),
        (
            "runs that are not a list",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(busy={})]},
        ),
        (
            "a run that is not an object",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(busy=["x"])]},
        ),
        (
            "a run with no end",
            {
                "detail": _SENTENCE,
                "conflicts": [_conflict_entry(busy=[{"start_time": "2030-01-07T10:00:00Z"}])],
            },
        ),
        (
            "some of the times and not the others",
            {"detail": _SENTENCE, "conflicts": [{"device_id": DEVICE_B, "busy": []}]},
        ),
        (
            "times that are null",
            {
                "detail": _SENTENCE,
                "conflicts": [
                    _conflict_entry(free_at=None, free_at_is_lower_bound=None, busy=None)
                ],
            },
        ),
        (
            "the id alone of a device this commit did not propose",
            {
                "detail": _SENTENCE,
                "conflicts": [{"device_id": "cccccccc-0000-4000-8000-000000000000"}],
            },
        ),
        (
            "one good entry beside one bad",
            {"detail": _SENTENCE, "conflicts": [_conflict_entry(), _conflict_entry(busy=None)]},
        ),
    ],
)
async def test_commit_keeps_the_text_relay_for_a_409_it_cannot_read(async_client, case, body):
    resp = await _commit_against_reservations_answer(async_client, 409, body)
    assert resp.status_code == 409, case
    shown = str(body["detail"]).replace(DEVICE_B, "fw-b")
    assert resp.json()["detail"] == f"Failed to create reservation: {shown}", case


async def test_commit_reads_a_conflicts_list_only_beside_a_sentence(async_client):
    resp = await _commit_against_reservations_answer(
        async_client, 409, {"detail": ["x"], "conflicts": [_conflict_entry()]}
    )
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": "Failed to create reservation: the reason cannot be shown here (HTTP 409)"
    }


async def test_commit_keeps_the_text_relay_for_another_status_with_a_conflicts_list(async_client):
    resp = await _commit_against_reservations_answer(
        async_client, 422, {"detail": _SENTENCE, "conflicts": [_conflict_entry()]}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"Failed to create reservation: {_SENTENCE_BY_ROLE}"


async def test_commit_names_a_device_reservations_did_not_find_by_its_role(async_client):
    """Issue #2152: `missing_device_ids` beside the refusal's sentence is read back into
    the proposal's roles, so no id reaches the dialog. The commit sends the id in upper
    case here, and reservations answers its canonical form."""
    commit = _commit_body()
    lost = commit["devices"][1]
    lost["device_id"] = DEVICE_B.upper()
    assert lost["device_id"] != DEVICE_B
    sentence = f"Device {DEVICE_B} not found in inventory"
    resp = await _commit_against_reservations_answer(
        async_client,
        422,
        {"detail": sentence, "missing_device_ids": [DEVICE_B]},
        commit_body=commit,
    )
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": f"Failed to create reservation: {lost['role']} not found in inventory"
    }


@pytest.mark.parametrize("missing", [None, "x", [], ["not-a-device-of-the-commit"], [{}]])
async def test_commit_keeps_the_text_relay_for_missing_ids_it_cannot_read(async_client, missing):
    resp = await _commit_against_reservations_answer(
        async_client, 422, {"detail": "a sentence", "missing_device_ids": missing}
    )
    assert resp.json() == {"detail": "Failed to create reservation: a sentence"}


# --- Lines reservations finds unwireable after the commit's own check (issue #2197) ---
#
# Cabling can change between the commit's wiring check and its booking. Reservations
# then refuses with a sentence that names the lines by id, and `unreachable_edges`
# beside it names each line's two devices (RES-CREATE-23).

LINE_ID = "0b9f7d52-8f2e-4c53-9a53-2f8f0f6f7a11"
FOREIGN_DEVICE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
_UNREACHABLE = f"Topology has unreachable edges in the cabling graph: {LINE_ID} (no_path)"
_LINES_NOT_WIREABLE = (
    "Failed to create reservation: one or more proposed connections cannot be wired with "
    "the current cabling"
)
_ANY_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}", re.IGNORECASE)


def _unreachable_edge(**overrides):
    return {
        "source_device_id": DEVICE_A,
        "target_device_id": DEVICE_B,
        "reason": "no_path",
        **overrides,
    }


async def test_commit_names_lines_the_booking_found_unwireable_as_its_own_check_does(async_client):
    """The answer is the commit's own `topology_unwireable` detail, by role, rebuilt from
    the three fields; the topology is deleted (`_commit_against_reservations_answer`)."""
    resp = await _commit_against_reservations_answer(
        async_client,
        422,
        {
            "detail": _UNREACHABLE,
            "unreachable_edges": [
                _unreachable_edge(edge_id=LINE_ID, owner_name="mallory"),
                _unreachable_edge(
                    source_device_id=DEVICE_B.upper(),
                    target_device_id=DEVICE_A,
                    reason="no_port_path",
                ),
            ],
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "topology_unwireable",
        "invalid_edges": [
            {"edge_id": "", "source_role": "fw-a", "target_role": "fw-b", "reason": "no_path"},
            {"edge_id": "", "source_role": "fw-b", "target_role": "fw-a", "reason": "no_port_path"},
        ],
        "message": (
            "2 proposed connections cannot be wired with the current cabling; see "
            "invalid_edges for which ones and why."
        ),
    }
    assert not _ANY_ID.search(resp.text)
    assert "mallory" not in resp.text


_UNREADABLE_EDGES = {
    "an empty list": [],
    "not a list": {},
    "an entry that is not an object": ["x"],
    "a device this commit did not propose": [_unreachable_edge(target_device_id=FOREIGN_DEVICE)],
    "no source device": [_unreachable_edge(source_device_id=None)],
    "no target device": [_unreachable_edge(target_device_id=None)],
    "a device id that is not a UUID": [_unreachable_edge(source_device_id="fw-a")],
    "no reason": [_unreachable_edge(reason=None)],
    "a blank reason": [_unreachable_edge(reason="")],
    "a reason that is not text": [_unreachable_edge(reason=["no_path"])],
    "a reason that holds an id": [_unreachable_edge(reason=f"{LINE_ID} is gone")],
    "one good entry beside one bad": [
        _unreachable_edge(),
        _unreachable_edge(source_device_id=FOREIGN_DEVICE),
    ],
}


@pytest.mark.parametrize("case", sorted(_UNREADABLE_EDGES))
async def test_commit_answers_fixed_words_for_unreachable_edges_it_cannot_read(
    async_client, caplog, case
):
    """One warning says so, with a fixed code and the status, nothing of the body."""
    with caplog.at_level("WARNING"):
        resp = await _commit_against_reservations_answer(
            async_client,
            422,
            {"detail": _UNREACHABLE, "unreachable_edges": _UNREADABLE_EDGES[case]},
        )
    assert resp.status_code == 422
    assert resp.json() == {"detail": _LINES_NOT_WIREABLE}
    _record, extra = _only_record(caplog, "ai_commit_refusal_unreadable")
    assert extra == {"status_code": 422, "reason": "wrong_field"}


def _too_deep_422() -> bytes:
    deep = past_the_parser_here(deep_array)
    return b'{"detail": "a sentence", "unreachable_edges": ' + deep + b"}"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_too_deep_422, "too_deep"),
        (lambda: b'["a sentence"]', "wrong_type"),
        (lambda: b'"a sentence"', "wrong_type"),
        (lambda: b"null", "wrong_type"),
        (lambda: b"busy", "not_json"),
    ],
    ids=["nested too deep", "a list", "a string", "null", "not JSON"],
)
async def test_commit_answers_fixed_words_for_a_422_body_it_cannot_read(
    async_client, caplog, body, reason
):
    """A body `read_json_body` cannot hand back as an object says nothing of its cause, so
    neither does the answer: 422, fixed words, the topology deleted, one warning."""
    with caplog.at_level("WARNING"):
        resp = await _commit_against_reservations_answer(async_client, 422, body())
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": "Failed to create reservation: the reason cannot be shown here (HTTP 422)"
    }
    _record, extra = _only_record(caplog, "ai_commit_refusal_unreadable")
    assert extra == {"status_code": 422, "reason": reason}


@pytest.mark.parametrize("status", [409, 422])
async def test_commit_takes_unreachable_edges_only_from_a_422(async_client, status):
    resp = await _commit_against_reservations_answer(
        async_client, status, {"detail": "a sentence", "unreachable_edges": [_unreachable_edge()]}
    )
    assert resp.status_code == status
    detail = resp.json()["detail"]
    if status == 422:
        assert detail["error"] == "topology_unwireable"
    else:
        assert detail == "Failed to create reservation: a sentence"


# --- No refusal shows an id (issue #2197, AI-COMMIT-21) -------------------------------

SIX_IDS = [str(uuid.UUID(int=n)) for n in range(1, 7)]


# `withheld` is the ids the log names, None for a text that is shown.
@pytest.mark.parametrize(
    ("status", "detail", "shown", "withheld"),
    [
        (422, _UNREACHABLE, None, [LINE_ID]),
        (422, {"error": "busy", "message": f"line {LINE_ID} is busy"}, None, [LINE_ID]),
        (422, f"Device {FOREIGN_DEVICE} not found in inventory", None, [FOREIGN_DEVICE]),
        (422, f"{DEVICE_A} and {LINE_ID}", None, [LINE_ID]),
        (409, f"line {LINE_ID.replace('-', '').upper()}", None, [LINE_ID]),
        (422, f"lines {', '.join(SIX_IDS)}", None, SIX_IDS),
        (422, f"Device {DEVICE_B.upper()} is busy", "Device fw-b is busy", None),
        (422, f"{DEVICE_B} then {DEVICE_A}", "fw-b then fw-a", None),
        (503, "inventory is down", "inventory is down", None),
    ],
    ids=[
        "a line, with no list beside it",
        "a structured message",
        "a device of someone else",
        "a device of the commit beside a line",
        "an id with no hyphens",
        "six lines",
        "a device of the commit in upper case",
        "two devices of the commit",
        "no id at all",
    ],
)
async def test_a_refused_booking_never_shows_an_id(
    async_client, caplog, status, detail, shown, withheld
):
    """A withheld text is logged with the status, the count, and the first five ids, and
    is itself nowhere in the record."""
    with caplog.at_level("WARNING"):
        resp = await _commit_against_reservations_answer(async_client, status, {"detail": detail})
    assert resp.status_code == status
    text = shown or f"the reason cannot be shown here (HTTP {status})"
    assert resp.json() == {"detail": f"Failed to create reservation: {text}"}
    if withheld is None:
        assert "ai_commit_upstream_text_withheld" not in caplog.text
        return
    record, extra = _only_record(caplog, "ai_commit_upstream_text_withheld")
    assert extra == {"status_code": status, "ids": withheld[:5], "id_count": len(withheld)}
    assert not [k for k, v in vars(record).items() if str(detail) in str(v)]


@pytest.mark.parametrize("step", ["create", "save", "validate"])
async def test_a_refused_topology_step_never_shows_an_id(async_client, step):
    refusal = httpx.Response(409, json={"detail": f"topology {TOPOLOGY_ID} is locked"})
    with respx.mock(assert_all_called=False) as mock:
        create = mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        save = mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        validate = _mock_valid_validate(mock)
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        {"create": create, "save": save, "validate": validate}[step].mock(return_value=refusal)
        async with async_client as client:
            resp = await client.post(
                "/commit",
                json=_commit_body(),
                headers={"Authorization": f"Bearer {_user_token()}"},
            )
        assert rollback.called is (step != "create")
    prefix = {
        "create": "Failed to create topology",
        "save": "Failed to save canvas",
        "validate": "Failed to validate topology",
    }[step]
    assert resp.status_code == 409
    assert resp.json() == {"detail": f"{prefix}: the reason cannot be shown here (HTTP 409)"}


@pytest.mark.parametrize(
    ("status", "detail", "error"),
    [
        (404, f"Device {DEVICE_A} not found", "Device fw-a not found"),
        (
            409,
            {"error": "device_has_no_driver", "message": f"Device {DEVICE_A} has no driver"},
            "Device fw-a has no driver",
        ),
        (404, f"Template {LINE_ID} not found", "the reason cannot be shown here (HTTP 404)"),
    ],
    ids=["its device", "a structured message", "a template"],
)
async def test_a_refused_config_push_never_shows_an_id(async_client, status, detail, error):
    body = _commit_body(apply_configs=True)
    body["devices"][0].update(config={"vlan": 10}, connection_type="Management")
    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        mock.post(f"{EXECUTION_URL}/execute").respond(status, json={"detail": detail})
        async with async_client as client:
            resp = await client.post(
                "/commit", json=body, headers={"Authorization": f"Bearer {_user_token()}"}
            )
    assert resp.status_code == 200, resp.text
    result = resp.json()["config_results"][0]
    assert (result["status"], result["error"]) == ("failed", error)


# --- Commit-time wireability fail-fast (diagnosis option 3) --------------
#
# Before this, an AI proposal whose edges have no physical cable path was
# only caught when reservations' own create-time validate 422ed with an
# opaque string detail; the reservation-create call never even runs now,
# because cabling's own /validate is checked right after the canvas save.


async def test_commit_rejects_unwireable_topology_with_structured_detail(async_client):
    """An invalid canvas (no physical path between two proposed devices)
    fails the commit with a structured 422 naming the proposal's ROLES (not
    node or device ids, which mean nothing to the user), deletes the
    topology, and never reaches reservation creation."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(VALIDATE_URL).respond(
            200,
            json={
                "valid": False,
                "invalid_edges": [
                    {
                        "edge_id": "e1",
                        "source_device_id": DEVICE_A,
                        "target_device_id": DEVICE_B,
                        "layer": "L2",
                        "reason": "no_path",
                    },
                    # An id outside the proposal is never shown (issue #2152).
                    {
                        "edge_id": "e2",
                        "source_device_id": str(uuid.uuid4()),
                        "target_device_id": None,
                        "layer": "L2",
                        "reason": "missing_device",
                    },
                ],
            },
        )
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        # No /reservations/ route registered: if the committer reached it
        # anyway, respx would raise for the unmocked call.

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["error"] == "topology_unwireable"
    assert detail["invalid_edges"] == [
        {"edge_id": "e1", "source_role": "fw-a", "target_role": "fw-b", "reason": "no_path"},
        {
            "edge_id": "e2",
            "source_role": "unknown",
            "target_role": "unknown",
            "reason": "missing_device",
        },
    ]
    assert "2" in detail["message"]
    assert rollback.called


async def test_commit_names_an_unwireable_line_of_a_device_sent_in_upper_case(async_client):
    """Cabling answers a device's canonical id, whatever form the commit sent."""
    body = _commit_body()
    body["devices"][0]["device_id"] = DEVICE_A.upper()
    edge = {
        "edge_id": "e1",
        "source_device_id": DEVICE_A,
        "target_device_id": DEVICE_B,
        "reason": "no_path",
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(VALIDATE_URL).respond(200, json={"valid": False, "invalid_edges": [edge]})
        mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        async with async_client as client:
            resp = await client.post(
                "/commit", json=body, headers={"Authorization": f"Bearer {_user_token()}"}
            )
    [line] = resp.json()["detail"]["invalid_edges"]
    assert (line["source_role"], line["target_role"]) == ("fw-a", "fw-b")


async def test_commit_validate_5xx_fails_closed_with_503(async_client):
    """cabling failing to answer the wireability question at all is not the
    same as a clean pass (#717's fail-closed rule): 503, rollback, no
    reservation created."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(VALIDATE_URL).respond(503, json={"detail": "cabling db unavailable"})
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 503
    # Issue #1036: the status, never the upstream body.
    assert resp.json()["detail"] == (
        "Failed to validate topology wireability: cabling answered HTTP 503"
    )
    assert "cabling db unavailable" not in resp.text
    assert rollback.called


async def test_commit_validate_transport_failure_fails_closed_with_503(async_client):
    """An unreachable cabling service during validate is the same failure
    class as a 5xx: fail closed rather than silently proceeding to create a
    reservation for a topology that was never actually checked."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(VALIDATE_URL).mock(
            side_effect=httpx.ConnectError("connect failed to http://cabling:8000")
        )
        rollback = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 503
    # Issue #1036: a fixed detail, never the transport error's URL-bearing text.
    assert resp.json()["detail"] == ("Failed to validate topology wireability: cabling unreachable")
    assert "http://cabling" not in resp.text
    assert "cabling unreachable" in resp.json()["detail"]
    assert rollback.called


async def test_commit_surfaces_topology_create_failure_without_rollback(async_client):
    """If the first create fails, there is nothing to roll back."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(403, json={"detail": "not authorized"})

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 403
    assert "not authorized" in resp.json()["detail"]


async def test_commit_aborts_with_503_when_ports_fetch_hits_5xx(async_client):
    """A 5xx from inventory's ports endpoint means inventory could not
    answer, not that the device is portless (issue #717): the commit must
    fail closed with no topology created, never silently drop the user's
    approved element attachment. The ports fetch runs before topology
    creation, so no cabling route is registered here at all; if the
    committer reached it anyway, respx would raise for the unmocked call."""
    body = _commit_body(
        devices=[{"role": "fw-a", "device_id": DEVICE_A, "position": {"x": 100, "y": 100}}],
        elements=[
            {
                "role": "mgmt-seg",
                "element_type": "vlan_segment",
                "label": "Mgmt VLAN",
                "attrs": {"vlan_id": 100},
            }
        ],
        edges=[{"source_role": "fw-a", "target_role": "mgmt-seg", "layer": "L2"}],
    )
    inventory_url = config_module.settings.inventory_service_url.rstrip("/")

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{inventory_url}/devices/{DEVICE_A}/ports").respond(
            503, json={"detail": "inventory unavailable"}
        )

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 503
    # The proposal's role for the device (issue #2152) and the status, never the
    # device's id or the upstream body (issue #1036).
    assert resp.json() == {"detail": "Failed to fetch ports for fw-a: inventory answered HTTP 503"}
    assert "inventory unavailable" not in resp.text


@pytest.mark.timeout(30)
async def test_commit_port_reads_past_their_deadline_are_503_before_any_write(
    async_client, monkeypatch
):
    """AI-COMMIT-6 through the route (issue #2016): inventory answers each of three
    attaching devices' port reads only after 5 s; with the port-read deadline at 50 ms
    the commit answers the transport failure's 503 for the first device after one read,
    before inventory's answer would have come, and nothing reaches cabling or
    reservations (no route of theirs is registered, so respx would raise on a call)."""
    import asyncio
    import time

    from app.services import committer

    monkeypatch.setattr(committer, "PORT_READS_DEADLINE_SECONDS", 0.05)
    slow_seconds = 5.0
    device_ids = [str(uuid.UUID(int=i + 1)) for i in range(3)]
    body = _commit_body(
        devices=[{"role": f"dev-{i}", "device_id": d} for i, d in enumerate(device_ids)],
        elements=[{"role": "seg", "element_type": "vlan_segment", "label": "S", "attrs": {}}],
        edges=[
            {"source_role": f"dev-{i}", "target_role": "seg", "layer": "L2"}
            for i in range(len(device_ids))
        ],
    )
    inventory_url = config_module.settings.inventory_service_url.rstrip("/")
    asked: list[httpx.Request] = []

    async def _late(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        await asyncio.sleep(slow_seconds)
        return httpx.Response(
            200, json=[{"id": "00000000-0000-4000-8000-000000000001", "name": "eth1"}]
        )

    started = time.monotonic()
    with respx.mock(assert_all_called=False) as mock:
        for device_id in device_ids:
            mock.get(f"{inventory_url}/devices/{device_id}/ports").mock(side_effect=_late)
        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
    elapsed = time.monotonic() - started

    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": "Failed to fetch ports for dev-0"}
    assert len(asked) == 1
    assert elapsed < slow_seconds


async def test_commit_apply_configs_calls_execution_per_device(async_client):
    """When apply_configs=true, /execute is called per device with a config."""
    execute_bodies: list[dict] = []

    def _capture_execute(request: httpx.Request) -> httpx.Response:
        import json as _json

        execute_bodies.append(_json.loads(request.content))
        return httpx.Response(
            201,
            json={
                "id": "33333333-3333-3333-3333-333333333333",
                "status": "SUCCESS",
            },
        )

    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10, "ip": "10.0.0.1/24"},
                "connection_type": "Management",
            },
            {"role": "fw-b", "device_id": DEVICE_B},
        ],
        apply_configs=True,
    )

    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=_capture_execute)

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200, resp.text
    results = resp.json()["config_results"]
    assert len(results) == 2
    by_role = {r["role"]: r for r in results}
    assert by_role["fw-a"]["status"] == "success"
    assert by_role["fw-a"]["run_id"] == "33333333-3333-3333-3333-333333333333"
    assert by_role["fw-b"]["status"] == "skipped"

    # Only one /execute call, for the device with config
    assert len(execute_bodies) == 1
    called = execute_bodies[0]
    assert called["device_id"] == DEVICE_A
    assert called["action"] == "configure"
    assert called["reservation_id"] == RESERVATION_ID
    assert called["method_kwargs"] == {"vlan": 10, "ip": "10.0.0.1/24"}


async def test_commit_apply_configs_records_failure_without_rollback(async_client):
    """A 403 from /execute is reported as a failed config result, not a rollback."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
                "connection_type": "Management",
            }
        ],
        edges=[],
        apply_configs=True,
    )

    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        mock.post(f"{EXECUTION_URL}/execute").respond(403, json={"detail": "admin required"})

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200, resp.text
    body_out = resp.json()
    assert body_out["topology_id"] == TOPOLOGY_ID
    assert body_out["reservation_id"] == RESERVATION_ID
    results = body_out["config_results"]
    assert len(results) == 1
    assert results[0]["status"] == "failed"
    assert "admin required" in (results[0]["error"] or "")


async def test_commit_skips_execution_when_apply_configs_false(async_client):
    """apply_configs=false means /execute is not called, even if configs exist."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
                "connection_type": "Management",
            }
        ],
        edges=[],
        apply_configs=False,
    )

    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        # No /execute route is registered; if it's called, respx raises.

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200
    assert resp.json()["config_results"] == []


async def test_commit_forwards_user_jwt_to_upstream(async_client):
    captured_headers: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        captured_headers["topology"] = request.headers.get("authorization", "")
        return httpx.Response(201, json={"id": TOPOLOGY_ID})

    def _capture_validate(request: httpx.Request) -> httpx.Response:
        captured_headers["validate"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"valid": True, "invalid_edges": []})

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").mock(side_effect=_capture)
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        mock.post(VALIDATE_URL).mock(side_effect=_capture_validate)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})

        token = _user_token()
        headers = {"Authorization": f"Bearer {token}"}
        async with async_client as client:
            resp = await client.post("/commit", json=_commit_body(), headers=headers)

    assert resp.status_code == 200
    assert captured_headers["topology"] == f"Bearer {token}"
    assert captured_headers["validate"] == f"Bearer {token}"


# --- Config validation (B8): LLM-proposed kwargs must match the registry ---


async def test_commit_rejects_config_without_connection_type(async_client):
    """Config present but connection_type missing -> 422 before any upstream write."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
            }
        ],
        edges=[],
    )
    # No respx mock: a 422 must be returned before any upstream call fires.
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422
    assert "connection_type" in resp.json()["detail"]


async def test_commit_rejects_config_on_unsupported_connection_type(async_client):
    """Config on a connection_type without a configure schema -> 422."""
    body = _commit_body(
        devices=[
            {
                "role": "sw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
                "connection_type": "Layer 1 Switch",
            }
        ],
        edges=[],
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    async with async_client as client:
        resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422
    assert "Layer 1 Switch" in resp.json()["detail"]


async def test_commit_rejects_unknown_config_key(async_client):
    """Config with a key not in the Management schema -> 422."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"admin_password": "sneaky"},
                "connection_type": "Management",
            }
        ],
        edges=[],
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    # Only the device read is registered: any other call fails the test.
    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422
    # jsonschema's additionalProperties error mentions the offending key.
    assert "admin_password" in resp.json()["detail"]


async def test_commit_rejects_out_of_range_vlan(async_client):
    """Vlan outside 1..4094 -> 422."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 9999},
                "connection_type": "Management",
            }
        ],
        edges=[],
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    # Only the device read is registered: any other call fails the test.
    with respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422


_CANARY = "S3cr3t-Canary-9d1e"


@pytest.mark.parametrize(
    ("connection_type", "config", "expected"),
    [
        ("Management", {"vlan": 918273645}, "at vlan: must be at most 4094"),
        (
            "Management",
            {"hostname": _CANARY * 10},
            "at hostname: must be at most 128 characters long",
        ),
        (
            "Management",
            {"description": [f"enable password {_CANARY}"]},
            "at description: must be of type string",
        ),
        (
            "Layer 3 Switch",
            {"interfaces": [{"name": "eth0", "zone": _CANARY}]},
            "at interfaces[0].zone: must be one of 'trust', 'untrust', 'dmz'",
        ),
    ],
    ids=["vlan-maximum", "hostname-maxLength", "description-type", "zone-enum"],
)
async def test_commit_refusal_never_quotes_the_config(
    async_client, caplog, connection_type, config, expected
):
    """Issue #1457: the 422 names the role, the field, and the rule, never a
    value from the proposed config (it was jsonschema's own message, which
    quotes the value)."""
    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": config,
                "connection_type": connection_type,
            }
        ],
        edges=[],
    )
    headers = {"Authorization": f"Bearer {_user_token()}"}
    with caplog.at_level("DEBUG"), respx.mock(assert_all_called=True) as mock:
        _mock_devices_found(mock)
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"device 'fw-a': config failed schema validation {expected}"
    for text in (resp.text, caplog.text):
        assert _CANARY not in text
        assert "918273645" not in text


async def test_commit_allows_no_config_on_unknown_connection_type(async_client):
    """No config present -> connection_type is ignored, commit proceeds."""
    body = _commit_body(
        devices=[
            {
                "role": "sw-a",
                "device_id": DEVICE_A,
                "connection_type": "Layer 2 Switch",
            },
        ],
        edges=[],
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})

        headers = {"Authorization": f"Bearer {_user_token()}"}
        async with async_client as client:
            resp = await client.post("/commit", json=body, headers=headers)

    assert resp.status_code == 200
