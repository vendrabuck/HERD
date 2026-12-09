"""Each socket-proxy request the integration test sends expects the proxy's answer (#1424).

tests/integration/test_socket_proxy.py runs only against a running stack, so a request
in it that expects an answer the proxy cannot give fails only once a stack is up (its
first version read the API version from the unversioned `/version`, which the
allowlist refuses). Its requests are the rows of
tests/integration/_socket_proxy_requests.py; this checks every row here, with no stack:

- The status a row expects is the one the proxy gives for it, judged from the proxy's
  command in `docker-compose.yml` as the proxy decides (source read at 1.14.0, after
  its client address check): 405 when the method has no `-allow<METHOD>` flag, else 403
  when the flag's expression does not admit the path (`admits()` of
  tests/unit/test_socket_proxy_guard.py, which anchors it as the proxy does), else 200.
  Each row is judged under several API versions and the 64-hex id the guard uses.
- The admitted rows are exactly the five discovery reads, and the unversioned
  `/version` is a refused row.
- A row's path carries no query (the proxy matches the path alone), and its method is
  one busybox `wget` can send (GET or POST).
- The `Api-Version` header is read from busybox `wget -S` output as the integration
  test's fixture reads it.
- The integration module writes no Engine API path of its own outside its docstrings,
  so every request it sends is a row judged here.

Limits: the proxy's decision order and anchoring are read from its source, not run;
the integration test checks them on a running stack. The scan for a hand-written path
looks for a fixed set of path fragments in string constants, so a path assembled from
pieces that each avoid them is not seen.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests.integration import _socket_proxy_requests as spr
from tests.unit import test_socket_proxy_guard as guard

INTEGRATION_TEST = Path(__file__).resolve().parents[1] / "integration" / "test_socket_proxy.py"
SAMPLE_VERSIONS = ("1.24", "1.44", "1.52")
DISCOVERY_NAMES = {"ping", "version", "container-list", "inspect", "events"}
# Fragments of an Engine API path; a string constant holding one, outside a docstring,
# is a request the table does not hold.
ENGINE_FRAGMENTS = ("/_ping", "/version", "/containers", "/events", "/info", "/v1.", "/v{")
_ALLOW_FLAG = re.compile(r"-allow([A-Z]+)=(.*)", re.DOTALL)


def allow_flags(files: dict[str, dict]) -> dict[str, str]:
    """Method to expression, from the base file's `-allow<METHOD>=` flags."""
    command = guard._services(files["base"]).get(guard.PROXY, {}).get("command") or []
    flags = {}
    for flag in command:
        match = _ALLOW_FLAG.fullmatch(str(flag))
        if match:
            flags[match.group(1)] = match.group(2)
    return flags


def proxy_status(flags: dict[str, str], method: str, path: str) -> int:
    """What the proxy answers a request from the allowed client: method, then path."""
    if method not in flags:
        return 405
    return 200 if guard.admits(flags[method], path) else 403


@pytest.fixture(scope="module")
def flags():
    return allow_flags(guard._files())


def test_the_proxy_command_has_one_allow_flag_and_it_is_get(flags):
    assert flags == {"GET": guard.ALLOW_GET}


@pytest.mark.parametrize("req", spr.REQUESTS, ids=lambda r: r.name)
@pytest.mark.parametrize("version", SAMPLE_VERSIONS)
def test_each_request_expects_the_status_the_proxy_gives(flags, req, version):
    path = req.path.format(v=version, id=guard._ID)
    assert req.status == proxy_status(flags, req.method, path), (req, path)


def test_the_admitted_rows_are_the_discovery_reads_and_the_rest_are_refused():
    assert {r.name for r in spr.ADMITTED} == DISCOVERY_NAMES
    assert all(r.status == 200 for r in spr.ADMITTED)
    assert all(r.status in (403, 405) for r in spr.REFUSED)
    assert len({r.name for r in spr.REQUESTS}) == len(spr.REQUESTS)


def test_the_unversioned_version_is_a_refused_row():
    assert [r.status for r in spr.REQUESTS if r.method == "GET" and r.path == "/version"] == [403]


def test_each_row_has_a_bare_path_and_a_method_wget_can_send():
    for req in spr.REQUESTS:
        assert "?" not in req.path and req.path.startswith("/"), req
        assert req.method in ("GET", "POST"), req


def test_a_row_target_adds_the_query_after_the_filled_path():
    assert spr.CONTAINER_LIST.target("1.52", "x") == "/v1.52/containers/json?all=1"
    assert spr.INSPECT.url("1.47", "abc") == "http://socket-proxy:2375/v1.47/containers/abc/json"
    assert spr.PING.target("1.52", "x") == "/_ping"


@pytest.mark.parametrize(
    ("stderr", "version"),
    [
        ("  HTTP/1.1 200 OK\n  Api-Version: 1.52\n  Docker-Experimental: false\n", "1.52"),
        ("  HTTP/1.1 200 OK\r\n  API-VERSION: 1.47\r\n", "1.47"),
        ("  HTTP/1.1 200 OK\n  Content-Length: 2\n", None),
        ("  HTTP/1.1 200 OK\n  Api-Version: 2.0\n", None),
        ("  HTTP/1.1 200 OK\n  Api-Version: 1.52x\n", None),
        ("  X-Not-Api-Version: 1.52\n", None),
    ],
)
def test_the_api_version_is_read_from_the_ping_headers(stderr, version):
    assert spr.api_version_from_headers(stderr) == version


def hand_written_paths(source: str) -> list[str]:
    """String constants outside docstrings that hold an Engine API path fragment."""
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and any(fragment in node.value for fragment in ENGINE_FRAGMENTS)
    ]


def test_the_integration_test_sends_only_rows_of_the_table():
    assert hand_written_paths(INTEGRATION_TEST.read_text()) == []


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ('x = f"{PROXY}/version"\n', True),
        ('x = PROXY + "/v1.52/info"\n', True),
        ('x = f"{PROXY}/v{api_version}/containers/{cid}/export"\n', True),
        ('def f():\n    """Reads /version."""\n    return 1\n', False),
        ('x = "/var/run/docker.sock"\n', False),
    ],
)
def test_the_scan_sees_a_hand_written_path_and_skips_docstrings(source, found):
    assert bool(hand_written_paths(source)) is found
