"""Every change a wiring pass asks of a switch goes through the write before it (WIRE-STEP-1).

`services/execution/app/services/wiring_step.py` commits a ledger row before a switch is asked
for anything, and answers a `StartedStep`. This scan reads every module of execution's app and
refuses:

1. a use of `_run_driver_with_retry` that is not a plain call of it, and a call of it that is
   not a literal "login" or "logout" and has no `step=`;
2. a `step=` in any call whose value is not a name that the enclosing function either takes as
   a parameter annotated exactly `StartedStep`, without a default, or binds only from
   `await <starter>(...)`, with an `if <name> is None:` that returns or continues on a line
   between each binding and the use;
3. a `StartedStep(...)` built outside the three functions of `MINTS`;
4. an import of one of these names under another.

What it does not see. It goes by names and by line order, and does not follow control flow: a
function reached through `getattr`, a container, or a second name given to a starter is not
known to it, and neither is a guard in another branch than the call. It does not know whether
the step is the one for that call, or whether the starter committed. The first is refused when
the code runs (`StartedStep.admits`), and the second is what execution's tests of the starters
pin. That no function starts a driver child beside `_run_driver_with_retry` is pinned by
`services/execution/tests/test_protected_port_call_sites.py`: a person's own run and a dynamic
instance's recipe, which has a ledger of its own, are the two others that reach a device, and
neither is a wiring pass.
"""

import ast
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "services" / "execution" / "app"

FUNNEL = "_run_driver_with_retry"
SESSION_ACTIONS = {"login", "logout"}
STARTERS = {
    "start_l1_step",
    "start_l2_join",
    "start_l2_removal",
    "start_l3_step",
    "start_vlan_create",
    "start_vlan_delete",
}
MINTS = {
    ("services/wiring_step.py", name)
    for name in ("commit_start", "start_vlan_create", "start_vlan_delete")
}


def _name(node: ast.AST) -> str | None:
    """The last part of a name: `f` and `module.f` are both `f`."""
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _functions(tree: ast.Module):
    """(name of the outermost function, the node) for every node inside a function, and
    (None, node) outside of one."""
    for top in tree.body:
        bodies = top.body if isinstance(top, ast.ClassDef) else [top]
        for body in bodies:
            inside = isinstance(body, ast.FunctionDef | ast.AsyncFunctionDef)
            for node in ast.walk(body):
                yield (body if inside else None), node


def _leaves(node: ast.stmt) -> bool:
    return isinstance(node, ast.Return | ast.Continue)


def _step_is_bound(function, name: str, use: ast.Call) -> bool:
    """Rule 2 for one use of `name`."""
    arguments = function.args
    required = [*arguments.posonlyargs, *arguments.args]
    required = required[: len(required) - len(arguments.defaults)]
    required += [a for a, d in zip(arguments.kwonlyargs, arguments.kw_defaults) if d is None]
    bindings = []
    for node in ast.walk(function):
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(_name(t) == name for t in targets if t is not None):
            bindings.append(node)
    if any(a.arg == name and _name(a.annotation) == "StartedStep" for a in required):
        return not bindings
    guards = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and _name(node.test.left) == name
        and isinstance(node.test.ops[0], ast.Is)
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value is None
        and _leaves(node.body[-1])
    ]
    return bool(bindings) and all(
        isinstance(binding, ast.Assign)
        and isinstance(binding.value, ast.Await)
        and isinstance(binding.value.value, ast.Call)
        and _name(binding.value.value.func) in STARTERS
        and (
            binding.lineno > use.lineno
            or any(binding.lineno < line <= use.lineno for line in guards)
        )
        for binding in bindings
    )


def _action(call: ast.Call):
    """The literal action of a funnel call, or None."""
    given = [k.value for k in call.keywords if k.arg == "action"] or call.args[1:2]
    literal = given and isinstance(given[0], ast.Constant)
    return given[0].value if literal else None


def problems(source: str, where: str) -> list[str]:
    """What `source`, the module `where` of execution's app, breaks."""
    found = []
    tree = ast.parse(source)
    called = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
    for function, node in _functions(tree):
        at = function.name if function is not None else "module level"
        line = f"{where}:{getattr(node, 'lineno', 0)} ({at})"
        if isinstance(node, ast.alias):
            name = node.name.rsplit(".", 1)[-1]
            if node.asname and name in STARTERS | {FUNNEL, "StartedStep"}:
                found.append(f"{line}: {name} is imported under another name")
            continue
        name = _name(node)
        if name == FUNNEL:
            call = called.get(id(node))
            if call is None:
                found.append(f"{line}: {FUNNEL} is used without being called")
            elif _action(call) not in SESSION_ACTIONS and not any(
                k.arg == "step" for k in call.keywords
            ):
                found.append(f"{line}: asks a switch for a change with no step")
        if name == "StartedStep" and id(node) in called and (where, at) not in MINTS:
            found.append(f"{line}: builds a StartedStep itself")
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg != "step":
                    continue
                bound = isinstance(keyword.value, ast.Name) and function is not None
                if not bound or not _step_is_bound(function, keyword.value.id, node):
                    found.append(f"{line}: step= is not the answer of a start, tested for None")
    return sorted(set(found))


def test_every_change_of_a_switch_is_started_first():
    found = []
    for path in sorted(APP.rglob("*.py")):
        where = path.relative_to(APP).as_posix()
        found += problems(path.read_text(encoding="utf-8"), where)
    assert not found, (
        "A wiring pass asks a switch for a change only under the StartedStep that a start of "
        "services/execution/app/services/wiring_step.py answered (WIRE-STEP-1):\n"
        + "\n".join(found)
    )


def test_the_starters_are_the_ones_the_module_has():
    """A starter that is added or renamed is added here, so that the scan knows it."""
    there = set()
    for where in ("services/wiring_step.py", "services/l2_join_start.py"):
        tree = ast.parse((APP / where).read_text(encoding="utf-8"))
        there |= {
            node.name
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("start_")
        }
    assert there == STARTERS


_START = "step = await start_l1_step(db)\n    if step is None:\n        return\n    "
_DRIVE = 'await _run_driver_with_retry(path, "connect_ports", ctx, keys'

REFUSED = {
    "no_step": f"async def f(db):\n    {_DRIVE})",
    "action_from_a_variable": "async def f(action):\n    await _run_driver_with_retry(p, action)",
    "an_f_string_action": "async def f():\n    await _run_driver_with_retry(p, f'login')",
    "step_none": f"async def f(db):\n    {_DRIVE}, step=None)",
    "step_made_up": f"async def f(db):\n    {_DRIVE}, step=StartedStep(a, b, c))",
    "a_step_made_up_by_a_helper": "def f():\n    return StartedStep(a, b, c)",
    "step_from_elsewhere": f"async def f(db):\n    step = await other(db)\n"
    f"    if step is None:\n        return\n    {_DRIVE}, step=step)",
    "step_not_awaited": "async def f(db):\n    step = start_l1_step(db)\n"
    f"    if step is None:\n        return\n    {_DRIVE}, step=step)",
    "not_tested_for_none": "async def f(db):\n    step = await start_l1_step(db)\n"
    f"    {_DRIVE}, step=step)",
    "tested_the_other_way_round": "async def f(db):\n    step = await start_l1_step(db)\n"
    f"    if step is not None:\n        return\n    {_DRIVE}, step=step)",
    "another_name_tested": "async def f(db):\n    step = await start_l1_step(db)\n"
    f"    if row is None:\n        return\n    {_DRIVE}, step=step)",
    "tested_and_driven_all_the_same": "async def f(db):\n    step = await start_l1_step(db)\n"
    f"    if step is None:\n        log()\n    {_DRIVE}, step=step)",
    "started_again_untested": f"async def f(db):\n    {_START}"
    f"step = await start_l1_step(db)\n    {_DRIVE}, step=step)",
    "driven_before_the_test": "async def f(db):\n    step = await start_l1_step(db)\n"
    f"    {_DRIVE}, step=step)\n    if step is None:\n        return",
    "an_optional_parameter": "async def f(db, step: StartedStep | None):\n"
    f"    {_DRIVE}, step=step)",
    "a_parameter_with_a_default": "async def f(db, *, step: StartedStep = None):\n"
    f"    {_DRIVE}, step=step)",
    "a_positional_parameter_with_a_default": "async def f(db, step: StartedStep = None):\n"
    f"    {_DRIVE}, step=step)",
    "a_parameter_bound_again": "async def f(db, step: StartedStep):\n    step = other\n"
    f"    {_DRIVE}, step=step)",
    "handed_on_by_partial": "async def f(db):\n    g(partial(_run_driver_with_retry, p))",
    "the_funnel_under_another_name": "async def f(db):\n    run = _run_driver_with_retry",
    "imported_under_another_name": "from x import _run_driver_with_retry as run",
    "a_starter_imported_under_another_name": "from x import start_l1_step as begin",
    "inside_a_method": f"class A:\n    async def f(self):\n        {_DRIVE})",
    "at_module_level": 'run = _run_driver_with_retry(path, "connect_ports")',
}

ACCEPTED = {
    "a_session": 'async def f():\n    await _run_driver_with_retry(p, "login", c, k)\n'
    '    await _run_driver_with_retry(p, action="logout")',
    "a_started_step": f"async def f(db):\n    {_START}{_DRIVE}, step=step)",
    "a_loop_over_rows": "async def f(db):\n    for row in rows:\n"
    "        step = await wiring_step.start_l1_step(db)\n        if step is None:\n"
    f"            continue\n        {_DRIVE}, step=step)",
    "either_of_two_starts": "async def f(db):\n    if add:\n"
    "        step = await start_l2_join(db)\n    else:\n"
    "        step = await start_l2_removal(db)\n    if step is None:\n        return\n"
    f"    {_DRIVE}, step=step)",
    "handed_down": f"async def f(db, *, step: StartedStep):\n    {_DRIVE}, step=step)",
    "another_name_for_the_step": "async def f(db):\n    begun = await start_l1_step(db)\n"
    f"    if begun is None:\n        return None\n    {_DRIVE}, step=begun)",
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_change_without_its_start_is_refused(case):
    assert problems(REFUSED[case], "services/nats_consumer.py"), case


@pytest.mark.parametrize("case", ACCEPTED)
def test_an_honest_drive_is_accepted(case):
    assert problems(ACCEPTED[case], "services/nats_consumer.py") == [], case
