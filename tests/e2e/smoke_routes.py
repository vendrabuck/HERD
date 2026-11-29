"""The smoke pass's route table (issue #1303).

One entry per route that `frontend/src/routes.tsx` declares, read by
`tests/e2e/test_smoke_playwright.py`, which loads each page as an admin and
checks it renders, logs no console error, sends no failed same-origin request,
and lets the mouse wheel reach its last control. A route that is not loaded
is listed in EXEMPT with the reason.

Plain data with no imports from the e2e conftest, so a stack-free unit guard
can read it without loading Selenium, Playwright, or the repo-root `.env`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Landmark:
    """What proves the page rendered.

    kind "heading", "button", or "link": `page.get_by_role(kind, name=...)`;
    `name` is the exact accessible name, or with `pattern=True` a regular
    expression the whole name must match (a heading that appends a live
    count, "All Devices(3)", is one). kind "css": a CSS selector that must
    match exactly one visible element.
    """

    kind: str
    name: str
    pattern: bool = False


@dataclass(frozen=True)
class AllowedResponse:
    """A same-origin response of status 400 or above that a page's load may
    see, with the reason it is expected. `path` is a regular expression the
    URL path (no query string) must fully match."""

    method: str
    path: str
    status: int
    reason: str


@dataclass(frozen=True)
class SmokeRoute:
    """One routed page.

    `route` is the path exactly as routes.tsx spells it. `url` is what the
    browser opens when it differs from `route` (a route parameter filled from
    the objects the smoke module creates: `{device_id}`, `{template_id}`,
    `{topology_id}`, `{group_id}`, `{device_group_id}`). `in_layout` is
    whether the page renders inside AppLayout, whose `#main-content` then
    holds it; a page outside it is measured against the whole document.
    `scroll_exempt` names why the last-control check does not apply (empty:
    it applies).
    """

    route: str
    landmark: Landmark
    url: str = ""
    in_layout: bool = True
    scroll_exempt: str = ""
    allowed_responses: tuple[AllowedResponse, ...] = ()

    @property
    def target(self) -> str:
        return self.url or self.route


def _heading(name: str, *, pattern: bool = False) -> Landmark:
    return Landmark("heading", name, pattern)


def _counted(title: str) -> Landmark:
    """A heading that appends `(<total>)` once its list query answers."""
    return Landmark("heading", rf"{title}\s*(\(\d+\))?", pattern=True)


ROUTES: tuple[SmokeRoute, ...] = (
    SmokeRoute("/inventory", _counted("All Devices")),
    SmokeRoute("/templates", _counted("Templates")),
    SmokeRoute("/templates/new", _heading("Create Template")),
    SmokeRoute("/topology", _counted("Topologies")),
    SmokeRoute("/topology-templates", _counted("Topology Templates")),
    SmokeRoute("/reservations/calendar", Landmark("button", "Prev")),
    SmokeRoute("/reservations", Landmark("button", "New Reservation")),
    SmokeRoute("/settings", _heading("Settings")),
    SmokeRoute("/reporting", _heading("Utilization Report")),
    SmokeRoute("/admin/add-device", Landmark("button", "Add Device")),
    SmokeRoute("/admin/users", _heading("User Management")),
    SmokeRoute("/admin/groups", _heading("User Groups")),
    SmokeRoute("/admin/groups/new", _heading("Create User Group")),
    SmokeRoute("/admin/device-groups", _heading("Device Groups")),
    SmokeRoute("/admin/device-groups/new", _heading("Create Device Group")),
    SmokeRoute("/admin/connections", _heading("Connections")),
    SmokeRoute("/admin/drivers", _heading("Drivers")),
    SmokeRoute("/admin/grants", _heading("ACL Grants")),
    SmokeRoute("/admin/hypervisors", _heading("Hypervisors")),
    SmokeRoute("/admin/ldap-sync", _heading("LDAP Directory Sync")),
    SmokeRoute("/admin/purpose-review", _heading("Purpose Review")),
    SmokeRoute("/admin/about", _heading("About")),
    SmokeRoute("/config", _heading("HERD Configuration"), in_layout=False),
)
