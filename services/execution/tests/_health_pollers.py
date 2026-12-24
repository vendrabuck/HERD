"""Several health pollers over one table, on one clock the test moves (issue #2216).

A poller keeps its registry, and the time it last read it, in module globals of
`app.services.health_scheduler`. Two pollers of an installation are two processes, so
`Poller` loads its own copy of that module from the same file; the settings, the models,
and `device_absence` are shared, as they hold nothing of a poller's own.

Inventory answers at the HTTP level (`FakeInventory`), so the registry read, the batch
read, and their checks are the production ones. The device read, the template read, and
the driver are stubs: each poll is written down as (device, time, poller), succeeds unless
the device is in the poller's `failing`, and puts its row one interval ahead.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from app.services import health_scheduler

TOKEN = "health-poller-token"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
DAY_SECONDS = 86400
FIELD = "resolved_poll_interval_seconds"

_RealAsyncClient = httpx.AsyncClient
_copies = itertools.count()


class Clock(datetime):
    """The pollers' clock."""

    current: datetime = START

    @classmethod
    def now(cls, tz=None):
        return cls.current


class FakeInventory:
    """`intervals` is what inventory holds now: every device in it exists, with its
    resolved poll interval or None. Both routes answer from it, the registry leaving out
    None as inventory's does."""

    def __init__(self):
        self.intervals: dict[uuid.UUID, object] = {}
        self.registry_up = True
        self.names_the_interval = True  # False: an inventory older than the field
        # Awaited with the asked ids before the batch answer is built.
        self.before_answer: Callable[[list[uuid.UUID]], Awaitable[None]] | None = None
        self.registry_reads = 0
        self.asked: list[tuple[datetime, list[uuid.UUID]]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-internal-token"] == TOKEN
        if request.url.path == "/devices/health-config":
            self.registry_reads += 1
            if not self.registry_up:
                return httpx.Response(503)
            rows = [
                {"device_id": str(d), "resolved_interval_seconds": value}
                for d, value in self.intervals.items()
                if value is not None
            ]
            return httpx.Response(200, json=rows)
        assert (request.method, request.url.path) == ("POST", "/internal/devices/batch")
        asked = [uuid.UUID(d) for d in json.loads(request.content)["device_ids"]]
        self.asked.append((Clock.current, asked))
        if self.before_answer is not None:
            await self.before_answer(asked)
        return httpx.Response(200, json=[self._entry(d) for d in asked if d in self.intervals])

    def _entry(self, device_id: uuid.UUID) -> dict:
        entry = {
            "id": str(device_id),
            "name": "sw1",
            "connection_type": None,
            "status": "AVAILABLE",
        }
        if self.names_the_interval:
            entry[FIELD] = self.intervals[device_id]
        return entry

    def patch(self, monkeypatch) -> None:
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: _RealAsyncClient(
                *args, transport=httpx.MockTransport(self), **kwargs
            ),
        )


class Poller:
    """One poller process: a scheduler module of its own over the shared table."""

    def __init__(self, session_factory, starts: list):
        self.sf = session_factory
        self.failing: set[uuid.UUID] = set()  # devices whose login fails
        # Awaited with the device id while its poll runs, the row claimed.
        self.during_poll: Callable[[uuid.UUID], Awaitable[None]] | None = None
        name = f"health_scheduler_copy_{next(_copies)}"
        spec = importlib.util.spec_from_file_location(name, health_scheduler.__file__)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

        async def _fetch_device(device_id):
            starts.append((device_id, Clock.current, self))
            return {"id": device_id, "template_id": str(uuid.uuid4()), "name": "sw1"}

        async def _fetch_template(_template_id):
            return {"sections": []}

        async def _run(_db, device, _template, action, *_args, **_kwargs):
            if action == "login" and self.during_poll is not None:
                await self.during_poll(device["id"])
            status = "FAILED" if device["id"] in self.failing else "SUCCESS"
            return SimpleNamespace(id=None, status=status, output=None)

        self.module.datetime = Clock
        self.module.fetch_device = _fetch_device
        self.module.fetch_template = _fetch_template
        self.module.run_driver_action = _run
        self.stats: list[dict] = []

    @property
    def registry(self) -> dict[uuid.UUID, int]:
        return dict(self.module._registry)

    async def tick(self) -> dict:
        async with httpx.AsyncClient() as client:
            self.stats.append(await self.module.run_tick(self.sf, client))
        return self.stats[-1]

    async def book(self, device_ids) -> None:
        """What the consumer does with a reservation event that books the devices."""
        ids = [str(d) for d in device_ids]
        await self.module.apply_tier_transition(self.sf, ids, self.module.TIER_IN_USE)


class Timeline:
    """Runs what happens at each second in order of time, moving `Clock` there first."""

    def __init__(self):
        self._events: list[tuple[int, int, Callable]] = []

    def at(self, second: int, happens: Callable) -> None:
        self._events.append((second, len(self._events), happens))

    def every(self, period: int, happens: Callable, *, first: int, until: int) -> list[datetime]:
        seconds = range(first, until + 1, period)
        for second in seconds:
            self.at(second, happens)
        return [START + timedelta(seconds=s) for s in seconds]

    async def run(self) -> None:
        for second, _, happens in sorted(self._events, key=lambda e: e[:2]):
            Clock.current = START + timedelta(seconds=second)
            result = happens()
            if result is not None:
                await result


# --- The cases of issue #2216, over any database ---


def assert_first_polls_on_time(starts, devices, due: datetime, ticks: list[datetime], batch: int):
    """OPS-POLL-4: of devices whose rows are due together at `due`, the first poll of the
    n-th (from 0) starts by tick floor(n / batch) + 1 of `ticks`, the ticks of all
    pollers, after that; and each device is polled once (the interval is a day)."""
    assert sorted(d for d, _, _ in starts) == sorted(devices)
    after_due = sorted(t for t in ticks if t >= due)
    times = sorted(at for _, at, _ in starts)
    late = [n for n, at in enumerate(times) if at > after_due[n // batch]]
    assert not late, f"{len(late)} of {len(times)} first polls are late, the last at {times[-1]}"


async def two_pollers_and_new_devices(inventory, sf, new: int, *, batch: int) -> None:
    """The old poller reads the registry at 0 s, `new` devices get their interval at
    15 s, and the other poller, which reads at 20 s, inserts their rows. The old one
    ticks at 30 s with a registry that lists none of them."""
    starts: list = []
    old, newer = Poller(sf, starts), Poller(sf, starts)
    devices = [uuid.uuid4() for _ in range(new)]
    until = 60 + 30 * (new // batch)
    timeline = Timeline()
    ticks = timeline.every(30, old.tick, first=0, until=until)
    timeline.at(15, lambda: inventory.intervals.update(dict.fromkeys(devices, DAY_SECONDS)))
    ticks += timeline.every(30, newer.tick, first=20, until=until)
    await timeline.run()
    due = START + timedelta(seconds=20)
    assert_first_polls_on_time(starts, devices, due, ticks, batch)


async def one_poller_and_a_booking(inventory, sf, new: int, *, batch: int) -> None:
    """One poller reads at 0 s; the devices get their interval at 15 s and are booked at
    265 s, before the next read at 300 s."""
    starts: list = []
    poller = Poller(sf, starts)
    devices = [uuid.uuid4() for _ in range(new)]
    timeline = Timeline()
    ticks = timeline.every(30, poller.tick, first=0, until=300 + 30 * (new // batch))
    timeline.at(15, lambda: inventory.intervals.update(dict.fromkeys(devices, DAY_SECONDS)))
    timeline.at(265, lambda: poller.book(devices))
    await timeline.run()
    due = START + timedelta(seconds=265)
    assert_first_polls_on_time(starts, devices, due, ticks, batch)
