"""Create or complete the stack's `.env`: the script behind `make init` (issue #1310).

Run as `python3 -I scripts/init_env.py --env-file .env --example .env.example`.
Standard library only, Python 3.9 or newer, so a fresh clone needs no `uv sync`
first. Both paths are required: called without them it exits 2 (usage) and touches
no file, so no default can ever point a test or a stray call at a live `.env`.

What it does:

- When the env file does not exist, it starts from the example file's bytes and
  writes the result as a NEW file with mode 0600. It never replaces a file that
  appears while it runs (it links the finished file into place, which fails if a
  file is there; where the file system has no hard links it creates the file with
  O_EXCL instead, which fails on any file or link that appeared).
- It then fills values, per ENTRIES. Whether a value is set is judged by what Docker
  Compose reads from the line (below), never by another parser: a value is UNSET
  when compose reads it as empty, or as a placeholder (trimmed, it starts with `<`
  and ends with `>`, the rule `herd_common.auth_settings` refuses AUTH_SECRET_KEY
  by and the shape of every `.env.example` placeholder). Anything else compose reads,
  white space inside quotes and invisible characters included, is set and kept. A
  placeholder is always filled. An empty or missing value is filled by the entry's
  `fill_blank` rule:
  - `always`: the values `docker-compose.yml` interpolates with no default
    (POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, AUTH_SECRET_KEY,
    INTERNAL_API_TOKEN). Empty, the stack does not start, so filling one can break
    nothing that worked. A missing line is appended at the end of the file.
  - `new_file`: SECRETS_KEK, which only `make prod` requires. In a `.env` this run
    creates it is generated. In an existing one an empty value is left alone and a
    note is printed: `make up` then runs the secrets service on the dev-only key in
    docker-compose.override.yml, which wraps key version 1 on the first start, and a
    secrets service started on a different key with no SECRETS_KEK_PREVIOUS refuses
    to start (a KekError) on any volume that has run it once, stored secrets or not.
  - `never`: the superadmin seed (SUPERADMIN_EMAIL, SUPERADMIN_USERNAME,
    SUPERADMIN_PASSWORD). Empty is a documented choice (a stack whose superadmin
    exists), so only the template's placeholders are filled; while any of the three
    is still unset after the run, a note says the first start creates no superadmin.
- When compose's reading cannot be known from the file, the line is left alone and
  a note names the key (never its value): a value that refers to another variable
  (`${NAME}` or `$NAME` in an unquoted or double-quoted value) and holds nothing but
  references, and a key with no separator, which compose fills from the environment.
- A value that is set is never changed, and nothing else in the file is either:
  comments, order, unknown keys, quoting, `export` prefixes, inline comments, a
  leading byte order mark, CRLF and CR line ends, and a missing final line end all
  stay byte for byte. Only the value part of a filled line changes (inside its
  quotes when it is quoted); appended lines take the file's own line end, and one is
  added before them when the last line had none.
- When nothing needs filling it writes nothing (the file's mode and modification
  time stay as they were), so a second run changes nothing.

Lines are read the way compose reads them (each rule checked against real
`docker compose config` by tests/unit/test_make_init.py): `KEY=value` or
`KEY: value`, with optional leading white space and an `export ` prefix, and a UTF-8
byte order mark before the first line ignored; the LAST line naming a key is the
one that counts, so it is the one judged and filled; `#` lines are comments; an
unquoted value starts after the separator's white space (spaces and tabs) and ends
at the first space followed by `#` (an inline comment), with trailing white space
dropped, so `KEY= #x` holds `#x`; a quoted value runs to its closing quote (a
backslash escapes the next character in either kind of quote), across lines if need
be, and the lines inside it are not read as keys. Bytes that are not UTF-8 are kept
as they were.

Generated values come from the `secrets` module (the OS CSPRNG) and use only
`A-Z a-z 0-9 _ -` plus the base64 pad `=` at the end of SECRETS_KEK, so none needs
quoting in `.env`, in compose interpolation, or in the database URL compose builds
from POSTGRES_USER and POSTGRES_PASSWORD. Formats, each what its consumer checks:

- POSTGRES_PASSWORD, AUTH_SECRET_KEY, INTERNAL_API_TOKEN: 32 random bytes as 64 hex
  digits (`openssl rand -hex 32`, the form the docs give; AUTH_SECRET_KEY must be
  at least 32 bytes long);
- SECRETS_KEK: 32 random bytes in standard base64 (44 characters), the form the
  secrets service decodes; a draw whose encoding holds `+` or `/` is drawn again
  (about three in four are), which leaves about 254 bits of the 256;
- SUPERADMIN_PASSWORD: 18 random bytes in URL-safe base64 (24 characters, inside
  the registration rule of 8 to 72);
- POSTGRES_USER and POSTGRES_DB: `herd`; SUPERADMIN_USERNAME: `admin`;
  SUPERADMIN_EMAIL: `admin@localhost` (a dotless domain the superadmin seed
  accepts). These are not secrets, and the run prints them as `NAME=value`.

Output: standard output names each key it set. It prints no generated secret except
a SUPERADMIN_PASSWORD it generated, once, with the email to sign in with, because
nobody could sign in otherwise; a later run finds it set and prints nothing about
it. When the run wrote the file and git, asked in the file's directory, does not
ignore it, a WARNING line says so (git missing or no repository: no line); the
script never creates or edits an ignore file. Errors go to standard error and name
only paths and the system's reason, never file data. No value is ever passed on a
command line. The exit status is 0 when the run ended normally (whether or not it
changed the file), 1 on an error (an existing `.env` is unchanged then, and every file
the run created is removed but one the system refuses to remove, which it names), 2
on a usage error, and 128 plus the signal number when SIGINT, SIGTERM, SIGHUP, or
SIGQUIT stopped it (a SIGQUIT ends the run like the other three, with status 131 and
no core dump, which this script has no use for; see Signals, below). A file the run
could not remove, on any path, is named on standard error once the run is over, one
line each: `make init: could not remove <path>: <reason>; delete it, it holds
credentials`; it does not change the status, so a run that ended normally with such a
line exits 0, and the line is the only sign.

The file is replaced, not rewritten in place, so a failure part way (a full disk)
leaves the old file whole; the replacement keeps the old file's mode, all of its
permission bits, but belongs to the user who ran `make init`. A symbolic link is
followed and its target replaced. The new content is first written to a temporary
file `.env.init-<random>` in the same directory, mode 0600 while it is written and
the final mode (0600, or the old file's) once it is (a write would clear set-ID
bits set before it). Where the file system has no hard links, the new `.env` is
created with O_EXCL and written in place.

Signals. SIGINT, SIGTERM, SIGHUP, and SIGQUIT, the stop signals, each stop the run,
except one the script was started with ignored: that one stays ignored, as GNU make
keeps it (a command a shell without job control runs with `&` starts with SIGINT and
SIGQUIT ignored, and `nohup` ignores SIGHUP), stops nothing, removes nothing, and the
run ends as it would have without it. One the script was started with blocked stays
blocked: the script ends with the signal mask it started with. The design:

- `_OWNED` is the set of files the run would remove if it stopped now. The script
  holds (blocks) the stop signals from just before it creates a file until the file's
  path is in the set, so a signal sent in between waits and is acted on once the path
  is there. A path leaves the set once its file is no longer the run's to remove: the
  temporary file once `os.replace` has made it the `.env`, or once it is unlinked
  after the new `.env` was linked into place or written; the `.env` created with
  O_EXCL once it is written, synced, and closed. A `.env` that is whole therefore
  stays, whatever stop signal arrives after that.
- One handler, `_stop`, for every stop signal the script handles. Its first statement
  switches every stop signal whose handler is `_stop` to `_nothing`, a Python function
  that does nothing; it then unlinks every path in the set and raises `Interrupted`,
  which ends the run with 128 plus that signal's number. A second stop signal,
  already pending or new, therefore cannot interrupt the removal. One that lands while
  the handlers are still being switched, before its own is, runs `_stop` in place of
  the first, and the run ends with that signal's status. Otherwise the status is that
  of the first stop signal acted on: when several are pending at once (sent while
  they are held), CPython runs their handlers in signal-number order, so the
  lowest-numbered one is acted on (SIGHUP 129, SIGINT 130, SIGQUIT 131, SIGTERM 143)
  and the others run `_nothing`. Such a run prints `make init: interrupted` on
  standard error, once, never a traceback, and never exits with 1. Before `main`
  installs `_stop` (while it reads its arguments) a stop signal acts as the script
  found it; no file exists then. `main` holds the stop signals while it installs
  `_stop`, so it knows every handler it replaced before `_stop` can run.
- An error removes every path in the set before the script exits with 1; a stop
  signal that lands during that removal removes the rest and ends the run with its
  own status, after the error's message. Once the run has ended, normally or on an
  error, `main` switches the stop signals to `_nothing`, and from then on a stop
  signal does nothing. One that lands before that switch, after the run's files are
  settled, ends the run with its status and `make init: interrupted`, after any
  output of the run, and removes nothing, so a `.env` the run completed stays whole.
  Last, the script names any file it could not remove and puts back every handler it
  found.

Where Python has signal masks (every Unix), what can still leave the temporary file
behind, or, where the file system has no hard links, an empty or partly written
`.env`, is exactly: SIGKILL, a crash of the machine or of the interpreter, a signal
the script neither handles nor ignores whose default action ends the process (SIGUSR1
and SIGALRM are two), and a file the system refuses to remove, which the script names
on standard error. A temporary file left behind holds a complete or partial copy of
the new file, credentials included, and is safe to delete. Python has
`signal.pthread_sigmask` on every Unix and not on Windows; without it there is no
hold, and a stop signal that arrives between a file's creation and its entry in the
set leaves that file.

CONFIG_ADMIN_PASSWORD, the only other value the dev override supplies a default for,
is deliberately not filled (NOT_FILLED). tests/unit/test_make_init.py reads
docker-compose.yml (`${NAME}`, `${NAME:?...}`, `${NAME?...}`, and `$NAME`, and the
references in an environment entry a service's Settings requires), the dev override,
the config service's REQUIRED_KEYS, and `.env.example`, and fails while a value they
require has neither an entry here nor a NOT_FILLED line; it reads nothing else.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

PREFIX = "make init:"
# The signals the run stops on (each only when the script was not started with it
# ignored) and that `_hold_signals` holds.
STOP_SIGNALS = tuple(
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT")
    if hasattr(signal, name)
)
NEW_FILE_MODE = 0o600
TEMP_PREFIX = ".env.init-"
BOM = "﻿"


def _hex_32() -> str:
    return secrets.token_hex(32)


def _b64_32_alnum() -> str:
    while True:
        encoded = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        if encoded[:-1].isalnum():
            return encoded


def _urlsafe_18() -> str:
    return secrets.token_urlsafe(18)


def _fixed(text: str) -> Callable[[], str]:
    return lambda: text


@dataclass(frozen=True)
class Entry:
    """One value make init may fill: its `.env` name, how a new value is made,
    when an empty or missing one is filled (`always`, `new_file`, `never`), and
    whether the value is random (named only) or fixed (printed)."""

    name: str
    make: Callable[[], str]
    fill_blank: str
    random: bool


ENTRIES = (
    Entry("POSTGRES_USER", _fixed("herd"), "always", random=False),
    Entry("POSTGRES_PASSWORD", _hex_32, "always", random=True),
    Entry("POSTGRES_DB", _fixed("herd"), "always", random=False),
    Entry("AUTH_SECRET_KEY", _hex_32, "always", random=True),
    Entry("INTERNAL_API_TOKEN", _hex_32, "always", random=True),
    Entry("SECRETS_KEK", _b64_32_alnum, "new_file", random=True),
    Entry("SUPERADMIN_EMAIL", _fixed("admin@localhost"), "never", random=False),
    Entry("SUPERADMIN_USERNAME", _fixed("admin"), "never", random=False),
    Entry("SUPERADMIN_PASSWORD", _urlsafe_18, "never", random=True),
)

# The one entry whose generated value is printed, and the one it is printed with.
SIGN_IN_ENTRY = "SUPERADMIN_PASSWORD"
SIGN_IN_EMAIL = "SUPERADMIN_EMAIL"
SEED_NAMES = tuple(e.name for e in ENTRIES if e.fill_blank == "never")

# Values the dev override gives a default to that make init leaves alone, and why.
NOT_FILLED = {
    "CONFIG_ADMIN_PASSWORD": (
        "optional: blank, `make prod` generates a config-page password and logs it "
        "once, and `make up` uses the dev default"
    ),
}

_KEY = r"^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*"
_ASSIGNMENT = re.compile(_KEY + r"[=:]")
_BARE_KEY = re.compile(_KEY + r"$")
_REFERENCE = re.compile(r"\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*")

FROM_ANOTHER_VARIABLE = "its value refers to another variable, which make init cannot read"
FROM_THE_ENVIRONMENT = "it has no `=`, so compose takes its value from the environment"


class InitError(Exception):
    """A failure reported on standard error; the text names paths and reasons only."""


class Interrupted(BaseException):
    """One of STOP_SIGNALS, raised by `_stop` once it has removed the run's files."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@dataclass
class Line:
    body: str
    end: str


@dataclass
class Slot:
    """Where a key's value sits in a line: `body[start:stop]` is replaced when it is
    filled, `text` is the value as compose reads it, and `doubt` says why compose's
    reading cannot be known (the line is then never filled). `start` is -1 for a
    quoted value that runs over several lines (set, never filled)."""

    index: int
    start: int
    stop: int
    text: str
    doubt: Optional[str] = None


def is_unset(text: str) -> bool:
    return text == "" or is_placeholder(text)


def is_placeholder(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("<") and stripped.endswith(">")


def split_lines(text: str) -> List[Line]:
    lines = []
    for raw in re.findall(r"[^\n]*\n|[^\n]+$", text):
        if raw.endswith("\r\n"):
            lines.append(Line(raw[:-2], "\r\n"))
        elif raw.endswith("\n"):
            lines.append(Line(raw[:-1], "\n"))
        elif raw.endswith("\r"):
            lines.append(Line(raw[:-1], "\r"))
        else:
            lines.append(Line(raw, ""))
    return lines


def _closing_quote(text: str, quote: str, start: int) -> int:
    """Index of the quote that closes a value opened before `start`, or -1. In
    either kind of quote a backslash escapes the next character, as compose reads
    it (`'a\\'b'` is one value)."""
    index = start
    while index < len(text):
        ch = text[index]
        if ch == "\\":
            index += 2
            continue
        if ch == quote:
            return index
        index += 1
    return -1


def _reference_doubt(text: str) -> Optional[str]:
    """Why compose's reading of an interpolated value cannot be known, or None: a
    value holding a reference and nothing else that is set (`$$` is a literal `$`)."""
    escaped = text.replace("$$", "\0")
    if not _REFERENCE.search(escaped):
        return None
    rest = _REFERENCE.sub("", escaped).replace("\0", "$")
    return FROM_ANOTHER_VARIABLE if is_unset(rest) else None


def find_slots(lines: List[Line]) -> Dict[str, Slot]:
    """The slot of the LAST line naming each key."""
    slots: Dict[str, Slot] = {}
    open_quote = ""
    for index, line in enumerate(lines):
        body = line.body
        if open_quote:
            if _closing_quote(body, open_quote, 0) >= 0:
                open_quote = ""
            continue
        # A byte order mark before the first line is not part of it (re's `^` does
        # not match at a `pos` past 0, so the line is matched without it).
        skip = 1 if index == 0 and body.startswith(BOM) else 0
        match = _ASSIGNMENT.match(body[skip:])
        if not match:
            bare = _BARE_KEY.match(body[skip:])
            if bare:
                slots[bare.group("name")] = Slot(index, -1, -1, "", FROM_THE_ENVIRONMENT)
            continue
        name = match.group("name")
        after = skip + match.end()
        rest = body[after:]
        start = after + len(rest) - len(rest.lstrip(" \t"))
        first = body[start : start + 1]
        if first in ("'", '"'):
            close = _closing_quote(body, first, start + 1)
            if close < 0:
                open_quote = first
                slots[name] = Slot(index, -1, -1, "multi-line")
                continue
            content = body[start + 1 : close]
            doubt = _reference_doubt(content) if first == '"' else None
            slots[name] = Slot(index, start + 1, close, content, doubt)
            continue
        cut = body.find(" #", start)
        value = body[start : cut if cut >= 0 else len(body)].rstrip(" \t")
        slots[name] = Slot(index, start, start + len(value), value, _reference_doubt(value))
    return slots


@dataclass
class Plan:
    text: str
    filled: List[Entry]
    values: Dict[str, str]
    kek_left_blank: bool
    doubts: List[str]
    seed_unset: bool


def plan(text: str, *, created: bool) -> Plan:
    """The new text of the file and what was filled; `values` holds each filled
    entry's new value (the caller prints only what the rules above allow)."""
    lines = split_lines(text)
    slots = find_slots(lines)
    filled: List[Entry] = []
    values: Dict[str, str] = {}
    appended: List[str] = []
    doubts: List[str] = []
    kek_left_blank = False
    seed_unset = False
    for entry in ENTRIES:
        slot = slots.get(entry.name)
        if slot is not None and slot.doubt:
            doubts.append(f"{entry.name}: {slot.doubt}")
            continue
        if slot is not None and slot.start < 0:
            continue
        current = slot.text if slot is not None else ""
        if not is_unset(current):
            continue
        fill = (
            is_placeholder(current)
            or entry.fill_blank == "always"
            or (entry.fill_blank == "new_file" and created)
        )
        if not fill:
            if entry.fill_blank == "new_file":
                kek_left_blank = True
            else:
                seed_unset = True
            continue
        fresh = entry.make()
        values[entry.name] = fresh
        filled.append(entry)
        if slot is None:
            appended.append(f"{entry.name}={fresh}")
            continue
        line = lines[slot.index]
        line.body = line.body[: slot.start] + fresh + line.body[slot.stop :]
    if appended:
        end = next((line.end for line in lines if line.end), "\n")
        if lines and not lines[-1].end:
            lines[-1].end = end
        lines.extend(Line(body, end) for body in appended)
    new_text = "".join(line.body + line.end for line in lines)
    return Plan(new_text, filled, values, kek_left_blank, doubts, seed_unset)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", errors="surrogateescape")
    except OSError as exc:
        raise InitError(f"cannot read {path}: {exc.strerror or exc}") from None


# The files this run has created and would remove if it stopped now: a path is added
# while the stop signals are held, right after its file is created, and discarded once
# the file is no longer the run's to remove (see the module docstring, "Signals").
_OWNED: set = set()


def _hold_signals() -> Optional[set]:
    """Block STOP_SIGNALS and return the mask to restore with `_release` (None where the
    platform has no signal masks). Held, a signal sent between a file's creation and
    its entry in `_OWNED` waits, and `_release` acts on it once the entry is made. A
    handler already due when this is called raises here, before anything exists, with
    the mask as it was."""
    if not hasattr(signal, "pthread_sigmask"):
        return None
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    except BaseException:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        raise
    return previous


def _release(previous: Optional[set]) -> None:
    """Restore the mask `_hold_signals` returned; a held signal is acted on here."""
    if previous is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


# The files `_remove_owned` could not remove, each with the system's reason, which
# `main` names on standard error once the run is over. Keyed by path, so a file the
# signal handler tries again after an interrupted removal is named once.
_UNREMOVED: Dict[str, str] = {}


def _remove_owned() -> None:
    """Remove every file in `_OWNED` and empty it. A file already gone is passed over;
    one the system refuses to remove is recorded in `_UNREMOVED` and the rest are still
    removed. It prints nothing: it can run inside `_stop`, and a handler that writes to
    standard error while the code it interrupted is writing there raises an error."""
    for path in list(_OWNED):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _UNREMOVED[path] = exc.strerror or type(exc).__name__
    _OWNED.clear()


def _write_temp(directory: Path, data: bytes, mode: int) -> str:
    """Write `data` to a new temporary file in `directory`; the file is in `_OWNED`
    from its creation on, and stays there for the caller to discard."""
    held = _hold_signals()
    try:
        try:
            fd, temp = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=directory)
        except OSError as exc:
            raise InitError(
                f"cannot write in {directory}: {exc.strerror or exc}; nothing was changed"
            ) from None
        _OWNED.add(temp)
        try:
            with os.fdopen(fd, "wb") as handle:
                _release(held)
                handle.write(data)
                handle.flush()
                # After the write: a write clears the set-user-ID and set-group-ID bits.
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
        except OSError as exc:
            raise InitError(
                f"cannot write in {directory}: {exc.strerror or exc}; nothing was changed"
            ) from None
    finally:
        _release(held)
    return temp


def _appeared(target: Path) -> InitError:
    return InitError(f"{target} appeared while make init ran; nothing was written, run it again")


def _create(target: Path, data: bytes) -> None:
    """Write `data` as a new file at `target`, mode 0600, never over a file."""
    temp = _write_temp(target.parent, data, NEW_FILE_MODE)
    try:
        os.link(temp, target)
    except FileExistsError:
        raise _appeared(target) from None
    except OSError:
        # No hard links here (some shared or network file systems): create it
        # exclusively instead.
        _create_exclusive(target, data)
    # `target` is whole (linked into place, or written, synced, and closed, and out of
    # `_OWNED`), so the temporary file is all the run still owns.
    _remove_owned()


def _create_exclusive(target: Path, data: bytes) -> None:
    """Create `target` with O_EXCL and write `data` to it. The file is in `_OWNED` from
    its creation until it is written, synced, and closed, so an error or a stop signal
    before then removes it, and no empty or partial `.env` stays."""
    held = _hold_signals()
    try:
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, NEW_FILE_MODE)
        except FileExistsError:
            raise _appeared(target) from None
        except OSError as exc:
            raise InitError(f"cannot create {target}: {exc.strerror or exc}") from None
        _OWNED.add(str(target))
        try:
            with os.fdopen(fd, "wb") as handle:
                _release(held)
                os.fchmod(handle.fileno(), NEW_FILE_MODE)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise InitError(f"cannot write {target}: {exc.strerror or exc}") from None
        _OWNED.discard(str(target))
    finally:
        _release(held)


def _replace(target: Path, data: bytes, mode: int) -> None:
    temp = _write_temp(target.parent, data, mode)
    try:
        os.replace(temp, target)
    except OSError as exc:
        raise InitError(f"cannot replace {target}: {exc.strerror or exc}") from None
    # The temporary name is gone: it is `target` now.
    _OWNED.discard(temp)


def _git_would_stage(path: Path) -> bool:
    """Whether git, asked in the file's directory, reports `path` as not ignored.
    False when git is missing, the directory is not in a repository, or git fails."""
    try:
        answer = subprocess.run(
            ["git", "-C", str(path.parent), "check-ignore", "-q", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return answer.returncode == 1


def run(env_file: Path, example: Path, out) -> int:
    target = Path(os.path.realpath(env_file))
    created = not os.path.lexists(target)
    if created:
        if not example.is_file():
            raise InitError(f"{example} not found; {env_file} was not created")
        text = _read(example)
    else:
        if not target.is_file():
            raise InitError(f"{env_file} is not a regular file")
        text = _read(target)

    result = plan(text, created=created)
    data = result.text.encode("utf-8", errors="surrogateescape")
    if created:
        _create(target, data)
        print(f"{PREFIX} created {env_file} from {example}, mode 0600", file=out)
    elif result.filled:
        _replace(target, data, os.stat(target).st_mode & 0o7777)

    for entry in result.filled:
        if entry.random:
            print(f"{PREFIX} generated {entry.name}", file=out)
        else:
            print(f"{PREFIX} set {entry.name}={result.values[entry.name]}", file=out)
    if not created and not result.filled:
        print(
            f"{PREFIX} {env_file} already holds every value make init fills; nothing changed",
            file=out,
        )
    for doubt in result.doubts:
        print(f"{PREFIX} left {doubt}; check it by hand", file=out)
    if result.kek_left_blank:
        print(
            f"{PREFIX} note: SECRETS_KEK is not set in {env_file}. `make up` runs the "
            "secrets service on the dev-only key in docker-compose.override.yml, and "
            "`make prod` will not start it without a key. make init fills it only in a "
            ".env it creates: on a volume that has run the stack, the secrets service "
            "will not start on a new key unless the key it ran with is in "
            "SECRETS_KEK_PREVIOUS for that first start (docs/OPERATIONS.md, "
            '"Secrets-service key rotation"; the dev key is the SECRETS_KEK default in '
            "docker-compose.override.yml).",
            file=out,
        )
    if result.seed_unset:
        print(
            f"{PREFIX} note: the superadmin seed (SUPERADMIN_EMAIL, SUPERADMIN_USERNAME, "
            f"SUPERADMIN_PASSWORD) is not complete in {env_file}, so a first start creates "
            "no superadmin. If the stack has none yet, set all three before its first "
            "start (FRESH_SETUP.md, step 2); if it has one, nothing is needed.",
            file=out,
        )
    if any(entry.name == SIGN_IN_ENTRY for entry in result.filled):
        _print_sign_in(result, find_slots(split_lines(result.text)), env_file, out)
    if (created or result.filled) and _git_would_stage(Path(os.path.abspath(env_file))):
        print(
            f"{PREFIX} WARNING: git does not ignore {env_file}, so `git add -A` would "
            "commit the credentials in it; add it to an ignore file (make init edits "
            "none).",
            file=out,
        )
    return 0


def _print_sign_in(result: Plan, slots: Dict[str, Slot], env_file: Path, out) -> None:
    shown = result.values[SIGN_IN_ENTRY]
    email_slot = slots.get(SIGN_IN_EMAIL)
    email = email_slot.text if email_slot is not None and not email_slot.doubt else ""
    print(f"{PREFIX} the superadmin account is created on the stack's first start.", file=out)
    if is_unset(email):
        print(
            f"{PREFIX} it needs SUPERADMIN_EMAIL and SUPERADMIN_USERNAME set as well.",
            file=out,
        )
    else:
        print(f"  email:    {email}", file=out)
    print(f"  password: {shown}", file=out)
    print(
        f"{PREFIX} this is the only time make init prints it; {env_file} keeps it as "
        "SUPERADMIN_PASSWORD.",
        file=out,
    )


def _nothing(signum, frame) -> None:
    """The handler of every stop signal once the run has acted on one: it does nothing.
    A Python function, not SIG_IGN: CPython reports a signal that is already pending
    when its handler becomes SIG_IGN on standard error ("Signal N ignored due to race
    condition")."""


def _disarm() -> None:
    """Switch every stop signal whose handler is `_stop` to `_nothing`."""
    for signum in STOP_SIGNALS:
        if signal.getsignal(signum) is _stop:
            signal.signal(signum, _nothing)


def _stop(signum, frame) -> None:
    # First, so a second stop signal, pending or new, cannot interrupt the removal that
    # follows (one landing during this switch, before its own handler is switched, runs
    # `_stop` in this one's place).
    _disarm()
    _remove_owned()
    raise Interrupted(signum)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="init_env.py",
        description="Create or complete the stack's .env (make init, issue #1310).",
    )
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--example", required=True, type=Path)
    args = parser.parse_args(argv)
    # A stop signal the script was started with ignored stays ignored (Python itself
    # keeps such a SIGINT ignored), so a `nohup` run is not stopped by SIGHUP, nor a
    # command a shell without job control runs with `&` by SIGINT or SIGQUIT. Every
    # other one gets `_stop`; `found` keeps what it had, put back at the end. Held
    # while they are installed, so `found` is whole before any `_stop` can run.
    found = {}
    try:
        try:
            held = _hold_signals()
            try:
                for signum in STOP_SIGNALS:
                    if signal.getsignal(signum) == signal.SIG_IGN:
                        continue
                    try:
                        found[signum] = signal.signal(signum, _stop)
                    except (ValueError, OSError):
                        pass
            finally:
                _release(held)
            try:
                status = run(args.env_file, args.example, sys.stdout)
            except InitError as exc:
                print(f"{PREFIX} {exc}", file=sys.stderr)
                status = 1
            finally:
                _remove_owned()
            # The run's files are settled. A stop signal before the switch below ends
            # the run with its status, removing nothing; from the switch on, it does
            # nothing.
            _disarm()
        except Interrupted as stop:
            print(f"{PREFIX} interrupted", file=sys.stderr)
            status = 128 + stop.signum
        # Every stop signal the script handles runs `_nothing` by now, so these lines
        # cannot be cut short by one.
        for path, reason in _UNREMOVED.items():
            print(
                f"{PREFIX} could not remove {path}: {reason}; delete it, it holds credentials",
                file=sys.stderr,
            )
        _UNREMOVED.clear()
    finally:
        for signum, handler in found.items():
            signal.signal(signum, handler)
    return status


if __name__ == "__main__":
    sys.exit(main())
