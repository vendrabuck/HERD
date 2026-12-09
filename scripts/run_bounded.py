"""Run a command in a process group of its own that ends with it, under an optional bound.

Usage: python3 -I scripts/run_bounded.py [--seconds N] [--grace G] --name NAME -- COMMAND...

Every backend suite target of the Makefile starts its suite through this script (issue
#1742): test-root, test-restarter, test-ai-mock, each test-<svc> (test-integration-service
for integration) and coverage-<svc>, coverage-restarter, and coverage-ai-mock `exec` it
in front of the suite's command (the Makefile's SUITE_BOUND, which adds `--seconds` only
when SUITE_SECONDS is on make's command line), and the `test` and `coverage` loops run
as a shell of their own under it (SUITE_LOOP), each of their suites started through it
too. The release gate (`make everything`) runs its backend suites at once through
`_gate-backend-coverage`, which runs `make -jN -Otarget coverage-parallel
SUITE_SECONDS=N` through this script, so there every suite has a bound. Three things
need it. GNU make sends a SIGTERM it gets on to the shell of the recipe it is running
and to nothing below it, so a suite that shell started would run on after make had
exited. Under `-Otarget` make prints a suite's output only when the suite ends, so a
suite that hung would stall the whole phase with nothing in the log. And a parallel GNU
make (`-jN`) that a SIGINT or SIGTERM ends does not always wait for all its running
recipes, so without this script around it suites could still run after the gate's make
had exited. The script:

- starts COMMAND in a session, and so a process group, of its own, and waits for it;
- with `--seconds N`, when COMMAND is still running after N seconds, prints one line
  naming it (`run_bounded: NAME still running after N s; ...`) to stderr, sends SIGTERM
  to its process group, sends SIGKILL to the group when COMMAND has not ended G seconds
  later (a second line says so), and exits 124 (the status coreutils `timeout` uses),
  so make reports `[Makefile:LINE: NAME] Error 124` and the phase fails with the suite
  named. Without `--seconds` there is no bound;
- sends each SIGHUP, SIGINT, SIGQUIT, or SIGTERM it handles on to that process group
  exactly once (one handled while it is still starting COMMAND is sent on as soon as
  COMMAND has started), sends SIGKILL to the group when COMMAND has not ended G
  seconds after the first such signal, and once everything has ended (below), ends
  itself by the first signal it got, as COMMAND would have without it. Two different
  signals handled at nearly the same moment can be sent on in the other order. A
  signal ignored when the script starts stays ignored, by it and by COMMAND, so it
  neither stops it nor is sent on. Because COMMAND runs in a session of its own, a
  signal sent to the gate's process group (Ctrl-C in a terminal, or the summary runner
  sending one on) reaches COMMAND only this way, once; and because the recipes `exec`
  this script, the SIGTERM make sends on to its running recipes reaches it too;
- once COMMAND has exited: on a normal end, sends SIGKILL to the group at once, while
  COMMAND is still an unreaped zombie (so the group's number cannot have been reused);
  after a signal or the bound, first waits, until G seconds after the first signal or
  the bound, for what is left in the group to end of the signal it was sent, then sends
  SIGKILL to whatever is left. Either way no process COMMAND started in that group
  outlives the script, and the wait lets each suite's own copy of the script, left
  running by a make that did not wait for it, stop its suite before it ends;
- otherwise exits with COMMAND's own status (128 plus N when COMMAND died by signal N,
  as a shell reports it). A COMMAND that cannot start fails with 127 and a line naming
  it.

A process that left the group (a `setsid` of its own, or a start with
`start_new_session=True`) is sent nothing and is not waited for. The suites do start
such children: the execution service's driver sandbox (`driver_sandbox.py`) and
ai-orchestrator's capped child (`capped_child.py`) start each child in a session of
its own, and the code under test ends it when the call ends. A suite that the bound or
a signal ends in the middle of such a call may never run that code (pytest sets no
SIGTERM handler, so a SIGTERM ends it at once, as a SIGKILL always does), and that
child can then outlive the suite and this script, running until it ends by itself or
by a resource limit it runs under.

Standard library only (Python 3.10 or newer), run with `python3 -I` the way
scripts/gate_summary.py is, so it starts before and outside the project environment.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import sys
import time

TIMED_OUT = 124
FORWARDED = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)
DEFAULT_GRACE = 30.0
# How often the waits look at the child and the group; a signal handler runs between
# two looks.
POLL_SECONDS = 0.05


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="run_bounded", description=__doc__.split("\n")[0])
    parser.add_argument("--seconds", type=float)
    parser.add_argument("--grace", type=float, default=DEFAULT_GRACE)
    parser.add_argument("--name", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if not args.command:
        parser.error("no command given after --")
    if (args.seconds is not None and args.seconds <= 0) or args.grace < 0:
        parser.error("--seconds must be above 0 and --grace at least 0")
    return args


def _say(name: str, text: str) -> None:
    with contextlib.suppress(OSError):
        sys.stderr.write(f"run_bounded: {name} {text}\n")
        sys.stderr.flush()


def _signal_group(pgid: int, signum: int) -> bool:
    """Send `signum` to the group; False when the group has no process left."""
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _exited(pid: int) -> bool:
    """Whether the child has exited, without reaping it."""
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    return os.waitid(os.P_PID, pid, flags) is not None


def run(args: argparse.Namespace) -> int:
    received: list[int] = []
    # The signals handled and not yet sent on. Python runs a signal handler between two
    # bytecodes of the main thread, so `_send_pending` can be interrupted by
    # `on_signal`, which calls it again; each signal is taken off this list by one
    # `list.pop` call, which a handler cannot interrupt, so whichever call takes it is
    # the only one that sends it on.
    pending: list[int] = []
    child: list[subprocess.Popen] = []

    def _send_pending() -> None:
        if not child:
            return
        while True:
            try:
                signum = pending.pop(0)
            except IndexError:
                return
            _signal_group(child[0].pid, signum)

    def on_signal(signum: int, _frame) -> None:
        received.append(signum)
        pending.append(signum)
        _send_pending()

    # Armed before the start, so a signal that arrives meanwhile is kept and sent on.
    for signum in FORWARDED:
        if signal.getsignal(signum) != signal.SIG_IGN:
            signal.signal(signum, on_signal)
    try:
        proc = subprocess.Popen(args.command, start_new_session=True)
    except OSError as exc:
        _say(args.name, f"could not start: {exc.__class__.__name__}")
        return 127
    child.append(proc)
    pgid = proc.pid
    _send_pending()

    deadline = None if args.seconds is None else time.monotonic() + args.seconds
    timed_out = False
    kill_at: float | None = None
    killed = False
    while not _exited(proc.pid):
        now = time.monotonic()
        if kill_at is None and received:
            kill_at = now + args.grace
        if kill_at is None and deadline is not None and now >= deadline:
            timed_out = True
            _say(
                args.name,
                f"still running after {args.seconds:g} s; stopping it (SIGTERM to its "
                f"process group, SIGKILL {args.grace:g} s later if it has not ended)",
            )
            _signal_group(pgid, signal.SIGTERM)
            kill_at = now + args.grace
        if kill_at is not None and not killed and now >= kill_at:
            _say(args.name, f"still running {args.grace:g} s on; sending SIGKILL to its group")
            _signal_group(pgid, signal.SIGKILL)
            killed = True
        time.sleep(POLL_SECONDS)

    if kill_at is None and received:
        kill_at = time.monotonic() + args.grace
    if kill_at is None:
        # A normal end. The child is a zombie until the wait below, so its group's
        # number is still taken: nothing but what COMMAND started can be in the group.
        _signal_group(pgid, signal.SIGKILL)
        status = proc.wait()
    else:
        # After a signal or the bound, what COMMAND left in its group got the signal
        # too; give it until the grace runs out to end of it. Reaped, the child no
        # longer holds the group's number, but the group's other members still do.
        status = proc.wait()
        while time.monotonic() < kill_at and _signal_group(pgid, 0):
            time.sleep(POLL_SECONDS)
        _signal_group(pgid, signal.SIGKILL)
    if timed_out:
        return TIMED_OUT
    if received:
        first = received[0]
        signal.signal(first, signal.SIG_DFL)
        os.kill(os.getpid(), first)
        # The default action of each of the four signals sent on ends the process here,
        # unless that signal is blocked in the mask the script inherited (its handler
        # then ran only by a direct call, as in the forwarding test's driver): the kill
        # stays pending and this returns the status a shell reports for that signal.
        return 128 + first
    return 128 - status if status < 0 else status


def main(argv: list[str] | None = None) -> int:
    return run(_parse(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
