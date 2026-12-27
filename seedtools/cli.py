"""Command-line entry point: `python -m seedtools <subcommand>`.

Subcommands:
  full  the standard demo population (users, drivers, templates, devices,
        ports, L1/L2 switches, cabling, groups, topologies, ACL fixtures),
        with SEED_FRR=1 / SEED_NOS=1 layering the two lab demos on top.
  acl   the Santa Clara ACL fixtures only (the retired --acl-only).
  frr   the FRR live-config demo only; --full runs the whole population with
        it layered on, which is what scripts/seed_frr_demo.sh did.
  nos   the NOS test lab only (the retired --nos-only); --full runs the whole
        population with it layered on, which is what
        scripts/seed_nos_lab.sh --full did.
  manual  the user manual's sample data on a seeded stack (`make seed-manual`;
        seedtools/manual.py): the pieces its real screenshots need; --only
        PIECE runs one. A refusal prints `seed-manual refused: <sentence>`.

Every subcommand is re-runnable: the seed is get-or-create throughout, so
existing resources are skipped, and a run stopped part way is completed by the
next (each phase's definition of complete is written beside it: ports in
`inventory.ensure_ports`, cabling in `cabling`, memberships and permissions in
`groups`, admin roles in `users`, topology canvases in
`topologies.get_or_create_topology`).

A request the seed could not complete fails it (issue #1753): `main` prints one
line on stderr naming the phase, how much was left undone, the method, the
route, and the status (`pool.failure_line`; never a response body), prints no
`Done.`, and exits 1. `Done.` comes only after every phase has confirmed its
population, and its counts are the ones the phases confirmed.

What stays best effort, by decision, each printing a WARNING line instead of
failing the seed:

- the requests of the FRR demo's reservation, which needs the external slice1
  lab and execution's provisioning (`frr_demo`); each WARNING names the method,
  the route, and the status. These are the routes of `pool.BEST_EFFORT_ROUTES`,
  and this list must equal that table:
    - `GET /reservations/`
    - `DELETE /reservations/{id}`
    - `POST /reservations/`
    - `GET /reservations/{id}`
- cases where no request is involved, each WARNING naming the case:
    - the ACL fixtures on a stack with no device template declaring the seeded
      fields (`acl_fixtures`);
    - the FRR and NOS lab driver packages missing from the checkout (nothing to
      upload; `drivers`);
    - a planned connection, of a fabric or of an opt-in lab, that the seed does
      not send: one whose devices are in device groups that share none (cabling's
      device-group boundary refuses it), or one of whose ports carries a
      connection outside the plan (the seed's own check; cabling does not refuse
      a second connection on a port), in `cabling`; a fabric prints one WARNING
      per class with its count and reason, a lab cable one WARNING of its own,
      and the line after `Done.` repeats the fabrics' counts;
    - a planned connection the stack lists more than once, in `cabling`: the
      fabrics print one WARNING with the number of them, a lab cable one of its
      own, and the seed deletes no copy.
"""

import argparse
import os
import sys

import httpx

from .acl_fixtures import seed_acl_test_fixtures
from .cabling import StackCabling, l1_connection_rows, l2_connection_rows, send_missing
from .catalog import (
    DEFAULT_PORT_COUNT,
    DEVICE_TEMPLATES,
    DEVICES,
    ISOLATED_DEMO_IP_BASE,
    L1_PORTS_TOTAL,
    L1_SWITCHES_PER_LAB,
    L2_PORTS_TOTAL,
    L2_SWITCHES_PER_LAB,
    NUM_ADMINS,
    NUM_EDGE_SWITCHES,
    NUM_HUB_SWITCHES,
    NUM_ISOLATED_DEMO_DEVICES,
    NUM_L2_HUB_SWITCHES,
    NUM_L2_SWITCHES,
    NUM_LAB_ADMINS,
    NUM_USERS,
    POLL_INTERVAL_SECONDS,
    PORT_SECTIONS,
    SECTIONS,
    SEED_USERS,
    TEMPLATE_PORT_COUNTS,
)
from .client import BASE, EMAIL, login, login_as
from .drivers import (
    _make_cisco_6509_driver_zip,
    _make_l1_driver_zip,
    _make_l2_driver_zip,
    _make_management_demo_driver_zip,
    get_or_create_driver,
)
from .frr_demo import seed_frr_demo
from .groups import (
    add_group_member,
    bulk_add_devices_to_group,
    bulk_add_permissions_to_device_group,
    bulk_remove_devices_from_group,
    bulk_remove_from_group,
    get_all_user_ids,
    get_or_create_device_group,
    get_or_create_group,
)
from .icons import LAYER_1_SWITCH, SWITCH, icon_for
from .inventory import (
    create_l1_switch_ports,
    create_ports,
    get_or_create_device,
    get_or_create_template,
)
from .manual import MANUAL_ACCOUNTS, STORY, ManualSeedRefused, Story, run_story
from .nos_lab import seed_nos_lab
from .pool import USER_POOL_SIZE, WAITS, BackgroundJob, SeedRequestError, failure_line
from .timing import PhaseTimes
from .topologies import seed_topologies
from .users import CREATED, EXISTED, create_users


def connect() -> httpx.Client:
    """Build an httpx client already carrying a superadmin bearer token."""
    client = httpx.Client(verify=False, timeout=30.0)
    token = login(client)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def connect_account(username: str) -> httpx.Client:
    """Build an httpx client signed in as one seeded account (`seedtools.catalog`) or
    one the manual's story creates (`seedtools.manual.MANUAL_ACCOUNTS`)."""
    accounts = (*SEED_USERS, *MANUAL_ACCOUNTS)
    account = next((a for a in accounts if a["username"] == username), None)
    if account is None:
        raise ManualSeedRefused(
            f"{username} is not a seeded account (seedtools/catalog.py) nor one the "
            "manual's story creates (seedtools/manual.py)"
        )
    client = httpx.Client(verify=False, timeout=30.0)
    token = login_as(client, account["email"], account["password"], username)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def start_users(client: httpx.Client, times: PhaseTimes) -> BackgroundJob:
    """Register the seed users on their own thread, beside the inventory phases.

    User creation is bcrypt-bound inside auth and nothing before "Group Members"
    reads a seed user, so the drivers, templates, devices, ports, cabling,
    topologies, and the empty groups are created while auth hashes (issue
    #1307). `run_full` joins the job before the first membership write.
    """
    print("\n--- Users ---")
    print(
        f"  Registering {len(SEED_USERS)} users on {USER_POOL_SIZE} workers, "
        "beside the inventory phases below"
    )

    def target(stop):
        with times.phase("Users", note="beside the inventory phases"):
            try:
                return create_users(client, stop=stop)
            except SeedRequestError as exc:
                exc.phase = "Users"
                raise

    return BackgroundJob(target, name="seed-users")


def run_full(
    client: httpx.Client,
    seed_frr: bool = False,
    seed_nos: bool = False,
    times: PhaseTimes | None = None,
) -> None:
    """The standard demo population. Was seed_devices_public.py's main().

    Prints one `[seed-time]` line as each phase ends and the phase table at the
    end (seedtools/timing.py), then the count of 429 and 503 waits per route
    (seedtools/pool.py, `WAITS`), which a failed or interrupted run prints too. A
    failure anywhere, or an interrupt, stops the user pool and waits for its
    requests in flight before it propagates; a SeedRequestError leaves with the
    phase it happened in (`phase`).
    """
    times = times if times is not None else PhaseTimes()
    times.start()
    WAITS.reset()
    users_job = start_users(client, times)
    times.on_lap = users_job.raise_if_failed
    try:
        _run_full_phases(client, users_job, times, seed_frr=seed_frr, seed_nos=seed_nos)
    except BaseException as exc:
        if isinstance(exc, SeedRequestError) and exc.phase is None:
            exc.phase = times.current
        users_job.cancel()
        print("\n" + WAITS.summary())
        raise
    times.finish()
    print("\n" + times.table())
    print("\n" + WAITS.summary())


def _run_full_phases(
    client: httpx.Client,
    users_job: BackgroundJob,
    times: PhaseTimes,
    *,
    seed_frr: bool,
    seed_nos: bool,
) -> None:
    # Drivers
    times.lap("Drivers")
    print("\n--- Drivers ---")
    management_demo_zip = _make_management_demo_driver_zip()
    network_driver_id = get_or_create_driver(
        client, "Network OS Management", "Management", zip_bytes=management_demo_zip
    )
    endpoint_driver_id = get_or_create_driver(
        client, "Endpoint Management", "Management", zip_bytes=management_demo_zip
    )
    l1_driver_id = get_or_create_driver(
        client,
        "L1 Switch Driver",
        "Layer 1 Switch",
        zip_bytes=_make_l1_driver_zip(),
    )
    l2_driver_id = get_or_create_driver(
        client,
        "L2 Switch Driver",
        "Layer 2 Switch",
        zip_bytes=_make_l2_driver_zip(),
    )
    cisco_6509_driver_id = get_or_create_driver(
        client,
        "Cisco 6509 L2 Driver",
        "Layer 2 Switch",
        zip_bytes=_make_cisco_6509_driver_zip(),
    )

    # Map template names to driver ids
    CLIENT_TEMPLATE_NAMES = {
        "Windows 10 Client",
        "Windows 11 Client",
        "macOS Client",
        "Ubuntu Client",
    }

    # Templates
    times.lap("Templates")
    print("\n--- Templates ---")
    template_ids: dict[str, str] = {}
    for tmpl in DEVICE_TEMPLATES:
        driver_id = (
            endpoint_driver_id if tmpl["name"] in CLIENT_TEMPLATE_NAMES else network_driver_id
        )
        template_ids[tmpl["name"]] = get_or_create_template(
            client,
            tmpl["name"],
            "device",
            tmpl["description"],
            tmpl["sections"],
            driver_id=driver_id,
            vendor=tmpl["vendor"],
            model=tmpl["model"],
            icon=tmpl["icon"],
        )

    # L1 switch template (non-exclusive: shared infrastructure)
    l1_template_id = get_or_create_template(
        client,
        "L1-Switch-256",
        "device",
        "Layer 1 switch with 256 backplane ports (8 slots x 32 ports)",
        SECTIONS,
        driver_id=l1_driver_id,
        exclusive=False,
        vendor="Generic",
        model="L1-Switch-256",
        icon=icon_for(LAYER_1_SWITCH),
    )

    # L2 switch template (non-exclusive: shared infrastructure). No
    # template-level poll cadence: health polling for the screenshot demo is
    # opt-in per-device on a curated subset (see POLL_SUBSET_COUNTS and the L2
    # hub devices enrolled below), so a fresh environment populates badges
    # within minutes instead of polling every L2 edge switch.
    l2_template_id = get_or_create_template(
        client,
        "L2-Switch-48",
        "device",
        "Layer 2 switch with 48 access ports",
        SECTIONS,
        driver_id=l2_driver_id,
        exclusive=False,
        vendor="Generic",
        model="L2-Switch-48",
        icon=icon_for(SWITCH),
    )

    # Cisco Catalyst 6509 demo template (non-exclusive: shared infrastructure)
    cisco_6509_template_id = get_or_create_template(
        client,
        "Cisco-Catalyst-6509",
        "device",
        "Cisco Catalyst 6509 Layer 2 switch (demo, 48 GigabitEthernet ports on slot 1)",
        SECTIONS,
        driver_id=cisco_6509_driver_id,
        exclusive=False,
        vendor="Cisco",
        model="Catalyst 6509",
        icon=icon_for(SWITCH),
    )

    # No icon on a port template: the frontend draws no port template icon, and a
    # port row carries its template's icon (template_icon) on every port read.
    port_template_id = get_or_create_template(
        client, "1Gb Copper", "port", "1Gb copper Ethernet port", PORT_SECTIONS
    )

    # DUT Devices
    times.lap("DUT Devices")
    print("\n--- DUT Devices ---")
    device_ids: list[str] = []
    pa_device_ids: list[str] = []
    client_device_ids: list[str] = []
    total_devs = len(DEVICES)
    for i, dev in enumerate(DEVICES, 1):
        did = get_or_create_device(
            client,
            dev["name"],
            template_ids[dev["template"]],
            dev["ip"],
            poll_interval_seconds=dev.get("poll_interval_seconds"),
        )
        device_ids.append(did)
        if dev["template"] in CLIENT_TEMPLATE_NAMES:
            client_device_ids.append(did)
        else:
            pa_device_ids.append(did)
        if i % 100 == 0 or i == total_devs:
            print(f"  Devices: {i}/{total_devs}")
    print(f"  PA devices: {len(pa_device_ids)}, client devices: {len(client_device_ids)}")
    driver_count = len(
        {network_driver_id, endpoint_driver_id, l1_driver_id, l2_driver_id, cisco_6509_driver_id}
    )
    template_count = len(set(template_ids.values())) + len(
        {l1_template_id, l2_template_id, cisco_6509_template_id, port_template_id}
    )

    # L1 Switch Devices
    times.lap("L1 Switch Devices")
    print("\n--- L1 Switch Devices ---")
    edge_switch_ids: list[str] = []
    for i in range(1, NUM_EDGE_SWITCHES + 1):
        name = f"L1-Edge-{i:02d}"
        ip = f"172.16.0.{i}"
        did = get_or_create_device(client, name, l1_template_id, ip)
        edge_switch_ids.append(did)
    print(f"  Created {len(edge_switch_ids)} edge switches")

    hub_switch_ids: list[str] = []
    for i in range(1, NUM_HUB_SWITCHES + 1):
        name = f"L1-Hub-{i:02d}"
        ip = f"172.16.1.{i}"
        did = get_or_create_device(
            client, name, l1_template_id, ip, poll_interval_seconds=POLL_INTERVAL_SECONDS
        )
        hub_switch_ids.append(did)
    print(f"  Created {len(hub_switch_ids)} hub switches")

    all_l1_ids = edge_switch_ids + hub_switch_ids

    # L2 Switch Devices
    times.lap("L2 Switch Devices")
    print("\n--- L2 Switch Devices ---")
    l2_switch_ids: list[str] = []
    for i in range(1, NUM_L2_SWITCHES + 1):
        name = f"L2-Edge-{i:02d}"
        ip = f"172.16.2.{i}"
        did = get_or_create_device(client, name, l2_template_id, ip)
        l2_switch_ids.append(did)
    print(f"  Created {len(l2_switch_ids)} L2 edge switches")

    l2_hub_switch_ids: list[str] = []
    for i in range(1, NUM_L2_HUB_SWITCHES + 1):
        name = f"L2-Hub-{i:02d}"
        ip = f"172.16.3.{i}"
        did = get_or_create_device(
            client, name, l2_template_id, ip, poll_interval_seconds=POLL_INTERVAL_SECONDS
        )
        l2_hub_switch_ids.append(did)
    print(f"  Created {len(l2_hub_switch_ids)} L2 hub switches")

    all_l2_ids = l2_switch_ids + l2_hub_switch_ids

    # Isolated demo devices (zero cabling): known-unreachable endpoints for the
    # invalid-topology demos. They reuse an existing DUT template and are kept out
    # of every ports/cabling/group pass below, so they stay at zero connections.
    times.lap("Isolated Demo Devices")
    print("\n--- Isolated Demo Devices ---")
    isolated_device_ids: list[str] = []
    isolated_template_id = template_ids[DEVICE_TEMPLATES[0]["name"]]
    for i in range(1, NUM_ISOLATED_DEMO_DEVICES + 1):
        name = f"Isolated-Demo-{i:02d}"
        ip = f"{ISOLATED_DEMO_IP_BASE}{i}"
        did = get_or_create_device(client, name, isolated_template_id, ip)
        isolated_device_ids.append(did)
    print(f"  Created {len(isolated_device_ids)} isolated demo devices")

    # Ports. Each helper returns once every port it names exists on the device
    # (inventory.ensure_ports), creating only the missing ones.
    # DUT Ports (variable count per template type)
    times.lap("DUT Ports")
    print("\n--- DUT Ports ---")
    dut_ports = 0
    for i, (did, dev) in enumerate(zip(device_ids, DEVICES), 1):
        port_count = TEMPLATE_PORT_COUNTS.get(dev["template"], DEFAULT_PORT_COUNT)
        create_ports(client, did, port_template_id, count=port_count, prefix="eth")
        dut_ports += port_count
        if i % 100 == 0 or i == len(device_ids):
            print(f"  Ports: {i}/{len(device_ids)} devices processed")

    # L1 Switch Ports (256 backplane ports per switch)
    times.lap("L1 Switch Ports")
    print("\n--- L1 Switch Ports ---")
    for i, sw_id in enumerate(all_l1_ids, 1):
        create_l1_switch_ports(client, sw_id, port_template_id)
        if i % 10 == 0 or i == len(all_l1_ids):
            print(f"  L1 switch ports: {i}/{len(all_l1_ids)} switches processed")
    l1_ports = len(all_l1_ids) * L1_PORTS_TOTAL

    # L2 Switch Ports (48 ports per switch: edges + hubs)
    times.lap("L2 Switch Ports")
    print("\n--- L2 Switch Ports ---")
    for i, sw_id in enumerate(all_l2_ids, 1):
        create_ports(client, sw_id, port_template_id, count=L2_PORTS_TOTAL, prefix="eth")
        print(f"  L2 switch ports: {i}/{len(all_l2_ids)} switches processed")
    l2_ports = len(all_l2_ids) * L2_PORTS_TOTAL

    # Cabling connections (L1). One listing of the stack's connections serves
    # both fabrics: each sends only its planned rows the listing lacks and their
    # devices confirm absent, those cabling's device-group boundary allows and
    # whose ports carry no connection outside the plan (seedtools/cabling.py).
    times.lap("L1 Cabling Connections")
    print("\n--- L1 Cabling Connections ---")
    l1_rows = l1_connection_rows(pa_device_ids, client_device_ids, edge_switch_ids, hub_switch_ids)
    l2_rows = l2_connection_rows(pa_device_ids, client_device_ids, l2_switch_ids, l2_hub_switch_ids)
    stack_cabling = StackCabling(client, l1_rows + l2_rows)
    l1 = send_missing(client, "L1 connections", l1_rows, stack_cabling)
    print(f"  L1 connections created: {l1.created}")

    # Cabling connections (L2)
    times.lap("L2 Cabling Connections")
    print("\n--- L2 Cabling Connections ---")
    l2 = send_missing(client, "L2 connections", l2_rows, stack_cabling)
    print(f"  L2 connections created: {l2.created}")
    stack_cabling.warn_of_copies()
    num_connections = l1.confirmed + l2.confirmed
    connections_not_sent: dict[str, int] = {}
    for fabric in (l1, l2):
        for reason, count in fabric.not_sent.items():
            connections_not_sent[reason] = connections_not_sent.get(reason, 0) + count

    # Lab topologies (demo/testing): requires the cabling fabric to exist
    times.lap("Lab Topologies")
    print("\n--- Lab Topologies ---")
    num_valid_topos, num_invalid_topos = seed_topologies(
        client,
        edge_switch_ids,
        hub_switch_ids,
        l2_switch_ids,
        l2_hub_switch_ids,
        isolated_device_ids,
    )

    # Device groups
    times.lap("Device Groups")
    print("\n--- Device Groups ---")
    dg_names = ["Lab Alpha", "Lab Bravo", "Lab Charlie"]
    dg_descriptions = [
        "Lab Alpha equipment",
        "Lab Bravo equipment",
        "Lab Charlie equipment",
    ]
    dg_ids = []
    for name, desc in zip(dg_names, dg_descriptions):
        dg_ids.append(get_or_create_device_group(client, name, desc))

    # Split PA devices evenly across 3 device groups
    pa_splits: list[list[str]] = [[], [], []]
    for idx, did in enumerate(pa_device_ids):
        pa_splits[idx % 3].append(did)

    # Split client devices evenly across 3 device groups
    client_splits: list[list[str]] = [[], [], []]
    for idx, did in enumerate(client_device_ids):
        client_splits[idx % 3].append(did)

    # Split L1 edge switches across labs (9 per lab)
    edge_splits: list[list[str]] = [
        edge_switch_ids[0:L1_SWITCHES_PER_LAB],
        edge_switch_ids[L1_SWITCHES_PER_LAB : L1_SWITCHES_PER_LAB * 2],
        edge_switch_ids[L1_SWITCHES_PER_LAB * 2 : L1_SWITCHES_PER_LAB * 3],
    ]

    # Split L2 edge switches across labs (10 per lab)
    l2_splits: list[list[str]] = [
        l2_switch_ids[0:L2_SWITCHES_PER_LAB],
        l2_switch_ids[L2_SWITCHES_PER_LAB : L2_SWITCHES_PER_LAB * 2],
        l2_switch_ids[L2_SWITCHES_PER_LAB * 2 : L2_SWITCHES_PER_LAB * 3],
    ]

    for i, (dg_id, name) in enumerate(zip(dg_ids, dg_names)):
        combined = (
            pa_splits[i]
            + client_splits[i]
            + edge_splits[i]
            + hub_switch_ids
            + l2_splits[i]
            + l2_hub_switch_ids
        )
        pa_n = len(pa_splits[i])
        cl_n = len(client_splits[i])
        l1_n = len(edge_splits[i]) + len(hub_switch_ids)
        l2_n = len(l2_splits[i]) + len(l2_hub_switch_ids)
        print(
            f"  {name}: {pa_n} PA + {cl_n} client + {l1_n} L1 + {l2_n} L2 switches "
            f"= {len(combined)} devices"
        )
        bulk_add_devices_to_group(client, dg_id, combined)

    # User groups
    times.lap("User Groups")
    print("\n--- User Groups ---")
    lab_admins_id = get_or_create_group(client, "Lab Admins", "Lab administration team")
    lab_managers_id = get_or_create_group(client, "Lab Managers", "Lab management team")
    sclab_id = get_or_create_group(client, "Lab Alpha Tier 1", "Lab Alpha tier 1 access")
    plano_id = get_or_create_group(client, "Lab Bravo Tier 1", "Lab Bravo tier 1 access")
    almere_id = get_or_create_group(client, "Lab Charlie Tier 1", "Lab Charlie tier 1 access")
    tier1_groups = [sclab_id, plano_id, almere_id]

    # Every phase from here on reads the seed users: wait for the pool. The lap
    # is the time the inventory phases above did not cover.
    times.lap("Waiting for users")
    user_counts = users_job.result()
    confirmed_users = user_counts[CREATED] + user_counts[EXISTED]

    # Add members. Every seed account must be listed (the pool confirmed each
    # one, 201 or 409), and every membership exists after its add (201, or 409
    # for one that did); a missing account fails the phase rather than being
    # skipped.
    times.lap("Group Members")
    print("\n--- Group Members ---")
    user_map = get_all_user_ids(client)

    def member_id(username: str) -> str:
        uid = user_map.get(username)
        if uid is None:
            raise SeedRequestError(
                "GET",
                httpx.URL(f"{BASE}/auth/users").path,
                200,
                f"no account named {username!r} is listed",
            )
        return uid

    def add_members(group_id: str, usernames: list[str]) -> int:
        """Make each user a member; returns how many were added now."""
        return sum(add_group_member(client, group_id, member_id(u)) for u in usernames)

    # Admins 1-40 in Lab Admins, admins 41-50 in Lab Managers; 1000 users split
    # evenly across 3 tier 1 groups (334, 333, 333)
    memberships = [
        ("Lab Admins", lab_admins_id, [f"admin{i}" for i in range(1, NUM_LAB_ADMINS + 1)]),
        (
            "Lab Managers",
            lab_managers_id,
            [f"admin{i}" for i in range(NUM_LAB_ADMINS + 1, NUM_ADMINS + 1)],
        ),
    ]
    tier1_names = ["Lab Alpha Tier 1", "Lab Bravo Tier 1", "Lab Charlie Tier 1"]
    for idx, (name, group_id) in enumerate(zip(tier1_names, tier1_groups)):
        members = [f"user{i}" for i in range(1, NUM_USERS + 1) if (i - 1) % 3 == idx]
        memberships.append((name, group_id, members))
    num_memberships = 0
    for name, group_id, members in memberships:
        added = add_members(group_id, members)
        num_memberships += len(members)
        print(f"  {name}: {len(members)} members, {added} added now")

    # Remove all assigned users from "Not Grouped" (idempotent for re-runs)
    times.lap("Remove from Not Grouped")
    print("\n--- Remove from Not Grouped ---")
    not_grouped_id = get_or_create_group(
        client,
        "Not Grouped",
        "Default group for unassigned users",
    )
    all_assigned_uids = [
        uid
        for uname, uid in user_map.items()
        if uname.startswith("admin") or uname.startswith("user")
    ]
    print(f"  Removing {len(all_assigned_uids)} users from Not Grouped")
    bulk_remove_from_group(client, not_grouped_id, all_assigned_uids)

    # Remove all assigned devices from "No Pool" (idempotent for re-runs)
    times.lap("Remove from No Pool")
    print("\n--- Remove from No Pool ---")
    no_pool_id = get_or_create_device_group(
        client,
        "No Pool",
        "Default group for unassigned devices",
    )
    all_device_ids = device_ids + all_l1_ids + l2_switch_ids
    print(f"  Removing {len(all_device_ids)} devices from No Pool")
    bulk_remove_devices_from_group(client, no_pool_id, all_device_ids)

    # Device group permissions: match user groups to device groups by keyword
    # Admins (Lab Admins, Lab Managers) get no device group permissions (admin role sees all)
    # Tier 1 user groups map to their matching device group
    times.lap("Device Group Permissions")
    print("\n--- Device Group Permissions ---")
    keyword_map = {
        "Alpha": sclab_id,
        "Bravo": plano_id,
        "Charlie": almere_id,
    }
    num_permissions = 0
    for i, (dg_id, dg_name) in enumerate(zip(dg_ids, dg_names)):
        matched_user_group_ids = []
        for keyword, ug_id in keyword_map.items():
            if keyword.lower() in dg_name.lower():
                matched_user_group_ids.append(ug_id)
        if matched_user_group_ids:
            print(f"  {dg_name}: assigning {len(matched_user_group_ids)} user group(s)")
            bulk_add_permissions_to_device_group(client, dg_id, matched_user_group_ids)
            num_permissions += len(matched_user_group_ids)
        else:
            print(f"  {dg_name}: no matching user groups")

    # Dedicated ACL test users + Santa Clara device group (scoped-visibility demo)
    times.lap("ACL Test Fixtures")
    seed_acl_test_fixtures(client)

    # FRR live-config demo (opt-in): real netmiko driver + the two slice1 lab routers.
    # Off by default so the standard seed population is unchanged; set SEED_FRR=1 to add it.
    if seed_frr:
        times.lap("FRR live-config demo")
        seed_frr_demo(client)

    # NOS test lab (opt-in): real srl_l2 + frr_l3 drivers plus the two
    # infra/nos-test lab nodes. Off by default so the standard seed population
    # is unchanged; set SEED_NOS=1 to add it (docs/NOS_LAB.md).
    if seed_nos:
        times.lap("NOS test lab")
        seed_nos_lab(client)
    times.finish()

    # Every count below is one the phases above confirmed: each returned only
    # once its rows were created or found (a failure raises before this line).
    # The connections are the planned ones that exist; a planned connection the
    # seed did not send is counted on the line after, with why.
    print(
        f"\nDone. {confirmed_users} users, {driver_count} drivers, "
        f"{template_count} templates, "
        f"{len(set(device_ids))} DUT devices + {len(set(all_l1_ids))} L1 + "
        f"{len(set(all_l2_ids))} L2 switches "
        f"+ {len(set(isolated_device_ids))} isolated demo devices, "
        f"{dut_ports} DUT ports + {l1_ports} L1 ports + {l2_ports} L2 ports, "
        f"{num_connections} connections, "
        f"{len(set(dg_ids))} device groups, "
        f"{len({lab_admins_id, lab_managers_id, *tier1_groups})} user groups "
        f"with {num_memberships} memberships, {num_permissions} device group permissions, "
        f"{num_valid_topos} valid + {num_invalid_topos} invalid topologies."
    )
    if connections_not_sent:
        reasons = "; ".join(
            f"{count} because {reason}" for reason, count in connections_not_sent.items()
        )
        print(
            f"Not created: {sum(connections_not_sent.values())} planned connection(s): {reasons}."
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m seedtools",
        description=(
            "Seed a running HERD stack. Every subcommand is re-runnable and skips "
            "resources that already exist."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "full",
        help=(
            "the standard demo population; SEED_FRR=1 and SEED_NOS=1 layer the "
            "FRR demo and the NOS lab on top"
        ),
    )
    subparsers.add_parser(
        "acl",
        help="only the Santa Clara ACL fixtures (scoped user, unscoped admin, one group)",
    )
    frr = subparsers.add_parser(
        "frr",
        help="only the FRR live-config demo (the real netmiko driver plus the two slice1 routers)",
    )
    frr.add_argument(
        "--full",
        action="store_true",
        help="run the whole population with the FRR demo layered on",
    )
    nos = subparsers.add_parser(
        "nos",
        help="only the NOS test lab (the real srl_l2 and frr_l3 drivers and the two lab nodes)",
    )
    nos.add_argument(
        "--full",
        action="store_true",
        help="run the whole population with the NOS lab layered on",
    )
    manual = subparsers.add_parser(
        "manual",
        help="the user manual's sample data on a seeded stack (make seed-manual)",
    )
    manual.add_argument(
        "--only",
        action="append",
        choices=[piece.name for piece in STORY],
        metavar="PIECE",
        help=f"run only this piece (one of: {', '.join(p.name for p in STORY)}); repeatable",
    )
    return parser


# The phase a failure outside run_full is reported in (run_full names its own).
SUBCOMMAND_PHASES = {
    "full": "full",
    "acl": "ACL Test Fixtures",
    "frr": "FRR live-config demo",
    "nos": "NOS test lab",
    "manual": "Manual sample data",
}


def main(argv: list[str] | None = None) -> int:
    """Run one subcommand; 0 when it finished, 1 when a request failed it.

    A SeedRequestError ends the run with one line on stderr (`failure_line`): the
    phase (the subcommand's own name outside `full`), how much was left undone,
    the method, the route, and the status. A ManualSeedRefused (the `manual`
    subcommand's plain refusals, seedtools/manual.py) ends it with
    `seed-manual refused: <sentence>` on stderr. Any other exception propagates.
    """
    # One line at a time even into a pipe (make, CI), so every line of the log
    # carries the time it was printed at (issue #1307).
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    args = build_parser().parse_args(argv)
    try:
        _dispatch(args)
    except ManualSeedRefused as exc:
        sys.stdout.flush()
        print(f"seed-manual refused: {exc}", file=sys.stderr)
        return 1
    except SeedRequestError as exc:
        if exc.phase is None:
            login = exc.route.endswith("/auth/login")
            exc.phase = "Login" if login else SUBCOMMAND_PHASES[args.command]
        sys.stdout.flush()
        print(failure_line(exc), file=sys.stderr)
        return 1
    return 0


def _dispatch(args: argparse.Namespace) -> None:
    command = args.command
    layered = getattr(args, "full", False)

    # SEED_FRR / SEED_NOS keep their names and their meaning on `full`; the frr
    # and nos subcommands force their own demo on regardless.
    env_frr = os.environ.get("SEED_FRR") == "1"
    env_nos = os.environ.get("SEED_NOS") == "1"

    if command == "full":
        extras = [
            label
            for label, on in (("FRR live-config demo", env_frr), ("NOS test lab", env_nos))
            if on
        ]
        suffix = f" plus the {' and the '.join(extras)}" if extras else ""
        print(
            f"Seeding {BASE} (users, devices, switches, cabling, groups, isolated demo "
            f"devices, demo topologies){suffix} as {EMAIL}"
        )
        run_full(connect(), seed_frr=env_frr, seed_nos=env_nos)
        return

    if command == "acl":
        print(f"Seeding {BASE} with the Santa Clara ACL fixtures as {EMAIL}")
        seed_acl_test_fixtures(connect())
        return

    if command == "frr":
        if layered:
            print(
                f"Seeding {BASE} with the full demo population plus the FRR "
                f"live-config demo as {EMAIL}"
            )
            run_full(connect(), seed_frr=True, seed_nos=env_nos)
        else:
            print(f"Seeding {BASE} with the FRR live-config demo as {EMAIL}")
            seed_frr_demo(connect())
        return

    if command == "nos":
        if layered:
            print(f"Seeding {BASE} with the full demo population plus the NOS test lab as {EMAIL}")
            run_full(connect(), seed_frr=env_frr, seed_nos=True)
        else:
            print(f"Seeding {BASE} with the NOS test lab as {EMAIL}")
            seed_nos_lab(connect())
        return

    if command == "manual":
        print(f"Adding the manual's sample data to {BASE} as {EMAIL}")
        lines = run_story(Story(connect(), connect_account), only=args.only)
        print(f"\nDone. {len(lines)} piece(s) of the manual's sample data:")
        for line in lines:
            print(f"  {line}")
        return

    raise AssertionError(f"unhandled subcommand {command!r}")  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
