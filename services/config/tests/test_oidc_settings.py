"""The config schema's OIDC group and app/oidc_rules.py, against auth itself.

ADR 0016 phase 6 (issue #37) offers AUTH_METHOD=oidc and every OIDC_* setting on the
config page. auth's app.config cannot be imported here (both services are the
package `app`), so one subprocess per module runs from services/auth, the way
tests/unit/test_compose_settings_wiring.py reads every service's Settings, and
reports:

- every field of auth's Settings that the config page must offer for single sign-on
  (AUTH_METHOD and every oidc_* field), with its type and default;
- for each row of VALUE_TABLE (a config.json and an environment), what auth does when
  it starts with them: the fields its Settings refuse to load, else, in OIDC mode,
  oidc_configuration_problems;
- herd_common.config_loader._KEY_MAP as auth imported it, the renames every service
  applies to config.json keys.

The tests pin the schema's OIDC keys equal to auth's oidc_* fields (a new auth
setting with no schema entry fails, and the reverse), each field's type, default,
options, and secret marking equal to auth's, and app.oidc_rules' verdict on every
row equal to auth's, apart from the one check it cannot make (OIDC_CA_CERT names a
file inside auth's container).
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from app import config_store, oidc_rules
from app.config_schema import CONFIG_SCHEMA

SERVICES_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = SERVICES_DIR.parent
AUTH_DIR = SERVICES_DIR / "auth"
AUTH_CONFIG_PY = AUTH_DIR / "app" / "config.py"

SCHEMA = {f["key"]: f for f in CONFIG_SCHEMA}
SCHEMA_OIDC_KEYS = [f["key"] for f in CONFIG_SCHEMA if f["key"].startswith("OIDC_")]

# The one check auth makes that this service cannot: OIDC_CA_CERT names a path in
# auth's container.
NOT_COPIED = {"OIDC_CA_CERT"}

_AUTH_SCRIPT = r"""
import json, os, sys, typing
sys.path.insert(0, os.getcwd())
request = json.load(sys.stdin)
for name in list(os.environ):
    if name.upper() == "AUTH_METHOD" or name.upper().startswith("OIDC_"):
        del os.environ[name]
os.environ["HERD_CONFIG_FILE"] = request["config_file"]
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///unused.db"
os.environ["SECRET_KEY"] = "0123456789abcdef0123456789abcdef0123456789abcdef"
from pydantic import ValidationError
from app.config import Settings, oidc_configuration_problems
from herd_common import config_loader

fields = {}
for name, info in Settings.model_fields.items():
    if name != "auth_method" and not name.startswith("oidc_"):
        continue
    ann = info.annotation
    if typing.get_origin(ann) is typing.Literal:
        kind, options = "literal", list(typing.get_args(ann))
    else:
        kind, options = ann.__name__, None
    fields[name.upper()] = {"kind": kind, "options": options, "default": info.default}

verdicts = []
for row in request["rows"]:
    with open(request["config_file"], "w") as f:
        json.dump(row["file"], f)
    for key, value in row["env"].items():
        os.environ[key] = value
    try:
        loaded = Settings()
    except ValidationError as exc:
        refused = sorted({str(e["loc"][0]).upper() for e in exc.errors()})
        verdicts.append({"load": refused, "problems": []})
    else:
        problems = oidc_configuration_problems(loaded) if loaded.auth_method == "oidc" else []
        verdicts.append(
            {
                "load": [],
                "problems": problems,
                "method": loaded.auth_method,
                "access_minutes": loaded.access_token_expire_minutes,
            }
        )
    for key in row["env"]:
        del os.environ[key]
print(json.dumps({"fields": fields, "verdicts": verdicts, "key_map": config_loader._KEY_MAP}))
"""

GOOD = {
    "AUTH_METHOD": "oidc",
    "OIDC_ISSUER": "https://idp.example.com/realms/herd",
    "OIDC_CLIENT_ID": "herd",
    "OIDC_CLIENT_SECRET": "client-secret-value",
    "OIDC_REDIRECT_URI": "https://herd.example.com/api/auth/oidc/callback",
}


def _row(file=None, env=None, base=True):
    values = dict(GOOD) if base else {}
    values.update(file or {})
    return {"file": values, "env": dict(env or {})}


def _each(key, values, **row):
    return [_row({key: v}, **row) for v in values]


_BOOLEAN_SPELLINGS = [
    "true",
    "false",
    "TRUE",
    "False",
    "yes",
    "no",
    "Y",
    "n",
    "on",
    "OFF",
    "1",
    "0",
    "t",
    "F",
    " true",
    "true ",
    "maybe",
    "2",
    "-1",
    "",
    "   ",
    True,
    False,
    1,
    0,
    2,
    -1,
    1.0,
    0.0,
    0.5,
    None,
    [],
    {},
    ["true"],
]
_URLS = [
    "https://idp.example.com",
    "https://idp.example.com/",
    "https://idp.example.com:8443/realms/herd",
    "http://idp.example.com/realms/herd",
    "ftp://idp.example.com",
    "idp.example.com/realms/herd",
    "https://",
    "https:///path",
    "https://user:pass@idp.example.com",
    "https://user@idp.example.com",
    "https://idp.example.com/a?",
    "https://idp.example.com/a?x=1",
    "https://idp.example.com/a#",
    "https://idp.example.com/a#frag",
    "https://idp.example.com/a/../b",
    "https://idp.example.com/a/%2e%2e/b",
    "https://idp.example.com/a/..",
    "https://idp.example.com/..x",
    "https://idp example.com",
    "https://idp.example.com/é",
    "https://idp.example.com/a\tb",
    "https://[::1]:8443/x",
    "https://[::1",
    "",
    "   ",
]
# The edges of the printable-ASCII rule (0x20 < ord(ch) < 0x7F, ASCII only): each
# character on either side of each bound, and the two controls a URL parser strips or
# stops at, in the path and in the host. "!" and "~" are inside; the rest are out.
_EDGE_CHARACTERS = ["\x00", "\t", "\x1f", " ", "!", "~", "\x7f", "\x80"]
_URLS += [f"https://idp.example.com/a{ch}b" for ch in _EDGE_CHARACTERS]
_URLS += [f"https://idp{ch}.example.com/x" for ch in _EDGE_CHARACTERS]
_REDIRECTS = [
    "https://herd.example.com/api/auth/oidc/callback",
    "https://herd.example.com/oidc/callback",
    "https://herd.example.com/api/auth/oidc/callback/",
    "https://herd.example.com/api/auth/oidc/callbackx",
    "https://herd.example.com/api/auth/oidc",
    "https://herd.example.com/api;Domain=x/oidc/callback",
    "https://herd.example.com/api%20x/oidc/callback",
    "https://herd.example.com/a~b_c.d-e/oidc/callback",
    "https://herd.example.com/a+b/oidc/callback",
    "https://herd.example.com/a:b/oidc/callback",
    "http://herd.example.com/api/auth/oidc/callback",
    "https://herd.example.com/api/auth/oidc/callback?x",
    "https://herd.example.com/api/../oidc/callback",
    # The path rule refuses every edge character in the path, so the host carries them.
    *[f"https://herd{ch}.example.com/api/auth/oidc/callback" for ch in _EDGE_CHARACTERS],
] + _URLS

VALUE_TABLE = (
    [_row(), _row(base=False), _row({"AUTH_METHOD": "local"}, base=False)]
    # AUTH_METHOD, every spelling auth might meet.
    + _each(
        "AUTH_METHOD",
        [
            "local",
            "ldap",
            "oidc",
            "OIDC",
            "Local",
            "saml",
            "api_token",
            " oidc",
            "",
            "  ",
            None,
            1,
            True,
            ["oidc"],
        ],
    )
    + [
        _row({"AUTH_METHOD": None}, env={"AUTH_METHOD": v}, base=False)
        for v in ["oidc", "ldap", "", " ", "saml"]
    ]
    # OIDC_ID_TOKEN_ALGORITHM: the nine, and neighbors, in OIDC mode and in local mode.
    + _each(
        "OIDC_ID_TOKEN_ALGORITHM",
        list(oidc_rules.ID_TOKEN_ALGORITHMS)
        + ["rs256", "HS256", "none", "EdDSA", " RS256", "", None, 256, ["RS256"]],
    )
    + [
        _row({"AUTH_METHOD": "local", "OIDC_ID_TOKEN_ALGORITHM": v}, base=False)
        for v in ["HS256", "ES512", ""]
    ]
    + [_row(env={"OIDC_ID_TOKEN_ALGORITHM": v}) for v in ["PS384", "", "HS512"]]
    # The two booleans, every spelling, in OIDC mode and in local mode.
    + _each("OIDC_REQUIRE_HTTPS", _BOOLEAN_SPELLINGS)
    + _each("OIDC_BREAK_GLASS_LOCAL_SUPERADMIN", _BOOLEAN_SPELLINGS)
    + [
        _row({"AUTH_METHOD": "ldap", "OIDC_REQUIRE_HTTPS": v}, base=False)
        for v in ["maybe", "yes", 7]
    ]
    + [_row(env={"OIDC_REQUIRE_HTTPS": v}) for v in ["false", "", "nope"]]
    # The text fields: wrong JSON types, in OIDC mode and in local mode.
    + [
        _row({k: v})
        for k in oidc_rules.TEXT_KEYS
        if k != "AUTH_METHOD"
        for v in [7, 1.5, True, ["x"], {"a": 1}]
    ]
    + [_row({"AUTH_METHOD": "local", k: 7}, base=False) for k in ("OIDC_ISSUER", "OIDC_SCOPES")]
    # URL shapes, with https required and not.
    + _each("OIDC_ISSUER", _URLS)
    + [
        _row(
            {
                "OIDC_ISSUER": v,
                "OIDC_REQUIRE_HTTPS": "false",
                "OIDC_REDIRECT_URI": "http://herd.example.com/api/auth/oidc/callback",
            }
        )
        for v in _URLS
    ]
    + _each("OIDC_REDIRECT_URI", _REDIRECTS)
    + [_row({"OIDC_REDIRECT_URI": v, "OIDC_REQUIRE_HTTPS": "no"}) for v in _REDIRECTS]
    # Required texts and the scopes.
    + _each("OIDC_CLIENT_ID", ["", " ", "\t", "x", " x "])
    + _each("OIDC_CLIENT_SECRET", ["", " ", "s", "********x"])
    + _each(
        "OIDC_SCOPES",
        [
            "openid",
            "email profile",
            "openid2 email",
            "OPENID",
            "email  openid",
            "\topenid\n",
            "",
            "   ",
        ],
    )
    + _each("OIDC_USERNAME_CLAIM", ["", "sub", " "])
    + _each("OIDC_EMAIL_CLAIM", ["", "mail", " "])
    + _each("OIDC_PROVIDER_NAME", ["", "Corp SSO", " "])
    # A blank saved value falls through to the environment, even an empty one.
    + [
        _row({k: ""}, env={k: v})
        for k in ("OIDC_CLIENT_ID", "OIDC_USERNAME_CLAIM", "OIDC_SCOPES", "OIDC_EMAIL_CLAIM")
        for v in ["", "  ", "fine", "openid"]
    ]
    + [_row({"OIDC_ISSUER": None}, env={"OIDC_ISSUER": v}) for v in ["", "http://x", "https://x"]]
    + [_row(env={"OIDC_CLIENT_ID": "from-env"})]
    # Local and LDAP modes consult nothing here but the load-time types.
    + [
        _row({"AUTH_METHOD": m, "OIDC_ISSUER": "not a url", "OIDC_SCOPES": "email"}, base=False)
        for m in ("local", "ldap")
    ]
    # OIDC_CA_CERT: a file that exists for both, and a path that does not.
    + _each("OIDC_CA_CERT", ["", str(AUTH_CONFIG_PY), "/nonexistent/ca.pem"])
)


def _run_auth(rows):
    with tempfile.TemporaryDirectory() as tmp:
        request = {"config_file": os.path.join(tmp, "config.json"), "rows": rows}
        result = subprocess.run(
            [sys.executable, "-c", _AUTH_SCRIPT],
            cwd=AUTH_DIR,
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def auth_report():
    return _run_auth(VALUE_TABLE)


# --- the schema offers exactly what auth reads ---


def test_the_schema_oidc_keys_are_exactly_auths_oidc_settings(auth_report):
    auth_keys = {k for k in auth_report["fields"] if k.startswith("OIDC_")}
    assert set(SCHEMA_OIDC_KEYS) == auth_keys
    assert len(SCHEMA_OIDC_KEYS) == len(set(SCHEMA_OIDC_KEYS))
    assert {SCHEMA[k]["group"] for k in SCHEMA_OIDC_KEYS} == {"OIDC"}


def test_the_rules_judge_exactly_auth_method_and_the_oidc_settings(auth_report):
    assert set(oidc_rules.DEFAULTS) == set(auth_report["fields"])
    for key, field in auth_report["fields"].items():
        assert oidc_rules.DEFAULTS[key] == field["default"], key


def test_auth_method_offers_exactly_auths_methods(auth_report):
    method = auth_report["fields"]["AUTH_METHOD"]
    assert method["kind"] == "literal"
    assert SCHEMA["AUTH_METHOD"]["options"] == method["options"] == ["local", "ldap", "oidc"]
    assert list(oidc_rules.AUTH_METHODS) == method["options"]
    assert SCHEMA["AUTH_METHOD"]["default"] == method["default"]


@pytest.mark.parametrize("key", SCHEMA_OIDC_KEYS)
def test_each_oidc_field_has_auths_type_default_and_secret_marking(auth_report, key):
    field, auth = SCHEMA[key], auth_report["fields"][key]
    secret = "secret" in key.lower() or "password" in key.lower()
    assert field["secret"] is secret
    assert field["required"] is False
    if auth["kind"] == "literal":
        assert field["type"] == "dropdown"
        assert field["options"] == auth["options"]
        assert list(oidc_rules.CHOICE_KEYS[key]) == auth["options"]
        assert field["default"] == auth["default"]
    elif auth["kind"] == "bool":
        assert field["type"] == "dropdown"
        assert field["options"] == ["true", "false"]
        assert field["default"] == str(auth["default"]).lower()
        assert key in oidc_rules.BOOLEAN_KEYS
    else:
        assert auth["kind"] == "str"
        assert field["type"] == ("password" if secret else "string")
        assert key in oidc_rules.TEXT_KEYS
        # The schema omits an empty default, as every other text field does.
        assert field.get("default", "") == auth["default"]


def test_the_client_secret_is_the_one_secret_oidc_field():
    assert [k for k in SCHEMA_OIDC_KEYS if SCHEMA[k]["secret"]] == ["OIDC_CLIENT_SECRET"]
    assert SCHEMA["OIDC_CLIENT_SECRET"]["type"] == "password"


# --- the rules' verdict equals auth's on every row ---


def _auth_verdict(verdict, *, usability=True):
    if verdict["load"]:
        return set(verdict["load"])
    return set(verdict["problems"]) - NOT_COPIED if usability else set()


@pytest.mark.parametrize("index", range(len(VALUE_TABLE)))
def test_the_save_refuses_exactly_what_auth_refuses(auth_report, index):
    row, verdict = VALUE_TABLE[index], auth_report["verdicts"][index]
    refused = oidc_rules.setting_refusals(row["file"], row["env"])
    assert set(refused) == _auth_verdict(verdict), (row, verdict)
    for key, message in refused.items():
        assert message.startswith(key + " ")


@pytest.mark.parametrize("index", range(len(VALUE_TABLE)))
def test_the_bootstrap_refuses_exactly_what_stops_auth_loading(auth_report, index):
    row, verdict = VALUE_TABLE[index], auth_report["verdicts"][index]
    refused = oidc_rules.setting_refusals(row["file"], row["env"], usability=False)
    assert set(refused) == _auth_verdict(verdict, usability=False), (row, verdict)


def test_the_table_reaches_every_verdict(auth_report):
    loads = {k for v in auth_report["verdicts"] for k in v["load"]}
    problems = {k for v in auth_report["verdicts"] for k in v["problems"]}
    assert loads == {"AUTH_METHOD", *oidc_rules.CHOICE_KEYS, *oidc_rules.BOOLEAN_KEYS} | {
        k for k in oidc_rules.TEXT_KEYS
    }
    assert problems == set(oidc_rules.USABILITY_MESSAGES) | NOT_COPIED
    assert any(not v["load"] and not v["problems"] for v in auth_report["verdicts"])


def test_only_the_ca_certificate_check_is_not_copied(auth_report):
    differing = set()
    for row, verdict in zip(VALUE_TABLE, auth_report["verdicts"], strict=True):
        if not verdict["load"]:
            differing |= set(verdict["problems"]) - set(
                oidc_rules.setting_refusals(row["file"], row["env"])
            )
    assert differing == NOT_COPIED


def test_no_message_holds_a_value():
    every = [*oidc_rules.CHOICE_MESSAGES.values(), *oidc_rules.USABILITY_MESSAGES.values()]
    every += [oidc_rules.BOOLEAN_MESSAGE.format(key=k) for k in oidc_rules.BOOLEAN_KEYS]
    every += [oidc_rules.TEXT_MESSAGE.format(key=k) for k in oidc_rules.TEXT_KEYS]
    hostile = {"file": {**GOOD, "OIDC_CLIENT_SECRET": 5, "OIDC_ID_TOKEN_ALGORITHM": "x"}, "env": {}}
    for message in oidc_rules.oidc_setting_errors(hostile["file"], hostile["env"]):
        assert message in every
        assert "client-secret-value" not in message


# --- auth beside a second spelling of a key (OPS-CONFIG-35) ---

# A config.json written by a save: the page's keys, then a hand-placed second
# spelling of one of them. Each row: an id, the file, and what auth runs with.
SECOND_SPELLING_ROWS = [
    ("lower_case", {"AUTH_METHOD": "local", "auth_method": "oidc"}, {"method": "oidc"}),
    ("mixed_case", {"AUTH_METHOD": "local", "Auth_Method": "ldap"}, {"method": "ldap"}),
    (
        "unloadable_value",
        {"AUTH_METHOD": "local", "OIDC_REQUIRE_HTTPS": "true", "oidc_require_https": "maybe"},
        {"load": ["OIDC_REQUIRE_HTTPS"]},
    ),
    (
        "renamed",
        {"AUTH_ACCESS_TOKEN_EXPIRE_MINUTES": 30, "ACCESS_TOKEN_EXPIRE_MINUTES": 5},
        {"minutes": 5},
    ),
    # The Kelvin sign lowercases to k.
    (
        "kelvin_sign",
        {"AUTH_ACCESS_TOKEN_EXPIRE_MINUTES": 30, "access_to\u212aen_expire_minutes": 7},
        {"minutes": 7},
    ),
    # A second spelling whose value is null, or blank, is refused like any other.
    ("null_value", {"AUTH_METHOD": "ldap", "auth_method": None}, {"method": "local"}),
    ("blank_value", {"AUTH_METHOD": "ldap", "auth_method": ""}, {"method": "ldap"}),
    # The services rename only the exact key; no settings field has this name.
    (
        "renamed_key_lower_case",
        {"AUTH_ACCESS_TOKEN_EXPIRE_MINUTES": 30, "auth_access_token_expire_minutes": 7},
        {"minutes": 30},
    ),
]


def test_what_auth_runs_with_beside_a_second_spelling_and_the_save_names_each():
    """What auth's own Settings run with when config.json holds a schema key and a
    second spelling of it: the last key of a name wins without case and after the
    renames, a null value included, so the page's value is not always the one auth
    runs with. spelling_conflicts names each of these files once, whatever the second
    spelling's value."""
    report = _run_auth([{"file": file, "env": {}} for _, file, _ in SECOND_SPELLING_ROWS])
    for (row_id, file, expected), verdict in zip(
        SECOND_SPELLING_ROWS, report["verdicts"], strict=True
    ):
        if "load" in expected:
            assert verdict["load"] == expected["load"], row_id
        else:
            assert verdict["load"] == [], (row_id, verdict)
            if "method" in expected:
                assert verdict["method"] == expected["method"], row_id
            if "minutes" in expected:
                assert verdict["access_minutes"] == expected["minutes"], row_id
        assert len(config_store.spelling_conflicts(file)) == 1, row_id


def test_the_renames_are_herd_commons_key_map(auth_report):
    """config_store.SERVICE_KEY_RENAMES is a copy of herd_common's _KEY_MAP (this
    service imports no herd_common), compared with the mapping as auth's process
    holds it after import, so a rename added anywhere in herd_common counts."""
    assert auth_report["key_map"] == config_store.SERVICE_KEY_RENAMES


# --- compose and the documents carry every key ---


def _environment(service: dict | None) -> dict:
    """A compose service's environment as a mapping, from either of compose's forms."""
    environment = (service or {}).get("environment") or {}
    if isinstance(environment, list):
        pairs = (entry.split("=", 1) if "=" in entry else (entry, None) for entry in environment)
        environment = dict(pairs)
    return environment


def _config_environment() -> dict:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    return _environment(compose["services"]["config"])


_WIRED = re.compile(r"^\$\{(?P<var>[A-Z0-9_]+)(?::-(?P<default>[^$]*))?\}$")


def compose_default_problem(key: str, line: object) -> str | None:
    """Why the config service's compose line for `key` is not `${KEY}` or
    `${KEY:-default}` with the schema's default, or None when it is.

    Compose passes an empty string for an unset variable with no default, so `${KEY}`
    and `${KEY:-}` both pass an empty value: either is right exactly when the schema
    has no default, and `${KEY:-default}` with the schema's default is the only right
    line when it has one. A missing default where the schema has one would hand the
    first-boot copy and the editor an empty value while the other services run with
    their own default; a default the schema lacks would show the page a value the
    schema says is unset.
    """
    if not isinstance(line, str):
        return f"{key} has no line in the config service's environment"
    match = _WIRED.match(line)
    if not (match and match["var"] == key):
        return f"{key}: {line!r} is not ${{{key}}} or ${{{key}:-...}}"
    schema_default = SCHEMA[key].get("default")
    expected = "" if schema_default is None else str(schema_default)
    if (match["default"] or "") != expected:
        return f"{key}: compose passes default {match['default']!r}, the schema's is {expected!r}"
    return None


@pytest.mark.parametrize("key", list(SCHEMA))
def test_compose_passes_every_schema_key_to_the_config_service(key):
    """bootstrap_from_env and GET /settings read a key only from the config
    container's environment, which compose fills only through an explicit line."""
    assert compose_default_problem(key, _config_environment().get(key)) is None


@pytest.mark.parametrize(
    ("key", "line", "wrong"),
    [
        ("OIDC_REQUIRE_HTTPS", "${OIDC_REQUIRE_HTTPS:-true}", False),
        ("OIDC_REQUIRE_HTTPS", "${OIDC_REQUIRE_HTTPS}", True),
        ("OIDC_REQUIRE_HTTPS", "${OIDC_REQUIRE_HTTPS:-}", True),
        ("OIDC_REQUIRE_HTTPS", "${OIDC_REQUIRE_HTTPS:-false}", True),
        ("OIDC_ISSUER", "${OIDC_ISSUER:-}", False),
        ("OIDC_ISSUER", "${OIDC_ISSUER}", False),
        ("OIDC_ISSUER", "${OIDC_ISSUER:-https://idp.example.com}", True),
        ("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "${AUTH_ACCESS_TOKEN_EXPIRE_MINUTES:-30}", False),
        ("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "${AUTH_ACCESS_TOKEN_EXPIRE_MINUTES}", True),
        ("OIDC_ISSUER", "${OIDC_CLIENT_ID:-}", True),
        ("OIDC_ISSUER", "https://idp.example.com", True),
        ("OIDC_ISSUER", None, True),
    ],
)
def test_the_compose_default_check_refuses_each_wrong_shape(key, line, wrong):
    assert (compose_default_problem(key, line) is not None) is wrong


# The keys whose value the config service judges for auth (OPS-CONFIG-35): its
# verdict holds only when compose hands both containers the same line for each.
SHARED_WITH_AUTH = ["AUTH_METHOD", *SCHEMA_OIDC_KEYS]
_COMPOSE_NAME = re.compile(r"(docker-)?compose[\w.-]*\.ya?ml")


def _compose_files() -> list[Path]:
    """Every compose file of the repo, found as tests/unit/test_image_pins.py's
    compose_files finds them: the tracked files when git can list them, else a walk
    that skips dot directories and node_modules."""
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
        ).stdout.decode()
        paths = [REPO_ROOT / p for p in sorted(out.split("\0")) if p]
    except (OSError, subprocess.CalledProcessError):
        paths = []
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d != "node_modules"
            )
            paths += [Path(dirpath) / name for name in sorted(filenames)]
    return [p for p in paths if _COMPOSE_NAME.fullmatch(p.name) and p.is_file()]


def auth_sharing_problems(compose: dict) -> list[str]:
    """The keys of SHARED_WITH_AUTH whose config line differs from auth's in one
    compose file, where either service's environment sets any of them."""
    services = (compose or {}).get("services") or {}
    config_env = _environment(services.get("config"))
    auth_env = _environment(services.get("auth"))
    if not any(k in config_env or k in auth_env for k in SHARED_WITH_AUTH):
        return []
    return [
        f"{key}: config {config_env.get(key)!r}, auth {auth_env.get(key)!r}"
        for key in SHARED_WITH_AUTH
        if config_env.get(key) != auth_env.get(key)
    ]


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads compose's merge tags (`!override`, `!reset`) as their
    plain values, as tests/unit/test_compose_ports.py's loader does."""


def _construct_merge_tag(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return None if node.tag == "!reset" else loader.construct_scalar(node)


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, _construct_merge_tag)


def _files_sharing_with_auth() -> dict[str, dict]:
    found = {}
    for path in _compose_files():
        compose = yaml.load(path.read_text(), Loader=_ComposeLoader)
        services = (compose or {}).get("services") or {} if isinstance(compose, dict) else {}
        envs = [_environment(services.get(name)) for name in ("config", "auth")]
        if any(k in env for env in envs for k in SHARED_WITH_AUTH):
            found[str(path.relative_to(REPO_ROOT))] = compose
    return found


def test_the_compose_scan_finds_the_base_file():
    assert "docker-compose.yml" in _files_sharing_with_auth()


@pytest.mark.parametrize("name", sorted(_files_sharing_with_auth()))
def test_compose_passes_the_config_service_auths_line_for_each_judged_key(name):
    """OPS-CONFIG-35 judges the value auth will run with from the config container's
    own environment: in every compose file that sets AUTH_METHOD or an OIDC_* key
    for either service, the two lines are equal, key by key."""
    assert auth_sharing_problems(_files_sharing_with_auth()[name]) == []


def test_the_sharing_check_refuses_a_line_that_differs_from_auths():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    assert auth_sharing_problems(compose) == []
    for key in SHARED_WITH_AUTH:
        for service, line in (
            ("config", f"${{{key}:-other}}"),
            ("auth", f"${{{key}:-other}}"),
            ("config", None),
        ):
            edited = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
            env = edited["services"][service]["environment"]
            if line is None:
                del env[key]
            else:
                env[key] = line
            assert auth_sharing_problems(edited) != [], (key, service, line)
    # An override that sets a key for auth alone differs from config's absent line.
    assert auth_sharing_problems({"services": {"auth": {"environment": ["AUTH_METHOD=oidc"]}}})


@pytest.mark.parametrize("key", SCHEMA_OIDC_KEYS)
def test_env_example_and_env_vars_document_each_oidc_key_with_its_default(key):
    example = (REPO_ROOT / ".env.example").read_text()
    assert re.search(rf"^#?{key}=", example, re.MULTILINE), key
    env_vars = (REPO_ROOT / "docs" / "ENV_VARS.md").read_text()
    row = re.search(rf"^\| `{key}` \| (?P<default>[^|]+) \|", env_vars, re.MULTILINE)
    assert row, key
    default = SCHEMA[key].get("default")
    expected = "(empty)" if default is None else f"`{default}`"
    assert row["default"].strip() == expected, key
