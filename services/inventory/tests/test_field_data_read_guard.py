"""Every inventory answer that carries a stored `field_data` goes through the one rule.

A non-admin read masks the stored values `field_redaction.masked_field_keys` names
(INV-RED-1, INV-RED-4). This guard holds the code to that in two ways:

- A route walk over the real app: every route whose response model carries a field
  named `field_data` (at any depth of its pydantic models, lists, and unions) is listed
  in `FIELD_DATA_ROUTES` under one of three kinds, each checked against the route:
  `admin write` (the route depends on `require_admin`, at any depth of its dependency
  tree), `internal token` (the endpoint's code names `internal_token_matches`), or
  `non-admin read` (anything else). A new such route fails until it is listed; a listed
  route that is gone fails; a route listed as admin or internal that lacks that check
  fails. The non-admin reads must equal `test_field_data_untyped_keys.NON_ADMIN_READS`,
  the set of routes that file's matrix requests (it records the route that answered each
  request and asserts the two are equal), so a non-admin route that answers a stored
  value unmasked, with or without the builder's redaction flag, fails that matrix.
- An AST scan of `app/`: the names `DeviceResponse` and `PortResponse` are used only
  inside their builders `_device_to_response` and `_port_to_response`, in a type
  annotation, or in a route's `response_model=`, so no other code builds or validates
  one (`DeviceResponse(...)`, `DeviceResponse.model_validate(...)`, an alias, a
  subclass); each builder calls `redact_row_field_data`; `field_redaction` itself masks
  only through `masked_field_keys`; and nothing in `app/routers` reads a `.field_data`
  attribute outside those two builders, except the places `OTHER_FIELD_DATA_READS`
  lists with their reason (a request body's `field_data`, read to store it). A response
  class is seen by its name or as an attribute (`module.DeviceResponse`); outside an
  annotation, every use counts, a keyword argument other than `response_model=`
  included.

Limits: the walk sees a route's declared `response_model` only, so a route that returns
a plain dict or a `Response` holding a device's `field_data` without a response model is
not seen. The `admin write` check sees the dependency, not that the route answers only
after it; the `internal token` check sees that the endpoint names the token check, not
that the check guards the answer. The AST scan sees names, so a response class reached
through `getattr` or another module's attribute under another name is not seen, and a
read of `field_data` through `getattr(device, "field_data")` or another computed name
is not seen. The
bulk export is a file answer with no response model: it is admin-only and returns values
in clear by rule (INV-BULK-3).
"""

import ast
import typing
from pathlib import Path

import pydantic
from app.dependencies.auth import require_admin
from app.main import app
from fastapi.routing import APIRoute, iter_route_contexts

from tests.test_field_data_untyped_keys import NON_ADMIN_READS

APP_DIR = Path(__file__).resolve().parents[1] / "app"

ADMIN_WRITE = "admin write"
INTERNAL_TOKEN = "internal token"
NON_ADMIN_READ = "non-admin read"
# (method, path): (kind, why its values are returned as they are).
FIELD_DATA_ROUTES = {
    ("GET", "/devices"): (NON_ADMIN_READ, "masked (INV-RED-1)"),
    ("POST", "/devices/batch"): (NON_ADMIN_READ, "masked (INV-RED-1)"),
    ("GET", "/devices/{device_id}"): (NON_ADMIN_READ, "masked (INV-RED-1)"),
    ("GET", "/devices/{device_id}/ports"): (NON_ADMIN_READ, "masked (INV-RED-1)"),
    ("GET", "/ports/{port_id}"): (NON_ADMIN_READ, "masked (INV-RED-1)"),
    ("GET", "/devices/{device_id}/internal"): (INTERNAL_TOKEN, "in clear (INV-RED-3)"),
    ("POST", "/devices/internal"): (INTERNAL_TOKEN, "in clear (INV-RED-3)"),
    ("POST", "/devices/{device_id}/status"): (INTERNAL_TOKEN, "in clear (INV-RED-3)"),
    ("POST", "/devices"): (ADMIN_WRITE, "in clear (INV-RED-3)"),
    ("PUT", "/devices/{device_id}"): (ADMIN_WRITE, "in clear (INV-RED-3)"),
    ("POST", "/devices/{device_id}/ports"): (ADMIN_WRITE, "in clear (INV-RED-3)"),
    ("POST", "/devices/{device_id}/ports/bulk"): (ADMIN_WRITE, "in clear (INV-RED-3)"),
    ("PUT", "/ports/{port_id}"): (ADMIN_WRITE, "in clear (INV-RED-3)"),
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


def _field_data_routes() -> dict[tuple[str, str], object]:
    """(method, path) to the route context, for every route that answers field_data."""
    found = {}
    # The walk the OpenAPI generator takes: a route of an included router carries its
    # prefix in the context's path.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if isinstance(route, APIRoute) and _carries_field_data(route.response_model, set()):
            found.update({(method, context.path): context for method in context.methods or ()})
    assert found, "the walk found no route at all"
    return found


def _depends_on(dependant, call) -> bool:
    return any(d.call is call or _depends_on(d, call) for d in dependant.dependencies)


def _kind_of(context) -> str:
    """The kind a route is by its own code: admin, internal, or a non-admin read."""
    route = context.original_route
    if _depends_on(route.dependant, require_admin):
        return ADMIN_WRITE
    if "internal_token_matches" in route.endpoint.__code__.co_names:
        return INTERNAL_TOKEN
    return NON_ADMIN_READ


def _route_problems(found: dict, listed: dict) -> list[str]:
    problems = [f"{key}: answers field_data, list it" for key in sorted(set(found) - set(listed))]
    problems += [
        f"{key}: listed, answers no field_data" for key in sorted(set(listed) - set(found))
    ]
    for key in sorted(set(found) & set(listed)):
        kind = _kind_of(found[key])
        if listed[key][0] != kind:
            problems.append(f"{key}: listed as {listed[key][0]}, the route is a {kind}")
    return problems


def test_every_route_that_answers_field_data_is_listed_as_the_kind_it_is():
    assert _route_problems(_field_data_routes(), FIELD_DATA_ROUTES) == []


def test_every_non_admin_field_data_route_is_driven_by_the_matrix():
    non_admin = {key for key, (kind, _) in FIELD_DATA_ROUTES.items() if kind == NON_ADMIN_READ}
    assert non_admin == NON_ADMIN_READS


def test_the_route_check_fails_on_a_new_route_or_a_kind_the_route_is_not():
    """The walk's own proof: an unlisted route, a gone route, and a route listed as
    admin or internal that lacks that check each fail."""
    found = _field_data_routes()
    unlisted = {k: v for k, v in FIELD_DATA_ROUTES.items() if k != ("GET", "/ports/{port_id}")}
    assert _route_problems(found, unlisted) != []
    gone = {**FIELD_DATA_ROUTES, ("GET", "/devices/gone"): (NON_ADMIN_READ, "")}
    assert _route_problems(found, gone) != []
    for key in (("GET", "/devices/{device_id}"), ("PUT", "/devices/{device_id}")):
        for kind in (ADMIN_WRITE, INTERNAL_TOKEN, NON_ADMIN_READ):
            if kind == FIELD_DATA_ROUTES[key][0]:
                continue
            relabelled = {**FIELD_DATA_ROUTES, key: (kind, "")}
            assert _route_problems(found, relabelled) != [], (key, kind)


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


def _allowed_name_uses(tree: ast.Module) -> set[ast.AST]:
    """Nodes inside a type annotation or a `response_model=` keyword."""
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        elif isinstance(node, ast.arg) and node.annotation is not None:
            roots.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns:
            roots.append(node.returns)
        elif isinstance(node, ast.keyword) and node.arg == "response_model":
            roots.append(node.value)
    return {inner for root in roots for inner in ast.walk(root)}


def _response_class_uses(node: ast.AST) -> str | None:
    """The response class a `Name` or an `Attribute` node names, if it names one."""
    if isinstance(node, ast.Name) and node.id in BUILDERS.values():
        return node.id
    if isinstance(node, ast.Attribute) and node.attr in BUILDERS.values():
        return node.attr
    return None


def _scan(trees: dict[Path, ast.Module]) -> list[str]:
    problems = []
    builder_calls: dict[str, set[str]] = {name: set() for name in BUILDERS}
    for path, tree in trees.items():
        rel = path.relative_to(APP_DIR).as_posix()
        owner = _enclosing_functions(tree)
        allowed = _allowed_name_uses(tree)
        for node in ast.walk(tree):
            name = _response_class_uses(node)
            where = owner.get(node)
            if name and node not in allowed and BUILDERS.get(where) != name:
                problems.append(f"{rel}:{node.lineno}: {name} used outside its builder ({where})")
            if isinstance(node, ast.Call) and where in BUILDERS and rel.startswith("routers/"):
                builder_calls[where].add(_called_name(node))
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "field_data"
                and isinstance(node.ctx, ast.Load)
                and rel.startswith("routers/")
                and where not in BUILDERS
                and (rel, where) not in OTHER_FIELD_DATA_READS
            ):
                problems.append(f"{rel}: reads .field_data outside a builder ({where})")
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
        "a route validates its own answer": (
            devices,
            _INTERNAL_READ_RETURN,
            _INTERNAL_READ_RETURN.replace(
                "_device_to_response(device)",
                "DeviceResponse.model_validate(device, from_attributes=True).model_dump()",
            ),
        ),
        "a port route validates its own answer": (
            APP_DIR / "routers" / "ports.py",
            "        return [_port_to_response(p, redact_passwords=True) for p in ports]",
            "        return [PortResponse.model_validate(p, from_attributes=True) for p in ports]",
        ),
        "a route builds through an alias": (
            devices,
            _INTERNAL_READ_RETURN,
            "    answer = DeviceResponse\n"
            + _INTERNAL_READ_RETURN.replace(
                "_device_to_response(device)", "answer(**vars(device))"
            ),
        ),
        "a route validates through a module attribute": (
            devices,
            _INTERNAL_READ_RETURN,
            _INTERNAL_READ_RETURN.replace(
                "_device_to_response(device)",
                "schemas_device.DeviceResponse.model_validate(device, from_attributes=True)",
            ),
        ),
        "a route passes the class as a keyword argument": (
            devices,
            _INTERNAL_READ_RETURN,
            _INTERNAL_READ_RETURN.replace(
                "_device_to_response(device)", "_answer(device, model=DeviceResponse)"
            ),
        ),
        "a subclass of the response": (
            devices,
            "def _device_to_response(",
            "class _Clear(DeviceResponse):\n    pass\n\n\ndef _device_to_response(",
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
