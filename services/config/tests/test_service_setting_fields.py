"""A config.json key the services read as a setting is shown or refused, never
carried over unseen (OPS-CONFIG-38, issue #1801).

The services read each key of config.json into the settings field of the key's
lower-cased name. The config page shows and judges only schema keys, so a key placed
in the file by hand whose name is any other settings field would set that field,
survive every save, and appear nowhere on the page. `GET /settings` answers 409 and a
save 422 naming each such key, by `config_store.refused_file_keys`, from the table of
field names in `app/service_settings.py`.

The services' `app.config` modules cannot be imported here (each is the package
`app`), so one subprocess per reading service, run from a temporary directory with
that service on its path and only `DATABASE_URL` in its environment, the way
tests/test_setting_rules.py runs them, reports its `Settings` field names, each
field's aliases, and what the service does with a config.json holding the field's
name in upper case and no bootstrap marker beside it (the state after a save): its
settings refuse to load, or they load with the file's value. The tests hold the table
equal to the union of those field names, and the rule to every name in it.
"""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from app import config_store
from app.config_schema import CONFIG_SCHEMA, SCHEMA_KEYS
from app.config_store import SERVICE_KEY_RENAMES, refused_file_keys, spelling_conflicts
from app.service_settings import SERVICE_SETTING_FIELDS

from tests.test_setting_rules import READERS, SERVICES_DIR

GOOD = {
    "AUTH_SECRET_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef",
    "INTERNAL_API_TOKEN": "tok123",
}
READER_ENV = {"DATABASE_URL": "postgresql+asyncpg://herd:pw@postgres:5432/herd"}

# The value each probe file sets a field to: text no field defaults to.
PROBE = "probe-1801"

# Keys outside the schema that name no settings field: carried over by a save.
NO_FIELD_KEYS = [
    "POSTGRES_USER",
    "postgres_password",
    "POSTGRES_DB",
    "HAND_PLACED_KEY",
    "old_database_url",
    "DATABASE_URLS",
    "db_pool_size ",
    " db_pool_size",
    "db-pool-size",
    "DB_POOL_SIZES",
    "dbpoolsize",
    "old_db_pool_size",
    "db_pool_size\x00",
    # Full-width letters: str.lower keeps them full width, so no field matches.
    "\uff24\uff22_POOL_SIZE",
    # Keys that str.casefold, but not str.lower, turns into a field name: the long s
    # casefolds to `s` and the sharp s to `ss`. The loader lower-cases with str.lower,
    # so no service reads them (the reader subprocesses show it) and none is refused.
    "\u017fmtp_host",
    "\u017fECRETS_SERVICE_URL",
    "ACCE\u00df_TOKEN_EXPIRE_MINUTES",
    "",
    "\ud800",
]

_READER_SCRIPT = r"""
import json, os, sys
request = json.load(sys.stdin)
sys.path.insert(0, request["service_dir"])
os.environ["HERD_CONFIG_FILE"] = request["config_file"]
os.environ.update(request["env"])
with open(request["config_file"], "w") as f:
    json.dump(request["base"], f)
from pydantic import ValidationError
from app.config import Settings

baseline = Settings()
fields = {
    name: {"alias": info.alias, "validation_alias": repr(info.validation_alias)}
    for name, info in Settings.model_fields.items()
}

def load(file):
    with open(request["config_file"], "w") as f:
        json.dump(file, f)
    try:
        return Settings(), None
    except ValidationError as exc:
        return None, sorted({".".join(map(str, e["loc"])) for e in exc.errors()})

# Each field's name in upper case, as a hand placer would write it.
outcomes = {}
for name in fields:
    loaded, refused = load({**request["base"], name.upper(): request["probe"]})
    if refused is not None:
        outcomes[name] = {"refused": refused}
    else:
        outcomes[name] = {"applied": getattr(loaded, name) != getattr(baseline, name)}

# Every key that names no field, at once: the settings are the baseline's.
loaded, refused = load({**request["base"], **{k: request["probe"] for k in request["no_field"]}})
no_field = {"refused": refused} if refused is not None else {
    "unchanged": loaded.model_dump() == baseline.model_dump()
}
print(json.dumps({"fields": fields, "outcomes": outcomes, "no_field": no_field}))
"""


def _run_reader(service: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        request = {
            "service_dir": str(SERVICES_DIR / service),
            "config_file": os.path.join(tmp, "config.json"),
            "env": READER_ENV,
            "base": GOOD,
            "probe": PROBE,
            # A lone surrogate cannot be written to a file; it is checked by the rule only.
            "no_field": [k for k in NO_FIELD_KEYS if k != "\ud800"],
        }
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        result = subprocess.run(
            [sys.executable, "-c", _READER_SCRIPT],
            cwd=tmp,
            env=env,
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=300,
        )
    assert result.returncode == 0, (service, result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(autouse=True)
def _cheap_password_hashes(monkeypatch):
    """Every route test here logs in, which stores the config password's hash at
    config_store.BCRYPT_ROUNDS and checks the password against it: cost 4 in this
    module only. test_config_passwords.py pins the product's cost of 12, so this is
    not in conftest."""
    monkeypatch.setattr(config_store, "BCRYPT_ROUNDS", 4)


@pytest.fixture(scope="module")
def readers() -> dict[str, dict]:
    with ThreadPoolExecutor(max_workers=len(READERS)) as pool:
        return dict(zip(READERS, pool.map(_run_reader, READERS), strict=True))


# --- the table is every reader's settings fields ---


def test_the_table_is_every_readers_settings_fields(readers):
    """A service that adds, renames, or removes a Settings field fails here until the
    table in app/service_settings.py is updated."""
    union = {name for report in readers.values() for name in report["fields"]}
    missing = sorted(union - SERVICE_SETTING_FIELDS)
    extra = sorted(SERVICE_SETTING_FIELDS - union)
    assert (missing, extra) == ([], []), (
        "Edit SERVICE_SETTING_FIELDS in services/config/app/service_settings.py: "
        f"add {missing or 'nothing'} (Settings fields of a reading service the table lacks), "
        f"remove {extra or 'nothing'} (names no reading service's Settings has)"
    )


def test_every_field_is_read_by_its_lower_cased_name(readers):
    """The loader hands a field the file key of its own name, lower-cased: a field
    with an upper-case letter or an alias would be read by another key."""
    odd = {
        (service, name): field
        for service, report in readers.items()
        for name, field in report["fields"].items()
        if name != name.lower() or field["alias"] is not None or field["validation_alias"] != "None"
    }
    assert odd == {}


def test_a_hand_placed_field_name_is_read_by_every_service_that_has_the_field(readers):
    """The fact the rule rests on, from a real start: a config.json holding a field's
    name in upper case, with no bootstrap marker beside it, stops the service (its
    settings refuse the value, naming that field) or sets the field to the file's
    value. Never neither."""
    unread = {
        (service, name): outcome
        for service, report in readers.items()
        for name, outcome in report["outcomes"].items()
        if not (outcome.get("applied") or name in outcome.get("refused", []))
    }
    assert unread == {}
    # Both outcomes occur: a value a field refuses, and a value a service runs with.
    execution = readers["execution"]["outcomes"]
    assert execution["db_pool_size"] == {"refused": ["db_pool_size"]}
    assert execution["secrets_service_url"] == {"applied": True}


def test_keys_that_name_no_field_change_no_service(readers):
    for service, report in readers.items():
        assert report["no_field"] == {"unchanged": True}, service


# --- the rule ---


# The names a schema key is matched by (OPS-CONFIG-35), written out from the schema.
SCHEMA_NAMES = {f["key"].lower() for f in CONFIG_SCHEMA} | {
    SERVICE_KEY_RENAMES[k].lower() for k in SERVICE_KEY_RENAMES
}


def _field_message(key: str, field: str) -> str:
    return (
        f"{key} is in config.json, which the config service refuses: the services read it "
        f"as their {field} setting, which the config page does not offer; remove {key} "
        f"from {config_store.CONFIG_FILE} by hand"
    )


def _spellings(name: str) -> set[str]:
    spellings = {name, name.upper(), name.title(), name[0].upper() + name[1:]}
    if "k" in name:
        # The Kelvin sign, which str.lower turns into `k`.
        spellings.add(name.upper().replace("K", "\u212a"))
    return spellings


@pytest.mark.parametrize("name", sorted(SERVICE_SETTING_FIELDS))
def test_every_field_name_in_any_case_is_refused_with_its_own_message(name):
    """A schema key itself is never refused; a second spelling or `database_url`
    keeps its message from spelling_conflicts; every other field name, in any case,
    is refused naming the key and the field."""
    for key in _spellings(name):
        found = refused_file_keys({key: "v"})
        if key in SCHEMA_KEYS:
            assert found == [], key
        elif name in SCHEMA_NAMES or name == "database_url":
            assert found == spelling_conflicts({key: "v"}) != [], key
        else:
            assert found == [_field_message(key, name)], key


@pytest.mark.parametrize("key", NO_FIELD_KEYS)
def test_a_key_that_names_no_field_is_not_refused(key):
    assert key.lower() not in SERVICE_SETTING_FIELDS
    assert refused_file_keys({key: "v"}) == []
    assert refused_file_keys({**GOOD, key: "v"}) == []


def test_every_schema_key_as_written_is_not_refused():
    assert refused_file_keys({f["key"]: "v" for f in CONFIG_SCHEMA}) == []


@pytest.mark.parametrize("value", [None, "", "   ", 0, False, [], {}, "x", 5])
def test_the_refusal_is_by_name_whatever_the_value(value):
    assert refused_file_keys({"DB_POOL_SIZE": value}) == [
        _field_message("DB_POOL_SIZE", "db_pool_size")
    ]


def test_no_message_holds_the_value():
    sentinel = "sentinel-value-1801"
    file = {name.upper(): sentinel for name in SERVICE_SETTING_FIELDS}
    messages = refused_file_keys(file)
    assert len(messages) == len(file) - len(SCHEMA_KEYS & set(file))
    for message in messages:
        assert sentinel not in message.replace(config_store.CONFIG_FILE, "")


def test_every_refused_key_is_named_in_the_files_order_across_the_classes():
    file = {
        **GOOD,
        "NATS_ACK_WAIT_SECONDS": "30",
        "auth_method": "oidc",
        "POSTGRES_USER": "herd",
        "Database_Url": "postgresql://x",
        "allow_driver_pip_install": True,
    }
    assert refused_file_keys(file) == [
        _field_message("NATS_ACK_WAIT_SECONDS", "nats_ack_wait_seconds"),
        *spelling_conflicts({"auth_method": "oidc"}),
        *spelling_conflicts({"Database_Url": "postgresql://x"}),
        _field_message("allow_driver_pip_install", "allow_driver_pip_install"),
    ]


def test_save_config_writes_nothing_while_the_file_holds_a_field_name():
    """The save's own check: the merged values it is handed carry the file's key."""
    errors = config_store.save_config({**GOOD, "DB_SCHEMA": "auth"})
    assert errors == [_field_message("DB_SCHEMA", "db_schema")]
    assert not os.path.exists(config_store.CONFIG_FILE)


# --- through the routes ---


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


FIELD_CLASS = sorted(SERVICE_SETTING_FIELDS - SCHEMA_NAMES - {"database_url"})


@pytest.mark.parametrize("name", FIELD_CLASS)
async def test_the_read_and_the_save_refuse_a_file_holding_any_field_name(client, name):
    key = name.upper()
    before = _write({**GOOD, key: PROBE})
    marker = config_store._bootstrap_marker_file()
    with open(marker, "w") as f:
        f.write("bootstrapped\n")
    get = await client.get("/settings")
    assert get.status_code == 409
    assert get.json() == {"detail": _field_message(key, name)}
    put = await client.put("/settings", json={"values": GOOD})
    assert put.status_code == 422
    assert put.json() == {"detail": {"errors": [_field_message(key, name)]}}
    assert PROBE not in put.text + get.text
    # Nothing written: the file keeps the key, and the marker stays beside it.
    assert _file_bytes() == before
    assert os.path.exists(marker)


async def test_every_refused_key_is_named_on_the_read_and_the_save(client):
    file = {**GOOD, "DB_POOL_SIZE": "abc", "auth_method": "oidc", "outbox_batch_size": 9}
    before = _write(file)
    expected = [
        _field_message("DB_POOL_SIZE", "db_pool_size"),
        *spelling_conflicts({"auth_method": "oidc"}),
        _field_message("outbox_batch_size", "outbox_batch_size"),
    ]
    assert (await client.get("/settings")).json() == {"detail": "; ".join(expected)}
    assert (await client.put("/settings", json={"values": GOOD})).json() == {
        "detail": {"errors": expected}
    }
    assert _file_bytes() == before


async def test_a_body_naming_a_field_is_refused_as_unknown_first(client):
    """The body may name only schema keys (OPS-CONFIG-12), checked before the file."""
    before = _write({**GOOD, "DB_POOL_SIZE": "5"})
    resp = await client.put("/settings", json={"values": {**GOOD, "DB_POOL_SIZE": "5"}})
    assert resp.json() == {"detail": {"errors": ["Unknown settings: DB_POOL_SIZE"]}}
    assert _file_bytes() == before


async def test_removing_the_key_lets_the_read_and_the_save_through(client):
    _write({**GOOD, "SECRETS_SERVICE_URL": "http://elsewhere:9", "HAND_PLACED_KEY": "v"})
    assert (await client.get("/settings")).status_code == 409
    _write({**GOOD, "HAND_PLACED_KEY": "v"})
    assert (await client.get("/settings")).status_code == 200
    resp = await client.put("/settings", json={"values": GOOD})
    assert resp.status_code == 200, resp.text
    assert config_store.load_config() == {**GOOD, "HAND_PLACED_KEY": "v"}


async def test_keys_that_name_no_field_are_carried_over_by_a_save(client):
    hand = {k: f"v{i}" for i, k in enumerate(NO_FIELD_KEYS) if k != "\ud800"}
    _write({**GOOD, **hand})
    assert (await client.get("/settings")).status_code == 200
    resp = await client.put("/settings", json={"values": {**GOOD, "LOG_LEVEL": "DEBUG"}})
    assert resp.status_code == 200, resp.text
    assert config_store.load_config() == {**GOOD, "LOG_LEVEL": "DEBUG", **hand}
