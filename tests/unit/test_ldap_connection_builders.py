"""Auth builds every LDAP server and connection in one place (IAM-LDAP-17, IAM-LDAP-18).

`services/auth/app/services/ldap_service.py` holds the two builders: `_build_server`,
whose `Server(` call passes `allowed_referral_hosts=[]`, and `_build_connection`,
whose `Connection(` call passes `auto_referrals=False`, `auto_range=False`, and
`return_empty_attributes=False`. This guard fails when a server or connection is built
anywhere else, or when one of those options is changed after it is built (ldap3 keeps
`return_empty_attributes` as the connection attribute `empty_attributes`).

Pure AST, no imports of the scanned code: the scan reads every `*.py` file under
`services/auth/app/` and reports:

- a call named `Server`, `Connection`, or `ServerPool`, whatever library it comes
  from: the callee is the bare name or an attribute with one of those names
  (`ldap3.Server(...)`, `ldap3.core.connection.Connection(...)`,
  `uvicorn.Server(...)` too), anywhere but inside the body of the module-level
  `def _build_server` (for `Server`) or `def _build_connection` (for `Connection`)
  of `ldap_service.py`; a call inside a function or lambda nested in a builder counts
  as inside it. `ServerPool` is allowed nowhere: a pool builds its own servers from
  URLs, outside `_build_server`;
- a class whose bases include a name or attribute named `Server`, `Connection`, or
  `ServerPool` (`class C(Connection)`), since calling it builds one outside the
  builders;
- a call of an attribute named `from_definition`, whatever it is called on
  (`Server.from_definition(...)`);
- an attribute named `auto_referrals`, `allowed_referral_hosts`, `auto_range`, or
  `empty_attributes` written or deleted: an assignment, augmented or annotated
  assignment, `for` or `with` target, or `del` of it, or of an item of it
  (`conn.auto_referrals = True`, `server.allowed_referral_hosts[0] = ...`);
- a call named `setattr`, `delattr`, `__setattr__`, or `__delattr__` that passes
  one of those four names as a string constant, in any position;
- a method called on an attribute with one of those four names
  (`server.allowed_referral_hosts.append(...)`, `.extend`, `.insert`, or any
  other); reading one is not reported;
- an import of `Server`, `Connection`, or `ServerPool` from a module whose name
  starts with `ldap3` under another name (`from ldap3 import Connection as C`),
  which would hide a call from the first check;
- a builder that is missing, that holds other than exactly one call of its name, or
  whose call does not pass the keyword `allowed_referral_hosts` as an empty list
  literal (`_build_server`) or each of `auto_referrals`, `auto_range`, and
  `return_empty_attributes` as the constant `False` (`_build_connection`), one
  problem for each keyword missing or passed otherwise.

Limits. The scan reads the source; it does not run it:

- a constructor reached through another name is not seen: one bound by assignment
  (`make = Connection`), fetched with `getattr(ldap3, "Connection")` or through
  `importlib`, passed as a value (`functools.partial(Connection, ...)`) and called
  later, or a class built with `type(...)`;
- an option reached through another name is not seen: an attribute name held in a
  variable (`setattr(conn, name, True)`), a write through `vars(conn)` or
  `conn.__dict__`, or the option list bound to a variable first
  (`hosts = server.allowed_referral_hosts` then `hosts.append(...)`);
- a module-level name imported from another module (`from ldap3 import *`) binds no
  name the scan follows, though a call of `Server(` or `Connection(` through it is
  still seen by its name;
- the checks go by name, not by type: a call, a base class, or an attribute of any
  object with one of the names above is reported, so a class of auth's own with one
  of those names would be too;
- code outside `services/auth/app/` (tests, scripts, other services) is not scanned;
- the builders' keyword values are checked as written, not as evaluated: a value
  passed through `**kwargs`, or a variable holding `[]` or `False`, fails the check.
"""

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_ROOT = REPO_ROOT / "services" / "auth" / "app"
BUILDER_MODULE = SCANNED_ROOT / "services" / "ldap_service.py"

CONSTRUCTORS = ("Server", "Connection", "ServerPool")
# The options the builders set, by the attribute ldap3 keeps each under; nothing may
# change them afterwards.
BUILDER_OPTIONS = ("auto_referrals", "allowed_referral_hosts", "auto_range", "empty_attributes")
ATTRIBUTE_SETTERS = ("setattr", "delattr", "__setattr__", "__delattr__")
# Constructor name to the one module-level function allowed to call it.
BUILDERS = {"Server": "_build_server", "Connection": "_build_connection"}


def _is_false(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


# Builder to the keywords its one call must pass, each with the check of its value.
REQUIRED_KEYWORDS = {
    "_build_server": (
        (
            "allowed_referral_hosts",
            lambda node: isinstance(node, ast.List) and not node.elts,
            "an empty list literal",
        ),
    ),
    "_build_connection": (
        ("auto_referrals", _is_false, "the constant False"),
        ("auto_range", _is_false, "the constant False"),
        ("return_empty_attributes", _is_false, "the constant False"),
    ),
}


def _callee_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _node_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_option(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr in BUILDER_OPTIONS


def _other_problems(tree: ast.AST, path: str) -> list[str]:
    """Every check but the constructor calls and the builders, in source order."""
    found: list[tuple[int, int, str]] = []

    def add(node: ast.AST, text: str) -> None:
        found.append((node.lineno, node.col_offset, f"{path}:{node.lineno}: {text}"))

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if (name := _node_name(base)) in CONSTRUCTORS:
                    add(node, f"class {node.name} subclasses {name}")
        elif isinstance(node, ast.Call):
            callee = _callee_name(node)
            if callee == "from_definition":
                add(node, "from_definition( builds a server outside _build_server")
            elif callee in ATTRIBUTE_SETTERS:
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and arg.value in BUILDER_OPTIONS:
                        add(node, f"{callee}( on {arg.value}")
            if isinstance(node.func, ast.Attribute) and _is_option(node.func.value):
                add(node, f"{node.func.value.attr}.{node.func.attr}( changes a builder option")
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.attr in BUILDER_OPTIONS:
                add(node, f"{node.attr} written")
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if _is_option(node.value):
                add(node, f"{node.value.attr}[...] written")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ldap3"):
            for alias in node.names:
                if alias.name in CONSTRUCTORS and alias.asname not in (None, alias.name):
                    add(node, f"{alias.name} imported as {alias.asname}")
    return [text for _, _, text in sorted(found)]


def _constructor_calls(node: ast.AST) -> list[tuple[str, ast.Call]]:
    calls = [
        (name, call)
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and (name := _callee_name(call)) in CONSTRUCTORS
    ]
    return sorted(calls, key=lambda item: (item[1].lineno, item[1].col_offset))


def scan_source(source: str, path: str, *, builder_module: bool) -> list[str]:
    """The problems in one file, as `path:line: text` strings."""
    tree = ast.parse(source)
    problems: list[str] = []
    allowed_calls: set[int] = set()
    if builder_module:
        builders = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in REQUIRED_KEYWORDS
        }
        for constructor, builder_name in BUILDERS.items():
            builder = builders.get(builder_name)
            if builder is None:
                problems.append(f"{path}:1: no module-level def {builder_name}")
                continue
            calls = [call for name, call in _constructor_calls(builder) if name == constructor]
            allowed_calls.update(id(call) for call in calls)
            if len(calls) != 1:
                problems.append(
                    f"{path}:{builder.lineno}: {builder_name} must call {constructor}( "
                    f"exactly once, found {len(calls)}"
                )
                continue
            for keyword, is_required_value, wanted in REQUIRED_KEYWORDS[builder_name]:
                values = [kw.value for kw in calls[0].keywords if kw.arg == keyword]
                if not values or not is_required_value(values[0]):
                    problems.append(
                        f"{path}:{calls[0].lineno}: {builder_name}'s {constructor}( call must "
                        f"pass {keyword}= {wanted}"
                    )
    for name, call in _constructor_calls(tree):
        if id(call) not in allowed_calls:
            where = f"_build_{name.lower()}" if name in BUILDERS else "nowhere"
            problems.append(
                f"{path}:{call.lineno}: {name}( outside its builder (allowed in {where})"
            )
    return problems + _other_problems(tree, path)


def scan_tree(root: Path = SCANNED_ROOT, builder_module: Path = BUILDER_MODULE) -> list[str]:
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        problems += scan_source(
            path.read_text(),
            str(path.relative_to(REPO_ROOT)),
            builder_module=path == builder_module,
        )
    return problems


def test_auth_builds_every_ldap_server_and_connection_in_its_builders():
    assert BUILDER_MODULE.is_file()
    assert scan_tree() == []


# ---------------------------------------------------------------------------
# The scan itself, both directions.
# ---------------------------------------------------------------------------

_GOOD_BUILDERS = """
from ldap3 import Connection, Server

def _build_server():
    return Server("ldap://x", allowed_referral_hosts=[])

def _build_connection(*, user):
    return Connection(_build_server(), user=user, auto_referrals=False,
                      auto_range=False,
                      return_empty_attributes=False)

def open_one(conn: Connection) -> Connection:
    return _build_connection(user="u")
"""


def _scan(source: str, *, builder_module: bool = True) -> list[str]:
    return scan_source(source, "m.py", builder_module=builder_module)


def test_the_scan_accepts_the_builders_and_annotations():
    assert _scan(_GOOD_BUILDERS) == []


def test_a_connection_built_outside_its_builder_is_reported():
    source = _GOOD_BUILDERS + "\ndef probe():\n    return Connection(_build_server())\n"
    assert _scan(source) == [
        "m.py:16: Connection( outside its builder (allowed in _build_connection)"
    ]


def test_a_server_built_in_the_connection_builder_is_reported():
    source = _GOOD_BUILDERS.replace("Connection(_build_server(),", 'Connection(Server("ldap://y"),')
    assert _scan(source) == ["m.py:8: Server( outside its builder (allowed in _build_server)"]


def test_an_attribute_call_in_another_module_is_reported():
    source = "import ldap3\n\ndef probe():\n    return ldap3.core.connection.Connection(None)\n"
    assert _scan(source, builder_module=False) == [
        "m.py:4: Connection( outside its builder (allowed in _build_connection)"
    ]


def test_a_server_pool_is_reported_anywhere():
    source = _GOOD_BUILDERS + "\nPOOL = ServerPool(['ldap://a'])\n"
    assert _scan(source) == ["m.py:15: ServerPool( outside its builder (allowed in nowhere)"]


def test_an_aliased_import_is_reported():
    source = _GOOD_BUILDERS + "\nfrom ldap3.core.connection import Connection as Conn\n"
    assert _scan(source) == ["m.py:15: Connection imported as Conn"]


def test_a_nested_call_inside_a_builder_counts_as_inside():
    source = _GOOD_BUILDERS.replace(
        'return Server("ldap://x", allowed_referral_hosts=[])',
        'make = lambda: Server("ldap://x", allowed_referral_hosts=[])\n    return make()',
    )
    assert _scan(source) == []


def test_a_builder_without_its_option_is_reported():
    without_hosts = _GOOD_BUILDERS.replace(", allowed_referral_hosts=[]", "")
    assert _scan(without_hosts) == [
        "m.py:5: _build_server's Server( call must pass allowed_referral_hosts= "
        "an empty list literal"
    ]
    following = _GOOD_BUILDERS.replace("auto_referrals=False", "auto_referrals=True")
    assert _scan(following) == [
        "m.py:8: _build_connection's Connection( call must pass auto_referrals= the constant False"
    ]
    ranging = _GOOD_BUILDERS.replace("auto_range=False", "auto_range=True")
    assert _scan(ranging) == [
        "m.py:8: _build_connection's Connection( call must pass auto_range= the constant False"
    ]
    back_filling = _GOOD_BUILDERS.replace("return_empty_attributes=False", "")
    assert _scan(back_filling) == [
        "m.py:8: _build_connection's Connection( call must pass return_empty_attributes= "
        "the constant False"
    ]
    neither = _GOOD_BUILDERS.replace("auto_range=False,", "").replace(
        "return_empty_attributes=False", ""
    )
    assert _scan(neither) == [
        "m.py:8: _build_connection's Connection( call must pass auto_range= the constant False",
        "m.py:8: _build_connection's Connection( call must pass return_empty_attributes= "
        "the constant False",
    ]
    by_name = _GOOD_BUILDERS.replace("auto_range=False", "auto_range=OFF")
    assert len(_scan(by_name)) == 1
    any_host = _GOOD_BUILDERS.replace(
        "allowed_referral_hosts=[]", "allowed_referral_hosts=[('*', True)]"
    )
    assert len(_scan(any_host)) == 1


def test_a_missing_or_doubled_builder_call_is_reported():
    missing = _GOOD_BUILDERS.replace("def _build_server():", "def _make_server():")
    assert _scan(missing)[0] == "m.py:1: no module-level def _build_server"
    doubled = _GOOD_BUILDERS.replace(
        'return Server("ldap://x", allowed_referral_hosts=[])',
        'Server("ldap://y", allowed_referral_hosts=[])\n'
        '    return Server("ldap://x", allowed_referral_hosts=[])',
    )
    assert _scan(doubled) == ["m.py:4: _build_server must call Server( exactly once, found 2"]


def test_the_builder_rules_apply_only_to_the_builder_module():
    """Elsewhere a def named _build_connection is no exemption."""
    assert _scan(_GOOD_BUILDERS, builder_module=False) == [
        "m.py:5: Server( outside its builder (allowed in _build_server)",
        "m.py:8: Connection( outside its builder (allowed in _build_connection)",
    ]


# The shapes beyond a direct call: each reported, in any module.
_CHANGED_AFTER_BUILD = {
    "subclass": (
        "class C(Connection):\n    pass\n\ndef f():\n    return C(None)\n",
        ["m.py:1: class C subclasses Connection"],
    ),
    "subclass_by_attribute": (
        "import ldap3\n\nclass S(ldap3.Server):\n    pass\n",
        ["m.py:3: class S subclasses Server"],
    ),
    "from_definition": (
        "def f():\n    return Server.from_definition('h', None, None)\n",
        ["m.py:2: from_definition( builds a server outside _build_server"],
    ),
    "assign_auto_referrals": (
        "def f(c):\n    c.auto_referrals = True\n",
        ["m.py:2: auto_referrals written"],
    ),
    "assign_hosts": (
        "def f(s):\n    s.allowed_referral_hosts = [('*', True)]\n",
        ["m.py:2: allowed_referral_hosts written"],
    ),
    "augmented_assign": (
        "def f(s):\n    s.allowed_referral_hosts += [('*', True)]\n",
        ["m.py:2: allowed_referral_hosts written"],
    ),
    "tuple_target": (
        "def f(c):\n    c.auto_referrals, x = True, 1\n",
        ["m.py:2: auto_referrals written"],
    ),
    "item_assign": (
        "def f(s):\n    s.allowed_referral_hosts[0] = ('*', True)\n",
        ["m.py:2: allowed_referral_hosts[...] written"],
    ),
    "delete": (
        "def f(c):\n    del c.auto_referrals\n",
        ["m.py:2: auto_referrals written"],
    ),
    "setattr": (
        "def f(c):\n    setattr(c, 'auto_referrals', True)\n",
        ["m.py:2: setattr( on auto_referrals"],
    ),
    "dunder_setattr": (
        "def f(s):\n    object.__setattr__(s, 'allowed_referral_hosts', [])\n",
        ["m.py:2: __setattr__( on allowed_referral_hosts"],
    ),
    "append": (
        "def f(s):\n    s.allowed_referral_hosts.append(('*', True))\n",
        ["m.py:2: allowed_referral_hosts.append( changes a builder option"],
    ),
    "extend": (
        "def f(s):\n    s.server.allowed_referral_hosts.extend([('*', True)])\n",
        ["m.py:2: allowed_referral_hosts.extend( changes a builder option"],
    ),
    "insert": (
        "def f(s):\n    s.allowed_referral_hosts.insert(0, ('*', True))\n",
        ["m.py:2: allowed_referral_hosts.insert( changes a builder option"],
    ),
    "assign_auto_range": (
        "def f(c):\n    c.auto_range = True\n",
        ["m.py:2: auto_range written"],
    ),
    "assign_empty_attributes": (
        "def f(c):\n    c.strategy.connection.empty_attributes = True\n",
        ["m.py:2: empty_attributes written"],
    ),
    "setattr_auto_range": (
        "def f(c):\n    setattr(c, 'auto_range', True)\n",
        ["m.py:2: setattr( on auto_range"],
    ),
    "delattr_empty_attributes": (
        "def f(c):\n    delattr(c, 'empty_attributes')\n",
        ["m.py:2: delattr( on empty_attributes"],
    ),
}


@pytest.mark.parametrize(
    ("source", "expected"), _CHANGED_AFTER_BUILD.values(), ids=_CHANGED_AFTER_BUILD.keys()
)
@pytest.mark.parametrize("builder_module", [False, True], ids=["other_module", "builder_module"])
def test_a_server_or_connection_changed_after_its_builder_is_reported(
    source, expected, builder_module
):
    problems = _scan(source, builder_module=builder_module)
    if builder_module:
        # The builder module's own missing-builder lines come first.
        problems = [p for p in problems if "no module-level def" not in p]
    assert problems == expected


# Honest code near those names: none reported.
_NOT_A_CHANGE = {
    "read_options": ("def f(c):\n    return c.auto_referrals, c.server.allowed_referral_hosts\n"),
    "read_range_options": "def f(c):\n    return c.auto_range or c.empty_attributes\n",
    "other_range_keyword": "def f(g):\n    return g(auto_range=True, empty_attributes=True)\n",
    "compare_options": "def f(s):\n    return len(s.allowed_referral_hosts) == 0\n",
    "other_list_append": "def f(s):\n    s.allowed_hosts.append(1)\n    s.hosts.extend([2])\n",
    "other_attribute_written": "def f(c):\n    c.referrals = True\n    c.auto_bind = False\n",
    "other_setattr": "def f(c):\n    setattr(c, 'receive_timeout', 5)\n",
    "option_name_as_text": "TEXT = 'auto_referrals'\nLOG = {'allowed_referral_hosts': 0}\n",
    "other_base_class": "class C(Exception):\n    pass\n\nclass D(ldap3.Tls):\n    pass\n",
    "other_classmethod": "def f(x):\n    return x.from_settings(1)\n",
    "local_variable": "def f():\n    auto_referrals = True\n    return auto_referrals\n",
    "keyword_argument": "def f(g):\n    return g(auto_referrals=False)\n",
}


@pytest.mark.parametrize("source", _NOT_A_CHANGE.values(), ids=_NOT_A_CHANGE.keys())
def test_honest_code_near_those_names_is_not_reported(source):
    assert _scan(source, builder_module=False) == []


def test_the_builders_pass_the_change_checks():
    """The builders pass their options as keywords: no check above fires on them."""
    assert _other_problems(ast.parse(_GOOD_BUILDERS), "m.py") == []
