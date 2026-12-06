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
"""

import httpx

from .catalog import (
    L1_PORTS_PER_SLOT,
    L2_DUT_PORTS_MAX,
    L2_PORTS_PER_CLIENT,
    L2_PORTS_PER_PA,
)
from .client import BASE
from .pool import SeedRequestError, send_with_retry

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


def _already_cabled(client: httpx.Client, device_id: str) -> bool:
    """The re-runnability guard: whether the fabric's first switch has a cable."""
    resp = client.get(
        f"{BASE}/cabling/connections",
        params={"device_id": device_id, "limit": 1},
    )
    if resp.status_code != 200:
        return False
    data = resp.json()
    return data.get("total", len(data.get("items", []))) > 0


def post_connection_rows(client: httpx.Client, rows: list[dict]) -> int:
    """Send `rows` in order, BULK_BATCH at a time; returns how many were created.

    The first batch with a rejected row fails the seed: SeedRequestError names
    the route, how many of that batch's rows were rejected, the first one's
    reason, and how many rows were created up to then. No later batch is sent.
    The batch's accepted rows, and every earlier batch's, stay created (the route
    commits them together). A rerun then creates nothing for that fabric if its
    first switch already holds a cable, as it does once any of that switch's rows
    was created (the first batch holds its first rows): the rerun guard,
    `_already_cabled`, looks at that one switch only (issue #1753).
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
            first_reason = next(
                (row.get("error") for row in report["rows"] if row["status"] != "created"),
                None,
            )
            raise SeedRequestError(
                "POST",
                resp.request.url.path,
                resp.status_code,
                f"{report['rejected']} of {len(batch)} row(s) in the batch from row {start} "
                f"rejected, the first because: {first_reason}; {created} row(s) created "
                "so far stay created",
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


def create_connections(
    client: httpx.Client,
    pa_device_ids: list[str],
    client_device_ids: list[str],
    edge_switch_ids: list[str],
    hub_switch_ids: list[str],
) -> int:
    """Create the L1 fabric (see l1_connection_rows); returns the rows created.

    Skips everything when the first edge switch already has a connection.
    """
    if edge_switch_ids and _already_cabled(client, edge_switch_ids[0]):
        print("  Connections already exist, skipping cabling")
        return 0
    rows = l1_connection_rows(pa_device_ids, client_device_ids, edge_switch_ids, hub_switch_ids)
    print(
        f"  Creating {len(rows)} L1 connections ({len(pa_device_ids)} PA devices, "
        f"{len(client_device_ids)} client devices, {len(edge_switch_ids)} edge x "
        f"{len(hub_switch_ids)} hub switches) in batches of {BULK_BATCH}..."
    )
    return post_connection_rows(client, rows)


def create_l2_connections(
    client: httpx.Client,
    pa_device_ids: list[str],
    client_device_ids: list[str],
    l2_switch_ids: list[str],
    l2_hub_switch_ids: list[str],
) -> int:
    """Create the L2 fabric (see l2_connection_rows); returns the rows created.

    Skips everything when the first L2 edge switch already has a connection.
    """
    if not l2_switch_ids:
        return 0
    if _already_cabled(client, l2_switch_ids[0]):
        print("  L2 connections already exist, skipping")
        return 0
    rows = l2_connection_rows(pa_device_ids, client_device_ids, l2_switch_ids, l2_hub_switch_ids)
    print(
        f"  Creating {len(rows)} L2 connections ({len(pa_device_ids)} PA devices, "
        f"{len(client_device_ids)} client devices, {len(l2_switch_ids)} edge x "
        f"{len(l2_hub_switch_ids)} hub switches) in batches of {BULK_BATCH}..."
    )
    return post_connection_rows(client, rows)
