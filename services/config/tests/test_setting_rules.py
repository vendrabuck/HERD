"""A save never writes a value a service reading that setting cannot start with
(OPS-CONFIG-36, issue #1752), held to every service's own Settings.

The services' `app.config` modules cannot be imported here (each is the package
`app`), so one subprocess per service, run from a temporary directory with that
service on its path and no setting in its environment, the way
tests/test_oidc_settings.py runs auth, reports:

- for every schema key the service reads (the settings field the config loader maps
  the key to, or DATABASE_URL for the three POSTGRES_* parts), the field's type,
  bounds, validators, and default;
- for each row of the value table that sets such a key, whether the service starts
  with that config.json: its Settings load, and, where it has LOG_LEVEL, its logging
  setup sets the level the value names (the LOG_LEVEL decision of OPS-CONFIG-36).

The tests pin each schema field's rule equal to what every reader declares, and the
save's verdict on every row (app.auth_rules, app.oidc_rules without its single
sign-on check, and app.setting_rules, the checks that judge values) equal to the
readers': refused exactly when some reader cannot start with it.
"""

import json
import os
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
    "POSTGRES_USER": "herd",
    "POSTGRES_PASSWORD": "pg-password",
    "POSTGRES_DB": "herd",
    "AUTH_SECRET_KEY": GOOD_SECRET,
    "INTERNAL_API_TOKEN": "internal-token",
}

# The environment of each reader: nothing a setting is read from.
READER_ENV: dict[str, str] = {}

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
    if key in config_loader._DATABASE_URL_KEYS:
        return "database_url"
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
                refused.append("log_level (not honoured)")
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
    '{"kty": "oct", "k": "x"}',
    '[{"kty": 1}]',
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
    elif rule.kind == "url_part":
        values += [12345, 1.5, "p@ss:w/rd#?", float("nan")]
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


# --- every key has readers, and its rule is what each declares ---


def test_the_readers_are_every_service_but_config():
    assert len(READERS) == 11 and "config" not in READERS


def test_every_schema_key_is_read_by_some_service(readers):
    unread = [k for k in SCHEMA if not any(k in r["fields"] for r in readers.values())]
    assert unread == []


def expected_rule(key: str, field: dict) -> Rule | str:
    """The rule a reader's field declares, or why it declares none this test knows."""
    if field["field"] == "database_url":
        return Rule("url_part")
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
        return Rule("log_level") if key == "LOG_LEVEL" else Rule("text")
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
    for message in errors:
        assert message.startswith(row["key"] + " "), message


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
    assert messages["POSTGRES_PASSWORD"] == "POSTGRES_PASSWORD must be text or a number"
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
