"""The times a fork's canvas write is given fit inside one another (issue #2425,
RES-FORK-26).

Four numbers in three places, which share no code: cabling's routing pass, which runs
inside a save; the seconds reservations gives a write to start its commit; how much longer
reservations waits than that; and how long the page waits for a restore. Each must end
before the next one, or a write is answered as failed while it can still be stored, or a
save that needs its whole routing pass can never be stored.

Reads each as a number literal assigned at the top of its module; one that is renamed,
moved, or computed fails here by name.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CABLING = REPO_ROOT / "services/cabling/app/services/l3_validation.py"
RESERVATIONS = REPO_ROOT / "services/reservations/app/services/reservation_service.py"
PAGE = REPO_ROOT / "frontend/src/api/reservations.ts"


def _number(path: Path, name: str) -> float:
    found = re.findall(
        rf"^(?:export const )?{name}(?:: \w+)? = ([\d.]+);?(?:\s*#.*)?$",
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert len(found) == 1, f"{path.name}: expected one number literal {name}, found {found}"
    return float(found[0])


def test_a_save_has_more_time_than_cablings_routing_pass():
    routing_pass = _number(CABLING, "_L3_PASS_DEADLINE_SECONDS")
    assert routing_pass < _number(RESERVATIONS, "FORK_SAVE_APPLY_SECONDS")


def test_the_page_waits_for_a_restore_longer_than_reservations_does():
    margin = _number(RESERVATIONS, "FORK_WRITE_MARGIN_SECONDS")
    assert margin >= 1
    reservations = _number(RESERVATIONS, "FORK_DRAFT_APPLY_SECONDS") + margin
    assert reservations < _number(PAGE, "FORK_RESTORE_TIMEOUT_MS") / 1000
