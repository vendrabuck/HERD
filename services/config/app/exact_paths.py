"""The config service's copy of the exact-path setting, without herd_common.

Every other service calls herd_common.exact_paths, whose docstring says what the setting
does. The config image does not contain that package, so this module is a copy of its
code; tests/test_exact_paths.py fails when the two differ in anything but this docstring.
"""

from fastapi import FastAPI


def answer_exact_paths(app: FastAPI) -> None:
    """Make `app` answer a path at the route defined at exactly that path, else 404."""
    app.router.redirect_slashes = False
