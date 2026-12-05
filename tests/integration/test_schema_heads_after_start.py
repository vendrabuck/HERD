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
volume is fresh, so this pins the fresh path's create and stamp (OPS-SCHEMA-2) for every
chain; the upgrade of a stamped schema is pinned by
`services/common/tests/test_schema_upgrade_on_start_live_pg.py`. The set of services is
checked against the chains in `services/*/migrations/env.py`, not against a count.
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
    config.set_main_option("script_location", str(SERVICES_DIR / service / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


SERVICES_DIR = REPO_ROOT / "services"
SCHEMAS = _schemas()


def test_the_compose_file_names_every_service_with_a_migration_chain():
    # Derived, not counted: a service whose chain exists but that compose gives no
    # DB_SCHEMA (or the reverse) would otherwise drop out of the check below unseen.
    chains = {path.parent.parent.name for path in SERVICES_DIR.glob("*/migrations/env.py")}
    assert chains, f"no migration chain under {SERVICES_DIR}"
    assert set(SCHEMAS) == chains, (
        f"in compose only: {sorted(set(SCHEMAS) - chains)}; "
        f"with a chain only: {sorted(chains - set(SCHEMAS))}"
    )


@pytest.mark.parametrize("service", sorted(SCHEMAS))
def test_each_schema_is_stamped_at_its_chains_head_after_start(service):
    schema = SCHEMAS[service]
    result = _psql(f"SELECT version_num FROM {schema}.alembic_version", tuples_only=True)
    assert result.returncode == 0, f"psql failed: {result.stderr.strip()}"
    stamps = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert stamps == [_head(service)], (
        f"{service}: schema {schema} is stamped {stamps}, its chain's head is {_head(service)}"
    )
