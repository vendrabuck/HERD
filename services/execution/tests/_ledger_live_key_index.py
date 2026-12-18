"""Seed an L1 or L2 layout the one-live-row indexes refuse, below the guard (issue #2029).

`uq_l1_live_per_res_switch_pair` and `uq_l2_live_per_res_switch_port_vlan`
(WIRE-LEDGER-3) hold each L1 key (reservation, switch, canonical port pair) and each L2
key (reservation, switch, port, allocation) to one row that is not RELEASED, on
PostgreSQL and on the SQLite the unit suites run on (both enforce partial unique
indexes), so a key holding an ACTIVE and a FAILED row, or two FAILED rows, can no longer
be written. The tests of what the services do with such a key (the key order of #2009,
kept as it was) and of migration 0030's settle step seed it on the ledgers as they stood
before #2029: `drop_live_key_indexes` drops the two indexes from a test engine. The
ACTIVE-only indexes beside them (`uq_l1_active_per_switch_pair`,
`uq_l2_active_per_switch_port_vlan`) were not changed by #2029 and stay, so a second
ACTIVE row of a pair or of an allocation is still refused there.
"""

from sqlalchemy import text

LIVE_INDEXES = {
    "l1_connection_assignments": "uq_l1_live_per_res_switch_pair",
    "l2_port_assignments": "uq_l2_live_per_res_switch_port_vlan",
}


async def drop_live_key_indexes(engine, schema: str | None = None) -> None:
    """Drop both one-live-row indexes on `engine`; `schema` qualifies the names on
    PostgreSQL. A second call changes nothing."""
    prefix = f'"{schema}".' if schema else ""
    async with engine.begin() as conn:
        for index in LIVE_INDEXES.values():
            await conn.execute(text(f"DROP INDEX IF EXISTS {prefix}{index}"))
