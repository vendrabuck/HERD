"""The changelog fragments: scripts/changelog_fragments.py and the guard on changelog.d/.

Each change records its changelog entries as one file in changelog.d/ instead of a
line under Unreleased in CHANGELOG.md, so open pull requests stop conflicting there
(docs/specs/DEVELOPMENT.md, "Branch protection and releases"). The script lives under
scripts/, not inside a package, so it is loaded by path.

What this pins:

- The guard on the real tree: every file in changelog.d/ is the directory's
  README.md or a well-formed fragment (the script's own `read_fragments`, the one
  definition of well formed: the name rule, each line an entry of a known kind with
  text, no heading, no blank or empty-text line, a final newline, the style rules,
  and no entry repeated across fragments); the real CHANGELOG.md has the one
  `## [Unreleased]` line the release step anchors on, whether Unreleased has
  entries or is empty. Its failure message says untracked files count and to fix,
  delete, or rename the file. Names are unique because a directory cannot hold one
  name twice and the name rule allows lower case only, so two names cannot differ
  by case alone.
- Unit tests for the script, in both directions: each rule refuses its broken input
  and names the file, and the honest near misses pass; the order (newest first:
  numbered fragments by number, highest first, then the rest by name, kinds mixed,
  a fragment's lines kept together), the same for every listing order; preview;
  and the release write. Byte for byte on a fixed changelog whose Unreleased holds
  entries; on a copy of the real CHANGELOG.md (as checked in, and emptied by an
  earlier release) only the invariant, since the real file's shape changes at every
  release: the inserted lines sit right under `## [Unreleased]`, the rest of the
  file is unchanged, the fragments are deleted and README.md stays. A failed write
  keeps every fragment and the file, a second run changes nothing, and a rerun
  after a partial delete names the leftover fragments to delete by hand.
- Functional: the CLI as `make` runs it (`python3 -I`, `--root`), and
  `make changelog` and `make changelog-release` through real make on a scratch
  copy of the Makefile.
- Wiring: the script is in the Makefile's ROOT_PY and in both ruff steps of CI.

Limits: the guard reads the working tree's changelog.d/, so a local untracked file
there fails it too (CI's checkout holds tracked files only). The style rules are the
characters and sequences the script lists; a look-alike outside those ranges passes.
"""

from __future__ import annotations

import datetime
import importlib.util
import itertools
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "changelog_fragments.py"
MAKEFILE = REPO_ROOT / "Makefile"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load():
    spec = importlib.util.spec_from_file_location("changelog_fragments", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cf = _load()

FIX = "- Fixed: a thing works again (#12).\n"
ADD = "- Added: a new thing (#7).\n"
CHANGELOG = (
    "# Changelog\n\n## [Unreleased]\n\n- Fixed: old (#1).\n\n## [0.1.0] - 2026-01-01\n\n- x\n"
)


def _root(tmp_path: Path, fragments: dict[str, str | bytes], changelog: str | None = None):
    root = tmp_path / "repo"
    directory = root / "changelog.d"
    directory.mkdir(parents=True)
    (directory / "README.md").write_text("# Changelog fragments\n")
    for name, content in fragments.items():
        data = content.encode() if isinstance(content, str) else content
        (directory / name).write_bytes(data)
    (root / "CHANGELOG.md").write_text(changelog if changelog is not None else CHANGELOG)
    return root


# --- The guard on the real tree --------------------------------------------------------


def test_every_checked_in_fragment_is_well_formed():
    fragments, problems = cf.read_fragments(REPO_ROOT)
    assert problems == [], (
        "changelog.d/ holds files that are not well-formed fragments (the guard reads the "
        "working tree, so an untracked file counts too): fix the fragment, or delete or "
        "rename the file:\n" + "\n".join(problems)
    )
    assert (REPO_ROOT / "changelog.d" / "README.md").is_file()
    for name in fragments:
        assert cf.NAME.fullmatch(name) and name == name.lower(), name


def test_the_real_changelog_has_one_unreleased_heading_to_anchor_on():
    # Holds whether Unreleased has entries or is empty (right after a release step).
    text = (REPO_ROOT / "CHANGELOG.md").read_bytes().decode()
    head, _entries, rest = cf.split_changelog(text)
    assert head.endswith("## [Unreleased]\n")
    assert rest.startswith("## [")
    assert cf.preview(REPO_ROOT).startswith("## [Unreleased]\n")


def test_the_assembled_section_does_not_depend_on_listing_order():
    fragments = {
        "9-nine.md": "- Fixed: nine (#9).\n",
        "10-ten.md": "- Added: ten (#10).\n- Upgrade: step for ten (#10).\n",
        "alpha.md": "- Tests: alpha.\n",
        "1200-big.md": "- Changed: big (#1200).\n",
        "beta.md": "- Docs: beta.\n",
    }
    expected = (
        "- Changed: big (#1200).\n"
        "- Added: ten (#10).\n- Upgrade: step for ten (#10).\n"
        "- Fixed: nine (#9).\n"
        "- Tests: alpha.\n"
        "- Docs: beta.\n"
    )
    for order in itertools.permutations(fragments):
        assert cf.assemble({n: fragments[n] for n in order}) == expected, order


def test_the_guard_refuses_a_broken_tree_and_accepts_an_honest_one(tmp_path):
    honest = _root(tmp_path / "a", {"12-a-fix.md": FIX, "new-thing.md": ADD})
    assert cf.read_fragments(honest)[1] == []
    broken = _root(
        tmp_path / "b",
        {"12-a-fix.md": FIX, "Notes.md": FIX, "13-b.md": "### Fixed\n", "14-c.md": FIX},
    )
    assert cf.read_fragments(broken)[1] == [
        "changelog.d/13-b.md: line 1 is a heading; a fragment holds entries only",
        "changelog.d/14-c.md: repeats an entry of changelog.d/12-a-fix.md",
        "changelog.d/Notes.md: name is not <number>-<slug>.md or <slug>.md "
        "(lower-case words joined by -)",
    ]


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line for line in MAKEFILE.read_text().splitlines() if line.startswith("ROOT_PY :=")
    )
    assert "scripts/changelog_fragments.py" in root_py.split()
    ruff_steps = [line for line in CI.read_text().splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/changelog_fragments.py" in line.split() for line in ruff_steps)


# --- The name rule ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "1308-release-notes.md",
        "1-x.md",
        "changelog-fragments.md",
        "a.md",
        "x2.md",
        "fix-2fa-login.md",
        "12-fix-2fa.md",
    ],
)
def test_a_fragment_name_is_accepted(name):
    assert cf.name_problem(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "1308.md",
        # A slug starts with a letter, so digits then letters are not a number.
        "2fa-login.md",
        "12-2fa-login.md",
        "01308-x.md",
        "0-x.md",
        "1308-.md",
        "1308--x.md",
        "-x.md",
        "x-.md",
        "x--y.md",
        "X.md",
        "1308-Fix.md",
        "x_y.md",
        "x y.md",
        "x.MD",
        "x.txt",
        "x",
        ".x.md",
        "x.md.md",
        "caf\u00e9.md",
        "a" * 78 + ".md",
    ],
)
def test_a_name_outside_the_rule_is_refused(name):
    assert cf.name_problem(name) is not None


def test_the_longest_accepted_name():
    assert cf.name_problem("a" * 77 + ".md") is None
    assert cf.name_problem("a" * 78 + ".md") == "name is longer than 80 characters"


# --- The content rule ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        FIX,
        FIX + "- Upgrade: run `make migrate-x` first (#12).\n",
        "".join(f"- {kind}: something (#1).\n" for kind in cf.KINDS),
        "- Fixed: a - b, c; d: e (#1).\n",
        "- Fixed: `a <= b` and `c >= d` (#1).\n",
        "- Fixed: x:y (#1).\n",
    ],
)
def test_well_formed_content_has_no_problem(text):
    assert cf.content_problems(text.encode()) == []


@pytest.mark.parametrize(
    ("data", "problems"),
    [
        (b"", ["is empty"]),
        (b"\xff\n", ["is not UTF-8"]),
        (FIX.rstrip("\n").encode(), ["does not end with a newline"]),
        ((FIX + "\n").encode(), ["line 2 is blank"]),
        (("\n" + FIX).encode(), ["line 1 is blank"]),
        (b"   \n", ["line 1 is blank"]),
        (b"## Fixed\n", ["line 1 is a heading; a fragment holds entries only"]),
        (b"Fixed: x\n", ["line 1 is not an entry `- <Kind>: <text>`"]),
        (b"* Fixed: x\n", ["line 1 is not an entry `- <Kind>: <text>`"]),
        (b"  - Fixed: x\n", ["line 1 is not an entry `- <Kind>: <text>`"]),
        (b"- Fixed:x\n", ["line 1 is not an entry `- <Kind>: <text>`"]),
        (b"- Fixed:\n", ["line 1 is not an entry `- <Kind>: <text>`"]),
        (
            b"- Fixed: \n",
            ["line 1 ends with white space", "line 1 has no text after its kind"],
        ),
        (b"- Fixed: x \n", ["line 1 ends with white space"]),
        (
            b"- Bug fix: x\n",
            ["line 1 has the kind 'Bug fix', not one of " + ", ".join(cf.KINDS)],
        ),
        (
            b"- fixed: x\n",
            ["line 1 has the kind 'fixed', not one of " + ", ".join(cf.KINDS)],
        ),
        (b"- Fixed: x\r\n", ["line 1 holds the control character U+000D"]),
        (b"- Fixed: a\tb\n", ["line 1 holds the control character U+0009"]),
        (b"- Fixed: a\x7fb\n", ["line 1 holds the control character U+007F"]),
        ("- Fixed: a\x85b\n".encode(), ["line 1 holds the control character U+0085"]),
        ("- Fixed: a\x9fb\n".encode(), ["line 1 holds the control character U+009F"]),
        ("- Fixed: a\xa0b\n".encode(), []),
        ("- Fixed: a\u2028b\n".encode(), ["line 1 holds the control character U+2028"]),
        (
            (FIX + "- Fixed: a \u2014 b\n").encode(),
            ["line 2 holds an em-dash (U+2014)"],
        ),
    ],
)
def test_malformed_content_names_each_problem(data, problems):
    assert cf.content_problems(data) == problems


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("a \u2014 b", "holds an em-dash (U+2014)"),
        ("a -> b", "holds an arrow ('->')"),
        ("a --> b", "holds an arrow ('->')"),
        ("a <- b", "holds an arrow ('<-')"),
        ("a <-- b", "holds an arrow ('<-')"),
        ("a => b", "holds an arrow ('=>')"),
        ("a \u2192 b", "holds an arrow (U+2192)"),
        ("a \u27f6 b", "holds an arrow (U+27F6)"),
        ("a \u2b95 b", "holds an arrow (U+2B95)"),
        ("\u2022 a", "holds a bullet character (U+2022)"),
        ("\u2023 a", "holds a bullet character (U+2023)"),
        ("\u25cf a", "holds a bullet character (U+25CF)"),
        ("a \u2b95 b and \u2b50", "holds an arrow (U+2B95)"),
        ("star \u2b50", "holds an emoji (U+2B50)"),
        ("a \u2b5a b", "holds an arrow (U+2B5A)"),
        ("a \u2502 b", "holds a box-drawing character (U+2502)"),
        ("done \u2705", "holds an emoji (U+2705)"),
        ("ok \U0001f680", "holds an emoji (U+1F680)"),
        ("ok \u2764\ufe0f", "holds an emoji (U+2764)"),
    ],
)
def test_the_style_rules_refuse_their_characters(text, problem):
    assert cf.content_problems(f"- Fixed: {text}\n".encode()) == [f"line 1 {problem}"]


# --- Reading a directory ---------------------------------------------------------------


def test_read_fragments_skips_the_note_and_names_every_bad_file(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": FIX, ".x.md.swp": "x", "20-y.md": b"- Fixed: \xff\n"})
    (root / "changelog.d" / "sub").mkdir()
    (root / "changelog.d" / "30-link.md").symlink_to("12-a-fix.md")
    fragments, problems = cf.read_fragments(root)
    assert fragments == {"12-a-fix.md": FIX}
    assert problems == [
        "changelog.d/.x.md.swp: name is not <number>-<slug>.md or <slug>.md "
        "(lower-case words joined by -)",
        "changelog.d/20-y.md: is not UTF-8",
        "changelog.d/30-link.md: is not a regular file",
        "changelog.d/sub: is not a regular file",
    ]


def test_only_the_exact_name_readme_md_is_the_note(tmp_path):
    # `readme.md` is a well-formed fragment NAME, so it is read as a fragment, and a
    # note written there is refused as one.
    root = _root(tmp_path, {"readme.md": "# Changelog fragments\n"})
    assert cf.read_fragments(root) == (
        {},
        ["changelog.d/readme.md: line 1 is a heading; a fragment holds entries only"],
    )


def test_a_missing_directory_holds_no_fragments(tmp_path):
    assert cf.read_fragments(tmp_path) == ({}, [])


def test_a_repeated_entry_is_refused_in_the_later_file_only(tmp_path):
    root = _root(tmp_path, {"1-a.md": FIX, "2-b.md": ADD + FIX})
    fragments, problems = cf.read_fragments(root)
    assert list(fragments) == ["1-a.md"]
    assert problems == ["changelog.d/2-b.md: repeats an entry of changelog.d/1-a.md"]


# --- Order -----------------------------------------------------------------------------


def test_the_kinds_are_the_closed_set():
    assert set(cf.KINDS) == {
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
    }


def test_order_is_newest_number_first_then_names_with_each_fragments_lines_together():
    fragments = {
        "zeta.md": "- Fixed: zeta.\n",
        "alpha.md": "- Fixed: alpha.\n",
        "10-ten.md": "- Fixed: ten.\n",
        "9-nine.md": "- Fixed: nine.\n",
        "9-another.md": "- Fixed: nine again.\n",
        "1-tests.md": "- Tests: one.\n",
        "500-change.md": "- Changed: five hundred.\n- Upgrade: step for 500.\n",
        "2-added.md": "- Added: two.\n- Tests: two's test.\n",
        "3-ci.md": "- CI: three.\n",
    }
    # Kinds mixed, no grouping: 500, 10, 9 (two names, by name), 3, 2, 1, then names.
    assert cf.assemble(fragments) == (
        "- Changed: five hundred.\n"
        "- Upgrade: step for 500.\n"
        "- Fixed: ten.\n"
        "- Fixed: nine again.\n"
        "- Fixed: nine.\n"
        "- CI: three.\n"
        "- Added: two.\n"
        "- Tests: two's test.\n"
        "- Tests: one.\n"
        "- Fixed: alpha.\n"
        "- Fixed: zeta.\n"
    )
    assert cf.assemble(dict(reversed(fragments.items()))) == cf.assemble(fragments)


def test_no_fragment_assembles_to_nothing():
    assert cf.assemble({}) == ""


# --- Preview ---------------------------------------------------------------------------


def test_preview_lists_the_fragments_then_the_entries_already_under_unreleased(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": FIX, "7-new.md": ADD})
    assert cf.preview(root) == "## [Unreleased]\n\n" + FIX + ADD + "- Fixed: old (#1).\n"


def test_preview_of_an_empty_section_is_the_heading(tmp_path):
    root = _root(tmp_path, {}, changelog="# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - x\n")
    assert cf.preview(root) == "## [Unreleased]\n"


def test_preview_refuses_a_malformed_fragment_naming_it(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": "- Nope: x\n"})
    with pytest.raises(cf.Refused) as refused:
        cf.preview(root)
    assert "changelog.d/12-a-fix.md: line 1 has the kind 'Nope'" in str(refused.value)


# --- Release ---------------------------------------------------------------------------


@pytest.fixture
def real_copy(tmp_path) -> Path:
    """A scratch root holding a copy of the real CHANGELOG.md and two fragments."""
    root = _root(tmp_path, {"12-a-fix.md": FIX, "7-new.md": ADD + "- Upgrade: step (#7).\n"})
    shutil.copy2(REPO_ROOT / "CHANGELOG.md", root / "CHANGELOG.md")
    return root


SYNTHETIC = (
    "# Changelog\n\n## [Unreleased]\n\n"
    "- Fixed: newest old entry (#30).\n- Upgrade: its step (#30).\n- Tests: older (#20).\n"
    "\n## [0.2.0] - 2026-02-01\n\n- A summary.\n\n### Delivery detail\n\n- Fixed: y (#5).\n"
    "\n## [0.1.0] - 2026-01-01\n\n- x\n"
)


def test_release_writes_the_fragments_under_the_new_heading_byte_for_byte(tmp_path):
    root = _root(
        tmp_path, {"12-a-fix.md": FIX, "7-new.md": ADD + "- Upgrade: step (#7).\n"}, SYNTHETIC
    )
    report = cf.release(root, "9.9.9", "2030-01-02")
    assert (root / "CHANGELOG.md").read_bytes().decode() == (
        "# Changelog\n\n## [Unreleased]\n\n## [9.9.9] - 2030-01-02\n\n### Delivery detail\n\n"
        + FIX
        + ADD
        + "- Upgrade: step (#7).\n"
        + "- Fixed: newest old entry (#30).\n- Upgrade: its step (#30).\n- Tests: older (#20).\n"
        "\n## [0.2.0] - 2026-02-01\n\n- A summary.\n\n### Delivery detail\n\n- Fixed: y (#5).\n"
        "\n## [0.1.0] - 2026-01-01\n\n- x\n"
    )
    assert sorted(p.name for p in (root / "changelog.d").iterdir()) == ["README.md"]
    assert report == "CHANGELOG.md: wrote ## [9.9.9] - 2030-01-02 with 2 fragments, removed them"
    assert [p.name for p in root.iterdir() if p.name.startswith(".")] == []


def _nonblank(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


@pytest.mark.parametrize("unreleased", ["as-checked-in", "emptied-by-a-release"])
def test_release_on_a_copy_of_the_real_changelog_only_inserts_its_block(real_copy, unreleased):
    # The real file's shape changes at every release, so only the invariant is
    # asserted: the written file is the original plus the inserted lines, placed
    # right under `## [Unreleased]` and above the old entries, with everything from
    # the next release heading on kept byte for byte.
    if unreleased == "emptied-by-a-release":
        saved = {p.name: p.read_bytes() for p in (real_copy / "changelog.d").iterdir()}
        cf.release(real_copy, "9.9.8", "2030-01-01")
        for name, data in saved.items():
            (real_copy / "changelog.d" / name).write_bytes(data)
    original = (real_copy / "CHANGELOG.md").read_bytes().decode()
    head, _entries, rest = cf.split_changelog(original)
    assert rest.startswith("## [")

    cf.release(real_copy, "9.9.9", "2030-01-02")

    written = (real_copy / "CHANGELOG.md").read_bytes().decode()
    inserted = ["## [9.9.9] - 2030-01-02", "### Delivery detail", *_nonblank(FIX + ADD)]
    inserted.append("- Upgrade: step (#7).")
    lines = _nonblank(written)
    at = lines.index("## [Unreleased]") + 1
    assert lines[at : at + len(inserted)] == inserted
    assert lines[:at] + lines[at + len(inserted) :] == _nonblank(original)
    assert written.startswith(head) and written.endswith("\n" + rest)
    assert sorted(p.name for p in (real_copy / "changelog.d").iterdir()) == ["README.md"]


def test_a_failed_write_keeps_every_fragment_and_the_changelog(real_copy, monkeypatch):
    original = (real_copy / "CHANGELOG.md").read_bytes()
    names = sorted(p.name for p in (real_copy / "changelog.d").iterdir())

    def refuse_replace(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cf.os, "replace", refuse_replace)
    with pytest.raises(OSError, match="disk full"):
        cf.release(real_copy, "9.9.9", "2030-01-02")
    assert (real_copy / "CHANGELOG.md").read_bytes() == original
    assert sorted(p.name for p in (real_copy / "changelog.d").iterdir()) == names
    assert [p.name for p in real_copy.iterdir() if p.name.startswith(".")] == []


def test_a_rerun_after_a_partial_delete_names_the_leftovers_to_delete(real_copy):
    leftover = (real_copy / "changelog.d" / "7-new.md").read_bytes()
    cf.release(real_copy, "9.9.9", "2030-01-02")
    once = (real_copy / "CHANGELOG.md").read_bytes()
    # As if the run had stopped after deleting 12-a-fix.md but before 7-new.md.
    (real_copy / "changelog.d" / "7-new.md").write_bytes(leftover)
    with pytest.raises(cf.Refused) as refused:
        cf.release(real_copy, "9.9.9", "2030-01-02")
    assert str(refused.value) == (
        "CHANGELOG.md already has a '## [9.9.9]' section; if an earlier release run "
        "stopped while deleting fragments, these are already in it, so delete them by "
        "hand: changelog.d/7-new.md"
    )
    assert (real_copy / "CHANGELOG.md").read_bytes() == once
    assert (real_copy / "changelog.d" / "7-new.md").read_bytes() == leftover


def test_a_second_release_run_changes_nothing(real_copy):
    cf.release(real_copy, "9.9.9", "2030-01-02")
    once = (real_copy / "CHANGELOG.md").read_bytes()
    with pytest.raises(cf.Refused, match=r"already has a '## \[9\.9\.9\]' section"):
        cf.release(real_copy, "9.9.9", "2030-01-02")
    with pytest.raises(cf.Refused, match="nothing to release"):
        cf.release(real_copy, "9.9.10", "2030-01-02")
    assert (real_copy / "CHANGELOG.md").read_bytes() == once


@pytest.mark.parametrize(
    ("version", "date", "message"),
    [
        ("9.9", "2030-01-02", "version '9.9' is not X.Y.Z"),
        ("v9.9.9", "2030-01-02", "version 'v9.9.9' is not X.Y.Z"),
        ("9.9.9.dev0", "2030-01-02", "version '9.9.9.dev0' is not X.Y.Z"),
        ("9.9.9", "2030-13-02", "date '2030-13-02' is not YYYY-MM-DD"),
        ("9.9.9", "2030-1-2", "date '2030-1-2' is not YYYY-MM-DD"),
        ("9.9.9", "20300102", "date '20300102' is not YYYY-MM-DD"),
        (
            "0.7.0",
            "2030-01-02",
            "CHANGELOG.md already has a '## [0.7.0]' section; if an earlier release run "
            "stopped while deleting fragments, these are already in it, so delete them by "
            "hand: changelog.d/12-a-fix.md, changelog.d/7-new.md",
        ),
    ],
)
def test_release_refuses_a_bad_version_or_date_and_writes_nothing(
    real_copy, version, date, message
):
    original = (real_copy / "CHANGELOG.md").read_bytes()
    with pytest.raises(cf.Refused) as refused:
        cf.release(real_copy, version, date)
    assert str(refused.value) == message
    assert (real_copy / "CHANGELOG.md").read_bytes() == original
    assert len(list((real_copy / "changelog.d").iterdir())) == 3


def test_release_refuses_a_malformed_fragment_and_deletes_nothing(real_copy):
    (real_copy / "changelog.d" / "99-bad.md").write_text("- Fixed: a \u2014 b\n")
    original = (real_copy / "CHANGELOG.md").read_bytes()
    with pytest.raises(cf.Refused) as refused:
        cf.release(real_copy, "9.9.9", "2030-01-02")
    assert "changelog.d/99-bad.md: line 1 holds an em-dash (U+2014)" in str(refused.value)
    assert (real_copy / "CHANGELOG.md").read_bytes() == original
    assert len(list((real_copy / "changelog.d").iterdir())) == 4


@pytest.mark.parametrize(
    ("changelog", "found"),
    [
        ("# Changelog\n\n## [0.1.0] - x\n", 0),
        ("# Changelog\n\n## [Unreleased]\n\n## [Unreleased]\n", 2),
        ("# Changelog\n\n## [Unreleased] \n\n- Fixed: x (#1).\n", 0),
    ],
)
def test_release_refuses_without_exactly_one_unreleased_heading(tmp_path, changelog, found):
    root = _root(tmp_path, {"12-a-fix.md": FIX}, changelog=changelog)
    with pytest.raises(cf.Refused) as refused:
        cf.release(root, "9.9.9", "2030-01-02")
    assert str(refused.value) == (
        f"CHANGELOG.md must hold exactly one '## [Unreleased]' line, found {found}"
    )
    assert (root / "CHANGELOG.md").read_text() == changelog


def test_release_with_only_old_entries_and_unreleased_last_in_the_file(tmp_path):
    root = _root(tmp_path, {}, changelog="# Changelog\n\n## [Unreleased]\n\n- Fixed: x (#1).")
    cf.release(root, "1.0.0", "2030-01-02")
    assert (root / "CHANGELOG.md").read_text() == (
        "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2030-01-02\n\n"
        "### Delivery detail\n\n- Fixed: x (#1).\n"
    )


def test_release_keeps_crlf_bytes_of_the_rest_of_the_file(tmp_path):
    changelog = "# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - x\r\n\r\n- old\r\n"
    root = _root(tmp_path, {"12-a-fix.md": FIX}, changelog=changelog)
    (root / "CHANGELOG.md").write_bytes(changelog.encode())
    cf.release(root, "1.0.0", "2030-01-02")
    assert (root / "CHANGELOG.md").read_bytes().endswith(b"## [0.1.0] - x\r\n\r\n- old\r\n")


# --- Functional: the CLI and make --------------------------------------------------------


def _cli(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(root), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_check_preview_and_release(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": FIX})
    check = _cli(root, "check")
    assert (check.returncode, check.stdout) == (0, "1 changelog fragments are valid\n")
    shown = _cli(root, "preview")
    assert (shown.returncode, shown.stdout) == (
        0,
        "## [Unreleased]\n\n" + FIX + "- Fixed: old (#1).\n",
    )
    done = _cli(root, "release", "--version", "1.0.0", "--date", "2030-01-02")
    assert done.returncode == 0, done.stderr
    assert (
        "## [1.0.0] - 2030-01-02\n\n### Delivery detail\n\n" + FIX
        in (root / "CHANGELOG.md").read_text()
    )


def test_cli_refusals_exit_1_and_name_the_file(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": "- Fixed: x\n", "Bad.md": FIX})
    check = _cli(root, "check")
    assert check.returncode == 1
    assert check.stdout.startswith("changelog.d/Bad.md: name is not ")
    for args in (("preview",), ("release", "--version", "1.0.0", "--date", "2030-01-02")):
        result = _cli(root, *args)
        assert result.returncode == 1 and result.stdout == ""
        assert result.stderr.startswith("refused: malformed changelog fragments:\n")
        assert "changelog.d/Bad.md" in result.stderr
    usage = _cli(root, "release")
    assert usage.returncode == 2


def test_cli_preview_into_a_pipe_closed_early_is_not_an_error(tmp_path):
    # Far more than a pipe buffer holds, so the write meets the closed pipe.
    entries = "".join(f"- Fixed: entry {i} {'x' * 200} (#1).\n" for i in range(2000))
    root = _root(tmp_path, {"12-a-fix.md": FIX}, changelog=f"## [Unreleased]\n\n{entries}")
    process = subprocess.Popen(
        [sys.executable, "-I", str(SCRIPT), "--root", str(root), "preview"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None and process.stderr is not None
    assert process.stdout.read(16) == b"## [Unreleased]\n"
    process.stdout.close()
    stderr = process.stderr.read()
    process.stderr.close()
    assert process.wait(timeout=60) == 0
    assert stderr == b""


def test_cli_release_defaults_the_date_to_today(tmp_path):
    root = _root(tmp_path, {"12-a-fix.md": FIX})
    before = datetime.date.today().isoformat()
    assert _cli(root, "release", "--version", "1.0.0").returncode == 0
    after = datetime.date.today().isoformat()
    text = (root / "CHANGELOG.md").read_text()
    assert f"## [1.0.0] - {before}\n" in text or f"## [1.0.0] - {after}\n" in text


_needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _make(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "VERSION", "DATE")
    }
    return subprocess.run(
        ["make", "-s", "-C", str(root), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def make_root(tmp_path) -> Path:
    root = _root(tmp_path, {"12-a-fix.md": FIX})
    (root / "scripts").mkdir()
    shutil.copy2(MAKEFILE, root / "Makefile")
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    return root


@_needs_make
def test_make_changelog_prints_the_section_and_writes_nothing(make_root):
    before = (make_root / "CHANGELOG.md").read_bytes()
    result = _make(make_root, "changelog")
    assert (result.returncode, result.stdout) == (
        0,
        "## [Unreleased]\n\n" + FIX + "- Fixed: old (#1).\n",
    )
    assert (make_root / "CHANGELOG.md").read_bytes() == before
    assert (make_root / "changelog.d" / "12-a-fix.md").is_file()


@_needs_make
def test_make_changelog_release_writes_the_section_and_needs_a_version(make_root):
    usage = _make(make_root, "changelog-release")
    assert usage.returncode == 2
    assert "usage: make changelog-release VERSION=X.Y.Z [DATE=YYYY-MM-DD]" in usage.stderr
    done = _make(make_root, "changelog-release", "VERSION=1.0.0", "DATE=2030-01-02")
    assert done.returncode == 0, done.stderr
    assert (make_root / "CHANGELOG.md").read_text() == (
        "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2030-01-02\n\n### Delivery detail\n\n"
        + FIX
        + "- Fixed: old (#1).\n\n## [0.1.0] - 2026-01-01\n\n- x\n"
    )
    assert not (make_root / "changelog.d" / "12-a-fix.md").exists()
