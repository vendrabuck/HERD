"""Pins for the seed's per-phase timing output (issue #1307, seedtools/timing.py).

The nightly's seed step log is the only profile of the seed, so the two shapes
it prints are pinned exactly: the line each phase prints when it ends and the
table at the end of the run. The clock is a list of readings the test hands in,
so no assertion depends on how fast this host is.
"""

from __future__ import annotations

import threading

from seedtools.timing import PhaseRecord, PhaseTimes, format_phase_line, format_phase_table


def _clock(*readings: float):
    values = list(readings)
    return lambda: values.pop(0)


def test_a_phase_line_names_the_phase_and_its_seconds_to_one_decimal():
    assert format_phase_line("DUT Ports", 64.04) == "[seed-time] DUT Ports: 64.0 s"
    assert format_phase_line("Users", 0.05) == "[seed-time] Users: 0.1 s"


def test_the_table_lists_each_phase_its_note_and_the_total():
    table = format_phase_table(
        [
            PhaseRecord("Users", 131.44, "beside the inventory phases"),
            PhaseRecord("Drivers", 0.6),
        ],
        172.0,
    )
    assert table.splitlines() == [
        "Seed phase times (seconds):",
        "  Users                                131.4  (beside the inventory phases)",
        "  Drivers                                0.6",
        "  Total wall time                      172.0",
    ]


def test_laps_time_consecutive_phases_and_print_each_as_it_ends():
    printed: list[str] = []
    times = PhaseTimes(clock=_clock(0.0, 1.0, 4.5, 10.0, 10.0, 12.0), emit=printed.append)
    times.start()  # 0.0
    times.lap("Drivers")  # 1.0
    times.lap("Templates")  # 4.5: Drivers took 3.5
    times.finish()  # 10.0: Templates took 5.5
    times.finish()  # nothing open: reads no clock
    assert printed == ["[seed-time] Drivers: 3.5 s", "[seed-time] Templates: 5.5 s"]
    assert times.table().splitlines()[-1] == "  Total wall time                       10.0"


def test_a_phase_on_its_own_thread_keeps_its_place_and_note_in_the_table():
    printed: list[str] = []
    times = PhaseTimes(clock=_clock(0.0, 0.0, 0.0, 2.0, 7.0, 9.0, 9.0), emit=printed.append)
    times.start()  # 0.0
    with times.phase("Users", note="beside the inventory phases"):  # begins 0.0
        times.lap("Drivers")  # 0.0
        times.lap("Devices")  # 2.0
    # Users ends at 7.0; Devices still open
    times.finish()  # 9.0
    lines = times.table().splitlines()
    assert [line.split()[0] for line in lines[1:-1]] == ["Users", "Drivers", "Devices"]
    assert lines[1].endswith("7.0  (beside the inventory phases)")
    assert printed == [
        "[seed-time] Drivers: 2.0 s",
        "[seed-time] Users: 7.0 s",
        "[seed-time] Devices: 7.0 s",
    ]


def test_a_lap_calls_the_check_before_the_next_phase_starts():
    calls: list[str] = []
    times = PhaseTimes(clock=_clock(0.0, 1.0, 2.0), emit=lambda line: calls.append(line))
    times.on_lap = lambda: calls.append("check")
    times.start()
    times.lap("Drivers")
    times.lap("Templates")
    assert calls == ["check", "[seed-time] Drivers: 1.0 s", "check"]


def test_phases_from_two_threads_are_all_recorded():
    times = PhaseTimes(emit=lambda line: None)
    times.start()

    def run(name: str) -> None:
        with times.phase(name):
            pass

    threads = [threading.Thread(target=run, args=(f"p{i}",)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(r.name for r in times.records) == sorted(f"p{i}" for i in range(20))
