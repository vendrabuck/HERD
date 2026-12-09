"""Static pin: Traefik reads Docker only through a GET-only socket proxy (issue #1424).

Traefik terminates TLS and parses every outside request, and it needs Docker only for
label discovery. Since issue #1424 it mounts no Docker socket (the socket-holder set is
pinned by tests/unit/test_restarter_compose_guard.py); its Docker provider talks to the
`socket-proxy` service (`wollomatic/socket-proxy`, owner decision 2026-12-05), which holds
the socket and forwards only the GET requests discovery makes. This guard pins that
wiring in every root compose file a stack reads: `docker-compose.yml` (every stack),
`docker-compose.override.yml` (dev, gate, CI), `docker-compose.ai-mock.yml` (the gates,
CI integration, the nightly), and `docker-compose.stack.yml` (an extra stack).

No stack, no Docker, no registry: the files are read as YAML (compose's `!override` and
`!reset` tags read through tests/unit/test_compose_ports.py's loader).

What is checked:

- The allowlist. The base file's proxy command is exactly PROXY_COMMAND, so the one
  `-allow` flag is `-allowGET`, its expression is ALLOW_GET character for character,
  and no flag enables per-container label allowlists, a Unix-socket endpoint, or
  another listener. The expression is then judged by what it admits, the way the proxy
  applies it (a search with `^` + expression + `$`, so an ungrouped `|` would leave a
  side unanchored, against the request path without its query):
  of the Docker Engine API paths in ENGINE_PATHS, under several API versions, it
  admits exactly the five discovery calls (ping, version, container list, container
  inspect by a 64-hex id, events), and it refuses every path in REFUSED_PATHS (export,
  archive, logs, a name or a short id instead of the id, a trailing segment, a newline).
  The expression uses only groups, alternation, classes, an escaped dot, `+`, and
  `{64}`, which mean the same in Go's RE2 and in Python's `re`.
- The proxy's definition in the base file: the image is `wollomatic/socket-proxy` with a
  `MAJOR.MINOR.PATCH` tag of at least FIRST_FIXED (outside GHSA-c7vj-4cqh-8cv9) and a
  `sha256` digest; it runs as `0:0`; it mounts exactly the host's
  `/var/run/docker.sock` at `/var/run/docker.sock`, read-only; its networks are exactly
  `herd-sock`; `read_only: true`, a `cap_drop` with `ALL` in any letter case, and a
  `no-new-privileges` entry; its health check is the image's `/healthcheck`. In no
  file does it set any key of PROXY_FORBIDDEN (no environment, which could add an
  allowlist, no entrypoint, no published or exposed port, no profile, no
  `container_name`, no `userns_mode`) or carry a `traefik.*` label; the other three
  files give it only `logging` and `labels`.
- Traefik: the base file's command has exactly one `--providers.docker.endpoint`, and
  it is `tcp://socket-proxy:` with the proxy's `-proxyport`; Traefik is on `herd-sock`
  and waits for the proxy to be healthy; in no file does it set an environment
  variable whose name starts with `DOCKER_` (the Docker client reads `DOCKER_HOST`
  after the endpoint flag, so it would override it) or a `container_name`; the other
  three files give it only `logging`, `labels`, and `ports`.
- `herd-sock`: the services that list it, over all four files, are exactly {traefik,
  socket-proxy}; the base file declares it `internal: true`; every file that declares
  it leaves `internal` unset or true and sets neither `external` nor `name`; no other
  network has a `name` that is `herd-sock` or ends in `_herd-sock`. No service in any
  of the four files has a `network_mode` of `service:traefik` or
  `service:socket-proxy`, or one that starts with `container:` (whatever follows),
  since such a service shares a member's network stack and so its address, which
  `-allowfrom` admits, without listing `herd-sock`.
- Dependabot: a `docker-compose` block of `.github/dependabot.yml` tracks the proxy
  image (read with tests/unit/test_dependabot_runtime_majors.py's `tracked_images`),
  and the first such block has no `ignore` entry whose `dependency-name` matches the
  image (`fnmatch`, so a `*` counts) with neither `update-types` nor `versions`
  (which would ignore every update).

Limits:

- The proxy's own behavior (its anchoring, its 405 for a method with no `-allow` flag,
  its 403 for a path that does not match, its address check) is read from its source
  at 1.14.0, not run; tests/integration/test_socket_proxy.py checks it on a running
  stack.
- Which requests Traefik makes was read from its source (v3.8.0, moby client v0.6.0:
  HEAD `/_ping`, falling back to GET when refused, then version, the container list
  with all containers, an inspect of each by id, and the event stream), not observed
  on a daemon here; the integration test proves discovery works through the proxy.
- A variable inside a value (`${X}`) is read as text; files other than the four, an
  `env_file`, and `docker run` are not seen.
"""

from __future__ import annotations

import copy
import fnmatch
import re
from pathlib import Path

import pytest
import yaml

from tests.unit.test_compose_ports import _load_compose_text
from tests.unit.test_dependabot_runtime_majors import DEPENDABOT, tracked_images
from tests.unit.test_image_pins import split_reference

REPO_ROOT = Path(__file__).resolve().parents[2]
FILES = {
    "base": REPO_ROOT / "docker-compose.yml",
    "override": REPO_ROOT / "docker-compose.override.yml",
    "ai-mock": REPO_ROOT / "docker-compose.ai-mock.yml",
    "stack": REPO_ROOT / "docker-compose.stack.yml",
}
OVERLAYS = ("override", "ai-mock", "stack")

PROXY = "socket-proxy"
GATEWAY = "traefik"
SOCK_NETWORK = "herd-sock"
SOCK_MEMBERS = {GATEWAY, PROXY}
PROXY_IMAGE = "wollomatic/socket-proxy"
# GHSA-c7vj-4cqh-8cv9 covers 1.8.0 to 1.12.3; 1.13.0 is the first fixed release.
FIRST_FIXED = (1, 13, 0)
PROXY_PORT = "2375"
SOCKET = "/var/run/docker.sock"

# The one allowlist: ping, and under /v1.<n>/ the version, the container list, the
# inspect of one container by its 64-hex id, and the event stream.
ALLOW_GET = r"(/_ping|/v1\.[0-9]+/(version|containers/json|containers/[0-9a-f]{64}/json|events))"
PROXY_COMMAND = [
    "-listenip=0.0.0.0",
    f"-proxyport={PROXY_PORT}",
    f"-allowfrom={GATEWAY}",
    f"-allowGET={ALLOW_GET}",
    "-allowhealthcheck",
    "-watchdoginterval=60",
    "-stoponwatchdog",
]
PROXY_FORBIDDEN = (
    "build",
    "entrypoint",
    "environment",
    "env_file",
    "ports",
    "expose",
    "profiles",
    "devices",
    "privileged",
    "cap_add",
    "group_add",
    "pid",
    "ipc",
    "network_mode",
    "volumes_from",
    "extends",
    "configs",
    "secrets",
    "container_name",
    "userns_mode",
)
OVERLAY_KEYS = {PROXY: {"logging", "labels"}, GATEWAY: {"logging", "labels", "ports"}}
NO_NEW_PRIVILEGES = {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}

_ID = "0123456789abcdef" * 4
# Docker Engine API endpoints by path, `{id}` a container id; the five discovery
# calls are DISCOVERY. Versioned ones are tried under every VERSIONS prefix.
ENGINE_PATHS = (
    "/version",
    "/info",
    "/_ping",
    "/events",
    "/system/df",
    "/containers/json",
    "/containers/create",
    "/containers/prune",
    "/containers/{id}/json",
    "/containers/{id}/top",
    "/containers/{id}/logs",
    "/containers/{id}/changes",
    "/containers/{id}/export",
    "/containers/{id}/stats",
    "/containers/{id}/resize",
    "/containers/{id}/start",
    "/containers/{id}/stop",
    "/containers/{id}/restart",
    "/containers/{id}/kill",
    "/containers/{id}/update",
    "/containers/{id}/rename",
    "/containers/{id}/pause",
    "/containers/{id}/unpause",
    "/containers/{id}/attach",
    "/containers/{id}/attach/ws",
    "/containers/{id}/wait",
    "/containers/{id}/archive",
    "/containers/{id}/exec",
    "/containers/{id}",
    "/exec/{id}/start",
    "/exec/{id}/json",
    "/images/json",
    "/images/create",
    "/images/{id}/json",
    "/images/{id}/get",
    "/build",
    "/commit",
    "/networks",
    "/networks/{id}",
    "/networks/{id}/connect",
    "/volumes",
    "/volumes/create",
    "/swarm",
    "/nodes",
    "/services",
    "/tasks",
    "/secrets",
    "/configs",
    "/plugins",
    "/session",
    "/distribution/{id}/json",
    "/auth",
)
VERSIONS = ("", "/v1.24", "/v1.44", "/v1.52", "/v1.9")
DISCOVERY = {"/_ping", "/version", "/containers/json", "/containers/{id}/json", "/events"}
REFUSED_PATHS = (
    "/",
    "",
    "/_ping/",
    "/_pingx",
    "/x/_ping",
    "/_ping\n",
    "/v1.52/_ping",
    "/v1.52/version/",
    "/v1.52/version/x",
    "/v1.52/eventsx",
    "/v1.52/events/x",
    "/v1.52/events\n",
    "/v1./version",
    "/v1.x/version",
    "/v1x52/version",
    "/x/v1.52/version",
    "/x/_ping/version",
    "/v2.0/version",
    "/V1.52/version",
    "v1.52/version",
    "//v1.52/version",
    "/v1.52/containers/json/",
    "/v1.52/containers/json/x",
    "/v1.52/containers/traefik/json",
    f"/v1.52/containers/{_ID[:12]}/json",
    f"/v1.52/containers/{_ID[:63]}/json",
    f"/v1.52/containers/{_ID}0/json",
    f"/v1.52/containers/{_ID.upper()}/json",
    f"/v1.52/containers/{_ID}/json/",
    f"/v1.52/containers/{_ID}/json/export",
    f"/v1.52/containers/{_ID}/json/../export",
    f"/v1.52/containers/{_ID}/../{_ID}/json",
    "/v1.52/containers/../images/json",
    f"/v1.52/containers/{_ID}/export",
    f"/v1.52/containers/{_ID}/archive",
    f"/v1.52/containers/{_ID}/logs",
)


def _load(path: Path) -> dict:
    return _load_compose_text(path.read_text())


def _files() -> dict[str, dict]:
    return {label: _load(path) for label, path in FILES.items()}


def _services(data: dict) -> dict:
    return {name: (svc or {}) for name, svc in (data.get("services") or {}).items()}


def _networks(service: dict) -> set[str]:
    networks = service.get("networks") or []
    return set(networks) if isinstance(networks, (list, dict)) else {str(networks)}


def _label_names(service: dict) -> list[str]:
    labels = service.get("labels") or []
    if isinstance(labels, dict):
        return [str(key) for key in labels]
    return [str(label).split("=", 1)[0] for label in labels]


def _env_names(service: dict) -> list[str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return [str(key) for key in env]
    return [str(item).split("=", 1)[0] for item in env]


def _mount(entry) -> tuple[str, str, bool]:
    if isinstance(entry, dict):
        return (
            str(entry.get("source", "")),
            str(entry.get("target", "")),
            bool(entry.get("read_only", False)),
        )
    parts = str(entry).split(":")
    mode = parts[2] if len(parts) > 2 else ""
    return parts[0], parts[1] if len(parts) > 1 else "", "ro" in mode.split(",")


def allow_get(files: dict[str, dict]) -> str | None:
    """The expression of the base file's one `-allowGET` flag, or None."""
    command = _services(files["base"]).get(PROXY, {}).get("command") or []
    values = [str(c).split("=", 1)[1] for c in command if str(c).startswith("-allowGET=")]
    return values[0] if len(values) == 1 else None


def admits(expression: str, path: str) -> bool:
    """Whether the proxy admits a GET of `path`.

    The proxy compiles the text `^` + expression + `$` with Go's regexp and searches
    the path with it, so an ungrouped `|` leaves one side unanchored. Go's `$` (no
    multi-line flag) matches only at the end of the text; Python's `$` also matches
    before a final newline, so the same concatenation is searched here with `\\Z`."""
    return re.search("^" + expression + r"\Z", path) is not None


# -- The checks, each returning its problems so the detector tests can feed them --


def allowlist_problems(files: dict[str, dict]) -> list[str]:
    problems = []
    command = _services(files["base"]).get(PROXY, {}).get("command")
    if command != PROXY_COMMAND:
        problems.append(f"base: {PROXY} command is {command!r}, expected {PROXY_COMMAND!r}")
    expression = allow_get(files)
    if expression is None:
        return problems + [f"base: {PROXY} has not exactly one -allowGET flag"]
    admitted = {
        template
        for template in ENGINE_PATHS
        for version in VERSIONS
        if admits(expression, version + template.replace("{id}", _ID))
    }
    if admitted != DISCOVERY:
        problems.append(
            f"-allowGET admits {sorted(admitted)}, expected exactly {sorted(DISCOVERY)}"
        )
    for template in DISCOVERY - {"/_ping"}:
        for version in VERSIONS[1:]:
            if not admits(expression, version + template.replace("{id}", _ID)):
                problems.append(f"-allowGET refuses {version}{template}")
    if not admits(expression, "/_ping"):
        problems.append("-allowGET refuses the unversioned /_ping")
    leaks = [p for p in REFUSED_PATHS if admits(expression, p)]
    if leaks:
        problems.append(f"-allowGET admits {leaks!r}")
    return problems


def proxy_definition_problems(files: dict[str, dict]) -> list[str]:
    problems = []
    proxy = _services(files["base"]).get(PROXY)
    if proxy is None:
        return [f"base: no {PROXY} service"]
    name, tag, digest = split_reference(str(proxy.get("image", "")))
    version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", tag or "")
    if name != PROXY_IMAGE or version is None or digest is None:
        problems.append(f"base: {PROXY} image is {proxy.get('image')!r}")
    elif tuple(int(part) for part in version.groups()) < FIRST_FIXED:
        problems.append(f"base: {PROXY} image {tag} is inside GHSA-c7vj-4cqh-8cv9")
    if str(proxy.get("user")) != "0:0":
        problems.append(f"base: {PROXY} user is {proxy.get('user')!r}")
    mounts = [_mount(v) for v in proxy.get("volumes") or []]
    if mounts != [(SOCKET, SOCKET, True)]:
        problems.append(f"base: {PROXY} mounts {proxy.get('volumes')!r}")
    if _networks(proxy) != {SOCK_NETWORK}:
        problems.append(f"base: {PROXY} networks are {sorted(_networks(proxy))}")
    if proxy.get("read_only") is not True:
        problems.append(f"base: {PROXY} read_only is not true")
    cap_drop = proxy.get("cap_drop") or []
    if not isinstance(cap_drop, list) or "ALL" not in {str(c).upper() for c in cap_drop}:
        problems.append(f"base: {PROXY} cap_drop is {cap_drop!r}")
    if not NO_NEW_PRIVILEGES & {str(o) for o in proxy.get("security_opt") or []}:
        problems.append(f"base: {PROXY} lacks no-new-privileges")
    if (proxy.get("healthcheck") or {}).get("test") != ["CMD", "/healthcheck"]:
        problems.append(f"base: {PROXY} health check is {proxy.get('healthcheck')!r}")
    for label, data in files.items():
        service = _services(data).get(PROXY)
        if service is None:
            continue
        for key in PROXY_FORBIDDEN:
            if key in service:
                problems.append(f"{label}: {PROXY} sets {key}")
        gateway_labels = [n for n in _label_names(service) if n.startswith("traefik.")]
        if gateway_labels:
            problems.append(f"{label}: {PROXY} has traefik labels {gateway_labels}")
    return problems


def gateway_problems(files: dict[str, dict]) -> list[str]:
    problems = []
    gateway = _services(files["base"]).get(GATEWAY, {})
    endpoints = [
        str(c).split("=", 1)[1]
        for c in gateway.get("command") or []
        if str(c).startswith("--providers.docker.endpoint=")
    ]
    if endpoints != [f"tcp://{PROXY}:{PROXY_PORT}"]:
        problems.append(f"base: {GATEWAY} Docker endpoints are {endpoints!r}")
    if SOCK_NETWORK not in _networks(gateway):
        problems.append(f"base: {GATEWAY} is not on {SOCK_NETWORK}")
    depends = gateway.get("depends_on") or {}
    condition = (depends.get(PROXY) or {}).get("condition") if isinstance(depends, dict) else None
    if condition != "service_healthy":
        problems.append(f"base: {GATEWAY} does not wait for a healthy {PROXY}")
    for label, data in files.items():
        service = _services(data).get(GATEWAY)
        if service is None:
            continue
        docker_env = [n for n in _env_names(service) if n.upper().startswith("DOCKER_")]
        if docker_env:
            problems.append(f"{label}: {GATEWAY} sets {docker_env}")
        if "container_name" in service:
            problems.append(f"{label}: {GATEWAY} sets container_name")
    for label in OVERLAYS:
        for name, allowed in OVERLAY_KEYS.items():
            extra = set(_services(files[label]).get(name, {})) - allowed
            if extra:
                problems.append(f"{label}: {name} sets {sorted(extra)}")
    return problems


def sock_network_problems(files: dict[str, dict]) -> list[str]:
    problems = []
    members = {
        name
        for data in files.values()
        for name, service in _services(data).items()
        if SOCK_NETWORK in _networks(service)
    }
    if members != SOCK_MEMBERS:
        problems.append(f"{SOCK_NETWORK} members are {sorted(members)}")
    shared = {f"service:{member}" for member in SOCK_MEMBERS}
    for label, data in files.items():
        for name, service in _services(data).items():
            mode = str(service.get("network_mode", ""))
            if mode in shared or mode.startswith("container:"):
                problems.append(f"{label}: {name} has network_mode {mode}")
    base_net = (files["base"].get("networks") or {}).get(SOCK_NETWORK)
    if not isinstance(base_net, dict) or base_net.get("internal") is not True:
        problems.append(f"base: {SOCK_NETWORK} is not declared internal: true")
    for label, data in files.items():
        for name, declared in (data.get("networks") or {}).items():
            declared = declared or {}
            alias = str(declared.get("name", ""))
            if name != SOCK_NETWORK and (
                alias == SOCK_NETWORK or alias.endswith("_" + SOCK_NETWORK)
            ):
                problems.append(f"{label}: network {name} is named {alias}")
            if name != SOCK_NETWORK:
                continue
            if declared.get("internal", True) is not True:
                problems.append(f"{label}: {SOCK_NETWORK} internal is {declared.get('internal')!r}")
            for key in ("external", "name"):
                if key in declared:
                    problems.append(f"{label}: {SOCK_NETWORK} sets {key}")
    return problems


def dependabot_problems(config: dict) -> list[str]:
    for block in config.get("updates") or []:
        if block.get("package-ecosystem") != "docker-compose":
            continue
        if PROXY_IMAGE not in tracked_images(block):
            continue
        for entry in block.get("ignore") or []:
            if fnmatch.fnmatch(PROXY_IMAGE, str(entry.get("dependency-name"))) and not (
                "update-types" in entry or "versions" in entry
            ):
                return [f"Dependabot ignores every update of {PROXY_IMAGE}"]
        return []
    return [f"no docker-compose block of Dependabot tracks {PROXY_IMAGE}"]


CHECKS = (allowlist_problems, proxy_definition_problems, gateway_problems, sock_network_problems)


# -- The real files --


@pytest.fixture(scope="module")
def files():
    return _files()


def test_the_proxy_admits_only_the_discovery_reads(files):
    assert allowlist_problems(files) == []


def test_the_allowlist_string_is_pinned_exactly(files):
    assert allow_get(files) == ALLOW_GET


def test_the_proxy_holds_the_socket_read_only_and_hardened(files):
    assert proxy_definition_problems(files) == []


def test_traefik_reads_docker_only_through_the_proxy(files):
    assert gateway_problems(files) == []


def test_only_traefik_and_the_proxy_join_the_internal_herd_sock(files):
    assert sock_network_problems(files) == []


def test_dependabot_tracks_the_proxy_image():
    assert dependabot_problems(yaml.safe_load(DEPENDABOT.read_text())) == []


@pytest.mark.parametrize(
    ("path", "admitted"),
    [
        ("/_ping", True),
        ("/v1.52/version", True),
        ("/v1.44/containers/json", True),
        (f"/v1.52/containers/{_ID}/json", True),
        ("/v1.52/events", True),
        (f"/v1.52/containers/{_ID}/export", False),
        (f"/v1.52/containers/{_ID}/archive", False),
        ("/v1.52/info", False),
        ("/_ping\n", False),
    ],
)
def test_admits_reads_the_expression_as_the_proxy_anchors_it(path, admitted):
    assert admits(ALLOW_GET, path) is admitted


# -- Detector tests: each check fails on a broken file and passes an honest change --


def _mutated(mutate):
    files = copy.deepcopy(_files())
    mutate(files)
    return files


def _svc(files: dict, label: str, name: str) -> dict:
    services = files[label].setdefault("services", {})
    if services.get(name) is None:
        services[name] = {}
    return services[name]


def _set(files, label, name, key, value):
    _svc(files, label, name)[key] = value


def _command(files) -> list:
    return files["base"]["services"][PROXY]["command"]


def _replace_flag(files, prefix, value):
    command = _command(files)
    index = next(i for i, c in enumerate(command) if c.startswith(prefix))
    command[index] = value


def _gateway_command(files) -> list:
    return files["base"]["services"][GATEWAY]["command"]


def _net(files, label, name, value):
    if files[label].get("networks") is None:
        files[label]["networks"] = {}
    files[label]["networks"][name] = value


BROKEN = {
    "allow-post": (allowlist_problems, lambda f: _command(f).append("-allowPOST=/.*")),
    "allow-head-ping": (allowlist_problems, lambda f: _command(f).append("-allowHEAD=/_ping")),
    "allow-get-everything": (
        allowlist_problems,
        lambda f: _replace_flag(f, "-allowGET=", "-allowGET=.*"),
    ),
    "readme-traefik-example": (
        allowlist_problems,
        lambda f: _replace_flag(
            f, "-allowGET=", r"-allowGET=/v1\..{1,2}/(version|containers/.*|events.*)"
        ),
    ),
    "any-id-segment": (
        allowlist_problems,
        lambda f: _replace_flag(
            f,
            "-allowGET=",
            r"-allowGET=(/_ping|/v1\.[0-9]+/(version|containers/json|containers/[^/]+/json|events))",
        ),
    ),
    "ungrouped-alternation": (
        allowlist_problems,
        lambda f: _replace_flag(
            f,
            "-allowGET=",
            r"-allowGET=/_ping|/v1\.[0-9]+/(version|containers/json|containers/[0-9a-f]{64}/json|events)",
        ),
    ),
    "unescaped-version-dot": (
        allowlist_problems,
        lambda f: _replace_flag(
            f,
            "-allowGET=",
            r"-allowGET=(/_ping|/v1.[0-9]+/(version|containers/json|containers/[0-9a-f]{64}/json|events))",
        ),
    ),
    "events-with-a-tail": (
        allowlist_problems,
        lambda f: _replace_flag(
            f,
            "-allowGET=",
            r"-allowGET=(/_ping|/v1\.[0-9]+/(version|containers/json|containers/[0-9a-f]{64}/json|events.*))",
        ),
    ),
    "info-added": (
        allowlist_problems,
        lambda f: _replace_flag(
            f,
            "-allowGET=",
            r"-allowGET=(/_ping|/v1\.[0-9]+/(version|info|containers/json|containers/[0-9a-f]{64}/json|events))",
        ),
    ),
    "inspect-dropped": (
        allowlist_problems,
        lambda f: _replace_flag(
            f, "-allowGET=", r"-allowGET=(/_ping|/v1\.[0-9]+/(version|containers/json|events))"
        ),
    ),
    "second-allow-get": (allowlist_problems, lambda f: _command(f).append("-allowGET=/info")),
    "label-allowlists": (
        allowlist_problems,
        lambda f: _command(f).append("-proxycontainername=socket-proxy"),
    ),
    "allow-from-everyone": (
        allowlist_problems,
        lambda f: _replace_flag(f, "-allowfrom=", "-allowfrom=0.0.0.0/0"),
    ),
    "environment-allowlist": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "environment", {"SP_ALLOW_POST": ".*"}),
    ),
    "environment-in-override": (
        proxy_definition_problems,
        lambda f: _set(f, "override", PROXY, "environment", ["SP_ALLOW_DELETE=.*"]),
    ),
    "entrypoint-replaced": (
        proxy_definition_problems,
        lambda f: _set(f, "ai-mock", PROXY, "entrypoint", ["/bin/sh"]),
    ),
    "proxy-port-published": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "ports", ["127.0.0.1:2375:2375"]),
    ),
    "proxy-in-a-profile": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "profiles", ["docker"]),
    ),
    "proxy-routed": (
        proxy_definition_problems,
        lambda f: _set(f, "stack", PROXY, "labels", ["traefik.enable=true"]),
    ),
    "proxy-image-unpinned": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "image", "wollomatic/socket-proxy:1.14.0"),
    ),
    "proxy-image-floating": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "image", "wollomatic/socket-proxy:1@sha256:" + "a" * 64),
    ),
    "proxy-image-in-the-advisory-range": (
        proxy_definition_problems,
        lambda f: _set(
            f, "base", PROXY, "image", "wollomatic/socket-proxy:1.12.3@sha256:" + "a" * 64
        ),
    ),
    "proxy-image-other-vendor": (
        proxy_definition_problems,
        lambda f: _set(
            f, "base", PROXY, "image", "tecnativa/docker-socket-proxy:0.3.0@sha256:" + "a" * 64
        ),
    ),
    "proxy-image-user-without-the-socket-group": (
        proxy_definition_problems,
        lambda f: f["base"]["services"][PROXY].pop("user"),
    ),
    "proxy-mounts-a-parent": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "volumes", ["/var/run:/var/run:ro"]),
    ),
    "proxy-socket-writable": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "volumes", [f"{SOCKET}:{SOCKET}"]),
    ),
    "proxy-second-mount": (
        proxy_definition_problems,
        lambda f: f["base"]["services"][PROXY]["volumes"].append("herd-config:/etc/herd:ro"),
    ),
    "proxy-on-herd-net": (
        proxy_definition_problems,
        lambda f: f["base"]["services"][PROXY]["networks"].append("herd-net"),
    ),
    "proxy-writable-root": (
        proxy_definition_problems,
        lambda f: f["base"]["services"][PROXY].pop("read_only"),
    ),
    "proxy-keeps-capabilities": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "cap_drop", ["NET_RAW"]),
    ),
    "proxy-no-nnp": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "security_opt", []),
    ),
    "proxy-privileged-in-override": (
        proxy_definition_problems,
        lambda f: _set(f, "override", PROXY, "privileged", True),
    ),
    "proxy-health-check-dropped": (
        proxy_definition_problems,
        lambda f: f["base"]["services"][PROXY].pop("healthcheck"),
    ),
    "gateway-back-on-the-socket": (
        gateway_problems,
        lambda f: _gateway_command(f).__setitem__(
            _gateway_command(f).index(f"--providers.docker.endpoint=tcp://{PROXY}:{PROXY_PORT}"),
            "--providers.docker.endpoint=unix:///var/run/docker.sock",
        ),
    ),
    "gateway-second-endpoint": (
        gateway_problems,
        lambda f: _gateway_command(f).append("--providers.docker.endpoint=tcp://other:2375"),
    ),
    "gateway-docker-host": (
        gateway_problems,
        lambda f: _set(f, "override", GATEWAY, "environment", {"DOCKER_HOST": "tcp://x:2375"}),
    ),
    "gateway-docker-host-list-form": (
        gateway_problems,
        lambda f: _set(f, "base", GATEWAY, "environment", ["docker_host=unix:///s"]),
    ),
    "gateway-command-in-override": (
        gateway_problems,
        lambda f: _set(f, "override", GATEWAY, "command", ["--log.level=DEBUG"]),
    ),
    "gateway-volumes-in-stack": (
        gateway_problems,
        lambda f: _set(f, "stack", GATEWAY, "volumes", ["./x:/x:ro"]),
    ),
    "gateway-off-herd-sock": (
        gateway_problems,
        lambda f: f["base"]["services"][GATEWAY]["networks"].remove(SOCK_NETWORK),
    ),
    "gateway-does-not-wait": (
        gateway_problems,
        lambda f: f["base"]["services"][GATEWAY]["depends_on"].pop(PROXY),
    ),
    "proxy-command-in-ai-mock": (
        gateway_problems,
        lambda f: _set(f, "ai-mock", PROXY, "command", ["-allowGET=.*"]),
    ),
    "auth-joins-herd-sock": (
        sock_network_problems,
        lambda f: f["base"]["services"]["auth"]["networks"].append(SOCK_NETWORK),
    ),
    "config-joins-herd-sock-in-override": (
        sock_network_problems,
        lambda f: _set(f, "override", "config", "networks", [SOCK_NETWORK]),
    ),
    "herd-sock-not-internal": (
        sock_network_problems,
        lambda f: f["base"]["networks"][SOCK_NETWORK].pop("internal"),
    ),
    "herd-sock-internal-false-in-stack": (
        sock_network_problems,
        lambda f: _net(f, "stack", SOCK_NETWORK, {"internal": False}),
    ),
    "herd-sock-external": (
        sock_network_problems,
        lambda f: f["base"]["networks"][SOCK_NETWORK].__setitem__("external", True),
    ),
    "herd-sock-renamed": (
        sock_network_problems,
        lambda f: f["base"]["networks"][SOCK_NETWORK].__setitem__("name", "shared"),
    ),
    "another-network-named-project-herd-sock": (
        sock_network_problems,
        lambda f: _net(f, "override", "side", {"name": "${COMPOSE_PROJECT_NAME}_herd-sock"}),
    ),
    "service-shares-traefiks-network": (
        sock_network_problems,
        lambda f: _set(f, "override", "auth", "network_mode", f"service:{GATEWAY}"),
    ),
    "new-service-shares-the-proxys-network": (
        sock_network_problems,
        lambda f: f["stack"]["services"].__setitem__(
            "sidecar", {"image": "x:1.2.3", "network_mode": f"service:{PROXY}"}
        ),
    ),
    "service-shares-a-container-network": (
        sock_network_problems,
        lambda f: _set(f, "ai-mock", "frontend", "network_mode", "container:herd-traefik-1"),
    ),
    "service-shares-a-container-network-by-id": (
        sock_network_problems,
        lambda f: _set(f, "base", "auth", "network_mode", "container:" + "f" * 64),
    ),
    "proxy-container-name": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "container_name", "socket-proxy"),
    ),
    "proxy-container-name-in-stack": (
        proxy_definition_problems,
        lambda f: _set(f, "stack", PROXY, "container_name", "traefik"),
    ),
    "gateway-container-name": (
        gateway_problems,
        lambda f: _set(f, "base", GATEWAY, "container_name", "traefik"),
    ),
    "proxy-userns-mode": (
        proxy_definition_problems,
        lambda f: _set(f, "base", PROXY, "userns_mode", "host"),
    ),
    "proxy-userns-mode-in-override": (
        proxy_definition_problems,
        lambda f: _set(f, "override", PROXY, "userns_mode", "host"),
    ),
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_each_check_fails_on_a_broken_file(case):
    check, mutate = BROKEN[case]
    assert check(_mutated(mutate)) != []


HONEST = {
    "proxy-image-bumped": lambda f: _set(
        f, "base", PROXY, "image", "wollomatic/socket-proxy:1.15.2@sha256:" + "b" * 64
    ),
    "proxy-image-first-fixed": lambda f: _set(
        f, "base", PROXY, "image", "wollomatic/socket-proxy:1.13.0@sha256:" + "c" * 64
    ),
    "proxy-socket-long-syntax": lambda f: _set(
        f,
        "base",
        PROXY,
        "volumes",
        [{"type": "bind", "source": SOCKET, "target": SOCKET, "read_only": True}],
    ),
    "proxy-networks-as-a-mapping": lambda f: _set(
        f, "base", PROXY, "networks", {SOCK_NETWORK: {"aliases": ["docker"]}}
    ),
    "proxy-nnp-short-form": lambda f: _set(f, "base", PROXY, "security_opt", ["no-new-privileges"]),
    "proxy-cap-drop-lower-case": lambda f: _set(f, "base", PROXY, "cap_drop", ["all"]),
    "proxy-healthcheck-interval": lambda f: f["base"]["services"][PROXY]["healthcheck"].update(
        {"interval": "5s"}
    ),
    "override-proxy-logging": lambda f: _set(
        f, "override", PROXY, "logging", {"driver": "json-file"}
    ),
    "gateway-gains-a-flag": lambda f: _gateway_command(f).append("--log.format=json"),
    "gateway-other-environment": lambda f: _set(f, "base", GATEWAY, "environment", {"TZ": "UTC"}),
    "gateway-networks-as-a-mapping": lambda f: _set(
        f, "base", GATEWAY, "networks", {"herd-net": None, SOCK_NETWORK: None}
    ),
    "new-service-on-herd-net": lambda f: f["base"]["services"].__setitem__(
        "newsvc", {"image": "x:1.2.3", "networks": ["herd-net"]}
    ),
    "override-redeclares-herd-sock-empty": lambda f: _net(f, "override", SOCK_NETWORK, None),
    "another-network-with-its-own-name": lambda f: _net(f, "base", "side", {"name": "herd-side"}),
    "a-service-on-the-host-network": lambda f: f["base"]["services"].__setitem__(
        "probe", {"image": "x:1.2.3", "network_mode": "host"}
    ),
    "a-service-shares-another-services-network": lambda f: f["base"]["services"].__setitem__(
        "probe", {"image": "x:1.2.3", "network_mode": "service:auth"}
    ),
    "a-service-with-no-network": lambda f: f["base"]["services"].__setitem__(
        "probe", {"image": "x:1.2.3", "network_mode": "none"}
    ),
    "another-service-with-a-container-name": lambda f: _set(
        f, "base", "auth", "container_name", "herd-auth"
    ),
    "another-service-with-a-userns-mode": lambda f: _set(f, "base", "auth", "userns_mode", "host"),
}


@pytest.mark.parametrize("case", sorted(HONEST))
def test_no_check_fails_on_an_honest_change(case):
    files = _mutated(HONEST[case])
    for check in CHECKS:
        assert check(files) == [], check.__name__


def _dependabot() -> dict:
    return yaml.safe_load(DEPENDABOT.read_text())


def _compose_block(config: dict) -> dict:
    return next(b for b in config["updates"] if b["package-ecosystem"] == "docker-compose")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.__setitem__(
            "updates", [b for b in c["updates"] if b["package-ecosystem"] != "docker-compose"]
        ),
        lambda c: _compose_block(c).__setitem__("directories", ["/infra/ldap-test"]),
        lambda c: _compose_block(c)["ignore"].append({"dependency-name": PROXY_IMAGE}),
        lambda c: _compose_block(c)["ignore"].append({"dependency-name": "wollomatic/*"}),
    ],
    ids=["no-compose-block", "root-not-tracked", "every-update-ignored", "ignored-by-wildcard"],
)
def test_the_dependabot_check_fails_when_the_proxy_is_not_kept_current(mutate):
    config = _dependabot()
    mutate(config)
    assert dependabot_problems(config) != []


def test_the_dependabot_check_passes_a_major_ignore():
    config = _dependabot()
    _compose_block(config)["ignore"].append(
        {"dependency-name": PROXY_IMAGE, "update-types": ["version-update:semver-major"]}
    )
    assert dependabot_problems(config) == []
