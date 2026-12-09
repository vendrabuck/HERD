"""The FRR lab node's zebra pre-flight (issue #1837).

A nightly run lost zebra one second after the FRR node booted. staticd stayed
up, so every route a test configured was accepted and never installed, and the
three FRR feature tests failed on route assertions that said nothing about why.
The lab's healthcheck now asks zebra too (infra/nos-test/docker-compose.yml);
this is the second line, for a zebra that is down while the node still reads
healthy (the healthcheck turns a healthy node unhealthy only after its whole
`retries` window). `frr_zebra_up` in tests/nos_lab/conftest.py calls
`preflight_failure` once per session and fails every FRR test with its
message, so a zebra that is down before the session's first FRR test reads as
one plain sentence instead of several unrelated assertion failures; a zebra
that dies mid-session still shows up as failed route assertions.

What it asks: `docker exec nos-test-frr vtysh -c 'show ip route summary'`, the
same zebra-only command the healthcheck runs. vtysh prints "zebra is not
running" and exits 1 when zebra is down.

- Exit 0: zebra answers; no message.
- A non-zero exit whose output says "zebra is not running": "lab zebra is
  down: ...", naming zebra's log file in the node.
- Any other non-zero exit, a missing `docker`, or a probe that times out:
  "could not ask the lab's zebra whether it is up: ...". That is not proof
  zebra is down, so it is worded apart, and it fails the tests all the same.

The probe runs only when the FRR node's SSH port answers. An unreachable lab is
each suite's own precondition (a skip by default, a failure under
HERD_TEST_NOS_REQUIRED=1, with the `make nos-up` remedy), and this pre-flight
adds no second message to it.
"""

from __future__ import annotations

import os
import socket
import subprocess
from collections.abc import Callable

FRR_HOST = os.getenv("HERD_TEST_FRR_HOST", "127.0.0.1")
FRR_PORT = int(os.getenv("HERD_TEST_FRR_PORT", "2224"))
FRR_CONTAINER = "nos-test-frr"

ZEBRA_PROBE = ("vtysh", "-c", "show ip route summary")
ZEBRA_NOT_RUNNING = "zebra is not running"
ZEBRA_LOG = "/var/log/frr/zebra.log"
PROBE_TIMEOUT_SECONDS = 15


def frr_port_answers(host: str = FRR_HOST, port: int = FRR_PORT) -> bool:
    """Whether a TCP connection to the FRR node's SSH port opens within 1 s."""
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def zebra_down_reason(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """Empty when zebra answers the probe; otherwise the message, as above."""
    command = ["docker", "exec", FRR_CONTAINER, *ZEBRA_PROBE]
    shown = f"docker exec {FRR_CONTAINER} vtysh -c '{ZEBRA_PROBE[2]}'"
    try:
        result = run(command, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            f"could not ask the lab's zebra whether it is up: `{shown}` raised {type(exc).__name__}"
        )
    if result.returncode == 0:
        return ""
    output = " ".join(f"{result.stderr} {result.stdout}".split()) or "no output"
    if ZEBRA_NOT_RUNNING in output:
        return (
            f"lab zebra is down: `{shown}` exited {result.returncode}: {output}. "
            f"zebra's own log is {ZEBRA_LOG} in the node "
            "(`make _collect-nos-lab-diagnostics` copies it); `make nos-reset` reboots the lab."
        )
    return (
        f"could not ask the lab's zebra whether it is up: `{shown}` exited "
        f"{result.returncode}: {output}"
    )


def preflight_failure(
    reachable: Callable[[], bool] = frr_port_answers,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """The message `frr_zebra_up` fails the FRR tests with, or empty.

    Empty without probing zebra when the FRR node's SSH port does not answer.
    """
    if not reachable():
        return ""
    return zebra_down_reason(run)
