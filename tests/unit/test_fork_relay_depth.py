"""Reservations' fork relay takes the deepest answer cabling can honestly give (issue #2033).

Reservations relays cabling's fork and version answers whole and refuses one nested
deeper than `FORK_ANSWER_MAX_DEPTH` (RES-FORK-10). Those answers hold the fork's canvas
one level down, and cabling accepts and answers a canvas of `MAX_CANVAS_DEPTH` levels
(TOPO-SHAPE-2). The two services share no code, so nothing else ties the numbers: a
raised canvas bound with this one left behind would answer 503 for a fork that cabling
stored and can read.

Reads both constants from the source with `ast`, as integer literals assigned at module
level; either one renamed, moved, or computed fails here by name. It does not check that
the canvas stays one level down: that is the shape of cabling's `ForkDetailResponse` and
`ForkVersionDetailResponse`.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CANVAS_SHAPE = REPO_ROOT / "services/cabling/app/services/canvas_shape.py"
RELAY = REPO_ROOT / "services/reservations/app/routers/reservations.py"


def _int_constant(path: Path, name: str) -> int:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            assert isinstance(node.value, ast.Constant) and type(node.value.value) is int, (
                f"{path.name}: {name} is not an integer literal"
            )
            return node.value.value
    raise AssertionError(f"{path.name}: no module-level {name}")


def test_the_fork_relay_bound_is_the_canvas_bound_plus_its_envelope():
    canvas = _int_constant(CANVAS_SHAPE, "MAX_CANVAS_DEPTH")
    relay = _int_constant(RELAY, "FORK_ANSWER_MAX_DEPTH")
    assert relay == canvas + 1
