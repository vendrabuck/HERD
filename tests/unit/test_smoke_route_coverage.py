"""Route coverage guard for the Playwright smoke pass (issue #1303).

No stack, no Node: this reads `frontend/src/routes.tsx` as text and checks it
against the smoke pass's table, `tests/e2e/smoke_routes.py`, in both
directions:

- every path routes.tsx declares is in `ROUTES` (loaded by the smoke pass) or
  in `EXEMPT` (with a reason), so a new page cannot merge without a smoke
  entry or a written reason;
- every `ROUTES` entry and every `EXEMPT` key is a path routes.tsx declares,
  so a removed or renamed route cannot leave a stale entry behind;
- no path is listed twice, or in both tables, and every reason is written.

A `<Route ...>` tag counts when it is in code (not in a comment). Its `path`
is read from `path="..."`, `path='...'`, `path={"..."}`, a backtick string
with no `${`, or `path={NAME}` where NAME is imported from `@/lib/sso` and
that file has `export const NAME = "..."`. The guard FAILS, rather than
guess, on: an `index` route; any other `path` expression; a spread attribute
(`{...props}`); a path that is neither absolute nor `*` (a nested relative
path, which it would have to join); a self-closing Route with no path; a
`<Route` that the scanner finds inside a string literal; and a `<Route`
element, or a `useRoutes(`, `createBrowserRouter(`, `createHashRouter(`, or
`createMemoryRouter(` call, in any non-test file of `frontend/src` other than
routes.tsx (`App.tsx` renders `appRouteElements` inside the shell it hands to
routes.tsx's `createAppRouter`, issue #1342). A Route with no path that has
children is a layout route and adds no path. An
error about one Route tag names that tag's line (an unbalanced brace inside
it included); a Route that is never closed
names no line. The parser, the other-file scan (`routes_declared_elsewhere`),
and the duplicate check (`paths_declared_twice`) are each proven on fixture
sources in both directions, as well as run on the real tree.

It also checks the table against the route tree: a route's `in_layout` is
true exactly when an enclosing Route's `element` renders `AppLayout`; the
routes the smoke pass loads `scroll_exempt` are exactly those whose element
renders a page in the frontend's `NO_PAGE_SCROLL_BY_DESIGN` list
(`frontend/src/test/pages/pageScrollContainer.test.tsx`); every field a route
names is one of `PLACEHOLDERS`, and a `signed_out` route names none (the
objects are created with the admin's token); and the exempt `/login` names a
test the smoke module defines.

Limits: the scanner tracks `'`, `"`, and backtick strings and `//` and
`/* */` comments, not JSX text, so a quote character in JSX text reads as the
start of a string to the end of its line (a `'` or `"` string never spans a
line): a `<Route` after it on that line fails the guard as a Route in a string;
a `//` after it on that line, inside a real string, can read as a comment and
hide a Route on that line. A quote in JSX text inside a Route's `element={...}`
can misread the rest of that tag. A template literal is one string to its
next backtick (a `${...}` holding a backtick is misread). A Route element
under another name (an aliased import or a wrapper component), routes built
from objects in routes.tsx (`createRoutesFromElements` input other than
`<Route>` tags), and paths that differ only by a trailing slash are not
judged. What the smoke tests assert on each page is judged by their own
stack-free proofs, not here.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.e2e.smoke_routes import EXEMPT, PLACEHOLDERS, ROUTES, Landmark, SmokeRoute

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
ROUTES_TSX = FRONTEND_SRC / "routes.tsx"
SSO_TS = FRONTEND_SRC / "lib" / "sso.ts"
SCROLL_TEST = FRONTEND_SRC / "test" / "pages" / "pageScrollContainer.test.tsx"
SMOKE_MODULE = REPO_ROOT / "tests" / "e2e" / "test_smoke_playwright.py"
SSO_MODULE = "@/lib/sso"
LOGIN_TEST = "test_admin_signs_in_through_the_login_page"


class RouteParseError(AssertionError):
    """routes.tsx holds a Route the guard cannot classify."""


@dataclass(frozen=True)
class Segment:
    kind: str  # "code", "string", or "comment"
    start: int
    end: int


def segments(src: str) -> list[Segment]:
    """Split `src` into code, string-literal, and comment spans (see Limits)."""
    out: list[Segment] = []
    i = start = 0
    n = len(src)
    while i < n:
        two = src[i : i + 2]
        if two in ("//", "/*") or src[i] in "'\"`":
            if i > start:
                out.append(Segment("code", start, i))
            if two == "//":
                end = src.find("\n", i)
                end = n if end == -1 else end
                out.append(Segment("comment", i, end))
            elif two == "/*":
                end = src.find("*/", i + 2)
                end = n if end == -1 else end + 2
                out.append(Segment("comment", i, end))
            else:
                quote = src[i]
                j = i + 1
                while j < n and src[j] != quote:
                    if src[j] == "\\":
                        j += 1
                    elif src[j] == "\n" and quote != "`":
                        break
                    j += 1
                end = min(j + 1, n)
                out.append(Segment("string", i, end))
            i = start = end
            continue
        i += 1
    if start < n:
        out.append(Segment("code", start, n))
    return out


def _line(src: str, index: int) -> int:
    return src.count("\n", 0, index) + 1


def _read_balanced(src: str, i: int, line: int) -> int:
    """Index just past the `}` that closes the `{` at `src[i]` (quotes skipped);
    `line` is the Route tag's line, which an unbalanced error names."""
    depth = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in "'\"`":
            j = i + 1
            while j < n and src[j] != ch:
                j += 2 if src[j] == "\\" else 1
            i = j + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise RouteParseError(f"routes.tsx:{line}: unbalanced braces in a Route tag")


@dataclass
class RouteTag:
    line: int
    attrs: dict[str, str | None]  # name to raw value text (quotes or braces kept)
    self_closing: bool
    end: int


_ATTR_NAME = re.compile(r"[A-Za-z_][\w:-]*")


def parse_tag(src: str, i: int) -> RouteTag:
    """Parse the Route tag whose `<Route` starts at `src[i]`."""
    line = _line(src, i)
    i += len("<Route")
    attrs: dict[str, str | None] = {}
    n = len(src)
    while i < n:
        while i < n and src[i].isspace():
            i += 1
        if src.startswith("/>", i):
            return RouteTag(line, attrs, True, i + 2)
        if src.startswith(">", i):
            return RouteTag(line, attrs, False, i + 1)
        if src[i] == "{":
            raise RouteParseError(f"routes.tsx:{line}: a spread attribute on a Route")
        match = _ATTR_NAME.match(src, i)
        if not match:
            raise RouteParseError(f"routes.tsx:{line}: cannot read a Route attribute")
        name = match.group()
        i = match.end()
        while i < n and src[i].isspace():
            i += 1
        if not src.startswith("=", i):
            attrs[name] = None
            continue
        i += 1
        while i < n and src[i].isspace():
            i += 1
        if src[i] in "'\"":
            end = src.index(src[i], i + 1) + 1
        elif src[i] == "{":
            end = _read_balanced(src, i, line)
        else:
            raise RouteParseError(f"routes.tsx:{line}: cannot read the value of {name}")
        attrs[name] = src[i:end]
        i = end
    raise RouteParseError(f"routes.tsx:{line}: a Route tag that never closes")


def sso_constants(sso_src: str) -> dict[str, str]:
    return dict(re.findall(r'^export const (\w+) = "([^"\\]*)";', sso_src, re.M))


def sso_imports(routes_src: str) -> set[str]:
    names: set[str] = set()
    for group in re.findall(
        r"import\s*\{([^}]*)\}\s*from\s*[\"']" + re.escape(SSO_MODULE) + r"[\"']", routes_src
    ):
        for part in group.split(","):
            words = part.split()
            if len(words) == 1:
                names.add(words[0])
    return names


def _path_value(raw: str, line: int, constants: dict[str, str], imported: set[str]) -> str:
    if raw[0] in "'\"":
        return raw[1:-1]
    inner = raw[1:-1].strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "'\"`":
        if inner[0] == "`" and "${" in inner:
            raise RouteParseError(f"routes.tsx:{line}: a path template with ${{...}}: {raw}")
        return inner[1:-1]
    if re.fullmatch(r"[A-Za-z_$][\w$]*", inner):
        if inner in imported and inner in constants:
            return constants[inner]
        raise RouteParseError(
            f"routes.tsx:{line}: path={raw} is not a string constant imported from {SSO_MODULE}"
        )
    raise RouteParseError(f"routes.tsx:{line}: cannot classify path={raw}")


@dataclass(frozen=True)
class RoutedPath:
    path: str
    line: int
    in_layout: bool
    components: tuple[str, ...]


def routed_paths(routes_src: str, sso_src: str) -> list[RoutedPath]:
    """Every path routes.tsx declares, in source order; raises RouteParseError."""
    constants = sso_constants(sso_src)
    imported = sso_imports(routes_src)
    out: list[RoutedPath] = []
    stack: list[bool] = []  # per open Route: whether it or an ancestor renders AppLayout
    segs = segments(routes_src)
    for seg in segs:
        if seg.kind == "string" and re.search(r"<Route[\s/>]", routes_src[seg.start : seg.end]):
            raise RouteParseError(
                f"routes.tsx:{_line(routes_src, seg.start)}: a <Route inside what reads as "
                "a string literal"
            )
    # A tag found in code is parsed from the whole source, so its quoted
    # attribute values are read by the tag parser, not the segmenter.
    code_starts = [
        seg.start + m.start()
        for seg in segs
        if seg.kind == "code"
        for m in re.finditer(r"<Route[\s/>]|</Route\s*>", routes_src[seg.start : seg.end])
    ]
    for index in code_starts:
        if routes_src.startswith("</", index):
            if not stack:
                raise RouteParseError(f"routes.tsx:{_line(routes_src, index)}: a stray </Route>")
            stack.pop()
            continue
        tag = parse_tag(routes_src, index)
        if "index" in tag.attrs:
            raise RouteParseError(
                f"routes.tsx:{tag.line}: an index route; the guard cannot classify it"
            )
        element = tag.attrs.get("element") or ""
        components = tuple(re.findall(r"<([A-Z]\w*)", element))
        in_layout = (bool(stack) and stack[-1]) or "AppLayout" in components
        raw_path = tag.attrs.get("path")
        if "path" in tag.attrs:
            if raw_path is None:
                raise RouteParseError(f"routes.tsx:{tag.line}: a path attribute with no value")
            path = _path_value(raw_path, tag.line, constants, imported)
            if not (path.startswith("/") or path == "*"):
                raise RouteParseError(
                    f"routes.tsx:{tag.line}: the relative path {path!r}; the guard does not "
                    "join nested paths"
                )
            parent_in_layout = bool(stack) and stack[-1]
            out.append(RoutedPath(path, tag.line, parent_in_layout, components))
        elif tag.self_closing:
            raise RouteParseError(f"routes.tsx:{tag.line}: a self-closing Route with no path")
        if not tag.self_closing:
            stack.append(in_layout)
    if stack:
        raise RouteParseError("routes.tsx: a Route that is never closed")
    return out


def paths_declared_twice(routes_src: str, sso_src: str) -> list[str]:
    """Every path routes.tsx declares more than once, sorted."""
    paths = [p.path for p in routed_paths(routes_src, sso_src)]
    return sorted({path for path in paths if paths.count(path) > 1})


SCRIPT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx")
_ROUTE_DECLARATION = re.compile(
    r"<Route[\s/>]|\buseRoutes\s*\(|\bcreate(?:Browser|Hash|Memory)Router\s*\("
)


def routes_declared_elsewhere(rel: str, src: str) -> list[str]:
    """Each `<Route` element, `useRoutes(`, `createBrowserRouter(`,
    `createHashRouter(`, or `createMemoryRouter(` in the code
    (not a string or comment) of the frontend source file at `rel` (a path
    relative to frontend/src, `/` separated), as `rel:line: match`; empty
    for routes.tsx itself, a file that is not .ts, .tsx, .js, or .jsx, and a
    test file (under `test/`, or named `*.test.*` or `*.spec.*`)."""
    parts = rel.split("/")
    name = parts[-1]
    if rel == "routes.tsx" or Path(name).suffix not in SCRIPT_SUFFIXES:
        return []
    if parts[0] == "test" or ".test." in name or ".spec." in name:
        return []
    offenders = []
    for seg in segments(src):
        if seg.kind != "code":
            continue
        for m in _ROUTE_DECLARATION.finditer(src[seg.start : seg.end]):
            offenders.append(f"{rel}:{_line(src, seg.start + m.start())}: {m.group().strip()}")
    return offenders


def _real_paths() -> list[RoutedPath]:
    return routed_paths(ROUTES_TSX.read_text(), SSO_TS.read_text())


def _table_paths() -> list[str]:
    return [route.route for route in ROUTES]


# The real files.


def test_the_real_route_table_parses_and_resolves_the_sso_constant():
    paths = [p.path for p in _real_paths()]
    assert len(paths) >= 30, paths
    assert "/login/sso" in paths, paths
    assert "/inventory/:id" in paths and "*" in paths, paths


def test_every_routed_path_is_in_the_smoke_table_or_exempt():
    listed = set(_table_paths()) | set(EXEMPT)
    missing = [f"{p.path} (routes.tsx:{p.line})" for p in _real_paths() if p.path not in listed]
    assert not missing, (
        "routes.tsx declares paths the smoke pass neither loads nor exempts; add each to "
        f"ROUTES or to EXEMPT with its reason in tests/e2e/smoke_routes.py: {missing}"
    )


def test_every_smoke_table_entry_is_a_routed_path():
    routed = {p.path for p in _real_paths()}
    stale = [path for path in [*_table_paths(), *EXEMPT] if path not in routed]
    assert not stale, f"entries in tests/e2e/smoke_routes.py name no route in routes.tsx: {stale}"


def test_no_path_is_listed_twice_and_every_reason_is_written():
    table = _table_paths()
    assert len(table) == len(set(table)), sorted(p for p in table if table.count(p) > 1)
    assert not set(table) & set(EXEMPT), sorted(set(table) & set(EXEMPT))
    twice = paths_declared_twice(ROUTES_TSX.read_text(), SSO_TS.read_text())
    assert not twice, f"routes.tsx declares a path twice: {twice}"
    blank = [path for path, reason in EXEMPT.items() if len(reason.strip()) < 20]
    assert not blank, f"EXEMPT entries need a written reason: {blank}"
    blank = [r.route for r in ROUTES if r.scroll_exempt and len(r.scroll_exempt.strip()) < 20]
    assert not blank, f"scroll_exempt needs a written reason: {blank}"


def test_in_layout_matches_the_route_tree():
    by_path = {p.path: p for p in _real_paths()}
    wrong = [
        f"{r.route}: in_layout={r.in_layout}, routes.tsx has it "
        f"{'inside' if by_path[r.route].in_layout else 'outside'} AppLayout"
        for r in ROUTES
        if r.route in by_path and r.in_layout != by_path[r.route].in_layout
    ]
    assert not wrong, wrong


def test_scroll_exempt_routes_are_the_frontends_no_page_scroll_pages():
    match = re.search(r"NO_PAGE_SCROLL_BY_DESIGN\s*=\s*\[([^\]]*)\]", SCROLL_TEST.read_text())
    assert match, f"NO_PAGE_SCROLL_BY_DESIGN not found in {SCROLL_TEST}"
    by_design = set(re.findall(r"[\"'](\w+)[\"']", match.group(1)))
    assert by_design, "NO_PAGE_SCROLL_BY_DESIGN is empty"
    by_path = {p.path: p for p in _real_paths()}
    expected = sorted(r.route for r in ROUTES if set(by_path[r.route].components) & by_design)
    exempt = sorted(r.route for r in ROUTES if r.scroll_exempt)
    assert exempt == expected, (exempt, expected)


def test_every_field_is_a_placeholder_and_guest_routes_name_none():
    unknown = {
        r.route: sorted(r.fields() - PLACEHOLDERS) for r in ROUTES if r.fields() - PLACEHOLDERS
    }
    assert not unknown, unknown
    guest = [r.route for r in ROUTES if r.signed_out and r.fields()]
    assert not guest, guest
    assert any(r.signed_out for r in ROUTES), "no signed-out route: /register needs one"


def test_the_exempt_login_names_a_test_the_smoke_module_defines():
    assert LOGIN_TEST in EXEMPT["/login"]
    tree = ast.parse(SMOKE_MODULE.read_text())
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert LOGIN_TEST in names, sorted(names)


def test_no_other_source_file_declares_routes():
    offenders = []
    for path in sorted(FRONTEND_SRC.rglob("*")):
        if path.is_file() and path.suffix in SCRIPT_SUFFIXES:
            rel = path.relative_to(FRONTEND_SRC).as_posix()
            offenders += routes_declared_elsewhere(rel, path.read_text())
    assert not offenders, offenders


def test_resolve_fills_the_url_and_the_non_pattern_landmarks():
    route = SmokeRoute(
        "/x/:id",
        Landmark("heading", r"Things\s*(\(\d+\))?", pattern=True),
        url="/x/{device_id}",
        also=(Landmark("textbox", "Name", value="{device_name}"), Landmark("text", "{{lit}}")),
    )
    assert route.fields() == {"device_id", "device_name"}
    target, landmark, also = route.resolve({"device_id": "d1", "device_name": "n1"})
    assert target == "/x/d1"
    assert landmark == route.landmark
    assert also == (Landmark("textbox", "Name", value="n1"), Landmark("text", "{lit}"))
    with pytest.raises(KeyError):
        route.resolve({"device_id": "d1"})


# The parser, both directions, on fixture sources.

SSO = 'export const SSO_COMPLETE_PATH = "/login/sso";\nexport const OTHER = "/other";\n'
HEADER = 'import { SSO_COMPLETE_PATH } from "@/lib/sso";\n'


def _paths(body: str, header: str = HEADER) -> list[str]:
    return [p.path for p in routed_paths(header + body, SSO)]


def test_the_parser_reads_every_supported_path_spelling():
    body = """
    <>
      <Route path="/a" element={<A />} />
      <Route path='/b' element={<B />} />
      <Route path={"/c"} element={<C />} />
      <Route path={`/d`} element={<D />} />
      <Route path={SSO_COMPLETE_PATH} element={<GuestGuard><E /></GuestGuard>} />
      <Route
        element={
          <AuthGuard>
            <AppLayout />
          </AuthGuard>
        }
      >
        <Route path="/f/:id" element={<F a={{ b: ">" }} />} />
      </Route>
      <Route path="*" element={<Navigate to="/a" replace />} />
    </>
    """
    parsed = routed_paths(HEADER + body, SSO)
    assert [p.path for p in parsed] == ["/a", "/b", "/c", "/d", "/login/sso", "/f/:id", "*"]
    assert [p.in_layout for p in parsed] == [False] * 5 + [True, False]
    assert parsed[4].components == ("GuestGuard", "E")


def test_the_parser_ignores_commented_out_routes():
    body = """
      // <Route path="/gone" element={<Gone />} />
      {/* <Route path="/also-gone" element={<Gone />} /> */}
      <Route path="/kept" element={<Kept />} />
    """
    assert _paths(body) == ["/kept"]


@pytest.mark.parametrize(
    ("body", "wording"),
    [
        pytest.param("<Route index element={<A />} />", "an index route", id="index"),
        pytest.param("<Route index={true} element={<A />} />", "an index route", id="index-true"),
        pytest.param(
            "<Route path={OTHER} element={<A />} />",
            "is not a string constant imported from @/lib/sso",
            id="constant-not-imported",
        ),
        pytest.param(
            "<Route path={UNKNOWN} element={<A />} />",
            "is not a string constant imported from @/lib/sso",
            id="unknown-constant",
        ),
        pytest.param(
            '<Route path={"/a" + x} element={<A />} />', "cannot classify", id="expression"
        ),
        pytest.param(
            "<Route path={`/a/${x}`} element={<A />} />", "a path template", id="template"
        ),
        pytest.param("<Route {...props} />", "a spread attribute", id="spread"),
        pytest.param(
            '<Route path="users" element={<A />} />', "the relative path 'users'", id="relative"
        ),
        pytest.param(
            "<Route element={<A />} />", "a self-closing Route with no path", id="pathless"
        ),
        pytest.param(
            '<p>It\'s</p><Route path="/a" element={<A />} />',
            "inside what reads as a string literal",
            id="quote-in-jsx-text",
        ),
        pytest.param('<Route path="/a" element={<A />}>', "never closed", id="unclosed"),
        pytest.param("</Route>", "a stray </Route>", id="stray-close"),
    ],
)
def test_the_parser_refuses_what_it_cannot_classify(body, wording):
    with pytest.raises(RouteParseError) as caught:
        routed_paths(HEADER + body, SSO)
    assert wording in str(caught.value), str(caught.value)


def test_a_constant_imported_under_an_alias_is_refused():
    header = 'import { SSO_COMPLETE_PATH as DONE } from "@/lib/sso";\n'
    with pytest.raises(RouteParseError):
        routed_paths(header + "<Route path={DONE} element={<A />} />", SSO)


@pytest.mark.parametrize(
    ("rel", "src", "found"),
    [
        pytest.param(
            "pages/Foo.tsx",
            'const a = 1;\nexport const X = () => <Route path="/x" />;\n',
            ["pages/Foo.tsx:2: <Route"],
            id="route-element",
        ),
        pytest.param(
            "lib/router.ts",
            "const r = useRoutes([]);",
            ["lib/router.ts:1: useRoutes("],
            id="useRoutes",
        ),
        pytest.param(
            "main.tsx",
            "const r = createBrowserRouter(routes);",
            ["main.tsx:1: createBrowserRouter("],
            id="createBrowserRouter",
        ),
        pytest.param(
            "main.jsx",
            "createHashRouter (r); createMemoryRouter(r);",
            ["main.jsx:1: createHashRouter (", "main.jsx:1: createMemoryRouter("],
            id="hash-and-memory-routers",
        ),
    ],
)
def test_a_route_declared_in_another_file_is_found(rel, src, found):
    assert routes_declared_elsewhere(rel, src) == found


@pytest.mark.parametrize(
    ("rel", "src"),
    [
        pytest.param("App.tsx", "return <Routes>{appRouteElements}</Routes>;", id="Routes"),
        pytest.param("pages/Foo.tsx", "<RouteGuard><Page /></RouteGuard>", id="RouteGuard"),
        pytest.param(
            "pages/Foo.tsx",
            '// <Route path="/x" />\n/* useRoutes( */\nconst s = "<Route path=\'/y\' />";',
            id="comment-and-string",
        ),
        pytest.param("pages/Foo.test.tsx", '<Route path="/x" />', id="test-file"),
        pytest.param("pages/Foo.spec.tsx", '<Route path="/x" />', id="spec-file"),
        pytest.param("test/helpers.tsx", '<Route path="/x" />', id="test-directory"),
        pytest.param("routes.tsx", '<Route path="/x" />', id="routes-tsx"),
        pytest.param("styles/app.css", '<Route path="/x" />', id="not-a-script"),
    ],
)
def test_what_is_not_a_route_declared_in_another_file(rel, src):
    assert routes_declared_elsewhere(rel, src) == []


def test_a_path_declared_twice_is_found_and_one_declared_once_is_not():
    body = '<Route path="/a" element={<A />} />\n<Route path="/b" element={<B />} />\n'
    assert paths_declared_twice(HEADER + body, SSO) == []
    twice = body + '<Route path="/a" element={<A2 />} />\n'
    assert paths_declared_twice(HEADER + twice, SSO) == ["/a"]


def test_an_unbalanced_brace_names_the_tags_line():
    body = '\n\n<Route path="/a" element={<A />\n/>\n<Route path="/b" />\n'
    with pytest.raises(RouteParseError) as caught:
        routed_paths(HEADER + body, SSO)
    assert str(caught.value) == "routes.tsx:4: unbalanced braces in a Route tag"
