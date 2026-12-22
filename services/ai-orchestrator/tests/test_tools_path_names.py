"""find_path names every hop the caller may read (issue #2149, AI-TOOL-16).

The world is `tests/_path_world.py`: a reservation of two DUTs cabled to each other
through two switches, three callers told apart by their bearer token (an admin, a
regular user granted one switch, and one granted neither), and stand-ins for cabling's
redaction (TOPO-PATH-9) and inventory's `POST /devices/batch` (INV-BATCH-3) keyed on
that token. The dispatcher's own reads go through the real ToolDispatcher over an
httpx.MockTransport.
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
    HTTP_TIMEOUT_SECONDS,
    PATH_NAMES_TIMEOUT_SECONDS,
    TOOL_DEFINITIONS,
    UNNAMED_HOP_DESCRIPTION,
)

from tests._path_world import (
    ADMIN,
    CALLERS,
    DUT_A,
    DUT_B,
    GRANTED_USER,
    NAMES,
    PLAIN_USER,
    SWITCH_GRANTED,
    SWITCH_HIDDEN,
    VISIBLE,
    PathWorld,
    find_path,
)


def _words(hop: dict) -> str:
    return hop["device_name"] if hop["device_name"] is not None else hop["device_description"]


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_each_hop_is_named_for_exactly_the_callers_reach(caller):
    token, expected_words, asked = CALLERS[caller]
    world = PathWorld()

    result = await find_path(world, token)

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
    body = json.loads((await find_path(PathWorld(), token))["content"])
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
    world = PathWorld(batch=FAILED_READS[case])
    with caplog.at_level(logging.WARNING, logger="app.services.tools"):
        result = await find_path(world, GRANTED_USER)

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
    world = PathWorld(batch=_unusable(json={"items": items}))
    result = await find_path(world, PLAIN_USER)
    body = json.loads(result["content"])
    first_path = body["paths"][0]
    assert first_path[0]["device_name"] is None
    assert first_path[0]["device_description"] == UNNAMED_HOP_DESCRIPTION
    assert "hidden-sw" not in result["content"]


HIDDEN_HOP = {
    "device_id": None,
    "device_name": None,
    "device_description": HIDDEN_HOP_DESCRIPTION,
    "port_in": None,
    "port_out": None,
    "hidden": True,
}


async def test_a_hop_marked_hidden_is_never_asked_about_even_with_an_id():
    """Defense in depth: a hop with `hidden` true is described as hidden, its id is
    not sent to inventory, and it goes back carrying nothing of the device (no id, no
    ports), whatever cabling sent with it."""
    pathfind = {
        "reachable": True,
        "hop_count": 3,
        "paths": [
            [
                {"device_id": DUT_A, "hidden": False},
                {"device_id": SWITCH_HIDDEN, "port_in": "e1", "port_out": "e2", "hidden": True},
                {"device_id": DUT_B, "hidden": False},
            ]
        ],
    }
    world = PathWorld(pathfind_body=pathfind)
    result = await find_path(world, ADMIN)
    body = json.loads(result["content"])
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": [DUT_A, DUT_B]}
    assert body["paths"][0][1] == HIDDEN_HOP
    assert SWITCH_HIDDEN not in result["content"]
    assert '"e1"' not in result["content"] and '"e2"' not in result["content"]


async def test_a_device_visible_on_one_path_and_hidden_on_another_is_named_only_where_visible():
    """The same switch on two paths, whole on one and marked hidden on the other: the
    read names it (it is asked about for the visible hop), and still the hidden hop
    stays nameless and id-less, so a name is never carried onto a hidden hop by its
    id."""
    pathfind = {
        "reachable": True,
        "hop_count": 3,
        "paths": [
            [
                {"device_id": DUT_A, "port_in": None, "port_out": "e0", "hidden": False},
                {"device_id": SWITCH_GRANTED, "port_in": "p1", "port_out": "p2", "hidden": False},
                {"device_id": DUT_B, "port_in": "e0", "port_out": None, "hidden": False},
            ],
            [
                {"device_id": DUT_A, "port_in": None, "port_out": "e1", "hidden": False},
                {"device_id": SWITCH_GRANTED, "port_in": "p3", "port_out": "p4", "hidden": True},
                {"device_id": DUT_B, "port_in": "e1", "port_out": None, "hidden": False},
            ],
        ],
    }
    world = PathWorld(pathfind_body=pathfind)
    body = json.loads((await find_path(world, ADMIN))["content"])
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": [DUT_A, SWITCH_GRANTED, DUT_B]}
    visible, hidden = body["paths"][0][1], body["paths"][1][1]
    assert visible == {
        "device_id": SWITCH_GRANTED,
        "device_name": "granted-sw",
        "port_in": "p1",
        "port_out": "p2",
        "hidden": False,
    }
    assert hidden == HIDDEN_HOP


async def test_a_hop_whose_id_is_not_a_uuid_is_not_asked_about():
    pathfind = {
        "reachable": True,
        "hop_count": 2,
        "paths": [[{"device_id": "dut-a", "hidden": False}, {"device_id": DUT_B}]],
    }
    world = PathWorld(pathfind_body=pathfind)
    body = json.loads((await find_path(world, ADMIN))["content"])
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
    world = PathWorld(pathfind_body=pathfind)
    result = await find_path(world, ADMIN)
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
    world = PathWorld(pathfind_body=pathfind, batch=_unusable(json={"items": []}))
    await find_path(world, ADMIN)
    (batch,) = world.batch_requests()
    assert json.loads(batch.content) == {"device_ids": ids[:500]}


async def test_the_tool_description_asks_for_names_not_ids():
    (definition,) = [t for t in TOOL_DEFINITIONS if t["name"] == "find_path"]
    text = definition["description"]
    assert "device_name" in text and "device_description" in text
    # Names by default, an id only when the person asks for it; a hidden hop has none.
    assert "not by its device_id unless the person asks for that id" in text
    assert "a hidden hop has no id" in text
    assert "never" not in text


NAME_SENTENCE = "Call every device by its name"
# The base prompt's id rule, whole, with its line breaks read as spaces: names by
# default, an id only when the person asks for that id.
ID_RULE = (
    "- Call every device by its name: the name the <devices> list gives it, or the name "
    "or device_name a tool result gives it. Call the topology by the topology_name in "
    "<reservation>, where a < or > of the name is written as &lt; or &gt; (write the "
    "plain character when you use the name), and a run's driver and people by the "
    "driver_name, user_name, and retried_by_name of the run. When the data gives no name "
    "for something, call it by the words it gives instead (its device_description, "
    'such as "a device you cannot see", or its topology_description, '
    "driver_description, user_description, or retried_by_description). Do not write an "
    "id (of a device, a driver, the reservation, a topology, a user, a configuration "
    "version, a run, or a port's id; port names are names) in a reply unless the person "
    "asks for that id; then give only the id they asked for, beside the thing's name."
)


def _one_line(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("write_tools", [False, True])
async def test_every_assistant_prompt_asks_for_names_and_an_id_only_when_asked(
    monkeypatch, write_tools
):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", write_tools)
    prompt = reservation_assistant_system_prompt()
    assert prompt.startswith(RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT)
    assert ID_RULE in _one_line(prompt)
    assert HIDDEN_HOP_DESCRIPTION in RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT
    # No other sentence forbids every id outright.
    assert "Never write a device" not in prompt
    assert "ids are for tool calls only" not in prompt
    assert NAME_SENTENCE not in RESERVATION_ASSISTANT_DOCS_TOOLS_PROMPT


async def test_the_name_read_has_its_own_timeout():
    """The name read is sent with PATH_NAMES_TIMEOUT_SECONDS, not the client's default
    (the world's client defaults to the dispatcher's HTTP_TIMEOUT_SECONDS, which the
    pathfind call keeps), so a slow inventory costs the names after 5 seconds."""
    assert PATH_NAMES_TIMEOUT_SECONDS == 5.0 < HTTP_TIMEOUT_SECONDS
    world = PathWorld()
    await find_path(world, ADMIN)
    (batch,) = world.batch_requests()
    (pathfind,) = world.pathfind_requests()
    assert batch.extensions["timeout"] == httpx.Timeout(PATH_NAMES_TIMEOUT_SECONDS).as_dict()
    assert pathfind.extensions["timeout"] == httpx.Timeout(HTTP_TIMEOUT_SECONDS).as_dict()


async def test_a_name_read_past_its_timeout_answers_the_path_without_names(caplog):
    """A read that times out is a failed read (AI-TOOL-16): the path still answers."""

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("inventory too slow", request=request)

    world = PathWorld(batch=slow)
    with caplog.at_level(logging.WARNING, logger="app.services.tools"):
        result = await find_path(world, ADMIN)
    assert result["is_error"] is False
    body = json.loads(result["content"])
    assert {hop["device_description"] for path in body["paths"] for hop in path} == {
        UNNAMED_HOP_DESCRIPTION
    }
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_path_names_unavailable"]
    assert record.error_class == "ReadTimeout"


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
    world = PathWorld(pathfind_body=pathfind)
    result = await find_path(world, PLAIN_USER)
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
    world = PathWorld(pathfind_body=pathfind, batch=_unusable(json={"items": items}))
    result = await find_path(world, ADMIN, char_cap=10**7)
    hops = json.loads(result["content"])["paths"][0]
    assert hops[0]["device_name"] == "first"
    assert hops[500]["device_name"] is None
    assert hops[500]["device_description"] == UNNAMED_HOP_DESCRIPTION


async def test_a_name_read_the_helper_refuses_answers_the_path_without_names(monkeypatch):
    """find_path asks about canonical ids only and at most the cap, so the helper's
    ValueError never fires from here today; if it does, the read fails open like any
    other failed read (AI-TOOL-16)."""
    from app.services import tools as tools_module
    from app.services.inventory_client import TOO_MANY_DEVICE_IDS

    async def refuse(*args, **kwargs):
        raise ValueError(TOO_MANY_DEVICE_IDS)

    monkeypatch.setattr(tools_module, "fetch_devices_batch", refuse)
    result = await find_path(PathWorld(), ADMIN)
    assert result["is_error"] is False
    body = json.loads(result["content"])
    assert [[hop["device_name"] for hop in path] for path in body["paths"]] == [
        [None, None, None],
        [None, None, None],
    ]
