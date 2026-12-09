"""Signal dispositions for the processes a test starts (issue #1858).

A process keeps an ignored signal and its signal mask through fork and exec, so a
child a test starts gets whatever the pytest process inherited: a shell without job
control starts a command run with `&` with SIGINT and SIGQUIT ignored, `nohup` ignores
SIGHUP, and a launcher can leave any of them blocked. A test that sends a signal to a
process it starts sets that signal's disposition itself, through one of the
`preexec_fn` helpers here, so the suite gives the same result whatever it inherited
(docs/specs/TESTING.md). No test lives in this module.
"""

from __future__ import annotations

import signal
from typing import Callable

# The signals the gate's traps, GNU make, and the runner act on.
_GATE_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)


def _default_signals() -> None:
    """Runs in a started process before it execs: the gate's four signals start at
    their default action and unblocked, as they do for a command typed at a terminal.
    A process inherits ignored signals and its signal mask through fork and exec, and
    a shell without job control starts a command run with `&` with SIGINT and SIGQUIT
    ignored, so a pytest started that way (several sessions started at once from a
    script, say) passed them on ignored: GNU make keeps a signal ignored that it started with
    ignored, a recipe shell cannot trap it, and a group SIGINT or SIGQUIT then
    stopped nothing (the plain gate of the SIGQUIT test ran until the test's deadline,
    and the outer make of the Ctrl-C test exited 2 after the runner, not by SIGINT)."""
    for signum in _GATE_SIGNALS:
        signal.signal(signum, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _GATE_SIGNALS)


def _started_with(name: str, disposition) -> Callable[[], None]:
    """A preexec_fn: the process starts with the signal `name` at `disposition`, the
    signals the gate acts on at their defaults unless `name` is one of them, and all
    of them and `name` unblocked, whatever the test process inherited. A process
    keeps an ignored signal and its signal mask through fork and exec, and a shell
    without job control starts a command run with `&` with SIGINT and SIGQUIT ignored
    (`nohup` ignores SIGHUP), so without this the test would check the disposition of
    whoever started pytest, not the one it names."""

    def prepare() -> None:
        _default_signals()
        signum = getattr(signal, name)
        signal.signal(signum, disposition)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signum])

    return prepare
