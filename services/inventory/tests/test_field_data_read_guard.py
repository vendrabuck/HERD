"""Every inventory answer that carries a stored `field_data` goes through the one rule.

A non-admin read masks the stored values `field_redaction.masked_field_keys` names
(INV-RED-1, INV-RED-4). This guard holds the code to that in two ways:

- A route walk over the real app: every route whose response model carries a field
  named `field_data` (at any depth of its pydantic models, lists, and unions) is listed
  in `FIELD_DATA_ROUTES` with who may call it. A new such route fails until it is
  listed; a route open to a non-admin must also be among the reads
  `test_field_data_untyped_keys.py` drives (`NON_ADMIN_READS`), and a listed route that
  is gone fails too.
- An AST scan of `app/`: `DeviceResponse` and `PortResponse` are built only in
  `_device_to_response` and `_port_to_response`, each of which calls
  `redact_row_field_data`; `field_redaction` itself masks only through
  `masked_field_keys`; and nothing in `app/routers` reads a `.field_data` attribute
  outside those two builders.

Limits: the walk sees a route's declared `response_model` only, so a route that returns
a plain dict or a `Response` holding a device's `field_data` without a response model is
not seen; the AST scan sees calls and attribute reads by name, so a builder reached
through another name (an alias, `getattr`) is not seen. The bulk export is a file
answer with no response model: it is admin-only and returns values in clear by rule
(INV-BULK-3).
"""

import ast
import typing
from pathlib import Path

import pydantic
from app.main import app
from fastapi.routing import APIRoute, iter_route_contexts

APP_DIR = Path(__file__).resolve().parents[1] / "app"

# (method, path): who may call it.
FIELD_DATA_ROUTES = {
    ("GET", "/devices"): "non-admin read",
    ("POST", "/devices/batch"): "non-admin read",
    ("GET", "/devices/{device_id}"): "non-admin read",
    ("GET", "/devices/{device_id}/ports"): "non-admin read",
    ("GET", "/ports/{port_id}"): "non-admin read",
    ("GET", "/devices/{device_id}/internal"): "internal token, in clear (INV-RED-3)",
    ("POST", "/devices/internal"): "internal token, in clear (INV-RED-3)",
    ("POST", "/devices/{device_id}/status"): "internal token, in clear (INV-RED-3)",
    ("POST", "/devices"): "admin write, in clear (INV-RED-3)",
    ("PUT", "/devices/{device_id}"): "admin write, in clear (INV-RED-3)",
    ("POST", "/devices/{device_id}/ports"): "admin write, in clear (INV-RED-3)",
    ("POST", "/devices/{device_id}/ports/bulk"): "admin write, in clear (INV-RED-3)",
    ("PUT", "/ports/{port_id}"): "admin write, in clear (INV-RED-3)",
}
# The reads test_field_data_untyped_keys.py drives as a non-admin.
NON_ADMIN_READS = {
    ("GET", "/devices"),
    ("POST", "/devices/batch"),
    ("GET", "/devices/{device_id}"),
    ("GET", "/devices/{device_id}/ports"),
    ("GET", "/ports/{port_id}"),
}
BUILDERS = {"_device_to_response": "DeviceResponse", "_port_to_response": "PortResponse"}
# (file, function) in app/routers that read a `.field_data` attribute that is not a
# stored row's: the reason.
OTHER_FIELD_DATA_READS = {
    ("routers/devices.py", "create_dynamic_device_internal"): "the request body, to store it",
}


def _carries_field_data(tp, seen: set) -> bool:
    if typing.get_origin(tp) is not None:
        return any(_carries_field_data(arg, seen) for arg in typing.get_args(tp))
    if isinstance(tp, type) and issubclass(tp, pydantic.BaseModel) and tp not in seen:
        seen.add(tp)
        for name, field in tp.model_fields.items():
            if name == "field_data" or _carries_field_data(field.annotation, seen):
                return True
    return False


def _field_data_routes() -> set[tuple[str, str]]:
    found = set()
    # The walk the OpenAPI generator takes: a route of an included router carries its
    # prefix in the context's path.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if isinstance(route, APIRoute) and _carries_field_data(route.response_model, set()):
            found.update((method, context.path) for method in context.methods or ())
    assert found, "the walk found no route at all"
    return found


def test_every_route_that_answers_field_data_is_listed_with_who_may_call_it():
    found = _field_data_routes()
    assert found - set(FIELD_DATA_ROUTES) == set(), "a new route answers field_data: list it"
    assert set(FIELD_DATA_ROUTES) - found == set(), "a listed route no longer answers field_data"


def test_every_non_admin_field_data_route_is_driven_by_the_matrix():
    non_admin = {key for key, who in FIELD_DATA_ROUTES.items() if who == "non-admin read"}
    assert non_admin == NON_ADMIN_READS


def test_the_walk_sees_field_data_at_any_depth():
    class Inner(pydantic.BaseModel):
        field_data: dict

    class Outer(pydantic.BaseModel):
        items: list[Inner] | None = None

    class Plain(pydantic.BaseModel):
        name: str

    assert _carries_field_data(Outer, set())
    assert _carries_field_data(list[Outer], set())
    assert not _carries_field_data(Plain, set())
    assert not _carries_field_data(None, set())


def _modules() -> dict[Path, ast.Module]:
    return {path: ast.parse(path.read_text()) for path in sorted(APP_DIR.rglob("*.py"))}


def _enclosing_functions(tree: ast.Module) -> dict[ast.AST, str]:
    """Each node mapped to the name of the outermost function that holds it."""
    owner: dict[ast.AST, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                owner[inner] = node.name
    return owner


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _scan(trees: dict[Path, ast.Module]) -> list[str]:
    problems = []
    builder_calls: dict[str, set[str]] = {name: set() for name in BUILDERS}
    for path, tree in trees.items():
        rel = path.relative_to(APP_DIR).as_posix()
        owner = _enclosing_functions(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _called_name(node)
                where = owner.get(node)
                if name in BUILDERS.values() and BUILDERS.get(where) != name:
                    problems.append(f"{rel}: {name} built outside its builder ({where})")
                if where in BUILDERS and rel.startswith("routers/"):
                    builder_calls[where].add(name)
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "field_data"
                and isinstance(node.ctx, ast.Load)
                and rel.startswith("routers/")
                and owner.get(node) not in BUILDERS
                and (rel, owner.get(node)) not in OTHER_FIELD_DATA_READS
            ):
                problems.append(f"{rel}: reads .field_data outside a builder ({owner.get(node)})")
        if rel == "services/field_redaction.py":
            redact = next(
                n
                for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "redact_row_field_data"
            )
            called = {_called_name(c) for c in ast.walk(redact) if isinstance(c, ast.Call)}
            if "masked_field_keys" not in called:
                problems.append("redact_row_field_data does not ask masked_field_keys")
    for builder, called in builder_calls.items():
        if "redact_row_field_data" not in called:
            problems.append(f"{builder} does not call redact_row_field_data")
    return problems


def test_every_answer_with_field_data_is_built_through_the_masking_rule():
    assert _scan(_modules()) == []


# The internal device read's return, the route before the update route.
_INTERNAL_READ_RETURN = "    return _device_to_response(device)\n\n\n@router.put("


def test_the_scan_fails_on_a_builder_that_skips_the_rule_or_a_route_that_bypasses_it():
    """The scan's own proof, in both directions: an honest tree passes (above), and
    each of these changes to it fails."""
    trees = _modules()
    devices = APP_DIR / "routers" / "devices.py"
    redaction = APP_DIR / "services" / "field_redaction.py"
    cases = {
        "builder skips the rule": (
            devices,
            "field_data = redact_row_field_data(device.template, field_data)",
            "field_data = field_data",
        ),
        "a route builds its own answer": (
            devices,
            _INTERNAL_READ_RETURN,
            _INTERNAL_READ_RETURN.replace(
                "_device_to_response(device)", "DeviceResponse(**vars(device))"
            ),
        ),
        "a route reads field_data itself": (
            devices,
            _INTERNAL_READ_RETURN,
            "    _ = device.field_data\n" + _INTERNAL_READ_RETURN,
        ),
        "the redaction skips the decision": (
            redaction,
            "return redact_field_data(stored, masked_field_keys(template, stored))",
            "return redact_field_data(stored, set())",
        ),
    }
    for case, (path, old, new) in cases.items():
        source = path.read_text()
        assert old in source, case
        mutated = dict(trees)
        mutated[path] = ast.parse(source.replace(old, new, 1))
        assert _scan(mutated) != [], case
