"""Stack-free, browser-free pins of the smoke pass's Content-Security-Policy parts (issue #1332).

`tests/e2e/smoke_checks.py`'s `LoadProbe` reports each recorded `securitypolicyviolation`
event as `CSP violation: <directive> <blocked URI>`, and a console error that names a
Content Security Policy refusal as `CSP violation: <text>` unless the line holds a
recorded event's blocked URI (then it is that event's own line); no KNOWN_CONSOLE_ERRORS
entry excuses either. It reads the policy every page must be served with from
`infra/traefik/dynamic.yml`. All of that is plain Python, so it is pinned here, where
CI's `backend-guards` job runs it; that Chromium fires the events and logs the lines this
classifies is proven in `tests/e2e/test_smoke_checks_playwright.py`.

It also reads `tests/e2e/test_smoke_playwright.py` as Python source (`ast`, nothing is
imported or run) and fails unless the module binds `POLICY = gateway_policy()` exactly
once, at module level, and calls `check_page` at least once, every call passing
`policy=POLICY` as a keyword (a call with `**` arguments fails, since what it passes
cannot be read). A call is one whose function is the name `check_page` or an attribute
named `check_page`. Limits: a call through another name (an alias, a `functools.partial`)
is not seen, and what `gateway_policy` returns is pinned by
`test_the_policy_the_smoke_pass_requires_is_the_gateways`.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.e2e import smoke_checks
from tests.e2e.smoke_checks import LoadProbe

from .test_gateway_security_headers import CSP

ORIGIN = "https://smoke.invalid"
FOREIGN = "https://cdn.invalid"
# Console shapes Chromium has used for refusals: the current one (Chromium 159) and
# the older "Refused to ..." one. The marker is what classifies them, not the wording.
REFUSALS = (
    "Executing inline script violates the following Content Security Policy directive "
    "'script-src 'self''. Either the 'unsafe-inline' keyword, a hash ('sha256-x'), or a "
    "nonce ('nonce-...') is required to enable inline execution. The action has been blocked.",
    f"Loading the image '{FOREIGN}/x.png' violates the following Content Security Policy "
    "directive: \"img-src 'self' data:\". The action has been blocked.",
    "Refused to evaluate a string as JavaScript because 'unsafe-eval' is not an allowed "
    "source of script in the following Content Security Policy directive: \"script-src 'self'\".",
    "Framing 'https://smoke.invalid/' violates the following Content Security Policy "
    "directive: \"frame-ancestors 'none'\". The request has been blocked.",
)
CONNECT_LINES = (
    f"Connecting to '{FOREIGN}/api' violates the following Content Security Policy "
    "directive: \"connect-src 'self'\". The action has been blocked.",
    f"Fetch API cannot load {FOREIGN}/api. Refused to connect because it violates the "
    "document's Content Security Policy.",
)


def _probe(*console: tuple[str, str, str], events=()) -> LoadProbe:
    probe = LoadProbe(ORIGIN)
    probe.console.extend(console)
    probe.csp_events.extend(events)
    return probe


@pytest.mark.parametrize("text", REFUSALS)
def test_a_csp_refusal_is_reported_as_a_violation(text):
    probe = _probe(("error", text, f"{ORIGIN}/settings"))
    assert probe.problems() == [f"CSP violation: {text} (at {ORIGIN}/settings)"]


@pytest.mark.parametrize("text", REFUSALS)
def test_no_known_console_text_excuses_a_csp_refusal(text, monkeypatch):
    monkeypatch.setitem(smoke_checks.KNOWN_CONSOLE_ERRORS, text, "test")
    assert _probe(("error", text, "")).problems() == [f"CSP violation: {text}"]


def test_other_console_errors_keep_their_wording_and_their_excuse(monkeypatch):
    probe = _probe(("error", "boom", f"{ORIGIN}/x"), ("assert", "asserted", ""))
    assert probe.problems() == [f"console error: boom (at {ORIGIN}/x)", "console assert: asserted"]
    monkeypatch.setitem(smoke_checks.KNOWN_CONSOLE_ERRORS, "boom", "test")
    assert probe.problems() == ["console assert: asserted"]


def test_the_policy_the_smoke_pass_requires_is_the_gateways():
    assert smoke_checks.gateway_policy() == CSP


def test_each_violation_event_is_one_problem_line():
    events = (
        ("script-src", "eval", "enforce"),
        ("img-src", f"{FOREIGN}/x.png", "enforce"),
        ("script-src-elem", "inline", "report"),
        ("trusted-types-sink", "", "enforce"),
    )
    assert _probe(events=events).problems() == [
        "CSP violation: script-src eval",
        f"CSP violation: img-src {FOREIGN}/x.png",
        "CSP violation: script-src-elem inline (report only)",
        "CSP violation: trusted-types-sink",
    ]


def test_an_events_own_console_lines_are_not_reported_again():
    # Each refusal's console lines hold the blocked URI its event names.
    probe = _probe(
        ("error", REFUSALS[0], f"{ORIGIN}/settings"),
        ("error", REFUSALS[1], f"{ORIGIN}/settings"),
        *(("error", line, f"{ORIGIN}/app.js") for line in CONNECT_LINES),
        events=(
            ("script-src-elem", "inline", "enforce"),
            ("img-src", f"{FOREIGN}/x.png", "enforce"),
            ("connect-src", f"{FOREIGN}/api", "enforce"),
        ),
    )
    assert probe.problems() == [
        "CSP violation: script-src-elem inline",
        f"CSP violation: img-src {FOREIGN}/x.png",
        f"CSP violation: connect-src {FOREIGN}/api",
    ]


def test_a_console_refusal_no_event_names_is_still_reported():
    # A refused eval fires an event and logs nothing; a refused framing logs a
    # line and fires no event in the framing page. Neither hides the other, and a
    # line about another URI than any event's stays.
    probe = _probe(
        ("error", REFUSALS[3], ""),
        ("error", REFUSALS[1], ""),
        events=(("script-src", "eval", "enforce"), ("img-src", f"{FOREIGN}/y.png", "enforce")),
    )
    assert probe.problems() == [
        "CSP violation: script-src eval",
        f"CSP violation: img-src {FOREIGN}/y.png",
        f"CSP violation: {REFUSALS[3]}",
        f"CSP violation: {REFUSALS[1]}",
    ]


def test_an_event_with_no_blocked_uri_hides_no_console_line():
    probe = _probe(("error", REFUSALS[3], ""), events=(("trusted-types-sink", "", "enforce"),))
    assert probe.problems() == [
        "CSP violation: trusted-types-sink",
        f"CSP violation: {REFUSALS[3]}",
    ]


def test_no_known_text_excuses_an_event(monkeypatch):
    line = "CSP violation: script-src eval"
    for text in (line, "script-src eval", "eval"):
        monkeypatch.setitem(smoke_checks.KNOWN_CONSOLE_ERRORS, text, "test")
    assert _probe(events=(("script-src", "eval", "enforce"),)).problems() == [line]


SMOKE_MODULE = Path(__file__).resolve().parents[2] / "tests" / "e2e" / "test_smoke_playwright.py"


def _is_named(func: ast.expr, name: str) -> bool:
    return (isinstance(func, ast.Name) and func.id == name) or (
        isinstance(func, ast.Attribute) and func.attr == name
    )


def policy_wiring_problems(source: str) -> list[str]:
    """Why the smoke module's pages might not be held to the gateway's policy."""
    tree = ast.parse(source)
    problems: list[str] = []
    bindings = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [ast.unparse(t) for t in node.targets] == ["POLICY"]
        and isinstance(node.value, ast.Call)
        and _is_named(node.value.func, "gateway_policy")
        and not node.value.args
        and not node.value.keywords
    ]
    rebound = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "POLICY" and isinstance(node.ctx, ast.Store)
    ]
    if len(bindings) != 1 or len(rebound) != 1:
        problems.append("POLICY is not bound exactly once, at module level, to gateway_policy()")
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_named(node.func, "check_page")
    ]
    if not calls:
        problems.append("no check_page call found")
    for call in calls:
        policy = [kw.value for kw in call.keywords if kw.arg == "policy"]
        splat = any(kw.arg is None for kw in call.keywords)
        if splat or len(policy) != 1 or ast.unparse(policy[0]) != "POLICY":
            problems.append(
                f"the check_page call on line {call.lineno} does not pass policy=POLICY"
            )
    return problems


def test_every_smoke_page_is_checked_against_the_gateway_policy():
    assert policy_wiring_problems(SMOKE_MODULE.read_text()) == []


_BROKEN_WIRING = {
    "policy-dropped": lambda src: src.replace(
        "        policy=POLICY,\n    )\n    assert not problems, report(route",
        "    )\n    assert not problems, report(route",
    ),
    "policy-none": lambda src: src.replace(
        "policy=POLICY,\n    )\n    smoke", "policy=None,\n    )\n    smoke"
    ),
    "policy-another-value": lambda src: src.replace(
        "        policy=POLICY,\n    )\n    assert not problems, report(route",
        '        policy="default-src *",\n    )\n    assert not problems, report(route',
    ),
    "policy-rebound": lambda src: src.replace(
        "POLICY = gateway_policy()", "POLICY = gateway_policy()\nPOLICY = None"
    ),
    "policy-not-the-gateways": lambda src: src.replace(
        "POLICY = gateway_policy()", 'POLICY = "default-src *"'
    ),
    "policy-through-kwargs": lambda src: src.replace(
        "        policy=POLICY,\n    )\n    assert not problems, report(route",
        '        **{"policy": POLICY},\n    )\n    assert not problems, report(route',
    ),
    "no-check-page-call": lambda src: src.replace("check_page(", "other_check("),
}


@pytest.mark.parametrize("case", sorted(_BROKEN_WIRING))
def test_the_policy_wiring_guard_fails_a_broken_module(case):
    source = SMOKE_MODULE.read_text()
    broken = _BROKEN_WIRING[case](source)
    assert broken != source, case
    assert policy_wiring_problems(broken) != []


def test_the_policy_wiring_guard_passes_an_honest_change():
    source = SMOKE_MODULE.read_text()
    extra = (
        "\n\ndef test_another_page(pw_page):\n"
        "    assert not smoke_checks.check_page(\n"
        "        pw_page, 'https://x.invalid/y', None, in_layout=True, policy=POLICY\n"
        "    )\n"
    )
    assert policy_wiring_problems(source + extra) == []
