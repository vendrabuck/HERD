"""Every third-party package `herd_common` or a service imports is declared (#1415, #1806).

`herd_common` is one package shared by eleven services. Each service image installs
only what its own `uv export --frozen --package herd-<svc>` names, and the uv
workspace shares one environment in tests, so a package that a `herd_common` module
imports but `services/common/pyproject.toml` does not declare is supplied by luck:
every service that happens to declare it. A service that then starts using that
module without the package passes every test and fails with `ModuleNotFoundError`
in its own image, and herd-common cannot be built or tested alone. The same holds
for a service's own code: a package its tree imports that arrives only because a
declared dependency depends on it (`starlette` through FastAPI) is supplied by luck.

The invariant, in three parts:

1. Every distribution that any module under `services/common/herd_common/` imports
   is in herd-common's `dependencies` or in a RUNTIME extra (any extra but `dev`:
   the `dev` extra holds test tools, so a runtime import satisfied only by it is
   refused). `undeclared_imports` is the scan; the module, the line, and the missing
   distribution are named in each failure.
2. A service whose `app/` or `migrations/` tree (the two trees its image copies, next
   to `herd_common`) imports a `herd_common` module that needs an extra names that
   extra in its own `dependencies` (`herd-common[nats]`). `missing_service_extras`
   is the scan. A module needs an extra when it imports a distribution declared only
   in extras, directly or through another `herd_common` module it imports. When one
   distribution sits in several extras, naming any one of them satisfies the need
   (the failure message names all of them).
3. Every distribution that any module in a service's `app/` or `migrations/` tree
   imports is declared for that service (issue #1806). `undeclared_service_imports`
   is the scan; the file, the line, and the missing distribution are named in each
   failure. Declared for a service, by choice, means what its image installs by
   declaration (`service_declarations`): a name in the service's own `dependencies`;
   and, only when those name `herd-common`, a name in herd-common's `dependencies`
   or in a herd-common runtime extra the service names (`herd-common[nats]` brings
   `nats-py`). So a distribution supplied only through herd-common counts for a
   service that depends on herd-common, and never for one that does not (`config`).
   None of the service's own extras count, `dev` or any other (the image's export
   names no extra), and nothing a declared distribution brings by depending on it
   counts. Ignored, as the service's own code: the top-level names `FIRST_PARTY`
   (`app` and `migrations`, the two trees the image holds), relative imports, the
   standard library, `herd_common` (parts 1 and 2 judge it), and, in a file
   `SCRIPT_SIBLING_IMPORTS` lists, the names it lists (execution's sandbox runner
   puts its own directory on `sys.path` and imports `_rlimits` from beside it; a
   test checks each entry's file still imports a module that sits beside it).

What is read: the Python files and pyproject files as text, with `ast` and `tomllib`.
No stack, no network, nothing is imported. Extra names are compared after PEP 503
normalisation on both sides, so `herd-common[NATS]` names the extra `nats`.

How a name is mapped. An import's top-level name becomes a distribution by
`DISTRIBUTION_OF` when the two differ (`jwt` is `pyjwt`, `nats` is `nats-py`), and
otherwise by PEP 503 normalisation of the name itself (`pydantic_settings` is
`pydantic-settings`). Only the top-level name is used, so a namespace package such
as `google.protobuf` is looked up as `google` and cannot be told from
`google.cloud.x`. A requirement's own extras and markers are ignored for the match:
`sqlalchemy[asyncio]>=2.1.9` declares `sqlalchemy`, and a requirement with an
environment marker counts as declared on every platform. A name that is neither in
the table nor declared fails with a message that says to add a table entry if the
distribution has another name.

What is seen. Imports at module level AND inside functions and classes
(`import x.y`, `from x import y`, `import x as z`), including one inside
`try: ... except ImportError:` (an optional import must still be declared), and one
under `if TYPE_CHECKING:`, which counts like any other (a type checker, or a
hermetic build, needs the package even though the interpreter does not). Any call
whose function is named `import_module` or `__import__`, bare (`import_module("x")`)
or as an attribute of anything (`importlib.import_module("x")`), whose first
positional argument is a non-empty string literal that does not start with a dot,
counts as an import of `x`. The match is on the name alone, so an unrelated method
of that name counts too (`loader.import_module("x")` is read as an import of `x`, an
over-read).

How part 2 follows a `herd_common` import. `import herd_common`,
`import herd_common.<mod>`, `from herd_common import <mod>`,
`from herd_common.<pkg> import <mod>`, and `from herd_common.<mod> import <name>` each
charge the modules they name, and every ancestor package's `__init__.py` (a package
runs its `__init__` when anything under it is imported). A `herd_common` module
that imports a symbol of `EXTRA_BY_SYMBOL` carries that symbol's need to everything
that imports the module, whether or not the importer calls it (an
over-approximation, by design).

What is NOT seen, so it must be reviewed by hand:

- an import whose name is computed (`importlib.import_module(name)`, an f-string, a
  variable), one passed by keyword (`import_module(name="x")`), one made through an
  alias (`from importlib import import_module as im` then `im("x")`), one reached
  through `getattr(importlib, "import_module")("x")`, `pkgutil.resolve_name("x.y")`,
  `exec`, a plugin entry point, or a lazy-loading hook;
- a package imported only by a non-Python file, or only by a `.pyi` stub (only
  `*.py` is read);
- a package a module needs at RUN time without importing it, or only through a
  requirement's own extra. Two known cases, each pinned by its own test instead:
  `cryptography`, which PyJWT imports itself to verify an RSA or EC signature
  (`test_the_crypto_extra_brings_cryptography` and the symbol table
  `EXTRA_BY_SYMBOL`), and `greenlet`, which `sqlalchemy.ext.asyncio` needs through
  `sqlalchemy[asyncio]` (`test_sqlalchemy_keeps_its_asyncio_extra`);
- `NON_RUNTIME_EXTRAS` is a fixed list holding `dev`: renaming the test-tools extra
  would make its tools count as declarations until the list is edited;
- relative imports (`from . import x`) are ignored for parts 1 and 3, and are not
  followed when working out which extras a module needs (`herd_common` imports its
  own modules by absolute name, and this scan follows those only);
- in parts 2 and 3, only a service's `app/` and `migrations/` trees are read (what
  its image copies), not its tests or scripts; in part 2 a symbol-level extra
  (`EXTRA_BY_SYMBOL`) is seen only through `from herd_common.<mod> import <symbol>`,
  not through `<mod>.<symbol>(...)` after `from herd_common import <mod>`;
- in part 3, a third-party distribution whose top-level import name is `app` or
  `migrations` would be taken for the service's own code;
- the version floors: only the NAME of each distribution is compared, never its
  specifier.

The `config` service's `app/` imports nothing from `herd_common` (its pyproject
names no `herd-common`), so part 2 has nothing to say about it and part 3 counts
only its own `dependencies`; its tests do import `herd_common` (for example
`services/config/tests/test_auth_rules.py`), which this guard does not read.

The tests below the real-tree ones feed the scans a synthetic tree in `tmp_path`:
an undeclared import fails, a declared one passes, an import satisfied only by an
extra passes, a function-level import is seen, a name that differs from its
distribution resolves, and the standard library, relative imports, and
`herd_common` itself are ignored; part 2 has its own pass and fail cases for each
way a service can reach a module behind an extra, and part 3 for each source a
declaration can come from (the service, herd-common, a herd-common extra the
service names) and each it cannot (an unnamed or `dev` extra of herd-common, the
service's own extras, a dependency's dependency), the trees it reads and skips, and
the script-sibling excuse. One test pins the blind spots a tree can show (a keyword,
aliased, or `getattr` dynamic import, `pkgutil.resolve_name`, a `.pyi` stub, a
renamed `dev` extra, a namespace package, a requirement's own extras), so the
docstring cannot drift from the code on those; another pins the name-only over-read
of `loader.import_module("x")`.
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
COMMON_DIR = SERVICES_DIR / "common"
PACKAGE_NAME = "herd_common"
PACKAGE_DIR = COMMON_DIR / PACKAGE_NAME
COMMON_PYPROJECT = COMMON_DIR / "pyproject.toml"
COMMON_DISTRIBUTION = "herd-common"

# The trees of a service that its Dockerfile copies into the image beside herd_common
# (`COPY services/<svc>/app/ app/` and `COPY services/<svc>/migrations/ migrations/`;
# config copies only app/ and imports no herd_common).
SERVICE_TREES = ("app", "migrations")

# Extras whose requirements are test tools, not runtime: an import satisfied only by
# one of these is refused. Compared after PEP 503 normalisation.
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
    # google-re2 installs the package `re2`.
    "re2": "google-re2",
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

# Top-level names a service's image holds itself (`/app/app` and `/app/migrations`):
# an import of one of these is the service's own code, never a distribution. Derived
# from the trees the scan reads, so it cannot excuse a name the image does not hold.
FIRST_PARTY = frozenset(SERVICE_TREES)

# Files that run as a script with their own directory on `sys.path`, so they import a
# module beside them by its bare name. The path, relative to the repo root, to the
# names it imports that way. `test_each_script_sibling_import_is_a_module_beside_it`
# fails on an entry whose file or sibling module is gone.
SCRIPT_SIBLING_IMPORTS = {
    # The driver sandbox child: `driver_sandbox` runs it as `python -I -B <path>`, and
    # it inserts its own directory at the front of `sys.path` before `import _rlimits`.
    "services/execution/app/services/_runner.py": frozenset({"_rlimits"}),
}


class Import(NamedTuple):
    line: int
    module: str  # the dotted name as written ("sqlalchemy.ext.asyncio")
    names: tuple[str, ...] = ()  # the names after `from <module> import`


class Declared(NamedTuple):
    base: bool  # listed in `dependencies`
    extras: frozenset[str]  # the runtime extras that list it, normalised


# One need: the extras any ONE of which satisfies it (one distribution can sit in
# several extras). A module's needs are a set of these, one per distribution that
# sits behind extras only.
Need = frozenset[str]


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
    class, `if TYPE_CHECKING:`, `try:`), plus string-literal dynamic imports;
    relative imports are left out."""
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


def runtime_declarations(pyproject_text: str) -> dict[str, Declared]:
    """Each declared distribution, normalised, to whether `dependencies` lists it and
    which runtime extras do (extra names normalised, `NON_RUNTIME_EXTRAS` left out)."""
    project = tomllib.loads(pyproject_text)["project"]
    base: set[str] = set()
    extras: dict[str, set[str]] = {}
    for text in project.get("dependencies", []):
        base.add(canonicalize_name(Requirement(text).name))
    for extra, texts in project.get("optional-dependencies", {}).items():
        if canonicalize_name(extra) in NON_RUNTIME_EXTRAS:
            continue
        for text in texts:
            extras.setdefault(canonicalize_name(Requirement(text).name), set()).add(
                canonicalize_name(extra)
            )
    return {
        name: Declared(name in base, frozenset(extras.get(name, ())))
        for name in sorted(base | set(extras))
    }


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


def _ancestors(name: str) -> set[str]:
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts))}


def _herd_common_targets(item: Import, known: set[str]) -> set[str]:
    """The `herd_common` modules an import charges, restricted to modules that exist:
    the module it names and each name it takes from it that is itself a module. The
    ancestor packages (whose `__init__.py` runs) are charged through each module's own
    edges in `module_needs`."""
    if item.module.split(".")[0] != PACKAGE_NAME:
        return set()
    candidates = {item.module} | {f"{item.module}.{name}" for name in item.names}
    charged = set()
    for candidate in candidates:
        charged |= {candidate} & known
    return charged


def _symbol_needs(item: Import) -> dict[Need, str]:
    """The needs of `EXTRA_BY_SYMBOL` an import takes, each with the symbol that
    carries it."""
    found = {}
    for (module, symbol), extra in EXTRA_BY_SYMBOL.items():
        if item.module == module and symbol in item.names:
            found[frozenset({canonicalize_name(extra)})] = f"{module}.{symbol}"
    return found


def module_needs(package_dir: Path, pyproject: Path) -> dict[str, set[Need]]:
    """For each `herd_common` module, what a user of it must name: for each
    distribution the module (or a `herd_common` module it imports, or an ancestor
    package of it, followed to a fixed point) imports that `dependencies` does not
    list, the set of extras that list it, any one of which suffices; and the needs of
    any `EXTRA_BY_SYMBOL` symbol it imports."""
    declared = runtime_declarations(pyproject.read_text())
    files = {module_name(package_dir, path): path for path in module_files(package_dir)}
    known = set(files)
    needed: dict[str, set[Need]] = {}
    edges: dict[str, set[str]] = {}
    for name, path in files.items():
        imports = imports_in(path.read_text())
        needed[name] = set()
        for item in third_party(imports):
            place = declared.get(distribution_of(item.module))
            if place is not None and not place.base and place.extras:
                needed[name].add(place.extras)
        edges[name] = _ancestors(name) & known
        for item in imports:
            needed[name] |= set(_symbol_needs(item))
            edges[name] |= _herd_common_targets(item, known) - {name}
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
            named |= {canonicalize_name(extra) for extra in requirement.extras}
    return named


def _need_text(need: Need) -> tuple[str, str]:
    alternatives = sorted(need)
    if len(alternatives) == 1:
        return (
            f"the {alternatives[0]!r} extra",
            f'"{COMMON_DISTRIBUTION}[{alternatives[0]}]"',
        )
    return (
        "one of the extras " + " or ".join(repr(a) for a in alternatives),
        " or ".join(f'"{COMMON_DISTRIBUTION}[{a}]"' for a in alternatives),
    )


def missing_service_extras(services_dir: Path, package_dir: Path, pyproject: Path) -> list[str]:
    """One message per import, in a service's `app/` or `migrations/`, of a
    `herd_common` module (or symbol) with a need the service's pyproject satisfies
    with none of the need's extras."""
    needs = module_needs(package_dir, pyproject)
    known = set(needs)
    problems = []
    for service_pyproject in sorted(services_dir.glob("*/pyproject.toml")):
        service_dir = service_pyproject.parent
        if service_dir == package_dir.parent:
            continue
        named = _service_extras_named(service_pyproject)
        service_shown = service_pyproject.relative_to(services_dir.parent)
        for tree in SERVICE_TREES:
            for path in sorted((service_dir / tree).rglob("*.py")):
                shown = path.relative_to(services_dir.parent)
                for item in imports_in(path.read_text()):
                    wanted: dict[Need, str] = {}
                    for target in sorted(_herd_common_targets(item, known)):
                        for need in needs[target]:
                            wanted.setdefault(need, target)
                    for need, source in _symbol_needs(item).items():
                        wanted.setdefault(need, source)
                    for need, source in sorted(wanted.items(), key=lambda pair: sorted(pair[0])):
                        if not need & named:
                            what, fix = _need_text(need)
                            problems.append(
                                f"{shown}:{item.line}: imports {source}, which needs {what}, "
                                f"but {service_shown} does not depend on {fix}"
                            )
    return problems


def service_declarations(service_pyproject: Path, common_pyproject: Path) -> set[str]:
    """The distributions, normalised, a service's image installs by declaration: its
    own `dependencies` (none of its extras: the image's `uv export` names no extra),
    and, when those name `herd-common`, herd-common's `dependencies` and every
    distribution of a herd-common runtime extra the service names."""
    project = tomllib.loads(service_pyproject.read_text())["project"]
    own = {canonicalize_name(Requirement(text).name) for text in project.get("dependencies", [])}
    if COMMON_DISTRIBUTION not in own:
        return own
    named = _service_extras_named(service_pyproject)
    common = runtime_declarations(common_pyproject.read_text())
    return own | {name for name, place in common.items() if place.base or place.extras & named}


def undeclared_service_imports(services_dir: Path, common_pyproject: Path) -> list[str]:
    """One message per third-party import, in a service's `app/` or `migrations/`,
    whose distribution `service_declarations` does not hold."""
    problems = []
    for service_pyproject in sorted(services_dir.glob("*/pyproject.toml")):
        service_dir = service_pyproject.parent
        if service_dir == common_pyproject.parent:
            continue
        declared = service_declarations(service_pyproject, common_pyproject)
        service_shown = service_pyproject.relative_to(services_dir.parent)
        if COMMON_DISTRIBUTION in declared:
            where = f"{service_shown} or herd-common (its dependencies, or an extra it names)"
        else:
            where = f"{service_shown}, which does not depend on herd-common"
        for tree in SERVICE_TREES:
            for path in sorted((service_dir / tree).rglob("*.py")):
                shown = path.relative_to(services_dir.parent)
                siblings = SCRIPT_SIBLING_IMPORTS.get(shown.as_posix(), frozenset())
                for item in third_party(imports_in(path.read_text())):
                    top = item.module.split(".")[0]
                    if top in FIRST_PARTY or top in siblings:
                        continue
                    distribution = distribution_of(item.module)
                    if distribution not in declared:
                        problems.append(
                            f"{shown}:{item.line}: imports {item.module!r}, but the "
                            f"distribution {distribution!r} is not declared by {where} "
                            f"(add it to the service's `dependencies`; if it installs under "
                            f"another name, add the import name to DISTRIBUTION_OF)"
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


def test_the_real_module_needs_are_the_nats_extra_and_nothing_else():
    """What the real tree's modules need: jetstream the `nats` extra, the database
    helper nothing."""
    needs = module_needs(PACKAGE_DIR, COMMON_PYPROJECT)
    assert needs["herd_common.jetstream"] == {frozenset({"nats"})}
    assert needs["herd_common.database"] == set()
    assert {name for name, found in needs.items() if found} == {"herd_common.jetstream"}


def test_the_services_name_exactly_the_extras_the_issue_expects():
    """Which services name which extra; the service scan's result is judged by the
    test above and its reach by the one below."""
    users = {}
    for extra in ("nats", "crypto"):
        users[extra] = {
            pyproject.parent.name
            for pyproject in sorted(SERVICES_DIR.glob("*/pyproject.toml"))
            if extra in _service_extras_named(pyproject)
        }
    assert users["nats"] == {
        "execution",
        "integration",
        "inventory",
        "notifications",
        "reservations",
    }
    assert users["crypto"] == {"auth"}


def test_the_real_service_scan_reaches_every_extra_user(monkeypatch):
    """The service half is not vacuous: with no service naming any extra, the scan
    flags exactly the six services that need one (inventory since its outbox relay,
    issue #1945)."""
    monkeypatch.setattr(sys.modules[__name__], "_service_extras_named", lambda pyproject: set())
    problems = missing_service_extras(SERVICES_DIR, PACKAGE_DIR, COMMON_PYPROJECT)
    assert {problem.split("/")[1] for problem in problems} == {
        "auth",
        "execution",
        "integration",
        "inventory",
        "notifications",
        "reservations",
    }
    assert any("'crypto' extra" in problem for problem in problems)
    assert any("'nats' extra" in problem for problem in problems)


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


def test_sqlalchemy_keeps_its_asyncio_extra():
    """`sqlalchemy.ext.asyncio` needs `greenlet`, which only the `asyncio` extra of
    SQLAlchemy brings; the import scan ignores a requirement's extras."""
    project = tomllib.loads(COMMON_PYPROJECT.read_text())["project"]
    reqs = [Requirement(t) for t in project["dependencies"]]
    assert any(canonicalize_name(r.name) == "sqlalchemy" and "asyncio" in r.extras for r in reqs)


def test_the_dev_extra_is_not_a_runtime_declaration():
    declared = runtime_declarations(COMMON_PYPROJECT.read_text())
    assert "pytest" not in declared
    assert "pytest-asyncio" not in declared


def test_every_service_import_is_declared():
    problems = undeclared_service_imports(SERVICES_DIR, COMMON_PYPROJECT)
    assert not problems, "\n".join(problems)


def test_the_real_service_import_scan_reaches_every_service(monkeypatch):
    """The service import half is not vacuous: with nothing declared anywhere, every
    service's tree is flagged, including each import issue #1806 named, and no
    first-party or script-sibling name is."""
    monkeypatch.setattr(sys.modules[__name__], "service_declarations", lambda *paths: set())
    problems = undeclared_service_imports(SERVICES_DIR, COMMON_PYPROJECT)
    services = {
        pyproject.parent.name
        for pyproject in SERVICES_DIR.glob("*/pyproject.toml")
        if pyproject.parent != COMMON_DIR
    }
    assert len(services) == 12
    assert {problem.split("/")[1] for problem in problems} == services
    seen = {(p.split("/")[1], p.split("distribution ")[1].split(" is")[0]) for p in problems}
    for expected in [
        ("config", "'pydantic'"),
        ("config", "'starlette'"),
        ("config", "'anyio'"),
        ("inventory", "'certifi'"),
        ("inventory", "'urllib3'"),
    ]:
        assert expected in seen
    assert not {name for _, name in seen} & {"'app'", "'migrations'", "'-rlimits'"}
    assert any("/migrations/" in problem for problem in problems)


ISSUE_1806_DECLARATIONS = [
    ("config", "pydantic", "services/config/app/main.py:"),
    ("config", "starlette", "services/config/app/validation_errors.py:"),
    ("config", "anyio", "services/config/app/validation_errors.py:"),
    ("inventory", "certifi", "services/inventory/app/storage.py:"),
    ("inventory", "urllib3", "services/inventory/app/storage.py:"),
]


@pytest.mark.parametrize(("service", "distribution", "where"), ISSUE_1806_DECLARATIONS)
def test_dropping_a_declaration_issue_1806_added_fails(monkeypatch, service, distribution, where):
    """Each declaration #1806 added is load-bearing: without it the scan names the
    service's file and line and the distribution."""
    real = service_declarations

    def without(service_pyproject: Path, common_pyproject: Path) -> set[str]:
        declared = real(service_pyproject, common_pyproject)
        if service_pyproject.parent.name == service:
            assert distribution in declared
            declared = declared - {distribution}
        return declared

    monkeypatch.setattr(sys.modules[__name__], "service_declarations", without)
    problems = undeclared_service_imports(SERVICES_DIR, COMMON_PYPROJECT)
    assert problems
    assert all(f"distribution {distribution!r} is not declared" in p for p in problems)
    assert any(p.startswith(where) for p in problems)
    assert all(p.startswith(f"services/{service}/app/") for p in problems)


def stale_script_sibling_entries(table: dict[str, frozenset[str]], root: Path) -> list[str]:
    """One message per entry of a `SCRIPT_SIBLING_IMPORTS`-shaped table, read against
    `root`, whose file is gone, whose file no longer imports a listed name, or whose
    listed name has no `<name>.py` beside the file."""
    problems = []
    for relative, names in sorted(table.items()):
        path = root / relative
        if not path.is_file():
            problems.append(f"{relative} is not a file")
            continue
        imported = {item.module.split(".")[0] for item in imports_in(path.read_text())}
        for name in sorted(names):
            if name not in imported:
                problems.append(f"{relative} no longer imports {name}")
            if not (path.parent / f"{name}.py").is_file():
                problems.append(f"{name}.py is not beside {relative}")
    return problems


def test_each_script_sibling_import_is_a_module_beside_it():
    """An entry of `SCRIPT_SIBLING_IMPORTS` names a file that exists and imports each
    listed name, and each name is a module beside that file, so a stale entry cannot
    excuse a third-party import."""
    assert SCRIPT_SIBLING_IMPORTS
    assert stale_script_sibling_entries(SCRIPT_SIBLING_IMPORTS, REPO_ROOT) == []


def test_a_stale_script_sibling_entry_is_named(tmp_path):
    """Each way an entry goes stale is reported, and a current entry is not."""
    run = tmp_path / "svc" / "app"
    run.mkdir(parents=True)
    (run / "current.py").write_text("import _helper\n")
    (run / "_helper.py").write_text("")
    (run / "no_sibling.py").write_text("import _gone\n")
    (run / "no_import.py").write_text("import os\n")
    table = {
        "svc/app/current.py": frozenset({"_helper"}),
        "svc/app/no_sibling.py": frozenset({"_gone"}),
        "svc/app/no_import.py": frozenset({"_helper"}),
        "svc/app/missing.py": frozenset({"_helper"}),
    }
    assert stale_script_sibling_entries(table, tmp_path) == [
        "svc/app/missing.py is not a file",
        "svc/app/no_import.py no longer imports _helper",
        "_gone.py is not beside svc/app/no_sibling.py",
    ]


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


def test_an_optional_import_in_try_except_importerror_still_must_be_declared(tmp_path):
    source = "try:\n    import httpx\nexcept ImportError:\n    httpx = None\n"
    package, pyproject = _tree(tmp_path, {"a.py": source}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and problems[0].startswith("herd_common/a.py:2: imports 'httpx'")
    package, pyproject = _tree(tmp_path / "ok", {"a.py": source}, _pyproject("httpx"))
    assert undeclared_imports(package, pyproject) == []


def test_a_string_literal_dynamic_import_counts_and_a_computed_one_is_not_seen(tmp_path):
    source = (
        "import importlib\n"
        "importlib.import_module('httpx')\n"
        "importlib.import_module(name)\n"
        "importlib.import_module('.sibling', 'herd_common')\n"
        "__import__('asyncpg.pool')\n"
        "importlib.import_module(f'x{name}')\n"
        # A stated over-read: the match is on the called name alone, so any object's
        # method named `import_module` counts.
        "loader.import_module('yaml')\n"
    )
    package, pyproject = _tree(tmp_path, {"a.py": source}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert [p.split(" imports ")[0] for p in problems] == [
        "herd_common/a.py:2:",
        "herd_common/a.py:5:",
        "herd_common/a.py:7:",
    ]
    assert problems[2].startswith("herd_common/a.py:7: imports 'yaml'")


def test_a_module_in_a_subpackage_is_scanned(tmp_path):
    package, pyproject = _tree(tmp_path, {"sub/deep.py": "import httpx\n"}, _pyproject("fastapi"))
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and problems[0].startswith("herd_common/sub/deep.py:1:")


def test_the_blind_spots_the_docstring_lists_are_real(tmp_path):
    """Each limit the docstring names, shown by a tree the scan accepts although a
    package is undeclared (so a scanner that gains the ability fails here and the
    docstring is edited with it)."""
    blind = {
        "keyword.py": "import importlib\nimportlib.import_module(name='httpx')\n",
        "getattr.py": "import importlib\ngetattr(importlib, 'import_module')('httpx')\n",
        "alias.py": "from importlib import import_module as im\nim('httpx')\n",
        "resolve.py": "import pkgutil\npkgutil.resolve_name('httpx.Client')\n",
        "stub.pyi": "import httpx\n",
    }
    package, pyproject = _tree(tmp_path, blind, _pyproject("fastapi"))
    assert undeclared_imports(package, pyproject) == []
    # A renamed test-tools extra counts as a declaration: the list is fixed.
    package, pyproject = _tree(
        tmp_path / "renamed",
        {"a.py": "import pytest\n"},
        _pyproject("fastapi", extras={"test": ["pytest"]}),
    )
    assert undeclared_imports(package, pyproject) == []
    # A namespace package is looked up by its top-level name only.
    package, pyproject = _tree(
        tmp_path / "ns", {"a.py": "import google.protobuf\n"}, _pyproject("protobuf")
    )
    problems = undeclared_imports(package, pyproject)
    assert len(problems) == 1 and "distribution 'google' is not declared" in problems[0]
    # A requirement's own extras are not checked: dropping [asyncio] is not seen.
    package, pyproject = _tree(
        tmp_path / "plain", {"a.py": "import sqlalchemy.ext.asyncio\n"}, _pyproject("sqlalchemy")
    )
    assert undeclared_imports(package, pyproject) == []


def _service(
    tmp_path: Path,
    name: str,
    *dependencies: str,
    app: dict[str, str] | None = None,
    files: dict[str, str] | None = None,
    extras: dict[str, list[str]] | None = None,
) -> None:
    """A service dir: `app` is the content of app/, `files` any other relative paths,
    `extras` the service's own optional dependencies."""
    root = tmp_path / "services" / name
    root.mkdir(parents=True, exist_ok=True)
    everything = {f"app/{file}": source for file, source in (app or {}).items()}
    everything.update(files or {})
    for relative, source in everything.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(source)
    (root / "pyproject.toml").write_text(_pyproject(*dependencies, extras=extras))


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


def _problems(tmp_path: Path, package: Path, pyproject: Path) -> list[str]:
    return missing_service_extras(tmp_path / "services", package, pyproject)


def test_a_service_importing_a_module_behind_an_extra_must_name_it(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(tmp_path, "good", "herd-common[nats]", app={"m.py": "from herd_common.js import x\n"})
    _service(
        tmp_path, "bad", "herd-common", app={"m.py": "import os\n\nfrom herd_common.js import x\n"}
    )
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/bad/app/m.py:3: imports herd_common.js")
    assert "'nats' extra" in problems[0] and 'herd-common[nats]"' in problems[0]


def test_the_extra_is_followed_through_other_herd_common_modules(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    assert module_needs(package, pyproject)["herd_common.deep"] == {frozenset({"nats"})}
    _service(tmp_path, "viadeep", "herd-common", app={"m.py": "import herd_common.deep\n"})
    _service(tmp_path, "viapkg", "herd-common", app={"m.py": "from herd_common import wrapper\n"})
    problems = _problems(tmp_path, package, pyproject)
    assert sorted(p.split(":")[0] for p in problems) == [
        "services/viadeep/app/m.py",
        "services/viapkg/app/m.py",
    ]


def test_a_service_importing_only_base_modules_needs_no_extra(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(tmp_path, "s", "herd-common", app={"m.py": "from herd_common.plain import y\n"})
    assert _problems(tmp_path, package, pyproject) == []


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
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith(
        "services/oidc/app/m.py:1: imports herd_common.jwt_codec.decode_id_token"
    )
    assert "'crypto' extra" in problems[0]


def test_a_symbol_need_is_carried_by_a_module_that_re_imports_the_symbol(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {
            "jwt_codec.py": "import jwt\n",
            "reexport.py": "from herd_common.jwt_codec import decode_id_token\n",
            "hmac_only.py": "from herd_common.jwt_codec import decode_access_token\n",
        },
        _pyproject("pyjwt", extras={"crypto": ["pyjwt[crypto]"]}),
    )
    _service(tmp_path, "via", "herd-common", app={"m.py": "from herd_common import reexport\n"})
    _service(tmp_path, "ok", "herd-common[crypto]", app={"m.py": "import herd_common.reexport\n"})
    _service(tmp_path, "hmac", "herd-common", app={"m.py": "import herd_common.hmac_only\n"})
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/via/app/m.py:1: imports herd_common.reexport,")
    assert "'crypto' extra" in problems[0]


def test_a_distribution_in_two_extras_is_satisfied_by_either(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {"js.py": "import nats\n"},
        _pyproject("httpx", extras={"nats": ["nats-py>=2.6"], "all": ["nats-py>=2.6"]}),
    )
    assert module_needs(package, pyproject)["herd_common.js"] == {frozenset({"nats", "all"})}
    body = {"m.py": "from herd_common.js import x\n"}
    _service(tmp_path, "by_nats", "herd-common[nats]", app=body)
    _service(tmp_path, "by_all", "herd-common[all]", app=body)
    _service(tmp_path, "neither", "herd-common", app=body)
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0] == (
        "services/neither/app/m.py:1: imports herd_common.js, which needs one of the extras "
        "'all' or 'nats', but services/neither/pyproject.toml does not depend on "
        '"herd-common[all]" or "herd-common[nats]"'
    )


def test_each_distribution_behind_extras_is_its_own_need(tmp_path):
    """Two distributions in different extras are two needs: naming one extra does not
    satisfy the other."""
    package, pyproject = _tree(
        tmp_path,
        {"both.py": "import nats\nimport jwt\n"},
        _pyproject(extras={"nats": ["nats-py"], "crypto": ["pyjwt"]}),
    )
    _service(tmp_path, "one", "herd-common[nats]", app={"m.py": "import herd_common.both\n"})
    _service(tmp_path, "two", "herd-common[nats,crypto]", app={"m.py": "import herd_common.both\n"})
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/one/app/m.py:1:") and "'crypto' extra" in problems[0]


def test_extra_names_are_compared_after_normalisation(tmp_path):
    package, pyproject = _tree(
        tmp_path, {"js.py": "import nats\n"}, _pyproject("httpx", extras={"My_Nats": ["nats-py"]})
    )
    _service(tmp_path, "upper", "herd-common[MY-NATS]", app={"m.py": "import herd_common.js\n"})
    _service(tmp_path, "none", "herd-common[nats]", app={"m.py": "import herd_common.js\n"})
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1 and problems[0].startswith("services/none/app/m.py:1:")


def test_a_migrations_tree_is_read_like_app(tmp_path):
    package, pyproject = _extras_tree(tmp_path)
    _service(
        tmp_path,
        "bad",
        "herd-common",
        files={"migrations/env.py": "from herd_common.js import x\n"},
    )
    _service(
        tmp_path,
        "good",
        "herd-common[nats]",
        files={"migrations/env.py": "from herd_common.js import x\n"},
    )
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/bad/migrations/env.py:1: imports herd_common.js")


def test_a_service_tests_tree_and_the_common_package_are_not_read(tmp_path):
    """A service's tests are not copied into its image, and `services/common` is the
    package itself, not a user of it: neither is read, though both import a module
    behind an extra with no extra named."""
    package, pyproject = _extras_tree(tmp_path)
    body = "from herd_common.js import x\n"
    _service(tmp_path, "onlytests", "herd-common", files={"tests/m.py": body})
    (tmp_path / "services" / "common" / "app").mkdir()
    (tmp_path / "services" / "common" / "app" / "m.py").write_text(body)
    assert _problems(tmp_path, package, pyproject) == []
    _service(tmp_path, "real", "herd-common", app={"m.py": body})
    assert len(_problems(tmp_path, package, pyproject)) == 1


def test_a_package_init_is_charged_to_whoever_imports_anything_under_it(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {
            "__init__.py": "import nats\n",
            "plain.py": "import httpx\n",
            "sub/__init__.py": "import jwt\n",
            "sub/leaf.py": "import httpx\n",
        },
        _pyproject("httpx", extras={"nats": ["nats-py"], "crypto": ["pyjwt"]}),
    )
    for index, statement in enumerate(
        [
            "import herd_common\n",
            "import herd_common.plain\n",
            "from herd_common.plain import y\n",
            "from herd_common.sub.leaf import y\n",
        ]
    ):
        _service(tmp_path, f"s{index}", "herd-common", app={"m.py": statement})
    assert frozenset({"crypto"}) in module_needs(package, pyproject)["herd_common.sub.leaf"]
    problems = _problems(tmp_path, package, pyproject)
    shown = {p.split(":")[0] + ":" + p.split("which needs ")[1].split(",")[0] for p in problems}
    assert shown == {
        "services/s0/app/m.py:the 'nats' extra",
        "services/s1/app/m.py:the 'nats' extra",
        "services/s2/app/m.py:the 'nats' extra",
        "services/s3/app/m.py:the 'nats' extra",
        "services/s3/app/m.py:the 'crypto' extra",
    }
    # Honest direction: with empty package `__init__` files nothing is charged.
    package, pyproject = _tree(
        tmp_path / "clean",
        {"plain.py": "import httpx\n", "sub/__init__.py": "", "sub/leaf.py": "import httpx\n"},
        _pyproject("httpx", extras={"nats": ["nats-py"]}),
    )
    _service(
        tmp_path / "clean",
        "s",
        "herd-common",
        app={"m.py": "import herd_common\nfrom herd_common.sub.leaf import y\n"},
    )
    assert _problems(tmp_path / "clean", package, pyproject) == []


def test_a_name_taken_from_a_package_is_charged_when_it_is_a_module(tmp_path):
    package, pyproject = _tree(
        tmp_path,
        {
            "sub/__init__.py": "",
            "sub/js.py": "import nats\n",
            "sub/plain.py": "import httpx\n",
        },
        _pyproject("httpx", extras={"nats": ["nats-py"]}),
    )
    _service(tmp_path, "mod", "herd-common", app={"m.py": "from herd_common.sub import js\n"})
    _service(
        tmp_path,
        "base",
        "herd-common",
        app={"m.py": "from herd_common.sub import plain, anything_else\n"},
    )
    problems = _problems(tmp_path, package, pyproject)
    assert len(problems) == 1
    assert problems[0].startswith("services/mod/app/m.py:1: imports herd_common.sub.js")


# The service import half (issue #1806), on synthetic trees.


def _common(tmp_path: Path) -> Path:
    """A herd-common with `pydantic` in `dependencies`, `nats-py` behind the `nats`
    extra, and `pytest` in the `dev` extra; returns its pyproject."""
    _, pyproject = _tree(
        tmp_path,
        {},
        _pyproject("pydantic>=2", extras={"nats": ["nats-py"], "dev": ["pytest"]}),
    )
    return pyproject


def _service_problems(tmp_path: Path, common_pyproject: Path) -> list[str]:
    return undeclared_service_imports(tmp_path / "services", common_pyproject)


def test_an_undeclared_service_import_fails_and_names_file_line_and_distribution(tmp_path):
    common = _common(tmp_path)
    _service(tmp_path, "cfg", "fastapi", app={"m.py": "import os\n\nfrom pydantic import X\n"})
    _service(tmp_path, "inv", "herd-common", app={"m.py": "import urllib3.util\n"})
    assert _service_problems(tmp_path, common) == [
        "services/cfg/app/m.py:3: imports 'pydantic', but the distribution 'pydantic' is not "
        "declared by services/cfg/pyproject.toml, which does not depend on herd-common (add it "
        "to the service's `dependencies`; if it installs under another name, add the import "
        "name to DISTRIBUTION_OF)",
        "services/inv/app/m.py:1: imports 'urllib3.util', but the distribution 'urllib3' is not "
        "declared by services/inv/pyproject.toml or herd-common (its dependencies, or an extra "
        "it names) (add it to the service's `dependencies`; if it installs under another name, "
        "add the import name to DISTRIBUTION_OF)",
    ]


def test_a_service_import_declared_by_the_service_passes(tmp_path):
    common = _common(tmp_path)
    source = "import jwt\nfrom starlette.middleware import Middleware\nimport anyio.lowlevel\n"
    _service(tmp_path, "cfg", "PyJWT>=2", "Starlette[full]>=1", "anyio", app={"m.py": source})
    assert _service_problems(tmp_path, common) == []
    _service(tmp_path / "bare", "cfg", "pyjwt", app={"m.py": source})
    problems = _service_problems(tmp_path / "bare", _common(tmp_path / "bare"))
    assert [p.split(" imports ")[0] for p in problems] == [
        "services/cfg/app/m.py:2:",
        "services/cfg/app/m.py:3:",
    ]


def test_herd_common_dependencies_count_only_for_a_service_that_depends_on_it(tmp_path):
    """The herd-common requirement is matched after PEP 503 normalisation, so
    `Herd_Common` names it."""
    common = _common(tmp_path)
    body = {"m.py": "from pydantic import BaseModel\n"}
    _service(tmp_path, "user", "Herd_Common", app=body)
    _service(tmp_path, "free", "fastapi", app=body)
    problems = _service_problems(tmp_path, common)
    assert len(problems) == 1 and problems[0].startswith("services/free/app/m.py:1:")


def test_a_herd_common_extra_counts_only_when_the_service_names_it(tmp_path):
    common = _common(tmp_path)
    _service(tmp_path, "named", "herd-common[NATS]", app={"m.py": "import nats\n"})
    _service(tmp_path, "unnamed", "herd-common", app={"m.py": "import nats\n"})
    _service(tmp_path, "devonly", "herd-common[dev]", app={"m.py": "import pytest\n"})
    problems = _service_problems(tmp_path, common)
    shown = [p.split(":")[0] + " " + p.split("distribution ")[1].split(" is")[0] for p in problems]
    assert shown == [
        "services/devonly/app/m.py 'pytest'",
        "services/unnamed/app/m.py 'nats-py'",
    ]


def test_a_service_s_own_extras_are_not_declarations(tmp_path):
    """The image's `uv export` names no extra, so neither a `dev` extra nor any other
    extra of the service declares what its tree imports."""
    common = _common(tmp_path)
    _service(
        tmp_path,
        "s",
        "fastapi",
        app={"m.py": "import anyio\nimport httpx\n"},
        extras={"dev": ["anyio"], "runtime": ["httpx"]},
    )
    problems = _service_problems(tmp_path, common)
    assert [p.split("distribution ")[1].split(" is")[0] for p in problems] == ["'anyio'", "'httpx'"]


def test_first_party_stdlib_relative_and_herd_common_imports_are_ignored(tmp_path):
    common = _common(tmp_path)
    source = (
        "import os\n"
        "import app.core\n"
        "from app import models\n"
        "from migrations import helpers\n"
        "from . import sibling\n"
        "from .sibling import thing\n"
        "from herd_common.jetstream import x\n"
        "import importlib\n"
        "importlib.import_module('app.plugins')\n"
    )
    _service(tmp_path, "s", "fastapi", app={"m.py": source})
    assert _service_problems(tmp_path, common) == []


def test_only_the_trees_the_image_holds_are_first_party(tmp_path):
    """`FIRST_PARTY` is the service trees and nothing else: `alembic`, which every
    migrations tree imports, is a distribution the service must declare."""
    common = _common(tmp_path)
    _service(
        tmp_path,
        "s",
        "fastapi",
        app={"m.py": "import alembic.config\n"},
        files={"migrations/env.py": "from alembic import context\n"},
    )
    problems = _service_problems(tmp_path, common)
    assert [p.split(", but")[0] for p in problems] == [
        "services/s/app/m.py:1: imports 'alembic.config'",
        "services/s/migrations/env.py:1: imports 'alembic'",
    ]
    assert all("distribution 'alembic' is not declared" in p for p in problems)
    _service(tmp_path / "ok", "s", "fastapi", "alembic>=1", app={"m.py": "import alembic\n"})
    assert _service_problems(tmp_path / "ok", _common(tmp_path / "ok")) == []


def test_a_service_migrations_tree_is_read_and_its_tests_and_scripts_are_not(tmp_path):
    common = _common(tmp_path)
    body = "def upgrade():\n    import httpx\n"
    _service(
        tmp_path,
        "s",
        "fastapi",
        files={"migrations/versions/0001.py": body, "tests/t.py": body, "scripts/x.py": body},
    )
    (tmp_path / "services" / "common" / "app").mkdir()
    (tmp_path / "services" / "common" / "app" / "m.py").write_text(body)
    problems = _service_problems(tmp_path, common)
    assert len(problems) == 1
    assert problems[0].startswith("services/s/migrations/versions/0001.py:2: imports 'httpx'")


def test_a_script_sibling_import_is_excused_only_in_the_file_the_table_names(tmp_path):
    common = _common(tmp_path)
    body = "import _rlimits\n"
    _service(
        tmp_path,
        "execution",
        "fastapi",
        files={"app/services/_runner.py": body, "app/services/other.py": body},
    )
    _service(tmp_path, "inventory", "fastapi", files={"app/services/_runner.py": body})
    problems = _service_problems(tmp_path, common)
    assert [p.split(" imports ")[0] for p in problems] == [
        "services/execution/app/services/other.py:1:",
        "services/inventory/app/services/_runner.py:1:",
    ]
    # The runner's excuse covers only the names listed for it.
    _service(
        tmp_path / "more",
        "execution",
        "fastapi",
        files={"app/services/_runner.py": "import _rlimits\nimport httpx\n"},
    )
    problems = _service_problems(tmp_path / "more", _common(tmp_path / "more"))
    assert len(problems) == 1 and "distribution 'httpx'" in problems[0]


def test_a_package_only_a_declared_dependency_brings_is_not_declared(tmp_path):
    """FastAPI depends on starlette, pydantic, and anyio, which is exactly the luck the
    service half refuses: only a direct declaration counts."""
    common = _common(tmp_path)
    _service(
        tmp_path,
        "s",
        "fastapi",
        app={"m.py": "import starlette\nimport anyio\nfrom pydantic import X\n"},
    )
    assert len(_service_problems(tmp_path, common)) == 3
