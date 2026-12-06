"""User registration: the bulk seed population and single ACL-fixture users."""

import threading

import httpx

from .catalog import SEED_USERS
from .client import BASE, fetch_all_items
from .groups import get_user_id
from .pool import USER_POOL_SIZE, SeedRequestError, run_bounded, send_with_retry

CREATED = "created"
EXISTED = "existed"


def _register(client: httpx.Client, spec: dict) -> tuple[str, str | None]:
    """Register one seed user: (CREATED, id) or (EXISTED, None).

    A 201 is a new account and a 409 one that already exists (by email or
    username, auth answers the same 409 for both). Any other status, after a 429
    or 503 was waited out, raises SeedRequestError. A new admin gets its role
    right away; the role write must answer 200.
    """
    resp = send_with_retry(
        client,
        "POST",
        f"{BASE}/auth/register",
        accept=frozenset({201, 409}),
        json={"email": spec["email"], "username": spec["username"], "password": spec["password"]},
    )
    if resp.status_code == 409:
        return EXISTED, None
    uid = resp.json()["id"]
    if spec["role"] == "admin":
        send_with_retry(
            client,
            "PUT",
            f"{BASE}/auth/users/{uid}/role",
            accept=frozenset({200}),
            json={"role": "admin"},
        )
    return CREATED, uid


def _role_waves(users: list[dict]) -> list[list[dict]]:
    """`users` cut into runs of one role, in list order.

    The pool runs one wave after another, so every account of an earlier wave is
    older than every account of a later one: auth lists users oldest first, and
    the 50 admins stay ahead of the 1000 users there as they did when the seed
    was serial. Inside a wave the creation order may differ from the list order
    by up to the pool's width.
    """
    waves: list[list[dict]] = []
    for spec in users:
        if waves and waves[-1][0]["role"] == spec["role"]:
            waves[-1].append(spec)
        else:
            waves.append([spec])
    return waves


def _restore_admin_roles(client: httpx.Client, admins_existing: list[dict]) -> int:
    """Give the admin role to every seed admin that exists without it.

    A run interrupted between an admin's registration and its role write leaves
    that account a plain user, and the next run's 409 would leave it so. One
    listing of every account finds them; returns how many roles were written.
    """
    if not admins_existing:
        return 0
    wanted = {spec["username"] for spec in admins_existing}
    fixed = 0
    for account in fetch_all_items(client, f"{BASE}/auth/users"):
        if account["username"] in wanted and account.get("role") not in ("admin", "superadmin"):
            send_with_retry(
                client,
                "PUT",
                f"{BASE}/auth/users/{account['id']}/role",
                accept=frozenset({200}),
                json={"role": "admin"},
            )
            fixed += 1
    return fixed


def create_users(
    client: httpx.Client,
    users: list[dict] | None = None,
    *,
    workers: int | None = None,
    stop: threading.Event | None = None,
) -> dict[str, int]:
    """Register every seed user on a bounded pool; returns the counts.

    `workers` defaults to USER_POOL_SIZE (seedtools/pool.py); one worker is the
    serial path.

    Raises SeedRequestError on the first answer that is neither a new account nor
    an existing one (the pool stops and waits for the requests in flight first).
    """
    users = SEED_USERS if users is None else users
    workers = USER_POOL_SIZE if workers is None else workers
    total = len(users)
    counts = {CREATED: 0, EXISTED: 0}
    lock = threading.Lock()
    admins_existing: list[dict] = []

    def work(spec: dict) -> None:
        outcome, _uid = _register(client, spec)
        with lock:
            counts[outcome] += 1
            if outcome == EXISTED and spec["role"] == "admin":
                admins_existing.append(spec)
            done = counts[CREATED] + counts[EXISTED]
            if done % 100 == 0 or done == total:
                print(
                    f"  Users: {done}/{total} (created={counts[CREATED]}, "
                    f"existed={counts[EXISTED]})"
                )

    for wave in _role_waves(users):
        run_bounded(wave, work, workers=workers, stop=stop)
    restored = _restore_admin_roles(client, admins_existing)
    if restored:
        print(f"  Restored the admin role on {restored} existing seed admin(s)")
    return {**counts, "roles_restored": restored}


def register_acl_user(client: httpx.Client, spec: dict) -> str | None:
    """Idempotently register one user; set admin role if requested. Returns user id."""
    resp = client.post(
        f"{BASE}/auth/register",
        json={
            "email": spec["email"],
            "username": spec["username"],
            "password": spec["password"],
        },
    )
    if resp.status_code == 201:
        uid = resp.json()["id"]
        print(f"  Created user: {spec['username']} ({uid})")
    elif resp.status_code == 409:
        uid = get_user_id(client, spec["username"])
        print(f"  Exists user: {spec['username']} ({uid})")
    else:
        print(f"  Failed to register {spec['username']}: {resp.status_code} {resp.text}")
        return None
    if spec["role"] == "admin" and uid:
        client.put(f"{BASE}/auth/users/{uid}/role", json={"role": "admin"})
    return uid


__all__ = ["SeedRequestError", "create_users", "register_acl_user"]
