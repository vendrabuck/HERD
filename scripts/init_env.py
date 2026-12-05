"""Create or complete the stack's `.env`: the script behind `make init` (issue #1310).

Run as `python3 -I scripts/init_env.py --env-file .env --example .env.example`.
Standard library only, Python 3.10 or newer, so a fresh clone needs no `uv sync`
first. Both paths are required: called without them it exits 2 (usage) and touches
no file, so no default can ever point a test or a stray call at a live `.env`.

What it does:

- When the env file does not exist, it starts from the example file's bytes and
  writes the result as a NEW file with mode 0600. It never replaces a file that
  appears while it runs (it links the finished file into place, which fails if a
  file is there; where the file system has no hard links it creates the file with
  O_EXCL instead).
- It then fills values, per ENTRIES. A value is UNSET when it is blank (no
  printable character other than white space) or a placeholder (trimmed, it starts
  with `<` and ends with `>`, the shape of every `.env.example` placeholder): the
  same two rules `herd_common.auth_settings` refuses AUTH_SECRET_KEY by. A
  placeholder is always filled. A blank or missing value is filled by the entry's
  `fill_blank` rule:
  - `always`: the values `docker-compose.yml` interpolates with no default
    (POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, AUTH_SECRET_KEY,
    INTERNAL_API_TOKEN). Blank, the stack does not start, so filling one can break
    nothing that worked. A missing line is appended at the end of the file.
  - `new_file`: SECRETS_KEK, which only `make prod` requires. In a `.env` this run
    creates it is generated; in an existing one a blank value is left alone and a
    note is printed, because `make up` then runs the secrets service on the dev-only
    key in docker-compose.override.yml, and secrets stored under that key cannot be
    read under a new one.
  - `never`: the superadmin seed (SUPERADMIN_EMAIL, SUPERADMIN_USERNAME,
    SUPERADMIN_PASSWORD). Blank is a documented choice (a stack whose superadmin
    exists), so only the template's placeholders are filled.
- A value that is set is never changed, and nothing else in the file is either:
  comments, order, unknown keys, quoting, `export` prefixes, inline comments, CRLF
  line ends, and a missing final line end all stay byte for byte. Only the value
  part of a filled line changes (inside its quotes when it is quoted); appended
  lines take the file's own line end, and one is added before them when the last
  line had none.
- When nothing needs filling it writes nothing (the file's mode and modification
  time stay as they were), so a second run changes nothing.

Lines are read the way compose and python-dotenv read them: `KEY=value`, with
optional leading white space and an `export ` prefix; the LAST line naming a key is
the one that counts, so it is the one judged and filled; `#` lines are comments,
and an unquoted value ends at ` #` (an inline comment); a quoted value runs to its
closing quote, across lines if need be, and the lines inside it are not read as
keys. Bytes that are not UTF-8 are kept as they were.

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
  accepts). These are not secrets.

Output: standard output names each key it set, never a generated value, with one
exception: a SUPERADMIN_PASSWORD it generated is printed once, with the email to sign
in with, because nobody could sign in otherwise. A later run finds it set and prints
nothing about it. Errors go to standard error and name only paths and the system's
reason. No value is ever passed on a command line. The exit status is 0 when the
file is complete (whether or not this run changed it), 1 on an error (nothing is
written then), and 2 on a usage error.

The file is replaced, not rewritten in place, so a failure part way (a full disk)
leaves the old file whole; the replacement keeps the old file's mode, but belongs to
the user who ran `make init`. A symbolic link is followed and its target replaced.

CONFIG_ADMIN_PASSWORD, the only other value the dev override supplies a default for,
is deliberately not filled (NOT_FILLED); tests/unit/test_make_init.py ties ENTRIES and
NOT_FILLED to docker-compose.yml, the override, the config service's required keys,
and `.env.example`, so a new required value cannot be added without a decision here.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PREFIX = "make init:"
NEW_FILE_MODE = 0o600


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
    when a blank or missing one is filled (`always`, `new_file`, `never`), and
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

# Values the dev override gives a default to that make init leaves alone, and why.
NOT_FILLED = {
    "CONFIG_ADMIN_PASSWORD": (
        "optional: blank, `make prod` generates a config-page password and logs it "
        "once, and `make up` uses the dev default"
    ),
}

_ASSIGNMENT = re.compile(r"^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=")
_INLINE_COMMENT = re.compile(r"[ \t]#")


class InitError(Exception):
    """A failure reported on standard error; the text names paths and reasons only."""


@dataclass
class Line:
    body: str
    end: str


@dataclass
class Slot:
    """Where a key's value sits in a line: `body[start:stop]` is replaced when it is
    filled, and `text` is the value as compose reads it."""

    index: int
    start: int
    stop: int
    text: str


def is_unset(text: str) -> bool:
    return is_blank(text) or is_placeholder(text)


def is_blank(text: str) -> bool:
    return not any(ch.isprintable() and not ch.isspace() for ch in text)


def is_placeholder(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("<") and stripped.endswith(">")


def split_lines(text: str) -> list[Line]:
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
    """Index of the quote that closes a value opened before `start`, or -1. A
    double-quoted value takes backslash escapes; a single-quoted one does not."""
    index = start
    while index < len(text):
        ch = text[index]
        if ch == "\\" and quote == '"':
            index += 2
            continue
        if ch == quote:
            return index
        index += 1
    return -1


def find_slots(lines: list[Line]) -> dict[str, Slot]:
    """The slot of the LAST line naming each key. A quoted value left open runs on
    to the line holding its closing quote; it counts as set and is never filled."""
    slots: dict[str, Slot] = {}
    open_quote = ""
    for index, line in enumerate(lines):
        body = line.body
        if open_quote:
            if _closing_quote(body, open_quote, 0) >= 0:
                open_quote = ""
            continue
        match = _ASSIGNMENT.match(body)
        if not match:
            continue
        name = match.group("name")
        value_at = match.end()
        rest = body[value_at:]
        lead = len(rest) - len(rest.lstrip(" \t"))
        first = rest[lead : lead + 1]
        if first in ("'", '"'):
            open_at = value_at + lead + 1
            close = _closing_quote(body, first, open_at)
            if close < 0:
                open_quote = first
                # Spans lines: a set value, kept out of reach of a fill.
                slots[name] = Slot(index, -1, -1, "multi-line")
                continue
            slots[name] = Slot(index, open_at, close, body[open_at:close])
            continue
        comment = _INLINE_COMMENT.search(rest)
        stop = value_at + (comment.start() if comment else len(rest))
        slots[name] = Slot(index, value_at, stop, body[value_at:stop].strip())
    return slots


@dataclass
class Plan:
    text: str
    filled: list[Entry]
    values: dict[str, str]
    kek_left_blank: bool


def plan(text: str, *, created: bool) -> Plan:
    """The new text of the file and what was filled; `values` holds each filled
    entry's new value (the caller prints only what the rules above allow)."""
    lines = split_lines(text)
    slots = find_slots(lines)
    filled: list[Entry] = []
    values: dict[str, str] = {}
    appended: list[str] = []
    kek_left_blank = False
    for entry in ENTRIES:
        slot = slots.get(entry.name)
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
            continue
        fresh = entry.make()
        values[entry.name] = fresh
        filled.append(entry)
        if slot is None:
            appended.append(f"{entry.name}={fresh}")
            continue
        line = lines[slot.index]
        tail = line.body[slot.stop :]
        line.body = line.body[: slot.start] + fresh + tail
    if appended:
        end = next((line.end for line in lines if line.end), "\n")
        if lines and not lines[-1].end:
            lines[-1].end = end
        lines.extend(Line(body, end) for body in appended)
    new_text = "".join(line.body + line.end for line in lines)
    return Plan(new_text, filled, values, kek_left_blank)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", errors="surrogateescape")
    except OSError as exc:
        raise InitError(f"cannot read {path}: {exc.strerror or exc}") from None


def _write_temp(directory: Path, data: bytes, mode: int) -> str:
    try:
        fd, temp = tempfile.mkstemp(prefix=".env.init-", dir=directory)
    except OSError as exc:
        raise InitError(
            f"cannot write in {directory}: {exc.strerror or exc}; nothing was changed"
        ) from None
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        _remove(temp)
        raise InitError(
            f"cannot write in {directory}: {exc.strerror or exc}; nothing was changed"
        ) from None
    return temp


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _create(target: Path, data: bytes) -> None:
    """Write `data` as a new file at `target`, mode 0600, never over a file."""
    temp = _write_temp(target.parent, data, NEW_FILE_MODE)
    try:
        os.link(temp, target)
    except FileExistsError:
        raise InitError(
            f"{target} appeared while make init ran; nothing was written, run it again"
        ) from None
    except OSError:
        # No hard links here (some shared or network file systems): create it
        # exclusively instead.
        _create_exclusive(target, data)
    finally:
        _remove(temp)


def _create_exclusive(target: Path, data: bytes) -> None:
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, NEW_FILE_MODE)
    except FileExistsError:
        raise InitError(
            f"{target} appeared while make init ran; nothing was written, run it again"
        ) from None
    except OSError as exc:
        raise InitError(f"cannot create {target}: {exc.strerror or exc}") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), NEW_FILE_MODE)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        _remove(str(target))
        raise InitError(f"cannot write {target}: {exc.strerror or exc}") from None


def _replace(target: Path, data: bytes, mode: int) -> None:
    temp = _write_temp(target.parent, data, mode)
    try:
        os.replace(temp, target)
    except OSError as exc:
        _remove(temp)
        raise InitError(f"cannot replace {target}: {exc.strerror or exc}") from None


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
    if result.kek_left_blank:
        print(
            f"{PREFIX} note: SECRETS_KEK is not set in {env_file}. `make up` runs the secrets "
            "service on the dev-only key in docker-compose.override.yml and `make prod` "
            "refuses to start it. make init fills it only in a .env it creates, because "
            "secrets stored under the dev key cannot be read under a new one; set it by "
            "hand before `make prod` (FRESH_SETUP.md, step 2).",
            file=out,
        )
    if any(entry.name == SIGN_IN_ENTRY for entry in result.filled):
        _print_sign_in(result, find_slots(split_lines(result.text)), env_file, out)
    return 0


def _print_sign_in(result: Plan, slots: dict[str, Slot], env_file: Path, out) -> None:
    shown = result.values[SIGN_IN_ENTRY]
    email_slot = slots.get(SIGN_IN_EMAIL)
    email = email_slot.text if email_slot is not None else ""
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="init_env.py",
        description="Create or complete the stack's .env (make init, issue #1310).",
    )
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--example", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        return run(args.env_file, args.example, sys.stdout)
    except InitError as exc:
        print(f"{PREFIX} {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
