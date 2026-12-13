"""An in-memory stand-in for the routes `python -m seedtools` calls (issues #1307, #1753).

No stack, no Docker: `FakeStack.client()` is an `httpx.Client` over
`httpx.MockTransport`, and the handler keeps auth, inventory, and cabling state in
dictionaries under one lock, since the seed's user pool calls it from several
threads. It answers the way the services do where the seed's result depends on
it: a duplicate name is a 409, a registration adds the account to "Not Grouped",
a new device joins "No Pool", the bulk connection route reports per row, and a
group-member add of an existing member is a 409. Both connection routes refuse a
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
default to, so the canvases are unchanged.

`FakeStack.state()` is the seeded population with every server-made id replaced by
the name it belongs to, so two runs compare equal exactly when they created the
same accounts, roles, groups, memberships, devices, ports, connections, device
groups, permissions, and topology canvases, whatever order they ran in and
whatever ids the fake handed out.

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
import json
import re
import threading
import uuid
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx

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
        self.ports: dict[str, list[str]] = {}
        self.connections: list[dict] = []
        self.topologies: dict[str, dict] = {}
        self.device_groups: dict[str, dict] = {}
        self.reservations: dict[str, dict] = {}
        self.secrets: dict[str, dict] = {}
        self.hypervisors: dict[str, dict] = {}
        self.provision_outcome = "ACTIVE"
        self.enforce_device_group_boundaries = True
        self.requests: list[tuple[str, str]] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.fail_on: tuple[str, str, int, int] | None = None
        self.refuse_row: Callable[[dict], str | None] | None = None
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
        "ports",
        "connections",
        "topologies",
        "device_groups",
        "reservations",
        "secrets",
        "hypervisors",
    )

    def clone(self) -> FakeStack:
        other = FakeStack()
        with self.lock:
            for name in self._POPULATION:
                setattr(other, name, copy.deepcopy(getattr(self, name)))
            other._last_id = self._last_id
            other.provision_outcome = self.provision_outcome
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
            (r"PUT /reservations/(?P<rid>[^/]+)/long-running", self._declare_long_running),
            (r"POST /secrets/secrets", self._create_secret),
            (
                r"GET /secrets/secrets",
                lambda **_: httpx.Response(200, json=list(self.secrets.values())),
            ),
            (r"POST /inventory/hypervisors", self._create_hypervisor),
            (r"GET /inventory/hypervisors", self._list_hypervisors),
        ]

    @staticmethod
    def _page(items: list, query: dict) -> httpx.Response:
        skip = int(query.get("skip", 0))
        limit = int(query.get("limit", 50))
        return httpx.Response(200, json={"items": items[skip : skip + limit], "total": len(items)})

    # -- auth ----------------------------------------------------------------------

    def _login(self, body, **_):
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
        template = {"id": self._id(), **body}
        self.templates[body["name"]] = template
        return httpx.Response(201, json=template)

    def _list_templates(self, query, **_):
        kind = query.get("template_type")
        items = [t for t in self.templates.values() if kind is None or t["template_type"] == kind]
        return self._page(items, query)

    def _create_device(self, body, **_):
        if any(d["name"] == body["name"] for d in self.devices.values()):
            return httpx.Response(409, json={"detail": "exists"})
        device = {"id": self._id(), **body}
        self.devices[device["id"]] = device
        self.ports[device["id"]] = []
        self.device_groups["No Pool"]["devices"].add(device["id"])
        return httpx.Response(201, json=device)

    def _list_devices(self, query, **_):
        listed = [
            {"status": "AVAILABLE", "topology_type": "PHYSICAL", **d} for d in self.devices.values()
        ]
        return self._page(listed, query)

    def _get_device(self, did, **_):
        if did not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        return httpx.Response(200, json=self.devices[did])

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

    def _list_topologies(self, query, **_):
        return self._page(list(self.topologies.values()), query)

    def _create_topology(self, body, **_):
        topology = {"id": self._id(), "name": body["name"], "revision": 0}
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
        reservation = {
            "id": self._id(),
            "user_id": caller["id"],
            "status": "PENDING_PROVISION" if dynamic else "ACTIVE",
            "device_ids": body["device_ids"],
            "topology_id": body.get("topology_id"),
            "purpose": body.get("purpose"),
            "purpose_category": body.get("purpose_category"),
            "start_time": body.get("start_time"),
            "end_time": body.get("end_time"),
            "dynamic_requests": dynamic,
            "long_running_declared_at": None,
            "long_running_note": None,
        }
        self.reservations[reservation["id"]] = reservation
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
        secret = {"id": self._id(), "name": body["name"], "type": body["type"]}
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

    # -- the seeded population, ids replaced by names ---------------------------------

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
                "templates": {n: named(t) for n, t in self.templates.items()},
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
                # (the FRR demo's) moves it without changing what is stored.
                "topologies": sorted(
                    json.dumps(
                        named({k: v for k, v in t.items() if k != "revision"}), sort_keys=True
                    )
                    for t in self.topologies.values()
                ),
            }
