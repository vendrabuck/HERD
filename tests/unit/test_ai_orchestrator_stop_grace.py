"""Static pin: ai-orchestrator is given longer to stop than its own shutdown takes.

On SIGTERM the server waits for the requests in flight, cancels what is left, and runs the
lifespan's shutdown, which waits for the cancelled assistant turns to be recorded
(AI-TURN-12) and for the capped children (AI-UPLOAD-29). Each of the three has a bound of
its own, in three files. After `stop_grace_period` the runtime sends SIGKILL, and a turn
whose write landed is then lost with nothing to tell of it.

Read: the `--timeout-graceful-shutdown` of the image's CMD, the two constants, and compose's
`stop_grace_period`, a whole number of seconds. Not read: whether another compose file
or a deployment without compose replaces the command or the grace.
"""

import ast
import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE = REPO_ROOT / "services" / "ai-orchestrator"

# For the steps between the bounds, and a slow host.
MARGIN_SECONDS = 5


def _constant(module: str, name: str) -> float:
    for node in ast.parse((SERVICE / module).read_text()).body:
        if isinstance(node, ast.Assign) and [ast.unparse(t) for t in node.targets] == [name]:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{module} assigns no {name}")


def test_the_stop_grace_covers_every_bound_of_the_shutdown():
    command = json.loads(
        re.search(r"^CMD (\[.*\])$", (SERVICE / "Dockerfile").read_text(), re.M)[1]
    )
    in_flight = float(command[command.index("--timeout-graceful-shutdown") + 1])
    turns = _constant("app/routes/reservation_assistant.py", "TURNS_DRAIN_SECONDS")
    children = _constant("app/services/capped_child.py", "SHUTDOWN_DRAIN_SECONDS")

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    service = compose["services"]["ai-orchestrator"]
    assert "command" not in service
    grace = re.fullmatch(r"(\d+)s", service["stop_grace_period"])
    assert int(grace[1]) >= in_flight + turns + children + MARGIN_SECONDS
