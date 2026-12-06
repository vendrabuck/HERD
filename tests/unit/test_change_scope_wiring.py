"""Static pin: CI's docs-only fast path skips only what documents cannot affect.

No stack, no Docker, no network: this parses `.github/workflows/ci.yml` and
`.github/actions/change-scope/action.yml` with PyYAML, loads
`scripts/change_scope.py` by path (its `is_document` is the allowlist), lists the
tracked files with `git ls-files` (and the tracked symlinks with `git ls-files -s`
and `git cat-file`), reads the compose builds and Dockerfile COPY
sources with the helpers of tests/unit/test_dockerignore.py, parses the tracked
Python with `ast`, and runs `make -n` on `test-root`, `coverage-parallel`, `coverage`,
and `test` (make prints their recipes without running them, as none holds a `$(MAKE)`
or `+` line; it still runs the Makefile's read-only `$(shell ...)` assignments, such
as `git describe`).

Why: a change that touches only documents used to run every suite, the image build,
and a full stack boot. Now each ci.yml job classifies the change first (the
composite action runs the BASE commit's copy of the classifier) and its heavy steps
carry a condition, so a docs-only pull request still reports every job as SUCCESS
(a push to main always runs in full). The
fast path is only as sound as two things this guard pins: every heavy step is
conditioned, and no allowlisted document is read by anything a skipped step runs.

What it pins:

- ci.yml has push and pull_request triggers with no `paths` or `paths-ignore`
  filter, and none of the four jobs (`FAST_PATH_JOBS`) has a job-level `if:`, so
  every required check starts and reports.
- In each of those jobs the first step is actions/checkout with `fetch-depth: 2`
  and the second is `uses: ./.github/actions/change-scope` with `id: scope`, no
  `if:`, no `with:`, and no `continue-on-error`; no other step has that id.
- Every later step is one of: a light step named in `LIGHT_STEPS` (no `if:` at
  all); a docs-only step named in `DOCS_ONLY_STEPS` (its condition has
  `DOCS_ONLY_RUN` as a top-level `&&` conjunct); a failure diagnostic whose whole
  condition is `failure()` (it runs only in a job that is already red); or a step
  whose condition has `FULL_RUN` as a top-level `&&` conjunct. A condition with a
  top-level `||` counts as neither, since the other side could run the step. So a
  NEW heavy step added without the condition fails here. A name in the two tables
  that no step carries fails too (stale).
- The backend docs-only step runs exactly `make test-root`, and `coverage-parallel`
  (the full-mode step) depends on `test-root`, so the repo-root guards run with the
  same command in both modes.
- The release gate's per-suite bound (`$(SUITE_BOUND)`, in front of the command of
  test-root, coverage-restarter, coverage-ai-mock, and each coverage-<svc>) adds
  nothing outside the gate. `make -n` is run from the repository root with every
  variable the Makefile expands (`$(NAME)` or `${NAME}`, so COV_XML, COV_HTML,
  SUITE_SECONDS, and GATE_SUITE_SECONDS among them) and MAKEFLAGS, MFLAGS,
  GNUMAKEFLAGS, MAKELEVEL, MAKEFILES, and MAKEOVERRIDES removed from the environment
  this suite inherits (in CI it runs under `make ... COV_XML=1`, which exports
  COV_XML to it), then three environments added: none, CI's (`CI=true`,
  `GITHUB_ACTIONS=true`, `COV_XML=1`), and a gate suite's (`COV_HTML=0`,
  `SUITE_SECONDS=1800`, `GATE_SUITE_SECONDS=1800`). Every run names `COV_XML` and
  `COV_HTML` on make's command line. Each time `make -n test-root` must print
  exactly `uv run pytest tests/unit/ -v`, `make -n coverage-parallel` (with
  `COV_XML=` and with `COV_XML=1`, as CI's backend job runs it) exactly the sixteen commands the
  targets ran before the bound existed, in make's order (the services read from the
  Makefile's `SERVICES`), and `make -n coverage` and `make -n test` must start with
  the commands of their bounded prerequisites and name `run_bounded` nowhere. The
  Makefile must hold exactly one line, outside comments, that names SUITE_BOUND
  other than as a `$(SUITE_BOUND)` or `${SUITE_BOUND}` reference (so a second,
  `override`, `export`, target-specific, pattern-specific, `define`, `undefine`, or
  `$(eval ...)` definition fails), and it must equal `SUITE_BOUND_LINE`, which reads
  SUITE_SECONDS only when its origin is make's command line. No file under `.github/`
  may contain the text `SUITE_SECONDS`.
- The composite action: one bash step `classify` whose output is the action's
  `mode`; its environment is exactly the event, the pull request head, and the job
  (it maps no push payload field: a push to main always runs in full, which
  tests/unit/test_change_scope_action.py proves by running it); the text
  `scripts/change_scope.py` occurs in its script only as
  `git show "${base}:scripts/change_scope.py"`, and the only interpreter call is
  `python3 -I "$work/change_scope.py"` (the base copy); `mode=docs-only` is assigned
  only in the `"docs-only: "*)` case arm, after `mode=full`.
- The allowlist against the real tree: every directory in `DOC_DIRECTORIES` holds a
  tracked document and every `NOT_DOCUMENTS` entry is tracked and would otherwise be
  one (neither list is stale); no tracked file under docs/manual/ is a document; no
  tracked document is copied into an image (each COPY or ADD source of each compose
  build, resolved against its context, every tracked file under it) or bind-mounted
  by a compose service (a volume whose source starts with `.`, resolved against the
  compose file's directory).
- No skipped code names a document (the reader scan): in every tracked `.py` file
  outside tests/unit/ (which runs in both modes) and the classifier, every string
  constant that is not a docstring, and every chain of `/` whose string operands are
  joined with `/` (so `REPO / "docs" / "ENV_VARS.md"` reads as
  `docs/ENV_VARS.md`), and in every tracked `.ts`, `.tsx`, `.js`, `.mjs`, or `.cjs`
  file under frontend/ every quoted literal on one line, is refused when, after a
  leading `./` and a trailing `/` are cut, its last component is the file name of a
  tracked document, or it equals or ends with `/` plus one of the non-root
  `DOC_DIRECTORIES`. A Makefile line that is not a comment, and a step `run:` of the
  four jobs that carries the full-run condition, is refused when it holds a tracked
  document's path. `READER_EXEMPTIONS` lists each literal that matches but reads no
  document, with why.
- No tracked symlink reaches a document (the symlink rule): every entry `git
  ls-files -s` lists with mode 120000 has a target (the blob's text) that, resolved
  against the link's own directory component by component, following any other
  tracked symlink on the way the filesystem would, is not an allowlisted document,
  not an allowlisted directory, and not an ancestor of one (the repository root or
  `docs`). Otherwise code under the link (say `frontend/src/specs` to
  `../../docs/specs`) would read documents that a later docs-only change lets
  change while the suite reading them is skipped. An absolute target, one that
  leaves the repository, and a loop are refused, since where they land depends on
  the checkout. The tree has no symlink today.

Limits:

- The reader scan sees names, not reads: a document path built at run time (a
  format string, a loop over `Path.iterdir()` from a directory named another way,
  `glob("*.md")` from the repository root, `os.path.join` with a variable), a shell
  script under scripts/ or infra/, a compose `command:`, and any file type other
  than those above are not read; a root document is caught only by its file name.
- The reader scan matches names, so it also refuses literals that read nothing: one
  equal to `docs`, `process`, or `changelog.d`, or ending in `/docs`, `/process`,
  `/docs/design`, `/docs/specs`, or `/changelog.d` once a trailing `/` is cut (a
  FastAPI `docs_url="/docs"`, a word such as "process" used as a key) fails until it
  gets a `READER_EXEMPTIONS` entry.
  `design` and `specs` alone, or after a `/` other than `docs/`, do not match.
- The symlink rule judges each tracked link by its target; it does not see a
  symlink a build or a script creates at run time, a link outside the index, or a
  hard link, and a link into a subdirectory of an allowlisted directory (not itself
  allowlisted) is accepted.
- A light step is recognised by its name alone: a heavy command added to the `run:`
  of a step named in `LIGHT_STEPS` (or of a new step that reuses such a name) is not
  caught. It costs only time, since that step runs in docs-only mode too; it skips
  nothing.
- Docker builds are read from compose `build:` stanzas only (ci.yml's one
  `docker build` uses a compose-declared Dockerfile and context); `.dockerignore`
  is not applied, so a copied directory counts in full (stricter).
- The workflow conditions are read as text split at top-level `&&` and `||`
  outside parentheses and quotes; GitHub's evaluation is not modelled, so an
  equivalent spelling of `FULL_RUN` is refused, and a conjunct that can never be
  true elsewhere in the condition is not judged.
- The composite action's shell is checked by the fixed strings above; its behavior
  is proven by tests/unit/test_change_scope_action.py, which runs it.
- The workflow and the composite action come from the tree under test, so a change
  can still edit them; such a change is never docs-only, and review is the control.
- codeql.yml and nightly.yml are not read: they take no fast path (the
  `SUITE_SECONDS` text scan is the one check that reads every file under `.github/`).
- The bound pins see what make prints in the two environments named, not every
  environment: a definition whose name is built at run time (say from
  `$(addprefix ...)`), which the line scan cannot see, and which is conditioned on an
  environment variable the Makefile never names as `$(NAME)` other than CI and
  GITHUB_ACTIONS, would be missed. A SUITE_SECONDS that
  arrives in an exported MAKEFLAGS has make's command line as its origin, as the
  gate's own sub-make passes it on, so it does bound the suites; the workflow scan
  covers CI's files, and a developer's shell is not read. The pins compare make's
  printed text, not what the shell then runs.
"""

from __future__ import annotations

import ast
import fnmatch
import importlib.util
import os
import posixpath
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.test_compose_ports import _load_compose_text
from tests.unit.test_dockerignore import _builds, _tracked_files, copy_sources
from tests.unit.test_image_pins import REPO_ROOT, compose_files
from tests.unit.test_pg_live_gate_wiring import MAKEFILE_PATH, recipe_commands

CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ACTION = REPO_ROOT / ".github" / "actions" / "change-scope" / "action.yml"
SCRIPT = REPO_ROOT / "scripts" / "change_scope.py"
SCRIPT_PATH = "scripts/change_scope.py"

FAST_PATH_JOBS = ("backend", "frontend", "integration", "nos-dialect")
SCOPE_USES = "./.github/actions/change-scope"
FULL_RUN = "steps.scope.outputs.mode != 'docs-only'"
DOCS_ONLY_RUN = "steps.scope.outputs.mode == 'docs-only'"

# Steps that run in both modes, keyed by step name (or by the action of an unnamed
# step, without its ref), each with why it is light and needed in docs-only mode.
LIGHT_STEPS: dict[str, dict[str, str]] = {
    "backend": {
        "actions/setup-python": "seconds; the Python make test-root runs on",
        "Install uv": "seconds; make test-root runs through uv",
        "Cache uv": "seconds; keeps the uv sync below a cache restore",
        "Install dependencies": "uv sync: the guards import yaml, pytest plugins, herd_common",
    },
    "frontend": {},
    "integration": {},
    "nos-dialect": {},
}

# Steps that run only in docs-only mode, with what they run.
DOCS_ONLY_STEPS: dict[str, dict[str, str]] = {
    "backend": {"Repo-root guards (docs-only mode)": "make test-root"},
    "frontend": {},
    "integration": {},
    "nos-dialect": {},
}

# Literals the reader scan matches that read no document: (file, literal) to why.
READER_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("infra/ai-mock/ai_mock.py", "docs"): "the key of the scripted docs conversation",
    ("services/ai-orchestrator/tests/test_extractor.py", "README.md"): (
        "an in-memory upload's file name"
    ),
    ("services/ai-orchestrator/tests/test_extractor_branches.py", "repo/README.md"): (
        "a member name inside an in-memory archive"
    ),
    ("services/common/tests/test_logging.py", "process"): "a log record attribute name",
    # The changelog fragment script reads the fragments and writes CHANGELOG.md, but
    # CI runs it only from tests/unit/test_changelog_fragments.py, which docs-only
    # mode runs too; no heavy step and no image runs it.
    ("scripts/changelog_fragments.py", "changelog.d"): (
        "the fragment directory; the script's only CI caller is tests/unit/"
    ),
    ("scripts/changelog_fragments.py", "CHANGELOG.md"): (
        "the file the release step writes; the script's only CI caller is tests/unit/"
    ),
    ("scripts/changelog_fragments.py", "README.md"): (
        "the fragment directory's own note, skipped; the script's only CI caller is tests/unit/"
    ),
}


def _classifier():
    spec = importlib.util.spec_from_file_location("change_scope_for_wiring", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLASSIFIER = _classifier()


# --- Conditions -----------------------------------------------------------------------


def split_top_level(expression: str) -> tuple[list[str], bool]:
    """(the `&&` conjuncts, whether a top-level `||` occurs) of an `if:` expression,
    outside parentheses and single-quoted strings, with a `${{ }}` wrapper removed."""
    text = expression.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    parts, depth, quoted, start, has_or = [], 0, False, 0, False
    i = 0
    while i < len(text):
        c = text[i]
        if c == "'":
            quoted = not quoted
        elif not quoted and c == "(":
            depth += 1
        elif not quoted and c == ")":
            depth -= 1
        elif not quoted and depth == 0 and text.startswith(("&&", "||"), i):
            has_or = has_or or text.startswith("||", i)
            parts.append(text[start:i])
            start = i + 2
            i += 2
            continue
        i += 1
    parts.append(text[start:])
    return [" ".join(p.split()) for p in parts], has_or


def has_conjunct(expression: object, conjunct: str) -> bool:
    if expression is None:
        return False
    parts, has_or = split_top_level(str(expression))
    return not has_or and conjunct in parts


def _key(step: dict) -> str:
    if step.get("name"):
        return str(step["name"])
    return str(step.get("uses", "")).split("@", 1)[0]


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    value = workflow.get("on", workflow.get(True))
    return value if isinstance(value, dict) else {}


def workflow_problems(workflow: dict) -> list[str]:
    problems = []
    triggers = _triggers(workflow)
    for event in ("push", "pull_request"):
        if event not in triggers:
            problems.append(f"ci.yml has no {event} trigger")
    for event, spec in triggers.items():
        if isinstance(spec, dict) and ({"paths", "paths-ignore"} & set(spec)):
            problems.append(f"ci.yml's {event} trigger filters by path")
    jobs = workflow.get("jobs") or {}
    for job_name in FAST_PATH_JOBS:
        job = jobs.get(job_name)
        if job is None:
            problems.append(f"ci.yml has no job {job_name}")
            continue
        problems.extend(job_problems(job_name, job))
    return problems


def job_problems(job_name: str, job: dict) -> list[str]:
    problems = []
    if "if" in job:
        problems.append(f"{job_name} has a job-level if:")
    steps = job.get("steps") or []
    if len(steps) < 2:
        return problems + [f"{job_name} has fewer than two steps"]
    checkout, scope = steps[0], steps[1]
    if not str(checkout.get("uses", "")).startswith("actions/checkout@"):
        problems.append(f"{job_name}'s first step is not actions/checkout")
    elif (checkout.get("with") or {}).get("fetch-depth") != 2 or "if" in checkout:
        problems.append(f"{job_name}'s checkout is not unconditional with fetch-depth: 2")
    if (
        scope.get("uses") != SCOPE_USES
        or scope.get("id") != "scope"
        or any(k in scope for k in ("if", "with", "continue-on-error"))
    ):
        problems.append(f"{job_name}'s second step is not the plain change-scope step")
    if sum(1 for s in steps if s.get("id") == "scope") != 1:
        problems.append(f"{job_name} has more than one step with id scope")
    light, docs_only = LIGHT_STEPS[job_name], DOCS_ONLY_STEPS[job_name]
    seen = set()
    for step in steps[2:]:
        key = _key(step)
        seen.add(key)
        condition = step.get("if")
        if key in light:
            if condition is not None:
                problems.append(f"{job_name} light step {key!r} has a condition")
        elif key in docs_only:
            if not has_conjunct(condition, DOCS_ONLY_RUN):
                problems.append(f"{job_name} docs-only step {key!r} lacks {DOCS_ONLY_RUN}")
        elif condition is not None and "".join(str(condition).split()) == "failure()":
            continue
        elif not has_conjunct(condition, FULL_RUN):
            problems.append(f"{job_name} step {key!r} runs in docs-only mode")
    for key in sorted((set(light) | set(docs_only)) - seen):
        problems.append(f"{job_name} has no step {key!r} (stale table entry)")
    return problems


# --- The composite action -----------------------------------------------------------

ACTION_ENV = {
    "SCOPE_EVENT": "${{ github.event_name }}",
    "SCOPE_PR_HEAD": "${{ github.event.pull_request.head.sha }}",
    "SCOPE_JOB": "${{ github.job }}",
}
BASE_COPY = f'git show "${{base}}:{SCRIPT_PATH}"'
INTERPRETER = 'python3 -I "$work/change_scope.py"'


def action_problems(action: dict) -> list[str]:
    problems = []
    runs = action.get("runs") or {}
    steps = runs.get("steps") or []
    if runs.get("using") != "composite" or len(steps) != 1:
        return ["the change-scope action is not a one-step composite action"]
    step = steps[0]
    if step.get("id") != "classify" or step.get("shell") != "bash":
        problems.append("the action's step is not the bash step `classify`")
    output = ((action.get("outputs") or {}).get("mode") or {}).get("value")
    if output != "${{ steps.classify.outputs.mode }}":
        problems.append("the action's mode output is not the classify step's")
    if (step.get("env") or {}) != ACTION_ENV:
        problems.append(f"the action's environment is {step.get('env')!r}")
    script = str(step.get("run") or "")
    if script.count(SCRIPT_PATH) != script.count(BASE_COPY) or BASE_COPY not in script:
        problems.append("the action names the classifier other than as the base commit's copy")
    calls = [line.strip() for line in script.splitlines() if "python" in line]
    if len(calls) != 1 or INTERPRETER not in calls[0]:
        problems.append(f"the action's interpreter calls are {calls}")
    lines = [line.strip() for line in script.splitlines()]
    full = [i for i, line in enumerate(lines) if line == "mode=full"]
    docs = [i for i, line in enumerate(lines) if "mode=docs-only" in line]
    if (
        len(docs) != 1
        or not lines[docs[0]].startswith('"docs-only: "*)')
        or not full
        or full[0] > docs[0]
    ):
        problems.append("mode=docs-only is not set only in the docs-only case arm after mode=full")
    return problems


# --- The allowlist against the tree ---------------------------------------------------


def _documents(tracked: list[str]) -> list[str]:
    return [p for p in tracked if CLASSIFIER.is_document(p)]


def copied_files(context_rel: str, sources: list[tuple[int, str]], tracked: list[str]) -> set[str]:
    """Tracked files (repository-relative) under the COPY sources of one build."""
    prefix = "" if context_rel in ("", ".") else context_rel.rstrip("/") + "/"
    in_context = [p[len(prefix) :] for p in tracked if p.startswith(prefix)]
    copied = set()
    for _, source in sources:
        clean = posixpath.normpath(source.lstrip("/"))
        if clean == ".":
            selected = in_context
        elif any(ch in clean for ch in "*?["):
            selected = [
                p
                for p in in_context
                if fnmatch.fnmatchcase(p, clean) or fnmatch.fnmatchcase(p.split("/")[0], clean)
            ]
        else:
            selected = [p for p in in_context if p == clean or p.startswith(clean + "/")]
        copied.update(prefix + p for p in selected)
    return copied


def image_documents(tracked: list[str]) -> list[str]:
    documents = set(_documents(tracked))
    found = set()
    for context, dockerfile in _builds():
        context_rel = str(context.relative_to(REPO_ROOT)) if context != REPO_ROOT else ""
        found |= (
            copied_files(context_rel, copy_sources(dockerfile.read_text()), tracked) & documents
        )
    return sorted(found)


def compose_mount_sources(text: str) -> list[str]:
    """The relative host source (`./...`, `../...`) of every volume a compose file's
    services declare, short or long form. Compose's merge tags (`ports: !override`
    in docker-compose.stack.yml, a `volumes: !override [...]` list) read as their
    plain values; plain safe_load raises on them."""
    sources = []
    for spec in (_load_compose_text(text).get("services") or {}).values():
        for volume in (spec or {}).get("volumes") or []:
            source = volume.get("source") if isinstance(volume, dict) else volume.split(":")[0]
            if isinstance(source, str) and source.startswith("."):
                sources.append(source)
    return sources


def mounted_documents(tracked: list[str]) -> list[str]:
    documents = _documents(tracked)
    found = set()
    for compose in compose_files():
        for source in compose_mount_sources(compose.read_text()):
            resolved = (compose.parent / source).resolve()
            try:
                rel = str(resolved.relative_to(REPO_ROOT))
            except ValueError:
                continue
            rel = "" if rel == "." else rel
            found.update(d for d in documents if not rel or d == rel or d.startswith(rel + "/"))
    return sorted(found)


SYMLINK_MODE = "120000"
MAX_LINK_HOPS = 40


def tracked_symlinks(root: Path = REPO_ROOT) -> dict[str, str]:
    """Each tracked symlink (index mode 120000, from `git ls-files -s -z`, the way
    `_tracked_files` lists the tree: no skip) mapped to its target, the blob's text."""
    listed = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=root, capture_output=True, check=True
    ).stdout.decode()
    links = {}
    for entry in filter(None, listed.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, blob, _stage = meta.split()
        if mode == SYMLINK_MODE:
            links[path] = subprocess.run(
                ["git", "cat-file", "blob", blob], cwd=root, capture_output=True, check=True
            ).stdout.decode()
    return links


def resolve_link(path: str, links: dict[str, str]) -> str | None:
    """The repository-relative path the symlink `path` reaches ("." for the root),
    resolved component by component against its own directory the way the
    filesystem does, following any other tracked symlink on the way; None for an
    absolute target, a walk that leaves the repository, or more than MAX_LINK_HOPS
    links."""
    current = path.split("/")[:-1]
    pending = links[path].split("/")
    if links[path].startswith("/"):
        return None
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return None
            current.pop()
            continue
        current.append(part)
        joined = "/".join(current)
        if joined in links:
            hops += 1
            if hops > MAX_LINK_HOPS or links[joined].startswith("/"):
                return None
            current.pop()
            pending = links[joined].split("/") + pending
    return "/".join(current) or "."


def symlink_problems(links: dict[str, str]) -> list[str]:
    """A tracked symlink must not reach an allowlisted document, an allowlisted
    directory, or an ancestor of one (the repository root, `docs`): code that reads
    through it would read documents that docs-only mode lets change unchecked."""
    directories = set(CLASSIFIER.DOC_DIRECTORIES)
    problems = []
    for path, target in sorted(links.items()):
        resolved = resolve_link(path, links)
        if resolved is None:
            problems.append(f"{path} links to {target!r}, which does not resolve in the repository")
        elif CLASSIFIER.is_document(resolved):
            problems.append(f"{path} links to {target!r}, the allowlisted document {resolved}")
        elif any(
            resolved == "." or d == resolved or d.startswith(resolved + "/") for d in directories
        ):
            problems.append(
                f"{path} links to {target!r}, {resolved}, an allowlisted directory or its ancestor"
            )
    return problems


def names_a_document(literal: str, file_names: set[str]) -> bool:
    text = literal.strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text:
        return False
    if text.rsplit("/", 1)[-1] in file_names:
        return True
    directories = [d for d in CLASSIFIER.DOC_DIRECTORIES if d]
    return any(text == d or text.endswith("/" + d) for d in directories)


def _docstring_ids(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def _chain(node: ast.AST) -> list[str]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _chain(node.left) + _chain(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    return []


def python_literals(source: str) -> list[str]:
    """The non-docstring string constants of a module, a `/` chain joined as one."""
    tree = ast.parse(source)
    docstrings = _docstring_ids(tree)
    inner = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            inner.update((id(node.left), id(node.right)))
    found = []
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _chain(node)
            if parts:
                found.append("/".join(parts))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                found.append(node.value)
    return found


_SCRIPT_LITERAL = re.compile(r"""(["'`])((?:(?!\1)[^\\\n])*)\1""")


def script_literals(source: str) -> list[str]:
    return [m.group(2) for line in source.splitlines() for m in _SCRIPT_LITERAL.finditer(line)]


def reader_problems(tracked: list[str], read=lambda p: (REPO_ROOT / p).read_text()) -> list[str]:
    documents = _documents(tracked)
    file_names = {d.rsplit("/", 1)[-1] for d in documents}
    problems = []
    for path in tracked:
        if path.endswith(".py") and not path.startswith("tests/unit/") and path != SCRIPT_PATH:
            literals = python_literals(read(path))
        elif path.startswith("frontend/") and re.search(r"\.(ts|tsx|js|mjs|cjs)$", path):
            literals = script_literals(read(path))
        else:
            continue
        for literal in literals:
            if names_a_document(literal, file_names) and (path, literal) not in READER_EXEMPTIONS:
                problems.append(f"{path} names {literal!r}")
    return problems


def text_problems(makefile: str, workflow: dict, documents: list[str]) -> list[str]:
    problems = []
    for number, line in enumerate(makefile.splitlines(), 1):
        if line.strip().startswith("#"):
            continue
        problems.extend(f"Makefile line {number} names {d}" for d in documents if d in line)
    for job_name in FAST_PATH_JOBS:
        for step in (workflow.get("jobs") or {}).get(job_name, {}).get("steps") or []:
            if has_conjunct(step.get("if"), FULL_RUN):
                run = str(step.get("run") or "")
                problems.extend(
                    f"ci.yml {job_name} step {_key(step)!r} names {d}"
                    for d in documents
                    if d in run
                )
    return problems


# --- The real tree --------------------------------------------------------------------


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text())


def test_every_heavy_step_of_the_four_jobs_carries_the_full_run_condition():
    assert workflow_problems(_workflow()) == []


def test_the_docs_only_step_runs_the_guards_coverage_parallel_runs():
    steps = _workflow()["jobs"]["backend"]["steps"]
    runs = [
        str(s.get("run", "")).strip() for s in steps if s.get("name") in DOCS_ONLY_STEPS["backend"]
    ]
    assert runs == ["make test-root"], runs
    prerequisites = re.search(r"^coverage-parallel:([^#\n]*)", MAKEFILE_PATH.read_text(), re.M)
    assert prerequisites is not None and "test-root" in prerequisites.group(1).split()
    # What `make test-root` runs, in CI's environment and a developer's, is pinned by
    # test_every_suite_target_runs_its_own_command_with_nothing_in_front below.


# The release gate's per-suite bound (Makefile SUITE_BOUND, set only by the gate's
# `_gate-backend-coverage` sub-make) stands in front of the command of every suite
# target. Outside the gate it must expand to nothing, so each suite runs the command it
# ran before the bound existed, byte for byte. These pins read what make itself prints
# under `-n`. The environment make gets is controlled: every variable the Makefile
# expands (`$(NAME)` or `${NAME}` anywhere in it, so COV_XML, COV_HTML, SUITE_SECONDS,
# and GATE_SUITE_SECONDS among them) and every variable a parent make passes on is
# removed from the test's own environment, which is not the same in CI (where this
# suite runs under `make ... coverage-parallel COV_XML=1`, which exports COV_XML=1 to
# it, and under the gate, which exports COV_HTML=0 and SUITE_SECONDS) as on a
# developer's machine. Then each environment below is added, and each run names
# COV_XML and COV_HTML on make's command line, the two variables that legitimately
# change the coverage commands.
SUITE_BOUND_LINE = (
    "SUITE_BOUND = $(if $(filter command line,$(origin SUITE_SECONDS)),$(if $(SUITE_SECONDS),"
    "exec python3 -I $(CURDIR)/scripts/run_bounded.py --seconds $(SUITE_SECONDS) --name $@ -- ))"
)
_PARENT_MAKE = {"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "MAKEFILES", "MAKEOVERRIDES"}
# What a suite's process gets in each place: nothing of make's; CI's runner (the job
# sets no `env:`; COV_XML=1 comes from its make command line); and a suite of the gate's
# own phase (COV_HTML=0 and SUITE_SECONDS from the phase's sub-make, which make exports
# to its recipes). Each exported value, a SUITE_SECONDS above all, must change nothing.
ENVIRONMENTS = {
    "developer": {},
    "CI": {"CI": "true", "GITHUB_ACTIONS": "true", "COV_XML": "1"},
    "gate suite": {"COV_HTML": "0", "SUITE_SECONDS": "1800", "GATE_SUITE_SECONDS": "1800"},
}
WITHOUT_XML = ("COV_XML=", "COV_HTML=1")
WITH_XML = ("COV_XML=1", "COV_HTML=1")


def make_variable_names(makefile: str) -> set[str]:
    """Every name the Makefile expands as `$(NAME)` or `${NAME}` (a shell's `$${NAME}`
    in a recipe is not make's)."""
    return set(re.findall(r"(?<!\$)\$[({]([A-Za-z_][A-Za-z0-9_]*)[)}]", makefile))


def make_dry_run(*args: str, extra: dict[str, str]) -> str:
    """What `make -n ARGS` prints from the repository root, with every variable the
    Makefile expands and every variable of a parent make removed from the environment
    and `extra` added."""
    scrubbed = make_variable_names(MAKEFILE_PATH.read_text()) | _PARENT_MAKE
    env = {k: v for k, v in os.environ.items() if k not in scrubbed}
    env.update(extra)
    done = subprocess.run(
        ["make", "--no-print-directory", "-C", str(REPO_ROOT), "-n", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def suite_commands(makefile: str, cov_xml: bool) -> list[str]:
    """The command of each suite `coverage-parallel` runs, in its order, as make prints
    it under `-n` (a continued line keeps its backslash and newline and one tab): the
    commands the targets ran before the bound existed. The services come from the
    Makefile's SERVICES, read the way tests/unit/test_gate_summary.py reads them."""
    services = re.search(r"^SERVICES := (.+)$", makefile, re.M)[1].split()
    root = os.path.realpath(REPO_ROOT)

    def report(name: str) -> str:
        return f"--cov-report=xml:{root}/coverage-{name}.xml" if cov_xml else "--cov-report=html"

    commands = ["uv run pytest tests/unit/ -v"]
    for directory, package, name in (
        ("infra/restarter", "restarter", "restarter"),
        ("infra/ai-mock", "ai_mock", "ai-mock"),
    ):
        commands.append(
            f"cd {directory} && uv run pytest tests/ -v --cov={package} --cov-report=term "
            f"\\\n\t{report(name)}"
        )
    for service in services:
        package = "herd_common" if service == "common" else "app"
        commands.append(
            f"cd services/{service} && uv run pytest tests/ -v \\\n\t--cov={package} "
            f"--cov-report=term \\\n\t{report(service)}"
        )
    return commands


def suite_bound_definitions(makefile: str) -> list[str]:
    """Every line outside a comment that names SUITE_BOUND other than as a `$(...)` or
    `${...}` reference: a plain, `override`, `export`, target-specific, or
    pattern-specific assignment, a `define` or `undefine`, or an `$(eval ...)`."""
    found = []
    for line in makefile.splitlines():
        if line.lstrip().startswith("#"):
            continue
        rest = re.sub(r"\$[({]SUITE_BOUND[)}]", "", line)
        if re.search(r"\bSUITE_BOUND\b", rest):
            found.append(line)
    return found


@pytest.mark.parametrize("where", list(ENVIRONMENTS))
def test_every_suite_target_runs_its_own_command_with_nothing_in_front(where):
    # The docs-only step's `make test-root`, CI's `coverage-parallel` (with and without
    # COV_XML=1), and the first suites of `make test` and `make coverage`: each command
    # is exactly the one the target ran before the gate's bound existed. A Makefile edit
    # that puts anything in front of a suite outside the gate (an else branch of the
    # bound, a second or target-specific definition, a condition on CI's environment)
    # changes what make prints here.
    extra = ENVIRONMENTS[where]
    makefile = MAKEFILE_PATH.read_text()
    # The recipes' own variables are among those the environment loses.
    assert {"COV_XML", "COV_HTML", "SUITE_SECONDS", "CURDIR"} <= make_variable_names(makefile)
    html, xml = suite_commands(makefile, False), suite_commands(makefile, True)
    printed = make_dry_run("test-root", *WITHOUT_XML, extra=extra)
    assert printed == "uv run pytest tests/unit/ -v\n"
    printed = make_dry_run("coverage-parallel", *WITHOUT_XML, extra=extra)
    assert printed == "\n".join(html) + "\n"
    printed = make_dry_run("coverage-parallel", *WITH_XML, extra=extra)
    assert printed == "\n".join(xml) + "\n"
    printed = make_dry_run("coverage", *WITHOUT_XML, extra=extra)
    assert printed.startswith("\n".join(html[:3]) + "\n"), printed
    assert "run_bounded" not in printed
    printed = make_dry_run("test", *WITHOUT_XML, extra=extra)
    assert printed.startswith(html[0] + "\n"), printed
    assert "run_bounded" not in printed


def test_suite_bound_has_one_definition_and_no_workflow_sets_suite_seconds():
    # The text behind the pin above: one definition, which reads SUITE_SECONDS only from
    # make's command line (an exported one is ignored) and adds nothing when it is
    # empty; and no workflow or action under .github/ names SUITE_SECONDS at all (an
    # `env:` entry, a `MAKEFLAGS`, a command-line `SUITE_SECONDS=`), so no CI step
    # bounds a suite.
    assert suite_bound_definitions(MAKEFILE_PATH.read_text()) == [SUITE_BOUND_LINE]
    named = [
        str(path.relative_to(REPO_ROOT))
        for path in sorted((REPO_ROOT / ".github").rglob("*"))
        if path.is_file() and "SUITE_SECONDS" in path.read_text(errors="replace")
    ]
    assert named == [], named


@pytest.mark.parametrize(
    "line",
    [
        "SUITE_BOUND := exit 0;",
        "override SUITE_BOUND = exit 0;",
        "export SUITE_BOUND",
        "test-root: SUITE_BOUND = exit 0;",
        "coverage-%: SUITE_BOUND += exit 0;",
        "define SUITE_BOUND",
        "undefine SUITE_BOUND",
        "\t$(eval SUITE_BOUND = exit 0;)",
        "SUITE_BOUND=exit 0;",
    ],
)
def test_the_definition_scan_sees_every_way_to_set_suite_bound(line):
    assert suite_bound_definitions(
        f"# SUITE_BOUND = a comment\n\tcd x && $(SUITE_BOUND)uv\n{line}\n"
    ) == [line]


def test_the_change_scope_action_runs_the_base_commits_classifier():
    assert action_problems(yaml.safe_load(ACTION.read_text())) == []


def test_the_make_target_runs_the_classifier_on_the_diff_from_base():
    # The call sits in the `else` arm of the clean-tree check; what the recipe does
    # is proven by running it (tests/unit/test_change_scope.py, real make).
    commands = [c.words for c in recipe_commands(MAKEFILE_PATH.read_text(), "change-scope")]
    assert ("else", "python3", "-I", SCRIPT_PATH, "--base", "${BASE}") in commands, commands
    assert ("git", "status", "--porcelain") in commands, commands
    assert re.search(r"^change-scope:.*## ", MAKEFILE_PATH.read_text(), re.M)


def test_no_allowlist_entry_is_stale():
    tracked = _tracked_files()
    documents = _documents(tracked)
    for directory in CLASSIFIER.DOC_DIRECTORIES:
        assert any(d.rpartition("/")[0] == directory for d in documents), directory
    for path in CLASSIFIER.NOT_DOCUMENTS:
        directory, _, name = path.rpartition("/")
        assert path in tracked, path
        assert directory in CLASSIFIER.DOC_DIRECTORIES and CLASSIFIER.DOC_NAME.fullmatch(name)


def test_no_manual_file_is_a_document():
    assert [
        p for p in _tracked_files() if p.startswith("docs/manual/") and CLASSIFIER.is_document(p)
    ] == []


def test_no_document_is_copied_into_an_image():
    assert image_documents(_tracked_files()) == []


def test_no_document_is_mounted_into_a_service():
    assert mounted_documents(_tracked_files()) == []


def test_a_merge_tagged_volume_list_is_still_read():
    """A `volumes: !override` (or `!reset`) list in an overlay mounts what it lists;
    the scan reads it, short and long form, beside an untagged list."""
    text = (
        "services:\n"
        "  a:\n    volumes: !override\n      - ./docs:/docs:ro\n"
        "  b:\n    volumes: !reset\n      - {type: bind, source: ./README.md, target: /r}\n"
        "  c:\n    volumes:\n      - ../x:/x\n      - named:/data\n"
        "  d: !override\n    volumes: [./process:/p]\n"
    )
    assert compose_mount_sources(text) == ["./docs", "./README.md", "../x", "./process"]


def test_no_skipped_code_names_a_document():
    assert reader_problems(_tracked_files()) == []


def test_no_tracked_symlink_reaches_a_document_or_its_directory():
    assert symlink_problems(tracked_symlinks()) == []


def test_no_skipped_recipe_or_step_names_a_document():
    documents = _documents(_tracked_files())
    assert text_problems(MAKEFILE_PATH.read_text(), _workflow(), documents) == []


def test_every_reader_exemption_still_matches():
    tracked = set(_tracked_files())
    names = {d.rsplit("/", 1)[-1] for d in _documents(sorted(tracked))}
    for (path, literal), _reason in READER_EXEMPTIONS.items():
        assert path in tracked, path
        text = (REPO_ROOT / path).read_text()
        literals = python_literals(text) if path.endswith(".py") else script_literals(text)
        assert literal in literals and names_a_document(literal, names), (path, literal)


# --- Detector tests: the scans on synthetic input --------------------------------------

_STEP_FULL = {"name": "Heavy", "if": FULL_RUN, "run": "make heavy"}


def _job(*steps: dict, name: str = "frontend") -> dict:
    return {
        "steps": [
            {"uses": "actions/checkout@abc", "with": {"fetch-depth": 2}},
            {"name": "Change scope", "id": "scope", "uses": SCOPE_USES},
            *steps,
        ]
    }


def _ci(job: dict | None = None, job_name: str = "frontend", on=None) -> dict:
    jobs = {name: _job(_STEP_FULL) for name in FAST_PATH_JOBS}
    jobs["backend"] = _job(
        *({"name": k, "run": "x"} for k in LIGHT_STEPS["backend"] if not k.startswith("actions/")),
        {"uses": "actions/setup-python@abc"},
        {"name": "Repo-root guards (docs-only mode)", "if": DOCS_ONLY_RUN, "run": "make test-root"},
        _STEP_FULL,
    )
    if job is not None:
        jobs[job_name] = job
    return {True: on or {"push": {"branches": ["main"]}, "pull_request": {}}, "jobs": jobs}


def test_workflow_scan_accepts_the_sound_workflow():
    assert workflow_problems(_ci()) == []


@pytest.mark.parametrize(
    "condition",
    [
        FULL_RUN,
        f"${{{{ {FULL_RUN} }}}}",
        f"always() && {FULL_RUN}",
        f"${{{{ !cancelled() && {FULL_RUN} && steps.x.outcome == 'success' }}}}",
        f"(github.event_name == 'push' || always()) && {FULL_RUN}",
        "failure()",
        " failure( ) ",
    ],
    ids=[
        "bare",
        "wrapped",
        "always",
        "smoke-gate",
        "or-inside-parens",
        "failure",
        "failure-spaced",
    ],
)
def test_workflow_scan_accepts_a_conditioned_step(condition):
    assert workflow_problems(_ci(_job({"name": "s", "if": condition, "run": "x"}))) == []


@pytest.mark.parametrize(
    "condition",
    [
        None,
        "always()",
        "success()",
        f"{FULL_RUN} || always()",
        f"always() || {FULL_RUN}",
        "steps.scope.outputs.mode != 'full'",
        "steps.scope.outputs.mode == 'full'",
        "failure() || success()",
        DOCS_ONLY_RUN,
        f"'{FULL_RUN}'",
        f"!({FULL_RUN})",
    ],
    ids=[
        "none",
        "always",
        "success",
        "or-after",
        "or-before",
        "wrong-value",
        "equals-full",
        "failure-or",
        "docs-only",
        "quoted",
        "negated",
    ],
)
def test_workflow_scan_refuses_a_heavy_step_that_runs_in_docs_only_mode(condition):
    step = {"name": "s", "run": "x"}
    if condition is not None:
        step["if"] = condition
    assert workflow_problems(_ci(_job(step))) == ["frontend step 's' runs in docs-only mode"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda j: j.update({"if": "always()"}), "frontend has a job-level if:"),
        (lambda j: j["steps"][0]["with"].update({"fetch-depth": 1}), "checkout is not"),
        (lambda j: j["steps"][0].pop("with"), "checkout is not"),
        (lambda j: j["steps"][0].update({"if": "true"}), "checkout is not"),
        (lambda j: j["steps"].pop(0), "first step is not actions/checkout"),
        (lambda j: j["steps"][1].update({"id": "other"}), "plain change-scope step"),
        (lambda j: j["steps"][1].update({"if": "true"}), "plain change-scope step"),
        (lambda j: j["steps"][1].update({"continue-on-error": True}), "plain change-scope step"),
        (lambda j: j["steps"][1].update({"uses": "./elsewhere"}), "plain change-scope step"),
        (lambda j: j["steps"][2].update({"id": "scope"}), "more than one step with id scope"),
    ],
    ids=[
        "job-if",
        "shallow",
        "no-depth",
        "checkout-if",
        "no-checkout",
        "scope-id",
        "scope-if",
        "scope-continue",
        "scope-elsewhere",
        "two-scopes",
    ],
)
def test_workflow_scan_refuses_a_broken_job(mutate, expected):
    job = _job(dict(_STEP_FULL))
    mutate(job)
    problems = workflow_problems(_ci(job))
    assert any(expected in p for p in problems), problems


def test_workflow_scan_refuses_a_path_filter_and_a_missing_trigger_or_job():
    filtered = {"push": {"branches": ["main"], "paths-ignore": ["**.md"]}, "pull_request": {}}
    assert workflow_problems(_ci(on=filtered)) == ["ci.yml's push trigger filters by path"]
    assert workflow_problems(_ci(on={"push": {}})) == ["ci.yml has no pull_request trigger"]
    workflow = _ci()
    del workflow["jobs"]["nos-dialect"]
    assert workflow_problems(workflow) == ["ci.yml has no job nos-dialect"]


def test_workflow_scan_refuses_a_conditioned_light_step_and_a_stale_entry():
    workflow = _ci()
    steps = workflow["jobs"]["backend"]["steps"]
    install = next(s for s in steps if s.get("name") == "Install dependencies")
    install["if"] = FULL_RUN
    assert workflow_problems(workflow) == [
        "backend light step 'Install dependencies' has a condition"
    ]
    steps.remove(install)
    assert workflow_problems(workflow) == [
        "backend has no step 'Install dependencies' (stale table entry)"
    ]


def test_workflow_scan_refuses_a_docs_only_step_without_its_condition():
    workflow = _ci()
    step = next(
        s for s in workflow["jobs"]["backend"]["steps"] if s.get("name", "").startswith("Repo")
    )
    step["if"] = f"{DOCS_ONLY_RUN} || always()"
    assert workflow_problems(workflow) == [
        f"backend docs-only step 'Repo-root guards (docs-only mode)' lacks {DOCS_ONLY_RUN}"
    ]


def _action() -> dict:
    return yaml.safe_load(ACTION.read_text())


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (BASE_COPY, f'cp {SCRIPT_PATH} "$work/change_scope.py" #'),
        (INTERPRETER, f'python3 -I {SCRIPT_PATH} < "$work/diff" #'),
        (INTERPRETER, 'python3 "$work/change_scope.py"'),
        ("mode=full\n", "mode=docs-only\n"),
        ('"docs-only: "*) mode=docs-only', '"full: "*) mode=docs-only'),
        ('reason="the change scope was not computed"', "reason=x; mode=docs-only"),
    ],
    ids=[
        "tree-copy",
        "tree-interpreter",
        "not-isolated",
        "starts-docs-only",
        "docs-only-in-full-arm",
        "second-docs-only",
    ],
)
def test_action_scan_refuses_a_classifier_from_the_tree_or_a_wrong_default(old, new):
    action = _action()
    run = action["runs"]["steps"][0]["run"]
    assert old in run, old
    action["runs"]["steps"][0]["run"] = run.replace(old, new, 1)
    assert action_problems(action)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda a: a["runs"]["steps"][0]["env"].update(
            {"SCOPE_PR_HEAD": "${{ github.event.pull_request.base.sha }}"}
        ),
        lambda a: a["runs"]["steps"][0]["env"].update(
            {"SCOPE_BEFORE": "${{ github.event.before }}"}
        ),
        lambda a: a["outputs"]["mode"].update({"value": "docs-only"}),
        lambda a: a["runs"]["steps"][0].update({"id": "other"}),
        lambda a: a["runs"]["steps"].append({"run": "true", "shell": "bash"}),
    ],
    ids=["head-is-base", "maps-before", "fixed-output", "step-id", "second-step"],
)
def test_action_scan_refuses_a_broken_action(mutate):
    action = _action()
    mutate(action)
    assert action_problems(action)


def test_action_scan_accepts_the_real_action():
    assert action_problems(_action()) == []


def test_copied_files_follow_the_copy_sources():
    tracked = ["README.md", "docs/a.md", "frontend/src/x.ts", "frontend/README.md", "uv.lock"]
    assert copied_files("", [(1, "docs/")], tracked) == {"docs/a.md"}
    assert copied_files("", [(1, ".")], tracked) == set(tracked)
    # fnmatch's `*` crosses `/`, so a glob counts more files as copied than Docker
    # would: the strict direction for this guard.
    assert copied_files("", [(1, "*.md")], tracked) == {
        "README.md",
        "docs/a.md",
        "frontend/README.md",
    }
    assert copied_files("frontend", [(1, ".")], tracked) == {
        "frontend/src/x.ts",
        "frontend/README.md",
    }


@pytest.mark.parametrize(
    ("literal", "named"),
    [
        ("docs/ENV_VARS.md", False),
        ("ARCHITECTURE.md", True),
        ("docs/ARCHITECTURE.md", True),
        ("../../docs/ARCHITECTURE.md", True),
        ("CHANGELOG.md", True),
        ("docs", True),
        ("./docs/", True),
        ("../../docs", True),
        ("docs/specs", True),
        ("process", True),
        ("changelog.d", True),
        ("../../changelog.d/", True),
        ("changelog.d/sub", False),
        ("docs/manual", False),
        ("../../../../docs/manual/assets/", False),
        ("README", False),
        ("documents", False),
        ("", False),
    ],
)
def test_names_a_document(literal, named):
    names = {"ARCHITECTURE.md", "CHANGELOG.md"}
    assert names_a_document(literal, names) is named


def test_reader_scan_finds_a_path_chain_a_constant_and_a_frontend_literal():
    tracked = ["docs/ROLES.md", "services/a/tests/t.py", "frontend/src/t.test.ts", "Makefile"]
    sources = {
        "services/a/tests/t.py": '"""docs/ROLES.md in a docstring is fine."""\n'
        'REPO = None\nX = REPO / "docs" / "ROLES.md"\nY = "README" + "docs/ROLES.md"\n',
        "frontend/src/t.test.ts": 'readFileSync(new URL("../../../docs/ROLES.md", HERE));\n',
    }
    problems = reader_problems(tracked, read=sources.__getitem__)
    assert problems == [
        "services/a/tests/t.py names 'docs/ROLES.md'",
        "services/a/tests/t.py names 'docs/ROLES.md'",
        "frontend/src/t.test.ts names '../../../docs/ROLES.md'",
    ], problems


def test_reader_scan_skips_tests_unit_and_the_classifier():
    tracked = ["docs/ROLES.md", "tests/unit/test_x.py", SCRIPT_PATH]
    sources = {"tests/unit/test_x.py": 'P = "docs/ROLES.md"\n', SCRIPT_PATH: 'P = "docs"\n'}
    assert reader_problems(tracked, read=sources.__getitem__) == []


def test_text_scan_finds_a_recipe_and_a_heavy_step_reading_a_document():
    makefile = "# docs/ROLES.md in a comment\nx:\n\tcat docs/ROLES.md\n"
    workflow = _ci(_job({"name": "s", "if": FULL_RUN, "run": "grep x CHANGELOG.md"}))
    assert text_problems(makefile, workflow, ["docs/ROLES.md", "CHANGELOG.md"]) == [
        "Makefile line 3 names docs/ROLES.md",
        "ci.yml frontend step 's' names CHANGELOG.md",
    ]


def test_the_mount_and_image_scans_see_the_real_manual_but_no_document():
    # The manual is copied and mounted; a document under docs/manual/ would be caught.
    tracked = _tracked_files()
    manual = [p for p in tracked if p.startswith("docs/manual/")]
    assert manual
    copied = set()
    for context, dockerfile in _builds():
        context_rel = str(context.relative_to(REPO_ROOT)) if context != REPO_ROOT else ""
        copied |= copied_files(context_rel, copy_sources(dockerfile.read_text()), tracked)
    assert set(manual) <= copied
    assert not (copied & set(_documents(tracked)))


@pytest.mark.parametrize(
    ("path", "target", "resolved"),
    [
        ("frontend/src/specs", "../../docs/specs", "docs/specs"),
        ("frontend/src/specs", "../../docs/specs/", "docs/specs"),
        ("frontend/src/docs", "../../docs", "docs"),
        ("frontend/src/root", "../..", "."),
        ("frontend/src/root", "../../.", "."),
        ("services/a/spec.md", "../../docs/specs/x.md", "docs/specs/x.md"),
        ("services/a/readme", "../../README.md", "README.md"),
        ("services/a/design", "../../docs/manual/../design", "docs/design"),
        ("services/a/process", "../../process", "process"),
    ],
    ids=[
        "docs-specs",
        "docs-specs-slash",
        "docs",
        "root",
        "root-dot",
        "a-spec",
        "root-readme",
        "through-dotdot",
        "process",
    ],
)
def test_symlink_scan_refuses_a_link_to_a_document_or_its_directory(path, target, resolved):
    problems = symlink_problems({path: target})
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{path} links to {target!r}, ")
    assert resolved in problems[0]


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("frontend/src/x.ts", "y.ts"),
        ("frontend/src/x.ts", "../lib/y.ts"),
        ("services/a/manual", "../../docs/manual"),
        ("services/a/img", "../../docs/img/logo.png"),
        ("services/a/env", "../../docs/ENV_VARS.md"),
        ("services/a/nested", "../../docs/specs/sub"),
        ("services/a/code", "../b"),
    ],
    ids=["sibling", "code-file", "manual", "not-markdown", "excluded-doc", "subdir", "code-dir"],
)
def test_symlink_scan_accepts_a_link_to_code_or_the_manual(path, target):
    assert symlink_problems({path: target}) == []


@pytest.mark.parametrize(
    "links",
    [
        {"services/a/abs": "/etc"},
        {"services/a/up": "../../.."},
        {"loop": "loop"},
        {"a": "b", "b": "a"},
    ],
    ids=["absolute", "leaves-the-repository", "self-loop", "two-loop"],
)
def test_symlink_scan_refuses_a_link_it_cannot_resolve_in_the_repository(links):
    problems = symlink_problems(links)
    assert problems and all("does not resolve in the repository" in p for p in problems)


def test_symlink_scan_follows_another_tracked_link_on_the_way():
    # `img` alone is harmless, but `img/..` is docs/ on a real filesystem, so the
    # second link reaches docs/specs; a lexical join would have said `specs`.
    links = {"img": "docs/img", "frontend/specs": "../img/../specs"}
    assert symlink_problems(links) == [
        "frontend/specs links to '../img/../specs', docs/specs, "
        "an allowlisted directory or its ancestor"
    ]
    links["chain"] = "frontend/specs"
    assert [p.split(" ")[0] for p in symlink_problems(links)] == ["chain", "frontend/specs"]


def test_tracked_symlinks_reads_the_index_mode_and_target(tmp_path):
    root = tmp_path / "repo"
    (root / "frontend").mkdir(parents=True)
    (root / "docs" / "specs").mkdir(parents=True)
    (root / "docs" / "specs" / "a.md").write_text("a\n")
    (root / "frontend" / "x.ts").write_text("x\n")
    (root / "frontend" / "specs").symlink_to("../docs/specs")
    (root / "frontend" / "y.ts").symlink_to("x.ts")
    env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(tmp_path)}
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)
    links = tracked_symlinks(root)
    assert links == {"frontend/specs": "../docs/specs", "frontend/y.ts": "x.ts"}
    assert symlink_problems(links) == [
        "frontend/specs links to '../docs/specs', docs/specs, "
        "an allowlisted directory or its ancestor"
    ]


def test_split_top_level_respects_parentheses_and_quotes():
    assert split_top_level("${{ a && (b || c) && 'x && y' }}") == (
        ["a", "(b || c)", "'x && y'"],
        False,
    )
    assert split_top_level("a || b") == (["a", "b"], True)


def test_the_tables_name_only_the_fast_path_jobs():
    assert set(LIGHT_STEPS) == set(DOCS_ONLY_STEPS) == set(FAST_PATH_JOBS)
    assert Path(SCRIPT).is_file()
