"""Peer JSON bodies are read only through the shared helper (issues #1577, #2032).

Every body a service reads from another HERD service goes through
`herd_common.upstream_body.read_json_body`, which turns a body that does not parse
(not JSON, not UTF-8, an integer past the digit limit, or nested past the decoder's
recursion limit) or is of the wrong top-level type into ONE exception,
`UpstreamBodyUnusable`, so each site maps one type to its documented failure. A
bare `resp.json()` catches only what its author thought of: before the helper, sites
caught nothing, `ValueError` only (which misses `RecursionError`), or everything.

Pure AST, no imports of the scanned code: the scan reads every `*.py` file under the
`app/` directory of four services, and of the shared package `herd_common`, and flags

- in all five, any attribute named `json`, called or not (`resp.json()`,
  `getter = resp.json`);
- in reservations, which parses no other JSON text, every `json.loads` and `json.load`:
  an attribute `loads` or `load` of a name an import statement in the file binds to the
  `json` module (`import json`, `import json as j`, or `import json.decoder`, which binds
  `json` itself), and a call, by its bare name, of `loads` or `load` imported from `json`,
  bare, under an alias (`from json import loads as parse` then `parse(...)`), or under a
  name the function is assigned to (`parse = json.loads` then `parse(...)`);
- in execution, inventory, and `herd_common`, which also parse driver output, stored text,
  event data, and import files, those same calls only when an argument holds an attribute
  named `text` or `content` (`json.loads(resp.text)`, `json.loads(resp.content.decode())`).

An import anywhere in the file binds the name for the whole file, a function-local
one included, and so does an assignment. Reservations, execution, and inventory must have
no finding, and `herd_common` one: the reader's own `resp.json(...)`. Six files of
ai-orchestrator are not moved yet: `AI_ORCHESTRATOR_NOT_MOVED` names each with the most
findings it may have, so a new bare read fails in every file of that service, a listed
one included, while a file that moves some of its reads passes with the old number (lower
it then).

Limits. The scan reads the source; it does not run it:

- not caught anywhere: `__import__("json").loads(...)` or
  `importlib.import_module("json")`; `import json.decoder as d` then `d.scanstring(...)`
  (only `loads` and `load` are looked for, and only on the `json` module itself); an
  alias of an imported function that is passed on, or stored other than by a plain
  assignment to a name, or assigned from a name that was itself assigned (`a = json.loads`,
  `b = a`, `b(...)`); `ast.literal_eval(resp.text)`; an attribute reached through
  `getattr(resp, "json")`; a star import (`from json import *`);
- not caught in execution, inventory, and `herd_common`: `json.loads` of a body put in a name first
  (`raw = resp.text`, then `json.loads(raw)`), or read by another attribute;
- not caught in ai-orchestrator: any `json.loads`, since the service parses model text
  held in attributes named `text`; and a new bare read in a listed file that replaces a
  moved one before the number is lowered;
- not looked for: another JSON library (`orjson`, `ujson`, `simplejson`),
  `json.JSONDecoder`, and pydantic's `model_validate_json` or
  `TypeAdapter.validate_json`; whether a site checks the fields it uses; what it logs;
- a false positive: an attribute named `json` that is not an upstream answer, such
  as an honest `await request.json()` on the incoming request, is flagged too (no
  route in the four services reads its body that way today); and, in execution,
  inventory, and `herd_common`, a `json.loads` of any other object's attribute named
  `text` or `content`, such as an uploaded file's (`json.loads(upload.content)`) or a
  row's (`json.loads(row.text)`); none does so today;
- the other services are not scanned.
"""

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PARSE_FUNCTIONS = {"loads", "load"}

# Which `json.loads` and `json.load` calls count in a service (see the module docstring).
EVERY_LOADS = "every"
LOADS_OF_A_BODY = "of a body"
NO_LOADS = "none"
BODY_ATTRIBUTES = {"text", "content"}

SCANNED = {
    "reservations": EVERY_LOADS,
    "execution": LOADS_OF_A_BODY,
    "inventory": LOADS_OF_A_BODY,
    "ai-orchestrator": NO_LOADS,
    "common": LOADS_OF_A_BODY,
}
# The one bare read there is: the shared reader's own.
THE_READER = {"services/common/herd_common/upstream_body.py": 1}

# The files of ai-orchestrator that still read a peer's body with a bare `.json()`, and
# the most findings each may have. Lower a number, or drop the file, when it moves.
AI_ORCHESTRATOR_NOT_MOVED = {
    "services/ai-orchestrator/app/services/availability_client.py": 1,
    "services/ai-orchestrator/app/services/cabling_client.py": 1,
    "services/ai-orchestrator/app/services/committer.py": 9,
    "services/ai-orchestrator/app/services/reservation_context.py": 1,
    "services/ai-orchestrator/app/services/tools.py": 15,
    "services/ai-orchestrator/app/services/transcript_retention.py": 1,
}


def _holds_a_body(call: ast.Call) -> bool:
    arguments = [*call.args, *(keyword.value for keyword in call.keywords)]
    return any(
        isinstance(node, ast.Attribute) and node.attr in BODY_ATTRIBUTES
        for argument in arguments
        for node in ast.walk(argument)
    )


def _is_parse(node: ast.expr, module_names: set[str], function_names: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in function_names
    return (
        isinstance(node, ast.Attribute)
        and node.attr in PARSE_FUNCTIONS
        and isinstance(node.value, ast.Name)
        and node.value.id in module_names
    )


def _violations(source: str, loads: str = EVERY_LOADS) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    module_names: set[str] = set()
    function_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "json":
                    module_names.add(alias.asname or "json")
                elif alias.asname is None and alias.name.startswith("json."):
                    # `import json.decoder` binds `json` itself.
                    module_names.add("json")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "json":
            for alias in node.names:
                if alias.name in PARSE_FUNCTIONS:
                    function_names.add(alias.asname or alias.name)
    assigned = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and _is_parse(node.value, module_names, function_names)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    function_names |= assigned
    found: list[tuple[int, str]] = []
    of_a_body = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _holds_a_body(node)
    }

    def counts(node: ast.expr) -> bool:
        return loads == EVERY_LOADS or (loads == LOADS_OF_A_BODY and id(node) in of_a_body)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == "json":
                found.append((node.lineno, "an attribute named json"))
            elif counts(node) and _is_parse(node, module_names, function_names):
                found.append((node.lineno, f"json.{node.attr}"))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and counts(node.func)
            and _is_parse(node.func, module_names, function_names)
        ):
            found.append((node.lineno, f"{node.func.id}, a name of json's parser"))
    return found


def _findings(service: str) -> dict[str, list[tuple[int, str]]]:
    package = "herd_common" if service == "common" else "app"
    root = REPO_ROOT / "services" / service / package
    files = sorted(root.rglob("*.py"))
    assert files, f"nothing to scan under {root}"
    found = {
        str(path.relative_to(REPO_ROOT)): _violations(path.read_text(), SCANNED[service])
        for path in files
    }
    return {path: hits for path, hits in found.items() if hits}


@pytest.mark.parametrize("service", list(SCANNED))
def test_a_peers_json_is_read_only_through_the_shared_helper(service):
    problems = [
        f"{path}:{line}: {what}"
        for path, hits in _findings(service).items()
        if len(hits) > {**AI_ORCHESTRATOR_NOT_MOVED, **THE_READER}.get(path, 0)
        for line, what in hits
    ]
    assert not problems, (
        "read an upstream answer's body with "
        "herd_common.upstream_body.read_json_body(resp, expect=...), and map "
        "UpstreamBodyUnusable to the site's documented failure (issues #1577, #2032); a "
        "file of AI_ORCHESTRATOR_NOT_MOVED is listed whole when it has one more than its "
        "number:\n" + "\n".join(problems)
    )


def test_every_file_not_moved_still_exists():
    """An entry for a file that is gone would keep a number nobody lowers."""
    gone = [path for path in AI_ORCHESTRATOR_NOT_MOVED if not (REPO_ROOT / path).is_file()]
    assert gone == []


def test_execution_and_inventory_may_parse_text_that_is_no_peers_body():
    """`LOADS_OF_A_BODY` in both directions: a parse of an answer's body is flagged, an
    honest parse of driver output or an import file is not, and `.json` always is."""
    broken = [
        "data = resp.json()",
        "import json\njson.loads(resp.text)",
        "import json\njson.loads(resp.content.decode())",
        "import json\njson.loads(s=resp.text)",
        "from json import loads as parse\nparse(resp.content)",
        "import json\nparse = json.loads\nparse(resp.text)",
        "import json\ndef f(resp):\n    parse = json.loads\n    return parse(resp.text)",
        # The documented false positives: any other object's `content` or `text`.
        "import json\njson.loads(upload.content)",
        "import json\njson.loads(row.text)",
    ]
    for source in broken:
        assert len(_violations(source, LOADS_OF_A_BODY)) == 1, source
    honest = [
        "import json\njson.loads(result.stdout)",
        "import json\njson.loads(raw.decode('utf-8'))",
        "import json\njson.loads(path.read_text(encoding='utf-8'))",
        "from json import loads\nloads(line)",
        "import json\nparse = json.loads",
        "import json\nparse = json.loads\nparse(result.stdout)",
        "import json\nparse = other.loads\nparse(resp.text)",
        "body = read_json_body(resp, expect=dict)",
    ]
    for source in honest:
        assert _violations(source, LOADS_OF_A_BODY) == [], source
    # The documented limits: the body put in a name first, and a name's second name.
    assert _violations("import json\nraw = resp.text\njson.loads(raw)", LOADS_OF_A_BODY) == []
    twice = "import json\na = json.loads\nb = a\nb(resp.text)"
    assert _violations(twice, LOADS_OF_A_BODY) == []


def test_ai_orchestrator_may_parse_model_text():
    assert _violations("import json\njson.loads(block.text)", NO_LOADS) == []
    assert len(_violations("body = resp.json()", NO_LOADS)) == 1


def test_the_scan_finds_each_form_and_passes_the_helper_call():
    """Each flagged form, under each spelling, and the forms that are not flagged."""
    flagged = {
        "data = resp.json()": 1,
        "getter = resp.json": 1,
        "import json\njson.loads(resp.content)": 1,
        "import json as j\nj.load(fh)": 1,
        "import json.decoder\njson.loads(b)": 1,
        "import json.decoder as d\nimport json\njson.loads(b)": 1,
        "from json import loads\nloads(b)": 1,
        "from json import load as parse\nparse(fh)": 1,
        "x = client.get(u).json()['items']": 1,
        "def f():\n    import json\n\ndef g(b):\n    return json.loads(b)": 1,
        # The documented false positive: the incoming request's own body.
        "async def route(request):\n    return await request.json()": 1,
    }
    for source, count in flagged.items():
        assert len(_violations(source)) == count, source
    # The documented limits: each is a read the scan does not see.
    missed = [
        "__import__('json').loads(b)",
        "import json.decoder as d\nd.scanstring(b, 0)",
        "from json import loads as parse\nreader = parse",
        "import ast\nast.literal_eval(resp.text)",
        "getattr(resp, 'json')()",
        "from json import *\nloads(b)",
    ]
    for source in missed:
        assert _violations(source) == [], source
    clean = [
        "body = read_json_body(resp, expect=dict)",
        "import json\njson.dumps({})",
        "import json.decoder as d\njson.loads(b)",
        "from json import dumps\ndumps({})",
        "loads(b)",
        "other.loads(b)",
        "from .json import loads\nloads(b)",
        "model.model_dump_json()",
    ]
    for source in clean:
        assert _violations(source) == [], source
