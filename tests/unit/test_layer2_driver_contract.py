"""The Layer 2 removal contract (issue #2202): `remove_from_vlan` touches only the VLAN
it names. The rule is in docs/DRIVERS.md ("A removal touches only the VLAN it names");
the checks a driver is run through are drivers/layer2_contract.py.

Three things are pinned here, all without a stack or a device:

- the checks themselves, against toy drivers on two in-memory switches, one that keeps
  a membership per VLAN and one with a single access VLAN per port: the right driver
  passes every check, and each wrong one fails exactly the checks listed for it;
- every Layer 2 driver in the repository. drivers/srl_l2 runs unmodified through the
  checks against an in-memory SR Linux (candidate, commit, and a tree of paths), so what
  is compared is the port's state after a commit and not the text sent. The model
  accepts every well-formed line, so it says nothing about what a real node refuses;
  tests/nos_lab/test_srl_l2_driver_live.py runs the same checks on one. The rest are in
  NOT_SUBJECT with the reason;
- the recorded text of the two seeded stubs (seedtools/drivers.py). They contact no
  device, so only the text and the branch behind it can be checked: the port's access
  VLAN is read first, and reset only when it is the VLAN named. That is weaker than the
  state check, and the stubs answer their own read.
"""

import importlib.util
import inspect
import io
import json
import re
import sys
import types
import zipfile
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from netmiko.nokia.nokia_srl import NokiaSrlSSH

from drivers.layer2_contract import (
    REMOVAL_CHECKS,
    ContractViolation,
    Layer2Bench,
    late_removal_leaves_the_newer_join,
    removal_leaves_the_vlan_the_port_is_in,
    removal_of_an_absent_membership_succeeds,
    removal_of_the_newer_join_leaves_the_older,
    second_removal_succeeds,
)
from seedtools import drivers as seed_drivers

_DRIVERS_DIR = Path(__file__).resolve().parents[2] / "drivers"

VLAN_A, VLAN_B = 100, 200
OK = {"success": True}

each_check = pytest.mark.parametrize("check", REMOVAL_CHECKS, ids=lambda c: c.__name__)


def _run(check, bench, port="eth1"):
    check(bench, port=port, vlan_a=VLAN_A, vlan_b=VLAN_B)


# --- two in-memory switches and the toy drivers for each ------------------------------


class PerVlanSwitch:
    """A port can be in several VLANs at once, each membership with its own tag."""

    def __init__(self):
        self.ports = {}

    def memberships(self, port):
        return dict(self.ports.get(port, {}))


class OneAccessVlanSwitch:
    """A port has one access VLAN; 1 is the default an unassigned port is in."""

    def __init__(self):
        self.access = {}

    def memberships(self, port):
        vlan_id = self.access.get(port, 1)
        return {} if vlan_id == 1 else {vlan_id: "access"}


class _ToyDriver:
    def __init__(self, switch):
        self.switch = switch

    def logout(self):
        return OK

    def create_vlan(self, vlan_id):
        return OK


class PerVlanDriver(_ToyDriver):
    def _port(self, port):
        return self.switch.ports.setdefault(port, {})

    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        self._port(port)[vlan_id] = tag
        return OK

    def remove_from_vlan(self, port, vlan_id):
        self._port(port).pop(vlan_id, None)
        return OK


class ClearsThePort(PerVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        self._port(port).clear()
        return OK


class RetagsTheRest(PerVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        self._port(port).pop(vlan_id, None)
        for other in self._port(port):
            self._port(port)[other] = "untagged"
        return OK


class RefusesAnAbsentMembership(PerVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        if self._port(port).pop(vlan_id, None) is None:
            return {"success": False, "error": "not a member"}
        return OK


class RemovesNothing(PerVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        return OK


class JoinsNothing(PerVlanDriver):
    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        return OK


class OneAccessVlanDriver(_ToyDriver):
    """The safe shape docs/DRIVERS.md gives: read the access VLAN, then decide."""

    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        self.switch.access[port] = vlan_id
        return OK

    def remove_from_vlan(self, port, vlan_id):
        if self.switch.access.get(port, 1) == vlan_id:
            self.switch.access[port] = 1
        return OK


class ResetsWhateverThePortIsIn(OneAccessVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        self.switch.access[port] = 1
        return OK


class RefusesAnotherAccessVlan(OneAccessVlanDriver):
    def remove_from_vlan(self, port, vlan_id):
        if self.switch.access.get(port, 1) != vlan_id:
            return {"success": False, "error": "the port is in another VLAN"}
        self.switch.access[port] = 1
        return OK


@each_check
@pytest.mark.parametrize(
    ("switch_cls", "driver_cls"),
    [(PerVlanSwitch, PerVlanDriver), (OneAccessVlanSwitch, OneAccessVlanDriver)],
)
def test_a_driver_that_keeps_the_contract_passes_every_check(switch_cls, driver_cls, check):
    switch = switch_cls()
    _run(check, Layer2Bench(lambda: driver_cls(switch), switch.memberships))


# Each wrong driver, and exactly the checks that refuse it.
_WRONG_DRIVERS = [
    (
        PerVlanSwitch,
        ClearsThePort,
        {
            removal_leaves_the_vlan_the_port_is_in,
            late_removal_leaves_the_newer_join,
            removal_of_the_newer_join_leaves_the_older,
        },
    ),
    (
        PerVlanSwitch,
        RetagsTheRest,
        {
            removal_leaves_the_vlan_the_port_is_in,
            late_removal_leaves_the_newer_join,
            removal_of_the_newer_join_leaves_the_older,
        },
    ),
    (
        PerVlanSwitch,
        RefusesAnAbsentMembership,
        {
            removal_leaves_the_vlan_the_port_is_in,
            removal_of_an_absent_membership_succeeds,
            second_removal_succeeds,
        },
    ),
    (
        PerVlanSwitch,
        RemovesNothing,
        {
            late_removal_leaves_the_newer_join,
            removal_of_the_newer_join_leaves_the_older,
            second_removal_succeeds,
        },
    ),
    (
        PerVlanSwitch,
        JoinsNothing,
        set(REMOVAL_CHECKS) - {removal_of_an_absent_membership_succeeds},
    ),
    (
        OneAccessVlanSwitch,
        ResetsWhateverThePortIsIn,
        {removal_leaves_the_vlan_the_port_is_in, late_removal_leaves_the_newer_join},
    ),
    (
        OneAccessVlanSwitch,
        RefusesAnotherAccessVlan,
        {
            removal_leaves_the_vlan_the_port_is_in,
            late_removal_leaves_the_newer_join,
            removal_of_an_absent_membership_succeeds,
            second_removal_succeeds,
        },
    ),
]


@pytest.mark.parametrize(
    ("switch_cls", "driver_cls", "refused_by"),
    _WRONG_DRIVERS,
    ids=lambda v: v.__name__ if isinstance(v, type) else "",
)
def test_a_driver_that_breaks_the_contract_fails_the_checks_that_name_it(
    switch_cls, driver_cls, refused_by
):
    refused = set()
    for check in REMOVAL_CHECKS:
        switch = switch_cls()
        try:
            _run(check, Layer2Bench(lambda: driver_cls(switch), switch.memberships))
        except ContractViolation:
            refused.add(check)
    assert {c.__name__ for c in refused} == {c.__name__ for c in refused_by}


def test_the_violation_says_what_the_port_had_and_what_is_left():
    switch = OneAccessVlanSwitch()
    bench = Layer2Bench(lambda: ResetsWhateverThePortIsIn(switch), switch.memberships)
    with pytest.raises(ContractViolation) as caught:
        _run(removal_leaves_the_vlan_the_port_is_in, bench)
    assert str(caught.value) == (
        "remove_from_vlan(port='eth1', vlan_id=200) must leave the port with "
        "{100: 'access'}, but the switch has {} (before the call: {100: 'access'})"
    )


def test_a_bench_that_would_prove_nothing_is_refused():
    switch = PerVlanSwitch()
    bench = Layer2Bench(lambda: PerVlanDriver(switch), switch.memberships)
    with pytest.raises(ValueError, match="two different VLANs"):
        removal_of_an_absent_membership_succeeds(bench, port="eth1", vlan_a=5, vlan_b=5)
    switch.ports["eth1"] = {VLAN_B: "tagged"}
    with pytest.raises(ValueError, match=r"must start in neither VLAN, but is in \[200\]"):
        _run(removal_of_an_absent_membership_succeeds, bench)


# --- drivers/srl_l2 against an in-memory SR Linux -------------------------------------


def _load_driver_module(package):
    name = f"{package}_driver_contract"
    spec = importlib.util.spec_from_file_location(name, _DRIVERS_DIR / package / "driver.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


srl_driver = _load_driver_module("srl_l2")


class SrLinuxModel:
    """SR Linux as far as drivers/srl_l2 uses it: `set /` and `delete /` lines staged in
    a candidate that outlives a session, applied by a commit, dropped by a discard. The
    running config is a set of paths; a delete takes every path under the one it names,
    with `*` standing for any text inside one word. A line of any other shape fails the test."""

    def __init__(self):
        self.running = set()
        self.candidate = []

    def connection(self):
        conn = MagicMock(spec=NokiaSrlSSH)
        conn.send_config_set.side_effect = self._stage
        conn.commit.side_effect = self._commit
        conn._discard.side_effect = self.candidate.clear
        conn.send_command.side_effect = self._read
        return conn

    def _stage(self, lines):
        self.candidate.extend(lines)
        return ""

    def _commit(self):
        for line in self.candidate:
            verb, root, *path = line.split()
            assert verb in ("set", "delete") and root == "/" and path, f"unmodeled line: {line}"
            if verb == "set":
                self.running.add(tuple(path))
            else:
                self.running = {p for p in self.running if not self._is_under(p, path)}
        self.candidate.clear()
        return "All changes have been committed."

    @staticmethod
    def _is_under(path, prefix):
        return len(path) >= len(prefix) and all(
            fnmatchcase(have, want) for have, want in zip(path, prefix)
        )

    def _read(self, command):
        match = re.fullmatch(r"info from running /network-instance (\S+)", command)
        assert match, f"unmodeled read: {command}"
        return "\n".join(
            " ".join(p) for p in self.running if p[:2] == ("network-instance", match[1])
        )

    def memberships(self, port):
        """VLAN id to the subinterface's configuration, for each mac-vrf that binds a
        subinterface of the port which itself exists as a bridged one."""
        found = {}
        for path in self.running:
            if len(path) != 4 or path[0] != "network-instance" or path[2] != "interface":
                continue
            bound_port, _, index = path[3].rpartition(".")
            subinterface = {p[4:] for p in self.running if p[:4] == self._sub(port, index)}
            if bound_port == port and ("type", "bridged") in subinterface:
                found[int(path[1].removeprefix("vlan"))] = frozenset(subinterface)
        return found

    @staticmethod
    def _sub(port, index):
        return ("interface", port, "subinterface", index)


@pytest.fixture
def srl_bench():
    switch = SrLinuxModel()
    context = {"HERD_ip": "192.0.2.1", "HERD_login": "admin", "HERD_password": "x"}
    with patch("netmiko.ConnectHandler", side_effect=lambda **_: switch.connection()):
        yield Layer2Bench(lambda: srl_driver.Driver(context), switch.memberships)


@each_check
def test_srl_l2_removal_touches_only_the_vlan_it_names(srl_bench, check):
    _run(check, srl_bench, port="ethernet-1/1")


@pytest.mark.parametrize(
    ("commands", "left"),
    [
        (["delete / interface {port}"], set()),
        (["delete / interface {port} subinterface *"], set()),
        (["delete / network-instance * interface {port}.*"], set()),
        ([], {VLAN_A, VLAN_B}),
    ],
    ids=["whole-port", "every-subinterface", "nothing-bound-to-it", "nothing-sent"],
)
def test_the_sr_linux_model_sees_a_removal_that_goes_too_far_or_not_far_enough(
    srl_bench, monkeypatch, commands, left
):
    """The model is not blind: the same driver with another removal is refused."""
    monkeypatch.setattr(
        srl_driver,
        "_remove_from_vlan_commands",
        lambda port, vlan_id: [line.format(port=port) for line in commands],
    )
    with pytest.raises(ContractViolation, match="must leave the port with"):
        _run(late_removal_leaves_the_newer_join, srl_bench, port="ethernet-1/1")
    assert set(srl_bench.memberships("ethernet-1/1")) == left


# --- every Layer 2 driver in the repository -------------------------------------------

SUBJECT = {"drivers/srl_l2"}
NOT_SUBJECT = {
    "drivers/mock_l2": (
        "keeps no state: HERD runs each call in a process of its own, so a set of VLANs "
        "kept on the instance would be empty at every call"
    ),
    "_make_l2_driver_zip": "a stub that records text and contacts no device",
    "_make_cisco_6509_driver_zip": "a stub that records text and contacts no device",
}


def _seeded_layer2_zips():
    """The zip builders of seedtools/drivers.py whose package has a remove_from_vlan."""
    found = {}
    for name, build in vars(seed_drivers).items():
        if not re.fullmatch(r"_make_\w+_driver_zip", name) or inspect.signature(build).parameters:
            continue
        with zipfile.ZipFile(io.BytesIO(build())) as package:
            source = package.read("driver.py").decode()
        if "def remove_from_vlan" in source:
            found[name] = source
    return found


def test_every_layer2_driver_in_the_repository_is_run_or_listed_with_a_reason():
    checked_in = {
        f"drivers/{path.parent.name}"
        for path in _DRIVERS_DIR.glob("*/driver_metadata.json")
        if json.loads(path.read_text())["connection_type"] == "Layer 2 Switch"
    }
    assert checked_in | set(_seeded_layer2_zips()) == SUBJECT | set(NOT_SUBJECT)


def test_a_driver_that_keeps_no_state_is_refused_and_not_passed():
    """drivers/mock_l2 cannot be run through the checks by mistake: with a switch that
    never changes, the first join is refused, so no check passes without a port in a
    VLAN to look at."""
    mock_l2 = _load_driver_module("mock_l2")
    bench = Layer2Bench(lambda: mock_l2.Driver({}), lambda port: {})
    with pytest.raises(ContractViolation, match="the switch does not have port eth1 in VLAN 100"):
        _run(removal_leaves_the_vlan_the_port_is_in, bench)


# --- the two seeded stubs: text only --------------------------------------------------

# The read, then the change, as each stub records them for port Gi1/1 and VLAN 100.
_STUB_TEXT = {
    "_make_l2_driver_zip": (
        [("show interfaces Gi1/1 switchport | include Access Mode VLAN", "Access Mode VLAN: 100")],
        [("interface Gi1/1; no switchport access vlan 100", "OK")],
    ),
    "_make_cisco_6509_driver_zip": (
        [
            (
                "do show interfaces Gi1/1 switchport | include Access Mode VLAN",
                "Access Mode VLAN: 100",
            )
        ],
        [
            ("interface Gi1/1", "(config-if)#"),
            ("no switchport access vlan 100", "(config-if)#"),
        ],
    ),
}

each_stub = pytest.mark.parametrize("builder", sorted(_STUB_TEXT))


def _stub(builder):
    """The stub's Driver class and the list its record_command appends to."""
    module = types.ModuleType(builder)
    exec(compile(_seeded_layer2_zips()[builder], builder, "exec"), module.__dict__)
    recorded = []
    module.record_command = lambda command, response="", exit_status="ok": recorded.append(
        (command, response, exit_status)
    )
    return module.Driver, recorded


@each_stub
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_seeded_stub_records_the_read_before_the_change(builder, dry_run):
    driver_cls, recorded = _stub(builder)
    result = driver_cls({"dry_run": dry_run}).remove_from_vlan(port="Gi1/1", vlan_id=100)
    assert result == {"success": True, "port": "Gi1/1", "vlan_id": 100, "simulated": dry_run}
    read, change = _STUB_TEXT[builder]
    if dry_run:
        assert recorded == [(c, "(simulated)", "simulated") for c, _ in read + change]
    else:
        assert recorded == [(c, response, "ok") for c, response in read + change]


@each_stub
def test_a_seeded_stub_changes_nothing_when_the_port_is_in_another_vlan(builder):
    driver_cls, recorded = _stub(builder)
    driver = driver_cls({})
    driver._read_access_vlan = lambda port, vlan_id: 200
    assert driver.remove_from_vlan(port="Gi1/1", vlan_id=100)["success"] is True
    assert recorded == []
