"""Ask one app every route it holds, at the route's path with one slash more or less.

Used by tests/unit/test_exact_paths_wiring.py, which calls `ask` on the real app of each
service in a process of its own, and on small apps of its own in process. It imports
nothing of the repo, so a service's interpreter can load it beside its package `app`.
"""

import re
from collections.abc import Iterator

from fastapi.routing import iter_route_contexts
from starlette.routing import Match, Mount, Route, WebSocketRoute
from starlette.testclient import TestClient

_PARAMETER = re.compile(r"\{[^}:]+(?::(\w+))?\}")
_VALUES = {None: "00000000-0000-4000-8000-000000000000", "int": "7", "float": "7.5"}


def _filled(path: str) -> str:
    return _PARAMETER.sub(lambda m: _VALUES.get(m.group(1), _VALUES[None]), path)


def _walk(routes, prefix: str, problems: list[str]) -> Iterator[tuple[str, str]]:
    """(method, path) of every HTTP route, those of a mounted app under its path."""
    for context in iter_route_contexts(routes):
        route = context.original_route
        if isinstance(route, WebSocketRoute):
            continue
        if isinstance(route, Mount):
            if not route.routes:
                problems.append(f"{prefix}{context.path} mounts an app whose routes are not known")
            yield "GET", f"{prefix}{context.path}/"
            yield from _walk(route.routes, prefix + context.path, problems)
        elif isinstance(route, Route):
            for method in sorted((context.methods or {"GET"}) - {"HEAD"}):
                yield method, _filled(prefix + context.path)
        else:
            problems.append(f"{type(route).__name__} is a kind of route this test does not read")


def _has_route(app, method: str, path: str) -> bool:
    """Whether the app's own table, mounted apps included, holds a route at `path`."""

    def held(routes, scope) -> bool:
        for route in routes:
            match, child = route.matches(scope)
            if match is Match.NONE:
                continue
            if not isinstance(route, Mount) or held(route.routes, {**scope, **child}):
                return True
        return False

    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    return held(app.routes, scope)


def ask(app) -> dict:
    """`answers`: [method, path asked, status, Location or None] for each route whose other
    form is not a route itself, and for any other form that is answered with a `Location`;
    `problems`: what could not be asked."""
    problems: list[str] = []
    answers = []
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    for method, path in _walk(app.routes, "", problems):
        # A mounted app's own root (`/inner/`) need not be a route, so a path that ends
        # with a slash is asked without this.
        if not path.endswith("/") and not _has_route(app, method, path):
            problems.append(f"{method} {path} does not reach the route it was made from")
        other = path[:-1] if path.endswith("/") else f"{path}/"
        # An empty path cannot be sent: a client sends it as "/", the route itself.
        if not other:
            continue
        body = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
        answer = client.request(method, other, **body)
        location = answer.headers.get("location")
        # Asked first: an included router that holds a mounted app matches every path
        # under it, so a match alone does not say that the other form is a route.
        if location is None and _has_route(app, method, other):
            continue
        answers.append([method, other, answer.status_code, location])
    return {"answers": answers, "problems": problems}
