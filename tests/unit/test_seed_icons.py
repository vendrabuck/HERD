"""The seeded templates' icons (seedtools/icons.py).

The invariant: every device and dynamic template the seed makes (`full` with the FRR
demo and the NOS lab on, then `manual`) carries the icon of its device class, one
glyph per class, each a small, inert SVG data URL; a run on a stack seeded before the
icons fills each of the seed's own templates whose icon is null, keeps every icon
already set, and changes nothing else; a run after that writes no template; and an
icon update the stack refuses fails the run like any other seed request.

Two layers: the glyphs themselves (parsed as XML, nothing that runs or fetches, the
size bound), and the seed through `cli.main` against the FakeStack
(tests/unit/seed_fake_stack.py) on the small catalog of test_seed_failures.py.
"""

from __future__ import annotations

import base64
import json
import re
import xml.etree.ElementTree as ET

import httpx
import pytest

from seedtools import manual
from seedtools.catalog import DEVICE_TEMPLATES, GENERIC_CATALOG
from seedtools.icons import (
    DEVICE_UNDER_TEST,
    ENDPOINT,
    ICON_MAX_CHARS,
    ICONS,
    LAYER_1_SWITCH,
    LAYER_3_SWITCH,
    ROUTER,
    SWITCH,
    VIRTUAL_MACHINE,
    NoIconForClass,
    icon_for,
)

from .seed_fake_stack import FakeStack
from .test_seed_failures import API_ROOT, _main, no_waits, small_catalog  # noqa: F401

PREFIX = "data:image/svg+xml;base64,"
SVG_NS = "{http://www.w3.org/2000/svg}"
# The elements a glyph may use: shapes and a group, nothing that runs, links, embeds,
# or styles.
SHAPES = {"svg", "g", "path", "circle", "ellipse", "rect", "line", "polyline", "polygon"}
TEMPLATE_PUT = re.compile(r"/inventory/templates/[^/]+")

# -- the glyphs --------------------------------------------------------------------------


def _decoded(url: str) -> str:
    assert url.startswith(PREFIX), url[:40]
    return base64.b64decode(url.removeprefix(PREFIX), validate=True).decode("ascii")


@pytest.mark.parametrize("device_class", sorted(ICONS))
def test_each_icon_is_an_inert_well_formed_svg_data_url(device_class):
    url = ICONS[device_class]
    assert len(url) <= ICON_MAX_CHARS, len(url)
    svg = _decoded(url)
    assert "<!" not in svg and "<?" not in svg  # no doctype, entity, or processing step
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG_NS}svg"
    assert root.get("viewBox") == "0 0 24 24"
    for element in root.iter():
        assert element.tag.startswith(SVG_NS), element.tag
        assert element.tag.removeprefix(SVG_NS) in SHAPES, element.tag
        for name, value in element.attrib.items():
            assert not name.lower().startswith("on"), name
            assert "href" not in name.lower(), name
            assert "style" != name.lower(), name
            assert not re.search(r"url\(|javascript:|https?:", value, re.I), (name, value)


def test_the_size_bound_is_700_characters():
    assert ICON_MAX_CHARS == 700


def test_every_class_has_its_own_glyph():
    decoded = [_decoded(url) for url in ICONS.values()]
    assert len(set(decoded)) == len(ICONS)


def test_a_class_with_no_glyph_is_refused():
    with pytest.raises(NoIconForClass) as refused:
        icon_for("Optical Transport")
    assert str(refused.value) == (
        "no seed icon for the device class 'Optical Transport'; draw one in seedtools/icons.py"
    )


def test_every_catalog_class_has_an_icon_and_each_template_its_class_s():
    by_name = {t["name"]: t for t in DEVICE_TEMPLATES}
    for vendor, device_class, model, _prefix in GENERIC_CATALOG:
        assert by_name.pop(f"{vendor} {model}")["icon"] == icon_for(device_class)
    # The four client OS templates, whatever their vendor, share the endpoint glyph.
    assert sorted(by_name) == [
        "Ubuntu Client",
        "Windows 10 Client",
        "Windows 11 Client",
        "macOS Client",
    ]
    assert {t["icon"] for t in by_name.values()} == {icon_for(ENDPOINT)}


# -- the seed ----------------------------------------------------------------------------

# Every template a full run with both labs and a manual run make, and its class; a
# port template carries no icon (None). A template the seed starts making fails
# test_every_seeded_template_carries_its_class_icon until it is listed here.
INFRA_CLASSES = {
    "L1-Switch-256": LAYER_1_SWITCH,
    "L2-Switch-48": SWITCH,
    "Cisco-Catalyst-6509": SWITCH,
    "NOS Lab SR Linux L2 Switch": SWITCH,
    "NOS Lab FRR L3 Switch": LAYER_3_SWITCH,
    "NOS Lab DUT": DEVICE_UNDER_TEST,
    "FRRouting Router": ROUTER,
    manual.L3_TEMPLATE_NAME: LAYER_3_SWITCH,
    manual.PATCH_TEMPLATE_NAME: LAYER_1_SWITCH,
    manual.ACCESS_TEMPLATE_NAME: SWITCH,
    manual.LEAF_TEMPLATE_NAME: SWITCH,
    manual.DYNAMIC_TEMPLATE_NAME: VIRTUAL_MACHINE,
    "1Gb Copper": None,
}


def _expected_icons() -> dict[str, str | None]:
    expected = {t["name"]: t["icon"] for t in DEVICE_TEMPLATES}
    expected.update({n: c and icon_for(c) for n, c in INFRA_CLASSES.items()})
    return expected


def _run(stack: FakeStack, patch, argv: list[str]) -> tuple[int, str, str]:
    patch.setenv("SEED_FRR", "1")
    patch.setenv("SEED_NOS", "1")
    patch.setattr(manual, "_sleep", lambda seconds: None)
    stack.now = manual.utc_now()
    return _main(stack, patch, argv)


@pytest.fixture(scope="module")
def seeded() -> FakeStack:
    """A stack after `full` (both labs on) and `manual`."""
    stack = FakeStack()
    with pytest.MonkeyPatch.context() as patch:
        assert _run(stack, patch, ["full"])[::2] == (0, "")
        stack.add_story_population()
        assert _run(stack, patch, ["manual"])[::2] == (0, "")
    return stack


def _icons(stack: FakeStack) -> dict[str, str | None]:
    return {name: t.get("icon") for name, t in stack.templates.items()}


def _template_puts(stack: FakeStack) -> list[dict]:
    """The body of each template update the stack answered, in order."""
    puts: list[dict] = []

    def record(request: httpx.Request):
        path = request.url.path.removeprefix(API_ROOT)
        if request.method == "PUT" and TEMPLATE_PUT.fullmatch(path):
            puts.append(json.loads(request.content))
        return None

    stack.on_request = record
    return puts


def _both_runs(stack: FakeStack, patch) -> str:
    out = ""
    for argv in (["full"], ["manual"]):
        code, run_out, err = _run(stack, patch, argv)
        assert (code, err) == (0, ""), run_out
        out += run_out
    return out


def test_every_seeded_template_carries_its_class_icon(seeded):
    assert _icons(seeded) == _expected_icons()


def test_a_fresh_seed_sends_no_template_update(seeded):
    assert not [r for r in seeded.requests if r[0] == "PUT" and TEMPLATE_PUT.fullmatch(r[1])]


NULLED = ["Aerendir RTR-9000", "macOS Client", "L1-Switch-256", "NOS Lab DUT", "FRRouting Router"]
NULLED_MANUAL = [manual.L3_TEMPLATE_NAME, manual.DYNAMIC_TEMPLATE_NAME]
SOMEONE_ELSES = "data:image/png;base64,iVBORw0KGgo="


def test_a_run_fills_each_null_icon_keeps_every_set_one_and_the_next_writes_none(
    seeded, monkeypatch
):
    """A stack seeded before the icons: nulls are filled, one per update naming only
    `icon`; an icon someone set, an empty one included, is kept; nothing else about a
    template changes; and the run after writes no template at all."""
    stack = seeded.clone()
    for name in NULLED + NULLED_MANUAL:
        stack.templates[name]["icon"] = None
    del stack.templates["Helix HF-3300"]["icon"]  # a row with no icon key reads as null
    stack.templates["Cobalt SRV-1U"]["icon"] = SOMEONE_ELSES
    stack.templates[manual.PATCH_TEMPLATE_NAME]["icon"] = ""
    before = stack.state()
    puts = _template_puts(stack)

    out = _both_runs(stack, monkeypatch)

    filled = [*NULLED, "Helix HF-3300", *NULLED_MANUAL]
    expected = _expected_icons()
    assert sorted(json.dumps(p, sort_keys=True) for p in puts) == sorted(
        json.dumps({"icon": expected[name]}, sort_keys=True) for name in filled
    )
    after = stack.state()
    assert after["template_icons"] == {
        **expected,
        "Cobalt SRV-1U": SOMEONE_ELSES,
        manual.PATCH_TEMPLATE_NAME: "",
    }
    assert {k: v for k, v in after.items() if k != "template_icons"} == {
        k: v for k, v in before.items() if k != "template_icons"
    }
    for name in filled:
        assert f"  Set the icon of template: {name}\n" in out, name
    assert out.count("Set the icon of template") == len(filled)

    puts.clear()
    again = stack.state()
    _both_runs(stack, monkeypatch)
    assert puts == []
    assert stack.state() == again


@pytest.mark.parametrize(
    ("argv", "name", "phase"),
    [
        (["full"], "Meridian MF-1800", "Templates"),
        (["manual"], manual.DYNAMIC_TEMPLATE_NAME, "Manual sample data"),
        (["manual"], manual.PATCH_TEMPLATE_NAME, "Manual sample data"),
    ],
    ids=["full", "the dynamic template", "a sample gear template"],
)
def test_an_icon_update_the_stack_refuses_fails_the_run(seeded, monkeypatch, argv, name, phase):
    stack = seeded.clone()
    stack.templates[name]["icon"] = None
    stack.fail_on = ("PUT", TEMPLATE_PUT.pattern, 1, 500)
    code, out, err = _run(stack, monkeypatch, argv)
    assert code == 1
    assert "Done." not in out
    tid = stack.templates[name]["id"]
    assert err.strip().splitlines()[-1] == (
        f"Seed failed in phase {phase!r}: 1 request not completed; "
        f"PUT {API_ROOT}/inventory/templates/{tid} answered 500"
    )
    assert "injected failure" not in out + err
    assert stack.templates[name]["icon"] is None
