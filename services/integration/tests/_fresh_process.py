"""Run a script against the service's app in a fresh Python process with a clean
environment.

The service reads its settings once, when `app.config` is imported, so a test of what
a setting does when the service starts (or of its default) imports the app in a new
process. That process gets no variable from the developer's shell: only `PATH`, the
values this suite's `conftest.py` sets for every test (`DB_SCHEMA`, `DATABASE_URL`,
`SECRET_KEY`, `RESERVATIONS_SERVICE_URL`, `INTERNAL_API_TOKEN`), `HERD_CONFIG_FILE`
naming a file that does not exist (so no `/etc/herd/config.json` on the host applies),
the bytecode settings `PYTHONPYCACHEPREFIX` and `PYTHONDONTWRITEBYTECODE` when set, and
the variables the test names. It runs in its own temporary directory, so no `.env`
file is read either, with the service's directory on `PYTHONPATH`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
_SUITE_VALUES = (
    "DB_SCHEMA",
    "DATABASE_URL",
    "SECRET_KEY",
    "RESERVATIONS_SERVICE_URL",
    "INTERNAL_API_TOKEN",
)
_BYTECODE = ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")


def clean_environment(workdir: Path, **settings: str) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SERVICE_DIR)}
    env.update({name: os.environ[name] for name in _SUITE_VALUES})
    env.update({name: os.environ[name] for name in _BYTECODE if name in os.environ})
    env["HERD_CONFIG_FILE"] = str(workdir / "no-config.json")
    env.update(settings)
    return env


def run_fresh(script: str, workdir: Path, *args: str, **settings: str) -> list[str]:
    """Run `script` with `python -c` in `workdir`, `args` as its `sys.argv[1:]` and
    `settings` added to its environment, and return its stdout lines; a non-zero
    exit fails with the end of its stderr."""
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=workdir,
        env=clean_environment(workdir, **settings),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()
