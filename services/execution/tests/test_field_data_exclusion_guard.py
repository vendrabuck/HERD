"""Every driver context built from a device's fields meets the one exclusion rule.

`execution_service.extract_password_keys(template, context)` names the context keys
the password exclusion withholds from the driver child's environment and masks in a
run's stored input (CFG-EXEC-7, CFG-SBX-3): every `password` field's key, and every
field entry of that context whose key `herd_common.field_masking.keys_treated_as_password`
treats as password-typed. It reads the entries from the context, so this guard holds
the code to building that set from the context the site actually runs:

- `extract_password_keys` takes the context as a required argument;
- an AST scan of `app/`: in every function that binds a name to a call of a context
  builder (`build_context`, `_build_recipe_context`), `extract_password_keys` is called
  with that name as its second argument, and the device's `field_data` is read (the
  string `field_data`) only in the places `FIELD_DATA_READS` lists with their reason.

Limits: the scan follows a builder's result by the name it is bound to in the same
function (a plain assignment or a tuple unpacking); a context handed to another
function before the call, or held in an attribute or a container, is not followed.
It sees the string `field_data` as a constant, so a read through a computed key is not
seen.
"""

import ast
import inspect
from pathlib import Path

from app.services import execution_service

APP_DIR = Path(execution_service.__file__).resolve().parents[1]
BUILDERS = {"build_context", "_build_recipe_context"}
FIELD_DATA_READS = {
    ("services/execution_service.py", "build_context"): "the context builder itself",
    ("services/nats_consumer.py", "_create_dynamic_device"): (
        "sends a recipe's returned field_data to inventory's internal create"
    ),
    ("services/nats_consumer.py", "_provision_one_instance"): (
        "reads a recipe's returned field_data to send it to inventory"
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
    """The names passed as the context to `extract_password_keys` in `function`."""
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and _called_name(node) == "extract_password_keys":
            args = list(node.args) + [k.value for k in node.keywords if k.arg == "context"]
            if len(args) >= 2 and isinstance(args[1], ast.Name):
                names.add(args[1].id)
    return names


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
        for function in [f for f in functions if f in tree.body]:
            reads = [
                n
                for n in ast.walk(function)
                if isinstance(n, ast.Constant) and n.value == "field_data"
            ]
            if reads and (rel, function.name) not in FIELD_DATA_READS:
                problems.append(f"{rel}:{function.name}: reads field_data")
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


def test_the_scan_fails_on_a_site_that_judges_another_context_or_reads_field_data():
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
    }
    for case, (old, new) in cases.items():
        assert old in source, case
        mutated = dict(trees)
        mutated["services/execution_service.py"] = ast.parse(source.replace(old, new, 1))
        assert _scan(mutated) != [], case
