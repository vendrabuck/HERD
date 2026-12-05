"""Pins for `make init` and scripts/init_env.py, the first-run `.env` (issue #1310).

The rules are the script's module docstring. What is pinned here:

- the script through its real command line, on temporary files only: a `.env` created
  from the real `.env.example` (mode 0600 under any umask, every byte but the filled
  values kept, no placeholder and no blank required value left), a second run that
  changes nothing (same bytes, same inode, same modification time) and prints no
  value, and existing files of every shape the issue names (empty, partly filled,
  CRLF, no final line end, duplicate keys, a value holding `=`, commented-out keys,
  inline comments, quotes, a multi-line quoted value, bytes that are not UTF-8, a
  symbolic link), with the mode of an existing file kept;
- which blanks are filled: the five values docker-compose.yml interpolates with no
  default always; SECRETS_KEK only in a file the run creates; the superadmin seed only
  where it holds a placeholder;
- the errors (a read-only directory, a missing template, a directory in place of the
  file, a file that appears while the script runs, no arguments) name paths and
  reasons only, write nothing, and leave no temporary file;
- output: each key it set is named, no generated value is printed but the superadmin
  password, printed once;
- the generated values: drawn from the `secrets` module, in an alphabet that needs no
  quoting in `.env`, in compose interpolation, or in the database URL, in each
  consumer's format (the KEK decodes to 32 bytes, AUTH_SECRET_KEY passes
  `herd_common.auth_settings` without the short-key warning, and real
  `docker compose config` renders a database URL that parses back to the generated
  user, password, and database);
- the required set is derived, not listed twice: the script's `always` entries are
  the values docker-compose.yml interpolates with no default and the config
  service's required keys; every value only the dev override supplies a default for
  is either filled or listed in NOT_FILLED; every `.env.example` placeholder has an
  entry and every entry has a line in `.env.example`. Detector tests feed variants to
  the same scans, in both directions;
- the Makefile: `init` is phony and in the help, runs the script on `.env` through
  real make in a scratch checkout (with a stub `docker` that must never be called),
  `make -n init` writes nothing, and nothing runs it implicitly (no rule lists it as a
  prerequisite, no recipe or workflow calls it); the script is in ROOT_PY and both
  ruff steps of ci.yml.

The service-side proofs (auth's and the secrets service's own Settings loaded from a
generated file through the compose environment block) are
services/auth/tests/test_make_init_settings.py and
services/secrets/tests/test_make_init_settings.py.

Limits of the implicit-run scan: it reads the Makefile's text (logical lines joined at
a trailing backslash), not make's database, so a prerequisite or a call built by a
variable or `$(eval ...)` is not seen; it reads every workflow file for the script's
name and for `make init`.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "init_env.py"
EXAMPLE = REPO_ROOT / ".env.example"
MAKEFILE = REPO_ROOT / "Makefile"
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
DEV_OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
CONFIG_SCHEMA = REPO_ROOT / "services" / "config" / "app" / "config_schema.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"

HAS_MAKE = shutil.which("make") is not None
REAL_DOCKER = shutil.which("docker")
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

needs_make = pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
not_root = pytest.mark.skipif(IS_ROOT, reason="root writes into a read-only directory")


def _load_script():
    spec = importlib.util.spec_from_file_location("init_env", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["init_env"] = module
    spec.loader.exec_module(module)
    return module


init_env = _load_script()

# The behavior tests below are written against these literal sets, never against
# ENTRIES, so a changed entry cannot rewrite the test's own expectation;
# test_the_entries_are_the_documented_sets ties ENTRIES to them.
ALWAYS = {
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "AUTH_SECRET_KEY",
    "INTERNAL_API_TOKEN",
}
NEW_FILE = {"SECRETS_KEK"}
SEED = {"SUPERADMIN_EMAIL", "SUPERADMIN_USERNAME", "SUPERADMIN_PASSWORD"}
RANDOM = {
    "POSTGRES_PASSWORD",
    "AUTH_SECRET_KEY",
    "INTERNAL_API_TOKEN",
    "SECRETS_KEK",
    "SUPERADMIN_PASSWORD",
}
ENTRY_SETS = {
    rule: {e.name for e in init_env.ENTRIES if e.fill_blank == rule}
    for rule in ("always", "new_file", "never")
}
SIGN_IN = "SUPERADMIN_PASSWORD"
EMAIL = "SUPERADMIN_EMAIL"
KEK = "SECRETS_KEK"
SAFE = re.compile(r"[A-Za-z0-9_-]+")
KEK_SHAPE = re.compile(r"[A-Za-z0-9]{43}=")

# A complete file: every entry set, so a run must change nothing.
COMPLETE = "".join(
    f"{name}=set-by-hand-{index}\n" for index, name in enumerate(sorted(ALWAYS | NEW_FILE | SEED))
)


# --- helpers -------------------------------------------------------------------------


def run_cli(*args: str, umask: int | None = None, cwd: Path | None = None):
    command = [sys.executable, "-I", str(SCRIPT), *args]
    if umask is not None:
        command = ["sh", "-c", f'umask {umask:03o}; exec "$@"', "sh", *command]
    return subprocess.run(command, capture_output=True, text=True, timeout=60, cwd=cwd)


def init(env_file: Path, example: Path = EXAMPLE, **kwargs):
    return run_cli("--env-file", str(env_file), "--example", str(example), **kwargs)


def values(path: Path) -> dict[str, str | None]:
    """The file as python-dotenv (the parser pydantic-settings uses) reads it."""
    return dotenv_values(stream=io.StringIO(path.read_bytes().decode("utf-8", "replace")))


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.startswith(".env.init-"))


def write(path: Path, data: str | bytes) -> Path:
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def without_values(text: str, names: set[str]) -> list[str]:
    """Each line, with the value of an assignment to one of `names` cut off, so two
    files can be compared byte for byte outside those values."""
    out = []
    for line in text.splitlines(keepends=True):
        match = re.match(r"^([ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=)", line)
        out.append(match.group(1) if match and match.group(2) in names else line)
    return out


# --- a .env created from the real template --------------------------------------------


def test_an_absent_file_is_created_from_the_template_with_mode_0600_under_any_umask(tmp_path):
    env_file = tmp_path / ".env"
    result = init(env_file, umask=0)
    assert result.returncode == 0, result.stderr
    assert mode(env_file) == 0o600
    assert result.stderr == ""
    assert f"make init: created {env_file} from {EXAMPLE}, mode 0600" in result.stdout
    assert leftovers(tmp_path) == []


def test_a_created_file_differs_from_the_template_only_in_the_values_it_filled(tmp_path):
    env_file = tmp_path / ".env"
    assert init(env_file).returncode == 0
    names = ALWAYS | NEW_FILE | SEED
    created = env_file.read_bytes().decode()
    template = EXAMPLE.read_bytes().decode()
    assert without_values(created, names) == without_values(template, names)
    changed = {
        line.split("=", 1)[0]
        for line, before in zip(created.splitlines(), template.splitlines(), strict=True)
        if line != before
    }
    assert changed == names


def test_after_init_on_the_template_nothing_required_is_unset_and_no_placeholder_is_left(
    tmp_path,
):
    env_file = tmp_path / ".env"
    assert init(env_file).returncode == 0
    loaded = values(env_file)
    for name in ALWAYS | NEW_FILE | SEED:
        assert loaded[name] and not init_env.is_unset(loaded[name]), name
    assert [name for name, value in loaded.items() if init_env.is_placeholder(value or "")] == []


def test_a_second_run_changes_nothing_and_prints_no_value(tmp_path):
    env_file = tmp_path / ".env"
    first = init(env_file)
    assert first.returncode == 0
    before = env_file.stat()
    data = env_file.read_bytes()
    second = init(env_file)
    assert second.returncode == 0, second.stderr
    after = env_file.stat()
    assert env_file.read_bytes() == data
    assert (after.st_ino, after.st_mtime_ns, mode(env_file)) == (
        before.st_ino,
        before.st_mtime_ns,
        0o600,
    )
    assert second.stdout == (
        f"make init: {env_file} already holds every value make init fills; nothing changed\n"
    )
    assert second.stderr == ""
    for name in RANDOM:
        assert values(env_file)[name] not in second.stdout


def test_the_first_run_names_each_key_and_prints_only_the_superadmin_password_once(tmp_path):
    env_file = tmp_path / ".env"
    result = init(env_file)
    loaded = values(env_file)
    for name in sorted(RANDOM):
        assert f"make init: generated {name}\n" in result.stdout
    for name in sorted((ALWAYS | NEW_FILE | SEED) - RANDOM):
        assert f"make init: set {name}={loaded[name]}\n" in result.stdout
    for name in RANDOM - {SIGN_IN}:
        assert loaded[name] not in result.stdout + result.stderr, name
    assert result.stdout.count(loaded[SIGN_IN]) == 1
    assert f"  password: {loaded[SIGN_IN]}\n" in result.stdout
    assert f"  email:    {loaded[EMAIL]}\n" in result.stdout
    assert result.stderr == ""


def test_two_runs_on_fresh_files_generate_different_values(tmp_path):
    one, two = tmp_path / "one.env", tmp_path / "two.env"
    assert init(one).returncode == 0 and init(two).returncode == 0
    for name in RANDOM:
        assert values(one)[name] != values(two)[name], name


# --- existing files ----------------------------------------------------------------


def test_a_partly_filled_file_keeps_every_set_value_and_gets_only_the_missing_ones(tmp_path):
    original = textwrap.dedent(
        """\
        # my notes, kept as they are
        UNKNOWN_KEY=keep me # and this comment
        POSTGRES_USER=lane
        export POSTGRES_DB="labdb"
        AUTH_SECRET_KEY='abc=def=ghi-value-with-equals-signs-0123456789'

        INTERNAL_API_TOKEN=
        SECRETS_KEK=YWJj
        SUPERADMIN_EMAIL=
        """
    )
    env_file = write(tmp_path / ".env", original)
    os.chmod(env_file, 0o640)
    result = init(env_file)
    assert result.returncode == 0, result.stderr
    loaded = values(env_file)
    token, password = loaded["INTERNAL_API_TOKEN"], loaded["POSTGRES_PASSWORD"]
    expected = original.replace("INTERNAL_API_TOKEN=\n", f"INTERNAL_API_TOKEN={token}\n")
    assert env_file.read_text() == expected + f"POSTGRES_PASSWORD={password}\n"
    assert re.fullmatch(r"[0-9a-f]{64}", token) and re.fullmatch(r"[0-9a-f]{64}", password)
    assert loaded["AUTH_SECRET_KEY"] == "abc=def=ghi-value-with-equals-signs-0123456789"
    assert mode(env_file) == 0o640
    assert result.stdout.splitlines() == [
        "make init: generated POSTGRES_PASSWORD",
        "make init: generated INTERNAL_API_TOKEN",
    ]


def test_crlf_line_ends_are_kept_on_every_line_filled_or_added(tmp_path):
    original = "# windows file\r\nPOSTGRES_USER=herd\r\nAUTH_SECRET_KEY=\r\nPOSTGRES_DB=herd\r\n"
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    data = env_file.read_bytes()
    assert b"\n" not in data.replace(b"\r\n", b"")
    text = data.decode()
    lines = text.split("\r\n")
    assert lines[:2] == ["# windows file", "POSTGRES_USER=herd"]
    assert lines[2].startswith("AUTH_SECRET_KEY=") and len(lines[2]) == len("AUTH_SECRET_KEY=") + 64
    assert lines[3] == "POSTGRES_DB=herd"
    assert [line.split("=")[0] for line in lines[4:-1]] == [
        "POSTGRES_PASSWORD",
        "INTERNAL_API_TOKEN",
    ]
    assert lines[-1] == ""


def test_a_file_without_a_final_line_end_keeps_it_missing_when_only_a_value_is_filled(tmp_path):
    original = "".join(
        f"{name}=x{index}\n" for index, name in enumerate(sorted(ALWAYS - {"AUTH_SECRET_KEY"}))
    )
    env_file = write(tmp_path / ".env", original + "AUTH_SECRET_KEY=")
    assert init(env_file).returncode == 0
    text = env_file.read_text()
    assert not text.endswith("\n")
    assert text.startswith(original + "AUTH_SECRET_KEY=")
    assert len(text) == len(original) + len("AUTH_SECRET_KEY=") + 64


def test_a_file_without_a_final_line_end_gets_one_before_appended_lines(tmp_path):
    original = "# no final line end\nPOSTGRES_USER=herd"
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    text = env_file.read_text()
    assert text.startswith(original + "\n")
    appended = text[len(original) + 1 :].splitlines(keepends=True)
    assert [line.split("=")[0] for line in appended] == sorted(
        ALWAYS - {"POSTGRES_USER"}, key=[e.name for e in init_env.ENTRIES].index
    )
    assert all(line.endswith("\n") for line in appended)


def test_an_empty_file_gets_the_required_values_only(tmp_path):
    env_file = write(tmp_path / ".env", "")
    result = init(env_file)
    assert result.returncode == 0
    assert set(values(env_file)) == ALWAYS
    assert "note: SECRETS_KEK is not set" in result.stdout
    assert "password:" not in result.stdout


def test_with_duplicate_keys_the_last_line_is_the_one_judged_and_filled(tmp_path):
    rest = "".join(
        f"{name}=x\n" for name in sorted(ALWAYS - {"AUTH_SECRET_KEY", "INTERNAL_API_TOKEN"})
    )
    original = (
        rest
        + "AUTH_SECRET_KEY=\n"
        + "AUTH_SECRET_KEY=already-set-by-the-last-line-0123456789abcdef\n"
        + "INTERNAL_API_TOKEN=first-line-set\n"
        + "INTERNAL_API_TOKEN=\n"
    )
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert result.returncode == 0
    token = values(env_file)["INTERNAL_API_TOKEN"]
    assert token not in ("", "first-line-set")
    assert (
        env_file.read_text()
        == original[: -len("INTERNAL_API_TOKEN=\n")] + f"INTERNAL_API_TOKEN={token}\n"
    )
    assert [line for line in result.stdout.splitlines() if "note:" not in line] == [
        "make init: generated INTERNAL_API_TOKEN"
    ]


def test_a_commented_out_key_is_not_a_value_and_its_comment_is_kept(tmp_path):
    rest = "".join(
        f"{name}=x\n" for name in sorted(ALWAYS - {"AUTH_SECRET_KEY", "INTERNAL_API_TOKEN"})
    )
    original = rest + "#AUTH_SECRET_KEY=\n# INTERNAL_API_TOKEN=old-value\n"
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    text = env_file.read_text()
    assert text.startswith(original)
    added = text[len(original) :].splitlines()
    assert [line.split("=")[0] for line in added] == ["AUTH_SECRET_KEY", "INTERNAL_API_TOKEN"]


def test_inline_comments_quotes_and_white_space_values_are_filled_in_place(tmp_path):
    original = (
        "AUTH_SECRET_KEY= # set me\n"
        'INTERNAL_API_TOKEN=""\n'
        "POSTGRES_PASSWORD='<db password>'\n"
        "POSTGRES_USER=   \n"
        "  export POSTGRES_DB=<db name> # trailing note\n"
    )
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    loaded = values(env_file)
    assert env_file.read_text() == (
        f"AUTH_SECRET_KEY={loaded['AUTH_SECRET_KEY']} # set me\n"
        f'INTERNAL_API_TOKEN="{loaded["INTERNAL_API_TOKEN"]}"\n'
        f"POSTGRES_PASSWORD='{loaded['POSTGRES_PASSWORD']}'\n"
        "POSTGRES_USER=herd\n"
        "  export POSTGRES_DB=herd # trailing note\n"
    )
    for name in ("AUTH_SECRET_KEY", "INTERNAL_API_TOKEN", "POSTGRES_PASSWORD"):
        assert re.fullmatch(r"[0-9a-f]{64}", loaded[name]), name


def test_lines_inside_a_multi_line_quoted_value_are_not_read_as_keys(tmp_path):
    rest = "".join(f"{name}=x\n" for name in sorted(ALWAYS - {"AUTH_SECRET_KEY"}))
    original = rest + 'NOTE="first line\nAUTH_SECRET_KEY=\nlast line"\n'
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    text = env_file.read_text()
    assert text.startswith(original)
    assert text[len(original) :].startswith("AUTH_SECRET_KEY=")
    loaded = values(env_file)
    assert loaded["NOTE"] == "first line\nAUTH_SECRET_KEY=\nlast line"
    assert len(loaded["AUTH_SECRET_KEY"]) == 64


def test_bytes_that_are_not_utf8_are_kept(tmp_path):
    head = b"# caf\xe9 \xff\xfe\nNOTE=\xc3(\n"
    rest = COMPLETE.replace("AUTH_SECRET_KEY=", "OLD_AUTH_SECRET_KEY=").encode()
    env_file = write(tmp_path / ".env", head + b"AUTH_SECRET_KEY=\n" + rest)
    assert init(env_file).returncode == 0
    value = values(env_file)["AUTH_SECRET_KEY"]
    assert len(value) == 64
    assert env_file.read_bytes() == head + f"AUTH_SECRET_KEY={value}\n".encode() + rest


def test_a_symbolic_link_is_kept_and_its_target_completed(tmp_path):
    target = write(tmp_path / "real.env", "POSTGRES_USER=herd\n")
    os.chmod(target, 0o600)
    link = tmp_path / ".env"
    link.symlink_to(target.name)
    assert init(link).returncode == 0
    assert link.is_symlink() and os.readlink(link) == target.name
    assert set(values(target)) == ALWAYS
    assert mode(target) == 0o600


@pytest.mark.parametrize("file_mode", [0o600, 0o640, 0o644])
def test_an_existing_file_keeps_its_mode(tmp_path, file_mode):
    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")
    os.chmod(env_file, file_mode)
    assert init(env_file).returncode == 0
    assert mode(env_file) == file_mode


# --- which blanks are filled -------------------------------------------------------


def test_a_blank_kek_in_an_existing_file_is_left_alone_with_a_note(tmp_path):
    original = COMPLETE.replace(f"{KEK}=set-by-hand", f"{KEK}=\nOLD_{KEK}=set-by-hand")
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert result.returncode == 0
    assert env_file.read_text() == original
    assert result.stdout.startswith(f"make init: {env_file} already holds every value")
    assert f"make init: note: {KEK} is not set in {env_file}." in result.stdout


def test_a_kek_placeholder_in_an_existing_file_is_filled(tmp_path):
    original = COMPLETE.replace(f"{KEK}=set-by-hand", f"{KEK}=<kek>\nOLD_{KEK}=set-by-hand")
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert result.returncode == 0
    assert KEK_SHAPE.fullmatch(values(env_file)[KEK])
    assert result.stdout.splitlines() == [f"make init: generated {KEK}"]


def test_a_blank_superadmin_seed_in_an_existing_file_is_left_alone(tmp_path):
    original = "".join(f"{name}=x\n" for name in sorted(ALWAYS | NEW_FILE)) + "".join(
        f"{name}=\n" for name in sorted(SEED)
    )
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert result.returncode == 0
    assert env_file.read_text() == original
    assert "password:" not in result.stdout


def test_a_superadmin_password_placeholder_beside_a_set_email_prints_that_email(tmp_path):
    original = (
        "".join(f"{name}=x\n" for name in sorted(ALWAYS | NEW_FILE))
        + "SUPERADMIN_EMAIL=lane@corp.local\nSUPERADMIN_USERNAME=lane\n"
        + "SUPERADMIN_PASSWORD=<super user password>\n"
    )
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert result.returncode == 0
    shown = values(env_file)[SIGN_IN]
    assert result.stdout.splitlines() == [
        f"make init: generated {SIGN_IN}",
        "make init: the superadmin account is created on the stack's first start.",
        "  email:    lane@corp.local",
        f"  password: {shown}",
        f"make init: this is the only time make init prints it; {env_file} keeps it as "
        "SUPERADMIN_PASSWORD.",
    ]


def test_a_superadmin_password_placeholder_beside_a_blank_email_says_what_else_it_needs(tmp_path):
    original = (
        "".join(f"{name}=x\n" for name in sorted(ALWAYS | NEW_FILE))
        + "SUPERADMIN_EMAIL=\nSUPERADMIN_PASSWORD=<pw>\n"
    )
    env_file = write(tmp_path / ".env", original)
    result = init(env_file)
    assert "it needs SUPERADMIN_EMAIL and SUPERADMIN_USERNAME set as well." in result.stdout
    assert "email:" not in result.stdout
    assert values(env_file)["SUPERADMIN_EMAIL"] == ""


def test_a_complete_file_is_not_written_at_all(tmp_path):
    env_file = write(tmp_path / ".env", COMPLETE)
    before = env_file.stat()
    result = init(env_file)
    assert result.returncode == 0
    after = env_file.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


# --- errors ------------------------------------------------------------------------


@not_root
def test_a_read_only_directory_without_the_file_is_a_clear_error_and_creates_nothing(tmp_path):
    directory = tmp_path / "locked"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        result = init(directory / ".env")
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == (
            f"make init: cannot write in {directory.resolve()}: Permission denied; "
            "nothing was changed\n"
        )
        assert list(directory.iterdir()) == []
    finally:
        directory.chmod(0o700)


@not_root
def test_a_read_only_directory_with_an_incomplete_file_changes_nothing(tmp_path):
    directory = tmp_path / "locked"
    directory.mkdir()
    env_file = write(directory / ".env", "POSTGRES_USER=herd\n")
    directory.chmod(0o500)
    try:
        result = init(env_file)
        assert result.returncode == 1
        assert result.stdout == ""
        assert "Permission denied; nothing was changed" in result.stderr
        assert env_file.read_text() == "POSTGRES_USER=herd\n"
        assert leftovers(directory) == []
    finally:
        directory.chmod(0o700)


@not_root
def test_a_read_only_directory_with_a_complete_file_is_fine(tmp_path):
    directory = tmp_path / "locked"
    directory.mkdir()
    env_file = write(directory / ".env", COMPLETE)
    directory.chmod(0o500)
    try:
        result = init(env_file)
        assert result.returncode == 0
        assert "nothing changed" in result.stdout
    finally:
        directory.chmod(0o700)


def test_a_missing_template_creates_nothing(tmp_path):
    result = init(tmp_path / ".env", tmp_path / "missing.example")
    assert result.returncode == 1
    assert result.stderr == (
        f"make init: {tmp_path / 'missing.example'} not found; "
        f"{tmp_path / '.env'} was not created\n"
    )
    assert list(tmp_path.iterdir()) == []


def test_a_directory_in_place_of_the_file_is_refused(tmp_path):
    (tmp_path / ".env").mkdir()
    result = init(tmp_path / ".env")
    assert result.returncode == 1
    assert result.stderr == f"make init: {tmp_path / '.env'} is not a regular file\n"


def test_without_both_paths_it_is_a_usage_error_and_touches_nothing(tmp_path):
    shutil.copy2(EXAMPLE, tmp_path / ".env.example")
    for args in ((), ("--env-file", ".env"), ("--example", ".env.example")):
        result = run_cli(*args, cwd=tmp_path)
        assert result.returncode == 2, args
        assert "required" in result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env.example"]


def test_a_file_that_appears_while_it_runs_is_never_replaced(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / ".env"

    def someone_else_writes_it(source, target):
        Path(target).write_text("THEIRS=1\n")
        raise FileExistsError(17, "File exists")

    monkeypatch.setattr(init_env.os, "link", someone_else_writes_it)
    status = init_env.main(["--env-file", str(env_file), "--example", str(EXAMPLE)])
    assert status == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"make init: {env_file} appeared while make init ran; nothing was written, run it again\n"
    )
    assert env_file.read_text() == "THEIRS=1\n"
    assert leftovers(tmp_path) == []


def test_without_hard_links_the_file_is_created_exclusively_with_mode_0600(
    tmp_path, monkeypatch, capsys
):
    env_file = tmp_path / ".env"

    def no_links(source, target):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(init_env.os, "link", no_links)
    old_umask = os.umask(0)
    try:
        status = init_env.main(["--env-file", str(env_file), "--example", str(EXAMPLE)])
    finally:
        os.umask(old_umask)
    assert status == 0
    capsys.readouterr()
    assert mode(env_file) == 0o600
    assert set(ALWAYS | NEW_FILE | SEED) <= set(values(env_file))
    assert leftovers(tmp_path) == []


# --- generated values --------------------------------------------------------------


@pytest.mark.parametrize("entry", [e for e in init_env.ENTRIES if e.random], ids=lambda e: e.name)
def test_every_generated_value_is_fresh_and_needs_no_quoting(entry):
    drawn = [entry.make() for _ in range(300)]
    assert len(set(drawn)) == len(drawn)
    for value in drawn:
        shape = KEK_SHAPE if entry.name == KEK else SAFE
        assert shape.fullmatch(value), entry.name
        assert not set(value) & set("$#'\"%@:/\\` \t\r\n<>+")


def test_each_value_has_its_consumer_s_format():
    for _ in range(100):
        assert len(base64.b64decode(init_env._b64_32_alnum(), validate=True)) == 32
        for name in ("POSTGRES_PASSWORD", "AUTH_SECRET_KEY", "INTERNAL_API_TOKEN"):
            value = next(e for e in init_env.ENTRIES if e.name == name).make()
            assert len(bytes.fromhex(value)) == 32, name
        assert 8 <= len(init_env._urlsafe_18()) <= 72


def test_the_values_are_drawn_from_the_secrets_module(monkeypatch):
    monkeypatch.setattr(init_env.secrets, "token_hex", lambda n: f"hex{n}")
    monkeypatch.setattr(init_env.secrets, "token_urlsafe", lambda n: f"url{n}")
    monkeypatch.setattr(init_env.secrets, "token_bytes", lambda n: bytes(range(n)))
    assert init_env._hex_32() == "hex32"
    assert init_env._urlsafe_18() == "url18"
    assert init_env._b64_32_alnum() == base64.b64encode(bytes(range(32))).decode()


def test_a_kek_draw_holding_plus_or_slash_is_drawn_again(monkeypatch):
    draws = iter([b"\xfb" * 32, b"\xff" * 32, bytes(range(32))])
    monkeypatch.setattr(init_env.secrets, "token_bytes", lambda n: next(draws))
    assert init_env._b64_32_alnum() == base64.b64encode(bytes(range(32))).decode()


def test_the_generated_auth_secret_passes_the_services_rule_without_the_short_key_warning(
    tmp_path, caplog
):
    from herd_common.auth_settings import validate_auth_secret

    env_file = tmp_path / ".env"
    assert init(env_file).returncode == 0
    value = values(env_file)["AUTH_SECRET_KEY"]
    with caplog.at_level(logging.WARNING, logger="herd_common.auth_settings"):
        assert validate_auth_secret(value) == value
    assert caplog.records == []


@pytest.mark.skipif(REAL_DOCKER is None, reason="docker is not installed")
def test_compose_renders_the_generated_file_into_a_database_url_that_parses_back(tmp_path):
    """Real `docker compose config` (rendering needs no daemon) reads the generated
    file the way `make up` does; the shell's own values of these names are removed so
    they cannot outrank the file."""
    env_file = tmp_path / ".env"
    assert init(env_file).returncode == 0
    generated = values(env_file)
    env = {
        k: v for k, v in os.environ.items() if k not in generated and k != "COMPOSE_PROJECT_NAME"
    }
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(BASE_COMPOSE),
            "-f",
            str(DEV_OVERRIDE),
            "-p",
            "herd-init-test",
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, "docker compose config failed"
    services = json.loads(result.stdout)["services"]
    url = make_url(services["auth"]["environment"]["DATABASE_URL"])
    assert (url.username, url.password, url.host, url.database) == (
        generated["POSTGRES_USER"],
        generated["POSTGRES_PASSWORD"],
        "postgres",
        generated["POSTGRES_DB"],
    )
    assert services["auth"]["environment"]["SECRET_KEY"] == generated["AUTH_SECRET_KEY"]
    assert services["secrets"]["environment"][KEK] == generated[KEK]
    assert (
        services["postgres"]["environment"]["POSTGRES_PASSWORD"] == generated["POSTGRES_PASSWORD"]
    )


# --- the required set is derived ----------------------------------------------------

_BARE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULTED = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?-([^}]*)\}")


def no_default_names(compose_text: str) -> set[str]:
    """Names a compose file interpolates with no default (`${NAME}`)."""
    return set(_BARE.findall(compose_text))


def override_only_names(base_text: str, override_text: str) -> set[str]:
    """Names the base file leaves empty (no default, or an empty one) that the dev
    override gives a non-empty default: values only `make up` supplies."""
    empty_in_base = no_default_names(base_text) | {
        name for name, default in _DEFAULTED.findall(base_text) if default == ""
    }
    supplied = {name for name, default in _DEFAULTED.findall(override_text) if default}
    return empty_in_base & supplied


def config_required_keys(schema_text: str) -> set[str]:
    namespace: dict = {}
    exec(compile(schema_text, str(CONFIG_SCHEMA), "exec"), namespace)  # data-only module
    return set(namespace["REQUIRED_KEYS"])


def template_assignments(example_text: str) -> dict[str, str]:
    """Uncommented `KEY=value` lines of the template, as python-dotenv reads them."""
    return {k: v or "" for k, v in dotenv_values(stream=io.StringIO(example_text)).items()}


def required_set_problems(base, override, schema, example, always, new_file, not_filled):
    problems = []
    required = no_default_names(base) | config_required_keys(schema)
    if always != required:
        problems.append(
            f"always entries {sorted(always)} are not the required set {sorted(required)}"
        )
    only_dev = override_only_names(base, override) - required
    if new_file & set(not_filled):
        problems.append(f"{sorted(new_file & set(not_filled))} both filled and not filled")
    if only_dev != new_file | set(not_filled):
        problems.append(
            f"values only the dev override supplies {sorted(only_dev)} are not exactly the "
            f"new_file entries plus NOT_FILLED {sorted(new_file | set(not_filled))}"
        )
    assignments = template_assignments(example)
    entry_names = always | new_file | SEED
    for name, value in sorted(assignments.items()):
        if init_env.is_placeholder(value) and name not in entry_names:
            problems.append(f"{name} holds a placeholder in .env.example and has no entry")
    for name in sorted(entry_names - set(assignments)):
        problems.append(f"{name} has no uncommented line in .env.example")
    return problems


REAL = {
    "base": BASE_COMPOSE.read_text(),
    "override": DEV_OVERRIDE.read_text(),
    "schema": CONFIG_SCHEMA.read_text(),
    "example": EXAMPLE.read_text(),
    "always": ENTRY_SETS["always"],
    "new_file": ENTRY_SETS["new_file"],
    "not_filled": init_env.NOT_FILLED,
}


def test_the_required_set_is_the_one_compose_and_the_config_service_require():
    assert required_set_problems(**REAL) == []
    assert set(init_env.NOT_FILLED) == {"CONFIG_ADMIN_PASSWORD"}


def test_the_entries_are_the_documented_sets():
    assert ENTRY_SETS == {"always": ALWAYS, "new_file": NEW_FILE, "never": SEED}
    assert {e.name for e in init_env.ENTRIES if e.random} == RANDOM
    assert len(init_env.ENTRIES) == len(ALWAYS | NEW_FILE | SEED)


def _with(**changes):
    return required_set_problems(**{**REAL, **changes})


def test_a_new_value_compose_requires_without_an_entry_fails():
    base = REAL["base"] + "\n# x: ${NEW_REQUIRED_TOKEN}\n"
    assert any("NEW_REQUIRED_TOKEN" in p for p in _with(base=base))


def test_a_new_required_config_key_without_an_entry_fails():
    schema = REAL["schema"].replace(
        'REQUIRED_KEYS = [f["key"] for f in CONFIG_SCHEMA if f["required"]]',
        'REQUIRED_KEYS = [f["key"] for f in CONFIG_SCHEMA if f["required"]] + ["NEW_KEY"]',
    )
    assert schema != REAL["schema"]
    assert any("NEW_KEY" in p for p in _with(schema=schema))


def test_a_new_value_only_the_dev_override_supplies_fails_until_it_is_decided():
    base = REAL["base"] + "\n# x: ${NEW_DEV_ONLY:-}\n"
    override = REAL["override"] + "\n# x: ${NEW_DEV_ONLY:-dev-value}\n"
    assert any("NEW_DEV_ONLY" in p for p in _with(base=base, override=override))
    decided = {**init_env.NOT_FILLED, "NEW_DEV_ONLY": "optional"}
    assert _with(base=base, override=override, not_filled=decided) == []


def test_a_new_value_with_a_real_default_needs_no_entry():
    base = REAL["base"] + "\n# x: ${NEW_OPTIONAL:-42}\n"
    override = REAL["override"] + "\n# x: ${NEW_OPTIONAL:-7}\n"
    assert _with(base=base, override=override) == []


def test_a_dropped_entry_fails():
    assert _with(always=ALWAYS - {"INTERNAL_API_TOKEN"}) != []
    assert _with(new_file=set()) != []


def test_a_new_template_placeholder_without_an_entry_fails_and_a_commented_one_does_not():
    assert any(
        "NEW_PLACEHOLDER" in p for p in _with(example=REAL["example"] + "NEW_PLACEHOLDER=<x>\n")
    )
    assert _with(example=REAL["example"] + "#NEW_PLACEHOLDER=<x>\n") == []


def test_an_entry_missing_from_the_template_fails():
    example = REAL["example"].replace("INTERNAL_API_TOKEN=", "#INTERNAL_API_TOKEN=")
    assert any("INTERNAL_API_TOKEN has no uncommented line" in p for p in _with(example=example))


# --- the Makefile ------------------------------------------------------------------


def logical_lines(text: str) -> list[str]:
    joined = re.sub(r"\\\n", " ", text)
    return joined.splitlines()


_INIT_WORD = r"(?<![\w.-])init(?![\w.-])"
_MAKE_CALL = re.compile(r"(?:\bmake\b|\$[({](?:MAKE|SUBMAKE)[)}])[^#\n]*" + _INIT_WORD)
_RULE = re.compile(r"^([^\t#=:][^=:]*?)::?(?![=])([^=]*)$")


def implicit_run_problems(makefile_text: str, workflows: dict[str, str]) -> list[str]:
    """Every way the scan sees `init` run other than typing `make init`."""
    problems = []
    for line in logical_lines(makefile_text):
        if line.lstrip().startswith("#"):
            continue
        code = line.split("#", 1)[0] if not line.startswith("\t") else line
        rule = _RULE.match(code)
        if rule and not line.startswith("\t"):
            targets = rule.group(1).split()
            if ".PHONY" in targets:
                continue
            prerequisites = rule.group(2).split("|")
            if any(re.search(_INIT_WORD, p) for p in prerequisites) and targets != ["init"]:
                problems.append(f"a rule lists init as a prerequisite: {line.strip()}")
        if line.startswith("\t") and _MAKE_CALL.search(line):
            problems.append(f"a recipe runs make init: {line.strip()}")
        if "init_env.py" in line and not (line.startswith("ROOT_PY :=") or line == INIT_RECIPE):
            problems.append(f"a line outside the init recipe runs the script: {line.strip()}")
    for name, text in sorted(workflows.items()):
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if re.search(r"\bmake\b[^#\n]*" + _INIT_WORD, line):
                problems.append(f"{name} runs make init")
            if "init_env.py" in line and "ruff" not in line:
                problems.append(f"{name} runs the script")
    return problems


INIT_RECIPE = "\t@python3 -I scripts/init_env.py --env-file .env --example .env.example"
WORKFLOW_TEXTS = {p.name: p.read_text() for p in sorted(WORKFLOWS.glob("*.yml"))}


def recipe_of(makefile_text: str, target: str) -> list[str]:
    lines = makefile_text.splitlines()
    start = next(i for i, line in enumerate(lines) if re.match(rf"^{re.escape(target)}:", line))
    out = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        out.append(line)
    return out


def test_the_init_target_runs_the_script_on_the_checkout_s_env_and_depends_on_nothing():
    text = MAKEFILE.read_text()
    [rule] = [line for line in text.splitlines() if line.startswith("init:")]
    assert rule.split("##")[0].strip() == "init:"
    assert recipe_of(text, "init") == [INIT_RECIPE]


def test_init_is_phony_and_in_the_help():
    text = MAKEFILE.read_text()
    phony = text.split(".PHONY:", 1)[1].split("\n\n", 1)[0].split()
    assert "init" in phony
    assert re.search(r"^init:.*## \S", text, re.M)


def test_nothing_runs_init_implicitly():
    assert implicit_run_problems(MAKEFILE.read_text(), WORKFLOW_TEXTS) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("dev: _assert-gateway-ports-free certs", "dev: _assert-gateway-ports-free init certs"),
        ("prod: _assert-gateway-ports-free certs", "prod: init _assert-gateway-ports-free certs"),
        (
            "_master-stack-up: _assert-gate-ports-free certs",
            "_master-stack-up: _assert-gate-ports-free certs | init",
        ),
        ("\tdocker compose up --build -d", "\t$(MAKE) init\n\tdocker compose up --build -d"),
        ("\tdocker compose up --build -d", "\t@make -s init && docker compose up --build -d"),
        (
            "\tdocker compose up --build -d",
            "\tpython3 scripts/init_env.py --env-file .env --example .env.example",
        ),
    ],
)
def test_a_makefile_that_runs_init_implicitly_fails(old, new):
    text = MAKEFILE.read_text()
    assert old in text
    assert implicit_run_problems(text.replace(old, new, 1), WORKFLOW_TEXTS) != []


def test_a_workflow_that_runs_init_fails():
    steps = {
        "x.yml": "      - run: make init\n",
        "y.yml": "      - run: python3 scripts/init_env.py\n",
    }
    assert len(implicit_run_problems(MAKEFILE.read_text(), steps)) == 2


@pytest.mark.parametrize(
    "added",
    [
        "# `make init` writes .env; nothing here runs it\n",
        "initialize-notes:  ## not init\n\t@echo make initialize\n",
        "certs-init: certs\n",
    ],
)
def test_text_that_only_mentions_init_passes(added):
    assert implicit_run_problems(MAKEFILE.read_text() + "\n" + added, WORKFLOW_TEXTS) == []


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line for line in MAKEFILE.read_text().splitlines() if line.startswith("ROOT_PY :=")
    )
    assert "scripts/init_env.py" in root_py.split()
    ruff_steps = [line for line in CI.read_text().splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/init_env.py" in line.split() for line in ruff_steps)


# --- real make in a scratch checkout -----------------------------------------------


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "herd-public"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    shutil.copy2(EXAMPLE, root / ".env.example")
    return root


def _make_env(tmp_path: Path) -> tuple[dict, Path]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    log = tmp_path / "docker-calls.log"
    stub = bin_dir / "docker"
    stub.write_text(f'#!/bin/sh\necho "docker $*" >> "{log}"\nexit 0\n')
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    for name in ("MAKEFLAGS", "MFLAGS", "COMPOSE_PROJECT_NAME", "HERD_GATEWAY_BIND"):
        env.pop(name, None)
    env.update(DOCKER_HOST=DEAD_DOCKER_HOST, HERD_BUILD="test", HERD_BUILD_DATE="")
    return env, log


def _make(root: Path, env: dict, *args: str):
    return subprocess.run(
        ["make", "-s", "-C", str(root), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@needs_make
def test_make_init_creates_the_checkout_s_env_and_calls_no_docker(tmp_path):
    root = _checkout(tmp_path)
    env, log = _make_env(tmp_path)
    first = _make(root, env, "init")
    assert first.returncode == 0, first.stderr
    assert "make init: created .env from .env.example, mode 0600" in first.stdout
    assert mode(root / ".env") == 0o600
    assert set(ALWAYS | NEW_FILE | SEED) <= set(values(root / ".env"))
    data = (root / ".env").read_bytes()
    second = _make(root, env, "init")
    assert second.returncode == 0
    assert "nothing changed" in second.stdout
    assert (root / ".env").read_bytes() == data
    assert not log.exists()


@needs_make
def test_a_dry_run_of_make_init_writes_nothing(tmp_path):
    root = _checkout(tmp_path)
    env, log = _make_env(tmp_path)
    result = subprocess.run(
        ["make", "-n", "-C", str(root), "init"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "scripts/init_env.py --env-file .env --example .env.example" in result.stdout
    assert not (root / ".env").exists()
    assert not log.exists()
