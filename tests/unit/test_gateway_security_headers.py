"""Static pin: the browser security headers the gateway sends (issue #1332, OPS-GUARD-15).

The owner's decision on #1332: a Traefik headers middleware sends
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and
`Referrer-Policy: same-origin` on every router; the frontend router alone also sends
an enforcing `Content-Security-Policy` (with `frame-ancestors 'none'`); there is no
`Strict-Transport-Security`. The middlewares live in `infra/traefik/dynamic.yml`; the
baseline is attached to the websecure entry point by the Traefik command in
`docker-compose.yml`, the policy to the frontend router by its label.

No stack, no Docker: `infra/traefik/dynamic.yml` and the four root compose files are
read as YAML. The compose files are merged the way compose merges them for the stacks
that layer them (`docker-compose.yml`, then `docker-compose.override.yml`,
`docker-compose.ai-mock.yml`, and `docker-compose.stack.yml`): a service's labels are
merged by key, a later file's key winning, and a later `command` replaces the earlier
one; a list or mapping tagged `!override` or `!reset` replaces what came before.
`make prod` reads the base file alone, so every check also runs on the base file by
itself (`test_the_base_file_alone_carries_every_header_line`).
Label keys are compared in lower case, as Traefik reads them, and so are the
command's flag names.

What is checked:

- The `security-headers` middleware is exactly a `headers` middleware with
  `contentTypeNosniff: true`, `frameDeny: true`, and `referrerPolicy: same-origin`
  (BASELINE), and the `frontend-csp` middleware exactly a `headers` middleware with
  `contentSecurityPolicy` equal to CSP. Any other key (an HSTS option such as
  `stsSeconds`, a `customResponseHeaders` entry, `contentSecurityPolicyReportOnly`)
  fails, and so does any other `headers` middleware, in the file or in a label: a
  change to the headers the gateway sends is made here, with this guard.
- The Traefik command, set by the base file and by no later file, carries exactly one
  `--entryPoints.websecure.http.middlewares` flag, and its value is exactly
  `security-headers@file` (ENTRYPOINT_FLAG); no flag attaches middlewares to another
  entry point.
- Every router, in a label of any service or in the file provider, is on the websecure
  entry point alone: a router that names no entry point is on every entry point,
  the dashboard's included, where the baseline is not attached. The routers HERD
  ships (KNOWN_ROUTERS) are all found, so the check cannot pass by reading nothing.
- The `frontend` router belongs to the `frontend` service and its rule is exactly
  PathPrefix(`/`). The label routers whose middlewares name `frontend-csp@file` are
  exactly the web app's label routers, all of them: every router a label of the
  `frontend` compose service defines, and every label router whose `service` option
  is `frontend` or `frontend@docker`. A second router to the web app (a
  `PathPrefix(`/login`)` beside the catch-all, say) without the policy fails, and so
  does the policy on any other router. Every file router whose `service` is
  `frontend@docker` names `frontend-csp` or `frontend-csp@file`. No label router names
  `frontend-csp` from another provider.
- Exactly one router, label or file, has the bare catch-all rule PathPrefix with the
  path `/` (in backticks or double quotes, spaces ignored), and it is the `frontend`
  router: no other router can take every path the web app answers.
- No router of another compose service, and no file router, sets an explicit
  `priority` equal to or above the `frontend` router's own priority (its explicit
  `priority`, else the length of its rule, which is Traefik's default): such a router
  would be tried first for every path both rules match. This is judged without
  reading what a rule matches, so an explicit priority that high on an API router
  fails even when its rule matches only `/api` paths; such a change is made here, with
  this guard.
- No TCP or UDP router exists: no `traefik.tcp.routers.*` or `traefik.udp.routers.*`
  label on any service, and no `tcp` or `udp` routers in the file provider. Traefik
  applies no HTTP middleware to a TCP router, so one on `websecure` would answer with
  none of these headers.

Limits: a run-time `docker run`, an `env_file`, a `-f` file other than these four, and
the Traefik dashboard's own router (`api@internal` on the loopback-only dashboard entry
point, which no file defines) are not seen; a Traefik service other than `frontend`
that is defined to reach the frontend container is not recognized as the web app.
What Traefik actually sends is proven by
`tests/integration/test_gateway_security_headers.py` against a running stack, and that
the web app runs under the policy by the smoke pass (`tests/e2e/smoke_checks.py`).
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DYNAMIC = REPO_ROOT / "infra" / "traefik" / "dynamic.yml"
COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.override.yml",
    "docker-compose.ai-mock.yml",
    "docker-compose.stack.yml",
)

BASELINE = {"contentTypeNosniff": True, "frameDeny": True, "referrerPolicy": "same-origin"}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; "
    "frame-ancestors 'none'"
)
EXPECTED_MIDDLEWARES = {
    "security-headers": {"headers": BASELINE},
    "frontend-csp": {"headers": {"contentSecurityPolicy": CSP}},
}
ENTRYPOINT_FLAG = "--entryPoints.websecure.http.middlewares=security-headers@file"
ENTRYPOINT = "websecure"
CSP_ROUTER = "frontend"
CSP_SERVICE = "frontend"
CSP_RULE = "PathPrefix(`/`)"
KNOWN_ROUTERS = frozenset(
    {
        "config",
        "auth",
        "inventory",
        "reservations",
        "integration",
        "secrets",
        "acl",
        "user-profile",
        "notifications",
        "cabling",
        "execution",
        "ai-orchestrator",
        "frontend",
    }
)


class _Replaced(list):
    """A list a compose file tagged `!override` or `!reset`: it replaces the earlier one."""


class _ReplacedMapping(dict):
    """A mapping a compose file tagged `!override` or `!reset`: it replaces the earlier one."""


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads compose's merge tags instead of failing on them."""


def _construct_merge_tag(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return _Replaced(loader.construct_sequence(node, deep=True))
    if isinstance(node, yaml.MappingNode):
        return _ReplacedMapping(loader.construct_mapping(node, deep=True))
    if node.tag == "!reset":
        return _ReplacedMapping()
    return loader.construct_scalar(node)


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, _construct_merge_tag)


def _load_compose(name: str) -> dict:
    return yaml.load((REPO_ROOT / name).read_text(), Loader=_ComposeLoader) or {}


def _labels(raw) -> dict[str, str]:
    """A service's labels, list or mapping form, as {lower-case key: value}."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k).lower(): "" if v is None else str(v) for k, v in raw.items()}
    out: dict[str, str] = {}
    for entry in raw:
        key, _, value = str(entry).partition("=")
        out[key.lower()] = value
    return out


def merge_services(docs: list[tuple[str, dict]]) -> dict[str, dict]:
    """{service: {"labels": merged labels, "command": last command, "command_from": [files]}}."""
    merged: dict[str, dict] = {}
    for name, doc in docs:
        for service, body in (doc.get("services") or {}).items():
            body = body or {}
            entry = merged.setdefault(service, {"labels": {}, "command": None, "command_from": []})
            if "labels" in body:
                raw = body["labels"]
                labels = _labels(raw)
                if isinstance(raw, (_Replaced, _ReplacedMapping)):
                    entry["labels"] = labels
                else:
                    entry["labels"].update(labels)
            if "command" in body:
                entry["command"] = body["command"]
                entry["command_from"].append(name)
    return merged


def label_middlewares(services: dict[str, dict]) -> dict[str, dict[str, str]]:
    """{middleware: {option: value}} for every middleware a label defines."""
    out: dict[str, dict[str, str]] = {}
    for body in services.values():
        for key, value in body["labels"].items():
            parts = key.split(".")
            if parts[:3] == ["traefik", "http", "middlewares"] and len(parts) >= 5:
                out.setdefault(parts[3], {})[".".join(parts[4:])] = value
    return out


def label_routers(services: dict[str, dict]) -> dict[str, dict]:
    """{router: {"compose_service": compose service, option: value}} for every router a
    label defines (a `service` option is the Traefik service the router sends to)."""
    out: dict[str, dict] = {}
    for service, body in services.items():
        for key, value in body["labels"].items():
            parts = key.split(".")
            if parts[:3] == ["traefik", "http", "routers"] and len(parts) >= 5:
                router = out.setdefault(parts[3], {"compose_service": service})
                router[".".join(parts[4:])] = value
    return out


def middleware_problems(dynamic: dict, services: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    file_middlewares = ((dynamic.get("http") or {}).get("middlewares")) or {}
    for name, expected in EXPECTED_MIDDLEWARES.items():
        if file_middlewares.get(name) != expected:
            problems.append(
                f"infra/traefik/dynamic.yml middleware {name!r} is "
                f"{file_middlewares.get(name)!r}, not {expected!r}"
            )
    for name, body in file_middlewares.items():
        if name not in EXPECTED_MIDDLEWARES and isinstance(body, dict) and "headers" in body:
            problems.append(
                f"infra/traefik/dynamic.yml defines another headers middleware {name!r}"
            )
    for name, options in label_middlewares(services).items():
        if any(option.split(".")[0] == "headers" for option in options):
            problems.append(f"a compose label defines a headers middleware {name!r}")
    return problems


def entrypoint_problems(services: dict[str, dict]) -> list[str]:
    traefik = services.get("traefik")
    if traefik is None or traefik["command"] is None:
        return ["the traefik service has no command"]
    problems: list[str] = []
    if traefik["command_from"] != [COMPOSE_FILES[0]]:
        problems.append(
            f"the traefik command is set by {traefik['command_from']}, not by "
            f"{COMPOSE_FILES[0]} alone"
        )
    command = traefik["command"]
    if isinstance(command, str):
        command = command.split()
    flag_name, _, flag_value = ENTRYPOINT_FLAG.partition("=")
    attach = []
    for arg in command:
        name, _, value = str(arg).partition("=")
        name = name.lower()
        if name.startswith("--entrypoints.") and name.endswith(".http.middlewares"):
            attach.append((name, value))
    if attach != [(flag_name.lower(), flag_value)]:
        problems.append(
            f"the traefik command attaches entry point middlewares {attach!r}, "
            f"not exactly {ENTRYPOINT_FLAG!r}"
        )
    return problems


def router_problems(dynamic: dict, services: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    routers = label_routers(services)
    missing = sorted(KNOWN_ROUTERS - routers.keys())
    if missing:
        problems.append(f"routers not found in any compose label: {missing}")
    csp_routers = []
    for name, router in sorted(routers.items()):
        entrypoints = router.get("entrypoints")
        if entrypoints != ENTRYPOINT:
            problems.append(
                f"router {name!r} is on entry points {entrypoints!r}, not {ENTRYPOINT!r} alone"
            )
        middlewares = [m.strip() for m in router.get("middlewares", "").split(",") if m.strip()]
        if "frontend-csp@file" in middlewares:
            csp_routers.append(name)
        elif any(m.split("@")[0] == "frontend-csp" for m in middlewares):
            problems.append(f"router {name!r} names frontend-csp from another provider")
    web_app_routers = sorted(n for n, r in routers.items() if _is_web_app(r))
    if csp_routers != web_app_routers:
        problems.append(
            f"the routers carrying frontend-csp@file are {csp_routers}, not the web "
            f"app's routers {web_app_routers}"
        )
    frontend = routers.get(CSP_ROUTER, {})
    if frontend.get("compose_service") != CSP_SERVICE or frontend.get("rule") != CSP_RULE:
        problems.append(
            f"router {CSP_ROUTER!r} belongs to {frontend.get('compose_service')!r} with rule "
            f"{frontend.get('rule')!r}, not to {CSP_SERVICE!r} with {CSP_RULE!r}"
        )
    file_routers = ((dynamic.get("http") or {}).get("routers")) or {}
    for name, router in file_routers.items():
        router = router or {}
        if router.get("entryPoints") != [ENTRYPOINT]:
            problems.append(f"file router {name!r} is not on {ENTRYPOINT!r} alone")
        if router.get("service") == f"{CSP_SERVICE}@docker" and not {
            "frontend-csp",
            "frontend-csp@file",
        } & set(router.get("middlewares") or []):
            problems.append(f"file router {name!r} sends to the web app without frontend-csp")
    problems.extend(catch_all_problems(routers, file_routers))
    problems.extend(stream_router_problems(dynamic, services))
    return problems


def _is_web_app(router: dict) -> bool:
    """A label router of the `frontend` compose service, or one that sends to it."""
    return router["compose_service"] == CSP_SERVICE or router.get("service") in (
        CSP_SERVICE,
        f"{CSP_SERVICE}@docker",
    )


def _is_catch_all(rule) -> bool:
    return (
        re.fullmatch(r"PathPrefix\(([`\"])/\1\)", re.sub(r"\s+", "", str(rule or ""))) is not None
    )


def _priority(value) -> float:
    """An explicit priority as a number; one that is not a whole number counts as
    the highest, so a typo cannot slip under the frontend's."""
    try:
        return int(str(value).strip())
    except ValueError:
        return float("inf")


def catch_all_problems(routers: dict[str, dict], file_routers: dict) -> list[str]:
    problems: list[str] = []
    catch_alls = sorted(
        [f"label router {n!r}" for n, r in routers.items() if _is_catch_all(r.get("rule"))]
        + [
            f"file router {n!r}"
            for n, r in file_routers.items()
            if _is_catch_all((r or {}).get("rule"))
        ]
    )
    if catch_alls != [f"label router {CSP_ROUTER!r}"]:
        problems.append(
            f"the routers with the catch-all rule {CSP_RULE} are {catch_alls}, "
            f"not the {CSP_ROUTER!r} router alone"
        )
    frontend = routers.get(CSP_ROUTER, {})
    if "priority" in frontend:
        floor = _priority(frontend["priority"])
    else:
        floor = len(str(frontend.get("rule", "")))
    others = [
        (f"label router {n!r}", r["priority"])
        for n, r in routers.items()
        if not _is_web_app(r) and "priority" in r
    ] + [
        (f"file router {n!r}", (r or {})["priority"])
        for n, r in file_routers.items()
        if "priority" in (r or {})
    ]
    for where, value in sorted(others):
        if _priority(value) >= floor:
            problems.append(
                f"{where} sets priority {value!r}, not below the {CSP_ROUTER!r} router's {floor}"
            )
    return problems


def stream_router_problems(dynamic: dict, services: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    for service, body in sorted(services.items()):
        for key in sorted(body["labels"]):
            if key.split(".")[:3] in (["traefik", "tcp", "routers"], ["traefik", "udp", "routers"]):
                problems.append(f"service {service!r} has a TCP or UDP router label {key!r}")
    for kind in ("tcp", "udp"):
        if ((dynamic.get(kind) or {}).get("routers")) or {}:
            problems.append(f"infra/traefik/dynamic.yml defines {kind} routers")
    return problems


def _real() -> tuple[dict, list[tuple[str, dict]]]:
    dynamic = yaml.safe_load(DYNAMIC.read_text()) or {}
    return dynamic, [(name, _load_compose(name)) for name in COMPOSE_FILES]


def _all_problems(dynamic: dict, docs: list[tuple[str, dict]]) -> list[str]:
    services = merge_services(docs)
    return (
        middleware_problems(dynamic, services)
        + entrypoint_problems(services)
        + router_problems(dynamic, services)
    )


def test_the_middlewares_set_exactly_the_decided_headers():
    dynamic, docs = _real()
    assert middleware_problems(dynamic, merge_services(docs)) == []


def test_the_baseline_is_attached_to_the_websecure_entry_point():
    _, docs = _real()
    assert entrypoint_problems(merge_services(docs)) == []


def test_every_router_is_on_websecure_and_only_the_frontend_has_the_policy():
    dynamic, docs = _real()
    assert router_problems(dynamic, merge_services(docs)) == []


def test_the_base_file_alone_carries_every_header_line():
    # `make prod` reads docker-compose.yml alone.
    dynamic, docs = _real()
    assert _all_problems(dynamic, docs[:1]) == []


def _set_label(docs, file_index, service, key, value):
    body = docs[file_index][1].setdefault("services", {}).setdefault(service, {})
    labels = body.get("labels")
    if labels is None:
        body["labels"] = [f"{key}={value}"]
    elif isinstance(labels, dict):
        labels[key] = value
    else:
        kept = [entry for entry in labels if str(entry).partition("=")[0] != key]
        body["labels"] = type(labels)([*kept, f"{key}={value}"])


def _drop_label(docs, service, key):
    body = docs[0][1]["services"][service]
    body["labels"] = [entry for entry in body["labels"] if str(entry).partition("=")[0] != key]


def _edit_command(docs, edit):
    body = docs[0][1]["services"]["traefik"]
    body["command"] = edit(list(body["command"]))


def _file_mw(dynamic, name):
    return dynamic["http"]["middlewares"][name]["headers"]


BROKEN = {
    "nosniff-off": lambda d, c: _file_mw(d, "security-headers").__setitem__(
        "contentTypeNosniff", False
    ),
    "frame-deny-dropped": lambda d, c: _file_mw(d, "security-headers").pop("frameDeny"),
    "referrer-policy-changed": lambda d, c: _file_mw(d, "security-headers").__setitem__(
        "referrerPolicy", "no-referrer-when-downgrade"
    ),
    "hsts-added": lambda d, c: _file_mw(d, "security-headers").__setitem__("stsSeconds", 31536000),
    "custom-header-removes-one": lambda d, c: _file_mw(d, "security-headers").__setitem__(
        "customResponseHeaders", {"X-Frame-Options": ""}
    ),
    "csp-widened": lambda d, c: _file_mw(d, "frontend-csp").__setitem__(
        "contentSecurityPolicy",
        CSP.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'"),
    ),
    "csp-report-only": lambda d, c: _file_mw(d, "frontend-csp").__setitem__(
        "contentSecurityPolicyReportOnly", _file_mw(d, "frontend-csp").pop("contentSecurityPolicy")
    ),
    "csp-middleware-gone": lambda d, c: d["http"]["middlewares"].pop("frontend-csp"),
    "another-file-headers-middleware": lambda d, c: d["http"]["middlewares"].__setitem__(
        "extra", {"headers": {"customResponseHeaders": {"X-Frame-Options": "SAMEORIGIN"}}}
    ),
    "a-label-headers-middleware": lambda d, c: _set_label(
        c,
        0,
        "auth",
        "traefik.http.middlewares.auth-hdr.headers.customframeoptionsvalue",
        "SAMEORIGIN",
    ),
    "entry-point-flag-dropped": lambda d, c: _edit_command(
        c, lambda cmd: [a for a in cmd if a != ENTRYPOINT_FLAG]
    ),
    "entry-point-flag-adds-the-policy": lambda d, c: _edit_command(
        c,
        lambda cmd: [
            f"{ENTRYPOINT_FLAG},frontend-csp@file" if a == ENTRYPOINT_FLAG else a for a in cmd
        ],
    ),
    "entry-point-flag-other-entry-point": lambda d, c: _edit_command(
        c,
        lambda cmd: [
            a.replace("websecure.http", "web.http") if a == ENTRYPOINT_FLAG else a for a in cmd
        ],
    ),
    "override-replaces-the-command": lambda d, c: (
        c[1][1]["services"].setdefault("traefik", {}).__setitem__("command", ["--log.level=DEBUG"])
    ),
    "router-on-every-entry-point": lambda d, c: _drop_label(
        c, "inventory", "traefik.http.routers.inventory.entrypoints"
    ),
    "router-on-web": lambda d, c: _set_label(
        c, 1, "acl", "traefik.http.routers.acl.entrypoints", "web,websecure"
    ),
    "frontend-policy-label-dropped": lambda d, c: _drop_label(
        c, "frontend", "traefik.http.routers.frontend.middlewares"
    ),
    "policy-on-an-api-router": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.routers.auth.middlewares", "auth-strip,frontend-csp@file"
    ),
    "policy-from-another-provider": lambda d, c: _set_label(
        c, 0, "frontend", "traefik.http.routers.frontend.middlewares", "frontend-csp@docker"
    ),
    "stack-replaces-the-frontend-labels": lambda d, c: c[3][1]["services"].__setitem__(
        "frontend", {"labels": _ReplacedMapping({"herd.extra-stack": "true"})}
    ),
    "file-router-on-every-entry-point": lambda d, c: (
        d["http"]
        .setdefault("routers", {})
        .__setitem__("extra", {"rule": "PathPrefix(`/x`)", "service": "frontend@docker"})
    ),
    "a-second-web-app-router-without-the-policy": lambda d, c: _add_router(
        c, "frontend", "frontend-login", "PathPrefix(`/login`)"
    ),
    "another-catch-all-router": lambda d, c: _add_router(c, "auth", "auth-all", "PathPrefix(`/`)"),
    "another-catch-all-in-double-quotes": lambda d, c: _add_router(
        c, "auth", "auth-all", 'PathPrefix( "/" )'
    ),
    "a-file-catch-all-router": lambda d, c: (
        d["http"]
        .setdefault("routers", {})
        .__setitem__(
            "all",
            {"rule": "PathPrefix(`/`)", "service": "auth@docker", "entryPoints": [ENTRYPOINT]},
        )
    ),
    "an-api-router-outranks-the-frontend": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.routers.auth.priority", "1000"
    ),
    "an-api-router-ties-the-frontend": lambda d, c: _set_label(
        c, 1, "acl", "traefik.http.routers.acl.priority", str(len(CSP_RULE))
    ),
    "a-priority-that-is-not-a-number": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.routers.auth.priority", "high"
    ),
    "a-file-router-outranks-the-frontend": lambda d, c: (
        d["http"]
        .setdefault("routers", {})
        .__setitem__(
            "hi",
            {
                "rule": "PathPrefix(`/api/x`)",
                "service": "auth@docker",
                "entryPoints": [ENTRYPOINT],
                "priority": 100,
            },
        )
    ),
    "the-frontend-lowers-itself-below-an-api-priority": lambda d, c: [
        _set_label(c, 0, "frontend", "traefik.http.routers.frontend.priority", "1"),
        _set_label(c, 0, "auth", "traefik.http.routers.auth.priority", "2"),
    ],
    "a-tcp-router-label": lambda d, c: [
        _set_label(c, 0, "auth", "traefik.tcp.routers.auth-tcp.rule", "HostSNI(`*`)"),
        _set_label(c, 0, "auth", "traefik.tcp.routers.auth-tcp.entrypoints", ENTRYPOINT),
    ],
    "a-udp-router-label": lambda d, c: _set_label(
        c, 0, "nats", "traefik.udp.routers.nats-udp.entrypoints", ENTRYPOINT
    ),
    "a-label-router-elsewhere-sends-to-the-web-app": lambda d, c: [
        _add_router(c, "auth", "auth-app", "PathPrefix(`/app`)"),
        _set_label(c, 0, "auth", "traefik.http.routers.auth-app.service", "frontend"),
    ],
    "a-file-router-to-the-web-app-without-the-policy": lambda d, c: (
        d["http"]
        .setdefault("routers", {})
        .__setitem__(
            "app",
            {
                "rule": "PathPrefix(`/app`)",
                "service": "frontend@docker",
                "entryPoints": [ENTRYPOINT],
            },
        )
    ),
    "a-file-tcp-router": lambda d, c: d.__setitem__(
        "tcp",
        {"routers": {"t": {"rule": "HostSNI(`*`)", "service": "s", "entryPoints": [ENTRYPOINT]}}},
    ),
}


def _add_router(docs, service, router, rule):
    _set_label(docs, 0, service, f"traefik.http.routers.{router}.rule", rule)
    _set_label(docs, 0, service, f"traefik.http.routers.{router}.entrypoints", ENTRYPOINT)


def _mutated(mutate):
    dynamic, docs = _real()
    dynamic, docs = copy.deepcopy(dynamic), copy.deepcopy(docs)
    mutate(dynamic, docs)
    return dynamic, docs


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_each_check_fails_on_a_broken_file(case):
    assert _all_problems(*_mutated(BROKEN[case])) != []


HONEST = {
    "a-new-router-on-websecure": lambda d, c: [
        _set_label(c, 0, "acl", "traefik.http.routers.acl-v2.rule", "PathPrefix(`/api/acl2`)"),
        _set_label(c, 0, "acl", "traefik.http.routers.acl-v2.entrypoints", "websecure"),
    ],
    "an-unrelated-file-middleware": lambda d, c: d["http"]["middlewares"].__setitem__(
        "limit", {"rateLimit": {"average": 100}}
    ),
    "an-unrelated-label-middleware": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.middlewares.auth-limit.ratelimit.average", "100"
    ),
    "the-frontend-gains-another-middleware": lambda d, c: _set_label(
        c,
        0,
        "frontend",
        "traefik.http.routers.frontend.middlewares",
        "frontend-compress,frontend-csp@file",
    ),
    "labels-as-a-mapping": lambda d, c: c[0][1]["services"]["frontend"].__setitem__(
        "labels",
        dict(str(e).partition("=")[::2] for e in c[0][1]["services"]["frontend"]["labels"]),
    ),
    "a-flag-in-another-letter-case": lambda d, c: _edit_command(
        c,
        lambda cmd: [
            ENTRYPOINT_FLAG.replace("entryPoints", "entrypoints") if a == ENTRYPOINT_FLAG else a
            for a in cmd
        ],
    ),
    "an-unrelated-traefik-flag": lambda d, c: _edit_command(c, lambda cmd: [*cmd, "--ping=true"]),
    "a-second-web-app-router-with-the-policy": lambda d, c: [
        _add_router(c, "frontend", "frontend-login", "PathPrefix(`/login`)"),
        _set_label(
            c, 0, "frontend", "traefik.http.routers.frontend-login.middlewares", "frontend-csp@file"
        ),
    ],
    "an-api-router-with-a-lower-priority": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.routers.auth.priority", str(len(CSP_RULE) - 1)
    ),
    "the-frontend-raises-its-own-priority": lambda d, c: [
        _set_label(c, 0, "frontend", "traefik.http.routers.frontend.priority", "100"),
        _set_label(c, 0, "auth", "traefik.http.routers.auth.priority", "99"),
    ],
    "a-file-router-to-the-web-app-with-the-policy": lambda d, c: (
        d["http"]
        .setdefault("routers", {})
        .__setitem__(
            "app",
            {
                "rule": "PathPrefix(`/app`)",
                "service": "frontend@docker",
                "entryPoints": [ENTRYPOINT],
                "middlewares": ["frontend-csp"],
            },
        )
    ),
    "a-label-router-elsewhere-sends-to-the-web-app-with-the-policy": lambda d, c: [
        _add_router(c, "auth", "auth-app", "PathPrefix(`/app`)"),
        _set_label(c, 0, "auth", "traefik.http.routers.auth-app.service", "frontend@docker"),
        _set_label(c, 0, "auth", "traefik.http.routers.auth-app.middlewares", "frontend-csp@file"),
    ],
    "an-unrelated-service-label-elsewhere": lambda d, c: _set_label(
        c, 0, "auth", "traefik.http.services.auth.loadbalancer.server.port", "8000"
    ),
}


@pytest.mark.parametrize("case", sorted(HONEST))
def test_no_check_fails_on_an_honest_change(case):
    assert _all_problems(*_mutated(HONEST[case])) == []
