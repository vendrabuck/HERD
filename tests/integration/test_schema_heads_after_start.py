"""Every schema-owning service's schema is at its chain's head once the stack is up
(issue #1349).

A service brings its schema to its build's Alembic head before it answers `/health`
(`herd_common.schema_init.create_all_and_stamp`, `migrate=True`): a fresh volume is
created and stamped at the head, and a stamped one is upgraded to it. This reads, for
each service of `docker-compose.yml` whose environment sets `DB_SCHEMA`, that schema's
`alembic_version` through the suite's `_psql` helper (`docker compose exec postgres
psql`), and compares it with the head of the same service's chain in this checkout
(`services/<service>/migrations`, read on the host with Alembic's ScriptDirectory).

The stack under test is built from this checkout, so a stamp other than the head means
a service started without reaching it. On CI's `integration` job and the gates the
volume is fresh, so this pins the fresh path's stamp for every chain; the upgrade of a
stamped schema is pinned by `services/common/tests/test_schema_upgrade_on_start_live_pg.py`.
"""

from __future__ import annotations

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory

from .conftest import REPO_ROOT, _psql


def _schemas() -> dict[str, str]:
    services = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]
    return {
        name: spec["environment"]["DB_SCHEMA"]
        for name, spec in services.items()
        if isinstance((spec or {}).get("environment"), dict) and "DB_SCHEMA" in spec["environment"]
    }


def _head(service: str) -> str:
    config = Config()
    config.set_main_option("script_location", str(REPO_ROOT / "services" / service / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


SCHEMAS = _schemas()


def test_the_compose_file_names_the_eleven_schema_owning_services():
    assert len(SCHEMAS) == 11, sorted(SCHEMAS)


@pytest.mark.parametrize("service", sorted(SCHEMAS))
def test_each_schema_is_stamped_at_its_chains_head_after_start(service):
    schema = SCHEMAS[service]
    result = _psql(f"SELECT version_num FROM {schema}.alembic_version", tuples_only=True)
    assert result.returncode == 0, f"psql failed: {result.stderr.strip()}"
    stamps = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert stamps == [_head(service)], (
        f"{service}: schema {schema} is stamped {stamps}, its chain's head is {_head(service)}"
    )
