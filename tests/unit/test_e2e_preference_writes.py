"""Stack-free tests for how e2e tests keep the admin's saved preferences intact.

The pages save a changed search, filter, sort, or page size as a debounced PATCH
to user-profile, and the seeded e2e pass logs every test in as the same admin.
In nightly runs 48197259884 and 48219229231 a Playwright test refused the page's
preference writes with a route and removed that route in its `finally`; the
search it had typed was saved by a PATCH that left the page about 500 ms after
the typing, after the route was gone, and the Selenium Inventory tests that ran
later met a filtered empty list (two failures, four skips; the Playwright
inventory tests clear the filters locally and passed). Three rules follow, all
through `tests.e2e.conftest.pw_refuse_preference_writes`, which routes
`PREFERENCES_ROUTE` to `pw_refuse_preference_write` and has no inverse:

1. A refusal of the page's preference writes is installed only through the
   helper and is never removed while the page lives.
2. In a Playwright module, a `finally` that writes a preference baseline back
   through the API first refuses the page's own writes, so the restore follows
   every write the page can still send, a failure mid-test included. A write
   already in flight when the route is added can still land, at most one
   network round trip later; that window is accepted.
3. Each test in `REFUSING_TESTS`, whose UI actions must persist nothing, calls
   the helper on its page as a top-level statement of the test function before
   its first `goto`, `fill`, `select_option`, `click`, `type`, or `press` call.
   An entry naming a module or test that no longer exists fails.

The scans below read `tests/e2e` with `ast`. What each one flags is in its
docstring; `x.route(...)` and `x.unroute(...)` are matched by attribute name, so
a browser context's calls are judged like a page's. What none of them judges:

- Which tests belong in `REFUSING_TESTS`: the table is kept by hand.
- Which page a refusal names in a `finally`: rule 2 accepts any call of the
  helper earlier in the same `finally`, not proof that it names the page whose
  write is pending, nor that the call runs (one in a lambda or in a branch not
  taken counts).
- A popup or a second page in the same context: the route is per page, so only
  the page passed to the helper is covered.
- A preferences route registered after the helper whose handler continues the
  request: the newest route runs first and overrides the refusal.
- A removal whose pattern or handler is a local variable, an f-string, or a
  parameter: only a string literal, a module-level string constant,
  `PREFERENCES_ROUTE`, and `pw_refuse_preference_write` are read.
- The helper imported under an alias or called as `conftest.<name>(...)`: such
  a call is not recognized as the helper, so rule 2 flags the restore after it
  and rule 3 fails its test.
- A restore outside a `finally` (a fixture that restores after a bare
  `yield`); a restore whose write is reached only through a call the scan
  cannot resolve by name (a function passed as a value, a module imported other
  than `from .module import`) or through more than four calls; and a restore
  the scan does not read as a write: `httpx.patch(...)`, `method="PATCH"` passed
  as a keyword, a URL held in a module constant, or a DELETE.
- Selenium modules (no `playwright` import and no `pw_` helper imported from
  the conftest): Selenium has no request routing, and the one Selenium restore,
  in `tests/e2e/test_inventory.py`, navigates the page away first instead.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError

from tests.e2e.conftest import (
    PREFERENCES_ROUTE,
    pw_refuse_preference_write,
    pw_refuse_preference_writes,
)
from tests.e2e.test_inventory import (
    NO_MATCH,
    SEARCH_INPUT,
    _describe_saved_inventory_filter,
    _inventory_page_state,
)

E2E_DIR = Path(__file__).resolve().parents[1] / "e2e"
PREFS_PATH = "user-profile/preferences"
HELPER = "pw_refuse_preference_writes"
HANDLER = "pw_refuse_preference_write"
WRITE_METHODS = {"PATCH", "PUT"}
# Route handler calls that end the request in the handler itself.
ENDING_CALLS = {"abort", "fulfill"}
# The page calls rule 3 judges as UI actions.
UI_ACTIONS = {"goto", "fill", "select_option", "click", "type", "press"}

# Rule 3: (module, test function) whose UI actions must persist nothing, and the
# page each drives. Both type or clear an Inventory search or filter and restore
# no baseline, so their refusal must be in place before the first UI action.
REFUSING_TESTS = {
    (
        "test_failed_reads_playwright",
        "test_a_classified_reservation_reads_as_classified_while_the_list_fails",
    ): "page",
    (
        "test_failed_reads_playwright",
        "test_the_review_never_says_no_commands_when_they_could_not_be_read",
    ): "page",
    (
        "test_device_untyped_field_values_playwright",
        "test_duplicate_leaves_out_values_under_renamed_fields_and_names_them",
    ): "pw_page",
    (
        "test_toast_placement_playwright",
        "test_inventory_list_toasts_cover_no_control_at_the_bottom",
    ): "pw_page",
}


# The helper, its handler, and its route pattern.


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
    def __init__(self, closed=False, route_error=None):
        self.calls: list[tuple] = []
        self.closed = closed
        self.route_error = route_error

    def is_closed(self):
        return self.closed

    def route(self, url, handler):
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        if self.route_error is not None:
            raise self.route_error
        self.calls.append(("route", url, handler))

    def unroute(self, url, handler=None):
        self.calls.append(("unroute", url, handler))

    def unroute_all(self, behavior=None):
        self.calls.append(("unroute_all", behavior))


def test_the_helper_routes_the_preferences_url_to_the_handler_and_removes_nothing():
    page = _FakePage()
    pw_refuse_preference_writes(page)
    assert page.calls == [("route", PREFERENCES_ROUTE, pw_refuse_preference_write)]


def test_the_helper_on_a_closed_page_returns_so_the_restore_after_it_runs():
    # Playwright raises on route() of a closed page; raising here would skip the
    # restore that follows the helper in a finally.
    page = _FakePage(closed=True)
    pw_refuse_preference_writes(page)
    assert page.calls == []


def test_the_helper_on_a_page_whose_route_raises_prints_one_line_and_returns(capsys):
    # A crashed target is not closed, but route() raises Playwright's Error; the
    # restore after the helper in a finally must still run.
    page = _FakePage(route_error=PlaywrightError("Target crashed\nCall log:\n  - details"))
    pw_refuse_preference_writes(page)
    assert page.calls == []
    assert capsys.readouterr().out == (
        "preference writes not refused: page.route raised Target crashed\n"
    )


def test_the_helper_lets_any_other_error_from_route_through():
    page = _FakePage(route_error=ValueError("not a Playwright error"))
    with pytest.raises(ValueError, match="not a Playwright error"):
        pw_refuse_preference_writes(page)


def test_the_route_pattern_is_pinned():
    assert PREFERENCES_ROUTE == "**/api/user-profile/preferences**"


@pytest.mark.parametrize(
    ("url", "matches"),
    [
        ("https://192.0.2.10/api/user-profile/preferences", True),
        ("https://192.0.2.10/api/user-profile/preferences?fields=saved_filters", True),
        ("https://192.0.2.10:8443/api/user-profile/preferences", True),
        ("https://192.0.2.10/api/inventory/devices", False),
        ("https://192.0.2.10/api/notifications/notifications/preferences", False),
        ("https://192.0.2.10/api/user-profile/me", False),
    ],
)
def test_the_route_pattern_matches_the_preferences_calls_and_nothing_unrelated(url, matches):
    # Playwright's own matcher, the pure-Python one `page.route` uses for a glob
    # string. It lives in a private module: if an upgrade moves it, this test
    # fails at the import, and the pinned string above still holds.
    from playwright._impl.isomorphic.url_match import url_matches

    assert url_matches(None, url, PREFERENCES_ROUTE) is matches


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


class _FakeResponse:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self.body = body

    def json(self):
        if self.body is None:
            raise AssertionError("an unanswered read has no body to parse")
        return self.body


def test_the_page_state_names_the_filtered_empty_state_and_the_saved_filter():
    driver = _FakeDriver(search="pw-untyped-dev-92f25204", no_match=True)
    assert _inventory_page_state(driver, "{'search': 'pw-untyped-dev-92f25204'}") == (
        "the page shows the filtered empty state ('No devices match the current "
        "filters.'); search box 'pw-untyped-dev-92f25204'; saved inventory filter: "
        "{'search': 'pw-untyped-dev-92f25204'}"
    )


def test_the_page_state_says_when_neither_rows_nor_the_filtered_state_show():
    assert _inventory_page_state(_FakeDriver(search=""), "none saved") == (
        "the page shows neither a device row nor the filtered empty state; "
        "search box ''; saved inventory filter: none saved"
    )
    assert _inventory_page_state(_FakeDriver(), "none saved").endswith(
        "search box None; saved inventory filter: none saved"
    )


@pytest.mark.parametrize(
    ("response", "described"),
    [
        (
            _FakeResponse(200, {"saved_filters": {"inventory": {"search": "x"}}}),
            "{'search': 'x'}",
        ),
        (_FakeResponse(200, {"saved_filters": {"inventory": {}}}), "none saved"),
        (_FakeResponse(200, {"saved_filters": {"reservations": {"search": "y"}}}), "none saved"),
        (_FakeResponse(200, {"saved_filters": None}), "none saved"),
        (_FakeResponse(200, {}), "none saved"),
        (_FakeResponse(503), "could not be read: HTTP 503"),
        (_FakeResponse(401), "could not be read: HTTP 401"),
    ],
)
def test_the_saved_filter_is_told_apart_from_none_saved_and_from_a_failed_read(response, described):
    assert _describe_saved_inventory_filter(response) == described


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


def _ends_requests(handler: ast.expr, functions: dict[str, list]) -> bool:
    """A route handler other than the conftest's that ends a request itself, with
    `.abort(...)` or `.fulfill(...)`: a lambda, or a name bound to a function
    defined anywhere in the module."""
    if isinstance(handler, ast.Lambda):
        bodies = [handler]
    elif isinstance(handler, ast.Name) and handler.id != HANDLER:
        bodies = functions.get(handler.id, [])
    else:
        bodies = []
    return any(_method_calls(body, name) for body in bodies for name in ENDING_CALLS)


def find_refusal_removals(source: str) -> list[int]:
    """Lines that remove a refusal of the page's preference writes.

    Flags `unroute_all(...)` (it removes every route, a refusal included); an
    `unroute(...)` that passes `pw_refuse_preference_write` or `PREFERENCES_ROUTE`;
    an `unroute(pattern)` with no handler whose pattern names the preferences URL
    (it removes every handler on that pattern); and an `unroute(pattern, handler)`
    on the preferences URL whose handler aborts or fulfills a request
    (`_ends_requests`). An `unroute` of the preferences URL that names a handler
    that does neither (a route that holds the page's GET, as
    `tests/e2e/test_inventory_saved_search_late_load_playwright.py` does) is not
    flagged.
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
            if len(args) == 1 or _ends_requests(args[1], functions):
                hits.add(call.lineno)
    return sorted(hits)


def find_own_refusal_handlers(source: str) -> list[int]:
    """Lines that route the preferences URL to a handler that ends requests
    itself, other than the conftest's own.

    Flags `x.route(pattern, handler)` whose pattern names the preferences URL and
    whose handler is a lambda, or a function defined anywhere in the module, that
    calls `.abort(...)` or `.fulfill(...)` (answering a write with a made-up
    response refuses it as surely as aborting it). Such a refusal must come from
    `pw_refuse_preference_writes`, which nothing removes. A handler that fulfills
    only the page's reads is flagged too: the scan does not read which method a
    branch serves.
    """
    tree = ast.parse(source)
    strings = _module_strings(tree)
    functions = _functions(tree)
    hits: set[int] = set()
    for call in _method_calls(tree, "route"):
        if len(call.args) < 2 or not _is_prefs_pattern(call.args[0], strings):
            continue
        if _ends_requests(call.args[1], functions):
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


def _is_helper_call(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Name) and call.func.id == HELPER


def _calls_in_source_order(node: ast.AST) -> list[ast.Call]:
    calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
    return sorted(calls, key=lambda c: (c.lineno, c.col_offset))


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
    it imports from. Each `finally` is read call by call in source order, nested
    statements included: the first call that writes must come after a call of the
    helper. So `if page is not None: pw_refuse_preference_writes(page)` before the
    restore counts, and a restore before the helper inside one `if`, `with`, `for`,
    or inner `try` is flagged. The line reported is the writing call's.
    """
    tree = ast.parse(source)
    if not _is_playwright_module(tree):
        return []
    index = _Index(tree, siblings or {})
    hits: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try | ast.TryStar) or not node.finalbody:
            continue
        for call in _calls_in_source_order(ast.Module(body=node.finalbody, type_ignores=[])):
            if _is_helper_call(call):
                break
            if _call_writes(call, index, 4, set()):
                hits.add(call.lineno)
                break
    return sorted(hits)


# Rule 3: a test whose UI actions must persist nothing refuses before its first.


def late_refusal(source: str, function: str, page: str) -> str | None:
    """Why `function` in `source` does not refuse `page`'s preference writes before
    its first UI action, or None when it does.

    The function is looked up among the module's top-level functions. Its body
    must hold `pw_refuse_preference_writes(<page>)` as a statement of its own at
    the function's top level (not inside an `if`, `try`, `with`, or loop), and no
    call of a method named in `UI_ACTIONS` anywhere in the function, nested
    functions included, may start before that statement ends. Helpers the test
    calls (`pw_login`, `pw_api`) are not read.
    """
    tree = ast.parse(source)
    found = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == function
    ]
    if not found:
        return f"no test function {function}"
    test = found[0]
    refusal = next(
        (
            stmt
            for stmt in test.body
            if isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and _is_helper_call(stmt.value)
            and [a.id if isinstance(a, ast.Name) else None for a in stmt.value.args] == [page]
            and not stmt.value.keywords
        ),
        None,
    )
    if refusal is None:
        return f"{function} never calls {HELPER}({page}) at its top level"
    for call in _calls_in_source_order(test):
        if not (isinstance(call.func, ast.Attribute) and call.func.attr in UI_ACTIONS):
            continue
        if (call.lineno, call.col_offset) < (refusal.end_lineno, refusal.end_col_offset):
            return (
                f"{function} calls .{call.func.attr}() on line {call.lineno}, before "
                f"{HELPER}({page}) on line {refusal.lineno}"
            )
        break
    return None


def refusing_table_problems(
    table: dict[tuple[str, str], str], sources: dict[str, str]
) -> dict[tuple[str, str], str]:
    """Each entry of a `REFUSING_TESTS`-shaped table whose module is missing from
    `sources` (module name to source) or whose test fails `late_refusal`."""
    problems = {}
    for (module, function), page in table.items():
        if module not in sources:
            problems[(module, function)] = f"no e2e module {module}"
        elif problem := late_refusal(sources[module], function, page):
            problems[(module, function)] = problem
    return problems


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


def test_a_fulfilling_handler_is_an_own_refusal_and_its_unroute_a_removal():
    src = (
        "PREFS = '**/api/user-profile/preferences**'\n"
        "def refuse(route):\n"
        "    route.fulfill(status=503, body='')\n"
        "def t(page, context):\n"
        "    page.route(PREFS, refuse)\n"
        "    context.route(PREFS, lambda r: r.fulfill(status=200, json={}))\n"
        "    page.unroute(PREFS, refuse)\n"
        "    context.unroute(PREFS, handler=refuse)\n"
    )
    assert find_own_refusal_handlers(src) == [5, 6]
    assert find_refusal_removals(src) == [7, 8]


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


def test_a_restore_before_the_helper_inside_one_statement_is_flagged():
    src = (
        "import contextlib\n"
        "from playwright.sync_api import expect\n"
        "from .conftest import pw_api, pw_refuse_preference_writes\n"
        "def in_an_if(page):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        if page is not None:\n"
        "            pw_api(page, 'PATCH', '/user-profile/preferences', json={})\n"
        "            pw_refuse_preference_writes(page)\n"
        "def in_a_with(page):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        with contextlib.suppress(Exception):\n"
        "            pw_api(page, 'PATCH', '/user-profile/preferences', json={})\n"
        "            pw_refuse_preference_writes(page)\n"
        "def in_a_loop(pages):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        for p in pages:\n"
        "            pw_api(p, 'PATCH', '/user-profile/preferences', json={})\n"
        "            pw_refuse_preference_writes(p)\n"
        "def in_an_inner_try(page):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        try:\n"
        "            pw_api(page, 'PATCH', '/user-profile/preferences', json={})\n"
        "        finally:\n"
        "            pw_refuse_preference_writes(page)\n"
        "def helper_first_in_one_if(page):\n"
        "    try:\n"
        "        pass\n"
        "    finally:\n"
        "        if page is not None:\n"
        "            pw_refuse_preference_writes(page)\n"
        "            pw_api(page, 'PATCH', '/user-profile/preferences', json={})\n"
    )
    assert find_unguarded_restores(src) == [9, 16, 23, 30]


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


_REFUSING = """
from playwright.sync_api import expect
from .conftest import pw_api, pw_login, pw_refuse_preference_writes

def refuses_first(pw_page):
    pw_login(pw_page)
    pw_api(pw_page, "GET", "/inventory/devices")
    pw_refuse_preference_writes(pw_page)
    try:
        pw_page.goto("/inventory")
        pw_page.get_by_placeholder("Search").fill("x")
    finally:
        pass

def no_refusal(pw_page):
    pw_page.goto("/inventory")

def refuses_after_goto(pw_page):
    pw_page.goto("/inventory")
    pw_refuse_preference_writes(pw_page)
    pw_page.get_by_placeholder("Search").fill("x")

def refuses_after_a_fill_in_a_try(pw_page):
    try:
        pw_page.get_by_placeholder("Search").fill("x")
    finally:
        pass
    pw_refuse_preference_writes(pw_page)

def refuses_inside_an_if(pw_page):
    if pw_page:
        pw_refuse_preference_writes(pw_page)
    pw_page.goto("/inventory")

def refuses_another_page(pw_page, other):
    pw_refuse_preference_writes(other)
    pw_page.goto("/inventory")

def refuses_after_a_click_in_a_nested_function(pw_page):
    def clear():
        pw_page.get_by_role("button").click()
    pw_refuse_preference_writes(pw_page)
    clear()

def refuses_after_a_press_on_one_line(pw_page):
    pw_page.keyboard.press("Enter"); pw_refuse_preference_writes(pw_page)

def refuses_with_no_ui_action(pw_page):
    pw_refuse_preference_writes(pw_page)

class Holder:
    def method_refuses(self, pw_page):
        pw_refuse_preference_writes(pw_page)
"""


@pytest.mark.parametrize(
    ("function", "problem"),
    [
        ("refuses_first", None),
        ("refuses_with_no_ui_action", None),
        ("no_refusal", f"no_refusal never calls {HELPER}(pw_page) at its top level"),
        (
            "refuses_after_goto",
            f"refuses_after_goto calls .goto() on line 19, before {HELPER}(pw_page) on line 20",
        ),
        (
            "refuses_after_a_fill_in_a_try",
            "refuses_after_a_fill_in_a_try calls .fill() on line 25, before "
            f"{HELPER}(pw_page) on line 28",
        ),
        (
            "refuses_inside_an_if",
            f"refuses_inside_an_if never calls {HELPER}(pw_page) at its top level",
        ),
        (
            "refuses_another_page",
            f"refuses_another_page never calls {HELPER}(pw_page) at its top level",
        ),
        (
            "refuses_after_a_click_in_a_nested_function",
            "refuses_after_a_click_in_a_nested_function calls .click() on line 41, before "
            f"{HELPER}(pw_page) on line 42",
        ),
        (
            "refuses_after_a_press_on_one_line",
            "refuses_after_a_press_on_one_line calls .press() on line 46, before "
            f"{HELPER}(pw_page) on line 46",
        ),
        ("method_refuses", "no test function method_refuses"),
        ("gone", "no test function gone"),
    ],
)
def test_a_late_or_missing_refusal_is_named(function, problem):
    assert late_refusal(_REFUSING, function, "pw_page") == problem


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


def test_every_test_that_must_persist_nothing_refuses_before_its_first_ui_action():
    assert refusing_table_problems(REFUSING_TESTS, _e2e_sources()) == {}


def test_a_stale_refusing_tests_entry_is_named():
    # An entry whose module or test is gone fails rather than passing for want
    # of anything to judge.
    module = "test_device_untyped_field_values_playwright"
    table = {
        ("test_no_such_module_playwright", "test_x"): "pw_page",
        (module, "test_renamed_away"): "pw_page",
    }
    assert refusing_table_problems(table, _e2e_sources()) == {
        ("test_no_such_module_playwright", "test_x"): (
            "no e2e module test_no_such_module_playwright"
        ),
        (module, "test_renamed_away"): "no test function test_renamed_away",
    }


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
