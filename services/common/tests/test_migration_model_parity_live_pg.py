"""Every service's migration chain builds the schema its models declare (issue #1348).

A fresh stack never runs a migration: `herd_common.schema_init.create_all_and_stamp`
builds each schema from the models and stamps the chain's head. A stack upgraded in
place built the same schema with `alembic upgrade`. Nothing else compares the two,
so an index, a constraint, a default, or a nullability the two paths build
differently goes unnoticed until it shows as a slow query or a constraint that exists
only on new installs.

For every service that `_migration_parity.discover_chains` finds (every
`services/*/migrations/env.py`; `test_migration_parity.py` fails if a service shows
any other sign of owning tables and is not found), one test, in two databases of
its own created on the database `HERD_TEST_PG_DSN` names and dropped after
(`herd_parity_<service>_<random>_chain` and `..._fresh`, each set up by
`infra/postgres/init.sql`), runs `_migration_parity_child.py` in the service's
directory and requires:

- the chain has exactly one head, `alembic upgrade head` from an empty schema
  succeeds, and it stamps that head;
- `create_all_and_stamp` treats the other database as fresh;
- every difference is waived by an entry of `_migration_parity.ALLOWED_DIFFERENCES`
  with its (service, kind, object) and its exact detail, and every entry for the
  service waives a difference. Differences come from three places:
  `alembic.autogenerate.compare_metadata` of the chain-built database against
  `Base.metadata` with type and server-default comparison on (tables, columns,
  types, nullability, server defaults, comments, indexes, unique constraints,
  foreign keys); a comparison of the Postgres catalog of the chain-built database
  with that of the model-built one (every non-system schema: schemas; tables with
  their comment and persistence (permanent or unlogged); columns by type, NOT
  NULL, default expression, identity, generated, collation, and comment;
  constraints of every kind including CHECK by name, definition, and comment;
  indexes by name, full definition including expression and partial-index
  predicate, and comment; enum labels in order; domains by base type, NOT NULL,
  default, and named constraints; sequences by data type, start, increment,
  minimum, maximum, cache, and cycle; views and functions by definition; triggers);
  and what `alembic downgrade base` leaves behind besides the version table;
- for a service in `_migration_parity.REPLAY_REVISIONS` whose listed revision is the
  head: that revision, replayed on the model-built database from its parent,
  changes nothing in its catalog and stamps itself.

Limits, not seen by any of the three: column ORDER (a column a migration adds lands
last; deliberate); ownership, grants, row-level security, table storage parameters,
tablespaces, statistics targets, and extensions; comments on anything but tables,
columns, constraints, and indexes (schemas, types, sequences, views, functions,
triggers); whether a table is partitioned and by what key, and table inheritance
(a partition or a child is still seen as a table); an aggregate's body (compared
by name and arguments only); a sequence's owning column; a column's storage mode
and compression; replica identity; any other kind of catalog object (rules, casts,
operators, user-defined collations, extended statistics, publications, and the
like); a data migration's effect on rows (the databases are empty); a downgrade
that runs but leaves the schema at base differently shaped than before the chain
ran, beyond objects left behind (no second upgrade is run, since three chains
cannot: see the allowlist); a service's runtime behavior on either schema.
compare_metadata's own blind spots (CHECK constraints, enum label order,
partial-index predicates) are covered by the catalog comparison; what the catalog
comparison cannot see that compare_metadata can (a model object `create_all`
silently does not build) is covered the other way round.

The databases are created and dropped on the server the DSN names, which needs the
CREATEDB privilege; nothing is written to the database the DSN names itself.

Skipped, connecting to nothing, unless HERD_TEST_PG_DSN names a database (issue
#1401); HERD_TEST_PG_REQUIRED=1 turns any skip into an error. The rule lives in ONE
helper, herd_common.pg_live_suite.pg_live_target.
"""

from __future__ import annotations

import pytest
from herd_common.pg_live_suite import pg_live_target

from tests._migration_parity import (
    REPLAY_REVISIONS,
    diff_catalogs,
    differences_of,
    discover_chains,
    evaluate,
    failure_report,
    run_service_check,
)

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.mark.parametrize("service", discover_chains())
def test_migration_chain_builds_the_model_schema(service, tmp_path):
    result = run_service_check(PG_DSN, service, tmp_path)
    assert result.get("error") is None, (
        f"{service}: the check stopped at step {result.get('step')!r}:\n"
        f"{result.get('error')}\nchild stderr (tail):\n{result.get('child_stderr_tail')}"
    )
    assert len(result["heads"]) == 1, f"{service}: expected one head, got {result['heads']}"
    assert result["stamp"] == result["heads"], (
        f"{service}: upgrade head stamped {result['stamp']}, the chain's head is {result['heads']}"
    )
    assert result["fresh_action"] == "stamped_fresh", (
        f"{service}: create_all_and_stamp did not see an empty schema ({result['fresh_action']})"
    )

    unexpected, stale = evaluate(service, differences_of(result))
    assert not unexpected and not stale, failure_report(service, unexpected, stale)

    replay = REPLAY_REVISIONS.get(service)
    if replay and replay in result["heads"]:
        assert result["replayed_stamp"] == [replay], (
            f"{service}: replaying {replay} stamped {result['replayed_stamp']}"
        )
        changed = diff_catalogs(
            result["replayed_catalog"], result["fresh_catalog"], result["schema"]
        )
        assert not changed, (
            f"{service}: revision {replay}, replayed on a schema the models built, changed "
            "it (each entry reads 'chain' for the replayed schema, 'model' for the one "
            "create_all built):\n" + "\n".join(f"  {d}" for d in changed)
        )
