"""Static pin: cabling's save projection drops what the editor writes on load (#1658).

`canvas_save_projection` (services/cabling/app/services/canvas_nodes.py) is how a
topology PUT and an import update decide whether a save changed the canvas: it drops
the fields the editor writes from inventory, the path check, React Flow, or its layer
tool, never from a user edit (TOPO-STRIP-4). Its lists are editor knowledge on the
server, so this test reads the editor's source and holds each list equal to the place
in the frontend that writes those fields. A key the editor starts writing on load,
left out of the projection, would make every Save after an inventory change append a
version and consult the edit lock again; a key the projection drops that the editor no
longer writes would hide a real difference.

The pairs:

- `LOAD_DERIVED_DEVICE_KEYS` equals `PERSISTABLE_DEVICE_KEYS`
  (frontend/src/lib/canvasNodes.ts) without `id`: the device keys a save sends, all
  of them copied from the inventory record the load fetched, except the id.
- `LOAD_DERIVED_DEVICE_NODE_TYPE` and `LOAD_DERIVED_DEVICE_NODE_DATA_KEYS` equal what
  `hydrateCanvasNodes` (frontend/src/api/inventory.ts) writes in every object literal
  that spreads `...node`: the node keys other than `data` (only `type`, always the
  string `"deviceNode"`), and the keys of its `data` literal (the one that spreads
  `...nodeData`) other than `device`. `device` must be written there, which is what
  makes the device keys above load-derived.
- `PATH_CHECK_EDGE_DATA_KEYS` equals the keys `updateEdgePathStatuses`
  (frontend/src/stores/topologyStore.ts) writes in the object literal that spreads
  `...e.data`.
- `NODE_VIEW_KEYS` and `EDGE_VIEW_KEYS` equal `NODE_VIEW_FIELDS` and
  `EDGE_VIEW_FIELDS` (frontend/src/lib/canvasPersist.ts).
- The top-level keys `persistableCanvasOf` (canvasPersist.ts) returns, other than
  `nodes` and `edges`, are all in `EDITOR_VIEW_CANVAS_KEYS`.

No import of the cabling package (every service names its package `app`): the Python
constants are read with `ast`, each a module-level `NAME = frozenset({...})` or a
string. The TypeScript is read as text: an array constant is the string literals
between `NAME = [` and `]`, and an object literal is found by its spread and read to
its matching brace, its top-level entries split on commas outside brackets and
strings, after every comment is blanked. Limits: a key written through a computed
name, a helper the named function calls, or a function other than the ones named is
not seen, and a bracket inside a string or template literal can misread a literal
that the reader scans backward through; the runtime test
`hydration writes type on the node and device, label, and topologyType on its data,
and nothing else (issue #1658)` in frontend/src/test/api/inventory.test.tsx pins what
hydration writes when it runs, so a write this reading cannot see still fails a test.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CANVAS_NODES_PY = REPO_ROOT / "services/cabling/app/services/canvas_nodes.py"
CANVAS_NODES_TS = REPO_ROOT / "frontend/src/lib/canvasNodes.ts"
CANVAS_PERSIST_TS = REPO_ROOT / "frontend/src/lib/canvasPersist.ts"
INVENTORY_TS = REPO_ROOT / "frontend/src/api/inventory.ts"
TOPOLOGY_STORE_TS = REPO_ROOT / "frontend/src/stores/topologyStore.ts"

_OPEN = "([{"
_CLOSE = ")]}"


def _python_constant(name: str) -> object:
    tree = ast.parse(CANVAS_NODES_PY.read_text(), filename=str(CANVAS_NODES_PY))
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
        ):
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "frozenset"
            and len(value.args) == 1
        ):
            return frozenset(ast.literal_eval(value.args[0]))
        return ast.literal_eval(value)
    raise AssertionError(f"{name} not found at module level in {CANVAS_NODES_PY}")


def _ts_string_array(path: Path, name: str) -> list[str]:
    match = re.search(rf"\b{name}\s*=\s*\[(.*?)\]", path.read_text(), re.S)
    assert match, f"array constant {name} not found in {path}"
    items = re.findall(r'"([^"]*)"', match.group(1))
    assert items, f"{name} in {path} holds no string literal"
    return items


def _skip_string(text: str, i: int) -> int:
    """Index just past the string literal that starts at ``text[i]``."""
    quote = text[i]
    i += 1
    while text[i] != quote:
        i += 2 if text[i] == "\\" else 1
    return i + 1


def _matching_close(text: str, open_index: int) -> int:
    depth = 0
    i = open_index
    while i < len(text):
        ch = text[i]
        if ch in "\"'`":
            i = _skip_string(text, i)
            continue
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError("unbalanced brackets")


def _enclosing_literal(text: str, inner_index: int) -> str:
    """The object literal (without its braces) whose body holds ``inner_index``:
    the nearest unmatched ``{`` before it, read to its matching ``}``."""
    depth = 0
    i = inner_index
    while i >= 0:
        ch = text[i]
        if ch in _CLOSE:
            depth += 1
        elif ch in _OPEN:
            if depth == 0:
                assert ch == "{", "a spread outside an object literal"
                return text[i + 1 : _matching_close(text, i)]
            depth -= 1
        i -= 1
    raise AssertionError("no enclosing object literal")


def _entries(body: str) -> dict[str, str]:
    """The top-level entries of an object literal body: ``key: value`` and the
    shorthand ``key`` map key to value text; a ``...spread`` maps ``...`` plus its
    expression to an empty value."""
    entries: dict[str, str] = {}
    depth = 0
    start = 0
    i = 0
    parts: list[str] = []
    while i < len(body):
        ch = body[i]
        if ch in "\"'`":
            i = _skip_string(body, i)
            continue
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(body[start:i])
            start = i + 1
        i += 1
    parts.append(body[start:])
    for part in (p.strip() for p in parts):
        if not part:
            continue
        if part.startswith("..."):
            entries[part] = ""
            continue
        key, sep, value = part.partition(":")
        key = key.strip().strip("\"'")
        assert re.fullmatch(r"\w+", key), f"unreadable object entry {part!r}"
        entries[key] = value.strip() if sep else key
    return entries


def _without_comments(text: str) -> str:
    """``text`` with every ``//`` and ``/* */`` comment blanked to spaces (newlines
    kept), strings left as they are, so a bracket or a quote in a comment is not
    read as code."""
    out = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "\"'`":
            i = _skip_string(text, i)
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
        elif text.startswith("/*", i):
            end = text.index("*/", i) + 2
        else:
            i += 1
            continue
        for j in range(i, end):
            if out[j] != "\n":
                out[j] = " "
        i = end
    return "".join(out)


def _function_text(path: Path, start_pattern: str) -> str:
    """The body, braces included and comments blanked, of the first function or
    property whose start ``start_pattern`` matches: from the first ``{`` after the
    match to its matching ``}``."""
    text = _without_comments(path.read_text())
    match = re.search(start_pattern, text)
    assert match, f"{start_pattern!r} not found in {path}"
    open_index = text.index("{", match.end())
    return text[open_index : _matching_close(text, open_index) + 1]


def _literals_spreading(text: str, spread: str) -> list[dict[str, str]]:
    found = [
        _entries(_enclosing_literal(text, m.start()))
        for m in re.finditer(re.escape(spread) + r"\s*,", text)
    ]
    assert found, f"no object literal spreads {spread!r}"
    return found


def _written_keys(literal: dict[str, str]) -> set[str]:
    return {k for k in literal if not k.startswith("...")}


# The readers, on what the editor writes -------------------------------------------


def _hydration() -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    body = _function_text(INVENTORY_TS, r"export async function hydrateCanvasNodes\(")
    return _literals_spreading(body, "...node"), _literals_spreading(body, "...nodeData")


def test_device_keys_dropped_are_the_keys_a_save_sends_but_id():
    sent = _ts_string_array(CANVAS_NODES_TS, "PERSISTABLE_DEVICE_KEYS")
    assert "id" in sent
    assert _python_constant("LOAD_DERIVED_DEVICE_KEYS") == frozenset(sent) - {"id"}, (
        f"{CANVAS_NODES_TS.name} PERSISTABLE_DEVICE_KEYS={sorted(sent)} but cabling "
        f"LOAD_DERIVED_DEVICE_KEYS={sorted(_python_constant('LOAD_DERIVED_DEVICE_KEYS'))}"
    )


def test_node_type_and_data_keys_dropped_are_what_hydration_writes():
    node_literals, data_literals = _hydration()
    node_keys = set().union(*(_written_keys(lit) for lit in node_literals)) - {"data"}
    assert node_keys == {"type"}, f"hydrateCanvasNodes writes node keys {sorted(node_keys)}"
    types = {lit["type"] for lit in node_literals}
    assert types == {f'"{_python_constant("LOAD_DERIVED_DEVICE_NODE_TYPE")}"'}, types

    data_keys = set().union(*(_written_keys(lit) for lit in data_literals))
    assert "device" in data_keys, "hydrateCanvasNodes no longer replaces data.device"
    assert _python_constant("LOAD_DERIVED_DEVICE_NODE_DATA_KEYS") == data_keys - {"device"}, (
        f"hydrateCanvasNodes writes data keys {sorted(data_keys)}"
    )


def test_edge_data_keys_dropped_are_what_the_path_check_writes():
    body = _function_text(TOPOLOGY_STORE_TS, r"\n\s*updateEdgePathStatuses:\s*\(updates\)\s*=>")
    literals = _literals_spreading(body, "...e.data!")
    written = set().union(*(_written_keys(lit) for lit in literals))
    assert _python_constant("PATH_CHECK_EDGE_DATA_KEYS") == written, (
        f"updateEdgePathStatuses writes {sorted(written)}"
    )


def test_view_keys_dropped_are_the_view_fields_a_save_strips():
    assert _python_constant("NODE_VIEW_KEYS") == frozenset(
        _ts_string_array(CANVAS_PERSIST_TS, "NODE_VIEW_FIELDS")
    )
    assert _python_constant("EDGE_VIEW_KEYS") == frozenset(
        _ts_string_array(CANVAS_PERSIST_TS, "EDGE_VIEW_FIELDS")
    )


def test_top_level_keys_a_save_sends_beside_nodes_and_edges_are_dropped():
    body = _function_text(CANVAS_PERSIST_TS, r"export function persistableCanvasOf\(")
    returned = re.search(r"\breturn\s*\{", body)
    assert returned, "persistableCanvasOf returns no object literal"
    open_index = returned.end() - 1
    keys = _written_keys(_entries(body[open_index + 1 : _matching_close(body, open_index)]))
    assert {"nodes", "edges"} <= keys, keys
    extra = keys - {"nodes", "edges"}
    assert extra, "persistableCanvasOf sends only nodes and edges; review the dropped keys"
    assert extra <= _python_constant("EDITOR_VIEW_CANVAS_KEYS"), (
        f"persistableCanvasOf sends {sorted(extra)} beside nodes and edges"
    )


# The readers, on themselves (so a reader that silently finds nothing fails) ----------


def test_the_object_literal_reader_reads_spreads_shorthand_nesting_and_strings():
    text = _without_comments(
        "f({ ...node, // the node's own keys (kept)\n"
        '  type: "a,b", /* a { brace */ data: { ...nodeData, device, label: g(x, y) } })'
    )
    outer = _entries(_enclosing_literal(text, text.index("...node,")))
    assert set(outer) == {"...node", "type", "data"}
    assert outer["type"] == '"a,b"'
    inner = _entries(_enclosing_literal(text, text.index("...nodeData")))
    assert set(inner) == {"...nodeData", "device", "label"}


def test_the_readers_find_what_they_name():
    node_literals, data_literals = _hydration()
    assert len(node_literals) >= 2, "hydration's fallback and hydrated branches"
    assert all("...node" in lit for lit in node_literals)
    assert all("...nodeData" in lit for lit in data_literals)
    assert _python_constant("DEVICE_NODE_ALLOWED_KEYS") >= _python_constant(
        "LOAD_DERIVED_DEVICE_KEYS"
    )
