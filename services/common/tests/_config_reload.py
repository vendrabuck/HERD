"""Point the config loader at a test's own file, and leave it as the test found it (#1775).

`herd_common.config_loader` reads `HERD_CONFIG_FILE` once, at import, into its global
`CONFIG_FILE`, so a test that wants the loader to read its own file sets the variable
and reloads the module. `importlib.reload` reruns the module body in the SAME module
object: every name the body binds is replaced in place (`CONFIG_FILE`, and new class
objects such as `ConfigFileUnusable`, `HerdJsonConfigSource`, and, when `base_settings`
is reloaded too, `HerdBaseSettings`), while code that imported a name earlier keeps the
old object. `monkeypatch` puts the variable back at teardown; nothing put the modules
back, so the loader went on reading the finished test's path, and every
`HerdBaseSettings` model instantiated later in the process raised when that path held
an unusable file.

`reload_restored` records every name in the module's namespace with `monkeypatch`
before reloading it, so the teardown that restores the environment also puts each name
back to the very object it held: the same `CONFIG_FILE`, and the same class objects
that earlier importers hold. Restoring `CONFIG_FILE` alone would leave the reloaded
classes in the module, so an `except` or `pytest.raises` written against a class
imported before the reload would no longer match what the module raises; reloading the
module again after the variable is restored would create a third set of classes,
still not the ones earlier importers hold. A name a reload adds that the module did not
hold before is not removed (the module bodies here bind the same names every time).
"""

from __future__ import annotations

import importlib
from types import ModuleType

import pytest

# Imported here, when the test modules that use this one are collected, so the first
# import of each runs under the session's environment. A helper that set the variable
# first and then imported the loader would run its first import under the patched
# path, and the namespace recorded before the reload would already hold that path.
from herd_common import base_settings, config_loader


def reload_restored(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> ModuleType:
    """`importlib.reload(module)`, with every name the module held before it put back
    when `monkeypatch` undoes its changes."""
    namespace = vars(module)
    for name, value in list(namespace.items()):
        monkeypatch.setitem(namespace, name, value)
    return importlib.reload(module)


def reload_loader(monkeypatch: pytest.MonkeyPatch, config_path: str) -> ModuleType:
    """Reload `config_loader` with `HERD_CONFIG_FILE` set to `config_path`; the module
    and the variable are as the test found them once `monkeypatch` undoes its changes."""
    monkeypatch.setenv("HERD_CONFIG_FILE", config_path)
    return reload_restored(monkeypatch, config_loader)


def reload_config_modules(monkeypatch: pytest.MonkeyPatch, config_path: str) -> ModuleType:
    """`reload_loader`, then `base_settings` reloaded over it; returns the reloaded
    `base_settings`. Both modules, and the variable, are as the test found them once
    `monkeypatch` undoes its changes."""
    reload_loader(monkeypatch, config_path)
    return reload_restored(monkeypatch, base_settings)
