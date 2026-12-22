"""inventory_client.fetch_devices_batch, the service's one batch read of devices
(issue #2149, AI-TOOL-16, AI-PURPOSE-5).

Each id is sent in its canonical form, and an id that is not a UUID, or more than
DEVICE_BATCH_MAX_IDS ids, is refused with a ValueError before any request, so the body
it sends is never larger than the bound `tests/unit/test_request_body_limit_wiring.py`
states for it (BODY_BOUND_BYTES below, the same number). Both callers pass ids through
it: the purpose preview (a topology canvas's ids, as the canvas writes them, and the
listed ids) and find_path (hop ids).
"""

import json
import uuid

import httpx
import pytest
from app.config import settings
from app.services.inventory_client import (
    DEVICE_BATCH_MAX_IDS,
    NOT_A_DEVICE_ID,
    TOO_MANY_DEVICE_IDS,
    fetch_devices_batch,
)

BATCH_URL = f"{settings.inventory_service_url.rstrip('/')}/devices/batch"
HEADERS = {"Authorization": "Bearer caller-token"}
# The bound the request-body guard states for this call, in bytes.
BODY_BOUND_BYTES = 20100


class _Inventory:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        asked = json.loads(request.content)["device_ids"]
        return httpx.Response(200, json={"items": [{"id": i, "name": f"n-{i}"} for i in asked]})


async def _read(device_ids, **kwargs):
    inventory = _Inventory()
    async with httpx.AsyncClient(transport=httpx.MockTransport(inventory), timeout=15.0) as client:
        try:
            items = await fetch_devices_batch(client, HEADERS, device_ids, **kwargs)
        except ValueError as exc:
            return inventory, exc
    return inventory, items


def _ids(n: int) -> list[str]:
    return [str(uuid.UUID(int=i + 1)) for i in range(n)]


async def test_more_than_the_cap_is_refused_before_any_request():
    inventory, outcome = await _read(_ids(DEVICE_BATCH_MAX_IDS + 1))
    assert isinstance(outcome, ValueError) and str(outcome) == TOO_MANY_DEVICE_IDS
    assert inventory.requests == []


async def test_the_cap_itself_is_one_request_within_the_stated_body_bound():
    """500 ids, written in the longest spelling a UUID parser takes (upper case, in
    braces, with a urn prefix), go out canonical: one request, its body within the
    bound the body-limit guard states."""
    assert DEVICE_BATCH_MAX_IDS == 500
    long_spellings = [f"urn:uuid:{{{i.upper()}}}" for i in _ids(500)]
    inventory, items = await _read(long_spellings)
    (request,) = inventory.requests
    assert len(request.content) <= BODY_BOUND_BYTES
    assert json.loads(request.content) == {"device_ids": _ids(500)}
    assert len(items) == 500


@pytest.mark.parametrize(
    "bad",
    ["dut-a", "", "x" * 5000, "33333333-3333-3333-3333-33333333333", 7],
    ids=["a-name", "empty", "long-text", "short-uuid", "a-number"],
)
async def test_an_id_that_is_not_a_uuid_is_refused_before_any_request(bad):
    inventory, outcome = await _read([str(uuid.UUID(int=1)), bad])
    assert isinstance(outcome, ValueError) and str(outcome) == NOT_A_DEVICE_ID
    # Fixed text: the refused value never reaches a log through the error.
    assert str(bad) not in str(outcome) or str(bad) == ""
    assert inventory.requests == []


@pytest.mark.parametrize(
    "spelling",
    [
        "6F9619FF-8B86-D011-B42D-00C04FC964FF",
        "{6f9619ff-8b86-d011-b42d-00c04fc964ff}",
        "6f9619ff8b86d011b42d00c04fc964ff",
        uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff"),
    ],
    ids=["upper-case", "braces", "no-dashes", "a-uuid-object"],
)
async def test_each_id_is_sent_in_its_canonical_form(spelling):
    inventory, _items = await _read([spelling])
    (request,) = inventory.requests
    assert json.loads(request.content) == {"device_ids": ["6f9619ff-8b86-d011-b42d-00c04fc964ff"]}
    assert request.headers["Authorization"] == HEADERS["Authorization"]


async def test_no_ids_send_no_request():
    inventory, items = await _read([])
    assert items == [] and inventory.requests == []


async def test_the_request_takes_the_callers_timeout_or_the_clients_default():
    inventory, _ = await _read(_ids(1), timeout=2.5)
    assert inventory.requests[0].extensions["timeout"] == httpx.Timeout(2.5).as_dict()
    inventory, _ = await _read(_ids(1))
    assert inventory.requests[0].extensions["timeout"] == httpx.Timeout(15.0).as_dict()
