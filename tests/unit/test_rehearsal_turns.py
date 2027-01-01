"""Static pin: each service gives all of its rehearsals one turn of its own (issue #2600,
INV-BULK-33, TOPO-BULK-27).

No database, no stack: this parses the files under `services/*/app/` with `ast`. Two
rehearsals of one service with different turns could refuse each other's rows, and two
services with one turn would wait for each other for nothing. So every call named
`rehearsal_session` passes the name `REHEARSAL_TURN` as its second argument, and each
service that has such a call assigns that name once, a string no other service uses. A
call under another name (an import alias, a reference handed on) is not seen. One more
test holds the longest wait for a turn to half of the time ai-orchestrator gives an import.
"""

import ast
from pathlib import Path

from herd_common.rehearsal import REHEARSAL_TURN_SECONDS

SERVICES = Path(__file__).resolve().parents[2] / "services"


def _read(sources: list[str]) -> tuple[list[str | None], list[object]]:
    """The second argument of each call, None when it is no plain name, and each value
    assigned to `REHEARSAL_TURN`."""
    turns, values = [], []
    for node in (node for source in sources for node in ast.walk(ast.parse(source))):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "id", getattr(node.func, "attr", None))
            if called == "rehearsal_session":
                turn = node.args[1] if len(node.args) == 2 else None
                turns.append(turn.id if isinstance(turn, ast.Name) else None)
        elif isinstance(node, ast.Assign):
            if any(getattr(target, "id", None) == "REHEARSAL_TURN" for target in node.targets):
                values.append(getattr(node.value, "value", None))
    return turns, values


def _problems(by_service: dict[str, list[str]]) -> list[str]:
    problems, seen = [], {}
    for service, sources in by_service.items():
        turns, values = _read(sources)
        if not turns:
            continue
        if set(turns) != {"REHEARSAL_TURN"}:
            problems.append(f"{service}: a rehearsal does not pass REHEARSAL_TURN")
        if len(values) != 1 or not isinstance(values[0], str):
            problems.append(f"{service}: REHEARSAL_TURN is not one string, assigned once")
        elif values[0] in seen:
            problems.append(f"{service}: has the turn of {seen[values[0]]}")
        else:
            seen[values[0]] = service
    return problems


def test_each_service_has_one_turn_of_its_own():
    by_service = {
        app.parent.name: [path.read_text() for path in sorted(app.rglob("*.py"))]
        for app in sorted(SERVICES.glob("*/app"))
    }
    rehearsing = [service for service, sources in by_service.items() if _read(sources)[0]]
    assert rehearsing == ["cabling", "inventory"]
    assert _problems(by_service) == []


def test_the_scan_finds_each_way_to_break_it():
    good = 'REHEARSAL_TURN = "a"\nrehearsal_session(db, REHEARSAL_TURN)\n'
    assert _problems({"one": [good], "two": [good.replace('"a"', '"b"')], "three": ["x = 1"]}) == []
    assert len(_problems({"one": [good], "two": [good]})) == 1
    for broken in (
        good + 'rehearsal_session(db, "templates")\n',
        good + "rehearsal.rehearsal_session(db)\n",
        good + 'REHEARSAL_TURN = "b"\n',
        "rehearsal_session(db, REHEARSAL_TURN)\n",
    ):
        assert len(_problems({"one": [broken]})) == 1, broken


def test_the_wait_for_a_turn_leaves_half_of_an_imports_time_for_its_rows():
    """ai-orchestrator gives its import, the wait for the turn included, a limit of its own
    (`IMPORT_TIMEOUT_SECONDS`). A turn that is waited for longer than that would end as an
    inventory that did not answer, never in the words of the 409. 60 seconds is also what
    the documents and the rules tell a person."""
    caller = SERVICES / "ai-orchestrator/app/services/device_plan_inventory.py"
    [limit] = [
        ast.literal_eval(node.value)
        for node in ast.parse(caller.read_text()).body
        if isinstance(node, ast.Assign)
        and getattr(node.targets[0], "id", None) == "IMPORT_TIMEOUT_SECONDS"
    ]
    assert REHEARSAL_TURN_SECONDS == 60
    assert REHEARSAL_TURN_SECONDS <= limit / 2
