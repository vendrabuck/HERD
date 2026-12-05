"""Regression pin for issue #708 and the NATS/Postgres loopback-exposure hardening
that followed it: any host port the BASE compose file publishes, other than
Traefik's plain HTTP/HTTPS (80/443), must bind loopback only. `make prod` uses
only this file, so a wide bind here is reachable from the LAN or the open
internet on a host with no firewall in front of it, regardless of whether the
service behind it authenticates. The dev override must not add a second
binding for the Traefik dashboard: compose merges port lists, so a wide entry
there would leave the dev stack binding one container port twice rather than
replacing the loopback bind. Docker's published ports bypass a host firewall
policy, which is why this is pinned in the file rather than left to the
operator.

Issue #964 extends the same rule to the dev override: every port
`docker-compose.override.yml` publishes (today only the e2e Selenium Grid on
4444 and its noVNC view on 7900, neither of which authenticates) must bind
loopback too, unless it is listed in DEV_OVERRIDE_WIDE_BY_DESIGN with a reason.

Issue #1256 publishes Traefik's 80 and 443 on `${HERD_GATEWAY_BIND:-0.0.0.0}`,
so an operator can serve the gateway on one host address only. Those two
entries must carry exactly that host, and no other port entry in either file may
use the knob (it would let one setting widen a loopback-only port).

Every HOST port any compose file publishes is a variable (so a second stack can
run beside the first on ports of its own, `make stack-up`): PUBLISHED_PORTS below
names, for each (file, service, container port), its host address, its variable,
and its default, the port the entry published before it had a variable. Checked
three ways: the files' text holds exactly those entries, each host port written
`${VAR:-default}` and no entry outside the table; `docker compose config` of every
compose-file combination the Makefile uses, with no variable set, publishes exactly
the defaults and renders the same configuration as a copy of the files in which
each port variable is replaced by its default (the files as they were before the
variables); and with every variable set, only the published ports change. The
container ports and the host addresses never take a variable here (Postgres, NATS,
the dashboard, and Selenium stay literally on 127.0.0.1).
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
DEV_OVERRIDE = REPO_ROOT / "docker-compose.override.yml"

DASHBOARD_PORT = 8080

# The host address of Traefik's HTTP and HTTPS entries (issue #1256), verbatim.
GATEWAY_BIND_HOST = "${HERD_GATEWAY_BIND:-0.0.0.0}"
GATEWAY_BIND_VAR = "HERD_GATEWAY_BIND"
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
REAL_DOCKER = shutil.which("docker")


def _compose_available() -> bool:
    if REAL_DOCKER is None:
        return False
    probe = subprocess.run([REAL_DOCKER, "compose", "version"], capture_output=True, timeout=30)
    return probe.returncode == 0


HAS_COMPOSE = _compose_available()

# Traefik's own plain HTTP/HTTPS listeners are the one deliberately wide
# binding in the base file: the whole point of the gateway is to be reachable.
# Every other published host port must be loopback-only.
WIDE_BY_DESIGN = {("traefik", "80"), ("traefik", "443")}

# The dev override's own allow list of deliberately wide host ports, as
# (service, container port) pairs. It is EMPTY on purpose: the override adds
# no Traefik ports (80/443 come from the base file and are covered above), and
# the only ports it publishes are Selenium's 4444 (an unauthenticated WebDriver
# endpoint) and 7900 (noVNC), both loopback since issue #964. Remote noVNC
# viewing goes through an ssh port-forward, not a wide bind. Adding an entry
# here needs a comment saying why that port must be reachable off the host.
DEV_OVERRIDE_WIDE_BY_DESIGN: set[tuple[str, str]] = set()


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that accepts compose's merge tags (`!override`, `!reset`).

    Compose >= 2.24 lets an override write `ports: !override [...]` to replace
    rather than merge a list (the override's traefik comment suggests exactly
    that). Plain `yaml.safe_load` raises on the unknown tag, which would turn
    the loopback check into a crash instead of a check; this loader reads the
    tagged node as its plain value so the replacement list is still checked.
    """


class Replaced(list):
    """A list a compose file wrote as `!override` or `!reset`: it replaces the list
    the earlier files gave the same key instead of being merged with it."""


class ReplacedMapping(dict):
    """A mapping a compose file wrote as `!override` or `!reset` (a `!reset` of a
    scalar, such as `!reset null`, reads as an empty one): it replaces the mapping the
    earlier files gave the same key instead of being merged with it."""


def _construct_merge_tag(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return Replaced(loader.construct_sequence(node, deep=True))
    if isinstance(node, yaml.MappingNode):
        return ReplacedMapping(loader.construct_mapping(node, deep=True))
    if node.tag == "!reset":
        return ReplacedMapping()
    return loader.construct_scalar(node)


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, _construct_merge_tag)


def _load_compose_text(text: str) -> dict:
    return yaml.load(text, Loader=_ComposeLoader) or {}


def _split_host_port_string(entry: str) -> list[str]:
    """Split a short-form compose port string on ':', except inside a
    ``${VAR:-default}`` shell-style default, whose own ':' is not a field
    separator (e.g. "127.0.0.1:${POSTGRES_PORT:-5433}:5432" is 3 fields, not
    4), or inside a bracketed IPv6 host address ("[::1]:4444:4444"). A naive
    ``str.split(":")`` misparses both.
    """
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in entry:
        if ch in "{[":
            depth += 1
            current.append(ch)
        elif ch in "}]":
            depth -= 1
            current.append(ch)
        elif ch == ":" and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _all_service_ports(compose_path: Path) -> dict[str, list]:
    return _service_ports_from_text(compose_path.read_text())


def _service_ports_from_text(text: str) -> dict[str, list]:
    data = _load_compose_text(text)
    return {
        name: svc.get("ports", [])
        for name, svc in data.get("services", {}).items()
        if svc.get("ports")
    }


def _traefik_ports(compose_path: Path) -> list:
    return _all_service_ports(compose_path).get("traefik", [])


def _host_binding(entry) -> tuple[str | None, str, str]:
    """Return (host_ip, host_port, container_port) for one compose port entry.

    Handles the short string forms ("80:80", "127.0.0.1:8080:8080",
    "127.0.0.1:${POSTGRES_PORT:-5433}:5432", a bare "4444" or YAML integer,
    which publishes on an ephemeral host port on every interface) and the long
    mapping form ({target, published, host_ip}). A "/tcp" or "/udp" suffix is
    dropped from the container port so allow-list keys stay plain numbers.
    host_ip is returned verbatim, so a variable host address such as
    "${BIND:-127.0.0.1}" is NOT treated as loopback: the check fails closed
    on anything that is not literally 127.0.0.1. Port ranges are not used in
    this repo and are not handled.
    """
    if isinstance(entry, dict):
        return (
            entry.get("host_ip"),
            str(entry.get("published", "")),
            str(entry["target"]).split("/", 1)[0],
        )
    parts = _split_host_port_string(str(entry))
    parts[-1] = parts[-1].split("/", 1)[0]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return None, parts[0], parts[1]
    if len(parts) == 1:
        return None, "", parts[0]
    raise AssertionError(f"unexpected compose port entry: {entry!r}")


def _wide_bindings(
    services: dict[str, list], allowed: set[tuple[str, str]]
) -> list[tuple[str, str, str, str]]:
    """Every (service, host_ip, host_port, container_port) that is not bound to
    127.0.0.1 and is not on the given allow list. A missing host_ip reports
    as 0.0.0.0, which is what compose does with it."""
    wide = []
    for service_name, ports in services.items():
        for entry in ports:
            host_ip, host_port, container_port = _host_binding(entry)
            if (service_name, container_port) in allowed:
                continue
            if host_ip != "127.0.0.1":
                wide.append((service_name, host_ip or "0.0.0.0", host_port, container_port))
    return wide


def _dashboard_bindings(compose_path: Path) -> list[tuple[str | None, str, str]]:
    return [
        binding
        for binding in map(_host_binding, _traefik_ports(compose_path))
        if binding[2] == str(DASHBOARD_PORT)
    ]


def test_base_compose_publishes_traefik_dashboard_on_loopback_only():
    bindings = _dashboard_bindings(BASE_COMPOSE)
    assert bindings, "the base compose file no longer publishes the Traefik dashboard"
    for host_ip, host_port, _container in bindings:
        assert host_ip == "127.0.0.1", (
            f"docker-compose.yml publishes the unauthenticated Traefik dashboard as "
            f"{host_ip or '0.0.0.0'}:{host_port}; it must be 127.0.0.1 (issue #708)"
        )


def test_base_compose_still_publishes_traefik_http_and_https():
    """Guard the parser against reading the wrong block: 80 and 443 stay wide."""
    containers = {binding[2] for binding in map(_host_binding, _traefik_ports(BASE_COMPOSE))}
    assert {"80", "443"} <= containers


def test_traefik_http_and_https_publish_on_the_gateway_bind_knob():
    """Issue #1256: both gateway entries carry exactly ${HERD_GATEWAY_BIND:-0.0.0.0}
    as their host address, publish on the gateway port variables whose defaults
    are the container ports, and are the only Traefik entries for 80 and 443."""
    gateway = sorted(
        binding
        for binding in map(_host_binding, _traefik_ports(BASE_COMPOSE))
        if binding[2] in {"80", "443"}
    )
    assert gateway == [
        (GATEWAY_BIND_HOST, "${HERD_GATEWAY_HTTPS_PORT:-443}", "443"),
        (GATEWAY_BIND_HOST, "${HERD_GATEWAY_HTTP_PORT:-80}", "80"),
    ]


def test_no_other_port_entry_uses_the_gateway_bind_knob():
    """The knob widens or narrows the gateway only. On any other entry (the
    dashboard, Postgres, NATS, Selenium) it would let one .env line move a
    loopback-only port onto a routable address."""
    offenders = []
    for path in (BASE_COMPOSE, DEV_OVERRIDE):
        for service_name, ports in _all_service_ports(path).items():
            for entry in ports:
                if GATEWAY_BIND_VAR not in json.dumps(entry):
                    continue
                container_port = _host_binding(entry)[2]
                if path == BASE_COMPOSE and (service_name, container_port) in WIDE_BY_DESIGN:
                    continue
                offenders.append((path.name, service_name, entry))
    assert offenders == []


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize(
    ("bind", "expected_host_ip"),
    [(None, "0.0.0.0"), ("", "0.0.0.0"), ("0.0.0.0", "0.0.0.0"), ("192.0.2.10", "192.0.2.10")],
)
def test_compose_renders_the_gateway_bind_into_traefik_ports(tmp_path, bind, expected_host_ip):
    """Real `docker compose config` (rendering needs no daemon) with an empty
    env file, so a .env in the checkout cannot leak in: unset or empty binds
    every IPv4 interface, a value binds that address, the dashboard stays on
    loopback."""
    env_file = tmp_path / "empty.env"
    env_file.write_text("")
    env = {
        k: v for k, v in os.environ.items() if k not in {"COMPOSE_PROJECT_NAME", GATEWAY_BIND_VAR}
    }
    env["DOCKER_HOST"] = DEAD_DOCKER_HOST
    if bind is not None:
        env[GATEWAY_BIND_VAR] = bind
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(BASE_COMPOSE),
            "-p",
            "herd-bind-test",
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    ports = json.loads(result.stdout)["services"]["traefik"]["ports"]
    rendered = sorted((p["target"], p.get("host_ip"), str(p["published"])) for p in ports)
    assert rendered == [
        (80, expected_host_ip, "80"),
        (443, expected_host_ip, "443"),
        (8080, "127.0.0.1", "8080"),
    ]


def test_dev_override_adds_no_second_dashboard_binding():
    """Port lists merge across compose files, so an 8080 entry here would not
    replace the loopback bind; it would stack a second host binding on the
    same container port. Widening for dev needs `ports: !override`, not an
    extra entry (see the comment in the override's traefik block)."""
    assert _dashboard_bindings(DEV_OVERRIDE) == []


def test_base_compose_publishes_every_port_loopback_only_except_traefik_http_https():
    """NATS (4222, 8222) has no broker authentication, and the Postgres port
    (POSTGRES_PORT, default 5433) is reachable with only a database password
    between it and the network; both used to publish on every interface,
    reachable from the LAN or the open internet with no firewall in front of
    the host. Every published host port in the base compose file, other than
    Traefik's plain 80/443, must be loopback-bound; a new service that adds a
    `ports:` entry without binding it to 127.0.0.1 fails this test rather than
    silently widening the stack's exposure.
    """
    services = _all_service_ports(BASE_COMPOSE)
    assert services, "no service in the base compose file publishes any port"
    unchecked_wide = _wide_bindings(services, WIDE_BY_DESIGN)
    assert not unchecked_wide, (
        "docker-compose.yml publishes these host ports on every interface instead "
        f"of loopback only: {unchecked_wide}"
    )


def test_wide_by_design_allowlist_names_ports_traefik_actually_publishes():
    """Guard the allowlist itself: a stale entry (a port Traefik no longer
    publishes) would silently stop being exercised by the test above."""
    traefik_containers = {
        binding[2] for binding in map(_host_binding, _traefik_ports(BASE_COMPOSE))
    }
    for service_name, container_port in WIDE_BY_DESIGN:
        assert service_name == "traefik", WIDE_BY_DESIGN
        assert container_port in traefik_containers, (
            f"WIDE_BY_DESIGN names traefik container port {container_port}, which "
            "docker-compose.yml no longer publishes"
        )


def test_dev_override_publishes_every_port_loopback_only():
    """Issue #964: the override is what `make up`, `make test-e2e`, and the
    master/everything gate stack all run with, and it used to publish the e2e
    Selenium Grid (4444, unauthenticated WebDriver sessions inside herd-net)
    and its noVNC view (7900) on every interface. Every service in the
    override is enumerated, not only selenium, so a new wide port anywhere in
    the file fails here unless DEV_OVERRIDE_WIDE_BY_DESIGN names it."""
    services = _all_service_ports(DEV_OVERRIDE)
    unchecked_wide = _wide_bindings(services, DEV_OVERRIDE_WIDE_BY_DESIGN)
    assert not unchecked_wide, (
        "docker-compose.override.yml publishes these host ports on every interface "
        f"instead of loopback only: {unchecked_wide}"
    )


def test_dev_override_still_publishes_selenium_grid_and_novnc():
    """Guard the check above against reading nothing: if the override stopped
    publishing ports (or the parser stopped finding them) it would pass
    vacuously. make test-e2e reaches the Grid from the host on 4444."""
    containers = {
        binding[2]
        for binding in map(_host_binding, _all_service_ports(DEV_OVERRIDE).get("selenium", []))
    }
    assert {"4444", "7900"} <= containers


def test_dev_override_allowlist_names_ports_the_override_actually_publishes():
    """Stale-entry guard for DEV_OVERRIDE_WIDE_BY_DESIGN, the twin of the base
    file's: an entry for a port the override no longer publishes would sit
    there ready to wave a future wide bind through unreviewed."""
    published = {
        (service_name, _host_binding(entry)[2])
        for service_name, ports in _all_service_ports(DEV_OVERRIDE).items()
        for entry in ports
    }
    stale = DEV_OVERRIDE_WIDE_BY_DESIGN - published
    assert not stale, f"DEV_OVERRIDE_WIDE_BY_DESIGN names unpublished ports: {stale}"


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("80:80", (None, "80", "80")),
        ("127.0.0.1:8080:8080", ("127.0.0.1", "8080", "8080")),
        ("127.0.0.1:${POSTGRES_PORT:-5433}:5432", ("127.0.0.1", "${POSTGRES_PORT:-5433}", "5432")),
        ("${POSTGRES_PORT:-5433}:5432", (None, "${POSTGRES_PORT:-5433}", "5432")),
        ("${E2E_BIND:-127.0.0.1}:7900:7900", ("${E2E_BIND:-127.0.0.1}", "7900", "7900")),
        (
            "${HERD_GATEWAY_BIND:-0.0.0.0}:443:443",
            ("${HERD_GATEWAY_BIND:-0.0.0.0}", "443", "443"),
        ),
        ("0.0.0.0:4444:4444", ("0.0.0.0", "4444", "4444")),
        ("[::1]:4444:4444", ("[::1]", "4444", "4444")),
        ("127.0.0.1:4444:4444/tcp", ("127.0.0.1", "4444", "4444")),
        ("4444", (None, "", "4444")),
        (4444, (None, "", "4444")),
        ({"target": 4444, "published": 4444}, (None, "4444", "4444")),
        (
            {"target": 7900, "published": "7900", "host_ip": "127.0.0.1", "protocol": "tcp"},
            ("127.0.0.1", "7900", "7900"),
        ),
    ],
)
def test_host_binding_parses_every_compose_port_form(entry, expected):
    assert _host_binding(entry) == expected


def test_host_binding_rejects_an_unrecognised_entry():
    with pytest.raises(AssertionError, match="unexpected compose port entry"):
        _host_binding("1.2.3.4:1:2:3")


@pytest.mark.parametrize(
    "entry",
    [
        "4444:4444",
        "0.0.0.0:4444:4444",
        "4444",
        "${E2E_BIND:-127.0.0.1}:4444:4444",
        "${HERD_GATEWAY_BIND:-0.0.0.0}:4444:4444",
        "[::]:4444:4444",
        {"target": 4444, "published": 4444},
        {"target": 4444, "published": 4444, "host_ip": "0.0.0.0"},
    ],
)
def test_wide_bindings_flags_every_non_loopback_form(entry):
    """The rule fails closed: anything that is not literally 127.0.0.1,
    including a variable host address whose default happens to be loopback,
    is reported."""
    wide = _wide_bindings({"selenium": [entry]}, set())
    assert len(wide) == 1 and wide[0][0] == "selenium" and wide[0][3] == "4444"


def test_wide_bindings_honours_the_allow_list_by_service_and_container_port():
    services = {"traefik": ["80:80"], "other": ["80:80"]}
    assert _wide_bindings(services, {("traefik", "80")}) == [("other", "0.0.0.0", "80", "80")]


def test_wide_bindings_accepts_loopback_in_short_and_long_form():
    services = {
        "selenium": [
            "127.0.0.1:4444:4444",
            {"target": 7900, "published": 7900, "host_ip": "127.0.0.1"},
        ]
    }
    assert _wide_bindings(services, set()) == []


def test_override_merge_tags_load_and_are_still_checked():
    """`ports: !override [...]` must parse (plain safe_load raises on the tag)
    and the replacement list must still be held to the loopback rule."""
    text = (
        "services:\n"
        "  traefik:\n"
        "    ports: !override\n"
        '      - "8080:8080"\n'
        "  selenium:\n"
        "    environment: !reset {}\n"
        "    ports:\n"
        '      - "127.0.0.1:4444:4444"\n'
    )
    services = _service_ports_from_text(text)
    assert _wide_bindings(services, set()) == [("traefik", "0.0.0.0", "8080", "8080")]


# -- every published host port is a variable (a second stack, `make stack-up`) --

LDAP_COMPOSE = REPO_ROOT / "infra" / "ldap-test" / "docker-compose.yml"
OIDC_COMPOSE = REPO_ROOT / "infra" / "oidc-test" / "docker-compose.yml"
NOS_COMPOSE = REPO_ROOT / "infra" / "nos-test" / "docker-compose.yml"
AI_MOCK_COMPOSE = REPO_ROOT / "docker-compose.ai-mock.yml"
STACK_MARKER_COMPOSE = REPO_ROOT / "docker-compose.stack.yml"
MAKEFILE = REPO_ROOT / "Makefile"

# (file, service, container port) to (host address as written, port variable,
# default host port). The default is the literal port the entry published before
# it had a variable; a stack started with no variable set publishes exactly these.
PUBLISHED_PORTS: dict[tuple[str, str, str], tuple[str, str, int]] = {
    ("docker-compose.yml", "traefik", "80"): (GATEWAY_BIND_HOST, "HERD_GATEWAY_HTTP_PORT", 80),
    ("docker-compose.yml", "traefik", "443"): (
        GATEWAY_BIND_HOST,
        "HERD_GATEWAY_HTTPS_PORT",
        443,
    ),
    ("docker-compose.yml", "traefik", "8080"): (
        "127.0.0.1",
        "HERD_GATEWAY_DASHBOARD_PORT",
        8080,
    ),
    ("docker-compose.yml", "postgres", "5432"): ("127.0.0.1", "POSTGRES_PORT", 5433),
    ("docker-compose.yml", "nats", "4222"): ("127.0.0.1", "HERD_NATS_PORT", 4222),
    ("docker-compose.yml", "nats", "8222"): ("127.0.0.1", "HERD_NATS_MONITOR_PORT", 8222),
    # The extra-stack marker replaces the gateway's list (`ports: !override`) with its
    # HTTPS and dashboard entries alone, written as in docker-compose.yml, so an
    # extra stack publishes no plain-HTTP port.
    ("docker-compose.stack.yml", "traefik", "443"): (
        GATEWAY_BIND_HOST,
        "HERD_GATEWAY_HTTPS_PORT",
        443,
    ),
    ("docker-compose.stack.yml", "traefik", "8080"): (
        "127.0.0.1",
        "HERD_GATEWAY_DASHBOARD_PORT",
        8080,
    ),
    ("docker-compose.override.yml", "selenium", "4444"): (
        "127.0.0.1",
        "HERD_SELENIUM_PORT",
        4444,
    ),
    ("docker-compose.override.yml", "selenium", "7900"): (
        "127.0.0.1",
        "HERD_SELENIUM_VNC_PORT",
        7900,
    ),
    ("infra/ldap-test/docker-compose.yml", "ldap", "389"): (None, "HERD_TEST_LDAP_PORT", 389),
    ("infra/oidc-test/docker-compose.yml", "dex", "5556"): (
        GATEWAY_BIND_HOST,
        "HERD_TEST_OIDC_PORT",
        5556,
    ),
    ("infra/nos-test/docker-compose.yml", "srl", "22"): (None, "HERD_TEST_SRL_PORT", 2223),
    ("infra/nos-test/docker-compose.yml", "frr", "22"): (None, "HERD_TEST_FRR_PORT", 2224),
}

_PORT_VARIABLE = re.compile(r"\$\{([A-Z][A-Z0-9_]*):-([0-9]+)\}")


def _compose_files_with_ports() -> list[Path]:
    """Every compose file in the repository root and under infra/, by structure."""
    return sorted(
        {*REPO_ROOT.glob("docker-compose*.yml"), *REPO_ROOT.glob("infra/*/docker-compose*.yml")}
    )


def _written_ports() -> dict[tuple[str, str, str], tuple[str | None, str]]:
    """(file, service, container port) to (host address, host port) as written."""
    found = {}
    for path in _compose_files_with_ports():
        relative = path.relative_to(REPO_ROOT).as_posix()
        for service_name, ports in _all_service_ports(path).items():
            for entry in ports:
                host_ip, host_port, container_port = _host_binding(entry)
                key = (relative, service_name, container_port)
                assert key not in found, f"{key} is published twice"
                found[key] = (host_ip, host_port)
    return found


def test_every_published_host_port_is_its_variable_with_the_old_port_as_default():
    """Every port entry of every compose file is in PUBLISHED_PORTS, written as
    `<host>:${VAR:-default}:<container>` with exactly the table's host, variable, and
    default; and every table entry is still published (no stale row)."""
    written = _written_ports()
    expected = {
        key: (host, f"${{{var}:-{default}}}")
        for key, (host, var, default) in PUBLISHED_PORTS.items()
    }
    assert written == expected


def test_each_port_variable_moves_one_entry_only():
    """A variable shared by two entries would make two services claim one host port
    on a second stack (or let one setting move a port nobody meant to move). The
    test above holds the files to this table, so a duplicate here is one there. The
    one repeat allowed is the same entry restated by a later file's `!override`
    list (the extra-stack marker's gateway ports): same service, same container
    port, same host address and default, so it is still one entry."""
    entries: dict[str, set[tuple[str, str, str, int]]] = {}
    for (_, service, container), (host, var, default) in PUBLISHED_PORTS.items():
        entries.setdefault(var, set()).add((service, container, host, default))
    assert {var: len(found) for var, found in entries.items() if len(found) != 1} == {}


def _effective_entries(files: list[str]) -> set[tuple[str, str, str]]:
    """The (file, service, container port) rows of PUBLISHED_PORTS a stack of these
    files publishes, in compose's merge order: a later file's port list is added to
    the earlier ones, unless it is written `!override`, which replaces them."""
    effective: dict[str, set[tuple[str, str, str]]] = {}
    for name in files:
        for service, ports in _all_service_ports(REPO_ROOT / name).items():
            rows = {(name, service, _host_binding(entry)[2]) for entry in ports}
            if isinstance(ports, Replaced):
                effective[service] = rows
            else:
                effective.setdefault(service, set()).update(rows)
    return set().union(*effective.values()) if effective else set()


def test_the_extra_stack_marker_replaces_the_gateway_ports_without_plain_http():
    """The marker's traefik list is an `!override` holding exactly the base file's
    HTTPS and dashboard entries (same text, so the same variables and host
    addresses), so the stack it marks publishes every base entry but the HTTP one."""
    marker = _all_service_ports(STACK_MARKER_COMPOSE)
    assert set(marker) == {"traefik"}
    assert isinstance(marker["traefik"], Replaced)
    base = [e for e in _traefik_ports(BASE_COMPOSE) if _host_binding(e)[2] != "80"]
    assert marker["traefik"] == base
    stack = _makefile_value("TEST_STACK_COMPOSE_FILE").split(":")
    with_marker = _effective_entries([*stack, "docker-compose.stack.yml"])
    without = _effective_entries(stack)
    assert {(s, c) for _, s, c in without} - {(s, c) for _, s, c in with_marker} == {
        ("traefik", "80")
    }


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (
            "127.0.0.1:${HERD_NATS_PORT:-4222}:4222",
            ("127.0.0.1", "${HERD_NATS_PORT:-4222}", "4222"),
        ),
        (
            "${HERD_GATEWAY_BIND:-0.0.0.0}:${HERD_GATEWAY_HTTPS_PORT:-443}:443",
            ("${HERD_GATEWAY_BIND:-0.0.0.0}", "${HERD_GATEWAY_HTTPS_PORT:-443}", "443"),
        ),
    ],
)
def test_host_binding_reads_a_variable_host_port(entry, expected):
    assert _host_binding(entry) == expected


def _makefile_value(name: str) -> str:
    lines = [
        line.removeprefix("override ")
        for line in MAKEFILE.read_text().splitlines()
        if line.removeprefix("override ").startswith(f"{name} := ")
    ]
    assert len(lines) == 1, (name, lines)
    return lines[0].split(" := ", 1)[1]


def _render_combinations() -> list[tuple[str, Path, list[str], bool]]:
    """(label, project directory, compose files relative to the repository root,
    whether the e2e profile is on) for every compose-file combination the Makefile
    runs: `make prod` (the base file alone), `make up` and the gate's AI-mock switch
    back (base plus override), the deciding stacks (TEST_STACK_COMPOSE_FILE), the
    extra stack (STACK_COMPOSE_FILE), the e2e-profile variants that add Selenium,
    and the three labs."""
    test_stack = _makefile_value("TEST_STACK_COMPOSE_FILE").split(":")
    assert _makefile_value("STACK_COMPOSE_FILE") == (
        "$(TEST_STACK_COMPOSE_FILE):docker-compose.stack.yml"
    )
    combos = []
    for label, files in (
        ("prod", ["docker-compose.yml"]),
        ("dev", ["docker-compose.yml", "docker-compose.override.yml"]),
        ("test", test_stack),
        ("stack", [*test_stack, "docker-compose.stack.yml"]),
    ):
        combos.append((label, REPO_ROOT, files, False))
        if label != "prod":
            combos.append((f"{label}+e2e", REPO_ROOT, files, True))
    for lab in (LDAP_COMPOSE, OIDC_COMPOSE, NOS_COMPOSE):
        combos.append((lab.parent.name, lab.parent, [lab.relative_to(REPO_ROOT).as_posix()], False))
    return combos


COMBINATIONS = _render_combinations()


def _args(files: list[str], e2e: bool) -> list[str]:
    args = [arg for f in files for arg in ("-f", str(REPO_ROOT / f))]
    return [*args, "--profile", "e2e"] if e2e else args


def _render(directory: Path, args: list[str], tmp_path: Path, variables: dict[str, str]):
    """`docker compose config --format json` with an empty env file and an
    environment holding only PATH, HOME, a dead DOCKER_HOST, and `variables`, so
    neither a checkout's `.env` nor the caller's shell can reach the rendering."""
    env_file = tmp_path / "empty.env"
    env_file.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "DOCKER_HOST": DEAD_DOCKER_HOST,
        **variables,
    }
    result = subprocess.run(
        [
            REAL_DOCKER,
            "compose",
            "--env-file",
            str(env_file),
            "--project-directory",
            str(directory),
            "-p",
            "herd-ports-test",
            *args,
            "config",
            "--format",
            "json",
        ],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _published(rendered: dict) -> set[tuple[str, str, str | None, str]]:
    return {
        (name, str(p["target"]), p.get("host_ip"), str(p["published"]))
        for name, svc in rendered["services"].items()
        for p in svc.get("ports", [])
    }


def _devariabled_copy(tmp_path: Path, args: list[str]) -> list[str]:
    """The same `-f` arguments, pointing at copies of the files in which every
    `${VAR:-N}` of a port variable is replaced by its literal default N."""
    variables = {var for _, var, _ in PUBLISHED_PORTS.values()}
    copies = []
    i = 0
    while i < len(args):
        if args[i] != "-f":
            copies.append(args[i])
            i += 1
            continue
        source = Path(args[i + 1])
        text = source.read_text()

        def literal(match: re.Match) -> str:
            return match.group(2) if match.group(1) in variables else match.group(0)

        copy = tmp_path / "literal" / f"{len(copies)}-{source.name}"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(_PORT_VARIABLE.sub(literal, text))
        copies.extend(["-f", str(copy)])
        i += 2
    return copies


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize(
    ("label", "directory", "files", "e2e"), COMBINATIONS, ids=[c[0] for c in COMBINATIONS]
)
def test_defaults_render_exactly_the_configuration_of_the_literal_ports(
    tmp_path, label, directory, files, e2e
):
    """With no variable set, every combination renders the same configuration as
    copies of its files with each port variable replaced by its default (the files
    as they were before the variables), and publishes exactly the defaults."""
    args = _args(files, e2e)
    rendered = _render(directory, args, tmp_path, {})
    literal = _render(directory, _devariabled_copy(tmp_path, args), tmp_path, {})
    assert rendered == literal
    host_of = {GATEWAY_BIND_HOST: "0.0.0.0"}
    effective = _effective_entries(files) if directory == REPO_ROOT else None
    expected = {
        (service, container, host_of.get(host, host), str(default))
        for (path, service, container), (host, _, default) in PUBLISHED_PORTS.items()
        if path in files
        and service in rendered["services"]
        and (effective is None or (path, service, container) in effective)
    }
    assert expected, label
    assert _published(rendered) == expected


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose is not installed")
@pytest.mark.parametrize(
    ("label", "directory", "files", "e2e"), COMBINATIONS, ids=[c[0] for c in COMBINATIONS]
)
def test_setting_every_port_variable_moves_only_the_published_ports(
    tmp_path, label, directory, files, e2e
):
    """Every variable set to a distinct port: each entry publishes its variable's
    value, and the configuration with the ports removed is unchanged."""
    moved = {var: str(20000 + i) for i, (_, var, _) in enumerate(PUBLISHED_PORTS.values())}
    args = _args(files, e2e)
    plain = _render(directory, args, tmp_path, {})
    changed = _render(directory, args, tmp_path, moved)
    by_entry = {
        (service, container): moved[var]
        for (_, service, container), (_, var, _) in PUBLISHED_PORTS.items()
    }
    published = _published(changed)
    assert published, label
    for service, container, _host, port in published:
        assert port == by_entry[(service, container)], (service, container, port)
    for config in (plain, changed):
        for svc in config["services"].values():
            svc.pop("ports", None)
    assert plain == changed
