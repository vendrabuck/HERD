"""A test leaves `config_loader` and `base_settings` as it found them (#1775).

`herd_common.config_loader` reads `HERD_CONFIG_FILE` once, at import, into its global
`CONFIG_FILE`, and reads that global at every call. Three helpers used to point the
loader at a test's own file by setting the variable and reloading the module;
`monkeypatch` put the variable back, nothing put the module back, and the loader went
on reading the finished test's path. Under the shuffled order, every `HerdBaseSettings`
model built after a test whose file was unusable raised `ConfigFileUnusable` naming
that test's file. The helpers now patch `config_loader.CONFIG_FILE` with `monkeypatch`,
the way the service suites do, so the teardown that undoes the patch restores it.

`test_a_config_file_helper_leaves_both_modules_as_it_found_them` holds each helper to
that: inside its own `pytest.MonkeyPatch.context()`, pointed at a path that holds a
directory (a file the loader refuses), the helper makes a Settings model raise
`ConfigFileUnusable` naming that path; once the context exits, every name in both
modules is the identical object it was before, and a Settings model builds.

`test_no_test_here_reloads_the_config_modules` keeps a fourth reload from coming back:
it scans every `*.py` file under this directory (`tests/`, recursively) and fails on a
call of `importlib.reload` whose argument is `herd_common.config_loader` or
`herd_common.base_settings`, or is a module the scan cannot name. Pure AST; it does not
import the scanned code. It sees:

- `importlib.reload` through the module imported under any name (`import importlib`,
  `import importlib.util`, `import importlib as il`), and `reload` imported from it
  bare or under an alias (`from importlib import reload as r`);
- the module argument given positionally or as `module=`. The scan names it when it is
  a name an import binds (`from herd_common import config_loader`, with or without
  `as`), an attribute path through such a name (`import herd_common.config_loader`
  then `herd_common.config_loader`), or a subscript by a literal string, read as that
  module's name (`sys.modules["herd_common.config_loader"]`). Any other argument (a
  parameter, a name bound by assignment, a call such as `importlib.import_module(...)`)
  cannot be named, and a reload of it fails too, since it may be one of the two: the
  shape of the helper that reloaded and recorded each module it was handed. A reload
  of a module the scan names that is not one of the two passes.

An import anywhere in a file binds its name for the whole file, a function-local import
included; a relative import binds nothing.

Limits. The scan reads the source; it does not run it:

- `reload` reached through another name is not seen: one bound by assignment
  (`again = importlib.reload`), by `getattr(importlib, "reload")`, by a star import
  (`from importlib import *`), or reached through an expression
  (`__import__("importlib").reload`);
- a name an import binds is read as that import's module everywhere in the file, so a
  reload of the same name after an assignment rebinds it to a config module
  (`from herd_common import enums as m`, later `m = config_loader`) is not seen;
- a fresh import after the module is taken out of `sys.modules` (`del sys.modules[...]`,
  `sys.modules.pop(...)`, `monkeypatch.delitem(sys.modules, ...)`) builds a new module
  object as a reload does, and is not a reload call, so it is not seen;
- code run from a string (`exec`, `eval`, a subprocess) is not scanned;
- only this directory is scanned: another suite's tests (such as
  `services/config/tests/test_auth.py`, which reloads `app.auth`) are outside it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from herd_common import base_settings, config_loader

from tests.test_auth_settings import _settings_cls
from tests.test_base_settings import _base_settings_reading
from tests.test_config_loader import _loader_reading

TESTS_DIR = Path(__file__).resolve().parent
TARGETS = frozenset({"herd_common.config_loader", "herd_common.base_settings"})
INSTEAD = (
    'point the loader at a file with monkeypatch.setattr(config_loader, "CONFIG_FILE", '
    "path); a reload replaces the module's names in place and nothing restores them "
    "when the test ends (#1775)"
)

# Each helper, called the way its tests call it, and the name of the file under
# `tmp_path` it points the loader at.
HELPERS = {
    "_loader_reading": (
        lambda mp, tmp_path: _loader_reading(mp, str(tmp_path / "config.json")),
        "config.json",
    ),
    "_base_settings_reading": (
        lambda mp, tmp_path: _base_settings_reading(mp, str(tmp_path / "config.json")),
        "config.json",
    ),
    "_settings_cls": (_settings_cls, "absent-config.json"),
}


def _namespaces() -> dict[str, dict[str, object]]:
    return {module.__name__: dict(vars(module)) for module in (config_loader, base_settings)}


def _changed(before: dict[str, dict[str, object]]) -> list[str]:
    """Every name whose object differs from `before`, or that was added or removed."""
    after = _namespaces()
    return sorted(
        f"{module}.{name}"
        for module in before
        for name in before[module].keys() | after[module].keys()
        if before[module].get(name, KeyError) is not after[module].get(name, KeyError)
    )


def _settings_with_one_field():
    class _Settings(base_settings.HerdBaseSettings):
        sibling_timeout_seconds: float = 10.0

    return _Settings()


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_a_config_file_helper_leaves_both_modules_as_it_found_them(helper, tmp_path):
    point_at, file_name = HELPERS[helper]
    (tmp_path / file_name).mkdir()
    unusable = str(tmp_path / file_name)
    before = _namespaces()
    config_file_before = config_loader.CONFIG_FILE

    with pytest.MonkeyPatch.context() as mp:
        point_at(mp, tmp_path)
        with pytest.raises(config_loader.ConfigFileUnusable, match=re.escape(unusable)):
            _settings_with_one_field()

    assert _changed(before) == []
    assert config_loader.CONFIG_FILE == config_file_before
    assert _settings_with_one_field().sibling_timeout_seconds == 10.0


# --- the scan ---


def _bindings(tree: ast.Module) -> dict[str, str]:
    """Each name the file's absolute imports bind, to the dotted path it stands for."""
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bound[alias.asname] = alias.name
                else:
                    first = alias.name.split(".")[0]
                    bound[first] = first
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name != "*":
                    bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _dotted(node: ast.expr, bound: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return bound.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, bound)
        return f"{base}.{node.attr}" if base else None
    return None


def _module_argument(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "module"), None)


def _reloaded(node: ast.expr, bound: dict[str, str]) -> str | None:
    """The dotted name of the module `node` names, or None when the scan cannot tell."""
    if isinstance(node, ast.Subscript):
        key = node.slice
        return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None
    return _dotted(node, bound)


UNNAMED = "a module the scan cannot name"


def config_module_reloads(source: str) -> list[tuple[int, str]]:
    """(line, module) for each `importlib.reload` in `source` of a config module, or of
    an argument the scan cannot name (reported as `UNNAMED`)."""
    tree = ast.parse(source)
    bound = _bindings(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _dotted(node.func, bound) != "importlib.reload":
            continue
        argument = _module_argument(node)
        module = _reloaded(argument, bound) if argument is not None else None
        if module is None or module in TARGETS:
            found.append((node.lineno, module or UNNAMED))
    return found


def _scanned_files() -> list[Path]:
    return sorted(TESTS_DIR.rglob("*.py"))


def test_no_test_here_reloads_the_config_modules():
    found = [
        f"{path.relative_to(TESTS_DIR)}:{line}: reloads {module}; {INSTEAD}"
        for path in _scanned_files()
        for line, module in config_module_reloads(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_the_scan_reads_the_files_that_point_the_loader_at_a_file():
    names = {path.name for path in _scanned_files()}
    assert {
        "test_config_loader.py",
        "test_base_settings.py",
        "test_auth_settings.py",
        "conftest.py",
        Path(__file__).name,
    } <= names


# What the original three helpers did, and each spelling the scan follows.
_FLAGGED = {
    "the-original-helper": (
        "import importlib\n"
        "def helper(monkeypatch, path):\n"
        "    monkeypatch.setenv('HERD_CONFIG_FILE', path)\n"
        "    from herd_common import base_settings, config_loader\n"
        "    importlib.reload(config_loader)\n"
        "    return importlib.reload(base_settings)\n",
        [(5, "herd_common.config_loader"), (6, "herd_common.base_settings")],
    ),
    "reload-imported-bare": (
        "from importlib import reload\nfrom herd_common import config_loader\n"
        "reload(config_loader)\n",
        [(3, "herd_common.config_loader")],
    ),
    "both-aliased": (
        "import importlib as il\n"
        "from herd_common import base_settings as bs\n"
        "from importlib import reload as again\n"
        "il.reload(bs)\n"
        "again(bs)\n",
        [(4, "herd_common.base_settings"), (5, "herd_common.base_settings")],
    ),
    "importlib-through-a-submodule-import": (
        "import importlib.util\nfrom herd_common import config_loader\n"
        "importlib.reload(config_loader)\n",
        [(3, "herd_common.config_loader")],
    ),
    "attribute-path": (
        "import importlib\nimport herd_common.config_loader\n"
        "importlib.reload(herd_common.config_loader)\n",
        [(3, "herd_common.config_loader")],
    ),
    "module-imported-under-an-alias": (
        "import importlib\nimport herd_common.base_settings as bs\nimportlib.reload(bs)\n",
        [(3, "herd_common.base_settings")],
    ),
    "sys-modules-entry": (
        "import importlib, sys\nimportlib.reload(sys.modules['herd_common.config_loader'])\n",
        [(2, "herd_common.config_loader")],
    ),
    "keyword-argument": (
        "import importlib\nfrom herd_common import config_loader\n"
        "importlib.reload(module=config_loader)\n",
        [(3, "herd_common.config_loader")],
    ),
    "a-module-handed-to-a-helper": (
        "import importlib\n"
        "def reload_restored(monkeypatch, module):\n"
        "    for name, value in list(vars(module).items()):\n"
        "        monkeypatch.setitem(vars(module), name, value)\n"
        "    return importlib.reload(module)\n",
        [(5, UNNAMED)],
    ),
    "a-module-bound-by-assignment": (
        "import importlib\nfrom herd_common import config_loader\n"
        "module = config_loader\nimportlib.reload(module)\n",
        [(4, UNNAMED)],
    ),
    "a-module-looked-up-by-a-call": (
        "import importlib\n"
        "importlib.reload(importlib.import_module('herd_common.config_loader'))\n",
        [(2, UNNAMED)],
    ),
    "a-name-a-relative-import-binds": (
        "import importlib\nfrom . import config_loader\nimportlib.reload(config_loader)\n",
        [(3, UNNAMED)],
    ),
    "a-sys-modules-entry-by-a-computed-key": (
        "import importlib, sys\nimportlib.reload(sys.modules[NAME])\n",
        [(2, UNNAMED)],
    ),
}

# Honest code the scan must pass.
_PASSED = {
    "the-patch-it-asks-for": (
        "from herd_common import config_loader\n"
        "def helper(monkeypatch, path):\n"
        "    monkeypatch.setattr(config_loader, 'CONFIG_FILE', path)\n"
        "    return config_loader\n"
    ),
    "a-reload-of-another-module": (
        "import importlib\nfrom herd_common import validation_errors\n"
        "importlib.reload(validation_errors)\n"
    ),
    "a-reload-that-is-not-importlibs": (
        "from herd_common import config_loader\n"
        "def reload(module):\n    return module\n"
        "reload(config_loader)\n"
        "cache.reload(config_loader)\n"
    ),
    "the-module-named-in-text": (
        "MESSAGE = 'never importlib.reload(config_loader)'\n"
        "import importlib\nimportlib.reload(sys.modules['herd_common.other'])\n"
    ),
    "another-module-by-its-attribute-path": (
        "import importlib\nimport herd_common.enums\nimportlib.reload(herd_common.enums)\n"
    ),
}


@pytest.mark.parametrize("case", sorted(_FLAGGED))
def test_the_scan_finds_each_spelling_of_a_reload(case):
    source, expected = _FLAGGED[case]
    assert config_module_reloads(source) == expected


@pytest.mark.parametrize("case", sorted(_PASSED))
def test_the_scan_passes_code_that_reloads_no_config_module(case):
    assert config_module_reloads(_PASSED[case]) == []
