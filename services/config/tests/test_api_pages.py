"""The config service's copy of the API pages (issue #2335, OPS-DOCS-2).

The config image holds no herd_common, so app/api_pages.py is a copy of
herd_common/api_pages.py. Both are importable on the host; this keeps them one code.
tests/unit/test_api_pages_wiring.py follows the pages of this service's real app.
"""

import ast
import inspect

import app.api_pages
import herd_common.api_pages


def _code(module) -> str:
    """The module's syntax tree without its docstring (comments are not in a tree)."""
    tree = ast.parse(inspect.getsource(module))
    assert ast.get_docstring(tree)
    return ast.dump(ast.Module(body=tree.body[1:], type_ignores=[]))


def test_the_copy_is_the_shared_code():
    assert _code(app.api_pages) == _code(herd_common.api_pages)
