"""find_path names every hop the caller may read (issue #2149, AI-TOOL-16).

The world below: a reservation of two DUTs, DUT_A and DUT_B, cabled to each other
through two switches, so cabling answers two shortest paths, A to SWITCH_GRANTED to B
and A to SWITCH_HIDDEN to B. Three callers, told apart by their bearer token: an
admin sees every device; a regular user whose device group grants the DUTs and
SWITCH_GRANTED; and a regular user granted the DUTs only. The stand-in for cabling
redacts a hop through a device its caller may not see (TOPO-PATH-9), and the stand-in
for inventory's `POST /devices/batch` answers only the requested devices that caller
may see (INV-BATCH-3), both keyed on the token the request carries, as the real
services key on the caller's JWT. The dispatcher's own reads go through the real
ToolDispatcher over an httpx.MockTransport.
"""

import json
import logging
import uuid

import httpx
import pytest
from app.config import settings
from app.services.ai_client import (
    RESERVATION_ASSISTANT_DOCS_TOOLS_PROMPT,
    RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT,
    reservation_assistant_system_prompt,
)
from app.services.tools import (
    HIDDEN_HOP_DESCRIPTION,
    TOOL_DEFINITIONS,
    UNNAMED_HOP_DESCRIPTION,
    ToolDispatcher,
)

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DUT_A = "33333333-3333-3333-3333-333333333333"
DUT_B = "44444444-4444-4444-4444-444444444444"
SWITCH_GRANTED = "55555555-5555-5555-5555-555555555555"
SWITCH_HIDDEN = "66666666-6666-6666-6666-666666666666"
NAMES = {
    DUT_A: "dut-a",
    DUT_B: "dut-b",
    SWITCH_GRANTED: "granted-sw",
    SWITCH_HIDDEN: "hidden-sw",
}
PATHS = [[DUT_A, SWITCH_GRANTED, DUT_B], [DUT_A, SWITCH_HIDDEN, DUT_B]]

ADMIN = "admin-token"
GRANTED_USER = "granted-user-token"
PLAIN_USER = "plain-user-token"
VISIBLE = {
    ADMIN: set(NAMES),
    GRANTED_USER: {DUT_A, DUT_B, SWITCH_GRANTED},
    PLAIN_USER: {DUT_A, DUT_B},
}

RESERVATION_URL = f"{settings.reservations_service_url.rstrip('/')}/{RESERVATION_ID}"
PATHFIND_URL = f"{settings.cabling_service_url.rstrip('/')}/pathfind"
BATCH_URL = f"{settings.inventory_service_url.rstrip('/')}/devices/batch"


def _caller(request: httpx.Request) -> str:
    return request.headers["Authorization"].removeprefix("Bearer ")


def _pathfind_answer(token: str, paths=PATHS) -> dict:
    """Cabling's answer for this caller: a hop outside their visibility redacted in
    place (TOPO-PATH-9)."""
    visible = VISIBLE[token]
    return {
        "reachable": True,
        "hop_count": len(paths[0]),
        "paths": [
            [
                (
                    {"device_id": hop, "port_in": "p1", "port_out": "p2", "hidden": False}
                    if hop in visible
                    else {"device_id": None, "port_in": None, "port_out": None, "hidden": True}
                )
                for hop in path
            ]
            for path in paths
        ],
    }


class _World:
    """MockTransport handler for the reservation read, pathfind, and the batch read.
    `batch` replaces the batch answer for the failure cases; every request is kept."""

    def __init__(self, *, batch=None, paths=PATHS, pathfind_body=None) -> None:
        self.requests: list[httpx.Request] = []
        self._batch = batch
        self._paths = paths
        self._pathfind_body = pathfind_body

    def batch_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == BATCH_URL]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        token = _caller(request)
        url = str(request.url)
        if request.method == "GET" and url == RESERVATION_URL:
            return httpx.Response(200, json={"device_ids": [DUT_A, DUT_B]})
        if request.method == "POST" and url == PATHFIND_URL:
            if self._pathfind_body is not None:
                return httpx.Response(200, json=self._pathfind_body)
            return httpx.Response(200, json=_pathfind_answer(token, self._paths))
        if request.method == "POST" and url == BATCH_URL:
            if self._batch is not None:
                return self._batch(request)
            asked = json.loads(request.content)["device_ids"]
            items = [
                {"id": i, "name": NAMES[i], "template_name": "t"}
                for i in asked
                if i in VISIBLE[token] and i in NAMES
            ]
            return httpx.Response(200, json={"items": items})
        return httpx.Response(599, json={"detail": f"unexpected {request.method} {url}"})


async def _find_path(world: _World, token: str) -> dict:
    client = httpx.AsyncClient(transport=httpx.MockTransport(world))
    async with ToolDispatcher(token=token, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch(
            "find_path", {"source_device_id": DUT_A, "target_device_id": DUT_B}
        )
    await client.aclose()
    return result


# Per caller: the words each hop of each path is called by, and the hop ids the
# caller's one batch read asks about, in path order.
CALLERS = {
    "admin": (
        ADMIN,
        [["dut-a", "granted-sw", "dut-b"], ["dut-a", "hidden-sw", "dut-b"]],
        [DUT_A, SWITCH_GRANTED, DUT_B, SWITCH_HIDDEN],
    ),
    "user-granted-the-switch": (
        GRANTED_USER,
        [["dut-a", "granted-sw", "dut-b"], ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"]],
        [DUT_A, SWITCH_GRANTED, DUT_B],
    ),
    "user-not-granted-a-switch": (
        PLAIN_USER,
        [
            ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"],
            ["dut-a", HIDDEN_HOP_DESCRIPTION, "dut-b"],
        ],
        [DUT_A, DUT_B],
    ),
}


def _words(hop: dict) -> str:
    return hop["device_name"] if hop["device_name"] is not None else hop["device_description"]


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_each_hop_is_named_for_exactly_the_callers_reach(caller):
    token, expected_words, asked = CALLERS[caller]
    world = _World()

    result = await _find_path(world, token)

    assert result["is_error"] is False
    body = json.loads(result["content"])
    assert [[_words(hop) for hop in path] for path in body["paths"]] == expected_words
    # One batch read per call, with this caller's own token and no internal token,
    # asking only the hop ids cabling showed this caller, each once, in path order.
    (batch,) = world.batch_requests()
    assert batch.headers["Authorization"] == f"Bearer {token}"
    assert "X-Internal-Token" not in batch.headers
    assert json.loads(batch.content) == {"device_ids": asked}
    # Nothing the caller may not see reaches the model: not its name, not its id.
    hidden = set(NAMES) - VISIBLE[token]
    for device_id in hidden:
        assert device_id not in result["content"]
        assert NAMES[device_id] not in result["content"]


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_a_named_hop_keeps_its_id_and_ports_and_a_hidden_hop_stays_redacted(caller):
    token, _words_expected, _asked = CALLERS[caller]
    body = json.loads((await _find_path(_World(), token))["content"])
    for path in body["paths"]:
        for hop in path:
            if hop["hidden"]:
                assert hop == {
                    "device_id": None,
                    "device_name": None,
                    "device_description": HIDDEN_HOP_DESCRIPTION,
                    "port_in": None,
                    "port_out": None,
                    "hidden": True,
                }
            else:
                assert hop == {
                    "device_id": hop["device_id"],
                    "device_name": NAMES[hop["device_id"]],
                    "port_in": "p1",
                    "port_out": "p2",
                    "hidden": False,
                }
    assert body["reachable"] is True and body["hop_count"] == 3


def _unusable(status: int = 200, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("inventory down at http://inventory:8000", request=request)


# The batch read's failures: each leaves every hop without a name, described in
# words, and the call answers; none puts an id where a name goes.
FAILED_READS = {
    "503": _unusable(503, json={"detail": "auth service unreachable"}),
    "401": _unusable(401, json={"detail": "invalid token subject"}),
    "unreachable": _unreachable,
    "not-json": _unusable(text="<html>proxy dut-a</html>"),
    "a-list": _unusable(json=[{"id": DUT_A, "name": "dut-a"}]),
    "items-not-a-list": _unusable(json={"items": {"id": DUT_A, "name": "dut-a"}}),
}


@pytest.mark.parametrize("case", list(FAILED_READS))
async def test_a_failed_name_read_answers_the_path_without_names(case, caplog):
    world = _World(batch=FAILED_READS[case])
    with caplog.at_level(logging.WARNING, logger="app.services.tools"):
        result = await _find_path(world, GRANTED_USER)

    assert result["is_error"] is False
    body = json.loads(result["content"])
    for path in body["paths"]:
        for hop in path:
            assert hop["device_name"] is None
            assert hop["device_description"] == (
                HIDDEN_HOP_DESCRIPTION if hop["hidden"] else UNNAMED_HOP_DESCRIPTION
            )
    assert "dut-a" not in result["content"]
    assert len(world.batch_requests()) == 1
    # Logged by shape only: the class, the status, the fixed reason; never the body
    # or the exception's text, which names the internal URL.
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_path_names_unavailable"]
    assert record.error_class in {"HTTPStatusError", "ConnectError", "UpstreamBodyUnusable"}
    logged = json.dumps({k: str(v) for k, v in record.__dict__.items()})
    assert "proxy" not in logged and "http://" not in logged and "dut-a" not in logged


@pytest.mark.parametrize(
    "items",
    [
        [{"id": DUT_A, "name": ""}],
        [{"id": DUT_A, "name": "   "}],
        [{"id": DUT_A, "name": None}],
        [{"id": DUT_A, "name": 7}],
        [{"id": DUT_A}],
        ["dut-a"],
        [{"id": SWITCH_HIDDEN, "name": "hidden-sw"}],
    ],
    ids=["empty", "blank", "null", "a-number", "absent", "not-an-object", "not-asked"],
)
async def test_an_item_without_a_usable_name_names_nothing(items):
    """A name that is not a non-blank string names no hop, and an item for an id the
    read did not ask about names nothing, even when its name is usable."""
    world = _World(batch=_unusable(json={"items": items}))
    result = await _find_path(world, PLAIN_USER)
    body = json.loads(result["content"])
    first_path = body["paths"][0]
    assert first_path[0]["device_name"] is None
    assert first_path[0]["device_description"] == UNNAMED_HOP_DESCRIPTION
    assert "hidden-sw" not in result["content"]


async def test_a_hop_marked_hidden_is_never_asked_about_even_with_an_id():
    """Defense in depth: a hop with `hidden` true is described as hidden and its id is
    not sent to inventory, whatever else it carries."""
    pathfind = {
        "reachable": True,
        "hop_count": 3,
        "paths": [
            [
                {"device_id": DUT_A, "hidden": False},
                {"device_id": SWITCH_HIDDEN, "hidden": True},
                {"device_id": DUT_B, "hidden": False},
            ]
        ],
    }
    world = _World(pathfind_body=pathfind)
    body = json.loads((await _find_path(world, ADMIN))["content"])
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": [DUT_A, DUT_B]}
    assert body["paths"][0][1]["device_name"] is None
    assert body["paths"][0][1]["device_description"] == HIDDEN_HOP_DESCRIPTION


async def test_a_hop_whose_id_is_not_a_uuid_is_not_asked_about():
    pathfind = {
        "reachable": True,
        "hop_count": 2,
        "paths": [[{"device_id": "dut-a", "hidden": False}, {"device_id": DUT_B}]],
    }
    world = _World(pathfind_body=pathfind)
    body = json.loads((await _find_path(world, ADMIN))["content"])
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": [DUT_B]}
    assert body["paths"][0][0]["device_name"] is None
    assert body["paths"][0][0]["device_description"] == UNNAMED_HOP_DESCRIPTION
    assert body["paths"][0][1]["device_name"] == "dut-b"


@pytest.mark.parametrize(
    "pathfind",
    [
        {"reachable": False, "hop_count": 0, "paths": []},
        {"reachable": True, "hop_count": 1, "paths": [[]]},
        {"reachable": True, "paths": "not a list"},
        {"reachable": True, "paths": ["not a path"]},
    ],
    ids=["unreachable", "empty-path", "paths-not-a-list", "a-path-not-a-list"],
)
async def test_nothing_to_name_reads_nothing_and_answers_as_cabling_sent(pathfind):
    world = _World(pathfind_body=pathfind)
    result = await _find_path(world, ADMIN)
    assert result["is_error"] is False
    assert world.batch_requests() == []
    assert json.loads(result["content"]) == pathfind


async def test_a_path_with_many_hops_is_named_in_one_read_of_at_most_the_batch_cap():
    """No N+1: one read whatever the hop count, holding each distinct id once and at
    most inventory's 500 (INV-BATCH-1); the char cap cuts the result long before."""
    ids = [str(uuid.UUID(int=i + 1)) for i in range(620)]
    pathfind = {
        "reachable": True,
        "hop_count": 620,
        "paths": [[{"device_id": i, "hidden": False} for i in ids + ids[:10]]],
    }
    world = _World(pathfind_body=pathfind, batch=_unusable(json={"items": []}))
    await _find_path(world, ADMIN)
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": ids[:500]}


async def test_the_tool_description_asks_for_names_not_ids():
    (definition,) = [t for t in TOOL_DEFINITIONS if t["name"] == "find_path"]
    text = definition["description"]
    assert "device_name" in text and "device_description" in text
    assert "never by its device_id" in text


NAME_SENTENCE = "Call every device by its name"
NO_ID_SENTENCE = "Never write a device\n  id, or any other id"


@pytest.mark.parametrize("write_tools", [False, True])
async def test_every_assistant_prompt_asks_for_names_and_no_ids(monkeypatch, write_tools):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", write_tools)
    prompt = reservation_assistant_system_prompt()
    assert NAME_SENTENCE in RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT
    assert NO_ID_SENTENCE in RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT
    assert HIDDEN_HOP_DESCRIPTION in RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT
    assert prompt.startswith(RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT)
    assert NAME_SENTENCE not in RESERVATION_ASSISTANT_DOCS_TOOLS_PROMPT


async def test_the_tools_own_name_keys_replace_any_cabling_sent():
    """`device_name` and `device_description` are the tool's own: a hop that arrives
    carrying either never passes it on, named or not, and an upper-case id is asked
    about, and named, in its one lower-case spelling."""
    pathfind = {
        "reachable": True,
        "hop_count": 2,
        "paths": [
            [
                {
                    "device_id": DUT_A.upper(),
                    "device_name": "planted name",
                    "device_description": "planted words",
                    "hidden": False,
                },
                {"device_id": SWITCH_HIDDEN, "device_name": "planted", "hidden": False},
            ]
        ],
    }
    world = _World(pathfind_body=pathfind)
    result = await _find_path(world, PLAIN_USER)
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": [DUT_A, SWITCH_HIDDEN]}
    first, second = json.loads(result["content"])["paths"][0]
    assert first["device_name"] == "dut-a" and "device_description" not in first
    assert second["device_name"] is None
    assert second["device_description"] == UNNAMED_HOP_DESCRIPTION
    assert "planted" not in result["content"]


async def test_an_answer_naming_an_id_the_read_did_not_ask_about_names_no_hop():
    """Only the ids asked about are named: the hop past the batch cap, which the read
    did not ask about, stays unnamed even when the answer carries a name for it."""
    ids = [str(uuid.UUID(int=i + 1)) for i in range(501)]
    pathfind = {
        "reachable": True,
        "hop_count": 501,
        "paths": [[{"device_id": i, "hidden": False} for i in ids]],
    }
    items = [{"id": ids[0], "name": "first"}, {"id": ids[500], "name": "not asked"}]
    world = _World(pathfind_body=pathfind, batch=_unusable(json={"items": items}))
    client = httpx.AsyncClient(transport=httpx.MockTransport(world))
    async with ToolDispatcher(
        token=ADMIN, reservation_id=RESERVATION_ID, http_client=client, char_cap=10**7
    ) as d:
        result = await d.dispatch(
            "find_path", {"source_device_id": DUT_A, "target_device_id": DUT_B}
        )
    await client.aclose()
    hops = json.loads(result["content"])["paths"][0]
    assert hops[0]["device_name"] == "first"
    assert hops[500]["device_name"] is None
    assert hops[500]["device_description"] == UNNAMED_HOP_DESCRIPTION
