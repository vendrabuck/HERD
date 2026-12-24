import os
import tempfile

import pytest
from app.config_schema import CONFIG_SCHEMA
from app.main import app
from httpx import ASGITransport, AsyncClient

# The config-page password every test starts with (tmp_config_dir seeds it).
CFG_PASSWORD = "test-config-pass"


@pytest.fixture(autouse=True)
def tmp_config_dir(monkeypatch):
    """Use a temporary directory for config storage in all tests."""
    # Clear schema-managed env vars so tests see a clean environment by default;
    # individual tests can re-set what they need via monkeypatch.setenv.
    for field in CONFIG_SCHEMA:
        monkeypatch.delenv(field["key"], raising=False)

    # Seed a known config-page password by default so the login/write tests are
    # deterministic and the write surface is unlocked (an operator-set
    # CONFIG_ADMIN_PASSWORD counts as rotated, issue #256). Tests that exercise
    # the random-seed / locked branch clear this var themselves.
    monkeypatch.setenv("CONFIG_ADMIN_PASSWORD", CFG_PASSWORD)

    # A fresh login limiter per test, so failed logins in one test never make
    # another wait. Tests that need a clock or knobs of their own replace it.
    import app.login_limits as login_limits

    monkeypatch.setattr(login_limits, "LIMITER", login_limits.LoginLimiter())

    # A fresh last-restart record per test (issue #1433), for the same reason.
    import app.restart_record as restart_record

    monkeypatch.setattr(restart_record, "RECORD", restart_record.RestartRecord())

    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("HERD_CONFIG_DATA_DIR", tmpdir)
        # Patch the module-level variables in config_store
        import app.config_store as store

        monkeypatch.setattr(store, "DATA_DIR", tmpdir)
        monkeypatch.setattr(store, "CONFIG_FILE", os.path.join(tmpdir, "config.json"))
        monkeypatch.setattr(store, "AUTH_FILE", os.path.join(tmpdir, "config_auth.json"))
        # What this process has judged about an earlier test's stored hash.
        monkeypatch.setattr(store, "_judged", None)
        yield tmpdir


@pytest.fixture
async def client():
    """A client of the config app, signed in with the seeded password."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/login", json={"password": CFG_PASSWORD})
        c.headers["Authorization"] = f"Bearer {resp.json()['token']}"
        yield c
