"""What a person can see of a plan on the page Create with AI, measured in the browser
(AI-PLAN-20): a plan as wide as asked for, and a script that finds every text of it that is
cut, covered, not painted, beside the window, behind a sideways scroll, or in a box of its own
that scrolls."""

PLAN_ID = "aaaaaaaa-1111-4111-8111-111111111111"
MADE = "2030-01-02T03:04:05Z"
SHARED = "shared" + "y" * 3000
REASON = "Device with name 'x' already exists, says inventory of row"
MARK_TEXTS = {
    "not_in_text": "not found in the text",
    "outer_space": "starts or ends with a space",
    "hidden_characters": "holds characters that do not show",
}


def wide_plan(differing: int, rows: int) -> dict:
    """A stored open plan whose devices differ in `differing` fields. The first field and the
    first name are long texts with no place to break, as is one value that every device shares;
    one row in three is refused, and the values carry marks."""

    def field(number: int) -> dict:
        label = f"Label{number}" + ("W" * 240 if number == 1 else "")
        return {
            "key": f"f{number}",
            "label": label,
            "type": "string",
            "required": True,
            "options": None,
            "default": None,
            "has_default": False,
        }

    def row(number: int) -> dict:
        values = {f"f{at}": f"r{number}v{at}" for at in range(1, differing + 1)}
        values |= {"f0": SHARED}
        if number == 1:
            values["f1"] = "r1v1" + "x" * 3000
        return {
            "number": number,
            "name": f"dev-{number}" + ("n" * 249 if number == 1 else ""),
            "values": values,
            "waits_for": [],
            "marks": {
                "name": ["not_in_text", "hidden_characters"] if number % 2 else [],
                "values": {f"f{differing}": ["not_in_text", "outer_space"]},
                "from_template": [],
                "missing": [],
            },
            "refused": f"{REASON} {number}" if number % 3 == 0 else None,
            "result": None,
            "reason": None,
        }

    listed = [row(number) for number in range(1, rows + 1)]
    return {
        "id": PLAN_ID,
        "state": "open",
        "mine": True,
        "person": "alice",
        "template_name": "Wide",
        "topology_type": "PHYSICAL",
        "devices": rows,
        "refused": sum(each["refused"] is not None for each in listed),
        "outcomes": {},
        "created_at": MADE,
        "confirmed_by": None,
        "confirmed_at": None,
        "finished_at": None,
        "fingerprint": "f",
        "from_plan_id": None,
        "fields": [field(number) for number in range(differing + 1)],
        "rows": listed,
        "explanation": "",
        "masked_lines": [],
        "problem": None,
    }


# What the page says of a row of a table, by what its `source` says.
SOURCE_TEXTS = {
    "short_line": "fewer cells than the header or most lines: a value may be missing or in "
    "the wrong column",
    "extra_cells": "more cells than the header or most lines, the last ones empty: a value may be "
    "in the wrong column",
}
CREDENTIAL_TEXT = (
    "looks like a password or a key; it is stored as plain text, and every administrator can "
    "read it"
)


def as_from_table(plan: dict) -> dict:
    """`plan` as one made from a table, with something to say of each row's line, and the first
    value of every row read differently than it is written."""
    for row in plan["rows"]:
        number = row["number"]
        row["marks"]["name"] = []
        row["source"] = {
            "line": number + 1,
            "last_line": number + 1,
            "written": {"f1": f"w{number}" + "z" * (2000 if number == 1 else 0)},
            "looks_like_credential": ["f1"] if number % 2 else [],
            "short_line": number % 2 == 0,
            "long_line": False,
            "extra_cells": number % 2 == 1,
        }
    plan["source_table"] = {
        "separator": "comma",
        "header_line": 1,
        "empty_lines": 0,
        "lines_above": 0,
        "mapped_by": "assistant",
        "filled": {},
        "columns": [],
    }
    return plan


def table_texts_of(plan: dict) -> list[str]:
    """What `texts_of` leaves out: everything the page says of where a row stood."""
    texts = []
    for row in plan["rows"]:
        source = row["source"]
        texts.append(source["written"]["f1"])
        texts += [CREDENTIAL_TEXT] * len(source["looks_like_credential"])
        texts += [text for key, text in SOURCE_TEXTS.items() if source[key]]
    return texts


def texts_of(plan: dict) -> list[str]:
    """Every text of the plan's devices that must be on the page, as often as it must be there:
    each value with its label and its marks, as `MEASURE_JS` reads them."""
    labels = {field["key"]: field["label"] for field in plan["fields"]}
    texts = [SHARED, labels["f0"]]
    for row in plan["rows"]:
        texts += [labels[key] for key in row["values"] if key != "f0"]
        for marks in [row["marks"]["name"], *row["marks"]["values"].values()]:
            texts += [MARK_TEXTS[mark] for mark in marks]
        values = [value for value in row["values"].values() if value != SHARED]
        texts += [str(row["number"]), row["name"], *values]
        texts.append(row["refused"] or "Accepted by inventory")
    return texts


# Brings each text of the list into view and looks at it where it is drawn then. Only the page may
# scroll for that, up and down: a text in a box that scrolls by itself is wrong, since a person can
# miss that box. Answers the texts it saw whole, and what is wrong with each other one.
MEASURE_JS = """() => {
  const table = document.querySelector('table[aria-label="Devices of this plan"]');
  const card = table.parentElement;
  const wrong = [];
  const seen = [];
  for (let at = table; at !== null; at = at.parentElement) {
    if (at.scrollWidth > at.clientWidth + 1) wrong.push(`scrolls sideways: ${at.className}`);
  }
  const windowWidth = document.documentElement.clientWidth;
  const isDrawn = ({ data, parentElement }) =>
    data.trim() !== '' && parentElement.closest('.sr-only') === null;
  const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
  const rectsOf = (node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    return [...range.getClientRects()];
  };
  const groundOf = (at) => {
    const { backgroundColor } = getComputedStyle(at);
    const isClear = backgroundColor === 'rgba(0, 0, 0, 0)';
    return isClear && at.parentElement !== null ? groundOf(at.parentElement) : backgroundColor;
  };
  const scrolls = (at) =>
    at.scrollHeight > at.clientHeight + 1 && getComputedStyle(at).overflowY !== 'visible';
  const isInAScrollingBox = (at) =>
    at !== card && (scrolls(at) || isInAScrollingBox(at.parentElement));
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!isDrawn(node)) continue;
    const holder = node.parentElement;
    const problems = new Set();
    const isPainted =
      holder.checkVisibility({ opacityProperty: true, visibilityProperty: true }) &&
      getComputedStyle(holder).color !== groundOf(holder);
    if (!isPainted) problems.add('not painted');
    if (isInAScrollingBox(holder)) problems.add('in a box that scrolls');
    // The first and the last line of a text; the lines between them are inside its box.
    for (const last of [false, true]) {
      holder.scrollIntoView({ block: last ? 'end' : 'start' });
      const rects = rectsOf(node);
      const rect = last ? rects[rects.length - 1] : rects[0];
      if (rect === undefined) continue;
      const box = holder.closest('td, th, dd, dt, p, h3, h4, button') ?? holder;
      const cell = box.getBoundingClientRect();
      for (const { left, right } of rects) {
        if (left < 0 || right > windowWidth) problems.add('beside the window');
        if (left < cell.left - 1 || right > cell.right + 1) problems.add('outside its cell');
      }
      const [x, y] = [rect.left + rect.width / 2, rect.top + rect.height / 2];
      if (!holder.contains(document.elementFromPoint(x, y))) problems.add('covered or out of view');
    }
    if (problems.size > 0) wrong.push(`${node.data.slice(0, 40)}: ${[...problems].join(', ')}`);
    else seen.push(node.data);
  }
  return { wrong, seen };
}"""

# The same of the card of a plan's new template.
MEASURE_TEMPLATE_JS = MEASURE_JS.replace(
    """document.querySelector('table[aria-label="Devices of this plan"]')""",
    "document.querySelector('table[aria-labelledby=new-template-section-1]')",
).replace("table.parentElement", "table.closest('div.shadow-sm')")


def with_wide_template(plan: dict) -> dict:
    """`plan` as one that creates its template, whose every text is as long as a text may be."""
    wide = "w" * 255
    fields = [
        {"key": f"key_{kind}_{wide[:200]}", "label": f"Label {kind} {wide}", "type": kind}
        | {"required": kind == "string", "default": default, "options": options, "warning": warning}
        for kind, default, options, warning in (
            (
                "string",
                f"text {wide}",
                None,
                "Everyone who may see the device will read this value.",
            ),
            ("number", 1234567890.5, None, None),
            ("dropdown", f"b {wide}", [f"a {wide}", f"b {wide}"], None),
            ("boolean", True, None, None),
            ("password", None, None, None),
        )
    ]
    template = {
        "name": f"Template {wide}",
        "driver_id": PLAN_ID,
        "driver_name": f"driver {wide}",
        "exclusive": True,
        "description": f"Description {wide} {wide}",
        "vendor": f"Vendor {wide}",
        "model": f"Model {wide}",
        "part_number": f"Part {wide}",
        "sections": [
            {"name": f"First {wide}", "fields": fields},
            {"name": "Second", "fields": fields[:1]},
        ],
        "result": None,
        "reason": None,
        "template_id": None,
    }
    return plan | {
        "creates_template": True,
        "template_name": template["name"],
        "new_template": template,
    }


def template_texts_of(plan: dict) -> list[str]:
    """Every stored text of the plan's new template, as often as it must be on the page."""
    template = plan["new_template"]
    parts = ("name", "vendor", "model", "part_number", "description", "driver_name")
    texts = [template[part] for part in parts]
    for section in template["sections"]:
        texts.append(section["name"])
        for field in section["fields"]:
            texts += [field["key"], field["label"], *(field["options"] or [])]
            if field["default"] is not None:
                texts.append("true" if field["default"] is True else str(field["default"]))
            texts += [field["warning"]] if field["warning"] else []
    return texts


# With the last value of each row at the lower edge of the window: are its number, its name, and
# what inventory said of it still in view beside it? Answers the rows where one is not.
HELD_JS = """() => {
  const table = document.querySelector('table[aria-label="Devices of this plan"]');
  const lost = [];
  for (const row of table.tBodies[0].rows) {
    row.querySelector('dl > :last-child').scrollIntoView({ block: 'end' });
    for (const cell of [...row.cells].slice(0, 3)) {
      const { left, top } = cell.firstElementChild.getBoundingClientRect();
      // Inside its first line, under the padding.
      const seen = document.elementFromPoint(left + 5, top + 20);
      if (!cell.contains(seen)) lost.push(`${row.cells[0].textContent}: ${cell.cellIndex}`);
    }
  }
  return lost;
}"""
