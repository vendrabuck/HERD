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
suite). Every live suite now selects its schema with `search_path` on its own
connections (`connect_args={"server_settings": {"search_path": "<schema>"}}`), which
touches no shared mapper or table state; this guard keeps the flip from coming back.

What it scans: every Python file below `services/`, `tests/`, `infra/`, `drivers/`,
and `scripts/` (outside `.venv`, `node_modules`, `__pycache__`, and `.git`) that is
test code: a path with a `tests` directory in it, or a file named `conftest.py` or
`test_*.py`. It fails on:

1. an attribute named `schema` in a store or delete position, at any depth and on
   any object: `Model.__table__.schema = ...`, `table.schema = ...`,
   `Base.metadata.schema = ...`, `t.schema += ...`, `x.schema: str = ...`,
   `a.schema, b.schema = ...`, `for t.schema in ...`, `with ... as t.schema`,
   `del t.schema`;
2. a call named `setattr`, `__setattr__`, `delattr`, `__delattr__`, or `object` (as
   a bare name or an attribute: `monkeypatch.setattr`, `object.__setattr__`,
   `mock.patch.object`) any of whose arguments, positional or keyword, is the string
   `"schema"`; a call named `multiple` (`mock.patch.multiple`) with a keyword named
   `schema`;
3. a call named `setattr`, `delattr`, or `patch` whose first argument is a dotted
   string whose last part is `schema`
   (`monkeypatch.setattr("app.models.x.T.__table__.schema", ...)`,
   `mock.patch("...__table__.schema", ...)`);
4. a subscript store or delete whose index is the string `"schema"` on an attribute
   named `__dict__` or on a call to `vars` (`t.__dict__["schema"] = ...`).

A string is recognized when it is a literal (adjacent literals are joined by the
parser), a `+` of literals, or an f-string of literal parts.

Limits. Not seen: a callee reached under another name (`put = setattr`,
`getattr(monkeypatch, "setattr")`), an attribute name built at run time
(`setattr(t, name, ...)` with `name` a variable), a `__dict__.update(schema=...)`,
`exec` or `eval`, a reassigned `__table_args__` (which has no effect after mapping),
a file that is not test code by the rule above (product code under `app/` sets each
schema once, at import, from `Settings.db_schema`), and a schema changed in any way
other than assignment (`schema_translate_map` and a new `Table` built with
`schema=` are not mutations and are allowed). Read conservatively
(refused though it may be sound): rule 1 refuses a store to ANY attribute named
`schema`, a mapped table or not, and rules 2 to 4 refuse the string `"schema"` in
those calls whatever the target object is; a test that needs such a write on an
object that is not a table renames the attribute.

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

# Rule 2: calls that set or delete an attribute named by a string argument.
_NAMED_ATTRIBUTE_CALLS = frozenset({"setattr", "__setattr__", "delattr", "__delattr__", "object"})
# Rule 2: `mock.patch.multiple(target, schema=...)`.
_KEYWORD_ATTRIBUTE_CALLS = frozenset({"multiple"})
# Rule 3: calls whose first argument is a dotted path to the attribute.
_DOTTED_TARGET_CALLS = frozenset({"setattr", "delattr", "patch"})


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
        elif isinstance(node, ast.Call):
            name = _callee_name(node)
            arguments = [*node.args, *(k.value for k in node.keywords)]
            if name in _NAMED_ATTRIBUTE_CALLS and any(_fold(a) == ATTRIBUTE for a in arguments):
                problems.append(f'line {node.lineno}: {name}(..., "{ATTRIBUTE}", ...)')
            elif name in _KEYWORD_ATTRIBUTE_CALLS and any(
                k.arg == ATTRIBUTE for k in node.keywords
            ):
                problems.append(f"line {node.lineno}: {name}(..., {ATTRIBUTE}=...)")
            elif name in _DOTTED_TARGET_CALLS and node.args:
                target = _fold(node.args[0])
                if target is not None and target.rsplit(".", 1)[-1] == ATTRIBUTE and "." in target:
                    problems.append(f"line {node.lineno}: {name}({target!r}, ...)")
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
        "a test reassigns a mapped table's schema; the mapper memoizes the table it "
        "first saw, so the change outlives any restore. Set search_path on the "
        "suite's own connections instead "
        '(connect_args={"server_settings": {"search_path": "<schema>"}}): '
        f"{offenders}"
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
