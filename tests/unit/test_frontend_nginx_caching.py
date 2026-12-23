"""Static pin for the frontend nginx's caching of the app shell (issue #1340).

Since the frontend is split into hashed chunks that load on a route's first
visit, `index.html` must never be served from a browser's cache without a
revalidation: a copy from before a deploy names chunks the new image no longer
holds, and every lazy page would then fail to load. The hashed assets stay
cacheable for a year, immutable, because a new build gives them new names. The logo,
`/herd.svg`, has no hash in its name, so it is revalidated like `index.html` (issue
#2180).

Limits: a text scan of `frontend/nginx.conf`, not nginx's own parser. It finds
each location block by a regular expression over the file (a block ends at the
first `}` alone on its line) and checks the directives inside it. It does not
prove the file loads in nginx (`nginx -t`), nor that a route's internal
redirect reaches the `= /index.html` block; the redirect rule is nginx's own
(`try_files` and `index` end in an internal redirect that is matched against
the locations again).
"""

import re
from pathlib import Path

NGINX_CONF = Path(__file__).resolve().parents[2] / "frontend" / "nginx.conf"


def _block(opening: str) -> str:
    text = NGINX_CONF.read_text()
    match = re.search(opening + r"\s*\{(?P<body>.*?)\n\s*\}\s*\n", text, re.S)
    assert match, f"frontend/nginx.conf has no block opening with {opening!r}"
    return match.group("body")


def _directives(body: str) -> list[str]:
    """The block's directives, comments dropped, whitespace collapsed."""
    lines = (line.split("#", 1)[0].strip() for line in body.splitlines())
    return [" ".join(line.split()) for line in lines if line]


def test_index_html_is_revalidated_on_every_load():
    body = _block(r"location\s+=\s+/index\.html")
    assert _directives(body) == ['add_header Cache-Control "no-cache" always;']


def test_the_logo_is_revalidated_on_every_load():
    # An exact match: nginx picks it before it tries any regular expression, so the
    # year-long rule for the hashed assets never reaches the file.
    body = _block(r"location\s+=\s+/herd\.svg")
    assert _directives(body) == ['add_header Cache-Control "no-cache" always;']


def test_the_spa_fallback_redirects_to_the_index_html_block():
    # The redirect target must be the exact path the no-cache block matches.
    directives = _directives(_block(r"location\s+/"))
    assert "try_files $uri $uri/ /index.html;" in directives
    assert re.search(r"^\s*index\s+index\.html;", NGINX_CONF.read_text(), re.M)


def test_html_is_not_in_the_immutable_asset_rule():
    text = NGINX_CONF.read_text()
    match = re.search(r"location\s+~\*\s+(?P<regex>\S+)\s*\{(?P<body>.*?)\n\s*\}\s*\n", text, re.S)
    assert match, "frontend/nginx.conf has no static-asset regex location"
    regex = re.compile(match.group("regex"), re.I)
    directives = _directives(match.group("body"))
    assert 'add_header Cache-Control "public, immutable";' in directives
    # The hashed chunks and stylesheets are cached; the shell never is.
    assert regex.search("/assets/index-BOl8CKNi.js")
    assert regex.search("/assets/vendor-CEs0hS8R.js")
    assert regex.search("/assets/index-DvNpI481.css")
    assert not regex.search("/index.html")
    assert not regex.search("/topology/123")
