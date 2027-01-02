"""One reservation's Layer 3 pin of any number of routes, on a clock the test moves, for the
claim that the pass driving it renews between its calls (WIRE-CLAIM-13). Shared by
test_a_route_drive_renews_its_claim.py (SQLite) and its `_live_pg` twin (PostgreSQL 16).

`RouteStage` is `_step_stage.StepStage`, with its judgment, on Layer 3. Each driver call takes
`takes(action)` seconds of the clock, and every read of the time in the service's modules answers
that clock, so a claim is as old as the calls since it was written. `beside_each_renewal` runs
another pass right before or right after the holder's renewals.
"""

import random
import sys
import uuid
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.services import nats_consumer
from app.services.wiring_claim import WiringRowClaims, claim_budget, in_utc
from app.services.wiring_settle import SettleRefused, settle_token, settle_wiring_row

from tests._step_stage import History, StepStage

ROUTE_COUNTS = (1, 10, 50, 200)
_WHO: ContextVar[str] = ContextVar("who", default="alone")


class Clock:
    """The time every module of the service reads."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    @contextmanager
    def read_by_the_service(self):
        clock = self

        class _ClockDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now

        with ExitStack() as stack:
            for name, module in list(sys.modules.items()):
                if name.startswith("app.") and getattr(module, "datetime", None) is datetime:
                    stack.enter_context(patch.object(module, "datetime", _ClockDatetime))
            yield


class RouteStage(StepStage):
    def __init__(self, sessions, clock: Clock, routes: int = 0):
        super().__init__(sessions, "l3")
        self.clock = clock
        self.seconds = 0.0
        self.routes = tuple(f"10.{n // 250}.{n % 250}.0/24" for n in range(routes))
        self.renewals = self.lost = 0
        self.told: list[str] = []
        self.asked_by: list[str] = []

    def takes(self, _action: str) -> float:
        return self.seconds

    def _execute(self, path, action, context, **kwargs):
        self.clock.advance(self.takes(action))
        return super()._execute(path, action, context, **kwargs)

    async def _ask(self, action: str, line) -> None:
        self.asked_by.append(_WHO.get())
        await super()._ask(action, line)

    @staticmethod
    def named(who: str, body: Callable[[], Awaitable]) -> Callable[[], Awaitable]:
        async def _body():
            _WHO.set(who)
            return await body()

        return _body

    def taken_turns(self) -> bool:
        """Whether no pass asked for a change after another one had begun to."""
        turns = [who for n, who in enumerate(self.asked_by) if self.asked_by[n - 1 : n] != [who]]
        return len(turns) == len(set(turns))

    async def save_routes(self, routes) -> None:
        self.wanted, self.version = tuple(routes), self.version + 1
        await self.deliver()

    async def pin(self):
        """The one pin that is not released, or None."""
        rows = await self.rows()
        assert len(rows) <= 1
        return rows[0] if rows else None

    async def held_for(self) -> timedelta:
        """How long the pin is still claimed."""
        return in_utc((await self.pin()).claimed_until) - self.clock.now

    async def settle_by_hand(self) -> None:
        """An admin's settle of the pin, which a live claim refuses."""
        row = await self.pin()
        if row is None:
            return
        body = SimpleNamespace(reason="taken off by hand", settle_token=settle_token("l3", row))
        try:
            await settle_wiring_row(
                uuid.UUID(self.a), "l3", row.id, uuid.uuid4(), body, self.factory()
            )
        except SettleRefused as refused:
            self.told.append(refused.detail)

    async def told_to_come_again(self, save) -> None:
        """A save beside another pass: it may be told to be applied again."""
        try:
            await save()
        except nats_consumer.WiringPairHeld as held:
            self.told.append(type(held).__name__)

    @contextmanager
    def beside_each_renewal(self, before=None, after=None):
        """Count the renewals, and those that found the claim lost; run `before(n)` and
        `after(n)` around the n-th."""
        real, self.renewals, self.lost = WiringRowClaims.renew, 0, 0

        async def _renew(claims, db, model, row_id):
            self.renewals += 1
            number = self.renewals
            if before is not None:
                await self._quietly(before(number))
            kept = await real(claims, db, model, row_id)
            self.lost += not kept
            if after is not None:
                await self._quietly(after(number))
            return kept

        with patch.object(WiringRowClaims, "renew", _renew):
            yield


class ClockHistory(RouteStage, History):
    """`_step_stage.History` on the clock: every call takes up to its worst case, and the claims
    end because their time has passed, not because a test writes them."""

    def __init__(self, sessions, clock: Clock, seed: int):
        super().__init__(sessions, clock)
        self.times = random.Random(f"times {seed}")

    def takes(self, _action: str) -> float:
        return self.times.choice((0, self.times.uniform(0, 91)))

    async def claims_end(self) -> None:
        for action, line in self.landing:
            self._act(action, line)
        self.landing = []
        self.clock.advance(LEASE.total_seconds())


LEASE = claim_budget()
