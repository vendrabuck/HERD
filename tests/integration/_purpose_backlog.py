"""The ended reservations that wait for a purpose suggestion, and the ones in Purpose Review.

A stack with the AI mock is set to sweep once a day, so that a reservation is classified
there only when a test asks for it (`docker-compose.ai-mock.yml`). The sweep also runs as the
reservations service starts, whatever its interval, and then classifies up to
`PURPOSE_CLASSIFY_BATCH_SIZE` of the reservations every test before has ended. A test that
restarts reservations holds them first (`hold_backlog`), and the suite's conftest fails a run
that leaves more in Purpose Review than it found.
"""

from _ai_helpers import ai_mock_active
from conftest import _psql

_TABLE = "reservations.reservations"
# Far past any PURPOSE_CLASSIFY_MAX_ATTEMPTS. The sweep skips a reservation at the cap;
# Classify now, which the gate's purpose drain uses, does not look at it.
_HELD = 1000


def _sql(statement: str) -> str:
    done = _psql(statement, tuples_only=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def hold_backlog() -> None:
    """Keep the sweep off every reservation that waits now. Nothing to do on a stack without
    the mock, which sweeps every few seconds."""
    if ai_mock_active():
        _sql(
            f"UPDATE {_TABLE} SET purpose_classify_attempts = purpose_classify_attempts + {_HELD}"
            " WHERE purpose_classify_requested_at IS NOT NULL AND purpose_suggestion IS NULL"
            f" AND purpose_classify_attempts < {_HELD}"
        )


def release_backlog() -> None:
    """Undo `hold_backlog`, keeping any attempt counted since. Call it once the restarted
    service has answered: its one sweep starts before it takes requests."""
    if ai_mock_active():
        _sql(
            f"UPDATE {_TABLE} SET purpose_classify_attempts = purpose_classify_attempts - {_HELD}"
            f" WHERE purpose_classify_attempts >= {_HELD}"
        )


def suggestions_in_review() -> set[str]:
    """The ids of the reservations with a suggestion no one has dismissed."""
    return set(
        _sql(
            f"SELECT id FROM {_TABLE} WHERE purpose_suggestion IS NOT NULL"
            " AND purpose_suggestion_dismissed_at IS NULL"
        ).split()
    )
