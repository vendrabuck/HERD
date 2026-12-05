"""The OIDC group through the config service's real routes (ADR 0016 phase 6).

Schema read, save, read-back, and the first-boot bootstrap with AUTH_METHOD=oidc and
the OIDC_* settings: what a save writes and refuses (OPS-CONFIG-35), that the client
secret is never answered or logged (OPS-CONFIG-10), and that local and LDAP saves and
a config.json from before phase 6 behave as they did.
"""

import json
import logging

import pytest
from app import config_store
from app.config_schema import CONFIG_SCHEMA
from app.config_store import bootstrap_from_env, load_config
from app.main import app
from httpx import ASGITransport, AsyncClient

CFG_PASSWORD = "test-config-pass"
CLIENT_SECRET = "oidc-client-secret-7f3a9c"

BASE = {
    "POSTGRES_USER": "herd",
    "POSTGRES_PASSWORD": "pg-secret",
    "POSTGRES_DB": "herddb",
    "AUTH_SECRET_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef",
    "INTERNAL_API_TOKEN": "tok123",
}
OIDC = {
    "AUTH_METHOD": "oidc",
    "OIDC_ISSUER": "https://idp.example.com/realms/herd",
    "OIDC_CLIENT_ID": "herd",
    "OIDC_CLIENT_SECRET": CLIENT_SECRET,
    "OIDC_REDIRECT_URI": "https://herd.example.com/api/auth/oidc/callback",
    "OIDC_SCOPES": "openid email profile groups",
    "OIDC_ID_TOKEN_ALGORITHM": "ES256",
    "OIDC_USERNAME_CLAIM": "preferred_username",
    "OIDC_EMAIL_CLAIM": "email",
    "OIDC_PROVIDER_NAME": "Corp SSO",
    "OIDC_REQUIRE_HTTPS": "true",
    "OIDC_CA_CERT": "/etc/ssl/private-ca.pem",
    "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN": "false",
}


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/login", json={"password": CFG_PASSWORD})
        c.headers["Authorization"] = f"Bearer {resp.json()['token']}"
        yield c


def _file_text() -> str | None:
    try:
        with open(config_store.CONFIG_FILE) as f:
            return f.read()
    except FileNotFoundError:
        return None


async def test_the_schema_offers_oidc_and_the_oidc_group():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        fields = (await c.get("/schema")).json()["fields"]
    by_key = {f["key"]: f for f in fields}
    assert by_key["AUTH_METHOD"]["options"] == ["local", "ldap", "oidc"]
    oidc = [f["key"] for f in fields if f["group"] == "OIDC"]
    assert oidc == list(OIDC)[1:]
    assert by_key["OIDC_CLIENT_SECRET"]["type"] == "password"
    assert by_key["OIDC_CLIENT_SECRET"]["secret"] is True
    # The group follows LDAP's on the page.
    groups = list(dict.fromkeys(f["group"] for f in fields))
    assert groups.index("OIDC") == groups.index("LDAP") + 1


async def test_a_complete_oidc_save_writes_every_value_and_reads_back_masked(client, caplog):
    caplog.set_level(logging.DEBUG)
    resp = await client.put("/settings", json={"values": {**BASE, **OIDC}})
    assert resp.status_code == 200, resp.text
    saved = load_config()
    assert {k: saved[k] for k in OIDC} == OIDC
    back = (await client.get("/settings")).json()["values"]
    assert back["OIDC_CLIENT_SECRET"] == "********"
    assert {k: back[k] for k in OIDC if k != "OIDC_CLIENT_SECRET"} == {
        k: v for k, v in OIDC.items() if k != "OIDC_CLIENT_SECRET"
    }
    assert CLIENT_SECRET not in (await client.get("/settings")).text
    assert CLIENT_SECRET not in caplog.text


async def test_a_masked_client_secret_keeps_the_saved_one(client):
    await client.put("/settings", json={"values": {**BASE, **OIDC}})
    again = {**BASE, **OIDC, "OIDC_CLIENT_SECRET": "********", "OIDC_PROVIDER_NAME": "New"}
    resp = await client.put("/settings", json={"values": again})
    assert resp.status_code == 200, resp.text
    saved = load_config()
    assert saved["OIDC_CLIENT_SECRET"] == CLIENT_SECRET
    assert saved["OIDC_PROVIDER_NAME"] == "New"


async def test_a_masked_client_secret_resolves_from_the_environment(client, monkeypatch):
    monkeypatch.setenv("OIDC_CLIENT_SECRET", CLIENT_SECRET)
    back = (await client.get("/settings")).json()["values"]
    assert back["OIDC_CLIENT_SECRET"] == "********"
    resp = await client.put(
        "/settings", json={"values": {**BASE, **OIDC, "OIDC_CLIENT_SECRET": "********"}}
    )
    assert resp.status_code == 200, resp.text
    assert load_config()["OIDC_CLIENT_SECRET"] == CLIENT_SECRET


async def test_a_masked_client_secret_with_no_source_is_refused_in_oidc_mode(client):
    resp = await client.put(
        "/settings", json={"values": {**BASE, **OIDC, "OIDC_CLIENT_SECRET": "********"}}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [
        "OIDC_CLIENT_SECRET is required when AUTH_METHOD is oidc"
    ]
    assert _file_text() is None


async def test_an_incomplete_oidc_save_names_every_setting_and_writes_nothing(client, caplog):
    caplog.set_level(logging.DEBUG)
    await client.put("/settings", json={"values": BASE})
    before = _file_text()
    values = {
        **BASE,
        "AUTH_METHOD": "oidc",
        "OIDC_ISSUER": "http://idp.example.com",
        "OIDC_CLIENT_SECRET": CLIENT_SECRET,
        "OIDC_REDIRECT_URI": "https://herd.example.com/callback",
        "OIDC_SCOPES": "email profile",
    }
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 422
    errors = resp.json()["detail"]["errors"]
    assert [e.split(" ")[0] for e in errors] == [
        "OIDC_ISSUER",
        "OIDC_CLIENT_ID",
        "OIDC_REDIRECT_URI",
        "OIDC_SCOPES",
    ]
    assert _file_text() == before
    assert CLIENT_SECRET not in resp.text
    assert CLIENT_SECRET not in caplog.text


async def test_a_refused_setting_answer_never_holds_the_secret(client, caplog):
    caplog.set_level(logging.DEBUG)
    values = {**BASE, **OIDC, "OIDC_ID_TOKEN_ALGORITHM": CLIENT_SECRET}
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [
        "OIDC_ID_TOKEN_ALGORITHM must be one of "
        "RS256, RS384, RS512, PS256, PS384, PS512, ES256, ES384, ES512"
    ]
    assert CLIENT_SECRET not in resp.text
    assert CLIENT_SECRET not in caplog.text


@pytest.mark.parametrize("method", ["local", "ldap"])
async def test_local_and_ldap_saves_never_consult_the_oidc_settings(client, method):
    values = {**BASE, "AUTH_METHOD": method, "OIDC_ISSUER": "not a url", "OIDC_SCOPES": ""}
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 200, resp.text
    assert load_config() == values


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("AUTH_METHOD", "saml", "AUTH_METHOD must be one of local, ldap, oidc"),
        (
            "OIDC_ID_TOKEN_ALGORITHM",
            "HS256",
            "OIDC_ID_TOKEN_ALGORITHM must be one of "
            "RS256, RS384, RS512, PS256, PS384, PS512, ES256, ES384, ES512",
        ),
        ("OIDC_REQUIRE_HTTPS", "maybe", "OIDC_REQUIRE_HTTPS must be true or false"),
        (
            "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN",
            "2",
            "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN must be true or false",
        ),
        ("OIDC_PROVIDER_NAME", 7, "OIDC_PROVIDER_NAME must be text"),
    ],
)
async def test_a_value_auth_cannot_start_with_is_refused_in_every_mode(client, key, value, message):
    values = {**BASE, "AUTH_METHOD": "local", key: value}
    resp = await client.put("/settings", json={"values": values})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"] == [message]
    assert _file_text() is None


async def test_a_blank_saved_value_is_judged_by_the_environment_value(client, monkeypatch):
    # A blank value in config.json falls through to the environment at runtime, so
    # the environment's value is the one judged.
    monkeypatch.setenv("OIDC_ISSUER", "https://idp.example.com")
    resp = await client.put("/settings", json={"values": {**BASE, **OIDC, "OIDC_ISSUER": ""}})
    assert resp.status_code == 200, resp.text
    monkeypatch.setenv("OIDC_ISSUER", "http://idp.example.com")
    resp = await client.put("/settings", json={"values": {**BASE, **OIDC, "OIDC_ISSUER": " "}})
    assert resp.status_code == 422
    assert resp.json()["detail"]["errors"][0].startswith("OIDC_ISSUER must be")


async def test_a_config_file_from_before_the_oidc_group_still_loads_and_saves(client):
    old = {**BASE, "AUTH_METHOD": "ldap", "LDAP_SERVER_URL": "ldaps://ad.example.com"}
    with open(config_store.CONFIG_FILE, "w") as f:
        json.dump(old, f)
    back = (await client.get("/settings")).json()["values"]
    assert not any(k.startswith("OIDC_") for k in back)
    assert back["AUTH_METHOD"] == "ldap"
    resp = await client.put("/settings", json={"values": {**back, **BASE}})
    assert resp.status_code == 200, resp.text
    assert load_config() == old


# --- the first-boot bootstrap ---


def _set_env(monkeypatch, values):
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_bootstrap_copies_an_incomplete_oidc_configuration(monkeypatch):
    # auth starts with it (single sign-on unavailable), and a bootstrapped copy ranks
    # below the environment, so the bootstrap does not apply the save's check.
    _set_env(monkeypatch, {**BASE, "AUTH_METHOD": "oidc", "OIDC_CLIENT_SECRET": CLIENT_SECRET})
    assert bootstrap_from_env() is True
    saved = load_config()
    assert saved["AUTH_METHOD"] == "oidc"
    assert saved["OIDC_CLIENT_SECRET"] == CLIENT_SECRET


def test_bootstrap_copies_a_complete_oidc_configuration(monkeypatch):
    _set_env(monkeypatch, {**BASE, **OIDC})
    assert bootstrap_from_env() is True
    assert {k: load_config()[k] for k in OIDC} == OIDC


def test_bootstrap_with_a_value_auth_cannot_start_with_writes_nothing(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _set_env(monkeypatch, {**BASE, **OIDC, "OIDC_REQUIRE_HTTPS": CLIENT_SECRET})
    assert bootstrap_from_env() is False
    assert _file_text() is None
    assert "OIDC_REQUIRE_HTTPS must be true or false" in caplog.text
    assert CLIENT_SECRET not in caplog.text


# --- every secret field, the client secret among them, is masked on read ---


SECRET_KEYS = [f["key"] for f in CONFIG_SCHEMA if f["secret"]]


@pytest.mark.parametrize("source", ["file", "env"])
async def test_every_secret_field_reads_back_masked(client, monkeypatch, source):
    values = {key: f"value-of-{key.lower()}" for key in SECRET_KEYS}
    if source == "file":
        with open(config_store.CONFIG_FILE, "w") as f:
            json.dump(values, f)
    else:
        _set_env(monkeypatch, values)
    resp = await client.get("/settings")
    assert "OIDC_CLIENT_SECRET" in SECRET_KEYS
    assert {k: resp.json()["values"][k] for k in SECRET_KEYS} == dict.fromkeys(
        SECRET_KEYS, "********"
    )
    for value in values.values():
        assert value not in resp.text
