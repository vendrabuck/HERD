"""The auth service's rules for AUTH_METHOD and the OIDC_* settings, applied before
the config service writes them (ADR 0016 phase 6, OPS-CONFIG-35).

The config service imports no herd_common and cannot import auth's app.config (the
two services are both the package `app`), so this module is a standard-library copy
of what auth does with these values, judged on the values auth would run with once
the save makes config.json outrank the environment (OPS-SET-1):

- the effective value of a key is the saved value, unless that is missing, null, or
  a string of white space only (auth's config loader then falls through to the
  environment), then the environment's value, even an empty one, then auth's
  default (`effective_values`);
- first, the values auth's Settings refuse when they load, which stop auth from
  starting in every mode: an AUTH_METHOD other than local, ldap, or oidc; an
  OIDC_ID_TOKEN_ALGORITHM outside the nine asymmetric algorithms; an
  OIDC_REQUIRE_HTTPS or OIDC_BREAK_GLASS_LOCAL_SUPERADMIN that pydantic does not
  read as a boolean; any other OIDC_* value that is not a string (`load_refusals`);
- then, for a save (not the first-boot bootstrap), only when none of those is
  refused and the effective AUTH_METHOD is oidc,
  auth.app.config.oidc_configuration_problems, which leaves auth running with single
  sign-on unavailable (`usability_refusals`), except its OIDC_CA_CERT check: the
  path is one inside the auth container, which this service cannot see, so a path
  that is not a file there is reported only by auth's startup warning.

Every message starts with the key it is about and never holds a value, so the
messages may be logged and answered as they stand. services/config/tests/
test_oidc_settings.py runs auth's own Settings and oidc_configuration_problems on a
table of values and pins this module's verdict equal to theirs.
"""

from collections.abc import Mapping
from string import ascii_letters, digits
from urllib.parse import unquote, urlsplit

AUTH_METHODS = ("local", "ldap", "oidc")
ID_TOKEN_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
)

# auth's Settings defaults for the keys judged here (pinned equal to auth's by the
# parity test, and to the schema's defaults).
DEFAULTS = {
    "AUTH_METHOD": "local",
    "OIDC_ISSUER": "",
    "OIDC_CLIENT_ID": "",
    "OIDC_CLIENT_SECRET": "",
    "OIDC_REDIRECT_URI": "",
    "OIDC_SCOPES": "openid email profile",
    "OIDC_ID_TOKEN_ALGORITHM": "RS256",
    "OIDC_USERNAME_CLAIM": "preferred_username",
    "OIDC_EMAIL_CLAIM": "email",
    "OIDC_PROVIDER_NAME": "single sign-on",
    "OIDC_REQUIRE_HTTPS": True,
    "OIDC_CA_CERT": "",
    "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN": False,
}

BOOLEAN_KEYS = ("OIDC_REQUIRE_HTTPS", "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN")
CHOICE_KEYS = {"AUTH_METHOD": AUTH_METHODS, "OIDC_ID_TOKEN_ALGORITHM": ID_TOKEN_ALGORITHMS}
TEXT_KEYS = tuple(k for k in DEFAULTS if k not in BOOLEAN_KEYS and k not in CHOICE_KEYS)

# pydantic's lax boolean: these strings, compared without case and without trimming.
_TRUE_TEXT = frozenset({"1", "on", "t", "true", "y", "yes"})
_FALSE_TEXT = frozenset({"0", "off", "f", "false", "n", "no"})

_CALLBACK_SUFFIX = "/oidc/callback"
_REDIRECT_PATH_CHARACTERS = frozenset(ascii_letters + digits + "-._~/%")

_URL_RULE = (
    "an absolute https URL (http when OIDC_REQUIRE_HTTPS is false) with a host, in "
    "printable ASCII, with no user name or password, no query or fragment, and no "
    ".. path segment"
)
_OIDC_MODE = "when AUTH_METHOD is oidc"

CHOICE_MESSAGES = {
    "AUTH_METHOD": "AUTH_METHOD must be one of " + ", ".join(AUTH_METHODS),
    "OIDC_ID_TOKEN_ALGORITHM": (
        "OIDC_ID_TOKEN_ALGORITHM must be one of " + ", ".join(ID_TOKEN_ALGORITHMS)
    ),
}
BOOLEAN_MESSAGE = "{key} must be true or false"
TEXT_MESSAGE = "{key} must be text"
USABILITY_MESSAGES = {
    "OIDC_ISSUER": f"OIDC_ISSUER must be {_URL_RULE} {_OIDC_MODE}",
    "OIDC_CLIENT_ID": f"OIDC_CLIENT_ID is required {_OIDC_MODE}",
    "OIDC_CLIENT_SECRET": f"OIDC_CLIENT_SECRET is required {_OIDC_MODE}",
    "OIDC_REDIRECT_URI": (
        f"OIDC_REDIRECT_URI must be {_URL_RULE}, whose path ends in /oidc/callback and "
        f"holds only letters, digits, and - . _ ~ / % {_OIDC_MODE}"
    ),
    "OIDC_SCOPES": f"OIDC_SCOPES must include openid {_OIDC_MODE}",
    "OIDC_USERNAME_CLAIM": f"OIDC_USERNAME_CLAIM is required {_OIDC_MODE}",
    "OIDC_EMAIL_CLAIM": f"OIDC_EMAIL_CLAIM is required {_OIDC_MODE}",
}


def _unset(value: object) -> bool:
    """True where auth's config loader falls through to the environment."""
    return value is None or (isinstance(value, str) and value.strip() == "")


def effective_values(values: Mapping, env: Mapping[str, str]) -> dict:
    """The value auth runs with for each judged key, once `values` is the saved file."""
    resolved = {}
    for key, default in DEFAULTS.items():
        value = values.get(key)
        if _unset(value):
            value = env[key] if key in env else default
        resolved[key] = value
    return resolved


def read_boolean(value: object) -> bool | None:
    """pydantic's lax boolean reading of `value`, or None where it refuses one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return {0: False, 1: True}.get(value)
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in _TRUE_TEXT:
            return True
        if lowered in _FALSE_TEXT:
            return False
    return None


def load_refusals(effective: Mapping) -> dict[str, str]:
    """The judged keys whose effective value stops auth's Settings from loading."""
    refused = {}
    for key in DEFAULTS:
        value = effective[key]
        if key in CHOICE_KEYS:
            if not (isinstance(value, str) and value in CHOICE_KEYS[key]):
                refused[key] = CHOICE_MESSAGES[key]
        elif key in BOOLEAN_KEYS:
            if read_boolean(value) is None:
                refused[key] = BOOLEAN_MESSAGE.format(key=key)
        elif not isinstance(value, str):
            refused[key] = TEXT_MESSAGE.format(key=key)
    return refused


def _absolute_url_ok(value: str, require_https: bool) -> bool:
    """auth.app.config._absolute_url_ok, copied."""
    if not value or not (value.isascii() and all(0x20 < ord(ch) < 0x7F for ch in value)):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    schemes = ("https",) if require_https else ("https", "http")
    return (
        parts.scheme in schemes
        and bool(parts.netloc)
        and "@" not in parts.netloc
        and "?" not in value
        and "#" not in value
        and ".." not in unquote(parts.path).split("/")
    )


def _redirect_uri_ok(value: str, require_https: bool) -> bool:
    """True where auth.app.config.oidc_cookie_path answers a path."""
    if not _absolute_url_ok(value, require_https):
        return False
    path = urlsplit(value).path
    return path.endswith(_CALLBACK_SUFFIX) and set(path) <= _REDIRECT_PATH_CHARACTERS


def usability_refusals(effective: Mapping) -> dict[str, str]:
    """auth.app.config.oidc_configuration_problems, without its OIDC_CA_CERT check.

    Empty unless the effective AUTH_METHOD is oidc. Call only on values
    load_refusals passes.
    """
    if effective["AUTH_METHOD"] != "oidc":
        return {}
    require_https = read_boolean(effective["OIDC_REQUIRE_HTTPS"])
    failing = []
    if not _absolute_url_ok(effective["OIDC_ISSUER"], require_https):
        failing.append("OIDC_ISSUER")
    if not effective["OIDC_CLIENT_ID"].strip():
        failing.append("OIDC_CLIENT_ID")
    if not effective["OIDC_CLIENT_SECRET"].strip():
        failing.append("OIDC_CLIENT_SECRET")
    if not _redirect_uri_ok(effective["OIDC_REDIRECT_URI"], require_https):
        failing.append("OIDC_REDIRECT_URI")
    if "openid" not in effective["OIDC_SCOPES"].split():
        failing.append("OIDC_SCOPES")
    if not effective["OIDC_USERNAME_CLAIM"].strip():
        failing.append("OIDC_USERNAME_CLAIM")
    if not effective["OIDC_EMAIL_CLAIM"].strip():
        failing.append("OIDC_EMAIL_CLAIM")
    return {key: USABILITY_MESSAGES[key] for key in failing}


def setting_refusals(
    values: Mapping, env: Mapping[str, str], *, usability: bool = True
) -> dict[str, str]:
    """Key to message for every judged setting auth would refuse, in schema order.

    A value that stops auth from loading is reported alone: auth never reaches the
    single sign-on check then, so neither does this. `usability=False` (the
    first-boot bootstrap) leaves the single sign-on check out: auth starts with
    those values, and a bootstrapped copy ranks below the environment.
    """
    effective = effective_values(values, env)
    refused = load_refusals(effective)
    if refused or not usability:
        return refused
    return usability_refusals(effective)


def oidc_setting_errors(
    values: Mapping, env: Mapping[str, str], *, usability: bool = True
) -> list[str]:
    """The refusal messages of setting_refusals, as a save answers them."""
    return list(setting_refusals(values, env, usability=usability).values())
