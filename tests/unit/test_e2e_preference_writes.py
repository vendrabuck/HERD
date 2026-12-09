"""Stack-free tests for how e2e tests keep the admin's saved preferences intact.

The pages save a changed search, filter, sort, or page size as a debounced PATCH
to user-profile, and the seeded e2e pass logs every test in as the same admin.
In nightly runs 48197259884 and 48219229231 a Playwright test refused the page's
preference writes with a route and removed that route in its `finally`; the
search it had typed was saved by a PATCH that left the page about 500 ms after
the typing, after the route was gone, and every later Inventory test saw a
filtered empty list. Two rules follow, both through
`tests.e2e.conftest.pw_refuse_preference_writes`, which routes
`PREFERENCES_ROUTE` to `pw_refuse_preference_write` and has no inverse:

1. A refusal of the page's preference writes is installed only through the
   helper and is never removed while the page lives.
2. In a Playwright module, a `finally` that writes a preference baseline back
   through the API first refuses the page's own writes, so the restore is the
   last write the server takes on every path, a failure mid-test included.

The scans below read `tests/e2e` with `ast`. What each one flags is in its
docstring; what none of them judges:

- Which page a refusal names: rule 2 accepts any call of the helper earlier in
  the same `finally`, not proof that it names the page whose write is pending.
- A restore outside a `finally` (a fixture that restores after a bare `yield`),
  and a restore whose write is reached only through a call the scan cannot
  resolve by name (a function passed as a value, a module imported other than
  `from .module import`).
- Selenium modules (no `playwright` import and no `pw_` helper imported from
  the conftest): Selenium has no request routing, and the one Selenium restore,
  in `tests/e2e/test_inventory.py`, navigates the page away first instead.
- A route installed on a whole browser context rather than a page.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e.conftest import (
    PREFERENCES_ROUTE,
    pw_refuse_preference_write,
    pw_refuse_preference_writes,
)
from tests.e2e.test_inventory import NO_MATCH, SEARCH_INPUT, _inventory_page_state

E2E_DIR = Path(__file__).resolve().parents[1] / "e2e"
PREFS_PATH = "user-profile/preferences"
HELPER = "pw_refuse_preference_writes"
HANDLER = "pw_refuse_preference_write"
WRITE_METHODS = {"PATCH", "PUT"}


# The helper and its handler.


class _FakeRoute:
    def __init__(self, method: str):
        self.request = SimpleNamespace(method=method)
        self.calls: list[str] = []

    def continue_(self):
        self.calls.append("continue")

    def abort(self):
        self.calls.append("abort")


def test_the_handler_lets_a_read_through():
    route = _FakeRoute("GET")
    pw_refuse_preference_write(route)
    assert route.calls == ["continue"]


@pytest.mark.parametrize("method", ["PATCH", "PUT", "POST", "DELETE"])
def test_the_handler_refuses_every_write(method):
    route = _FakeRoute(method)
    pw_refuse_preference_write(route)
    assert route.calls == ["abort"]


class _FakePage:
    def __init__(self, closed=False):
        self.calls: list[tuple] = []
        self.closed = closed

    def is_closed(self):
        return self.closed

    def route(self, url, handler):
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        self.calls.append(("route", url, handler))

    def unroute(self, url, handler=None):
        self.calls.append(("unroute", url, handler))

    def unroute_all(self, behavior=None):
        self.calls.append(("unroute_all", behavior))


def test_the_helper_routes_the_preferences_url_to_the_handler_and_removes_nothing():
    page = _FakePage()
    pw_refuse_preference_writes(page)
    assert page.calls == [("route", PREFERENCES_ROUTE, pw_refuse_preference_write)]
    assert PREFS_PATH in PREFERENCES_ROUTE


def test_the_helper_on_a_closed_page_returns_so_the_restore_after_it_runs():
    # Playwright raises on route() of a closed page; raising here would skip the
    # restore that follows the helper in a finally.
    page = _FakePage(closed=True)
    pw_refuse_preference_writes(page)
    assert page.calls == []


# The failure message of test_inventory_page_loads.


class _FakeInput:
    def __init__(self, value):
        self.value = value

    def get_attribute(self, name):
        assert name == "value"
        return self.value


class _FakeDriver:
    def __init__(self, search=None, no_match=False):
        self.search = search
        self.no_match = no_match

    def find_elements(self, by, value):
        if (by, value) == SEARCH_INPUT:
            return [] if self.search is None else [_FakeInput(self.search)]
        if (by, value) == NO_MATCH:
            return [object()] if self.no_match else []
        raise AssertionError(f"unexpected locator {(by, value)!r}")


def test_the_page_state_names_the_filtered_empty_state_and_the_saved_filter():
    driver = _FakeDriver(search="pw-untyped-dev-92f25204", no_match=True)
    assert _inventory_page_state(driver, {"search": "pw-untyped-dev-92f25204"}) == (
        "the page shows the filtered empty state ('No devices match the current "
        "filters.'); search box 'pw-untyped-dev-92f25204'; saved inventory filter "
        "{'search': 'pw-untyped-dev-92f25204'}"
    )


def test_the_page_state_says_when_neither_rows_nor_the_filtered_state_show():
    assert _inventory_page_state(_FakeDriver(search=""), {}) == (
        "the page shows neither a device row nor the filtered empty state; "
        "search box ''; saved inventory filter {}"
    )
    assert _inventory_page_state(_FakeDriver(), {}).endswith(
        "search box None; saved inventory filter {}"
    )


# Shared AST helpers.


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound to a string constant."""
    out: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value.value
    return out


def _is_prefs_pattern(expr: ast.expr, strings: dict[str, str]) -> bool:
    """A route pattern naming the preferences URL: a literal, a module constant, or
    the conftest's PREFERENCES_ROUTE."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return PREFS_PATH in expr.value
    if isinstance(expr, ast.Name):
        return expr.id == "PREFERENCES_ROUTE" or PREFS_PATH in strings.get(expr.id, "")
    return False


def _functions(tree: ast.AST) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Every function and method in `tree`, nested ones included, by name."""
    out: dict[str, list] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            out.setdefault(node.name, []).append(node)
    return out


def _method_calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == name
    ]


def _callee_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


# Rule 1: the refusal goes through the helper and is never removed.


def _aborts(handler: ast.expr, functions: dict[str, list]) -> bool:
    """A route handler other than the conftest's that calls `.abort(...)`: a lambda,
    or a name bound to a function defined anywhere in the module."""
    if isinstance(handler, ast.Lambda):
        bodies = [handler]
    elif isinstance(handler, ast.Name) and handler.id != HANDLER:
        bodies = functions.get(handler.id, [])
    else:
        bodies = []
    return any(_method_calls(body, "abort") for body in bodies)


def find_refusal_removals(source: str) -> list[int]:
    """Lines that remove a refusal of the page's preference writes.

    Flags `unroute_all(...)` (it removes every route, a refusal included); an
    `unroute(...)` that passes `pw_refuse_preference_write` or `PREFERENCES_ROUTE`;
    an `unroute(pattern)` with no handler whose pattern names the preferences URL
    (it removes every handler on that pattern); and an `unroute(pattern, handler)`
    on the preferences URL whose handler aborts (`_aborts`). An `unroute` of the
    preferences URL that names a handler that never aborts (a route that holds
    the page's GET, as `tests/e2e/test_inventory_saved_search_late_load_playwright.py`
    does) is not flagged.
    """
    tree = ast.parse(source)
    strings = _module_strings(tree)
    functions = _functions(tree)
    hits: set[int] = set()
    for call in _method_calls(tree, "unroute_all"):
        hits.add(call.lineno)
    for call in _method_calls(tree, "unroute"):
        args = [*call.args, *(k.value for k in call.keywords)]
        if any(isinstance(a, ast.Name) and a.id in {HANDLER, "PREFERENCES_ROUTE"} for a in args):
            hits.add(call.lineno)
        elif args and _is_prefs_pattern(args[0], strings):
            if len(args) == 1 or _aborts(args[1], functions):
                hits.add(call.lineno)
    return sorted(hits)


def find_own_refusal_handlers(source: str) -> list[int]:
    """Lines that route the preferences URL to a handler that aborts, other than
    the conftest's own.

    Flags `x.route(pattern, handler)` whose pattern names the preferences URL and
    whose handler is a lambda, or a function defined anywhere in the module, that
    calls `.abort(...)`. Such a refusal must come from `pw_refuse_preference_writes`,
    which nothing removes.
    """
    tree = ast.parse(source)
    strings = _module_strings(tree)
    functions = _functions(tree)
    hits: set[int] = set()
    for call in _method_calls(tree, "route"):
        if len(call.args) < 2 or not _is_prefs_pattern(call.args[0], strings):
            continue
        if _aborts(call.args[1], functions):
            hits.add(call.lineno)
    return sorted(hits)


# Rule 2: a restore in a finally refuses the page's writes first.


def _mentions_prefs(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Constant) and isinstance(n.value, str) and PREFS_PATH in n.value
        for n in ast.walk(node)
    )


class _Index:
    """Functions a module can call by name: its own and those of the e2e modules
    it imports with `from .module import ...`."""

    def __init__(self, tree: ast.Module, siblings: dict[str, ast.Module]):
        self.functions = _functions(tree)
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in siblings:
                for name, defs in _functions(siblings[node.module]).items():
                    self.functions.setdefault(name, []).extend(defs)

    def resolve(self, call: ast.Call) -> list:
        name = _callee_name(call)
        return self.functions.get(name, []) if name else []


def _is_direct_write(call: ast.Call, index: _Index) -> bool:
    """A call that sends PATCH or PUT to the preferences URL: a write method as a
    positional string, and the URL either in the call's own string arguments or
    in the body of the function it calls (a wrapper that builds the URL)."""
    if not any(isinstance(a, ast.Constant) and a.value in WRITE_METHODS for a in call.args):
        return False
    args = [*call.args, *(k.value for k in call.keywords)]
    if any(_mentions_prefs(a) for a in args):
        return True
    return any(_mentions_prefs(f) for f in index.resolve(call))


def _call_writes(call: ast.Call, index: _Index, depth: int, seen: set[int]) -> bool:
    if _is_direct_write(call, index):
        return True
    if depth == 0:
        return False
    for function in index.resolve(call):
        if id(function) in seen:
            continue
        seen.add(id(function))
        for inner in ast.walk(function):
            if isinstance(inner, ast.Call) and _call_writes(inner, index, depth - 1, seen):
                return True
    return False


def _writes_prefs(stmt: ast.stmt, index: _Index) -> bool:
    return any(isinstance(n, ast.Call) and _call_writes(n, index, 4, set()) for n in ast.walk(stmt))


def _refuses(stmt: ast.stmt) -> bool:
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == HELPER
        for n in ast.walk(stmt)
    )


def _is_playwright_module(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] == "playwright":
                return True
            if node.level == 1 and node.module == "conftest":
                if any(alias.name.startswith("pw_") for alias in node.names):
                    return True
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] == "playwright" for alias in node.names
        ):
            return True
    return False


def find_unguarded_restores(
    source: str, siblings: dict[str, ast.Module] | None = None
) -> list[int]:
    """Lines of a preference write in a `finally` that no earlier statement of that
    `finally` guards with `pw_refuse_preference_writes(...)`.

    Only Playwright modules are judged. A statement writes a preference when it
    holds a call that sends PATCH or PUT to the preferences URL (see
    `_is_direct_write`), or a call that reaches one through up to four calls
    resolved by name to functions or methods of the module or of an e2e module
    it imports from. Each `finally` is judged on its own top-level statements:
    the first that writes must come after one that calls the helper (anywhere
    inside it, so `if page is not None: pw_refuse_preference_writes(page)` counts).
    """
    tree = ast.parse(source)
    if not _is_playwright_module(tree):
        return []
    index = _Index(tree, siblings or {})
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try | ast.TryStar) or not node.finalbody:
            continue
        for stmt in node.finalbody:
            if _refuses(stmt):
                break
            if _writes_prefs(stmt, index):
                hits.append(stmt.lineno)
                break
    return sorted(hits)


def _e2e_sources() -> dict[str, str]:
    return {path.stem: path.read_text() for path in sorted(E2E_DIR.glob("*.py"))}


def _siblings() -> dict[str, ast.Module]:
    return {name: ast.parse(src) for name, src in _e2e_sources().items()}


# The detectors, each way.

_HISTORIC = """
from playwright.sync_api import expect
from .conftest import pw_api, pw_login

def _refuse_preference_writes(route):
    if route.request.method == "GET":
        route.continue_()
    else:
        route.abort()

def test_duplicate(pw_page):
    pw_page.route("**/api/user-profile/preferences**", _refuse_preference_writes)
    try:
        pass
    finally:
        pw_page.unroute("**/api/user-profile/preferences**", _refuse_preference_writes)
"""


def test_the_historic_leak_is_flagged_by_both_rule_1_scans():
    # The module refused with its own handler and removed it in its finally.
    assert find_own_refusal_handlers(_HISTORIC) == [12]
    assert find_refusal_removals(_HISTORIC) == [16]


def test_removing_the_helpers_refusal_is_flagged_every_way():
    src = (
        "from .conftest import PREFERENCES_ROUTE, pw_refuse_preference_write\n"
        "PREFS = '**/api/user-profile/preferences**'\n"
        "def t(page, context):\n"
        "    page.unroute(PREFERENCES_ROUTE, pw_refuse_preference_write)\n"
        "    page.unroute('**/elsewhere', handler=pw_refuse_preference_write)\n"
        "    page.unroute(PREFERENCES_ROUTE)\n"
        "    page.unroute('**/api/user-profile/preferences**')\n"
        "    page.unroute(PREFS)\n"
        "    page.unroute_all(behavior='ignoreErrors')\n"
        "    context.unroute_all()\n"
    )
    assert find_refusal_removals(src) == [4, 5, 6, 7, 8, 9, 10]


def test_unrouting_an_own_hold_or_another_url_is_not_a_removal():
    src = (
        "PREFS_GLOB = '**/api/user-profile/preferences'\n"
        "def t(page, hold):\n"
        "    page.unroute(PREFS_GLOB, hold)\n"
        "    page.unroute('**/api/inventory/devices', hold)\n"
        "    page.unroute('**/api/inventory/devices')\n"
    )
    assert find_refusal_removals(src) == []


def test_an_own_aborting_handler_on_the_preferences_url_is_flagged():
    src = (
        "PREFS = '**/api/user-profile/preferences**'\n"
        "def t(page):\n"
        "    def nested(route):\n"
        "        route.abort()\n"
        "    page.route(PREFS, nested)\n"
        "    page.route('**/api/user-profile/preferences', lambda r: r.abort())\n"
        "    page.route(PREFERENCES_ROUTE, nested)\n"
    )
    assert find_own_refusal_handlers(src) == [5, 6, 7]


def test_the_helper_a_hold_and_aborts_elsewhere_are_not_own_refusals():
    src = (
        "PREFS_GLOB = '**/api/user-profile/preferences'\n"
        "def t(page):\n"
        "    held = []\n"
        "    def hold(route):\n"
        "        if route.request.method == 'GET':\n"
        "            held.append(route)\n"
        "        else:\n"
        "            route.continue_()\n"
        "    def refuse(route):\n"
        "        route.abort()\n"
        "    page.route(PREFS_GLOB, hold)\n"
        "    page.route('**/api/inventory/devices', refuse)\n"
        "    page.route(PREFERENCES_ROUTE, pw_refuse_preference_write)\n"
    )
    assert find_own_refusal_handlers(src) == []


_RESTORES = """
from .conftest import pw_api, pw_refuse_preference_writes

def _set(page, value):
    pw_api(page, "PATCH", "/user-profile/preferences", json=value)

def _prefs_api(who, method, **kwargs):
    return pw_api(who, method, "/user-profile/preferences", **kwargs)

class Saved:
    def _write(self, v):
        _prefs_api(self.who, "PATCH", json=v)
    def restore(self):
        self._write(self.v)

def direct(pw_page):
    try:
        pass
    finally:
        pw_api(pw_page, "DELETE", "/inventory/devices/1")
        pw_api(pw_page, "PATCH", "/user-profile/preferences", json={})

def through_a_helper(pw_page):
    try:
        pass
    finally:
        _set(pw_page, {})

def through_a_method(saved):
    try:
        yield saved
    finally:
        saved.restore()

def guarded_too_late(pw_page):
    try:
        pass
    finally:
        _set(pw_page, {})
        pw_refuse_preference_writes(pw_page)

def put_counts(pw_page):
    try:
        pass
    finally:
        pw_api(pw_page, "PUT", "/user-profile/preferences", json={})
"""


def test_an_unguarded_restore_is_flagged_directly_through_helpers_and_methods():
    assert find_unguarded_restores(_RESTORES) == [21, 27, 33, 39, 46]


def test_a_guarded_restore_a_read_and_a_non_preference_write_pass():
    src = (
        "from .conftest import pw_api, pw_refuse_preference_writes\n"
        "def _set(page, value):\n"
        "    pw_api(page, 'PATCH', '/user-profile/preferences', json=value)\n"
        "def guarded(pw_page, page=None):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        if page is not None:\n"
        "            pw_refuse_preference_writes(page)\n"
        "        _set(pw_page, {})\n"
        "def reads_only(pw_page):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        pw_api(pw_page, 'GET', '/user-profile/preferences')\n"
        "        pw_api(pw_page, 'PATCH', '/inventory/devices/1', json={})\n"
        "def setup_write_outside_finally(pw_page):\n"
        "    _set(pw_page, {})\n"
    )
    assert find_unguarded_restores(src) == []


def test_a_selenium_module_is_not_judged():
    src = (
        "from .conftest import api_request\n"
        "def t(driver):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        api_request(driver, 'PATCH', '/user-profile/preferences', json={})\n"
    )
    assert find_unguarded_restores(src) == []


def test_a_method_imported_from_a_sibling_module_is_resolved():
    sibling = ast.parse(
        "def _prefs_api(who, method, **kw):\n"
        "    return pw_api(who, method, '/user-profile/preferences', **kw)\n"
        "class Saved:\n"
        "    def restore(self):\n"
        "        _prefs_api(self.who, 'PATCH', json={})\n"
    )
    src = (
        "from .conftest import pw_api\n"
        "from .test_lists import Saved\n"
        "def fixture(pw_page):\n"
        "    saved = Saved()\n"
        "    try:\n"
        "        yield saved\n"
        "    finally:\n"
        "        saved.restore()\n"
    )
    assert find_unguarded_restores(src, {"test_lists": sibling}) == [8]
    assert find_unguarded_restores(src, {}) == []


# The scans over tests/e2e.


def test_no_e2e_module_removes_a_preference_write_refusal():
    found = {
        name: lines for name, src in _e2e_sources().items() if (lines := find_refusal_removals(src))
    }
    assert found == {}


def test_no_e2e_module_refuses_preference_writes_with_its_own_handler():
    found = {
        name: lines
        for name, src in _e2e_sources().items()
        if (lines := find_own_refusal_handlers(src))
    }
    assert found == {}


def test_every_playwright_restore_refuses_the_pages_writes_first():
    siblings = _siblings()
    found = {
        name: lines
        for name, src in _e2e_sources().items()
        if (lines := find_unguarded_restores(src, siblings))
    }
    assert found == {}


def test_the_scan_sees_the_restores_it_guards():
    # Not vacuous: the e2e restores the scan judges are there to judge. Each of
    # these modules restores a preference baseline in a finally.
    siblings = _siblings()
    judged = set()
    for name, src in _e2e_sources().items():
        tree = ast.parse(src)
        if not _is_playwright_module(tree):
            continue
        index = _Index(tree, siblings)
        for node in ast.walk(tree):
            if isinstance(node, ast.Try) and any(
                _writes_prefs(stmt, index) for stmt in node.finalbody
            ):
                judged.add(name)
    assert judged >= {
        "test_inventory_expanded_playwright",
        "test_inventory_filters_playwright",
        "test_inventory_saved_search_late_load_playwright",
        "test_reservations_filters_playwright",
        "test_reservations_sort_playwright",
        "test_topologies_list_playwright",
        "test_topology_delete_in_use_playwright",
    }
