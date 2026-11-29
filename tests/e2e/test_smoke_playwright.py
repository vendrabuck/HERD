"""Playwright smoke pass: every routed page loads, renders, and scrolls (issue #1303).

Per-PR CI ran no browser before this, so a change that broke a page's load,
render, or scroll merged green and was found by the nightly or a local gate
hours later (#1258 broke Settings scrolling, #1260; on 2026-11-28 #1618
produced three e2e failures only full-stack runs saw). This module is marked
`smoke`; `make test-smoke` runs it alone, and ci.yml's `integration` job runs
that target after the integration tests on the stack the job already booted.
It is an ordinary e2e module too, so `make test-e2e`, the seeded pass, the
gates, and the nightly run it with the rest.

The admin signs in ONCE, through the real login page, in one browser context
the whole module shares: every stack suite signs in from one source address
and shares one login allowance (IAM-LOGIN-7), so a sign-in per page would
spend it. Each test opens a fresh page in that context at 1280x720 and runs
`smoke_checks.check_page` on one route of `smoke_routes.ROUTES`; the module
docstring of `tests/e2e/smoke_checks.py` lists what fails a page.

When the sign-in itself fails, the first test that needed it fails with the
sign-in's own error (and its artifacts), and every later test in the module
skips with a reason that names that test, so the report shows one failure, not
one per page. The pages are only opened and scrolled: nothing here clicks,
types, or saves.
"""

from __future__ import annotations

import pytest

from .conftest import HOST_BASE_URL, pw_login, pw_tracked_page
from .smoke_checks import check_page, report
from .smoke_routes import ROUTES, Landmark, SmokeRoute

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

VIEWPORT = {"width": 1280, "height": 720}


class SmokeSession:
    """The module's one browser context and its one admin sign-in."""

    def __init__(self, context) -> None:
        self.context = context
        self.signed_in = False
        self.failed_in: str | None = None

    def sign_in(self, page, nodeid: str) -> None:
        """Sign the context in once; after a failed sign-in, skip every later caller."""
        if self.signed_in:
            return
        if self.failed_in is not None:
            pytest.skip(
                f"not run: the admin sign-in failed in {self.failed_in}, "
                "which reports the failure once for the whole smoke pass"
            )
        try:
            pw_login(page)
        except Exception:
            self.failed_in = nodeid
            raise
        self.signed_in = True


@pytest.fixture(scope="module")
def smoke_session(pw_browser):
    context = pw_browser.new_context(ignore_https_errors=True, viewport=VIEWPORT)
    try:
        yield SmokeSession(context)
    finally:
        context.close()


@pytest.fixture
def pw_page(smoke_session):
    """A fresh page in the module's signed-in context.

    Named pw_page on purpose: the e2e failure-artifact hook looks a failing
    test's page up under that name (tests/e2e/conftest.py), so a failure here
    leaves the same screenshot, page.html, and console.log as anywhere else.
    """
    with pw_tracked_page(smoke_session.context) as page:
        yield page


def test_admin_signs_in_through_the_login_page(pw_page, smoke_session, request):
    """The login page loads clean, then the admin signs in through it.

    Runs first in the module (file order), before the context holds a
    session, so /login is the real login page and not GuestGuard's redirect.
    The load is judged first and reported after the sign-in, so a console
    error on the login page fails this test alone while the sign-in still
    serves every page test.
    """
    problems = check_page(
        pw_page, f"{HOST_BASE_URL}/login", Landmark("heading", "HERD"), in_layout=False
    )
    smoke_session.sign_in(pw_page, request.node.nodeid)
    assert not problems, report("/login", pw_page, problems)


@pytest.mark.parametrize("route", [pytest.param(route, id=route.route) for route in ROUTES])
def test_page_loads_renders_and_scrolls(pw_page, smoke_session, request, route: SmokeRoute):
    smoke_session.sign_in(pw_page, request.node.nodeid)
    problems = check_page(
        pw_page,
        f"{HOST_BASE_URL}{route.target}",
        route.landmark,
        in_layout=route.in_layout,
        scroll_exempt=route.scroll_exempt,
        allowed=route.allowed_responses,
    )
    assert not problems, report(route.route, pw_page, problems)
