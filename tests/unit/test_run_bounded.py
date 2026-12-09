"""Unit and functional tests for scripts/run_bounded.py, the release gate's per-suite bound.

The script runs one suite of the gate's parallel backend phase (`_gate-backend-coverage`
in the Makefile). Each test here runs it for real, as a subprocess, over a stand-in
suite written to the test's tmp_path: a Python child that records what happened to it
(its pid, its session, the signals it got, the pid of a grandchild it started) into
files the test reads. Processes are started through test_gate_summary.py's `Processes`,
which marks their environment and kills every marked process when the test ends, so a
failing test leaves nothing running.

The bounds the script is given are small (one second, a grace of a second or less), and
every wait on the test's side is a condition with test_gate_summary.py's liveness
DEADLINE, never a speed bound: the tests pass pinned to one core.

How the script's own wiring into the Makefile is run end to end (the real recipes,
signals to make, a hung suite failing the phase) is in test_gate_summary.py, next to
the other gate recipes' signal tests.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit._signals import _default_signals, _started_with
from tests.unit.test_gate_summary import Processes, _no_core_files, wait_until

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_bounded.py"

# A stand-in suite. argv: the record directory, then what to do. It writes its pid and
# session first; `grandchild` starts a sleeping grandchild in its own process group
# (inherited, so the suite's) and records its pid; `ignore-term` ignores SIGTERM; each
# signal it gets is appended to `signals`; then it sleeps for `sleep` seconds (default
# 600) and exits with `status`.
_SUITE = r"""
import os, signal, subprocess, sys, time

directory, *words = sys.argv[1:]
options = dict(w.split("=", 1) for w in words if "=" in w)
flags = {w for w in words if "=" not in w}


def write(name, text):
    with open(os.path.join(directory, name), "a") as f:
        f.write(text)


def on_signal(signum, frame):
    write("signals", f"{signum}\n")
    if "exit-on-signal" in flags:
        os._exit(0)


for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):
    if signal.getsignal(signum) != signal.SIG_IGN:
        signal.signal(signum, on_signal)
if "ignore-term" in flags:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
write("dispositions", repr({int(s): str(signal.getsignal(s)) for s in (signal.SIGINT,)}))
if "grandchild" in flags:
    grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    write("grandchild", str(grand.pid))
if "slow-grandchild" in flags:
    # Ends half a second after a SIGTERM, then records that it ended on its own.
    code = (
        "import os, signal, sys, time\n"
        "def end(n, f):\n"
        "    time.sleep(0.5)\n"
        f"    open(os.path.join({directory!r}, 'grandchild-ended'), 'w').close()\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, end)\n"
        f"open(os.path.join({directory!r}, 'grandchild-ready'), 'w').close()\n"
        "time.sleep(600)\n"
    )
    grand = subprocess.Popen([sys.executable, "-c", code])
    while not os.path.exists(os.path.join(directory, "grandchild-ready")):
        time.sleep(0.01)
    write("grandchild", str(grand.pid))
write("started", f"{os.getpid()} {os.getsid(0)}")
end = time.monotonic() + float(options.get("sleep", 600))
while time.monotonic() < end:
    time.sleep(0.05)
sys.exit(int(options.get("status", 0)))
"""


@pytest.fixture
def processes(tmp_path):
    started = Processes(tmp_path)
    try:
        yield started
    finally:
        started.finish()


class _Run:
    """The script started over the stand-in suite, with its record directory."""

    def __init__(self, processes: Processes, *words: str, seconds="600", grace="1", **start):
        self.dir = processes.tmp_path / f"suite-{len(processes.popens)}"
        self.dir.mkdir()
        suite = self.dir / "suite.py"
        suite.write_text(_SUITE)
        command = [sys.executable, "-I", str(_SCRIPT), "--grace", grace]
        if seconds is not None:
            command += ["--seconds", seconds]
        command += ["--name", "coverage-stub", "--", sys.executable, "-I", str(suite)]
        self.run = processes.start([*command, str(self.dir), *words], **start)

    def read(self, name: str) -> str:
        try:
            return (self.dir / name).read_text()
        except FileNotFoundError:
            return ""

    def wait_started(self) -> tuple[int, int]:
        wait_until(lambda: self.read("started") or self.run.proc.poll() is not None, "start")
        pid, sid = self.read("started").split()
        return int(pid), int(sid)

    def signals(self) -> list[int]:
        return [int(s) for s in self.read("signals").split()]

    def stderr(self) -> str:
        return self.run.err.read_text()


def _gone(pid: int) -> bool:
    """No longer running: absent, or a zombie its new parent has not reaped yet."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rpartition(")")[2].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


@pytest.mark.parametrize("status", [0, 3])
def test_the_suite_s_own_status_is_the_script_s(processes, status):
    run = _Run(processes, "sleep=0", f"status={status}")
    assert run.run.wait() == status
    assert run.stderr() == ""


def test_a_suite_that_dies_by_a_signal_reads_128_plus_n_as_a_shell_reports_it(processes):
    # SIGUSR1 at its default and unblocked in the script, so in the suite it execs.
    run = _Run(processes, preexec_fn=_started_with("SIGUSR1", signal.SIG_DFL))
    pid, _ = run.wait_started()
    os.kill(pid, signal.SIGUSR1)
    assert run.run.wait() == 128 + signal.SIGUSR1


def test_the_suite_runs_in_a_session_of_its_own(processes):
    run = _Run(processes, "sleep=0")
    pid, sid = run.wait_started()
    assert sid == pid != os.getsid(run.run.proc.pid)
    assert run.run.wait() == 0


def test_a_suite_past_its_bound_is_stopped_with_its_group_named_and_fails_124(processes):
    # The suite and the grandchild it started are both gone when the script returns,
    # and the script's line names the suite and the bound.
    run = _Run(processes, "grandchild", "exit-on-signal", seconds="1")
    pid, _ = run.wait_started()
    grandchild = int(run.read("grandchild"))
    assert run.run.wait() == 124
    assert run.stderr() == (
        "run_bounded: coverage-stub still running after 1 s; stopping it (SIGTERM to its "
        "process group, SIGKILL 1 s later if it has not ended)\n"
    )
    assert run.signals() == [signal.SIGTERM]
    assert _gone(pid) and _gone(grandchild)


def test_a_suite_that_ignores_sigterm_past_its_bound_is_killed_after_the_grace(processes):
    run = _Run(processes, "ignore-term", "grandchild", seconds="1", grace="0.5")
    pid, _ = run.wait_started()
    grandchild = int(run.read("grandchild"))
    assert run.run.wait() == 124
    lines = run.stderr().splitlines()
    assert lines[0].startswith("run_bounded: coverage-stub still running after 1 s;"), lines
    assert lines[1:] == [
        "run_bounded: coverage-stub still running 0.5 s on; sending SIGKILL to its group"
    ]
    assert run.signals() == []
    # The grandchild ends by the group SIGKILL, sent with no wait for it to land (#1874).
    wait_until(lambda: _gone(pid) and _gone(grandchild), f"{pid} and {grandchild} to end")


def test_a_suite_within_its_bound_is_never_signalled(processes):
    run = _Run(processes, "sleep=1.5", seconds="30")
    run.wait_started()
    assert run.run.wait() == 0
    assert run.signals() == [] and run.stderr() == ""


_SIGNALS = [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM]


@pytest.mark.parametrize("signum", _SIGNALS, ids=[s.name for s in _SIGNALS])
@pytest.mark.parametrize("to", ["script", "group"])
def test_a_signal_is_sent_on_to_the_suite_once_and_the_script_ends_by_it(processes, signum, to):
    # To the script alone (what make's SIGTERM to its recipe does) or to the script's
    # whole process group (a terminal's Ctrl-C, the summary runner): the suite, in a
    # session of its own, gets it once either way; the grandchild it left is gone; and
    # the script, once the suite has ended, ends by the same signal.
    run = _Run(processes, "grandchild", "exit-on-signal", preexec_fn=_no_core_files)
    pid, _ = run.wait_started()
    grandchild = int(run.read("grandchild"))
    if to == "script":
        os.kill(run.run.proc.pid, signum)
    else:
        os.killpg(run.run.proc.pid, signum)
    assert run.run.wait() == -signum
    assert run.signals() == [signum]
    assert _gone(pid) and _gone(grandchild)


# The script's `run` in a process of its own, with no real suite: `subprocess.Popen`
# returns a stand-in whose `pid` is fixed, the suite reads as exited at once, and
# `_signal_group` writes each (group, signal) it is asked to send to `sent` instead of
# sending it. argv: the script, the record directory, and where the handler runs. Python
# runs a signal handler between two bytecodes of the main thread; the stand-in runs the
# script's own handler for SIGHUP at the named point, which is where a real SIGHUP's
# handler can run: `during-start`, inside the Popen call (no suite yet); `after-start`,
# on the first read of the suite's pid, after the script has recorded the suite and
# before it sends on what it got during the start; `while-sending`, inside the send of
# a SIGTERM handled during the start.
_FORWARD_DRIVER = r"""
import importlib.util, os, signal, subprocess, sys

script, directory, where = sys.argv[1:]
spec = importlib.util.spec_from_file_location("run_bounded", script)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def handle(signum):
    signal.getsignal(signum)(signum, None)


def record(pgid, signum):
    with open(os.path.join(directory, "sent"), "a") as f:
        f.write(f"{pgid} {signum}\n")
    if where == "while-sending" and signum == signal.SIGTERM:
        handle(signal.SIGHUP)
    return False


class Suite:
    reads = 0

    @property
    def pid(self):
        Suite.reads += 1
        if where == "after-start" and Suite.reads == 1:
            handle(signal.SIGHUP)
        return 4242

    def wait(self):
        return 0


def start(*args, **kwargs):
    if where == "during-start":
        handle(signal.SIGHUP)
    if where == "while-sending":
        handle(signal.SIGTERM)
    return Suite()


subprocess.Popen = start
module._signal_group = record
module._exited = lambda pid: True
sys.exit(module.main(["--grace", "0", "--name", "x", "--", "suite"]))
"""


@pytest.mark.parametrize("where", ["during-start", "after-start", "while-sending"])
def test_each_signal_handled_is_sent_on_exactly_once_wherever_its_handler_runs(tmp_path, where):
    # The forward happens in the handler once the suite has started, and for a signal
    # handled before that, right after the start; a handler that runs between the two,
    # or inside the second, must not make either send a signal the other has sent.
    driver = tmp_path / "driver.py"
    driver.write_text(_FORWARD_DRIVER)
    done = subprocess.run(
        [sys.executable, "-I", str(driver), str(_SCRIPT), str(tmp_path), where],
        capture_output=True,
        text=True,
        timeout=60,
        preexec_fn=_default_signals,
    )
    sent = [
        tuple(int(w) for w in line.split()) for line in (tmp_path / "sent").read_text().splitlines()
    ]
    forwarded = [signum for pgid, signum in sent if signum not in (0, signal.SIGKILL)]
    expected = [signal.SIGHUP] if where != "while-sending" else [signal.SIGTERM, signal.SIGHUP]
    assert sorted(forwarded) == sorted(expected), (sent, done.stderr)
    assert {pgid for pgid, _ in sent} == {4242}, sent
    # The script then ends by the first signal it handled, as it does with a real suite.
    first = signal.SIGTERM if where == "while-sending" else signal.SIGHUP
    assert done.returncode == -first, done.stderr


def test_a_suite_that_outlives_a_signal_by_the_grace_is_killed(processes):
    run = _Run(processes, "ignore-term", grace="0.5")
    pid, _ = run.wait_started()
    os.kill(run.run.proc.pid, signal.SIGTERM)
    assert run.run.wait() == -signal.SIGTERM
    assert "sending SIGKILL to its group" in run.stderr()
    assert _gone(pid)


def test_a_signal_ignored_when_the_script_starts_stays_ignored_and_is_not_sent_on(processes):
    # A gate started with SIGINT ignored (the detached start) is not stopped by one.
    def ignore_int() -> None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)

    run = _Run(processes, "sleep=2", preexec_fn=ignore_int)
    run.wait_started()
    os.kill(run.run.proc.pid, signal.SIGINT)
    assert run.run.wait() == 0
    assert run.signals() == []
    assert run.read("dispositions") == repr({int(signal.SIGINT): str(signal.SIG_IGN)})


def test_what_the_suite_left_in_its_group_ends_with_it_on_a_green_run(processes):
    run = _Run(processes, "grandchild", "sleep=0")
    run.wait_started()
    grandchild = int(run.read("grandchild"))
    assert run.run.wait() == 0
    # The script sends SIGKILL to the group just before it returns; a grandchild the
    # scheduler has not run since still reads as running for a moment (#1874).
    wait_until(lambda: _gone(grandchild), f"grandchild {grandchild} to end")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--seconds", "5", "--name", "x"], "no command given after --"),
        (["--seconds", "0", "--name", "x", "--", "true"], "--seconds must be above 0"),
        (["--seconds", "5", "--grace", "-1", "--name", "x", "--", "true"], "--grace at least 0"),
        (["--seconds", "5", "--", "true"], "the following arguments are required: --name"),
    ],
)
def test_bad_arguments_are_refused_with_status_2(args, message):
    done = subprocess.run(
        [sys.executable, "-I", str(_SCRIPT), *args], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 2
    assert message in done.stderr


def test_a_command_that_cannot_start_fails_127_with_its_name(tmp_path):
    done = subprocess.run(
        [sys.executable, "-I", str(_SCRIPT), "--seconds", "5", "--name", "coverage-x", "--"]
        + [str(tmp_path / "missing")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 127
    assert done.stderr == "run_bounded: coverage-x could not start: FileNotFoundError\n"


def test_without_seconds_there_is_no_bound(processes):
    run = _Run(processes, "sleep=1.5", seconds=None)
    run.wait_started()
    assert run.run.wait() == 0
    assert run.signals() == [] and run.stderr() == ""


@pytest.mark.parametrize("how", ["signal", "bound"])
def test_after_a_signal_or_the_bound_the_script_waits_for_the_rest_of_the_group(processes, how):
    # The suite ends at once; a process it left in its group takes half a second to end
    # of the same signal. The script ends only after that process has ended on its own,
    # within the grace, rather than killing it or leaving it running: this is what lets
    # the gate's outer script outlast each suite's script after make stopped waiting.
    run = _Run(
        processes,
        "slow-grandchild",
        "exit-on-signal",
        seconds="1" if how == "bound" else "600",
        grace="30",
    )
    run.wait_started()
    grandchild = int(run.read("grandchild"))
    if how == "signal":
        os.kill(run.run.proc.pid, signal.SIGTERM)
    status = run.run.wait()
    assert status == (124 if how == "bound" else -signal.SIGTERM)
    assert (run.dir / "grandchild-ended").exists()
    assert _gone(grandchild)
    assert "SIGKILL to its group" not in run.stderr()
