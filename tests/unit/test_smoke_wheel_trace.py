"""The smoke pass's wheel trace text (issue #1899), without a browser.

`trace_text` in `tests/e2e/smoke_checks.py` writes every measurement of the
last-control wheel loop into the failure message. A run of steps is written
once only when the steps follow each other and agree on the wheel delta, the
control's top, and the summed scroll offset as measured (not rounded, the
values the still stop compares), and neither carries a note; any difference
starts a new entry, so no step is hidden and none is counted twice. The top
and the offset are printed rounded to a pixel. The browser proofs of the whole message are in
`tests/e2e/test_smoke_checks_playwright.py`.
"""

from __future__ import annotations

import pytest

from tests.e2e.smoke_checks import trace_text

PREFIX = "the wheel's steps (steps: wheel delta, control top, summed scroll offset): "


def test_the_load_alone_is_one_entry():
    assert trace_text([(0, None, 1652, 0, "")]) == PREFIX + "load: -, top 1652, offset 0"


def test_the_calendar_run_is_the_load_one_long_step_and_one_run():
    # The shape of the failed calendar run: a long step to the end, one step
    # of WHEEL_DELTA_PX, then six steps that scroll nothing.
    trace = [(0, None, 12543, 0, ""), (1, 11840, 703, 11840, "")]
    trace += [(step, 400, 656, 11887, "") for step in range(2, 9)]
    assert trace_text(trace) == PREFIX + (
        "load: -, top 12543, offset 0; 1: 11840 px, top 703, offset 11840; "
        "2 to 8: 400 px, top 656, offset 11887"
    )


@pytest.mark.parametrize(
    "second",
    [
        (2, 401, 656, 11887, ""),  # another delta
        (2, 400, 655, 11887, ""),  # another top
        (2, 400, 656, 11886, ""),  # another offset
        (3, 400, 656, 11887, ""),  # not the next step
        (2, 400, 656, 11887, "marked again"),  # a note
    ],
    ids=["delta", "top", "offset", "gap", "note"],
)
def test_any_difference_starts_a_new_entry(second):
    first = (1, 400, 656, 11887, "")
    text = trace_text([first, second])
    entries = text.removeprefix(PREFIX).split("; ")
    assert len(entries) == 2, text
    assert entries[0] == "1: 400 px, top 656, offset 11887", text


def test_steps_less_than_a_pixel_apart_are_two_entries_printed_alike():
    # The still stop compares the raw values, so the trace does too: these two
    # steps moved, by a fifth of a pixel, and both print as 656.
    trace = [(1, 400, 656.2, 11887, ""), (2, 400, 656.4, 11887, "")]
    assert trace_text(trace) == PREFIX + (
        "1: 400 px, top 656, offset 11887; 2: 400 px, top 656, offset 11887"
    )
    trace = [(1, 400, 656, 11886.6, ""), (2, 400, 656, 11886.8, "")]
    assert trace_text(trace).removeprefix(PREFIX).split("; ") == [
        "1: 400 px, top 656, offset 11887",
        "2: 400 px, top 656, offset 11887",
    ]


def test_equal_fractional_measurements_merge_and_print_rounded():
    trace = [(step, 400, 655.7, 11886.6, "") for step in range(3, 9)]
    assert trace_text(trace) == PREFIX + "3 to 8: 400 px, top 656, offset 11887"


def test_a_noted_step_is_not_extended_by_the_steps_after_it():
    trace = [(1, 400, 10, 5, 'button "Save" left the page, button "Save" marked')]
    trace += [(2, 400, 10, 5, ""), (3, 400, 10, 5, "")]
    assert trace_text(trace) == PREFIX + (
        '1: 400 px, top 10, offset 5 (button "Save" left the page, button "Save" marked); '
        "2 to 3: 400 px, top 10, offset 5"
    )


def test_every_step_is_written_once_in_order():
    # Alternating positions never merge; equal neighbours always do.
    trace = [(0, None, 0, 0, "")]
    trace += [(step, 400, step % 2, 0, "") for step in range(1, 6)]
    trace += [(step, 400, 9, 0, "") for step in range(6, 10)]
    entries = trace_text(trace).removeprefix(PREFIX).split("; ")
    assert [entry.split(":")[0] for entry in entries] == [
        "load",
        "1",
        "2",
        "3",
        "4",
        "5",
        "6 to 9",
    ]
