"""THE internal client of a service process (issue #1346).

A converted service sends every call to a sibling HERD service through
`herd_common.internal_client.call_service`, which uses the pooled client its
lifespan opened with `internal_client_lifespan`. Building an httpx client anywhere
else in such a service would bring back a connection per call, and a client that
carries no pool limit, timeout policy, or cookie refusal of the shared one. The
services converted so far are `CONVERTED`; the others join as their lanes land.

Two checks, pure AST, no imports of the scanned code:

1. Client construction. Every `*.py` under `services/<svc>/app/` of each converted
   service, and under `services/common/herd_common/`, is scanned for a call that
   builds an httpx client or sends a one-off request:

   - `AsyncClient(...)` or `Client(...)` of the httpx module, through a name an
     `import httpx` or `import httpx as h` binds (`httpx.AsyncClient(...)`,
     `h.Client(...)`);
   - one of httpx's module-level request functions (`request`, `get`, `post`,
     `put`, `patch`, `delete`, `head`, `options`, `stream`) called the same way;
   - any of those names imported with `from httpx import ...` (aliases included)
     and called by the name the import binds.

   Each call is keyed by its file, the qualified name of the function it is in
   (`Class.method.inner`, `<module>` at the top level), and what it calls, never by
   its line. A call not in `EXEMPT` fails, and so does an `EXEMPT` entry that no
   call matches. `EXEMPT` holds the pooled client's own factory, `call_service`'s
   per-call fallback, and the clients for destinations that are not HERD services
   (they must never share the pool, its headers, or its timeouts with internal
   calls), each with its reason.

2. Lifespan wiring. A converted service whose `app/` calls `call_service` by that
   name (bare, or as an attribute such as `internal_client.call_service(...)`) or
   imports `herd_common.acl` (whose helpers call it) must open the client in
   `app/main.py`: the module-level function `lifespan` holds an `async with` whose
   context expression is a call of `internal_client_lifespan` (imported by that
   name from `herd_common.internal_client`), and that `async with` statement holds
   the lifespan's `yield`, so the client is open while the service serves and is
   closed after it stops.

Limits. The scan reads the source; it does not run it:

- not seen: a client constructor or request function reached another way
  (`getattr(httpx, "AsyncClient")`, `importlib.import_module("httpx")`, a name
  bound by assignment such as `factory = httpx.AsyncClient` and called later, a
  star import, `functools.partial(httpx.AsyncClient, ...)`), a client class of
  another library (`requests`, `aiohttp`, `urllib`), and a subclass of an httpx
  client defined in the service;
- not judged: whether an exempted function calls a HERD service after all, or
  whether a call to `call_service` targets one (both are read by a reviewer, not
  the scan); reference to a client class that builds nothing, such as an
  annotation `client: httpx.AsyncClient`, is never flagged;
- the lifespan check reads only `app/main.py` and only a function named
  `lifespan`; it does not follow a helper the lifespan calls, and it does not see
  `call_service` called through another name (`from ... import call_service as
  send`) or `herd_common.acl` imported under a different module path. A service
  that makes no sibling call (auth and user-profile today) is not required to open
  a client.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES = REPO_ROOT / "services"
HERD_COMMON = SERVICES / "common" / "herd_common"

# The services whose sibling calls go through the pooled client (issue #1346,
# lane 1). Reservations, cabling, inventory, ai-orchestrator, and execution join
# in later lanes.
CONVERTED = ("acl", "auth", "integration", "notifications", "secrets", "user-profile")

CLIENT_CLASSES = {"AsyncClient", "Client"}
REQUEST_FUNCTIONS = {
    "request",
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "head",
    "options",
    "stream",
}
CONSTRUCTORS = CLIENT_CLASSES | REQUEST_FUNCTIONS

EXEMPT: dict[tuple[str, str, str], str] = {
    (
        "services/common/herd_common/internal_client.py",
        "make_internal_client",
        "httpx.AsyncClient",
    ): "THE pooled client, opened once per process by internal_client_lifespan",
    (
        "services/common/herd_common/internal_client.py",
        "call_service",
        "httpx.AsyncClient",
    ): "the per-call client for code that runs with no pooled client installed",
    (
        "services/auth/app/services/oidc_service.py",
        "_client",
        "httpx.AsyncClient",
    ): "the OIDC provider, an operator-configured identity provider with its own TLS settings",
    (
        "services/integration/app/services/delivery.py",
        "deliver_one._post",
        "httpx.AsyncClient",
    ): "webhook delivery to a subscriber's URL, a destination outside HERD",
    (
        "services/notifications/app/services/dispatchers/chat.py",
        "ChatDispatcher.send._do_send",
        "httpx.AsyncClient",
    ): "the chat webhook an operator configures, a destination outside HERD",
    (
        "services/notifications/app/services/dispatchers/webhook.py",
        "WebhookDispatcher.send._do_send",
        "httpx.AsyncClient",
    ): "the outbound notification webhook an operator configures, a destination outside HERD",
}


def client_constructions(source: str) -> list[tuple[str, str]]:
    """(qualified name of the enclosing function, what is called) for every call in
    `source` that builds an httpx client or sends a one-off httpx request."""
    tree = ast.parse(source)
    modules: set[str] = set()
    imported: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "httpx":
            for alias in node.names:
                if alias.name in CONSTRUCTORS:
                    imported[alias.asname or alias.name] = alias.name

    found: list[tuple[str, str]] = []

    def _visit(node: ast.AST, scope: list[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.iter_child_nodes(node):
                _visit(child, [*scope, node.name])
            return
        if isinstance(node, ast.Call):
            func = node.func
            name = None
            if (
                isinstance(func, ast.Attribute)
                and func.attr in CONSTRUCTORS
                and isinstance(func.value, ast.Name)
                and func.value.id in modules
            ):
                name = func.attr
            elif isinstance(func, ast.Name) and func.id in imported:
                name = imported[func.id]
            if name is not None:
                found.append((".".join(scope) or "<module>", f"httpx.{name}"))
        for child in ast.iter_child_nodes(node):
            _visit(child, scope)

    _visit(tree, [])
    return found


def _scanned_files() -> list[Path]:
    files = sorted(HERD_COMMON.rglob("*.py"))
    for service in CONVERTED:
        app_dir = SERVICES / service / "app"
        assert app_dir.is_dir(), f"no app/ for converted service {service}"
        files += sorted(app_dir.rglob("*.py"))
    return files


def _found() -> set[tuple[str, str, str]]:
    found = set()
    for path in _scanned_files():
        relative = str(path.relative_to(REPO_ROOT))
        for owner, what in client_constructions(path.read_text()):
            found.add((relative, owner, what))
    return found


def test_converted_services_build_no_http_client_but_the_exempt_ones():
    found = _found()
    unlisted = sorted(found - set(EXEMPT))
    assert not unlisted, (
        "a converted service sends sibling calls through "
        "herd_common.internal_client.call_service (issue #1346); a client for a "
        "destination outside HERD is listed in EXEMPT with its reason:\n"
        + "\n".join(f"{p}: {owner}: {what}" for p, owner, what in unlisted)
    )
    stale = sorted(set(EXEMPT) - found)
    assert not stale, "EXEMPT entries no call matches:\n" + "\n".join(map(str, stale))


def _reaches_a_sibling(app_dir: Path) -> bool:
    for path in app_dir.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "call_service")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "call_service")
            ):
                return True
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                if node.module == "herd_common.acl":
                    return True
                if node.module == "herd_common" and any(a.name == "acl" for a in node.names):
                    return True
            if isinstance(node, ast.Import) and any(
                a.name == "herd_common.acl" for a in node.names
            ):
                return True
    return False


def lifespan_opens_the_client(source: str) -> bool:
    """Whether the module-level `lifespan` holds `async with internal_client_lifespan(...)`
    around its `yield`, the name imported from herd_common.internal_client."""
    tree = ast.parse(source)
    imported = any(
        isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module == "herd_common.internal_client"
        and any(a.name == "internal_client_lifespan" and a.asname is None for a in node.names)
        for node in tree.body
    )
    if not imported:
        return False
    for node in tree.body:
        if not (isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"):
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.AsyncWith):
                continue
            opens = any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "internal_client_lifespan"
                for item in inner.items
            )
            holds_yield = any(
                isinstance(sub, ast.Yield) for stmt in inner.body for sub in ast.walk(stmt)
            )
            if opens and holds_yield:
                return True
    return False


def test_a_converted_service_that_calls_a_sibling_opens_the_client_in_its_lifespan():
    reaching = [s for s in CONVERTED if _reaches_a_sibling(SERVICES / s / "app")]
    unwired = [
        f"services/{s}/app/main.py"
        for s in reaching
        if not lifespan_opens_the_client((SERVICES / s / "app" / "main.py").read_text())
    ]
    assert not unwired, (
        "wrap the lifespan's startup, yield, and shutdown in "
        "`async with internal_client_lifespan():` (issue #1346):\n" + "\n".join(unwired)
    )


def test_the_services_that_call_a_sibling_are_the_ones_expected():
    """Pins which converted services the lifespan check applies to, so a scan that
    stopped seeing call_service would show here rather than skip silently."""
    reaching = {s for s in CONVERTED if _reaches_a_sibling(SERVICES / s / "app")}
    assert reaching == {"acl", "integration", "notifications", "secrets"}


def test_the_construction_scan_finds_each_form_and_passes_the_rest():
    flagged = {
        "import httpx\nasync def f():\n    async with httpx.AsyncClient() as c: ...": [
            ("f", "httpx.AsyncClient")
        ],
        "import httpx as h\nc = h.Client()": [("<module>", "httpx.Client")],
        "import httpx\nclass A:\n    def m(self):\n        return httpx.post(u)": [
            ("A.m", "httpx.post")
        ],
        "from httpx import AsyncClient\ndef f():\n    def g():\n        AsyncClient()": [
            ("f.g", "httpx.AsyncClient")
        ],
        "from httpx import AsyncClient as AC\nAC(timeout=1)": [("<module>", "httpx.AsyncClient")],
        "from httpx import get\nget(u)": [("<module>", "httpx.get")],
        "import httpx\nhttpx.stream('GET', u)": [("<module>", "httpx.stream")],
    }
    for source, expected in flagged.items():
        assert client_constructions(source) == expected, source
    # The documented limits: each builds a client the scan does not see.
    missed = [
        "import httpx\nfactory = httpx.AsyncClient\nfactory()",
        "import httpx\ngetattr(httpx, 'AsyncClient')()",
        "import importlib\nimportlib.import_module('httpx').AsyncClient()",
        "from httpx import *\nAsyncClient()",
        "import functools, httpx\nfunctools.partial(httpx.AsyncClient)",
        "import requests\nrequests.get(u)",
    ]
    for source in missed:
        assert client_constructions(source) == [], source
    clean = [
        "import httpx\ndef f(client: httpx.AsyncClient) -> httpx.Response: ...",
        "import httpx\nraise httpx.ConnectError('x')",
        "from httpx import AsyncClient\nx: AsyncClient",
        "client.get(u)",
        "AsyncClient()",
        "import other\nother.AsyncClient()",
        "from .httpx import AsyncClient\nAsyncClient()",
        "await call_service(u, 'GET', '/p', timeout=5.0, auth=a)",
    ]
    for source in clean:
        assert client_constructions(source) == [], source


def test_the_lifespan_check_takes_only_the_client_around_the_yield():
    opens = (
        "from herd_common.internal_client import internal_client_lifespan\n"
        "async def lifespan(app):\n"
        "    async with internal_client_lifespan():\n"
        "        await start()\n"
        "        yield\n"
        "        await stop()\n"
    )
    assert lifespan_opens_the_client(opens)
    refused = {
        "not imported": opens.split("\n", 1)[1],
        "closed before the yield": (
            "from herd_common.internal_client import internal_client_lifespan\n"
            "async def lifespan(app):\n"
            "    async with internal_client_lifespan():\n"
            "        await start()\n"
            "    yield\n"
        ),
        "another context manager": (
            "from herd_common.internal_client import internal_client_lifespan\n"
            "async def lifespan(app):\n"
            "    async with other():\n"
            "        yield\n"
        ),
        "another function": (
            "from herd_common.internal_client import internal_client_lifespan\n"
            "async def startup(app):\n"
            "    async with internal_client_lifespan():\n"
            "        yield\n"
        ),
        "imported under an alias": (
            "from herd_common.internal_client import internal_client_lifespan as icl\n"
            "async def lifespan(app):\n"
            "    async with icl():\n"
            "        yield\n"
        ),
    }
    for what, source in refused.items():
        assert not lifespan_opens_the_client(source), what
