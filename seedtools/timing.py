"""Per-phase wall times for the seed (issue #1307).

`run_full` starts each sequential phase with `PhaseTimes.lap(name)`, which ends
the one before, and times the user pool, which runs on a thread of its own, with
`PhaseTimes.phase(name)`. Each phase prints one line when it ends:

    [seed-time] Users: 131.4 s

and `PhaseTimes.table()` renders every phase at the end of the run, in the order
the phases started, with the run's total wall time:

    Seed phase times (seconds):
      Users                                 131.4  (beside the inventory phases)
      Drivers                                 0.6
      ...
      Total wall time                       172.0

A phase that ran on its own thread beside others carries a note, so the column
does not read as a sum. The clock is `time.monotonic` unless a test hands in its
own, and nothing reads a clock at import.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

LINE_PREFIX = "[seed-time]"
TABLE_HEADER = "Seed phase times (seconds):"
TOTAL_LABEL = "Total wall time"
NAME_WIDTH = 34


@dataclass
class PhaseRecord:
    name: str
    seconds: float
    note: str = ""


def format_phase_line(name: str, seconds: float) -> str:
    """The line printed when one phase ends."""
    return f"{LINE_PREFIX} {name}: {seconds:.1f} s"


def format_phase_table(records: list[PhaseRecord], total_seconds: float) -> str:
    """Every phase and the total, one per line, seconds to one decimal."""
    lines = [TABLE_HEADER]
    for record in records:
        row = f"  {record.name:<{NAME_WIDTH}}{record.seconds:>8.1f}"
        if record.note:
            row += f"  ({record.note})"
        lines.append(row)
    lines.append(f"  {TOTAL_LABEL:<{NAME_WIDTH}}{total_seconds:>8.1f}")
    return "\n".join(lines)


@dataclass
class PhaseTimes:
    """Records phases as they end; safe to use from more than one thread."""

    clock: Callable[[], float] = time.monotonic
    emit: Callable[[str], None] = print
    records: list[PhaseRecord] = field(default_factory=list)
    _order: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _started: float | None = None

    # Called at every lap before the next phase starts; run_full hands in the
    # user job's raise_if_failed, so a failed pool stops the seed at the next
    # phase rather than after the inventory phases.
    on_lap: Callable[[], None] | None = None
    _lap: tuple[str, float] | None = None

    def start(self) -> None:
        self._started = self.clock()

    def _record(self, name: str, seconds: float, note: str) -> None:
        with self._lock:
            self.records.append(PhaseRecord(name, seconds, note))
        self.emit(format_phase_line(name, seconds))

    @contextmanager
    def phase(self, name: str, note: str = "") -> Iterator[None]:
        """Time the block as one phase; for a phase on a thread of its own."""
        with self._lock:
            self._order.append(name)
        begin = self.clock()
        try:
            yield
        finally:
            self._record(name, self.clock() - begin, note)

    def lap(self, name: str) -> None:
        """End the current sequential phase, if any, and start `name`."""
        now = self.clock()
        self.finish(now)
        if self.on_lap is not None:
            self.on_lap()
        with self._lock:
            self._order.append(name)
        self._lap = (name, now)

    @property
    def current(self) -> str | None:
        """The sequential phase under way, or None between phases."""
        return self._lap[0] if self._lap is not None else None

    def finish(self, now: float | None = None) -> None:
        """End the current sequential phase, if any."""
        if self._lap is None:
            return
        name, begin = self._lap
        self._lap = None
        self._record(name, (self.clock() if now is None else now) - begin, "")

    def table(self) -> str:
        total = self.clock() - self._started if self._started is not None else 0.0
        with self._lock:
            by_name = {record.name: record for record in self.records}
            ordered = [by_name[name] for name in self._order if name in by_name]
        return format_phase_table(ordered, total)
