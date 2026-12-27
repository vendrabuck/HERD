"""Load a revision file as a module, so a test runs the code `alembic upgrade` runs.

A revision's name starts with a digit, so no import statement names it.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

_VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"


def load_migration(name: str) -> ModuleType:
    """The module of `migrations/versions/<name>.py`; nothing in it is run on a database."""
    spec = importlib.util.spec_from_file_location(f"migration_{name}", _VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
