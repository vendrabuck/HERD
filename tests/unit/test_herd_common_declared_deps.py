"""Every third-party package `herd_common` imports is declared by herd-common (issue #1415).

`herd_common` is one package shared by eleven services. Each service image installs
only what its own `uv export --frozen --package herd-<svc>` names, and the uv
workspace shares one environment in tests, so a package that a `herd_common` module
imports but `services/common/pyproject.toml` does not declare is supplied by luck:
every service that happens to declare it. A service that then starts using that
module without the package passes every test and fails with `ModuleNotFoundError`
in its own image, and herd-common cannot be built or tested alone.

The invariant, in two halves:

1. Every distribution that any module under `services/common/herd_common/` imports
   is in herd-common's `dependencies` or in a RUNTIME extra (any extra but `dev`:
   the `dev` extra holds test tools, so a runtime import satisfied only by it is
   refused). `undeclared_imports` is the scan; the module, the line, and the missing
   distribution are named in each failure.
2. A service whose `app/` imports a module that needs an extra names that extra in
   its own `dependencies` (`herd-common[nats]`). `missing_service_extras` is the scan:
   a module needs an extra when it imports a distribution declared only in that
   extra, directly or through another `herd_common` module it imports.

What is read: the Python files and pyproject files as text, with `ast` and `tomllib`.
No stack, no network, nothing is imported.

How a name is mapped. An import's top-level name becomes a distribution by
`DISTRIBUTION_OF` when the two differ (`jwt` is `pyjwt`, `nats` is `nats-py`), and
otherwise by PEP 503 normalisation of the name itself (`pydantic_settings` is
`pydantic-settings`). A requirement's extras and markers are ignored for the match:
`sqlalchemy[asyncio]>=2.1.9` declares `sqlalchemy`. A name that is neither in the
table nor declared fails with a message that says to add a table entry if the
distribution has another name.

What is seen. Imports at module level AND inside functions and classes
(`import x.y`, `from x import y`, `import x as z`), and an import under
`if TYPE_CHECKING:`, which counts like any other (a type checker, or a hermetic
build, needs the package even though the interpreter does not). A call
`importlib.import_module("x")`, `import_module("x")`, or `__import__("x")` whose
first argument is a string literal counts as an import of `x`.

What is NOT seen, so it must be reviewed by hand:

- an import whose name is computed (`importlib.import_module(name)`, an f-string, a
  variable), or one done through `exec`, a plugin entry point, or a lazy-loading hook;
- a package imported only by a non-Python file;
- a package a module needs at RUN time without importing it. The one known case is
  `cryptography`, which PyJWT imports itself to verify an RSA or EC signature: it is
  pinned by `test_the_crypto_extra_brings_cryptography` and the symbol table
  `EXTRA_BY_SYMBOL`, not found by the scan;
- relative imports (`from . import x`) are ignored for the third-party half, and
  are not followed when working out which extras a module needs (`herd_common`
  imports its own modules by absolute name, and this scan follows those only);
- in the service half, only a service's `app/` tree is read (not its tests or
  scripts), only `from herd_common.<mod> import ...`, `import herd_common.<mod>`,
  and `from herd_common import <mod>` are seen, and a symbol-level extra
  (`EXTRA_BY_SYMBOL`) is seen only through `from herd_common.<mod> import <symbol>`,
  not through `<mod>.<symbol>(...)` after `from herd_common import <mod>`;
- the version floors: only the NAME of each distribution is compared, never its
  specifier.

The `config` service never imports `herd_common` (its own pyproject names no
`herd-common`), so the service half has nothing to say about it.

The tests below the real-tree ones feed both scans a synthetic tree in `tmp_path`:
an undeclared import fails, a declared one passes, an import satisfied only by an
extra passes, a function-level import is seen, a name that differs from its
distribution resolves, and the standard library, relative imports, and
`herd_common` itself are ignored.
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
COMMON_DIR = SERVICES_DIR / "common"
PACKAGE_NAME = "herd_common"
PACKAGE_DIR = COMMON_DIR / PACKAGE_NAME
COMMON_PYPROJECT = COMMON_DIR / "pyproject.toml"
COMMON_DISTRIBUTION = "herd-common"

# Extras whose requirements are test tools, not runtime: an import satisfied only by
# one of these is refused.
NON_RUNTIME_EXTRAS = frozenset({"dev"})

# Top-level import names that are NOT their distribution's PEP 503 name. A name that
# is missing here is looked up as its own normalised name (`pydantic_settings` to
# `pydantic-settings`), so only a real difference needs a line. Add a line when the
# guard says a distribution is undeclared and the distribution has another name.
DISTRIBUTION_OF = {
    # PyJWT installs the package `jwt`.
    "jwt": "pyjwt",
    # nats-py installs the package `nats`.
    "nats": "nats-py",
    # pydantic-settings installs `pydantic_settings`: normalisation alone resolves it;
    # the line is here so the first reader of the real-tree failure sees the pattern.
    "pydantic_settings": "pydantic-settings",
}

# A symbol whose use needs an extra although the importing module does not import the
# package that extra holds (a run-time need, which the import scan cannot see).
# (module, symbol) to the extra a service importing that symbol must name.
# `decode_id_token` verifies an RSA or EC ID token, which PyJWT does with
# `cryptography`; only auth's OIDC code calls it. `decode_access_token` is HMAC only
# and needs no extra.
EXTRA_BY_SYMBOL = {
    ("herd_common.jwt_codec", "decode_id_token"): "crypto",
}


class Import(NamedTuple):
    line: int
    module: str  # the dotted name as written ("sqlalchemy.ext.asyncio")
    names: tuple[str, ...] = ()  # the names after `from <module> import`


def _literal_import_name(node: ast.Call) -> str | None:
    func = node.func
    called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    if called not in {"import_module", "__import__"}:
        return None
    if not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        # A leading dot is a relative name; "" names nothing.
        if first.value and not first.value.startswith("."):
            return first.value
    return None


def imports_in(source: str) -> list[Import]:
    """Every absolute import in a module, wherever it sits (module level, function,
    class, `if TYPE_CHECKING:`), plus string-literal dynamic imports; relative
    imports are left out."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend(Import(node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append(
                    Import(node.lineno, node.module, tuple(alias.name for alias in node.names))
                )
        elif isinstance(node, ast.Call):
            name = _literal_import_name(node)
            if name is not None:
                found.append(Import(node.lineno, name))
    return sorted(found)


def third_party(imports: list[Import]) -> list[Import]:
    """The imports that name neither the standard library nor `herd_common`."""
    kept = []
    for item in imports:
        top = item.module.split(".")[0]
        if top in sys.stdlib_module_names or top == PACKAGE_NAME:
            continue
        kept.append(item)
    return kept


def distribution_of(module: str) -> str:
    top = module.split(".")[0]
    return canonicalize_name(DISTRIBUTION_OF.get(top, top))


def runtime_declarations(pyproject_text: str) -> dict[str, set[str]]:
    """Each declared distribution, normalised, to where it is declared:
    `dependencies`, or the name of a runtime extra."""
    project = tomllib.loads(pyproject_text)["project"]
    declared: dict[str, set[str]] = {}
    for text in project.get("dependencies", []):
        declared.setdefault(canonicalize_name(Requirement(text).name), set()).add("dependencies")
    for extra, texts in project.get("optional-dependencies", {}).items():
        if extra in NON_RUNTIME_EXTRAS:
            continue
        for text in texts:
            declared.setdefault(canonicalize_name(Requirement(text).name), set()).add(extra)
    return declared


def module_files(package_dir: Path) -> list[Path]:
    return sorted(package_dir.rglob("*.py"))


def module_name(package_dir: Path, path: Path) -> str:
    parts = list(path.relative_to(package_dir.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def undeclared_imports(package_dir: Path, pyproject: Path) -> list[str]:
    """One message per third-party import whose distribution herd-common's pyproject
    declares neither in `dependencies` nor in a runtime extra."""
    declared = runtime_declarations(pyproject.read_text())
    problems = []
    for path in module_files(package_dir):
        shown = path.relative_to(package_dir.parent)
        for item in third_party(imports_in(path.read_text())):
            distribution = distribution_of(item.module)
            if distribution not in declared:
                problems.append(
                    f"{shown}:{item.line}: imports {item.module!r}, but the distribution "
                    f"{distribution!r} is not declared in `dependencies` or a runtime extra "
                    f"of {pyproject} (declare it there; if it installs under another "
                    f"name, add the import name to DISTRIBUTION_OF)"
                )
    return problems


def _herd_common_targets(item: Import, known: set[str]) -> set[str]:
    """The `herd_common` modules an import names, restricted to modules that exist."""
    targets = set()
    if item.module == PACKAGE_NAME:
        targets.update(f"{PACKAGE_NAME}.{name}" for name in item.names)
    elif item.module.startswith(PACKAGE_NAME + "."):
        targets.add(item.module)
    return targets & known


def module_extras(package_dir: Path, pyproject: Path) -> dict[str, set[str]]:
    """For each `herd_common` module, the extras a user of it must name: the extras
    that hold a distribution the module (or a `herd_common` module it imports,
    followed to a fixed point) imports and `dependencies` does not."""
    declared = runtime_declarations(pyproject.read_text())
    files = {module_name(package_dir, path): path for path in module_files(package_dir)}
    known = set(files)
    direct: dict[str, set[str]] = {}
    edges: dict[str, set[str]] = {}
    for name, path in files.items():
        imports = imports_in(path.read_text())
        direct[name] = set()
        for item in third_party(imports):
            places = declared.get(distribution_of(item.module), set())
            if places and "dependencies" not in places:
                direct[name] |= places
        edges[name] = set()
        for item in imports:
            edges[name] |= _herd_common_targets(item, known)
    needed = {name: set(extras) for name, extras in direct.items()}
    changed = True
    while changed:
        changed = False
        for name, targets in edges.items():
            for target in targets:
                if not needed[target] <= needed[name]:
                    needed[name] |= needed[target]
                    changed = True
    return needed


def _service_extras_named(pyproject: Path) -> set[str]:
    project = tomllib.loads(pyproject.read_text())["project"]
    named = set()
    for text in project.get("dependencies", []):
        requirement = Requirement(text)
        if canonicalize_name(requirement.name) == COMMON_DISTRIBUTION:
            named |= set(requirement.extras)
    return named


def missing_service_extras(services_dir: Path, package_dir: Path, pyproject: Path) -> list[str]:
    """One message per import in a service's `app/` of a `herd_common` module (or
    symbol) that needs an extra the service's pyproject does not name."""
    needs = module_extras(package_dir, pyproject)
    known = set(needs)
    problems = []
    for service_pyproject in sorted(services_dir.glob("*/pyproject.toml")):
        service_dir = service_pyproject.parent
        if service_dir == package_dir.parent or not (service_dir / "app").is_dir():
            continue
        named = _service_extras_named(service_pyproject)
        service_shown = service_pyproject.relative_to(services_dir.parent)
        for path in sorted((service_dir / "app").rglob("*.py")):
            shown = path.relative_to(services_dir.parent)
            for item in imports_in(path.read_text()):
                wanted: dict[str, str] = {}
                for target in _herd_common_targets(item, known):
                    for extra in needs[target]:
                        wanted[extra] = target
                for (module, symbol), extra in EXTRA_BY_SYMBOL.items():
                    if item.module == module and symbol in item.names:
                        wanted[extra] = f"{module}.{symbol}"
                for extra, source in sorted(wanted.items()):
                    if extra not in named:
                        problems.append(
                            f"{shown}:{item.line}: imports {source}, which needs the "
                            f"{extra!r} extra, but {service_shown} "
                            f'does not depend on "{COMMON_DISTRIBUTION}[{extra}]"'
                        )
    return problems


# Real-tree tests.


def test_every_herd_common_import_is_declared():
    problems = undeclared_imports(PACKAGE_DIR, COMMON_PYPROJECT)
    assert not problems, "\n".join(problems)


def test_the_real_scan_sees_the_imports_the_issue_named():
    """The scan is not vacuous: it sees module-level, function-level, and
    dotted imports in the real tree."""
    seen = set()
    for path in module_files(PACKAGE_DIR):
        for item in third_party(imports_in(path.read_text())):
            seen.add(distribution_of(item.module))
    expected = {
        "alembic",  # inside functions in schema_init.py
        "anyio",
        "asyncpg",  # inside a function in outbox.py
        "fastapi",
        "httpx",
        "jsonschema",
        "nats-py",
        "pydantic",
        "pydantic-settings",
        "pyjwt",
        "sqlalchemy",
        "starlette",
    }
    assert expected <= seen, f"the scan no longer sees {sorted(expected - seen)}"
    assert len(module_files(PACKAGE_DIR)) > 30


def test_every_service_names_the_extras_of_the_herd_common_modules_it_imports():
    problems = missing_service_extras(SERVICES_DIR, PACKAGE_DIR, COMMON_PYPROJECT)
    assert not problems, "\n".join(problems)


def test_the_service_scan_finds_the_four_nats_services_and_auth():
    """The service half is not vacuous: with the extras taken off a service it would
    fail, because the scan reaches these services' imports."""
    needs = module_extras(PACKAGE_DIR, COMMON_PYPROJECT)
    assert needs["herd_common.jetstream"] == {"nats"}
    assert needs["herd_common.database"] == set()
    users = {}
    for extra in ("nats", "crypto"):
        users[extra] = set()
        for service_pyproject in sorted(SERVICES_DIR.glob("*/pyproject.toml")):
            if extra in _service_extras_named(service_pyproject):
                users[extra].add(service_pyproject.parent.name)
    assert users["nats"] == {"execution", "integration", "notifications", "reservations"}
    assert users["crypto"] == {"auth"}


def test_the_crypto_extra_brings_cryptography():
    """`decode_id_token` needs `cryptography` at run time without importing it; the
    `crypto` extra must reach it through `pyjwt[crypto]`."""
    project = tomllib.loads(COMMON_PYPROJECT.read_text())["project"]
    requirements = [Requirement(text) for text in project["optional-dependencies"]["crypto"]]
    assert any(
        canonicalize_name(r.name) == "pyjwt" and "crypto" in r.extras for r in requirements
    ), "the crypto extra must name pyjwt[crypto]"
    assert "cryptography" not in {  # it comes through PyJWT, with PyJWT's own range
        canonicalize_name(r.name) for r in requirements
    }


def test_the_dev_extra_is_not_a_runtime_declaration():
    declared = runtime_declarations(COMMON_PYPROJECT.read_text())
    assert "pytest" not in declared
    assert "pytest-asyncio" not in declared


# Synthetic-tree tests: each is the proof, in one direction, that the scan above fails
# or passes on exactly the input it should.


def _pyproject(*dependencies: str, extras: dict[str, list[str]] | None = None) -> str:
    body = "[project]\nname = 'herd-common'\nversion = '0'\n"
    body += "dependencies = [" + ", ".join(repr(d) for d in dependencies) + "]\n"
    if extras:
        body += "[project.optional-dependencies]\n"
        for name, texts in extras.items():
            body += f"{name} = [" + ", ".join(repr(t) for t in texts) + "]\n"
    return body


def _tree(tmp_path: Path, modules: dict[str, str], pyproject: str) -> tuple[Path, Path]:
    package = tmp_path / "services" / "common" / PACKAGE_NAME
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    for name, source in modules.items():
        target = package / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    path = tmp_path / "services" / "common" / "pyproject.toml"
    path.write_text(pyproject)
    return package, path


def test_an_undeclared_import_fails_and_names_module_line_and_distribution(tmp_path):
    package, pyproject = _tree(
        tmp_path, {"a.py": "import os\n\nimport httpx\n"}, _pyproject("fastapi>=1")
    )
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("herd_common/a.py:3: imports 'httpx'")
    assert "distribution 'httpx' is not declared" in problems[0]


def test_a_declared_import_passes(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {"a.py": "import httpx\nfrom fastapi import FastAPI\n"},
        _pyproject("httpx>=0.27", "fastapi"),
    )
    assert undeclared_imports(package, pyproject) == []


def test_an_import_satisfied_only_by_a_runtime_extra_passes(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {"js.py": "import nats\nfrom nats.js.api import StreamConfig\n"},
        _pyproject("fastapi", extras={"nats": ["nats-py>=2.6.0"]}),
    )
    assert undeclared_imports(package, pyproject) == []


def test_an_import_satisfied_only_by_the_dev_extra_fails(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {"a.py": "import pytest\n"},
        _pyproject("fastapi", extras={"dev": ["pytest>=8"]}),
    )
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and "distribution 'pytest' is not declared" in problems[0]


def test_a_function_level_import_is_seen(tmp_path):
    source = (
        "def relay():\n"
        "    import asyncpg\n"
        "\n"
        "class K:\n"
        "    def m(self):\n"
        "        from alembic.config import Config\n"
    )
    package, pyproject = _tree(tmp_path, {"a.py": source}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert [p.split(" imports ")[0] for p in problems] == [
        "herd_common/a.py:2:",
        "herd_common/a.py:6:",
    ]
    assert "distribution 'asyncpg'" in problems[0] and "distribution 'alembic'" in problems[1]


def test_a_name_that_differs_from_its_distribution_resolves(tmp_path):
    modules = {"a.py": "import jwt\nimport jwt.warnings\nimport nats\nimport pydantic_settings\n"}
    package, pyproject = _tree(
        tmp_path, modules, _pyproject("pyjwt>=2", "pydantic-settings", extras={"nats": ["nats-py"]})
    )
    assert undeclared_imports(package, pyproject) == []
    package, pyproject = _tree(tmp_path / "bare", modules, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert sorted(p.split("distribution ")[1].split(" is")[0] for p in problems) == [
        "'nats-py'",
        "'pydantic-settings'",
        "'pyjwt'",
        "'pyjwt'",
    ]


def test_a_requirement_with_extras_and_a_marker_declares_its_distribution(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {"a.py": "import sqlalchemy\n"},
        _pyproject("SQLAlchemy[asyncio]>=2.1.9 ; python_version >= '3.12'"),
    )
    assert undeclared_imports(package, pyproject) == []


def test_the_standard_library_relative_imports_and_herd_common_are_ignored(tmp_path):
    source = (
        "import os, sys\n"
        "import importlib.metadata\n"
        "from collections.abc import Mapping\n"
        "from . import sibling\n"
        "from .sibling import thing\n"
        "from herd_common import other\n"
        "import herd_common.other\n"
    )
    package, pyproject = _tree(
        tmp_path, {"a.py": source, "sibling.py": "", "other.py": ""}, _pyproject()
    )
    assert undeclared_imports(package, pyproject) == []


def test_an_import_under_type_checking_counts(tmp_path):
    source = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import httpx\n"
    package, pyproject = _tree(tmp_path, {"a.py": source}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and problems[0].startswith("herd_common/a.py:4: imports 'httpx'")


def test_a_string_literal_dynamic_import_counts_and_a_computed_one_is_not_seen(tmp_path):
    source = (
        "import importlib\n"
        "importlib.import_module('httpx')\n"
        "importlib.import_module(name)\n"
        "importlib.import_module('.sibling', 'herd_common')\n"
        "__import__('asyncpg.pool')\n"
        "importlib.import_module(f'x{name}')\n"
    )
    package, pyproject = _tree(tmp_path, {"a.py": source}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert [p.split(" imports ")[0] for p in problems] == [
        "herd_common/a.py:2:",
        "herd_common/a.py:5:",
    ]


def test_a_module_in_a_subpackage_is_scanned(tmp_path):
    package, pyproject = _tree(tmp_path, {"sub/deep.py": "import httpx\n"}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and problems[0].startswith("herd_common/sub/deep.py:1:")


def _service(tmp_path: Path, name: str, *dependencies: str, app: dict[str, str]) -> None:
    root = tmp_path / "services" / name
    (root / "app").mkdir(parents=True)
    for file, source in app.items():
        (root / "app" / file).write_text(source)
    (root / "pyproject.toml").write_text(_pyproject(*dependencies))


def _extras_tree(tmp_path: Path):
    package, pyproject = _tree(
        tmp_path,
        {
            "js.py": "import nats\n",
            "wrapper.py": "from herd_common import js\n",
            "deep.py": "from herd_common.wrapper import x\n",
            "plain.py": "import httpx\n",
            "jwt_codec.py": "import jwt\n",
        },
        _pyproject("httpx", "pyjwt", extras={"nats": ["nats-py"], "crypto": ["pyjwt[crypto]"]}),
    )
    return package, pyproject


def test_a_service_importing_a_module_behind_an_extra_must_name_it(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(tmp_path, "good", "herd-common[nats]", app={"m.py": "from herd_common.js import x\n"})
    _service(
        tmp_path, "bad", "herd-common", app={"m.py": "import os\n\nfrom herd_common.js import x\n"}
    )
    problems = missing_service_extras(tmp_path / "services", package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/bad/app/m.py:3: imports herd_common.js")
    assert "'nats' extra" in problems[0] and 'herd-common[nats]"' in problems[0]


def test_the_extra_is_followed_through_other_herd_common_modules(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    assert module_extras(package, pyproject)["herd_common.deep"] == {"nats"}
    _service(tmp_path, "viadeep", "herd-common", app={"m.py": "import herd_common.deep\n"})
    _service(tmp_path, "viapkg", "herd-common", app={"m.py": "from herd_common import wrapper\n"})
    problems = missing_service_extras(tmp_path / "services", package, pyproject)
    assert sorted(p.split(":")[0] for p in problems) == [
        "services/viadeep/app/m.py",
        "services/viapkg/app/m.py",
    ]


def test_a_service_importing_only_base_modules_needs_no_extra(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(tmp_path, "s", "herd-common", app={"m.py": "from herd_common.plain import y\n"})
    assert missing_service_extras(tmp_path / "services", package, pyproject) == []


def test_the_symbol_table_requires_the_crypto_extra_for_decode_id_token_only(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(
        tmp_path,
        "oidc",
        "herd-common",
        app={"m.py": "from herd_common.jwt_codec import decode_id_token\n"},
    )
    _service(
        tmp_path,
        "hmac",
        "herd-common",
        app={"m.py": "from herd_common.jwt_codec import decode_access_token\n"},
    )
    _service(
        tmp_path,
        "named",
        "herd-common[crypto]",
        app={"m.py": "from herd_common.jwt_codec import decode_id_token\n"},
    )
    problems = missing_service_extras(tmp_path / "services", package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith(
        "services/oidc/app/m.py:1: imports herd_common.jwt_codec.decode_id_token"
    )
    assert "'crypto' extra" in problems[0]


def test_a_service_without_an_app_tree_and_the_common_package_are_skipped(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    (tmp_path / "services" / "noapp").mkdir()
    (tmp_path / "services" / "noapp" / "pyproject.toml").write_text(_pyproject())
    assert missing_service_extras(tmp_path / "services", package, pyproject) == []
