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
- a SIGINT, SIGTERM, SIGHUP, or SIGQUIT the moment the temporary file is created and
  during its write, and with no hard links the moment the new `.env` is created and
  during its write: with the script started with the signal at its default it stops
  the run, writes nothing, and leaves no temporary file and no empty or partial
  `.env`; started with it ignored, the signal stays ignored and the run completes.
  Each test sets the disposition its script starts with (`tests/unit/_signals.py`),
  so the result does not depend on what the pytest process inherited, and asserts the
  marker its hook writes after sending the signal, so a hook never reached fails;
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

import ast
import base64
import importlib.util
import io
import json
import logging
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

from tests.unit._signals import _started_with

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


SEED_NOTE = (
    "make init: note: the superadmin seed (SUPERADMIN_EMAIL, SUPERADMIN_USERNAME, "
    "SUPERADMIN_PASSWORD) is not complete in {env_file}, so a first start creates no "
    "superadmin. If the stack has none yet, set all three before its first start "
    "(FRESH_SETUP.md, step 2); if it has one, nothing is needed."
)


# --- helpers -------------------------------------------------------------------------


def run_cli(
    *args: str,
    umask: int | None = None,
    cwd: Path | None = None,
    env: dict | None = None,
    preexec_fn=None,
    prelude: str | None = None,
):
    """The script through its real command line. `prelude` is Python run before the
    script in the same process (through runpy), to reach a point inside a write."""
    if prelude is None:
        command = [sys.executable, "-I", str(SCRIPT), *args]
    else:
        boot = (
            f"{prelude}\nimport runpy, sys\nsys.argv = [{str(SCRIPT)!r}] + sys.argv[1:]\n"
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')"
        )
        command = [sys.executable, "-I", "-c", boot, *args]
    if umask is not None:
        command = ["sh", "-c", f'umask {umask:03o}; exec "$@"', "sh", *command]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=cwd,
        env=env,
        preexec_fn=preexec_fn,
    )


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
        SEED_NOTE.format(env_file=env_file),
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
    assert SEED_NOTE.format(env_file=env_file) + "\n" in result.stdout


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
        'AUTH_SECRET_KEY="" # set me\n'
        'INTERNAL_API_TOKEN=""\n'
        "POSTGRES_PASSWORD='<db password>'\n"
        "POSTGRES_USER=   \n"
        "  export POSTGRES_DB=<db name> # trailing note\n"
    )
    env_file = write(tmp_path / ".env", original)
    assert init(env_file).returncode == 0
    loaded = values(env_file)
    assert env_file.read_text() == (
        f'AUTH_SECRET_KEY="{loaded["AUTH_SECRET_KEY"]}" # set me\n'
        f'INTERNAL_API_TOKEN="{loaded["INTERNAL_API_TOKEN"]}"\n'
        f"POSTGRES_PASSWORD='{loaded['POSTGRES_PASSWORD']}'\n"
        "POSTGRES_USER=   herd\n"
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


@pytest.mark.parametrize("file_mode", [0o600, 0o640, 0o644, 0o755, 0o4750])
def test_an_existing_file_keeps_its_mode(tmp_path, file_mode):
    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")
    os.chmod(env_file, file_mode)
    assert init(env_file).returncode == 0
    assert mode(env_file) == file_mode


# --- every line shape, judged by what compose reads -------------------------------
#
# One row per shape of the POSTGRES_PASSWORD line (`{K}`), placed first in a file
# whose other four required values are set: what Docker Compose reads from it, and
# what make init must do. "fill" rows give the line after the run (`{V}` is the
# generated value); "keep" and "doubt" rows must leave the file byte for byte, and a
# "doubt" row must say so. test_compose_reads_every_shape_as_the_table_says checks the
# reading column against real `docker compose config`, before and after the run.

K = "POSTGRES_PASSWORD"
REST = "POSTGRES_USER=x\nPOSTGRES_DB=x\nAUTH_SECRET_KEY=x\nINTERNAL_API_TOKEN=x\n"
FILL, KEEP, DOUBT = "fill", "keep", "doubt"
SHAPES = [
    # id, line(s), what compose reads, action, line(s) after a fill
    ("empty", "{K}=\n", "", FILL, "{K}={V}\n"),
    ("spaces", "{K}=   \n", "", FILL, "{K}=   {V}\n"),
    ("tab", "{K}=\t\n", "", FILL, "{K}=\t{V}\n"),
    ("placeholder", "{K}=<x>\n", "<x>", FILL, "{K}={V}\n"),
    ("placeholder-with-spaces", "{K}=<db password>\n", "<db password>", FILL, "{K}={V}\n"),
    ("placeholder-after-space", "{K}= <x>\n", "<x>", FILL, "{K}= {V}\n"),
    ("placeholder-and-comment", "{K}=<x> # note\n", "<x>", FILL, "{K}={V} # note\n"),
    ("dq-placeholder", '{K}="<x>"\n', "<x>", FILL, '{K}="{V}"\n'),
    ("dq-padded-placeholder", '{K}=" <x> "\n', " <x> ", FILL, '{K}="{V}"\n'),
    ("dq-empty", '{K}=""\n', "", FILL, '{K}="{V}"\n'),
    ("sq-empty", "{K}=''\n", "", FILL, "{K}='{V}'\n"),
    ("dq-empty-and-comment", '{K}="" # c\n', "", FILL, '{K}="{V}" # c\n'),
    ("colon-empty", "{K}:\n", "", FILL, "{K}:{V}\n"),
    ("colon-space-empty", "{K}: \n", "", FILL, "{K}: {V}\n"),
    ("colon-placeholder", "{K}: <x>\n", "<x>", FILL, "{K}: {V}\n"),
    ("space-before-separator", "{K} =\n", "", FILL, "{K} ={V}\n"),
    ("export-empty", "export {K}=\n", "", FILL, "export {K}={V}\n"),
    ("bom-empty", "\ufeff{K}=\n", "", FILL, "\ufeff{K}={V}\n"),
    ("crlf-empty", "{K}=\r\n", "", FILL, "{K}={V}\r\n"),
    ("duplicate-last-empty", "{K}=keepme\n{K}=\n", "", FILL, "{K}=keepme\n{K}={V}\n"),
    ("colon", "{K}: keepme\n", "keepme", KEEP, None),
    ("colon-no-space", "{K}:keepme\n", "keepme", KEEP, None),
    ("space-colon", "{K} : keepme\n", "keepme", KEEP, None),
    ("export-colon", "export {K}: keepme\n", "keepme", KEEP, None),
    ("colon-then-equals", "{K}:=x\n", "=x", KEEP, None),
    ("bom", "\ufeff{K}=keepme\n", "keepme", KEEP, None),
    ("space-hash", "{K}= #keepme\n", "#keepme", KEEP, None),
    ("hash", "{K}=#keepme\n", "#keepme", KEEP, None),
    ("spaces-hash", "{K}=  #keepme\n", "#keepme", KEEP, None),
    ("tab-hash", "{K}=\t#keepme\n", "#keepme", KEEP, None),
    ("space-hash-words", "{K}= # set me\n", "# set me", KEEP, None),
    ("value-and-comment", "{K}=keepme # c\n", "keepme", KEEP, None),
    ("value-hash", "{K}=keepme#c\n", "keepme#c", KEEP, None),
    ("value-tab-hash", "{K}=keep\t#c\n", "keep\t#c", KEEP, None),
    ("trailing-spaces", "{K}=keep   \n", "keep", KEEP, None),
    ("sq-spaces", "{K}='  '\n", "  ", KEEP, None),
    ("dq-spaces", '{K}="  "\n', "  ", KEEP, None),
    ("sq-escaped-quote", "{K}='a\\'b'\n", "a'b", KEEP, None),
    ("sq-escaped-quote-runs-on", "{K}='a\\'\n{K}=\n'\n", "a'\n{K}=\n", KEEP, None),
    ("dq-escaped-quote", '{K}="a\\"b"\n', 'a"b', KEEP, None),
    ("sq-reference", "{K}='${UNDEFINED_X}'\n", "${UNDEFINED_X}", KEEP, None),
    ("quoted-quotes", "{K}='\"\"'\n", '""', KEEP, None),
    ("lt-only", "{K}=<abc\n", "<abc", KEEP, None),
    ("gt-only", "{K}=abc>\n", "abc>", KEEP, None),
    ("zero-width-space", "{K}=\u200b\n", "\u200b", KEEP, None),
    ("duplicate-last-set", "{K}=\n{K}=keepme\n", "keepme", KEEP, None),
    ("tab-before-key", "\t{K}=keepme\n", "keepme", KEEP, None),
    ("tab-before-value", "{K}=\tkeepme\n", "keepme", KEEP, None),
    ("spaces-around-separator", "{K} = keepme\n", "keepme", KEEP, None),
    ("export-tab", "export\t{K}=keepme\n", "keepme", KEEP, None),
    ("escaped-dollar", "{K}=a$$b\n", "a$b", KEEP, None),
    ("partial-reference", "{K}=pre${UNDEFINED_X}\n", "pre", KEEP, None),
    ("multi-line", '{K}="a\nb"\n', "a\nb", KEEP, None),
    ("reference", "{K}=${UNDEFINED_X}\n", "", DOUBT, None),
    ("bare-reference", "{K}=$UNDEFINED_X\n", "", DOUBT, None),
    ("dq-reference", '{K}="${UNDEFINED_X}"\n', "", DOUBT, None),
    ("no-separator", "{K}\n", "", DOUBT, None),
    ("export-no-separator", "export {K}\n", "", DOUBT, None),
]
SHAPE_IDS = [row[0] for row in SHAPES]
DOUBT_REASONS = {
    "no-separator": init_env.FROM_THE_ENVIRONMENT,
    "export-no-separator": init_env.FROM_THE_ENVIRONMENT,
}


def _shape_file(tmp_path: Path, lines: str) -> Path:
    return write(tmp_path / ".env", lines.replace("{K}", K) + REST)


@pytest.mark.parametrize(("shape", "lines", "reads", "action", "after"), SHAPES, ids=SHAPE_IDS)
def test_make_init_fills_exactly_the_shapes_compose_reads_as_unset(
    tmp_path, shape, lines, reads, action, after
):
    env_file = _shape_file(tmp_path, lines)
    original = env_file.read_bytes()
    result = init(env_file)
    assert result.returncode == 0, result.stderr
    if action == FILL:
        assert f"make init: generated {K}\n" in result.stdout
        text = env_file.read_bytes().decode()
        [value] = re.findall(r"[0-9a-f]{64}", text)
        assert text == after.replace("{K}", K).replace("{V}", value) + REST
        assert init_env.is_unset(reads)
    else:
        assert env_file.read_bytes() == original
        assert "generated" not in result.stdout
    reason = DOUBT_REASONS.get(shape, init_env.FROM_ANOTHER_VARIABLE)
    left = f"make init: left {K}: {reason}; check it by hand\n"
    assert (left in result.stdout) == (action == DOUBT)
    if action == KEEP:
        assert not init_env.is_unset(reads)


def compose_reads(tmp_path: Path, env_file: Path) -> str:
    """POSTGRES_PASSWORD as real `docker compose config` reads it from `env_file`,
    with the names the rows use removed from the environment."""
    compose = tmp_path / "compose.yml"
    compose.write_text(
        f'services:\n  x:\n    image: busybox\n    environment:\n      P: "[${{{K}}}]"\n'
    )
    env = {k: v for k, v in os.environ.items() if k not in {K, "UNDEFINED_X"}}
    env.pop("COMPOSE_PROJECT_NAME", None)
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(compose),
            "-p",
            "herd-init-shape",
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    rendered = json.loads(result.stdout)["services"]["x"]["environment"]["P"]
    # `config` writes a literal `$` as `$$`.
    return rendered[1:-1].replace("$$", "$")


@pytest.mark.skipif(REAL_DOCKER is None, reason="docker is not installed")
@pytest.mark.parametrize(("shape", "lines", "reads", "action", "after"), SHAPES, ids=SHAPE_IDS)
def test_compose_reads_every_shape_as_the_table_says(tmp_path, shape, lines, reads, action, after):
    env_file = _shape_file(tmp_path, lines)
    reads = reads.replace("{K}", K)
    assert compose_reads(tmp_path, env_file) == reads
    assert init(env_file).returncode == 0
    if action == FILL:
        [value] = re.findall(r"[0-9a-f]{64}", env_file.read_text())
        assert compose_reads(tmp_path, env_file) == value
    else:
        assert compose_reads(tmp_path, env_file) == reads


def test_a_cr_only_final_line_end_is_read_and_kept(tmp_path):
    env_file = write(tmp_path / ".env", REST + f"{K}=\r")
    assert init(env_file).returncode == 0
    text = env_file.read_bytes().decode()
    [value] = re.findall(r"[0-9a-f]{64}", text)
    assert text == REST + f"{K}={value}\r"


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


def test_a_failed_write_leaves_no_temporary_file(tmp_path):
    """RLIMIT_FSIZE makes the temporary file's write fail with EFBIG after the file
    exists (SIGXFSZ ignored, so the write returns the error instead of killing)."""

    def small_files():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (64, 64))

    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")
    os.chmod(env_file, 0o644)
    result = init(env_file, preexec_fn=small_files)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        f"make init: cannot write in {tmp_path.resolve()}: File too large; nothing was changed\n"
    )
    assert env_file.read_text() == "POSTGRES_USER=herd\n"
    assert leftovers(tmp_path) == []
    created = tmp_path / "new"
    created.mkdir()
    assert init(created / ".env", preexec_fn=small_files).returncode == 1
    assert list(created.iterdir()) == []


# The signal tests send a signal to the script's own process at a named point of a
# write. `run_cli`'s prelude replaces one function the script calls at that point with
# a wrapper that sends the signal and then, in a `finally`, writes a marker file, so
# the marker exists once the signal was sent, whether the script's handler raised
# right there or the signal waited (held, or ignored). Every signal test asserts the
# marker, so a test whose hook was never reached fails instead of passing without a
# signal. The hook points are implementation details of scripts/init_env.py: when the
# script stops calling the hooked function at a point (`os.fsync` replaced by
# `os.fdatasync`, say, or the files created by another call than `os.open`), point
# the hook in `_HOOKS` at what it calls there now.
_SEND = """
import os, signal
def _send():
    try:
        os.kill(os.getpid(), signal.{name})
    finally:
        open({marker!r}, "w").close()
"""

# The nth call of os.fsync: the first is the temporary file's, the second (with no
# hard links) the exclusively created `.env`'s; the signal lands while that file's
# content is written.
_IN_FSYNC = """
_real_fsync = os.fsync
_fsyncs = []
def _fsync(fd):
    _fsyncs.append(fd)
    if len(_fsyncs) == {nth}:
        os.fsync = _real_fsync
        _send()
    return _real_fsync(fd)
os.fsync = _fsync
"""

# Right after os.open has created the named file (the temporary file inside
# tempfile.mkstemp, or the exclusively created `.env`), before the script has the
# descriptor: the gap between a file's creation and the code that removes it.
_AFTER_OPEN = """
_real_open = os.open
def _open(path, flags, mode=0o777, *, dir_fd=None):
    fd = _real_open(path, flags, mode, dir_fd=dir_fd)
    if os.path.basename(os.fspath(path)).{test}:
        os.open = _real_open
        _send()
    return fd
os.open = _open
"""

# The file system has no hard links: the script creates the new `.env` with O_EXCL.
_NO_LINKS = """
def _no_links(source, target):
    raise PermissionError(1, "Operation not permitted")
os.link = _no_links
"""

_HOOKS = {
    "temporary-file-created": _AFTER_OPEN.format(test="startswith('.env.init-')"),
    "temporary-file-fsync": _IN_FSYNC.format(nth=1),
    "exclusive-file-created": _NO_LINKS + _AFTER_OPEN.format(test="__eq__('.env')"),
    "exclusive-file-fsync": _NO_LINKS + _IN_FSYNC.format(nth=2),
}
_TEMPORARY_POINTS = ["temporary-file-created", "temporary-file-fsync"]
_EXCLUSIVE_POINTS = ["exclusive-file-created", "exclusive-file-fsync"]

_STOP_SIGNALS = ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"]


def _prelude(name: str, point: str, marker: Path) -> str:
    return _SEND.format(name=name, marker=str(marker)) + _HOOKS[point]


def _start(name: str, disposition):
    """`_started_with`, and no core file: a SIGQUIT the script failed to handle would
    otherwise be free to dump one in the test's working directory."""
    started = _started_with(name, disposition)

    def prepare() -> None:
        started()
        resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))

    return prepare


def _signalled(tmp_path: Path, env_file: Path, name: str, point: str, disposition, tag: str):
    """The script on `env_file`, sent `name` at `point`, started with `name` at
    `disposition`; asserts the signal was sent."""
    marker = tmp_path / f"sent-{tag}"
    result = run_cli(
        "--env-file",
        str(env_file),
        "--example",
        str(EXAMPLE),
        prelude=_prelude(name, point, marker),
        preexec_fn=_start(name, disposition),
    )
    assert marker.exists(), (
        f"no marker from the hook at {point} (status {result.returncode}): the hook was "
        "never reached, or the signal ended the script before any cleanup ran"
    )
    return result


@pytest.mark.parametrize("point", _TEMPORARY_POINTS)
@pytest.mark.parametrize("name", _STOP_SIGNALS)
def test_a_signal_during_the_write_leaves_no_temporary_file(tmp_path, name, point):
    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")
    os.chmod(env_file, 0o644)
    result = _signalled(tmp_path, env_file, name, point, signal.SIG_DFL, "existing")
    assert result.returncode == 128 + getattr(signal, name), result.stderr
    assert result.stderr == "make init: interrupted\n"
    assert env_file.read_text() == "POSTGRES_USER=herd\n"
    assert leftovers(tmp_path) == []
    created = tmp_path / "new"
    created.mkdir()
    fresh = _signalled(tmp_path, created / ".env", name, point, signal.SIG_DFL, "new")
    assert fresh.returncode == 128 + getattr(signal, name), fresh.stderr
    assert fresh.stderr == "make init: interrupted\n"
    assert list(created.iterdir()) == []


@pytest.mark.parametrize("point", _TEMPORARY_POINTS)
@pytest.mark.parametrize("name", _STOP_SIGNALS)
def test_a_signal_ignored_when_it_starts_stays_ignored_and_the_run_completes(tmp_path, name, point):
    # The same signal at the same point, to a script started with it ignored (the
    # SIGINT and SIGQUIT of a command a shell without job control runs with `&`, a
    # `nohup` SIGHUP): it stops nothing, and the run writes the file and ends as it
    # would have without it.
    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")
    os.chmod(env_file, 0o644)
    result = _signalled(tmp_path, env_file, name, point, signal.SIG_IGN, "existing")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    filled = values(env_file)
    assert filled["POSTGRES_USER"] == "herd"
    assert all(filled[key] for key in ALWAYS)
    assert mode(env_file) == 0o644
    assert leftovers(tmp_path) == []
    created = tmp_path / "new"
    created.mkdir()
    fresh = _signalled(tmp_path, created / ".env", name, point, signal.SIG_IGN, "new")
    assert fresh.returncode == 0, fresh.stderr
    assert sorted(p.name for p in created.iterdir()) == [".env"]
    assert mode(created / ".env") == 0o600
    assert all(values(created / ".env")[key] for key in ALWAYS | NEW_FILE)


@pytest.mark.parametrize("disposition", ["default", "ignored"])
@pytest.mark.parametrize("point", _EXCLUSIVE_POINTS)
@pytest.mark.parametrize("name", _STOP_SIGNALS)
def test_without_hard_links_a_signal_leaves_no_empty_or_partial_file(
    tmp_path, name, point, disposition
):
    # With no hard links the new `.env` itself is created first and then written. A
    # signal at its default, from the moment the file exists to its last fsync, stops
    # the run and leaves no `.env` and no temporary file; one the script started with
    # ignored stops nothing, and the run writes the whole file.
    created = tmp_path / "new"
    created.mkdir()
    ignored = disposition == "ignored"
    how = signal.SIG_IGN if ignored else signal.SIG_DFL
    result = _signalled(tmp_path, created / ".env", name, point, how, "new")
    if ignored:
        assert result.returncode == 0, result.stderr
        assert sorted(p.name for p in created.iterdir()) == [".env"]
        assert mode(created / ".env") == 0o600
        assert all(values(created / ".env")[key] for key in ALWAYS | NEW_FILE)
    else:
        assert result.returncode == 128 + getattr(signal, name), result.stderr
        assert result.stderr == "make init: interrupted\n"
        assert list(created.iterdir()) == []


@pytest.mark.parametrize("appears", ["file", "link"])
def test_without_hard_links_a_file_or_link_that_appears_is_never_written(
    tmp_path, monkeypatch, capsys, appears
):
    env_file = tmp_path / ".env"
    victim = write(tmp_path / "victim", "VICTIM=1\n")

    def no_links_and_someone_writes(source, target):
        if appears == "file":
            Path(target).write_text("THEIRS=1\n")
        else:
            Path(target).symlink_to(victim)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(init_env.os, "link", no_links_and_someone_writes)
    status = init_env.main(["--env-file", str(env_file), "--example", str(EXAMPLE)])
    assert status == 1
    assert capsys.readouterr().err == (
        f"make init: {env_file} appeared while make init ran; nothing was written, run it again\n"
    )
    assert victim.read_text() == "VICTIM=1\n"
    if appears == "file":
        assert env_file.read_text() == "THEIRS=1\n"
    else:
        assert env_file.is_symlink()
    assert leftovers(tmp_path) == []


def test_a_failed_replace_prints_no_file_data(tmp_path, monkeypatch, capsys):
    env_file = write(tmp_path / ".env", "POSTGRES_USER=herd\n")

    def refused(source, target):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(init_env.os, "replace", refused)
    status = init_env.main(["--env-file", str(env_file), "--example", str(EXAMPLE)])
    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    assert captured.err == f"make init: cannot replace {env_file}: Input/output error\n"
    assert env_file.read_text() == "POSTGRES_USER=herd\n"
    assert leftovers(tmp_path) == []


def test_a_failed_exclusive_create_prints_no_file_data_and_leaves_no_file(
    tmp_path, monkeypatch, capsys
):
    env_file = tmp_path / ".env"
    real_fsync = os.fsync
    calls = []

    def no_links(source, target):
        raise PermissionError(1, "Operation not permitted")

    def second_fsync_fails(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(init_env.os, "link", no_links)
    monkeypatch.setattr(init_env.os, "fsync", second_fsync_fails)
    status = init_env.main(["--env-file", str(env_file), "--example", str(EXAMPLE)])
    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    assert captured.err == f"make init: cannot write {env_file}: No space left on device\n"
    assert list(tmp_path.iterdir()) == []


def _git_env(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_written_file_git_would_stage_gets_a_warning(tmp_path):
    env = _git_env(tmp_path)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True, timeout=60)
    result = init(repo / ".env", env=env)
    assert result.returncode == 0
    warning = (
        f"make init: WARNING: git does not ignore {repo / '.env'}, so `git add -A` would "
        "commit the credentials in it; add it to an ignore file (make init edits none).\n"
    )
    assert result.stdout.endswith(warning)
    assert sorted(p.name for p in repo.iterdir()) == [".env", ".git"]
    # A second run writes nothing, so it warns about nothing.
    assert "WARNING" not in init(repo / ".env", env=env).stdout


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_written_file_git_ignores_gets_no_warning(tmp_path):
    env = _git_env(tmp_path)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True, timeout=60)
    write(repo / ".gitignore", ".env\n")
    result = init(repo / ".env", env=env)
    assert result.returncode == 0
    assert "WARNING" not in result.stdout
    assert (repo / ".gitignore").read_text() == ".env\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_outside_a_repository_there_is_no_warning(tmp_path):
    env = {**_git_env(tmp_path), "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    outside = tmp_path / "plain"
    outside.mkdir()
    result = init(outside / ".env", env=env)
    assert result.returncode == 0
    assert "WARNING" not in result.stdout


def test_without_git_there_is_no_warning(tmp_path):
    env = {**_git_env(tmp_path), "PATH": str(tmp_path / "no-tools")}
    result = init(tmp_path / ".env", env=env)
    assert result.returncode == 0
    assert "WARNING" not in result.stdout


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

_REF = re.compile(
    r"\$\$|\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)(?P<op>:?[-?])?(?P<arg>[^}]*)\}"
    r"|\$(?P<bare>[A-Za-z_][A-Za-z0-9_]*)"
)
# Names a reference may use that compose or the shell supply, never `.env`.
PROVIDED_ELSEWHERE = {"COMPOSE_PROJECT_NAME", "HOME", "PWD", "USER"}


def references(text: str):
    """(name, operator, argument) of each interpolation: operator is "" for
    `${NAME}` and `$NAME`, else `-`, `:-`, `?`, or `:?`; `$$` is a literal `$`."""
    for match in _REF.finditer(text):
        if match.group("bare"):
            yield match.group("bare"), "", ""
        elif match.group("braced"):
            yield match.group("braced"), match.group("op") or "", match.group("arg")


def _requires(op: str, arg: str) -> bool:
    """A reference compose renders empty, or refuses, when the name is unset."""
    return op in ("", "?", ":?") or (op in ("-", ":-") and arg == "")


def compose_required_names(compose_text: str) -> set[str]:
    """`${NAME}`, `$NAME`, `${NAME?msg}`, and `${NAME:?msg}` anywhere in the file."""
    return {n for n, op, _ in references(compose_text) if op in ("", "?", ":?")}


def settings_required_fields(service: str) -> set[str]:
    """Upper-cased Settings fields with no default in services/<service>/app/config.py."""
    path = REPO_ROOT / "services" / service / "app" / "config.py"
    if not path.is_file():
        return set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.ClassDef) and node.name == "Settings":
            return {
                item.target.id.upper()
                for item in node.body
                if isinstance(item, ast.AnnAssign)
                and isinstance(item.target, ast.Name)
                and item.value is None
            }
    return set()


def settings_required_names(compose_text: str) -> set[str]:
    """Names referenced with no default, or an empty one, by an environment entry
    that a service's Settings requires (no default in its Settings class)."""
    names = set()
    for service, spec in (yaml.safe_load(compose_text).get("services") or {}).items():
        required = settings_required_fields(service)
        environment = (spec or {}).get("environment") or {}
        if isinstance(environment, list):
            environment = dict(item.split("=", 1) for item in environment if "=" in item)
        for key, value in environment.items():
            if key.upper() in required:
                names |= {n for n, op, arg in references(str(value)) if _requires(op, arg)}
    return names


def override_only_names(base_text: str, override_text: str) -> set[str]:
    """Names the base file leaves empty (no default, or an empty one) that the dev
    override gives a non-empty default: values only `make up` supplies."""
    empty_in_base = {n for n, op, arg in references(base_text) if _requires(op, arg)}
    supplied = {n for n, op, arg in references(override_text) if op in ("-", ":-") and arg}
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
    excluded = set(not_filled)
    required = (
        compose_required_names(base) | settings_required_names(base) | config_required_keys(schema)
    ) - PROVIDED_ELSEWHERE
    missing = required - excluded - always
    if missing:
        problems.append(
            f"required but not filled by make init: {sorted(missing)}; add an entry to "
            "ENTRIES or exclude it in NOT_FILLED with the reason"
        )
    extra = always - required
    if extra:
        problems.append(f"filled as required but nothing read requires them: {sorted(extra)}")
    only_dev = override_only_names(base, override) - required
    if new_file & excluded:
        problems.append(f"both filled and in NOT_FILLED: {sorted(new_file & excluded)}")
    undecided = only_dev - new_file - excluded
    if undecided:
        problems.append(
            f"only the dev override supplies {sorted(undecided)}: add an entry to ENTRIES "
            "or exclude it in NOT_FILLED with the reason"
        )
    if new_file - only_dev:
        problems.append(
            f"new_file entries the override does not supply: {sorted(new_file - only_dev)}"
        )
    stale = excluded - required - only_dev
    if stale:
        problems.append(f"NOT_FILLED names nothing read requires: {sorted(stale)}")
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


AUTH_DB_URL = "DATABASE_URL: postgresql+asyncpg://${POSTGRES_USER}:"


@pytest.mark.parametrize(
    "added",
    [
        "\n# x: ${NEW_REQUIRED_TOKEN}\n",
        "\n# x: ${NEW_REQUIRED_TOKEN:?set it}\n",
        "\n# x: ${NEW_REQUIRED_TOKEN?set it}\n",
        "\n# x: $NEW_REQUIRED_TOKEN\n",
    ],
)
def test_a_new_value_compose_requires_without_an_entry_fails(added):
    problems = _with(base=REAL["base"] + added)
    assert problems == [
        "required but not filled by make init: ['NEW_REQUIRED_TOKEN']; add an entry to "
        "ENTRIES or exclude it in NOT_FILLED with the reason"
    ]
    excluded = {**init_env.NOT_FILLED, "NEW_REQUIRED_TOKEN": "set elsewhere"}
    assert _with(base=REAL["base"] + added, not_filled=excluded) == []


@pytest.mark.parametrize("reference", ["${NEW_DB_USER:-}", "${NEW_DB_USER-}", "${NEW_DB_USER}"])
def test_a_value_a_service_s_settings_require_through_an_empty_default_fails(reference):
    """An environment entry the auth Settings require (DATABASE_URL has no default)
    that refers to a new name with an empty default is a required value too."""
    base = REAL["base"]
    assert base.count(AUTH_DB_URL) >= 1
    changed = base.replace(AUTH_DB_URL, AUTH_DB_URL.replace("${POSTGRES_USER}", reference), 1)
    assert any("NEW_DB_USER" in p for p in _with(base=changed))


def test_a_new_value_with_a_real_default_in_a_required_entry_needs_no_entry():
    base = REAL["base"].replace(
        AUTH_DB_URL, AUTH_DB_URL.replace("${POSTGRES_USER}", "${POSTGRES_USER}${NEW_SUFFIX:-x}"), 1
    )
    assert _with(base=base) == []


@pytest.mark.parametrize(
    "added",
    ["\n# x: ${HOME}/.ssh:/root/.ssh:ro\n", "\n# x: $${NOT_A_REFERENCE}\n", "\n# x: $$PATH\n"],
)
def test_names_the_shell_supplies_and_escaped_dollars_need_no_entry(added):
    assert _with(base=REAL["base"] + added) == []


def test_a_required_value_written_in_another_form_still_counts():
    base = REAL["base"].replace("${POSTGRES_USER}", "${POSTGRES_USER:?run make init}")
    assert base != REAL["base"]
    assert _with(base=base) == []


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
    assert _with(base=base, override=override) == [
        "only the dev override supplies ['NEW_DEV_ONLY']: add an entry to ENTRIES or "
        "exclude it in NOT_FILLED with the reason"
    ]
    decided = {**init_env.NOT_FILLED, "NEW_DEV_ONLY": "optional"}
    assert _with(base=base, override=override, not_filled=decided) == []


def test_a_new_value_with_a_real_default_needs_no_entry():
    base = REAL["base"] + "\n# x: ${NEW_OPTIONAL:-42}\n"
    override = REAL["override"] + "\n# x: ${NEW_OPTIONAL:-7}\n"
    assert _with(base=base, override=override) == []


def test_a_dropped_or_stale_entry_fails():
    assert _with(always=ALWAYS - {"INTERNAL_API_TOKEN"}) != []
    assert _with(always=ALWAYS | {"NOT_REQUIRED"}) != []
    assert _with(new_file=set()) != []
    assert _with(not_filled={**init_env.NOT_FILLED, "NOTHING_READS_THIS": "x"}) != []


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
