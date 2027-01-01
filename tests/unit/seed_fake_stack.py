"""An in-memory stand-in for the routes `python -m seedtools` calls (issues #1307, #1753).

No stack, no Docker: `FakeStack.client()` is an `httpx.Client` over
`httpx.MockTransport`, and the handler keeps auth, inventory, and cabling state in
dictionaries under one lock, since the seed's user pool calls it from several
threads. It answers the way the services do where the seed's result depends on
it: a duplicate name is a 409, a registration adds the account to "Not Grouped",
a new device joins "No Pool", the bulk connection route reports per row, and a
group-member add of an existing member is a 409. A template is created with a null
`icon` unless its body names one, and a template update changes only the fields
its body names. Both connection routes refuse a
row whose two devices are each in a device group and share none, the way
cabling's device-group boundary does while it is on (its default; issue #1753):
`enforce_device_group_boundaries` is True unless a test turns it off, and the
membership is the one the fake tracks (a device in no group may be cabled to
anything; an id the fake does not hold is in no group, so the fake does not
model the boundary's existence check). The device-group listing carries each
group's `device_count`, and a group's read lists its devices, which is how the
seed reads the membership. The opt-in labs' routes answer too: a device read, a
driver package replace, and the reservations (created ACTIVE). It
is not a model of any service's validation beyond that: a device-group add does
not take the device out of "No Pool" as inventory's does.

The manual's sample data (`python -m seedtools manual`, seedtools/manual.py) is
answered too. A sign-in returns a token naming the account's email (`t:<email>`),
and every route sees the caller it names (an unknown email, or the client's own
`fake` token, is the superadmin); `GET /auth/me` answers the caller. The secrets
and hypervisors routes keep names unique (409). A reservation belongs to its
caller, `GET /reservations/` lists the caller's own, and one booked with dynamic
requests is born PENDING_PROVISION and turns `provision_outcome` (ACTIVE unless a
test says otherwise) on the next read by id. Release, the purpose category, and
the long-running declaration are kept on the row. A release of a row that is not
ACTIVE answers 200 with the row unchanged, and a cancel of an ended row 204 with
it unchanged, as the service answers them (`release_reservation` and
`cancel_reservation` in services/reservations/app/services/reservation_service.py
return such a row as it is). Listed devices carry
`status` AVAILABLE and `topology_type` PHYSICAL, the values the seed's canvases
default to, so the canvases are unchanged. A device answered by the create, the
listing, or the read by id carries `created_by_name`, the username of the account
that created it (null for one the fake did not create through the route).

`FakeStack.state()` is the seeded population with every server-made id replaced by
the name it belongs to, so two runs compare equal exactly when they created the
same accounts, roles, groups, memberships, templates and their icons, devices,
ports, connections, device groups, permissions, and topology canvases, whatever
order they ran in and whatever ids the fake handed out.

`fail_on` makes one route fail: a request whose method and path match it, from
the given count on, answers that status, which is how the tests stop a run part
way through; the count runs from the stack's first request that matches.
`refuse_row`, when set, is asked about each connection row after the self-loop
rule, and a reason it returns rejects that row in the bulk route's report.

`clone()` is a new FakeStack holding a deep copy of this one's population (its
id counter continues from this one's), so a test that changes a seeded stack
can start from a shared seeded run without changing it.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import re
import threading
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx

# Topology keys `FakeStack.state()` leaves out (see there).
_UNSTATED = ("revision", "created_by", "created_at")
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class FakeStack:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self._last_id = 0
        self.users: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.drivers: dict[str, dict] = {}
        self.templates: dict[str, dict] = {}
        self.devices: dict[str, dict] = {}
        # Who created each device (inventory's `created_by_name`), kept apart from
        # the device rows so the population digest of test_seed_full_run.py, which
        # pins a seed run before the fake recorded it, is unchanged.
        self.device_creators: dict[str, str] = {}
        self.ports: dict[str, list[str]] = {}
        self.connections: list[dict] = []
        self.topologies: dict[str, dict] = {}
        self.device_groups: dict[str, dict] = {}
        self.reservations: dict[str, dict] = {}
        self.secrets: dict[str, dict] = {}
        self.hypervisors: dict[str, dict] = {}
        self.provision_outcome = "ACTIVE"
        self.config_versions: dict[str, list[dict]] = {}
        self.forks: dict[str, dict] = {}
        self.notifications: list[dict] = []
        self.notification_events: dict[str, dict] = {}
        self.profile_filters: dict[str, dict] = {}
        self.closed_emails: set[str] = set()
        # The device plans of Create with AI, oldest first, and what `GET /ai/status` says.
        self.device_plans: list[dict] = []
        self.ai_status = {"enabled": True, "model": "herd-ai-mock", "admin_assistant": True}
        self.classify_outcome = "ok"
        # False answers the classify route as a stack with purpose classification off.
        self.classification_enabled = True
        self.wiring_reads_before_rows = 0
        # False makes `GET /cabling/topologies?owner=mine` list every account's
        # topologies, for a test of the seed's own owner check.
        self.topology_owner_filter = True
        self.now: datetime | None = None
        self.enforce_device_group_boundaries = True
        self.requests: list[tuple[str, str]] = []
        # Each request's method, path, and the email of the caller it named.
        self.request_callers: list[tuple[str, str, str]] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.fail_on: tuple[str, str, int, int] | None = None
        self.refuse_row: Callable[[dict], str | None] | None = None
        # A sharing change (`PATCH /cabling/connections/{id}`) answered with this status
        # and an error body instead of being made, as cabling refuses one (TOPO-SHARE-4).
        self.refuse_sharing: int | None = None
        # The reason a fork create refused for a held port stores (RES-FORK-21): cabling
        # answers `port_claimed`; another value stands in for a refusal of another kind.
        self.refusal_reason = "port_claimed"
        self._fail_seen = 0
        self._users_by_id: dict[str, dict] = {}
        self._routes = [(re.compile(pattern), handler) for pattern, handler in self._route_table()]
        self.on_request: Callable[[httpx.Request], httpx.Response | None] | None = None
        self.users["admin"] = {
            "id": self._id(),
            "username": "admin",
            "email": "admin@example.com",
            "role": "superadmin",
        }
        self.groups["Not Grouped"] = {"id": self._id(), "members": [], "description": ""}
        self.device_groups["No Pool"] = {
            "id": self._id(),
            "devices": set(),
            "permissions": set(),
        }

    # The accounts and devices the manual's story reads that the shrunk catalog of the
    # seed tests lacks (seedtools/manual.py): Lab Bravo users and admins past it, and
    # four routers, two load balancers, two servers, and two storage devices in Lab
    # Bravo, named to sort before every catalog device of their kind.
    STORY_ACCOUNTS = ("admin1", "admin2", "admin3", "admin4", "user2", "user5", "user8", "user11")
    STORY_DEVICES = (
        *(f"AAA-RTR - 10.9.0.{i}" for i in range(1, 5)),
        "AAA-LB - 10.9.1.1",
        "AAA-LB - 10.9.1.2",
        "AAA-SRV - 10.9.2.1",
        "AAA-SRV - 10.9.2.2",
        "AAA-STG - 10.9.3.1",
        "AAA-STG - 10.9.3.2",
    )

    def add_story_population(self) -> None:
        """Add STORY_ACCOUNTS (those missing) and STORY_DEVICES to a seeded stack, the
        devices on its first device template, each with ports eth1 to eth32, in Lab
        Bravo. `newcomer` (the manual's own account) is not registered and its sign-in
        is refused until it is, as on a stack that never ran the story."""
        with self.lock:
            for username in self.STORY_ACCOUNTS:
                if username not in self.users:
                    role = "admin" if username.startswith("admin") else "user"
                    self.users[username] = {
                        "id": self._id(),
                        "username": username,
                        "email": f"{username}@herd.dev",
                        "role": role,
                    }
            template = next(t for t in self.templates.values() if t["template_type"] == "device")
            bravo = self.device_groups["Lab Bravo"]["devices"]
            for name in self.STORY_DEVICES:
                device = {
                    "id": self._id(),
                    "name": name,
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                    "field_data": {"ip": name.split(" - ")[1]},
                }
                self.devices[device["id"]] = device
                self.ports[device["id"]] = [f"eth{i}" for i in range(1, 33)]
                bravo.add(device["id"])
            self.closed_emails.add("newcomer@herd.dev")

    def new_id(self) -> str:
        """A fresh id from the fake's counter, for a row a test adds by hand."""
        with self.lock:
            return self._id()

    def reservations_with_purpose(self, purpose: str) -> list[dict]:
        return [r for r in self.reservations.values() if r.get("purpose") == purpose]

    def _id(self) -> str:
        self._last_id += 1
        return str(uuid.UUID(int=self._last_id))

    _POPULATION = (
        "users",
        "groups",
        "drivers",
        "templates",
        "devices",
        "device_creators",
        "ports",
        "connections",
        "topologies",
        "device_groups",
        "reservations",
        "secrets",
        "hypervisors",
        "config_versions",
        "forks",
        "notifications",
        "notification_events",
        "profile_filters",
        "closed_emails",
        "device_plans",
    )

    def clone(self) -> FakeStack:
        other = FakeStack()
        with self.lock:
            for name in self._POPULATION:
                setattr(other, name, copy.deepcopy(getattr(self, name)))
            other._last_id = self._last_id
            other.provision_outcome = self.provision_outcome
            other.now = self.now
        return other

    def client(self) -> httpx.Client:
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        client.headers["Authorization"] = "Bearer fake"
        return client

    # -- dispatch ------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            if self.on_request is not None:
                early = self.on_request(request)
                if early is not None:
                    return early
            with self.lock:
                return self._handle(request)
        finally:
            with self.lock:
                self.in_flight -= 1

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api")
        method = request.method
        self.requests.append((method, path))
        if self.fail_on is not None:
            fail_method, fail_route, from_count, status = self.fail_on
            if method == fail_method and re.fullmatch(fail_route, path):
                self._fail_seen += 1
                if self._fail_seen >= from_count:
                    return httpx.Response(status, json={"detail": "injected failure"})
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        body: object = None
        if request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content or b"null")
        caller = self._caller(request.headers.get("authorization", ""))
        self.request_callers.append((method, path, caller["email"]))
        for pattern, handler in self._routes:
            match = pattern.fullmatch(f"{method} {path}")
            if match:
                return handler(
                    body=body, query=query, raw=request.content, caller=caller, **match.groupdict()
                )
        return httpx.Response(404, json={"detail": f"fake has no route {method} {path}"})

    def _route_table(self):
        return [
            (r"POST /auth/login", self._login),
            (r"GET /auth/me", lambda caller, **_: httpx.Response(200, json=caller)),
            (r"POST /auth/register", self._register),
            (r"PUT /auth/users/(?P<uid>[^/]+)/role", self._set_role),
            (r"GET /auth/users", self._list_users),
            (r"POST /auth/groups", self._create_group),
            (r"GET /auth/groups", self._list_groups),
            (r"POST /auth/groups/(?P<gid>[^/]+)/members", self._add_member),
            (r"POST /auth/groups/(?P<gid>[^/]+)/members/bulk-remove", self._remove_members),
            (r"POST /inventory/drivers", self._create_driver),
            (r"GET /inventory/drivers", self._list_drivers),
            (r"POST /inventory/templates", self._create_template),
            (r"GET /inventory/templates", self._list_templates),
            (r"PUT /inventory/templates/(?P<tid>[^/]+)", self._update_template),
            (r"POST /inventory/devices", self._create_device),
            (r"GET /inventory/devices", self._list_devices),
            (r"GET /inventory/devices/(?P<did>[^/]+)", self._get_device),
            (r"PUT /inventory/drivers/(?P<did>[^/]+)/file", self._replace_driver_file),
            (r"GET /inventory/devices/(?P<did>[^/]+)/ports", self._list_ports),
            (r"POST /inventory/devices/(?P<did>[^/]+)/ports/bulk", self._create_ports),
            (r"POST /inventory/device-groups", self._create_device_group),
            (r"GET /inventory/device-groups", self._list_device_groups),
            (r"GET /inventory/device-groups/(?P<gid>[^/]+)", self._get_device_group),
            (r"POST /inventory/device-groups/(?P<gid>[^/]+)/devices/bulk", self._group_devices),
            (
                r"POST /inventory/device-groups/(?P<gid>[^/]+)/devices/bulk-remove",
                self._ungroup_devices,
            ),
            (
                r"POST /inventory/device-groups/(?P<gid>[^/]+)/permissions/bulk",
                self._permit,
            ),
            (r"GET /cabling/connections", self._list_connections),
            (r"POST /cabling/connections", self._create_connection),
            (r"POST /cabling/connections/bulk", self._create_connections_bulk),
            (r"GET /cabling/connections/(?P<cid>[^/]+)/sharing-chain", self._sharing_chain),
            (r"PATCH /cabling/connections/(?P<cid>[^/]+)", self._change_sharing),
            (r"GET /cabling/topologies", self._list_topologies),
            (r"POST /cabling/topologies", self._create_topology),
            (r"GET /cabling/topologies/(?P<tid>[^/]+)", self._get_topology),
            (r"PUT /cabling/topologies/(?P<tid>[^/]+)", self._save_topology),
            (
                r"POST /cabling/topologies/(?P<tid>[^/]+)/validate",
                lambda **_: httpx.Response(200, json={"valid": True}),
            ),
            (r"GET /reservations/", self._list_reservations),
            (r"POST /reservations/", self._create_reservation),
            (r"GET /reservations/(?P<rid>[^/]+)", self._get_reservation),
            (r"DELETE /reservations/(?P<rid>[^/]+)", self._cancel_reservation),
            (r"PUT /reservations/(?P<rid>[^/]+)/release", self._release_reservation),
            (r"PATCH /reservations/(?P<rid>[^/]+)/purpose-category", self._set_category),
            (r"PATCH /reservations/(?P<rid>[^/]+)", self._patch_reservation),
            (r"GET /reservations/(?P<rid>[^/]+)/fork", self._get_fork),
            (r"GET /reservations/(?P<rid>[^/]+)/fork/versions/(?P<vid>[^/]+)", self._get_version),
            (r"POST /reservations/(?P<rid>[^/]+)/fork/save", self._save_fork),
            (r"PUT /reservations/(?P<rid>[^/]+)/fork/canvas", self._put_fork_canvas),
            (
                r"POST /reservations/(?P<rid>[^/]+)/fork/versions/(?P<vid>[^/]+)/restore",
                self._restore_fork,
            ),
            (r"GET /reservations/(?P<rid>[^/]+)/wiring-status", self._wiring_status),
            (
                r"POST /reservations/admin/purpose-review/(?P<rid>[^/]+)/classify",
                self._classify,
            ),
            (r"POST /reservations/admin/purpose-review/(?P<rid>[^/]+)/dismiss", self._dismiss),
            (r"GET /inventory/devices/(?P<did>[^/]+)/config-versions", self._list_versions),
            (r"POST /inventory/devices/(?P<did>[^/]+)/config-versions", self._create_version),
            (
                r"POST /inventory/devices/(?P<did>[^/]+)/config-versions/(?P<vid>[^/]+)/restore",
                self._restore_version,
            ),
            (r"GET /notifications/notifications", self._list_notifications),
            (r"PATCH /notifications/notifications/(?P<nid>[^/]+)/read", self._read_notification),
            (r"GET /notifications/notifications/preferences", self._get_events),
            (r"PUT /notifications/notifications/preferences", self._put_events),
            (r"GET /user-profile/preferences", self._get_profile),
            (r"PATCH /user-profile/preferences", self._patch_profile),
            (r"PUT /reservations/(?P<rid>[^/]+)/long-running", self._declare_long_running),
            (r"POST /secrets/secrets", self._create_secret),
            (
                r"GET /secrets/secrets",
                lambda **_: httpx.Response(200, json=list(self.secrets.values())),
            ),
            (r"POST /inventory/hypervisors", self._create_hypervisor),
            (r"GET /inventory/hypervisors", self._list_hypervisors),
            (r"GET /ai/status", lambda **_: httpx.Response(200, json=self.ai_status)),
            (r"GET /ai/admin/plans", self._list_plans),
            (r"POST /ai/admin/plans", self._draft_plan),
            (r"POST /ai/admin/plans/table", self._draft_plan_from_table),
            (r"GET /ai/admin/plans/(?P<pid>[^/]+)", self._get_plan),
            (r"POST /ai/admin/plans/(?P<pid>[^/]+)/confirm", self._confirm_plan),
        ]

    @staticmethod
    def _page(items: list, query: dict) -> httpx.Response:
        skip = int(query.get("skip", 0))
        limit = int(query.get("limit", 50))
        return httpx.Response(200, json={"items": items[skip : skip + limit], "total": len(items)})

    # -- auth ----------------------------------------------------------------------

    def _login(self, body, **_):
        if body["email"] in self.closed_emails:
            return httpx.Response(401, json={"detail": "Invalid credentials"})
        return httpx.Response(200, json={"access_token": f"t:{body['email']}"})

    def _caller(self, authorization: str) -> dict:
        email = authorization.removeprefix("Bearer t:")
        if email != authorization:
            for user in self.users.values():
                if user["email"] == email:
                    return user
        return self.users["admin"]

    def _register(self, body, **_):
        if any(
            u["email"] == body["email"] or u["username"] == body["username"]
            for u in self.users.values()
        ):
            return httpx.Response(409, json={"detail": "Email or username already exists"})
        user = {
            "id": self._id(),
            "username": body["username"],
            "email": body["email"],
            "role": "user",
        }
        self.users[body["username"]] = user
        self.groups["Not Grouped"]["members"].append(user["id"])
        self.closed_emails.discard(body["email"])
        return httpx.Response(201, json=user)

    def _user_by_id(self, uid: str) -> dict | None:
        if len(self._users_by_id) != len(self.users):
            self._users_by_id = {u["id"]: u for u in self.users.values()}
        return self._users_by_id.get(uid)

    def _set_role(self, body, uid, **_):
        user = self._user_by_id(uid)
        if user is None:
            return httpx.Response(404, json={"detail": "User not found"})
        user["role"] = body["role"]
        return httpx.Response(200, json=user)

    def _list_users(self, query, **_):
        return self._page(list(self.users.values()), query)

    def _create_group(self, body, **_):
        if body["name"] in self.groups:
            return httpx.Response(409, json={"detail": "exists"})
        group = {"id": self._id(), "members": [], "description": body.get("description", "")}
        self.groups[body["name"]] = group
        return httpx.Response(201, json={"id": group["id"], "name": body["name"]})

    def _list_groups(self, query, **_):
        items = [{"id": g["id"], "name": n} for n, g in self.groups.items()]
        return self._page(items, query)

    def _group_by_id(self, table: dict, gid: str) -> dict | None:
        return next((g for g in table.values() if g["id"] == gid), None)

    def _add_member(self, body, gid, **_):
        group = self._group_by_id(self.groups, gid)
        if group is None or self._user_by_id(body["user_id"]) is None:
            return httpx.Response(404, json={"detail": "not found"})
        if body["user_id"] in group["members"]:
            return httpx.Response(409, json={"detail": "already a member"})
        group["members"].append(body["user_id"])
        not_grouped = self.groups["Not Grouped"]
        if group is not not_grouped and body["user_id"] in not_grouped["members"]:
            not_grouped["members"].remove(body["user_id"])
        return httpx.Response(201, json={"user_id": body["user_id"]})

    def _remove_members(self, body, gid, **_):
        group = self._group_by_id(self.groups, gid)
        removed = [u for u in body["user_ids"] if u in group["members"]]
        group["members"] = [u for u in group["members"] if u not in removed]
        return httpx.Response(
            200, json={"removed": len(removed), "not_found": len(body["user_ids"]) - len(removed)}
        )

    # -- inventory -----------------------------------------------------------------

    def _create_driver(self, raw: bytes, **_):
        # A multipart form: read the two text fields out of the raw body.
        name = re.search(rb'name="name"\r\n\r\n([^\r]*)\r\n', raw).group(1).decode()
        kind = re.search(rb'name="connection_type"\r\n\r\n([^\r]*)\r\n', raw).group(1)
        if name in self.drivers:
            return httpx.Response(409, json={"detail": "exists"})
        driver = {"id": self._id(), "name": name, "connection_type": kind.decode()}
        self.drivers[name] = driver
        return httpx.Response(201, json=driver)

    def _list_drivers(self, query, **_):
        return self._page(list(self.drivers.values()), query)

    def _create_template(self, body, **_):
        if body["name"] in self.templates:
            return httpx.Response(409, json={"detail": "exists"})
        template = {"id": self._id(), "icon": None, **body}
        self.templates[body["name"]] = template
        return httpx.Response(201, json=template)

    def _update_template(self, body, tid, **_):
        # Only the fields the body names change (INV-TPL-15); the seed renames nothing.
        template = next((t for t in self.templates.values() if t["id"] == tid), None)
        if template is None:
            return httpx.Response(404, json={"detail": "Template not found"})
        template.update(body)
        return httpx.Response(200, json=template)

    def _list_templates(self, query, **_):
        kind = query.get("template_type")
        items = [t for t in self.templates.values() if kind is None or t["template_type"] == kind]
        return self._page(items, query)

    def _create_device(self, body, caller, **_):
        if any(d["name"] == body["name"] for d in self.devices.values()):
            return httpx.Response(409, json={"detail": "exists"})
        device = {"id": self._id(), **body}
        self.devices[device["id"]] = device
        self.device_creators[device["id"]] = caller["username"]
        self.ports[device["id"]] = []
        self.device_groups["No Pool"]["devices"].add(device["id"])
        return httpx.Response(201, json=self._device_answer(device))

    def _device_answer(self, device: dict) -> dict:
        return {**device, "created_by_name": self.device_creators.get(device["id"])}

    def _list_devices(self, query, caller, **_):
        # A non-admin in no user group but "Not Grouped" sees no device (INV-VIS-1);
        # every other caller sees every device (the fake models no grant).
        grouped = any(
            caller["id"] in g["members"] for n, g in self.groups.items() if n != "Not Grouped"
        )
        if caller.get("role") == "user" and not grouped:
            return self._page([], query)
        listed = [
            {"status": "AVAILABLE", "topology_type": "PHYSICAL", **self._device_answer(d)}
            for d in self.devices.values()
        ]
        return self._page(listed, query)

    def _get_device(self, did, **_):
        if did not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        return httpx.Response(200, json=self._device_answer(self.devices[did]))

    def _replace_driver_file(self, did, **_):
        driver = next((d for d in self.drivers.values() if d["id"] == did), None)
        if driver is None:
            return httpx.Response(404, json={"detail": "Driver not found"})
        return httpx.Response(200, json=driver)

    def _list_ports(self, did, **_):
        return httpx.Response(200, json=[{"name": n} for n in self.ports[did]])

    def _create_ports(self, body, did, **_):
        start = body["starting_index"]
        names = [f"{body['name_prefix']}{i}" for i in range(start, start + body["instances"])]
        self.ports[did].extend(names)
        return httpx.Response(201, json=[{"name": n} for n in names])

    def _create_device_group(self, body, **_):
        if body["name"] in self.device_groups:
            return httpx.Response(409, json={"detail": "exists"})
        group = {"id": self._id(), "devices": set(), "permissions": set()}
        self.device_groups[body["name"]] = group
        return httpx.Response(201, json={"id": group["id"], "name": body["name"]})

    def _list_device_groups(self, query, **_):
        items = [
            {"id": g["id"], "name": n, "device_count": len(g["devices"])}
            for n, g in self.device_groups.items()
        ]
        return self._page(items, query)

    def _get_device_group(self, gid, **_):
        group = self._group_by_id(self.device_groups, gid)
        if group is None:
            return httpx.Response(404, json={"detail": "Device group not found"})
        devices = [{"device_id": d} for d in sorted(group["devices"])]
        return httpx.Response(200, json={"id": gid, "devices": devices})

    def _group_devices(self, body, gid, **_):
        group = self._group_by_id(self.device_groups, gid)
        new = [d for d in body["device_ids"] if d not in group["devices"]]
        group["devices"].update(new)
        return httpx.Response(
            200, json={"added": len(new), "skipped": len(body["device_ids"]) - len(new)}
        )

    def _ungroup_devices(self, body, gid, **_):
        group = self._group_by_id(self.device_groups, gid)
        gone = [d for d in body["device_ids"] if d in group["devices"]]
        group["devices"].difference_update(gone)
        return httpx.Response(
            200, json={"removed": len(gone), "not_found": len(body["device_ids"]) - len(gone)}
        )

    def _permit(self, body, gid, **_):
        group = self._group_by_id(self.device_groups, gid)
        new = [g for g in body["user_group_ids"] if g not in group["permissions"]]
        group["permissions"].update(new)
        return httpx.Response(
            200, json={"added": len(new), "skipped": len(body["user_group_ids"]) - len(new)}
        )

    # -- cabling -------------------------------------------------------------------

    def _list_connections(self, query, **_):
        device = query.get("device_id")
        items = [
            c
            for c in self.connections
            if device is None or device in (c["device_a_id"], c["device_b_id"])
        ]
        return self._page(items, query)

    def device_group_names(self, device_id: str) -> set[str]:
        """The device groups the fake holds `device_id` in."""
        return {n for n, g in self.device_groups.items() if device_id in g["devices"]}

    def _connection_refusal(self, row: dict) -> str | None:
        if row["device_a_id"] == row["device_b_id"] and row["port_a"] == row["port_b"]:
            return "Cannot connect a port to itself"
        if self.enforce_device_group_boundaries:
            a = self.device_group_names(row["device_a_id"])
            b = self.device_group_names(row["device_b_id"])
            if a and b and a.isdisjoint(b):
                return (
                    "Devices belong to different device groups and share none; "
                    "cross-group cabling is disabled."
                )
        if self.refuse_row is not None:
            return self.refuse_row(row)
        return None

    def _create_connection(self, body, **_):
        refusal = self._connection_refusal(body)
        if refusal:
            return httpx.Response(422, json={"detail": refusal})
        row = {"id": self._id(), **body}
        self.connections.append(row)
        return httpx.Response(201, json=row)

    def _create_connections_bulk(self, body, **_):
        rows = []
        created = 0
        for index, item in enumerate(body["items"]):
            refusal = self._connection_refusal(item)
            if refusal:
                rows.append(
                    {"index": index, "status": "rejected", "connection_id": None, "error": refusal}
                )
                continue
            row = {"id": self._id(), **item}
            self.connections.append(row)
            created += 1
            rows.append(
                {"index": index, "status": "created", "connection_id": row["id"], "error": None}
            )
        return httpx.Response(
            200, json={"created": created, "rejected": len(rows) - created, "rows": rows}
        )

    def _device_kind(self, device_id: str) -> str | None:
        """The `connection_type` of the device's template's driver, as inventory
        reports it to cabling; None for a device or driver the fake does not hold."""
        device = self.devices.get(device_id)
        template = next(
            (t for t in self.templates.values() if device and t["id"] == device["template_id"]),
            None,
        )
        driver = next(
            (d for d in self.drivers.values() if template and d["id"] == template.get("driver_id")),
            None,
        )
        return driver["connection_type"] if driver else None

    def _chain(self, cid: str) -> tuple[dict | None, dict]:
        """The connection and its chain read (TOPO-SHARE-9). The fake walks no
        driverless device: a chain is the cable itself, and it is shareable when both
        its ends are distinct Layer 2 switches (TOPO-SHARE-3)."""
        row = next((c for c in self.connections if c["id"] == cid), None)
        if row is None:
            return None, {}
        ends = sorted({row["device_a_id"], row["device_b_id"]})
        shareable = len(ends) == 2 and all(self._device_kind(d) == "Layer 2 Switch" for d in ends)
        refusal = None
        if not shareable:
            refusal = {
                "error": "sharing_not_switch_to_switch",
                "message": "refused",
                "device_ids": ends,
            }
        chain = {
            "connection_ids": [cid],
            "end_device_ids": ends,
            "shareable": shareable,
            "refusal": refusal,
        }
        return row, chain

    def _sharing_chain(self, cid, **_):
        row, chain = self._chain(cid)
        if row is None:
            return httpx.Response(404, json={"detail": "Connection not found"})
        return httpx.Response(200, json=chain)

    def _change_sharing(self, body, cid, caller, **_):
        row, chain = self._chain(cid)
        if row is None:
            return httpx.Response(404, json={"detail": "Connection not found"})
        if set(body) != {"sharing", "connection_ids"} or body["sharing"] not in (
            "shared",
            "exclusive",
        ):
            return httpx.Response(422, json={"detail": "invalid body"})
        if sorted(body["connection_ids"]) != chain["connection_ids"]:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "error": "sharing_chain_differs",
                        "message": "refused",
                        "connection_ids": chain["connection_ids"],
                    }
                },
            )
        if body["sharing"] == "shared" and not chain["shareable"]:
            return httpx.Response(422, json={"detail": chain["refusal"]})
        if self.refuse_sharing is not None:
            detail = {"error": "sharing_ports_wired", "message": "refused", "held": []}
            return httpx.Response(self.refuse_sharing, json={"detail": detail})
        if row.get("sharing", "exclusive") != body["sharing"]:
            row["sharing"] = body["sharing"]
            row["modified_by"] = caller["username"]
        return httpx.Response(200, json={"sharing": "exclusive", **row})

    def _list_topologies(self, query, caller, **_):
        items = [
            {k: v for k, v in t.items() if k != "canvas_data"}
            for t in self.topologies.values()
            if not self.topology_owner_filter
            or query.get("owner") != "mine"
            or t.get("created_by") == caller["id"]
        ]
        return self._page(items, query)

    def _create_topology(self, body, caller, **_):
        topology = {
            "id": self._id(),
            "name": body["name"],
            "revision": 0,
            "created_by": caller["id"],
            "created_at": self._stamp(),
        }
        self.topologies[topology["id"]] = topology
        return httpx.Response(201, json=topology)

    def _get_topology(self, tid, **_):
        if tid not in self.topologies:
            return httpx.Response(404, json={"detail": "Topology not found"})
        return httpx.Response(200, json=self.topologies[tid])

    def _save_topology(self, body, tid, **_):
        # The save precondition as cabling judges it (TOPO-EDIT-7, issue #1813): a
        # named revision must be the stored one; a canvas naming none goes only
        # onto a topology with no canvas stored.
        topology = self.topologies[tid]
        body = dict(body)
        expected = body.pop("expected_revision", None)
        stored = topology.get("revision", 0)
        if expected is not None and expected != stored:
            return httpx.Response(
                409, json={"detail": {"error": "topology_changed", "current_revision": stored}}
            )
        if expected is None and "canvas_data" in body and topology.get("canvas_data") is not None:
            return httpx.Response(428, json={"detail": {"error": "revision_required"}})
        topology.update(body)
        topology["revision"] = stored + 1
        return httpx.Response(200, json=topology)

    # -- reservations (the FRR demo's) ------------------------------------------------

    def _list_reservations(self, query, caller, **_):
        own = [r for r in self.reservations.values() if r.get("user_id") == caller["id"]]
        return self._page(own, query)

    def _create_reservation(self, body, caller, **_):
        dynamic = [
            {"id": self._id(), "template_id": d["template_id"]}
            for d in body.get("dynamic_requests", [])
        ]
        later = (
            self.now is not None
            and body.get("start_time")
            and datetime.fromisoformat(body["start_time"]) > self.now + timedelta(minutes=5)
        )
        reservation = {
            "id": self._id(),
            "user_id": caller["id"],
            "status": "PENDING_PROVISION" if dynamic else "PENDING" if later else "ACTIVE",
            "device_ids": body["device_ids"],
            "topology_id": body.get("topology_id"),
            "purpose": body.get("purpose"),
            "purpose_category": body.get("purpose_category"),
            "start_time": body.get("start_time"),
            "end_time": body.get("end_time"),
            "dynamic_requests": dynamic,
            "long_running_declared_at": None,
            "long_running_note": None,
            "purpose_suggestion": None,
            "purpose_suggestion_dismissed_at": None,
            "wiring_refusal": None,
        }
        self.reservations[reservation["id"]] = reservation
        self._notify(caller["id"], "Reservation confirmed", reservation["id"])
        if reservation["status"] == "ACTIVE" and self._trunk_needs(reservation):
            self._activate_fork(reservation)
        return httpx.Response(201, json=reservation)

    def _owned(self, rid: str, caller: dict) -> dict | None:
        reservation = self.reservations.get(rid)
        if reservation is None or reservation.get("user_id", caller["id"]) != caller["id"]:
            return None
        return reservation

    def _get_reservation(self, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if reservation["status"] == "PENDING_PROVISION":
            reservation["status"] = self.provision_outcome
            if self.provision_outcome == "ACTIVE":
                instances = [self._id() for _ in reservation["dynamic_requests"]]
                reservation["device_ids"] = reservation["device_ids"] + instances
        if reservation.get("wiring_refusal") is not None:
            if reservation["status"] != "ACTIVE":
                return httpx.Response(200, json={**reservation, "wiring_refusal": None})
            self._activate_fork(reservation)
        return httpx.Response(200, json=reservation)

    def _cancel_reservation(self, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if reservation["status"] in ("PENDING", "PENDING_PROVISION", "ACTIVE"):
            reservation["status"] = "CANCELLED"
        return httpx.Response(204)

    def _release_reservation(self, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if reservation["status"] == "ACTIVE":
            reservation["status"] = "COMPLETED"
        return httpx.Response(200, json=reservation)

    def _set_category(self, body, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        reservation["purpose_category"] = body["purpose_category"]
        return httpx.Response(200, json=reservation)

    def _declare_long_running(self, body, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if reservation["status"] not in ("PENDING", "ACTIVE"):
            return httpx.Response(409, json={"detail": "not pending or active"})
        reservation["long_running_declared_at"] = "2026-12-12T00:00:00Z"
        reservation["long_running_note"] = body["note"]
        return httpx.Response(200, json=reservation)

    # -- secrets and hypervisors (the manual's sample hypervisor) ------------------------

    def _create_secret(self, body, **_):
        if body["name"] in self.secrets:
            return httpx.Response(409, json={"detail": "A secret with this name already exists"})
        secret = {
            "id": self._id(),
            "name": body["name"],
            "type": body["type"],
            "description": body.get("description"),
        }
        self.secrets[body["name"]] = secret
        return httpx.Response(201, json=secret)

    def _create_hypervisor(self, body, **_):
        if body["name"] in self.hypervisors:
            return httpx.Response(409, json={"detail": "exists"})
        hypervisor = {"id": self._id(), "enabled": True, **body}
        self.hypervisors[body["name"]] = hypervisor
        return httpx.Response(201, json=hypervisor)

    def _list_hypervisors(self, query, **_):
        return self._page(list(self.hypervisors.values()), query)

    # -- the manual's story (seedtools/manual.py's later pieces) ------------------------

    def _stamp(self) -> str:
        """A creation time that grows with the id counter, so order by time is order made."""
        return (datetime(2026, 12, 12) + timedelta(seconds=self._last_id)).isoformat() + "Z"

    def _notify(
        self, user_id: str, title: str, reservation_id: str, event: str | None = None
    ) -> None:
        data = {"reservation_id": reservation_id}
        if event is not None:
            data["event"] = event
        self.notifications.append(
            {
                "id": self._id(),
                "user_id": user_id,
                "event_type": title.lower().replace(" ", "."),
                "title": title,
                "data": data,
                "read_at": None,
                "created_at": self._stamp(),
            }
        )

    def _patch_reservation(self, body, rid, caller, **_):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if "end_time" in body and body["end_time"] != reservation["end_time"]:
            reservation["end_time"] = body["end_time"]
            self._notify(caller["id"], "Reservation updated", rid)
        return httpx.Response(200, json=reservation)

    def _fork_of(self, rid: str, caller: dict, create: bool = False):
        reservation = self._owned(rid, caller)
        if reservation is None:
            return None, httpx.Response(404, json={"detail": "Reservation not found"})
        fork = self.forks.get(rid)
        if fork is None and create and reservation.get("wiring_refusal") is not None:
            if not self._activate_fork(reservation):
                return None, httpx.Response(503, json={"detail": "Cabling refused the fork"})
            fork = self.forks.get(rid)
        if fork is None:
            if not create or reservation["status"] != "ACTIVE":
                return None, httpx.Response(404, json={"detail": "Fork not found"})
            parent = self.topologies.get(reservation.get("topology_id") or "", {})
            canvas = copy.deepcopy(parent.get("canvas_data") or {"nodes": [], "edges": []})
            fork = {"id": self._id(), "versions": [], "draft": canvas, "marker": None}
            fork["versions"].append(self._version(fork, canvas))
            self.forks[rid] = fork
        return fork, None

    def _trunk_ends(self, canvas: dict | None) -> set[tuple[str, str]]:
        """The port claims the fake models, and only these: for each L1 line of the
        canvas whose two devices are cabled to two different devices made on the sample
        patch switch's template, the ends of every cable between those two (a trunk
        between two transit switches, the held-port piece's shape; the standard seed
        and the other pieces build none, so no other booking claims a port here). A
        `shared` cable is never claimed (BB-SHARE-1)."""
        canvas = canvas or {}
        patch = {
            t["id"]
            for t in self.templates.values()
            if t.get("name") == "Manual sample patch switch"
        }
        transit = {d["id"] for d in self.devices.values() if d.get("template_id") in patch}
        node_device = {
            n["id"]: ((n.get("data") or {}).get("device") or {}).get("id")
            for n in canvas.get("nodes") or []
        }

        def neighbours(device: str | None) -> set[str]:
            return {
                c["device_b_id"] if c["device_a_id"] == device else c["device_a_id"]
                for c in self.connections
                if device in (c["device_a_id"], c["device_b_id"])
            } & transit

        ends: set[tuple[str, str]] = set()
        for edge in canvas.get("edges") or []:
            if (edge.get("data") or {}).get("layer") != "L1":
                continue
            for x in neighbours(node_device.get(edge.get("source"))):
                for y in neighbours(node_device.get(edge.get("target"))) - {x}:
                    for c in self.connections:
                        if c.get("sharing") == "shared":
                            continue
                        if {c["device_a_id"], c["device_b_id"]} == {x, y}:
                            ends |= {
                                (c["device_a_id"], c["port_a"]),
                                (c["device_b_id"], c["port_b"]),
                            }
        return ends

    def _trunk_needs(self, reservation: dict) -> set[tuple[str, str]]:
        parent = self.topologies.get(reservation.get("topology_id") or "", {})
        return self._trunk_ends(parent.get("canvas_data"))

    def _held_by_others(self, rid: str) -> set[tuple[str, str]]:
        held: set[tuple[str, str]] = set()
        for other, fork in self.forks.items():
            if other != rid and self.reservations[other]["status"] == "ACTIVE":
                held |= self._trunk_ends(fork["versions"][-1]["canvas_data"])
        return held

    def _activate_fork(self, reservation: dict) -> bool:
        """Cabling's fork create for an ACTIVE reservation, at activation, by the sweep,
        or on read: refused while another ACTIVE booking's fork holds a port its lines
        need, which stores `wiring_refusal` (a port claim, retried) and, the first time,
        tells the owner (RES-FORK-21, RES-FORK-23); otherwise the fork is made from the
        topology and the refusal cleared. True when the fork exists after it."""
        rid = reservation["id"]
        held = self._trunk_needs(reservation) & self._held_by_others(rid)
        if held:
            if reservation.get("wiring_refusal") is None:
                reservation["wiring_refusal"] = {
                    "reason": self.refusal_reason,
                    "retrying": True,
                    "ports": [],
                    "other_ports": len(held),
                    "refused_at": self._stamp(),
                }
                self._notify(
                    reservation["user_id"],
                    "Wiring not set up",
                    rid,
                    event="reservation.wiring_refused",
                )
            return False
        reservation["wiring_refusal"] = None
        if rid not in self.forks:
            parent = self.topologies.get(reservation.get("topology_id") or "", {})
            canvas = copy.deepcopy(parent.get("canvas_data") or {"nodes": [], "edges": []})
            fork = {"id": self._id(), "versions": [], "draft": canvas, "marker": None}
            fork["versions"].append(self._version(fork, canvas))
            self.forks[rid] = fork
        return True

    def _put_fork_canvas(self, body, rid, caller, **_):
        fork, refusal = self._live_fork(rid, caller)
        if refusal is not None:
            return refusal
        fork["draft"] = copy.deepcopy(body["canvas_data"])
        return httpx.Response(200, json={"id": fork["id"], "valid": True, "invalid_edges": []})

    def _version(self, fork: dict, canvas: dict) -> dict:
        return {
            "id": self._id(),
            "fork_id": fork["id"],
            "version_number": len(fork["versions"]) + 1,
            "restored_from_id": fork["marker"],
            "canvas_data": copy.deepcopy(canvas),
        }

    def _get_fork(self, rid, caller, **_):
        fork, refusal = self._fork_of(rid, caller, create=True)
        if refusal is not None:
            return refusal
        versions = [
            {k: v for k, v in version.items() if k != "canvas_data"}
            for version in reversed(fork["versions"])
        ]
        return httpx.Response(
            200,
            json={
                "id": fork["id"],
                "reservation_id": rid,
                "canvas_data": fork["draft"],
                "draft_restored_from_id": fork["marker"],
                "versions": versions,
            },
        )

    def _get_version(self, rid, vid, caller, **_):
        fork, refusal = self._fork_of(rid, caller)
        if refusal is not None:
            return refusal
        version = next((v for v in fork["versions"] if v["id"] == vid), None)
        if version is None:
            return httpx.Response(404, json={"detail": "Version not found"})
        return httpx.Response(200, json=version)

    def _live_fork(self, rid: str, caller: dict):
        fork, refusal = self._fork_of(rid, caller)
        if refusal is not None:
            return None, refusal
        if self.reservations[rid]["status"] != "ACTIVE":
            return None, httpx.Response(409, json={"detail": "requires ACTIVE"})
        return fork, None

    def _save_fork(self, body, rid, caller, **_):
        fork, refusal = self._live_fork(rid, caller)
        if refusal is not None:
            return refusal
        version = self._version(fork, body["canvas_data"])
        fork["versions"].append(version)
        fork["draft"], fork["marker"] = copy.deepcopy(body["canvas_data"]), None
        return httpx.Response(
            200,
            json={
                "fork_id": fork["id"],
                "version_number": version["version_number"],
                "released": [],
                "built": [],
            },
        )

    def _restore_fork(self, rid, vid, caller, **_):
        fork, refusal = self._live_fork(rid, caller)
        if refusal is not None:
            return refusal
        version = next((v for v in fork["versions"] if v["id"] == vid), None)
        if version is None:
            return httpx.Response(404, json={"detail": "Version not found"})
        fork["draft"], fork["marker"] = copy.deepcopy(version["canvas_data"]), vid
        return httpx.Response(
            200,
            json={
                "id": fork["id"],
                "valid": True,
                "invalid_edges": [],
                "draft_restored_from_id": vid,
            },
        )

    def _wiring_status(self, rid, caller, **_):
        """The rows a reconcile of the fork's latest version would leave: each L1 edge
        one ACTIVE l1 row, each L2 edge one ACTIVE l2 row, except an L1 edge whose two
        devices are both cabled to one device carrying `mock_fail_actions` naming
        `connect_ports` (a refusing patch switch): a FAILED l1 row on that switch. No
        row until `wiring_reads_before_rows` reads have passed."""
        reservation = self._owned(rid, caller)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        fork = self.forks.get(rid)
        if self.wiring_reads_before_rows > 0 or fork is None:
            self.wiring_reads_before_rows -= 1
            return httpx.Response(
                200, json={"last_applied_fork_version": None, "connections": [], "frozen": False}
            )
        latest = fork["versions"][-1]
        canvas = latest["canvas_data"]
        node_device = {
            n["id"]: ((n.get("data") or {}).get("device") or {}).get("id")
            for n in canvas.get("nodes") or []
        }
        refusing = {
            d["id"]
            for d in self.devices.values()
            if "connect_ports" in str((d.get("field_data") or {}).get("mock_fail_actions", ""))
        }
        rows = []
        for edge in canvas.get("edges") or []:
            layer = (edge.get("data") or {}).get("layer")
            ends = {node_device.get(edge["source"]), node_device.get(edge["target"])}
            via = [
                switch
                for switch in refusing
                if all(
                    any(
                        {c["device_a_id"], c["device_b_id"]} == {end, switch}
                        for c in self.connections
                    )
                    for end in ends
                )
            ]
            if layer == "L1" and via:
                rows.append({"layer": "l1", "status": "FAILED", "switch_device_id": via[0]})
            elif layer in ("L1", "L2"):
                rows.append(
                    {"layer": layer.lower(), "status": "ACTIVE", "switch_device_id": "seeded"}
                )
        return httpx.Response(
            200,
            json={
                "last_applied_fork_version": latest["version_number"],
                "connections": rows,
                "frozen": reservation["status"] != "ACTIVE",
            },
        )

    def _classify(self, rid, **_):
        reservation = self.reservations.get(rid)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if reservation["status"] not in ("COMPLETED", "CANCELLED", "FAILED"):
            return httpx.Response(409, json={"detail": {"error": "not_eligible"}})
        if reservation.get("purpose_suggestion"):
            return httpx.Response(409, json={"detail": {"error": "already_suggested"}})
        if not self.classification_enabled:
            detail = {"error": "purpose_classification_disabled"}
            return httpx.Response(503, json={"detail": detail})
        if self.classify_outcome != "ok":
            return httpx.Response(
                200, json={"outcome": self.classify_outcome, "purpose_suggestion": None}
            )
        reservation["purpose_suggestion"] = {
            "distribution": [{"category": "other", "probability": 0.8}]
        }
        return httpx.Response(
            200, json={"outcome": "ok", "purpose_suggestion": reservation["purpose_suggestion"]}
        )

    def _dismiss(self, rid, **_):
        reservation = self.reservations.get(rid)
        if reservation is None:
            return httpx.Response(404, json={"detail": "Reservation not found"})
        if not reservation.get("purpose_suggestion"):
            return httpx.Response(409, json={"detail": "Reservation has no suggestion to accept"})
        reservation["purpose_suggestion_dismissed_at"] = "2026-12-12T00:00:00Z"
        return httpx.Response(200, json=reservation)

    def _list_versions(self, did, query, **_):
        versions = sorted(self.config_versions.get(did, []), key=lambda v: -v["version_number"])
        return self._page(versions, query)

    def _add_version(self, did: str, version: dict) -> httpx.Response:
        if did not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        versions = self.config_versions.setdefault(did, [])
        version.update(id=self._id(), version_number=len(versions) + 1)
        versions.append(version)
        return httpx.Response(201, json=version)

    def _create_version(self, body, did, caller, **_):
        version = {"config": body["config"], "description": body.get("description")}
        version.update(restored_from_id=None, author_name=caller["username"])
        return self._add_version(did, version)

    def _restore_version(self, body, did, vid, caller, **_):
        source = next((v for v in self.config_versions.get(did, []) if v["id"] == vid), None)
        if source is None:
            return httpx.Response(404, json={"detail": "Config version not found"})
        description = (body or {}).get(
            "description"
        ) or f"Restored from v{source['version_number']}"
        version = {"config": source["config"], "description": description}
        version.update(restored_from_id=vid, author_name=caller["username"])
        return self._add_version(did, version)

    def _list_notifications(self, query, caller, **_):
        # Newest first, paged by `offset` and `limit` (default 50, at most 200), as
        # the notifications service pages it.
        own = [n for n in reversed(self.notifications) if n["user_id"] == caller["id"]]
        unread = sum(1 for n in own if n["read_at"] is None)
        offset, limit = int(query.get("offset", 0)), min(int(query.get("limit", 50)), 200)
        page = own[offset : offset + limit]
        return httpx.Response(200, json={"items": page, "total": len(own), "unread": unread})

    def _read_notification(self, nid, caller, **_):
        found = next(
            (n for n in self.notifications if n["id"] == nid and n["user_id"] == caller["id"]),
            None,
        )
        if found is None:
            return httpx.Response(404, json={"detail": "Notification not found"})
        found["read_at"] = found["read_at"] or "2026-12-12T00:00:00Z"
        return httpx.Response(200, json=found)

    def _get_events(self, caller, **_):
        events = self.notification_events.get(caller["id"], {})
        return httpx.Response(200, json={"channels": {"in_app": True}, "events": events})

    def _put_events(self, body, caller, **_):
        events = self.notification_events.setdefault(caller["id"], {})
        events.update(body.get("events") or {})
        return httpx.Response(200, json={"channels": {"in_app": True}, "events": events})

    def _get_profile(self, caller, **_):
        filters = self.profile_filters.get(caller["id"], {})
        return httpx.Response(200, json={"saved_filters": filters, "page_sizes": {}, "extras": {}})

    def _patch_profile(self, body, caller, **_):
        filters = self.profile_filters.setdefault(caller["id"], {})
        filters.update(body.get("saved_filters") or {})
        return httpx.Response(200, json={"saved_filters": filters, "page_sizes": {}, "extras": {}})

    # -- the seeded population, ids replaced by names ---------------------------------

    # -- device plans (ai-orchestrator, on the scripted mock) ------------------------

    def _kept_plans(self, caller: dict) -> list[dict]:
        """The plans the caller may read, oldest first: an open one is its maker's, for 24
        hours (AI-PLAN-16)."""
        now = self.now or datetime.now(timezone.utc)
        return [
            p
            for p in self.device_plans
            if p["state"] != "open"
            or (
                p["person"] == caller["username"]
                and now - datetime.fromisoformat(p["created_at"]) <= timedelta(hours=24)
            )
        ]

    def _plan_answer(self, plan: dict, caller: dict) -> dict:
        return {**plan, "mine": plan["person"] == caller["username"]}

    def _list_plans(self, query, caller, **_):
        hidden = ("rows", "fingerprint", "source_table")
        plans = [self._plan_answer(p, caller) for p in reversed(self._kept_plans(caller))]
        return self._page([{k: v for k, v in p.items() if k not in hidden} for p in plans], query)

    def _draft_plan(self, body, caller, **_):
        """The mock's draft and inventory's rehearsal: a row for each line whose first word
        holds a digit, refused without an address or with a name that exists."""
        template = next(t for t in self.templates.values() if t["id"] == body["template_id"])
        invented = re.findall(r"herd-ai-mock:invent-value (\S+)", body["text"])
        rows = []
        for line in body["text"].splitlines():
            name, *words = line.split()
            if not any(c.isdigit() for c in name):
                continue
            values = dict(word.split("=", 1) for word in words if "=" in word)
            values.update({"ip": w for w in words if "=" not in w})
            if name in invented:
                values["ip"] = "203.0.113.99"
            refused = None
            if any(d["name"] == name for d in self.devices.values()):
                refused = f"Device with name '{name}' already exists"
            elif "ip" not in values:
                refused = "Required field missing: ip"
            rows.append(
                {
                    "number": len(rows) + 1,
                    "name": name,
                    "values": values,
                    "refused": refused,
                    "result": None,
                }
            )
        return self._keep_plan(template, rows, caller)

    def _draft_plan_from_table(self, raw: bytes, caller, **_):
        """The service's reading of the sample's own table, the mock's mapping (a header equal
        to a field's label, and `name`), and inventory's rehearsal. A line with more cells
        than the header has no name and no value (AI-TABLE-10)."""
        part = rb'name="(\w+)"[^\r]*\r\n(?:Content-Type: [^\r]*\r\n)?\r\n(.*?)\r\n--'
        parts = {k.decode(): v.decode() for k, v in re.findall(part, raw, flags=re.DOTALL)}
        template = next(t for t in self.templates.values() if t["id"] == parts["template_id"])
        fields = [f for s in template["sections"] for f in s["fields"]]
        key_of = {f["label"].lower(): f["key"] for f in fields if f["type"] != "password"}
        header, *lines = csv.reader(io.StringIO(parts["file"]))
        assert (parts["separator"], parts["header_line"]) == ("comma", "1")
        filled = json.loads(parts["fill"])
        rows = []
        for number, cells in enumerate(lines, start=1):
            given = {h.lower(): cell.strip() for h, cell in zip(header, cells) if cell.strip()}
            name = given.get("name", "")
            values = {key_of[h]: cell for h, cell in given.items() if h in key_of} | filled
            refused = None
            if len(cells) > len(header):
                name, values, refused = "", {}, f"Line {number + 1} of the table has too many cells"
            elif any(d["name"] == name for d in self.devices.values()):
                refused = f"Device with name '{name}' already exists"
            elif "ip" not in values:
                refused = "Required field missing: ip"
            rows.append(
                {
                    "number": number,
                    "name": name,
                    "values": values,
                    "refused": refused,
                    "result": None,
                }
            )
        return self._keep_plan(template, rows, caller, {"source_table": {"filled": filled}})

    def _keep_plan(
        self, template: dict, rows: list[dict], caller: dict, source: dict | None = None
    ):
        plan = {
            "id": self._id(),
            "state": "open",
            "person": caller["username"],
            "template_name": template["name"],
            "devices": len(rows),
            "outcomes": {},
            "created_at": (self.now or datetime.now(timezone.utc)).isoformat(),
            "fingerprint": "f" * 64,
            "rows": rows,
            **(source or {}),
        }
        self.device_plans.append(plan)
        return httpx.Response(201, json=self._plan_answer(plan, caller))

    def _get_plan(self, pid, caller, **_):
        plan = next((p for p in self._kept_plans(caller) if p["id"] == pid), None)
        if plan is None:
            return httpx.Response(404, json={"detail": {"code": "plan_not_found"}})
        return httpx.Response(200, json=self._plan_answer(plan, caller))

    def _confirm_plan(self, body, pid, caller, **_):
        plan = next((p for p in self._kept_plans(caller) if p["id"] == pid), None)
        if plan is None or plan["person"] != caller["username"]:
            return httpx.Response(404, json={"detail": {"code": "plan_not_found"}})
        if plan["state"] != "open":
            return httpx.Response(200, json=self._plan_answer(plan, caller))
        if body["fingerprint"] != plan["fingerprint"] or not body["passwords"].get("password"):
            return httpx.Response(422, json={"detail": {"code": "password_missing"}})
        template = next(t for t in self.templates.values() if t["name"] == plan["template_name"])
        for row in plan["rows"]:
            if row["refused"] is not None:
                row["result"] = "not_tried"
                continue
            device = {
                "name": row["name"],
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "field_data": {**row["values"], **body["passwords"]},
            }
            made = self._create_device(device, caller).status_code == 201
            row["result"] = "created" if made else "refused"
        plan["outcomes"] = dict(Counter(row["result"] for row in plan["rows"]))
        plan["state"] = "done"
        return httpx.Response(200, json=self._plan_answer(plan, caller))

    def state(self) -> dict:
        with self.lock:
            names = {u["id"]: f"user:{u['username']}" for u in self.users.values()}
            names.update({d["id"]: f"device:{d['name']}" for d in self.devices.values()})
            names.update({g["id"]: f"group:{n}" for n, g in self.groups.items()})
            names.update({g["id"]: f"device-group:{n}" for n, g in self.device_groups.items()})
            names.update({d["id"]: f"driver:{n}" for n, d in self.drivers.items()})
            names.update({t["id"]: f"template:{n}" for n, t in self.templates.items()})

            def named(value):
                if isinstance(value, str):
                    return _ID.sub(lambda m: names.get(m.group(0), "?"), value)
                if isinstance(value, dict):
                    return {k: named(v) for k, v in value.items() if k != "id"}
                if isinstance(value, list):
                    return [named(v) for v in value]
                return value

            return {
                "users": sorted(
                    (u["username"], u["email"], u["role"]) for u in self.users.values()
                ),
                "groups": {
                    n: sorted(named(m) for m in g["members"]) for n, g in self.groups.items()
                },
                "drivers": sorted(self.drivers),
                # Icons apart from the rest of each template, so the digest of
                # test_seed_full_run.py, which pins a seed that set no icon, leaves
                # them out (see there).
                "templates": {
                    n: named({k: v for k, v in t.items() if k != "icon"})
                    for n, t in self.templates.items()
                },
                "template_icons": {n: t.get("icon") for n, t in self.templates.items()},
                "devices": sorted(
                    json.dumps(named(d), sort_keys=True) for d in self.devices.values()
                ),
                "ports": {names[d]: sorted(p) for d, p in self.ports.items()},
                "connections": sorted(
                    json.dumps(named(c), sort_keys=True) for c in self.connections
                ),
                "device_groups": {
                    n: (
                        sorted(named(d) for d in g["devices"]),
                        sorted(named(p) for p in g["permissions"]),
                    )
                    for n, g in self.device_groups.items()
                },
                # The revision counts writes, so a run that refreshes a canvas
                # (the FRR demo's) moves it without changing what is stored; the
                # owner and creation time the manual's story reads are left out too,
                # so the population digest of test_seed_full_run.py is unchanged.
                "topologies": sorted(
                    json.dumps(
                        named({k: v for k, v in t.items() if k not in _UNSTATED}),
                        sort_keys=True,
                    )
                    for t in self.topologies.values()
                ),
            }
