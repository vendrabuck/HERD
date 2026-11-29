"""One Node major across the frontend's image, CI, and type definitions (issue #1410).

The frontend builds in `node:22.x-alpine` (`frontend/Dockerfile`), CI installs Node
with `actions/setup-node`, and `frontend/package.json` names the Node major twice more:
`engines.node` and the `@types/node` range. If those disagree, CI tests a different
Node than the image builds with, or `tsc` type-checks against APIs the runtime does not
have (Node 26 types on a Node 22 runtime accept a call that fails only at run time).
This is the Node twin of `tests/unit/test_uv_pins.py`.

The source of truth is the build stage of `frontend/Dockerfile`: its one `FROM` of a
`node` image gives the major M. What is checked, as text, YAML, and JSON only:

- `frontend/Dockerfile` has exactly one `FROM` naming a `node` image (a `docker.io/`
  or `library/` prefix is dropped), and its tag reads as `MAJOR`, `MAJOR.MINOR`, or
  `MAJOR.MINOR.PATCH`, optionally followed by `-<suffix>` such as `-alpine`;
- every other tracked Dockerfile or compose file that names a `node` image names major
  M too (today there is none, so a new one is brought under the guard on arrival);
- every step under `.github/workflows/` that uses `actions/setup-node@` passes
  `with: node-version:` whose major is M. Read as a major: `22`, `"22"`, `22.x`,
  `22.23.4`, `v22`. A step with no `node-version`, one with `node-version-file`, a
  matrix expression, `lts/*`, a range, or an alias is a FAILURE, never a silent pass,
  and so is a tree with no `setup-node` step at all;
- `frontend/package.json` declares `@types/node` (in `dependencies` or
  `devDependencies`) as a range of M: `^22.20.7`, `~22.20`, `22.x`, or an exact
  `22.20.7`; any other form (`>=22`, `*`, `latest`, a union, a git URL) is a failure,
  and so is a package that does not declare it;
- `engines.node` is a floor of M: `>=22` or `>=22.22.2`. By decision it stays a floor
  and not an exact line, so an upper bound (`>=22 <23`) or any other form is a failure
  that asks for this guard to be read and updated deliberately.

Limits: the major is the only thing compared, never the minor or the patch, and
whether a version exists is not judged (`tests/unit/test_image_pins.py` and the
registries are). Prose that states the version (README.md, FRESH_SETUP.md, the
comments in ci.yml and dependabot.yml, docs/specs/DEVELOPMENT.md) is not read, and
neither is an `engines.node` floor stated in a dependency's own manifest. A Node
installed some other way (a curl script, a Makefile target, a composite action under
`.github/actions/`, a reusable workflow), a Node image named through a build argument
or an interpolated compose `image:`, and a workflow outside `.github/workflows/` are
not seen; the image scan refuses an interpolated reference it meets in a Dockerfile it
reads rather than guessing. `package-lock.json` is not read: `npm ci` itself refuses a
lock that disagrees with the range. Dependabot's ignores for a Node image major and an
`@types/node` major (`.github/dependabot.yml`) are not checked here; with them absent
the first PR that moves one place alone fails this guard, which is the intent.
"""

from __future__ import annotations

import json
import re

import yaml

from tests.unit.test_image_pins import (
    REPO_ROOT,
    _rel,
    compose_files,
    compose_references,
    dockerfile_references,
    dockerfiles,
    split_reference,
)

FRONTEND_DOCKERFILE = REPO_ROOT / "frontend" / "Dockerfile"
PACKAGE_JSON = REPO_ROOT / "frontend" / "package.json"
WORKFLOWS = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))

_PART = r"(?:\.(?:\d+|x|X|\*)){0,2}"
_IMAGE_TAG = re.compile(r"v?(\d+)(?:\.\d+){0,2}(?:-[A-Za-z0-9._-]+)?")
_NODE_VERSION = re.compile(rf"v?(\d+){_PART}")
_TYPES_RANGE = re.compile(rf"[\^~]?v?(\d+){_PART}")
_ENGINES_FLOOR = re.compile(rf">=\s*v?(\d+){_PART}")


def _major(pattern: re.Pattern[str], value: object) -> int | None:
    """The major a whole value reads as under `pattern`, None when it does not read."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    match = pattern.fullmatch(str(value).strip())
    return int(match.group(1)) if match else None


def image_major(ref: str) -> int | None:
    """Major of a node image reference's tag; None for latest, lts, or no tag."""
    _, tag, _ = split_reference(ref)
    return _major(_IMAGE_TAG, tag) if tag is not None else None


def is_node_image(ref: str) -> bool:
    name = split_reference(ref)[0]
    for prefix in ("docker.io/", "library/"):
        name = name.removeprefix(prefix)
    return name == "node"


def node_images(text: str) -> list[tuple[int, str]]:
    """(line, reference) of every node image a Dockerfile names (FROM or --from=)."""
    return [(line, ref) for line, ref in dockerfile_references(text) if is_node_image(ref)]


def setup_node_steps(workflow: dict) -> list[tuple[str, dict]]:
    """(job/step label, the step's `with` mapping) for every setup-node step."""
    found = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        for index, step in enumerate((job or {}).get("steps") or []):
            if str(step.get("uses", "")).startswith("actions/setup-node@"):
                found.append((f"{job_name} step {index}", step.get("with") or {}))
    return found


def dockerfile_problems(text: str) -> tuple[int | None, list[str]]:
    """(the runtime major or None, problems) for the frontend Dockerfile's node stage."""
    refs = node_images(text)
    if len(refs) != 1:
        return None, [f"frontend/Dockerfile names {len(refs)} node images, expected exactly 1"]
    line, ref = refs[0]
    major = image_major(ref)
    if major is None:
        return None, [
            f"frontend/Dockerfile:{line}: {ref!r} has no tag that reads as a Node "
            "MAJOR[.MINOR[.PATCH]][-suffix], so the runtime major is unknown"
        ]
    return major, []


def workflow_problems(workflows: dict[str, dict], major: int) -> list[str]:
    problems = []
    steps = 0
    for name, workflow in workflows.items():
        for label, with_ in setup_node_steps(workflow):
            steps += 1
            where = f"{name} {label}"
            if "node-version-file" in with_:
                problems.append(
                    f"{where}: setup-node reads node-version-file, which this guard cannot "
                    f"compare to the image's Node {major}; pass node-version instead"
                )
            elif "node-version" not in with_:
                problems.append(f"{where}: setup-node passes no node-version (image: Node {major})")
            else:
                value = with_["node-version"]
                got = _major(_NODE_VERSION, value)
                if got is None:
                    problems.append(
                        f"{where}: node-version {value!r} does not read as a Node major "
                        f"(use {major}, {major}.x, or an exact {major}.MINOR.PATCH)"
                    )
                elif got != major:
                    problems.append(
                        f"{where}: node-version {value!r} is Node {got}, image: {major}"
                    )
    if steps == 0:
        problems.append("no workflow step under .github/workflows uses actions/setup-node")
    return problems


def package_problems(package: dict, major: int) -> list[str]:
    problems = []
    declared = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    if "@types/node" not in declared:
        problems.append("frontend/package.json does not declare @types/node")
    else:
        spec = declared["@types/node"]
        got = _major(_TYPES_RANGE, spec)
        if got is None:
            problems.append(
                f"frontend/package.json: @types/node {spec!r} does not read as a range of one "
                f"major (use ^{major}.x.y, ~{major}.x, or an exact {major}.x.y)"
            )
        elif got != major:
            problems.append(
                f"frontend/package.json: @types/node {spec!r} is the Node {got} types, "
                f"image: {major}"
            )
    floor = (package.get("engines") or {}).get("node")
    if floor is None:
        problems.append("frontend/package.json declares no engines.node")
    else:
        got = _major(_ENGINES_FLOOR, floor)
        if got is None:
            problems.append(
                f"frontend/package.json: engines.node {floor!r} does not read as a floor "
                f"(expected >={major} or >={major}.MINOR.PATCH; it is a floor by decision)"
            )
        elif got != major:
            problems.append(
                f"frontend/package.json: engines.node {floor!r} has the floor Node {got}, "
                f"image: {major}"
            )
    return problems


def other_image_problems(
    docker_texts: dict[str, str], compose_texts: dict[str, str], major: int
) -> list[str]:
    """Node images outside frontend/Dockerfile must name the same major."""
    problems = []
    for name, text in docker_texts.items():
        for line, ref in node_images(text):
            got = image_major(ref)
            if got != major:
                problems.append(f"{name}:{line}: node image {ref!r} reads as {got}, image: {major}")
    for name, text in compose_texts.items():
        for service, ref in compose_references(text):
            if is_node_image(ref) and image_major(ref) != major:
                problems.append(
                    f"{name} service {service}: node image {ref!r} reads as "
                    f"{image_major(ref)}, image: {major}"
                )
    return problems


def node_major_problems(
    frontend_dockerfile: str,
    workflows: dict[str, dict],
    package: dict,
    other_dockerfiles: dict[str, str] | None = None,
    compose_texts: dict[str, str] | None = None,
) -> list[str]:
    major, problems = dockerfile_problems(frontend_dockerfile)
    if major is None:
        return problems
    problems += workflow_problems(workflows, major)
    problems += package_problems(package, major)
    problems += other_image_problems(other_dockerfiles or {}, compose_texts or {}, major)
    return problems


def test_every_place_that_names_the_node_major_agrees_with_the_image():
    workflows = {_rel(p): yaml.safe_load(p.read_text()) for p in WORKFLOWS}
    others = {
        _rel(p): p.read_text()
        for p in dockerfiles()
        if p.resolve() != FRONTEND_DOCKERFILE.resolve()
    }
    composes = {_rel(p): p.read_text() for p in compose_files()}
    problems = node_major_problems(
        FRONTEND_DOCKERFILE.read_text(),
        workflows,
        json.loads(PACKAGE_JSON.read_text()),
        others,
        composes,
    )
    assert not problems, "\n".join(problems)


def test_the_guard_sees_the_real_setup_node_step_and_the_real_runtime():
    major, problems = dockerfile_problems(FRONTEND_DOCKERFILE.read_text())
    assert problems == []
    assert major is not None
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    labels = [label for label, _ in setup_node_steps(ci)]
    assert labels == ["frontend step 1"]


_IMAGE = "node:22.23.5-alpine@sha256:" + "1" * 64


def _dockerfile(image=_IMAGE):
    return f"# Build stage\nFROM {image} AS build\nWORKDIR /app\n\nFROM nginx:1.30.7-alpine\n"


def _workflow(version="22", **extra):
    with_ = dict(extra)
    if version is not None:
        with_["node-version"] = version
    step = {"uses": "actions/setup-node@" + "a" * 40, "with": with_}
    return {"jobs": {"frontend": {"steps": [{"uses": "actions/checkout@x"}, step]}}}


def _package(types="^22.20.7", engines=">=22"):
    package = {"engines": {"node": engines, "npm": ">=11.11.0"}, "devDependencies": {}}
    if types is not None:
        package["devDependencies"]["@types/node"] = types
    return package


def _problems(dockerfile=None, workflow=None, package=None, **kwargs):
    return node_major_problems(
        dockerfile if dockerfile is not None else _dockerfile(),
        {"ci": workflow if workflow is not None else _workflow()},
        package if package is not None else _package(),
        **kwargs,
    )


def test_consistent_pins_pass():
    assert _problems() == []


def test_an_honest_bump_of_every_place_to_24_passes():
    assert (
        _problems(
            dockerfile=_dockerfile("node:24.1.0-alpine@sha256:" + "1" * 64),
            workflow=_workflow("24"),
            package=_package(types="^24.3.0", engines=">=24"),
        )
        == []
    )


def test_a_dockerfile_on_24_with_ci_on_22_fails_naming_both_majors():
    assert _problems(dockerfile=_dockerfile("node:24.1.0-alpine")) == [
        "ci frontend step 1: node-version '22' is Node 22, image: 24",
        "frontend/package.json: @types/node '^22.20.7' is the Node 22 types, image: 24",
        "frontend/package.json: engines.node '>=22' has the floor Node 22, image: 24",
    ]


def test_ci_alone_on_the_wrong_major_fails():
    assert _problems(workflow=_workflow("20")) == [
        "ci frontend step 1: node-version '20' is Node 20, image: 22"
    ]


def test_types_on_26_fail():
    assert _problems(package=_package(types="^26.6.10")) == [
        "frontend/package.json: @types/node '^26.6.10' is the Node 26 types, image: 22"
    ]


def test_an_engines_floor_on_20_fails():
    assert _problems(package=_package(engines=">=20")) == [
        "frontend/package.json: engines.node '>=20' has the floor Node 20, image: 22"
    ]


_WORKFLOW_YAML = (
    "on: push\n"
    "jobs:\n"
    "  j:\n"
    "    steps:\n"
    "      - uses: actions/setup-node@" + "a" * 40 + "\n"
    "        with:\n"
    "          node-version: {text}\n"
)


def test_node_version_reads_quoted_unquoted_and_partial_forms_as_the_major():
    # YAML turns an unquoted 22 into an int and 22.1 into a float.
    for text in ("22", '"22"', "22.x", "22.23.4", "'22.23.4'", "v22", "22.1", "22.10", "22.*"):
        loaded = yaml.safe_load(_WORKFLOW_YAML.format(text=text))
        assert _problems(workflow=loaded) == [], text


def test_node_version_forms_that_do_not_read_as_a_major_fail_closed():
    for value in ("lts/*", "${{ matrix.node }}", ">=22", "22 || 24", "latest", "node", "", True):
        problems = _problems(workflow=_workflow(value))
        assert problems == [
            f"ci frontend step 1: node-version {value!r} does not read as a Node major "
            "(use 22, 22.x, or an exact 22.MINOR.PATCH)"
        ], value


def test_a_setup_node_step_with_no_node_version_or_a_version_file_fails():
    assert _problems(workflow=_workflow(None)) == [
        "ci frontend step 1: setup-node passes no node-version (image: Node 22)"
    ]
    assert _problems(workflow=_workflow(None, **{"node-version-file": ".nvmrc"})) == [
        "ci frontend step 1: setup-node reads node-version-file, which this guard cannot "
        "compare to the image's Node 22; pass node-version instead"
    ]
    both = _workflow("22", **{"node-version-file": ".nvmrc"})
    assert len(_problems(workflow=both)) == 1


def test_a_tree_with_no_setup_node_step_fails_and_every_step_is_judged():
    assert _problems(workflow={"jobs": {}}) == [
        "no workflow step under .github/workflows uses actions/setup-node"
    ]
    two = _workflow("22")
    two["jobs"]["e2e"] = _workflow("24")["jobs"]["frontend"]
    assert _problems(workflow=two) == ["ci e2e step 1: node-version '24' is Node 24, image: 22"]


def test_types_ranges_of_one_major_read_as_that_major():
    for spec in ("^22.10.0", "~22.1", "22.x", "22.20.7", "^22", "~22.20.7"):
        assert _problems(package=_package(types=spec)) == [], spec


def test_types_ranges_that_are_not_one_line_fail_closed():
    for spec in (">=22", "*", "latest", "^22 || ^24", "22.20.7 - 24", "github:DefinitelyTyped/x"):
        assert _problems(package=_package(types=spec)) == [
            f"frontend/package.json: @types/node {spec!r} does not read as a range of one "
            "major (use ^22.x.y, ~22.x, or an exact 22.x.y)"
        ], spec
    assert _problems(package=_package(types=None)) == [
        "frontend/package.json does not declare @types/node"
    ]


def test_engines_floor_forms():
    for floor in (">=22", ">=22.22.2", ">= 22", ">=v22"):
        assert _problems(package=_package(engines=floor)) == [], floor
    for floor in (">=22 <23", "22", "^22", "22.x", "*", ">22", "<=22"):
        assert _problems(package=_package(engines=floor)) == [
            f"frontend/package.json: engines.node {floor!r} does not read as a floor "
            "(expected >=22 or >=22.MINOR.PATCH; it is a floor by decision)"
        ], floor
    package = _package()
    del package["engines"]["node"]
    assert _problems(package=package) == ["frontend/package.json declares no engines.node"]


def test_the_dockerfile_must_have_exactly_one_node_build_stage_with_a_readable_tag():
    expected = ["frontend/Dockerfile names 0 node images, expected exactly 1"]
    assert _problems(dockerfile="FROM nginx:1.30.7-alpine\n") == expected
    assert _problems(dockerfile="FROM scratch\n") == expected
    assert _problems(dockerfile="") == expected
    two = "FROM node:22.23.5-alpine AS a\nFROM node:24.1.0-alpine AS b\n"
    assert _problems(dockerfile=two) == [
        "frontend/Dockerfile names 2 node images, expected exactly 1"
    ]
    for image in ("node:lts-alpine", "node:latest", "node", "node:${NODE_TAG}", "node:alpine"):
        problems = _problems(dockerfile=_dockerfile(image))
        assert len(problems) == 1, image
        assert "has no tag that reads as a Node MAJOR" in problems[0], image
        assert problems[0].startswith("frontend/Dockerfile:2: "), image


def test_the_dockerfile_tag_forms_read_as_the_major():
    for image in (
        "node:22",
        "node:22-alpine",
        "node:22.23.5",
        "node:22.23.5-alpine3.22",
        "docker.io/library/node:22.23.5-alpine@sha256:" + "1" * 64,
        "library/node:22.23.5-alpine",
    ):
        assert _problems(dockerfile=_dockerfile(image)) == [], image
    # a name that merely contains node is not the node image
    assert _problems(dockerfile=_dockerfile("example.com/node-red:4.0.0")) == [
        "frontend/Dockerfile names 0 node images, expected exactly 1"
    ]


def test_another_dockerfile_or_compose_service_on_a_different_node_is_refused():
    assert _problems(other_dockerfiles={"x/Dockerfile": "FROM node:22.23.5-alpine\n"}) == []
    assert _problems(other_dockerfiles={"x/Dockerfile": "FROM node:24.1.0-alpine\n"}) == [
        "x/Dockerfile:1: node image 'node:24.1.0-alpine' reads as 24, image: 22"
    ]
    assert _problems(other_dockerfiles={"x/Dockerfile": "FROM node:lts\n"}) == [
        "x/Dockerfile:1: node image 'node:lts' reads as None, image: 22"
    ]
    compose = "services:\n  web:\n    image: node:20.1.0-alpine\n  ok:\n    image: node:22.1.0\n"
    assert _problems(compose_texts={"docker-compose.yml": compose}) == [
        "docker-compose.yml service web: node image 'node:20.1.0-alpine' reads as 20, image: 22"
    ]
    built = "services:\n  web:\n    image: node:20.1.0\n    build: .\n"
    assert _problems(compose_texts={"docker-compose.yml": built}) == []
