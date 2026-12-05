"""Static pin: `react` and `react-dom` are declared on one range and resolve to one
version (issue #1338).

react-dom checks at startup that the `react` it renders with is its own exact version
and refuses to run otherwise, so the two packages must move together. Before #1338
`frontend/package.json` declared `react` at `^19.2.4` and `react-dom` at `^19.3.1`: the
lockfile happened to resolve both to 19.3.1, but a refresh of one package, or a
Dependabot bump of one alone, could have split them.

No npm, no network: this only reads `frontend/package.json` and
`frontend/package-lock.json` as JSON, in the style of
`tests/unit/test_frontend_npm_engine_gate.py`. The checks, in `react_pair_problems`:

- package.json declares both packages under `dependencies`, on the SAME range;
- the lockfile's root entry (`packages[""]`) declares the same two ranges, so the
  lockfile was written from this package.json;
- the lockfile resolves both top-level packages (`node_modules/react`,
  `node_modules/react-dom`), each with a `version`, and the two versions are equal;
- every nested copy of either package (a key ending in `/node_modules/react` or
  `/node_modules/react-dom`, under another package) carries react's resolved version
  (react-dom's when react is missing), since a second copy at another version is a
  second React;
- the resolved version satisfies the declared range;
- no entry installed at a `react` or `react-dom` path is another package under that
  name: an npm alias (`"react": "npm:preact-compat@..."`) records the real package in
  the entry's `name`, and the guard refuses any entry whose `name` differs from the
  path's package.

A Dependabot MAJOR of react arrives as two separate pull requests, one per package
(the npm group in `.github/dependabot.yml` covers only minor and patch updates): each
moves one range and one resolved version, so each fails this guard by design. The
major is taken as one combined pull request that moves both, by hand or by
recreating one of Dependabot's branches with the other package added.

Limits. Only a caret range on a plain `MAJOR.MINOR.PATCH` (`^19.3.1`) is understood;
any other range spelling, and a pre-release version, are refused conservatively rather
than judged. The lockfile is read as it is committed: whether `npm ci` would accept
it is left to npm (CI's frontend job runs `npm ci` and fails on lockfile drift). The
other alias direction, react installed under another name (`"my-react":
"npm:react@..."`), is not seen: its entry sits at `node_modules/my-react`.
The detector tests at the end feed the same scan a clean pair and each way the pair
can split.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
PACKAGE_JSON_PATH = FRONTEND_DIR / "package.json"
LOCKFILE_PATH = FRONTEND_DIR / "package-lock.json"

PAIR = ("react", "react-dom")
_CARET = re.compile(r"\^(\d+)\.(\d+)\.(\d+)")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _caret_admits(spec: str, version: str) -> bool | None:
    """Whether `version` satisfies the caret range `spec`; None when either is a
    spelling this guard does not judge (see the module docstring's limits)."""
    spec_match = _CARET.fullmatch(spec)
    version_match = _RELEASE.fullmatch(version)
    if spec_match is None or version_match is None:
        return None
    floor = tuple(int(part) for part in spec_match.groups())
    found = tuple(int(part) for part in version_match.groups())
    if floor[0] == 0:
        # npm's caret on a 0.x range locks the minor too; React is not on 0.x, so this
        # guard does not judge it.
        return None
    return found[0] == floor[0] and found >= floor


def _copies(lock: dict, name: str) -> dict[str, dict]:
    """Every lockfile entry that installs `name`, top-level or nested."""
    suffix = f"node_modules/{name}"
    return {
        key: entry
        for key, entry in (lock.get("packages") or {}).items()
        if key == suffix or key.endswith(f"/{suffix}")
    }


def react_pair_problems(package: dict, lock: dict) -> list[str]:
    """Why `react` and `react-dom` are not on one range resolved to one version."""
    problems: list[str] = []

    declared = package.get("dependencies") or {}
    ranges = {name: declared.get(name) for name in PAIR}
    for name, spec in ranges.items():
        if not isinstance(spec, str):
            problems.append(f"package.json declares no {name} dependency")
    if all(isinstance(spec, str) for spec in ranges.values()) and len(set(ranges.values())) > 1:
        problems.append(f"package.json declares the pair on different ranges: {ranges}")

    root = ((lock.get("packages") or {}).get("") or {}).get("dependencies") or {}
    for name, spec in ranges.items():
        if isinstance(spec, str) and root.get(name) != spec:
            problems.append(
                f"the lockfile's root entry declares {name} as {root.get(name)!r}, "
                f"package.json as {spec!r}; regenerate the lockfile with npm install"
            )

    resolved: dict[str, str] = {}
    for name in PAIR:
        top = (lock.get("packages") or {}).get(f"node_modules/{name}")
        if not isinstance(top, dict):
            problems.append(f"the lockfile resolves no top-level {name}")
            continue
        version = top.get("version")
        if not isinstance(version, str):
            problems.append(f"the lockfile's {name} entry carries no version")
            continue
        resolved[name] = version
    if len(resolved) == len(PAIR) and len(set(resolved.values())) > 1:
        problems.append(f"the lockfile resolves the pair to different versions: {resolved}")

    for name in PAIR:
        for key, entry in _copies(lock, name).items():
            real = entry.get("name") if isinstance(entry, dict) else None
            if real is not None and real != name:
                problems.append(f"{key} installs {real!r} under the name {name}: an alias")

    if resolved:
        expected = resolved.get("react", next(iter(resolved.values())))
        for name in PAIR:
            for key, entry in _copies(lock, name).items():
                if key == f"node_modules/{name}":
                    continue  # the top-level pair, judged above
                version = entry.get("version")
                if version != expected:
                    problems.append(
                        f"{key} is {version!r}, not {expected!r}: a second copy of {name}"
                    )

    for name, version in resolved.items():
        spec = ranges.get(name)
        if not isinstance(spec, str):
            continue
        admits = _caret_admits(spec, version)
        if admits is None:
            problems.append(
                f"{name}: this guard judges only a caret range on a release version, "
                f"not {spec!r} against {version!r}"
            )
        elif not admits:
            problems.append(f"{name} resolves to {version}, outside its range {spec}")

    return problems


def test_react_and_react_dom_share_one_range_and_one_resolved_version():
    package = json.loads(PACKAGE_JSON_PATH.read_text())
    lock = json.loads(LOCKFILE_PATH.read_text())
    problems = react_pair_problems(package, lock)
    assert not problems, "frontend react pair (issue #1338):\n" + "\n".join(problems)


# --- Detector tests: the same scan on hand-built manifests -------------------------

GOOD_PACKAGE = {"dependencies": {"react": "^19.3.1", "react-dom": "^19.3.1", "axios": "^1.0.0"}}
GOOD_LOCK = {
    "lockfileVersion": 3,
    "packages": {
        "": {"dependencies": {"react": "^19.3.1", "react-dom": "^19.3.1", "axios": "^1.0.0"}},
        "node_modules/axios": {"version": "1.21.1"},
        "node_modules/react": {"version": "19.3.1"},
        "node_modules/react-dom": {
            "version": "19.3.1",
            "peerDependencies": {"react": "^19.3.1"},
        },
    },
}


def _variant(edit) -> tuple[dict, dict]:
    package, lock = copy.deepcopy(GOOD_PACKAGE), copy.deepcopy(GOOD_LOCK)
    edit(package, lock)
    return package, lock


def test_scan_accepts_a_clean_pair_and_a_matching_nested_copy():
    assert react_pair_problems(GOOD_PACKAGE, GOOD_LOCK) == []

    def nested_same(package: dict, lock: dict) -> None:
        lock["packages"]["node_modules/some-lib/node_modules/react"] = {"version": "19.3.1"}

    assert react_pair_problems(*_variant(nested_same)) == []

    def newer_patch(package: dict, lock: dict) -> None:
        for name in PAIR:
            lock["packages"][f"node_modules/{name}"]["version"] = "19.4.0"

    assert react_pair_problems(*_variant(newer_patch)) == []


def _set_version(name: str, version: str):
    def edit(package: dict, lock: dict) -> None:
        lock["packages"][f"node_modules/{name}"]["version"] = version

    return edit


def _drop_lock_entry(name: str):
    def edit(package: dict, lock: dict) -> None:
        del lock["packages"][f"node_modules/{name}"]

    return edit


def _drop_lock_version(name: str):
    def edit(package: dict, lock: dict) -> None:
        del lock["packages"][f"node_modules/{name}"]["version"]

    return edit


def _drop_declared(name: str):
    def edit(package: dict, lock: dict) -> None:
        del package["dependencies"][name]
        del lock["packages"][""]["dependencies"][name]

    return edit


def _set_range(name: str, spec: str, *, in_lock_too: bool = True):
    def edit(package: dict, lock: dict) -> None:
        package["dependencies"][name] = spec
        if in_lock_too:
            lock["packages"][""]["dependencies"][name] = spec

    return edit


def _nested(name: str, version: str):
    def edit(package: dict, lock: dict) -> None:
        lock["packages"][f"node_modules/some-lib/node_modules/{name}"] = {"version": version}

    return edit


def _alias(path: str, real: str):
    def edit(package: dict, lock: dict) -> None:
        entry = lock["packages"].setdefault(f"node_modules/{path}", {"version": "19.3.1"})
        entry["name"] = real

    return edit


def _both(factory, value: str):
    def edit(package: dict, lock: dict) -> None:
        for name in PAIR:
            factory(name, value)(package, lock)

    return edit


# Each way the pair can split, with a fragment the problem it must raise contains, so a
# case cannot pass on some other problem the edit happens to cause.
SPLIT_PAIRS = {
    "react-dom resolves to a newer version than react": (
        _set_version("react-dom", "19.3.2"),
        "resolves the pair to different versions",
    ),
    "react resolves to a newer version than react-dom": (
        _set_version("react", "19.4.0"),
        "resolves the pair to different versions",
    ),
    "the lockfile resolves no react": (_drop_lock_entry("react"), "no top-level react"),
    "the lockfile resolves no react-dom": (
        _drop_lock_entry("react-dom"),
        "no top-level react-dom",
    ),
    "the react entry carries no version": (
        _drop_lock_version("react"),
        "react entry carries no version",
    ),
    "the react-dom entry carries no version": (
        _drop_lock_version("react-dom"),
        "react-dom entry carries no version",
    ),
    "package.json declares no react": (_drop_declared("react"), "declares no react dependency"),
    "package.json declares no react-dom": (
        _drop_declared("react-dom"),
        "declares no react-dom dependency",
    ),
    "package.json declares the pair on different ranges (the pre-#1338 state)": (
        _set_range("react", "^19.2.4"),
        "on different ranges",
    ),
    "the lockfile root was written from another package.json": (
        _set_range("react-dom", "^19.3.2", in_lock_too=False),
        "root entry declares react-dom",
    ),
    "a nested react copy at another version": (
        _nested("react", "18.3.1"),
        "a second copy of react",
    ),
    "a nested react-dom copy at another version": (
        _nested("react-dom", "19.3.0"),
        "a second copy of react-dom",
    ),
    "both resolve below the declared range": (
        _both(_set_version, "19.2.0"),
        "outside its range",
    ),
    "both resolve to the next major": (_both(_set_version, "20.0.0"), "outside its range"),
    "a range spelling the guard does not judge": (
        _both(_set_range, "~19.3.1"),
        "judges only a caret range",
    ),
    "react aliased to another package": (
        _alias("react", "preact-compat"),
        "installs 'preact-compat' under the name react",
    ),
    "a nested react-dom aliased to another package": (
        _alias("some-lib/node_modules/react-dom", "@preact/compat"),
        "installs '@preact/compat' under the name react-dom",
    ),
    "a pre-release version": (
        _both(_set_version, "19.4.0-canary.1"),
        "judges only a caret range",
    ),
}


@pytest.mark.parametrize("case", sorted(SPLIT_PAIRS))
def test_scan_flags_every_way_the_pair_can_split(case: str):
    edit, fragment = SPLIT_PAIRS[case]
    problems = react_pair_problems(*_variant(edit))
    assert any(fragment in problem for problem in problems), (case, problems)
