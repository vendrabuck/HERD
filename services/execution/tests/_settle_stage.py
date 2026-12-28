"""The rows of an ended reservation that no channel drives, and the admin settle of them
through execution's route (WIRE-RETRY-27 to WIRE-RETRY-30), shared by
test_admin_settles_a_wiring_row.py (SQLite) and
test_admin_settles_a_wiring_row_live_pg.py (PostgreSQL 16).

`SettleStage` is `HeldStage` with switches that can be deleted from inventory (`gone`) and a
second reservation E whose rows and allocations no settle may change. The token is read
from the wiring status route, as an admin reads it.

`KINDS` stages, through the real teardown, the three kinds of L2 row that stay FAILED:

- `switch_gone`: a teardown removal failed, the switch was then deleted from inventory, and
  the next tick recorded that the switch was not found (issue #2177);
- `pinned_join`: a pending join whose switch's driver package cannot be loaded (#2191);
- `held_join`: a pending join another pass held a live claim on while the teardown ran, and
  whose holder then ended with no record (#2191).
"""

import functools
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import jwt
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.vlan_assignment import VlanAssignment
from app.routers import executions as ex_router
from app.services.frozen_wiring import find_frozen_unsettled
from app.services.wiring_retry_service import WiringReservationFrozen
from app.services.wiring_settle import SETTLE_MODELS, settle_wiring_row
from sqlalchemy import select, update

from tests._held_allocation_stage import P1, P2, HeldStage

REASON = "port 1 is out of the VLAN, checked on the console"
PACKAGE_PIN = "recorded hop unresolvable: driver load failed: DriverPackageError"
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)


def auth(role: str = "admin", user: str | None = None) -> dict:
    token = jwt.encode(
        {"sub": user or str(uuid.uuid4()), "role": role, "username": "probe"},
        settings.secret_key,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


class SettleStage(HeldStage):
    def __init__(self, sessions, vlan: int):
        super().__init__(sessions, vlan)
        self.gone: set[str] = set()
        self.e = str(uuid.uuid4())
        self.admin = str(uuid.uuid4())

    async def _device(self, device_id, client=None):
        if str(device_id) in self.gone:
            return None
        return await super()._device(device_id, client)

    # --- the ledger ---

    async def allocation(self, res: str, vlan: int, status: str = "ACTIVE") -> uuid.UUID:
        async with self.sessions() as s:
            va = VlanAssignment(
                reservation_id=uuid.UUID(res),
                fabric_id=self.fabric,
                vlan_id=vlan,
                switch_device_ids=[self.s1],
                defined_switch_ids=[self.s1],
                created_switch_ids=[self.s1],
                status=status,
            )
            s.add(va)
            await s.commit()
            return va.id

    async def va_status(self, va_id) -> str:
        async with self.sessions() as s:
            return (await s.get(VlanAssignment, va_id)).status

    async def layer_row(self, layer: str, res: str | None = None, **values) -> uuid.UUID:
        """One row of the layer, FAILED owing a removal on a switch that is gone."""
        where = {
            "l1": {"switch_device_id": uuid.UUID(self.s1), "port_a": P1, "port_b": P2},
            "l2": {
                "switch_device_id": uuid.UUID(self.s1),
                "port": P1,
                "vlan_assignment_id": self.n1,
            },
            "l3": {
                "device_id": uuid.UUID(self.s1),
                "routes": [{"destination": "10.0.0.0/24", "next_hop": "10.0.0.1"}],
            },
        }[layer]
        async with self.sessions() as s:
            row = SETTLE_MODELS[layer](
                **{
                    "reservation_id": uuid.UUID(res or self.a),
                    "status": "FAILED",
                    "intended": "RELEASED",
                    "attempts": 3,
                    "last_error": f"recorded hop unresolvable: switch {self.s1} not found",
                    **where,
                    **values,
                }
            )
            s.add(row)
            await s.commit()
            return row.id

    async def read(self, layer: str, row_id):
        async with self.sessions() as s:
            return await s.get(SETTLE_MODELS[layer], row_id)

    async def write(self, layer: str, row_id, **values) -> None:
        model = SETTLE_MODELS[layer]
        async with self.sessions() as s:
            await s.execute(update(model).where(model.id == row_id).values(**values))
            await s.commit()

    async def seed_foreign(self) -> None:
        """Reservation E, ended: a row on every layer that a settle would take, and two
        allocations, one the row names and one that no row names."""
        await self.allocation(self.e, 900)
        named = await self.allocation(self.e, 901)
        for layer in SETTLE_MODELS:
            values = {"vlan_assignment_id": named} if layer == "l2" else {}
            await self.layer_row(layer, self.e, **values)
        self.foreign_before = await self.foreign()

    async def foreign(self) -> list[tuple]:
        """Every column of E's rows and allocations."""
        out: list[tuple] = []
        async with self.sessions() as s:
            for model in (*SETTLE_MODELS.values(), VlanAssignment):
                rows = await s.execute(
                    select(*model.__table__.c)
                    .where(model.reservation_id == uuid.UUID(self.e))
                    .order_by(model.id)
                )
                out.extend(tuple(map(str, row)) for row in rows)
        return out

    async def unsettled(self) -> dict[str, int]:
        """The frozen-wiring warning's counts, E's left out (it has no wiring state row)."""
        async with self.sessions() as s:
            return (await find_frozen_unsettled(s, datetime.now(timezone.utc))).rows

    async def end(self) -> None:
        await self.freeze(frozen_at=datetime.now(timezone.utc) - timedelta(hours=2))

    # --- the channels and the route ---

    async def drive_every_channel(self) -> None:
        """Two ticks, the manual retry, and the admin re-drive; none drives a call."""
        for _ in range(2):
            assert await self.tick() == []
        try:
            assert await self.manual_retry() == []
        except WiringReservationFrozen:
            pass
        assert await self.redrive() == []

    async def _client_call(self, call):
        """`call(client)` against the app, on this stage's sessions."""

        async def _db():
            async with self.sessions() as s:
                yield s

        app.dependency_overrides[get_db] = _db
        try:
            with patch.object(
                ex_router.device_names, "fetch_device_names", AsyncMock(return_value={})
            ):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                    return await call(c)
        finally:
            app.dependency_overrides.pop(get_db, None)

    async def status_rows(self) -> dict[str, dict]:
        """The wiring status answer's rows, by id."""
        resp = await self._client_call(
            lambda c: c.get(
                f"/internal/reservations/{self.a}/wiring-status",
                headers={"X-Internal-Token": settings.internal_api_token},
            )
        )
        assert resp.status_code == 200, resp.text
        return {row["id"]: row for row in resp.json()["connections"]}

    async def token(self, row_id) -> str:
        row = (await self.status_rows()).get(str(row_id), {})
        return row.get("settle_token") or "0" * 64

    async def settle(self, layer: str, row_id, *, headers=None, token=None, res=None, **body):
        """POST the settle as an admin; the response. `self.driven` is what it drove."""
        sent = {"reason": REASON, "settle_token": token or await self.token(row_id), **body}
        answers = []

        async def _post(reader):
            bound = functools.partial(settle_wiring_row, reader=reader)
            with (
                patch.object(ex_router, "make_session_ctx_factory", self.factory),
                patch.object(ex_router, "settle_wiring_row", bound),
            ):
                answers.append(
                    await self._client_call(
                        lambda c: c.post(
                            f"/reservations/{res or self.a}/wiring/{layer}/{row_id}/settle",
                            json=sent,
                            headers=auth(user=self.admin) if headers is None else headers,
                        )
                    )
                )

        self.driven = await self._run([], _post)
        return answers[0]


async def switch_gone(stage: SettleStage):
    rid = await stage.seed_row(P1)
    await stage.seed_row(P2, switch=stage.s2)
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.end()
    await stage.teardown()
    stage.refuse, stage.gone = set(), {stage.s1}
    assert await stage.tick() == []
    assert (await stage.last_error(rid)).endswith(f"L2 switch {stage.s1} not found")
    return rid, "RELEASED"


async def pinned_join(stage: SettleStage):
    rid = await stage.seed_row(P1, status="FAILED", last_error=PACKAGE_PIN)
    await stage.seed_row(P2, switch=stage.s2)
    await stage.end()
    await stage.teardown()
    return rid, "ACTIVE"


async def held_join(stage: SettleStage):
    held = datetime.now(timezone.utc) + timedelta(minutes=5)
    rid = await stage.seed_row(P1, status="FAILED", claimed_until=held)
    await stage.seed_row(P2, switch=stage.s2)
    await stage.end()
    await stage.teardown()
    await stage.write("l2", rid, claimed_until=None)
    return rid, "ACTIVE"


KINDS = {"switch_gone": switch_gone, "pinned_join": pinned_join, "held_join": held_join}
