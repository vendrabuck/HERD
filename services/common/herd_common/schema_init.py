"""Dev-startup schema creation that stays compatible with `make migrate`.

The services create their tables at startup with ``Base.metadata.create_all``
(a dev convenience; production runs Alembic). ``create_all`` never writes an
``alembic_version`` row, so a long-lived create_all-born volume cannot adopt
migrations: ``make migrate`` runs each chain from base against objects that
already exist and fails, and ``create_all`` itself cannot ALTER an existing
table to add a newly merged column (issue #278).

``create_all_and_stamp`` fixes the forward path without hiding the broken one:

- Fresh schema (no service tables yet): create the tables, then stamp the
  Alembic head so a later ``make migrate`` applies only new increments.
- Legacy create_all-born schema (tables exist, no stamp): do NOT stamp, because
  stamping head would falsely claim every merged migration is applied and mask
  genuinely missing columns. Log a loud, actionable warning instead. create_all
  still runs here (the historical limp-along behavior for a volume whose only
  real fix is recreation).
- Already migration-managed (an ``alembic_version`` row exists): do NOT run
  ``create_all`` at all; a stamped schema evolves only through Alembic
  (issue #419). Running create_all here used to silently pre-create any table a
  newly deployed model declares without advancing ``alembic_version``, so the
  table's own migration later crashed with DuplicateTableError on an
  upgraded-in-place stack. Skipping create_all kills that hazard for every
  new-table migration, past and future, without per-migration ``has_table``
  guards. The cost is that an upgraded-in-place stack does not see new tables
  until ``make migrate-<svc>`` runs; startup logs an actionable warning when it
  detects the stamp behind the chain head.

The decision keys off the state observed BEFORE ``create_all`` runs, so a table
that ``create_all`` is about to add does not flip a legacy volume to "fresh".

Upgrade at start (issue #1349). Called with ``migrate=True`` (every service passes
its ``DB_MIGRATE_ON_START`` setting, default true), a managed schema is brought to
this build's Alembic head before the call returns, so before the service's lifespan
finishes and uvicorn answers its first request, ``/health`` included:

- stamped behind the head: ``alembic upgrade head`` runs through the service's own
  ``migrations/env.py`` (the code ``make migrate`` runs), in a worker thread, since
  every env.py calls ``asyncio.run`` itself. Each env.py runs the whole upgrade in one
  transaction, so a failure leaves the schema at its old revision;
- stamped at the head: nothing runs and no lock is taken;
- stamped at a revision this build's chain does not contain (a newer build migrated
  it, then the image was rolled back): the start is refused, nothing is migrated
  down;
- stamped, and the chain cannot be read: the start is refused, since the service
  cannot tell whether the schema is at its head.

A refusal or a failed upgrade logs ONE error line naming the service, the schema, and
the revisions, with the exception's class name and never its text, and raises
``SchemaStartRefused`` carrying the same line and no chained exception, so the
startup traceback uvicorn prints holds no database text either. The fresh and legacy
paths, and every path with ``migrate=False``, behave as before.

Every write path (fresh create and stamp, legacy create, upgrade) runs under a
session-level Postgres advisory lock on ``schema_upgrade_lock_key(schema)``, held on a
dedicated connection, and re-reads the schema once it holds the lock: of two
processes starting together, one does the work and the other waits, then finds the
schema done. SQLite (the unit suites) takes no lock.

Where a revision finds its schema (issue #1830). The revision files read ``DB_SCHEMA``
from the process environment when they load, while ``env.py`` and the models take the
schema from ``Settings.db_schema``. ``export_db_schema`` puts the service's
``db_schema`` into ``DB_SCHEMA`` when the environment does not set it, and never
changes a set value: every ``migrations/env.py`` calls it before it runs the
migrations, and ``create_all_and_stamp`` calls it before it reads the chain, so a
hand-run ``alembic upgrade head`` with the variable unset builds the schema the models
declare.
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from sqlalchemy import MetaData, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from herd_common import advisory_lock

logger = logging.getLogger(__name__)

_ALEMBIC_VERSION_TABLE = "alembic_version"

# The advisory-lock key prefix of the startup schema upgrade. hashtext() hashes this
# string server-side, so it must stay byte-identical across builds: an old and a new
# replica starting together must contend for the same lock.
SCHEMA_UPGRADE_LOCK_PREFIX = "herd-schema-upgrade:"

# The setting a refusal line names: services read it as `db_migrate_on_start`
# (herd_common.base_settings.HerdBaseSettings) and pass it here as `migrate`.
MIGRATE_ON_START_VARIABLE = "DB_MIGRATE_ON_START"
_REMEDY_DOC = "docs/OPERATIONS.md, Upgrade path"

# The variable every revision reads its schema from when it loads (issue #1830).
DB_SCHEMA_VARIABLE = "DB_SCHEMA"


class SchemaStartRefused(RuntimeError):
    """The service must not start on this schema. The message is the logged line."""


def export_db_schema(db_schema: str | None) -> None:
    """Set ``DB_SCHEMA`` to the service's ``db_schema`` when the environment lacks it.

    The revision files read ``DB_SCHEMA`` when Alembic loads them. A command that runs
    ``env.py`` (``upgrade``, ``downgrade``, ``stamp``, and ``current`` among them)
    loads them after ``env.py`` has run up to ``context.run_migrations()``, so they find
    what this call set. ``alembic history`` (without ``-i``), ``heads``, ``branches``,
    ``show``, and a plain ``revision -m`` load them without running ``env.py`` at all,
    with the variable as the environment holds it (unset, in a hand-run outside
    compose); those connect to no database (they print,
    and ``revision`` writes a new file from the template). A value already in the
    environment, the empty string included, is left as it is (``docker-compose.yml``
    sets it for every service). An empty ``db_schema`` (the schemaless SQLite test
    databases) sets nothing: every revision but inventory's
    ``0006_add_device_name_unique`` reads an unset variable as the database's default
    schema, as the models read an empty ``db_schema``; that one reads it as
    ``inventory``.
    """
    if db_schema:
        os.environ.setdefault(DB_SCHEMA_VARIABLE, db_schema)


def alembic_config_value(value: str) -> str:
    """``value`` as Alembic's ``Config.set_main_option`` must be given it.

    The Config is a ConfigParser with interpolation: a bare ``%`` raises ValueError,
    and ``%%`` reads back as ``%``. A database URL holds a ``%`` whenever a character
    of it is percent-encoded, so every service's ``migrations/env.py`` passes its URL
    through this before setting ``sqlalchemy.url``.
    """
    return value.replace("%", "%%")


class SchemaInitResult(str, Enum):
    STAMPED_FRESH = "stamped_fresh"
    UNSTAMPED_LEGACY = "unstamped_legacy"
    ALREADY_MANAGED = "already_managed"


@dataclass(frozen=True)
class SchemaInitOutcome:
    """What ``create_all_and_stamp`` observed and did, in machine-readable form.

    ``action`` carries the unchanged three-way classification. ``missing_model_tables``
    surfaces the advisory drift set the managed path previously only logged (issue
    #463): model tables the database does not have. It is nonempty only on the
    ALREADY_MANAGED path, because the fresh and legacy paths still run
    ``create_all``, after which every model table exists.
    """

    action: SchemaInitResult
    missing_model_tables: frozenset[str] = frozenset()
    # The revision this call upgraded the schema from (issue #1349); None when this
    # call ran no upgrade, including when another process upgraded it first.
    upgraded_from: str | None = None
    # True when this call found the schema upgrade lock held and waited for it.
    waited_for_lock: bool = False

    @property
    def consumer_should_wait(self) -> bool:
        """True when an event consumer started now would fail on absent tables.

        Only a migration-managed schema can be in this state (boot never creates
        tables there, issue #419); ``make migrate`` is the remedy. Fresh and
        legacy schemas never gate: create_all ran, so nothing is missing.
        """
        return self.action is SchemaInitResult.ALREADY_MANAGED and bool(self.missing_model_tables)


def decide_schema_action(*, had_tables: bool, had_stamp: bool) -> SchemaInitResult:
    """Classify a schema from its pre-create_all state.

    An existing stamp always wins: a stamped schema is migration-managed
    regardless of table state. Otherwise, no tables means a fresh schema safe to
    stamp, and tables without a stamp is the broken create_all-born volume.
    """
    if had_stamp:
        return SchemaInitResult.ALREADY_MANAGED
    if not had_tables:
        return SchemaInitResult.STAMPED_FRESH
    return SchemaInitResult.UNSTAMPED_LEGACY


class SchemaStartStep(str, Enum):
    """What startup does to a schema (issue #1349), from its observed state."""

    CREATE_AND_STAMP = "create_and_stamp"  # fresh: create_all, then stamp the head
    CREATE_LEGACY = "create_legacy"  # unstamped with tables: create_all, no stamp
    UPGRADE = "upgrade"  # stamped behind the head, migrate on
    NO_CHANGE = "no_change"  # at the head, migrate off, or a stamp with no model table
    REFUSE_NEWER = "refuse_newer"  # stamp not in this build's chain, migrate on
    REFUSE_UNREADABLE_CHAIN = "refuse_unreadable_chain"  # stamped, chain unreadable

    @property
    def writes(self) -> bool:
        """True for the steps that change the schema, which run under the lock."""
        return self in (
            SchemaStartStep.CREATE_AND_STAMP,
            SchemaStartStep.CREATE_LEGACY,
            SchemaStartStep.UPGRADE,
        )


def decide_start_step(
    *,
    had_tables: bool,
    stamp: str | None,
    chain_head: str | None,
    chain_revisions: frozenset[str] | None,
    migrate: bool,
) -> SchemaStartStep:
    """Pick the startup step from the observed schema and this build's chain.

    ``chain_revisions`` is every revision of this build's chain, or None when the
    chain could not be read; ``chain_head`` is its head (None for an empty chain).
    Unstamped schemas follow ``decide_schema_action`` whatever ``migrate`` says. A
    stamped schema changes only with ``migrate`` on and model tables present. A stamp
    with no model table present (a manual stamp on an empty schema, or a partial
    restore that kept ``alembic_version``) is only reported, by decision: it is the
    warn-and-start of issue #419, kept as it was. An upgrade replays only the
    revisions after the stamp, so it would not recreate the tables of the stamp's own
    revision and those before it; it would repair a stamp at a revision that creates
    no model table (integration's 0001 creates only its schema), a state startup
    itself never produces, which this still only reports.
    """
    action = decide_schema_action(had_tables=had_tables, had_stamp=stamp is not None)
    if action is SchemaInitResult.STAMPED_FRESH:
        return SchemaStartStep.CREATE_AND_STAMP
    if action is SchemaInitResult.UNSTAMPED_LEGACY:
        return SchemaStartStep.CREATE_LEGACY
    if not migrate or not had_tables:
        return SchemaStartStep.NO_CHANGE
    if chain_revisions is None:
        return SchemaStartStep.REFUSE_UNREADABLE_CHAIN
    if stamp == chain_head:
        return SchemaStartStep.NO_CHANGE
    if stamp in chain_revisions:
        return SchemaStartStep.UPGRADE
    return SchemaStartStep.REFUSE_NEWER


def schema_upgrade_lock_key(schema: str | None) -> str:
    """The advisory-lock key of one schema's startup work: one lock per schema, so the
    eleven services starting together never wait for one another, and two replicas of
    one service always contend."""
    return f"{SCHEMA_UPGRADE_LOCK_PREFIX}{schema or ''}"


# -- The refusal lines (issue #1349). Each is the whole logged message and the -------
# -- SchemaStartRefused text; none carries an exception's own text. --------------------


def upgrade_failed_line(
    *, service: str, schema: str | None, stamp: str, head: str | None, error: str, now: str
) -> str:
    """``now`` says what the schema holds after the failure (``_revision_now``)."""
    return (
        f"Service '{service}': upgrading schema '{schema}' from revision {stamp} to {head} "
        f"failed with {error}; {now}. The service does not start. Fix the cause and start "
        f"it again, or set {MIGRATE_ON_START_VARIABLE}=false and run the migration by hand "
        f"({_REMEDY_DOC})."
    )


def not_at_head_line(
    *,
    service: str,
    schema: str | None,
    stamp: str,
    now: str,
    head: str | None,
    read_error: str | None = None,
) -> str:
    """``read_error``, the class name of what stopped the stamp being read after the
    upgrade, replaces ``now``: the service then cannot tell where the schema is."""
    if read_error is not None:
        where = (
            f"its revision could not be read afterwards ({read_error}), so the service "
            f"cannot tell whether it is at this build's head {head}"
        )
    else:
        where = f"{now}, not at this build's head {head}"
    return (
        f"Service '{service}': upgrading schema '{schema}' from revision {stamp} ran, but "
        f"{where}. The service does not start. Fix the cause and start it again, or set "
        f"{MIGRATE_ON_START_VARIABLE}=false and run the migration by hand ({_REMEDY_DOC})."
    )


def newer_schema_line(*, service: str, schema: str | None, stamp: str, head: str | None) -> str:
    return (
        f"Service '{service}': schema '{schema}' is stamped at revision {stamp}, which is "
        f"not in this build's migration chain (head {head}): a newer build migrated it. The "
        "service does not start on it and migrates nothing down. Start the newer build, "
        f"downgrade the schema with it, or set {MIGRATE_ON_START_VARIABLE}=false to start on "
        f"it anyway ({_REMEDY_DOC})."
    )


def unreadable_chain_line(
    *, service: str, schema: str | None, stamp: str, script_location: str, error: str
) -> str:
    return (
        f"Service '{service}': schema '{schema}' is stamped at revision {stamp}, and this "
        f"build's migration chain at {script_location} could not be read ({error}), so the "
        "service cannot tell whether the schema is at its head. The service does not "
        f"start. Fix the image, or set {MIGRATE_ON_START_VARIABLE}=false to start without "
        f"the check ({_REMEDY_DOC})."
    )


def _revision_now(stamp: str | None, *, before: str, read_error: str | None = None) -> str:
    """What a schema holds after an upgrade attempt, as a clause of a refusal line."""
    if read_error is not None:
        return f"its revision could not be read afterwards ({read_error})"
    if stamp == before:
        return f"the schema is still at revision {before}"
    return f"the schema is now at revision {stamp}"


def _qualified(schema: str | None, table: str) -> str:
    return f"{schema}.{table}" if schema else table


def _missing_model_tables_sync(
    connection: Connection, metadata: MetaData, schema: str | None
) -> set[str]:
    """Model tables absent from the database right now."""
    existing = set(inspect(connection).get_table_names(schema=schema))
    return {table.name for table in metadata.tables.values()} - existing


async def missing_model_tables(
    engine: AsyncEngine, metadata: MetaData, *, schema: str | None
) -> frozenset[str]:
    """Re-run the missing-tables check outside boot (the issue #463 readiness poll).

    Same computation ``create_all_and_stamp`` performs; a consumer gate polls it
    so `make migrate` creating the tables is observed without a restart.
    """
    schema = schema or None
    async with engine.connect() as conn:
        return frozenset(await conn.run_sync(_missing_model_tables_sync, metadata, schema))


def _inspect_state(
    connection: Connection, metadata: MetaData, schema: str | None
) -> tuple[bool, str | None, set[str]]:
    """Return (had_tables, stamp, missing_model_tables) before create_all runs.

    ``stamp`` is the recorded ``alembic_version`` revision, or None when the
    schema carries no stamp. ``missing_model_tables`` are model tables absent
    from the database, surfaced on the managed path via ``SchemaInitOutcome``.
    """
    inspector = inspect(connection)
    existing = set(inspector.get_table_names(schema=schema))
    model_tables = {table.name for table in metadata.tables.values()}
    had_tables = bool(existing & model_tables)
    missing_model_tables = model_tables - existing

    stamp: str | None = None
    if _ALEMBIC_VERSION_TABLE in existing:
        row = connection.execute(
            text(f"SELECT version_num FROM {_qualified(schema, _ALEMBIC_VERSION_TABLE)} LIMIT 1")
        ).first()
        stamp = row[0] if row is not None else None
    return had_tables, stamp, missing_model_tables


def _script_directory(script_location: str):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", script_location)
    return ScriptDirectory.from_config(config)


def _stamp_head(connection: Connection, schema: str | None, script_location: str) -> str | None:
    """Stamp the Alembic head into the schema, matching `alembic upgrade` layout.

    Returns the stamped revision, or None when the chain has no revisions.
    """
    from alembic.migration import MigrationContext

    script = _script_directory(script_location)
    head = script.get_current_head()
    if head is None:
        return None

    context = MigrationContext.configure(
        connection=connection,
        opts={"version_table_schema": schema},
    )
    context.stamp(script, head)
    return head


def _log_managed_schema_drift(
    log: logging.Logger,
    *,
    schema: str | None,
    script_location: str,
    stamp: str | None,
    had_tables: bool,
    missing_model_tables: set[str],
    chain: "_Chain | None" = None,
) -> None:
    """Advisory-only drift check for a migration-managed schema.

    Never raises: this path did not touch the Alembic script directory before
    issue #419, so a broken or missing script directory must not become a new
    boot failure mode. ``chain``, when the caller already read it, saves reading
    the script directory a second time.
    """
    if missing_model_tables and not had_tables:
        # A stamp with ZERO model tables present: a manual `alembic stamp` on an
        # empty schema, or a partial restore that kept alembic_version. Startup
        # changes nothing here (decide_start_step); an upgrade would replay only
        # the revisions after the stamp.
        log.warning(
            "Schema '%s' carries an Alembic stamp (%s) but none of the service's "
            "model tables exist: the stamp does not match the actual schema "
            "contents (a manual stamp on an empty schema, or a partial restore "
            "that kept alembic_version). Startup changes nothing on it, and "
            "`make migrate` runs only the revisions after the stamp, so it does not "
            "recreate the tables of the stamp's own revision or those before it. "
            "Either restore the schema contents or drop the alembic_version row so "
            "the next boot can bootstrap it fresh.",
            schema,
            stamp,
        )
        return

    if chain is not None and chain.revisions is not None:
        head = chain.head
        revisions = chain.revisions
    else:
        try:
            script = _script_directory(script_location)
            head = script.get_current_head()
            revisions = frozenset(revision.revision for revision in script.walk_revisions())
        except Exception as exc:  # advisory only; never block boot
            log.warning(
                "Schema '%s' is migration-managed; could not read the Alembic chain at %s "
                "to check for pending migrations: %s",
                schema,
                script_location,
                exc,
            )
            return

    if head is not None and stamp != head:
        if stamp in revisions:
            # The chain is linear, so a resolvable non-head stamp is behind head.
            log.warning(
                "Schema '%s' is migration-managed and stamped at %s, but this build's "
                "Alembic head is %s. Startup no longer pre-creates model tables on a "
                "managed schema (issue #419), so tables from unapplied migrations are "
                "absent until `make migrate` (or `make migrate-<svc>`) runs.",
                schema,
                stamp,
                head,
            )
        else:
            log.warning(
                "Schema '%s' is stamped at %s, which is not in this build's migration "
                "chain (head %s): the schema was migrated by a newer build than this "
                "image (a rollback). Startup makes no schema changes; behavior is "
                "read-compatible best-effort until the image and schema versions "
                "match again.",
                schema,
                stamp,
                head,
            )
    elif missing_model_tables:
        log.warning(
            "Schema '%s' is stamped at the Alembic head %s, but model tables %s do "
            "not exist and no migration is pending: a new-table migration appears "
            "to be missing from the chain. Startup does not create tables on a "
            "managed schema (issue #419); add the migration and run `make migrate`.",
            schema,
            stamp,
            sorted(missing_model_tables),
        )


@dataclass(frozen=True)
class _Chain:
    """This build's migration chain as startup needs it: the head and every revision,
    or the class name of what stopped it being read (``revisions`` is then None)."""

    head: str | None
    revisions: frozenset[str] | None
    error: str | None = None


def _read_chain(script_location: str) -> _Chain:
    try:
        script = _script_directory(script_location)
        head = script.get_current_head()
        revisions = frozenset(revision.revision for revision in script.walk_revisions())
    except Exception as exc:  # reported by class name in the refusal line
        return _Chain(head=None, revisions=None, error=type(exc).__name__)
    return _Chain(head=head, revisions=revisions)


def _alembic_upgrade_head(script_location: str) -> None:
    """``alembic upgrade head`` through the service's own ``migrations/env.py``.

    The Config has no ini file, so env.py's ``fileConfig`` (which would replace the
    service's logging setup) does not run; env.py reads the database URL from the
    service's own settings, as it does under ``make migrate``. Synchronous: the
    caller runs it in a worker thread, since env.py calls ``asyncio.run``.
    """
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", script_location)
    command.upgrade(config, "head")


def _read_stamp_sync(connection: Connection, schema: str | None) -> str | None:
    if _ALEMBIC_VERSION_TABLE not in inspect(connection).get_table_names(schema=schema):
        return None
    row = connection.execute(
        text(f"SELECT version_num FROM {_qualified(schema, _ALEMBIC_VERSION_TABLE)} LIMIT 1")
    ).first()
    return row[0] if row is not None else None


async def _stamp_after_upgrade(
    engine: AsyncEngine, schema: str | None
) -> tuple[str | None, str | None]:
    """(stamp, None), or (None, the class name of what stopped the read)."""
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(_read_stamp_sync, schema), None
    except Exception as exc:  # reported by class name only
        return None, type(exc).__name__


@asynccontextmanager
async def _schema_lock(
    engine: AsyncEngine, schema: str | None, *, service: str, log: logging.Logger
) -> AsyncIterator[bool]:
    """Hold the schema's startup lock for the body; yield whether this call waited.

    A session-level advisory lock (``herd_common.advisory_lock``) on a dedicated
    connection of a NullPool engine, so the lock can never ride back into the
    service's pool: closing that connection, which ``dispose`` does whatever
    happened, ends the session and the lock with it. No lock on SQLite.
    """
    if not advisory_lock.is_postgres_dialect(engine.dialect.name):
        yield False
        return
    key = schema_upgrade_lock_key(schema)
    lock_engine = create_async_engine(engine.url, poolclass=NullPool, hide_parameters=True)
    try:
        async with lock_engine.connect() as conn:
            waited = not await advisory_lock.session_try_lock(conn, key)
            if waited:
                log.info(
                    "Service '%s': another process holds the startup lock of schema '%s'; "
                    "waiting for it to finish.",
                    service,
                    schema,
                )
                await advisory_lock.session_lock(conn, key)
            # The lock calls autobegin a transaction; end it, the session lock stays.
            await conn.commit()
            try:
                yield waited
            finally:
                try:
                    await advisory_lock.session_unlock(conn, key)
                    await conn.commit()
                except Exception:  # the dispose below ends the session and the lock
                    pass
    finally:
        await lock_engine.dispose()


def _refuse(
    log: logging.Logger, line: str, *, reason: str, schema: str | None, error: str | None = None
) -> SchemaStartRefused:
    """Log the refusal line once and return the exception to raise (``from None``)."""
    log.error(
        line,
        extra={
            "action": "schema_start_refused",
            "reason": reason,
            "db_schema": schema,
            "error_class": error,
        },
    )
    return SchemaStartRefused(line)


async def create_all_and_stamp(
    engine: AsyncEngine,
    metadata: MetaData,
    *,
    schema: str | None,
    script_location: str | Path,
    log: logging.Logger | None = None,
    service: str | None = None,
    migrate: bool = False,
) -> SchemaInitOutcome:
    """Bring a service's schema to what this build needs before the service serves.

    ``schema`` is the service's ``db_schema`` (None for the schemaless SQLite
    test databases). ``script_location`` points at the service's ``migrations``
    directory. ``service`` names the service in the log lines (the schema name
    when None). Idempotent: safe on every startup. A ``schema`` is first exported as
    ``DB_SCHEMA`` when the environment does not set it (``export_db_schema``), so the
    revisions this call loads and runs use it.

    A fresh schema gets ``create_all`` and the head stamp; an unstamped schema with
    tables (legacy) gets ``create_all`` and a warning. A schema with an
    ``alembic_version`` stamp never gets ``create_all`` (issue #419). With
    ``migrate`` false it is not touched at all and only the advisory drift
    warnings are logged; with ``migrate`` true (issue #1349) a stamp behind the
    head is upgraded to it before this returns, and a stamp this build's chain does
    not contain, or a chain that cannot be read, raises ``SchemaStartRefused``
    after one error line (see the module docstring). A failed upgrade raises it
    too. Each write runs under the schema's startup lock.

    Returns a ``SchemaInitOutcome``: the classification in ``.action`` (same
    three-way semantics as before issue #463; an upgraded schema is
    ``ALREADY_MANAGED``) plus the managed-path ``missing_model_tables`` set, so a
    caller can gate work that would fail on an absent table (a NATS consumer)
    instead of relying on the advisory log line. The advisory drift check itself
    still never raises.
    """
    log = log or logger
    script_location = str(script_location)
    # Before anything below loads a revision file (issue #1830).
    export_db_schema(schema)
    # An empty db_schema (the schemaless SQLite test databases) means "default
    # schema"; SQLAlchemy and Alembic express that as None, not "".
    schema = schema or None
    label = service or str(schema)

    async with engine.connect() as conn:
        had_tables, stamp, missing = await conn.run_sync(_inspect_state, metadata, schema)
    chain = _read_chain(script_location) if migrate and stamp is not None else None
    step = decide_start_step(
        had_tables=had_tables,
        stamp=stamp,
        chain_head=chain.head if chain else None,
        chain_revisions=chain.revisions if chain else None,
        migrate=migrate,
    )
    if not step.writes:
        return _finish_without_writes(
            step,
            log,
            label=label,
            schema=schema,
            script_location=script_location,
            stamp=stamp,
            had_tables=had_tables,
            missing=missing,
            chain=chain,
        )

    async with _schema_lock(engine, schema, service=label, log=log) as waited:
        # Re-read under the lock: another process may have done the work meanwhile.
        async with engine.begin() as conn:
            had_tables, stamp, missing = await conn.run_sync(_inspect_state, metadata, schema)
            if migrate and stamp is not None and chain is None:
                chain = _read_chain(script_location)
            step = decide_start_step(
                had_tables=had_tables,
                stamp=stamp,
                chain_head=chain.head if chain else None,
                chain_revisions=chain.revisions if chain else None,
                migrate=migrate,
            )
            if step in (SchemaStartStep.CREATE_AND_STAMP, SchemaStartStep.CREATE_LEGACY):
                await _create(
                    conn, metadata, step, log, schema=schema, script_location=script_location
                )
                # create_all ran on this path, so every model table now exists.
                return SchemaInitOutcome(
                    decide_schema_action(had_tables=had_tables, had_stamp=False),
                    waited_for_lock=waited,
                )
        if step is not SchemaStartStep.UPGRADE:
            if waited:
                log.info(
                    "Service '%s': schema '%s' is at revision %s after the wait; another "
                    "process did the work.",
                    label,
                    schema,
                    stamp,
                )
            outcome = _finish_without_writes(
                step,
                log,
                label=label,
                schema=schema,
                script_location=script_location,
                stamp=stamp,
                had_tables=had_tables,
                missing=missing,
                chain=chain,
            )
            return SchemaInitOutcome(
                outcome.action, outcome.missing_model_tables, waited_for_lock=waited
            )
        return await _upgrade(
            engine,
            metadata,
            log,
            label=label,
            schema=schema,
            script_location=script_location,
            stamp=stamp,
            chain=chain,
            waited=waited,
        )


async def _create(
    conn,
    metadata: MetaData,
    step: SchemaStartStep,
    log: logging.Logger,
    *,
    schema: str | None,
    script_location: str,
) -> None:
    """The fresh and legacy paths, unchanged since issue #419, in the caller's
    transaction."""
    await conn.run_sync(metadata.create_all)
    if step is SchemaStartStep.CREATE_AND_STAMP:
        head = await conn.run_sync(_stamp_head, schema, script_location)
        if head is None:
            log.warning(
                "Fresh schema '%s' created but no Alembic revisions were found at %s; "
                "left unstamped.",
                schema,
                script_location,
            )
        else:
            log.info(
                "Fresh schema '%s' created; stamped Alembic head %s so a later "
                "`make migrate` applies future increments.",
                schema,
                head,
            )
    else:
        log.warning(
            "Schema '%s' has tables but no Alembic version stamp: a legacy "
            "create_all-born volume. `make migrate` will fail (objects already "
            "exist) and newly merged migration columns are missing, so affected "
            "routes may return 500. Recreate the Postgres volume "
            "(`docker compose down -v` then bring the stack back up) to fix. "
            "See docs/TROUBLESHOOTING.md.",
            schema,
        )


def _finish_without_writes(
    step: SchemaStartStep,
    log: logging.Logger,
    *,
    label: str,
    schema: str | None,
    script_location: str,
    stamp: str | None,
    had_tables: bool,
    missing: set[str],
    chain: _Chain | None,
) -> SchemaInitOutcome:
    """A managed schema this call does not change: refuse it, or report its drift."""
    if step is SchemaStartStep.REFUSE_NEWER:
        raise _refuse(
            log,
            newer_schema_line(
                service=label, schema=schema, stamp=str(stamp), head=chain.head if chain else None
            ),
            reason="newer_schema",
            schema=schema,
        ) from None
    if step is SchemaStartStep.REFUSE_UNREADABLE_CHAIN:
        error = chain.error if chain else None
        raise _refuse(
            log,
            unreadable_chain_line(
                service=label,
                schema=schema,
                stamp=str(stamp),
                script_location=script_location,
                error=str(error),
            ),
            reason="unreadable_chain",
            schema=schema,
            error=error,
        ) from None
    _log_managed_schema_drift(
        log,
        schema=schema,
        script_location=script_location,
        stamp=stamp,
        had_tables=had_tables,
        missing_model_tables=missing,
        chain=chain,
    )
    return SchemaInitOutcome(SchemaInitResult.ALREADY_MANAGED, frozenset(missing))


async def _upgrade(
    engine: AsyncEngine,
    metadata: MetaData,
    log: logging.Logger,
    *,
    label: str,
    schema: str | None,
    script_location: str,
    stamp: str | None,
    chain: _Chain | None,
    waited: bool,
) -> SchemaInitOutcome:
    """Run ``alembic upgrade head`` under the caller's lock and check the result."""
    head = chain.head if chain else None
    before = str(stamp)
    log.info(
        "Service '%s': upgrading schema '%s' from revision %s to %s.", label, schema, before, head
    )
    failure: str | None = None
    try:
        await asyncio.to_thread(_alembic_upgrade_head, script_location)
    except Exception as exc:  # reported by class name only, never its text
        failure = type(exc).__name__
    # Outside the except block, so the refusal carries no chained exception at all.
    after, read_error = await _stamp_after_upgrade(engine, schema)
    now = _revision_now(after, before=before, read_error=read_error)
    if failure is not None:
        raise _refuse(
            log,
            upgrade_failed_line(
                service=label, schema=schema, stamp=before, head=head, error=failure, now=now
            ),
            reason="upgrade_failed",
            schema=schema,
            error=failure,
        ) from None
    if read_error is not None or after != head:
        raise _refuse(
            log,
            not_at_head_line(
                service=label,
                schema=schema,
                stamp=before,
                now=now,
                head=head,
                read_error=read_error,
            ),
            reason="not_at_head",
            schema=schema,
            error=read_error,
        ) from None
    log.info(
        "Service '%s': upgraded schema '%s' from revision %s to %s.", label, schema, before, after
    )
    missing = await missing_model_tables(engine, metadata, schema=schema)
    _log_managed_schema_drift(
        log,
        schema=schema,
        script_location=script_location,
        stamp=after,
        had_tables=True,
        missing_model_tables=set(missing),
        chain=chain,
    )
    return SchemaInitOutcome(
        SchemaInitResult.ALREADY_MANAGED, missing, upgraded_from=before, waited_for_lock=waited
    )
