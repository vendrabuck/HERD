"""User registration: the bulk seed population and single ACL-fixture users."""

import threading

import httpx

from .catalog import SEED_USERS
from .client import BASE, LISTING_MAX_PAGES, listing_unended
from .groups import get_user_id
from .pool import (
    USER_POOL_SIZE,
    SeedRequestError,
    expect,
    not_listed,
    run_bounded,
    send_with_retry,
)

CREATED = "created"
EXISTED = "existed"


def _register(
    client: httpx.Client, spec: dict, stop: threading.Event | None = None
) -> tuple[str, str | None]:
    """Register one seed user: (CREATED, id) or (EXISTED, None).

    A 201 is a new account and a 409 one that already exists (by email or
    username, auth answers the same 409 for both). Any other status, after a 429
    or 503 was waited out, raises SeedRequestError. A new admin gets its role
    right away; the role write must answer 200. `stop` ends a wait for a retry
    (send_with_retry).
    """
    resp = send_with_retry(
        client,
        "POST",
        f"{BASE}/auth/register",
        accept=frozenset({201, 409}),
        json={"email": spec["email"], "username": spec["username"], "password": spec["password"]},
        stop=stop,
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
            stop=stop,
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


# Accounts per page of the listing _restore_admin_roles reads.
ACCOUNTS_PAGE = 500


def _all_accounts(client: httpx.Client, stop: threading.Event | None = None) -> list[dict]:
    """Every account auth lists, page by page.

    A page answered with anything but 200 (after a 429 or 503 was waited out)
    raises SeedRequestError naming the route and the status, as `fetch_all_items`
    does without the wait: a partial list would leave an admin it missed without
    its role, and the run would not say so.

    The walk ends on a page shorter than ACCOUNTS_PAGE or once the next `skip`
    reaches `total`, and asks for at most LISTING_MAX_PAGES pages (issue #1991): a
    listing not ended by then raises SeedRequestError (`listing_unended`).
    """
    accounts: list[dict] = []
    skip = 0
    for _page in range(LISTING_MAX_PAGES):
        resp = send_with_retry(
            client,
            "GET",
            f"{BASE}/auth/users?skip={skip}&limit={ACCOUNTS_PAGE}",
            accept=frozenset({200}),
            stop=stop,
        )
        data = resp.json()
        accounts.extend(data["items"])
        skip += ACCOUNTS_PAGE
        if len(data["items"]) < ACCOUNTS_PAGE or skip >= data["total"]:
            return accounts
    raise listing_unended("GET", f"{BASE}/auth/users")


def _restore_admin_roles(
    client: httpx.Client, admins_existing: list[dict], stop: threading.Event | None = None
) -> int:
    """Give the admin role to every seed admin that exists without it.

    A run interrupted between an admin's registration and its role write leaves
    that account a plain user, and the next run's 409 would leave it so. One
    listing of every account finds them (a failed page fails the seed, see
    `_all_accounts`); returns how many roles were written.
    """
    if not admins_existing:
        return 0
    wanted = {spec["username"] for spec in admins_existing}
    fixed = 0
    for account in _all_accounts(client, stop):
        if account["username"] in wanted and account.get("role") not in ("admin", "superadmin"):
            send_with_retry(
                client,
                "PUT",
                f"{BASE}/auth/users/{account['id']}/role",
                accept=frozenset({200}),
                json={"role": "admin"},
                stop=stop,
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
    an existing one (the pool stops and waits for the requests in flight first),
    and when the listing that restores the seed admins' roles fails. `stop` stops
    the pool and ends a request's wait for a retry, raising PoolStopped.
    """
    users = SEED_USERS if users is None else users
    workers = USER_POOL_SIZE if workers is None else workers
    total = len(users)
    counts = {CREATED: 0, EXISTED: 0}
    lock = threading.Lock()
    admins_existing: list[dict] = []

    def work(spec: dict) -> None:
        outcome, _uid = _register(client, spec, stop)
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
    restored = _restore_admin_roles(client, admins_existing, stop)
    if restored:
        print(f"  Restored the admin role on {restored} existing seed admin(s)")
    return {**counts, "roles_restored": restored}


def register_acl_user(client: httpx.Client, spec: dict) -> str:
    """Idempotently register one user, give it the admin role if `spec` asks; its id.

    A 201 is a new account and a 409 one that exists, looked up by username. Any
    other answer to the registration, a 409 whose account the listing does not
    hold, and any answer but 200 to the role write raise SeedRequestError (issue
    #1753), so a run cannot leave the account absent or the admin a plain user
    and still finish. The role is written on every run, so a rerun also restores
    it.
    """
    resp = client.post(
        f"{BASE}/auth/register",
        json={
            "email": spec["email"],
            "username": spec["username"],
            "password": spec["password"],
        },
    )
    if expect(resp, {201, 409}).status_code == 201:
        uid = resp.json()["id"]
        print(f"  Created user: {spec['username']} ({uid})")
    else:
        uid = get_user_id(client, spec["username"])
        if uid is None:
            raise not_listed(resp, f"account named {spec['username']!r}")
        print(f"  Exists user: {spec['username']} ({uid})")
    if spec["role"] == "admin":
        expect(client.put(f"{BASE}/auth/users/{uid}/role", json={"role": "admin"}), {200})
    return uid


__all__ = ["SeedRequestError", "create_users", "register_acl_user"]
