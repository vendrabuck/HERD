"""Template icons for the seeded templates: one glyph per device class.

Each icon is a small inline SVG drawn here as plain geometry (no icon set, no
vendor mark), sent as a base64 `data:` URL in a template's `icon`. The page's
Content-Security-Policy allows `img-src 'self' data:` (infra/traefik/dynamic.yml),
so a data URL loads where a remote one never would. The glyphs share one style:
a 24 unit grid, a 2 unit outline in gray-800 (#1f2937), no fill but a few dots,
so they read at the 16 to 32 px the inventory, the Equipment panel, and the
canvas draw them, on the blue PHYSICAL node, the purple dynamic node, and white.

Same class, same icon, whatever the vendor. `icon_for` is the ONE lookup, and it
refuses a class with no glyph rather than seeding a blank icon. The icon rides on
every device and port row a template's devices answer with and is copied into
saved canvases, so each data URL stays under ICON_MAX_CHARS
(tests/unit/test_seed_icons.py).
"""

import base64

ICON_MAX_CHARS = 700

# The device classes, as the seed names them (seedtools/catalog.py GENERIC_CATALOG
# uses the first six), plus the other kinds of template the seed creates.
ROUTER = "Router"
SWITCH = "Switch"
FIREWALL = "Firewall"
LOAD_BALANCER = "Load Balancer"
SERVER = "Server"
STORAGE = "Storage"
LAYER_1_SWITCH = "Layer 1 Switch"
LAYER_3_SWITCH = "Layer 3 Switch"
DEVICE_UNDER_TEST = "Device Under Test"
ENDPOINT = "Endpoint"
VIRTUAL_MACHINE = "Virtual Machine"

_STROKE = "#1f2937"

# The four outward arrows of a router, drawn inside a circle (ROUTER) or a square
# (LAYER_3_SWITCH).
_ROUTING_ARROWS = (
    "<path d='M12 10V5.5M10 7.5l2-2 2 2M12 14v4.5M10 16.5l2 2 2-2M10 12H5.5M7.5 10l-2 2 2 2"
    "M14 12h4.5M16.5 10l2 2-2 2'/>"
)

_GLYPHS = {
    ROUTER: "<circle cx='12' cy='12' r='10'/>" + _ROUTING_ARROWS,
    SWITCH: (
        "<rect x='2' y='5' width='20' height='14' rx='2'/>"
        "<path d='M6 9.5h12M15.5 7.5l2.5 2-2.5 2M18 14.5H6M8.5 12.5l-2.5 2 2.5 2'/>"
    ),
    LAYER_3_SWITCH: "<rect x='2.5' y='2.5' width='19' height='19' rx='2'/>" + _ROUTING_ARROWS,
    LAYER_1_SWITCH: (
        "<rect x='2' y='4' width='20' height='16' rx='2'/>"
        "<path d='M8 9l8 6M8 15l8-6'/>"
        "<g fill='#1f2937' stroke='none'><circle cx='6.5' cy='9' r='1.6'/>"
        "<circle cx='6.5' cy='15' r='1.6'/><circle cx='17.5' cy='9' r='1.6'/>"
        "<circle cx='17.5' cy='15' r='1.6'/></g>"
    ),
    FIREWALL: (
        "<rect x='3' y='4' width='18' height='16' rx='1'/>"
        "<path d='M3 9.3h18M3 14.7h18M9 4v5.3M15 4v5.3M12 9.3v5.4M9 14.7V20M15 14.7V20'/>"
    ),
    LOAD_BALANCER: (
        "<circle cx='5' cy='12' r='2.5'/><circle cx='19' cy='5' r='2'/>"
        "<circle cx='19' cy='12' r='2'/><circle cx='19' cy='19' r='2'/>"
        "<path d='M7.5 12H11M11 12l6.4-5.6M11 12h6M11 12l6.4 5.6'/>"
    ),
    SERVER: (
        "<rect x='6' y='2' width='12' height='20' rx='2'/>"
        "<path d='M9 6h6M9 9.5h6'/><circle cx='12' cy='16.5' r='1.8'/>"
    ),
    STORAGE: (
        "<ellipse cx='12' cy='5.5' rx='8' ry='3'/>"
        "<path d='M4 5.5v13c0 1.7 3.6 3 8 3s8-1.3 8-3v-13M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3'/>"
    ),
    DEVICE_UNDER_TEST: (
        "<rect x='6' y='6' width='12' height='12' rx='1.5'/>"
        "<path d='M9.5 2v4M14.5 2v4M9.5 18v4M14.5 18v4M2 9.5h4M2 14.5h4M18 9.5h4M18 14.5h4'/>"
    ),
    ENDPOINT: (
        "<rect x='2' y='3' width='20' height='13' rx='1.5'/><path d='M9.5 16l-1 5h7l-1-5M7 21h10'/>"
    ),
    VIRTUAL_MACHINE: (
        "<rect x='2.5' y='2.5' width='19' height='19' rx='3' stroke-dasharray='3.2 2.4'/>"
        "<rect x='7.5' y='7.5' width='9' height='9' rx='1'/>"
    ),
}


def _svg(glyph: str) -> str:
    return (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
        f"stroke='{_STROKE}' stroke-width='2' stroke-linecap='round' "
        f"stroke-linejoin='round'>{glyph}</svg>"
    )


def _data_url(svg: str) -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("ascii")).decode("ascii")


ICONS: dict[str, str] = {device_class: _data_url(_svg(g)) for device_class, g in _GLYPHS.items()}


class NoIconForClass(ValueError):
    """A device class the seed has no glyph for."""


def icon_for(device_class: str) -> str:
    """The icon data URL of `device_class`; a class with no glyph is refused."""
    try:
        return ICONS[device_class]
    except KeyError:
        raise NoIconForClass(
            f"no seed icon for the device class {device_class!r}; draw one in seedtools/icons.py"
        ) from None
