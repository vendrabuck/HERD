"""User groups, device groups, membership, and device-group permissions.

Every write here must answer what its route answers on success (201 for a
create or a member add, 200 for a bulk add or remove), or 409 where that means
"already exists" (a group create, a member add); anything else raises
SeedRequestError naming the route and the status (issue #1753). The phase is
complete when every intended pair exists: a member add answered 409 is a member
already, and the bulk device and permission adds skip the pairs that exist, so a
rerun adds only what a stopped run left out.
"""

import httpx

from .client import BASE, fetch_all_items
from .pool import expect, not_listed

# Ids per bulk membership request: the bulk routes' cap (500).
MEMBERSHIP_BATCH = 500


def get_or_create_group(client: httpx.Client, name: str, description: str) -> str:
    resp = client.post(
        f"{BASE}/auth/groups",
        json={"name": name, "description": description},
    )
    if expect(resp, {201, 409}).status_code == 201:
        gid = resp.json()["id"]
        print(f"  Created group: {name} ({gid})")
        return gid

    # Already exists (409); look it up
    listing = expect(client.get(f"{BASE}/auth/groups", params={"limit": 500}), {200})
    for g in listing.json()["items"]:
        if g["name"] == name:
            print(f"  Exists group: {name} ({g['id']})")
            return g["id"]
    raise not_listed(resp, f"group {name!r}")


def get_user_id(client: httpx.Client, username: str) -> str | None:
    all_users = fetch_all_items(client, f"{BASE}/auth/users")
    for u in all_users:
        if u["username"] == username:
            return u["id"]
    return None


def get_all_user_ids(client: httpx.Client) -> dict[str, str]:
    """Fetch all users once and return username to id mapping."""
    all_users = fetch_all_items(client, f"{BASE}/auth/users")
    return {u["username"]: u["id"] for u in all_users}


def add_group_member(client: httpx.Client, group_id: str, user_id: str) -> bool:
    """Make the user a member of the group; True when it was added now, False when
    it was a member already (409)."""
    resp = client.post(
        f"{BASE}/auth/groups/{group_id}/members",
        json={"user_id": user_id},
    )
    return expect(resp, {201, 409}).status_code == 201


def get_or_create_device_group(client: httpx.Client, name: str, description: str) -> str:
    resp = client.post(
        f"{BASE}/inventory/device-groups",
        json={"name": name, "description": description},
    )
    if expect(resp, {201, 409}).status_code == 201:
        gid = resp.json()["id"]
        print(f"  Created device group: {name} ({gid})")
        return gid

    # Already exists (409); look it up
    listing = client.get(f"{BASE}/inventory/device-groups", params={"limit": 500})
    for g in expect(listing, {200}).json()["items"]:
        if g["name"] == name:
            print(f"  Exists device group: {name} ({g['id']})")
            return g["id"]
    raise not_listed(resp, f"device group {name!r}")


def bulk_remove_from_group(
    client: httpx.Client, group_id: str, user_ids: list[str], batch_size: int | None = None
) -> None:
    """Remove users from a user group in batches of MEMBERSHIP_BATCH."""
    batch_size = batch_size or MEMBERSHIP_BATCH
    total = len(user_ids)
    for start in range(0, total, batch_size):
        batch = user_ids[start : start + batch_size]
        resp = client.post(
            f"{BASE}/auth/groups/{group_id}/members/bulk-remove",
            json={"user_ids": batch},
        )
        done = min(start + batch_size, total)
        data = expect(resp, {200}).json()
        removed = data["removed"]
        not_found = data["not_found"]
        print(f"    Batch {done}/{total}: removed={removed}, not_found={not_found}")


def bulk_remove_devices_from_group(
    client: httpx.Client, group_id: str, device_ids: list[str], batch_size: int | None = None
) -> None:
    """Remove devices from a device group in batches of MEMBERSHIP_BATCH."""
    batch_size = batch_size or MEMBERSHIP_BATCH
    total = len(device_ids)
    for start in range(0, total, batch_size):
        batch = device_ids[start : start + batch_size]
        resp = client.post(
            f"{BASE}/inventory/device-groups/{group_id}/devices/bulk-remove",
            json={"device_ids": batch},
        )
        done = min(start + batch_size, total)
        data = expect(resp, {200}).json()
        removed = data["removed"]
        not_found = data["not_found"]
        print(f"    Batch {done}/{total}: removed={removed}, not_found={not_found}")


def bulk_add_devices_to_group(
    client: httpx.Client, group_id: str, device_ids: list[str], batch_size: int | None = None
) -> None:
    """Add devices to a device group in batches of MEMBERSHIP_BATCH."""
    batch_size = batch_size or MEMBERSHIP_BATCH
    total = len(device_ids)
    for start in range(0, total, batch_size):
        batch = device_ids[start : start + batch_size]
        resp = client.post(
            f"{BASE}/inventory/device-groups/{group_id}/devices/bulk",
            json={"device_ids": batch},
        )
        done = min(start + batch_size, total)
        data = expect(resp, {200}).json()
        print(f"    Batch {done}/{total}: added={data['added']}, skipped={data['skipped']}")


def bulk_add_permissions_to_device_group(
    client: httpx.Client,
    device_group_id: str,
    user_group_ids: list[str],
) -> None:
    """Add user group permissions to a device group."""
    resp = client.post(
        f"{BASE}/inventory/device-groups/{device_group_id}/permissions/bulk",
        json={"user_group_ids": user_group_ids},
    )
    data = expect(resp, {200}).json()
    print(f"    Permissions: added={data['added']}, skipped={data['skipped']}")
