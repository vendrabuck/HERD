"""Traefik's discovery through the socket proxy, on a running stack (issue #1424).

The repo-root guard tests/unit/test_socket_proxy_guard.py pins the compose files and
the allowlist text; this checks what Docker built from them and what the proxy does
with real requests, without changing anything:

- every router the compose labels declare answers through the gateway, so Traefik
  discovered every routed service through the proxy;
- Traefik's container has no Docker socket;
- from Traefik, the proxy answers the discovery reads (ping, version, the container
  list, the inspect of one container by its id, and a bounded window of events) and
  refuses the rest: a GET of the unversioned version, of a container's export,
  archive, or logs, or of the daemon's info, is 403, and a POST (a container create,
  harmless if it ever got through) is 405, the proxy's own answers, not the daemon's;
- from auth, a service on herd-net only, the name `socket-proxy` does not resolve.

Every proxy request is a row of tests/integration/_socket_proxy_requests.py, with the
status it expects; tests/unit/test_socket_proxy_requests.py checks each row against the
proxy's allowlist without a stack. The API version is read from the `Api-Version`
header of the ping answer, since the unversioned `/version` is refused.

The requests from Traefik use its image's busybox `wget`; a status is read from the
`HTTP/1.x <code>` line it prints (with `-S` on success, in its error line otherwise).
The container used for the inspect and the refused export, archive, and logs is the
proxy's own (a scratch image, so even a wrongly allowed export would be small).

Bare `docker compose`, so COMPOSE_PROJECT_NAME from the calling environment picks the
project, as tests/integration/test_restarter_isolation.py does.
"""

from __future__ import annotations

import json
import re
import subprocess

import httpx
import pytest
import yaml

from ._socket_proxy_requests import (
    CONTAINER_LIST,
    EVENTS,
    INSPECT,
    PING,
    REFUSED,
    VERSION,
    Request,
    api_version_from_headers,
)
from .conftest import BASE_URL, REPO_ROOT

_STATUS = re.compile(r"HTTP/1\.[01] (\d{3})")
_ROUTE_RULE = re.compile(r"PathPrefix\(`([^`]*)`\)")

_RESOLVE = (
    "import socket\n"
    "try:\n"
    "    socket.getaddrinfo('socket-proxy', 2375)\n"
    "    print('RESOLVED')\n"
    "except socket.gaierror:\n"
    "    print('UNRESOLVED')\n"
)


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"docker compose not usable from this host: {exc}")


def _exec(service: str, *argv: str) -> subprocess.CompletedProcess[str]:
    return _run(["docker", "compose", "exec", "-T", service, *argv])


def _status(*wget_args: str) -> int:
    """The HTTP status a busybox wget from the traefik container gets."""
    result = _exec("traefik", "wget", "-S", "-T", "10", "-O", "/dev/null", *wget_args)
    match = _STATUS.search(result.stdout + result.stderr)
    assert match, (result.stdout, result.stderr)
    return int(match.group(1))


def _body(url: str) -> str:
    result = _exec("traefik", "wget", "-q", "-T", "10", "-O", "-", url)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _routes() -> dict[str, str]:
    """Router name to path prefix, from the base compose file's traefik labels."""
    services = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]
    routes = {}
    for service in services.values():
        for label in (service or {}).get("labels") or []:
            key, _, value = str(label).partition("=")
            parts = key.split(".")
            if parts[:3] == ["traefik", "http", "routers"] and parts[-1] == "rule":
                routes[parts[3]] = _ROUTE_RULE.fullmatch(value).group(1)
    return routes


@pytest.fixture(scope="module")
def api_version() -> str:
    """The daemon's API version, from the `Api-Version` header of the ping answer."""
    ping = PING.url("", "")
    result = _exec("traefik", "wget", "-S", "-q", "-T", "10", "-O", "/dev/null", ping)
    assert result.returncode == 0, result.stderr
    version = api_version_from_headers(result.stderr)
    assert version is not None, result.stderr
    return version


@pytest.fixture(scope="module")
def proxy_id() -> str:
    short = _run(["docker", "compose", "ps", "-q", "socket-proxy"])
    assert short.returncode == 0 and short.stdout.strip(), short.stderr
    full = _run(["docker", "inspect", "--format", "{{.Id}}", short.stdout.split()[0]])
    assert full.returncode == 0, full.stderr
    cid = full.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", cid), cid
    return cid


def test_every_router_answers_through_the_gateway():
    routes = _routes()
    assert "frontend" in routes and "auth" in routes, routes
    origin = BASE_URL.rsplit("/api", 1)[0]
    with httpx.Client(verify=False, timeout=10.0) as client:
        for name, prefix in sorted(routes.items()):
            if prefix == "/":
                resp = client.get(f"{origin}/")
                assert resp.status_code == 200, (name, resp.status_code)
                assert "<html" in resp.text.lower(), name
                continue
            resp = client.get(f"{origin}{prefix}/health")
            assert resp.status_code == 200, (name, prefix, resp.status_code, resp.text[:200])
            assert resp.json()["status"] == "ok", (name, resp.text[:200])


def test_traefik_holds_no_docker_socket():
    check = _exec(
        "traefik",
        "sh",
        "-c",
        "test ! -e /var/run/docker.sock && test ! -e /run/docker.sock && echo ABSENT",
    )
    assert check.stdout.strip() == "ABSENT", check.stderr


def test_the_proxy_answers_the_discovery_reads(api_version, proxy_id):
    assert _status(PING.url(api_version, proxy_id)) == PING.status
    assert _status(VERSION.url(api_version, proxy_id)) == VERSION.status
    listed = json.loads(_body(CONTAINER_LIST.url(api_version, proxy_id)))
    assert proxy_id in {c["Id"] for c in listed}
    inspected = json.loads(_body(INSPECT.url(api_version, proxy_id)))
    assert inspected["Id"] == proxy_id
    assert _status(EVENTS.url(api_version, proxy_id)) == EVENTS.status


@pytest.mark.parametrize("req", REFUSED, ids=lambda r: r.name)
def test_the_proxy_refuses_each_request_discovery_does_not_make(
    api_version, proxy_id, req: Request
):
    post = ["--header", "Content-Type: application/json", "--post-data", "{}"]
    extra = post if req.method == "POST" else []
    assert _status(*extra, req.url(api_version, proxy_id)) == req.status


def test_a_herd_net_only_service_cannot_resolve_the_proxy():
    probe = _exec("auth", "python", "-c", _RESOLVE)
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "UNRESOLVED"
