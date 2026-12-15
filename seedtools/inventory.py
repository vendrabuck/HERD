"""Inventory writes: templates, devices, ports, and the DUT-template picker."""

import httpx

from .catalog import L1_PORTS_PER_SLOT, L1_SLOTS
from .client import BASE, fetch_all_items
from .pool import expect, not_listed

# The bulk port route's cap on instances per request (BulkPortCreate).
PORTS_BULK_MAX = 200


def get_or_create_template(
    client: httpx.Client,
    name: str,
    template_type: str,
    description: str,
    sections: list,
    driver_id: str | None = None,
    exclusive: bool | None = None,
    vendor: str | None = None,
    model: str | None = None,
    part_number: str | None = None,
    poll_interval_seconds: int | None = None,
    icon: str | None = None,
) -> str:
    """The id of the `template_type` template named `name`, created when absent.

    A template of that name and type that exists already is the seed's own and is
    reused as it is, except that a null icon is given `icon` (`fill_template_icon`).
    """
    body: dict = {
        "name": name,
        "template_type": template_type,
        "description": description,
        "sections": sections,
    }
    if driver_id is not None:
        body["driver_id"] = driver_id
    if exclusive is not None:
        body["exclusive"] = exclusive
    if vendor is not None:
        body["vendor"] = vendor
    if model is not None:
        body["model"] = model
    if part_number is not None:
        body["part_number"] = part_number
    if poll_interval_seconds is not None:
        body["poll_interval_seconds"] = poll_interval_seconds
    if icon is not None:
        body["icon"] = icon
    resp = expect(client.post(f"{BASE}/inventory/templates", json=body), {201, 409})
    if resp.status_code == 201:
        tid = resp.json()["id"]
        print(f"  Created template: {name} ({tid})")
        return tid

    # Already exists (409); look it up
    listing = client.get(
        f"{BASE}/inventory/templates",
        params={"template_type": template_type, "limit": 500},
    )
    for t in expect(listing, {200}).json()["items"]:
        if t["name"] == name:
            print(f"  Exists template: {name} ({t['id']})")
            fill_template_icon(client, t, icon)
            return t["id"]
    raise not_listed(resp, f"{template_type} template named {name!r}")


def fill_template_icon(client: httpx.Client, template: dict, icon: str | None) -> bool:
    """Give the listed `template` the seed's `icon` when its icon is null; returns
    whether it wrote.

    The one template write a seed run makes on a template that exists. Only a null
    (or absent) icon is filled: an icon already set, by the seed or by anyone, an
    empty one included, is kept, and a template the seed gives no icon is left
    alone. The update names `icon` alone, and `PUT /inventory/templates/{id}`
    changes only the fields its body names (INV-TPL-15); it records the seed's
    account as `modified_by` and advances `updated_at` (INV-TPL-30). Any answer but
    200 raises SeedRequestError. On success `template` holds the icon, so a caller
    that keeps the listing sees it.
    """
    if icon is None or template.get("icon") is not None:
        return False
    expect(
        client.put(f"{BASE}/inventory/templates/{template['id']}", json={"icon": icon}),
        {200},
    )
    template["icon"] = icon
    print(f"  Set the icon of template: {template['name']}")
    return True


def get_or_create_device(
    client: httpx.Client,
    name: str,
    template_id: str,
    ip: str,
    poll_interval_seconds: int | None = None,
) -> str:
    field_data = {"ip": ip, "login": "admin", "password": "admin123"}
    assert set(field_data) == set(SEED_DEVICE_FIELD_KEYS), (
        f"field_data keys {sorted(field_data)} != SEED_DEVICE_FIELD_KEYS "
        f"{sorted(SEED_DEVICE_FIELD_KEYS)}; keep the two in step"
    )
    body: dict = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "field_data": field_data,
    }
    if poll_interval_seconds is not None:
        body["poll_interval_seconds"] = poll_interval_seconds
    resp = expect(client.post(f"{BASE}/inventory/devices", json=body), {201, 409})
    if resp.status_code == 201:
        return resp.json()["id"]
    return _listed_device_id(client, resp, name)


def _listed_device_id(client: httpx.Client, resp: httpx.Response, name: str) -> str:
    """The id of the device named `name`, after its create answered 409."""
    for d in fetch_all_items(client, f"{BASE}/inventory/devices"):
        if d["name"] == name:
            return d["id"]
    raise not_listed(resp, f"device named {name!r}")


def ensure_ports(
    client: httpx.Client,
    device_id: str,
    port_template_id: str,
    runs: list[tuple[str, int]],
) -> int:
    """Make every port `runs` names exist on the device; returns how many it created.

    A run `(prefix, count)` names the ports `<prefix>1` to `<prefix><count>`. The
    phase is complete when every one of those names exists on the device: one
    read of the device's ports finds the names already there, and only the
    missing ones are created, each unbroken stretch of missing indices through
    the bulk route, at most PORTS_BULK_MAX a request (issue #1753). So a device
    a stopped run left with some of its ports gets the rest on the next run, and
    a device with every port gets no write. A fresh device costs what it always
    did: one read, then one create per PORTS_BULK_MAX ports of each run. Any
    answer but 200 to the read or 201 to a create raises SeedRequestError.
    Ports the device has beyond the named ones are left alone.
    """
    route = f"{BASE}/inventory/devices/{device_id}/ports"
    present = {port["name"] for port in expect(client.get(route), {200}).json()}
    created = 0
    for prefix, count in runs:
        missing = [i for i in range(1, count + 1) if f"{prefix}{i}" not in present]
        for first, instances in _stretches(missing):
            expect(
                client.post(
                    f"{route}/bulk",
                    json={
                        "name_prefix": prefix,
                        "starting_index": first,
                        "instances": instances,
                        "template_id": port_template_id,
                        "field_data": {},
                    },
                ),
                {201},
            )
            created += instances
    return created


def _stretches(indices: list[int]) -> list[tuple[int, int]]:
    """`(first, length)` for each unbroken stretch of ascending `indices`, each cut
    to at most PORTS_BULK_MAX long."""
    stretches: list[tuple[int, int]] = []
    for index in indices:
        if stretches:
            first, length = stretches[-1]
            if index == first + length and length < PORTS_BULK_MAX:
                stretches[-1] = (first, length + 1)
                continue
        stretches.append((index, 1))
    return stretches


def create_ports(
    client: httpx.Client,
    device_id: str,
    port_template_id: str,
    count: int = 32,
    prefix: str = "eth",
) -> int:
    """Make ports `<prefix>1` to `<prefix><count>` exist; see `ensure_ports`."""
    return ensure_ports(client, device_id, port_template_id, [(prefix, count)])


def get_or_create_management_device(
    client: httpx.Client,
    name: str,
    template_id: str,
    ip: str,
    login: str,
    password: str,
) -> str:
    """Create (or find) a Management device with explicit SSH credentials.

    Unlike get_or_create_device, which hardcodes generic admin creds for the bulk
    DUT population, this threads real per-device creds into field_data so the
    execution sandbox hands the driver working HERD_login / HERD_password.
    """
    field_data = {"ip": ip, "login": login, "password": password}
    body = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "field_data": field_data,
    }
    resp = expect(client.post(f"{BASE}/inventory/devices", json=body), {201, 409})
    if resp.status_code == 201:
        return resp.json()["id"]
    return _listed_device_id(client, resp, name)


def l1_switch_port_runs() -> list[tuple[str, int]]:
    """An L1 switch's ports by backplane name: `0/<slot>/1` to `0/<slot>/32` per slot."""
    return [(f"0/{slot}/", L1_PORTS_PER_SLOT) for slot in range(L1_SLOTS)]


def create_l1_switch_ports(
    client: httpx.Client,
    device_id: str,
    port_template_id: str,
) -> int:
    """Make an L1 switch's 256 backplane ports exist (0/slot/port); see `ensure_ports`."""
    return ensure_ports(client, device_id, port_template_id, l1_switch_port_runs())


# The field keys get_or_create_device always sends in field_data. A template that does
# not declare all of them rejects the create with "Unknown fields: ...", so any helper
# that CHOOSES a template for those devices has to filter on this set.
SEED_DEVICE_FIELD_KEYS = ("ip", "login", "password")


def template_field_keys(template: dict) -> set[str]:
    """The field keys a device template declares, flattened across its sections."""
    return {
        field["key"]
        for section in (template.get("sections") or [])
        for field in (section.get("fields") or [])
        if field.get("key") is not None
    }


def template_declares_seed_fields(template: dict) -> bool:
    """Whether `template` accepts every field key get_or_create_device sends."""
    return set(SEED_DEVICE_FIELD_KEYS).issubset(template_field_keys(template))


def pick_dut_template(client: httpx.Client) -> str | None:
    """Pick a device template backed by a Management-connection driver (a DUT).

    The non-admin device list is dut_only: it shows only devices whose driver
    connection_type is Management. A switch-backed template would be filtered out
    of a scoped user's view, so the Santa Clara demo devices must be DUTs.

    Only templates that declare every key in SEED_DEVICE_FIELD_KEYS are eligible,
    because get_or_create_device always sends those and inventory rejects a create
    carrying fields the template does not declare ("Unknown fields: ip, login,
    password"). Without that filter the pick is order-dependent and a
    Management-backed template that declares something else entirely (the
    integration suite seeds `int-seed-template-*` rows whose only field is `model`)
    can win and break seeding on any database those tests have touched. Falls back
    to the first usable template; returns None when no template is usable (issue
    #781, the worked example is #775), never a template guaranteed to fail
    validation. The caller, seed_acl_test_fixtures, handles None by skipping.
    Either listing answered with anything but 200 raises SeedRequestError (issue
    #1753): an empty list read from a failed answer would skip the fixtures.
    """
    drivers = client.get(f"{BASE}/inventory/drivers", params={"limit": 500})
    drivers = expect(drivers, {200}).json().get("items", [])
    mgmt_driver_ids = {d["id"] for d in drivers if d.get("connection_type") == "Management"}
    listing = client.get(
        f"{BASE}/inventory/templates",
        params={"template_type": "device", "limit": 500},
    )
    items = expect(listing, {200}).json().get("items", [])
    usable = [t for t in items if template_declares_seed_fields(t)]
    for t in usable:
        if t.get("driver_id") in mgmt_driver_ids:
            return t["id"]
    return usable[0]["id"] if usable else None
