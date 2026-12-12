"""Seed a route-pin layout the one-live-pin index refuses, below the guard (issue #2007).

`uq_route_live_per_res_device` (WIRE-LEDGER-3) holds each (reservation, switch) key to
one pin that is not RELEASED, on PostgreSQL and on the SQLite the unit suites run on
(both enforce partial unique indexes), so a key holding an ACTIVE and a FAILED pin, or
two FAILED pins, can no longer be written. The tests of what `route_service` and the
consumer do with such a key (the key order of #1987, kept as it was) seed it on the
ledger as it stood before #2007: `restore_pre_2007_index` drops the one-live-pin index
from a test engine's `route_assignments` and creates the ACTIVE-only index it replaced
(`uq_route_active_per_res_device`, migration 0011), so a second ACTIVE pin of a key is
still refused there.
"""

from sqlalchemy import text

LIVE_INDEX = "uq_route_live_per_res_device"
PRE_2007_INDEX = "uq_route_active_per_res_device"


async def restore_pre_2007_index(engine, schema: str | None = None) -> None:
    """Swap the one-live-pin index of `route_assignments` on `engine` for the
    ACTIVE-only index it replaced; `schema` qualifies the names on PostgreSQL. A second
    call changes nothing."""
    prefix = f'"{schema}".' if schema else ""
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP INDEX IF EXISTS {prefix}{LIVE_INDEX}"))
        await conn.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {PRE_2007_INDEX} ON {prefix}route_assignments "
                "(reservation_id, device_id) WHERE status = 'ACTIVE'"
            )
        )
