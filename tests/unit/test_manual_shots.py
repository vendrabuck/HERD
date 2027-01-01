"""Unit tests for the pure parts of `scripts/manual_shots.py` (the manual's real screenshots).

No browser and no stack: the figure spec parser and its refusals, word for word; the
clip and percent geometry; the mark-choice rule (a bracket for a block, a plain pin for
anything smaller, the spec's mark and side first) and the mark geometry (a bracket at
each edge, a plain pin at each side, and the refusal of a mark that would leave the
clip, of a zero-size element, of one partly or wholly outside the clip, and of a block
with a corner side); the generated block (the `.shot-stage` and the full-size link);
the marker rewrite, its idempotence, its line ends, and its refusals; the orphan-marker
scan; the step kinds (`fill`, `select`, `drag`, `upload`, `click` with `modifiers`, a
signed-out `user = "none"`) and their refusals, word for word, an upload file outside
its spec's folder included, the bytes an upload hands the page, and the drag's points
and their viewport refusal; the request rule (the allowlists pinned as they are, each
read-only POST at its exact path and every near miss of it refused, the device import
only as an exact dry run and every other spelling refused), the route guard that
applies it on fake routes (a read continues, an allowed POST is sent with no redirect
followed, a redirect answer is aborted and recorded, a request that gets no answer is
aborted unrecorded), and the failure of a figure whose page sent a blocked request;
`_Run.figure` on fake browser objects (a request blocked before the capture, or while
the pins are measured or the image taken, fails the figure; a signed-out figure stores
no session) and `_Run._step`'s timeouts (a fill, a select, an upload, and a drag's
hover wait the step budget and fail naming the step); the not-visible refusal for a
clip or pin, on fake locators; the account lookup; and the wiring (lint lists, the
Makefile targets, every committed spec parses and names a manual page). These run in
per-PR CI, so the guard is pinned there. The browser half (signing in, running steps, measuring, the
screenshot) is exercised without a HERD stack by
`tests/e2e/test_manual_shots_engine_playwright.py`, which runs in the nightly and the
gates, not per PR, and against a seeded stack by `make manual-screenshots-check`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "manual_shots.py"
MAKEFILE = REPO_ROOT / "Makefile"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load():
    spec = importlib.util.spec_from_file_location("manual_shots", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up in sys.modules while the class body runs.
    sys.modules["manual_shots"] = module
    spec.loader.exec_module(module)
    return module


ms = _load()

GOOD = """
alt = "A dialog."
user = "user2"
route = "/reservations"
clip = 'role=dialog'

[[steps]]
action = "click"
selector = "#open"

[[pins]]
n = 2
selector = "#b"
side = "r"
mark = "bracket"
pad = 16

[[pins]]
n = 1
selector = "#a"
"""


def parse(text: str, figure_id: str = "user-reservations/detail-modal"):
    return ms.parse_spec(figure_id, text)


def refused(text: str, figure_id: str = "user-reservations/detail-modal") -> str:
    with pytest.raises(ms.SpecError) as info:
        parse(text, figure_id)
    return str(info.value)


# --- spec parsing ------------------------------------------------------------------------


def test_a_good_spec_parses_with_its_defaults_and_sorted_pins():
    spec = parse(GOOD)
    assert spec.id == "user-reservations/detail-modal"
    assert (spec.page, spec.name) == ("user-reservations", "detail-modal")
    assert spec.image == "assets/shots/user-reservations/detail-modal.png"
    assert spec.viewport == (1280, 1000)
    assert spec.margin == (24, 24, 24, 24)
    assert (spec.scale, spec.locale, spec.timezone, spec.css) == (
        2,
        "en-US",
        "America/Los_Angeles",
        "",
    )
    assert [p.n for p in spec.pins] == [1, 2]
    assert spec.pins[0] == ms.Pin(n=1, selector="#a")
    assert spec.pins[1] == ms.Pin(n=2, selector="#b", side="r", mark="bracket", pad=16)
    assert spec.steps == (ms.Step(action="click", selector="#open"),)


def test_margin_takes_one_number_or_four():
    assert parse(GOOD + "\n").margin == (24, 24, 24, 24)
    four = GOOD.replace("clip = ", "margin = [1, 2, 3, 4]\nclip = ")
    assert parse(four).margin == (1, 2, 3, 4)
    one = GOOD.replace("clip = ", "margin = 9\nclip = ")
    assert parse(one).margin == (9, 9, 9, 9)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            ('alt = "A dialog."\n', ""),
            'user-reservations/detail-modal: missing required key "alt"',
        ),
        (
            ('alt = "A dialog."', 'alt = "  "'),
            'user-reservations/detail-modal: "alt" must be a non-empty string',
        ),
        (
            ('alt = "A dialog."', 'alt = "A dialog."\ncolour = "red"'),
            'user-reservations/detail-modal: unknown key "colour"; known keys: alt, clip, '
            "css, expect_refused, locale, margin, pins, route, scale, steps, timezone, "
            "tolerate_blocked, user, viewport",
        ),
        (
            ('route = "/reservations"', 'route = "reservations"'),
            'user-reservations/detail-modal: "route" must be a path that starts with /',
        ),
        (
            ('user = "user2"', 'user = "user1001"'),
            "user-reservations/detail-modal: user 'user1001' is not a seeded account; use "
            "superadmin, admin1 to admin50, user1 to user1000, one the manual's story "
            "creates (newcomer), or none for a figure taken signed out",
        ),
        (
            ('user = "user2"', 'user = "jordan"'),
            "user-reservations/detail-modal: user 'jordan' is not a seeded account; use "
            "superadmin, admin1 to admin50, user1 to user1000, one the manual's story "
            "creates (newcomer), or none for a figure taken signed out",
        ),
        (
            ('user = "user2"', 'user = "user02"'),
            "user-reservations/detail-modal: user 'user02' is not a seeded account; use "
            "superadmin, admin1 to admin50, user1 to user1000, one the manual's story "
            "creates (newcomer), or none for a figure taken signed out",
        ),
        (
            ("clip = ", "viewport = [1280]\nclip = "),
            'user-reservations/detail-modal: "viewport" must be [width, height], each 200 to 4000',
        ),
        (
            ("clip = ", "viewport = [1280, 100]\nclip = "),
            'user-reservations/detail-modal: "viewport" must be [width, height], each 200 to 4000',
        ),
        (
            ("clip = ", "margin = [1, 2]\nclip = "),
            'user-reservations/detail-modal: "margin" must be a number or [top, right, '
            "bottom, left], each 0 to 400",
        ),
        (
            ("clip = ", "scale = 1.5\nclip = "),
            'user-reservations/detail-modal: "scale" must be 1, 2, or 3',
        ),
        (
            ("clip = ", "scale = true\nclip = "),
            'user-reservations/detail-modal: "scale" must be 1, 2, or 3',
        ),
        (
            ('action = "click"', 'action = "submit"'),
            "user-reservations/detail-modal: step 1: unknown action 'submit'; known "
            "actions: click, drag, expect, fill, goto, hover, press, select, upload",
        ),
        (
            ('selector = "#open"', 'route = "/x"'),
            'user-reservations/detail-modal: step 1 (click): needs "selector"',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nkey = "Enter"'),
            'user-reservations/detail-modal: step 1 (click): "key" does not apply to click',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nmax = 3'),
            'user-reservations/detail-modal: step 1 (click): "max" needs "until"',
        ),
        (
            ('selector = "#open"', 'selector = "#open"\nuntil = "#row"\nmax = 0'),
            'user-reservations/detail-modal: step 1 (click): "max" must be a whole number '
            "from 1 to 100",
        ),
        (
            ('side = "r"', 'side = "top"'),
            "user-reservations/detail-modal: pin 2: side 'top' is not one of tl, tr, bl, "
            "br, t, b, l, r",
        ),
        (
            ('mark = "bracket"', 'mark = "ring"'),
            "user-reservations/detail-modal: pin 2: mark 'ring' is not one of bracket, pin",
        ),
        (
            ('side = "r"', 'side = "tr"'),
            "user-reservations/detail-modal: pin 2: a bracket sits on one edge; side 'tr' "
            "is not one of t, b, l, r",
        ),
        (
            ("pad = 16", 'pad = 16\ncolor = "blue"'),
            'user-reservations/detail-modal: pin 2: unknown key "color"; known keys: mark, n, '
            "pad, selector, side",
        ),
        (
            ("pad = 16", "pad = 16\narrow = true"),
            'user-reservations/detail-modal: pin 2: unknown key "arrow"; known keys: mark, n, '
            "pad, selector, side",
        ),
        (
            ("pad = 16", "pad = 41"),
            'user-reservations/detail-modal: pin 2: "pad" must be a whole number from 0 to 40',
        ),
        # A bracket's pad is at least 14 (the pin's radius 11, its 2 px ring, 1 px gap).
        (
            ("pad = 16", "pad = 13"),
            'user-reservations/detail-modal: pin 2: a bracket\'s "pad" must be at least 14, '
            "so its pin stays clear of the element",
        ),
        (
            ("n = 2", "n = 0"),
            'user-reservations/detail-modal: pin entry 1: "n" must be a whole number from 1 up',
        ),
        (
            ("n = 2", "n = 1"),
            "user-reservations/detail-modal: pin number 1 appears twice",
        ),
        (
            ('selector = "#a"', 'shape = "ellipse"'),
            'user-reservations/detail-modal: pin 1: unknown key "shape"; known keys: mark, n, '
            "pad, selector, side",
        ),
    ],
)
def test_a_bad_spec_is_refused_with_its_message(change, message):
    old, new = change
    assert old in GOOD
    assert refused(GOOD.replace(old, new, 1)) == message


def test_a_spec_without_pins_is_refused():
    text = GOOD[: GOOD.index("[[pins]]")]
    assert refused(text) == "user-reservations/detail-modal: a figure needs at least one pin"


def test_a_spec_that_is_not_toml_is_refused():
    assert refused('alt = "unterminated').startswith(
        "user-reservations/detail-modal: not valid TOML: "
    )


@pytest.mark.parametrize("figure_id", ["Detail/modal", "user_reservations/x", "page", "a/b/c"])
def test_a_figure_id_must_be_two_slugs(figure_id):
    assert refused(GOOD, figure_id) == (
        f"{figure_id}: figure id {figure_id!r} must be <page>/<figure> in lower-case words "
        "joined by -"
    )


def test_superadmin_and_the_last_seeded_accounts_are_accepted():
    for user in ("superadmin", "admin1", "admin50", "user1", "user1000"):
        assert parse(GOOD.replace('"user2"', f'"{user}"')).user == user
    assert "admin51" in refused(GOOD.replace('"user2"', '"admin51"'))


def test_load_specs_reads_page_and_figure_from_the_path(tmp_path):
    (tmp_path / "quickstart").mkdir()
    (tmp_path / "quickstart" / "login.toml").write_text(GOOD)
    specs = ms.load_specs(tmp_path)
    assert [s.id for s in specs] == ["quickstart/login"]
    assert specs[0].path == tmp_path / "quickstart" / "login.toml"


def test_load_specs_refuses_a_spec_at_the_wrong_depth(tmp_path):
    (tmp_path / "loose.toml").write_text(GOOD)
    with pytest.raises(ms.SpecError) as info:
        ms.load_specs(tmp_path)
    assert str(info.value) == (
        f"{tmp_path / 'loose.toml'}: a spec must sit at <page>/<figure>.toml under {tmp_path}"
    )


def test_load_specs_names_the_file_of_a_bad_spec(tmp_path):
    (tmp_path / "quickstart").mkdir()
    bad = tmp_path / "quickstart" / "login.toml"
    bad.write_text(GOOD.replace('side = "r"', 'side = "x"'))
    with pytest.raises(ms.SpecError) as info:
        ms.load_specs(tmp_path)
    assert str(info.value).startswith(f"{bad}: pin 2: side 'x'")


# --- the step kinds: fill, select, drag, upload, click with modifiers, signed out ---------


def _with_steps(steps: str) -> str:
    """GOOD with its one step replaced by `steps` (TOML [[steps]] tables)."""
    return GOOD.replace('[[steps]]\naction = "click"\nselector = "#open"\n', steps)


def test_the_new_step_kinds_parse(tmp_path):
    page = tmp_path / "quickstart"
    page.mkdir()
    (page / "sample.csv").write_text("name\nx\n")
    (page / "fig.toml").write_text(
        _with_steps(
            '[[steps]]\naction = "fill"\nselector = "#q"\ntext = "HA pair"\n\n'
            '[[steps]]\naction = "select"\nselector = "#kind"\noption = "Physical"\n\n'
            '[[steps]]\naction = "drag"\nselector = "#card"\nto = "#pane"\n\n'
            '[[steps]]\naction = "drag"\nselector = "#card"\nto = "#pane"\noffset = [40, -5]\n\n'
            '[[steps]]\naction = "drag"\nselector = "#node"\noffset = [-120, 0]\n\n'
            '[[steps]]\naction = "click"\nselector = "#b"\nmodifiers = ["Control", "Shift"]\n\n'
            '[[steps]]\naction = "click"\nselector = "#next"\nuntil = "#row"\n'
            'modifiers = ["Alt"]\n\n'
            '[[steps]]\naction = "upload"\nselector = "#bulk-file"\nfile = "sample.csv"\n'
        )
    )
    (spec,) = ms.load_specs(tmp_path)
    assert spec.steps == (
        ms.Step(action="fill", selector="#q", text="HA pair"),
        ms.Step(action="select", selector="#kind", option="Physical"),
        ms.Step(action="drag", selector="#card", to="#pane"),
        ms.Step(action="drag", selector="#card", to="#pane", offset=(40, -5)),
        ms.Step(action="drag", selector="#node", offset=(-120, 0)),
        ms.Step(action="click", selector="#b", modifiers=("Control", "Shift")),
        ms.Step(action="click", selector="#next", until="#row", modifiers=("Alt",)),
        ms.Step(action="upload", selector="#bulk-file", file=(page / "sample.csv").resolve()),
    )


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        (
            '[[steps]]\naction = "fill"\nselector = "#q"\n',
            'step 1 (fill): needs "text"',
        ),
        (
            '[[steps]]\naction = "fill"\nselector = "#q"\ntext = " "\n',
            'step 1 (fill): "text" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "fill"\nselector = "#q"\ntext = 3\n',
            'step 1 (fill): "text" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "select"\nselector = "#q"\n',
            'step 1 (select): needs "option"',
        ),
        (
            '[[steps]]\naction = "select"\nselector = "#q"\noption = "a"\ntext = "b"\n',
            'step 1 (select): "text" does not apply to select',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\n',
            'step 1 (drag): needs "to", "offset", or both',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\noffset = [1]\n',
            'step 1 (drag): "offset" must be [x, y], whole CSS pixels from -4000 to 4000',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\noffset = [1.5, 2]\n',
            'step 1 (drag): "offset" must be [x, y], whole CSS pixels from -4000 to 4000',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\noffset = [4001, 0]\n',
            'step 1 (drag): "offset" must be [x, y], whole CSS pixels from -4000 to 4000',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\noffset = [true, 0]\n',
            'step 1 (drag): "offset" must be [x, y], whole CSS pixels from -4000 to 4000',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#card"\nto = ""\n',
            'step 1 (drag): "to" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\nto = "#c"\n',
            'step 1 (click): "to" does not apply to click',
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\noffset = [1, 1]\n',
            'step 1 (click): "offset" does not apply to click',
        ),
        (
            '[[steps]]\naction = "hover"\nselector = "#b"\nmodifiers = ["Shift"]\n',
            'step 1 (hover): "modifiers" does not apply to hover',
        ),
        (
            '[[steps]]\naction = "drag"\nselector = "#b"\noffset = [1, 1]\nmodifiers = ["Shift"]\n',
            'step 1 (drag): "modifiers" does not apply to drag',
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\nmodifiers = ["Ctrl"]\n',
            'step 1 (click): "modifiers" must be a list of distinct keys from Alt, Control, '
            "Meta, Shift",
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\nmodifiers = []\n',
            'step 1 (click): "modifiers" must be a list of distinct keys from Alt, Control, '
            "Meta, Shift",
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\nmodifiers = ["Shift", "Shift"]\n',
            'step 1 (click): "modifiers" must be a list of distinct keys from Alt, Control, '
            "Meta, Shift",
        ),
        (
            '[[steps]]\naction = "click"\nselector = "#b"\nmodifiers = "Shift"\n',
            'step 1 (click): "modifiers" must be a list of distinct keys from Alt, Control, '
            "Meta, Shift",
        ),
        (
            '[[steps]]\naction = "upload"\nselector = "#f"\n',
            'step 1 (upload): needs "file"',
        ),
        (
            '[[steps]]\naction = "fill"\nselector = "#q"\ntext = "a"\nfile = "x.csv"\n',
            'step 1 (fill): "file" does not apply to fill',
        ),
        # The type of an upload's file and a select's option, checked before either is
        # used: a number would otherwise reach Path() as a TypeError, or a Step.
        (
            '[[steps]]\naction = "upload"\nselector = "#f"\nfile = 3\n',
            'step 1 (upload): "file" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "upload"\nselector = "#f"\nfile = ""\n',
            'step 1 (upload): "file" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "upload"\nselector = "#f"\nfile = ["a.csv"]\n',
            'step 1 (upload): "file" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "select"\nselector = "#kind"\noption = 3\n',
            'step 1 (select): "option" must be a non-empty string',
        ),
        (
            '[[steps]]\naction = "select"\nselector = "#kind"\noption = " "\n',
            'step 1 (select): "option" must be a non-empty string',
        ),
    ],
)
def test_a_bad_new_step_is_refused_with_its_message(steps, message):
    assert refused(_with_steps(steps)) == f"user-reservations/detail-modal: {message}"


OUTSIDE = '"file" must be a relative path inside the spec\'s folder, with no ..'
TOML = (
    '"file" must not be a .toml file: every .toml file under scripts/manual_shot_specs '
    "is taken for a figure spec"
)


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("../escape.csv", OUTSIDE),
        ("sub/../../escape.csv", OUTSIDE),
        ("/etc/hostname", OUTSIDE),
        ("sub\\x.csv", OUTSIDE),
        ("missing.csv", "\"file\" 'missing.csv' is not a file in {folder}"),
        ("sub", "\"file\" 'sub' is not a file in {folder}"),
        ("link.csv", "\"file\" 'link.csv' is not a file in {folder}"),
    ],
)
def test_an_upload_file_outside_the_spec_folder_or_missing_is_refused(tmp_path, name, message):
    page = tmp_path / "quickstart"
    (page / "sub").mkdir(parents=True)
    (tmp_path / "escape.csv").write_text("x")
    # A link inside the folder that points outside it is refused too.
    (page / "link.csv").symlink_to(tmp_path / "escape.csv")
    path = page / "fig.toml"
    path.write_text(
        _with_steps(f'[[steps]]\naction = "upload"\nselector = "#f"\nfile = {name!r}\n')
    )
    with pytest.raises(ms.SpecError) as info:
        ms.load_specs(tmp_path)
    assert str(info.value) == f"{path}: step 1 (upload): " + message.format(folder=page)


@pytest.mark.parametrize("name", ["sample.toml", "sub/sample.toml"])
def test_an_upload_file_that_is_toml_is_refused(name):
    # load_specs reads every <page>/*.toml as a figure and refuses one deeper, so a TOML
    # sample beside its spec would stop the run on the sample itself; the step names
    # the reason instead (checked before the file is looked for).
    message = refused(
        _with_steps(f'[[steps]]\naction = "upload"\nselector = "#f"\nfile = {name!r}\n')
    )
    assert message == f"user-reservations/detail-modal: step 1 (upload): {TOML}"
    # Any other extension is looked for as usual.
    message = refused(
        _with_steps('[[steps]]\naction = "upload"\nselector = "#f"\nfile = "a.tom"\n')
    )
    assert message.endswith(
        "\"file\" 'a.tom' is not a file in " + str(ms.SPEC_DIR / "user-reservations")
    )


def test_an_upload_file_without_a_spec_path_is_looked_up_in_the_page_spec_folder():
    # parse_spec with no path resolves the file under scripts/manual_shot_specs/<page>.
    with pytest.raises(ms.SpecError) as info:
        parse(_with_steps('[[steps]]\naction = "upload"\nselector = "#f"\nfile = "none.csv"\n'))
    assert str(info.value) == (
        "user-reservations/detail-modal: step 1 (upload): \"file\" 'none.csv' is not a file in "
        f"{ms.SPEC_DIR / 'user-reservations'}"
    )


def test_upload_payload_hands_the_page_the_file_bytes_name_and_type(tmp_path):
    csv = tmp_path / "devices.csv"
    csv.write_bytes(b"name,template_name\r\nA,B\r\n")
    assert ms.upload_payload(csv) == {
        "name": "devices.csv",
        "mimeType": "text/csv",
        "buffer": b"name,template_name\r\nA,B\r\n",
    }
    blob = tmp_path / "blob.zzunknown"
    blob.write_bytes(b"\x00")
    assert ms.upload_payload(blob)["mimeType"] == "application/octet-stream"


def test_a_signed_out_figure_parses_and_signs_in_as_no_one():
    spec = parse(GOOD.replace('"user2"', '"none"'))
    assert spec.user == ms.SIGNED_OUT == "none"
    # No browser is needed: a signed-out figure never signs in.
    assert ms._Run(None, "https://h", check=True).session(spec) is None


@pytest.mark.parametrize("user", ["None", "nobody", "", "anonymous"])
def test_only_the_exact_word_none_is_signed_out(user):
    message = refused(GOOD.replace('"user2"', f'"{user}"'))
    if user:
        assert message.startswith(
            f"user-reservations/detail-modal: user {user!r} is not a seeded account"
        )
    else:
        assert message == 'user-reservations/detail-modal: "user" must be a non-empty string'


# --- drag geometry ------------------------------------------------------------------------

SOURCE = ms.Box(10, 20, 100, 40)  # centre (60, 40)
TARGET = ms.Box(300, 200, 400, 300)  # centre (500, 350)


def test_a_drag_starts_at_the_source_centre_and_drops_on_the_target_centre():
    assert ms.drag_points(SOURCE, TARGET, None, (1000, 800)) == ((60, 40), (500, 350))


def test_a_drag_offset_with_a_target_is_from_the_target_top_left():
    assert ms.drag_points(SOURCE, TARGET, (25, -10), (1000, 800)) == ((60, 40), (325, 190))


def test_a_drag_offset_alone_is_from_the_start():
    assert ms.drag_points(SOURCE, None, (-30, 100), (1000, 800)) == ((60, 40), (30, 140))


@pytest.mark.parametrize(
    ("source", "target", "offset", "message"),
    [
        (
            SOURCE,
            None,
            (940, 0),
            "the drag's drop point, x 1000 and y 40, lies outside the 1000x800 viewport",
        ),
        (
            SOURCE,
            None,
            (0, -40.5),
            "the drag's drop point, x 60 and y -0.5, lies outside the 1000x800 viewport",
        ),
        (
            ms.Box(-100, 20, 100, 40),
            TARGET,
            None,
            "the drag's start point, x -50 and y 40, lies outside the 1000x800 viewport",
        ),
        (
            SOURCE,
            ms.Box(900, 700, 300, 300),
            None,
            "the drag's drop point, x 1050 and y 850, lies outside the 1000x800 viewport",
        ),
    ],
)
def test_a_drag_point_outside_the_viewport_is_refused(source, target, offset, message):
    with pytest.raises(ms.ShotError) as info:
        ms.drag_points(source, target, offset, (1000, 800))
    assert str(info.value) == message


def test_a_drag_point_on_the_last_pixel_is_taken():
    assert ms.drag_points(SOURCE, None, (939.5, 759.5), (1000, 800))[1] == (999.5, 799.5)
    assert ms.drag_points(SOURCE, None, (-60, -40), (1000, 800))[1] == (0, 0)


# --- geometry ----------------------------------------------------------------------------


def test_clip_box_grows_the_element_by_the_margin_to_whole_pixels():
    clip = ms.clip_box(ms.Box(100.4, 50.6, 200.2, 99.1), (10, 20, 30, 40), (1000, 800))
    # left floor(100.4) - 40, top floor(50.6) - 10, right ceil(300.6) + 20, bottom
    # ceil(149.7) + 30.
    assert clip == ms.Box(60, 40, 321 - 60, 180 - 40)


@pytest.mark.parametrize(
    "element",
    [
        ms.Box(9.5, 100, 10, 10),
        ms.Box(100, 9.5, 10, 10),
        ms.Box(980.5, 100, 10, 10),
        ms.Box(100, 780.5, 10, 10),
    ],
)
def test_clip_box_refuses_a_clip_past_the_viewport(element):
    with pytest.raises(ms.ShotError) as info:
        ms.clip_box(element, (10, 10, 10, 10), (1000, 800))
    assert "runs past the 1000x800 viewport; enlarge the viewport or reduce the margin" in str(
        info.value
    )


def test_clip_box_takes_a_clip_that_touches_the_viewport_edges():
    assert ms.clip_box(ms.Box(10, 10, 980, 780), (10, 10, 10, 10), (1000, 800)) == ms.Box(
        0, 0, 1000, 800
    )


def test_pin_percent_is_relative_to_the_clip_to_two_decimals():
    clip = ms.Box(100, 200, 800, 400)
    assert ms.pin_percent(ms.Box(100, 200, 800, 400), clip) == (0.0, 0.0, 100.0, 100.0)
    assert ms.pin_percent(ms.Box(300, 300, 80, 40), clip) == (25.0, 25.0, 10.0, 10.0)
    assert ms.pin_percent(ms.Box(101, 201, 1, 3), clip) == (0.12, 0.25, 0.12, 0.75)


@pytest.mark.parametrize(
    ("pin", "message"),
    [
        (ms.Box(99, 300, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 199, 10, 10), "the element lies outside the clip"),
        (ms.Box(895, 300, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 595, 10, 10), "the element lies outside the clip"),
        (ms.Box(300, 300, 0, 10), "the element has no area (is it hidden?)"),
        (ms.Box(300, 300, 10, 0), "the element has no area (is it hidden?)"),
    ],
)
def test_pin_percent_refuses_a_pin_off_the_image(pin, message):
    with pytest.raises(ms.ShotError) as info:
        ms.pin_percent(pin, ms.Box(100, 200, 800, 400))
    assert str(info.value) == message


# --- the mark: which one, and where ------------------------------------------------------


def test_the_size_rule_gives_a_block_a_bracket_and_anything_smaller_a_pin():
    pin = ms.Pin(n=1, selector="#a")
    top = ms.Pin(n=1, selector="#a", side="t")
    # A block is at least 240 wide AND 36 tall; one pixel short on either axis is a pin.
    assert ms.choose_mark(top, ms.Box(0, 0, 240, 36)) == ("bracket", "t")
    assert ms.choose_mark(top, ms.Box(0, 0, 239.9, 36)) == ("pin", "t")
    assert ms.choose_mark(top, ms.Box(0, 0, 240, 35.9)) == ("pin", "t")
    assert ms.choose_mark(pin, ms.Box(0, 0, 718, 292)) == ("bracket", "r")
    assert ms.choose_mark(pin, ms.Box(0, 0, 239.9, 300)) == ("pin", "tr")
    assert ms.choose_mark(pin, ms.Box(0, 0, 800, 35.9)) == ("pin", "tr")
    assert ms.choose_mark(pin, ms.Box(0, 0, 67, 32)) == ("pin", "tr")
    assert ms.choose_mark(pin, ms.Box(0, 0, 0, 0)) == ("pin", "tr")


def test_a_bracket_is_never_shorter_than_its_pin():
    # The edge a bracket runs along is at least 64 CSS px: the height for l and r, the
    # width for t and b. Under that the block gets a plain pin, on the spec's side or tr.
    pin = ms.Pin(n=1, selector="#a")
    assert ms.choose_mark(pin, ms.Box(0, 0, 718, 64)) == ("bracket", "r")
    assert ms.choose_mark(pin, ms.Box(0, 0, 718, 63.9)) == ("pin", "tr")
    assert ms.choose_mark(pin, ms.Box(0, 0, 718, 40)) == ("pin", "tr")
    right = ms.Pin(n=10, selector="#a", side="r")
    assert ms.choose_mark(right, ms.Box(0, 0, 718, 40)) == ("pin", "r")
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="l"), ms.Box(0, 0, 300, 63.9)) == (
        "pin",
        "l",
    )
    # A t or b bracket runs along the width, which a block has at 240 or more.
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="b"), ms.Box(0, 0, 240, 40)) == (
        "bracket",
        "b",
    )
    # The real detail modal's dynamic instances group, 718 by 40: a plain pin.
    assert ms.choose_mark(right, ms.Box(0, 0, 718, 40.5)) == ("pin", "r")


def test_a_block_too_short_for_a_bracket_gets_a_pin_at_its_corner_side():
    # The length fallback comes before the corner refusal: a corner names its left or
    # right letter's edge, so `tr` measures the height.
    corner = ms.Pin(n=1, selector="#a", side="tr")
    assert ms.choose_mark(corner, ms.Box(0, 0, 718, 40)) == ("pin", "tr")
    assert ms.choose_mark(corner, ms.Box(0, 0, 718, 63.9)) == ("pin", "tr")
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="bl"), ms.Box(0, 0, 300, 63.9)) == (
        "pin",
        "bl",
    )
    # At 64 the block is long enough for a bracket, so its corner side is refused.
    with pytest.raises(ms.ShotError) as info:
        ms.choose_mark(corner, ms.Box(0, 0, 718, 64))
    assert str(info.value) == (
        "the element is a block (718x64 CSS px, at least 240x36), so it gets a bracket on "
        "one edge, and side 'tr' is a corner; set side to t, b, l, or r, or mark = \"pin\""
    )


@pytest.mark.parametrize(
    ("side", "element", "message"),
    [
        (
            "r",
            ms.Box(0, 0, 60, 30),
            "a bracket on the right edge would be 30 CSS px long, shorter than the 64 a "
            'bracket needs; choose another side or mark = "pin"',
        ),
        (
            "t",
            ms.Box(0, 0, 63.9, 300),
            "a bracket on the top edge would be 63.9 CSS px long, shorter than the 64 a "
            'bracket needs; choose another side or mark = "pin"',
        ),
    ],
)
def test_a_bracket_the_spec_asks_for_on_a_short_edge_is_refused(side, element, message):
    with pytest.raises(ms.ShotError) as info:
        ms.choose_mark(ms.Pin(n=1, selector="#a", side=side, mark="bracket"), element)
    assert str(info.value) == message
    # 64 exactly is long enough.
    long_enough = ms.Box(0, 0, 64, 64)
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side=side, mark="bracket"), long_enough) == (
        "bracket",
        side,
    )


def test_the_spec_mark_and_side_win_over_the_size_rule():
    big, small = ms.Box(0, 0, 700, 200), ms.Box(0, 0, 60, 30)
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", mark="pin"), big) == ("pin", "tr")
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", mark="bracket"), ms.Box(0, 0, 60, 64)) == (
        "bracket",
        "r",
    )
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="l"), big) == ("bracket", "l")
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="bl"), small) == ("pin", "bl")
    assert ms.choose_mark(ms.Pin(n=1, selector="#a", side="t", mark="pin"), big) == ("pin", "t")


def test_a_block_whose_spec_names_a_corner_is_refused():
    with pytest.raises(ms.ShotError) as info:
        ms.choose_mark(ms.Pin(n=1, selector="#a", side="tr"), ms.Box(0, 0, 718, 64.5))
    assert str(info.value) == (
        "the element is a block (718x64.5 CSS px, at least 240x36), so it gets a bracket on "
        "one edge, and side 'tr' is a corner; set side to t, b, l, or r, or mark = \"pin\""
    )


# The element is 300x100 at (100, 100) in a 600x400 clip. A plain pin's default pad 7
# makes the padded box x 93 to 407, y 93 to 207; a bracket's default pad 14 makes it
# x 86 to 414, y 86 to 214. A bracket is a line on the padded edge as long as the
# element's own edge, with 6 px arms; its pin is the middle of the line.
ELEMENT = ms.Box(100, 100, 300, 100)


@pytest.mark.parametrize(
    ("side", "pin", "bracket"),
    [
        ("r", (414, 150), ((408, 100), (414, 100), (414, 200), (408, 200))),
        ("l", (86, 150), ((92, 100), (86, 100), (86, 200), (92, 200))),
        ("t", (250, 86), ((100, 92), (100, 86), (400, 86), (400, 92))),
        ("b", (250, 214), ((100, 208), (100, 214), (400, 214), (400, 208))),
    ],
)
def test_a_bracket_at_each_edge(side, pin, bracket):
    layout = ms.mark_layout("bracket", side, None, ELEMENT, (600, 400))
    assert layout == ms.MarkLayout(pin=pin, bracket=bracket)


@pytest.mark.parametrize(
    ("side", "pin"),
    [
        # 17 px out from the padded box on its side, both ways for a corner.
        ("t", (250, 76)),
        ("b", (250, 224)),
        ("l", (76, 150)),
        ("r", (424, 150)),
        ("tl", (76, 76)),
        ("tr", (424, 76)),
        ("bl", (76, 224)),
        ("br", (424, 224)),
    ],
)
def test_a_plain_pin_at_each_side(side, pin):
    assert ms.mark_layout("pin", side, None, ELEMENT, (600, 400)) == ms.MarkLayout(pin=pin)


def test_pad_moves_the_bracket_and_the_pin():
    layout = ms.mark_layout("bracket", "r", 20, ELEMENT, (600, 400))
    assert layout.pin == (420, 150)
    assert layout.bracket[1] == (420, 100)
    assert ms.mark_layout("pin", "t", 2, ELEMENT, (600, 400)).pin == (250, 81)


def test_a_bracket_s_pin_never_covers_its_element():
    # At the default pad and at the minimum 14, the pin's disc and white ring (13 px from
    # its centre) end 1 px short of the element's edge, on every side.
    for pad in (None, 14):
        for side in ("r", "l", "t", "b"):
            px, py = ms.mark_layout("bracket", side, pad, ELEMENT, (600, 400)).pin
            gap = {"r": px - 400, "l": 100 - px, "t": 100 - py, "b": py - 200}[side]
            assert gap - (ms.PIN_RADIUS + ms.PIN_HALO) == 1
    with pytest.raises(ms.ShotError) as info:
        ms.mark_layout("bracket", "r", 13, ELEMENT, (600, 400))
    assert str(info.value) == (
        "a bracket's pad is 13, under 14, so its pin would cover the element; leave pad out, "
        'set it to 14 or more, or mark = "pin"'
    )


@pytest.mark.parametrize(
    ("mark", "side", "element", "message"),
    [
        # The bracket's pin (radius 11, 2 px white ring) sits on a line 14 px out: it
        # needs 27 px of clip beyond the element on that side.
        (
            "bracket",
            "r",
            ms.Box(100, 100, 474, 100),
            "the bracket on the right side reaches x 601, past the clip's right edge at "
            "600; widen the spec's margin on that side or choose another side",
        ),
        (
            "bracket",
            "l",
            ms.Box(26, 100, 300, 100),
            "the bracket on the left side reaches x -1, past the clip's left edge; widen "
            "the spec's margin on that side or choose another side",
        ),
        (
            "bracket",
            "t",
            ms.Box(100, 26, 300, 100),
            "the bracket on the top side reaches y -1, past the clip's top edge; widen the "
            "spec's margin on that side or choose another side",
        ),
        (
            "bracket",
            "b",
            ms.Box(100, 100, 300, 274),
            "the bracket on the bottom side reaches y 401, past the clip's bottom edge at "
            "400; widen the spec's margin on that side or choose another side",
        ),
        # A plain pin on top needs 7 + 17 + 13 = 37 px above the element.
        (
            "pin",
            "t",
            ms.Box(100, 36, 300, 100),
            "the pin on the top side reaches y -1, past the clip's top edge; widen the "
            "spec's margin on that side or choose another side",
        ),
        (
            "pin",
            "br",
            ms.Box(100, 100, 464, 100),
            "the pin on the bottom right side reaches x 601, past the clip's right edge at "
            "600; widen the spec's margin on that side or choose another side",
        ),
        # An element larger than the clip: its mark cannot fit on any side.
        (
            "bracket",
            "r",
            ms.Box(-10, -10, 620, 420),
            "the bracket on the right side reaches x 637, past the clip's right edge at "
            "600; widen the spec's margin on that side or choose another side",
        ),
    ],
)
def test_a_mark_that_would_leave_the_clip_is_refused(mark, side, element, message):
    with pytest.raises(ms.ShotError) as info:
        ms.mark_layout(mark, side, None, element, (600, 400))
    assert str(info.value) == message


def test_a_mark_that_just_fits_is_taken():
    # 27 px beyond the element on the right: the pin's ring touches the clip edge.
    assert ms.mark_layout("bracket", "r", None, ms.Box(100, 100, 473, 100), (600, 400)).pin == (
        587,
        150,
    )
    assert ms.mark_layout("pin", "t", None, ms.Box(100, 37, 300, 100), (600, 400)).pin == (250, 13)


CLIP = ms.Box(100, 200, 600, 400)


def test_place_pin_measures_chooses_and_checks():
    # The element in page pixels; the clip starts at (100, 200).
    placed = ms.place_pin(ms.Pin(n=8, selector="#g"), ms.Box(160, 260, 480, 120), CLIP)
    assert placed == ms.Placed(box=ms.Box(10.0, 15.0, 80.0, 30.0), mark="bracket", side="r")
    tab = ms.place_pin(ms.Pin(n=1, selector="#t", side="t", pad=2), ms.Box(160, 260, 67, 32), CLIP)
    assert tab == ms.Placed(box=ms.Box(10.0, 15.0, 11.17, 8.0), mark="pin", side="t")


@pytest.mark.parametrize(
    ("element", "message"),
    [
        # zero size: refused before the mark is chosen
        (ms.Box(300, 300, 0, 0), "the element has no area (is it hidden?)"),
        # partly off the clip (and so off the screenshot)
        (ms.Box(650, 300, 100, 40), "the element lies outside the clip"),
        (ms.Box(300, 190, 100, 40), "the element lies outside the clip"),
        # larger than the clip
        (ms.Box(90, 190, 620, 420), "the element lies outside the clip"),
        # inside the clip, but its bracket's pin is not
        (
            ms.Box(200, 300, 485, 100),
            "the bracket on the right side reaches x 612, past the clip's right edge at "
            "600; widen the spec's margin on that side or choose another side",
        ),
    ],
)
def test_place_pin_refuses_an_element_it_cannot_mark(element, message):
    with pytest.raises(ms.ShotError) as info:
        ms.place_pin(ms.Pin(n=1, selector="#a"), element, CLIP)
    assert str(info.value) == message


# --- the block ---------------------------------------------------------------------------


def test_render_block_is_an_image_one_box_per_pin_and_the_full_size_link():
    spec = parse(GOOD.replace('"A dialog."', '"A <dialog> & \\"its\\" pins."'))
    block = ms.render_block(
        spec,
        (896, 794),
        {
            1: ms.Placed(ms.Box(9.93, 14.36, 7.46, 4.0), "pin", "tr"),
            2: ms.Placed(ms.Box(0.0, 50.0, 100.0, 3.27), "bracket", "r"),
        },
    )
    assert block == (
        '<div class="shot-stage shot-real">\n'
        '  <img src="assets/shots/user-reservations/detail-modal.png" width="896" '
        'height="794" alt="A &lt;dialog&gt; &amp; &quot;its&quot; pins." loading="lazy" '
        'decoding="async" />\n'
        '  <span class="shot-pin" style="left:9.93%;top:14.36%;width:7.46%;height:4%" '
        'data-anno="1" data-anno-pin="tr" data-anno-noring aria-hidden="true"></span>\n'
        '  <span class="shot-pin" style="left:0%;top:50%;width:100%;height:3.27%" '
        'data-anno="2" data-anno-pin="r" data-anno-shape="bracket" data-anno-pad="16" '
        'aria-hidden="true"></span>\n'
        "</div>\n"
        '<a class="shot-full" href="assets/shots/user-reservations/detail-modal.png">Open the '
        "full-size image</a>"
    )


def test_render_block_never_writes_a_colour_an_arrow_or_a_ring():
    block = ms.render_block(
        parse(GOOD),
        (10, 10),
        {
            1: ms.Placed(ms.Box(1, 1, 1, 1), "pin", "t"),
            2: ms.Placed(ms.Box(1, 1, 1, 1), "bracket", "l"),
        },
    )
    for attr in ("data-anno-color", "data-anno-arrow", 'data-anno-shape="rect"', "ellipse"):
        assert attr not in block
    assert block.count("data-anno-noring") == 1
    assert block.count('data-anno-shape="bracket"') == 1


# --- the marker rewrite ------------------------------------------------------------------

FIG = "user-reservations/detail-modal"
START, END = ms.markers(FIG)
PAGE = (
    '<figure class="shot">\n'
    '  <div class="shot-frame">\n'
    f"    {START}\n"
    "    <p>old mock</p>\n"
    f"      {END}\n"
    "  </div>\n"
    '  <p class="shotcap">Caption.</p>\n'
    "</figure>\n"
)
BLOCK = '<div class="shot-stage shot-real">\n\n  <img />\n</div>'


def test_replace_block_rewrites_only_between_the_markers_at_the_start_indent():
    out = ms.replace_block(PAGE, FIG, BLOCK, "page.html")
    assert out == (
        '<figure class="shot">\n'
        '  <div class="shot-frame">\n'
        f"    {START}\n"
        '    <div class="shot-stage shot-real">\n'
        "\n"
        "      <img />\n"
        "    </div>\n"
        f"    {END}\n"
        "  </div>\n"
        '  <p class="shotcap">Caption.</p>\n'
        "</figure>\n"
    )


def test_replace_block_is_idempotent():
    once = ms.replace_block(PAGE, FIG, BLOCK, "page.html")
    assert ms.replace_block(once, FIG, BLOCK, "page.html") == once


def test_replace_block_leaves_another_figures_block_alone():
    other_start, other_end = ms.markers("user-reservations/calendar")
    page = PAGE + f"{other_start}\nkeep me\n{other_end}\n"
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert out.endswith(f"{other_start}\nkeep me\n{other_end}\n")


def test_replace_block_with_markers_on_one_line_mid_text():
    page = f"<div>{START}{END}</div>"
    assert (
        ms.replace_block(page, FIG, "<b>x</b>", "p.html") == f"<div>{START}\n<b>x</b>\n{END}</div>"
    )


@pytest.mark.parametrize(
    ("page", "message"),
    [
        (
            PAGE.replace(START, ""),
            f"{FIG}: page.html has no start marker {START}; put the start and end markers "
            "inside the figure's shot-frame",
        ),
        (
            PAGE.replace(END, ""),
            f"{FIG}: page.html has no end marker {END}; put the start and end markers inside "
            "the figure's shot-frame",
        ),
        (
            PAGE + START,
            f"{FIG}: page.html has the start marker {START} 2 times; keep exactly one",
        ),
        (
            PAGE + END + END,
            f"{FIG}: page.html has the end marker {END} 3 times; keep exactly one",
        ),
        (
            f"{END}\n{START}\n",
            f"{FIG}: page.html has the end marker before the start marker",
        ),
        (
            PAGE.replace(START, f"<!-- shot:{FIG}:start-->"),
            f"{FIG}: page.html has no start marker {START}; put the start and end markers "
            "inside the figure's shot-frame",
        ),
    ],
)
def test_replace_block_refuses_bad_markers(page, message):
    with pytest.raises(ms.ShotError) as info:
        ms.replace_block(page, FIG, BLOCK, "page.html")
    assert str(info.value) == message


def test_replace_block_refuses_another_figures_marker_between_the_markers():
    other_start, other_end = ms.markers("user-reservations/calendar")
    for inner in (f"{other_start}\nkeep me\n{other_end}", other_start, other_end):
        page = PAGE.replace("<p>old mock</p>", inner)
        with pytest.raises(ms.ShotError) as info:
            ms.replace_block(page, FIG, BLOCK, "page.html")
        assert str(info.value) == (
            f"{FIG}: page.html has a marker of user-reservations/calendar between the start "
            f"and end markers of {FIG}; give each figure its own block, outside the other's"
        )


def test_replace_block_keeps_crlf_line_ends():
    page = PAGE.replace("\n", "\r\n")
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert out == ms.replace_block(PAGE, FIG, BLOCK, "page.html").replace("\n", "\r\n")
    assert "\n" not in out.replace("\r\n", "")


def test_replace_block_keeps_the_spaces_after_the_start_marker():
    page = PAGE.replace(f"{START}\n", f"{START}  \n")
    out = ms.replace_block(page, FIG, BLOCK, "page.html")
    assert f"    {START}  \n    <div" in out
    assert ms.replace_block(out, FIG, BLOCK, "page.html") == out


def test_a_crlf_page_round_trips_through_read_and_write(tmp_path):
    path = tmp_path / "page.html"
    path.write_bytes(PAGE.replace("\n", "\r\n").encode())
    text = ms.read_page(path)
    assert text == PAGE.replace("\n", "\r\n")
    ms.write_page(path, ms.replace_block(text, FIG, BLOCK, "page.html"))
    written = path.read_bytes()
    assert written.count(b"\r\n") == written.count(b"\n") > 0
    # An LF page stays LF.
    path.write_bytes(PAGE.encode())
    ms.write_page(path, ms.replace_block(ms.read_page(path), FIG, BLOCK, "page.html"))
    assert b"\r" not in path.read_bytes()


def test_orphan_markers_names_a_marker_with_no_spec(tmp_path):
    (tmp_path / "a.html").write_text(PAGE)
    other = ms.markers("a/b")
    (tmp_path / "b.html").write_text(f"{other[0]}{other[1]}")
    assert ms.orphan_markers(tmp_path, {FIG}) == [
        "a/b: b.html has a shot marker but no spec scripts/manual_shot_specs/a/b.toml exists"
    ]
    assert ms.orphan_markers(tmp_path, {FIG, "a/b"}) == []


def test_the_real_manual_has_no_orphan_markers():
    ids = {s.id for s in ms.load_specs(ms.SPEC_DIR)}
    assert ms.orphan_markers(ms.MANUAL_DIR, ids) == []


# --- requests and accounts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url", "allowed"),
    [
        ("GET", "https://h/api/reservations/?all=true", True),
        ("get", "https://h/anything", True),
        ("HEAD", "https://h/x", True),
        ("OPTIONS", "https://h/api/x", True),
        ("POST", "https://h/api/auth/login", True),
        ("POST", "https://h/api/auth/refresh", True),
        ("POST", "https://h/api/auth/refresh?", True),
        # The sign-in and the refresh only as the frontend sends them: exact path, no
        # query; a trailing or doubled slash, a dot segment, an encoding, or a query is
        # refused, as for the read-only POSTs.
        ("POST", "https://h/api/auth/refresh?x=1", False),
        ("POST", "https://h/api/auth/login?next=/x", False),
        ("POST", "https://h/api/auth/refresh/", False),
        ("POST", "https://h/api/auth/login/", False),
        ("POST", "https://h/api/auth/login//", False),
        ("POST", "https://h/api/auth/refresh///?x=1", False),
        ("POST", "https://h//api/auth/login", False),
        ("POST", "https://h/api//auth/login", False),
        ("POST", "https://h/api/auth/./login", False),
        ("POST", "https://h/api/x/../auth/login", False),
        ("POST", "https://h/api/auth/%6Cogin", False),
        ("POST", "https://h/api/auth%2Flogin", False),
        ("POST", "https://h/api/auth/login;x=1", False),
        ("POST", "https://h/API/auth/login", False),
        ("POST", "https://h/api/auth/logout", False),
        ("POST", "https://h/api/reservations/", False),
        ("PUT", "https://h/api/auth/login", False),
        ("PATCH", "https://h/api/user-profile/preferences", False),
        ("DELETE", "https://h/api/reservations/1", False),
        ("POST", "https://h/api/auth/login-options", False),
        ("POST", "https://h/api/x?next=/api/auth/login", False),
        ("POST", "https://h:443/api/auth/login", True),
        ("POST", "HTTPS://H/api/auth/login", True),
        # Another origin, or the allowed path as a suffix of another path, is refused.
        ("POST", "https://evil.example/api/auth/login", False),
        ("POST", "https://h/api/inventory/api/auth/login", False),
        ("POST", "http://h/api/auth/login", False),
        ("POST", "https://h:8443/api/auth/login", False),
        ("POST", "https://h.evil.example/api/auth/login", False),
        ("POST", "https://h/x/api/auth/refresh", False),
        ("GET", "https://elsewhere.example/font.woff2", True),
    ],
)
def test_only_reads_the_sign_in_and_the_refresh_are_allowed(method, url, allowed):
    assert ms.is_allowed_request(method, url, "https://h") is allowed


def test_the_allowed_writes_sit_under_the_base_url_s_path():
    base = "https://h/herd/"
    assert ms.is_allowed_request("POST", "https://h/herd/api/auth/login", base)
    assert not ms.is_allowed_request("POST", "https://h/api/auth/login", base)
    assert ms.is_allowed_request("POST", "https://h/herd/api/inventory/devices/batch", base)
    assert not ms.is_allowed_request("POST", "https://h/api/inventory/devices/batch", base)
    dry = "/api/inventory/devices/import?format=csv&dry_run=true"
    assert ms.is_allowed_request("POST", f"https://h/herd{dry}", base)
    assert not ms.is_allowed_request("POST", f"https://h{dry}", base)


def test_the_allowlists_are_exactly_these():
    # A route joins a list only after its handler and everything it calls were read
    # and write nothing; a new entry changes this test on purpose.
    assert ms.ALLOWED_WRITES == ("/api/auth/login", "/api/auth/refresh")
    assert ms.READ_ONLY_POSTS == (
        "/api/inventory/devices/batch",
        "/api/cabling/pathfind/batch",
        "/api/reservations/availability",
        "/api/ai/admin/plans/table/columns",
    )
    assert ms.DRY_RUN_POSTS == {
        "/api/inventory/devices/import": ("format=csv&dry_run=true", "format=json&dry_run=true"),
    }
    assert ms.READ_METHODS == ("GET", "HEAD", "OPTIONS")


READ_ONLY = [f"https://h{path}" for path in ms.READ_ONLY_POSTS]


@pytest.mark.parametrize("url", [*READ_ONLY, "https://h/api/reservations/availability?"])
def test_each_read_only_post_is_allowed_at_its_exact_path(url):
    assert ms.is_allowed_request("POST", url, "https://h")
    assert ms.is_allowed_request("POST", url.replace("https://h", "https://h:443"), "https://h")


@pytest.mark.parametrize(
    ("method", "url"),
    [
        # A prefix, a suffix, a sibling, a trailing slash.
        ("POST", "https://h/api/inventory/devices"),
        ("POST", "https://h/api/inventory/devices/batchx"),
        ("POST", "https://h/api/inventory/devices/batch/more"),
        ("POST", "https://h/api/inventory/devices/batch/"),
        ("POST", "https://h/api/inventory/devices/status/batch"),
        ("POST", "https://h/x/api/inventory/devices/batch"),
        ("POST", "https://h/api/cabling/pathfind/batch/"),
        ("POST", "https://h/api/reservations/availability/"),
        ("POST", "https://h/api/reservations/availabilityx"),
        # The single pathfind route: read-only, but no page sends it, so not listed.
        ("POST", "https://h/api/cabling/pathfind"),
        # A query string on a read-only POST.
        ("POST", "https://h/api/inventory/devices/batch?x=1"),
        ("POST", "https://h/api/reservations/availability?dry_run=true"),
        # Encoded, dot-segment, doubled-slash, parameter, and case spellings.
        ("POST", "https://h/api/inventory/devices%2Fbatch"),
        ("POST", "https://h/api/inventory/devices/%62atch"),
        ("POST", "https://h/api/inventory/x/../devices/batch"),
        ("POST", "https://h/api/inventory/./devices/batch"),
        ("POST", "https://h/api/inventory//devices/batch"),
        ("POST", "https://h/api/inventory/devices/batch;x=1"),
        ("POST", "https://h/API/inventory/devices/batch"),
        # Another origin: host, scheme, port, a look-alike host.
        ("POST", "https://evil.example/api/inventory/devices/batch"),
        ("POST", "http://h/api/inventory/devices/batch"),
        ("POST", "https://h:8443/api/cabling/pathfind/batch"),
        ("POST", "https://h.evil.example/api/reservations/availability"),
        # Another method on an allowed path.
        ("PUT", "https://h/api/inventory/devices/batch"),
        ("PATCH", "https://h/api/cabling/pathfind/batch"),
        ("DELETE", "https://h/api/reservations/availability"),
        # Writes the pages send that must stay blocked: a list box saving its search,
        # a live-edit draft autosave, the purpose preview, the topology validate.
        ("PATCH", "https://h/api/user-profile/preferences"),
        ("PUT", "https://h/api/reservations/1/fork/canvas"),
        ("POST", "https://h/api/ai/classify-purpose/preview"),
        ("POST", "https://h/api/cabling/topologies/1/validate"),
        ("POST", "https://h/api/reservations/"),
        # The routes beside the one that reads a table's columns: each stores or writes a plan.
        ("POST", "https://h/api/ai/admin/plans/table"),
        ("POST", "https://h/api/ai/admin/plans/table/columns/"),
        ("POST", "https://h/api/ai/admin/plans"),
        ("POST", "https://h/api/ai/admin/plans/1/confirm"),
    ],
)
def test_a_near_miss_of_a_read_only_post_is_refused(method, url):
    assert not ms.is_allowed_request(method, url, "https://h")


DRY = "https://h/api/inventory/devices/import"


@pytest.mark.parametrize("query", ["format=csv&dry_run=true", "format=json&dry_run=true"])
def test_the_device_import_is_allowed_as_a_dry_run(query):
    assert ms.is_allowed_request("POST", f"{DRY}?{query}", "https://h")


@pytest.mark.parametrize(
    ("method", "url"),
    [
        # The dry run absent, false, or spelled another way.
        ("POST", DRY),
        ("POST", f"{DRY}?"),
        ("POST", f"{DRY}?format=csv"),
        ("POST", f"{DRY}?dry_run=true"),
        ("POST", f"{DRY}?format=csv&dry_run=false"),
        ("POST", f"{DRY}?format=csv&dry_run=0"),
        ("POST", f"{DRY}?format=csv&dry_run=1"),
        ("POST", f"{DRY}?format=csv&dry_run=True"),
        ("POST", f"{DRY}?format=csv&dry_run=yes"),
        ("POST", f"{DRY}?format=csv&dry_run=tru"),
        ("POST", f"{DRY}?format=csv&dry_run="),
        ("POST", f"{DRY}?format=csv&dry_run"),
        ("POST", f"{DRY}?format=csv&dry%5Frun=true"),
        ("POST", f"{DRY}?format=csv&dry_run=%74rue"),
        ("POST", f"{DRY}?format=csv&dry_run=true%00"),
        # Repeated: the service reads the last value, so true then false would write.
        ("POST", f"{DRY}?format=csv&dry_run=true&dry_run=false"),
        ("POST", f"{DRY}?format=csv&dry_run=false&dry_run=true"),
        ("POST", f"{DRY}?format=csv&dry_run=true&dry_run=true"),
        # Another parameter, another order, another format, another separator.
        ("POST", f"{DRY}?format=csv&dry_run=true&x=1"),
        ("POST", f"{DRY}?dry_run=true&format=csv"),
        ("POST", f"{DRY}?format=xml&dry_run=true"),
        ("POST", f"{DRY}?format=csv;dry_run=true"),
        ("POST", f"{DRY}?format=csv&&dry_run=true"),
        # The path: a trailing slash, the other importers, a near miss.
        ("POST", f"{DRY}/?format=csv&dry_run=true"),
        ("POST", "https://h/api/inventory/templates/import?format=csv&dry_run=true"),
        ("POST", "https://h/api/cabling/topologies/import?format=csv&dry_run=true"),
        ("POST", "https://h/api/inventory/devices/importx?format=csv&dry_run=true"),
        ("POST", "https://h/api/inventory/devices%2Fimport?format=csv&dry_run=true"),
        # Another origin or method with the right query.
        ("POST", "https://evil.example/api/inventory/devices/import?format=csv&dry_run=true"),
        ("PUT", f"{DRY}?format=csv&dry_run=true"),
    ],
)
def test_a_device_import_that_is_not_exactly_a_dry_run_is_refused(method, url):
    assert not ms.is_allowed_request(method, url, "https://h")


class _FakeRequest:
    def __init__(self, method: str, url: str) -> None:
        self.method = method
        self.url = url


class _FakeResponse:
    def __init__(self, status: int, headers: dict | None = None) -> None:
        self.status = status
        self.headers = headers or {}


class _FakeRoute:
    """A Playwright route: records what the guard did with it."""

    def __init__(self, answer=None, fulfill_error: bool = False) -> None:
        self.calls: list = []
        self.answer = answer if answer is not None else _FakeResponse(200)
        self.fulfill_error = fulfill_error

    def continue_(self) -> None:
        self.calls.append("continue")

    def abort(self) -> None:
        self.calls.append("abort")

    def fetch(self, **kwargs):
        self.calls.append(("fetch", kwargs))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def fulfill(self, **kwargs) -> None:
        self.calls.append(("fulfill", kwargs["response"].status))
        if self.fulfill_error:
            from playwright.sync_api import Error as PlaywrightError

            raise PlaywrightError("Route is already handled!")


def _guarded(
    method: str, url: str, base: str = "https://h", route: _FakeRoute | None = None
) -> tuple[list, list[str]]:
    blocked: list = []
    route = route or _FakeRoute()
    ms.make_guard(blocked, base)(route, _FakeRequest(method, url))
    # The guard keeps the whole URL; a figure's failure prints it without the query.
    assert all(b.method == method and b.url == url for b in blocked)
    return route.calls, [str(b) for b in blocked]


SENT = [("fetch", {"max_redirects": 0}), ("fulfill", 200)]


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "https://h/api/reservations/?all=true"),
        ("HEAD", "https://h/x"),
        ("OPTIONS", "https://h/api/x"),
        ("GET", "https://elsewhere.example/font.woff2"),
    ],
)
def test_the_guard_lets_a_read_through_as_the_browser_sends_it(method, url):
    assert _guarded(method, url) == (["continue"], [])


@pytest.mark.parametrize(
    "url",
    [
        "https://h/api/auth/login",
        "https://h/api/auth/refresh",
        *READ_ONLY,
        f"{DRY}?format=json&dry_run=true",
    ],
)
def test_the_guard_sends_an_allowed_post_itself_without_following_a_redirect(url):
    assert _guarded("POST", url) == (SENT, [])


@pytest.mark.parametrize("status", [200, 204, 299, 400, 404, 422, 500])
def test_an_allowed_post_s_answer_that_is_not_a_redirect_reaches_the_page(status):
    route = _FakeRoute(_FakeResponse(status))
    calls, blocked = _guarded("POST", READ_ONLY[0], route=route)
    assert (calls, blocked) == ([("fetch", {"max_redirects": 0}), ("fulfill", status)], [])


@pytest.mark.parametrize(
    ("status", "location", "target"),
    [
        (300, "https://h/elsewhere", "https://h/elsewhere"),
        (301, "/api/inventory/devices", "https://h/api/inventory/devices"),
        (307, "https://evil.example/api/x?token=1", "https://evil.example/api/x"),
        (308, "batch/", "https://h/api/inventory/devices/batch/"),
        (399, "", "https://h/api/inventory/devices/batch"),
    ],
)
def test_an_allowed_post_answered_with_a_redirect_is_aborted_and_recorded(status, location, target):
    headers = {"location": location} if location else {}
    route = _FakeRoute(_FakeResponse(status, headers))
    calls, blocked = _guarded("POST", READ_ONLY[0] + "?", route=route)
    assert calls == [("fetch", {"max_redirects": 0}), "abort"]
    assert blocked == [
        f"POST https://h/api/inventory/devices/batch answered {status}, a redirect to {target}"
    ]


def test_an_allowed_post_that_gets_no_answer_fails_as_a_request_and_is_not_recorded():
    from playwright.sync_api import Error as PlaywrightError

    route = _FakeRoute(PlaywrightError("net::ERR_CONNECTION_REFUSED"))
    assert _guarded("POST", READ_ONLY[1], route=route) == (
        [("fetch", {"max_redirects": 0}), "abort"],
        [],
    )


def test_an_answer_the_page_no_longer_waits_for_is_dropped():
    route = _FakeRoute(fulfill_error=True)
    assert _guarded("POST", READ_ONLY[2], route=route) == (SENT, [])


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_guard_aborts_and_records_a_write_to_an_api_path(method):
    calls, blocked = _guarded(method, "https://h/api/reservations/1?force=1")
    assert (calls, blocked) == (["abort"], [f"{method} https://h/api/reservations/1"])


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/api/auth/login",
        "https://h/api/inventory/api/auth/login",
        "https://evil.example/api/inventory/devices/batch",
        "https://h/api/inventory/devices/batch/",
    ],
)
def test_the_guard_aborts_a_lookalike(url):
    assert _guarded("POST", url) == (["abort"], [f"POST {url}"])


def test_the_guard_aborts_a_committing_import_and_a_preference_save():
    assert _guarded("POST", f"{DRY}?format=csv&dry_run=false") == (["abort"], [f"POST {DRY}"])
    assert _guarded("PATCH", "https://h/api/user-profile/preferences") == (
        ["abort"],
        ["PATCH https://h/api/user-profile/preferences"],
    )


def test_a_figure_with_a_blocked_request_fails_naming_it():
    ms.refuse_writes([])
    with pytest.raises(ms.ShotError) as info:
        ms.refuse_writes(
            [ms.Blocked("PUT", "https://h/api/thing?a=1"), ms.Blocked("DELETE", "https://h/api/x")]
        )
    assert str(info.value) == (
        "the capture blocked a request the page sent (PUT https://h/api/thing, DELETE "
        "https://h/api/x); a capture is read-only, so a step must not save, and a redirect "
        "is not followed"
    )


class _FakeLocator:
    """A Playwright locator for one element: attached, and visible or not."""

    def __init__(self, visible: bool, box: dict | None) -> None:
        self.visible = visible
        self.box = box
        self.first = self

    def wait_for(self, state: str, timeout: int) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        if state == "visible" and not self.visible:
            raise PlaywrightTimeout("Timeout exceeded")

    def count(self) -> int:
        return 1

    def bounding_box(self):
        return self.box


class _FakeScope:
    def __init__(self, locator: _FakeLocator) -> None:
        self.locator = lambda selector: locator


def test_a_hidden_pin_or_clip_is_refused_as_not_visible():
    runner = ms._Run(None, "https://h", check=True)
    hidden = _FakeLocator(visible=False, box=None)
    with pytest.raises(ms.ShotError) as info:
        runner._one(_FakeScope(hidden), "#gone", "pin 3", visible=True)
    assert str(info.value) == "pin 3 (#gone): the element is not visible"
    # A wait for attachment alone accepts it; measuring it is refused the same way.
    found = runner._one(_FakeScope(hidden), "#gone", "pin 3")
    with pytest.raises(ms.ShotError) as info:
        runner._box(found, "clip", "role=dialog")
    assert str(info.value) == "clip (role=dialog): the element is not visible"
    shown = _FakeLocator(visible=True, box={"x": 1, "y": 2, "width": 3, "height": 4})
    located = runner._one(_FakeScope(shown), "#a", "pin 1", visible=True)
    assert runner._box(located, "pin 1", "#a") == ms.Box(1, 2, 3, 4)


class _StuckElement:
    """One element whose every action times out, recording the timeout it was given."""

    def __init__(self) -> None:
        self.first = self
        self.timeouts: list = []

    def wait_for(self, state: str, timeout: int) -> None:
        pass

    def count(self) -> int:
        return 1

    def bounding_box(self):
        return {"x": 10, "y": 10, "width": 20, "height": 20}

    def scroll_into_view_if_needed(self) -> None:
        pass

    def _stuck(self, *args, timeout=None, **kwargs):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        self.timeouts.append(timeout)
        raise PlaywrightTimeout("Timeout exceeded")

    fill = select_option = set_input_files = hover = _stuck


class _StuckPage:
    def __init__(self, element: _StuckElement) -> None:
        self.locator = lambda selector: element
        self.viewport_size = {"width": 1280, "height": 1000}


@pytest.mark.parametrize(
    ("step", "message"),
    [
        (
            ms.Step(action="fill", selector="#q", text="HA"),
            "step 1 (fill): #q cannot be filled (not a visible, enabled, editable field) "
            "within 15 s",
        ),
        (
            ms.Step(action="select", selector="#kind", option="Nope"),
            "step 1 (select): #kind has no option 'Nope' (by value or label), or is not "
            "selectable, within 15 s",
        ),
        (
            ms.Step(action="upload", selector="#f", file=Path(__file__)),
            "step 1 (upload): #f took no file within 15 s",
        ),
        (
            ms.Step(action="drag", selector="#card", offset=(5, 5)),
            "step 1 (drag): #card cannot take the pointer (hidden, moving, or under another "
            "element) within 15 s",
        ),
    ],
)
def test_a_step_that_times_out_fails_in_the_step_budget_naming_the_step(step, message):
    # Each action waits the tool's 15 s step budget, not Playwright's 30 s default, and
    # its timeout becomes a message that names the step and its selector.
    element = _StuckElement()
    runner = ms._Run(None, "https://h", check=True)
    with pytest.raises(ms.ShotError) as info:
        runner._step(_StuckPage(element), 1, step)
    assert str(info.value) == message
    assert element.timeouts == [ms._Run.STEP_TIMEOUT_MS] == [15_000]


# A figure on fake browser objects, to pin `_Run.figure`'s own checks per PR: the clip
# and the pin are at fixed boxes, and the page sends one blocked request at a chosen
# moment (`goto`, `measure <selector>`, or `screenshot`).
FIGURE = """
alt = "A dialog."
user = "user2"
route = "/reservations"
clip = "#clip"

[[pins]]
n = 1
selector = "#a"
"""
BOXES = {
    "#clip": {"x": 100, "y": 100, "width": 600, "height": 400},
    "#a": {"x": 300, "y": 300, "width": 50, "height": 20},
}
PREFERENCES = "https://h/api/user-profile/preferences"


class _FakeMouse:
    def move(self, *args, **kwargs) -> None:
        pass


class _FakeElement:
    def __init__(self, page, selector: str) -> None:
        self.page = page
        self.selector = selector
        self.first = self

    def wait_for(self, state: str, timeout: int) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        if self.selector not in self.page.boxes:
            raise PlaywrightTimeout("Timeout exceeded")

    def count(self) -> int:
        return 1 if self.selector in self.page.boxes else 0

    def locator(self, selector: str):
        return _FakeElement(self.page, selector)

    def bounding_box(self):
        self.page.context.moment(f"measure {self.selector}")
        return self.page.boxes[self.selector]


class _FakeKeyboard:
    def __init__(self, context) -> None:
        self.context = context

    def press(self, key: str) -> None:
        self.context.moment(f"press {key}")


class _FakePage:
    def __init__(self, context, boxes: dict) -> None:
        self.context = context
        self.boxes = boxes
        self.mouse = _FakeMouse()
        self.keyboard = _FakeKeyboard(context)

    def on(self, event: str, handler) -> None:
        pass

    def goto(self, url: str) -> None:
        self.context.moment("goto")

    def wait_for_timeout(self, ms_: int) -> None:
        pass

    def evaluate(self, script: str):
        return True

    def locator(self, selector: str):
        return _FakeElement(self, selector)

    def screenshot(self, **kwargs) -> bytes:
        self.context.moment("screenshot")
        return b"png"


class _FakeContext:
    def __init__(self, browser, storage_state) -> None:
        self.browser = browser
        self.storage = storage_state
        self.guard = None
        self.closed = False

    def route(self, pattern: str, handler) -> None:
        self.guard = handler

    def new_page(self):
        return _FakePage(self, self.browser.boxes)

    def moment(self, name: str) -> None:
        if name == self.browser.writes_at:
            for method, url in self.browser.sends:
                route = _FakeRoute(_FakeResponse(getattr(self.browser, "status", 200)))
                self.guard(route, _FakeRequest(method, url))
                self.browser.routes.append(route)

    def storage_state(self) -> dict:
        return {"state": "after the figure"}

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(
        self,
        writes_at: str | None = None,
        boxes: dict | None = None,
        sends: tuple[tuple[str, str], ...] = (("PATCH", PREFERENCES),),
    ) -> None:
        self.writes_at = writes_at
        self.boxes = BOXES if boxes is None else boxes
        self.sends = sends
        self.routes: list[_FakeRoute] = []
        self.contexts: list[_FakeContext] = []

    def new_context(self, storage_state=None, **kwargs):
        context = _FakeContext(self, storage_state)
        self.contexts.append(context)
        return context


def _fake_run(
    check: bool,
    writes_at: str | None = None,
    boxes: dict | None = None,
    sends: tuple[tuple[str, str], ...] = (("PATCH", PREFERENCES),),
):
    browser = _FakeBrowser(writes_at, boxes, sends)
    runner = ms._Run(browser, "https://h", check=check)
    runner.QUIET_MS = 0
    runner.sessions["user2"] = {"state": "signed in"}
    return runner, browser


BLOCKED = (
    f"the capture blocked a request the page sent (PATCH {PREFERENCES}); a capture is "
    "read-only, so a step must not save, and a redirect is not followed"
)


@pytest.mark.parametrize("check", [True, False])
def test_a_figure_on_fake_pages_is_measured_and_keeps_its_session(check):
    runner, browser = _fake_run(check)
    png, clip, placed, tolerated = runner.figure(parse(FIGURE))
    assert png == (None if check else b"png")
    assert tolerated == []
    assert clip == ms.Box(76, 76, 648, 448)
    assert list(placed) == [1]
    assert browser.contexts[0].storage == {"state": "signed in"}
    assert browser.contexts[0].closed
    assert runner.sessions == {"user2": {"state": "after the figure"}}


@pytest.mark.parametrize(
    ("check", "writes_at"),
    [(True, "measure #a"), (False, "measure #a"), (False, "screenshot")],
)
def test_a_request_blocked_while_the_figure_is_measured_or_taken_fails_it(check, writes_at):
    # A request the page sends after the settle before the capture (a debounced save
    # firing late) still fails the figure, and its state is not kept as the session.
    runner, browser = _fake_run(check, writes_at)
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(FIGURE))
    assert str(info.value) == BLOCKED
    assert browser.contexts[0].closed
    assert runner.sessions == {"user2": {"state": "signed in"}}


def test_a_request_blocked_before_the_capture_fails_the_figure_before_it_is_measured():
    # The first check runs before the clip is looked up: a page that saved fails as a
    # save, not as the missing clip the save may have caused.
    runner, _ = _fake_run(True, "goto", boxes={})
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(FIGURE))
    assert str(info.value) == BLOCKED
    runner, _ = _fake_run(True, None, boxes={})
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(FIGURE))
    assert str(info.value) == "clip: no element matches #clip within 15 s"


def test_a_signed_out_figure_keeps_no_session():
    # The signed-out figure starts with no session and stores none: a figure whose
    # steps signed in must not leave that state under the key "none".
    runner, browser = _fake_run(False)
    runner.figure(parse(FIGURE.replace('"user2"', '"none"')))
    assert browser.contexts[0].storage is None
    assert runner.sessions == {"user2": {"state": "signed in"}}


# --- tolerate_blocked: a request check mode does not fail a figure for -------------------

PREVIEW = "/api/ai/classify-purpose/preview"
# TOML puts a top-level key after a table into that table, so the key goes first.
TOLERANT = f'tolerate_blocked = ["POST {PREVIEW}"]\n' + FIGURE
TOLERATED_IN_CAPTURE = (
    f"the capture blocked a request the page sent (POST {PREVIEW}) that the spec's "
    "tolerate_blocked names; it is tolerated only under --check, so capture this figure "
    "from a stack where its page does not send it"
)


def test_a_tolerate_blocked_entry_parses_to_its_method_and_path():
    spec = parse(f'tolerate_blocked = ["POST {PREVIEW}", "PATCH /api/x"]\n' + GOOD)
    assert spec.tolerate_blocked == (("POST", PREVIEW), ("PATCH", "/api/x"))
    assert parse(GOOD).tolerate_blocked == ()


@pytest.mark.parametrize("check", [True, False])
def test_a_tolerated_request_is_still_aborted_and_passes_only_in_check_mode(check):
    # Tests 1 and 3: the exact request a spec tolerates passes the figure in check
    # mode, naming the entry, and fails it in capture mode; the guard aborts it in both.
    runner, browser = _fake_run(check, "measure #a", sends=(("POST", f"https://h{PREVIEW}"),))
    if check:
        png, _, _, tolerated = runner.figure(parse(TOLERANT))
        assert (png, tolerated) == (None, [f"POST {PREVIEW}"])
    else:
        with pytest.raises(ms.ShotError) as info:
            runner.figure(parse(TOLERANT))
        assert str(info.value) == TOLERATED_IN_CAPTURE
    assert [r.calls for r in browser.routes] == [["abort"]]


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("PUT", f"https://h{PREVIEW}"),
        ("post", f"https://h{PREVIEW}"),
        ("POST", f"https://h{PREVIEW}/"),
        ("POST", f"https://h{PREVIEW}?x=1"),
        ("POST", f"https://evil.example{PREVIEW}"),
        ("POST", f"http://h{PREVIEW}"),
        ("POST", f"https://h:8443{PREVIEW}"),
        ("POST", "https://h/api/ai/classify-purpose"),
        ("POST", f"https://h{PREVIEW}/x"),
        ("POST", f"https://h/x{PREVIEW}"),
        ("POST", "https://h/api/ai/classify-purpose/%70review"),
        ("POST", "https://h/api/ai/classify-purpose%2Fpreview"),
        ("POST", "https://h/api/ai//classify-purpose/preview"),
        ("POST", "https://h/api/ai/./classify-purpose/preview"),
        ("POST", f"https://h{PREVIEW};x=1"),
    ],
)
def test_a_near_miss_of_a_tolerated_request_still_fails_in_check_mode(method, url):
    # Test 2: the match is exact on the method, the origin, the path, and an empty query.
    entry = ("POST", PREVIEW)
    assert not ms.is_tolerated(entry, ms.Blocked(method, url), "https://h")
    with pytest.raises(ms.ShotError) as info:
        ms.refuse_writes([ms.Blocked(method, url)], (entry,), True, "https://h")
    assert str(info.value) == (
        f"the capture blocked a request the page sent ({method} {url.split('?', 1)[0]}); a "
        "capture is read-only, so a step must not save, and a redirect is not followed"
    )


def test_the_exact_tolerated_request_matches_under_the_base_url_s_path():
    entry = ("POST", PREVIEW)
    for url in (f"https://h{PREVIEW}", f"https://h{PREVIEW}?", f"HTTPS://H:443{PREVIEW}"):
        assert ms.is_tolerated(entry, ms.Blocked("POST", url), "https://h")
    assert ms.is_tolerated(entry, ms.Blocked("POST", f"https://h/herd{PREVIEW}"), "https://h/herd/")
    assert not ms.is_tolerated(entry, ms.Blocked("POST", f"https://h{PREVIEW}"), "https://h/herd/")
    # A redirect answer is never tolerated, even at the entry's exact path.
    redirect = ms.Blocked("POST", f"https://h{PREVIEW}", "answered 307, a redirect to x")
    assert not ms.is_tolerated(entry, redirect, "https://h")


@pytest.mark.parametrize("check", [True, False])
def test_a_tolerated_request_that_is_never_sent_passes_in_both_modes(check):
    # Test 4.
    runner, _ = _fake_run(check)
    png, _, placed, tolerated = runner.figure(parse(TOLERANT))
    assert (png, list(placed), tolerated) == (None if check else b"png", [1], [])


def test_an_untolerated_write_beside_a_tolerated_one_fails_naming_only_itself():
    # Test 5: the figure tolerates the preview, not the preference save sent with it.
    sends = (
        ("POST", f"https://h{PREVIEW}"),
        ("PATCH", PREFERENCES),
        ("POST", f"https://h{PREVIEW}"),
    )
    runner, browser = _fake_run(True, "measure #a", sends=sends)
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(TOLERANT))
    assert str(info.value) == BLOCKED
    assert [r.calls for r in browser.routes] == [["abort"]] * 3


def test_refuse_writes_names_each_tolerated_entry_once():
    sent = [ms.Blocked("POST", f"https://h{PREVIEW}")] * 2
    assert ms.refuse_writes(sent, (("POST", PREVIEW),), True, "https://h") == [f"POST {PREVIEW}"]
    with pytest.raises(ms.ShotError) as info:
        ms.refuse_writes(sent, (("POST", PREVIEW),), False, "https://h")
    assert str(info.value) == TOLERATED_IN_CAPTURE


def test_check_mode_prints_what_it_tolerated(tmp_path, monkeypatch):
    monkeypatch.setattr(ms._Run, "QUIET_MS", 0)
    page = tmp_path / "user-reservations.html"
    start, end = ms.markers("user-reservations/detail-modal")
    page.write_text(f"<p>\n{start}\n{end}\n</p>\n")
    spec = parse(TOLERANT.replace('"user2"', '"none"'))
    lines: list[str] = []
    browser = _FakeBrowser("measure #a", sends=(("POST", f"https://h{PREVIEW}"),))
    assert ms.run([spec], "https://h", tmp_path, True, lines.append, browser) == []
    assert lines == [
        f"user-reservations/detail-modal: ok (1 pins found, signed out; tolerated POST {PREVIEW})"
    ]
    browser = _FakeBrowser()
    assert ms.run([spec], "https://h", tmp_path, True, lines.append, browser) == []
    assert lines[1] == "user-reservations/detail-modal: ok (1 pins found, signed out)"


W = "user-reservations/detail-modal: tolerate_blocked entry 1"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (
            f'"POST {PREVIEW}"',
            'user-reservations/detail-modal: "tolerate_blocked" must be an array of strings',
        ),
        ("[1]", 'user-reservations/detail-modal: "tolerate_blocked" must be an array of strings'),
        (
            f'["POST{PREVIEW}"]',
            f"{W} ('POST{PREVIEW}') must be \"<METHOD> <path>\", one space between the two",
        ),
        (
            f'["POST  {PREVIEW}"]',
            f"{W} ('POST  {PREVIEW}') must be \"<METHOD> <path>\", one space between the two",
        ),
        (
            f'["POST {PREVIEW} x"]',
            f"{W} ('POST {PREVIEW} x') must be \"<METHOD> <path>\", one space between the two",
        ),
        (
            f'[" POST {PREVIEW}"]',
            f"{W} (' POST {PREVIEW}') must be \"<METHOD> <path>\", one space between the two",
        ),
        (
            f'["POST {PREVIEW} "]',
            f"{W} ('POST {PREVIEW} ') must be \"<METHOD> <path>\", one space between the two",
        ),
        ('[""]', f"{W} ('') must be \"<METHOD> <path>\", one space between the two"),
        *(
            (
                f'["{m} {PREVIEW}"]',
                f"{W} ('{m} {PREVIEW}'): the method must be one of POST, PUT, PATCH, DELETE; "
                "the guard never blocks a read",
            )
            for m in ("GET", "HEAD", "OPTIONS", "post", "TRACE")
        ),
        *(
            (
                f'["POST {path}"]',
                f"{W} ('POST {path}'): the path must start with / and hold no ?, #, "
                "whitespace, or control character",
            )
            for path in (
                "api/ai/x",
                f"{PREVIEW}?",
                f"{PREVIEW}?x=1",
                f"{PREVIEW}#a",
                "https://h/api/x",
            )
        ),
        (
            f'["POST {PREVIEW}\\t"]',
            f"{W} ('POST {PREVIEW}\\t'): the path must start with / and hold no ?, #, "
            "whitespace, or control character",
        ),
        *(
            (
                f'["{m} {path}"]',
                f"{W} ('{m} {path}'): {path} is on the guard's allowlists (ALLOWED_WRITES, "
                "READ_ONLY_POSTS, DRY_RUN_POSTS), so a spec may not tolerate it",
            )
            for m, path in (
                ("POST", "/api/auth/login"),
                ("PUT", "/api/auth/refresh"),
                ("POST", "/api/inventory/devices/batch"),
                ("POST", "/api/cabling/pathfind/batch"),
                ("DELETE", "/api/reservations/availability"),
                ("POST", "/api/inventory/devices/import"),
            )
        ),
        (
            f'["POST {PREVIEW}", "PUT /api/x", "POST {PREVIEW}"]',
            f"user-reservations/detail-modal: tolerate_blocked entry 3 ('POST {PREVIEW}') "
            "appears twice",
        ),
    ],
)
def test_a_bad_tolerate_blocked_entry_is_refused_with_its_message(value, message):
    # Test 6.
    assert refused(f"tolerate_blocked = {value}\n" + GOOD) == message


def test_credentials_of_a_seeded_account_come_from_the_catalog():
    email, password = ms.credentials("user2")
    assert email == "user2@herd.dev"
    assert password == "user2user2xx"


def test_an_account_the_manual_story_creates_is_a_figures_user():
    """T5: `newcomer` (seedtools.manual.MANUAL_ACCOUNTS) is accepted as `user`, and
    its credentials are the ones the seed registers it with."""
    from seedtools.manual import MANUAL_ACCOUNTS

    spec = parse(GOOD.replace('user = "user2"', 'user = "newcomer"'))
    assert spec.user == "newcomer"
    (account,) = MANUAL_ACCOUNTS
    assert ms.credentials("newcomer") == (account["email"], account["password"])


def test_an_unknown_account_has_no_credentials():
    with pytest.raises(ms.ShotError) as info:
        ms.credentials("jordan")
    assert str(info.value) == (
        "jordan: not in seedtools.catalog.SEED_USERS nor seedtools.manual.MANUAL_ACCOUNTS"
    )


def test_credentials_of_the_superadmin_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("SUPERADMIN_EMAIL", "root@example.com")
    monkeypatch.setenv("SUPERADMIN_PASSWORD", "pw")
    assert ms.credentials("superadmin") == ("root@example.com", "pw")


def test_missing_superadmin_credentials_are_refused_without_a_value(monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(ms, "_dotenv", lambda name: None)
    with pytest.raises(ms.ShotError) as info:
        ms.credentials("superadmin")
    assert str(info.value) == (
        "superadmin: SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD are not set in the environment "
        "or the repo-root .env"
    )


def test_main_refuses_to_run_without_a_stack_address(monkeypatch, capsys):
    monkeypatch.delenv("E2E_HOST_BASE_URL", raising=False)
    assert ms.main([]) == 2
    assert "no stack address; run `make manual-screenshots`" in capsys.readouterr().err


# --- wiring ------------------------------------------------------------------------------


def test_every_committed_spec_parses_and_names_a_manual_page():
    specs = ms.load_specs(ms.SPEC_DIR)
    assert specs, "no figure spec under scripts/manual_shot_specs/"
    for spec in specs:
        assert (ms.MANUAL_DIR / f"{spec.page}.html").is_file(), spec.id


def test_the_script_is_linted_locally_and_in_ci():
    root_py = next(
        line for line in MAKEFILE.read_text().splitlines() if line.startswith("ROOT_PY :=")
    )
    assert "scripts/manual_shots.py" in root_py.split()
    ruff_steps = [line for line in CI.read_text().splitlines() if "uv run ruff" in line]
    assert len(ruff_steps) == 2
    assert all("scripts/manual_shots.py" in line.split() for line in ruff_steps)


def test_the_make_targets_run_the_script_in_both_modes():
    lines = MAKEFILE.read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(".PHONY:"))
    phony = []
    while True:
        phony += lines[at].removeprefix(".PHONY:").rstrip("\\").split()
        if not lines[at].endswith("\\"):
            break
        at += 1
    for target, flag in (("manual-screenshots", ""), ("manual-screenshots-check", " --check")):
        assert target in phony
        at = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
        assert lines[at + 1] == (
            f"\tuv run python scripts/manual_shots.py{flag} $(MANUAL_SHOTS_ARGS)"
        )


# --- expect_refused: a write the stack must refuse, sent only for the spec that names it ---

SAVE = "/api/reservations/{id}/fork/save"
RID = "0b6f4c1e-3d7a-4f9e-9a1b-2c3d4e5f6a7b"
SAVE_URL = f"https://h/api/reservations/{RID}/fork/save"
# The read that proves the refusal's cause, then the step that sends the save.
PROVING = """
[[steps]]
action = "expect"
selector = "#a"
proves_refusal = true
"""
SENDING = """
[[steps]]
action = "press"
key = "Enter"
"""
REFUSING = f'expect_refused = ["POST {SAVE}"]\n' + FIGURE + PROVING + SENDING
# The same spec with the sending step before the proving read.
SENT_FIRST = f'expect_refused = ["POST {SAVE}"]\n' + FIGURE + SENDING + PROVING
REFUSING_GOOD = f'expect_refused = ["POST {SAVE}"]\n' + GOOD + PROVING


def test_an_expect_refused_entry_parses_to_its_path():
    spec = parse(REFUSING_GOOD)
    assert spec.expect_refused == (SAVE,)
    assert spec.steps[-1] == ms.Step(action="expect", selector="#a", proves_refusal=True)
    assert parse(GOOD).expect_refused == ()


def test_a_spec_that_expects_a_refusal_must_mark_the_read_that_proves_its_cause():
    # A plain expect step is not enough: the spec names which read proves the cause.
    plain = REFUSING_GOOD.replace("proves_refusal = true\n", "")
    assert refused(plain) == (
        'user-reservations/detail-modal: a spec with "expect_refused" needs an expect step '
        "with proves_refusal = true, the read that shows the refusal's cause is present "
        "before the step that sends the request"
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            GOOD + PROVING,
            '"proves_refusal" applies only to a spec with "expect_refused"',
        ),
        (
            REFUSING_GOOD.replace("proves_refusal = true", "proves_refusal = false"),
            'step 2 (expect): "proves_refusal" must be true (or left out)',
        ),
        (
            REFUSING_GOOD.replace("proves_refusal = true", 'proves_refusal = "yes"'),
            'step 2 (expect): "proves_refusal" must be true (or left out)',
        ),
        (
            REFUSING_GOOD.replace('action = "expect"', 'action = "hover"'),
            'step 2 (hover): "proves_refusal" does not apply to hover',
        ),
    ],
    ids=["no expect_refused", "false", "not a boolean", "on another action"],
)
def test_proves_refusal_is_true_on_an_expect_step_of_a_refusing_spec_only(text, message):
    assert refused(text) == f"user-reservations/detail-modal: {message}"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('"POST x"', '"expect_refused" must be an array of strings'),
        (
            f'["PUT {SAVE}"]',
            f"expect_refused entry 1 ('PUT {SAVE}') must be \"POST <path>\" naming a path of "
            f"REFUSED_POSTS ({SAVE})",
        ),
        (
            '["POST /api/ai/generate"]',
            "expect_refused entry 1 ('POST /api/ai/generate') must be \"POST <path>\" naming "
            f"a path of REFUSED_POSTS ({SAVE})",
        ),
        (
            f'["POST /api/reservations/{RID}/fork/save"]',
            f"expect_refused entry 1 ('POST /api/reservations/{RID}/fork/save') must be "
            f'"POST <path>" naming a path of REFUSED_POSTS ({SAVE})',
        ),
        (
            f'["POST {SAVE}", "POST {SAVE}"]',
            f"expect_refused entry 2 ('POST {SAVE}') appears twice",
        ),
    ],
    ids=["not a list", "another method", "a route not on the list", "a concrete id", "twice"],
)
def test_an_expect_refused_entry_off_the_tool_s_list_is_refused(value, message):
    with pytest.raises(ms.SpecError) as info:
        parse(f"expect_refused = {value}\n" + GOOD + PROVING)
    assert str(info.value) == f"user-reservations/detail-modal: {message}"


def test_the_refused_list_names_only_the_fork_save_and_its_409():
    # A route joins REFUSED_POSTS only with the proof in its comment; this pins the list.
    assert ms.REFUSED_POSTS == {SAVE: 409}
    assert not set(ms.REFUSED_POSTS) & {*ms.ALLOWED_WRITES, *ms.READ_ONLY_POSTS, *ms.DRY_RUN_POSTS}


@pytest.mark.parametrize(
    ("method", "url", "base", "found"),
    [
        ("POST", SAVE_URL, "https://h", SAVE),
        ("post", SAVE_URL, "https://h", SAVE),
        ("POST", f"https://h/herd/api/reservations/{RID}/fork/save", "https://h/herd/", SAVE),
        ("PUT", SAVE_URL, "https://h", None),
        ("POST", f"{SAVE_URL}?x=1", "https://h", None),
        ("POST", f"{SAVE_URL}?", "https://h", None),
        ("POST", f"{SAVE_URL}#f", "https://h", None),
        ("POST", f"{SAVE_URL}/", "https://h", None),
        ("POST", SAVE_URL.replace(RID, RID.upper()), "https://h", None),
        ("POST", SAVE_URL.replace(RID, RID.replace("-", "")), "https://h", None),
        ("POST", SAVE_URL.replace(RID, "all"), "https://h", None),
        ("POST", SAVE_URL.replace(RID, f"{RID}/x"), "https://h", None),
        ("POST", SAVE_URL.replace("fork/save", "fork/canvas"), "https://h", None),
        ("POST", SAVE_URL.replace("/fork/save", "/fork%2Fsave"), "https://h", None),
        ("POST", SAVE_URL, "https://h:8443", None),
        ("POST", SAVE_URL.replace("https://h", "https://evil.example"), "https://h", None),
        ("POST", SAVE_URL, "https://h/herd/", None),
    ],
    ids=[
        "the save",
        "lower-case method",
        "under the base path",
        "another method",
        "a query",
        "an empty query",
        "a fragment",
        "a trailing slash",
        "an upper-case id",
        "an id without dashes",
        "no id",
        "an extra segment",
        "another fork route",
        "an encoded slash",
        "another port",
        "another origin",
        "outside the base path",
    ],
)
def test_only_the_exact_save_is_a_refused_post(method, url, base, found):
    assert ms.refused_post_path(method, url, base, (SAVE,)) == found


def test_a_save_no_spec_names_is_blocked_as_before():
    # Both directions of the rule: without the spec's entry the save is any other write.
    assert ms.refused_post_path("POST", SAVE_URL, "https://h", ()) is None
    assert not ms.is_allowed_request("POST", SAVE_URL, "https://h")
    assert _guarded("POST", SAVE_URL) == (["abort"], [f"POST {SAVE_URL}"])


def _refusing_guard(status: int | Exception, sends: int = 1, proven: bool = True):
    blocked: list = []
    refused: list = []
    guard = ms.make_guard(blocked, "https://h", (SAVE,), refused, lambda: proven)
    routes = []
    for _ in range(sends):
        answer = status if isinstance(status, Exception) else _FakeResponse(status)
        route = _FakeRoute(answer)
        guard(route, _FakeRequest("POST", SAVE_URL))
        routes.append(route.calls)
    return routes, [str(b) for b in blocked], refused


def test_the_refusal_the_spec_expects_reaches_the_page():
    assert _refusing_guard(409) == (
        [[("fetch", {"max_redirects": 0}), ("fulfill", 409)]],
        [],
        [(SAVE, 409)],
    )


@pytest.mark.parametrize("status", [200, 201, 204, 302, 400, 404, 422, 503])
def test_any_other_answer_is_kept_from_the_page_and_fails_the_figure(status):
    calls, blocked, refused = _refusing_guard(status)
    assert calls == [[("fetch", {"max_redirects": 0}), "abort"]]
    assert blocked == [
        f"POST {SAVE_URL} answered {status} where the stack must refuse it with 409; the "
        "stack may have changed, so reseed it (make seed-manual) before the next capture"
    ]
    assert refused == [(SAVE, status)]
    with pytest.raises(ms.ShotError):
        ms.refuse_writes([ms.Blocked("POST", SAVE_URL, "x")], (), True, "https://h")


def test_a_save_before_the_proving_read_passed_is_never_sent():
    calls, blocked, refused = _refusing_guard(409, proven=False)
    assert calls == [["abort"]]
    assert blocked == [
        f"POST {SAVE_URL} not sent: the page sent it before the spec's proves_refusal read "
        "passed, and that read must first show the refusal's cause"
    ]
    assert refused == []


def test_the_guard_counts_the_save_unproven_unless_told_otherwise():
    # The default is closed: a guard built without the proof callback never sends it.
    blocked: list = []
    route = _FakeRoute(_FakeResponse(409))
    ms.make_guard(blocked, "https://h", (SAVE,), [])(route, _FakeRequest("POST", SAVE_URL))
    assert route.calls == ["abort"]


def test_a_second_send_in_one_figure_is_never_sent():
    calls, blocked, refused = _refusing_guard(409, sends=2)
    assert calls[1] == ["abort"]
    assert blocked == [
        f"POST {SAVE_URL} sent again; a request a spec expects refused is sent once a figure"
    ]
    assert refused == [(SAVE, 409)]


def test_a_save_that_gets_no_answer_fails_the_figure():
    from playwright.sync_api import Error as PlaywrightError

    calls, blocked, refused = _refusing_guard(PlaywrightError("net::ERR_FAILED"))
    assert calls == [[("fetch", {"max_redirects": 0}), "abort"]]
    assert blocked == [f"POST {SAVE_URL} got no answer"]


@pytest.mark.parametrize("check", [True, False])
def test_a_figure_whose_save_is_refused_is_taken(check):
    runner, browser = _fake_run(check, "press Enter", sends=(("POST", SAVE_URL),))
    browser.status = 409
    png, _, placed, _ = runner.figure(parse(REFUSING))
    assert (png, list(placed)) == (None if check else b"png", [1])
    assert browser.routes[0].calls == [("fetch", {"max_redirects": 0}), ("fulfill", 409)]


def test_a_figure_whose_save_is_accepted_fails():
    runner, browser = _fake_run(True, "press Enter", sends=(("POST", SAVE_URL),))
    browser.status = 200
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(REFUSING))
    assert "answered 200 where the stack must refuse it with 409" in str(info.value)


@pytest.mark.parametrize("moment", ["goto", "press Enter"])
def test_a_figure_whose_page_sends_the_save_before_the_proving_read_fails_unsent(moment):
    # On the route, or at a step before the read: the save never reaches the stack.
    runner, browser = _fake_run(True, moment, sends=(("POST", SAVE_URL),))
    browser.status = 409
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(SENT_FIRST))
    assert "not sent: the page sent it before the spec's proves_refusal read" in str(info.value)
    assert browser.routes[0].calls == ["abort"]


def test_the_proof_of_one_figure_does_not_carry_to_the_next():
    runner, browser = _fake_run(True, "press Enter", sends=(("POST", SAVE_URL),))
    browser.status = 409
    runner.figure(parse(REFUSING))
    with pytest.raises(ms.ShotError):
        runner.figure(parse(SENT_FIRST))
    assert [r.calls for r in browser.routes] == [
        [("fetch", {"max_redirects": 0}), ("fulfill", 409)],
        ["abort"],
    ]


def test_a_figure_whose_page_never_sends_the_save_fails():
    runner, _ = _fake_run(True, None)
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(REFUSING))
    assert str(info.value) == (
        f"the spec expects POST {SAVE} refused, and the page never sent it; a step must send "
        "it (the figure shows the refusal's answer)"
    )


def test_the_save_on_a_spec_that_does_not_name_it_fails_the_figure():
    runner, browser = _fake_run(True, "goto", sends=(("POST", SAVE_URL),))
    browser.status = 409
    with pytest.raises(ms.ShotError) as info:
        runner.figure(parse(FIGURE))
    assert f"(POST {SAVE_URL})" in str(info.value)
    assert browser.routes[0].calls == ["abort"]
