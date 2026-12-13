"""The user manual's sample data: `make seed-manual`, `python -m seedtools manual`.

The manual's real screenshots (`scripts/manual_shots.py`) photograph a seeded stack, and
`make seed` books no reservation, so the screens a reader meets once work is under way
have nothing to show. This module adds that work through the product's real API, as the
people in the manual's story would: one STORY of named pieces, each the data one or more
figures need. Run it after `make seed` (it refuses a stack that is not seeded) and
before `make manual-screenshots`.

Pieces today:

- `reservation-detail` (figure `user-reservations/detail-modal`): user2 holds an ACTIVE
  reservation, purpose "HA failover regression", purpose category `qa_regression`, two
  firewalls and two switches from the devices user2 can see, a declared long-running
  test with a short note, and two dynamic instances of the `client-vm` template. The
  instances are made by the product's provisioning path: the reservation books through
  PENDING_PROVISION, execution runs the template's recipe, and the reservation turns
  ACTIVE with the instances attached. The recipe is the checked-in hardware-free mock
  (`drivers/mock_hypervisor`, the same simulated-lab stance as the seed's L1 and L2
  drivers), uploaded as the `Manual Sample Hypervisor Driver`, behind the hypervisor
  `Manual sample hypervisor` (type `mock`, device group Lab Bravo, so user2 may book
  its templates, DYN-REQ-9) and its login `manual-sample-hypervisor-login` in the
  secrets service. Each of those four is looked up by name and created only when
  absent, and none is ever removed, so a run that finds them and a usable sample
  sends no write at all (its two sign-ins aside).

A later figure adds its data as another `Piece` in STORY (a finished reservation for an
admin, notifications, report data): a function that takes the `Story` and returns its
summary line, reusing `Story.account` (one sign-in per account per run) and the shared
lookups here.

The reservation rule (`plan_detail_reservation`, pure, so it is unit-tested alone):

- The marker. A reservation is this piece's when, and only when, all three hold: its
  owner is user2, its purpose is exactly PURPOSE, and it carries at least one dynamic
  request and every one names the `client-vm` template this module created on its own
  hypervisor. Dynamic requests cannot be edited after booking, so the third part never
  drifts on or off a row, and only an admin can create a hypervisor, so no one but an
  admin (or this module) makes the template it names. A person's reservation matches
  only if they book this module's sample template as user2 with the same purpose, a
  deliberate copy of the sample. Nothing else is ever released or cancelled.
- The time rule. A reservation is booked from now for WINDOW (7 days). A run reuses a
  marked ACTIVE reservation whose end is at least REUSE_MIN_REMAINING (1 day) away; a
  marked ACTIVE one closer to its end is released (the owner's early end, COMPLETED)
  and a new one is booked; a marked PENDING or PENDING_PROVISION one (a booking a
  stopped run left) is cancelled and a new one booked; ended rows are left as they
  are. With several usable ones, the newest start is kept and the others released, so
  a run always leaves exactly one usable ACTIVE marked reservation. A run a day later
  therefore reuses; a run on the seventh day replaces.
- Completing the row. On the kept or new reservation the purpose category is set to
  CATEGORY and the long-running test declared with NOTE when either differs.

Every request goes through the seed's judges (`pool.expect`), like the rest of the
seed. A step the stack refuses, or a stack that is not seeded, raises ManualSeedRefused
with a plain sentence, which `python -m seedtools manual` prints as
`seed-manual refused: <sentence>` on stderr before it exits 1. The run prints what it
created, reused, or replaced.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from .client import BASE, REPO_ROOT, fetch_all_items
from .drivers import _make_driver_zip_from_dir, get_or_create_driver
from .pool import SeedRequestError, expect

# -- the story's fixed names ----------------------------------------------------------

STORY_OWNER = "user2"
DEVICE_GROUP = "Lab Bravo"  # user2's device group in the standard seed (users 2, 5, 8, ...)

HV_DRIVER_NAME = "Manual Sample Hypervisor Driver"
HV_DRIVER_DIR = os.path.join(REPO_ROOT, "drivers", "mock_hypervisor")
HV_LOGIN_NAME = "manual-sample-hypervisor-login"
HYPERVISOR_NAME = "Manual sample hypervisor"
HYPERVISOR_ENDPOINT = "https://manual-sample-hv.example:8006"
DYNAMIC_TEMPLATE_NAME = "client-vm"

PURPOSE = "HA failover regression"
CATEGORY = "qa_regression"
NOTE = "72 h soak from the traffic generator"
DYNAMIC_INSTANCES = 2
# The devices: the first AVAILABLE physical ones of each kind user2 can see, by name.
DEVICE_KINDS = (
    ("firewall", re.compile(r"^[A-Z]+-FW - "), 2),
    ("switch", re.compile(r"^[A-Z]+-SW - "), 2),
)

WINDOW = timedelta(days=7)
REUSE_MIN_REMAINING = timedelta(days=1)
PROVISION_WAIT_SECONDS = 180
POLL_SECONDS = 2

LIVE = ("PENDING", "PENDING_PROVISION", "ACTIVE")


def utc_now() -> datetime:
    """The clock a Story reads unless it is handed one (a test replaces this)."""
    return datetime.now(timezone.utc)


def _sleep(seconds: float) -> None:
    """The wait between provisioning polls (a test replaces this)."""
    time.sleep(seconds)


class ManualSeedRefused(RuntimeError):
    """A step the stack refused, or a stack that is not ready; the message is the
    plain sentence `python -m seedtools manual` prints."""


# -- the run ----------------------------------------------------------------------------


@dataclass
class Story:
    """What every piece shares: the superadmin's client, one client per signed-in
    account, the clock, and the lookups pieces repeat."""

    admin: httpx.Client
    connect_account: Callable[[str], httpx.Client]
    now: Callable[[], datetime] | None = None
    sleep: Callable[[float], None] | None = None
    _accounts: dict[str, httpx.Client] = field(default_factory=dict)
    _device_groups: dict[str, str] | None = None

    def clock(self) -> datetime:
        return (self.now or utc_now)()

    def pause(self, seconds: float) -> None:
        (self.sleep or _sleep)(seconds)

    def account(self, username: str) -> httpx.Client:
        """A client signed in as `username`; each account signs in once per run."""
        if username not in self._accounts:
            try:
                self._accounts[username] = self.connect_account(username)
            except SeedRequestError as exc:
                raise ManualSeedRefused(
                    f"{username} could not sign in ({exc.method} {exc.route} answered "
                    f"{exc.status}); is the stack seeded? Run `make seed` first"
                ) from None
        return self._accounts[username]

    def device_group_id(self, name: str) -> str:
        if self._device_groups is None:
            listing = fetch_all_items(self.admin, f"{BASE}/inventory/device-groups")
            self._device_groups = {g["name"]: g["id"] for g in listing}
        if name not in self._device_groups:
            raise ManualSeedRefused(
                f"the stack is not seeded: it has no device group {name!r}; run `make seed` first"
            )
        return self._device_groups[name]


@dataclass(frozen=True)
class Piece:
    name: str
    figures: tuple[str, ...]
    run: Callable[[Story], str]


def run_story(story: Story, only: list[str] | None = None) -> list[str]:
    """Run every piece of STORY (or the named ones) in order; return their summary
    lines. An unknown name in `only` is refused before anything is sent."""
    known = {p.name for p in STORY}
    unknown = [n for n in only or [] if n not in known]
    if unknown:
        raise ManualSeedRefused(
            f"no piece named {', '.join(unknown)}; the pieces are {', '.join(sorted(known))}"
        )
    lines = []
    for piece in STORY:
        if only and piece.name not in only:
            continue
        print(f"\n--- {piece.name} (for {', '.join(piece.figures)}) ---")
        line = f"{piece.name}: {piece.run(story)}"
        print(f"  {line}")
        lines.append(line)
    return lines


# -- the sample hypervisor and its template (shared, get-or-create) -------------------


def ensure_dynamic_template(story: Story) -> str:
    """The `client-vm` dynamic template on the sample hypervisor; returns its id.

    Each of the four objects (the driver, the hypervisor's login, the hypervisor, the
    template) is looked up by name first and created only when absent, so a run that
    finds them all sends no write. An existing hypervisor of that name that is disabled
    or not in Lab Bravo, or an existing `client-vm` that is not a dynamic template on
    it, is refused, never changed.
    """
    client = story.admin
    bravo = story.device_group_id(DEVICE_GROUP)
    package = ("driver.py", "driver_metadata.json")
    if not all(os.path.isfile(os.path.join(HV_DRIVER_DIR, name)) for name in package):
        raise ManualSeedRefused(f"the driver package {HV_DRIVER_DIR} is not in this checkout")
    driver_id = _ensure_driver(client)
    login_id = _ensure_hypervisor_login(client)
    hypervisor = _ensure_hypervisor(client, login_id, bravo)

    listing = fetch_all_items(client, f"{BASE}/inventory/templates")
    found = next((t for t in listing if t["name"] == DYNAMIC_TEMPLATE_NAME), None)
    if found is not None:
        if found.get("template_type") != "dynamic" or str(found.get("hypervisor_id")) != str(
            hypervisor["id"]
        ):
            raise ManualSeedRefused(
                f"a template named {DYNAMIC_TEMPLATE_NAME!r} exists and is not a dynamic "
                f"template on {HYPERVISOR_NAME!r}; seed-manual books only a template it "
                "created, so rename or remove that template"
            )
        print(f"  Exists dynamic template: {DYNAMIC_TEMPLATE_NAME}")
        return found["id"]
    body = {
        "name": DYNAMIC_TEMPLATE_NAME,
        "template_type": "dynamic",
        "description": "A small client VM for test traffic (the manual's sample data)",
        "driver_id": driver_id,
        "hypervisor_id": hypervisor["id"],
        "vendor": "Generic",
        "model": "Client VM",
        "sections": [
            {
                "name": "Instance",
                "fields": [
                    {"key": "image", "label": "Image", "type": "string", "default": "ubuntu-22.04"}
                ],
            }
        ],
    }
    created = expect(client.post(f"{BASE}/inventory/templates", json=body), {201}).json()
    print(f"  Created dynamic template: {DYNAMIC_TEMPLATE_NAME}")
    return created["id"]


def _ensure_driver(client: httpx.Client) -> str:
    listing = fetch_all_items(client, f"{BASE}/inventory/drivers")
    found = next((d for d in listing if d["name"] == HV_DRIVER_NAME), None)
    if found is not None:
        print(f"  Exists driver: {HV_DRIVER_NAME} ({found['id']})")
        return found["id"]
    zip_bytes = _make_driver_zip_from_dir(HV_DRIVER_DIR)
    return get_or_create_driver(client, HV_DRIVER_NAME, "Hypervisor", zip_bytes=zip_bytes)


def _ensure_hypervisor_login(client: httpx.Client) -> str:
    listed = expect(client.get(f"{BASE}/secrets/secrets"), {200}).json()
    found = next((s for s in listed if s["name"] == HV_LOGIN_NAME), None)
    if found is not None:
        print(f"  Exists hypervisor login: {HV_LOGIN_NAME}")
        return found["id"]
    # A throwaway login for a hypervisor that does not exist; the mock recipe ignores it.
    body = {
        "name": HV_LOGIN_NAME,
        "type": "password",
        "description": "Login for the manual's sample mock hypervisor (no real host)",
        "data": {"username": "manual-sample", "password": "manual-sample-mock"},
    }
    created = expect(client.post(f"{BASE}/secrets/secrets", json=body), {201}).json()
    print(f"  Created hypervisor login: {HV_LOGIN_NAME}")
    return created["id"]


def _ensure_hypervisor(client: httpx.Client, login_id: str, group_id: str) -> dict:
    listing = fetch_all_items(client, f"{BASE}/inventory/hypervisors")
    found = next((h for h in listing if h["name"] == HYPERVISOR_NAME), None)
    if found is not None:
        if not found.get("enabled") or str(found.get("device_group_id")) != str(group_id):
            raise ManualSeedRefused(
                f"the hypervisor {HYPERVISOR_NAME!r} is disabled or not in {DEVICE_GROUP!r}, "
                f"so {STORY_OWNER} cannot book its templates; enable it and set its device "
                "group, or remove it and run again"
            )
        print(f"  Exists hypervisor: {HYPERVISOR_NAME}")
        return found
    body = {
        "name": HYPERVISOR_NAME,
        "description": "The manual's sample hypervisor: a hardware-free mock, no real host",
        "endpoint": HYPERVISOR_ENDPOINT,
        "hypervisor_type": "mock",
        "secret_id": login_id,
        "device_group_id": group_id,
    }
    created = expect(client.post(f"{BASE}/inventory/hypervisors", json=body), {201}).json()
    print(f"  Created hypervisor: {HYPERVISOR_NAME}")
    return created


# -- the reservation rule ---------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """What a run does with the owner's reservations: keep one, end some, book one."""

    reuse: dict | None
    release: tuple[dict, ...]
    cancel: tuple[dict, ...]

    @property
    def create(self) -> bool:
        return self.reuse is None


def parse_time(value: str) -> datetime:
    """An API timestamp as an aware UTC datetime (a naive one is read as UTC)."""
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def is_marked(reservation: dict, owner_id: str, template_id: str) -> bool:
    """The marker: owned by the story's owner, the exact purpose, and dynamic requests
    that all name the module's own template (see the module docstring)."""
    requests = reservation.get("dynamic_requests") or []
    return (
        str(reservation.get("user_id")) == str(owner_id)
        and reservation.get("purpose") == PURPOSE
        and bool(requests)
        and all(str(r.get("template_id")) == str(template_id) for r in requests)
    )


def plan_detail_reservation(
    reservations: list[dict], owner_id: str, template_id: str, now: datetime
) -> Plan:
    """The time rule over the owner's reservations; rows not marked are never named."""
    marked = [r for r in reservations if is_marked(r, owner_id, template_id)]
    live = [r for r in marked if r.get("status") in LIVE]
    usable = [
        r
        for r in live
        if r["status"] == "ACTIVE" and parse_time(r["end_time"]) - now >= REUSE_MIN_REMAINING
    ]
    usable.sort(key=lambda r: (parse_time(r["start_time"]), str(r["id"])), reverse=True)
    reuse = usable[0] if usable else None
    others = [r for r in live if r is not reuse]
    return Plan(
        reuse=reuse,
        release=tuple(r for r in others if r["status"] == "ACTIVE"),
        cancel=tuple(r for r in others if r["status"] != "ACTIVE"),
    )


def _short(reservation: dict) -> str:
    return str(reservation["id"])[:8]


def pick_devices(devices: list[dict]) -> list[str]:
    """The ids of the first AVAILABLE physical devices of each kind, by name."""
    chosen: list[str] = []
    for kind, pattern, count in DEVICE_KINDS:
        found = sorted(
            (
                d
                for d in devices
                if pattern.match(d.get("name") or "")
                and d.get("status") == "AVAILABLE"
                and d.get("topology_type", "PHYSICAL") == "PHYSICAL"
            ),
            key=lambda d: d["name"],
        )[:count]
        if len(found) < count:
            raise ManualSeedRefused(
                f"{STORY_OWNER} can see {len(found)} AVAILABLE {kind}(s) and the sample needs "
                f"{count}; is the stack seeded, or are they all reserved?"
            )
        chosen += [d["id"] for d in found]
    return chosen


def seed_reservation_detail(story: Story) -> str:
    """The `reservation-detail` piece; returns its summary line."""
    template_id = ensure_dynamic_template(story)
    client = story.account(STORY_OWNER)
    owner_id = expect(client.get(f"{BASE}/auth/me"), {200}).json()["id"]
    rows = fetch_all_items(client, f"{BASE}/reservations/")
    now = story.clock()
    plan = plan_detail_reservation(rows, owner_id, template_id, now)

    ended = []
    for r in plan.release:
        expect(client.put(f"{BASE}/reservations/{r['id']}/release"), {200})
        print(f"  Released reservation {_short(r)} (ends within {REUSE_MIN_REMAINING.days} day)")
        ended.append(r)
    for r in plan.cancel:
        expect(client.delete(f"{BASE}/reservations/{r['id']}"), {204})
        print(f"  Cancelled reservation {_short(r)} (left {r['status']} by an earlier run)")
        ended.append(r)

    if plan.reuse is not None:
        reservation = plan.reuse
        print(
            f"  Reusing reservation {_short(reservation)} (ACTIVE, ends {reservation['end_time']})"
        )
    else:
        reservation = _book(story, client, template_id, now)

    reservation = _complete(client, reservation)
    word = "reused" if plan.reuse is not None else "replaced" if ended else "created"
    extra = f", ended {len(ended)} earlier" if ended and plan.reuse is not None else ""
    return (
        f"{word} reservation {_short(reservation)} for {STORY_OWNER}: {reservation['status']}, "
        f"{len(reservation['device_ids'])} devices, "
        f"{len(reservation.get('dynamic_requests') or [])} dynamic requests, "
        f"ends {reservation['end_time']}{extra}"
    )


def _book(story: Story, client: httpx.Client, template_id: str, now: datetime) -> dict:
    devices = pick_devices(fetch_all_items(client, f"{BASE}/inventory/devices"))
    body = {
        "device_ids": devices,
        "purpose": PURPOSE,
        "purpose_category": CATEGORY,
        "start_time": now.isoformat(),
        "end_time": (now + WINDOW).isoformat(),
        "dynamic_requests": [{"template_id": template_id}] * DYNAMIC_INSTANCES,
    }
    response = client.post(f"{BASE}/reservations/", json=body)
    try:
        created = expect(response, {201}).json()
    except SeedRequestError as exc:
        raise ManualSeedRefused(booking_refusal(exc, response, body)) from None
    print(f"  Booked reservation {_short(created)} ({created['status']})")
    return _wait_for_active(story, client, created)


def booking_refusal(exc: SeedRequestError, response: httpx.Response, body: dict) -> str:
    """The sentence for a refused booking, by its status. A 422 names the fields the
    stack refused, but only names this module sent (the keys of `body`), never the
    stack's own text."""
    head = (
        f"booking the sample reservation was refused ({exc.method} {exc.route} answered "
        f"{exc.status})"
    )
    if exc.status == 409:
        return (
            f"{head}; a chosen device may be booked by someone else within the next "
            f"{WINDOW.days} days"
        )
    if exc.status == 422:
        fields = invalid_fields(response, body)
        where = f" in {', '.join(fields)}" if fields else ""
        return (
            f"{head}; the stack found the request invalid{where}: the start time may be "
            f"behind the stack's clock, or the purpose category {CATEGORY!r} may be missing "
            "from its taxonomy"
        )
    return f"{head}; see the reservations service's log"


def invalid_fields(response: httpx.Response, body: dict) -> list[str]:
    """The request fields a 422's validation errors name (`detail[].loc`), in order,
    each once; only keys of `body`, so nothing the stack wrote is ever printed."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return []
    fields: list[str] = []
    for error in detail if isinstance(detail, list) else []:
        loc = error.get("loc") if isinstance(error, dict) else None
        for part in loc if isinstance(loc, list) else []:
            if isinstance(part, str) and part in body:
                if part not in fields:
                    fields.append(part)
                break
    return fields


def _wait_for_active(story: Story, client: httpx.Client, reservation: dict) -> dict:
    """Poll until ACTIVE; a FAILED or CANCELLED end, or no ACTIVE by the deadline, is
    refused (a booking left PENDING_PROVISION is cancelled by the next run)."""
    waited = 0.0
    while reservation["status"] != "ACTIVE":
        if reservation["status"] in ("FAILED", "CANCELLED", "COMPLETED"):
            raise ManualSeedRefused(
                f"reservation {_short(reservation)} ended {reservation['status']} instead of "
                "turning ACTIVE; its dynamic instances were not provisioned (see the "
                "execution service's log)"
            )
        if waited >= PROVISION_WAIT_SECONDS:
            raise ManualSeedRefused(
                f"reservation {_short(reservation)} is still {reservation['status']} after "
                f"{PROVISION_WAIT_SECONDS} s; the next run cancels it and books again"
            )
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS
        url = f"{BASE}/reservations/{reservation['id']}"
        reservation = expect(client.get(url), {200}).json()
    print(f"  Reservation {_short(reservation)} is ACTIVE")
    return reservation


def _complete(client: httpx.Client, reservation: dict) -> dict:
    """Set the purpose category and the long-running declaration where they differ."""
    rid = reservation["id"]
    if reservation.get("purpose_category") != CATEGORY:
        body = {"purpose_category": CATEGORY}
        url = f"{BASE}/reservations/{rid}/purpose-category"
        reservation = expect(client.patch(url, json=body), {200}).json()
        print(f"  Set the purpose category to {CATEGORY}")
    if (
        not reservation.get("long_running_declared_at")
        or reservation.get("long_running_note") != NOTE
    ):
        url = f"{BASE}/reservations/{rid}/long-running"
        reservation = expect(client.put(url, json={"note": NOTE}), {200}).json()
        print("  Declared the long-running test")
    return reservation


STORY: tuple[Piece, ...] = (
    Piece("reservation-detail", ("user-reservations/detail-modal",), seed_reservation_detail),
)
