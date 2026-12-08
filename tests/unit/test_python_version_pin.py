"""The development interpreter pin agrees with the images and CI (issue #1807).

`.python-version` at the repository root names the Python that `uv` picks for every
local `uv sync` and `uv run` in this checkout and its worktrees (uv reads the file in
the working directory or the nearest parent). Without it a fresh worktree landed on
whatever interpreter uv chose, 3.14 on the maintainer's host, while every image and CI
run 3.12, and suites failed there with no product change. If the pin and the images
drifted apart, local runs would again test an interpreter nothing ships.

What is checked, as text and YAML only:

- `.python-version` exists and holds exactly one line, `<major>.<minor>` (for example
  `3.12`), with or without a final newline: a minor line, not a patch release, so any
  3.12 the host or uv has satisfies it;
- the final stage of every `services/*/Dockerfile`, `infra/restarter/Dockerfile`, and
  `infra/ai-mock/Dockerfile` starts from a `python` image whose tag begins with that
  `<major>.<minor>.` (`tests/unit/test_uv_pins.py` already holds them to one reference);
- every step under `.github/workflows/*.yml` and `.github/actions/*/action.yml` that
  uses `actions/setup-python` passes `with: python-version:` equal to the pin, or
  `with: python-version-file: .python-version`; there is at least one such step;
- every step there that uses `astral-sh/setup-uv` and passes `with: python-version:`
  passes the pin (none does today; the input would override the file).

Limits: an interpreter named some other way (`uv --python`, `UV_PYTHON`, a Makefile
or script that names one, a workflow `env:`) is not seen, nor a `.python-version` in a
subdirectory, which uv would read first from there; `requires-python` in the
pyproject files is not compared (uv refuses a pin outside it on its own). Whether the
interpreter has a given function (`os.pidfd_open` is missing from uv's own builds) is
not judged: the code must not depend on one (`capped_child._exited`).
"""

from __future__ import annotations

import re

import yaml

from tests.unit.test_image_pins import REPO_ROOT, split_reference
from tests.unit.test_uv_pins import (
    AI_MOCK_DOCKERFILE,
    RESTARTER_DOCKERFILE,
    SERVICE_DOCKERFILES,
    final_base,
)

PIN_FILE = REPO_ROOT / ".python-version"
WORKFLOW_FILES = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml")) + sorted(
    (REPO_ROOT / ".github" / "actions").glob("*/action.y*ml")
)

_PIN = re.compile(r"(\d+)\.(\d+)\n?")
_IMAGE_TAG = re.compile(r"(\d+)\.(\d+)\.\d+")


def _steps(document: dict) -> list[tuple[str, dict]]:
    """(label, step) for every step of a workflow's jobs or a composite action."""
    found = []
    for job_name, job in (document.get("jobs") or {}).items():
        for index, step in enumerate((job or {}).get("steps") or []):
            found.append((f"{job_name} step {index}", step))
    for index, step in enumerate(((document.get("runs") or {}).get("steps")) or []):
        found.append((f"runs step {index}", step))
    return found


def pin_problems(
    pin: str | None, dockerfiles: dict[str, str], workflows: dict[str, dict]
) -> list[str]:
    """Every way the pin, the images' Python base, and CI's interpreter disagree."""
    if pin is None:
        return [".python-version is missing"]
    match = _PIN.fullmatch(pin)
    if match is None:
        return [f".python-version holds {pin!r}, expected one line <major>.<minor>"]
    version = f"{match.group(1)}.{match.group(2)}"
    problems = []
    for name, text in dockerfiles.items():
        base = final_base(text)
        image, tag, _ = split_reference(base)
        tag_match = _IMAGE_TAG.match(tag or "")
        if image.rsplit("/", 1)[-1] != "python" or tag_match is None:
            problems.append(f"{name}: final stage {base} is not a python:<x.y.z> image")
        elif f"{tag_match.group(1)}.{tag_match.group(2)}" != version:
            problems.append(f"{name}: final stage {base}, the pin is {version}")
    setup_python = 0
    for name, workflow in workflows.items():
        for label, step in _steps(workflow):
            uses = str(step.get("uses", ""))
            inputs = step.get("with") or {}
            if uses.startswith("actions/setup-python@"):
                setup_python += 1
                if inputs.get("python-version-file") == ".python-version":
                    continue
                given = inputs.get("python-version")
                if given is None or str(given) != version:
                    problems.append(
                        f"{name} {label}: setup-python python-version {given!r}, "
                        f"the pin is {version}"
                    )
            elif uses.startswith("astral-sh/setup-uv@") and "python-version" in inputs:
                given = inputs["python-version"]
                if str(given) != version:
                    problems.append(
                        f"{name} {label}: setup-uv python-version {given!r}, the pin is {version}"
                    )
    if setup_python == 0:
        problems.append("no workflow step uses actions/setup-python")
    return problems


def test_the_pin_the_images_and_ci_name_one_python():
    assert len(SERVICE_DOCKERFILES) == 12
    paths = [*SERVICE_DOCKERFILES, RESTARTER_DOCKERFILE, AI_MOCK_DOCKERFILE]
    dockerfiles = {str(p.relative_to(REPO_ROOT)): p.read_text() for p in paths}
    workflows = {
        str(p.relative_to(REPO_ROOT)): yaml.safe_load(p.read_text()) for p in WORKFLOW_FILES
    }
    pin = PIN_FILE.read_text() if PIN_FILE.exists() else None
    problems = pin_problems(pin, dockerfiles, workflows)
    assert not problems, "\n".join(problems)


_BASE = "python:3.12.16-slim@sha256:" + "2" * 64


def _dockerfile(base: str = _BASE) -> str:
    return f"FROM ghcr.io/astral-sh/uv:0.13.13 AS uv\nFROM {base}\nCOPY --from=uv /uv /uv\n"


def _workflow(**inputs) -> dict:
    step = {"uses": "actions/setup-python@" + "a" * 40}
    if inputs:
        step["with"] = inputs
    return {"jobs": {"backend": {"steps": [{"uses": "actions/checkout@x"}, step]}}}


def _ci(version="3.12") -> dict:
    return {"ci": _workflow(**{"python-version": version})}


def test_detector_passes_agreeing_pins():
    assert pin_problems("3.12\n", {"a": _dockerfile(), "b": _dockerfile()}, _ci()) == []
    assert pin_problems("3.12", {"a": _dockerfile()}, _ci()) == []
    from_file = {"ci": _workflow(**{"python-version-file": ".python-version"})}
    assert pin_problems("3.12\n", {"a": _dockerfile()}, from_file) == []
    # A move to the next minor in all three places at once is an honest change.
    assert pin_problems("3.13\n", {"a": _dockerfile("python:3.13.1-slim")}, _ci("3.13")) == []
    # A composite action's step counts like a workflow's.
    action = {
        "runs": {"steps": [{"uses": "actions/setup-python@x", "with": {"python-version": "3.12"}}]}
    }
    assert pin_problems("3.12\n", {"a": _dockerfile()}, {"action": action}) == []
    uv_step = {"uses": "astral-sh/setup-uv@x", "with": {"python-version": "3.12"}}
    with_uv = _ci()
    with_uv["ci"]["jobs"]["backend"]["steps"].append(uv_step)
    assert pin_problems("3.12\n", {"a": _dockerfile()}, with_uv) == []


def test_detector_refuses_a_missing_or_malformed_pin():
    images = {"a": _dockerfile()}
    assert pin_problems(None, images, _ci()) == [".python-version is missing"]
    for pin in (
        "",
        "3",
        "3.12.16\n",
        "3.12\n\n",
        "3.12 \n",
        " 3.12\n",
        "cpython-3.12\n",
        "3.12\n3.13\n",
    ):
        assert pin_problems(pin, images, _ci()) == [
            f".python-version holds {pin!r}, expected one line <major>.<minor>"
        ]


def test_detector_refuses_an_image_on_another_python():
    images = {"a": _dockerfile(), "b": _dockerfile("python:3.13.1-slim")}
    assert pin_problems("3.12\n", images, _ci()) == [
        "b: final stage python:3.13.1-slim, the pin is 3.12"
    ]
    assert pin_problems("3.13\n", {"a": _dockerfile()}, _ci("3.13")) == [
        f"a: final stage {_BASE}, the pin is 3.13"
    ]
    for base in ("debian:12.8-slim", "python:latest", "python:3.12-slim"):
        assert pin_problems("3.12\n", {"a": _dockerfile(base)}, _ci()) == [
            f"a: final stage {base} is not a python:<x.y.z> image"
        ]


def test_detector_refuses_ci_on_another_python():
    images = {"a": _dockerfile()}
    assert pin_problems("3.12\n", images, _ci("3.13")) == [
        "ci backend step 1: setup-python python-version '3.13', the pin is 3.12"
    ]
    # An unquoted YAML 3.10 is the float 3.1; it never matches a pin of 3.10.
    assert pin_problems("3.10\n", {"a": _dockerfile("python:3.10.19-slim")}, _ci(3.10)) == [
        "ci backend step 1: setup-python python-version 3.1, the pin is 3.10"
    ]
    assert pin_problems("3.12\n", images, {"ci": _workflow()}) == [
        "ci backend step 1: setup-python python-version None, the pin is 3.12"
    ]
    other_file = {"ci": _workflow(**{"python-version-file": "pyproject.toml"})}
    assert pin_problems("3.12\n", images, other_file) == [
        "ci backend step 1: setup-python python-version None, the pin is 3.12"
    ]
    assert pin_problems("3.12\n", images, {"ci": {"jobs": {}}}) == [
        "no workflow step uses actions/setup-python"
    ]
    uv_step = {"uses": "astral-sh/setup-uv@x", "with": {"python-version": "3.14"}}
    with_uv = _ci()
    with_uv["ci"]["jobs"]["backend"]["steps"].append(uv_step)
    assert pin_problems("3.12\n", images, with_uv) == [
        "ci backend step 2: setup-uv python-version '3.14', the pin is 3.12"
    ]
