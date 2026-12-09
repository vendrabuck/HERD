"""The per-service half of the upgrade-at-start live suite (issue #1349).

`test_schema_upgrade_on_start_live_pg.py` runs this file as a child process whose
current directory is a service's directory (`services/<svc>`), for the reason
`_migration_parity_child.py` gives: every service names its package `app` and its
migrations read `DB_SCHEMA` when they load. The environment is
`_migration_parity.child_environment`'s, with `DATABASE_URL` naming the test's own
database and no `DB_SCHEMA`, as a hand-run outside compose meets it: in `prepare` the
service's own `env.py` sets it from `Settings.db_schema`, and in `start`
`create_all_and_stamp` sets it before it reads the chain and the `env.py` it runs then
finds it set (issue #1830). Two
modes, each writing a JSON result to the file its first argument names:

- `prepare <revision>`: `alembic upgrade <revision>` through the service's own
  `migrations/env.py`, the release before this one;
- `start`: imports `app.main` (so `Base.metadata` holds every table the service
  declares) and calls `herd_common.schema_init.create_all_and_stamp` with the
  service's own engine, metadata, schema, and migrations directory, `service=` its
  directory name and `migrate=settings.db_migrate_on_start`, as its lifespan does.
  The result records the outcome (its action, the revision it upgraded from, whether
  it waited for the lock, the missing tables) or the refusal, and every log message.

Nothing here prints a database URL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import traceback
from pathlib import Path


class _Messages(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _prepare(result: dict, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path("migrations").resolve()))
    command.upgrade(config, revision)
    result["prepared"] = revision


def _start(result: dict) -> None:
    import app.main  # noqa: F401  (registers every model the booted service declares)
    from app.config import settings
    from app.database import Base, engine
    from herd_common.schema_init import SchemaStartRefused, create_all_and_stamp

    handler = _Messages()
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    async def run() -> None:
        try:
            outcome = await create_all_and_stamp(
                engine,
                Base.metadata,
                schema=settings.db_schema,
                script_location=Path("migrations").resolve(),
                service=Path.cwd().name,
                migrate=settings.db_migrate_on_start,
            )
            result["action"] = outcome.action.value
            result["upgraded_from"] = outcome.upgraded_from
            result["waited_for_lock"] = outcome.waited_for_lock
            result["missing_model_tables"] = sorted(outcome.missing_model_tables)
        except SchemaStartRefused as refused:
            result["refused"] = str(refused)
        finally:
            await engine.dispose()

    asyncio.run(run())
    result["messages"] = handler.messages


def main(output_path: str, mode: str, *args: str) -> int:
    sys.path[0] = os.getcwd()
    result: dict = {"error": None}
    try:
        if mode == "prepare":
            _prepare(result, args[0])
        else:
            _start(result)
    except Exception:
        result["error"] = traceback.format_exc(limit=-8)
    Path(output_path).write_text(json.dumps(result, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
