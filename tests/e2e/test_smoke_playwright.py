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
docstring of `tests/e2e/smoke_checks.py` lists what fails a page. Every page,
/login included, must be served with the gateway's Content-Security-Policy
(`smoke_checks.gateway_policy()`) and log no violation of it (issue #1332). A
`signed_out` route (/register, which GuestGuard sends a signed-in visitor
away from) opens in a second context of the module that never signs in.

The parameter routes open the objects `smoke_objects.SmokeObjects` creates
through the API with the admin's token, once, when the first of them runs,
and deletes at the end of the module under the teardown contract; a refused
delete fails the module's last test at teardown.

When the sign-in itself fails, the first test that needed it fails with the
sign-in's own error (and its artifacts), and every later test in the module
that needs it skips with a reason that names that test, so the report shows
one failure, not one per page; a failed create of the smoke objects is
reported the same way. The pages are only opened and scrolled: nothing here
clicks, types, or saves.
"""

from __future__ import annotations

import pytest

from .conftest import HOST_BASE_URL, driver_tarball, pw_login, pw_token, pw_tracked_page
from .smoke_checks import check_page, gateway_policy, report
from .smoke_objects import SmokeObjects
from .smoke_routes import ROUTES, Landmark, SmokeRoute

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

VIEWPORT = {"width": 1280, "height": 720}

# Every page is served through the gateway's frontend router, so every page must
# carry its Content-Security-Policy and log no violation of it (issue #1332).
POLICY = gateway_policy()


class SmokeSession:
    """The module's signed-in browser context and its one admin sign-in, plus
    the signed-out context the guest pages open in (made on first use)."""

    def __init__(self, browser) -> None:
        self.browser = browser
        self.context = browser.new_context(ignore_https_errors=True, viewport=VIEWPORT)
        self._guest = None
        self.signed_in = False
        self.failed_in: str | None = None
        self.token: str | None = None

    def guest_context(self):
        if self._guest is None:
            self._guest = self.browser.new_context(ignore_https_errors=True, viewport=VIEWPORT)
        return self._guest

    def close(self) -> None:
        try:
            if self._guest is not None:
                self._guest.close()
        finally:
            self.context.close()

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
            # The token the smoke objects are created and deleted with.
            self.token = pw_token(page)
            assert self.token, "the sign-in left no access_token in localStorage"
        except Exception:
            self.failed_in = nodeid
            raise
        self.signed_in = True


@pytest.fixture(scope="module")
def smoke_session(pw_browser):
    session = SmokeSession(pw_browser)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="module")
def smoke_objects():
    """The parameter routes' objects, deleted when the module ends."""
    objects = SmokeObjects(f"{HOST_BASE_URL}/api", driver_tarball())
    yield objects
    objects.teardown()


@pytest.fixture
def pw_page(smoke_session, request):
    """A fresh page in the module's signed-in context, or in its signed-out
    one for a `signed_out` route.

    Named pw_page on purpose: the e2e failure-artifact hook looks a failing
    test's page up under that name (tests/e2e/conftest.py), so a failure here
    leaves the same screenshot, page.html, and console.log as anywhere else.
    """
    callspec = getattr(request.node, "callspec", None)
    route = callspec.params.get("route") if callspec else None
    signed_out = isinstance(route, SmokeRoute) and route.signed_out
    context = smoke_session.guest_context() if signed_out else smoke_session.context
    with pw_tracked_page(context) as page:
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
        pw_page,
        f"{HOST_BASE_URL}/login",
        Landmark("heading", "HERD"),
        in_layout=False,
        policy=POLICY,
    )
    smoke_session.sign_in(pw_page, request.node.nodeid)
    assert not problems, report("/login", pw_page, problems)


@pytest.mark.parametrize("route", [pytest.param(route, id=route.route) for route in ROUTES])
def test_page_loads_renders_and_scrolls(
    pw_page, smoke_session, smoke_objects, request, route: SmokeRoute
):
    values: dict[str, str] = {}
    if not route.signed_out:
        smoke_session.sign_in(pw_page, request.node.nodeid)
        if route.fields():
            values = smoke_objects.ensure(smoke_session.token, request.node.nodeid)
    target, landmark, also = route.resolve(values)
    problems = check_page(
        pw_page,
        f"{HOST_BASE_URL}{target}",
        landmark,
        in_layout=route.in_layout,
        scroll_exempt=route.scroll_exempt,
        allowed=route.allowed_responses,
        also=also,
        policy=POLICY,
    )
    assert not problems, report(route.route, pw_page, problems)
