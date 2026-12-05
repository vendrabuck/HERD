"""Check, preview, and release the changelog fragments in `changelog.d/`.

Every change records its changelog entry as one small file in `changelog.d/`, a
fragment, instead of editing the Unreleased section of `CHANGELOG.md`, so two open
pull requests never conflict on the changelog. This script is the one reader of the
fragments: `make changelog` runs `preview`, the release pull request runs `release`
through `make changelog-release VERSION=X.Y.Z`, and
tests/unit/test_changelog_fragments.py runs `check`'s reading (`read_fragments`) on
the tree (docs/specs/DEVELOPMENT.md, "Branch protection and releases").

A fragment:

- is named `<number>-<slug>.md` (the issue or pull request number, no leading zero)
  or `<slug>.md` for a change with neither, where the slug is lower-case ASCII
  words joined by single dashes, starting with a letter (NAME); at most
  MAX_NAME_LENGTH characters. `README.md` is the directory's own note and the only
  other file allowed there; anything else (another name, a subdirectory, a hidden
  file, a symlink) is refused;
- is UTF-8 and holds one or more lines, each one changelog entry: `- <Kind>: <text>`
  with a Kind from KINDS and non-blank text, every line ended by a newline; no line
  is blank or a heading, ends in white space, or holds a control character (a tab,
  a carriage return, any other C0 or C1 control, DEL, U+2028, or U+2029);
- follows the repository's style rules: no em-dash, no arrow (`->`, `<-`, `=>`,
  or a Unicode arrow), no bullet character, no box-drawing character, no emoji;
- repeats no entry line of another fragment (the later file by name is refused).

Order: newest first, like the Unreleased section and every release's Delivery
detail, with kinds mixed: numbered fragments by number, highest first, then the
fragments with no number by name. A fragment's own lines stay together in the order
written, so an `Upgrade:` line written under its change stays under it. The Kind
carries no order. The result depends only on the names, never on the order the file
system lists them.

Commands (each takes `--root`, the directory holding `CHANGELOG.md` and
`changelog.d/`, default the repository this script sits in):

- `check`: validate every fragment; print one line per problem, naming the file,
  and exit 1 if there is any, else print how many fragments are valid and exit 0.
- `preview`: print the Unreleased section as a release would assemble it: the
  heading, the fragments in order, then the entries already under Unreleased in
  `CHANGELOG.md`, unchanged. Writes nothing; a reader that closes the pipe early
  (`make changelog | head`) is not an error.
- `release --version X.Y.Z [--date YYYY-MM-DD]` (date default: today): rewrite
  `CHANGELOG.md` so `## [Unreleased]` is left empty and is followed by
  `## [X.Y.Z] - DATE`, then `### Delivery detail` holding the fragments in order
  and then the old Unreleased entries byte for byte; then delete the fragments
  (`README.md` stays). The summary and the Upgrading block are written by hand
  between the version heading and `### Delivery detail` afterwards. It refuses,
  writing nothing, when a fragment is malformed, the version or date is malformed,
  the version already has a heading, `## [Unreleased]` is missing or not unique, or
  there is nothing to release.

  Failure: `CHANGELOG.md` is written whole (a temporary file renamed over it) BEFORE
  any fragment is deleted, so a failure up to and including the write leaves the
  file and every fragment as they were. A failure partway through the deletions
  leaves the fragments not yet deleted in place, already written into the release;
  a later release would write them again. Rerunning the same version is refused
  because its heading exists, and that refusal lists the fragments still present
  and says to delete them by hand.

Exit status: 0 success, 1 a refusal (`check` prints its problems on standard
output, `preview` and `release` print the reason on standard error), 2 a usage
error. Standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys
import tempfile
from pathlib import Path

FRAGMENT_DIR = "changelog.d"
CHANGELOG = "CHANGELOG.md"
DIRECTORY_NOTE = "README.md"

# The entry kinds a fragment may use. A closed set; it implies no order.
KINDS = (
    "Fixed",
    "Added",
    "Changed",
    "Security",
    "Upgrade",
    "Tests",
    "Docs",
    "Manual",
    "Build",
    "CI",
)

NAME = re.compile(r"(?:(?P<number>[1-9][0-9]*)-)?(?P<slug>[a-z][a-z0-9]*(?:-[a-z0-9]+)*)\.md")
MAX_NAME_LENGTH = 80
ENTRY = re.compile(r"- (?P<kind>[A-Za-z][A-Za-z ]*?): (?P<text>.*)")
UNRELEASED = "## [Unreleased]"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
DELIVERY_DETAIL = "### Delivery detail"

# (what, characters or ASCII sequences) the style rules refuse in a fragment.
_ASCII_ARROWS = ("->", "<-", "=>")
_STYLE_RANGES = (
    ("an em-dash", ((0x2014, 0x2014),)),
    (
        "an arrow",
        (
            (0x2190, 0x21FF),
            (0x27F0, 0x27FF),
            (0x2900, 0x297F),
            (0x2B00, 0x2B4F),
            (0x2B5A, 0x2BFF),
        ),
    ),
    ("a bullet character", ((0x2022, 0x2022), (0x2023, 0x2023), (0x25CF, 0x25CF))),
    ("a box-drawing character", ((0x2500, 0x257F),)),
    (
        "an emoji",
        (
            (0x2600, 0x27BF),
            (0x2B50, 0x2B59),
            (0xFE0F, 0xFE0F),
            (0x1F000, 0x1FAFF),
        ),
    ),
)


class Refused(Exception):
    """A refusal: the message is printed on standard error and the exit is 1."""


def default_root() -> Path:
    return Path(__file__).resolve().parent.parent


def name_problem(name: str) -> str | None:
    """Why `name` is not a fragment name, or None when it is one."""
    if len(name) > MAX_NAME_LENGTH:
        return f"name is longer than {MAX_NAME_LENGTH} characters"
    if NAME.fullmatch(name) is None:
        return "name is not <number>-<slug>.md or <slug>.md (lower-case words joined by -)"
    return None


def _is_control(char: str) -> bool:
    # A tab, a carriage return, any other C0 or C1 control, DEL, and the Unicode line
    # and paragraph separators (which str.splitlines would split a line at).
    code = ord(char)
    return code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029)


def _style_problem(line: str) -> str | None:
    for arrow in _ASCII_ARROWS:
        if arrow in line:
            return f"holds an arrow ({arrow!r})"
    for char in line:
        code = ord(char)
        for what, ranges in _STYLE_RANGES:
            if any(low <= code <= high for low, high in ranges):
                return f"holds {what} (U+{code:04X})"
    return None


def content_problems(data: bytes) -> list[str]:
    """Every problem with a fragment's bytes, each naming its line where it has one."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["is not UTF-8"]
    if not text:
        return ["is empty"]
    problems = []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    else:
        problems.append("does not end with a newline")
    for number, line in enumerate(lines, 1):
        where = f"line {number}"
        control = next((c for c in line if _is_control(c)), None)
        if control is not None:
            problems.append(f"{where} holds the control character U+{ord(control):04X}")
            continue
        if not line.strip():
            problems.append(f"{where} is blank")
            continue
        if line.startswith("#"):
            problems.append(f"{where} is a heading; a fragment holds entries only")
            continue
        if line != line.rstrip():
            problems.append(f"{where} ends with white space")
        entry = ENTRY.fullmatch(line)
        if entry is None:
            problems.append(f"{where} is not an entry `- <Kind>: <text>`")
        elif entry.group("kind") not in KINDS:
            problems.append(
                f"{where} has the kind {entry.group('kind')!r}, not one of {', '.join(KINDS)}"
            )
        elif not entry.group("text").strip():
            problems.append(f"{where} has no text after its kind")
        style = _style_problem(line)
        if style is not None:
            problems.append(f"{where} {style}")
    return problems


def read_fragments(root: Path) -> tuple[dict[str, str], list[str]]:
    """({name: text} of the valid fragments, problems) for root's fragment directory.

    Every problem names its file. A missing directory holds no fragments.
    """
    directory = root / FRAGMENT_DIR
    fragments: dict[str, str] = {}
    problems: list[str] = []
    if not directory.is_dir():
        return fragments, problems
    seen_lines: dict[str, str] = {}
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        name = path.name
        shown = f"{FRAGMENT_DIR}/{name}"
        if name == DIRECTORY_NOTE:
            continue
        if path.is_symlink() or not path.is_file():
            problems.append(f"{shown}: is not a regular file")
            continue
        problem = name_problem(name)
        if problem is not None:
            problems.append(f"{shown}: {problem}")
            continue
        found = content_problems(path.read_bytes())
        if found:
            problems.extend(f"{shown}: {p}" for p in found)
            continue
        text = path.read_text(encoding="utf-8")
        lines = text.split("\n")[:-1]
        repeated = next((line for line in lines if line in seen_lines), None)
        if repeated is not None:
            problems.append(f"{shown}: repeats an entry of {FRAGMENT_DIR}/{seen_lines[repeated]}")
            continue
        seen_lines.update(dict.fromkeys(lines, name))
        fragments[name] = text
    return fragments, problems


def sort_key(name: str) -> tuple[int, int, str]:
    """The order of a VALID fragment name: numbered ones first, highest number first,
    then the ones with no number, by name."""
    match = NAME.fullmatch(name)
    assert match is not None, name
    number = match.group("number")
    return (0, -int(number), name) if number else (1, 0, name)


def assemble(fragments: dict[str, str]) -> str:
    """The fragments' entries in order, as one block of lines (empty for none)."""
    ordered = sorted(fragments, key=sort_key)
    return "".join(fragments[name] for name in ordered)


def split_changelog(text: str) -> tuple[str, str, str]:
    """(everything up to and including the Unreleased heading line, its entries, the rest).

    The entries are the section's body with its leading and trailing blank lines cut,
    ending in one newline when not empty; the rest starts at the next `## ` heading
    (or is empty at the end of the file).
    """
    lines = [line + "\n" for line in text.split("\n")]
    lines[-1] = lines[-1][:-1]
    starts = [i for i, line in enumerate(lines) if line.rstrip("\n") == UNRELEASED]
    if len(starts) != 1:
        raise Refused(f"{CHANGELOG} must hold exactly one {UNRELEASED!r} line, found {len(starts)}")
    start = starts[0]
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    body = lines[start + 1 : end]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    entries = "".join(body)
    if entries and not entries.endswith("\n"):
        entries += "\n"
    return "".join(lines[: start + 1]), entries, "".join(lines[end:])


def _fragments_or_refuse(root: Path) -> dict[str, str]:
    fragments, problems = read_fragments(root)
    if problems:
        raise Refused("malformed changelog fragments:\n" + "\n".join(problems))
    return fragments


def _read_changelog(root: Path) -> str:
    # Bytes, decoded without newline translation, so every byte is written back as read.
    try:
        return (root / CHANGELOG).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"cannot read {CHANGELOG}: {type(error).__name__}") from None


def preview(root: Path) -> str:
    fragments = _fragments_or_refuse(root)
    _, entries, _ = split_changelog(_read_changelog(root))
    body = assemble(fragments) + entries
    return f"{UNRELEASED}\n\n{body}" if body else f"{UNRELEASED}\n"


def release(root: Path, version: str, date: str) -> str:
    """Write the release section, delete the fragments, and return a one-line report."""
    if VERSION.fullmatch(version) is None:
        raise Refused(f"version {version!r} is not X.Y.Z")
    try:
        if DATE.fullmatch(date) is None:
            raise ValueError
        datetime.date.fromisoformat(date)
    except ValueError:
        raise Refused(f"date {date!r} is not YYYY-MM-DD") from None
    fragments = _fragments_or_refuse(root)
    changelog = root / CHANGELOG
    text = _read_changelog(root)
    heading = f"## [{version}]"
    if any(line.startswith(heading) for line in text.splitlines()):
        message = f"{CHANGELOG} already has a {heading!r} section"
        if fragments:
            leftovers = ", ".join(f"{FRAGMENT_DIR}/{n}" for n in sorted(fragments))
            message += (
                f"; if an earlier release run stopped while deleting fragments, these are"
                f" already in it, so delete them by hand: {leftovers}"
            )
        raise Refused(message)
    head, entries, rest = split_changelog(text)
    body = assemble(fragments) + entries
    if not body:
        raise Refused("nothing to release: no fragment and no entry under Unreleased")
    section = f"\n{heading} - {date}\n\n{DELIVERY_DETAIL}\n\n{body}"
    new_text = head + section + ("\n" + rest if rest else "")
    descriptor, temporary = tempfile.mkstemp(dir=root, prefix=".changelog-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(new_text)
        os.chmod(temporary, changelog.stat().st_mode & 0o777)
        os.replace(temporary, changelog)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    for name in fragments:
        (root / FRAGMENT_DIR / name).unlink()
    return f"{CHANGELOG}: wrote {heading} - {date} with {len(fragments)} fragments, removed them"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root", type=Path, default=None, help="repository root (default: this one)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate the fragments")
    commands.add_parser("preview", help="print the Unreleased section as a release would write it")
    release_parser = commands.add_parser(
        "release", help="write the release section, drop fragments"
    )
    release_parser.add_argument("--version", required=True, help="the release, X.Y.Z")
    release_parser.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    args = parser.parse_args(argv)
    root = args.root if args.root is not None else default_root()
    try:
        if args.command == "check":
            fragments, problems = read_fragments(root)
            if problems:
                print("\n".join(problems))
                return 1
            print(f"{len(fragments)} changelog fragments are valid")
        elif args.command == "preview":
            text = preview(root)
            try:
                sys.stdout.write(text)
                sys.stdout.flush()
            except BrokenPipeError:
                # The reader stopped early (`make changelog | head`): not an error.
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        else:
            date = args.date if args.date is not None else datetime.date.today().isoformat()
            print(release(root, args.version, date))
    except Refused as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
