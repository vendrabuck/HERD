"""Peer JSON bodies are read only through the shared helper (issues #1577, #2032, #2256).

Every body a service reads from another HERD service goes through
`herd_common.upstream_body.read_json_body` (a relay's through `read_relayed_body`, which
calls it), which turns a body that does not parse (not JSON, not UTF-8, an integer past
the digit limit, or nested past the decoder's recursion limit) or is of the wrong
top-level type into ONE exception, `UpstreamBodyUnusable`, so each site maps one type to
its documented failure. A bare `resp.json()` catches only what its author thought of:
before the helper, sites caught nothing, `ValueError` only (which misses
`RecursionError`), or everything.

Pure AST, no imports of the scanned code: the scan reads every `*.py` file under the
`app/` directory of every service, and of the shared package `herd_common`. The services
are read from the tree, every directory of `services/` with a `pyproject.toml`, so a new
one is scanned from its first commit. The one service left out is named in `EXCLUDED`
with its reason: config, which imports nothing of `herd_common` (a test fails when that
stops being true). The scan flags

- in all of them, any attribute named `json`, called or not (`resp.json()`,
  `getter = resp.json`);
- in reservations, which parses no other JSON text, every `json.loads` and `json.load`:
  an attribute `loads` or `load` of a name an import statement in the file binds to the
  `json` module (`import json`, `import json as j`, or `import json.decoder`, which binds
  `json` itself), and a call, by its bare name, of `loads` or `load` imported from `json`,
  bare, under an alias (`from json import loads as parse` then `parse(...)`), or under a
  name the function is assigned to (`parse = json.loads` then `parse(...)`);
- in every other one but ai-orchestrator, since they may also parse text that is no
  peer's answer (driver output, stored or decrypted text, event data, import files, a
  webhook test sink's body, an OIDC provider's document), those same calls only when an
  argument holds an attribute named `text` or `content` (`json.loads(resp.text)`,
  `json.loads(resp.content.decode())`).

An import anywhere in the file binds the name for the whole file, a function-local
one included, and so does an assignment. Every scanned service must have no finding, and
`herd_common` one: the reader's own `resp.json(...)`. `AI_ORCHESTRATOR_NOT_MOVED`, which
would name a file and the most findings it may have, is empty.

Limits. The scan reads the source; it does not run it:

- not caught anywhere: `__import__("json").loads(...)` or
  `importlib.import_module("json")`; `import json.decoder as d` then `d.scanstring(...)`
  (only `loads` and `load` are looked for, and only on the `json` module itself); an
  alias of an imported function that is passed on, or stored other than by a plain
  assignment to a name, or assigned from a name that was itself assigned (`a = json.loads`,
  `b = a`, `b(...)`); `ast.literal_eval(resp.text)`; an attribute reached through
  `getattr(resp, "json")`; a star import (`from json import *`);
- not caught outside reservations: `json.loads` of a body put in a name first
  (`raw = resp.text`, then `json.loads(raw)`), or read by another attribute or method
  (`await resp.aread()`, `resp.aiter_raw()`);
- not caught in ai-orchestrator: any `json.loads`, since the service parses model text
  held in attributes named `text`;
- not looked for: another JSON library (`orjson`, `ujson`, `simplejson`),
  `json.JSONDecoder`, and pydantic's `model_validate_json` or
  `TypeAdapter.validate_json`; whether a site checks the fields it uses; what it logs;
- a false positive: an attribute named `json` that is not another HERD service's answer,
  such as an honest `await request.json()` on the incoming request, or `resp.json()` on
  the answer of an OIDC provider or a webhook receiver, is flagged too (no scanned
  service does either today); and, in every service scanned that way, a `json.loads` of
  any other object's attribute named `text` or `content`, such as an uploaded file's
  (`json.loads(upload.content)`) or a row's (`json.loads(row.text)`); none does so today;
- files outside `app/` (a service's `conftest.py`, its migrations, its tests), `drivers/`,
  and `scripts/` are not scanned.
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

# Every scanned service not named here is held to LOADS_OF_A_BODY.
LOADS_RULE = {"reservations": EVERY_LOADS, "ai-orchestrator": NO_LOADS}

# The services the scan leaves out, each with the reason.
EXCLUDED = {
    "config": (
        "imports nothing of herd_common by design, so it cannot use the reader, and asks "
        "no HERD service: its one call is to the restarter, over a unix socket"
    ),
}


def _services(root: Path = REPO_ROOT) -> list[str]:
    """Every directory of `services/` that is a package of its own."""
    return sorted(path.parent.name for path in (root / "services").glob("*/pyproject.toml"))


def _scanned(root: Path = REPO_ROOT) -> list[str]:
    return [service for service in _services(root) if service not in EXCLUDED]


# The one bare read there is: the shared reader's own.
THE_READER = {"services/common/herd_common/upstream_body.py": 1}

# The files of ai-orchestrator that read a peer's body with a bare `.json()`, and the most
# findings each may have: none.
AI_ORCHESTRATOR_NOT_MOVED: dict[str, int] = {}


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


def _files(service: str, root: Path) -> list[Path]:
    package = "herd_common" if service == "common" else "app"
    files = sorted((root / "services" / service / package).rglob("*.py"))
    assert files, f"nothing to scan under services/{service}/{package}"
    return files


def _findings(service: str, root: Path = REPO_ROOT) -> dict[str, list[tuple[int, str]]]:
    rule = LOADS_RULE.get(service, LOADS_OF_A_BODY)
    found = {
        str(path.relative_to(root)): _violations(path.read_text(), rule)
        for path in _files(service, root)
    }
    return {path: hits for path, hits in found.items() if hits}


def _imports_herd_common(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            modules = [node.module or ""]
        else:
            continue
        if any(module.split(".")[0] == "herd_common" for module in modules):
            return True
    return False


@pytest.mark.parametrize("service", _scanned())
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
        "UpstreamBodyUnusable to the site's documented failure (issues #1577, #2256); a "
        "file of AI_ORCHESTRATOR_NOT_MOVED is listed whole when it has one more than its "
        "number:\n" + "\n".join(problems)
    )


def test_the_scan_covers_every_service_and_leaves_out_only_config():
    """The list comes from the tree, so what is pinned here is that it finds the services
    there are, and that each one left out still has its reason."""
    assert set(_scanned()) >= {
        *("acl", "ai-orchestrator", "auth", "cabling", "common", "execution", "integration"),
        *("inventory", "notifications", "reservations", "secrets", "user-profile"),
    }
    assert set(EXCLUDED) == {"config"} <= set(_services())
    assert set(LOADS_RULE) <= set(_scanned())
    for service in EXCLUDED:
        importers = [
            str(path.relative_to(REPO_ROOT))
            for path in _files(service, REPO_ROOT)
            if _imports_herd_common(path.read_text())
        ]
        assert importers == [], f"{service} imports herd_common: take it out of EXCLUDED"


def test_a_service_added_to_the_tree_is_scanned(tmp_path):
    """Both directions, on a tree of its own: a bare read in a service nobody named is
    found, its honest parses are not, and the service left out is not read."""
    sources = {
        "newcomer": "import json\nbody = resp.json()\nother = json.loads(resp.text)\n",
        "honest": (
            "import json\nfrom herd_common.upstream_body import read_json_body\n"
            "body = read_json_body(resp, expect=dict)\n"
            "event = json.loads(message.data.decode())\nrow = json.loads(plaintext.decode())\n"
        ),
        "config": "body = resp.json()\n",
    }
    for service, source in sources.items():
        app = tmp_path / "services" / service / "app" / "services"
        app.mkdir(parents=True)
        (app / "client.py").write_text(source)
        (tmp_path / "services" / service / "pyproject.toml").write_text("")
    (tmp_path / "services" / "not_a_package").mkdir()

    assert _scanned(tmp_path) == ["honest", "newcomer"]
    assert _findings("newcomer", tmp_path) == {
        "services/newcomer/app/services/client.py": [
            (2, "an attribute named json"),
            (3, "json.loads"),
        ]
    }
    assert _findings("honest", tmp_path) == {}


def test_what_counts_as_an_import_of_herd_common():
    for source in (
        "import herd_common",
        "from herd_common import auth",
        "def f():\n    from herd_common.auth import x",
        "import os, herd_common.acl as acl",
    ):
        assert _imports_herd_common(source), source
    for source in ("import herd_common_like", "from .herd_common import x", "x = 'herd_common'"):
        assert not _imports_herd_common(source), source


def test_every_file_not_moved_still_exists():
    """An entry for a file that is gone would keep a number nobody lowers."""
    gone = [path for path in AI_ORCHESTRATOR_NOT_MOVED if not (REPO_ROOT / path).is_file()]
    assert gone == []


def test_a_service_may_parse_text_that_is_no_peers_body():
    """`LOADS_OF_A_BODY` in both directions: a parse of an answer's body is flagged, an
    honest parse of driver output, an import file, an event, an OIDC provider's document,
    or decrypted text is not, and `.json` always is."""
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
        "import json\njson.loads(data.decode())",
        "import json\njson.loads(plaintext.decode())",
        "import json\nasync def f(r):\n    b = bytearray()\n    async for c in r.aiter_raw():\n"
        "        b += c\n    return json.loads(b)",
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
