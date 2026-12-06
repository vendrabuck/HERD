"""Static pin: no test reassigns a mapped table's `schema` (issue #1743).

No database, no stack: this parses Python files with `ast`.

The SQLite unit suites run with `DB_SCHEMA=""`, so every service's mapped tables carry
`schema=None`, while a live Postgres holds them under the service's schema. Six
live-Postgres suites (one in execution, five in cabling) bridged that by setting
`Model.__table__.schema` in a fixture and restoring it afterwards. The restore does
not undo it: SQLAlchemy's `Mapper.__clause_element__` is memoized and returns an
annotated copy of the table whose `__dict__`, `schema` included, is copied when it is
built (`sqlalchemy/sql/annotation.py`, `Annotated.__init__`). The first ORM statement
built while the schema is flipped freezes it into the mapper for the rest of the
process, so a later `select(func.count()).select_from(Model).where(Model.col == ...)`
renders `FROM execution.l2_port_assignments WHERE l2_port_assignments_1.col = ...`
and Postgres answers `missing FROM-clause entry for table "l2_port_assignments_1"`
(and a mapper built before the flip gives the mirror image inside the flipping
suite). Every live suite that reads a service schema now selects it with `search_path`
on its own connections (`connect_args={"server_settings": {"search_path": "<schema>"}}`),
which touches no shared mapper or table state, and checks the schema it reached through
`herd_common.pg_live_suite.assert_connected_schema`; this guard keeps the flip from
coming back.

What it scans: every Python file below `services/`, `tests/`, `infra/`, `drivers/`,
and `scripts/` (outside `.venv`, `node_modules`, `__pycache__`, and `.git`) that is
test code: a path with a `tests` directory in it, or a file named `conftest.py` or
`test_*.py`. It fails on:

1. an attribute named `schema` in a store or delete position, at any depth and on
   any object: `Model.__table__.schema = ...`, `table.schema = ...`,
   `Base.metadata.schema = ...`, `t.schema += ...`, `x.schema: str = ...`,
   `a.schema, b.schema = ...`, `for t.schema in ...`, `with ... as t.schema`,
   `del t.schema`;
2. the string `"schema"` in the attribute-NAME position of a call that sets or
   deletes an attribute, the callee named as a bare name or an attribute: the
   second-to-last positional argument of `setattr` or `__setattr__`
   (`setattr(t, "schema", v)`, `monkeypatch.setattr(t, "schema", v)`,
   `object.__setattr__(t, "schema", v)`, `t.__setattr__("schema", v)`), the last
   positional argument of `delattr` or `__delattr__` (`monkeypatch.delattr(t, "schema")`),
   the second positional argument of `object` (`mock.patch.object(t, "schema", ...)`),
   or a `name=` or `attribute=` keyword of any of those; and a keyword named `schema`
   on a call named `multiple` (`mock.patch.multiple(t, schema=...)`);
3. a call named `setattr`, `delattr`, or `patch` whose first argument, or `target=`
   keyword, is a dotted string whose last part is `schema`
   (`monkeypatch.setattr("app.models.x.T.__table__.schema", ...)`,
   `mock.patch("...__table__.schema", ...)`);
4. a write into an attribute dict (`X.__dict__` or `vars(X)`) that carries `schema`:
   a subscript store or delete whose index is `"schema"` (`t.__dict__["schema"] = v`,
   `del vars(t)["schema"]`); a call named `setitem`, `__setitem__`, `setdefault`,
   `update`, `__ior__`, `delitem`, `__delitem__`, or `pop`, or an attribute call named
   `dict` (`mock.patch.dict`), whose receiver or first argument is an attribute dict
   and which carries `"schema"` as an argument, as a key of a dict literal argument,
   or as a keyword name (`monkeypatch.setitem(T.__dict__, "schema", v)`,
   `mock.patch.dict(T.__dict__, {"schema": v})`, `t.__dict__.__setitem__("schema", v)`,
   `operator.setitem(t.__dict__, "schema", v)`, `vars(t).update(schema=v)`,
   `t.__dict__.update({"schema": v})`, `t.__dict__.pop("schema")`); and an `|=` on
   an attribute dict whose right side is a dict literal holding the key `"schema"` or
   a call with a `schema=` keyword (`t.__dict__ |= {"schema": v}`).

A string is recognized when it is a literal (adjacent literals are joined by the
parser), a `+` of literals, or an f-string of literal parts.

Limits. Not seen: a callee reached under another name (`put = setattr`,
`getattr(monkeypatch, "setattr")`, `d = t.__dict__` then `d["schema"] = v`), an
attribute name or key built at run time (`setattr(t, name, ...)` with `name` a
variable), a call whose positional arguments are unpacked with `*`, a dict argument
that is not a literal (`t.__dict__.update(values)`), a whole `__dict__` replaced
(`t.__dict__ = {...}`), `exec` or `eval`, a reassigned `__table_args__` (which has no
effect after mapping), a file that is not test code by the rule above (product code
under `app/` sets each schema once, at import, from `Settings.db_schema`), and a
schema changed in any way other than assignment (`schema_translate_map` and a new
`Table` built with `schema=` are not mutations and are allowed).

Read conservatively (refused though it may be sound). The scan cannot tell a mapped
table from another object: rule 1 refuses a store to ANY attribute named `schema` (a
`MagicMock`, a `SimpleNamespace`, a dataclass field), and rule 2 the name `schema` on
any target; for such an object build a new one instead (a constructor argument,
`dataclasses.replace(obj, schema=...)`, `SimpleNamespace(schema=...)`) or rename the
attribute. Rule 3 refuses a dotted target whose last part is `schema` even when it is
a module attribute (`mock.patch("herd_common.schema")`), since a module path and a
table's path look alike statically; patch a name inside that module instead, or
rename the attribute. Rule 4 refuses `"schema"` in any argument of those calls on an
attribute dict, the value position included.

The detector tests below feed these spellings to the same scan the real-tree test
uses, in both directions.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOTS = ("services", "tests", "infra", "drivers", "scripts")
SKIPPED_DIRS = frozenset({".venv", "node_modules", "__pycache__", ".git"})
ATTRIBUTE = "schema"

# Rule 2: calls that set or delete an attribute named by a string argument, by where
# the name sits: second-to-last positional (the value comes last), last positional,
# or the second positional (`patch.object(target, attribute, new, ...)`).
_SET_ATTRIBUTE_CALLS = frozenset({"setattr", "__setattr__"})
_DELETE_ATTRIBUTE_CALLS = frozenset({"delattr", "__delattr__"})
_PATCH_OBJECT_CALLS = frozenset({"object"})
_NAME_KEYWORDS = frozenset({"name", "attribute"})
# Rule 2: `mock.patch.multiple(target, schema=...)`.
_KEYWORD_ATTRIBUTE_CALLS = frozenset({"multiple"})
# Rule 3: calls whose first argument is a dotted path to the attribute.
_DOTTED_TARGET_CALLS = frozenset({"setattr", "delattr", "patch"})
# Rule 4: calls that write or delete entries of a dict (receiver or first argument).
_DICT_WRITE_CALLS = frozenset(
    {"setitem", "__setitem__", "setdefault", "update", "__ior__", "delitem", "__delitem__", "pop"}
)
# Rule 4: `mock.patch.dict(in_dict, values)`, only as an attribute call; a bare
# `dict(vars(t), schema=...)` builds a new dict and writes nothing.
_ATTRIBUTE_ONLY_DICT_WRITE_CALLS = frozenset({"dict"})


def _fold(node: ast.AST) -> str | None:
    """The text of a string literal, a `+` of string literals, or an f-string's
    literal parts joined; None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left), _fold(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        return "".join(p.value for p in node.values if isinstance(p, ast.Constant))
    return None


def _callee_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _is_attribute_dict(node: ast.AST) -> bool:
    """`<anything>.__dict__` or `vars(<anything>)`."""
    if isinstance(node, ast.Attribute):
        return node.attr == "__dict__"
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "vars"


def _attribute_name_arguments(call: ast.Call, name: str) -> list[ast.AST]:
    """Rule 2: the arguments of a set-or-delete-attribute call that name the attribute."""
    positional = [] if any(isinstance(a, ast.Starred) for a in call.args) else call.args
    picked: list[ast.AST] = []
    if name in _SET_ATTRIBUTE_CALLS and len(positional) >= 2:
        picked.append(positional[-2])
    elif name in _DELETE_ATTRIBUTE_CALLS and positional:
        picked.append(positional[-1])
    elif name in _PATCH_OBJECT_CALLS and len(positional) >= 2:
        picked.append(positional[1])
    if name in _SET_ATTRIBUTE_CALLS | _DELETE_ATTRIBUTE_CALLS | _PATCH_OBJECT_CALLS:
        picked.extend(k.value for k in call.keywords if k.arg in _NAME_KEYWORDS)
    return picked


def _dict_literal_holds(node: ast.AST) -> bool:
    """A dict literal with the key `"schema"`, or a call with a `schema=` keyword."""
    if isinstance(node, ast.Dict):
        return any(key is not None and _fold(key) == ATTRIBUTE for key in node.keys)
    if isinstance(node, ast.Call):
        return any(k.arg == ATTRIBUTE for k in node.keywords)
    return False


def _carries_schema(call: ast.Call) -> bool:
    values = [*call.args, *(k.value for k in call.keywords)]
    return any(_fold(v) == ATTRIBUTE or _dict_literal_holds(v) for v in values) or any(
        k.arg == ATTRIBUTE for k in call.keywords
    )


def _writes_schema_into_attribute_dict(call: ast.Call, name: str | None) -> bool:
    """Rule 4, the call forms."""
    is_attribute_call = isinstance(call.func, ast.Attribute)
    if not (
        name in _DICT_WRITE_CALLS
        or (name in _ATTRIBUTE_ONLY_DICT_WRITE_CALLS and is_attribute_call)
    ):
        return False
    on_receiver = is_attribute_call and _is_attribute_dict(call.func.value)
    on_first_argument = bool(call.args) and _is_attribute_dict(call.args[0])
    return (on_receiver or on_first_argument) and _carries_schema(call)


def schema_reassignments(source: str) -> list[str]:
    """Every place in `source` that writes or deletes an attribute named `schema`, by
    the four rules in the module docstring, as `line N: what`."""
    problems: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == ATTRIBUTE
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ):
            problems.append(f"line {node.lineno}: assigns or deletes `.{ATTRIBUTE}`")
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and _fold(node.slice) == ATTRIBUTE
            and _is_attribute_dict(node.value)
        ):
            problems.append(f"line {node.lineno}: writes `{ATTRIBUTE}` into an attribute dict")
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.op, ast.BitOr)
            and _is_attribute_dict(node.target)
            and _dict_literal_holds(node.value)
        ):
            problems.append(f"line {node.lineno}: merges `{ATTRIBUTE}` into an attribute dict")
        elif isinstance(node, ast.Call):
            name = _callee_name(node)
            target_keywords = [k.value for k in node.keywords if k.arg == "target"]
            dotted = [_fold(a) for a in [*node.args[:1], *target_keywords]]
            if any(_fold(a) == ATTRIBUTE for a in _attribute_name_arguments(node, name or "")):
                problems.append(f'line {node.lineno}: {name}(..., "{ATTRIBUTE}", ...)')
            elif name in _KEYWORD_ATTRIBUTE_CALLS and any(
                k.arg == ATTRIBUTE for k in node.keywords
            ):
                problems.append(f"line {node.lineno}: {name}(..., {ATTRIBUTE}=...)")
            elif name in _DOTTED_TARGET_CALLS and any(
                t is not None and "." in t and t.rsplit(".", 1)[-1] == ATTRIBUTE for t in dotted
            ):
                problems.append(f"line {node.lineno}: {name}(<a path ending in .{ATTRIBUTE}>, ...)")
            elif _writes_schema_into_attribute_dict(node, name):
                problems.append(
                    f"line {node.lineno}: {name}(...) writes `{ATTRIBUTE}` into an attribute dict"
                )
    return problems


def _is_test_code(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT)
    return "tests" in rel.parts[:-1] or path.name == "conftest.py" or path.name.startswith("test_")


def scanned_files() -> list[Path]:
    found = []
    for root in SCAN_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            if SKIPPED_DIRS.intersection(path.relative_to(REPO_ROOT).parts):
                continue
            if _is_test_code(path):
                found.append(path)
    return found


# The real tree.


def test_the_scan_covers_every_live_suite_and_the_service_conftests():
    scanned = {p.relative_to(REPO_ROOT).as_posix() for p in scanned_files()}
    live_suites = {
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "services").glob("*/tests/**/*_live_pg.py")
    }
    assert live_suites, "found no services/*/tests/**/*_live_pg.py suite"
    assert live_suites <= scanned, sorted(live_suites - scanned)
    for conftest in (
        "services/execution/conftest.py",
        "services/cabling/conftest.py",
        "tests/unit/test_no_table_schema_reassignment.py",
    ):
        assert conftest in scanned
    assert not any(p.startswith("services/execution/app/") for p in scanned)


def test_no_test_reassigns_a_table_schema():
    offenders = {}
    for path in scanned_files():
        problems = schema_reassignments(path.read_text(encoding="utf-8"))
        if problems:
            offenders[path.relative_to(REPO_ROOT).as_posix()] = problems
    assert not offenders, (
        "test code assigns or deletes an attribute named `schema`; this scan cannot tell "
        "a mapped table from another object. For a mapped table: the mapper keeps the copy "
        "of the table it built its first statement from, so the change outlives any "
        "restore; set search_path on the suite's own connections instead "
        '(connect_args={"server_settings": {"search_path": "<schema>"}}). For any other '
        "object: build a new one instead (a constructor argument, "
        "`dataclasses.replace(obj, schema=...)`, `SimpleNamespace(schema=...)`) or rename "
        f"the attribute: {offenders}"
    )


# The detector, both directions.

REFUSED = {
    "table attribute": 'Model.__table__.schema = "execution"',
    "table variable": 't.schema = "cabling"',
    "metadata": 'Base.metadata.schema = "execution"',
    "restore to a variable": "t.schema = original",
    "in a loop in a fixture": (
        "def f():\n    for t in tables:\n        t.schema = 'x'\n    yield\n    t.schema = None\n"
    ),
    "augmented": 't.schema += "x"',
    "annotated": 't.schema: str = "x"',
    "unpacking": 'a.schema, b.schema = "x", "y"',
    "starred unpacking": 'a, *b.schema = "x", "y"',
    "for target": "for t.schema in names:\n    pass\n",
    "with target": "with ctx() as t.schema:\n    pass\n",
    "delete": "del t.schema",
    "setattr builtin": 'setattr(t, "schema", "x")',
    "setattr keyword": 'setattr(t, name="schema", value="x")',
    "setattr joined literal": 'setattr(t, "sch" + "ema", "x")',
    "setattr f-string": 'setattr(t, f"schema", "x")',
    "delattr": 'delattr(t, "schema")',
    "monkeypatch object form": 'monkeypatch.setattr(Model.__table__, "schema", "x")',
    "monkeypatch dotted form": 'monkeypatch.setattr("app.models.m.Model.__table__.schema", "x")',
    "monkeypatch delattr dotted": 'monkeypatch.delattr("app.models.m.Model.__table__.schema")',
    "object dunder": 'object.__setattr__(t, "schema", "x")',
    "bound dunder": 't.__setattr__("schema", "x")',
    "patch object": 'mock.patch.object(Model.__table__, "schema", "x")',
    "patch object as decorator": (
        '@patch.object(Model.__table__, "schema", "x")\ndef test_x():\n    pass\n'
    ),
    "patch dotted": 'mock.patch("app.models.m.Model.__table__.schema", "x")',
    "patch multiple": 'mock.patch.multiple(Model.__table__, schema="x")',
    "attribute dict": 't.__dict__["schema"] = "x"',
    "vars": 'vars(t)["schema"] = "x"',
    "nested in a class method": (
        "class C:\n    async def m(self):\n        self.table.schema = 'x'\n"
    ),
    "patch object attribute keyword": 'mock.patch.object(Model.__table__, attribute="schema")',
    "monkeypatch delattr object form": 'monkeypatch.delattr(t, "schema", raising=False)',
    "bound delete dunder": 't.__delattr__("schema")',
    "patch target keyword": 'mock.patch(target="app.models.m.Model.__table__.schema")',
    "delete from vars": 'del vars(t)["schema"]',
    "monkeypatch setitem": 'monkeypatch.setitem(Model.__table__.__dict__, "schema", "x")',
    "monkeypatch setitem on vars": 'monkeypatch.setitem(vars(t), "schema", "x")',
    "monkeypatch delitem": 'monkeypatch.delitem(t.__dict__, "schema")',
    "patch dict literal": 'mock.patch.dict(Model.__table__.__dict__, {"schema": "x"})',
    "patch dict keyword": 'mock.patch.dict(Model.__table__.__dict__, schema="x")',
    "patch dict values keyword": 'patch.dict(t.__dict__, values={"schema": "x"})',
    "dict setitem dunder": 't.__dict__.__setitem__("schema", "x")',
    "dict delitem dunder": 't.__dict__.__delitem__("schema")',
    "operator setitem": 'operator.setitem(t.__dict__, "schema", "x")',
    "bare setitem": 'setitem(vars(t), "schema", "x")',
    "dict setdefault": 't.__dict__.setdefault("schema", "x")',
    "dict pop": 't.__dict__.pop("schema")',
    "in-place merge": 't.__dict__ |= {"schema": "x"}',
    "in-place merge of a dict call": 't.__dict__ |= dict(schema="x")',
    "ior dunder": 't.__dict__.__ior__({"schema": "x"})',
    "vars update keyword": 'vars(t).update(schema="x")',
    "dict update literal": 't.__dict__.update({"schema": "x"})',
}

ACCEPTED = {
    "search_path connect argument": (
        "engine = create_async_engine(PG_DSN, connect_args="
        '{"server_settings": {"search_path": "execution"}})'
    ),
    "connect args constant": '_CONNECT_ARGS = {"server_settings": {"search_path": "cabling"}}',
    "reading the schema": "original = Model.__table__.schema",
    "comparing the schema": 'assert Model.__table__.schema == "execution"',
    "a new table with a schema": 'Table("t", MetaData(), schema="x")',
    "schema_translate_map": 'conn.execution_options(schema_translate_map={None: "x"})',
    "a local named schema": 'schema = "execution"',
    "another attribute": 't.schema_name = "x"',
    "setattr on another attribute": 'setattr(t, "schemas", "x")',
    "monkeypatch another attribute": 'monkeypatch.setattr(settings, "db_schema", "")',
    "a dict key": 'result["schema"] = schema',
    "patch of a module path": 'mock.patch("app.services.schema_init.upgrade")',
    "patch of a bare name": 'mock.patch("schema")',
    "docstring and comment": '"""t.schema = \'x\'"""\n# t.schema = "x"\n',
    "a string mentioning it": 'note = "Model.__table__.schema = execution"',
    "monkeypatch a value that is the word": 'monkeypatch.setattr(settings, "mode", "schema")',
    "patch object returning the word": 'mock.patch.object(svc, "kind", return_value="schema")',
    "setattr a value that is the word": 'setattr(form, "section", "schema")',
    "monkeypatch dotted form with the word as value": (
        'monkeypatch.setattr("app.services.x.MODE", "schema")'
    ),
    "monkeypatch setitem on an ordinary dict": 'monkeypatch.setitem(os.environ, "schema", "x")',
    "monkeypatch setitem of another key": (
        'monkeypatch.setitem(Model.__table__.__dict__, "comment", "x")'
    ),
    "monkeypatch delitem on an ordinary dict": 'monkeypatch.delitem(config, "schema")',
    "patch dict on an ordinary dict": 'mock.patch.dict(config, {"schema": "x"})',
    "patch dict of another key": 'mock.patch.dict(Model.__table__.__dict__, {"comment": "x"})',
    "a new dict built from vars": 'copy = dict(vars(t), schema="x")',
    "dict setitem dunder of another key": 't.__dict__.__setitem__("comment", "x")',
    "setitem dunder on an ordinary dict": 'mapping.__setitem__("schema", "x")',
    "operator setitem on an ordinary dict": 'operator.setitem(mapping, "schema", "x")',
    "dict setdefault of another key": 't.__dict__.setdefault("comment", "x")',
    "pop on an ordinary dict": 'options.pop("schema")',
    "in-place merge of another key": 't.__dict__ |= {"comment": "x"}',
    "in-place merge into an ordinary dict": 'options |= {"schema": "x"}',
    "vars update of another key": 'vars(t).update(comment="x")',
    "update of an ordinary dict": 'options.update(schema="x")',
    "dict update literal of another key": 't.__dict__.update({"comment": "x"})',
    "reading the attribute dict": 'value = t.__dict__["schema"]',
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_the_scan_refuses(case: str):
    assert schema_reassignments(REFUSED[case]), case


@pytest.mark.parametrize("case", sorted(ACCEPTED))
def test_the_scan_accepts(case: str):
    assert schema_reassignments(ACCEPTED[case]) == [], case


def test_the_scan_reports_each_write_with_its_line():
    source = 'x = 1\nt.schema = "a"\nsetattr(t, "schema", "b")\n'
    assert schema_reassignments(source) == [
        "line 2: assigns or deletes `.schema`",
        'line 3: setattr(..., "schema", ...)',
    ]
