"""The record of the requests a confirm sends, step by step (ADR 0020, ADM-5, ADM-6, issue
#2622).

A step is one request that writes. `DevicePlan.steps` holds one entry for each step that was
marked as sent, in the order they were sent, and nothing else. So in a plan that is done a
step without an entry was never sent, and one that is marked and has no answer is not known.
A plan that a HERD without this record confirmed has none (null), and did send its import.
`device_plan_store.py` is the one place that writes the record. Nothing here reads or writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from app.services.committer import Outcome
from app.services.device_plan_results import RowResult, StepEnd, merged_end

# The step that creates the plan's own template. What became of it is in the step's `rows`, and
# its id, once it was read back, in its `ids` (`device_plan_template_ends.py`).
TEMPLATE = "template"
# The step that creates the plan's devices. What became of each is in `DevicePlan.results`. In a
# plan with groups `ids` has the id of each that was found, and `rows` what was known then of each
# that was not (`device_plan_groups.without_id`).
DEVICES = "devices"


@dataclass(frozen=True)
class Step:
    sent_at: datetime
    # Until then the confirm may still be busy with the step, on the database's clock like
    # `sent_at`. What a confirm sends, it sends before.
    runs_until: datetime
    end: StepEnd | None = None

    def stored(self) -> dict[str, Any]:
        end = self.end
        return {
            "sent_at": self.sent_at.isoformat(),
            "runs_until": self.runs_until.isoformat(),
            "outcome": end and end.outcome.value,
            "reason": end and end.reason,
            "ids": dict(end.ids) if end else {},
            "rows": {str(n): row.stored() for n, row in end.rows.items()} if end else {},
        }

    @classmethod
    def read(cls, stored: Mapping[str, Any]) -> Step:
        end = None
        if stored["outcome"] is not None:
            rows = {int(n): RowResult.read(row) for n, row in stored["rows"].items()}
            end = StepEnd(Outcome(stored["outcome"]), stored["reason"], stored["ids"], rows)
        return cls(
            datetime.fromisoformat(stored["sent_at"]),
            datetime.fromisoformat(stored["runs_until"]),
            end,
        )


# By the step's name, in the order the steps were sent.
Steps = dict[str, Step]


def read_steps(stored: Mapping[str, Any] | None) -> Steps:
    return {name: Step.read(step) for name, step in (stored or {}).items()}


def stored_steps(steps: Steps) -> dict[str, Any]:
    return {name: step.stored() for name, step in steps.items()}


def ended(steps: Steps, ends: Mapping[str, StepEnd]) -> Steps:
    """The record with what was learned of some of its steps (`merged_end`)."""
    return steps | {
        name: replace(steps[name], end=merged_end(steps[name].end, end))
        for name, end in ends.items()
    }


def closed(steps: Steps) -> Steps:
    """The record of a confirm that stopped: a step with no answer is not known."""
    return ended(steps, dict.fromkeys(steps, StepEnd(Outcome.NOT_KNOWN)))
