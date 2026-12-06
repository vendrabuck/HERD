"""The access-token setting rules, applied before the config service writes them.

Every other service validates AUTH_SECRET_KEY and AUTH_ALGORITHM when its
Settings load, through herd_common.auth_settings. The config service cannot
import that module: it is deliberately standalone (no herd-common dependency in
its pyproject.toml, nothing copied into its image), so an import of herd_common
here fails at boot with ModuleNotFoundError. This module is a copy of those
rules, so the config UI and the first-boot bootstrap never write a value every
service would then refuse at startup:

- AUTH_SECRET_KEY must have a printable character other than white space, and,
  stripped, must not start with `<` and end with `>` (the `.env.example`
  placeholder shape), or SECRET_KEY_REFUSED_MESSAGE;
- then it must not be shaped like a key (`-----BEGIN ` anywhere, or `ssh-` or
  `ecdsa-sha2-` after any leading white space), and PyJWT must sign an HS256
  token with it, or SECRET_KEY_UNUSABLE_MESSAGE. The services sign and verify
  with the value; signing alone is copied, since PyJWT prepares the key the same
  way for both, and this service's one PyJWT decode is its own session check
  (tests/unit/test_jwt_settings_wiring.py);
- AUTH_ALGORITHM, when set to anything but null or a string of white space only
  (which the services' config loader reads as unset), must be HS256, HS384, or
  HS512.

The three message strings are the shared module's, spelled identically;
tests/test_auth_rules.py pins them equal to herd_common.auth_settings on the
host, where both are importable, and tests/test_setting_rules.py holds this
module's verdict equal to every service's Settings.
"""

import warnings

import jwt
from jwt.warnings import InsecureKeyLengthWarning

ALLOWED_JWT_ALGORITHMS = ("HS256", "HS384", "HS512")

SECRET_KEY_REFUSED_MESSAGE = (
    "AUTH_SECRET_KEY is unset, blank, or still a placeholder; set it in .env, or in "
    "the config UI if a configuration was saved there, to a random value, for "
    "example the output of openssl rand -hex 32"
)

SECRET_KEY_UNUSABLE_MESSAGE = (
    "AUTH_SECRET_KEY cannot be used as an HMAC secret; set it in .env, or in the "
    "config UI if a configuration was saved there, to a random value, for example "
    "the output of openssl rand -hex 32"
)

ALGORITHM_REFUSED_MESSAGE = "AUTH_ALGORITHM must be one of HS256, HS384, HS512"


def secret_key_refused(value: object) -> bool:
    """True for a missing, non-string, blank, or placeholder secret."""
    if not isinstance(value, str):
        return True
    if not any(ch.isprintable() and not ch.isspace() for ch in value):
        return True
    stripped = value.strip()
    return stripped.startswith("<") and stripped.endswith(">")


def secret_key_unusable(value: str) -> bool:
    """True for a secret, already past secret_key_refused, that the services refuse
    as unusable: key-shaped, or one PyJWT cannot sign an HS256 token with.

    PyJWT's short-key warning is ignored for the one call, as the services ignore
    it: a short secret loads there, with a log line.
    """
    if "-----BEGIN " in value or value.strip().startswith(("ssh-", "ecdsa-sha2-")):
        return True
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InsecureKeyLengthWarning)
            jwt.encode({"sub": "x"}, value, algorithm="HS256")
    except (jwt.PyJWTError, UnicodeError):
        return True
    return False


def algorithm_refused(value: object) -> bool:
    """True for a set algorithm outside the three HMAC algorithms."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return False
    return value not in ALLOWED_JWT_ALGORITHMS


def auth_setting_errors(values: dict) -> list[str]:
    """The refusal messages for the access-token settings in `values`, if any."""
    errors = []
    secret = values.get("AUTH_SECRET_KEY")
    if secret_key_refused(secret):
        errors.append(SECRET_KEY_REFUSED_MESSAGE)
    elif secret_key_unusable(secret):
        errors.append(SECRET_KEY_UNUSABLE_MESSAGE)
    if algorithm_refused(values.get("AUTH_ALGORITHM")):
        errors.append(ALGORITHM_REFUSED_MESSAGE)
    return errors
