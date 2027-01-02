"""Every function seen to write on a VLAN membership row names a question of who holds it, or
is listed here with the reason it need not (WIRE-L2-10).

No database: this reads the modules under `app/` with `ast`.

A writer is a function under `app/` that does one of these, a nested function counted for
itself alone:

- calls `update(...)` or `delete(...)` with `L2PortAssignment`, or with a name spelled `model`,
  which the functions written once for the three ledgers use;
- in a module that names `L2PortAssignment`, assigns to an attribute called `intended` or
  `claimed_until` of anything, by `=`, an augmented assignment such as `|=`, or `setattr` with
  that name as a string;
- holds a string with `UPDATE` or `DELETE FROM`, then at most `ONLY` and a schema, then the table
  `l2_port_assignments`, quoted or not.

It must name one of `ASKS`, the functions, conditions, and guards that say whether another pass
holds the row, or be in `NEED_NOT_ASK` with its reason; an entry that is no writer any more, or
names one of `ASKS` now, fails. The second test pins who calls `_drive_vlan_call`, which makes
the calls for a port; a driver call that goes round it is not seen here
(test_protected_port_call_sites.py).

Limits. A name is looked for, not what is done with it: a writer that ignores the answer, asks
about another port, or asks after its write passes, and the behavior is pinned in
test_one_pass_drives_a_port.py. An insert of a new row writes over nobody's claim and is not a
writer here. A write in any other form than the three above is not seen either:

- through another name for the model (an alias, a local, a parameter not called `model`, a
  keyword argument), its `__table__`, or another call: `query(...).update`,
  `bulk_update_mappings`, an upsert, `merge`, `delete` of a row;
- by a statement built outside a function;
- on a row's attributes in a module that does not name `L2PortAssignment`, through `setattr`
  with a name that is not a literal or another setter, or on other attributes alone, such as
  `status`;
- by SQL with anything else between the verb and the table (a comment, a schema put in from a
  variable), with the two in two strings, or with another verb.

A row of another ledger in a module that names `L2PortAssignment` is judged as if it were a
membership row, and so is any class's own `intended` there, and a text that is no SQL but reads
like it is judged as SQL: list it with its reason.
"""

import ast
import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
MODEL, TABLE = "L2PortAssignment", "l2_port_assignments"
SQL_WRITE = re.compile(
    rf'\b(UPDATE|DELETE\s+FROM)\s+(ONLY\s+)?("?\w+"?\s*\.\s*)?"?{TABLE}\b', re.IGNORECASE
)
FIELDS = {"intended", "claimed_until"}
ASKS = {
    "another_pass_drives",
    "claim_is_live",
    "claim_write_clauses",
    "not_held_by_another",
    "settle_guard",
    "unclaimed",
    "write_guard",
}
NEED_NOT_ASK = {
    "l2_membership_service.py::_after_a_refused_flip": (
        "writes the reason alone, on a row that owes the removal and goes on owing it"
    ),
    "l2_membership_service.py::_new_failed_row": "the row is not inserted yet",
    "l2_membership_service.py::_record_l2_membership_active_once": (
        "asks through `_takes_a_landed_join`; its frozen park is on an ended reservation, whose "
        "ports no pass joins"
    ),
    "l2_membership_service.py::record_l2_failed": "asks through `_left_by_a_key_failure`",
    "wiring_claim.py::ParkHolds.clear": "compares the stamp this pass wrote",
    "wiring_claim.py::ParkHolds.renew": "compares the stamp this pass wrote",
    "wiring_claim.py::WiringRowClaims.give_back": "compares the stamp this pass wrote",
    "wiring_claim.py::WiringRowClaims.renew": "compares the stamp this pass wrote",
    "wiring_step.py::commit_start": (
        "its callers ask, through `_may_start` or `_may_take`, under the row's lock, and it "
        "compares the revision they read"
    ),
    "wiring_step.py::owe_a_started_step": (
        "the reservation has ended, and the write turns the direction and keeps the claim"
    ),
}
DRIVES_A_PORT = {
    "nats_consumer.py::_apply_one_vlan_action",  # asks at a join's start and a removal's claim
    "nats_consumer.py::_undo_lost_join",  # under the claim of the join it undoes
}


def _functions(tree: ast.AST, prefix: str = ""):
    """(qualified name, node) of every function, methods and nested ones included."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield f"{prefix}{node.name}", node
            yield from _functions(node, f"{prefix}{node.name}.")
        elif isinstance(node, ast.ClassDef):
            yield from _functions(node, f"{prefix}{node.name}.")
        else:
            yield from _functions(node, prefix)


def _own_nodes(function: ast.AST):
    """The nodes of a function without those of the functions nested in it."""
    for node in ast.iter_child_nodes(function):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node
            yield from _own_nodes(node)


def _name(node: ast.AST) -> str | None:
    return getattr(node, "id", None) or getattr(node, "attr", None)


def _writes(node: ast.AST, names_the_model: bool) -> bool:
    if isinstance(node, ast.Call):
        called = _name(node.func)
        if called in ("update", "delete") and node.args:
            return _name(node.args[0]) in (MODEL, "model")
        if called == "setattr" and len(node.args) == 3 and names_the_model:
            return getattr(node.args[1], "value", None) in FIELDS
    if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign) and names_the_model:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        flat = [t for target in targets for t in ast.walk(target)]
        return any(
            isinstance(t, ast.Attribute) and isinstance(t.ctx, ast.Store) and t.attr in FIELDS
            for t in flat
        )
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return SQL_WRITE.search(node.value) is not None
    return False


def writers(source: str, module: str) -> dict[str, bool]:
    """Each writer of a module, and whether it names one of `ASKS`."""
    tree = ast.parse(source)
    names_the_model = any(
        MODEL in (_name(node), getattr(node, "name", None)) for node in ast.walk(tree)
    )
    found = {}
    for name, function in _functions(tree):
        nodes = list(_own_nodes(function))
        if any(_writes(node, names_the_model) for node in nodes):
            found[f"{module}::{name}"] = any(_name(node) in ASKS for node in nodes)
    return found


def _modules() -> list[tuple[str, str]]:
    return [(p.name, p.read_text(encoding="utf-8")) for p in sorted(APP.rglob("*.py"))]


def test_every_write_on_a_membership_row_asks_or_says_why_not():
    found = {}
    for module, source in _modules():
        found.update(writers(source, module))
    silent = sorted(name for name, asks in found.items() if not asks and name not in NEED_NOT_ASK)
    assert silent == [], (
        f"these write on a membership row and ask nobody whether another pass holds it: {silent}. "
        "Use l2_port_drive.not_held_by_another in the write, or another_pass_drives under the "
        "rows' lock before it"
    )
    stale = sorted(name for name in NEED_NOT_ASK if found.get(name, True))
    assert stale == [], f"NEED_NOT_ASK names what is no silent writer: {stale}"
    assert len(found) >= 12, f"the scan sees too little: {sorted(found)}"


def test_two_functions_ask_the_switch_for_a_port():
    calls = set()
    for module, source in _modules():
        for name, function in _functions(ast.parse(source)):
            if any(
                isinstance(node, ast.Call) and _name(node.func) == "_drive_vlan_call"
                for node in _own_nodes(function)
            ):
                calls.add(f"{module}::{name}")
    assert calls == DRIVES_A_PORT


HEAD = "from app.models.l2_port_assignment import L2PortAssignment\n"


@pytest.mark.parametrize(
    "body",
    [
        "    db.execute(update(L2PortAssignment).where(L2PortAssignment.id == 1).values(x=1))",
        "    db.execute(update(models.L2PortAssignment).values(status='x'))",
        "    db.execute(update(model).values(claimed_until=None))",
        "    db.execute(delete(L2PortAssignment))",
        "    row.claimed_until = None",
        "    row.intended, row.attempts = 'RELEASED', 0",
        "    setattr(row, 'intended', 'RELEASED')",
        "    db.execute(text('UPDATE execution.l2_port_assignments SET attempts = 0'))",
        "    db.execute(text('DELETE FROM l2_port_assignments'))",
        '    db.execute(text(\'UPDATE "execution"."l2_port_assignments" SET attempts = 0\'))',
        "    db.execute(text('update only\\n l2_port_assignments set attempts = 0'))",
        "    db.execute(text('WITH d AS (DELETE FROM l2_port_assignments) DELETE FROM x'))",
        # What a function nested in it asks is not asked by the writer.
        "    def f():\n        return unclaimed(L2PortAssignment, now)\n    row.intended = 'x'",
    ],
)
def test_a_planted_writer_that_does_not_ask_is_found(body):
    source = f"{HEAD}class Ledger:\n  async def plant(self, db, row, model):\n{body}\n"
    assert writers(source, "m.py") == {"m.py::Ledger.plant": False}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("    db.execute(update(L2PortAssignment).where(not_held_by_another()))", True),
        ("    if claim_is_live(row.claimed_until):\n        return\n    row.intended = 'x'", True),
        ("    db.execute(update(model).where(*wiring_claim.claim_write_clauses(model, i)))", True),
        # Under the guard of a retry's settle.
        ("    with settle_guard(db, row, i) as ok:\n        row.intended = ok or 'x'", True),
        # Reads, inserts, and writes on another table or of another field are no writers.
        ("    return db.execute(select(L2PortAssignment).where(L2PortAssignment.id == i))", None),
        ("    db.add(L2PortAssignment(status='FAILED', intended='ACTIVE'))", None),
        ("    db.execute(update(VlanAssignment).values(status='RELEASED'))", None),
        ("    row.attempts = 0", None),
        ("    logger.info('rows of l2_port_assignments were read')", None),
        ("    db.execute(text('SELECT id FROM l2_port_assignments FOR UPDATE'))", None),
        ("    db.execute(text('UPDATE x SET a = 1 FROM l2_port_assignments'))", None),
        ("    db.execute(text('DELETE FROM l2_port_assignments_old'))", None),
        ("    counts[row.intended] = 1", None),
    ],
)
def test_an_honest_change_passes(body, expected):
    source = f"{HEAD}def plant(db, row, model, i):\n{body}\n"
    found = writers(source, "m.py")
    assert found == ({} if expected is None else {"m.py::plant": expected})


def test_another_ledger_s_rows_are_not_judged():
    source = "def plant(row):\n    row.intended = 'RELEASED'\n    row.claimed_until = None\n"
    assert writers(source, "m.py") == {}
