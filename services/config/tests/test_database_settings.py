"""The database credentials are set in .env only (OPS-CONFIG-37, issue #1755).

The config page offered POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_DB and saved
them, but under compose no service connected with them: every service's
DATABASE_URL is built by docker-compose.yml from .env, and an environment
DATABASE_URL outranks the one the config loader derives from the file (OPS-SET-6).
These tests hold the page's claim to what the services do: it offers and saves none
of the three, a file from before keeps them untouched, a hand-placed `database_url`
is refused, and each service's own settings, with compose's environment, connect
with the URL built from .env whatever the file holds.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from app import config_store
from app.config_schema import CONFIG_SCHEMA, REQUIRED_KEYS
from app.config_store import bootstrap_from_env, load_config
from app.main import app
from httpx import ASGITransport, AsyncClient

CFG_PASSWORD = "test-config-pass"
SERVICES_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = SERVICES_DIR.parent
DATABASE_KEYS = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
GOOD = {
    "AUTH_SECRET_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef",
    "INTERNAL_API_TOKEN": "tok123",
}
# What a config.json saved before issue #1755 holds: the page's database values,
# which differ from .env's.
OLD_FILE = {
    **GOOD,
    "POSTGRES_USER": "page-user",
    "POSTGRES_PASSWORD": "page-password",
    "POSTGRES_DB": "page-db",
}
DOT_ENV = {"POSTGRES_USER": "herd", "POSTGRES_PASSWORD": "env-password", "POSTGRES_DB": "herd"}


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/login", json={"password": CFG_PASSWORD})
        c.headers["Authorization"] = f"Bearer {resp.json()['token']}"
        yield c


def _write(values: dict) -> bytes:
    with open(config_store.CONFIG_FILE, "w") as f:
        json.dump(values, f)
    with open(config_store.CONFIG_FILE, "rb") as f:
        return f.read()


def _file_bytes() -> bytes | None:
    try:
        with open(config_store.CONFIG_FILE, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


# --- the page neither offers nor saves them ---


async def test_the_schema_offers_no_database_setting():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        fields = (await c.get("/schema")).json()["fields"]
    keys = {f["key"] for f in fields}
    assert keys == {f["key"] for f in CONFIG_SCHEMA}
    assert not keys & {*DATABASE_KEYS, "DATABASE_URL"}
    assert "Database" not in {f["group"] for f in fields}
    assert REQUIRED_KEYS == ["AUTH_SECRET_KEY", "INTERNAL_API_TOKEN"]


@pytest.mark.parametrize("key", DATABASE_KEYS)
async def test_a_save_naming_a_database_setting_is_refused_and_writes_nothing(client, key):
    before = _write(GOOD)
    resp = await client.put("/settings", json={"values": {**GOOD, key: "x"}})
    assert resp.status_code == 422
    assert resp.json() == {"detail": {"errors": [f"Unknown settings: {key}"]}}
    assert _file_bytes() == before


async def test_a_file_from_before_keeps_its_database_values_unshown_and_unchanged(
    client, monkeypatch
):
    """The editor never shows them, from the file or the environment, so a save
    cannot send them; the save carries the file's values over unchanged, as it does
    every key outside the schema (OPS-CONFIG-12), so a service started without
    DATABASE_URL in its environment still derives the URL it derived before."""
    for key, value in DOT_ENV.items():
        monkeypatch.setenv(key, value)
    _write(OLD_FILE)
    shown = (await client.get("/settings")).json()["values"]
    assert not set(shown) & set(DATABASE_KEYS)
    resp = await client.put("/settings", json={"values": {**shown, "LOG_LEVEL": "DEBUG"}})
    assert resp.status_code == 200, resp.text
    saved = load_config()
    assert {k: saved[k] for k in DATABASE_KEYS} == {k: OLD_FILE[k] for k in DATABASE_KEYS}
    assert saved["LOG_LEVEL"] == "DEBUG"


def test_the_bootstrap_needs_and_copies_no_database_setting(monkeypatch):
    for key, value in {**GOOD, **DOT_ENV}.items():
        monkeypatch.setenv(key, value)
    assert bootstrap_from_env() is True
    assert load_config() == GOOD


# --- a hand-placed database_url is refused ---


def _database_url_message(key: str) -> str:
    return (
        f"DATABASE_URL is in config.json as {key}, which the config service refuses: the "
        f"database connection is set in .env only; remove {key} from "
        f"{config_store.CONFIG_FILE} by hand"
    )


@pytest.mark.parametrize("key", ["database_url", "DATABASE_URL", "Database_Url"])
@pytest.mark.parametrize("value", ["postgresql+asyncpg://u:p@db:5432/x", "", None])
async def test_a_hand_placed_database_url_is_refused_by_the_read_and_every_save(client, key, value):
    before = _write({**GOOD, key: value})
    read = await client.get("/settings")
    assert read.status_code == 409
    assert read.json() == {"detail": _database_url_message(key)}
    resp = await client.put("/settings", json={"values": GOOD})
    assert resp.status_code == 422
    assert resp.json() == {"detail": {"errors": [_database_url_message(key)]}}
    assert _file_bytes() == before


@pytest.mark.parametrize("key", ["old_database_url", "database_url_backup", "DATABASE_URLS"])
async def test_a_key_that_only_contains_database_url_is_carried_over(client, key):
    """Only the exact name, without case, is refused: a key that merely contains it
    names no settings field, so the read answers it and a save carries it over
    unchanged, as it does every key outside the schema (OPS-CONFIG-12)."""
    url = "postgresql+asyncpg://u:p@db:5432/x"
    _write({**GOOD, key: url})
    read = await client.get("/settings")
    assert read.status_code == 200, read.text
    assert key not in read.json()["values"]
    resp = await client.put("/settings", json={"values": read.json()["values"]})
    assert resp.status_code == 200, resp.text
    assert load_config()[key] == url


async def test_removing_the_database_url_lets_the_save_through(client):
    _write({**GOOD, "database_url": "postgresql+asyncpg://u:p@db:5432/x"})
    _write(GOOD)
    assert (await client.get("/settings")).status_code == 200
    resp = await client.put("/settings", json={"values": GOOD})
    assert resp.status_code == 200, resp.text
    assert "database_url" not in load_config()


def test_the_refusal_never_holds_the_url():
    url = "postgresql+asyncpg://u:sentinel-pw@db:5432/x"
    messages = config_store.spelling_conflicts({"DATABASE_URL": url})
    assert messages == [_database_url_message("DATABASE_URL")]
    assert "sentinel-pw" not in messages[0]


# --- what each service connects with, under compose and outside it ---

_SETTINGS_SCRIPT = r"""
import json, os, sys
request = json.load(sys.stdin)
sys.path.insert(0, request["service_dir"])
os.environ["HERD_CONFIG_FILE"] = request["config_file"]
os.environ.update(request["env"])
with open(request["config_file"], "w") as f:
    json.dump(request["file"], f)
from app.config import Settings
print(json.dumps({"database_url": Settings().database_url}))
"""


def _compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


def _render(line: str, env: dict) -> str:
    """A compose value with each `${VAR}` replaced by env's value, as compose does."""
    return re.sub(r"\$\{([A-Z_]+)\}", lambda m: env[m.group(1)], line)


def _database_url_line(service: str) -> str:
    return _compose()["services"][service]["environment"]["DATABASE_URL"]


DATABASE_SERVICES = sorted(
    name
    for name, block in yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())[
        "services"
    ].items()
    if "DATABASE_URL" in ((block or {}).get("environment") or {})
)


def _connects_with(service: str, env: dict, file: dict) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        request = {
            "service_dir": str(SERVICES_DIR / service),
            "config_file": os.path.join(tmp, "config.json"),
            "env": env,
            "file": file,
        }
        base = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        result = subprocess.run(
            [sys.executable, "-c", _SETTINGS_SCRIPT],
            cwd=tmp,
            env=base,
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, (service, result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])["database_url"]


def test_every_database_service_is_found():
    """DATABASE_SERVICES is every service docker-compose.yml hands a DATABASE_URL;
    tests/unit/test_compose_settings_wiring.py holds that equal to the services whose
    settings have a database_url field. Each must be loadable here."""
    loadable = {p.parent.parent.name for p in SERVICES_DIR.glob("*/app/config.py")}
    assert DATABASE_SERVICES, "no service in docker-compose.yml has a DATABASE_URL"
    assert "config" not in DATABASE_SERVICES, (
        "docker-compose.yml hands the config service a DATABASE_URL: remove it (OPS-CONFIG-37)"
    )
    assert set(DATABASE_SERVICES) <= loadable, (
        "a service with a DATABASE_URL in docker-compose.yml has no app/config.py "
        f"Settings for this test to load: {sorted(set(DATABASE_SERVICES) - loadable)}"
    )


def test_under_compose_every_service_connects_with_the_url_built_from_dot_env():
    """A file saved by the page (no bootstrap marker beside it, so it outranks the
    environment) that still holds database values from before: each service's own
    settings, given the environment compose builds from .env, connect with .env's
    credentials, which the page does not show."""

    def judge(service):
        expected = _render(_database_url_line(service), DOT_ENV)
        return service, expected, _connects_with(service, {"DATABASE_URL": expected}, OLD_FILE)

    with ThreadPoolExecutor(max_workers=len(DATABASE_SERVICES)) as pool:
        results = list(pool.map(judge, DATABASE_SERVICES))
    for service, expected, actual in results:
        assert actual == expected, service
        assert "env-password" in actual and "page-password" not in actual, service


def test_outside_compose_a_service_derives_the_url_from_the_files_database_values():
    """With no DATABASE_URL in its environment, a service derives one from the
    file's POSTGRES_* values against postgres:5432 (OPS-SET-5): the one fallback, for
    a file from before issue #1755 or placed by hand."""
    actual = _connects_with("acl", {}, OLD_FILE)
    assert actual == "postgresql+asyncpg://page-user:page-password@postgres:5432/page-db"


# --- compose ---


def _compose_files() -> list[Path]:
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    ).stdout.decode()
    names = [p for p in out.split("\0") if p]
    pattern = re.compile(r"(docker-)?compose[\w.-]*\.ya?ml")
    return [REPO_ROOT / p for p in names if pattern.fullmatch(Path(p).name)]


class _Loader(yaml.SafeLoader):
    """Reads compose's `!override` and `!reset` tags as their plain values."""


for _tag in ("!override", "!reset"):
    _Loader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_mapping(node, deep=True)
            if isinstance(node, yaml.MappingNode)
            else loader.construct_sequence(node, deep=True)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar(node)
        ),
    )


def test_no_compose_file_hands_the_config_service_a_database_credential():
    """The config service neither shows nor uses the database credentials, so no
    compose file gives its container one."""
    files = _compose_files()
    assert REPO_ROOT / "docker-compose.yml" in files
    for path in files:
        compose = yaml.load(path.read_text(), Loader=_Loader) or {}
        config = ((compose.get("services") or {}).get("config")) or {}
        environment = config.get("environment") or {}
        if isinstance(environment, list):
            environment = dict(e.split("=", 1) if "=" in e else (e, None) for e in environment)
        held = set(environment) & {*DATABASE_KEYS, "DATABASE_URL"}
        assert held == set(), (path.name, held)
