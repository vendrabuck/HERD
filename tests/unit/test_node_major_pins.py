"""One Node major across the frontend's image, CI, and type definitions (issue #1410).

The frontend builds in `node:22.x-alpine` (`frontend/Dockerfile`), CI installs Node
with `actions/setup-node`, and `frontend/package.json` names the Node major twice more:
`engines.node` and the `@types/node` range. If those disagree, CI tests a different
Node than the image builds with, or `tsc` type-checks against APIs the runtime does not
have (Node 26 types on a Node 22 runtime accept a call that fails only at run time).
This is the Node twin of `tests/unit/test_uv_pins.py`.

The source of truth is the build stage of `frontend/Dockerfile`: its one `node` image
gives the major M. What is checked, as text, YAML, and JSON only:

- `frontend/Dockerfile` names exactly one `node` image across its `FROM` lines and its
  `COPY --from=` / `ADD --from=` sources (a second one is refused even on the same
  major; a reference to an earlier stage's name is not an image), and its tag reads as
  `MAJOR`, `MAJOR.MINOR`, or `MAJOR.MINOR.PATCH`, optionally followed by `-<suffix>`
  such as `-alpine`. An image is a `node` image when its name is `node`,
  `library/node`, `docker.io/node`, or `docker.io/library/node`;
- every other tracked Dockerfile (its `FROM` lines and `--from=` sources alike) and
  every service of every tracked compose file that names a `node` image names major M
  too, and a tag that does not read as a major fails (today there is none, so a new one
  is brought under the guard on arrival). A compose service that also has `build:` is
  exempt, as in `tests/unit/test_image_pins.py`: its `image:` names what this
  repository builds;
- every step under `.github/workflows/` that uses `actions/setup-node@` passes
  `with: node-version:` whose major is M. Read as a major: `22`, `"22"`, `22.x`,
  `22.23.4`, `v22`. A step with no `node-version`, one with `node-version-file`, a
  matrix expression, `lts/*`, a range, or an alias is a FAILURE, never a silent pass,
  and so is a tree with no `setup-node` step at all;
- in the same workflows, a `node` image named by a job's `container:` (a string, or the
  `image` key of a mapping), by a `services.<id>.image`, or by a step's
  `uses: docker://<image>` names major M, and a tag there that does not read as a
  major fails;
- `frontend/package.json` declares `@types/node` in at least one of `dependencies`,
  `devDependencies`, `optionalDependencies`, and `peerDependencies`, and EVERY section
  that declares it holds a range of M: `^22.20.7`, `~22.20`, `22.x`, or an exact
  `22.20.7`; any other form (`>=22`, `*`, `latest`, a union, a git URL) is a failure;
- `engines.node` is a floor of M: `>=22` or `>=22.22.2`. It is a floor and not an exact
  line, so an upper bound (`>=22 <23`) or any other form is a failure that asks for
  this guard to be read and updated deliberately.

Limits: the major is the only thing compared, never the minor or the patch, and
whether a version exists is not judged (`tests/unit/test_image_pins.py` and the
registries are). Prose that states the version (README.md, FRESH_SETUP.md, the
comments in ci.yml and dependabot.yml, docs/specs/DEVELOPMENT.md) is not read, and
neither is an `engines.node` floor stated in a dependency's own manifest. A Node
installed some other way (a curl script, a Makefile target, a composite action under
`.github/actions/`, the inputs a reusable workflow is called with) and a workflow
outside `.github/workflows/` are not seen. A node image is recognised only under the
four names above, so one on another registry or a mirror (`ghcr.io/org/node`,
`mirror.example/library/node`) is not seen. Interpolation: a tag that is wholly
`${VAR}` (`node:${VAR}`, or `node:${{ matrix.v }}` in a workflow) is a tag that does not
read as a major, so it fails; but `node:${VAR:-20}` (the colon inside the braces moves
the name split, so the name is no longer `node`) and `FROM ${IMAGE}` are not seen
in any file but `frontend/Dockerfile`, where seeing no node image fails. The
guard that refuses every interpolated reference is `tests/unit/test_image_pins.py`
(any `$` in a Dockerfile or compose reference). `overrides` in `package.json` is not
read: npm refuses an override that differs from a direct dependency's spec, so one
cannot move a declared `@types/node`. `package-lock.json` is not read: `npm ci` itself
refuses a lock that disagrees with the range. Dependabot's ignores for a Node image
major and an `@types/node` major (`.github/dependabot.yml`) are not checked here; with
them absent the first PR that moves one place alone fails this guard, which is the
intent.
"""

from __future__ import annotations

import fnmatch
import json
import re

import pytest
import yaml

from tests.unit.test_image_pins import (
    REPO_ROOT,
    _rel,
    _tracked,
    compose_files,
    compose_references,
    dockerfile_references,
    dockerfiles,
    reference_problem,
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
    """The major a whole value reads as under `pattern`, None when it does not read.

    The value is `str()`-ed (YAML loads an unquoted `22` as an int and `22.1` as a float;
    a list, mapping, bool, or None never reads) and stripped (a quoted `" 22 "` keeps its
    spaces in YAML).
    """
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


def workflow_images(workflow: dict) -> list[tuple[str, str]]:
    """(job label, image) for each job container, service image, and `docker://` step."""
    found = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        job = job or {}
        container = job.get("container")
        if isinstance(container, dict):
            container = container.get("image")
        if isinstance(container, str):
            found.append((f"{job_name} container", container))
        services = job.get("services")
        for service, spec in (services if isinstance(services, dict) else {}).items():
            if isinstance(spec, dict) and isinstance(spec.get("image"), str):
                found.append((f"{job_name} service {service}", spec["image"]))
        for index, step in enumerate(job.get("steps") or []):
            uses = str(step.get("uses", ""))
            if uses.startswith("docker://"):
                found.append((f"{job_name} step {index}", uses.removeprefix("docker://")))
    return found


def image_problem(where: str, ref: str, major: int) -> str | None:
    """Why a node image reference does not name `major`; None for a match or a non-node image."""
    if not is_node_image(ref):
        return None
    got = image_major(ref)
    if got is None:
        return f"{where}: node image {ref!r} has no tag that reads as a Node major (image: {major})"
    if got != major:
        return f"{where}: node image {ref!r} reads as {got}, image: {major}"
    return None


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
        for label, ref in workflow_images(workflow):
            if problem := image_problem(f"{name} {label}", ref, major):
                problems.append(problem)
    if steps == 0:
        problems.append("no workflow step under .github/workflows uses actions/setup-node")
    return problems


PACKAGE_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def package_problems(package: dict, major: int) -> list[str]:
    problems = []
    declared = [
        (section, package[section]["@types/node"])
        for section in PACKAGE_SECTIONS
        if isinstance(package.get(section), dict) and "@types/node" in package[section]
    ]
    if not declared:
        problems.append(
            "frontend/package.json declares @types/node in none of " + ", ".join(PACKAGE_SECTIONS)
        )
    for section, spec in declared:
        got = _major(_TYPES_RANGE, spec)
        if got is None:
            problems.append(
                f"frontend/package.json {section}: @types/node {spec!r} does not read as a "
                f"range of one major (use ^{major}.x.y, ~{major}.x, or an exact {major}.x.y)"
            )
        elif got != major:
            problems.append(
                f"frontend/package.json {section}: @types/node {spec!r} is the Node {got} "
                f"types, image: {major}"
            )
    floor = (package.get("engines") or {}).get("node")
    if floor is None:
        problems.append("frontend/package.json declares no engines.node")
    else:
        got = _major(_ENGINES_FLOOR, floor)
        if got is None:
            problems.append(
                f"frontend/package.json: engines.node {floor!r} does not read as a floor "
                f"(expected >={major} or >={major}.MINOR.PATCH; it is a floor)"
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
    """Node images outside frontend/Dockerfile and the workflows must name the same major."""
    problems = []
    for name, text in docker_texts.items():
        for line, ref in node_images(text):
            if problem := image_problem(f"{name}:{line}", ref, major):
                problems.append(problem)
    for name, text in compose_texts.items():
        for service, ref in compose_references(text):
            if problem := image_problem(f"{name} service {service}", ref, major):
                problems.append(problem)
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


def _real_tree_inputs():
    """(frontend Dockerfile text, workflows, package.json, other Dockerfiles, compose files)."""
    workflows = {_rel(p): yaml.safe_load(p.read_text()) for p in WORKFLOWS}
    others = {
        _rel(p): p.read_text()
        for p in dockerfiles()
        if p.resolve() != FRONTEND_DOCKERFILE.resolve()
    }
    composes = {_rel(p): p.read_text() for p in compose_files()}
    return (
        FRONTEND_DOCKERFILE.read_text(),
        workflows,
        json.loads(PACKAGE_JSON.read_text()),
        others,
        composes,
    )


def test_every_place_that_names_the_node_major_agrees_with_the_image():
    problems = node_major_problems(*_real_tree_inputs())
    assert not problems, "\n".join(problems)


def test_the_real_tree_inputs_are_the_whole_tracked_tree():
    _, workflows, _, others, composes = _real_tree_inputs()
    tracked = _tracked(REPO_ROOT)
    if tracked is None:
        pytest.skip("git cannot list the tracked files here")
    workflow_dir = REPO_ROOT / ".github" / "workflows"
    expected = {
        _rel(p) for p in tracked if p.parent == workflow_dir and fnmatch.fnmatch(p.name, "*.y*ml")
    }
    assert expected, "no tracked workflow found"
    assert set(workflows) == expected
    assert "infra/restarter/Dockerfile" in others
    assert "frontend/Dockerfile" not in others
    assert len(others) == len(dockerfiles()) - 1
    assert "docker-compose.yml" in composes
    assert len(composes) == len(compose_files())


def test_the_guard_sees_the_real_setup_node_step_and_the_real_runtime():
    major, problems = dockerfile_problems(FRONTEND_DOCKERFILE.read_text())
    assert problems == []
    assert major is not None
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    labels = [label for label, _ in setup_node_steps(ci)]
    assert any(label.startswith("frontend step ") for label in labels), labels


_IMAGE = "node:22.23.5-alpine@sha256:" + "1" * 64


def _dockerfile(image=_IMAGE):
    return f"# Build stage\nFROM {image} AS build\nWORKDIR /app\n\nFROM nginx:1.30.7-alpine\n"


def _workflow(version="22", **extra):
    with_ = dict(extra)
    if version is not None:
        with_["node-version"] = version
    step = {"uses": "actions/setup-node@" + "a" * 40, "with": with_}
    return {"jobs": {"frontend": {"steps": [{"uses": "actions/checkout@x"}, step]}}}


def _package(types="^22.20.7", engines=">=22", section="devDependencies"):
    package = {"engines": {"node": engines, "npm": ">=11.11.0"}, "devDependencies": {}}
    if types is not None:
        package.setdefault(section, {})["@types/node"] = types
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
        "frontend/package.json devDependencies: @types/node '^22.20.7' is the Node 22 types, "
        "image: 24",
        "frontend/package.json: engines.node '>=22' has the floor Node 22, image: 24",
    ]


def test_ci_alone_on_the_wrong_major_fails():
    assert _problems(workflow=_workflow("20")) == [
        "ci frontend step 1: node-version '20' is Node 20, image: 22"
    ]


def test_types_on_26_fail():
    assert _problems(package=_package(types="^26.6.10")) == [
        "frontend/package.json devDependencies: @types/node '^26.6.10' is the Node 26 types, "
        "image: 22"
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
    for text in (
        "22",
        '"22"',
        "22.x",
        "22.23.4",
        "'22.23.4'",
        "v22",
        "22.1",
        "22.10",
        "22.*",
        '" 22 "',  # a quoted value keeps its spaces, so the reader must strip them
    ):
        loaded = yaml.safe_load(_WORKFLOW_YAML.format(text=text))
        assert _problems(workflow=loaded) == [], text


def test_node_version_forms_that_do_not_read_as_a_major_fail_closed():
    for value in (
        "lts/*",
        "${{ matrix.node }}",
        ">=22",
        "22 || 24",
        "latest",
        "node",
        "",
        ["22"],
        {"v": 22},
    ):
        problems = _problems(workflow=_workflow(value))
        assert problems == [
            f"ci frontend step 1: node-version {value!r} does not read as a Node major "
            "(use 22, 22.x, or an exact 22.MINOR.PATCH)"
        ], value


def test_an_explicit_null_node_version_fails_closed():
    workflow = _workflow()
    workflow["jobs"]["frontend"]["steps"][1]["with"]["node-version"] = None
    assert _problems(workflow=workflow) == [
        "ci frontend step 1: node-version None does not read as a Node major "
        "(use 22, 22.x, or an exact 22.MINOR.PATCH)"
    ]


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
            f"frontend/package.json devDependencies: @types/node {spec!r} does not read as a "
            "range of one major (use ^22.x.y, ~22.x, or an exact 22.x.y)"
        ], spec
    assert _problems(package=_package(types=None)) == [
        "frontend/package.json declares @types/node in none of dependencies, "
        "devDependencies, optionalDependencies, peerDependencies"
    ]


def test_engines_floor_forms():
    for floor in (">=22", ">=22.22.2", ">= 22", ">=v22"):
        assert _problems(package=_package(engines=floor)) == [], floor
    for floor in (">=22 <23", "22", "^22", "22.x", "*", ">22", "<=22"):
        assert _problems(package=_package(engines=floor)) == [
            f"frontend/package.json: engines.node {floor!r} does not read as a floor "
            "(expected >=22 or >=22.MINOR.PATCH; it is a floor)"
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
    same = "FROM node:22.23.5-alpine AS a\nFROM node:22.23.5-alpine AS b\n"
    assert _problems(dockerfile=same) == [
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
        "x/Dockerfile:1: node image 'node:lts' has no tag that reads as a Node major (image: 22)"
    ]
    compose = "services:\n  web:\n    image: node:20.1.0-alpine\n  ok:\n    image: node:22.1.0\n"
    assert _problems(compose_texts={"docker-compose.yml": compose}) == [
        "docker-compose.yml service web: node image 'node:20.1.0-alpine' reads as 20, image: 22"
    ]
    built = "services:\n  web:\n    image: node:20.1.0\n    build: .\n"
    assert _problems(compose_texts={"docker-compose.yml": built}) == []


def test_a_node_image_named_by_copy_from_or_add_from_counts_as_the_one_image():
    only_copy = "FROM nginx:1.30.7-alpine\nCOPY --from=node:22.23.5-alpine /a /b\n"
    assert _problems(dockerfile=only_copy) == []
    only_add = "FROM nginx:1.30.7-alpine\nADD --from=node:22.23.5-alpine /a /b\n"
    assert _problems(dockerfile=only_add) == []
    wrong = "FROM nginx:1.30.7-alpine\nCOPY --from=node:24.1.0-alpine /a /b\n"
    assert len(_problems(dockerfile=wrong)) == 3  # CI, types, and engines are on 22
    for extra in ("COPY", "ADD"):
        both = f"FROM node:22.23.5-alpine AS build\n{extra} --from=node:22.23.5-alpine /a /b\n"
        assert _problems(dockerfile=both) == [
            "frontend/Dockerfile names 2 node images, expected exactly 1"
        ], extra
    # a --from= naming an earlier stage is not an image
    staged = "FROM node:22.23.5-alpine AS build\nCOPY --from=build /a /b\n"
    assert _problems(dockerfile=staged) == []


def test_only_a_whole_variable_tag_is_refused_here_and_the_image_pin_guard_refuses_all():
    # `node:${VAR}` has the name node and a tag that does not read as a major.
    assert _problems(other_dockerfiles={"x/Dockerfile": "FROM node:${V}\n"}) == [
        "x/Dockerfile:1: node image 'node:${V}' has no tag that reads as a Node major (image: 22)"
    ]
    assert _problems(compose_texts={"c.yml": "services:\n  a:\n    image: node:${T}\n"}) == [
        "c.yml service a: node image 'node:${T}' has no tag that reads as a Node major (image: 22)"
    ]
    # `${V:-20}` moves the name split into the braces and `FROM ${IMG}` has no name: not seen.
    unseen_docker = {"x/Dockerfile": "FROM node:${V:-20}\nFROM ${IMG}\n"}
    assert _problems(other_dockerfiles=unseen_docker) == []
    unseen_compose = {"c.yml": "services:\n  a:\n    image: node:${T:-20}\n"}
    assert _problems(compose_texts=unseen_compose) == []
    # ... which is why test_image_pins, not this guard, is what refuses every one of them.
    for ref in ("node:${V}", "node:${V:-20}", "${IMG}"):
        assert reference_problem(ref) is not None, ref
    # In the frontend Dockerfile a variable image is a failure here too: no node image seen.
    for image in ("node:${V:-20}", "${IMG}"):
        assert _problems(dockerfile=_dockerfile(image)) == [
            "frontend/Dockerfile names 0 node images, expected exactly 1"
        ], image


def test_a_compose_service_that_builds_its_own_image_is_exempt_and_other_registries_are_unseen():
    assert (
        _problems(
            compose_texts={"c.yml": "services:\n  a:\n    image: node:20.1.0\n    build: .\n"}
        )
        == []
    )
    unseen = "FROM ghcr.io/org/node:20.1.0\nFROM mirror.example/library/node:20.1.0\n"
    assert _problems(other_dockerfiles={"x/Dockerfile": unseen}) == []
    for ref in ("docker.io/node:24.1.0", "docker.io/library/node:24.1.0", "library/node:24.1.0"):
        assert _problems(other_dockerfiles={"x/Dockerfile": f"FROM {ref}\n"}) == [
            f"x/Dockerfile:1: node image {ref!r} reads as 24, image: 22"
        ], ref


def _job(**job):
    return {"jobs": {"build": {"steps": [{"run": "true"}], **job}}}


def _with_setup_node(workflow):
    workflow["jobs"]["build"]["steps"].append(_workflow()["jobs"]["frontend"]["steps"][1])
    return workflow


def _workflow_image_shapes():
    """(shape, builder from an image reference to a workflow)."""
    return [
        ("container string", lambda ref: _job(container=ref)),
        ("container mapping", lambda ref: _job(container={"image": ref, "options": "--x"})),
        (
            "services image",
            lambda ref: _job(services={"db": {"image": "postgres:16.15"}, "n": {"image": ref}}),
        ),
        ("docker step", lambda ref: _job(steps=[{"uses": "docker://" + ref}, {"run": "true"}])),
    ]


def test_a_node_image_in_a_workflow_container_service_or_docker_step_must_match():
    for shape, build in _workflow_image_shapes():
        right = _with_setup_node(build("node:22.23.5-alpine"))
        assert _problems(workflow=right) == [], shape
        wrong = _with_setup_node(build("node:24.1.0-alpine"))
        problems = _problems(workflow=wrong)
        assert len(problems) == 1, shape
        assert problems[0].startswith("ci build "), shape
        assert problems[0].endswith("node image 'node:24.1.0-alpine' reads as 24, image: 22"), shape


def test_a_workflow_node_image_with_no_readable_major_fails_closed_and_others_are_ignored():
    for shape, build in _workflow_image_shapes():
        for ref in ("node:lts", "node:${{ matrix.v }}", "node"):
            problems = _problems(workflow=_with_setup_node(build(ref)))
            assert len(problems) == 1, (shape, ref)
            assert problems[0].endswith(
                f"node image {ref!r} has no tag that reads as a Node major (image: 22)"
            ), (shape, ref)
        assert _problems(workflow=_with_setup_node(build("redis:7.2.4"))) == [], shape
    labels = [
        _problems(workflow=_with_setup_node(build("node:24.1.0")))[0].split(":")[0]
        for _, build in _workflow_image_shapes()
    ]
    assert labels == [
        "ci build container",
        "ci build container",
        "ci build service n",
        "ci build step 0",
    ]


def test_workflow_images_reads_every_shape_and_skips_a_non_string_image():
    workflow = {
        "jobs": {
            "a": {"container": "node:22", "services": {"s": {"image": "x:1"}}},
            "b": {"container": {"image": "y:2"}, "steps": [{"uses": "docker://z:3"}]},
            "c": {"container": {"options": "--x"}, "services": {"s": None, "t": {"image": 5}}},
            "d": None,
            "e": {"uses": "./.github/workflows/other.yml"},
        }
    }
    assert workflow_images(workflow) == [
        ("a container", "node:22"),
        ("a service s", "x:1"),
        ("b container", "y:2"),
        ("b step 0", "z:3"),
    ]


def test_types_in_dependencies_only_passes_and_every_section_that_declares_it_is_judged():
    assert _problems(package=_package(section="dependencies")) == []
    assert _problems(package=_package(section="peerDependencies")) == []
    assert _problems(package=_package(section="optionalDependencies")) == []
    # a `dependencies` entry is not hidden by a correct `devDependencies` one
    two = _package(types="^22.20.7")
    two["dependencies"] = {"@types/node": "^24.0.0"}
    assert _problems(package=two) == [
        "frontend/package.json dependencies: @types/node '^24.0.0' is the Node 24 types, image: 22"
    ]
    peer = _package(types="^22.20.7")
    peer["peerDependencies"] = {"@types/node": "^26.0.0"}
    assert _problems(package=peer) == [
        "frontend/package.json peerDependencies: @types/node '^26.0.0' is the Node 26 types, "
        "image: 22"
    ]
    # every wrong section is named, in the order of PACKAGE_SECTIONS
    both = _package(types="^26.0.0")
    both["optionalDependencies"] = {"@types/node": ">=22"}
    assert _problems(package=both) == [
        "frontend/package.json devDependencies: @types/node '^26.0.0' is the Node 26 types, "
        "image: 22",
        "frontend/package.json optionalDependencies: @types/node '>=22' does not read as a "
        "range of one major (use ^22.x.y, ~22.x, or an exact 22.x.y)",
    ]
