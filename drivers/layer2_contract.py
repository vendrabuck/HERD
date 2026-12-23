"""Checks any Layer 2 Switch driver can be run through: what a removal may touch.

The contract is stated in docs/DRIVERS.md ("A removal touches only the VLAN it
names"): `remove_from_vlan(port, vlan_id)` changes nothing about the port's
membership in any VLAN other than `vlan_id`, nor about the port's own settings
while it is in one, and it succeeds when the port is not in that VLAN. HERD can
call it for a VLAN the port has already left: a removal that failed is owed, and
the retry drives it after the port has joined another VLAN (issue #2202). HERD
cannot check an uploaded package against this rule, so run your driver through
these checks before you upload it.

This file is not a driver package and is not part of one. It needs nothing but the
standard library, and it knows nothing about your device: you supply a
`Layer2Bench`, which is two functions.

- `new_driver()` returns a new instance of your `Driver`, connected to the thing
  that plays the switch. Every call the checks make goes to a new instance, because
  HERD runs each driver call in a process of its own. State your driver keeps on its
  class or in a module survives between the calls here and never does in HERD, and the
  checks cannot see that: do not rely on such state.
- `memberships(port)` returns the VLANs the switch has the port in, as a mapping
  from VLAN id to anything that compares equal while that membership is unchanged
  (the tag, or the configuration text). Put the port's own settings in each value too
  (admin state, mode, tagging): the checks compare nothing else, so a removal that
  shuts the port is seen only through them. Read it from the switch, or from the model
  that plays it, and never through the driver under test: a driver that answers
  success for a call that did nothing must not be able to vouch for itself. Leave
  out the default VLAN a switch puts an unassigned port in.

What plays the switch can be a small in-memory model your driver's commands are
applied to, or a lab switch. tests/unit/test_layer2_driver_contract.py does the
first for drivers/srl_l2 and tests/nos_lab/test_srl_l2_driver_live.py the second:

    @pytest.mark.parametrize("check", REMOVAL_CHECKS, ids=lambda c: c.__name__)
    def test_my_driver_removal(check):
        switch = MySwitchModel()
        bench = Layer2Bench(lambda: Driver(context_for(switch)), switch.memberships)
        check(bench, port="eth1", vlan_a=100, vlan_b=200)

Start each check with a switch on which the port is in neither VLAN. A check returns
nothing, or raises `ContractViolation` with a sentence that says what the driver
did. An exception your driver raises is not caught.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


class ContractViolation(AssertionError):
    """The driver did something the Layer 2 contract forbids."""


@dataclass(frozen=True)
class Layer2Bench:
    """A driver under test and the switch it drives; see the module docstring."""

    new_driver: Callable[[], Any]
    memberships: Callable[[str], Mapping[int, Any]]


def _call(bench, method, **kwargs):
    """One driver call as HERD makes it: a new instance, keyword arguments, and the
    returned `success` as the only word on how it went. The logout only closes what
    the instance opened, since there is no process here whose end would."""
    driver = bench.new_driver()
    try:
        result = getattr(driver, method)(**kwargs)
    finally:
        driver.logout()
    if not isinstance(result, dict) or result.get("success") is not True:
        arguments = ", ".join(f"{key}={value!r}" for key, value in kwargs.items())
        raise ContractViolation(f"{method}({arguments}) must succeed, but it answered {result!r}")


def _start(bench, port, vlan_a, vlan_b):
    """Define both VLANs, as HERD does before the first membership, and refuse a bench
    on which a check would prove nothing."""
    if vlan_a == vlan_b:
        raise ValueError("vlan_a and vlan_b must be two different VLANs")
    already = {vlan_a, vlan_b} & set(bench.memberships(port))
    if already:
        raise ValueError(f"port {port} must start in neither VLAN, but is in {sorted(already)}")
    for vlan_id in (vlan_a, vlan_b):
        _call(bench, "create_vlan", vlan_id=vlan_id)


def _join(bench, port, vlan_id, tag):
    _call(bench, "add_to_vlan", port=port, vlan_id=vlan_id, tag=tag)
    if vlan_id not in bench.memberships(port):
        raise ContractViolation(
            f"add_to_vlan answered success, but the switch does not have port {port} "
            f"in VLAN {vlan_id}"
        )


def _remove(bench, port, vlan_id):
    """Remove the port from `vlan_id` and hold the switch to the whole rule: afterwards
    the port has exactly the memberships it had, without the one in `vlan_id`."""
    before = dict(bench.memberships(port))
    _call(bench, "remove_from_vlan", port=port, vlan_id=vlan_id)
    after = dict(bench.memberships(port))
    expected = {vlan: membership for vlan, membership in before.items() if vlan != vlan_id}
    if after != expected:
        raise ContractViolation(
            f"remove_from_vlan(port={port!r}, vlan_id={vlan_id}) must leave the port with "
            f"{expected!r}, but the switch has {after!r} (before the call: {before!r})"
        )


def removal_leaves_the_vlan_the_port_is_in(bench, port, vlan_a, vlan_b, tag="tagged"):
    """Join A, remove B: the port was never in B, and it is still in A."""
    _start(bench, port, vlan_a, vlan_b)
    _join(bench, port, vlan_a, tag)
    _remove(bench, port, vlan_b)


def late_removal_leaves_the_newer_join(bench, port, vlan_a, vlan_b, tag="tagged"):
    """Join B, join A, then the removal owed on B: the port is still in A."""
    _start(bench, port, vlan_a, vlan_b)
    _join(bench, port, vlan_b, tag)
    _join(bench, port, vlan_a, tag)
    _remove(bench, port, vlan_b)


def removal_of_the_newer_join_leaves_the_older(bench, port, vlan_a, vlan_b, tag="tagged"):
    """Join A, join B, remove B: whatever the port still had beside B, it keeps. On a
    switch with one access VLAN per port that is nothing."""
    _start(bench, port, vlan_a, vlan_b)
    _join(bench, port, vlan_a, tag)
    _join(bench, port, vlan_b, tag)
    _remove(bench, port, vlan_b)


def removal_of_an_absent_membership_succeeds(bench, port, vlan_a, vlan_b, tag="tagged"):
    """Remove a port that is in no VLAN: success, and nothing changes."""
    _start(bench, port, vlan_a, vlan_b)
    _remove(bench, port, vlan_a)


def second_removal_succeeds(bench, port, vlan_a, vlan_b, tag="tagged"):
    """Join A, remove A twice: the first takes the port out, the second succeeds too."""
    _start(bench, port, vlan_a, vlan_b)
    _join(bench, port, vlan_a, tag)
    _remove(bench, port, vlan_a)
    _remove(bench, port, vlan_a)


# Run every one of them, each on a switch of its own.
REMOVAL_CHECKS = (
    removal_leaves_the_vlan_the_port_is_in,
    late_removal_leaves_the_newer_join,
    removal_of_the_newer_join_leaves_the_older,
    removal_of_an_absent_membership_succeeds,
    second_removal_succeeds,
)
