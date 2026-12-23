"""The protected-port decision and cabling's protected-port read (ADR 0019, BB-PROT-1 to 5).

Unit tests of `protected_ports` (the one decision, `clear_port_operation`, and the port
names a call carries, `named_ports`), of the fetcher `upstream.fetch_protected_ports`
against an `httpx.MockTransport` cabling (every answer that is not exactly the contract's
fails closed), and of `UpstreamReader.get_protected_ports` (one read per pass for the
devices not yet answered, nothing remembered on a failure).
"""

import uuid

import httpx
import pytest
from app.services.protected_ports import (
    REFUSED_PROTECTED,
    REFUSED_UNJUDGEABLE,
    REFUSED_UNREAD,
    PortClearance,
    PortRefusal,
    ProtectedPorts,
    clear_port_operation,
    named_ports,
)
from app.services.wiring import upstream
from app.services.wiring.upstream import (
    PROTECTED_PORTS_BATCH,
    ProtectedPortsUnavailable,
    TransientUpstreamError,
    UpstreamReader,
)

# The real fetcher, imported before the suite's autouse fixture replaces the module name.
from app.services.wiring.upstream import fetch_protected_ports as real_fetch

SW = str(uuid.uuid4())
SW2 = str(uuid.uuid4())

# --- named_ports ---------------------------------------------------------------


@pytest.mark.parametrize(
    "port_a, port_b, kwargs, expected",
    [
        (None, None, {"port_a": "e1", "port_b": "e2"}, ("e1", "e2")),
        ("e1", "e2", None, ("e1", "e2")),
        ("e1", None, {"port_a": "e9"}, ("e9",)),  # kwargs win, as in the sandbox
        (None, None, {"port": "e1", "vlan_id": 5, "tag": "tagged"}, ("e1",)),
        (None, None, {"port": "e1", "port_a": "e1"}, ("e1",)),
        (None, None, {}, ()),
        (None, None, None, ()),
    ],
)
def test_named_ports_reads_every_port_key(port_a, port_b, kwargs, expected):
    assert named_ports(port_a, port_b, kwargs) == expected


@pytest.mark.parametrize(
    "kwargs",
    [
        {"port": ["e1"]},
        {"port_a": 3},
        {"port": "e1", "interface": "e2"},
        {"ports": ["e1"]},
        ["e1"],
    ],
)
def test_named_ports_cannot_judge_a_port_outside_the_contract(kwargs):
    assert named_ports(None, None, kwargs) is None


# --- clear_port_operation --------------------------------------------------------

PROTECTED = ProtectedPorts({SW: ("trunk1",)})


@pytest.mark.parametrize("action", ["connect_ports", "add_to_vlan"])
def test_a_build_on_a_protected_port_is_refused(action):
    decision = clear_port_operation(
        action, SW, ("eth1", "trunk1"), protected=PROTECTED, ledger_undo=False, fold_names=False
    )
    assert decision == PortRefusal(action, SW, REFUSED_PROTECTED, ("trunk1",))


@pytest.mark.parametrize("action", ["connect_ports", "add_to_vlan"])
def test_a_build_is_refused_even_when_called_a_ledger_undo(action):
    decision = clear_port_operation(
        action, SW, ("trunk1",), protected=PROTECTED, ledger_undo=True, fold_names=False
    )
    assert isinstance(decision, PortRefusal) and decision.cause == REFUSED_PROTECTED


@pytest.mark.parametrize(
    "action", ["connect_ports", "add_to_vlan", "disconnect_ports", "remove_from_vlan"]
)
def test_an_ordinary_port_is_cleared_for_exactly_that_call(action):
    decision = clear_port_operation(
        action, SW, ("eth1",), protected=PROTECTED, ledger_undo=False, fold_names=False
    )
    assert decision == PortClearance(action, SW, frozenset({"eth1"}))
    assert decision.admits(action, SW.upper(), ["eth1"])
    assert not decision.admits(action, SW, ["eth1", "eth2"])
    assert not decision.admits(action, SW2, ["eth1"])
    assert not decision.admits(
        "connect_ports" if action != "connect_ports" else "add_to_vlan", SW, ["eth1"]
    )
    assert not decision.admits(action, SW, None)


@pytest.mark.parametrize("action", ["disconnect_ports", "remove_from_vlan"])
def test_a_removal_on_a_protected_port_is_refused_unless_it_undoes_the_ledger(action):
    refused = clear_port_operation(
        action, SW, ("trunk1",), protected=PROTECTED, ledger_undo=False, fold_names=False
    )
    assert refused == PortRefusal(action, SW, REFUSED_PROTECTED, ("trunk1",))
    cleared = clear_port_operation(
        action, SW, ("trunk1",), protected=None, ledger_undo=True, fold_names=False
    )
    assert cleared == PortClearance(action, SW, frozenset({"trunk1"}))


@pytest.mark.parametrize("protected", [None, ProtectedPorts({SW2: ()})])
def test_a_device_not_read_is_unknown_never_unprotected(protected):
    decision = clear_port_operation(
        "connect_ports", SW, ("eth1",), protected=protected, ledger_undo=False, fold_names=False
    )
    assert decision == PortRefusal("connect_ports", SW, REFUSED_UNREAD)


@pytest.mark.parametrize("ledger_undo", [False, True])
def test_ports_that_cannot_be_judged_need_the_read(ledger_undo):
    decision = clear_port_operation(
        "remove_from_vlan", SW, None, protected=None, ledger_undo=ledger_undo, fold_names=False
    )
    assert decision == PortRefusal("remove_from_vlan", SW, REFUSED_UNREAD)


@pytest.mark.parametrize(
    "action", ["connect_ports", "add_to_vlan", "disconnect_ports", "remove_from_vlan"]
)
def test_ports_that_cannot_be_judged_are_refused_on_a_device_with_a_protected_port(action):
    decision = clear_port_operation(
        action, SW, None, protected=PROTECTED, ledger_undo=False, fold_names=False
    )
    assert decision == PortRefusal(action, SW, REFUSED_UNJUDGEABLE)


@pytest.mark.parametrize(
    "action", ["connect_ports", "add_to_vlan", "disconnect_ports", "remove_from_vlan"]
)
def test_ports_that_cannot_be_judged_are_cleared_on_a_device_with_none(action):
    decision = clear_port_operation(
        action, SW, None, protected=ProtectedPorts({SW: ()}), ledger_undo=False, fold_names=False
    )
    assert decision == PortClearance(action, SW, None)
    assert decision.admits(action, SW, None)
    assert not decision.admits(action, SW, ())
    assert not decision.admits(action, SW, ["eth1"])
    assert not decision.admits(action, SW2, None)
    # A clearance for named ports never admits a call whose ports cannot be named.
    named = clear_port_operation(
        action,
        SW,
        ("eth1",),
        protected=ProtectedPorts({SW: ()}),
        ledger_undo=False,
        fold_names=False,
    )
    assert not named.admits(action, SW, None)


@pytest.mark.parametrize("spelling", ["TRUNK1", " trunk1", "trunk1 ", "Trunk1"])
def test_a_protected_port_is_matched_without_regard_to_case_or_spaces(spelling):
    decision = clear_port_operation(
        "add_to_vlan", SW, (spelling,), protected=PROTECTED, ledger_undo=False, fold_names=True
    )
    assert decision == PortRefusal("add_to_vlan", SW, REFUSED_PROTECTED, (spelling,))


def test_the_protected_set_is_matched_without_regard_to_case_too():
    protected = ProtectedPorts({SW: ("Ethernet1",)})
    decision = clear_port_operation(
        "connect_ports",
        SW,
        ("ethernet1", "e2"),
        protected=protected,
        ledger_undo=False,
        fold_names=True,
    )
    assert decision == PortRefusal("connect_ports", SW, REFUSED_PROTECTED, ("ethernet1",))


# A device may hold `ETH1` and `eth1` as two ports (inventory has no rule against it).
COUSINS = ProtectedPorts({SW: ("ETH1",)})


@pytest.mark.parametrize("action", ["connect_ports", "add_to_vlan", "remove_from_vlan"])
def test_exact_names_keep_a_case_cousin_of_a_protected_port_apart(action):
    # Wiring's comparison: `eth1` is its own port, `ETH1` is the protected one.
    cousin = clear_port_operation(
        action, SW, ("eth1",), protected=COUSINS, ledger_undo=False, fold_names=False
    )
    assert cousin == PortClearance(action, SW, frozenset({"eth1"}))
    shared = clear_port_operation(
        action, SW, ("ETH1",), protected=COUSINS, ledger_undo=False, fold_names=False
    )
    assert shared == PortRefusal(action, SW, REFUSED_PROTECTED, ("ETH1",))


@pytest.mark.parametrize("action", ["connect_ports", "add_to_vlan", "remove_from_vlan"])
def test_folded_names_refuse_a_case_cousin_of_a_protected_port(action):
    # The manual path's comparison: a typed `eth1` may mean the shared `ETH1`.
    decision = clear_port_operation(
        action, SW, ("eth1",), protected=COUSINS, ledger_undo=False, fold_names=True
    )
    assert decision == PortRefusal(action, SW, REFUSED_PROTECTED, ("eth1",))


@pytest.mark.parametrize("spelling", ["Et1", "trunk1-2", "trunk1,trunk2", "trunk"])
def test_an_alias_a_range_or_a_list_is_not_recognized(spelling):
    # The stated limit (CFG-EXEC-19): only case and surrounding spaces are ignored.
    decision = clear_port_operation(
        "add_to_vlan",
        SW,
        (spelling,),
        protected=ProtectedPorts({SW: ("trunk1", "eth1")}),
        ledger_undo=False,
        fold_names=True,
    )
    assert isinstance(decision, PortClearance)


def test_a_device_id_that_is_not_a_uuid_is_refused():
    decision = clear_port_operation(
        "connect_ports", "sw-1", ("e1",), protected=None, ledger_undo=True, fold_names=False
    )
    assert isinstance(decision, PortRefusal) and decision.cause == REFUSED_UNREAD


def test_a_non_port_action_names_no_port_and_is_cleared():
    assert isinstance(
        clear_port_operation("login", SW, (), protected=None, ledger_undo=False, fold_names=False),
        PortClearance,
    )


def test_protected_ports_normalizes_device_ids():
    ports = ProtectedPorts({SW.upper(): ["a"]})
    assert ports.covers(SW) and ports.of(SW) == frozenset({"a"})
    assert not ports.covers(SW2) and ports.of(SW2) is None
    assert not ports.covers("not-a-uuid") and ports.of("not-a-uuid") is None


# --- fetch_protected_ports --------------------------------------------------------


def _cabling(handler):
    requests: list[httpx.Request] = []

    def record(request):
        requests.append(request)
        return handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(record)), requests


def _answer_all(ports_of=lambda device_id: []):
    def handler(request):
        ids = request.url.params.get_list("device_id")
        return httpx.Response(
            200,
            json={"devices": [{"device_id": d, "ports": ports_of(d)} for d in ids]},
        )

    return handler


async def test_the_read_sends_the_contract_request_and_returns_each_device():
    client, requests = _cabling(_answer_all(lambda d: ["e2", "e1"] if d == SW else []))
    async with client:
        answer = await real_fetch([SW, SW2, SW.upper()], client)
    assert answer == {SW: frozenset({"e1", "e2"}), SW2: frozenset()}
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == "/internal/protected-ports"
    assert request.url.params.get_list("device_id") == [SW, SW2]
    assert request.headers["X-Internal-Token"] == "test-token"


async def test_a_large_set_is_read_in_batches_of_one_hundred():
    ids = [str(uuid.uuid4()) for _ in range(2 * PROTECTED_PORTS_BATCH + 50)]
    client, requests = _cabling(_answer_all())
    async with client:
        answer = await real_fetch(ids, client)
    assert set(answer) == set(ids)
    assert [len(r.url.params.get_list("device_id")) for r in requests] == [100, 100, 50]


async def test_an_empty_set_sends_no_request():
    client, requests = _cabling(_answer_all())
    async with client:
        assert await real_fetch([], client) == {}
    assert requests == []


@pytest.mark.parametrize("status", [404, 403, 401, 422, 409, 500, 503])
async def test_any_status_but_200_fails_closed(status):
    client, _ = _cabling(lambda request: httpx.Response(status, json={"devices": []}))
    async with client:
        with pytest.raises(ProtectedPortsUnavailable) as failed:
            await real_fetch([SW], client)
    assert str(failed.value) == f"fetch protected ports of 1 device(s): upstream {status}"
    assert isinstance(failed.value, TransientUpstreamError)


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("refused")])
async def test_a_transport_error_fails_closed(error):
    def handler(request):
        raise error

    client, _ = _cabling(handler)
    async with client:
        with pytest.raises(ProtectedPortsUnavailable) as failed:
            await real_fetch([SW], client)
    assert str(failed.value).startswith("fetch protected ports of 1 device(s): transport error")


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 100_000 + b"]" * 100_000,
        b"not json",
        b"null",
        b"[]",
        b'{"devices": {}}',
        b'{"other": []}',
        b'{"devices": ["x"]}',
        f'{{"devices": [{{"device_id": "{SW}"}}]}}'.encode(),
        f'{{"devices": [{{"device_id": "{SW}", "ports": "e1"}}]}}'.encode(),
        f'{{"devices": [{{"device_id": "{SW}", "ports": [1]}}]}}'.encode(),
        f'{{"devices": [{{"device_id": "{SW}", "ports": [null]}}]}}'.encode(),
        b'{"devices": [{"device_id": "nope", "ports": []}]}',
        b'{"devices": [{"device_id": 7, "ports": []}]}',
        b'{"devices": []}',
        f'{{"devices": [{{"device_id": "{SW2}", "ports": []}}]}}'.encode(),
        (
            f'{{"devices": [{{"device_id": "{SW}", "ports": []}}, '
            f'{{"device_id": "{SW}", "ports": []}}]}}'
        ).encode(),
        (
            f'{{"devices": [{{"device_id": "{SW}", "ports": []}}, '
            f'{{"device_id": "{SW2}", "ports": []}}]}}'
        ).encode(),
    ],
    ids=[
        "too-deep",
        "not-json",
        "null",
        "list",
        "devices-object",
        "no-devices",
        "entry-not-object",
        "no-ports",
        "ports-string",
        "port-int",
        "port-null",
        "id-not-uuid",
        "id-not-string",
        "missing-device-entry",
        "other-device-only",
        "duplicate-entry",
        "extra-device",
    ],
)
async def test_a_body_that_does_not_match_the_contract_fails_closed(body, request):
    client, _ = _cabling(lambda request: httpx.Response(200, content=body))
    async with client:
        with pytest.raises(ProtectedPortsUnavailable) as failed:
            await real_fetch([SW], client)
    reason = {
        "too-deep": "too_deep",
        "not-json": "not_json",
        "null": "wrong_type",
        "list": "wrong_type",
    }.get(request.node.callspec.id, "wrong_field")
    assert str(failed.value) == (
        f"fetch protected ports of 1 device(s): upstream answered with a malformed body ({reason})"
    )


async def test_one_failed_batch_fails_the_whole_read():
    ids = [str(uuid.uuid4()) for _ in range(PROTECTED_PORTS_BATCH + 1)]
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(500)
        return _answer_all()(request)

    client, _ = _cabling(handler)
    async with client:
        with pytest.raises(ProtectedPortsUnavailable):
            await real_fetch(ids, client)


# --- UpstreamReader.get_protected_ports ------------------------------------------


class _CountingReader(UpstreamReader):
    def __init__(self, answer):
        super().__init__(None)
        self.answer = answer
        self.reads: list[list[str]] = []

    async def read_protected_ports(self, device_ids):
        self.reads.append(list(device_ids))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer(device_ids)


async def test_the_reader_reads_each_device_once_and_covers_exactly_the_asked_set():
    reader = _CountingReader(
        lambda ids: {d: frozenset({"t"}) if d == SW else frozenset() for d in ids}
    )
    first = await reader.get_protected_ports([SW])
    second = await reader.get_protected_ports([SW, SW2])
    assert reader.reads == [[SW], [SW2]]
    assert first == ProtectedPorts({SW: ["t"]})
    assert second == ProtectedPorts({SW: ["t"], SW2: []})
    assert await reader.get_protected_ports([SW2, SW]) == second
    assert len(reader.reads) == 2
    fresh = reader.fresh()
    await fresh.get_protected_ports([SW])
    assert reader.reads[-1] == [SW], "a fresh reader reads again"


async def test_the_reader_remembers_nothing_from_a_failed_read():
    reader = _CountingReader(ProtectedPortsUnavailable("down"))
    with pytest.raises(ProtectedPortsUnavailable):
        await reader.get_protected_ports([SW])
    reader.answer = lambda ids: {d: frozenset() for d in ids}
    assert await reader.get_protected_ports([SW]) == ProtectedPorts({SW: []})
    assert reader.reads == [[SW], [SW]]


async def test_the_reader_fails_closed_on_an_answer_missing_a_device():
    reader = _CountingReader(lambda ids: {SW: frozenset()})
    with pytest.raises(ProtectedPortsUnavailable) as failed:
        await reader.get_protected_ports([SW, SW2])
    assert str(failed.value) == f"fetch protected ports: no entry for device {SW2}"
    with pytest.raises(ProtectedPortsUnavailable):
        await reader.get_protected_ports([SW2])


async def test_the_reader_reads_through_the_module_fetcher(monkeypatch):
    seen = []

    async def fetch(device_ids, client=None):
        seen.append((list(device_ids), client))
        return {d: frozenset() for d in device_ids}

    monkeypatch.setattr(upstream, "fetch_protected_ports", fetch)
    reader = UpstreamReader("the-client")
    await reader.get_protected_ports([SW])
    assert seen == [([SW], "the-client")]
