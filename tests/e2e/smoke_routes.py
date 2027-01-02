"""The smoke pass's route table (issue #1303).

One entry per route that `frontend/src/routes.tsx` declares, read by
`tests/e2e/test_smoke_playwright.py`, which loads each page (as an admin, or
signed out for a guest page) and checks it renders, logs no console error,
sends no failed same-origin request, and lets the mouse wheel reach its last
control. A route that is not loaded is listed in EXEMPT with the reason.
`tests/unit/test_smoke_route_coverage.py` fails when a route is in neither, or
when an entry here names no route.

Plain data with no imports from the e2e conftest, so a stack-free unit guard
can read it without loading Selenium, Playwright, or the repo-root `.env`.
"""

from __future__ import annotations

from dataclasses import dataclass
from string import Formatter

# The fields a route's url and landmarks may name, filled from the objects the
# smoke module creates for the parameter routes (tests/e2e/smoke_objects.py,
# whose `values` holds exactly these keys).
PLACEHOLDERS = frozenset(
    {
        "device_id",
        "device_name",
        "template_id",
        "template_name",
        "topology_id",
        "topology_name",
        "group_id",
        "group_name",
        "device_group_id",
        "device_group_name",
    }
)


def _fields(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name is not None}


@dataclass(frozen=True)
class Landmark:
    """What proves the page rendered.

    kind "css": a CSS selector that must match exactly one visible element.
    kind "text": `page.get_by_text(name, exact=True)`, one visible element
    whose whole text is `name`. Any other kind is an ARIA role ("heading",
    "button", "link", "textbox"): `page.get_by_role(kind, name=...)`, where
    `name` is the exact accessible name, or with `pattern=True` a regular
    expression the whole name must match (a heading that appends a live
    count, "All Devices(3)", is one). `value`, when set, is what the element's
    value must equal (`to_have_value`: a form field's current value, so a
    page whose error state shows the same heading and an empty field fails).

    In a name that is not a pattern, and in `value`, `{field}` names one of
    PLACEHOLDERS (write a literal brace doubled); a pattern is never filled.
    """

    kind: str
    name: str
    pattern: bool = False
    value: str = ""

    def fields(self) -> set[str]:
        return _fields(self.value) | (set() if self.pattern else _fields(self.name))

    def filled(self, values: dict[str, str]) -> Landmark:
        if self.pattern:
            return self
        return Landmark(
            self.kind, self.name.format_map(values), False, self.value.format_map(values)
        )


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
    the objects the smoke module creates, one of PLACEHOLDERS: `{device_id}`,
    `{template_id}`, `{topology_id}`, `{group_id}`, `{device_group_id}`).
    `landmark` proves the page rendered; every landmark in `also` must show
    too (a parameter page names the object it loaded, which its error state
    cannot). `in_layout` is whether the page renders inside AppLayout, whose
    `#main-content` then holds it; a page outside it is measured against the
    whole document. `scroll_exempt` names why the last-control check does not
    apply (empty: it applies). `signed_out` opens the page in a context that
    never signed in (a GuestGuard page, which redirects a signed-in visitor).
    """

    route: str
    landmark: Landmark
    url: str = ""
    in_layout: bool = True
    scroll_exempt: str = ""
    allowed_responses: tuple[AllowedResponse, ...] = ()
    also: tuple[Landmark, ...] = ()
    signed_out: bool = False

    @property
    def target(self) -> str:
        return self.url or self.route

    def fields(self) -> set[str]:
        """The PLACEHOLDERS this route's url and landmarks name (empty: it
        needs no created object)."""
        out = _fields(self.target)
        for mark in (self.landmark, *self.also):
            out |= mark.fields()
        return out

    def resolve(self, values: dict[str, str]) -> tuple[str, Landmark, tuple[Landmark, ...]]:
        """The path to open and the landmarks to find, with `values` filled in."""
        return (
            self.target.format_map(values),
            self.landmark.filled(values),
            tuple(mark.filled(values) for mark in self.also),
        )


def _heading(name: str, *, pattern: bool = False) -> Landmark:
    return Landmark("heading", name, pattern)


def _counted(title: str) -> Landmark:
    """A heading that appends `(<total>)` once its list query answers.

    The count is required: InventoryPage, TemplatesPage, TopologyPage, and
    TopologyTemplatesPage render it as soon as the query has data, `(0)` for
    an empty list, and not while the query loads or after it fails, so the
    count proves the list answered.
    """
    return Landmark("heading", rf"{title}\s*\(\d+\)", pattern=True)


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
    SmokeRoute("/admin/create-with-ai", _heading("Create with AI")),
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
    SmokeRoute("/admin/api-tokens", _heading("API Tokens")),
    SmokeRoute("/admin/webhooks", _heading("Webhooks")),
    SmokeRoute("/admin/secrets", _heading("Secrets")),
    SmokeRoute("/admin/about", _heading("About")),
    SmokeRoute("/config", _heading("HERD Configuration"), in_layout=False),
    SmokeRoute("/register", Landmark("button", "Create account"), in_layout=False, signed_out=True),
    # The parameter routes: each opens an object the smoke module created
    # through the API, and names it, so the page's not-found or load-error
    # state (which keeps the same heading on the group pages) fails.
    SmokeRoute(
        "/inventory/:id",
        _heading("Device Details"),
        url="/inventory/{device_id}",
        also=(_heading("{device_name}"),),
    ),
    SmokeRoute(
        "/templates/:id",
        _heading("Template Details"),
        url="/templates/{template_id}",
        also=(_heading("{template_name}"),),
    ),
    SmokeRoute(
        "/topology/:id",
        Landmark("css", ".react-flow"),
        url="/topology/{topology_id}",
        also=(Landmark("text", "{topology_name}"),),
        scroll_exempt=(
            "the topology editor is `flex h-full overflow-hidden` by design: the React Flow "
            "canvas pans and its side panels scroll on their own (NO_PAGE_SCROLL_BY_DESIGN in "
            "frontend/src/test/pages/pageScrollContainer.test.tsx)"
        ),
    ),
    SmokeRoute(
        "/admin/groups/:id",
        _heading("Edit User Group"),
        url="/admin/groups/{group_id}",
        also=(Landmark("textbox", "Name", value="{group_name}"),),
    ),
    SmokeRoute(
        "/admin/device-groups/:id",
        _heading("Edit Device Group"),
        url="/admin/device-groups/{device_group_id}",
        also=(Landmark("textbox", "Name", value="{device_group_name}"),),
    ),
)

# Routes routes.tsx declares that the smoke pass does not load as a page of
# their own, each with the reason. A key is the path exactly as routes.tsx
# spells it (a `path={CONSTANT}` route under the constant's value).
EXEMPT: dict[str, str] = {
    "/topology/reservation": (
        "the editor of /topology/:id on the fork of a reservation that names no topology: it "
        "needs a running reservation of dynamic instances, and is opened from one by "
        "tests/e2e/test_reservation_instances_playwright.py"
    ),
    "/": "redirects (Navigate) to /login; renders no page of its own",
    "/login": (
        "loaded and judged by test_admin_signs_in_through_the_login_page in "
        "tests/e2e/test_smoke_playwright.py, before the admin signs in through it"
    ),
    "/login/sso": (
        "OidcCompletePage exchanges the handoff an OIDC callback sets, so a plain load is "
        "sent to /login?sso_error=failed; the browser path is covered by "
        "tests/e2e/test_oidc_login_playwright.py in the OIDC-mode stack phase"
    ),
    "/admin": "redirects (Navigate) to /admin/add-device, which ROUTES loads",
    "/dashboard": "redirects (Navigate) to /topology, which ROUTES loads",
    "*": "the catch-all redirects (Navigate) any unknown path to /topology, which ROUTES loads",
}
