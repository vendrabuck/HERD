"""Static pin for the frontend nginx's redirects (OPS-PATH-3).

nginx answers a directory asked for without its slash (`/assets`) with a redirect. With
`absolute_redirect off` at the server level its `Location` is a path, which a browser
resolves against the address it used. `tests/integration/test_exact_paths.py` reads that
answer through the gateway.

Limits: a text scan of `frontend/nginx.conf`, comments dropped, not nginx's own parser.
It counts braces to tell the server level from a location block.
"""

import re
from pathlib import Path

NGINX_CONF = Path(__file__).resolve().parents[2] / "frontend" / "nginx.conf"
_REDIRECT = re.compile(r"\breturn\s+30\d\b|\brewrite\b.*\b(redirect|permanent)\s*;")


def _lines_with_depth() -> list[tuple[int, str]]:
    """Each directive line with how many blocks it is in (the server block is 1)."""
    depth, lines = 0, []
    for raw in NGINX_CONF.read_text().splitlines():
        line = " ".join(re.sub(r"(^|\s)#.*", "", raw).split())
        if line:
            lines.append((depth, line))
        # Quoted text (the JSON body of a `return`) holds braces of its own.
        code = re.sub(r"'[^']*'|\"[^\"]*\"", "", line)
        depth += code.count("{") - code.count("}")
    assert depth == 0
    return lines


def test_a_redirect_names_a_path_alone():
    settings = [(d, line) for d, line in _lines_with_depth() if "absolute_redirect" in line]
    assert settings == [(1, "absolute_redirect off;")]


def test_no_directive_writes_a_redirect_of_its_own():
    assert [line for _depth, line in _lines_with_depth() if _REDIRECT.search(line)] == []
