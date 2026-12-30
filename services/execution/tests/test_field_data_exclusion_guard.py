"""Every driver context built from a device's fields meets the one exclusion rule.

`execution_service.extract_password_keys(template, context)` names the context keys
the password exclusion withholds from the driver child's environment and masks in a
run's stored input (CFG-EXEC-7, CFG-SBX-3): every key of a field that counts as
`password`, and every field entry of that context whose key
`herd_common.field_masking.keys_treated_as_password` treats as password-typed. It reads
the entries from the context, so this guard holds the code to building that set from
the context the site actually runs, and to keeping it:

- `extract_password_keys` takes the context as a required argument;
- an AST scan of `app/`, over every function and method (a function nested in another
  is scanned on its own too): in a function that binds a name to a call of a context
  builder (`build_context`, `_build_recipe_context`), `extract_password_keys` is called
  with that name as its context (the second positional argument, or else the `context`
  keyword);
- every call of `extract_password_keys` is the value of an assignment to one name, on
  its own or joined with `|` (a recipe's secret keys); that name is read after the
  call, and no statement after the call, in source order within the function, binds it
  again (an assignment, an annotated assignment with a value, an augmented assignment
  other than `|=`, a `for` or `with` target, or `:=`) or calls a method on it that
  removes members (`clear`, `discard`, `remove`, `pop`, `difference_update`,
  `intersection_update`, `symmetric_difference_update`). `|=` is accepted: the keys are
  a `driver_sandbox.PasswordKeys`, a `frozenset`, so `keys |= other` rebinds the name
  to `PasswordKeys.__or__`'s result, which holds every key it held. A method that adds
  members (`add`, `update`) is not looked for, and neither it nor a removing method
  exists on a `PasswordKeys`, so such a call also fails when it runs; the scan reports
  a removing one before that;
- the device's `field_data` is read (the string constant `field_data`, or an attribute
  named `field_data`) only in the places `FIELD_DATA_READS` lists with their reason, each
  named by its file and its outermost function, a method as `Class.method`, and code
  outside any function as `<module>`.

Limits: the scan follows a builder's result by the name it is bound to in the same
function (a plain assignment or a tuple unpacking); a context handed to another
function before the call, or held in an attribute or a container, is not followed.
"After the call" is source order, not control flow: a binding in another branch after
the call fails the scan, and a loop that runs a binding written above the call again
after it is not seen. Once the name is read, the scan does not follow where that value
goes (a function that receives it and ignores it is not seen). A read of `field_data`
through a computed key or `getattr` is not seen.
"""

import ast
import inspect
from pathlib import Path

import pytest
from app.services import execution_service

APP_DIR = Path(execution_service.__file__).resolve().parents[1]
BUILDERS = {"build_context", "_build_recipe_context"}
FIELD_DATA_READS = {
    ("services/execution_service.py", "build_context"): "the context builder itself",
    ("services/execution_service.py", "_recipe_output_in_run"): (
        "stores a recipe's returned field_data by its template's field types (DYN-CTX-6)"
    ),
    ("services/nats_consumer.py", "_create_dynamic_device"): (
        "sends a recipe's returned field_data to inventory's internal create"
    ),
    ("services/nats_consumer.py", "_provision_one_instance"): (
        "reads a recipe's returned field_data to send it to inventory"
    ),
    ("services/recipe_result.py", "field_data_problem"): (
        "judges a recipe's returned field_data before it is sent to inventory"
    ),
    ("services/recipe_result.py", "_field_data_path"): (
        "names the root of a key path in that judgement's answer, reading no value"
    ),
}


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _builder_names(function: ast.AST) -> set[str]:
    """Names a builder's context is bound to in `function`."""
    names = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if _called_name(node.value) not in BUILDERS:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Tuple) and target.elts:
                first = target.elts[0]
                if isinstance(first, ast.Name):
                    names.add(first.id)
    return names


def _exclusion_contexts(function: ast.AST) -> set[str]:
    """The names passed as the context to `extract_password_keys` in `function`: the
    second positional argument, or else the `context` keyword."""
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and _called_name(node) == "extract_password_keys":
            if len(node.args) >= 2:
                context = node.args[1]
            else:
                context = next((k.value for k in node.keywords if k.arg == "context"), None)
            if isinstance(context, ast.Name):
                names.add(context.id)
    return names


_REMOVING_METHODS = {
    "clear",
    "discard",
    "remove",
    "pop",
    "difference_update",
    "intersection_update",
    "symmetric_difference_update",
}


def _bound_name(statement: ast.AST, call: ast.Call) -> str | None:
    """The one name `statement` binds to `call`'s result, alone or joined with `|`."""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target, value = statement.targets[0], statement.value
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        target, value = statement.target, statement.value
    else:
        return None
    if not isinstance(target, ast.Name):
        return None
    while isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        if call in (value.left, value.right):
            return target.id
        value = value.left
    return target.id if value is call else None


def _later_bindings(function: ast.AST, name: str, line: int) -> list[int]:
    """Lines after `line` that bind `name` again or remove members from it."""
    found = []
    for node in ast.walk(function):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        elif isinstance(node, ast.AugAssign) and not isinstance(node.op, ast.BitOr):
            targets = [node.target]
        elif isinstance(node, ast.For | ast.AsyncFor):
            targets = [node.target]
        elif isinstance(node, ast.With | ast.AsyncWith):
            targets = [item.optional_vars for item in node.items if item.optional_vars]
        elif isinstance(node, ast.NamedExpr):
            targets = [node.target]
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
            and node.func.attr in _REMOVING_METHODS
        ):
            targets = [node.func.value]
        names = {
            n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name) and n.id == name
        }
        if names and node.lineno > line:
            found.append(node.lineno)
    return found


def _kept_problems(function: ast.AST) -> list[str]:
    """Each `extract_password_keys` call whose result is not bound, kept, and read."""
    problems = []
    parents = {child: node for node in ast.walk(function) for child in ast.iter_child_nodes(node)}
    for call in ast.walk(function):
        if not (isinstance(call, ast.Call) and _called_name(call) == "extract_password_keys"):
            continue
        statement = parents.get(call)
        while isinstance(statement, ast.BinOp):
            statement = parents.get(statement)
        name = _bound_name(statement, call) if statement is not None else None
        if name is None:
            problems.append(f"line {call.lineno}: the result is not bound to one name")
            continue
        rebound = _later_bindings(function, name, call.lineno)
        if rebound:
            problems.append(f"line {call.lineno}: {name} is bound again on line {rebound[0]}")
        read = [
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Name)
            and n.id == name
            and isinstance(n.ctx, ast.Load)
            and n.lineno >= call.lineno
            and n is not getattr(statement, "target", None)
        ]
        if not read:
            problems.append(f"line {call.lineno}: {name} is never read after the call")
    return problems


def _qualified_owners(tree: ast.Module) -> dict[ast.AST, str]:
    """Each node mapped to its outermost function's name (a method as `Class.method`);
    a node outside any function is absent."""
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                for inner in ast.walk(child):
                    owner[inner] = f"{prefix}{child.name}"
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return owner


def _field_data_reads(tree: ast.Module) -> set[str]:
    owner = _qualified_owners(tree)
    return {
        owner.get(node, "<module>")
        for node in ast.walk(tree)
        if (isinstance(node, ast.Constant) and node.value == "field_data")
        or (isinstance(node, ast.Attribute) and node.attr == "field_data")
    }


def _scan(trees: dict[str, ast.Module]) -> list[str]:
    problems = []
    for rel, tree in trees.items():
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        for function in functions:
            built = _builder_names(function)
            missing = built - _exclusion_contexts(function)
            if built and missing:
                problems.append(
                    f"{rel}:{function.name}: context {sorted(missing)} is never passed to "
                    "extract_password_keys"
                )
            problems += [f"{rel}:{function.name}: {p}" for p in _kept_problems(function)]
        for where in sorted(_field_data_reads(tree)):
            if (rel, where) not in FIELD_DATA_READS:
                problems.append(f"{rel}:{where}: reads field_data")
    return problems


def _trees() -> dict[str, ast.Module]:
    return {
        path.relative_to(APP_DIR).as_posix(): ast.parse(path.read_text())
        for path in sorted(APP_DIR.rglob("*.py"))
    }


def test_the_exclusion_takes_the_context_it_judges_as_a_required_argument():
    parameter = inspect.signature(execution_service.extract_password_keys).parameters["context"]
    assert parameter.default is inspect.Parameter.empty


def test_every_built_context_is_judged_by_the_exclusion_and_field_data_is_read_where_listed():
    trees = _trees()
    assert _scan(trees) == []
    sites = sum(
        bool(_builder_names(f))
        for tree in trees.values()
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
    )
    assert sites == 7, "the seven call sites test_password_exclusion_call_sites.py drives"


_SITE = "    password_keys = extract_password_keys(template_data, context)\n"


def test_the_scan_fails_on_a_site_that_judges_another_context_or_reads_field_data():
    """The scan's own proof, in both directions: the honest tree passes (above), and
    each of these changes to it fails."""
    trees = _trees()
    source = (APP_DIR / "services" / "execution_service.py").read_text()
    cases = {
        "a site judges no context": (
            "password_keys = extract_password_keys(template_data, context)",
            "password_keys = extract_password_keys(template_data, {})",
        ),
        "a site judges another context": (
            "password_keys = extract_password_keys(template_data, context)",
            "password_keys = extract_password_keys(template_data, dict(context))",
        ),
        "a new reader of field_data": (
            "def fetch_device(device_id: uuid.UUID) -> dict:",
            "def fetch_device(device_id: uuid.UUID, x=None) -> dict:\n"
            '    _ = (x or {}).get("field_data")',
        ),
        "a method reads field_data": (
            "async def fetch_device(device_id: uuid.UUID) -> dict:",
            "class _Probe:\n"
            "    def read(self, device_data):\n"
            '        return device_data["field_data"]\n\n\n'
            "async def fetch_device(device_id: uuid.UUID) -> dict:",
        ),
        "an attribute named field_data is read": (
            "def fetch_device(device_id: uuid.UUID) -> dict:",
            "def fetch_device(device_id: uuid.UUID, x=None) -> dict:\n    _ = x.field_data",
        ),
        "module-level code reads field_data": (
            "async def fetch_device(device_id: uuid.UUID) -> dict:",
            '_PROBE = {}.get("field_data")\n\n\n'
            "async def fetch_device(device_id: uuid.UUID) -> dict:",
        ),
        "the computed keys are bound again": (_SITE, _SITE + "    password_keys = set()\n"),
        "the computed keys are bound again with a type": (
            _SITE,
            _SITE + "    password_keys: set = set()\n",
        ),
        "the computed keys are emptied": (_SITE, _SITE + "    password_keys.clear()\n"),
        "a member is discarded": (_SITE, _SITE + "    password_keys.discard('HERD_x')\n"),
        "the computed keys are bound again by a for loop": (
            _SITE,
            _SITE + "    for password_keys in [set()]:\n        pass\n",
        ),
        "a keyword call judges another context": (
            "password_keys = extract_password_keys(template_data, context)",
            "password_keys = extract_password_keys(template_data=template_data, "
            "context=dict(context))",
        ),
        "the computed keys are narrowed": (_SITE, _SITE + "    password_keys &= set()\n"),
        "the computed keys are discarded unbound": (
            _SITE,
            "    extract_password_keys(template_data, context)\n    password_keys = set()\n",
        ),
        "the computed keys are bound to a name never read": (
            _SITE,
            "    unused = extract_password_keys(template_data, context)\n"
            "    password_keys = set()\n",
        ),
    }
    for case, (old, new) in cases.items():
        assert old in source, case
        mutated = dict(trees)
        mutated["services/execution_service.py"] = ast.parse(source.replace(old, new, 1))
        assert _scan(mutated) != [], case


def test_a_union_with_the_secret_keys_and_a_later_union_are_kept():
    """The recipe sites' shape (`extract_password_keys(...) | secret_keys`) and an added
    `|=`, which rebinds the name to a `PasswordKeys` holding every key it held, are
    accepted; so is an added `.add`, which the scan does not look for and which a
    `PasswordKeys` does not have (`test_untyped_field_entries.py` pins that)."""
    source = (APP_DIR / "services" / "execution_service.py").read_text()
    for added in ("    password_keys |= set()\n", "    password_keys.add('HERD_x')\n"):
        mutated = dict(_trees())
        mutated["services/execution_service.py"] = ast.parse(
            source.replace(
                _SITE,
                "    password_keys = extract_password_keys(template_data, context) | set()\n"
                + added,
                1,
            )
        )
        assert _scan(mutated) == [], added


@pytest.mark.parametrize(
    "call",
    [
        "extract_password_keys(template_data=template_data, context=context)",
        "extract_password_keys(template_data, context=context)",
        "extract_password_keys(context=context, template_data=template_data)",
    ],
)
def test_the_scan_accepts_the_context_passed_by_keyword(call):
    source = (APP_DIR / "services" / "execution_service.py").read_text()
    mutated = dict(_trees())
    mutated["services/execution_service.py"] = ast.parse(
        source.replace(_SITE, f"    password_keys = {call}\n", 1)
    )
    assert _scan(mutated) == []
