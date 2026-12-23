"""HTTP client plumbing: base URL, credential resolution, login, paginated reads.

Credential resolution lives here and nowhere else. It absorbs what the two
retired shell wrappers (scripts/seed_frr_demo.sh, scripts/seed_nos_lab.sh) did
with grep, so every subcommand resolves the same way from the same code:

  1. SEED_EMAIL / SEED_PASSWORD in the environment (the Makefile exports these).
  2. SUPERADMIN_EMAIL / SUPERADMIN_PASSWORD in the environment (the stack's
     actual bootstrap credentials).
  3. SUPERADMIN_EMAIL / SUPERADMIN_PASSWORD read from a .env in the repo root.
     Parsed line by line rather than sourced, so an unquoted placeholder value
     elsewhere in .env cannot break the run; the first match wins and the value
     is taken verbatim after the first "=", so an embedded "=" survives.
  4. A generic, non-personal placeholder. Never hardcode a real address here.

Email and password resolve independently, the same way the shell wrappers and
the Makefile recipe resolved them with two separate greps.
"""

import os
from collections.abc import Callable

import httpx
import urllib3

from .pool import SeedRequestError, expect

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# The repo root is the package's parent directory: seedtools/ sits at the root
# next to drivers/, tests/ and .env, so everything the seed reads from disk
# (driver packages, .env) resolves from here.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# SEED_BASE_URL wins, then HERD_BASE_URL (which the shell wrappers offered),
# then the dev stack's default.
BASE = os.environ.get("SEED_BASE_URL") or os.environ.get("HERD_BASE_URL") or "https://localhost/api"

DEFAULT_EMAIL = "admin@example.com"
DEFAULT_PASSWORD = "admin123!"


def env_file_value(key: str, path: str | None = None) -> str | None:
    """Read `key` from the repo-root .env, or None if absent or unreadable.

    First match wins; the value is everything after the first "=", stripped of
    trailing whitespace only. Surrounding quotes are NOT stripped, matching the
    grep the Makefile and the retired wrappers used, so keep .env values
    unquoted.
    """
    path = path or os.path.join(REPO_ROOT, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                name, sep, value = line.partition("=")
                if sep and name.strip() == key:
                    return value.rstrip("\n").rstrip("\r") or None
    except OSError:
        return None
    return None


def resolve_credentials() -> tuple[str, str]:
    """Resolve (email, password) through the four-rung ladder above."""
    email = (
        os.environ.get("SEED_EMAIL")
        or os.environ.get("SUPERADMIN_EMAIL")
        or env_file_value("SUPERADMIN_EMAIL")
        or DEFAULT_EMAIL
    )
    password = (
        os.environ.get("SEED_PASSWORD")
        or os.environ.get("SUPERADMIN_PASSWORD")
        or env_file_value("SUPERADMIN_PASSWORD")
        or DEFAULT_PASSWORD
    )
    return email, password


EMAIL, PASSWORD = resolve_credentials()


# Items per page of a listing: the routes' cap on `limit`.
PAGE_SIZE = 500

# The most pages one listing walk asks for (issue #1991): the seed's one copy of the
# services' shared bound, `herd_common.upstream_body.LIST_WALK_MAX_PAGES` (200). The
# seed does not import herd_common, so the number is kept here, and
# tests/unit/test_seed_failures.py fails when the two differ. Every listing walk in
# seedtools is `walk_listing`, which loops over `range(LISTING_MAX_PAGES)`.
LISTING_MAX_PAGES = 200


def is_page_total(value: object) -> bool:
    """Whether `value` can be a listing page's `total`: a JSON integer at or above 0,
    not a boolean (Python counts `True` as 1). The seed's one copy of
    `herd_common.upstream_body.is_page_total`, kept here for the same reason as
    LISTING_MAX_PAGES; tests/unit/test_seed_failures.py fails when the two answer any
    value of its table differently."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def listing_unended(method: str, url: str) -> SeedRequestError:
    """The error for a listing still not ended after LISTING_MAX_PAGES pages: the seed
    stops (`python -m seedtools` exits 1 with its failure line) rather than build on a
    cut or repeated list."""
    return SeedRequestError(
        method,
        httpx.URL(url).path,
        200,
        f"the listing did not end within {LISTING_MAX_PAGES} pages",
    )


def _listing_unusable(url: str, detail: str) -> SeedRequestError:
    return SeedRequestError("GET", httpx.URL(url).path, 200, detail)


def _listing_page(url: str, response: httpx.Response) -> tuple[list[dict], int]:
    """The rows and the `total` of one listing page. A 200 that is not an object with an
    `items` list of objects, each with a string `id`, and a usable `total`
    (`is_page_total`) raises SeedRequestError naming the route (issue #2021), never a
    KeyError or a TypeError outside the seed's own failure line."""
    try:
        data = response.json()
    except (ValueError, RecursionError):
        data = None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and isinstance(item.get("id"), str) for item in items
    ):
        raise _listing_unusable(url, "the listing page could not be read")
    total = data.get("total")
    if not is_page_total(total):
        raise _listing_unusable(url, "the listing page has no usable total")
    return items, total


def walk_listing(
    url: str,
    page_size: int,
    fetch: Callable[[int], httpx.Response],
    *,
    refuse_repeats: bool = False,
) -> list[dict]:
    """Every row of a paginated listing, each once: the ONE paging loop of the seed.

    `fetch(offset)` sends the request for the page that starts at `offset` and returns
    its judged 200. The walk ends on a page shorter than `page_size`, or once the
    DISTINCT row ids read reach `total` (issue #2021), and asks for at most
    LISTING_MAX_PAGES pages (issue #1991): a listing not ended by then raises
    SeedRequestError (`listing_unended`), and so does a page `_listing_page` cannot use.

    A row already read is dropped and the walk goes on: most listings are newest first,
    so a row created during the walk makes an honest later page repeat one. A caller
    whose route lists oldest first, where a new row lands after the rows read, passes
    `refuse_repeats` and a repeat raises SeedRequestError.
    """
    rows: dict[str, dict] = {}
    offset = 0
    for _page in range(LISTING_MAX_PAGES):
        items, total = _listing_page(url, fetch(offset))
        for item in items:
            if item["id"] in rows and refuse_repeats:
                raise _listing_unusable(url, "the listing repeated a row")
            rows.setdefault(item["id"], item)
        if len(items) < page_size or len(rows) >= total:
            return list(rows.values())
        offset += page_size
    raise listing_unended("GET", url)


def fetch_all_items(
    client: httpx.Client,
    url: str,
    params: dict | None = None,
    page_size: int | None = None,
) -> list[dict]:
    """Every item of a paginated endpoint, page by page (PAGE_SIZE a page unless
    `page_size` says otherwise).

    A page answered with anything but 200 raises SeedRequestError naming the
    route and the status (issue #1753): a partial list would read as a complete
    one, and a caller would then skip or recreate what it did not see.

    The walk is `walk_listing`, which says when it ends and what fails it. This one
    helper reads routes of several orders, newest first among them, so a repeated row is
    dropped.
    """
    page_size = PAGE_SIZE if page_size is None else page_size

    def fetch(offset: int) -> httpx.Response:
        page = {**(params or {}), "skip": offset, "limit": page_size}
        return expect(client.get(url, params=page), {200})

    return walk_listing(url, page_size, fetch)


def login(client: httpx.Client) -> str:
    """Log in as the seed's account; a refusal raises SeedRequestError (route and
    status only: the body of a refused login can echo what was sent)."""
    return login_as(client, EMAIL, PASSWORD, EMAIL)


def login_as(client: httpx.Client, email: str, credential: str, label: str) -> str:
    """Log in as one account and return its access token; prints `Logged in as
    <label>`. A refusal raises SeedRequestError (route and status only)."""
    body = {"email": email, "password": credential}
    resp = expect(client.post(f"{BASE}/auth/login", json=body), {200})
    token = resp.json()["access_token"]
    print(f"Logged in as {label}")
    return token
