"""Auth builds every LDAP server and connection in one place (IAM-LDAP-17).

`services/auth/app/services/ldap_service.py` holds the two builders: `_build_server`,
whose ldap3 `Server(` call passes `allowed_referral_hosts=[]`, and
`_build_connection`, whose ldap3 `Connection(` call passes `auto_referrals=False`.
A server or connection built anywhere else would take ldap3's defaults, which
follow a referral to the server it names. This guard fails when one is.

Pure AST, no imports of the scanned code: the scan reads every `*.py` file under
`services/auth/app/` and reports:

- a call whose callee is the bare name `Server`, `Connection`, or `ServerPool`, or
  an attribute with one of those names (`ldap3.Server(...)`,
  `ldap3.core.connection.Connection(...)`), anywhere but inside the body of the
  module-level `def _build_server` (for `Server`) or `def _build_connection` (for
  `Connection`) of `ldap_service.py`; a call inside a function or lambda nested in a
  builder counts as inside it. `ServerPool` is allowed nowhere: a pool builds its own
  servers from URLs with ldap3's defaults;
- an import of one of the three names from a module whose name starts with `ldap3`
  under another name (`from ldap3 import Connection as C`), which would hide a call
  from the check above;
- a builder that is missing, that holds other than exactly one call of its name, or
  whose call does not pass the keyword `allowed_referral_hosts` as an empty list
  literal (`_build_server`) or `auto_referrals` as the constant `False`
  (`_build_connection`).

Limits. The scan reads the source; it does not run it:

- a constructor reached through another name is not seen: one bound by assignment
  (`make = Connection`), fetched with `getattr(ldap3, "Connection")` or through
  `importlib`, or passed as a value (`functools.partial(Connection, ...)`) and called
  later;
- a module-level name imported from another module (`from ldap3 import *`) binds no
  name the scan follows, though a call of `Server(` or `Connection(` through it is
  still seen by its name;
- a call of any callable named `Server`, `Connection`, or `ServerPool` is reported,
  whatever it is, so a class of auth's own with one of those names would be too;
- code outside `services/auth/app/` (tests, scripts, other services) is not scanned;
- the builders' keyword values are checked as written, not as evaluated: a value
  passed through `**kwargs`, or a variable holding `[]` or `False`, fails the check.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_ROOT = REPO_ROOT / "services" / "auth" / "app"
BUILDER_MODULE = SCANNED_ROOT / "services" / "ldap_service.py"

CONSTRUCTORS = ("Server", "Connection", "ServerPool")
# Constructor name to the one module-level function allowed to call it.
BUILDERS = {"Server": "_build_server", "Connection": "_build_connection"}
# Builder to the keyword its one call must pass, and the check of its value.
REQUIRED_KEYWORDS = {
    "_build_server": (
        "allowed_referral_hosts",
        lambda node: isinstance(node, ast.List) and not node.elts,
        "an empty list literal",
    ),
    "_build_connection": (
        "auto_referrals",
        lambda node: isinstance(node, ast.Constant) and node.value is False,
        "the constant False",
    ),
}


def _callee_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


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
            keyword, is_required_value, wanted = REQUIRED_KEYWORDS[builder_name]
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
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ldap3"):
            for alias in node.names:
                if alias.name in CONSTRUCTORS and alias.asname not in (None, alias.name):
                    problems.append(
                        f"{path}:{node.lineno}: {alias.name} imported as {alias.asname}"
                    )
    return problems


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
    return Connection(_build_server(), user=user, auto_referrals=False)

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
        "m.py:14: Connection( outside its builder (allowed in _build_connection)"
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
    assert _scan(source) == ["m.py:13: ServerPool( outside its builder (allowed in nowhere)"]


def test_an_aliased_import_is_reported():
    source = _GOOD_BUILDERS + "\nfrom ldap3.core.connection import Connection as Conn\n"
    assert _scan(source) == ["m.py:13: Connection imported as Conn"]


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
