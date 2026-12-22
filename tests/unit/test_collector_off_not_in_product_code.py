"""Static pin: product code never imports `herd_common.collector_off` (issue #2036).

No stack: this parses Python files with `ast`.

`herd_common.collector_off.collector_off()` turns the cyclic garbage collector off for
the whole process while a block is open. It is test support that ships inside the
runtime package (docs/specs/CONVENTIONS.md), so nothing but packaging keeps a service
from calling it, and a call in a running service would stop automatic collection for
every request that runs meanwhile. This guard fails when a product file imports it.

Product files, the scanned set: every `.py` file under `services/*/app/` and
`services/*/migrations/`, and every module of `services/common/herd_common/` except
`collector_off.py` itself (outside `__pycache__`). The scan asserts the set holds each
service's `app/main.py` and `migrations/env.py` (where the directory exists) and the
herd_common package's `__init__.py`, so a glob that matches nothing cannot pass.

Refused spellings, in any scope of a scanned file (module level, a function, a
conditional, a `try`):

- `import herd_common.collector_off` (with or without `as`);
- `from herd_common.collector_off import ...` and `from herd_common import
  collector_off`;
- a relative import inside herd_common that resolves to the module
  (`from .collector_off import ...`, `from . import collector_off`, and the same from
  a subpackage with more dots), resolved from the importing file's own package;
- a call of `import_module` (bare, under the name a `from importlib import
  import_module as ...` gives it, or as an attribute of anything) whose name argument,
  positional or `name=`, is a string literal that names the module: absolute, or
  relative to a package given as a literal or, in herd_common, as `__package__`;
- a call of `__import__` (bare or as an attribute) whose first argument is the literal
  `"herd_common.collector_off"`, or the literal `"herd_common"` with a literal list or
  tuple for `fromlist` that holds `"collector_off"`;
- the attribute `collector_off` read from the name `herd_common`, or from the name an
  `import herd_common as ...` in the file gives it.

A re-export is refused where it is made: the product file that imports the helper to
pass it on fails, and a file that imports it from there needs no finding of its own.

Its limits:

- Any spelling not listed above passes. Among them: an import by a computed name
  (`import_module("herd_common." + name)`, an f-string, a name held in a variable, a
  relative name with `herd_common.__name__` as its package); `import_module`,
  `__import__`, or the package itself under another name an assignment gave it, or
  `from builtins import __import__ as ...`; a relative `__import__` (its `level`);
  `getattr`, `vars`, `__dict__`, or `operator.attrgetter` on the package; a
  `sys.modules` lookup; `from herd_common import *`; `exec`, `eval`, and any other
  loader (`runpy`, `pkgutil`, `importlib.util`).
- Files outside the scanned set (drivers, scripts, seedtools, the tests, each service's
  own conftest.py) are not scanned, so a product file that imports the helper through
  one of them passes.
- An `import ... as` name is read for the whole file, not for its scope, and the name
  `herd_common` is taken to be the package wherever it is read.
- An import only a type checker runs (under `if TYPE_CHECKING:`) is refused like any
  other. A relative import in a service's `app` package resolves inside that package
  (its own module called `collector_off`), so it passes.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES = REPO_ROOT / "services"
HERD_COMMON = SERVICES / "common" / "herd_common"
MODULE = "herd_common.collector_off"
HELPER = HERD_COMMON / "collector_off.py"


def product_files() -> list[Path]:
    files: list[Path] = []
    for service in sorted(SERVICES.iterdir()):
        for part in ("app", "migrations"):
            root = service / part
            if root.is_dir():
                files.extend(root.rglob("*.py"))
    files.extend(HERD_COMMON.rglob("*.py"))
    return sorted(f for f in files if f != HELPER and "__pycache__" not in f.parts)


def package_of(path: Path) -> str | None:
    """The dotted package a herd_common file sits in, for resolving its relative
    imports; None for a file outside herd_common."""
    try:
        relative = path.relative_to(HERD_COMMON.parent)
    except ValueError:
        return None
    return ".".join(relative.parent.parts)


def _resolve(package: str | None, level: int, module: str | None) -> str | None:
    if level == 0:
        return module
    if package is None:
        return None
    parts = package.split(".")
    if level - 1 > len(parts) - 1:
        return None
    base = parts[: len(parts) - (level - 1)]
    return ".".join([*base, module] if module else base)


def _literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _argument(call: ast.Call, position: int, name: str) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((k.value for k in call.keywords if k.arg == name), None)


def _import_module_target(call: ast.Call, package: str | None) -> str | None:
    """The module a call of `import_module` names, or None when it is not a literal."""
    name = _literal(_argument(call, 0, "name"))
    if name is None or not name.startswith("."):
        return name
    anchor = _argument(call, 1, "package")
    if isinstance(anchor, ast.Name) and anchor.id == "__package__":
        base = package
    else:
        base = _literal(anchor)
    if base is None:
        return None
    try:
        return importlib.util.resolve_name(name, base)
    except ImportError:
        return None


def _dunder_import_names_it(call: ast.Call) -> bool:
    name = _literal(_argument(call, 0, "name"))
    names = _argument(call, 3, "fromlist")
    listed = names.elts if isinstance(names, ast.List | ast.Tuple) else []
    return name == MODULE or (
        name == "herd_common" and any(_literal(e) == "collector_off" for e in listed)
    )


def forbidden_imports(source: str, package: str | None = None) -> list[str]:
    """Every refused spelling in `source`, as `line N: <what>`. `package` is the
    dotted package the file sits in (only herd_common files have one here)."""
    nodes = list(ast.walk(ast.parse(source)))
    # The names this file gives the package and importlib's function.
    package_names, import_module_names = {"herd_common"}, {"import_module"}
    for node in nodes:
        if isinstance(node, ast.Import):
            package_names |= {a.asname for a in node.names if a.name == "herd_common" and a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib" and not node.level:
            import_module_names |= {
                a.asname for a in node.names if a.name == "import_module" and a.asname
            }
    found: list[str] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == MODULE:
                    found.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            base = _resolve(package, node.level, node.module)
            if base == MODULE:
                found.append(f"line {node.lineno}: from {base} import")
            elif base == "herd_common" and any(a.name == "collector_off" for a in node.names):
                found.append(f"line {node.lineno}: from herd_common import collector_off")
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name == "__import__" and _dunder_import_names_it(node):
                found.append(f"line {node.lineno}: __import__ of {MODULE}")
            elif name == "import_module" or (
                isinstance(node.func, ast.Name) and name in import_module_names
            ):
                if _import_module_target(node, package) == MODULE:
                    found.append(f"line {node.lineno}: import_module of {MODULE}")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "collector_off"
            and isinstance(node.value, ast.Name)
            and node.value.id in package_names
        ):
            found.append(f"line {node.lineno}: {node.value.id}.collector_off")
    return found


def test_no_product_file_imports_the_collector_switch():
    files = product_files()
    names = {f.relative_to(REPO_ROOT).as_posix() for f in files}
    for service in sorted(SERVICES.iterdir()):
        if (service / "app").is_dir():
            assert f"services/{service.name}/app/main.py" in names
        if (service / "migrations").is_dir():
            assert f"services/{service.name}/migrations/env.py" in names
    assert "services/common/herd_common/__init__.py" in names
    assert "services/common/herd_common/collector_off.py" not in names
    problems = []
    for path in files:
        for problem in forbidden_imports(path.read_text(), package_of(path)):
            problems.append(f"{path.relative_to(REPO_ROOT)}: {problem}")
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize(
    ("source", "package"),
    [
        ("import herd_common.collector_off\n", None),
        ("import herd_common.collector_off as switch\n", None),
        ("import os, herd_common.collector_off\n", None),
        ("from herd_common.collector_off import collector_off\n", None),
        ("from herd_common.collector_off import collector_off as off\n", None),
        ("from herd_common import collector_off\n", None),
        ("from herd_common import jetstream, collector_off as c\n", None),
        ("def f():\n    from herd_common.collector_off import collector_off\n", None),
        ("if True:\n    import herd_common.collector_off\n", None),
        ("try:\n    import herd_common.collector_off\nexcept ImportError:\n    pass\n", None),
        ("from .collector_off import collector_off\n", "herd_common"),
        ("from . import collector_off\n", "herd_common"),
        ("from ..collector_off import collector_off\n", "herd_common.sub"),
        ("from .. import collector_off\n", "herd_common.sub"),
        ("import importlib\nimportlib.import_module('herd_common.collector_off')\n", None),
        ("from importlib import import_module\nimport_module('herd_common.collector_off')\n", None),
        ("import importlib\nimportlib.import_module('.collector_off', 'herd_common')\n", None),
        (
            "import importlib\nimportlib.import_module('.collector_off', package='herd_common')\n",
            None,
        ),
        ("__import__('herd_common.collector_off')\n", None),
        ("import herd_common\nherd_common.collector_off.collector_off()\n", None),
        ("import herd_common as hc\nhc.collector_off.collector_off()\n", None),
        ("from herd_common.collector_off import *\n", None),
        (
            "from importlib import import_module as load\nload('herd_common.collector_off')\n",
            None,
        ),
        ("import importlib as il\nil.import_module(name='herd_common.collector_off')\n", None),
        (
            "import importlib\nimportlib.import_module('..collector_off', 'herd_common.sub')\n",
            None,
        ),
        (
            "import importlib\nimportlib.import_module('.collector_off', __package__)\n",
            "herd_common",
        ),
        ("import importlib\nimportlib.__import__('herd_common.collector_off')\n", None),
        ("__import__('herd_common', fromlist=['collector_off'])\n", None),
        ("__import__('herd_common', None, None, ('collector_off',))\n", None),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from herd_common.collector_off import collector_off\n",
            None,
        ),
        # A re-export, refused in the file that makes it.
        ("from herd_common.collector_off import collector_off as quiet\nONE = quiet\n", None),
    ],
)
def test_each_refused_spelling_is_found(source, package):
    assert len(forbidden_imports(source, package)) >= 1, source


@pytest.mark.parametrize(
    ("source", "package"),
    [
        ('"""Not herd_common.collector_off, only words about it."""\n', None),
        ("# import herd_common.collector_off\n", None),
        ("TEXT = 'herd_common.collector_off'\n", None),
        ("import herd_common.jetstream\n", None),
        ("from herd_common import jetstream\n", None),
        ("from herd_common.collector_offline import x\n", None),
        ("from herd_common import collector_offline\n", None),
        ("collector_off = None\n", None),
        ("from .collector_off import x\n", None),
        ("from .collector_off import x\n", "app"),
        ("from . import collector_off\n", "app.routers"),
        ("from .jetstream import x\n", "herd_common"),
        ("import importlib\nimportlib.import_module('herd_common.jetstream')\n", None),
        ("import importlib\nimportlib.import_module('.collector_off', 'app')\n", None),
        ("import other\nother.collector_off\n", None),
        ("import other as hc\nhc.collector_off\n", None),
        ("import herd_common as hc\nhc.jetstream\n", None),
        ("log.info('herd_common.collector_off')\n", None),
        ("import gc\ngc.disable()\n", None),
        ("self.collector_off = 1\n", None),
        ("import importlib\nimportlib.import_module('.collector_off', __package__)\n", None),
        ("import importlib\nimportlib.import_module('....collector_off', 'herd_common')\n", None),
        ("import importlib\nimportlib.import_module()\n", None),
        ("__import__('herd_common', fromlist=['jetstream'])\n", None),
        ("__import__('other', fromlist=['collector_off'])\n", None),
    ],
)
def test_an_honest_file_passes(source, package):
    assert forbidden_imports(source, package) == [], source


@pytest.mark.parametrize(
    "source",
    [
        "importlib.import_module('herd_common.' + name)\n",
        "importlib.import_module(f'herd_common.{name}')\n",
        "importlib.import_module(name)\n",
        "load = importlib.import_module\nload('herd_common.collector_off')\n",
        "importlib.import_module('.collector_off', herd_common.__name__)\n",
        "package = herd_common\npackage.collector_off\n",
        "from builtins import __import__ as load\nload('herd_common.collector_off')\n",
        "__import__('collector_off', globals(), None, ['collector_off'], 1)\n",
        "getattr(herd_common, 'collector_off')\n",
        "vars(herd_common)['collector_off']\n",
        "herd_common.__dict__['collector_off']\n",
        "operator.attrgetter('collector_off')(herd_common)\n",
        "pkgutil.resolve_name('herd_common.collector_off')\n",
        "sys.modules['herd_common.collector_off']\n",
        "exec('import herd_common.collector_off')\n",
        "from herd_common import *\ncollector_off.collector_off()\n",
        "runpy.run_module('herd_common.collector_off')\n",
    ],
)
def test_the_spellings_the_docstring_says_pass_do_pass(source):
    """The stated limits, pinned so the docstring stays exactly true."""
    assert forbidden_imports(source) == []


def test_package_of_names_the_herd_common_package_and_nothing_else():
    assert package_of(HERD_COMMON / "jetstream.py") == "herd_common"
    assert package_of(SERVICES / "auth" / "app" / "main.py") is None
