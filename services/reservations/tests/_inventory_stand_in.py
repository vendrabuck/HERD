"""Inventory's device table behind respx, for the suites that leave everything between
the route and the network as it is."""

import json
import uuid

import httpx
from app.config import settings

INV = settings.inventory_service_url
CAB = settings.cabling_service_url
STATUS_URL = f"{INV}/devices/status/batch"


class Inventory:
    """Inventory's device table behind respx: the read batch, the per-device internal
    read, and the status batch, applied all or nothing.

    `mode` decides each status batch: "ok" applies it; "refuse" answers 503 and writes
    nothing (an outcome the caller cannot know); "reject" answers 422 and writes
    nothing (a known refusal); "unreachable" raises ConnectError and "connect-timeout"
    ConnectTimeout, both writing nothing (the request was never sent); "lost" writes
    the whole batch and then raises ReadTimeout (the answer is lost after the commit).
    `modes`, when set, is consumed one entry per call before `mode` applies. `on_call`
    runs (awaited) before each status batch is judged. A batch that lists a device in
    `refused` answers 503 and writes nothing, and one that lists a device in `silent` gets
    no answer, whatever the mode. `down` takes the whole service away, its reads included.
    `unread` lists devices whose internal read gives no answer ("no answer") or one that
    cannot be used ("error"), and `read_answer`, when set, answers every such read, as
    `held_read_answer` does the batch read of the held devices. `before_read` runs before
    each internal read is judged, and `on_read` (awaited) after it, before the caller has
    its answer. `calls` has every status
    batch as (ids, status) and `conditions` the `only_from` of each, which is applied as
    inventory does, and so is the `write_number`: `newest` has each device's. With `earlier`,
    it is an inventory of an earlier release, which ignores the number and answers without
    it.
    """

    def __init__(self, router, devices: dict[uuid.UUID, dict]):
        self.devices = devices
        self.mode = "ok"
        self.modes: list[str] = []
        self.refused: set[uuid.UUID] = set()
        self.silent: set[uuid.UUID] = set()
        self.down = False
        self.on_call = None
        self.before_read = None
        self.on_read = None
        self.unread: dict[uuid.UUID, str] = {}
        self.calls: list[tuple[list[str], str]] = []
        self.conditions: list[str | None] = []
        self.newest: dict[uuid.UUID, int] = {}
        self.earlier = False
        # The devices of each read of the held ones, in order.
        self.held_reads: list[list[str]] = []
        self.held_read_answer = None
        self.read_answer = None
        router.post(f"{INV}/devices/batch").mock(side_effect=self._read_batch)
        router.post(f"{INV}/internal/devices/batch").mock(side_effect=self._read_held)
        router.get(url__regex=rf"^{INV}/devices/[^/]+/internal$").mock(side_effect=self._read)
        self.route = router.post(STATUS_URL).mock(side_effect=self._status_batch)
        # Every other call goes to cabling, which answers this.
        self.cabling_answer = 204
        router.route(url__startswith=CAB).mock(
            side_effect=lambda request: httpx.Response(self.cabling_answer)
        )

    def status(self, device_id) -> str:
        return self.devices[device_id]["status"]

    def statuses(self) -> set[str]:
        return {d["status"] for d in self.devices.values()}

    def released(self) -> list[str]:
        """Every device an AVAILABLE batch listed, in order, whatever came of it."""
        return [i for ids, status in self.calls if status == "AVAILABLE" for i in ids]

    def _reached(self, request):
        if self.down:
            raise httpx.ConnectError("unreachable", request=request)

    def _read_batch(self, request):
        self._reached(request)
        ids = json.loads(request.content)["device_ids"]
        items = [self.devices[uuid.UUID(i)] for i in ids if uuid.UUID(i) in self.devices]
        return httpx.Response(200, json={"items": items})

    def _read_held(self, request):
        self._reached(request)
        ids = json.loads(request.content)["device_ids"]
        self.held_reads.append(ids)
        if self.held_read_answer is not None:
            return self.held_read_answer(request)
        known = [self.devices[uuid.UUID(i)] for i in ids if uuid.UUID(i) in self.devices]
        fields = ("id", "name", "status") if self.earlier else ("id", "name", "status", "exclusive")
        return httpx.Response(200, json=[{f: d[f] for f in fields} for d in known])

    async def _read(self, request):
        self._reached(request)
        if self.read_answer is not None:
            return self.read_answer(request)
        device_id = uuid.UUID(request.url.path.split("/")[-2])
        if self.unread.get(device_id) == "no answer":
            raise httpx.ReadTimeout("no answer", request=request)
        if self.unread.get(device_id) == "error":
            return httpx.Response(500, json={"detail": "Internal Server Error"})
        if self.before_read is not None:
            self.before_read()
        if device_id not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        answer = httpx.Response(200, json=self.devices[device_id])
        if self.on_read is not None:
            await self.on_read()
        return answer

    async def _status_batch(self, request):
        self._reached(request)
        body = json.loads(request.content)
        ids = [uuid.UUID(i) for i in body["device_ids"]]
        self.calls.append(([str(i) for i in ids], body["status"]))
        only_from = body.get("only_from")
        self.conditions.append(only_from)
        if self.on_call is not None:
            await self.on_call()
        mode = self.modes.pop(0) if self.modes else self.mode
        if self.silent.intersection(ids):
            raise httpx.ReadTimeout("no answer", request=request)
        if mode == "refuse" or self.refused.intersection(ids):
            return httpx.Response(503, json={"detail": "refused"})
        if mode == "reject":
            return httpx.Response(422, json={"detail": "rejected"})
        if mode == "unreachable":
            raise httpx.ConnectError("unreachable", request=request)
        if mode == "connect-timeout":
            raise httpx.ConnectTimeout("no connection", request=request)
        missing = sorted(str(i) for i in ids if i not in self.devices)
        if missing:
            return httpx.Response(
                404, json={"detail": {"error": "devices_not_found", "device_ids": missing}}
            )
        answer = self.apply(ids, body["status"], only_from, body.get("write_number"))
        if mode == "lost":
            raise httpx.ReadTimeout("answer lost", request=request)
        return httpx.Response(200, json=answer)

    def apply(self, ids, status: str, only_from: str | None, number: int | None) -> dict:
        """What inventory does with one status batch, and its answer."""
        number = None if self.earlier else number
        newer = {i: self.newest.get(i, 0) for i in ids if self.newest.get(i, 0) > (number or 0)}
        if number is None:
            newer = {}
        for i in set(ids) - newer.keys():
            if only_from in (None, self.status(i)):
                self.devices[i]["status"] = status
            if number is not None:
                self.newest[i] = number
        now = sorted({str(i) for i in ids if self.status(i) == status})
        answer = {"status": status, "device_ids": now}
        if self.earlier:
            return answer
        highest = max(newer.values(), default=None)
        return answer | {"write_number": number, "newer_number": highest}


def device_record(device_id: uuid.UUID, *, status="AVAILABLE", exclusive=True, topology="PHYSICAL"):
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": topology,
        "status": status,
        "exclusive": exclusive,
    }
