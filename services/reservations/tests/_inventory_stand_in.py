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
    """

    def __init__(self, router, devices: dict[uuid.UUID, dict]):
        self.devices = devices
        self.mode = "ok"
        self.modes: list[str] = []
        self.refused: set[uuid.UUID] = set()
        self.silent: set[uuid.UUID] = set()
        self.down = False
        self.on_call = None
        self.calls: list[tuple[list[str], str]] = []
        router.post(f"{INV}/devices/batch").mock(side_effect=self._read_batch)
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

    def _read(self, request):
        self._reached(request)
        device_id = uuid.UUID(request.url.path.split("/")[-2])
        if device_id not in self.devices:
            return httpx.Response(404, json={"detail": "Device not found"})
        return httpx.Response(200, json=self.devices[device_id])

    async def _status_batch(self, request):
        self._reached(request)
        body = json.loads(request.content)
        ids = [uuid.UUID(i) for i in body["device_ids"]]
        self.calls.append(([str(i) for i in ids], body["status"]))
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
        for i in ids:
            self.devices[i]["status"] = body["status"]
        if mode == "lost":
            raise httpx.ReadTimeout("answer lost", request=request)
        return httpx.Response(
            200, json={"status": body["status"], "device_ids": sorted(map(str, set(ids)))}
        )


def device_record(device_id: uuid.UUID, *, status="AVAILABLE", exclusive=True, topology="PHYSICAL"):
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": topology,
        "status": status,
        "exclusive": exclusive,
    }
