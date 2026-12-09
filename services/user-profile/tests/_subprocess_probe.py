"""Run a probe script against the user-profile service in a process of its own.

The rest of the suite imports `app.main` once, under the environment `conftest.py`
sets, so a setting the service reads at import, and the start its lifespan runs, are
not seen there. `run_probe` runs a probe with `python -c` in the service directory,
with this process's environment less `VIRTUAL_ENV`, updated by the probe's own
settings (a value of None removes the variable), and `HERD_CONFIG_FILE` naming a file
that does not exist, so only the environment configures the service, as compose does.
Nothing in the test process is patched: the probe imports the service by its module
path, `app.main`, as `uvicorn app.main:app` does, so the tests hold for any layout of
the service's own modules.

A probe prints one line `PROBE-RESULT <json>`; `run_probe` gives that object and every
line the process wrote to stdout and stderr.

`LIFESPAN` is code a probe can start with. Its `run_lifespan(app, during)` sends the
app the ASGI lifespan messages uvicorn sends (`lifespan.startup`, then
`lifespan.shutdown`), awaits `during()` once the app has answered
`lifespan.startup.complete`, and gives the types of the messages the app sent, the
class name and text of the exception the start raised (or None), and what `during`
returned.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
RESULT_MARKER = "PROBE-RESULT "

LIFESPAN = """
import asyncio
import json


async def run_lifespan(app, during=None):
    inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    sent = []
    outcome = {}

    async def receive():
        return inbox.pop(0)

    async def send(message):
        sent.append(message["type"])
        if message["type"] == "lifespan.startup.complete" and during is not None:
            outcome["during"] = await during()

    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}, "state": {}}
    error = None
    try:
        await app(scope, receive, send)
    except Exception as exc:
        error = [type(exc).__name__, str(exc)]
    return sent, error, outcome.get("during")


def report(result):
    print("PROBE-RESULT " + json.dumps(result), flush=True)
"""


def run_probe(code: str, env: dict[str, str | None], work_dir: Path) -> tuple[dict, list[str]]:
    """Run `code` in a process of its own with `env` applied, and give its
    `PROBE-RESULT` object and every line it wrote. `work_dir` holds the absent
    config file's name."""
    process_env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    process_env["HERD_CONFIG_FILE"] = str(work_dir / "absent-config.json")
    for key, value in env.items():
        if value is None:
            process_env.pop(key, None)
        else:
            process_env[key] = value
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SERVICE_DIR,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    lines = (result.stdout + result.stderr).splitlines()
    marker = [line for line in lines if line.startswith(RESULT_MARKER)]
    assert len(marker) == 1, lines
    return json.loads(marker[0].removeprefix(RESULT_MARKER)), lines
