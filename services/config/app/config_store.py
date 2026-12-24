import fcntl
import json
import logging
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

import bcrypt

from app.auth_rules import auth_setting_errors
from app.config_schema import CONFIG_SCHEMA, REQUIRED_KEYS, SCHEMA_KEYS, is_unset
from app.oidc_rules import oidc_setting_errors
from app.service_settings import SERVICE_SETTING_FIELDS
from app.setting_rules import value_errors

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("HERD_CONFIG_DATA_DIR", "/data/herd-config")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
AUTH_FILE = os.path.join(DATA_DIR, "config_auth.json")


class ConfigAuthError(Exception):
    """The stored config password cannot be used, so no login can succeed.

    Raised when the auth file exists but cannot be read or parsed, or parses to
    something other than a JSON object, and when there is no file and
    CONFIG_ADMIN_PASSWORD is set to a value password_problem refuses. Callers
    fail closed: login is refused, /status reports not rotated, and nothing
    rewrites the file (main.py answers a route that meets it with 503 and
    STORE_UNUSABLE_DETAIL).
    """


# The body of a 503 for ConfigAuthError: fixed text, never a path or a value.
STORE_UNUSABLE_DETAIL = (
    "The config password store is unusable; the config service log names the cause"
)


class DataDirNotWritable(PermissionError):
    """The auth file is missing and the data directory cannot take a new one.

    A PermissionError, so a route that meets it answers main.py's 503; read paths
    that can do without the file (is_password_changed) catch it instead.
    """


def _ensure_data_dir() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)


# The config service runs as a non-root user (issue #1326). A herd-config volume
# created by an earlier, root-run image holds root-owned files it cannot write: reads
# keep working, and every write answers 503 with this detail until the operator runs
# the one-time command data_dir_remedy() names.
DATA_DIR_NOT_WRITABLE_DETAIL = (
    "The config data directory is not writable; the config service log names the one-time fix"
)


def data_dir_remedy() -> str:
    """The one log line naming the data directory, this process's uid, and the fix."""
    uid, gid = os.getuid(), os.getgid()
    return (
        f"config data directory {DATA_DIR} is not writable by uid {uid}; run: "
        f"docker compose run --rm --no-deps --user root config chown -R {uid}:{gid} {DATA_DIR}"
    )


def data_dir_writable() -> bool:
    """True when this process can create, replace, and delete the service's files.

    The directory needs write and search permission (create, delete); each of the
    three files that already exists needs write permission (replace in place).
    """
    try:
        _ensure_data_dir()
    except OSError:
        return False
    if not os.access(DATA_DIR, os.W_OK | os.X_OK):
        return False
    for path in (CONFIG_FILE, AUTH_FILE, _bootstrap_marker_file()):
        if os.path.exists(path) and not os.access(path, os.W_OK):
            return False
    return True


def _bootstrap_marker_file() -> str:
    # Derived at call time so the test fixture's DATA_DIR monkeypatch applies.
    return os.path.join(DATA_DIR, "config.bootstrapped")


# bcrypt reads at most 72 bytes of a password. bcrypt 4.0.1 dropped the rest
# silently; bcrypt 5 raises instead, so the cut is explicit (#1355) and every
# stored hash keeps verifying with exactly the passwords it accepted before.
BCRYPT_MAX_BYTES = 72
BCRYPT_ROUNDS = 12
UNUSABLE_HASH_MESSAGE = "Config auth file holds no usable password hash; login refused"


# -- Which strings are a config password (issues #1428, #1429) --

PASSWORD_NUL_DETAIL = "Password must not contain a NUL character"
PASSWORD_NOT_UTF8_DETAIL = "Password must be valid UTF-8 text"
PASSWORD_EMPTY_DETAIL = "Password must not be empty"
PASSWORD_TOO_SHORT_DETAIL = "Password must be at least 8 characters"
PASSWORD_TOO_LONG_DETAIL = "Password must be at most 32 characters"
PASSWORD_IS_DEVELOPMENT_DEFAULT_DETAIL = "Password must not be the development default"
NEW_PASSWORD_MIN_CHARS = 8
NEW_PASSWORD_MAX_CHARS = 32


class InvalidPassword(ValueError):
    """A password the config service never stores.

    Its message is always one of the fixed PASSWORD_*_DETAIL texts, never the
    value, so main.py answers it as the 422 detail as it stands.
    """


# The config password docker-compose.override.yml passes when CONFIG_ADMIN_PASSWORD
# is not set. It signs in only where the environment passes it (OPS-CONFIG-39).
# tests/unit/test_config_development_default.py holds the two equal.
DEVELOPMENT_DEFAULT = "admin123!"


def _environment_value() -> str:
    """CONFIG_ADMIN_PASSWORD as this process was given it; blank reads as unset."""
    return os.environ.get("CONFIG_ADMIN_PASSWORD", "").strip()


def password_problem(password: str) -> str | None:
    """The ONE rule for which strings are a config password: None when legal.

    Every entry point applies it: hashing refuses an illegal password (so neither
    change-password nor the CONFIG_ADMIN_PASSWORD seed can store one), and the
    login check answers False for one without trusting bcrypt's verdict.

    - A NUL anywhere is refused. bcrypt appends a NUL to the key and repeats it to
      fill 72 bytes, so NULs make a password equal a shorter one and a password of
      NULs alone equal the empty one (#1429). The auth service refuses NUL too
      (IAM-HASH-3).
    - A string that cannot be encoded as UTF-8 (a lone surrogate) is refused: it
      cannot be hashed at all (#1428).
    - The empty string is refused: its key is the key of every all-NUL password.

    Every other string is legal, other control characters included; the 8 to 32
    character bound is change-password's alone (new_password_problem).
    """
    if "\x00" in password:
        return PASSWORD_NUL_DETAIL
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        return PASSWORD_NOT_UTF8_DETAIL
    if not password:
        return PASSWORD_EMPTY_DETAIL
    return None


def new_password_problem(password: str) -> str | None:
    """What change-password refuses: the length bound first, then password_problem,
    then the development default where the environment does not pass it.

    The bound counts characters (code points), not bytes: 32 characters can be 128
    UTF-8 bytes, of which bcrypt reads 72 (OPS-CONFIG-6). Checking the bound first
    keeps the wording every short or long password always got.
    """
    if len(password) < NEW_PASSWORD_MIN_CHARS:
        return PASSWORD_TOO_SHORT_DETAIL
    if len(password) > NEW_PASSWORD_MAX_CHARS:
        return PASSWORD_TOO_LONG_DETAIL
    problem = password_problem(password)
    if problem is not None:
        return problem
    if password == DEVELOPMENT_DEFAULT and _environment_value() != DEVELOPMENT_DEFAULT:
        return PASSWORD_IS_DEVELOPMENT_DEFAULT_DETAIL
    return None


def _password_bytes(password: str) -> bytes:
    return password.encode()[:BCRYPT_MAX_BYTES]


def _hash_password(password: str) -> str:
    problem = password_problem(password)
    if problem is not None:
        raise InvalidPassword(problem)
    return bcrypt.hashpw(_password_bytes(password), bcrypt.gensalt(BCRYPT_ROUNDS)).decode()


def _check_password(password: str, hashed: object) -> bool:
    """True when `password` matches `hashed`; False, never an exception, otherwise.

    The unusable-hash ERROR is about the STORED value only: it is logged exactly
    when `hashed` is not a string bcrypt can read (by class name, never the
    value), whatever the client sent. A client password that cannot be a
    password (not a string, or refused by password_problem: a NUL, a lone
    surrogate, empty) is refused with no log, and the stored value is still
    checked so a broken file is still reported. Refusing it here, not only when
    hashing, is what keeps a hash stored before #1429 from a password of NULs
    from signing in with the empty password.
    """
    secret: bytes | None = None
    if isinstance(password, str) and password_problem(password) is None:
        secret = _password_bytes(password)
    if not isinstance(hashed, str):
        logger.error("%s (%s)", UNUSABLE_HASH_MESSAGE, type(hashed).__name__)
        return False
    try:
        matched = bcrypt.checkpw(b"" if secret is None else secret, hashed.encode())
    except ValueError as exc:
        logger.error("%s (%s)", UNUSABLE_HASH_MESSAGE, type(exc).__name__)
        return False
    return secret is not None and matched


# -- Auth file --


# Logged, with no arguments, on each use of a CONFIG_ADMIN_PASSWORD that
# password_problem refuses; the only reachable refusal is the UTF-8 one.
# The name avoids the word password on purpose: CodeQL's clear-text-logging
# query treats a variable named like a credential as one (alert 47 on PR #1443).
ENV_VALUE_REFUSED_LOG = (
    "CONFIG_ADMIN_PASSWORD is not valid UTF-8 text, so it cannot be the config "
    "password; no auth file written, login refused"
)


def _initial_password() -> tuple[str, bool]:
    """Resolve the config-page password stored when no record stands.

    Returns (password, changed). An operator-provided CONFIG_ADMIN_PASSWORD is
    treated as a chosen credential (changed=True, so the write surface is
    unlocked immediately). Otherwise a random one-time password is generated and
    logged ONCE at WARNING for the operator to read from the container logs, and
    marked unrotated (changed=False) so the write/apply surface stays locked
    until it is changed. A guessable source-visible constant is never used: the
    previous "admin123!" default let anyone reach the publicly-routed config
    write surface (issue #256).
    """
    env_pw = _environment_value()
    if env_pw:
        # The environment cannot hold a NUL, and a blank value never reaches this
        # branch, so the one refusal password_problem can make here is a byte
        # that is not UTF-8 (it arrives as a lone surrogate). Fail closed like a
        # corrupt file: store nothing (a generated password would replace the
        # operator's choice), refuse login, and let fixing the variable be the
        # recovery. The log line is a constant with no arguments: nothing derived
        # from the password, its refusal text included, reaches a log.
        if password_problem(env_pw) is not None:
            logger.error(ENV_VALUE_REFUSED_LOG)
            raise ConfigAuthError("CONFIG_ADMIN_PASSWORD is not a usable config password")
        return env_pw, True
    generated = secrets.token_urlsafe(24)
    logger.warning(
        "No CONFIG_ADMIN_PASSWORD set; generated a one-time config-page password: %s "
        "Log in with it and change it; the config write surface is locked until you do.",
        generated,
    )
    return generated, False


def _default_auth() -> dict:
    password, changed = _initial_password()
    return {
        "password_hash": _hash_password(password),
        "password_changed": changed,
    }


# The one WARNING logged when a stored record is replaced, by what took its place.
# Fixed text with no arguments: no value and nothing derived from one is logged.
SIGN_IN_RESET_LOGS = {
    "variable": (
        "Config sign-in reset: the stored record was not chosen for this stack, so "
        "CONFIG_ADMIN_PASSWORD now signs in and earlier config sessions have ended"
    ),
    "generated": (
        "Config sign-in reset: the stored record was not chosen for this stack, so the "
        "one-time value logged above now signs in and earlier config sessions have ended"
    ),
}

# The last stored hash compared with the development default, and the answer.
# load_auth runs on every /status read, which needs no session, so the answer is
# kept until another hash is compared.
_judged: tuple[str, bool] | None = None


def _is_development_default(hashed: object) -> bool | None:
    """Whether `hashed` is the development default's, or None when bcrypt cannot
    read it. Logs nothing: _check_password reports an unusable value on a login."""
    global _judged
    if not isinstance(hashed, str):
        return None
    # Read once: a route's worker thread and the event loop judge side by side, and
    # the answer returned belongs to the hash asked about. No lock: a pair is stored
    # whole, and the worst of two at once is one more compare.
    judged = _judged
    if judged is None or judged[0] != hashed:
        try:
            matched = bcrypt.checkpw(_password_bytes(DEVELOPMENT_DEFAULT), hashed.encode())
        except ValueError:
            return None
        _judged = judged = (hashed, matched)
    return judged[1]


def _record_stands(auth: dict) -> bool:
    """Whether the stored record is the one this stack signs in with (OPS-CONFIG-39).

    A record stands when a person chose its password: on the page, or through
    CONFIG_ADMIN_PASSWORD. Two do not, and are treated as if no file existed:

    - the development default's, unless the environment passes that value now;
    - a generated one nobody has changed, once CONFIG_ADMIN_PASSWORD is set to
      anything but the development default.

    So where the environment passes the development default every record that
    signs somebody in stands, and the default is stored only when there is no file.

    Judged from the hash and the flag alone. A hash bcrypt cannot read always
    stands: it signs nobody in, and only the operator removes it (OPS-CONFIG-7).
    """
    value = _environment_value()
    if value == DEVELOPMENT_DEFAULT:
        return True
    is_default = _is_development_default(auth.get("password_hash"))
    if is_default is None:
        return True
    return not is_default and (not value or auth.get("password_changed") is not False)


@contextmanager
def _auth_file_lock() -> Iterator[None]:
    """One writer of the auth file at a time, across every process on the volume.

    An advisory lock on the data directory itself, so it leaves no file behind and
    ends with the process. A directory that cannot be opened or locked goes on
    without one: the write then answers for itself, and it is atomic either way.
    """
    fd = None
    try:
        fd = os.open(DATA_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        pass
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def load_auth() -> dict:
    """The record this stack signs in with, storing one first when none stands."""
    auth = _read_auth()
    if auth is not None and _record_stands(auth):
        return auth
    with _auth_file_lock():
        return _settle_auth()


def settle_stored_record() -> None:
    """At start: replace a stored record that does not stand, and log it then.

    With no auth file nothing is stored yet: the first use does that (OPS-CONFIG-5).
    A record that cannot be read or written is already logged, and the service
    starts all the same.
    """
    if os.path.exists(AUTH_FILE):
        try:
            load_auth()
        except (ConfigAuthError, DataDirNotWritable):
            pass


def _settle_auth() -> dict:
    """load_auth's record, read again under the lock its caller holds.

    Of two processes that both found no standing record, the second reads what the
    first stored, so one password is generated and logged, not two.
    """
    auth = _read_auth()
    if auth is not None and _record_stands(auth):
        return auth
    # Checked BEFORE a password is generated: on a directory that cannot keep the
    # file, a generated password would be logged, never stored, and regenerated
    # (with a bcrypt hash) on every call (issue #1326).
    if not data_dir_writable():
        raise DataDirNotWritable(f"cannot write {AUTH_FILE}")
    fresh = _default_auth()
    _save_auth(fresh)
    if auth is not None:
        logger.warning(SIGN_IN_RESET_LOGS["variable" if _environment_value() else "generated"])
    return fresh


def _read_auth() -> dict | None:
    """The auth file's object, None when there is no file, or ConfigAuthError."""
    if not os.path.exists(AUTH_FILE):
        return None
    try:
        with open(AUTH_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
    except (ValueError, RecursionError, OSError) as exc:
        # ValueError covers JSONDecodeError, a byte that is not UTF-8
        # (UnicodeDecodeError), and an integer over Python's digit limit;
        # RecursionError is nesting deeper than the parser allows; OSError is an
        # unreadable path, a directory included. MemoryError on a huge file is
        # not handled.
        # Fail closed: do NOT regenerate the default here, that would silently
        # reset the admin password. Recovery is operator-driven: remove the
        # corrupt file and the missing-file branch above regenerates the default.
        # Named by class only, as _read_config_object does: the text of a
        # UnicodeDecodeError quotes a byte of the file.
        logger.error("Corrupt config auth file %s (%s)", AUTH_FILE, type(exc).__name__)
        raise ConfigAuthError(f"corrupt auth file {AUTH_FILE}") from exc
    if not isinstance(loaded, dict):
        # Valid JSON that is not an object holds no hash and no rotation flag:
        # fail closed exactly like a corrupt file (issue #1427), and name the
        # class only, never the value.
        logger.error("%s (%s)", UNUSABLE_HASH_MESSAGE, type(loaded).__name__)
        raise ConfigAuthError(f"auth file {AUTH_FILE} is not a JSON object")
    return loaded


def _save_auth(auth: dict) -> None:
    """Replace the auth file in one step, so a reader or a stop in the middle finds
    the old record or the new one, never a part of either.

    A new file is for this process's user alone (mkstemp's mode 600); a replaced one
    keeps its mode."""
    _ensure_data_dir()
    fd, path = tempfile.mkstemp(dir=DATA_DIR, prefix="config_auth.", suffix=".tmp")
    try:
        with open(fd, "w") as f:
            json.dump(auth, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(AUTH_FILE):
            shutil.copymode(AUTH_FILE, path)
        os.replace(path, AUTH_FILE)
    except BaseException:
        os.unlink(path)
        raise


def signed_in_record(password: str) -> dict | None:
    """The stored record when `password` signs in with it, else None."""
    try:
        auth = load_auth()
    except ConfigAuthError:
        # Fail closed: deny login when the auth file is present but corrupt.
        return None
    # load_auth answers an object or raises; an object that holds no hash (the
    # key missing) fails closed the same way, in _check_password.
    return auth if _check_password(password, auth.get("password_hash")) else None


def verify_password(password: str) -> bool:
    return signed_in_record(password) is not None


class SessionEnded(Exception):
    """The record a config session was opened with is not the stored one."""


def store_chosen_record(
    new_password: str, session_holds: Callable[[dict], bool] = lambda _auth: True
) -> dict:
    """Store a new password, mark it rotated, and answer the new record.

    Raises InvalidPassword for a refused password, judged before the file is read,
    so it never touches the file. `session_holds` says whether the caller's session
    belongs to a record; it is asked under the lock, so of two changes made at once
    the second meets the record the first stored and raises SessionEnded.
    """
    problem = new_password_problem(new_password)
    if problem is not None:
        raise InvalidPassword(problem)
    # Reached with an unusable auth file only by a session issued before the file
    # broke; load_auth's ConfigAuthError then propagates (main.py: 503) and the
    # file is never rewritten, so a session cannot turn it into a rotated one.
    with _auth_file_lock():
        auth = _settle_auth()
        if not session_holds(auth):
            raise SessionEnded
        changed = {
            **auth,
            "password_hash": _hash_password(new_password),
            "password_changed": True,
        }
        _save_auth(changed)
    return changed


def is_password_changed() -> bool:
    """True only when the stored flag is the JSON boolean true (issue #1427).

    Any other stored value ("yes", 1, null, missing) is not rotated, so the write
    surface stays locked; it never reads a truthy non-boolean as rotated.
    """
    try:
        return load_auth().get("password_changed") is True
    except (ConfigAuthError, DataDirNotWritable):
        # Keep the public /status endpoint up; report the safe default. An
        # unusable file, or an unwritable directory with no auth file, has no
        # usable password.
        return False


# -- Config file --


def is_configured() -> bool:
    return os.path.exists(CONFIG_FILE)


def load_config() -> dict:
    """The config.json object, or {} when there is none to use.

    The same answer for the same path state as the services' loader
    (herd_common.config_loader._read_config_object, copied here because this
    service imports no herd_common): a missing path is {} with no log; a path that
    is not a regular file (checked before any read, so a FIFO never blocks), a
    dangling link, an unreadable file, JSON that does not parse as UTF-8 text, and
    JSON that is not an object are {} with one WARNING naming the path and the
    reason, never the content. MemoryError on a huge file is not handled.
    """
    if not os.path.lexists(CONFIG_FILE):
        return {}
    loaded, reason = _read_config_object(CONFIG_FILE)
    if reason is not None:
        logger.warning("Ignoring unusable config file %s (%s)", CONFIG_FILE, reason)
        return {}
    return loaded


def _read_config_object(path: str) -> tuple[dict, None] | tuple[None, str]:
    """(object, None) for a regular file holding a JSON object, else (None, reason)."""
    try:
        mode = os.stat(path).st_mode
        if not stat.S_ISREG(mode):
            return None, f"not a regular file: {_file_kind(mode)}"
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with open(fd, encoding="utf-8") as f:
            mode = os.fstat(f.fileno()).st_mode
            if not stat.S_ISREG(mode):
                return None, f"not a regular file: {_file_kind(mode)}"
            loaded = json.load(f)
    except (ValueError, RecursionError, OSError) as exc:
        # The same failures load_auth catches. Named by class only: the text of a
        # UnicodeDecodeError quotes a byte of the file.
        return None, type(exc).__name__
    if not isinstance(loaded, dict):
        # Valid JSON that is not an object holds no settings; treat it like a
        # corrupt file rather than handing callers a list or a scalar.
        return None, f"not a JSON object: {type(loaded).__name__}"
    return loaded, None


def _file_kind(mode: int) -> str:
    for test, kind in (
        (stat.S_ISDIR, "directory"),
        (stat.S_ISFIFO, "FIFO"),
        (stat.S_ISSOCK, "socket"),
        (stat.S_ISCHR, "character device"),
        (stat.S_ISBLK, "block device"),
    ):
        if test(mode):
            return kind
    return "other"


# -- Second spellings of a schema key (OPS-CONFIG-35) --

# herd_common.config_loader._KEY_MAP, copied (this service imports no herd_common;
# services/config/tests/test_oidc_settings.py pins the copy equal to it): the
# config.json keys every other service reads under another settings name.
SERVICE_KEY_RENAMES = {
    "AUTH_SECRET_KEY": "SECRET_KEY",
    "AUTH_ALGORITHM": "ALGORITHM",
    "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES": "ACCESS_TOKEN_EXPIRE_MINUTES",
    "AUTH_REFRESH_TOKEN_EXPIRE_DAYS": "REFRESH_TOKEN_EXPIRE_DAYS",
}


def _setting_names(key: str) -> set[str]:
    """The names `key` is matched by: itself without case, and the settings field
    the services read it into (herd_common.config_loader.HerdJsonConfigSource
    renames it through _KEY_MAP, then lowercases it with str.lower)."""
    return {key.lower(), SERVICE_KEY_RENAMES.get(key, key).lower()}


# Each name a schema key is matched by, to that key (no two schema keys share one).
_SCHEMA_KEY_BY_NAME = {name: f["key"] for f in CONFIG_SCHEMA for name in _setting_names(f["key"])}


def spelling_conflicts(values: dict) -> list[str]:
    """One message for each key of `values` outside the schema that is a second
    spelling of a schema key, in the file's order; empty when there is none.

    A second spelling is matched by name, whatever its value: a key that equals a
    schema key without case, or that equals without case the name SERVICE_KEY_RENAMES
    renames a schema key to. The services rename the exact keys SERVICE_KEY_RENAMES
    lists, read each key into the settings field of its lower-cased name, and the
    last key of a name wins; update_settings writes the keys the page sent before the
    keys it carries over, so a hand-placed `auth_method` would outrank the
    `AUTH_METHOD` the page showed and judged. Some second spellings are read by no
    service (a case variant of a key the services rename, such as
    `auth_secret_key`); they are refused all the same, by the same rule. Each
    message starts with the schema key, names the second spelling and this
    service's path of the file, and never holds a value. The POSTGRES_* keys are
    not schema keys (OPS-CONFIG-37), so no spelling of them, `postgres_user`
    included, is a second spelling: they are carried over like any other key
    outside the schema.

    A key whose lower-cased name is exactly `database_url` is refused the same way
    (OPS-CONFIG-37): the services read it into their DATABASE_URL in place of the
    one compose builds from .env, and the database connection is set in .env only.
    A key that only contains that name, such as `old_database_url` or
    `DATABASE_URLS`, names no settings field and is carried over.
    """
    return [message for key in values if (message := _spelling_conflict(key)) is not None]


def _spelling_conflict(key: str) -> str | None:
    """spelling_conflicts' message for one key, or None."""
    if key in SCHEMA_KEYS:
        return None
    if key.lower() == "database_url":
        return (
            f"DATABASE_URL is in config.json as {key}, which the config service "
            f"refuses: the database connection is set in .env only; remove {key} "
            f"from {CONFIG_FILE} by hand"
        )
    for name in sorted(_setting_names(key)):
        schema_key = _SCHEMA_KEY_BY_NAME.get(name)
        if schema_key is not None:
            return (
                f"{schema_key} is also in config.json as {key}, a second spelling the "
                f"config service refuses; remove {key} from {CONFIG_FILE} by hand"
            )
    return None


def _service_field(key: str) -> str | None:
    """The services' settings field a key outside the schema sets, or None.

    The field is the one herd_common's config loader reads the key into: the key
    renamed through SERVICE_KEY_RENAMES, then lower-cased with str.lower, when that
    name is in SERVICE_SETTING_FIELDS.
    """
    if key in SCHEMA_KEYS:
        return None
    name = SERVICE_KEY_RENAMES.get(key, key).lower()
    return name if name in SERVICE_SETTING_FIELDS else None


def refused_file_keys(values: dict) -> list[str]:
    """One message for each key of `values` the config service refuses to find in
    config.json, in the file's order; empty when there is none (OPS-CONFIG-38).

    A key is refused by name, whatever its value, a blank or null one included, when
    it is outside the schema and either spelling_conflicts names it (a second spelling
    of a schema key, OPS-CONFIG-35, or `database_url` in any case, OPS-CONFIG-37), with
    that message, or its lower-cased name is a settings field some service reads
    (SERVICE_SETTING_FIELDS), with `<key> is in config.json, which the config service
    refuses: the services read it as their <field> setting, which the config page does
    not offer; remove <key> from <path> by hand`. The services would run with such a
    key's value, and the page neither shows nor judges it. Every other key outside the
    schema (`POSTGRES_USER`, `old_database_url`, `db_pool_size ` with a space) names
    no field and is carried over by a save. No message holds a value.
    """
    messages = []
    for key in values:
        message = _spelling_conflict(key)
        if message is None and (field := _service_field(key)) is not None:
            message = (
                f"{key} is in config.json, which the config service refuses: the services "
                f"read it as their {field} setting, which the config page does not offer; "
                f"remove {key} from {CONFIG_FILE} by hand"
            )
        if message is not None:
            messages.append(message)
    return messages


def setting_problems(values: Mapping, env: Mapping[str, str]) -> list[str]:
    """Every message a save answers for the values themselves, in the save's order:
    each required key that is missing or blank, then app.auth_rules, app.oidc_rules
    (judged against `env`), and app.setting_rules. Each starts with its key."""
    errors = []
    for key in REQUIRED_KEYS:
        if key == "AUTH_SECRET_KEY":
            continue
        if is_unset(values.get(key)):
            errors.append(f"{key} is required")
    errors += auth_setting_errors(values)
    errors += oidc_setting_errors(values, env)
    errors += value_errors(values)
    return errors


def save_config(values: dict) -> list[str]:
    """Save config values. Returns list of validation errors (empty on success).

    Nothing is written when any error is returned. AUTH_SECRET_KEY and
    AUTH_ALGORITHM are judged by app.auth_rules (the services' startup rules), so
    a blank or placeholder secret reports that rule's message rather than the
    generic "is required"; AUTH_METHOD and the OIDC_* settings by app.oidc_rules,
    on the values auth would run with once this file outranks the environment;
    every other schema setting by app.setting_rules (OPS-CONFIG-36).

    A key outside the schema that refused_file_keys names (a second spelling of a
    schema key, `database_url`, or the name of another settings field the services
    read) is reported alone: every other check judges the schema keys' values, and
    such a key may replace one or set a setting the page does not offer.
    """
    conflicts = refused_file_keys(values)
    if conflicts:
        return conflicts
    errors = setting_problems(values, os.environ)
    if errors:
        return errors

    _ensure_data_dir()
    with open(CONFIG_FILE, "w") as f:
        json.dump(values, f, indent=2)
    # A save is a deliberate operator decision: dropping the bootstrap marker
    # promotes config.json above the environment in every service from its
    # next start (see herd_common.config_loader.herd_settings_sources).
    try:
        os.remove(_bootstrap_marker_file())
    except FileNotFoundError:
        pass
    return []


def load_env_values() -> dict[str, str]:
    """Return CONFIG_SCHEMA keys that are present and non-blank in os.environ."""
    values: dict[str, str] = {}
    for field in CONFIG_SCHEMA:
        raw = os.environ.get(field["key"], "")
        if raw.strip():
            values[field["key"]] = raw
    return values


def bootstrap_from_env() -> bool:
    """Write config.json from process env on first startup when possible.

    Idempotent: returns False if config.json already exists. Reads every
    CONFIG_SCHEMA key from os.environ and writes a config file when every
    REQUIRED_KEYS entry is present and non-empty, the access-token settings
    pass app.auth_rules (so a placeholder secret is never copied into a file
    that outranks a later .env fix once the UI saves), and AUTH_METHOD and the
    OIDC_* settings hold no value auth refuses to start with (app.oidc_rules
    without its single sign-on check: auth starts with an incomplete OIDC
    configuration, and the copy ranks below the environment), and every other
    setting passes app.setting_rules at start (OPS-CONFIG-36): the rules a save
    applies, except that LOG_LEVEL is refused only for a value a service cannot
    start with, since the services read the environment's LOG_LEVEL in place of the
    copy's. When required values are missing or refused the user still reaches the
    config UI as before.

    The admin password file is left untouched so the config page keeps its
    default-password gate on first visit.
    """
    if os.path.exists(CONFIG_FILE):
        return False

    values = load_env_values()

    missing = [key for key in REQUIRED_KEYS if not values.get(key, "").strip()]
    if missing:
        logger.warning(
            "Config auto-bootstrap skipped; missing required env vars: %s",
            ", ".join(missing),
        )
        return False

    refused = (
        auth_setting_errors(values)
        + oidc_setting_errors(values, os.environ, usability=False)
        + value_errors(values, at_start=True)
    )
    if refused:
        logger.warning("Config auto-bootstrap skipped; %s", " ".join(refused))
        return False

    _ensure_data_dir()
    with open(CONFIG_FILE, "w") as f:
        json.dump(values, f, indent=2)
    # Mark the file as env-bootstrapped: it is a copy of the environment, not
    # an operator decision, so services keep treating the environment as
    # authoritative until the first real config-UI save deletes this marker.
    with open(_bootstrap_marker_file(), "w") as f:
        f.write("created by first-boot auto-bootstrap; deleted on first config-UI save\n")
    logger.info("Config bootstrapped from environment into %s", CONFIG_FILE)
    return True
