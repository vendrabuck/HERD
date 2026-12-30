"""A retry pass that read an older fork beside the saves made since, on each wiring layer
(WIRE-CLAIM-12). Shared by test_a_row_written_since_a_retry_read_it.py (SQLite) and
test_a_row_written_since_a_retry_read_it_live_pg.py (PostgreSQL 16).

`LayerStage` is `TwoPassStage` with one link on one switch of the named layer: a pair of ports
of a Layer 1 switch, a port of a Layer 2 switch, or a Layer 3 switch with one route. The saves
run through the consumer's handler. `retry_beside(saves)` runs one retry pass and, inside its
read of the fork, which answers without the link, the saves of `saves`: the pass has its rows
and an older fork, and then settles.
"""

import uuid

from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
from app.services.wiring_settle import SETTLE_MODELS
from sqlalchemy import select

from tests._one_pass_stage import _WHO, RETRY, SAVE, TwoPassStage
from tests._upstream_stub import StubUpstreamReader, always

LAYERS = tuple(SETTLE_MODELS)
A, B = "p1", "p2"
ROUTE = {"destination": "10.0.0.0/24", "interface": "eth1", "next_hop": "10.0.0.1"}
BUILD = {"l1": "connect_ports", "l2": "add_to_vlan", "l3": "configure_route"}


class LayerStage(TwoPassStage):
    def __init__(self, sessions, layer: str):
        super().__init__(sessions)
        self.layer = layer
        self.wanted = ()
        # What the Layer 3 switch has configured; None for a switch with no configuration.
        self.configured: dict | None = {"config": {"routes": [ROUTE]}}

    # --- one switch, one link ---

    async def _device(self, device_id, client=None):
        device = await super()._device(device_id, client)
        if str(device_id) == self.s1:
            device["connection_type"] = f"Layer {self.layer[1]} Switch"
        return device

    def _hops(self, wired: bool) -> list[dict]:
        ports = ((A, B) if self.layer == "l1" else (A,)) if wired else ()
        return [
            {
                "device_a_id": str(uuid.uuid4()),
                "port_a": "eth0",
                "device_b_id": self.s1,
                "port_b": port,
                "layer": "L1",
                "physical_connection_id": None,
                "edge_key": "the link",
            }
            for port in ports
        ]

    def _reads(self, forks) -> StubUpstreamReader:
        return StubUpstreamReader(
            devices=self._device,
            templates=self._template,
            latest_configs=always(self.configured),
            fork_intents=forks,
            protected_ports=always(frozenset()),
        )

    def _reader(self) -> StubUpstreamReader:
        return self._reads(lambda _res: self._hops(bool(self.wanted)))

    # --- the passes ---

    async def save(self, wired: bool) -> str:
        """The next version of the fork, with the link or without it."""
        return await self.commit(*(("the link",) if wired else ()))

    async def retry_beside(self, *saves: bool, by_hand: bool = False) -> dict:
        """One retry pass whose fork read answers without the link, `saves` made in it."""

        async def _older_fork(_res):
            for wired in saves:
                await self.save(wired)
            _WHO.set(RETRY)
            return self._hops(False)

        _WHO.set(RETRY)
        reader = self._reads(_older_fork)
        if by_hand:
            return await reattempt_reservation(self.a, self.factory(), reader=reader)
        return await run_wiring_retry_tick(self.factory(), reader=reader)

    async def two_failed_builds(self) -> uuid.UUID:
        """Two versions ask for the link and the login fails: its row waits for the retry."""
        self.answers = {(SAVE, "login"): "refused", (RETRY, "login"): "refused"}
        for _ in range(2):
            await self.save(True)
        (row,) = await self.live()
        assert (row.status, row.intended) == ("FAILED", "ACTIVE")
        return row.id

    # --- the ledger ---

    async def live(self) -> list:
        """The link's rows that are not RELEASED."""
        model = SETTLE_MODELS[self.layer]
        async with self.sessions() as s:
            rows = await s.scalars(
                select(model).where(
                    model.reservation_id == uuid.UUID(self.a), model.status != "RELEASED"
                )
            )
            return list(rows)

    async def read(self, row_id):
        async with self.sessions() as s:
            return await s.get(SETTLE_MODELS[self.layer], row_id)

    def values(self, row) -> dict:
        """Every column of a row but its revision."""
        return {c.key: getattr(row, c.key) for c in row.__table__.c if c.key != "revision"}

    def builds(self) -> list[str]:
        return [action for _who, action, *_rest in self.driven if action in BUILD.values()]
