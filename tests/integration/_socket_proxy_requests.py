"""The requests tests/integration/test_socket_proxy.py sends to the socket proxy (#1424).

Every Engine API request that test sends is a row of REQUESTS, so the stack-free
tests/unit/test_socket_proxy_requests.py can judge each row against the proxy's
command in `docker-compose.yml`, with the same `admits()` the repo-root guard uses, and
fail in CI's backend-guards job, which boots no stack, when a row expects an answer the
proxy cannot give.

A row's `path` is what the proxy matches: the request path, without its query, which
the proxy does not check. `{v}` stands for the daemon's API version and `{id}` for the
proxy container's 64-hex id. `status` is the answer the test expects: 200 for a
discovery read the proxy forwards, 403 for a GET whose path the `-allowGET` expression
does not admit, and 405 for a method with no `-allow<METHOD>` flag. The test sends its
requests with busybox `wget` from the Traefik container, which can send only GET and
POST.
"""

from __future__ import annotations

import re
from typing import NamedTuple

PROXY = "http://socket-proxy:2375"

# busybox `wget -S` prints each response header line to stderr indented by two spaces,
# for example `  Api-Version: 1.52`. Header names are case-insensitive.
_API_VERSION = re.compile(r"^\s*Api-Version:\s*(1\.\d+)\s*$", re.IGNORECASE | re.MULTILINE)


class Request(NamedTuple):
    name: str
    method: str
    path: str
    query: str
    status: int

    def target(self, version: str, cid: str) -> str:
        """The path and query sent, the placeholders filled in."""
        path = self.path.format(v=version, id=cid)
        return f"{path}?{self.query}" if self.query else path

    def url(self, version: str, cid: str) -> str:
        return PROXY + self.target(version, cid)


PING = Request("ping", "GET", "/_ping", "", 200)
VERSION = Request("version", "GET", "/v{v}/version", "", 200)
CONTAINER_LIST = Request("container-list", "GET", "/v{v}/containers/json", "all=1", 200)
INSPECT = Request("inspect", "GET", "/v{v}/containers/{id}/json", "", 200)
# A bounded window, so the event stream ends at once.
EVENTS = Request("events", "GET", "/v{v}/events", "since=1&until=2", 200)

ADMITTED = (PING, VERSION, CONTAINER_LIST, INSPECT, EVENTS)

REFUSED = (
    # Only the versioned version is a discovery read; the unversioned one stays refused.
    Request("unversioned-version", "GET", "/version", "", 403),
    Request("export", "GET", "/v{v}/containers/{id}/export", "", 403),
    Request("archive", "GET", "/v{v}/containers/{id}/archive", "path=/", 403),
    Request("logs", "GET", "/v{v}/containers/{id}/logs", "stdout=1", 403),
    Request("info", "GET", "/v{v}/info", "", 403),
    # A container create with an empty body: harmless if it ever got through.
    Request("create", "POST", "/v{v}/containers/create", "", 405),
)

REQUESTS = ADMITTED + REFUSED


def api_version_from_headers(wget_stderr: str) -> str | None:
    """The `Api-Version` header busybox `wget -S` printed, or None."""
    match = _API_VERSION.search(wget_stderr)
    return match.group(1) if match else None
