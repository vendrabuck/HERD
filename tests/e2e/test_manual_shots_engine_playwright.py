"""The manual screenshot tool's browser half, and annotate.js on its figures, with no stack.

`scripts/manual_shots.py` signs in, runs a figure's read-only steps, measures the clip and
the pins, takes the screenshot, and rewrites the figure's block; `make
manual-screenshots-check` runs it against a seeded HERD stack. These tests run the same
code against a small fake app this module serves itself on a free 127.0.0.1 port (a
login form that answers `POST /api/auth/login`, and a page whose dialog opens after a
slow read, laid out at fixed pixels so every percent is known), so a run of this file
alone sends nothing to any stack: the conftest's session-scoped autouse
`_ensure_config_seeded` is overridden here by a fixture of the same name that does
nothing, as in `test_manual_search_playwright.py`.

What they prove in a real Chromium:

- write mode writes the PNG (its pixel size is the clip times the scale) and the block,
  with each pin's box at the exact percent of the clip; a second run changes nothing,
  byte for byte, and says so;
- check mode reaches the same state and writes nothing;
- each account signs in once per run, however many figures it takes;
- the drift alarms: a pin selector that matches nothing, one that matches two
  elements, an `expect` whose state is never reached, and a missing marker each fail
  the figure with a message naming the figure and the selector, and the run goes on to
  the next figure; so does a pin that is `display: none` or `visibility: hidden`, or a
  hidden clip ("the element is not visible");
- a step that would write is blocked in the browser and fails the figure naming the
  request, and the server never receives it;
- the step kinds: `fill` and `select` (by label and by value) reach their state, and a
  missing option fails the figure; a `click` with `modifiers = ["Control"]` adds to a
  selection the plain click replaces; `drag` drops an HTML5 draggable card at an offset
  from the target's top left, joins two handles by a pointer drag, and moves a knob by
  an offset alone, and a drop point past the viewport fails the figure; `upload` hands
  the page the spec folder's file, whose dry-run import (`format=csv&dry_run=true`)
  reaches the server with the whole file while the committing import is blocked; a
  figure signed out (`user = "none"`) sends no sign-in, before and after a signed-in
  figure;
- a read-only POST (`/api/inventory/devices/batch`) reaches the server with its body,
  and an allowed POST the server answers with a 307 fails the figure, its target never
  requested; typing into a box that saves a preference (a debounced
  `PATCH /api/user-profile/preferences`, as the product's list searches send) fails the
  figure, and the server never receives the PATCH;
- a pin whose mark would leave the clip fails the figure with the tool's message;
- annotate.js draws one mark and one numbered pin per box of a generated block, a plain
  pin and a bracket with no ring and no arrow, each exactly where the tool's
  `mark_layout` puts it for the box as rendered: before the image has loaded (the image
  is held back by the server), after it loads, and after the window is resized to a
  narrower width;
- each pin is a link to its legend item, named by its number and the item's bold lead:
  the pins are one tab stop and the legend's buttons another (the page has two stops
  where it had four), the arrow keys, Home, and End move among the pins, focus on a pin
  highlights its item and dims the other pin, Enter moves focus to the item, Tab from
  the item reaches its button, which moves focus back to the pin, and the full-size
  image link shows only at phone width;
- on a mock figure whose annotated elements come in DOM order 3, 1, 2, the pins are in
  pin order and the arrows walk them 1, 2, 3 and wrap; a dimmed mark's computed
  opacity is 0.7; a mouse click in a legend item's text, or a text selection there,
  leaves nothing dimmed once the pointer leaves; and a key press hands the highlight
  from a resting mouse back to the focused pin.
"""

import http.server
import importlib.util
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "manual_shots.py"
ASSETS = REPO_ROOT / "docs" / "manual" / "assets"


def _load():
    spec = importlib.util.spec_from_file_location("manual_shots", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["manual_shots"] = module
    spec.loader.exec_module(module)
    return module


ms = _load()


@pytest.fixture(scope="session", autouse=True)
def _ensure_config_seeded():
    """Shadow tests/e2e/conftest.py's fixture of this name for this module only.

    That fixture seeds a running stack's config service; these tests use no stack, so
    for them it does nothing.
    """
    yield


LOGIN_PAGE = """<!doctype html><html><body>
<form id="f"><input id="login-email"><input id="login-password" type="password"
placeholder="password"><button type="submit">Sign in</button></form>
<script>
document.getElementById("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const r = await fetch("/api/auth/login", {method: "POST", body: "{}"});
  if (r.ok) { localStorage.setItem("token", "t"); location.href = "/topology"; }
});
</script></body></html>"""

# The dialog sits at x 100, y 100, 400 by 300 CSS px; its pins at known places.
FIGURE_PAGE = """<!doctype html><html><head><style>
body { margin: 0; font: 14px sans-serif; }
#dlg { display: none; position: absolute; left: 100px; top: 100px; width: 400px;
       height: 300px; background: #fff; border: 0; outline: 1px solid #ccc; }
.p { position: absolute; margin: 0; padding: 0; border: 0; background: #dbeafe; }
</style></head><body>
<button id="open" style="position:absolute;left:0;top:0">Open</button>
<button id="save" style="position:absolute;left:0;top:30px">Save</button>
<div id="dlg" role="dialog" aria-label="Reservation">
  <button class="p" id="a" style="left:20px;top:30px;width:100px;height:40px">Details</button>
  <span class="p" id="b" style="left:200px;top:150px;width:150px;height:80px">Block</span>
  <span class="p twin" style="left:10px;top:250px;width:20px;height:20px">x</span>
  <span class="p twin" style="left:40px;top:250px;width:20px;height:20px">y</span>
  <span class="p" id="none" style="display:none;left:80px;top:250px;width:20px;height:20px">n</span>
  <span class="p" id="ghost" style="visibility:hidden;left:120px;top:250px;width:20px;height:20px"
    >g</span>
</div>
<script>
if (!localStorage.getItem("token")) location.href = "/login";
document.getElementById("open").addEventListener("click", async () => {
  await fetch("/api/slow");
  document.getElementById("dlg").style.display = "block";
});
document.getElementById("save").addEventListener("click", () => {
  fetch("/api/thing", {method: "PUT", body: "{}"}).catch(() => {});
});
</script></body></html>"""


# The new step kinds' page: a stage at x 20, y 20, 760 by 560 CSS px, holding a search
# box, a box that saves a preference 500 ms after it is typed into (as the product's
# list searches do: 300 ms for the search, then 200 ms in the preference store), a
# select, two nodes a Control click selects together, a palette card dragged by
# HTML5 drag and drop, two handles joined by a pointer drag, a knob moved by an offset,
# a file input with a dry run and a committing import, a read-only POST, and a POST the
# server answers with a redirect.
STEPS_PAGE = """<!doctype html><html><head><style>
body { margin: 0; font: 14px sans-serif; }
#stage { position: absolute; left: 20px; top: 20px; width: 760px; height: 560px;
         outline: 1px solid #ccc; }
#stage > * { position: absolute; margin: 0; }
.selected { outline: 2px solid blue; }
</style></head><body><div id="stage">
<input id="q" style="left:10px;top:10px;width:150px">
<span id="echo" style="left:180px;top:10px"></span>
<input id="pref" style="left:10px;top:40px;width:150px">
<select id="kind" style="left:10px;top:70px"><option value="">Any</option>
  <option value="PHYSICAL">Physical</option><option value="CLOUD">Cloud</option></select>
<span id="echo-kind" style="left:180px;top:70px"></span>
<div id="sel-a" style="left:10px;top:110px;width:60px;height:30px">A</div>
<div id="sel-b" style="left:90px;top:110px;width:60px;height:30px">B</div>
<div id="card" draggable="true" style="left:10px;top:160px;width:80px;height:30px;
  background:#eee">card</div>
<div id="zone" style="left:300px;top:150px;width:400px;height:150px;background:#f5f5f5"></div>
<span id="dropped" style="left:300px;top:310px"></span>
<div id="h1" style="left:10px;top:220px;width:16px;height:16px;background:#888"></div>
<div id="h2" style="left:200px;top:220px;width:16px;height:16px;background:#888"></div>
<span id="linked" style="left:240px;top:220px"></span>
<div id="knob" style="left:10px;top:260px;width:20px;height:20px;background:#444"></div>
<span id="moved" style="left:60px;top:260px"></span>
<input id="file" type="file" style="left:10px;top:330px">
<button id="dry" style="left:10px;top:370px">Dry run</button>
<button id="commit" style="left:100px;top:370px">Import now</button>
<span id="report" style="left:200px;top:370px"></span>
<button id="batch" style="left:10px;top:410px">Batch</button>
<span id="batch-ok" style="left:100px;top:410px"></span>
<button id="redirect" style="left:10px;top:450px">Paths</button>
<span id="pin" style="left:600px;top:500px;width:40px;height:20px;background:#dbeafe">p</span>
</div>
<script>
if (!localStorage.getItem("token")) location.href = "/login";
const $ = (id) => document.getElementById(id);
$("q").addEventListener("input", (e) => { $("echo").textContent = e.target.value; });
let timer;
$("pref").addEventListener("input", (e) => {
  clearTimeout(timer);
  timer = setTimeout(() => fetch("/api/user-profile/preferences",
    {method: "PATCH", body: JSON.stringify({search: e.target.value})}).catch(() => {}), 500);
});
$("kind").addEventListener("change", (e) => { $("echo-kind").textContent = e.target.value; });
for (const id of ["sel-a", "sel-b"]) {
  $(id).addEventListener("click", (e) => {
    if (!e.ctrlKey) {
      document.querySelectorAll(".selected").forEach((n) => n.classList.remove("selected"));
    }
    $(id).classList.add("selected");
  });
}
$("card").addEventListener("dragstart",
  (e) => e.dataTransfer.setData("application/x-card", "card"));
$("zone").addEventListener("dragover", (e) => e.preventDefault());
$("zone").addEventListener("drop", (e) => {
  e.preventDefault();
  $("dropped").textContent =
    e.dataTransfer.getData("application/x-card") + " " + e.clientX + "," + e.clientY;
});
let from = null, knobX = null;
$("h1").addEventListener("mousedown", () => { from = "h1"; });
$("knob").addEventListener("mousedown", (e) => { knobX = e.clientX; });
document.addEventListener("mouseup", (e) => {
  const over = document.elementFromPoint(e.clientX, e.clientY);
  if (from && over && over.id === "h2") $("linked").textContent = "linked";
  if (knobX !== null) $("moved").textContent = String(e.clientX - knobX);
  from = null; knobX = null;
});
async function importFile(dry) {
  const form = new FormData();
  form.append("file", $("file").files[0]);
  try {
    const r = await fetch("/api/inventory/devices/import?format=csv&dry_run=" + dry,
      {method: "POST", body: form});
    $("report").textContent = (await r.json()).report;
  } catch (e) { $("report").textContent = "failed"; }
}
$("dry").addEventListener("click", () => importFile(true));
$("commit").addEventListener("click", () => importFile(false));
$("batch").addEventListener("click", async () => {
  const r = await fetch("/api/inventory/devices/batch",
    {method: "POST", headers: {"Content-Type": "application/json"}, body: '{"device_ids": []}'});
  $("batch-ok").textContent = "batch " + r.status;
});
$("redirect").addEventListener("click", () => {
  fetch("/api/cabling/pathfind/batch", {method: "POST", body: "{}"}).catch(() => {});
});
</script></body></html>"""


class _App(http.server.BaseHTTPRequestHandler):
    seen: list = []
    bodies: dict = {}
    hold_png = threading.Event()

    def log_message(self, format, *args):  # noqa: A002 - the base class's signature
        pass

    def _send(self, body: bytes, kind: str = "text/html", status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - the base class's name
        self.seen.append(("GET", self.path))
        path = self.path.split("?", 1)[0]
        if path == "/login":
            self._send(LOGIN_PAGE.encode())
        elif path == "/topology":
            self._send(b"<!doctype html><p>topology</p>")
        elif path == "/figure":
            self._send(FIGURE_PAGE.encode())
        elif path == "/steps":
            self._send(STEPS_PAGE.encode())
        elif path == "/api/slow":
            time.sleep(0.4)
            self._send(b"{}", "application/json")
        elif path.startswith("/manual/"):
            self._manual(path.removeprefix("/manual/"))
        else:
            self._send(b"not found", status=404)

    def _manual(self, rel: str) -> None:
        root = self.server.manual_root
        target = (root / rel).resolve()
        if root.resolve() not in target.parents or not target.is_file():
            self._send(b"not found", status=404)
            return
        if target.suffix == ".png":
            self.hold_png.wait(10)
        kinds = {".css": "text/css", ".js": "text/javascript", ".png": "image/png"}
        self._send(target.read_bytes(), kinds.get(target.suffix, "text/html"))

    def do_POST(self):  # noqa: N802
        self.seen.append(("POST", self.path))
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.bodies[self.path] = body
        path = self.path.split("?", 1)[0]
        if path == "/api/auth/login":
            self._send(json.dumps({"access_token": "t"}).encode(), "application/json")
        elif path == "/api/inventory/devices/import":
            # The sample file's rows each start "dev-"; a body without the file has none.
            rows = body.count(b"\ndev-")
            dry = "dry" if self.path.endswith("dry_run=true") else "commit"
            self._send(json.dumps({"report": f"{dry} {rows} rows"}).encode(), "application/json")
        elif path == "/api/cabling/pathfind/batch":
            self.send_response(307)
            self.send_header("Location", "/api/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(b"{}", "application/json")

    def do_PUT(self):  # noqa: N802
        self.seen.append(("PUT", self.path))
        self._send(b"{}", "application/json")

    def do_PATCH(self):  # noqa: N802
        self.seen.append(("PATCH", self.path))
        self._send(b"{}", "application/json")


@pytest.fixture
def app(tmp_path):
    _App.seen = []
    _App.bodies = {}
    _App.hold_png.set()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _App)
    server.manual_root = tmp_path / "manual"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        _App.hold_png.set()
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _short_timeouts(monkeypatch):
    monkeypatch.setattr(ms._Run, "STEP_TIMEOUT_MS", 2000)


SPEC = """
alt = "A dialog."
user = "user2"
route = "/figure"
clip = 'role=dialog[name="Reservation" s]'
viewport = [800, 600]
margin = 20
{extra}
[[steps]]
action = "click"
selector = "#open"

[[steps]]
action = "expect"
selector = 'role=dialog[name="Reservation" s]'

[[pins]]
n = 1
selector = 'role=button[name="Details" s]'
side = "t"
pad = 2

[[pins]]
n = 2
selector = "#b"
side = "r"
mark = "bracket"
"""

PAGE = """<!doctype html><html><head>
<link rel="stylesheet" href="assets/manual.css" /><link rel="stylesheet" href="assets/app.css" />
</head><body><main class="main" style="max-width:{width}px">
<figure class="shot">
  <div class="shot-frame">
    {markers}
  </div>
  <p class="shotcap">Caption.</p>
</figure>
<ol class="legend"><li><b>Details</b>: the tab.</li><li><b>The box.</b> A block.</li></ol>
</main><script src="assets/annotate.js"></script></body></html>
"""


def _setup(tmp_path, specs: dict[str, str], pages: dict[str, list[str]], width: int = 900):
    spec_dir = tmp_path / "specs"
    for figure_id, text in specs.items():
        path = spec_dir / f"{figure_id}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    manual = tmp_path / "manual"
    (manual / "assets").mkdir(parents=True)
    for name in ("manual.css", "app.css", "annotate.js"):
        shutil.copy(ASSETS / name, manual / "assets" / name)
    for page, ids in pages.items():
        marks = "\n    ".join(f"{a}\n    {b}" for a, b in map(ms.markers, ids))
        (manual / f"{page}.html").write_text(PAGE.format(width=width, markers=marks))
    return ms.load_specs(spec_dir), manual


def _run(specs, manual, app, pw_browser, check=False):
    lines: list[str] = []
    problems = ms.run(specs, app, manual, check, lines.append, pw_browser)
    return lines, problems


def test_write_mode_writes_the_image_and_exact_pins_and_a_rerun_changes_nothing(
    tmp_path, app, pw_browser
):
    specs, manual = _setup(tmp_path, {"page/fig": SPEC.format(extra="")}, {"page": ["page/fig"]})
    lines, problems = _run(specs, manual, app, pw_browser)
    assert problems == []
    assert lines == [
        "page/fig: 440x340 CSS px at scale 2, "
        f"{(manual / 'assets/shots/page/fig.png').stat().st_size} bytes, 2 pins; "
        "image updated, block updated"
    ]
    png = (manual / "assets/shots/page/fig.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    # The IHDR chunk: width and height in device pixels, the clip times the scale.
    assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (880, 680)
    page = (manual / "page.html").read_text()
    # Clip: x 80 to 520, y 80 to 420. Pin 1 at (120, 130) 100x40; pin 2 at (300, 250) 150x80.
    assert (
        '<span class="shot-pin" style="left:9.09%;top:14.71%;width:22.73%;height:11.76%" '
        'data-anno="1" data-anno-pin="t" data-anno-noring data-anno-pad="2" aria-hidden="true">'
    ) in page
    assert (
        '<span class="shot-pin" style="left:50%;top:50%;width:34.09%;height:23.53%" '
        'data-anno="2" data-anno-pin="r" data-anno-shape="bracket" aria-hidden="true">'
    ) in page
    assert 'width="440" height="340" alt="A dialog."' in page
    assert (
        '<a class="shot-full" href="assets/shots/page/fig.png">Open the full-size image</a>'
    ) in page

    lines, problems = _run(specs, manual, app, pw_browser)
    assert problems == []
    assert lines[0].endswith("image unchanged, block unchanged")
    assert (manual / "page.html").read_text() == page
    assert (manual / "assets/shots/page/fig.png").read_bytes() == png


def test_check_mode_reaches_the_state_and_writes_nothing(tmp_path, app, pw_browser):
    specs, manual = _setup(tmp_path, {"page/fig": SPEC.format(extra="")}, {"page": ["page/fig"]})
    before = (manual / "page.html").read_text()
    lines, problems = _run(specs, manual, app, pw_browser, check=True)
    assert (lines, problems) == (["page/fig: ok (2 pins found, as user2)"], [])
    assert (manual / "page.html").read_text() == before
    assert not (manual / "assets" / "shots").exists()


def test_an_account_signs_in_once_for_all_its_figures(tmp_path, app, pw_browser):
    specs, manual = _setup(
        tmp_path,
        {"page/one": SPEC.format(extra=""), "page/two": SPEC.format(extra="")},
        {"page": ["page/one", "page/two"]},
    )
    _, problems = _run(specs, manual, app, pw_browser, check=True)
    assert problems == []
    assert _App.seen.count(("POST", "/api/auth/login")) == 1


def test_drift_fails_the_figure_naming_it_and_the_selector(tmp_path, app, pw_browser):
    missing = SPEC.format(extra="").replace('selector = "#b"', 'selector = "#gone"')
    twins = SPEC.format(extra="").replace('selector = "#b"', 'selector = ".twin"')
    unreached = SPEC.format(extra="").replace(
        "selector = 'role=dialog[name=\"Reservation\" s]'\n\n[[pins]]",
        "selector = 'text=\"ACTIVE\"'\n\n[[pins]]",
    )
    specs, manual = _setup(
        tmp_path,
        {
            "page/missing": missing,
            "page/twins": twins,
            "page/unreached": unreached,
            "page/nomarker": SPEC.format(extra=""),
            "page/fine": SPEC.format(extra=""),
        },
        {"page": ["page/missing", "page/twins", "page/unreached", "page/fine"]},
    )
    lines, problems = _run(specs, manual, app, pw_browser)
    label = str(manual / "page.html")
    assert problems == [
        "page/missing: pin 2: no element matches #gone within 2 s",
        f"page/nomarker: {label} has no start marker {ms.markers('page/nomarker')[0]}; put "
        "the start and end markers inside the figure's shot-frame",
        "page/twins: pin 2: .twin matches 2 elements; it must match one",
        "page/unreached: step 2 (expect): the state is not reached: nothing visible "
        'matches text="ACTIVE" within 2 s',
    ]
    assert [line.split(":", 1)[0] for line in lines] == ["page/fine"]


def test_a_hidden_pin_fails_the_figure_and_the_next_figure_still_runs(tmp_path, app, pw_browser):
    none = SPEC.format(extra="").replace('selector = "#b"', 'selector = "#none"')
    ghost = SPEC.format(extra="").replace('selector = "#b"', 'selector = "#ghost"')
    specs, manual = _setup(
        tmp_path,
        {"page/a-none": none, "page/b-ghost": ghost, "page/c-fine": SPEC.format(extra="")},
        {"page": ["page/a-none", "page/b-ghost", "page/c-fine"]},
    )
    lines, problems = _run(specs, manual, app, pw_browser)
    assert problems == [
        "page/a-none: pin 2 (#none): the element is not visible",
        "page/b-ghost: pin 2 (#ghost): the element is not visible",
    ]
    assert [line.split(":", 1)[0] for line in lines] == ["page/c-fine"]


def test_a_hidden_clip_fails_the_figure(tmp_path, app, pw_browser):
    # A CSS selector: a role selector skips a hidden element and would match nothing.
    spec = SPEC.format(extra='css = "#dlg { visibility: hidden; }"').replace(
        "clip = 'role=dialog[name=\"Reservation\" s]'", 'clip = "#dlg"'
    )
    specs, manual = _setup(tmp_path, {"page/fig": spec}, {"page": ["page/fig"]})
    _, problems = _run(specs, manual, app, pw_browser, check=True)
    assert problems == ["page/fig: clip (#dlg): the element is not visible"]


def test_a_pin_whose_mark_leaves_the_clip_fails_the_figure(tmp_path, app, pw_browser):
    # Pin 1's element starts 22 px inside the clip (20 px into the dialog, plus the 2 px
    # left margin); a plain pin on its left needs 7 + 17 + 13 = 37 px there.
    spec = (
        SPEC.format(extra="")
        .replace("margin = 20", "margin = [20, 20, 20, 2]")
        .replace('side = "t"\npad = 2', 'side = "l"')
    )
    specs, manual = _setup(tmp_path, {"page/fig": spec}, {"page": ["page/fig"]})
    _, problems = _run(specs, manual, app, pw_browser, check=True)
    assert problems == [
        'page/fig: pin 1 (role=button[name="Details" s]): the pin on the left side reaches '
        "x -15, past the clip's left edge; widen the spec's margin on that side or choose "
        "another side"
    ]


def test_a_step_that_writes_is_blocked_and_fails_the_figure(tmp_path, app, pw_browser):
    spec = SPEC.format(extra="").replace(
        '[[steps]]\naction = "click"\nselector = "#open"',
        '[[steps]]\naction = "click"\nselector = "#save"\n\n'
        '[[steps]]\naction = "click"\nselector = "#open"',
    )
    specs, manual = _setup(tmp_path, {"page/fig": spec}, {"page": ["page/fig"]})
    _, problems = _run(specs, manual, app, pw_browser)
    assert problems == [
        f"page/fig: the capture blocked a request the page sent (PUT {app}/api/thing); a "
        "capture is read-only, so a step must not save, and a redirect is not followed"
    ]
    assert ("PUT", "/api/thing") not in _App.seen


def _marks(page) -> list[dict]:
    """Each pin box (stage-relative) and the mark and pin annotate.js drew for it."""
    return page.evaluate(
        """() => {
      const stage = document.querySelector('.shot-stage');
      const s = stage.getBoundingClientRect();
      const pins = [...stage.querySelectorAll('.anno-pin')];
      return [...stage.querySelectorAll('.shot-pin')].map((el, i) => {
        const r = el.getBoundingClientRect();
        const g = stage.querySelector('svg.anno-layer g[data-anno-n="' + el.dataset.anno + '"]');
        const line = g && g.querySelector('polyline');
        return {
          n: el.dataset.anno, pad: el.dataset.annoPad ? Number(el.dataset.annoPad) : null,
          side: el.dataset.annoPin,
          mark: el.dataset.annoShape === 'bracket' ? 'bracket' : 'pin',
          box: [r.left - s.left, r.top - s.top, r.width, r.height],
          rings: g ? g.querySelectorAll('rect, ellipse, path, polygon').length : -1,
          bracket: line
            ? line.getAttribute('points').split(' ').map(p => p.split(',').map(Number))
            : [],
          pin: pins[i] && [pins[i].textContent, parseFloat(pins[i].style.left),
                           parseFloat(pins[i].style.top), pins[i].tagName],
          stage: [s.width, s.height],
        };
      });
    }"""
    )


def _assert_marks_match_the_tool(marks: list[dict], width: float) -> None:
    """annotate.js draws each mark where `manual_shots.mark_layout` says, at this width."""
    assert [m["n"] for m in marks] == ["1", "2"]
    assert [m["mark"] for m in marks] == ["pin", "bracket"]
    for m in marks:
        assert m["stage"][0] == pytest.approx(width, abs=1)
        assert m["rings"] == 0  # no ring, no arrow: a plain pin or a bracket only
        want = ms.mark_layout(m["mark"], m["side"], m["pad"], ms.Box(*m["box"]), m["stage"])
        text, x, y, tag = m["pin"]
        assert (text, tag) == (m["n"], "A")
        assert (x, y) == pytest.approx(want.pin, abs=0.6)
        assert len(m["bracket"]) == len(want.bracket)
        for got, exp in zip(m["bracket"], want.bracket, strict=True):
            assert got == pytest.approx(list(exp), abs=0.6)
    # Pin 2's box is the clip's middle: half the stage across and down.
    x, y, _, _ = marks[1]["box"]
    assert (x, y) == pytest.approx((marks[1]["stage"][0] / 2, marks[1]["stage"][1] / 2), abs=0.6)


def test_annotate_marks_the_boxes_before_and_after_the_image_loads_and_on_resize(
    tmp_path, app, pw_browser
):
    specs, manual = _setup(
        tmp_path, {"page/fig": SPEC.format(extra="")}, {"page": ["page/fig"]}, width=660
    )
    _, problems = _run(specs, manual, app, pw_browser)
    assert problems == []
    _App.hold_png.clear()
    context = pw_browser.new_context(viewport={"width": 1000, "height": 900})
    try:
        page = context.new_page()
        page.goto(f"{app}/manual/page.html", wait_until="domcontentloaded")
        page.wait_for_function("document.querySelectorAll('.anno-pin').length === 2")
        assert page.evaluate("document.querySelector('.shot-real img').complete") is False
        # 660 px wide main; the frame's 1 px border on each side leaves 658 for the stage.
        _assert_marks_match_the_tool(_marks(page), 658)
        _App.hold_png.set()
        page.wait_for_function("document.querySelector('.shot-real img').complete")
        page.wait_for_timeout(200)
        _assert_marks_match_the_tool(_marks(page), 658)
        page.evaluate("document.querySelector('main').style.maxWidth = '400px'")
        # 800 wide: above 720, where a real screenshot keeps a 640 px floor.
        page.set_viewport_size({"width": 800, "height": 900})
        page.wait_for_function(
            "Math.abs(Number(document.querySelector('svg.anno-layer').getAttribute('width'))"
            " - 398) < 1"
        )
        _assert_marks_match_the_tool(_marks(page), 398)
    finally:
        _App.hold_png.set()
        context.close()


def test_a_pin_and_its_legend_item_are_linked_by_keyboard(tmp_path, app, pw_browser):
    specs, manual = _setup(tmp_path, {"page/fig": SPEC.format(extra="")}, {"page": ["page/fig"]})
    _, problems = _run(specs, manual, app, pw_browser)
    assert problems == []
    context = pw_browser.new_context(viewport={"width": 1000, "height": 900})
    try:
        page = context.new_page()
        page.goto(f"{app}/manual/page.html")
        page.wait_for_function("document.querySelectorAll('a.anno-pin').length === 2")
        focused = "() => document.activeElement.getAttribute('aria-label')"
        # The pins are one tab stop and the legend's buttons another: two stops, then the
        # page is done (the old build had four, a pin or a button each).
        stops = []
        for _ in range(3):
            page.keyboard.press("Tab")
            stops.append(page.evaluate(focused))
        assert stops == [
            "Pin 1: Details, go to its legend item",
            "Show pin 1, Details, in the figure",
            None,
        ]
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Shift+Tab")
        assert page.evaluate(focused) == "Pin 1: Details, go to its legend item"
        # Arrows move among the pins, End and Home go to the ends, and Right wraps.
        page.keyboard.press("ArrowRight")
        assert page.evaluate(focused) == "Pin 2: The box, go to its legend item"
        page.keyboard.press("ArrowRight")
        assert page.evaluate(focused) == "Pin 1: Details, go to its legend item"
        page.keyboard.press("End")
        assert page.evaluate(focused) == "Pin 2: The box, go to its legend item"
        # Focus on pin 2 highlights item 2 and dims pin 1.
        state = """() => [document.querySelector('figure').classList.contains('anno-dim'),
          [...document.querySelectorAll('ol.legend > li')]
            .map(li => li.classList.contains('is-active')),
          [...document.querySelectorAll('.anno-pin')]
            .map(p => p.classList.contains('is-active'))]"""
        assert page.evaluate(state) == [True, [False, True], [False, True]]
        # Enter follows the pin: focus lands on its legend item.
        page.keyboard.press("Enter")
        page.wait_for_function("document.activeElement.tagName === 'LI'")
        assert page.evaluate("document.activeElement.textContent") == "The box. A block."
        assert page.evaluate(state) == [True, [False, True], [False, True]]
        # The item's button goes back: Tab reaches it, Enter focuses pin 2 again.
        page.keyboard.press("Tab")
        assert page.evaluate(focused) == "Show pin 2, The box, in the figure"
        page.keyboard.press("Enter")
        assert page.evaluate(focused) == "Pin 2: The box, go to its legend item"
        page.keyboard.press("Home")
        assert page.evaluate(focused) == "Pin 1: Details, go to its legend item"
        # The image link is offered only at phone width.
        link = page.locator("a.shot-full")
        assert not link.is_visible()
        page.set_viewport_size({"width": 390, "height": 800})
        assert link.is_visible()
    finally:
        context.close()


MOCK_PAGE = """<!doctype html><html><head>
<link rel="stylesheet" href="assets/manual.css" /><link rel="stylesheet" href="assets/app.css" />
</head><body><main class="main" style="max-width:900px">
<figure class="shot"><div class="shot-frame"><div class="shot-stage" style="height:300px">
  <div data-anno="3" data-anno-noring
    style="position:absolute;left:600px;top:40px;width:80px;height:30px">c</div>
  <div data-anno="1" data-anno-noring
    style="position:absolute;left:100px;top:40px;width:80px;height:30px">a</div>
  <div data-anno="2" data-anno-noring
    style="position:absolute;left:350px;top:40px;width:80px;height:30px">b</div>
</div></div></figure>
<ol class="legend">
  <li><b>First</b>: the first control on the screen.</li>
  <li><b>Second</b>: the second control on the screen.</li>
  <li><b>Third</b>: the third control on the screen.</li>
</ol>
<p id="after" style="height:400px">After.</p>
</main><script src="assets/annotate.js"></script></body></html>
"""


def test_pins_on_a_mock_out_of_dom_order_dims_clicks_and_hover(tmp_path, app, pw_browser):
    _, manual = _setup(tmp_path, {}, {})
    (manual / "mock.html").write_text(MOCK_PAGE)
    context = pw_browser.new_context(viewport={"width": 1000, "height": 900})
    try:
        page = context.new_page()
        page.goto(f"{app}/manual/mock.html")
        page.wait_for_function("document.querySelectorAll('a.anno-pin').length === 3")
        text = "() => document.activeElement.textContent"
        dim = """() => [document.querySelector('figure').classList.contains('anno-dim'),
          [...document.querySelectorAll('.anno-pin.is-active')].map(p => p.textContent)]"""
        # The pins are in pin order in the DOM and the arrows walk them 1, 2, 3 and wrap.
        assert page.evaluate(
            "[...document.querySelectorAll('.anno-pins > .anno-pin')].map(p => p.textContent)"
        ) == ["1", "2", "3"]
        page.keyboard.press("Tab")
        walked = [page.evaluate(text)]
        for _ in range(3):
            page.keyboard.press("ArrowRight")
            walked.append(page.evaluate(text))
        assert walked == ["1", "2", "3", "1"]
        # A dimmed mark fades to 0.7, the active one stays at 1.
        opacity = """n => getComputedStyle(document.querySelector(
          'svg.anno-layer g[data-anno-n="' + n + '"]')).opacity"""
        assert page.evaluate(dim) == [True, ["1"]]
        page.wait_for_timeout(300)  # the .15s fade
        assert page.evaluate(opacity, "2") == "0.7"
        assert page.evaluate(opacity, "1") == "1"
        # A key press hands the highlight from a resting mouse back to the focused pin.
        page.hover("ol.legend > li:nth-child(3)")
        assert page.evaluate(dim) == [True, ["3"]]
        page.keyboard.press("Shift")
        assert page.evaluate(dim) == [True, ["1"]]
        # A click in an item's text, then the pointer leaving: nothing stays dimmed.
        page.keyboard.press("Escape")
        page.evaluate("document.activeElement.blur()")
        page.mouse.move(0, 0)
        page.click("ol.legend > li:nth-child(2)", position={"x": 200, "y": 10})
        page.hover("#after")
        assert page.evaluate(dim) == [False, []]
        # A text selection in an item still works and leaves nothing dimmed.
        box = page.locator("ol.legend > li:nth-child(2)").bounding_box()
        page.mouse.move(box["x"] + 120, box["y"] + 10)
        page.mouse.down()
        page.mouse.move(box["x"] + 300, box["y"] + 10, steps=5)
        page.mouse.up()
        assert len(page.evaluate("window.getSelection().toString()")) > 5
        page.hover("#after")
        assert page.evaluate(dim) == [False, []]
    finally:
        context.close()


# --- the step kinds: fill, select, click with modifiers, drag, upload, signed out ----------

STEP_SPEC = """
alt = "Steps."
user = "{user}"
route = "{route}"
clip = "{clip}"
viewport = [800, 600]
margin = 20
{steps}
[[pins]]
n = 1
selector = "{pin}"
"""


def _steps_spec(steps: str, user="user2", route="/steps", clip="#stage", pin="#pin") -> str:
    return STEP_SPEC.format(steps=steps, user=user, route=route, clip=clip, pin=pin)


def _step(action: str, **keys) -> str:
    lines = [f'[[steps]]\naction = "{action}"']
    for key, value in keys.items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


def _check(tmp_path, app, pw_browser, specs: dict[str, str]):
    specs_parsed, manual = _setup(tmp_path, specs, {"page": sorted(specs)})
    return _run(specs_parsed, manual, app, pw_browser, check=True)


def test_fill_select_and_a_control_click_reach_their_state(tmp_path, app, pw_browser):
    reach = (
        _step("fill", selector="#q", text="HA pair")
        + _step("select", selector="#kind", option="Cloud")
        + _step("select", selector="#kind", option="PHYSICAL")
        + _step("click", selector="#sel-a")
        + _step("click", selector="#sel-b", modifiers=["Control"])
        + _step("expect", selector='#echo:text-is("HA pair")')
        + _step("expect", selector='#echo-kind:text-is("PHYSICAL")')
        + _step("expect", selector="#sel-b.selected")
        + _step("expect", selector="#sel-a.selected")
    )
    # Without the modifier the second click replaces the selection.
    plain = reach.replace('modifiers = ["Control"]\n', "")
    missing = _step("select", selector="#kind", option="Nope")
    lines, problems = _check(
        tmp_path,
        app,
        pw_browser,
        {
            "page/reach": _steps_spec(reach),
            "page/plain": _steps_spec(plain),
            "page/missing": _steps_spec(missing),
        },
    )
    assert lines == ["page/reach: ok (1 pins found, as user2)"]
    assert problems == [
        "page/missing: step 1 (select): #kind has no option 'Nope' (by value or label), or is "
        "not selectable, within 2 s",
        "page/plain: step 9 (expect): the state is not reached: nothing visible matches "
        "#sel-a.selected within 2 s",
    ]


def test_a_drag_drops_a_card_joins_two_handles_and_moves_by_an_offset(tmp_path, app, pw_browser):
    # The card's centre is (70, 195); the zone's top left is (320, 170), so the drop at
    # offset [30, 40] lands at (350, 210). The knob's centre is (40, 290).
    drags = (
        _step("drag", selector="#card", to="#zone", offset=[30, 40])
        + _step("expect", selector='#dropped:text-is("card 350,210")')
        + _step("drag", selector="#h1", to="#h2")
        + _step("expect", selector='#linked:text-is("linked")')
        + _step("drag", selector="#knob", offset=[50, 0])
        + _step("expect", selector='#moved:text-is("50")')
    )
    far = _step("drag", selector="#knob", offset=[760, 0])
    lines, problems = _check(
        tmp_path,
        app,
        pw_browser,
        {"page/drags": _steps_spec(drags), "page/far": _steps_spec(far)},
    )
    assert lines == ["page/drags: ok (1 pins found, as user2)"]
    assert problems == [
        "page/far: step 1 (drag): the drag's drop point, x 800 and y 290, lies outside the "
        "800x600 viewport"
    ]


SAMPLE_CSV = b"name,template_name\r\ndev-a,T\r\ndev-b,T\r\ndev-c,T\r\n"
DRY_RUN = "/api/inventory/devices/import?format=csv&dry_run=true"


def test_an_upload_reaches_the_stack_only_as_a_dry_run(tmp_path, app, pw_browser):
    folder = tmp_path / "specs" / "page"
    folder.mkdir(parents=True)
    (folder / "sample.csv").write_bytes(SAMPLE_CSV)
    upload = _step("upload", selector="#file", file="sample.csv")
    dry = (
        upload
        + _step("click", selector="#dry")
        + _step("expect", selector='#report:text-is("dry 3 rows")')
    )
    commit = upload + _step("click", selector="#commit")
    lines, problems = _check(
        tmp_path,
        app,
        pw_browser,
        {"page/commit": _steps_spec(commit), "page/dry": _steps_spec(dry)},
    )
    assert lines == ["page/dry: ok (1 pins found, as user2)"]
    assert problems == [
        f"page/commit: the capture blocked a request the page sent (POST "
        f"{app}/api/inventory/devices/import); a capture is read-only, so a step must not "
        "save, and a redirect is not followed"
    ]
    # The dry run reached the server once, with the whole file; the commit never did.
    posts = [path for method, path in _App.seen if method == "POST" and "import" in path]
    assert posts == [DRY_RUN]
    assert SAMPLE_CSV in _App.bodies[DRY_RUN]


def test_a_read_only_post_goes_through_and_a_redirect_is_not_followed(tmp_path, app, pw_browser):
    batch = _step("click", selector="#batch") + _step(
        "expect", selector='#batch-ok:text-is("batch 200")'
    )
    redirect = _step("click", selector="#redirect")
    lines, problems = _check(
        tmp_path,
        app,
        pw_browser,
        {"page/batch": _steps_spec(batch), "page/redirect": _steps_spec(redirect)},
    )
    assert lines == ["page/batch: ok (1 pins found, as user2)"]
    assert problems == [
        f"page/redirect: the capture blocked a request the page sent (POST "
        f"{app}/api/cabling/pathfind/batch answered 307, a redirect to {app}/api/elsewhere); "
        "a capture is read-only, so a step must not save, and a redirect is not followed"
    ]
    assert _App.bodies["/api/inventory/devices/batch"] == b'{"device_ids": []}'
    # The server answered the redirect, and nothing followed it.
    assert ("POST", "/api/cabling/pathfind/batch") in _App.seen
    assert not [hit for hit in _App.seen if hit[1] == "/api/elsewhere"]


def test_typing_into_a_box_that_saves_a_preference_fails_the_figure(tmp_path, app, pw_browser):
    spec = _steps_spec(_step("fill", selector="#pref", text="HA failover"))
    _, problems = _check(tmp_path, app, pw_browser, {"page/pref": spec})
    assert problems == [
        f"page/pref: the capture blocked a request the page sent (PATCH "
        f"{app}/api/user-profile/preferences); a capture is read-only, so a step must not "
        "save, and a redirect is not followed"
    ]
    assert not [hit for hit in _App.seen if hit[0] == "PATCH"]


def test_a_signed_out_figure_signs_in_as_no_one(tmp_path, app, pw_browser):
    out = _steps_spec(
        _step("expect", selector="#login-email"),
        user="none",
        route="/login",
        clip="#f",
        pin="#login-email",
    ).replace(
        "margin = 20",
        'margin = 40\ncss = "#f { position: absolute; left: 100px; top: 100px; width: 400px; }"',
    )
    lines, problems = _check(
        tmp_path,
        app,
        pw_browser,
        {"page/a-out": out, "page/b-in": SPEC.format(extra=""), "page/c-out": out},
    )
    assert problems == []
    assert lines == [
        "page/a-out: ok (1 pins found, signed out)",
        "page/b-in: ok (2 pins found, as user2)",
        "page/c-out: ok (1 pins found, signed out)",
    ]
    # Only user2 signed in; the signed-out figures, before and after it, sent no sign-in.
    assert _App.seen.count(("POST", "/api/auth/login")) == 1
