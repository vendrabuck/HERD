"""Stack-free, browser-free pins of the smoke pass's Content-Security-Policy parts (issue #1332).

`tests/e2e/smoke_checks.py` reports a console error that names a Content Security Policy
refusal as a `CSP violation`, which no KNOWN_CONSOLE_ERRORS entry excuses, and reads the
policy every page must be served with from `infra/traefik/dynamic.yml`. Both are plain
Python, so they are pinned here, where `backend` runs them; what Chromium logs under
the policy is proven in `tests/e2e/test_smoke_checks_playwright.py`.
"""

from __future__ import annotations

import pytest

from tests.e2e import smoke_checks
from tests.e2e.smoke_checks import LoadProbe

from .test_gateway_security_headers import CSP

ORIGIN = "https://smoke.invalid"
# The shapes Chromium logs, one per kind of refusal the policy makes.
REFUSALS = (
    "Refused to execute inline script because it violates the following Content Security "
    "Policy directive: \"script-src 'self'\". Either the 'unsafe-inline' keyword, a hash "
    "('sha256-x'), or a nonce ('nonce-...') is required to enable inline execution.",
    "Refused to evaluate a string as JavaScript because 'unsafe-eval' is not an allowed "
    "source of script in the following Content Security Policy directive: \"script-src 'self'\".",
    "Refused to load the image 'https://cdn.invalid/x.png' because it violates the following "
    "Content Security Policy directive: \"img-src 'self' data:\".",
    "Refused to frame 'https://smoke.invalid/' because an ancestor violates the following "
    "Content Security Policy directive: \"frame-ancestors 'none'\".",
)


def _probe(*console: tuple[str, str, str]) -> LoadProbe:
    probe = LoadProbe(ORIGIN)
    probe.console.extend(console)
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
