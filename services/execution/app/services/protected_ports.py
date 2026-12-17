"""Protected ports (ADR 0019 phase 1, rules BB-PROT-1 to BB-PROT-5).

A protected port is an end of a `shared` connection, as cabling's
`GET /internal/protected-ports` reports it. HERD never sends a change to one, except to
undo a change its own wiring ledger says it made.

`clear_port_operation` is the ONE decision. It answers a `PortClearance`, which names the
exact action, device, and ports it admits, or a `PortRefusal`. The two ways a port action
reaches a driver child both go through it:
`nats_consumer._run_driver_with_retry` (wiring, the teardown, both retry channels) starts
no child for a port action without a clearance that admits the call, and
`execution_service.run_driver_action` (`POST /execute` and a run retry) asks for the
decision before it writes a run row or loads a driver. Only this module builds a
`PortClearance`; `tests/test_protected_port_call_sites.py` pins that, and that no other
code path reaches the sandbox.

This module reads nothing itself: the protected set comes from
`app.services.wiring.upstream` (`fetch_protected_ports`, `UpstreamReader.get_protected_ports`),
which fails closed with `ProtectedPortsUnavailable`.
"""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# The actions that change which ports a switch joins: a cross-connect or a VLAN membership.
PORT_BUILD_ACTIONS = frozenset({"connect_ports", "add_to_vlan"})
PORT_UNDO_ACTIONS = frozenset({"disconnect_ports", "remove_from_vlan"})
PORT_ACTIONS = PORT_BUILD_ACTIONS | PORT_UNDO_ACTIONS

# The driver contract's arguments of the four port actions (docs/DRIVERS.md): the keys
# that name a port, and the keys that may sit beside them.
PORT_ARGUMENT_KEYS = ("port", "port_a", "port_b")
OTHER_PORT_ACTION_KEYS = frozenset({"vlan_id", "tag"})

# Why a port action was refused.
REFUSED_PROTECTED = "protected"
REFUSED_UNREAD = "unread"
REFUSED_UNJUDGEABLE = "unjudgeable"


def canonical_device_id(device_id) -> str:
    """The device id as the canonical text of its UUID; ValueError when it is not one."""
    return str(uuid.UUID(str(device_id)))


class ProtectedPorts:
    """The protected ports of a set of devices, as one read of cabling answered them.

    `covers(device_id)` is True only for a device that read named; `of(device_id)` is that
    device's protected port names, None for a device the read did not name. A device the
    read did not name is unknown, never "nothing protected".
    """

    def __init__(self, by_device: Mapping[str, Iterable[str]]):
        self._by_device = {
            canonical_device_id(device_id): frozenset(ports)
            for device_id, ports in by_device.items()
        }

    def covers(self, device_id) -> bool:
        try:
            return canonical_device_id(device_id) in self._by_device
        except ValueError:
            return False

    def of(self, device_id) -> frozenset[str] | None:
        try:
            return self._by_device.get(canonical_device_id(device_id))
        except ValueError:
            return None

    def __eq__(self, other) -> bool:
        return isinstance(other, ProtectedPorts) and self._by_device == other._by_device

    def __repr__(self) -> str:
        return f"ProtectedPorts({self._by_device!r})"


def named_ports(
    port_a: str | None, port_b: str | None, method_kwargs: dict | None
) -> tuple[str, ...] | None:
    """Every port a port action's driver call names, or None when it cannot be judged.

    The driver child receives `port_a` and `port_b` merged into `method_kwargs`, the
    kwargs winning (`driver_sandbox.execute_driver_method`), so both are read. A port is
    named under `port`, `port_a`, or `port_b`. None when a named port is not a string, or
    when the kwargs hold a key outside the contract's arguments (`vlan_id`, `tag`, and the
    three port keys), since a driver may read a port from it that this check cannot see;
    `clear_port_operation` then refuses the call only on a device with a protected port.
    """
    kwargs = method_kwargs or {}
    if not isinstance(kwargs, dict):
        return None
    if set(kwargs) - set(PORT_ARGUMENT_KEYS) - OTHER_PORT_ACTION_KEYS:
        return None
    merged: dict = {"port_a": port_a, "port_b": port_b}
    merged.update(kwargs)
    ports: list[str] = []
    for key in PORT_ARGUMENT_KEYS:
        value = merged.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return None
        if value not in ports:
            ports.append(value)
    return tuple(ports)


@dataclass(frozen=True)
class PortClearance:
    """Permission for one driver call: `action` on `device_id` naming exactly `ports`.

    `ports` is None only for a call whose ports could not be named (`named_ports` None)
    on a device the read found with no protected port: such a clearance admits a call
    whose ports cannot be named, and no other.
    """

    action: str
    device_id: str
    ports: frozenset[str] | None

    def admits(self, action: str, device_id, ports: Iterable[str] | None) -> bool:
        """True when this clearance was given for this action, device, and set of ports."""
        try:
            device = canonical_device_id(device_id)
        except ValueError:
            return False
        if self.action != action or self.device_id != device:
            return False
        if ports is None or self.ports is None:
            return ports is None and self.ports is None
        return self.ports == frozenset(ports)


@dataclass(frozen=True)
class PortRefusal:
    """A port action refused: `cause` is `protected` (`ports` holds the protected ports it
    names, as the call spelled them), `unread` (the device's protected ports were not
    read), or `unjudgeable` (the call names its ports in a way the check cannot read, on
    a device with at least one protected port)."""

    action: str
    device_id: str
    cause: str
    ports: tuple[str, ...] = ()


def port_name_key(port: str) -> str:
    """The form the manual path compares two port names in: surrounding spaces dropped,
    case folded, so `ETH1` and ` eth1` name the port `eth1` does. A vendor alias (`Et1`
    for `eth1`), a range (`eth1-2`), or a list inside one string is not recognized.
    Wiring never uses it: its names come verbatim from cabling's connection rows, and
    inventory lets one device hold `ETH1` and `eth1` as two ports."""
    return port.strip().casefold()


def clear_port_operation(
    action: str,
    device_id,
    ports: Iterable[str] | None,
    *,
    protected: ProtectedPorts | None,
    ledger_undo: bool,
    fold_names: bool,
) -> PortClearance | PortRefusal:
    """Decide whether a driver call may run `action` on `device_id` naming `ports`.

    - An action outside the four port actions is cleared; it names no port.
    - `disconnect_ports` and `remove_from_vlan` with `ledger_undo` True and ports that
      can be judged are cleared without a read: the caller has just found the
      wiring-ledger row the call undoes (BB-PROT-4). Only the wiring applies pass True.
    - Every other port action needs `protected` to cover the device, or it is refused
      `unread` (BB-PROT-5).
    - Ports that cannot be judged (None, see `named_ports`) are refused `unjudgeable`
      when the device has at least one protected port, and cleared when it has none:
      no naming can reach a protected port the device does not have.
    - It is refused `protected` when it names a protected port (BB-PROT-3, BB-PROT-4),
      and cleared otherwise. With `fold_names` True (only the manual path,
      `execution_service._assert_ports_unprotected`) names are compared by
      `port_name_key`; with it False (wiring, the teardown, both retry channels) they are
      compared exactly, as the wiring ledger and cabling compare them, so a live `eth1`
      is never refused because `ETH1` on the same device is protected.
    """
    port_tuple = None if ports is None else tuple(ports)
    try:
        device = canonical_device_id(device_id)
    except ValueError:
        return PortRefusal(action, str(device_id), REFUSED_UNREAD)
    if action not in PORT_ACTIONS:
        return PortClearance(action, device, frozenset(port_tuple or ()))
    if port_tuple is not None and action in PORT_UNDO_ACTIONS and ledger_undo:
        return PortClearance(action, device, frozenset(port_tuple))
    held = protected.of(device) if protected is not None else None
    if held is None:
        return PortRefusal(action, device, REFUSED_UNREAD)
    if port_tuple is None:
        if held:
            return PortRefusal(action, device, REFUSED_UNJUDGEABLE)
        return PortClearance(action, device, None)
    key = port_name_key if fold_names else str
    held_keys = {key(port) for port in held}
    hit = tuple(sorted({port for port in port_tuple if key(port) in held_keys}))
    if hit:
        return PortRefusal(action, device, REFUSED_PROTECTED, hit)
    return PortClearance(action, device, frozenset(port_tuple))
