"""A test patches a name only where product code looks it up (issue #1341).

`patch("app.services.nats_consumer._fetch_device", ...)` replaces the module
attribute `_fetch_device` of nats_consumer. Code finds a module-level name in the
globals of the module it is written in, so the patch stands in for the real function
only for calls written in nats_consumer, or for code that reads the attribute from
nats_consumer when it runs. Once `_fetch_device` moved to
`app.services.wiring.upstream` (issue #1341 step 1), nats_consumer only imports it
to re-export it: the patch still succeeds, nothing calls the patched name, and the
test passes while the real function runs. This guard refuses such a patch.

Pure AST, no imports of the scanned code. For every service directory
`services/<svc>/` that has both `app/` and `tests/`, the scan indexes every module
under `app/` and reads every `*.py` under `tests/`. A patch target is a module of the
service's `app` package plus one attribute name, written in one of these forms:

- any string literal in the test file whose whole text is `<module>.<name>`: the
  target of `patch("...")` under any spelling (`mock.patch`, `mocker.patch`), of
  `monkeypatch.setattr("...", value)`, or a string held in a tuple, a list, a dict
  key, or a constant that the test patches later in a loop;
- `patch.object(<module alias>, "<name>", ...)` (`mocker.patch.object` too), where
  `"<name>"` is a string literal or a module-level constant of the test file;
- `<anything>.setattr(<module alias>, "<name>", value)` (pytest's `monkeypatch`, a
  `MonkeyPatch.context()`), and the builtin `setattr(<module alias>, "<name>",
  value)`.

`<module alias>` is a name the test file binds to an app module with
`from app.x import y`, `from app.x import y as z`, or `import app.x.y as z`, anywhere
in the file. A dotted string is split at the longest prefix that is an app module; a
string with more than one part after that prefix
(`app.services.nats_consumer.httpx.AsyncClient`, which patches an attribute of the
shared httpx module) is not judged.

A target `<module>.<name>` is refused when `<module>` binds `<name>` only through a
module-level import and none of these looks it up there:

- the module's own code: any `Name` load of `<name>` anywhere in the module;
- a `from <module> import <name>` in any app module that is not written directly
  in its module body (one inside a function reads the attribute each time it
  runs);
- an attribute access `<alias>.<name>` in any app module whose `<alias>` is bound to
  `<module>` by an import.

A name the module defines itself (def, class, or an assignment at module level), or
that it does not bind at all (the patch then fails when it runs), is not judged.

Limits. The scan reads the source; it does not run it:

- A name loaded anywhere in the module counts as looked up, even when the load is
  a local variable of the same name or sits in code no test reaches, so a dead
  patch can be missed but a live one is never refused.
- A name looked up in more than one module (since #1341, `_fetch_template` is
  called both from nats_consumer and from `_FetchContext.get_template` in
  `app.services.wiring.upstream`): a patch on either module passes, though it
  stands in for only the calls written in that module. Which calls one test
  reaches is not something a source scan can tell.
- Not read: a target built at run time (an f-string, a concatenation, a name from
  a table such as `APPLY_NAMES[layer]`), `patch.multiple`, `patch.dict`, an
  attribute assigned directly (`nats_consumer._fetch_device = fake`), a module
  alias bound by `importlib`, a relative import, or a star import; `herd_common`
  (it has no `app` package) and the repo-root `tests/`.
- A string literal that is exactly a refused `<module>.<name>` is refused even when
  the test does not patch with it (a log assertion, a docstring of only that text).
- An import nested under a module-level `if` or `try` (`if TYPE_CHECKING:`) is not
  read as a binding, so a patch of that name on that module is not judged; it is
  read as a lookup of the module it imports from, which can only let a patch pass.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _module_names(app_dir: Path) -> dict[str, Path]:
    """Map each dotted module name under `app_dir` (`app.services.x`) to its file."""
    names: dict[str, Path] = {}
    for path in sorted(app_dir.rglob("*.py")):
        parts = list(path.relative_to(app_dir.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names[".".join(parts)] = path
    return names


def _from_source(module: str, is_package: bool, node: ast.ImportFrom) -> str | None:
    """The absolute module an ImportFrom reads from, resolving a relative one."""
    if node.level == 0:
        return node.module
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
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        targets = [node.target]
    else:
        return set()
    return {sub.id for target in targets for sub in ast.walk(target) if isinstance(sub, ast.Name)}


class AppIndex:
    """Where each app module binds and looks up each name; built from sources."""

    def __init__(self, sources: dict[str, str], packages: frozenset[str] = frozenset()):
        self.trees = {name: ast.parse(text) for name, text in sources.items()}
        self.packages = packages
        self.defined: dict[str, set[str]] = {}
        self.imported: dict[str, set[str]] = {}
        self.loaded: dict[str, set[str]] = {}
        self.read_at_run_time: set[tuple[str, str]] = set()
        for name, tree in self.trees.items():
            self._index(name, tree)

    @classmethod
    def for_app(cls, app_dir: Path) -> "AppIndex":
        files = _module_names(app_dir)
        packages = frozenset(name for name, path in files.items() if path.name == "__init__.py")
        return cls({name: path.read_text() for name, path in files.items()}, packages)

    def _index(self, module: str, tree: ast.Module) -> None:
        defined: set[str] = set()
        imported: set[str] = set()
        for node in tree.body:
            defined |= _bound_by_statement(node)
            if isinstance(node, ast.ImportFrom):
                imported |= {alias.asname or alias.name for alias in node.names}
            elif isinstance(node, ast.Import):
                imported |= {alias.asname or alias.name.split(".")[0] for alias in node.names}
        self.defined[module] = defined - imported
        self.imported[module] = imported
        top_level = set(map(id, tree.body))
        aliases: dict[str, str] = {}
        loaded: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                loaded.add(node.id)
            elif isinstance(node, ast.ImportFrom):
                source = _from_source(module, module in self.packages, node)
                for alias in node.names:
                    if f"{source}.{alias.name}" in self.trees:
                        aliases[alias.asname or alias.name] = f"{source}.{alias.name}"
                    elif id(node) not in top_level:
                        self.read_at_run_time.add((source, alias.name))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname and alias.name in self.trees:
                        aliases[alias.asname] = alias.name
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
            ):
                self.read_at_run_time.add((aliases[node.value.id], node.attr))
        self.loaded[module] = loaded

    def is_dead(self, module: str, name: str) -> bool:
        """True when `module` only re-exports `name`: nothing looks it up there."""
        if module not in self.trees or name not in self.imported[module]:
            return False
        if name in self.defined[module]:
            return False
        return name not in self.loaded[module] and (module, name) not in self.read_at_run_time

    def split(self, dotted: str) -> tuple[str, str] | None:
        """`(module, name)` for `<app module>.<name>`; None for anything else."""
        parts = dotted.split(".")
        if not parts[-1].isidentifier():
            return None
        for cut in range(len(parts) - 1, 0, -1):
            if ".".join(parts[:cut]) in self.trees:
                return (".".join(parts[:cut]), parts[-1]) if cut == len(parts) - 1 else None
        return None


def patch_targets(source: str, index: AppIndex) -> list[tuple[int, str, str]]:
    """Every `(line, module, name)` patch target the test source writes."""
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if f"{node.module}.{alias.name}" in index.trees:
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname and alias.name in index.trees:
                    aliases[alias.asname] = alias.name
    constants = {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }

    def text(expr: ast.expr) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            return constants.get(expr.id)
        return None

    def module_of(expr: ast.expr) -> str | None:
        return aliases.get(expr.id) if isinstance(expr, ast.Name) else None

    found: list[tuple[int, str, str]] = []

    def add_object(line: int, owner: ast.expr, attr: ast.expr) -> None:
        module, name = module_of(owner), text(attr)
        if module and name:
            found.append((line, module, name))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            split = index.split(node.value)
            if split:
                found.append((node.lineno, *split))
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func, args = node.func, node.args
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if called == "object" and isinstance(func, ast.Attribute) and len(args) >= 2:
            owner = func.value
            owner_name = (
                owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            )
            if owner_name == "patch":
                add_object(node.lineno, args[0], args[1])
        elif called == "setattr" and len(args) >= 3:
            add_object(node.lineno, args[0], args[1])
    return found


def _service_dirs() -> list[Path]:
    return [
        svc
        for svc in sorted((REPO_ROOT / "services").iterdir())
        if (svc / "app").is_dir() and (svc / "tests").is_dir()
    ]


def test_every_patch_target_is_looked_up_where_it_is_patched():
    services = _service_dirs()
    assert len(services) >= 12, [svc.name for svc in services]
    problems: list[str] = []
    judged = 0
    for svc in services:
        index = AppIndex.for_app(svc / "app")
        for path in sorted((svc / "tests").rglob("*.py")):
            for line, module, name in patch_targets(path.read_text(), index):
                judged += 1
                if index.is_dead(module, name):
                    problems.append(f"{path.relative_to(REPO_ROOT)}:{line}: {module}.{name}")
    # A scan that finds no targets has stopped reading them, not proven them live.
    assert judged > 1000, judged
    assert not problems, (
        "these tests patch a name on a module that only re-exports it, so the patch "
        "stands in for nothing; patch it on the module whose code calls it (issue "
        "#1341):\n" + "\n".join(problems)
    )


def _index() -> AppIndex:
    return AppIndex(
        {
            "app.upstream": "def fetch():\n    return 1\n\ndef read():\n    return fetch()\n",
            "app.consumer": (
                "from app.upstream import fetch, read\n"
                "from app.upstream import fetch as fetch_again\n"
                "def handle():\n    return read()\n"
            ),
            "app.retry": "def tick():\n    from app.consumer import fetch_again\n",
            "app.other": "from app import consumer as c\n\ndef run():\n    return c.handle\n",
        }
    )


def test_the_scan_judges_each_lookup_form():
    index = _index()
    assert index.is_dead("app.consumer", "fetch")
    # Loaded by the module's own code.
    assert not index.is_dead("app.consumer", "read")
    # Read from the module by another module's function-local import.
    assert not index.is_dead("app.consumer", "fetch_again")
    # Defined where it is patched, or not bound there at all: not judged.
    assert not index.is_dead("app.upstream", "fetch")
    assert not index.is_dead("app.consumer", "missing")
    assert not index.is_dead("app.nowhere", "fetch")
    # An attribute read through a module alias counts as a lookup.
    assert ("app.consumer", "handle") in index.read_at_run_time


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
    )
    found = patch_targets(source, index)
    assert sorted(line for line, *_ in found) == list(range(6, 14))
    assert {(module, name) for _, module, name in found} == {("app.consumer", "fetch")}
    # Refused, then, for the module that only re-exports `fetch`.
    assert all(index.is_dead(module, name) for _, module, name in found)
    # Not read: an attribute of an imported object, a run-time name, a URL, a
    # patch.multiple, an attribute assigned directly, and a non-identifier tail.
    missed = (
        "from app import consumer\n"
        'patch("app.consumer.httpx.AsyncClient")\n'
        'patch(f"app.consumer.{name}")\n'
        "patch.object(consumer, NAMES[layer])\n"
        'client.patch("/devices/1", json={})\n'
        'patch.multiple("app.consumer", fetch=None)\n'
        "consumer.fetch = None\n"
        '"app.consumer.fetch is gone"\n'
    )
    assert patch_targets(missed, index) == []
