"""A test patches a name only where code looks it up (issue #1341).

`patch("app.services.nats_consumer._fetch_device", ...)` replaces the attribute
`_fetch_device` of the module nats_consumer. Code finds a module-level name in the
globals of the module it is written in, so the patch stands in for the real function
only for calls written in nats_consumer, and for code that reads the attribute from
nats_consumer when it runs. Once `_fetch_device` moved to
`app.services.wiring.upstream` (issue #1341 step 1), nats_consumer only imports it
to re-export it: the patch still succeeds, nothing calls the patched name, and the
test passes while the real function runs. The same holds on the module that DEFINES a
name when its own code never calls it and every caller holds a copy taken by a
module-level `from <module> import <name>`. This guard refuses such a patch.

Pure AST, no imports of the scanned code. Scanned: for each service directory
`services/<svc>/` that has both `app/` and `tests/`, every `*.py` under `tests/`,
judged against an index of every module under its `app/` and under
`services/common/herd_common/` (one service process runs both); and every `*.py`
under `services/common/tests/`, judged against an index of `herd_common` alone. Not
scanned: the repo-root `tests/`, whose targets are not service modules.

A patch target is an indexed module plus one attribute name, written in one of these
forms:

- any string literal in the test file whose whole text is `<module>.<name>`: the
  target of `patch("...")` under any spelling (`mock.patch`, `mocker.patch`), of
  `monkeypatch.setattr("...", value)`, or a string held in a tuple, a list, a dict
  key, or a constant that the test patches later in a loop. Except the target of
  `patch.dict` and `patch.multiple` (any spelling; the first argument, or the
  `in_dict` or `target` keyword): they change the contents of the object the string
  names rather than rebind a name, and a re-export names the same object, so the
  patch is live;
- `patch.object(<module>, "<name>", ...)` (`mocker.patch.object` too), positional or
  with the keywords `target=` and `attribute=`, where `"<name>"` is a string literal
  or a module-level string constant of the test file;
- `<anything>.setattr(<module>, "<name>", ...)` (pytest's `monkeypatch`, a
  `MonkeyPatch.context()`), positional or with the keywords `target=` and `name=`,
  and the builtin `setattr(<module>, "<name>", value)`.

`<module>` is a module expression: a name the file binds to an indexed module with
`from x import y`, `from x import y as z`, or `import x.y as z`, anywhere in the file;
the first part of a plain `import x.y` (bound to `x`); or an attribute chain from
either (`app.services.nats_consumer` after `import app.services.nats_consumer`,
`wiring.upstream` after `from app.services import wiring`). A dotted string is split
at the longest prefix that is an indexed module; a string with more than one part
after that prefix (`app.services.nats_consumer.httpx.AsyncClient`, which patches an
attribute of the shared httpx module) is not judged.

A target `<module>.<name>` is refused when `<module>` binds `<name>` in its module
body (an import, a def, a class, or an assignment; the last binding in source order
wins) and none of these looks it up there:

- the module's own code: any `Name` load of `<name>` anywhere in the module;
- a `from <module> import <name>` in any indexed module that is not written directly
  in its module body: one inside a function reads the attribute each time it runs,
  while one in the module body takes a copy once, which the patch never reaches;
- in any indexed module, an attribute read `<module expression>.<name>`, a
  `getattr(<module expression>, "<name>")` with a string literal name, or
  `importlib.import_module("<module>").<name>` (`import_module` imported bare too)
  with a string literal module, the module expressions read as above (relative
  imports resolved).

A name the module does not bind in its module body (the patch then fails when it
runs, unless it creates the attribute) is not judged. The failure message says, for
each refused target, where the module's binding of the name comes from and which
targets the scan finds looked up for the same object (each module that binds it and
looks it up there).

Limits. The scan reads the source; it does not run it:

- A name loaded anywhere in the module counts as looked up, even when the load is a
  local variable of the same name or sits in code no test reaches, and a module
  alias counts in the whole file whatever scope binds it, so a dead patch can be
  missed but a live one is never refused by these.
- A name looked up in more than one module (from #1341 step 1 until step 1b,
  `_fetch_template` was called both from nats_consumer and from
  `_FetchContext.get_template` in `app.services.wiring.upstream`): a patch on either
  module passes, though it stands in for only the calls written in that module, and
  the other caller still runs the real function. Which calls one test reaches is not
  something a source scan can tell; for a move of code, the proof for this class is
  the run-time comparison in docs/specs/TESTING.md (per test, which tests run the
  real body of each moved function, on main and on the branch).
- Lookups not counted, each of which would make a live patch look dead (on
  2026-12-05 the indexed code held no `sys.modules`, `import_module`, `vars`,
  `__dict__`, or `__import__` read of a module): a module held in a variable or
  passed as an argument
  (`mod = importlib.import_module(...)` then `mod.<name>`), `sys.modules[...]`,
  `vars(module)` or `module.__dict__`, `getattr` or `import_module` with a name built
  at run time, a relative name in `import_module`, `__import__`.
- Test spellings not read: a target built at run time (an f-string, `%` or `.format`,
  a concatenation, a name from a table such as `NAMES[layer]`); an owner that is
  `sys.modules[...]`, a fixture parameter, or any variable not bound by an import; the
  keyword attributes of `patch.multiple`; an attribute assigned directly
  (`nats_consumer._fetch_device = fake`); `monkeypatch.delattr` with an owner object;
  a module bound by `importlib`, a relative import, or a star import in the test file.
- A string literal that is exactly a refused `<module>.<name>` is refused even when
  the test does not patch with it (a log assertion, a docstring of only that text).
- A binding nested under a module-level `if`, `try`, `with`, or loop
  (`if TYPE_CHECKING:`) is not read as a binding, so a patch of that name on that
  module is not judged; an import nested that way is read as a lookup of the module it
  imports from, which can only let a patch pass.
"""

import ast
import functools
from collections.abc import Container
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES = REPO_ROOT / "services"
COMMON = SERVICES / "common"
# The real tree had 3,124 targets on 2026-12-05; far fewer means the scan stopped
# reading them.
MIN_JUDGED = 2500
PATCH_OF_CONTENTS = {"dict", "multiple"}


def _module_files(package_dir: Path) -> dict[str, Path]:
    """Map each dotted module name under `package_dir` (`app.services.x`) to its file."""
    names: dict[str, Path] = {}
    for path in sorted(package_dir.rglob("*.py")):
        parts = list(path.relative_to(package_dir.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names[".".join(parts)] = path
    return names


@functools.cache
def _parsed(path: Path) -> ast.Module:
    """Each file parsed once: every service's index holds herd_common."""
    return ast.parse(path.read_text())


def _from_source(module: str, is_package: bool, node: ast.ImportFrom) -> str:
    """The absolute module an ImportFrom reads from, resolving a relative one."""
    if node.level == 0:
        return node.module or ""
    base = module.split(".") if is_package else module.split(".")[:-1]
    if node.level > 1:
        base = base[: len(base) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _bound_by_statement(node: ast.stmt) -> set[str]:
    """Names a module-level def, class, or assignment binds."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AugAssign) or (
        isinstance(node, ast.AnnAssign) and node.value is not None
    ):
        targets = [node.target]
    else:
        return set()
    return {
        sub.id
        for target in targets
        for sub in ast.walk(target)
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store)
    }


def _module_aliases(
    tree: ast.Module, modules: Container[str], source_of=lambda node: node.module
) -> dict[str, str]:
    """Each name the file binds to a module: from-imports of an indexed module, and
    `import x.y as z` and the first part of a plain `import x.y`."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = source_of(node)
            for alias in node.names:
                if source and f"{source}.{alias.name}" in modules:
                    aliases[alias.asname or alias.name] = f"{source}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    aliases[root] = root
    return aliases


def _module_path(expr: ast.expr, aliases: dict[str, str]) -> str | None:
    """The dotted module path a module expression spells, indexed or not."""
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id)
    if isinstance(expr, ast.Attribute):
        base = _module_path(expr.value, aliases)
        return f"{base}.{expr.attr}" if base else None
    return None


def _is_import_module(func: ast.expr) -> bool:
    if isinstance(func, ast.Attribute):
        return func.attr == "import_module"
    return isinstance(func, ast.Name) and func.id == "import_module"


class AppIndex:
    """Where each indexed module binds and looks up each name; built from sources."""

    def __init__(
        self, sources: dict[str, str | ast.Module], packages: frozenset[str] = frozenset()
    ):
        self.trees = {
            name: ast.parse(text) if isinstance(text, str) else text
            for name, text in sources.items()
        }
        self.packages = packages
        # Per module, each name its module body binds: (source module, imported name)
        # for a from-import, (module, "") for `import x.y as z` (`x.y`) and for a plain
        # `import x.y` (`x`), None for a def, a class, or an assignment.
        self.bound: dict[str, dict[str, tuple[str, str] | None]] = {}
        self.loaded: dict[str, set[str]] = {}
        self.read_at_run_time: set[tuple[str, str]] = set()
        for name, tree in self.trees.items():
            self._index(name, tree)

    @classmethod
    def for_dirs(cls, *package_dirs: Path) -> "AppIndex":
        files: dict[str, Path] = {}
        for package_dir in package_dirs:
            files |= _module_files(package_dir)
        packages = frozenset(name for name, path in files.items() if path.name == "__init__.py")
        return cls({name: _parsed(path) for name, path in files.items()}, packages)

    def _index(self, module: str, tree: ast.Module) -> None:
        is_package = module in self.packages
        bound: dict[str, tuple[str, str] | None] = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                source = _from_source(module, is_package, node)
                for alias in node.names:
                    bound[alias.asname or alias.name] = (source, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        bound[alias.asname] = (alias.name, "")
                    else:
                        root = alias.name.split(".")[0]
                        bound[root] = (root, "")
            else:
                for name in _bound_by_statement(node):
                    bound[name] = None
        self.bound[module] = bound
        top_level = set(map(id, tree.body))
        aliases = _module_aliases(
            tree, self.trees, lambda node: _from_source(module, is_package, node)
        )
        loaded: set[str] = set()
        reads = self.read_at_run_time
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                loaded.add(node.id)
            elif isinstance(node, ast.ImportFrom):
                source = _from_source(module, is_package, node)
                for alias in node.names:
                    if f"{source}.{alias.name}" in self.trees:
                        continue  # a submodule: reads of its attributes count below
                    if id(node) not in top_level:
                        reads.add((source, alias.name))
            elif isinstance(node, ast.Attribute):
                base = _module_path(node.value, aliases)
                if base in self.trees:
                    reads.add((base, node.attr))
                elif (
                    isinstance(node.value, ast.Call)
                    and _is_import_module(node.value.func)
                    and node.value.args
                    and isinstance(node.value.args[0], ast.Constant)
                    and isinstance(node.value.args[0].value, str)
                ):
                    reads.add((node.value.args[0].value, node.attr))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                base = _module_path(node.args[0], aliases)
                if base in self.trees:
                    reads.add((base, node.args[1].value))
        self.loaded[module] = loaded

    def looked_up(self, module: str, name: str) -> bool:
        return name in self.loaded[module] or (module, name) in self.read_at_run_time

    def is_dead(self, module: str, name: str) -> bool:
        """True when `module` binds `name` and nothing looks it up there."""
        if name not in self.bound.get(module, {}):
            return False
        return not self.looked_up(module, name)

    def origin(self, module: str, name: str) -> tuple[str, str]:
        """Where `module.name` comes from, following module-body from-imports."""
        for _ in range(len(self.trees)):
            binding = self.bound.get(module, {}).get(name)
            if not binding or not binding[1]:
                break
            module, name = binding
        return module, name

    def lookups(self, module: str, name: str) -> list[str]:
        """Every live target `<module>.<name>` bound to the same object."""
        source = self.origin(module, name)
        return sorted(
            f"{other}.{local}"
            for other, names in self.bound.items()
            for local in names
            if self.origin(other, local) == source and self.looked_up(other, local)
        )

    def explain(self, module: str, name: str) -> str:
        """Why `module.name` is refused, and where to patch instead."""
        binding = self.bound[module][name]
        if binding is None:
            why = (
                f"{module} defines {name}, but no code looks it up there: its own code "
                "never reads it, and any other module that reads it took a copy with a "
                "module-level from-import"
            )
        elif binding[1]:
            source, original = binding
            spelled = original if original == name else f"{original} (as {name})"
            why = (
                f"{module} imports {spelled} from {source} only to re-export it: "
                f"no code looks up {name} on {module}"
            )
        else:
            why = f"{module} imports the module {binding[0]}, and no code looks it up there"
        targets = self.lookups(module, name)
        where = (
            "the scan finds it looked up as " + ", ".join(targets) + "; patch each of "
            "these that the code under test reaches"
            if targets
            else "the scan finds no module that looks it up (see Limits in the "
            "docstring); patch it where the code the test reaches looks it up"
        )
        return f"{why}; {where}"

    def split(self, dotted: str) -> tuple[str, str] | None:
        """`(module, name)` for `<indexed module>.<name>`; None for anything else."""
        parts = dotted.split(".")
        if not parts[-1].isidentifier():
            return None
        for cut in range(len(parts) - 1, 0, -1):
            if ".".join(parts[:cut]) in self.trees:
                return (".".join(parts[:cut]), parts[-1]) if cut == len(parts) - 1 else None
        return None


def _is_patch_of_contents(call: ast.Call) -> bool:
    """`patch.dict(...)` or `patch.multiple(...)`, under any spelling."""
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in PATCH_OF_CONTENTS:
        return False
    owner = func.value
    owner_name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
    return owner_name == "patch"


def patch_targets(source: str, index: AppIndex) -> list[tuple[int, str, str]]:
    """Every `(line, module, name)` patch target the test source writes."""
    tree = ast.parse(source)
    aliases = _module_aliases(tree, index.trees, lambda node: node.level == 0 and node.module)
    constants = {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }

    def text(expr: ast.expr | None) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            return constants.get(expr.id)
        return None

    def module_of(expr: ast.expr | None) -> str | None:
        path = _module_path(expr, aliases) if expr is not None else None
        return path if path in index.trees else None

    def argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
        if len(call.args) > position:
            return call.args[position]
        return next((kw.value for kw in call.keywords if kw.arg == keyword), None)

    found: list[tuple[int, str, str]] = []
    strings: list[ast.Constant] = []
    skipped: set[int] = set()

    def add_object(line: int, owner: ast.expr | None, attr: ast.expr | None) -> None:
        module, name = module_of(owner), text(attr)
        if module and name:
            found.append((line, module, name))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.append(node)
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if called == "object" and isinstance(func, ast.Attribute):
            owner = func.value
            owner_name = (
                owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            )
            if owner_name == "patch":
                add_object(node.lineno, argument(node, 0, "target"), argument(node, 1, "attribute"))
        elif called == "setattr":
            add_object(node.lineno, argument(node, 0, "target"), argument(node, 1, "name"))
        elif _is_patch_of_contents(node):
            for keyword in ("in_dict", "target"):
                target = argument(node, 0, keyword)
                if target is not None:
                    skipped.add(id(target))
    for node in strings:
        split = index.split(node.value)
        if split and id(node) not in skipped:
            found.append((node.lineno, *split))
    return found


def _suites() -> list[tuple[Path, AppIndex]]:
    """Each test directory with the index its targets are judged against."""
    suites = [(COMMON / "tests", AppIndex.for_dirs(COMMON / "herd_common"))]
    for svc in sorted(SERVICES.iterdir()):
        if (svc / "app").is_dir() and (svc / "tests").is_dir():
            suites.append((svc / "tests", AppIndex.for_dirs(svc / "app", COMMON / "herd_common")))
    return suites


def _verdict(judged: int, problems: list[str]) -> None:
    assert judged >= MIN_JUDGED, (
        f"the scan judged {judged} patch targets, fewer than {MIN_JUDGED}: it has "
        "stopped reading the tests' targets, which proves none of them live; see "
        "patch_targets in tests/unit/test_patch_targets_are_live.py"
    )
    assert not problems, (
        f"{len(problems)} test patch target(s) replace a name that no code looks up on "
        "the module patched, so the test runs the real code while it believes it "
        "replaced it (issue #1341; the rules and limits are in the docstring of "
        "tests/unit/test_patch_targets_are_live.py):\n" + "\n".join(problems)
    )


def test_every_patch_target_is_looked_up_where_it_is_patched():
    suites = _suites()
    assert len(suites) >= 13, [str(tests) for tests, _ in suites]
    problems: list[str] = []
    judged = 0
    for tests, index in suites:
        for path in sorted(tests.rglob("*.py")):
            for line, module, name in patch_targets(path.read_text(), index):
                judged += 1
                if index.is_dead(module, name):
                    problems.append(
                        f"{path.relative_to(REPO_ROOT)}:{line}: {module}.{name}: "
                        + index.explain(module, name)
                    )
    _verdict(judged, problems)


def _index() -> AppIndex:
    return AppIndex(
        {
            "app": "",
            "app.upstream": (
                "CACHE = {}\nclass Ctx:\n    x = 1\n"
                "def fetch():\n    return 1\n\ndef read():\n    return fetch()\n"
                "def unused():\n    return 2\n"
                "def by_function_import():\n    return 3\n"
                "def by_attribute():\n    return 4\n"
            ),
            "app.consumer": (
                "from app.upstream import CACHE, Ctx, fetch, read\n"
                "from app.upstream import fetch as fetch_again\n"
                "from app.upstream import fetch as by_plain_import, fetch as by_getattr\n"
                "from app.upstream import fetch as by_importlib, fetch as copied\n"
                "def handle():\n    fetch = None\n    return read()\n"
            ),
            "app.retry": (
                "def tick():\n    from app.consumer import fetch_again\n"
                "    from app.upstream import by_function_import\n"
            ),
            "app.other": (
                "from app import consumer as c\nfrom app import upstream\n\n"
                "def run():\n    return c.handle, upstream.by_attribute\n"
            ),
            "app.plain": (
                "import app.consumer\n\ndef run():\n    return app.consumer.by_plain_import\n"
            ),
            "app.reflect": (
                "import importlib\nfrom app import consumer\n\n"
                "def run():\n    getattr(consumer, 'by_getattr')\n"
                "    return importlib.import_module('app.consumer').by_importlib\n"
            ),
            "app.copier": "from app.consumer import copied\n\ndef run():\n    return copied()\n",
            "app.layer": "from app.upstream import unused\n\ndef apply():\n    return unused()\n",
        },
        frozenset({"app"}),
    )


def test_the_scan_judges_each_lookup_form():
    index = _index()
    assert index.is_dead("app.consumer", "fetch")
    # Loaded by the module's own code.
    assert not index.is_dead("app.consumer", "read")
    # Read from the module by another module's function-local import.
    assert not index.is_dead("app.consumer", "fetch_again")
    assert not index.is_dead("app.upstream", "by_function_import")
    # Read as an attribute: through a from-imported module alias, through the chain of
    # a plain `import app.consumer`, by getattr, and off import_module's answer.
    assert not index.is_dead("app.consumer", "handle")
    assert not index.is_dead("app.upstream", "by_attribute")
    assert not index.is_dead("app.consumer", "by_plain_import")
    assert not index.is_dead("app.consumer", "by_getattr")
    assert not index.is_dead("app.consumer", "by_importlib")
    # Copied by a module-level from-import in another module: the copy is what that
    # module calls, so the patch on the module it was copied from is dead.
    assert index.is_dead("app.consumer", "copied")
    # A local variable that is only stored is not a lookup of the module's name.
    assert "fetch" not in index.loaded["app.consumer"]
    # Not bound where it is patched, or not an indexed module: not judged.
    assert not index.is_dead("app.consumer", "missing")
    assert not index.is_dead("app.nowhere", "fetch")


def test_a_name_is_judged_on_the_module_that_defines_it():
    index = _index()
    # Defined and called by its own module: live.
    assert not index.is_dead("app.upstream", "fetch")
    # Defined, never called there, and its one caller holds a module-level copy.
    assert index.is_dead("app.upstream", "unused")
    assert not index.is_dead("app.layer", "unused")
    # A re-exported dict and class are judged like any name.
    assert index.is_dead("app.upstream", "CACHE")
    assert index.is_dead("app.consumer", "Ctx")


def test_the_last_module_level_binding_of_a_name_wins():
    index = AppIndex(
        {
            "app.upstream": "def fetch():\n    return 1\n",
            "app.imports_last": "def fetch():\n    return 0\nfrom app.upstream import fetch\n",
            "app.defines_last": "from app.upstream import fetch\ndef fetch():\n    return 0\n",
            # An attribute store and a bare annotation bind no name.
            "app.not_rebound": "from app.upstream import fetch\nfetch.cache = {}\nfetch: object\n",
        }
    )
    assert index.bound["app.imports_last"]["fetch"] == ("app.upstream", "fetch")
    assert index.bound["app.defines_last"]["fetch"] is None
    assert "imports fetch from app.upstream" in index.explain("app.imports_last", "fetch")
    assert "app.defines_last defines fetch" in index.explain("app.defines_last", "fetch")
    assert index.bound["app.not_rebound"]["fetch"] == ("app.upstream", "fetch")


def test_each_test_directory_is_judged_against_its_own_process():
    suites = _suites()
    # herd_common's tests against herd_common alone; each service's against its app
    # and herd_common, which its process also runs.
    assert suites[0][0] == COMMON / "tests"
    assert not any(module.startswith("app") for module in suites[0][1].trees)
    for tests, index in suites[1:]:
        assert "app.main" in index.trees, tests
        assert "herd_common.outbox" in index.trees, tests


def test_the_message_names_the_source_and_where_to_patch():
    index = _index()
    found = (
        "the scan finds it looked up as app.consumer.by_getattr, "
        "app.consumer.by_importlib, app.consumer.by_plain_import, "
        "app.consumer.fetch_again, app.copier.copied, app.upstream.fetch; patch each "
        "of these that the code under test reaches"
    )
    assert index.explain("app.consumer", "fetch") == (
        "app.consumer imports fetch from app.upstream only to re-export it: no code "
        "looks up fetch on app.consumer; " + found
    )
    assert index.explain("app.consumer", "copied") == (
        "app.consumer imports fetch (as copied) from app.upstream only to re-export "
        "it: no code looks up copied on app.consumer; " + found
    )
    assert index.explain("app.upstream", "unused") == (
        "app.upstream defines unused, but no code looks it up there: its own code "
        "never reads it, and any other module that reads it took a copy with a "
        "module-level from-import; the scan finds it looked up as app.layer.unused; "
        "patch each of these that the code under test reaches"
    )
    assert index.explain("app.upstream", "CACHE").endswith(
        "; the scan finds no module that looks it up (see Limits in the docstring); "
        "patch it where the code the test reaches looks it up"
    )


def test_the_verdict_fails_a_scan_that_read_too_few_targets():
    with pytest.raises(AssertionError, match="stopped reading"):
        _verdict(MIN_JUDGED - 1, [])
    _verdict(MIN_JUDGED, [])
    with pytest.raises(AssertionError, match="no code looks up") as raised:
        _verdict(MIN_JUDGED, ["tests/test_x.py:3: app.consumer.fetch: why"])
    assert "tests/test_x.py:3: app.consumer.fetch: why" in str(raised.value)


def test_the_scan_reads_each_patch_spelling():
    index = _index()
    source = (
        "from unittest import mock\n"
        "from unittest.mock import patch\n"
        "from app import consumer\n"
        "import app.consumer as nc\n"
        'NAME = "fetch"\n'
        'patch("app.consumer.fetch")\n'
        'TARGETS = [("app.consumer.fetch", None)]\n'
        'patch.object(consumer, "fetch")\n'
        "mocker.patch.object(nc, NAME)\n"
        'monkeypatch.setattr(nc, "fetch", None)\n'
        'monkeypatch.setattr("app.consumer.fetch", None)\n'
        'setattr(consumer, "fetch", None)\n'
        'stubs = {"app.consumer.fetch": None}\n'
        'mock.patch.object(target=consumer, attribute="fetch")\n'
        "import app.consumer\n"
        'monkeypatch.setattr(app.consumer, "fetch", value=None)\n'
        'monkeypatch.setattr(target=nc, name="fetch", value=None)\n'
    )
    found = patch_targets(source, index)
    assert sorted(line for line, *_ in found) == [*range(6, 15), 16, 17]
    assert {(module, name) for _, module, name in found} == {("app.consumer", "fetch")}
    # Refused, then, for the module that only re-exports `fetch`.
    assert all(index.is_dead(module, name) for _, module, name in found)
    # patch.dict and patch.multiple change the object their target names: not read.
    # The same string elsewhere in the call is read.
    contents = (
        "from unittest import mock\n"
        'mock.patch.dict("app.consumer.CACHE", {"k": 1})\n'
        'mocker.patch.dict(in_dict="app.consumer.CACHE", values={})\n'
        'patch.multiple("app.consumer.Ctx", x=2)\n'
        'patch.multiple(target="app.consumer.Ctx", x=2)\n'
        'patch.dict(os.environ, {"X": "app.consumer.fetch"})\n'
    )
    assert patch_targets(contents, index) == [(6, "app.consumer", "fetch")]
    # Not read: an attribute of an imported object, a run-time name, a URL, the
    # keywords of patch.multiple, an attribute assigned directly, a non-identifier
    # tail, a sys.modules owner, a fixture parameter, and `%` and `.format` targets.
    missed = (
        "import sys\n"
        "from app import consumer\n"
        'patch("app.consumer.httpx.AsyncClient")\n'
        'patch(f"app.consumer.{name}")\n'
        "patch.object(consumer, NAMES[layer])\n"
        'client.patch("/devices/1", json={})\n'
        'patch.multiple("app.consumer", fetch=None)\n'
        "consumer.fetch = None\n"
        '"app.consumer.fetch is gone"\n'
        'monkeypatch.setattr(sys.modules[KEY], "fetch", None)\n'
        "def test_x(monkeypatch, consumer_mod):\n"
        '    monkeypatch.setattr(consumer_mod, "fetch", None)\n'
        'patch("app.consumer.%s" % "fetch")\n'
        'patch("app.consumer.{}".format("fetch"))\n'
    )
    assert patch_targets(missed, index) == []
