"""A save never writes a value a service reading that setting cannot start with
(OPS-CONFIG-36, issue #1752), held to every service's own Settings.

The services' `app.config` modules cannot be imported here (each is the package
`app`), so one subprocess per service, run from a temporary directory with that
service on its path and no setting in its environment, the way
tests/test_oidc_settings.py runs auth, reports:

- for every schema key the service reads (the settings field the config loader maps
  the key to), the field's type, bounds, validators, and default;
- for each row of the value table that sets such a key, whether the service starts
  with that config.json: its Settings load and, where it has LOG_LEVEL, its logging
  setup runs; and whether it then uses the value: its logging setup sets the level the
  value names (the LOG_LEVEL decision of OPS-CONFIG-36), or the verdict holds
  NOT_HONOURED.

The tests pin each schema field's rule equal to what every reader declares; the
save's verdict on every row (app.auth_rules, app.oidc_rules without its single
sign-on check, and app.setting_rules, the checks that judge values) equal to the
readers': refused exactly when some reader cannot start with it or does not use it;
and the first-boot bootstrap's verdict (the same checks, app.setting_rules at start)
refused exactly when some reader cannot start with it.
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
from app import auth_rules, oidc_rules, setting_rules
from app.config_schema import CONFIG_SCHEMA, REQUIRED_KEYS
from app.setting_rules import RULES, Rule, rule_for

SERVICES_DIR = Path(__file__).resolve().parents[2]
READERS = sorted(p.parent.parent.name for p in SERVICES_DIR.glob("*/app/config.py"))
SCHEMA = {f["key"]: f for f in CONFIG_SCHEMA}

GOOD_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef"

# A config.json every service starts with; each row changes one key of it.
BASE = {
    "AUTH_SECRET_KEY": GOOD_SECRET,
    "INTERNAL_API_TOKEN": "internal-token",
}

# The environment of each reader: the DATABASE_URL compose always sets, and no
# schema setting.
READER_ENV: dict[str, str] = {"DATABASE_URL": "postgresql+asyncpg://herd:pw@postgres:5432/herd"}

# A reader's verdict entry for a LOG_LEVEL it starts with but does not use: every other
# entry is a setting the reader cannot start with.
NOT_HONOURED = "log_level (not honoured)"

_READER_SCRIPT = r"""
import json, logging, os, sys, typing
request = json.load(sys.stdin)
sys.path.insert(0, request["service_dir"])
os.environ["HERD_CONFIG_FILE"] = request["config_file"]
os.environ.update(request["env"])
# app.config builds its settings at import: from the base file every row starts from.
with open(request["config_file"], "w") as f:
    json.dump(request["base"], f)
import annotated_types
from pydantic import ValidationError
from pydantic_core import PydanticUndefined
from app.config import Settings
from herd_common import config_loader
from herd_common.logging import setup_logging

def field_name(key):
    return config_loader._KEY_MAP.get(key, key).lower()

decorators = Settings.__pydantic_decorators__
fields = {}
for key in request["keys"]:
    name = field_name(key)
    info = Settings.model_fields.get(name)
    if info is None:
        continue
    ann = info.annotation
    if typing.get_origin(ann) is typing.Literal:
        kind, options = "literal", list(typing.get_args(ann))
    else:
        kind, options = getattr(ann, "__name__", repr(ann)), None
    bounds, other = {}, []
    for item in info.metadata:
        if isinstance(item, annotated_types.Ge):
            bounds["ge"] = item.ge
        elif isinstance(item, annotated_types.Le):
            bounds["le"] = item.le
        elif hasattr(item, "func"):
            other.append(type(item).__name__ + ":" + item.func.__qualname__)
        else:
            other.append(repr(item))
    other += [
        "field_validator:" + n
        for n, d in decorators.field_validators.items()
        if name in d.info.fields or "*" in d.info.fields
    ]
    other += ["model_validator:" + n for n in decorators.model_validators]
    default = None if info.default is PydanticUndefined else info.default
    fields[key] = {
        "field": name, "kind": kind, "options": options, "other": other,
        "default": default, **bounds,
    }

verdicts = []
for row in request["rows"]:
    if row["key"] not in fields:
        verdicts.append(None)
        continue
    with open(request["config_file"], "w") as f:
        json.dump(row["file"], f)
    try:
        loaded = Settings()
    except ValidationError as exc:
        verdicts.append(sorted({str(e["loc"][0]) for e in exc.errors()}))
        continue
    refused = []
    if hasattr(loaded, "log_level"):
        try:
            setup_logging("parity", level=loaded.log_level)
            named = logging.getLevelName(loaded.log_level.upper())
            if named != logging.getLogger().level:
                refused.append(request["not_honoured"])
        except Exception as exc:
            refused.append("log_level (" + type(exc).__name__ + ")")
    verdicts.append(refused)
print(json.dumps({"fields": fields, "verdicts": verdicts}))
"""

# --- the value table ---

_COMMON = [None, "", "   ", True, False, 0, 1, -1, 1.5, "x", "true", "1", [], {}, ["x"], {"a": 1}]
_BOOLEANS = [
    *("true", "false", "TRUE", "False", "yes", "no", "Y", "n", "on", "OFF", "1", "0"),
    *("t", "F", " true", "true ", "maybe", "2", "-1", "enabled"),
    *(True, False, 1, 0, 2, -1, 1.0, 0.0, 0.5),
]
_INTEGER_TEXT = ["2", " 3 ", "+4", "-0", "1_000", "2.0", "2.5", "1e3", "0x10", "abc", "1 2"]
_INTEGERS = [2.0, 3.0000001, 10**20, float("nan"), float("inf"), *_INTEGER_TEXT]
_TEXT = ["ünïcode", "a b", "*" * 300, "12345", "-----BEGIN x"]
_LEVELS = [
    *("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "NOTSET", "WARN", "FATAL"),
    *("debug", "Info", "warn", "fatal", "notset", "ınfo", " INFO", "INFO ", "verbose"),
    *("basic_format", "BASIC_FORMAT", "_styles", "raiseexceptions", "root", "TRACE", "5"),
]
_SECRETS = [
    GOOD_SECRET,
    "short",
    "-----BEGIN PRIVATE KEY-----",
    "x" * 40 + "-----BEGIN x",
    "  ssh-rsa AAAAB3NzaC1yc2E",
    "ecdsa-sha2-nistp256 AAAA",
    # Each key prefix after leading white space, which PyJWT itself accepts.
    "\t ssh-ed25519 AAAAC3Nza",
    "  ecdsa-sha2-nistp256 AAAA",
    '{"kty": "oct", "k": "x"}',
    '[{"kty": 1}]',
    # A lone surrogate, which cannot be encoded as UTF-8.
    "\ud800" + "x" * 40,
    '{"a": 1}' + "x" * 40,
    "<secret key goes here>",
    "​",
    "a<b>" + "x" * 40,
]


def _bounds(rule: Rule) -> list:
    values = []
    for bound in (rule.ge, rule.le):
        if bound is not None:
            values += [bound - 1, bound, bound + 1, str(bound - 1), str(bound + 1)]
    return values


def values_for(key: str) -> list:
    """Every value the table sets `key` to: the common shapes, then its kind's."""
    if key == "AUTH_SECRET_KEY":
        return _COMMON + _SECRETS
    rule = rule_for(SCHEMA[key])
    values = list(_COMMON)
    if rule.kind == "integer":
        values += _INTEGERS + _bounds(rule)
    elif rule.kind == "boolean":
        values += _BOOLEANS
    elif rule.kind == "choice":
        for option in rule.options:
            values += [option, option.lower(), option.upper(), " " + option, option + " "]
        values += ["none", "other"]
    elif rule.kind == "log_level":
        values += _LEVELS
    else:
        values += _TEXT
    return values


def _unset(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


# A required key left unset is refused by the save's own required check
# (OPS-CONFIG-12), which no reader makes; test_a_required_key_is_refused_unset pins it.
VALUE_TABLE = [
    {"key": key, "value": value, "file": {**BASE, key: value}}
    for key in SCHEMA
    for value in values_for(key)
    if not (key in REQUIRED_KEYS and _unset(value))
]


def _run_reader(service: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        request = {
            "service_dir": str(SERVICES_DIR / service),
            "config_file": os.path.join(tmp, "config.json"),
            "env": READER_ENV,
            "base": BASE,
            "not_honoured": NOT_HONOURED,
            "keys": list(SCHEMA),
            "rows": [{"key": r["key"], "file": r["file"]} for r in VALUE_TABLE],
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


@pytest.fixture(scope="module")
def readers() -> dict[str, dict]:
    with ThreadPoolExecutor(max_workers=len(READERS)) as pool:
        return dict(zip(READERS, pool.map(_run_reader, READERS), strict=True))


def save_verdict(values: dict) -> list[str]:
    """What the save refuses in `values` for its values alone, without the single
    sign-on check (a reader starts in OIDC mode with an incomplete provider)."""
    return (
        auth_rules.auth_setting_errors(values)
        + oidc_rules.oidc_setting_errors(values, READER_ENV, usability=False)
        + setting_rules.value_errors(values)
    )


def bootstrap_verdict(values: dict) -> list[str]:
    """What the first-boot bootstrap refuses in `values` (config_store.bootstrap_from_env)."""
    return (
        auth_rules.auth_setting_errors(values)
        + oidc_rules.oidc_setting_errors(values, READER_ENV, usability=False)
        + setting_rules.value_errors(values, at_start=True)
    )


# --- every key has readers, and its rule is what each declares ---


_IMPORTS_HERD_COMMON = re.compile(r"^\s*(from|import) herd_common\b", re.MULTILINE)


def test_the_readers_are_every_service_that_imports_herd_common():
    """A service reads config.json through herd_common's settings base in its
    app/config.py, which this test loads; the config service imports no herd_common
    and writes the file."""
    importers = sorted(
        service.name
        for service in SERVICES_DIR.iterdir()
        if any(
            _IMPORTS_HERD_COMMON.search(path.read_text())
            for path in (service / "app").rglob("*.py")
        )
    )
    assert "config" not in importers, "the config service must not import herd_common"
    assert READERS == importers, (
        "every service that imports herd_common reads config.json, and this test "
        "loads each one's Settings from app/config.py: move a reader's Settings there, "
        f"or explain here why a service does not read the file (readers {READERS}, "
        f"herd_common importers {importers})"
    )


def test_every_schema_key_is_read_by_some_service(readers):
    unread = [k for k in SCHEMA if not any(k in r["fields"] for r in readers.values())]
    assert unread == []


def expected_rule(key: str, field: dict) -> Rule | str:
    """The rule a reader's field declares, or why it declares none this test knows."""
    other = sorted(field["other"])
    if field["kind"] == "str" and other == ["AfterValidator:validate_auth_secret"]:
        return Rule("text")
    if field["kind"] == "str" and other == ["AfterValidator:validate_jwt_algorithm"]:
        return Rule("choice", options=auth_rules.ALLOWED_JWT_ALGORITHMS)
    if other:
        return f"{key}: a validator or constraint no rule copies: {other}"
    if field["kind"] == "int":
        return Rule("integer", field.get("ge"), field.get("le"))
    if field["kind"] == "bool":
        return Rule("boolean")
    if field["kind"] == "literal":
        return Rule("choice", options=tuple(field["options"]))
    if field["kind"] == "str":
        if key == "LOG_LEVEL":
            # A reader starts with any text here; the save holds it to a level name
            # (test_the_bootstrap_and_the_save_differ_only_where_a_rule_is_tolerated_at_start).
            return Rule("log_level", tolerated_at_start=True)
        return Rule("text")
    return f"{key}: a field type no rule copies: {field['kind']}"


@pytest.mark.parametrize("key", list(SCHEMA))
def test_each_fields_rule_is_what_every_reader_declares(readers, key):
    """The schema's type, options, and min and max declare the rule (rule_for): an
    int field is a number with the reader's bounds, a bool a true or false
    dropdown, a Literal a dropdown of exactly its options, a str text. A new reader,
    or a reader's changed type, bound, or validator, fails here until they agree."""
    for service, report in readers.items():
        if key in report["fields"]:
            assert rule_for(SCHEMA[key]) == expected_rule(key, report["fields"][key]), service


def test_the_rules_judge_every_key_another_module_does_not():
    assert set(RULES) == set(SCHEMA) - setting_rules.JUDGED_ELSEWHERE
    assert setting_rules.JUDGED_ELSEWHERE <= set(SCHEMA)


def test_the_number_bounds_are_on_the_schema_for_the_page():
    bounded = {
        k: (f.get("min"), f.get("max")) for k, f in SCHEMA.items() if "min" in f or "max" in f
    }
    assert bounded == {
        "AI_GENERATE_MAX_REPAIRS": (0, 5),
        "AI_RESOLVER_CANDIDATES_PER_TEMPLATE": (1, 50),
        "AI_RESOLVER_MAX_SEARCH_STEPS": (1, None),
    }
    assert all(SCHEMA[k]["type"] == "number" for k in bounded)


# --- the save refuses exactly what a reader cannot start with ---


def _reader_verdicts(readers, index):
    return {
        service: report["verdicts"][index]
        for service, report in readers.items()
        if report["verdicts"][index] is not None
    }


@pytest.mark.parametrize(
    "index",
    range(len(VALUE_TABLE)),
    ids=[f"{r['key']}={r['value']!r}"[:80] for r in VALUE_TABLE],
)
def test_the_save_refuses_exactly_what_a_reader_cannot_start_with(readers, index):
    row = VALUE_TABLE[index]
    verdicts = _reader_verdicts(readers, index)
    assert verdicts, f"no service reads {row['key']}"
    reader_refuses = any(verdicts.values())
    errors = save_verdict(row["file"])
    assert bool(errors) == reader_refuses, (row["key"], row["value"], verdicts, errors)
    # One message: each row changes one key, and no key is judged by two modules.
    assert len(errors) <= 1, errors
    for message in errors:
        assert message.startswith(row["key"] + " "), message


def _cannot_start(verdicts: dict) -> bool:
    return any(entry != NOT_HONOURED for verdict in verdicts.values() for entry in verdict)


@pytest.mark.parametrize(
    "index",
    range(len(VALUE_TABLE)),
    ids=[f"{r['key']}={r['value']!r}"[:80] for r in VALUE_TABLE],
)
def test_the_bootstrap_refuses_exactly_what_a_reader_cannot_start_with(readers, index):
    """The bootstrap's copy ranks below the environment, so it refuses a value only
    where some reader cannot start with it (OPS-CONFIG-36): a LOG_LEVEL a reader starts
    with at INFO is copied, though a save refuses it."""
    row = VALUE_TABLE[index]
    verdicts = _reader_verdicts(readers, index)
    assert verdicts, f"no service reads {row['key']}"
    errors = bootstrap_verdict(row["file"])
    assert bool(errors) == _cannot_start(verdicts), (row["key"], row["value"], verdicts, errors)
    assert len(errors) <= 1, errors
    for message in errors:
        assert message.startswith(row["key"] + " "), message


def test_the_bootstrap_and_the_save_differ_only_where_a_rule_is_tolerated_at_start(readers):
    """LOG_LEVEL's is the one rule marked, and the table holds values on each side of
    the difference: one every reader starts with but does not use, and one a reader
    cannot start with."""
    assert {k for k, rule in RULES.items() if rule.tolerated_at_start} == {"LOG_LEVEL"}
    differ = set()
    for index, row in enumerate(VALUE_TABLE):
        if bool(save_verdict(row["file"])) != bool(bootstrap_verdict(row["file"])):
            differ.add(row["key"])
    assert differ == {"LOG_LEVEL"}
    log_rows = [
        _reader_verdicts(readers, i) for i, r in enumerate(VALUE_TABLE) if r["key"] == "LOG_LEVEL"
    ]
    kinds = {
        "cannot start" if _cannot_start(v) else ("not used" if any(v.values()) else "used")
        for v in log_rows
    }
    assert kinds == {"cannot start", "not used", "used"}


def test_the_flag_not_the_kind_decides_the_start_rule(monkeypatch):
    """A log_level rule without `tolerated_at_start` is judged at start as on save."""
    assert setting_rules.value_accepted("LOG_LEVEL", "verbose", at_start=True) is True
    monkeypatch.setitem(setting_rules.RULES, "LOG_LEVEL", Rule("log_level"))
    assert setting_rules.value_accepted("LOG_LEVEL", "verbose", at_start=True) is False
    assert setting_rules.value_accepted("LOG_LEVEL", "debug", at_start=True) is True


@pytest.mark.parametrize("key", list(SCHEMA))
def test_the_table_reaches_both_verdicts_for_every_key(readers, key):
    """Each key's rows include a value every reader starts with and one a reader
    cannot start with, so no rule is held to the readers on one side only."""
    outcomes = {
        any(_reader_verdicts(readers, i).values())
        for i, row in enumerate(VALUE_TABLE)
        if row["key"] == key
    }
    assert outcomes == {True, False}


def test_the_table_has_rows_for_every_key():
    assert {row["key"] for row in VALUE_TABLE} == set(SCHEMA)


@pytest.mark.parametrize("key", REQUIRED_KEYS)
def test_a_required_key_is_refused_unset(key):
    from app.config_store import setting_problems

    for value in (None, "", "   "):
        errors = setting_problems({**BASE, key: value}, {})
        assert errors and all(m.startswith(key + " ") for m in errors), (value, errors)


# --- the messages ---


def test_each_rule_names_what_is_allowed():
    messages = {key: rule.message(key) for key, rule in RULES.items()}
    assert messages["AI_GENERATE_MAX_REPAIRS"] == (
        "AI_GENERATE_MAX_REPAIRS must be a whole number from 0 to 5"
    )
    assert messages["AI_RESOLVER_MAX_SEARCH_STEPS"] == (
        "AI_RESOLVER_MAX_SEARCH_STEPS must be a whole number of at least 1"
    )
    assert messages["AUTH_ACCESS_TOKEN_EXPIRE_MINUTES"] == (
        "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES must be a whole number"
    )
    assert messages["LDAP_USE_TLS"] == "LDAP_USE_TLS must be true or false"
    assert messages["AI_PROVIDER"] == "AI_PROVIDER must be one of anthropic, openai_compat"
    assert messages["NATS_URL"] == "NATS_URL must be text"
    assert messages["LOG_LEVEL"] == (
        "LOG_LEVEL must be a logging level name in any case: DEBUG, INFO, WARNING, "
        "ERROR, CRITICAL, NOTSET, WARN, or FATAL"
    )


def test_no_message_holds_the_value():
    sentinel = "sentinel-value-9f3c"
    for key, rule in RULES.items():
        value = [sentinel] if rule.kind != "text" else {"x": sentinel}
        for message in setting_rules.value_errors({key: value}):
            assert sentinel not in message, key


def test_the_log_level_names_are_loggings():
    import logging

    assert set(setting_rules.LOG_LEVEL_NAMES) == {
        name for name in dir(logging) if name.isupper() and isinstance(getattr(logging, name), int)
    }
