"""The user manual's sample data: `make seed-manual`, `python -m seedtools manual`.

The manual's real screenshots (`scripts/manual_shots.py`) photograph a seeded stack, and
`make seed` books no reservation, so the screens a reader meets once work is under way
have nothing to show. This module adds that work through the product's real API, as the
people in the manual's story would: one STORY of named pieces, each the data one or more
figures need. Run it after `make seed` (it refuses a stack that is not seeded) and
before `make manual-screenshots`.

The pieces, in STORY order (`reservation-detail` first, so its device picks never
change because another piece took a device):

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
  absent, and none is ever removed; the template is made with the virtual machine
  icon (seedtools/icons.py), and one found with a null icon is given it, the only
  change a run makes to any of the four. So a run that finds them, the icon set,
  and a usable sample sends no write at all (its two sign-ins aside). One of those
  names that is not the sample's (a driver of another kind, a login of another type
  or description, a hypervisor of another type or endpoint, disabled, or outside Lab
  Bravo) is refused before anything is built on it.
- `sample-gear` (admin writes, permanent): the story's own simulated gear, every name
  starting "Manual sample". The checked-in `drivers/mock_l3` and `drivers/mock_l1`,
  uploaded as `Manual Sample Layer 3 Switch Driver` and `Manual Sample Layer 1 Switch
  Driver`; a template on each; `Manual sample L3 switch` (ports eth1 to eth8, a config
  version "Lab addressing" with its interfaces, virtual router, and routes), its eth1
  and eth2 cabled to eth32 (a port the standard seed leaves free) of the first two
  AVAILABLE routers user2 can see, by name, or of the routers its cables already
  reach; `Manual sample patch switch` (non-exclusive, ports 0/0/1
  to 0/0/8) whose device field `mock_fail_actions` is `connect_ports`, the mock
  driver's documented failure knob, so every cross-connect on it is refused;
  `Manual sample DUT 1` and `2` on the seeded `Helix HF-3300` template, each eth1
  cabled to the patch switch and nothing else; and `Manual sample router` on the
  seeded `Aerendir RTR-9000` template, polled every 60 s, with a config history written
  as admin1: v1 "Baseline", v2 "Move to the test VLAN" (another description and VLAN),
  v3 restored from v1; and `Manual sample firewall` on `Helix HF-3300`, which admin1
  creates, with its ports (eth1 to eth8) and its one cable, eth1 to the patch switch's
  0/0/3, so the device admin3's inventory search names shows a seeded admin under
  Created by; and `Manual sample access switch 1` and `2`, on the template `Manual sample
  access switch` over the checked-in `drivers/mock_l2` (uploaded as `Manual Sample Layer
  2 Switch Driver`), ports eth1 to eth8, joined by two trunks, eth7 to eth7 and eth8 to
  eth8. The eth8 trunk is shared through the product's chain read and sharing change
  (TOPO-SHARE-9, TOPO-SHARE-7), so the Connections page shows a Shared and an Exclusive
  cable and the wiring dialog tags both eth8 ports backbone. The seed never shares the
  eth7 trunk; one found shared is left as it is, with a WARNING line that the
  Connections figure expects it exclusive, and the run goes on. An eth8 trunk whose
  chain read names another cable or calls it not shareable, or a trunk not listed
  after it was made, stops the run before any sharing change. All eight devices join
  Lab Bravo. Each object is looked up by name (a config version by its description,
  v3 by `restored_from_id`) and created only when absent; one of the sample's name
  that differs (a driver of another kind, a template on another driver, a device on
  another template, address, sample field, or poll interval, a firewall not created by
  admin1, a cable port another connection holds) is refused, never changed. On a
  device that matches, what a stopped run left out is completed: its ports, its Lab
  Bravo membership, its cables, its config versions. The three templates are made
  with the Layer 3 switch, Layer 1 switch, and switch icons (seedtools/icons.py), and
  one found with a null icon is given its icon; an icon already set is kept.
- `story-topologies` (user2, permanent): "Spine-leaf" (the L3 switch, its two cabled
  routers, and the next two AVAILABLE routers by name; two L3 edges, an L1 and an L2
  edge; the switch's node carries routing intent, one route out of each uplink),
  "HA failover pair" (the first two AVAILABLE load balancers by name, with an L1 and
  an L2 edge, and the two sample DUTs, unlinked), "VPC peering" (the first
  AVAILABLE server), and "Path check" (sample DUT 1, the sample firewall, and the
  sample router, the firewall linked at L1 to the DUT, which the patch switch joins,
  and at L2 to the router, which no cable reaches), and "Backbone check" (the sample
  firewall and access switch 1, unlinked). Every pick is among the devices
  user2 can see (Lab Bravo's on the standard seed); the sample gear, switches
  included, which a non-admin's device listing leaves out (INV-VIS-4), is read as the
  superadmin. The marker: user2 owns it (checked on each
  listed row, whatever the listing's filter does), its name is the story's, and its
  canvas has at least one node and every node id starts with TOPOLOGY_MARK, which the
  story puts on the nodes it saves and the editor never gives a node it adds (a clone
  of a story topology copies the nodes, mark included). A topology of user2's with a
  story name and no mark, or with marked nodes and a node without the mark, is
  refused before any piece writes to or books from it; another account's is never
  named. A missing one is created under
  `provisional_name` and given its marked canvas and its real name in one save, so a
  run stopped between the two leaves a provisional name the next run finishes; a
  marked one is never saved again. Before any booking, "HA failover pair" must still
  hold both sample DUTs, "Spine-leaf" the L3 switch, and "VPC peering" must be one
  node naming a server user2 can see (`story_canvas_refusal`). Every line is in the
  shape the editor gives a drawn line (`seedtools.topologies.layer_edge`), so it draws
  with its layer badge and hop label; a story topology saved before the seed wrote
  that shape keeps its plain grey lines, since a marked one is never saved again.
- `fork-story` (user2, the week rule below): user2 books "HA failover pair", purpose
  FORK_PURPOSE, and live-edits the booking's fork: v1 is the activation snapshot; v2
  adds an L1 link between the two sample DUTs, whose only path runs through the
  refusing patch switch, so a real reconcile records that hop FAILED; v3 restores v1
  and adds the link again (v3 carries the restore mark and the FAILED row stays); then
  v2 is restored onto the draft and left unsaved. `fork_steps` reads how far a fork
  got and runs only the missing steps; a fork whose history is no prefix of the story
  is released and booked again. The run then waits, at most WIRING_WAIT_SECONDS, for
  the wiring to hold an ACTIVE L1 row, an ACTIVE L2 row, and the FAILED L1 row on the
  patch switch. That row's attempt count then grows with each wiring retry tick (one a
  minute by default) until the retry cap parks it, about three minutes after the
  drill's last reconcile, so capture the Wiring tab after that. Marker: owner user2,
  the exact purpose, the HA topology.
- `reservation-variety`: (a) user2 books "Spine-leaf", waits for ACTIVE and for
  execution to apply its wiring, and releases it, once (the newest COMPLETED marked
  booking is kept forever); (b) user2 books "VPC peering" three days out for one day,
  PENDING, kept while it starts a day or more away, else cancelled (or released, once
  it has started) and booked again; (c) user5 books the first two AVAILABLE storage
  devices user2 can see for 7 days, the week rule. Marker of each: the owner, the exact
  purpose, and the topology it was booked from (none for (c)).
- `purpose-queue`: user8 and user11 book a server for an hour and release it, three
  times, each purpose naming a category key (on the AI mock that key is the
  suggestion), the third with an owner category that disagrees; admin1 asks Classify
  now on each that has no suggestion. Then admin1 classifies, where needed, and
  dismisses the suggestion of every other ended row of the queue's markers (what a
  stopped run left) and of every ended row another piece's marker names, so of the
  story's rows only the three wait in Purpose Review (a used stack's own ended rows
  may wait there too). On a stack with purpose classification off, another piece's
  ended row is left as it is (the classifier answers 503
  `purpose_classification_disabled`, no suggestion comes, so nothing waits). A queue
  row a reviewer dismissed is replaced by a new booking. Marker: the owner, the exact
  purpose, no topology.
- `notifications` (user2): extends the future booking's end by two hours once (its
  end is one day after its start until then), which makes a "Reservation updated"
  notification; marks read the oldest notification about one of user2's marked
  bookings when none of those is read (every page of the bell is read); turns off
  device health notifications when on.
- `accounts-and-prefs`: `newcomer` (MANUAL_ACCOUNTS) signs in, or is registered when
  its sign-in is refused with 401 (any other refusal stops the run), and must see no
  device; the saved list settings: user2's
  topologies filtered to Mine, admin2's topology search "Partial Mesh Gap", admin3's
  inventory search naming the sample firewall, admin4's naming the sample
  router, each written only when it differs.
- `held-port` (admin, user8, and user5; the week rule; after the others, since it has the
  most ways to stop and a stop in it then skips only the last): `Manual sample transit switch
  1` and `2` on the sample patch switch's template, with no failure knob, joined by
  one trunk, 0/0/8 to 0/0/8, and `Manual sample host 1` to `6` on `Helix HF-3300`, each
  eth1 cabled to 0/0/1, 0/0/2, or 0/0/3 of a transit switch, one host of each pair on
  each switch, so every pair's only path runs over the trunk; all eight join Lab Bravo,
  looked up and refused the way the sample gear is. A trunk found shared is refused,
  never changed: a shared cable holds no claim (no product path shares a Layer 1
  channel, TOPO-SHARE-3). Three topologies, each owned by its booker and carrying the
  story's mark: user8's "Trunk soak" (hosts 1 and 2, an L1 line), user5's "Trunk
  add-on" (hosts 5 and 6, unlinked) and "Trunk failover" (hosts 3 and 4, an L1 line).
  Then three week-long bookings, in this order: user8 books Trunk soak, whose fork
  then holds both trunk ends; user5 books Trunk add-on, which is wired (it has no
  line), and its fork's draft is set to its activation snapshot plus an L1 line
  between its hosts, which the conflict figure commits and the save refuses
  (RES-FORK-24); user5 books Trunk failover, which turns ACTIVE with its wiring
  refused for a port another booking holds (RES-FORK-21), and the run waits, at most
  WIRING_WAIT_SECONDS each, for that refusal and for user5's "Wiring not set up"
  notification (RES-FORK-23). Marker of each: the owner, the exact purpose, the
  topology. The time rule (`plan_trunk`): a row the week rule keeps is kept only while
  it is still the story's (the holder and Trunk add-on unrefused and their forks
  never committed since activation, Trunk failover refused for a held port with its
  notification there, and the holder kept only while Trunk failover is not found
  wired); when the holder keeps none, all three are ended, Trunk failover and Trunk
  add-on first, and booked again in order. So whatever a person or the sweep changes
  between runs (a fork live-edited, a draft edited, a booking released, cancelled,
  expired, refused, or wired), the next run puts the story back and the run after it
  sends no write; `tests/unit/test_seed_manual_held_port.py` enumerates the changes.
- `device-plans` (admin1 and admin2; last, since it needs the scripted AI mock and a stop
  in it then skips no piece a stack without the mock can hold): the three plans of the
  Create with AI page, all on the piece's own template `Manual sample leaf switch`. The
  written plan, rack11-leaf-01 to -04: admin1 drafts it, admin2 creates a device named
  rack11-leaf-03, and admin1 confirms it, so two devices are created, one row is refused,
  and the row with no address is not tried. The plan under review: rack12-leaf-01 to -04
  and a second rack11-leaf-01, with an address the text does not hold, a row with no
  address, and a name that exists. The plan from a table, under review too: the lines of
  TABLE_PLAN, which the columns figure gives the page as a file, with one rack typed for
  every device; HERD reads a port differently than it is written, one line has too few
  cells, one too many, and one no address. Marker of each: admin1's own, on that template,
  the rows' names in order, exactly the sample's rows left out, and, for the one from a
  table, the typed value; the written one also by how its rows ended. The time rule: the
  written plan is kept for good, as the product keeps it; the two under review are kept
  while they are REVIEW_MAX_AGE old at most, since the product deletes an open plan after
  24 hours, and else drafted again. The three devices
  (rack11-leaf-01 to -03) stay, in `No Pool`, where no user of the story sees them. A
  stack with the assistant for administrators off, or, where a plan must be drafted, with
  an AI that is not the mock, is refused before anything is drafted, and so is one that
  holds a device of a name the plan is to create, or that no longer holds the
  rack11-leaf-01 whose name the plan under review shows as taken.

Every piece follows the rules of the first: a marker, a time rule, a lookup before any
create, no write to a row its marker does not name, every account signed in once per
run (`Story.account`), every request judged by `pool.expect`. A run on a stack that
holds the whole story sends no write at all; it signs in the superadmin and nine
accounts.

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

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from .cabling import CREATED as CABLE_CREATED
from .cabling import EXISTED as CABLE_EXISTED
from .cabling import connection_key, ensure_connection, listed_connections
from .client import BASE, REPO_ROOT, fetch_all_items, walk_listing
from .drivers import _make_driver_zip_from_dir, get_or_create_driver
from .icons import LAYER_1_SWITCH, LAYER_3_SWITCH, SWITCH, VIRTUAL_MACHINE, icon_for
from .inventory import ensure_ports, fill_template_icon
from .pool import SeedRequestError, expect
from .topologies import build_canvas, layer_edge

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
    _user_ids: dict[str, str] = field(default_factory=dict)
    _cache: dict[str, object] = field(default_factory=dict)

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
                raise ManualSeedRefused(sign_in_refusal(username, exc)) from None
        return self._accounts[username]

    def user_id(self, username: str) -> str:
        """The account's id, read once per run from `GET /auth/me` as that account."""
        if username not in self._user_ids:
            me = expect(self.account(username).get(f"{BASE}/auth/me"), {200}).json()
            self._user_ids[username] = str(me["id"])
        return self._user_ids[username]

    def remember(self, key: str, compute: Callable[[], object]) -> object:
        """A value computed once per run (a lookup two pieces share)."""
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def device_group_id(self, name: str) -> str:
        if self._device_groups is None:
            listing = fetch_all_items(self.admin, f"{BASE}/inventory/device-groups")
            self._device_groups = {g["name"]: g["id"] for g in listing}
        if name not in self._device_groups:
            raise ManualSeedRefused(
                f"the stack is not seeded: it has no device group {name!r}; run `make seed` first"
            )
        return self._device_groups[name]


def sign_in_refusal(username: str, exc: SeedRequestError) -> str:
    """The sentence for a refused sign-in, worded by its status: a 401 asks whether the
    stack is seeded, a 429 says the stack's sign-in allowance is spent, anything else
    points at the auth service's log; never the stack's own text."""
    head = f"{username} could not sign in ({exc.method} {exc.route} answered {exc.status})"
    if exc.status == 401:
        return f"{head}; is the stack seeded? Run `make seed` first"
    if exc.status == 429:
        return (
            f"{head}; the stack's sign-in allowance for this address is spent "
            "(IAM-LOGIN-7), so wait a minute and run again"
        )
    return f"{head}; see the auth service's log"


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
    template) is looked up by name first and created only when absent; a found
    template whose icon is null is given the virtual machine icon
    (`inventory.fill_template_icon`). So a run that finds them all, the icon set,
    sends no write. An existing driver of that name of another kind, a
    login of another type or description, a hypervisor of another type or endpoint,
    disabled, or not in Lab Bravo, or a `client-vm` that is not a dynamic template on
    it, is refused, never changed, before anything is built on it.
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
        fill_template_icon(client, found, icon_for(VIRTUAL_MACHINE))
        return found["id"]
    body = {
        "name": DYNAMIC_TEMPLATE_NAME,
        "template_type": "dynamic",
        "description": "A small client VM for test traffic (the manual's sample data)",
        "driver_id": driver_id,
        "hypervisor_id": hypervisor["id"],
        "vendor": "Generic",
        "model": "Client VM",
        "icon": icon_for(VIRTUAL_MACHINE),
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
    return _ensure_package_driver(client, HV_DRIVER_NAME, "Hypervisor", HV_DRIVER_DIR)


HV_LOGIN_DESCRIPTION = "Login for the manual's sample mock hypervisor (no real host)"


def _ensure_hypervisor_login(client: httpx.Client) -> str:
    listed = expect(client.get(f"{BASE}/secrets/secrets"), {200}).json()
    found = next((s for s in listed if s["name"] == HV_LOGIN_NAME), None)
    if found is not None:
        if found.get("type") != "password" or found.get("description") != HV_LOGIN_DESCRIPTION:
            raise ManualSeedRefused(
                f"a secret named {HV_LOGIN_NAME!r} exists and is not the sample's login "
                "(another type or description); seed-manual builds only on a login it "
                "created, so rename or remove that secret"
            )
        print(f"  Exists hypervisor login: {HV_LOGIN_NAME}")
        return found["id"]
    # A throwaway login for a hypervisor that does not exist; the mock recipe ignores it.
    body = {
        "name": HV_LOGIN_NAME,
        "type": "password",
        "description": HV_LOGIN_DESCRIPTION,
        "data": {"username": "manual-sample", "password": "manual-sample-mock"},
    }
    created = expect(client.post(f"{BASE}/secrets/secrets", json=body), {201}).json()
    print(f"  Created hypervisor login: {HV_LOGIN_NAME}")
    return created["id"]


def _ensure_hypervisor(client: httpx.Client, login_id: str, group_id: str) -> dict:
    listing = fetch_all_items(client, f"{BASE}/inventory/hypervisors")
    found = next((h for h in listing if h["name"] == HYPERVISOR_NAME), None)
    if found is not None:
        if found.get("hypervisor_type") != "mock" or found.get("endpoint") != HYPERVISOR_ENDPOINT:
            raise ManualSeedRefused(
                f"the hypervisor {HYPERVISOR_NAME!r} exists and is not the sample's mock "
                f"(another type or endpoint); seed-manual builds only on a hypervisor it "
                "created, so rename or remove that hypervisor"
            )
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
    return plan_week([r for r in reservations if is_marked(r, owner_id, template_id)], now)


def plan_week(marked: list[dict], now: datetime) -> Plan:
    """The week-long time rule over rows a piece's marker named: keep the newest-start
    ACTIVE one with at least REUSE_MIN_REMAINING left; release the other ACTIVE ones;
    cancel PENDING and PENDING_PROVISION ones; leave ended ones alone."""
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
    story.remember("client-vm", lambda: template_id)
    client = story.account(STORY_OWNER)
    owner_id = story.user_id(STORY_OWNER)
    rows = fetch_all_items(client, f"{BASE}/reservations/")
    now = story.clock()
    plan = plan_detail_reservation(rows, owner_id, template_id, now)

    ended = apply_week(story, STORY_OWNER, plan)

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


def booking_refusal(
    exc: SeedRequestError, response: httpx.Response, body: dict, what: str = "the sample"
) -> str:
    """The sentence for a refused booking, by its status. A 422 names the fields the
    stack refused, but only names this module sent (the keys of `body`), never the
    stack's own text. `what` names the booking (`the sample` for reservation-detail)."""
    category = body.get("purpose_category") or CATEGORY
    head = (
        f"booking {what} reservation was refused ({exc.method} {exc.route} answered {exc.status})"
    )
    if exc.status == 409:
        days = (parse_time(body["end_time"]) - parse_time(body["start_time"])).days
        when = f"within the next {days} days" if days > 1 else "in the booking's window"
        return f"{head}; a chosen device may be booked by someone else {when}"
    if exc.status == 422:
        fields = invalid_fields(response, body)
        where = f" in {', '.join(fields)}" if fields else ""
        return (
            f"{head}; the stack found the request invalid{where}: the start time may be "
            f"behind the stack's clock, or the purpose category {category!r} may be missing "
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
            why = (
                "its dynamic instances were not provisioned (see the execution service's log)"
                if reservation.get("dynamic_requests")
                else "see the reservations service's log"
            )
            raise ManualSeedRefused(
                f"reservation {_short(reservation)} ended {reservation['status']} instead of "
                f"turning ACTIVE; {why}"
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


# -- sample-gear: the story's own simulated gear (permanent, admin writes) -------------

L3_DRIVER_NAME = "Manual Sample Layer 3 Switch Driver"
L3_DRIVER_DIR = os.path.join(REPO_ROOT, "drivers", "mock_l3")
L1_DRIVER_NAME = "Manual Sample Layer 1 Switch Driver"
L1_DRIVER_DIR = os.path.join(REPO_ROOT, "drivers", "mock_l1")
L2_DRIVER_NAME = "Manual Sample Layer 2 Switch Driver"
L2_DRIVER_DIR = os.path.join(REPO_ROOT, "drivers", "mock_l2")
L3_TEMPLATE_NAME = "Manual sample L3 switch"
PATCH_TEMPLATE_NAME = "Manual sample patch switch"
ACCESS_TEMPLATE_NAME = "Manual sample access switch"
# Two Layer 2 switches joined by two trunks (admin-equipment, "Share a link between
# switches"; user-topology, "Backbone ports"): the eth8 trunk is shared, so both of its
# ends are backbone ports in the wiring dialog, and the eth7 trunk stays exclusive, so
# the Connections page shows each kind and lists a chain that can still be shared.
ACCESS_SWITCH_NAMES = ("Manual sample access switch 1", "Manual sample access switch 2")
ACCESS_PORTS = ("eth", 8)
SHARED_TRUNK_PORT = "eth8"
EXCLUSIVE_TRUNK_PORT = "eth7"
L3_SWITCH_NAME = "Manual sample L3 switch"
PATCH_SWITCH_NAME = "Manual sample patch switch"
DUT_NAMES = ("Manual sample DUT 1", "Manual sample DUT 2")
CONFIG_DEVICE_NAME = "Manual sample router"
# The device admin3's inventory search names (admin-equipment): made by admin1, so the
# expanded row's "Created by" names a seeded admin and never the superadmin; its eth1
# cabled to the patch switch and its other ports free.
FIREWALL_NAME = "Manual sample firewall"
FIREWALL_AUTHOR = "admin1"
# Seeded templates (seedtools/catalog.py) the sample devices are made on.
DUT_TEMPLATE_NAME = "Helix HF-3300"
CONFIG_TEMPLATE_NAME = "Aerendir RTR-9000"
PORT_TEMPLATE_NAME = "1Gb Copper"
# The mock L1 driver's documented failure knob (drivers/mock_l1/driver.py): a
# device field `mock_fail_actions` arrives as HERD_mock_fail_actions, and every
# action it names answers success=False. The patch switch refuses every cross-connect.
FAIL_KNOB = "mock_fail_actions"
FAIL_ACTIONS = "connect_ports"
GEAR_POLL_SECONDS = 60
# Each device's ports: the switches and DUTs get eth1 to eth8, the patch switch the
# seeded L1 switches' backplane names on slot 0.
L3_SWITCH_PORTS = ("eth", 8)
DUT_PORTS = ("eth", 8)
PATCH_PORTS = ("0/0/", 8)
# The L3 switch's two uplinks go to the first two Lab Bravo routers by name, on a
# port the standard seed leaves free (it cables eth1 to eth7 of every DUT).
ROUTER_PATTERN = re.compile(r"^[A-Z]+-RTR - ")
UPLINK_ROUTER_PORT = "eth32"
L3_UPLINKS = ("eth1", "eth2")
# The patch switch: each DUT's eth1 lands on one of its ports, and the sample
# firewall's eth1 on 0/0/3 (FIREWALL_CABLE); nothing else does.
PATCH_CABLES = ((DUT_NAMES[0], "eth1", "0/0/1"), (DUT_NAMES[1], "eth1", "0/0/2"))
# The firewall's one cable, also to the patch switch: a leaf, so it opens no new path
# between any two other devices, the DUTs included.
FIREWALL_CABLE = ("eth1", "0/0/3")

L3_CONFIG_DESCRIPTION = "Lab addressing"
L3_CONFIG = {
    "interfaces": [
        {"name": "eth1", "ip": "10.20.1.1/30", "zone": "trust"},
        {"name": "eth2", "ip": "10.20.2.1/30", "zone": "trust"},
    ],
    "virtual_routers": [{"name": "default", "interfaces": ["eth1", "eth2"]}],
    "routes": [
        {"destination": "10.30.1.0/24", "next_hop": "10.20.1.2", "interface": "eth1"},
        {"destination": "10.30.2.0/24", "next_hop": "10.20.2.2", "interface": "eth2"},
    ],
    "description": "Spine for the manual's spine-leaf sample",
}
# The config device's history (admin-health-config): v1, v2 changing the description
# and the VLAN, v3 restored from v1 (the restore route names it "Restored from v1").
CONFIG_AUTHOR = "admin1"
CONFIG_V1 = ("Baseline", {"hostname": "lab-edge-1", "vlan": 100, "description": "Lab edge router"})
CONFIG_V2 = (
    "Move to the test VLAN",
    {"hostname": "lab-edge-1", "vlan": 120, "description": "Lab edge router, test VLAN"},
)

GEAR_SECTIONS = [
    {
        "name": "Network",
        "fields": [
            {"key": "ip", "label": "IP Address", "type": "string", "required": True},
            {"key": "login", "label": "Login", "type": "string", "required": True},
            {"key": "password", "label": "Password", "type": "password", "required": True},
        ],
    }
]
PATCH_SECTIONS = GEAR_SECTIONS + [
    {
        "name": "Simulation",
        "fields": [
            {
                "key": FAIL_KNOB,
                "label": "Refused actions (mock driver)",
                "type": "string",
                "required": False,
            }
        ],
    }
]


def _by_name(items: list[dict], name: str) -> dict | None:
    return next((i for i in items if i.get("name") == name), None)


def _ensure_package_driver(client: httpx.Client, name: str, kind: str, package: str) -> str:
    """A checked-in driver package uploaded under `name`, looked up first."""
    found = _by_name(fetch_all_items(client, f"{BASE}/inventory/drivers"), name)
    if found is not None:
        if found.get("connection_type") != kind:
            raise ManualSeedRefused(
                f"a driver named {name!r} exists and is not a {kind} driver; seed-manual "
                "uses only a driver it uploaded, so rename or remove that driver"
            )
        print(f"  Exists driver: {name}")
        return found["id"]
    if not all(
        os.path.isfile(os.path.join(package, f)) for f in ("driver.py", "driver_metadata.json")
    ):
        raise ManualSeedRefused(f"the driver package {package} is not in this checkout")
    return get_or_create_driver(client, name, kind, zip_bytes=_make_driver_zip_from_dir(package))


def _ensure_template(client: httpx.Client, templates: list[dict], body: dict) -> str:
    """A device template looked up by name; created when absent. An existing one on
    another driver is refused, never changed; one on the sample's driver whose icon
    is null is given the body's icon (`inventory.fill_template_icon`)."""
    found = _by_name(templates, body["name"])
    if found is not None:
        if str(found.get("driver_id")) != str(body["driver_id"]):
            raise ManualSeedRefused(
                f"a template named {body['name']!r} exists on another driver; seed-manual "
                "uses only a template it created, so rename or remove that template"
            )
        print(f"  Exists template: {body['name']}")
        fill_template_icon(client, found, body.get("icon"))
        return found["id"]
    created = expect(client.post(f"{BASE}/inventory/templates", json=body), {201}).json()
    print(f"  Created template: {body['name']}")
    templates.append(created)
    return created["id"]


def _ensure_gear_device(
    client: httpx.Client,
    devices: list[dict],
    name: str,
    template_id: str,
    extra: dict,
    creator: str | None = None,
) -> dict:
    """A sample device looked up by name; created through `client` when absent. One
    that exists on another template, whose address, other sample fields, or poll
    interval differ from the sample's, or, when `creator` is given, whose
    `created_by_name` is not `creator`, is refused, never changed."""
    field_data = {"ip": extra.get("ip", "192.0.2.200"), "login": "admin", "password": "admin123"}
    field_data.update(extra.get("fields", {}))
    poll = extra.get("poll_interval_seconds")
    found = _by_name(devices, name)
    if found is not None:
        marked = {"ip": field_data["ip"], **extra.get("fields", {})}
        same_fields = all((found.get("field_data") or {}).get(k) == v for k, v in marked.items())
        if (
            str(found.get("template_id")) != str(template_id)
            or not same_fields
            or (poll is not None and found.get("poll_interval_seconds") != poll)
        ):
            raise ManualSeedRefused(
                f"the device {name!r} exists and is not the sample's (another template, "
                "field, or poll interval); seed-manual changes no device, so remove it and "
                "run again"
            )
        if creator is not None and found.get("created_by_name") != creator:
            raise ManualSeedRefused(
                f"the device {name!r} exists and was not created by {creator}, as the "
                "sample is; seed-manual changes no device, so remove it and run again"
            )
        print(f"  Exists device: {name}")
        return found
    body: dict = {
        "name": name,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "field_data": field_data,
    }
    if poll is not None:
        body["poll_interval_seconds"] = poll
    created = expect(client.post(f"{BASE}/inventory/devices", json=body), {201}).json()
    print(f"  Created device: {name}")
    devices.append(created)
    return created


def _template_id(templates: list[dict], name: str) -> str:
    found = _by_name(templates, name)
    if found is None:
        raise ManualSeedRefused(
            f"the stack is not seeded: it has no template {name!r}; run `make seed` first"
        )
    return found["id"]


def visible_devices(story: Story) -> list[dict]:
    """Every device the story's owner can see, read once per run."""
    return story.remember(
        "visible-devices",
        lambda: fetch_all_items(story.account(STORY_OWNER), f"{BASE}/inventory/devices"),
    )


def first_by_name(
    devices: list[dict], pattern: re.Pattern, count: int, what: str, exclude=()
) -> list[dict]:
    """The first `count` AVAILABLE physical devices whose names match, by name."""
    found = sorted(
        (
            d
            for d in devices
            if pattern.match(d.get("name") or "")
            and d.get("status") == "AVAILABLE"
            and d.get("topology_type", "PHYSICAL") == "PHYSICAL"
            and d["id"] not in exclude
        ),
        key=lambda d: d["name"],
    )[:count]
    if len(found) < count:
        raise ManualSeedRefused(
            f"{STORY_OWNER} can see {len(found)} AVAILABLE {what}(s) and the story needs "
            f"{count}; is the stack seeded, or are they all reserved?"
        )
    return found


def seed_sample_gear(story: Story) -> str:
    """The `sample-gear` piece; returns its summary line."""
    client = story.admin
    bravo = story.device_group_id(DEVICE_GROUP)
    l3_driver = _ensure_package_driver(client, L3_DRIVER_NAME, "Layer 3 Switch", L3_DRIVER_DIR)
    l1_driver = _ensure_package_driver(client, L1_DRIVER_NAME, "Layer 1 Switch", L1_DRIVER_DIR)
    templates = fetch_all_items(client, f"{BASE}/inventory/templates")
    dut_template = _template_id(templates, DUT_TEMPLATE_NAME)
    config_template = _template_id(templates, CONFIG_TEMPLATE_NAME)
    port_template = _template_id(templates, PORT_TEMPLATE_NAME)
    l3_template = _ensure_template(
        client,
        templates,
        {
            "name": L3_TEMPLATE_NAME,
            "template_type": "device",
            "description": "A simulated Layer 3 switch (the manual's sample gear)",
            "sections": GEAR_SECTIONS,
            "driver_id": l3_driver,
            "vendor": "Generic",
            "model": "L3-Switch-8",
            "icon": icon_for(LAYER_3_SWITCH),
        },
    )
    patch_template = _ensure_template(
        client,
        templates,
        {
            "name": PATCH_TEMPLATE_NAME,
            "template_type": "device",
            "description": "A simulated Layer 1 patch switch (the manual's sample gear)",
            "sections": PATCH_SECTIONS,
            "driver_id": l1_driver,
            "exclusive": False,
            "vendor": "Generic",
            "model": "L1-Patch-8",
            "icon": icon_for(LAYER_1_SWITCH),
        },
    )
    l2_driver = _ensure_package_driver(client, L2_DRIVER_NAME, "Layer 2 Switch", L2_DRIVER_DIR)
    access_template = _ensure_template(
        client,
        templates,
        {
            "name": ACCESS_TEMPLATE_NAME,
            "template_type": "device",
            "description": "A simulated Layer 2 access switch (the manual's sample gear)",
            "sections": GEAR_SECTIONS,
            "driver_id": l2_driver,
            "vendor": "Generic",
            "model": "L2-Switch-8",
            "icon": icon_for(SWITCH),
        },
    )

    devices = fetch_all_items(client, f"{BASE}/inventory/devices")
    l3 = _ensure_gear_device(client, devices, L3_SWITCH_NAME, l3_template, {"ip": "192.0.2.201"})
    patch = _ensure_gear_device(
        client,
        devices,
        PATCH_SWITCH_NAME,
        patch_template,
        {"ip": "192.0.2.202", "fields": {FAIL_KNOB: FAIL_ACTIONS}},
    )
    duts = [
        _ensure_gear_device(client, devices, name, dut_template, {"ip": f"192.0.2.{203 + i}"})
        for i, name in enumerate(DUT_NAMES)
    ]
    router = _ensure_gear_device(
        client,
        devices,
        CONFIG_DEVICE_NAME,
        config_template,
        {"ip": "192.0.2.210", "poll_interval_seconds": GEAR_POLL_SECONDS},
    )
    author = story.account(FIREWALL_AUTHOR)
    firewall = _ensure_gear_device(
        author, devices, FIREWALL_NAME, dut_template, {"ip": "192.0.2.205"}, FIREWALL_AUTHOR
    )
    access = [
        _ensure_gear_device(client, devices, name, access_template, {"ip": f"192.0.2.{211 + i}"})
        for i, name in enumerate(ACCESS_SWITCH_NAMES)
    ]
    gear = [l3, patch, *duts, router, firewall, *access]

    ports = 0
    for writer, device, (prefix, count) in [
        (client, l3, L3_SWITCH_PORTS),
        (client, patch, PATCH_PORTS),
        (client, duts[0], DUT_PORTS),
        (client, duts[1], DUT_PORTS),
        (author, firewall, DUT_PORTS),
        (client, access[0], ACCESS_PORTS),
        (client, access[1], ACCESS_PORTS),
    ]:
        ports += ensure_ports(writer, device["id"], port_template, [(prefix, count)])
    if ports:
        print(f"  Created {ports} port(s)")

    joined = _join_device_group(client, bravo, gear)
    if joined:
        print(f"  Added {joined} device(s) to {DEVICE_GROUP}")

    by_name = {d["name"]: d for d in gear}
    cables = [
        (client, by_name[dut]["id"], port, patch["id"], patch_port)
        for dut, port, patch_port in PATCH_CABLES
    ]
    cables += [
        (client, l3["id"], uplink, r["id"], UPLINK_ROUTER_PORT)
        for uplink, r in zip(L3_UPLINKS, uplink_routers(story, l3["id"]))
    ]
    cables.append((author, firewall["id"], FIREWALL_CABLE[0], patch["id"], FIREWALL_CABLE[1]))
    cables += [
        (client, access[0]["id"], port, access[1]["id"], port)
        for port in (EXCLUSIVE_TRUNK_PORT, SHARED_TRUNK_PORT)
    ]
    made = 0
    for writer, a, port_a, b, port_b in cables:
        outcome = ensure_connection(writer, a, port_a, b, port_b)
        if outcome == CABLE_CREATED:
            made += 1
        elif outcome != CABLE_EXISTED:
            raise ManualSeedRefused(
                f"the sample cable {port_a} to {port_b} was not made: {outcome}; seed-manual "
                "changes no cable it did not make"
            )
    if made:
        print(f"  Created {made} cable(s)")
    shared = _ensure_trunk_sharing(client, access)

    versions = _ensure_l3_config(client, l3["id"]) + _ensure_config_history(story, router["id"])
    return (
        f"{len(gear)} devices ({L3_SWITCH_NAME}, {PATCH_SWITCH_NAME} refusing "
        f"{FAIL_ACTIONS}, {len(duts)} DUTs, {CONFIG_DEVICE_NAME}, {FIREWALL_NAME} by "
        f"{FIREWALL_AUTHOR}, {len(access)} access switches), {len(cables)} cables, the "
        f"{SHARED_TRUNK_PORT} trunk {shared}, {versions} config version(s) written now"
    )


def _trunk(client: httpx.Client, access: list[dict], port: str) -> dict:
    """The listed cable from `port` of access switch 1 to `port` of access switch 2."""
    key = frozenset({(str(access[0]["id"]), port), (str(access[1]["id"]), port)})
    for listed in listed_connections(client, access[0]["id"]):
        if connection_key(listed) == key:
            return listed
    raise ManualSeedRefused(
        f"the sample trunk {port} between {ACCESS_SWITCH_NAMES[0]!r} and "
        f"{ACCESS_SWITCH_NAMES[1]!r} is not listed after it was made; run again"
    )


def _ensure_trunk_sharing(client: httpx.Client, access: list[dict]) -> str:
    """The sharing of the two trunks between the access switches: the SHARED_TRUNK_PORT
    trunk `shared`, the EXCLUSIVE_TRUNK_PORT trunk `exclusive`; returns "already shared"
    or "shared now".

    The exclusive trunk found shared is left as it is, with one WARNING line, and the
    run goes on: an admin's Share on the Connections page is an honest change, and a
    stop here would skip every later piece, the week-long bookings' renewal included.
    The shared one, found exclusive, is shared through the product's own two steps, the
    chain read (`GET /cabling/connections/{id}/sharing-chain`, TOPO-SHARE-9) and the
    change (`PATCH /cabling/connections/{id}` naming that chain, TOPO-SHARE-7), only when
    the read names exactly that one cable and calls it shareable: both of its ends are
    Layer 2 switches with a driver, so no other cable can join its chain (TOPO-SHARE-2);
    a read that does not is refused before the change. A trunk not listed is refused
    (`_trunk`). A refusal of the change (a wiring row on one of its ports, TOPO-SHARE-4)
    stops the run with the route and the status."""
    pair = f"{ACCESS_SWITCH_NAMES[0]!r} and {ACCESS_SWITCH_NAMES[1]!r}"
    kept = _trunk(client, access, EXCLUSIVE_TRUNK_PORT)
    if kept.get("sharing", "exclusive") != "exclusive":
        print(
            f"  WARNING: the sample trunk {EXCLUSIVE_TRUNK_PORT} between {pair} was found "
            "shared and is left as it is; the Connections figure "
            "(admin-equipment/connections-sharing) expects it exclusive"
        )
    trunk = _trunk(client, access, SHARED_TRUNK_PORT)
    if trunk.get("sharing") == "shared":
        print(f"  Exists shared trunk: {SHARED_TRUNK_PORT} between {pair}")
        return "already shared"
    url = f"{BASE}/cabling/connections/{trunk['id']}"
    chain = expect(client.get(f"{url}/sharing-chain"), {200}).json()
    if [str(c) for c in chain.get("connection_ids") or []] != [str(trunk["id"])] or (
        chain.get("shareable") is not True
    ):
        raise ManualSeedRefused(
            f"the sample trunk {SHARED_TRUNK_PORT} between {pair} cannot be shared on its "
            "own (cabling reads another cable into its chain, or calls it not shareable); "
            "seed-manual shares only that one cable, so check the two switches and run again"
        )
    expect(client.patch(url, json={"sharing": "shared", "connection_ids": [trunk["id"]]}), {200})
    print(f"  Shared the {SHARED_TRUNK_PORT} trunk between {pair}")
    return "shared now"


def uplink_routers(story: Story, l3_id: str) -> list[dict]:
    """The two routers the L3 switch's uplinks go to: the ones its listed cables
    already reach, by its port order, else the first two AVAILABLE Lab Bravo routers
    the story's owner can see, by name."""
    devices = {d["id"]: d for d in visible_devices(story)}
    listed = listed_connections(story.admin, l3_id)
    chosen = []
    for uplink in L3_UPLINKS:
        for c in listed:
            for mine, port, other in (
                ("device_a_id", "port_a", "device_b_id"),
                ("device_b_id", "port_b", "device_a_id"),
            ):
                if str(c[mine]) == str(l3_id) and c[port] == uplink and str(c[other]) in devices:
                    chosen.append(devices[str(c[other])])
    if len(chosen) == len(L3_UPLINKS):
        return chosen
    return first_by_name(list(devices.values()), ROUTER_PATTERN, len(L3_UPLINKS), "router")


def _config_versions(client: httpx.Client, device_id: str) -> list[dict]:
    url = f"{BASE}/inventory/devices/{device_id}/config-versions"
    return fetch_all_items(client, url)


def _ensure_l3_config(client: httpx.Client, l3_id: str) -> int:
    """The L3 switch's addressing, one config version found by its description."""
    if any(v.get("description") == L3_CONFIG_DESCRIPTION for v in _config_versions(client, l3_id)):
        return 0
    body = {"config": L3_CONFIG, "description": L3_CONFIG_DESCRIPTION}
    expect(client.post(f"{BASE}/inventory/devices/{l3_id}/config-versions", json=body), {201})
    print(f"  Created config version of {L3_SWITCH_NAME}: {L3_CONFIG_DESCRIPTION}")
    return 1


def _ensure_config_history(story: Story, device_id: str) -> int:
    """v1 and v2 found by their descriptions, v3 by its `restored_from_id` naming v1;
    each written as admin1 only when missing, in order."""
    client = story.account(CONFIG_AUTHOR)
    url = f"{BASE}/inventory/devices/{device_id}/config-versions"
    versions = _config_versions(client, device_id)
    written = 0
    found = {}
    for description, config in (CONFIG_V1, CONFIG_V2):
        match = [v for v in versions if v.get("description") == description]
        if match:
            found[description] = min(match, key=lambda v: v["version_number"])
            continue
        body = {"config": config, "description": description}
        found[description] = expect(client.post(url, json=body), {201}).json()
        print(f"  Created config version of {CONFIG_DEVICE_NAME}: {description}")
        written += 1
    v1 = found[CONFIG_V1[0]]
    if not any(str(v.get("restored_from_id")) == str(v1["id"]) for v in versions):
        expect(client.post(f"{url}/{v1['id']}/restore", json={}), {201})
        print(f"  Restored {CONFIG_DEVICE_NAME}'s config from v{v1['version_number']}")
        written += 1
    return written


# -- story-topologies: user2's five topologies (permanent) -----------------------------

TOPO_SPINE = "Spine-leaf"
TOPO_HA = "HA failover pair"
TOPO_VPC = "VPC peering"
TOPO_PATHS = "Path check"
TOPO_BACKBONE = "Backbone check"
STORY_TOPOLOGIES = (TOPO_SPINE, TOPO_HA, TOPO_VPC, TOPO_PATHS, TOPO_BACKBONE)
LB_PATTERN = re.compile(r"^[A-Z]+-LB - ")
SRV_PATTERN = re.compile(r"^[A-Z]+-SRV - ")
# The L3 switch's routing intent on the Spine-leaf canvas (the Routing panel): one
# route out of each uplink, each next hop inside its interface's subnet, each in the
# virtual router its interface is bound to (L3_CONFIG).
SPINE_ROUTES = [
    {
        "destination": "10.30.1.0/24",
        "next_hop": "10.20.1.2",
        "interface": "eth1",
        "virtual_router": "default",
    },
    {
        "destination": "10.30.2.0/24",
        "next_hop": "10.20.2.2",
        "interface": "eth2",
        "virtual_router": "default",
    },
]
# The lines of the two story canvases, by node: on Spine-leaf the L3 switch (0) to its
# two uplink routers (1, 2) at Layer 3, and each of those to one more router (3, 4);
# on HA failover pair the two load balancers (0, 1) at Layer 1 and Layer 2, with the
# two DUTs (2, 3) unlinked until the fork story joins them (`with_failover_edge`).
SPINE_LINKS = [(0, 1, "L3"), (0, 2, "L3"), (1, 3, "L1"), (2, 4, "L2")]
HA_LINKS = [(0, 1, "L1"), (0, 1, "L2")]
# On Path check the sample firewall (1) to sample DUT 1 (0), which the patch switch
# joins, and to the sample router (2), which no cable reaches: a line with a path and
# a line with none (the red and green line figure).
PATH_LINKS = [(0, 1, "L1"), (1, 2, "L2")]
# On Backbone check the sample firewall (0) beside access switch 1 (1), unlinked: the
# wiring dialog between them shows the switch's shared trunk port as backbone.
TOPOLOGY_DESCRIPTIONS = {
    TOPO_SPINE: "A spine switch with two routed leaves (the manual's sample)",
    TOPO_HA: "Two load balancers in an HA pair, two firewalls on the patch switch",
    TOPO_VPC: "One server for a VPC peering test",
    TOPO_PATHS: "A firewall with one line that has a path and one that has none",
    TOPO_BACKBONE: "A firewall beside an access switch whose eth8 trunk is shared",
}


# The story's mark on a topology: every node id of its canvas starts with it (the
# editor names the nodes it adds otherwise), the way FAILOVER_EDGE_ID marks the drill's
# link. A topology is the story's only when user2 owns it, its name is a story name,
# and its canvas has at least one node and every node carries the mark.
TOPOLOGY_MARK = "manual-sample-"


def provisional_name(name: str) -> str:
    """The name a story topology is created under; the canvas save renames it in the
    same request, so a run stopped between the two leaves a name no person types by
    accident, and the next run finishes that topology."""
    return f"{name} (manual sample, being made)"


def is_story_canvas(canvas: dict | None) -> bool:
    """True when the canvas has at least one node and every node id carries
    TOPOLOGY_MARK."""
    nodes = (canvas or {}).get("nodes") or []
    return bool(nodes) and all(str(n.get("id", "")).startswith(TOPOLOGY_MARK) for n in nodes)


def marked_canvas(canvas: dict) -> dict:
    """`canvas` with TOPOLOGY_MARK put before every node id (and every edge's ends)."""
    ids = {n["id"]: f"{TOPOLOGY_MARK}{n['id']}" for n in canvas.get("nodes") or []}
    nodes = [{**n, "id": ids[n["id"]]} for n in canvas.get("nodes") or []]
    edges = [
        {**e, "source": ids[e["source"]], "target": ids[e["target"]]}
        for e in canvas.get("edges") or []
    ]
    return {**canvas, "nodes": nodes, "edges": edges}


def _owner_topologies(story: Story) -> list[dict]:
    """The story owner's own topologies, oldest first, read once per run. Another
    account's topology is never named, whatever the listing's `owner` filter does."""

    def read() -> list[dict]:
        owner = story.user_id(STORY_OWNER)
        listing = fetch_all_items(
            story.account(STORY_OWNER), f"{BASE}/cabling/topologies", params={"owner": "mine"}
        )
        mine = [t for t in listing if str(t.get("created_by")) == owner]
        return sorted(mine, key=lambda t: (t.get("created_at") or "", str(t["id"])))

    return story.remember("owner-topologies", read)


def _topology_detail(story: Story, topology_id: str) -> dict:
    client = story.account(STORY_OWNER)
    return expect(client.get(f"{BASE}/cabling/topologies/{topology_id}"), {200}).json()


def own_topologies(story: Story) -> dict[str, dict]:
    """The story's topologies by name, each read with its canvas (the oldest of a name
    when there are several). Refused when the story owner holds a topology of a story
    name whose canvas does not carry the story's mark (`is_story_canvas`): the story
    books, edits, and builds on no topology it cannot prove it made."""
    found: dict[str, dict] = {}
    for t in _owner_topologies(story):
        if t["name"] not in STORY_TOPOLOGIES:
            continue
        detail = _topology_detail(story, t["id"])
        canvas = detail.get("canvas_data")
        if is_story_canvas(canvas):
            found.setdefault(t["name"], detail)
            continue
        nodes = (canvas or {}).get("nodes") or []
        if any(str(n.get("id", "")).startswith(TOPOLOGY_MARK) for n in nodes):
            raise ManualSeedRefused(
                f"{STORY_OWNER}'s topology {t['name']!r} has nodes with the story's "
                f"{TOPOLOGY_MARK!r} mark and a node without it, which the story never saves "
                "(an edit in the editor adds one); seed-manual books and builds only on a "
                "canvas that is wholly the story's, so rename or delete that topology and "
                "run again (the story-topologies piece makes it anew)"
            )
        raise ManualSeedRefused(
            f"{STORY_OWNER} has a topology {t['name']!r} the story did not make (its "
            f"canvas is empty or no node of it carries the {TOPOLOGY_MARK!r} mark); "
            "seed-manual books, edits, and builds on no topology it did not make, so "
            "rename or delete that topology and run again"
        )
    return found


def _gear(story: Story) -> dict[str, dict]:
    """The sample gear by name, read once per run as the superadmin (a non-admin's
    device listing holds Management devices only, INV-VIS-4, so user2's would miss
    the switches); refused when a piece of it is missing."""
    names = (
        L3_SWITCH_NAME,
        PATCH_SWITCH_NAME,
        *DUT_NAMES,
        FIREWALL_NAME,
        CONFIG_DEVICE_NAME,
        *ACCESS_SWITCH_NAMES,
    )

    def read() -> dict[str, dict]:
        listing = fetch_all_items(story.admin, f"{BASE}/inventory/devices")
        return {d["name"]: d for d in listing if d.get("name") in names}

    devices = story.remember("gear", read)
    missing = [n for n in names if n not in devices]
    if missing:
        raise ManualSeedRefused(
            f"the stack has no {', '.join(missing)}; run the sample-gear piece first"
        )
    return devices


def story_canvases(story: Story) -> dict[str, dict]:
    """The canvas each story topology gets when it has none: pure picks over the
    devices the owner can see (see `seed_story_topologies`)."""
    devices = _gear(story)
    l3 = devices[L3_SWITCH_NAME]
    leaves = uplink_routers(story, l3["id"])
    taken = {d["id"] for d in leaves}
    more = first_by_name(visible_devices(story), ROUTER_PATTERN, 2, "router", exclude=taken)
    pair = first_by_name(visible_devices(story), LB_PATTERN, 2, "load balancer")
    server = first_by_name(visible_devices(story), SRV_PATTERN, 1, "server")
    lookup = {d["id"]: d for d in [*visible_devices(story), *devices.values()]}
    spine = build_canvas(
        [l3["id"], leaves[0]["id"], leaves[1]["id"], more[0]["id"], more[1]["id"]],
        SPINE_LINKS,
        lookup,
    )
    spine["nodes"][0]["data"]["l3"] = {"routes": SPINE_ROUTES}
    duts = [devices[n]["id"] for n in DUT_NAMES]
    ha = build_canvas([pair[0]["id"], pair[1]["id"], *duts], HA_LINKS, lookup)
    vpc = build_canvas([server[0]["id"]], [], lookup)
    paths = build_canvas(
        [duts[0], devices[FIREWALL_NAME]["id"], devices[CONFIG_DEVICE_NAME]["id"]],
        PATH_LINKS,
        lookup,
    )
    backbone = build_canvas(
        [devices[FIREWALL_NAME]["id"], devices[ACCESS_SWITCH_NAMES[0]]["id"]], [], lookup
    )
    made = (
        (TOPO_SPINE, spine),
        (TOPO_HA, ha),
        (TOPO_VPC, vpc),
        (TOPO_PATHS, paths),
        (TOPO_BACKBONE, backbone),
    )
    return {name: marked_canvas(c) for name, c in made}


def canvas_device_ids(canvas: dict | None) -> list[str]:
    """The device ids a canvas's nodes name, in node order, each once."""
    ids: list[str] = []
    for node in (canvas or {}).get("nodes") or []:
        device = ((node.get("data") or {}).get("device") or {}).get("id")
        if device and device not in ids:
            ids.append(str(device))
    return ids


def seed_story_topologies(story: Story) -> str:
    """The `story-topologies` piece; returns its summary line.

    Each of the five is found among user2's own topologies by its name and the
    story's mark (`own_topologies`, which refuses an unmarked one of a story name).
    One that is missing is created as user2 under its provisional name and then given
    its marked canvas and its real name in one save; a topology of the provisional
    name with no canvas, which a stopped run left, is finished the same way. A found
    one is never saved again, and its canvas must hold the story's devices
    (`story_canvas_refusal`)."""
    client = story.account(STORY_OWNER)
    found = own_topologies(story)
    canvases: dict[str, dict] | None = None
    created = filled = 0
    for name in STORY_TOPOLOGIES:
        if name in found:
            print(f"  Exists topology: {name}")
            story_canvas_refusal(story, name, found[name])
            continue
        topology = None
        for t in _owner_topologies(story):
            if t["name"] == provisional_name(name):
                detail = _topology_detail(story, t["id"])
                if not (detail.get("canvas_data") or {}).get("nodes"):
                    topology = detail
                    print(f"  Finishing topology: {name} (a stopped run's)")
                    break
        if topology is None:
            body = {"name": provisional_name(name)}
            topology = expect(client.post(f"{BASE}/cabling/topologies", json=body), {201}).json()
            print(f"  Created topology: {name}")
            created += 1
        canvases = canvases or story_canvases(story)
        body = {
            "name": name,
            "canvas_data": canvases[name],
            "description": TOPOLOGY_DESCRIPTIONS[name],
            "expected_revision": topology["revision"],
        }
        url = f"{BASE}/cabling/topologies/{topology['id']}"
        found[name] = expect(client.put(url, json=body), {200}).json()
        print(f"  Saved the canvas of {name}")
        filled += 1
    story._cache["topologies"] = found
    return (
        f"{len(STORY_TOPOLOGIES)} topologies for {STORY_OWNER}, {created} created, "
        f"{filled} canvases saved"
    )


def story_canvas_refusal(story: Story, name: str, topology: dict) -> None:
    """Refuse a marked story topology whose canvas lacks a device the story books on
    it: both sample DUTs on "HA failover pair", the sample L3 switch on "Spine-leaf",
    sample DUT 1, the sample firewall, and the sample router on "Path check";
    and a "VPC peering" whose canvas is not one node naming a server user2 can see (a
    clone of another story topology carries the mark too)."""
    if name == TOPO_VPC:
        servers = {
            str(d["id"]) for d in visible_devices(story) if SRV_PATTERN.match(d.get("name", ""))
        }
        ids = canvas_device_ids(topology.get("canvas_data"))
        nodes = (topology.get("canvas_data") or {}).get("nodes") or []
        if len(nodes) != 1 or len(ids) != 1 or ids[0] not in servers:
            raise ManualSeedRefused(
                f"{STORY_OWNER}'s topology {name!r} carries the story's mark but its canvas "
                "is not one node naming a server (a clone of another story topology carries "
                "the mark too); seed-manual books a story topology only while its canvas is "
                "the story's, so delete that topology and run again (the story-topologies "
                "piece makes it anew)"
            )
        return
    gear = _gear(story)
    needs = {
        TOPO_HA: DUT_NAMES,
        TOPO_SPINE: (L3_SWITCH_NAME,),
        TOPO_PATHS: (DUT_NAMES[0], FIREWALL_NAME, CONFIG_DEVICE_NAME),
    }.get(name, ())
    present = set(canvas_device_ids(topology.get("canvas_data")))
    missing = [n for n in needs if str(gear[n]["id"]) not in present]
    if missing:
        raise ManualSeedRefused(
            f"{STORY_OWNER}'s topology {name!r} carries the story's mark but its canvas has "
            f"no node for {' and '.join(missing)}; seed-manual books a story topology only "
            "while its canvas is the story's, so delete that topology and run again (the "
            "story-topologies piece makes it anew)"
        )


def story_topology(story: Story, name: str) -> dict:
    """One of the story's topologies with its canvas, checked before any booking:
    refused when the story owner has none of that name, or when its canvas lacks a
    device the story books on it."""
    found = story.remember("topologies", lambda: own_topologies(story)).get(name)
    if found is None:
        raise ManualSeedRefused(
            f"{STORY_OWNER} has no topology {name!r}; run the story-topologies piece first"
        )
    story_canvas_refusal(story, name, found)
    return found


# -- bookings shared by fork-story and reservation-variety -----------------------------


def book(story: Story, owner: str, body: dict, what: str, *, wait_active: bool = True) -> dict:
    """Book as `owner`; a refusal is worded by its status (`booking_refusal`). With
    `wait_active`, polls until the row is ACTIVE (`_wait_for_active`)."""
    client = story.account(owner)
    response = client.post(f"{BASE}/reservations/", json=body)
    try:
        created = expect(response, {201}).json()
    except SeedRequestError as exc:
        raise ManualSeedRefused(booking_refusal(exc, response, body, what)) from None
    print(f"  Booked reservation {_short(created)} for {owner} ({created['status']})")
    return _wait_for_active(story, client, created) if wait_active else created


RELEASE_WHY = f"ends within {REUSE_MIN_REMAINING.days} day"
CANCEL_WHY = "left {status} by an earlier run"


def apply_week(
    story: Story,
    owner: str,
    plan: Plan,
    release_why: str = RELEASE_WHY,
    cancel_why: str = CANCEL_WHY,
) -> list[dict]:
    """End what a plan ends, as `owner`: release its ACTIVE rows, cancel its pending
    ones, each with a printed line saying why (`cancel_why` may name `{status}`).
    Returns the ended rows."""
    client = story.account(owner)
    ended = []
    for r in plan.release:
        expect(client.put(f"{BASE}/reservations/{r['id']}/release"), {200})
        print(f"  Released reservation {_short(r)} ({release_why})")
        ended.append(r)
    for r in plan.cancel:
        expect(client.delete(f"{BASE}/reservations/{r['id']}"), {204})
        print(f"  Cancelled reservation {_short(r)} ({cancel_why.format(status=r['status'])})")
        ended.append(r)
    return ended


def own_reservations(story: Story, owner: str) -> list[dict]:
    return fetch_all_items(story.account(owner), f"{BASE}/reservations/")


def window(now: datetime, days: float = WINDOW.days, start_in: timedelta = timedelta(0)):
    start = now + start_in
    return start.isoformat(), (start + timedelta(days=days)).isoformat()


# -- fork-story: a live-edited booking of "HA failover pair" (7 days) -------------------

FORK_PURPOSE = "Failover drill on the HA pair"
FORK_CATEGORY = "qa_regression"
# The link the drill adds between the two firewalls; its only path runs through the
# sample patch switch, whose driver refuses the cross-connect, so its wiring row FAILS.
FAILOVER_EDGE_ID = "manual-sample-failover-link"
WIRING_WAIT_SECONDS = 120


def is_fork_marked(row: dict, owner_id: str, topology_id: str) -> bool:
    """The fork-story marker: the owner, the exact purpose, and the HA topology."""
    return (
        str(row.get("user_id")) == str(owner_id)
        and row.get("purpose") == FORK_PURPOSE
        and str(row.get("topology_id")) == str(topology_id)
    )


def with_failover_edge(canvas: dict, dut_ids: list[str]) -> dict:
    """`canvas` plus the drill's L1 link between the two sample DUTs' nodes, in
    the editor's shape (`layer_edge`); refused when either node is missing. An
    existing edge of that id is replaced."""
    nodes = {
        str(((n.get("data") or {}).get("device") or {}).get("id")): n
        for n in canvas.get("nodes") or []
    }
    if not all(d in nodes for d in dut_ids):
        raise ManualSeedRefused(
            f"the fork's canvas has no node for {DUT_NAMES[0]} and {DUT_NAMES[1]}; the "
            f"{TOPO_HA!r} topology is not the story's"
        )
    edges = [e for e in canvas.get("edges") or [] if e.get("id") != FAILOVER_EDGE_ID]
    edges.append(layer_edge(FAILOVER_EDGE_ID, nodes[dut_ids[0]], nodes[dut_ids[1]], "L1"))
    return {**canvas, "edges": edges}


def fork_steps(fork: dict) -> list[str] | None:
    """The steps a fork still needs, or None when its history is not a prefix of the
    story's. The story: v1 is the activation snapshot; v2 adds the failover link;
    v3 is v1 restored with the link added again (so v3 carries the restore chip and
    the link's FAILED row stays); then v2 is restored onto the draft and left unsaved."""
    versions = sorted(fork.get("versions") or [], key=lambda v: v["version_number"])
    marker = fork.get("draft_restored_from_id")
    if not versions:
        return None
    if len(versions) == 1:
        return ["save-v2", "restore-v1", "save-v3", "restore-v2"]
    v1 = versions[0]
    if len(versions) == 2:
        if versions[1].get("restored_from_id"):
            return None
        if str(marker) == str(v1["id"]):
            return ["save-v3", "restore-v2"]
        return ["restore-v1", "save-v3", "restore-v2"]
    if len(versions) == 3 and str(versions[2].get("restored_from_id")) == str(v1["id"]):
        return [] if str(marker) == str(versions[1]["id"]) else ["restore-v2"]
    return None


def seed_fork_story(story: Story) -> str:
    """The `fork-story` piece; returns its summary line."""
    client = story.account(STORY_OWNER)
    owner_id = story.user_id(STORY_OWNER)
    topology = story_topology(story, TOPO_HA)
    marked = [
        r
        for r in own_reservations(story, STORY_OWNER)
        if is_fork_marked(r, owner_id, topology["id"])
    ]
    now = story.clock()
    plan = plan_week(marked, now)
    ended = apply_week(story, STORY_OWNER, plan)
    reservation = plan.reuse
    fork = None
    if reservation is not None:
        fork = _fork(client, reservation)
        if fork_steps(fork) is None:
            expect(client.put(f"{BASE}/reservations/{reservation['id']}/release"), {200})
            print(
                f"  Released reservation {_short(reservation)} (its fork history is not the "
                "story's)"
            )
            ended.append(reservation)
            reservation = fork = None
        else:
            ends = reservation["end_time"]
            print(f"  Reusing reservation {_short(reservation)} (ACTIVE, ends {ends})")
    if reservation is None:
        start, end = window(now)
        body = {
            "device_ids": canvas_device_ids(topology["canvas_data"]),
            "topology_id": topology["id"],
            "purpose": FORK_PURPOSE,
            "purpose_category": FORK_CATEGORY,
            "start_time": start,
            "end_time": end,
        }
        reservation = book(story, STORY_OWNER, body, "the live-editing sample")
        fork = _fork(client, reservation)
        if fork_steps(fork) is None:
            raise ManualSeedRefused(
                f"reservation {_short(reservation)}'s new fork holds "
                f"{len(fork.get('versions') or [])} version(s), not the one activation "
                "snapshot the story starts from"
            )
    steps = fork_steps(fork) or []
    dut_ids = [_gear(story)[name]["id"] for name in DUT_NAMES]
    _apply_fork_steps(client, reservation, fork, steps, dut_ids)
    wiring = _wait_for_failed_hop(story, client, reservation)
    word = (
        "reused"
        if plan.reuse is not None and reservation is plan.reuse
        else ("replaced" if ended else "created")
    )
    return (
        f"{word} reservation {_short(reservation)} for {STORY_OWNER} on {TOPO_HA!r}: "
        f"{len(steps)} fork step(s) now, wiring {wiring}"
    )


def _fork(client: httpx.Client, reservation: dict) -> dict:
    return expect(client.get(f"{BASE}/reservations/{reservation['id']}/fork"), {200}).json()


def _apply_fork_steps(
    client: httpx.Client, reservation: dict, fork: dict, steps: list[str], dut_ids: list[str]
) -> None:
    """Run the story's remaining fork steps in order: a save sends v1's canvas plus
    the failover link; a restore names v1 or v2."""
    url = f"{BASE}/reservations/{reservation['id']}/fork"
    versions = sorted(fork.get("versions") or [], key=_version_number)
    for step in steps:
        if step in ("save-v2", "save-v3"):
            base = expect(client.get(f"{url}/versions/{versions[0]['id']}"), {200}).json()
            canvas = with_failover_edge(base.get("canvas_data") or {}, dut_ids)
            saved = expect(client.post(f"{url}/save", json={"canvas_data": canvas}), {200})
            print(f"  Saved fork version {saved.json()['version_number']}")
            versions = sorted(_fork(client, reservation)["versions"], key=_version_number)
        else:
            target = versions[0] if step == "restore-v1" else versions[1]
            expect(client.post(f"{url}/versions/{target['id']}/restore"), {200})
            print(f"  Restored fork version {target['version_number']} onto the draft")


def _version_number(version: dict) -> int:
    return version["version_number"]


def wiring_story_state(status: dict, patch_id: str) -> str | None:
    """None when the wiring holds the story's rows (an ACTIVE L1 row, an ACTIVE L2
    row, and a FAILED L1 row on the sample patch switch), else what is missing."""
    rows = status.get("connections") or []

    def has(layer: str, state: str, on_patch: bool | None = None) -> bool:
        return any(
            str(r.get("layer")).upper() == layer
            and r.get("status") == state
            and (on_patch is None or (str(r.get("switch_device_id")) == str(patch_id)) == on_patch)
            for r in rows
        )

    missing = [
        what
        for what, present in (
            ("an ACTIVE L1 row", has("L1", "ACTIVE", on_patch=False)),
            ("an ACTIVE L2 row", has("L2", "ACTIVE")),
            (f"a FAILED L1 row on {PATCH_SWITCH_NAME}", has("L1", "FAILED", on_patch=True)),
        )
        if not present
    ]
    return ", ".join(missing) if missing else None


def _wait_for_failed_hop(story: Story, client: httpx.Client, reservation: dict) -> str:
    """Poll the reservation's wiring until it holds the story's rows
    (`wiring_story_state`); refused when it does not within WIRING_WAIT_SECONDS."""
    patch_id = _gear(story)[PATCH_SWITCH_NAME]["id"]
    url = f"{BASE}/reservations/{reservation['id']}/wiring-status"
    waited = 0.0
    while True:
        status = expect(client.get(url), {200}).json()
        missing = wiring_story_state(status, patch_id)
        if missing is None:
            rows = status.get("connections") or []
            return f"{len(rows)} rows, the failover link FAILED"
        if waited >= WIRING_WAIT_SECONDS:
            raise ManualSeedRefused(
                f"reservation {_short(reservation)}'s wiring still lacks {missing} after "
                f"{WIRING_WAIT_SECONDS} s (see the execution service's log)"
            )
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS


# -- reservation-variety: a finished, a future, and another owner's booking ------------

SPINE_PURPOSE = "Spine-leaf bring-up"
SPINE_CATEGORY = "feature_development"
PENDING_PURPOSE = "Firmware upgrade rehearsal"
PENDING_CATEGORY = "qa_regression"
PENDING_START_IN = timedelta(days=3)
PENDING_DAYS = 1
PENDING_MIN_LEAD = timedelta(days=1)
PEER_OWNER = "user5"
PEER_PURPOSE = "Throughput baseline of the storage pair, run 3"
PEER_CATEGORY = "performance_benchmark"
STG_PATTERN = re.compile(r"^[A-Z]+-STG - ")
ENDED = ("COMPLETED", "CANCELLED", "FAILED")


def is_topology_marked(row: dict, owner_id: str, purpose: str, topology_id: str | None) -> bool:
    """A booking piece's marker: the owner, the exact purpose, and the topology it was
    booked from (None for a booking of bare devices)."""
    booked_from = row.get("topology_id")
    return (
        str(row.get("user_id")) == str(owner_id)
        and row.get("purpose") == purpose
        and (str(booked_from) if booked_from else None)
        == (str(topology_id) if topology_id else None)
    )


def plan_finished(marked: list[dict]) -> tuple[dict | None, list[dict]]:
    """The finished booking's rule: (the newest-start COMPLETED row to keep, or None;
    the live rows to end). A live ACTIVE row with no COMPLETED one is a stopped run's,
    and releasing it finishes the booking."""
    done = sorted(
        (r for r in marked if r.get("status") == "COMPLETED"),
        key=lambda r: (parse_time(r["start_time"]), str(r["id"])),
        reverse=True,
    )
    live = [r for r in marked if r.get("status") in LIVE]
    return (done[0] if done else None), live


FINISH_WHY = "a booking an earlier run left live"


def end_all(live: list[dict]) -> Plan:
    """A plan that keeps nothing and ends every live row: release ACTIVE, cancel the rest."""
    return Plan(
        reuse=None,
        release=tuple(r for r in live if r["status"] == "ACTIVE"),
        cancel=tuple(r for r in live if r["status"] != "ACTIVE"),
    )


def plan_future(marked: list[dict], now: datetime) -> Plan:
    """The future booking's rule: keep the newest-start PENDING row that starts at
    least PENDING_MIN_LEAD from now; cancel every other PENDING one; release an ACTIVE
    one (it has started); leave ended ones alone."""
    usable = sorted(
        (
            r
            for r in marked
            if r.get("status") == "PENDING"
            and parse_time(r["start_time"]) - now >= PENDING_MIN_LEAD
        ),
        key=lambda r: (parse_time(r["start_time"]), str(r["id"])),
        reverse=True,
    )
    reuse = usable[0] if usable else None
    others = [r for r in marked if r.get("status") in LIVE and r is not reuse]
    return Plan(
        reuse=reuse,
        release=tuple(r for r in others if r["status"] == "ACTIVE"),
        cancel=tuple(r for r in others if r["status"] != "ACTIVE"),
    )


def seed_reservation_variety(story: Story) -> str:
    """The `reservation-variety` piece; returns its summary line."""
    return "; ".join((_finished_booking(story), _future_booking(story), _peer_booking(story)))


def _finished_booking(story: Story) -> str:
    """(a) user2 books Spine-leaf, waits for ACTIVE and its first wiring pass, and
    releases it: a COMPLETED booking with an as-built record, made once."""
    client = story.account(STORY_OWNER)
    topology = story_topology(story, TOPO_SPINE)
    owner_id = story.user_id(STORY_OWNER)
    marked = [
        r
        for r in own_reservations(story, STORY_OWNER)
        if is_topology_marked(r, owner_id, SPINE_PURPOSE, topology["id"])
    ]
    keep, live = plan_finished(marked)
    if keep is not None:
        apply_week(story, STORY_OWNER, end_all(live), release_why=FINISH_WHY)
        return f"finished booking {_short(keep)} on {TOPO_SPINE!r} kept (COMPLETED)"
    # A stopped run's ACTIVE booking (the newest start) is finished below; any other
    # live one is ended now.
    active = sorted(
        (r for r in live if r["status"] == "ACTIVE"),
        key=lambda r: (parse_time(r["start_time"]), str(r["id"])),
        reverse=True,
    )
    rest = [r for r in live if not active or r is not active[0]]
    apply_week(story, STORY_OWNER, end_all(rest), release_why=FINISH_WHY)
    if active:
        reservation = active[0]
    else:
        start, end = window(story.clock())
        body = {
            "device_ids": canvas_device_ids(topology["canvas_data"]),
            "topology_id": topology["id"],
            "purpose": SPINE_PURPOSE,
            "purpose_category": SPINE_CATEGORY,
            "start_time": start,
            "end_time": end,
        }
        reservation = book(story, STORY_OWNER, body, "the finished sample")
    _fork(client, reservation)
    _wait_for_wiring_pass(story, client, reservation)
    released = expect(client.put(f"{BASE}/reservations/{reservation['id']}/release"), {200})
    print(f"  Released reservation {_short(reservation)} ({released.json()['status']})")
    return f"finished booking {_short(reservation)} on {TOPO_SPINE!r} made (COMPLETED)"


def _wait_for_wiring_pass(story: Story, client: httpx.Client, reservation: dict) -> None:
    """Poll until execution has applied a fork version of the reservation (its
    activation's wiring), so the release tears down settled wiring; refused when it
    has not within WIRING_WAIT_SECONDS."""
    url = f"{BASE}/reservations/{reservation['id']}/wiring-status"
    waited = 0.0
    while expect(client.get(url), {200}).json().get("last_applied_fork_version") is None:
        if waited >= WIRING_WAIT_SECONDS:
            raise ManualSeedRefused(
                f"reservation {_short(reservation)}'s wiring was not applied within "
                f"{WIRING_WAIT_SECONDS} s (see the execution service's log); the next run "
                "releases it"
            )
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS


def _future_booking(story: Story) -> str:
    """(b) user2's PENDING booking of VPC peering, three days out for one day."""
    topology = story_topology(story, TOPO_VPC)
    owner_id = story.user_id(STORY_OWNER)
    marked = [
        r
        for r in own_reservations(story, STORY_OWNER)
        if is_topology_marked(r, owner_id, PENDING_PURPOSE, topology["id"])
    ]
    now = story.clock()
    plan = plan_future(marked, now)
    ended = apply_week(
        story,
        STORY_OWNER,
        plan,
        release_why="it has started",
        cancel_why=f"it starts within {PENDING_MIN_LEAD.days} day",
    )
    if plan.reuse is not None:
        reservation, word = plan.reuse, "kept"
    else:
        start, end = window(now, PENDING_DAYS, PENDING_START_IN)
        body = {
            "device_ids": canvas_device_ids(topology["canvas_data"]),
            "topology_id": topology["id"],
            "purpose": PENDING_PURPOSE,
            "purpose_category": PENDING_CATEGORY,
            "start_time": start,
            "end_time": end,
        }
        reservation = book(story, STORY_OWNER, body, "the future sample", wait_active=False)
        word = "replaced" if ended else "made"
    story._cache["future-booking"] = reservation
    status, starts = reservation["status"], reservation["start_time"]
    return f"future booking {_short(reservation)} {word} ({status}, starts {starts})"


def _peer_booking(story: Story) -> str:
    """(c) user5's ACTIVE week-long booking of two Lab Bravo storage devices, with the
    reservation-detail time rule."""
    owner_id = story.user_id(PEER_OWNER)
    marked = [
        r
        for r in own_reservations(story, PEER_OWNER)
        if is_topology_marked(r, owner_id, PEER_PURPOSE, None)
    ]
    now = story.clock()
    plan = plan_week(marked, now)
    ended = apply_week(story, PEER_OWNER, plan)
    if plan.reuse is not None:
        reservation, word = plan.reuse, "kept"
    else:
        start, end = window(now)
        devices = first_by_name(visible_devices(story), STG_PATTERN, 2, "storage device")
        body = {
            "device_ids": [d["id"] for d in devices],
            "purpose": PEER_PURPOSE,
            "purpose_category": PEER_CATEGORY,
            "start_time": start,
            "end_time": end,
        }
        reservation = book(story, PEER_OWNER, body, "the other owner's sample")
        word = "replaced" if ended else "made"
    ends = reservation["end_time"]
    return f"{PEER_OWNER}'s booking {_short(reservation)} {word} (ACTIVE, ends {ends})"


# -- purpose-queue: three finished bookings waiting in Purpose Review --------------------

QUEUE_REVIEWER = "admin1"
# (owner, purpose, owner's category or None). On the AI mock a purpose that names a
# category key is suggested that category (infra/ai-mock/ai_mock.py), so the three
# suggest two categories, and the third's owner category disagrees with its suggestion.
QUEUE_BOOKINGS = (
    ("user8", "Nightly qa_regression pass on the 9.4 firmware", None),
    ("user11", "Line-rate performance_benchmark of the new optics", None),
    ("user8", "Retest for a customer, qa_regression of ticket 4411", "support_case_replication"),
)
QUEUE_DAYS = 1 / 24


def _story_marked_rows(story: Story) -> list[dict]:
    """Every reservation another piece's marker names, from its owner's listing."""
    template_id = story.remember("client-vm", lambda: _find_client_vm(story))
    topologies = story.remember("topologies", lambda: own_topologies(story))
    user2 = story.user_id(STORY_OWNER)
    rows = []
    for r in own_reservations(story, STORY_OWNER):
        if template_id is not None and is_marked(r, user2, template_id):
            rows.append(r)
            continue
        for purpose, name in (
            (FORK_PURPOSE, TOPO_HA),
            (SPINE_PURPOSE, TOPO_SPINE),
            (PENDING_PURPOSE, TOPO_VPC),
        ):
            topology = topologies.get(name)
            if topology is not None and is_topology_marked(r, user2, purpose, topology["id"]):
                rows.append(r)
                break
    peer = story.user_id(PEER_OWNER)
    rows += [
        r
        for r in own_reservations(story, PEER_OWNER)
        if is_topology_marked(r, peer, PEER_PURPOSE, None)
    ]
    for booking in TRUNK_BOOKINGS:
        topology_id = _trunk_topology_id(story, booking)
        if topology_id is None:
            continue
        owner = story.user_id(booking.owner)
        rows += [
            r
            for r in own_reservations(story, booking.owner)
            if is_topology_marked(r, owner, booking.purpose, topology_id)
        ]
    return rows


def _find_client_vm(story: Story) -> str | None:
    """The sample `client-vm` template's id, read only (None when absent)."""
    listing = fetch_all_items(story.admin, f"{BASE}/inventory/templates")
    hypervisors = fetch_all_items(story.admin, f"{BASE}/inventory/hypervisors")
    hv = _by_name(hypervisors, HYPERVISOR_NAME)
    found = _by_name(listing, DYNAMIC_TEMPLATE_NAME)
    if found is None or hv is None or str(found.get("hypervisor_id")) != str(hv["id"]):
        return None
    return found["id"]


def seed_purpose_queue(story: Story) -> str:
    """The `purpose-queue` piece; returns its summary line.

    Per queue booking: of its marked rows a reviewer has not dismissed, the newest
    COMPLETED one is kept and every live one ended; with none kept, a new one is
    booked and released. Then admin1 classifies, where needed, and dismisses every
    other ended row of the queue's markers (the leftovers of a stopped run) and every
    ended row another piece's marker names, so a rerun after a run stopped anywhere
    leaves the three kept rows as the story's only rows waiting in Purpose Review."""
    client = story.account(QUEUE_REVIEWER)
    queue_ids = set()
    made = 0
    for owner, purpose, category in QUEUE_BOOKINGS:
        mine = _queue_rows(story, owner, purpose)
        # A row a reviewer dismissed has left the queue; a new one takes its place.
        keep, live = plan_finished(
            [r for r in mine if not r.get("purpose_suggestion_dismissed_at")]
        )
        apply_week(story, owner, end_all(live), release_why=FINISH_WHY)
        if keep is None:
            keep = _book_and_release(story, owner, purpose, category)
            made += 1
        queue_ids.add(str(keep["id"]))
        _classify(client, keep)
    leftovers = [
        r
        for owner, purpose, _category in QUEUE_BOOKINGS
        for r in _queue_rows(story, owner, purpose)
        if str(r["id"]) not in queue_ids
    ]
    dismissed = 0
    for row in [*leftovers, *_story_marked_rows(story)]:
        if row.get("status") not in ENDED or row.get("purpose_suggestion_dismissed_at"):
            continue
        suggested = row.get("purpose_suggestion") or _classify(client, row, off_is_none=True)
        if suggested:
            url = f"{BASE}/reservations/admin/purpose-review/{row['id']}/dismiss"
            expect(client.post(url), {200})
            print(f"  Dismissed the suggestion on reservation {_short(row)} ({row['purpose']})")
            dismissed += 1
    return (
        f"{len(queue_ids)} finished bookings in the queue ({made} made now), "
        f"{dismissed} other suggestion(s) of the story dismissed"
    )


def _queue_rows(story: Story, owner: str, purpose: str) -> list[dict]:
    """The owner's rows the queue marker names: the owner, the exact purpose, no topology."""
    owner_id = story.user_id(owner)
    return [
        r for r in own_reservations(story, owner) if is_topology_marked(r, owner_id, purpose, None)
    ]


def _book_and_release(story: Story, owner: str, purpose: str, category: str | None) -> dict:
    devices = first_by_name(visible_devices(story), SRV_PATTERN, 1, "server", exclude=_held(story))
    start, end = window(story.clock(), QUEUE_DAYS)
    body = {
        "device_ids": [devices[0]["id"]],
        "purpose": purpose,
        "start_time": start,
        "end_time": end,
    }
    if category:
        body["purpose_category"] = category
    reservation = book(story, owner, body, "a Purpose Review sample")
    client = story.account(owner)
    done = expect(client.put(f"{BASE}/reservations/{reservation['id']}/release"), {200}).json()
    print(f"  Released reservation {_short(reservation)} ({done['status']})")
    return done


def _held(story: Story) -> set[str]:
    """The devices the story's VPC peering topology books, kept out of the queue's picks."""
    topology = story.remember("topologies", lambda: own_topologies(story)).get(TOPO_VPC)
    return set(canvas_device_ids((topology or {}).get("canvas_data")))


def _classify(client: httpx.Client, row: dict, *, off_is_none: bool = False) -> dict | None:
    """Ask for a suggestion now when the row has none; the suggestion, or None. A 409
    `already_suggested` means the sweep classified it first, which is as good; a 409
    `not_eligible` (the stack did not queue the row for classification when it ended)
    and any other 409 are refused, each in its own words. With `off_is_none` (another
    piece's ended row, which only needs dismissing if it waits in Purpose Review), a 503
    `purpose_classification_disabled` is None: on a stack with classification off no
    suggestion comes, so nothing waits; any other failure fails the run as before."""
    if row.get("purpose_suggestion"):
        return row["purpose_suggestion"]
    url = f"{BASE}/reservations/admin/purpose-review/{row['id']}/classify"
    response = client.post(url)
    try:
        expect(response, {200, 409})
    except SeedRequestError:
        if off_is_none and response.status_code == 503 and _conflict_error(response) == OFF:
            return None
        raise
    if response.status_code == 409:
        code = _conflict_error(response)
        if code == "already_suggested":
            return {"already": True}
        if code == "not_eligible":
            raise ManualSeedRefused(
                f"reservation {_short(row)} ({row['purpose']}) is not eligible for "
                "classification: the stack did not queue it when it ended; is the stack's "
                "purpose classification on? (GET /ai/status)"
            )
        raise ManualSeedRefused(
            f"classifying reservation {_short(row)}'s purpose answered 409; see the "
            "reservations service's log"
        )
    answer = response.json()
    if answer.get("outcome") != "ok":
        raise ManualSeedRefused(
            f"classifying reservation {_short(row)}'s purpose answered "
            f"{answer.get('outcome')!r}; is the stack's AI classifier on? (GET /ai/status)"
        )
    print(f"  Classified reservation {_short(row)} ({row['purpose']})")
    return answer.get("purpose_suggestion")


# The classify route's 503 detail while the stack's purpose classification is off.
OFF = "purpose_classification_disabled"


def _conflict_error(response: httpx.Response) -> str | None:
    """The `detail.error` code of a 409 (or of the classify route's 503), or None when
    it has none."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail.get("error") if isinstance(detail, dict) else None


# -- notifications: user2's bell and its settings ---------------------------------------

HEALTH_EVENT = "device.health_transition"
EXTENSION = timedelta(hours=2)


def seed_notifications(story: Story) -> str:
    """The `notifications` piece; returns its summary line."""
    client = story.account(STORY_OWNER)
    done = []
    future = story._cache.get("future-booking") or _find_future(story)
    if future is not None:
        start, end = parse_time(future["start_time"]), parse_time(future["end_time"])
        if end - start == timedelta(days=PENDING_DAYS):
            body = {"end_time": (end + EXTENSION).isoformat()}
            expect(client.patch(f"{BASE}/reservations/{future['id']}", json=body), {200})
            print(f"  Extended reservation {_short(future)} by {EXTENSION.seconds // 3600} h")
            done.append("extended the future booking")
    ours = {str(r["id"]) for r in _story_marked_rows(story)}
    listing = _all_notifications(client)
    about_ours = [n for n in listing if str((n.get("data") or {}).get("reservation_id")) in ours]
    if about_ours and not any(n.get("read_at") for n in about_ours):
        oldest = min(about_ours, key=lambda n: (n["created_at"], str(n["id"])))
        expect(client.patch(f"{BASE}/notifications/notifications/{oldest['id']}/read"), {200})
        print(f"  Marked read: {oldest['title']}")
        done.append("marked one read")
    prefs = expect(client.get(f"{BASE}/notifications/notifications/preferences"), {200}).json()
    if (prefs.get("events") or {}).get(HEALTH_EVENT, True) is not False:
        body = {"events": {HEALTH_EVENT: False}}
        expect(client.put(f"{BASE}/notifications/notifications/preferences", json=body), {200})
        print("  Turned off device health notifications")
        done.append("turned off device health")
    return ", ".join(done) if done else "nothing to do"


NOTIFICATION_PAGE = 200  # the notifications listing's largest `limit`


def _all_notifications(client: httpx.Client) -> list[dict]:
    """Every notification of the signed-in account, newest first, page by page (the
    listing pages by `offset`, not `skip`, so `fetch_all_items` does not fit it). A
    notification that arrives during the walk makes a later page repeat one, which
    `walk_listing` drops."""
    url = f"{BASE}/notifications/notifications"

    def fetch(offset: int) -> httpx.Response:
        params = {"limit": NOTIFICATION_PAGE, "offset": offset}
        return expect(client.get(url, params=params), {200})

    return walk_listing(url, NOTIFICATION_PAGE, fetch)


def _find_future(story: Story) -> dict | None:
    topology = story.remember("topologies", lambda: own_topologies(story)).get(TOPO_VPC)
    if topology is None:
        return None
    owner_id = story.user_id(STORY_OWNER)
    rows = [
        r
        for r in own_reservations(story, STORY_OWNER)
        if is_topology_marked(r, owner_id, PENDING_PURPOSE, topology["id"])
        and r.get("status") == "PENDING"
    ]
    return max(rows, key=lambda r: parse_time(r["start_time"]), default=None)


# -- held-port: a booking refused its wiring, and a save refused a port (7 days) --------

# Two simulated Layer 1 switches joined by one trunk cable, 0/0/8 to 0/0/8, with six
# hosts cabled to them in pairs, one host of a pair on each switch: every pair's only
# path runs over the trunk, so a pair wired first holds both of its ends.
TRANSIT_NAMES = ("Manual sample transit switch 1", "Manual sample transit switch 2")
TRUNK_PORT = "0/0/8"
HOST_NAMES = tuple(f"Manual sample host {n}" for n in range(1, 7))
HOST_PORT = "eth1"
# The draft line the conflict figure commits, between the save booking's two hosts.
TRUNK_LINK_ID = "manual-sample-trunk-link"
WIRING_REFUSED_EVENT = "reservation.wiring_refused"
# The holder, and the owner of the other two bookings: Lab Bravo accounts that no figure
# signs in as besides these, so the refusal, its notification, and the bookings stay out
# of user2's bell, list, and topology figures (the calendar shows everyone's bookings).
HOLD_OWNER = "user8"


@dataclass(frozen=True)
class TrunkBooking:
    """One of the held-port piece's three week-long bookings: its owner, the topology it
    is booked from (owned by that owner), its purpose and category, the indexes in
    HOST_NAMES of its two hosts, and whether its topology joins them with an L1 line."""

    key: str
    owner: str
    topology: str
    purpose: str
    category: str
    hosts: tuple[int, int]
    linked: bool
    description: str


TRUNK_HOLD = TrunkBooking(
    "hold",
    HOLD_OWNER,
    "Trunk soak",
    "Line-rate soak across the transit trunk",
    "performance_benchmark",
    (0, 1),
    True,
    "Two hosts joined over the sample transit trunk",
)
TRUNK_SAVE = TrunkBooking(
    "save",
    PEER_OWNER,
    "Trunk add-on",
    "Second link over the transit trunk",
    "feature_development",
    (4, 5),
    False,
    "Two hosts on the sample transit switches, not yet linked",
)
TRUNK_REFUSED = TrunkBooking(
    "refused",
    PEER_OWNER,
    "Trunk failover",
    "Failover rehearsal over the transit trunk",
    "qa_regression",
    (2, 3),
    True,
    "Two hosts joined over the sample transit trunk",
)
# Booking order: the holder first, so its fork holds the trunk; the save booking next,
# whose canvas has no line, so it is wired; the refused booking last.
TRUNK_BOOKINGS = (TRUNK_HOLD, TRUNK_SAVE, TRUNK_REFUSED)


def trunk_cables(transit: list[dict], hosts: list[dict]) -> list[tuple[str, str, str, str]]:
    """The piece's cables as (device, port, device, port): host 2k+1's eth1 to transit
    switch 1's 0/0/k+1 and host 2k+2's to switch 2's, then the trunk."""
    cables = []
    for k in range(len(hosts) // 2):
        cables.append((hosts[2 * k]["id"], HOST_PORT, transit[0]["id"], f"0/0/{k + 1}"))
        cables.append((hosts[2 * k + 1]["id"], HOST_PORT, transit[1]["id"], f"0/0/{k + 1}"))
    cables.append((transit[0]["id"], TRUNK_PORT, transit[1]["id"], TRUNK_PORT))
    return cables


def _join_device_group(client: httpx.Client, group_id: str, devices: list[dict]) -> int:
    """Add to the device group every one of `devices` it lacks; returns how many."""
    group = expect(client.get(f"{BASE}/inventory/device-groups/{group_id}"), {200}).json()
    members = {str(m["device_id"]) for m in group.get("devices", [])}
    missing = [d["id"] for d in devices if str(d["id"]) not in members]
    if missing:
        url = f"{BASE}/inventory/device-groups/{group_id}/devices/bulk"
        expect(client.post(url, json={"device_ids": missing}), {200})
    return len(missing)


def _ensure_trunk_gear(story: Story) -> dict[str, dict]:
    """The transit switches (on the sample patch switch's template, with no failure
    knob set) and the six hosts (on the seeded DUT template), their ports, Lab Bravo
    membership, and cables; returns them by name. Looked up by name and created only
    when absent, as the sample gear is; a transit switch whose failure knob is set is
    refused, never changed."""
    client = story.admin
    templates = fetch_all_items(client, f"{BASE}/inventory/templates")
    if _by_name(templates, PATCH_TEMPLATE_NAME) is None:
        raise ManualSeedRefused(
            f"the stack has no template {PATCH_TEMPLATE_NAME!r}; run the sample-gear piece first"
        )
    patch_template = _template_id(templates, PATCH_TEMPLATE_NAME)
    dut_template = _template_id(templates, DUT_TEMPLATE_NAME)
    port_template = _template_id(templates, PORT_TEMPLATE_NAME)
    devices = fetch_all_items(client, f"{BASE}/inventory/devices")
    transit = [
        _ensure_gear_device(client, devices, name, patch_template, {"ip": f"192.0.2.{231 + i}"})
        for i, name in enumerate(TRANSIT_NAMES)
    ]
    for switch in transit:
        if (switch.get("field_data") or {}).get(FAIL_KNOB):
            raise ManualSeedRefused(
                f"the device {switch['name']!r} has {FAIL_KNOB} set, so it would refuse the "
                "holder's cross-connects; seed-manual changes no device, so clear it or "
                "remove the device and run again"
            )
    hosts = [
        _ensure_gear_device(client, devices, name, dut_template, {"ip": f"192.0.2.{221 + i}"})
        for i, name in enumerate(HOST_NAMES)
    ]
    ports = sum(
        ensure_ports(client, d["id"], port_template, [PATCH_PORTS if d in transit else DUT_PORTS])
        for d in [*transit, *hosts]
    )
    if ports:
        print(f"  Created {ports} port(s)")
    joined = _join_device_group(client, story.device_group_id(DEVICE_GROUP), [*transit, *hosts])
    if joined:
        print(f"  Added {joined} device(s) to {DEVICE_GROUP}")
    made = 0
    for a, port_a, b, port_b in trunk_cables(transit, hosts):
        outcome = ensure_connection(client, a, port_a, b, port_b)
        if outcome == CABLE_CREATED:
            made += 1
        elif outcome != CABLE_EXISTED:
            raise ManualSeedRefused(
                f"the sample cable {port_a} to {port_b} was not made: {outcome}; seed-manual "
                "changes no cable it did not make"
            )
    if made:
        print(f"  Created {made} cable(s)")
    trunk_key = frozenset((str(t["id"]), TRUNK_PORT) for t in transit)
    trunk = next(
        (c for c in listed_connections(client, transit[0]["id"]) if connection_key(c) == trunk_key),
        None,
    )
    if trunk is not None and trunk.get("sharing", "exclusive") != "exclusive":
        raise ManualSeedRefused(
            f"the sample trunk {TRUNK_PORT} between {TRANSIT_NAMES[0]!r} and "
            f"{TRANSIT_NAMES[1]!r} is shared, so no booking can hold its ports and the "
            "failover booking would be wired; seed-manual changes no sharing, so make that "
            "cable exclusive on the Connections page and run again"
        )
    return {d["name"]: d for d in [*transit, *hosts]}


def _edge_device_pairs(canvas: dict) -> list[tuple[frozenset[str], str]]:
    """Each line of a canvas as (its two device ids, its layer)."""
    by_node = {
        n.get("id"): str(((n.get("data") or {}).get("device") or {}).get("id"))
        for n in canvas.get("nodes") or []
    }
    return [
        (
            frozenset({by_node.get(e.get("source")), by_node.get(e.get("target"))}),
            str((e.get("data") or {}).get("layer")),
        )
        for e in canvas.get("edges") or []
    ]


def trunk_canvas_refusal(canvas: dict | None, booking: TrunkBooking, host_ids: list[str]) -> str:
    """Why a found topology of the booking's name is not the story's, or "" when it is:
    a canvas carrying the story's mark (`is_story_canvas`), whose nodes name exactly
    the booking's two hosts, with one L1 line between them when the booking is linked
    and no line otherwise."""
    canvas = canvas or {}
    if not is_story_canvas(canvas):
        return "is not the story's (no node of it carries the story's mark)"
    if sorted(canvas_device_ids(canvas)) != sorted(str(h) for h in host_ids):
        return "does not name exactly the story's two hosts"
    want = [(frozenset(str(h) for h in host_ids), "L1")] if booking.linked else []
    if _edge_device_pairs(canvas) != want:
        return "does not have the story's lines"
    return ""


def _trunk_topologies_listed(story: Story, booking: TrunkBooking) -> list[dict]:
    """The booking owner's own topologies, oldest first (another account's never)."""
    owner_id = story.user_id(booking.owner)
    listing = fetch_all_items(
        story.account(booking.owner), f"{BASE}/cabling/topologies", params={"owner": "mine"}
    )
    mine = [t for t in listing if str(t.get("created_by")) == owner_id]
    return sorted(mine, key=lambda t: (t.get("created_at") or "", str(t["id"])))


def _trunk_topology(story: Story, booking: TrunkBooking, gear: dict[str, dict]) -> dict:
    """The booking's topology, owned by its owner: found by name and checked
    (`trunk_canvas_refusal`, which refuses one that is not the story's), or created
    under `provisional_name` and given its marked canvas and real name in one save,
    as story-topologies does; a provisional one with no canvas is finished."""
    client = story.account(booking.owner)
    hosts = [gear[HOST_NAMES[i]] for i in booking.hosts]
    host_ids = [h["id"] for h in hosts]
    listed = _trunk_topologies_listed(story, booking)
    for t in listed:
        if t["name"] == booking.topology:
            detail = expect(client.get(f"{BASE}/cabling/topologies/{t['id']}"), {200}).json()
            why = trunk_canvas_refusal(detail.get("canvas_data"), booking, host_ids)
            if why:
                raise ManualSeedRefused(
                    f"{booking.owner}'s topology {booking.topology!r} {why}; seed-manual books "
                    "only a topology it made, so rename or delete that topology and run again"
                )
            print(f"  Exists topology: {booking.topology} ({booking.owner})")
            return detail
    topology = None
    for t in listed:
        if t["name"] == provisional_name(booking.topology):
            detail = expect(client.get(f"{BASE}/cabling/topologies/{t['id']}"), {200}).json()
            if not (detail.get("canvas_data") or {}).get("nodes"):
                topology = detail
                break
    if topology is None:
        body = {"name": provisional_name(booking.topology)}
        topology = expect(client.post(f"{BASE}/cabling/topologies", json=body), {201}).json()
    links = [(0, 1, "L1")] if booking.linked else []
    canvas = marked_canvas(build_canvas(host_ids, links, {h["id"]: h for h in hosts}))
    body = {
        "name": booking.topology,
        "canvas_data": canvas,
        "description": booking.description,
        "expected_revision": topology["revision"],
    }
    url = f"{BASE}/cabling/topologies/{topology['id']}"
    saved = expect(client.put(url, json=body), {200}).json()
    print(f"  Saved topology: {booking.topology} ({booking.owner})")
    return saved


def _trunk_topology_id(story: Story, booking: TrunkBooking) -> str | None:
    """The id of the booking's topology when its owner has one of that name, read only
    (for `_story_marked_rows`, which runs before the piece makes it)."""
    listed = story.remember(
        f"trunk-topologies-{booking.owner}", lambda: _trunk_topologies_listed(story, booking)
    )
    found = next((t for t in listed if t["name"] == booking.topology), None)
    return str(found["id"]) if found else None


def plan_trunk(
    marked: dict[str, list[dict]], now: datetime, fits: dict[str, Callable[[dict], bool]]
) -> dict[str, Plan]:
    """The held-port time rule, per booking key: the week rule (`plan_week`) keeps a
    row only when `fits[key]` accepts it as well, and when the holder keeps none,
    neither other booking keeps one, since a holder booked again must be wired before
    them. A row not kept that the week rule would have kept is released."""
    plans = {key: plan_week(rows, now) for key, rows in marked.items()}
    keep = {key: p.reuse is not None and fits[key](p.reuse) for key, p in plans.items()}
    if not keep[TRUNK_HOLD.key]:
        keep = dict.fromkeys(keep, False)
    out = {}
    for key, plan in plans.items():
        if keep[key] or plan.reuse is None:
            out[key] = plan
        else:
            out[key] = Plan(reuse=None, release=(*plan.release, plan.reuse), cancel=plan.cancel)
    return out


def _refusal_reason(reservation: dict) -> str | None:
    return (reservation.get("wiring_refusal") or {}).get("reason")


def _told_of_refusal(client: httpx.Client, reservation: dict) -> bool:
    """True when the owner holds the "Wiring not set up" notification of this booking."""
    return any(
        (n.get("data") or {}).get("event") == WIRING_REFUSED_EVENT
        and str((n.get("data") or {}).get("reservation_id")) == str(reservation["id"])
        for n in _all_notifications(client)
    )


def _fork_is_fresh(client: httpx.Client, reservation: dict) -> bool:
    """True when the booking's fork holds only its activation snapshot. A commit the
    stack accepted since (the holder's owner live-editing it, perhaps freeing the trunk;
    a commit of the add-on's draft line) makes the holder or the add-on unfit, so it is
    booked again."""
    return len(_fork(client, reservation).get("versions") or []) == 1


def _poll_reservation(
    story: Story, client: httpx.Client, reservation: dict, done: Callable[[dict], bool]
) -> dict | None:
    """Read the reservation until `done` holds, at most WIRING_WAIT_SECONDS; None
    when it never does."""
    url = f"{BASE}/reservations/{reservation['id']}"
    waited = 0.0
    while True:
        reservation = expect(client.get(url), {200}).json()
        if done(reservation):
            return reservation
        if waited >= WIRING_WAIT_SECONDS:
            return None
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS


def _with_trunk_link(canvas: dict, host_ids: list[str]) -> dict:
    """`canvas` (the add-on's activation snapshot) plus the L1 line TRUNK_LINK_ID
    between the two hosts' nodes (an existing line of that id is replaced); refused
    when a node is missing."""
    nodes = {
        str(((n.get("data") or {}).get("device") or {}).get("id")): n
        for n in canvas.get("nodes") or []
    }
    if not all(str(h) in nodes for h in host_ids):
        raise ManualSeedRefused(
            f"the {TRUNK_SAVE.topology!r} booking's fork has no node for both of its hosts; "
            "the topology is not the story's"
        )
    edges = [e for e in canvas.get("edges") or [] if e.get("id") != TRUNK_LINK_ID]
    edges.append(layer_edge(TRUNK_LINK_ID, nodes[str(host_ids[0])], nodes[str(host_ids[1])], "L1"))
    return {**canvas, "edges": edges}


def seed_held_port(story: Story) -> str:
    """The `held-port` piece; returns its summary line."""
    gear = _ensure_trunk_gear(story)
    topologies = {b.key: _trunk_topology(story, b, gear) for b in TRUNK_BOOKINGS}
    marked = {
        b.key: [
            r
            for r in own_reservations(story, b.owner)
            if is_topology_marked(r, story.user_id(b.owner), b.purpose, topologies[b.key]["id"])
        ]
        for b in TRUNK_BOOKINGS
    }
    holder, saver = story.account(TRUNK_HOLD.owner), story.account(TRUNK_SAVE.owner)
    refused_owner = story.account(TRUNK_REFUSED.owner)
    now = story.clock()
    # A failover found wired means nothing holds the trunk, whatever the cause: the
    # holder is then not the story's either, so all three are booked again.
    failover = plan_week(marked[TRUNK_REFUSED.key], now).reuse
    failover_wired = failover is not None and _refusal_reason(failover) is None
    fits = {
        TRUNK_HOLD.key: lambda r: (
            not failover_wired and _refusal_reason(r) is None and _fork_is_fresh(holder, r)
        ),
        TRUNK_SAVE.key: lambda r: _refusal_reason(r) is None and _fork_is_fresh(saver, r),
        TRUNK_REFUSED.key: lambda r: (
            _refusal_reason(r) == "port_claimed" and _told_of_refusal(refused_owner, r)
        ),
    }
    plans = plan_trunk(marked, now, fits)
    # Ended in the reverse of the booking order, so the holder ends last.
    for booking in reversed(TRUNK_BOOKINGS):
        apply_week(story, booking.owner, plans[booking.key], release_why="not the story's state")
    words = []
    for booking in TRUNK_BOOKINGS:
        reservation = plans[booking.key].reuse
        client = story.account(booking.owner)
        if reservation is None:
            start, end = window(story.clock())
            topology = topologies[booking.key]
            body = {
                "device_ids": canvas_device_ids(topology["canvas_data"]),
                "topology_id": topology["id"],
                "purpose": booking.purpose,
                "purpose_category": booking.category,
                "start_time": start,
                "end_time": end,
            }
            reservation = book(story, booking.owner, body, f"the {booking.key} sample")
            words.append(f"{booking.key} {_short(reservation)} booked")
        else:
            words.append(f"{booking.key} {_short(reservation)} kept")
        if booking is TRUNK_REFUSED:
            _expect_refused(story, client, reservation)
            continue
        current = expect(client.get(f"{BASE}/reservations/{reservation['id']}"), {200}).json()
        reason = _refusal_reason(current)
        if reason == "port_claimed":
            raise ManualSeedRefused(
                f"reservation {_short(reservation)} ({booking.purpose!r}) was refused its "
                "wiring; another booking holds a port of the sample trunk, so end it and run "
                "again"
            )
        if reason is not None:
            raise ManualSeedRefused(
                f"reservation {_short(reservation)} ({booking.purpose!r}) was refused its "
                f"wiring for {reason!r}, not for a held port (see the reservations service's "
                "log); the next run books it again"
            )
        fork = _fork(client, reservation)
        if booking is TRUNK_SAVE:
            # The draft the figure commits: the activation snapshot plus the line, so a
            # person's edit of the draft (a node moved or removed) is put back too.
            host_ids = [gear[HOST_NAMES[i]]["id"] for i in booking.hosts]
            versions = fork.get("versions") or []
            if len(versions) != 1:
                raise ManualSeedRefused(
                    f"reservation {_short(reservation)}'s fork holds {len(versions)} "
                    "version(s), not its one activation snapshot (it was committed during "
                    "this run); run again"
                )
            url = f"{BASE}/reservations/{reservation['id']}/fork/versions/{versions[0]['id']}"
            base = expect(client.get(url), {200}).json().get("canvas_data") or {}
            draft = fork.get("canvas_data") or {}
            wanted = _with_trunk_link(base, host_ids)
            if draft != wanted:
                url = f"{BASE}/reservations/{reservation['id']}/fork/canvas"
                expect(client.put(url, json={"canvas_data": wanted}), {200})
                print(f"  Drew the trunk link on reservation {_short(reservation)}'s draft")
    return "; ".join(words)


def _expect_refused(story: Story, client: httpx.Client, reservation: dict) -> None:
    """Wait until the refused booking shows its port-claim refusal and its owner holds
    the notification of it; refused when either does not come. A failover left wired
    makes the next run book all three again (`seed_held_port`)."""
    if _poll_reservation(story, client, reservation, lambda r: _refusal_reason(r)) is None:
        raise ManualSeedRefused(
            f"reservation {_short(reservation)} ({TRUNK_REFUSED.purpose!r}) shows no wiring "
            f"refusal after {WIRING_WAIT_SECONDS} s, so nothing holds the sample trunk's "
            f"ports though {TRUNK_HOLD.owner}'s {TRUNK_HOLD.purpose!r} booking is wired; "
            "the next run books all three held-port bookings again, and if it stops here "
            "too, see the cabling service's log"
        )
    refused = expect(client.get(f"{BASE}/reservations/{reservation['id']}"), {200}).json()
    if _refusal_reason(refused) != "port_claimed":
        raise ManualSeedRefused(
            f"reservation {_short(reservation)}'s wiring was refused for "
            f"{_refusal_reason(refused)!r}, not for a port another booking holds; see the "
            "reservations service's log (the next run books it again)"
        )
    waited = 0.0
    while not _told_of_refusal(client, reservation):
        if waited >= WIRING_WAIT_SECONDS:
            raise ManualSeedRefused(
                f"{TRUNK_REFUSED.owner} has no Wiring not set up notification of reservation "
                f"{_short(reservation)} after {WIRING_WAIT_SECONDS} s (see the notifications "
                "service's log, and the owner's notification settings)"
            )
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS


# -- accounts-and-prefs: an account with nothing, and saved list settings ----------------

# Accounts the manual's story creates (the capture tool reads them as it reads
# seedtools/catalog.py's SEED_USERS). `newcomer` registers like anyone (auth puts it in
# "Not Grouped", which no device group is granted to), so it sees no device: the empty
# inventory.
MANUAL_ACCOUNTS = (
    {
        "username": "newcomer",
        "email": "newcomer@herd.dev",
        "password": "newcomer-sample-1",
        "role": None,
    },
)
# admin3's inventory search names the sample firewall admin1 made (sample-gear).
PREFERENCES = (
    (STORY_OWNER, "topologies", {"search": "", "owner": "mine"}),
    ("admin2", "topologies", {"search": "Partial Mesh Gap"}),
    ("admin3", "inventory", {"search": FIREWALL_NAME}),
    ("admin4", "inventory", {"search": CONFIG_DEVICE_NAME}),
)


def _ensure_account(story: Story, account: dict) -> bool:
    """Sign the account in; register it first when the sign-in is refused with 401
    (any other refusal stops the run, worded by `sign_in_refusal`, and registers
    nothing). True when it was registered now. An account the stack holds under
    another password (the register answers 409 after a refused sign-in) is refused."""
    username = account["username"]
    try:
        story._accounts[username] = story.connect_account(username)
        return False
    except SeedRequestError as exc:
        if exc.status != 401:
            raise ManualSeedRefused(sign_in_refusal(username, exc)) from None
    body = {k: account[k] for k in ("email", "username", "password")}
    client = story.admin
    response = expect(client.post(f"{BASE}/auth/register", json=body), {201, 409})
    if response.status_code == 409:
        raise ManualSeedRefused(
            f"an account {username!r} exists and refused the story's sign-in; seed-manual "
            "changes no account, so remove it and run again"
        )
    print(f"  Registered {username}")
    story.account(username)
    return True


def seed_accounts_and_prefs(story: Story) -> str:
    """The `accounts-and-prefs` piece; returns its summary line."""
    done = []
    for account in MANUAL_ACCOUNTS:
        if _ensure_account(story, account):
            done.append(f"registered {account['username']}")
        client = story.account(account["username"])
        listing = client.get(f"{BASE}/inventory/devices", params={"limit": 1})
        seen = expect(listing, {200}).json()["total"]
        if seen:
            raise ManualSeedRefused(
                f"{account['username']} can see {seen} device(s); the empty-inventory figure "
                "needs an account no device group is granted to"
            )
    for username, key, value in PREFERENCES:
        client = story.account(username)
        stored = expect(client.get(f"{BASE}/user-profile/preferences"), {200}).json()
        if (stored.get("saved_filters") or {}).get(key) != value:
            body = {"saved_filters": {key: value}}
            expect(client.patch(f"{BASE}/user-profile/preferences", json=body), {200})
            print(f"  Saved {username}'s {key} list setting")
            done.append(f"{username} {key}")
    return ", ".join(done) if done else "nothing to do"


# -- device-plans: Create with AI, a plan that was confirmed and two under review --------

PLANNER = "admin1"
# Who takes a name of the first plan between its review and its confirm.
NAME_TAKER = "admin2"
LEAF_TEMPLATE_NAME = "Manual sample leaf switch"
LEAF_SECTIONS = [
    {
        "name": "Login",
        "fields": [
            {"key": "ip", "label": "IP Address", "type": "string", "required": True},
            {"key": "port", "label": "SSH Port", "type": "number", "default": 22},
            {"key": "password", "label": "Password", "type": "password", "required": True},
        ],
    },
    {"name": "Place", "fields": [{"key": "rack", "label": "Rack", "type": "string"}]},
]
# The simulated leaf switches' login, as of the rest of the sample gear (no real host).
LEAF_LOGIN = {"password": "admin123"}
# The scripted AI mock's model name (docker-compose.ai-mock.yml): its draft is a function
# of the text, so the rows, the marks, and the left-out devices are the figures' own.
MOCK_MODEL = "herd-ai-mock"
PLAN_PAGE = 100  # the plans listing's largest `limit`
PLAN_WAIT_SECONDS = 150  # a stopped confirm reads as done after 120 s (AI-PLAN-14)
# An open plan is deleted 24 hours after it was made (AI-PLAN-16); one older than this is
# left to that, and a new one drafted.
REVIEW_MAX_AGE = timedelta(hours=12)


@dataclass(frozen=True)
class PlanSample:
    """One plan of the story: the text it is drafted from, its rows' names in order, and
    the names of the rows left out: the ones the rehearsal refuses, and a line of a table
    with too many cells, whose row has no name."""

    what: str
    text: str
    names: tuple[str, ...]
    left_out: tuple[str, ...]
    # The left-out names that exist already, on which the rehearsal's refusal depends.
    existing: tuple[str, ...] = ()
    # For a plan from a table, whose first line holds the headers: the one value typed for
    # every device, by field. None for a plan from a text.
    filled: dict[str, str] | None = None

    @property
    def to_create(self) -> tuple[str, ...]:
        return tuple(name for name in self.names if name not in self.left_out)


# Confirmed: rows 1 and 2 are created, row 3 is refused, since NAME_TAKER makes a device of
# its name after the draft, and row 4, whose address the text does not give, is not tried.
WRITTEN_PLAN = PlanSample(
    what="written",
    text="""\
rack11-leaf-01 192.0.2.111 rack=11
rack11-leaf-02 192.0.2.112 rack=11
rack11-leaf-03 192.0.2.113 rack=11
rack11-leaf-04 rack=11""",
    names=("rack11-leaf-01", "rack11-leaf-02", "rack11-leaf-03", "rack11-leaf-04"),
    left_out=("rack11-leaf-04",),
)
TAKEN_NAME = "rack11-leaf-03"
WRITTEN_OUTCOMES = {"created": 2, "refused": 1, "not_tried": 1}
# Under review: row 2 has a port of its own, row 3 an address the text does not hold (the
# mock's `invent-value`), row 4 no address, and row 5 the name of a device of rack 11.
REVIEW_PLAN = PlanSample(
    what="review",
    text="""\
rack12-leaf-01 192.0.2.121 rack=12
rack12-leaf-02 192.0.2.122 rack=12 port=2222
rack12-leaf-03 rack=12
rack12-leaf-04 rack=12
rack11-leaf-01 192.0.2.125 rack=12
herd-ai-mock:invent-value rack12-leaf-03""",
    names=(
        "rack12-leaf-01",
        "rack12-leaf-02",
        "rack12-leaf-03",
        "rack12-leaf-04",
        "rack11-leaf-01",
    ),
    left_out=("rack12-leaf-04", "rack11-leaf-01"),
    existing=("rack11-leaf-01",),
)
# Under review, from a table: line 2 has a port HERD reads as 22, line 4 fewer cells than the
# header, line 5 a note with a comma of its own and so one cell too many, line 6 no address.
# The same text stands beside the figure specs as TABLE_FILE, which the columns figure uploads.
TABLE_FILE = "admin-create-with-ai/rack13.csv"
TABLE_PLAN = PlanSample(
    what="table",
    text="""\
Name,IP Address,SSH Port,Note,Password
rack13-leaf-01,192.0.2.131,0022,top of the rack,sample-1
rack13-leaf-02,192.0.2.132,,,sample-2
rack13-leaf-03,192.0.2.133
rack13-leaf-04,192.0.2.134,,left, at the back,sample-4
rack13-leaf-05,,,,sample-5
rack13-leaf-06,192.0.2.136,2222,,sample-6
""",
    names=(
        "rack13-leaf-01",
        "rack13-leaf-02",
        "rack13-leaf-03",
        "",
        "rack13-leaf-05",
        "rack13-leaf-06",
    ),
    left_out=("", "rack13-leaf-05"),
    filled={"rack": "13"},
)


def seed_device_plans(story: Story) -> str:
    """The `device-plans` piece; returns its summary line. The written plan comes first:
    the one under review names a device it created."""
    client = story.account(PLANNER)
    status = expect(client.get(f"{BASE}/ai/status"), {200}).json()
    if status.get("admin_assistant") is not True:
        raise ManualSeedRefused(
            "the stack's AI assistant for administrators is off, so it has no Create with AI "
            "page; start the stack with docker-compose.ai-mock.yml, as `make stack-up` does"
        )
    template_id = _leaf_template(story)
    listed = fetch_all_items(client, f"{BASE}/ai/admin/plans", page_size=PLAN_PAGE)
    plans = [p for p in listed if p["mine"] and p["template_name"] == LEAF_TEMPLATE_NAME]
    written, did = _written_plan(story, client, plans, template_id, status)
    under_review = []
    for what, sample in (("under review", REVIEW_PLAN), ("from a table", TABLE_PLAN)):
        plan, drafted = _plan_under_review(story, client, plans, sample, template_id, status)
        under_review.append(
            f"; the plan {what} {_short(plan)} {drafted} ({len(sample.to_create)} devices to "
            f"create, {len(sample.left_out)} left out)"
        )
    return (
        f"{PLANNER}'s written plan {_short(written)} {did} (2 created, 1 refused, 1 not "
        f"tried){''.join(under_review)}"
    )


def _leaf_template(story: Story) -> str:
    client = story.admin
    driver = _ensure_package_driver(client, L2_DRIVER_NAME, "Layer 2 Switch", L2_DRIVER_DIR)
    return _ensure_template(
        client,
        fetch_all_items(client, f"{BASE}/inventory/templates"),
        {
            "name": LEAF_TEMPLATE_NAME,
            "template_type": "device",
            "description": "A simulated leaf switch (the manual's sample plans)",
            "sections": LEAF_SECTIONS,
            "driver_id": driver,
            "vendor": "Generic",
            "model": "L2-Leaf-8",
            "icon": icon_for(SWITCH),
        },
    )


def is_plan_of(plan: dict, sample: PlanSample) -> bool:
    """The marker: the planner's plan on the story's own template (the caller's filter)
    whose rows are the sample's by name, in order, with exactly its rows left out, and for a
    plan from a table with the sample's value typed for every device."""
    rows = plan["rows"]
    return (
        tuple(r["name"] for r in rows) == sample.names
        and tuple(r["name"] for r in rows if r["refused"] is not None) == sample.left_out
        and (plan.get("source_table") or {}).get("filled") == sample.filled
    )


def _plan(client: httpx.Client, plan_id: str) -> dict:
    return expect(client.get(f"{BASE}/ai/admin/plans/{plan_id}"), {200}).json()


def _plans_of(client: httpx.Client, plans: list[dict], sample: PlanSample, state: str):
    """The sample's plans in one state of the listing, newest first, each read whole."""
    for summary in plans:
        if summary["state"] == state and summary["devices"] == len(sample.names):
            plan = _plan(client, summary["id"])
            if is_plan_of(plan, sample):
                yield plan


def _written_plan(
    story: Story, client: httpx.Client, plans: list[dict], template_id: str, status: dict
) -> tuple[dict, str]:
    """The confirmed plan, kept when one ended as the figure shows; else drafted, or taken
    up where a stopped run left it, and confirmed after NAME_TAKER took one of its names."""
    for state in ("done", "confirmed"):
        for plan in _plans_of(client, plans, WRITTEN_PLAN, state):
            plan = _when_done(story, client, plan)
            if plan["outcomes"] == WRITTEN_OUTCOMES:
                return plan, "kept"
    plan = next(_plans_of(client, plans, WRITTEN_PLAN, "open"), None)
    if plan is None:
        plan = _draft(story, client, WRITTEN_PLAN, template_id, status)
    _take_name(story, template_id)
    body = {"fingerprint": plan["fingerprint"], "passwords": LEAF_LOGIN}
    url = f"{BASE}/ai/admin/plans/{plan['id']}/confirm"
    plan = _when_done(story, client, expect(client.post(url, json=body), {200}).json())
    if plan["outcomes"] != WRITTEN_OUTCOMES:
        raise ManualSeedRefused(
            f"the confirmed plan {_short(plan)} ended as {plan['outcomes']}, not as "
            f"{WRITTEN_OUTCOMES}, which the results figure shows; remove the devices "
            f"{', '.join(WRITTEN_PLAN.to_create)} and run again"
        )
    print(f"  Confirmed plan {_short(plan)}: 2 devices created")
    return plan, "made"


def _when_done(story: Story, client: httpx.Client, plan: dict) -> dict:
    """The plan once each of its rows has a result: at once, unless a run was stopped
    during its confirm."""
    waited = 0.0
    while plan["state"] != "done":
        if waited >= PLAN_WAIT_SECONDS:
            raise ManualSeedRefused(
                f"the confirmed plan {_short(plan)} has no result after {PLAN_WAIT_SECONDS} "
                "s; see the ai-orchestrator service's log"
            )
        story.pause(POLL_SECONDS)
        waited += POLL_SECONDS
        plan = _plan(client, plan["id"])
    return plan


def _take_name(story: Story, template_id: str) -> None:
    """NAME_TAKER's device of the one name, unless a stopped run made it."""
    if _by_name(fetch_all_items(story.admin, f"{BASE}/inventory/devices"), TAKEN_NAME):
        return
    client = story.account(NAME_TAKER)
    body = {
        "name": TAKEN_NAME,
        "template_id": template_id,
        "topology_type": "PHYSICAL",
        "field_data": {"ip": "192.0.2.113", "rack": "11", **LEAF_LOGIN},
    }
    expect(client.post(f"{BASE}/inventory/devices", json=body), {201})
    print(f"  Created device: {TAKEN_NAME} (by {NAME_TAKER}, before the confirm)")


def _plan_under_review(
    story: Story,
    client: httpx.Client,
    plans: list[dict],
    sample: PlanSample,
    template_id: str,
    status: dict,
) -> tuple[dict, str]:
    """The open plan: the newest one of the sample that is REVIEW_MAX_AGE old at most, or a
    new one. An older one is left alone; the service deletes it after its day."""
    for plan in _plans_of(client, plans, sample, "open"):
        if story.clock() - parse_time(plan["created_at"]) <= REVIEW_MAX_AGE:
            return plan, "kept"
    return _draft(story, client, sample, template_id, status), "drafted"


def _draft(
    story: Story, client: httpx.Client, sample: PlanSample, template_id: str, status: dict
) -> dict:
    """A new plan of the sample; refused before the model is asked where its rows could not
    be the figure's: on a real model, while a device of a name it is to create exists, or
    while one whose name it shows as taken does not."""
    if status.get("model") != MOCK_MODEL:
        raise ManualSeedRefused(
            "the stack's AI answers are not the scripted mock's, so a drafted plan would not "
            "be the one the figures show; start the stack with docker-compose.ai-mock.yml, "
            "as `make stack-up` does"
        )
    devices = fetch_all_items(story.admin, f"{BASE}/inventory/devices")
    there = [name for name in sample.to_create if _by_name(devices, name)]
    if there:
        raise ManualSeedRefused(
            f"{', '.join(there)} exist(s) already, so the {sample.what} plan of the Create "
            "with AI figures cannot be drafted; seed-manual changes no device, so remove "
            "what is named and run again"
        )
    gone = [name for name in sample.existing if not _by_name(devices, name)]
    if gone:
        raise ManualSeedRefused(
            f"{', '.join(gone)}, which the written plan created, is gone, so the {sample.what} "
            "plan of the Create with AI figures would not show a name that exists; create a "
            "device of that name and run again"
        )
    plan = expect(_send_draft(client, sample, template_id), {201}).json()
    if not is_plan_of(plan, sample):
        raise ManualSeedRefused(
            f"the drafted plan {_short(plan)} is not the {sample.what} plan of the Create with "
            "AI figures (other rows, or other rows left out); see draft_devices and "
            "map_columns in infra/ai-mock/ai_mock.py"
        )
    print(f"  Drafted plan {_short(plan)}: {plan['devices']} devices")
    return plan


def _send_draft(client: httpx.Client, sample: PlanSample, template_id: str) -> httpx.Response:
    body = {"template_id": template_id, "topology_type": "PHYSICAL"}
    if sample.filled is None:
        return client.post(f"{BASE}/ai/admin/plans", json={**body, "text": sample.text})
    return client.post(
        f"{BASE}/ai/admin/plans/table",
        data={
            **body,
            "separator": "comma",  # the lines differ in their commas, so HERD would ask for it
            "header_line": "1",
            "fill": json.dumps(sample.filled),
        },
        files={"file": ("table.csv", sample.text.encode(), "text/csv")},
    )


STORY: tuple[Piece, ...] = (
    Piece("reservation-detail", ("user-reservations/detail-modal",), seed_reservation_detail),
    Piece(
        "sample-gear",
        (
            "user-topology/editor",
            "user-topology/routing-panel",
            "user-live-editing/wiring-tab",
            "admin-health-config/*",
            "admin-equipment/expanded-row",
        ),
        seed_sample_gear,
    ),
    Piece(
        "story-topologies",
        ("user-topology/*", "user-reservations/create-form", "user-ai/prompt"),
        seed_story_topologies,
    ),
    Piece("fork-story", ("user-live-editing/*", "user-topology/list"), seed_fork_story),
    Piece(
        "reservation-variety",
        ("user-reservations/list", "user-reservations/calendar", "user-live-editing/as-built"),
        seed_reservation_variety,
    ),
    Piece("purpose-queue", ("admin-purpose-review/queue",), seed_purpose_queue),
    Piece("notifications", ("user-notifications/*",), seed_notifications),
    Piece(
        "accounts-and-prefs",
        ("quickstart/empty-inventory", "user-topology/list", "admin-equipment/expanded-row"),
        seed_accounts_and_prefs,
    ),
    # After the others: the piece with the most ways to stop (a topology, a refusal, and a
    # notification it waits for), so a stop in it skips no piece but the last.
    Piece(
        "held-port",
        (
            "user-live-editing/wiring-refused",
            "user-live-editing/port-conflict",
            "user-reservations/calendar",
        ),
        seed_held_port,
    ),
    # Last: it stops on every stack whose AI is not the scripted mock, and then skips no
    # piece such a stack can hold.
    Piece("device-plans", ("admin-create-with-ai/*",), seed_device_plans),
)
