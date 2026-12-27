"""Physical cabling: the L1 and L2 connection fabrics.

The rows are planned first, by pure functions (`l1_connection_rows`,
`l2_connection_rows`), then sent through `POST /cabling/connections/bulk` in
batches of at most `BULK_BATCH` rows (issue #1307). The bulk route applies the
single create's per-row rules (the self-loop refusal and the device-group
boundary) and creates every row that passes in one commit, so it creates the
rows the one-request-per-row seed created; about 6,900 requests become about 35.
Rows of one batch share a `created_at`; the connection listing breaks that tie
by id (`created_at desc, id`). One difference: when inventory cannot confirm a
device's group membership, the single create let the row through, and the bulk
route answers 503 for the whole batch. It looks each distinct device of a batch
up separately, so a batch is that many inventory calls (about 60 for an L1
batch, about 130 for an L2 one); the `[seed-wait]` lines and the closing wait
summary show how often that answer came.

A batch answered 503 (inventory could not confirm device-group membership, and
nothing was created) is sent again after the answer's `Retry-After`, one second
when it names none, as `send_with_retry` does for every seed request; a batch
still refused after that, or answered with any status but 200, fails the seed
with the route and the status. A row the route rejects fails the seed too
(`post_connection_rows`): the seed plans only rows it expects to be created, so
a rejected one means the stack and the plan disagree, and the run must say so
rather than leave a fabric short.

A fabric is complete when every planned row exists except the two kinds the
seed does not send (issue #1753): a row cabling's device-group boundary refuses,
and a row one of whose ports carries a connection outside the plan. So the rows
it sends are the ones cabling's device-group boundary allows and whose ports
carry no connection outside the plan. One listing of every connection
(`StackCabling`, read once and shared by both fabrics) tells which planned rows
exist, compared as unordered pairs of (device, port) ends, and only the others
are considered, once the devices at their ends confirm them absent (below). So a
run stopped after some of a fabric's batches gets the rest on the next run, and a
complete fabric gets no write. The two kinds of missing row not sent are each
counted, named in one WARNING line, and reported again under `Done.`:

- a row one of whose ports carries a connection outside the plan
  (`PORT_IN_USE`): this is the seed's own choice, not a rule of the stack's.
  The cabling routes do not refuse a second connection on a port, so sending it
  would cable a second link beside one a user made in its place;
- a row whose two devices are in device groups that share none
  (`NO_SHARED_GROUP`): cabling refuses it while its device-group boundary is on,
  the default. Most of the seed's own DUT-to-edge rows are such rows once its
  lab groups exist (the first run cables before it makes them), so a rerun
  sending one a user deleted would otherwise fail. The seed reads the
  membership the boundary reads (`device_group_membership`) only when a fabric
  has a row it might send.

On a fresh stack the listing is one request; on a seeded one it is a page per
500 connections.

Absent is confirmed, not read off that one listing (issue #2246). A walk by offset
over a list that changes can miss a row: a connection deleted between two pages
moves every later one up by one, and cabling accepts a second copy of a connection
(TOPO-CONN-4), so nothing downstream would catch the mistake. Before a planned row
the listing lacks is judged, on a stack that listed any connection, the seed reads
the connections of the devices at both its ends (`StackCabling.confirm_absent`): a
row found there exists, and a connection outside the plan found there keeps its
ports. That is one listing for each device of a missing row, at most once a run. An
empty stack and a fabric with no missing row pay none; a complete fabric short of a
row the seed does not send (above) pays it for that row's devices on every run. What
stays possible: a device with more than a page of connections is itself read by
offset, and a connection made after the read is not seen.

A planned connection listed more than once is counted in one WARNING on every run that
gets past the cabling (`StackCabling.warn_of_copies`). The seed deletes no connection:
it cannot tell its own copy from one a user made. Copies are told apart by id, so a
connection deleted and made again between two of a run's reads counts as two in that
run, though the stack holds one.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx

from .catalog import (
    L1_PORTS_PER_SLOT,
    L2_DUT_PORTS_MAX,
    L2_PORTS_PER_CLIENT,
    L2_PORTS_PER_PA,
)
from .client import BASE, fetch_all_items
from .pool import SeedRequestError, expect, send_with_retry

# ConnectionBulkCreate's cap on items per request.
BULK_BATCH = 200

PORTS_PER_PA = 6
PORTS_PER_CLIENT = 2


def _row(device_a: str, port_a: str, device_b: str, port_b: str) -> dict:
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "connection_type": "ethernet",
    }


def _ends(row: dict) -> tuple[tuple[str, str], tuple[str, str]]:
    return (str(row["device_a_id"]), row["port_a"]), (str(row["device_b_id"]), row["port_b"])


def connection_key(row: dict) -> frozenset[tuple[str, str]]:
    """A connection's identity: its two (device, port) ends, in either order."""
    return frozenset(_ends(row))


# Why a planned connection was not sent. Each is printed in a WARNING line and
# counted under `Done.`; neither fails the seed.
PORT_IN_USE = "a port at one of its ends carries a connection outside the plan"
NO_SHARED_GROUP = (
    "its two devices are in device groups that share none, which cabling refuses "
    "while its device-group boundary is on (the default)"
)

# How a WARNING about a connection listed more than once ends.
COPIES_KEPT = "the seed deletes none, so delete the extra ones on the Connections page"

# What `ensure_connection` answers when it sent nothing because the row exists.
EXISTED = "existed"
CREATED = "created"


def _ids_by_key(listed: Iterable[dict]) -> dict[frozenset[tuple[str, str]], set[str]]:
    """The ids of the listed connections, by `connection_key`: a key with two ids is a
    connection listed twice, however often each copy was read. The stack holds it twice
    too, unless it was deleted and made again, under a new id, between two reads."""
    ids: dict[frozenset[tuple[str, str]], set[str]] = {}
    for row in listed:
        ids.setdefault(connection_key(row), set()).add(row["id"])
    return ids


def listed_connections(client: httpx.Client, device_id: str | None = None) -> list[dict]:
    """Every connection the stack lists (of one device's when `device_id` is
    given); a failed page raises SeedRequestError."""
    params = {"device_id": device_id} if device_id is not None else None
    return fetch_all_items(client, f"{BASE}/cabling/connections", params=params)


def device_group_membership(client: httpx.Client) -> dict[str, set[str]]:
    """Each grouped device's id, mapped to the ids of the device groups it is in.

    Cabling's boundary reads one device's groups at a time from inventory
    (`GET /device-groups/device/{id}`, services/cabling/app/services/
    device_group_guard.py); this reads the same membership a group at a time: one
    listing of the device groups, then one read of each group that holds a
    device (`GET /inventory/device-groups/{id}`), so a run pays one request per
    non-empty group rather than one per device. A device no group holds is in
    none. Any answer but 200 raises SeedRequestError.
    """
    membership: dict[str, set[str]] = {}
    for group in fetch_all_items(client, f"{BASE}/inventory/device-groups"):
        if not group["device_count"]:
            continue
        route = f"{BASE}/inventory/device-groups/{group['id']}"
        for member in expect(client.get(route), {200}).json()["devices"]:
            membership.setdefault(str(member["device_id"]), set()).add(str(group["id"]))
    return membership


def boundary_refuses(row: dict, membership: dict[str, set[str]]) -> bool:
    """Whether cabling's device-group boundary refuses `row` (TOPO-BOUND-1,
    `_enforce_device_group_boundary` in services/cabling/app/services/
    connection_service.py): both devices are in a group and their groups share
    none. A device in no group may be cabled to anything, and the route makes no
    exception for an admin. The rule holds while the boundary is on, its
    default; no route tells the seed the setting, so it assumes the default."""
    a = membership.get(str(row["device_a_id"]), set())
    b = membership.get(str(row["device_b_id"]), set())
    return bool(a and b and a.isdisjoint(b))


def ensure_connection(
    client: httpx.Client, device_a: str, port_a: str, device_b: str, port_b: str
) -> str:
    """Make one connection exist unless the seed does not send it.

    For the opt-in labs' single cables. The seed sends it only when cabling's
    device-group boundary allows it and neither of its ports carries another
    connection (the seed's own check; cabling does not refuse a second
    connection on a port). Answers EXISTED when the connection is
    listed, CREATED when it was created now, or the reason it was not sent
    (PORT_IN_USE, NO_SHARED_GROUP; see the module docstring), which the caller
    prints in a WARNING. One listing of each device's connections; when it shows
    neither the connection nor another on its ports, a second one to confirm that
    (issue #2246), since a device with more than a page of connections can lose a
    row to a delete between two pages; then the device-group membership
    (`device_group_membership`), and `POST /cabling/connections` unless the
    boundary would refuse it. A connection listed more than once prints a WARNING
    here. Any answer but 200 to a read or 201 to the create raises
    SeedRequestError.
    """
    row = _row(device_a, port_a, device_b, port_b)
    key = connection_key(row)
    for _read in ("first look", "confirmation"):
        listed = _ids_by_key(
            found for device in (device_a, device_b) for found in listed_connections(client, device)
        )
        if key in listed:
            if len(listed[key]) > 1:
                print(
                    f"  WARNING: the connection {device_a}:{port_a} to {device_b}:{port_b} "
                    f"is listed {len(listed[key])} times; {COPIES_KEPT}"
                )
            return EXISTED
        if key & {end for other in listed for end in other}:
            return PORT_IN_USE
    if boundary_refuses(row, device_group_membership(client)):
        return NO_SHARED_GROUP
    expect(client.post(f"{BASE}/cabling/connections", json=row), {201})
    return CREATED


class StackCabling:
    """What the stack holds that decides which planned rows a fabric sends.

    Built from one listing of every connection, read once for both fabrics, and
    completed by `confirm_absent`: `listed` maps each listed connection's identity
    (`connection_key`) to the ids it is listed under, and `foreign_ends` are the
    (device, port) ends of the listed connections that are no row of `planned`
    (both fabrics' rows), such as a cable a user made in place of a seeded one. A
    seeded row of one fabric may share an end with the other's (a PA device's eth6 is
    in both), so only a connection outside the plan makes an end foreign. The
    device-group membership is read on the first call of `membership()`, at most once
    a run.
    """

    def __init__(self, client: httpx.Client, planned: list[dict]) -> None:
        self._client = client
        self._planned_keys = {connection_key(row) for row in planned}
        self.listed: dict[frozenset[tuple[str, str]], set[str]] = {}
        self.foreign_ends: set[tuple[str, str]] = set()
        self._record(listed_connections(client))
        self._confirmed_devices: set[str] = set()
        self._membership: dict[str, set[str]] | None = None

    def _record(self, listed: list[dict]) -> None:
        for key, ids in _ids_by_key(listed).items():
            self.listed.setdefault(key, set()).update(ids)
            if key not in self._planned_keys:
                self.foreign_ends.update(key)

    def missing(self, rows: list[dict]) -> list[dict]:
        return [row for row in rows if connection_key(row) not in self.listed]

    def confirm_absent(self, rows: list[dict]) -> list[dict]:
        """Those of `rows` the stack does not hold, each confirmed (issue #2246): the
        connections of both devices of every row the listing lacks are read and
        recorded, a device at most once a run. Both ends, because a connection
        outside the plan on one port may be listed, of the row's two devices, under
        that port's only. A stack whose listing was empty is not read again."""
        missing = self.missing(rows)
        if not self.listed:
            return missing
        for device in (d for row in missing for d, _port in _ends(row)):
            if device not in self._confirmed_devices:
                self._record(listed_connections(self._client, device))
                self._confirmed_devices.add(device)
        return self.missing(missing)

    def warn_of_copies(self) -> None:
        """One WARNING with the number of planned connections listed more than once
        (under more than one id; see `_ids_by_key`)."""
        copied = sum(1 for key in self._planned_keys if len(self.listed.get(key, ())) > 1)
        if copied:
            print(f"  WARNING: {copied} planned connection(s) listed more than once; {COPIES_KEPT}")

    def membership(self) -> dict[str, set[str]]:
        if self._membership is None:
            self._membership = device_group_membership(self._client)
        return self._membership


@dataclass
class FabricResult:
    """What `send_missing` did with a fabric's planned rows."""

    planned: int
    created: int
    # Each reason a planned row was not sent, mapped to how many were not.
    not_sent: dict[str, int] = field(default_factory=dict)

    @property
    def confirmed(self) -> int:
        """The planned rows that exist now: listed before, or created."""
        return self.planned - sum(self.not_sent.values())


def post_connection_rows(client: httpx.Client, rows: list[dict]) -> int:
    """Send `rows` in order, BULK_BATCH at a time; returns how many were created.

    The first batch with a rejected row fails the seed: SeedRequestError names
    the route, how many of that batch's rows were rejected, the first rejected
    row's place in `rows` and its two ports, and how many rows were created up to
    then; its count is the rows of `rows` left uncreated. It does not quote the
    route's reason, which is response text. No later batch is sent. The batch's
    accepted rows, and every earlier batch's, stay created (the route commits
    them together); a rerun sends only the rows still absent (issue #1753).
    """
    created = 0
    route = f"{BASE}/cabling/connections/bulk"
    for start in range(0, len(rows), BULK_BATCH):
        batch = rows[start : start + BULK_BATCH]
        resp = send_with_retry(
            client, "POST", route, accept=frozenset({200}), json={"items": batch}
        )
        report = resp.json()
        created += report["created"]
        if report["rejected"]:
            first = next(row["index"] for row in report["rows"] if row["status"] != "created")
            first_row = batch[first]
            raise SeedRequestError(
                "POST",
                resp.request.url.path,
                resp.status_code,
                f"{report['rejected']} of {len(batch)} row(s) in the batch from row {start} "
                f"rejected, the first row {start + first} ({first_row['port_a']} to "
                f"{first_row['port_b']}); {created} row(s) created so far stay created",
                count=len(rows) - created,
                unit="row",
            )
    return created


def l1_connection_rows(
    pa_device_ids: list[str],
    client_device_ids: list[str],
    edge_switch_ids: list[str],
    hub_switch_ids: list[str],
) -> list[dict]:
    """The L1 fabric's rows: DUT-to-edge, edge-to-hub, hub-to-hub.

    PA devices get up to 6 connections (eth1-eth6), client devices 2 (eth1-eth2),
    round-robin across the edge switches. Each edge switch fills slots 0-6 (224
    ports); a DUT whose edge switch is full gets no more rows. Each edge switch
    connects to both hubs through slot 7, and the two hubs to each other.
    """
    rows: list[dict] = []
    if not edge_switch_ids:
        return rows
    dut_ports_per_switch = 7 * L1_PORTS_PER_SLOT  # 224
    edge_port_counters = [0] * len(edge_switch_ids)

    def edge_rows(dut_id: str, edge_idx: int, ports: int) -> None:
        for port_idx in range(ports):
            port_num = edge_port_counters[edge_idx]
            if port_num >= dut_ports_per_switch:
                break
            slot = port_num // L1_PORTS_PER_SLOT
            port = (port_num % L1_PORTS_PER_SLOT) + 1
            rows.append(
                _row(dut_id, f"eth{port_idx + 1}", edge_switch_ids[edge_idx], f"0/{slot}/{port}")
            )
            edge_port_counters[edge_idx] += 1

    total_pa = len(pa_device_ids)
    for i, dut_id in enumerate(pa_device_ids):
        edge_rows(dut_id, i % len(edge_switch_ids), PORTS_PER_PA)
    for i, dut_id in enumerate(client_device_ids):
        edge_rows(dut_id, (total_pa + i) % len(edge_switch_ids), PORTS_PER_CLIENT)

    hub_port_counters = [0] * len(hub_switch_ids)
    for edge_id in edge_switch_ids:
        for hub_idx, hub_id in enumerate(hub_switch_ids):
            hub_port = hub_port_counters[hub_idx] + 1
            hub_slot = (hub_port - 1) // L1_PORTS_PER_SLOT
            hub_port_in_slot = ((hub_port - 1) % L1_PORTS_PER_SLOT) + 1
            rows.append(
                _row(edge_id, f"0/7/{hub_idx + 1}", hub_id, f"0/{hub_slot}/{hub_port_in_slot}")
            )
            hub_port_counters[hub_idx] += 1

    if len(hub_switch_ids) == 2:
        rows.append(_row(hub_switch_ids[0], "0/7/1", hub_switch_ids[1], "0/7/1"))
    return rows


def l2_connection_rows(
    pa_device_ids: list[str],
    client_device_ids: list[str],
    l2_switch_ids: list[str],
    l2_hub_switch_ids: list[str],
) -> list[dict]:
    """The L2 fabric's rows: DUT-to-edge, edge-to-hub, hub-to-hub.

    PA devices use eth6-eth7, clients eth3, round-robin across the L2 edge
    switches until each has used its first L2_DUT_PORTS_MAX ports. Each edge
    switch connects to both hubs through eth47 and eth48, and the hubs to each
    other through eth47.
    """
    rows: list[dict] = []
    if not l2_switch_ids:
        return rows
    l2_port_counters = [0] * len(l2_switch_ids)

    def edge_rows(dut_id: str, l2_idx: int, ports: int, first_port: int) -> None:
        for port_idx in range(ports):
            l2_port = l2_port_counters[l2_idx] + 1
            if l2_port > L2_DUT_PORTS_MAX:
                break
            rows.append(
                _row(
                    dut_id,
                    f"eth{first_port + port_idx}",
                    l2_switch_ids[l2_idx],
                    f"eth{l2_port}",
                )
            )
            l2_port_counters[l2_idx] += 1

    total_pa = len(pa_device_ids)
    for i, dut_id in enumerate(pa_device_ids):
        edge_rows(dut_id, i % len(l2_switch_ids), L2_PORTS_PER_PA, 6)
    for i, dut_id in enumerate(client_device_ids):
        edge_rows(dut_id, (total_pa + i) % len(l2_switch_ids), L2_PORTS_PER_CLIENT, 3)

    l2_hub_port_counters = [0] * len(l2_hub_switch_ids)
    for edge_id in l2_switch_ids:
        for hub_idx, hub_id in enumerate(l2_hub_switch_ids):
            hub_port = l2_hub_port_counters[hub_idx] + 1
            rows.append(_row(edge_id, f"eth{47 + hub_idx}", hub_id, f"eth{hub_port}"))
            l2_hub_port_counters[hub_idx] += 1

    if len(l2_hub_switch_ids) == 2:
        rows.append(_row(l2_hub_switch_ids[0], "eth47", l2_hub_switch_ids[1], "eth47"))
    return rows


def send_missing(
    client: httpx.Client, label: str, rows: list[dict], stack: StackCabling
) -> FabricResult:
    """Send the planned `rows` the stack lacks, those cabling's device-group
    boundary allows and whose ports carry no connection outside the plan (see the
    module docstring); returns what was planned, created, and not sent.

    A row the listing lacks is confirmed absent before anything else is decided
    about it (`StackCabling.confirm_absent`), so one that exists is neither sent
    again nor reported as not sent. The device-group membership is read only when a
    missing row passed the port check, so a fabric with no missing row reads
    none. A row the route rejects all the same fails the seed (`post_connection_rows`).
    """
    missing = stack.confirm_absent(rows)
    in_use = [row for row in missing if connection_key(row) & stack.foreign_ends]
    candidates = [row for row in missing if not connection_key(row) & stack.foreign_ends]
    refused: list[dict] = []
    if candidates:
        membership = stack.membership()
        refused = [row for row in candidates if boundary_refuses(row, membership)]
        candidates = [row for row in candidates if not boundary_refuses(row, membership)]
    print(
        f"  {label}: {len(rows)} planned, {len(rows) - len(missing)} already present, "
        f"creating {len(candidates)} in batches of {BULK_BATCH}"
    )
    result = FabricResult(planned=len(rows), created=0)
    for reason, skipped in ((PORT_IN_USE, in_use), (NO_SHARED_GROUP, refused)):
        if skipped:
            result.not_sent[reason] = len(skipped)
            print(f"  WARNING: {label}: {len(skipped)} planned row(s) not sent: {reason}")
    result.created = post_connection_rows(client, candidates)
    return result
