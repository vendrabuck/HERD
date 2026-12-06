"""OPS-CONFIG-36 through the config service's real routes and the first-boot bootstrap
(issue #1752): a value a service cannot start with is answered 422 naming the setting
and what it allows, nothing is written, the bootstrap marker stays, and a valid value
still saves and reads back.
"""

import json
import logging
import os

import pytest
from app import auth_rules, config_store
from app.config_store import bootstrap_from_env, load_config, save_config
from app.main import app
from httpx import ASGITransport, AsyncClient

CFG_PASSWORD = "test-config-pass"
GOOD_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef"
BASE = {
    "LDAP_BIND_DN": "herd",
    "LDAP_BIND_PASSWORD": "pg-secret",
    "LDAP_USER_BASE_DN": "herddb",
    "AUTH_SECRET_KEY": GOOD_SECRET,
    "INTERNAL_API_TOKEN": "tok123",
}
MAX_REPAIRS_MESSAGE = "AI_GENERATE_MAX_REPAIRS must be a whole number from 0 to 5"
LOG_LEVEL_MESSAGE = (
    "LOG_LEVEL must be a logging level name in any case: DEBUG, INFO, WARNING, ERROR, "
    "CRITICAL, NOTSET, WARN, or FATAL"
)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/login", json={"password": CFG_PASSWORD})
        c.headers["Authorization"] = f"Bearer {resp.json()['token']}"
        yield c


def _marker() -> str:
    return os.path.join(config_store.DATA_DIR, "config.bootstrapped")


def _write_bootstrapped_file(values: dict) -> bytes:
    with open(config_store.CONFIG_FILE, "w") as f:
        json.dump(values, f)
    with open(_marker(), "w") as f:
        f.write("bootstrapped\n")
    with open(config_store.CONFIG_FILE, "rb") as f:
        return f.read()


def _file_bytes() -> bytes | None:
    try:
        with open(config_store.CONFIG_FILE, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


# --- the issue's rows, through PUT /settings ---

ISSUE_ROWS = [
    ("LDAP_USE_TLS", "maybe", "LDAP_USE_TLS must be true or false"),
    ("LDAP_SYNC_INTERVAL_SECONDS", "abc", "LDAP_SYNC_INTERVAL_SECONDS must be a whole number"),
    (
        "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES",
        1.5,
        "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES must be a whole number",
    ),
    ("AI_GENERATE_MAX_REPAIRS", 9, MAX_REPAIRS_MESSAGE),
    ("AI_GENERATE_MAX_REPAIRS", "9", MAX_REPAIRS_MESSAGE),
    ("AI_GENERATE_MAX_REPAIRS", -1, MAX_REPAIRS_MESSAGE),
    (
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE",
        0,
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE must be a whole number from 1 to 50",
    ),
    (
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE",
        51,
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE must be a whole number from 1 to 50",
    ),
    (
        "AI_RESOLVER_MAX_SEARCH_STEPS",
        0,
        "AI_RESOLVER_MAX_SEARCH_STEPS must be a whole number of at least 1",
    ),
    ("LOG_LEVEL", 5, LOG_LEVEL_MESSAGE),
    ("LOG_LEVEL", "verbose", LOG_LEVEL_MESSAGE),
    ("NATS_URL", True, "NATS_URL must be text"),
    ("AI_PROVIDER", "openai", "AI_PROVIDER must be one of anthropic, openai_compat"),
    ("INTERNAL_API_TOKEN", 12345, "INTERNAL_API_TOKEN must be text"),
    ("AUTH_SECRET_KEY", "-----BEGIN PRIVATE KEY-----", auth_rules.SECRET_KEY_UNUSABLE_MESSAGE),
]


@pytest.mark.parametrize(("key", "value", "message"), ISSUE_ROWS)
async def test_a_value_a_service_cannot_start_with_is_refused_and_nothing_is_written(
    client, key, value, message
):
    before = _write_bootstrapped_file(BASE)
    resp = await client.put("/settings", json={"values": {**BASE, key: value}})
    assert resp.status_code == 422
    assert resp.json() == {"detail": {"errors": [message]}}
    assert _file_bytes() == before
    assert os.path.exists(_marker())


async def test_the_refusal_never_holds_the_value(client):
    sentinel = "sentinel-7c1e"
    values = {**BASE, "LDAP_USE_TLS": sentinel, "LOG_LEVEL": sentinel, "AI_PROVIDER": sentinel}
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 422
    assert sentinel not in resp.text


async def test_every_refused_setting_is_named_after_the_required_and_auth_messages(client):
    values = {
        **BASE,
        "INTERNAL_API_TOKEN": "",
        "AUTH_ALGORITHM": "RS256",
        "LOG_LEVEL": "verbose",
        "LDAP_USE_TLS": "maybe",
        "AI_GENERATE_MAX_REPAIRS": 6,
    }
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [
        "INTERNAL_API_TOKEN is required",
        auth_rules.ALGORITHM_REFUSED_MESSAGE,
        "LDAP_USE_TLS must be true or false",
        MAX_REPAIRS_MESSAGE,
        LOG_LEVEL_MESSAGE,
    ]
    assert _file_bytes() is None


async def test_values_every_service_starts_with_save_and_read_back(client):
    values = {
        **BASE,
        "AI_GENERATE_MAX_REPAIRS": 5,
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE": "50",
        "AI_RESOLVER_MAX_SEARCH_STEPS": 1,
        "LDAP_USE_TLS": "false",
        "LDAP_SYNC_INTERVAL_SECONDS": 30,
        "LOG_LEVEL": "debug",
        "AI_PROVIDER": "openai_compat",
        "NATS_URL": "nats://nats:4222",
        "LDAP_BIND_DN": "",
    }
    _write_bootstrapped_file(BASE)
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 200, resp.text
    assert load_config() == values
    assert not os.path.exists(_marker())
    shown = (await client.get("/settings")).json()["values"]
    assert shown["AI_GENERATE_MAX_REPAIRS"] == 5
    assert shown["LOG_LEVEL"] == "debug"


# --- a config.json that already holds a refused value ---


async def test_a_stored_refused_value_the_editor_sends_back_is_refused_until_changed(client):
    """A file from before OPS-CONFIG-36 may hold a value a service cannot start
    with. The editor shows it, a save that sends it back is refused naming it, and
    a save with the value changed goes through."""
    stored = {**BASE, "AI_GENERATE_MAX_REPAIRS": 9}
    with open(config_store.CONFIG_FILE, "w") as f:
        json.dump(stored, f)
    shown = (await client.get("/settings")).json()["values"]
    assert shown["AI_GENERATE_MAX_REPAIRS"] == 9
    resp = await client.put("/settings", json={"values": shown})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [MAX_REPAIRS_MESSAGE]
    assert load_config() == stored
    resp = await client.put("/settings", json={"values": {**shown, "AI_GENERATE_MAX_REPAIRS": 2}})
    assert resp.status_code == 200, resp.text
    assert load_config()["AI_GENERATE_MAX_REPAIRS"] == 2


@pytest.mark.parametrize(
    ("key", "stored", "message"),
    [
        ("INTERNAL_API_TOKEN", 12345, "INTERNAL_API_TOKEN must be text"),
        ("AI_API_KEY", ["k"], "AI_API_KEY must be text"),
        (
            "AUTH_SECRET_KEY",
            "-----BEGIN PRIVATE KEY-----\nMIIE",
            auth_rules.SECRET_KEY_UNUSABLE_MESSAGE,
        ),
    ],
)
async def test_a_masked_secret_resolving_to_a_stored_refused_value_is_refused(
    client, key, stored, message
):
    """The masked-secret carry-over (OPS-CONFIG-11) resolves `********` to the stored
    value, and the save judges the resolved value: a refused one is named, so the
    operator must type a new secret, and the file is left as it was."""
    with open(config_store.CONFIG_FILE, "w") as f:
        json.dump({**BASE, key: stored}, f)
    before = _file_bytes()
    shown = (await client.get("/settings")).json()["values"]
    assert shown[key] == "********"
    resp = await client.put("/settings", json={"values": shown})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [message]
    assert _file_bytes() == before


# --- the first-boot bootstrap ---


def _set_env(monkeypatch, values: dict) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("LDAP_USE_TLS", "maybe", "LDAP_USE_TLS must be true or false"),
        ("AI_GENERATE_MAX_REPAIRS", "9", MAX_REPAIRS_MESSAGE),
        ("LOG_LEVEL", "basic_format", LOG_LEVEL_MESSAGE),
        ("LOG_LEVEL", "_Styles", LOG_LEVEL_MESSAGE),
        ("AUTH_SECRET_KEY", "ssh-ed25519 AAAAC3Nza", auth_rules.SECRET_KEY_UNUSABLE_MESSAGE),
    ],
)
def test_bootstrap_with_a_value_a_service_cannot_start_with_writes_nothing(
    monkeypatch, caplog, key, value, message
):
    caplog.set_level(logging.DEBUG)
    _set_env(monkeypatch, {**BASE, key: value})
    assert bootstrap_from_env() is False
    assert _file_bytes() is None
    assert not os.path.exists(_marker())
    assert message in caplog.text


def test_bootstrap_with_values_every_service_starts_with_writes(monkeypatch):
    env = {**BASE, "LDAP_USE_TLS": "no", "AI_GENERATE_MAX_REPAIRS": "0", "LOG_LEVEL": "warn"}
    _set_env(monkeypatch, env)
    assert bootstrap_from_env() is True
    assert load_config() == env
    assert os.path.exists(_marker())


async def test_bootstrap_copies_a_log_level_the_services_start_with_and_the_save_refuses_it(
    monkeypatch, client
):
    """A LOG_LEVEL the services start with at INFO (`verbose`) does not stop the
    bootstrap (OPS-CONFIG-36): its copy ranks below the environment. The editor shows
    the copied value, a save that sends it back is refused naming it, since a saved
    file outranks the environment, and a level name saves."""
    env = {**BASE, "LOG_LEVEL": "verbose"}
    _set_env(monkeypatch, env)
    assert bootstrap_from_env() is True
    assert load_config() == env
    assert os.path.exists(_marker())
    shown = (await client.get("/settings")).json()["values"]
    assert shown["LOG_LEVEL"] == "verbose"
    resp = await client.put("/settings", json={"values": {**BASE, "LOG_LEVEL": "verbose"}})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [LOG_LEVEL_MESSAGE]
    assert os.path.exists(_marker())
    resp = await client.put("/settings", json={"values": {**BASE, "LOG_LEVEL": "INFO"}})
    assert resp.status_code == 200, resp.text
    assert not os.path.exists(_marker())


def test_save_config_judges_the_value_rules_too():
    assert save_config({**BASE, "LDAP_TLS_VALIDATE": "perhaps"}) == [
        "LDAP_TLS_VALIDATE must be true or false"
    ]
    assert _file_bytes() is None
