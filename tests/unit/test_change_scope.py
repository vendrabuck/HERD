"""Unit and functional tests for scripts/change_scope.py, the docs-only classifier.

The script lives under scripts/, not inside a package, so it is loaded by path. The
unit tests feed it synthetic `git diff --raw -z -M` records and enumerate the space:
each allowlisted directory and its nearest non-matches, every status letter, every
mode, the malformed inputs, and the record limit. The functional tests run the
script as CI and `make change-scope` do, through `--base` in throwaway git
repositories, so the records come from real git (renames, symlinks, mode changes,
submodules, awkward file names), and run `make change-scope` with real make on a
scratch copy of the Makefile, which answers `full` for a dirty working tree.
"""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "change_scope.py"


def _load():
    spec = importlib.util.spec_from_file_location("change_scope", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs = _load()

DOCS_ONLY = "docs-only"
FULL = "full"


def record(status: str, *paths: str, old: str | None = None, new: str | None = None) -> bytes:
    """One `git diff --raw -z` record, with the modes its status implies by default."""
    letter = status[0]
    old = old or ("000000" if letter == "A" else "100644")
    new = new or ("000000" if letter == "D" else "100644")
    header = f":{old} {new} 1234567 89abcde {status}"
    return ("\0".join((header, *paths)) + "\0").encode()


def mode_of(data: bytes) -> str:
    return cs.classify_raw(data)[0]


# --- The allowlist: each pattern and its nearest non-matches ----------------------------


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "CHANGELOG.md",
        "CODE_OF_CONDUCT.md",
        "NEW-ROOT-DOC.md",
        "docs/ARCHITECTURE.md",
        "docs/GAPS.md",
        "docs/design/0001-editable-reservation-topologies.md",
        "docs/specs/reservations.md",
        "docs/specs/README.md",
        "process/MANUAL_UPDATE_BRIEF_0.7.0.md",
        "9.md",
        # A changelog fragment and the fragment directory's note.
        "changelog.d/1308-release-notes.md",
        "changelog.d/changelog-fragments.md",
        "changelog.d/README.md",
    ],
)
def test_an_allowlisted_document_is_docs_only(path):
    assert cs.is_document(path)
    assert mode_of(record("M", path)) == DOCS_ONLY


@pytest.mark.parametrize(
    "path",
    [
        # Excluded by name: a skipped suite reads it.
        "docs/ENV_VARS.md",
        # The manual ships in an image and is read by tests.
        "docs/manual/index.html",
        "docs/manual/x.md",
        "docs/manual/assets/search-index.js",
        # Other files under docs/.
        "docs/index.html",
        "docs/img/login.png",
        "docs/api/v1-openapi.json",
        # A subdirectory no entry names.
        "docs/other/x.md",
        "docs/specs/sub/x.md",
        "docs/design/sub/x.md",
        "process/sub/x.md",
        "changelog.d/sub/x.md",
        # The fragment directory's near misses.
        "changelog.d/x.txt",
        "changelog.d/x.MD",
        "Changelog.d/x.md",
        "changelog.D/x.md",
        "changelog/x.md",
        "changelog.d.d/x.md",
        "docs/changelog.d/x.md",
        "changelog.d/.x.md",
        # A markdown file under code, tests, CI, or infrastructure.
        "services/x.md",
        "services/auth/README.md",
        "frontend/src/x.md",
        "frontend/README.md",
        "tests/x.md",
        "tests/unit/x.md",
        "tests/load/README.md",
        ".github/x.md",
        ".github/workflows/x.md",
        "infra/traefik/certs/README.md",
        "drivers/x.md",
        "scripts/x.md",
        # Case variants of the extension or a directory.
        "README.MD",
        "README.Md",
        "docs/x.mD",
        "Docs/x.md",
        "DOCS/x.md",
        "Process/x.md",
        # Not markdown.
        "README",
        "README.markdown",
        "README.md.txt",
        "README.md~",
        "Makefile",
        "uv.lock",
        "pyproject.toml",
        # Names the conservative pattern refuses.
        ".md",
        ".hidden.md",
        "-rf.md",
        "docs/-x.md",
        "x y.md",
        "docs/x y.md",
        "x\n.md",
        "x\ty.md",
        "résumé.md",
        "docs/über.md",
        "x.md ",
        # Paths that are not clean and relative.
        "/README.md",
        "./README.md",
        "docs//x.md",
        "docs/./x.md",
        "docs/../README.md",
        "docs\\x.md",
        "",
    ],
)
def test_a_path_outside_the_allowlist_is_full(path):
    assert not cs.is_document(path)
    if path:
        assert mode_of(record("M", path)) == FULL


def test_every_directory_entry_is_a_direct_child_rule():
    for directory in cs.DOC_DIRECTORIES:
        prefix = f"{directory}/" if directory else ""
        assert cs.is_document(f"{prefix}x.md")
        assert not cs.is_document(f"{prefix}sub/x.md")
        assert not cs.is_document(f"{prefix}x.html")


# --- Mixed changes, statuses, modes ---------------------------------------------------


def test_a_document_and_one_code_file_is_full_naming_the_code_file():
    for data in (
        record("M", "README.md") + record("M", "services/auth/app/main.py"),
        record("M", "services/auth/app/main.py") + record("M", "README.md"),
    ):
        assert cs.classify_raw(data) == (
            FULL,
            '"services/auth/app/main.py" is not an allowlisted document',
        )


def test_a_changelog_fragment_beside_documents_is_docs_only_and_beside_code_full():
    fragment = record("A", "changelog.d/1234-a-fix.md")
    assert cs.classify_raw(fragment + record("M", "docs/specs/reservations.md")) == (
        DOCS_ONLY,
        "all 2 changed paths are allowlisted documents",
    )
    # The release step: CHANGELOG.md rewritten and the fragments deleted.
    release = record("M", "CHANGELOG.md") + record("D", "changelog.d/1234-a-fix.md")
    assert mode_of(release) == DOCS_ONLY
    for code in ("services/auth/app/main.py", "scripts/changelog_fragments.py", "Makefile"):
        assert cs.classify_raw(fragment + record("M", code)) == (
            FULL,
            f'"{code}" is not an allowlisted document',
        )


def test_code_only_is_full():
    assert mode_of(record("M", "services/auth/app/main.py")) == FULL


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (record("A", "docs/new.md"), DOCS_ONLY),
        (record("M", "docs/GAPS.md"), DOCS_ONLY),
        (record("D", "docs/old.md"), DOCS_ONLY),
        (record("R100", "docs/a.md", "docs/specs/a.md"), DOCS_ONLY),
        (record("R087", "README.md", "process/x.md"), DOCS_ONLY),
        (record("C075", "docs/a.md", "docs/b.md"), DOCS_ONLY),
        # A rename or copy with either side outside the allowlist.
        (record("R100", "docs/a.md", "services/a.md"), FULL),
        (record("R100", "services/a.py", "docs/a.md"), FULL),
        (record("C100", "services/a.py", "docs/a.md"), FULL),
        (record("C100", "docs/a.md", "frontend/a.md"), FULL),
        (record("R100", "docs/a.md", "docs/manual/a.md"), FULL),
        # A deleted code file; a deleted excluded document.
        (record("D", "services/auth/app/main.py"), FULL),
        (record("D", "docs/ENV_VARS.md"), FULL),
        # Statuses that are never docs-only.
        (record("T", "docs/a.md", old="100644", new="120000"), FULL),
        (record("T", "docs/a.md"), FULL),
        (record("U", "docs/a.md"), FULL),
        (record("X", "docs/a.md"), FULL),
        (record("B", "docs/a.md"), FULL),
    ],
    ids=[
        "add",
        "modify",
        "delete",
        "rename",
        "rename-with-score",
        "copy",
        "rename-doc-to-code",
        "rename-code-to-doc",
        "copy-code-to-doc",
        "copy-doc-to-code",
        "rename-into-the-manual",
        "delete-code",
        "delete-excluded",
        "type-change-to-symlink",
        "type-change",
        "unmerged",
        "unknown",
        "broken-pair",
    ],
)
def test_statuses(data, expected):
    assert mode_of(data) == expected


@pytest.mark.parametrize(
    ("status", "old", "new"),
    [
        ("A", "000000", "100755"),
        ("A", "000000", "120000"),
        ("A", "000000", "160000"),
        ("A", "000000", "040000"),
        ("A", "100644", "100644"),
        ("M", "100644", "100755"),
        ("M", "100755", "100644"),
        ("M", "100755", "100755"),
        ("M", "120000", "120000"),
        ("M", "160000", "160000"),
        ("M", "000000", "100644"),
        ("D", "120000", "000000"),
        ("D", "160000", "000000"),
        ("D", "100644", "100644"),
        ("R100", "100644", "100755"),
        ("R100", "120000", "120000"),
    ],
)
def test_every_mode_but_a_regular_file_is_full(status, old, new):
    paths = ("docs/a.md", "docs/b.md") if status.startswith("R") else ("docs/a.md",)
    data = record(status, *paths, old=old, new=new)
    mode, reason = cs.classify_raw(data)
    assert mode == FULL
    assert reason.startswith(f"mode {old} to {new} on "), reason


# --- Malformed and boundary input -----------------------------------------------------


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "no changed paths"),
        (b"README.md\n", "the diff does not end with a NUL byte (truncated or not -z)"),
        (
            record("M", "README.md")[:-1],
            "the diff does not end with a NUL byte (truncated or not -z)",
        ),
        (b"\0", 'unparsable diff record ""'),
        (b"README.md\0", 'unparsable diff record "README.md"'),
        (b"M\tREADME.md\0", 'unparsable diff record "M\\tREADME.md"'),
        (b":100644 100644 1234567 89abcde M\0", "a diff record is missing its path"),
        (b":100644 100644 1234567 89abcde M\0\0", "a diff record is missing its path"),
        (record("R100", "docs/a.md")[:], "a diff record is missing its path"),
        (
            b":100644 100644 1234567 89abcde Q\0README.md\0",
            'unparsable diff record ":100644 100644 1234567 89abcde Q"',
        ),
        (
            b":100644 100644 1234567 89abcde MM\0README.md\0",
            'unparsable diff record ":100644 100644 1234567 89abcde MM"',
        ),
        (
            b":100644 1234567 89abcde M\0README.md\0",
            'unparsable diff record ":100644 1234567 89abcde M"',
        ),
        (b"\xff\xfe\0", "the diff is not UTF-8"),
        (record("M", "README.md") + b"garbage\0", 'unparsable diff record "garbage"'),
    ],
    ids=[
        "empty",
        "name-only",
        "truncated",
        "only-nul",
        "path-without-header",
        "name-status-format",
        "header-without-path",
        "empty-path",
        "rename-with-one-path",
        "unknown-status-letter",
        "two-status-letters",
        "missing-mode",
        "not-utf8",
        "trailing-garbage",
    ],
)
def test_malformed_input_is_full_with_its_reason(data, reason):
    assert cs.classify_raw(data) == (FULL, reason)


def test_a_record_with_its_record_count_reports_all_of_them():
    data = record("M", "README.md") + record("A", "docs/x.md") + record("D", "process/y.md")
    assert cs.classify_raw(data) == (DOCS_ONLY, "all 3 changed paths are allowlisted documents")


def test_the_record_limit():
    at_limit = b"".join(record("M", f"docs/d{i}.md") for i in range(cs.MAX_RECORDS))
    assert cs.classify_raw(at_limit) == (
        DOCS_ONLY,
        f"all {cs.MAX_RECORDS} changed paths are allowlisted documents",
    )
    over = at_limit + record("M", "docs/one-more.md")
    assert cs.classify_raw(over) == (FULL, f"more than {cs.MAX_RECORDS} changed paths")


# --- main(): one line, JSON-quoted paths ----------------------------------------------


def _main(monkeypatch, capsys, data: bytes, argv: list[str] | None = None) -> tuple[int, str]:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    code = cs.main(argv or [])
    return code, capsys.readouterr().out


def test_main_prints_one_line_and_exits_zero_for_either_answer(monkeypatch, capsys):
    assert _main(monkeypatch, capsys, record("M", "README.md")) == (
        0,
        "docs-only: all 1 changed paths are allowlisted documents\n",
    )
    assert _main(monkeypatch, capsys, record("M", "Makefile")) == (
        0,
        'full: "Makefile" is not an allowlisted document\n',
    )


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        (
            "evil\n::set-output name=mode::docs-only.md",
            '"evil\\n::set-output name=mode::docs-only.md"',
        ),
        ("x\u2028y.md", '"x\\u2028y.md"'),
        ("café.md", '"caf\\u00e9.md"'),
        ('a"b.md', '"a\\"b.md"'),
    ],
    ids=["newline", "line-separator", "non-ascii", "quote"],
)
def test_main_quotes_a_path_so_it_cannot_start_a_second_line(monkeypatch, capsys, path, shown):
    code, out = _main(monkeypatch, capsys, record("M", path))
    assert code == 0
    assert out == f"full: {shown} is not an allowlisted document\n"
    assert out.count("\n") == 1 and out.isascii()


def test_main_refuses_a_ref_that_looks_like_an_option(monkeypatch, capsys):
    assert _main(monkeypatch, capsys, b"", ["--base=-x"]) == (
        0,
        "full: a ref may not start with '-'\n",
    )
    assert _main(monkeypatch, capsys, b"", ["--base", "HEAD", "--head=-x"]) == (
        0,
        "full: a ref may not start with '-'\n",
    )
    with pytest.raises(SystemExit) as raised:
        _main(monkeypatch, capsys, b"", ["--base", "-x"])
    assert raised.value.code == 2


# --- Functional: the real CLI against real git ----------------------------------------


def _git_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    return env


class Repo:
    def __init__(self, root: Path):
        self.root = root
        self.env = _git_env(root.parent)
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "readme\n")
        self.write("docs/GAPS.md", "gaps\n")
        self.write("services/a.py", "x = 1\n")
        self.commit("base")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def scope(self, base: str, head: str = "HEAD") -> str:
        return subprocess.run(
            [sys.executable, "-I", str(_SCRIPT_PATH), "--base", base, "--head", head],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path / "repo")


def test_cli_a_docs_edit_is_docs_only(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write("README.md", "changed\n")
    repo.write("docs/specs/new.md", "new\n")
    repo.commit("docs")
    assert repo.scope(base) == "docs-only: all 2 changed paths are allowlisted documents\n"


def test_cli_a_code_edit_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write("README.md", "changed\n")
    repo.write("services/a.py", "x = 2\n")
    repo.commit("mixed")
    assert repo.scope(base) == 'full: "services/a.py" is not an allowlisted document\n'


def test_cli_a_fragment_beside_a_document_is_docs_only_and_beside_code_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write("changelog.d/1234-a-fix.md", "- Fixed: a thing (#1234).\n")
    repo.write("docs/GAPS.md", "changed\n")
    repo.commit("fragment and doc")
    assert repo.scope(base) == "docs-only: all 2 changed paths are allowlisted documents\n"
    second = repo.git("rev-parse", "HEAD").strip()
    repo.write("changelog.d/1235-b-fix.md", "- Fixed: another thing (#1235).\n")
    repo.write("services/a.py", "x = 2\n")
    repo.commit("fragment and code")
    assert repo.scope(second) == 'full: "services/a.py" is not an allowlisted document\n'


def test_cli_an_empty_diff_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.commit("empty")
    assert repo.scope(base) == "full: no changed paths\n"


def test_cli_a_renamed_document_is_docs_only_and_a_rename_to_code_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    (repo.root / "process").mkdir()
    repo.git("mv", "docs/GAPS.md", "process/GAPS.md")
    repo.commit("move")
    assert repo.scope(base) == "docs-only: all 1 changed paths are allowlisted documents\n"
    second = repo.git("rev-parse", "HEAD").strip()
    repo.git("mv", "process/GAPS.md", "services/GAPS.md")
    repo.commit("move again")
    assert repo.scope(second) == 'full: "services/GAPS.md" is not an allowlisted document\n'


def test_cli_a_symlink_named_like_a_document_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    (repo.root / "docs" / "link.md").symlink_to("../services/a.py")
    repo.commit("symlink")
    assert repo.scope(base) == 'full: mode 000000 to 120000 on "docs/link.md"\n'


def test_cli_a_mode_only_change_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    (repo.root / "README.md").chmod(0o755)
    repo.commit("chmod")
    assert repo.scope(base) == 'full: mode 100644 to 100755 on "README.md"\n'


def test_cli_a_submodule_named_like_a_document_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{base},docs/sub.md")
    repo.git("commit", "-q", "-m", "gitlink")
    assert repo.scope(base) == 'full: mode 000000 to 160000 on "docs/sub.md"\n'


def test_cli_awkward_names_are_full_and_stay_on_one_line(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write("docs/two words.md", "x\n")
    repo.commit("space")
    assert repo.scope(base) == 'full: "docs/two words.md" is not an allowlisted document\n'
    second = repo.git("rev-parse", "HEAD").strip()
    repo.write("docs/line\nbreak.md", "x\n")
    repo.commit("newline")
    assert repo.scope(second) == 'full: "docs/line\\nbreak.md" is not an allowlisted document\n'
    third = repo.git("rev-parse", "HEAD").strip()
    repo.write("docs/über.md", "x\n")
    repo.write("-leading.md", "x\n")
    repo.commit("more")
    out = repo.scope(third)
    assert out.startswith("full: ") and out.count("\n") == 1 and out.isascii(), out


def test_cli_an_unknown_base_is_full(repo):
    assert repo.scope("no-such-ref") == 'full: could not diff "no-such-ref" to "HEAD"\n'


def test_cli_a_base_with_an_excluded_document_is_full(repo):
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write("docs/ENV_VARS.md", "x\n")
    repo.commit("env vars")
    assert repo.scope(base) == 'full: "docs/ENV_VARS.md" is not an allowlisted document\n'


# --- Functional: `make change-scope` through real make --------------------------------
# The target answers for committed changes plus a clean working tree: a gate builds
# from the working tree, so anything `git status --porcelain` prints is a full
# answer. An ignored file prints nothing there, so it is not seen (the stated limit).
# The checkout's real Makefile and script are copied into a scratch repository and
# committed with its base, so they are not themselves untracked changes.

_MAKEFILE = _REPO_ROOT / "Makefile"
_DIRTY = "full: the working tree has uncommitted or untracked changes\n"
_needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


class MakeRepo(Repo):
    def __init__(self, root: Path):
        super().__init__(root)
        (root / "scripts").mkdir()
        shutil.copy2(_MAKEFILE, root / "Makefile")
        shutil.copy2(_SCRIPT_PATH, root / "scripts" / "change_scope.py")
        self.base = self.commit("tooling")

    def make(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in self.env.items() if k not in ("MAKEFLAGS", "MFLAGS", "BASE")}
        return subprocess.run(
            ["make", "-s", "-C", str(cwd or self.root), "change-scope", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.fixture
def make_repo(tmp_path) -> MakeRepo:
    return MakeRepo(tmp_path / "repo")


def _answer(result: subprocess.CompletedProcess) -> tuple[int, str]:
    return result.returncode, result.stdout


@_needs_make
def test_make_a_committed_docs_edit_on_a_clean_tree_is_docs_only(make_repo):
    make_repo.write("docs/GAPS.md", "changed\n")
    make_repo.commit("docs")
    assert _answer(make_repo.make(f"BASE={make_repo.base}")) == (
        0,
        "docs-only: all 1 changed paths are allowlisted documents\n",
    )


@_needs_make
@pytest.mark.parametrize(
    "dirty",
    ["modified", "staged", "untracked", "deleted", "untracked-document"],
)
def test_make_a_dirty_working_tree_is_full_whatever_the_commits_are(make_repo, dirty):
    make_repo.write("docs/GAPS.md", "changed\n")
    make_repo.commit("docs")
    if dirty == "modified":
        make_repo.write("services/a.py", "x = 2\n")
    elif dirty == "staged":
        make_repo.write("services/a.py", "x = 2\n")
        make_repo.git("add", "services/a.py")
    elif dirty == "untracked":
        make_repo.write("services/b.py", "y = 1\n")
    elif dirty == "deleted":
        (make_repo.root / "services" / "a.py").unlink()
    else:
        make_repo.write("docs/NEW.md", "new\n")
    assert _answer(make_repo.make(f"BASE={make_repo.base}")) == (0, _DIRTY)


@_needs_make
def test_make_an_ignored_file_is_not_seen(make_repo):
    # The documented limit: `git status --porcelain` does not list ignored files.
    make_repo.write(".gitignore", "*.log\n")
    base = make_repo.commit("an ignore rule")
    make_repo.write("docs/GAPS.md", "changed\n")
    make_repo.commit("docs")
    make_repo.write("build.log", "ignored\n")
    assert make_repo.git("status", "--porcelain") == ""
    assert _answer(make_repo.make(f"BASE={base}")) == (
        0,
        "docs-only: all 1 changed paths are allowlisted documents\n",
    )


@_needs_make
def test_make_outside_a_work_tree_is_full(make_repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.copy2(_MAKEFILE, outside / "Makefile")
    make_repo.env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    result = make_repo.make("BASE=HEAD", cwd=outside)
    assert _answer(result) == (0, "full: could not read the working tree's status\n")


@_needs_make
def test_make_without_base_is_a_usage_error(make_repo):
    result = make_repo.make()
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage: make change-scope BASE=<ref>" in result.stderr
