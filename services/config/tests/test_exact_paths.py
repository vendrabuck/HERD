"""The config service's copy of the exact-path setting (OPS-PATH-1).

The config image holds no herd_common, so app/exact_paths.py is a copy of
herd_common/exact_paths.py. Both are importable on the host; this keeps them one code.
tests/unit/test_exact_paths_wiring.py asks every route of this service's real app.
"""

import ast
import inspect

import app.exact_paths
import herd_common.exact_paths


def _code(module) -> str:
    """The module's syntax tree without its docstring (comments are not in a tree)."""
    tree = ast.parse(inspect.getsource(module))
    assert ast.get_docstring(tree)
    return ast.dump(ast.Module(body=tree.body[1:], type_ignores=[]))


def test_the_copy_is_the_shared_code():
    assert _code(app.exact_paths) == _code(herd_common.exact_paths)
