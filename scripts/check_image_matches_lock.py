"""Assert a built service image installs exactly the packages uv.lock pins.

Issue #593: every service Dockerfile now installs third-party dependencies via
`uv export --frozen | uv pip install -r -`, so the workspace lock is meant to be
the single source of truth for what an image contains, not just what `uv sync`
installs on a host. This script is the belt-and-suspenders check: it diffs a
built image's `pip list --format=freeze` output against the same `uv export`
output the Dockerfile itself ran, and fails on any version mismatch in either
direction.

Three inputs are read:
  - a `uv export --frozen --package <svc> ...` requirements.txt (third-party
    pins plus environment markers, e.g. `colorama==0.4.6 ; sys_platform ==
    'win32'`)
  - a `pip list --format=freeze` dump from inside the built image
  - a `pip inspect` dump from inside the same image (--image-inspect), whose
    `environment` object is the image's PEP 508 marker environment

Names are normalized (case-folded, underscores and dots treated as hyphens,
per PEP 503) before comparing, since pip and uv do not always render a
distribution name identically (e.g. `pdfminer-six` vs `pdfminer.six`).

Each lock pin's marker is evaluated with `packaging.markers` against the
image's environment, never the host's: the `pip inspect` dump must be JSON
whose `environment` object carries every PEP 508 marker variable as a string,
or the check fails before comparing (IMAGE ENVIRONMENT UNREADABLE). A pin
with no marker, or whose marker is true there, is pinned for the image; the
lock may pin one package at several versions under disjoint markers (e.g.
`cffi==2.0.0 ; python_full_version < '3.15'` and `cffi==2.1.1 ;
python_full_version >= '3.15'`), and the image must hold exactly the version
whose marker is true for it. The check fails when:
  - a marker cannot be parsed or evaluated (INVALID MARKER)
  - the markers of pins at different versions of one package are true for the
    image together (AMBIGUOUS LOCK PINS)
  - the image installs a package at a version other than the one pinned for
    it (VERSION MISMATCH)
  - a package pinned for the image is absent from it (MISSING FROM IMAGE)
  - the image installs a package the lock pins no version of for the image's
    environment, other than the --allow packages (UNEXPECTED IN IMAGE)

Expected, tolerated differences:
  - a package whose every pin carries a marker that is false for the image
    (e.g. a win32-only or emscripten-only package) is absent from it
  - the editable workspace packages themselves (the service and herd-common)
    and pip's own bootstrap package are expected to be image-only; pass them
    via --allow
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from packaging.markers import (
    InvalidMarker,
    Marker,
    UndefinedComparison,
    UndefinedEnvironmentName,
    default_environment,
)


def normalize_name(name: str) -> str:
    """PEP 503 normalization: case-fold, treat -, _, and . as equivalent."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirement_line(line: str) -> tuple[str, str, str | None] | None:
    """Return (normalized_name, version, marker or None) or None for a non-pin line."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    # Split off an environment marker (everything after the first ` ;`).
    unmarked, sep, marker = line.partition(" ;")
    unmarked = unmarked.strip()
    if "==" not in unmarked:
        return None
    name, _, version = unmarked.partition("==")
    return normalize_name(name.strip()), version.strip(), marker.strip() if sep else None


def load_pins(path: Path) -> list[tuple[str, str, str | None]]:
    """Return every (name, version, marker or None) pin in the file, in file order."""
    pins = []
    for line in path.read_text().splitlines():
        parsed = parse_requirement_line(line)
        if parsed is not None:
            pins.append(parsed)
    return pins


def load_image_environment(path: Path) -> dict[str, str]:
    """Return the `environment` object of a `pip inspect` dump.

    Raises ValueError when the file is not JSON, holds no `environment` object,
    or that object does not carry every PEP 508 marker variable as a string:
    `Marker.evaluate` fills a missing variable from the host running this
    script, which would judge the image by the host's platform."""
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not JSON ({exc.msg})") from None
    env = data.get("environment") if isinstance(data, dict) else None
    if not isinstance(env, dict):
        raise ValueError(f"{path} has no `environment` object")
    missing = sorted(k for k in default_environment() if not isinstance(env.get(k), str))
    if missing:
        raise ValueError(f"{path} `environment` lacks string values for: {', '.join(missing)}")
    return {k: env[k] for k in default_environment()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock_export", type=Path, help="uv export --frozen output")
    parser.add_argument("image_installed", type=Path, help="pip list --format=freeze output")
    parser.add_argument(
        "--image-inspect",
        type=Path,
        required=True,
        metavar="PATH",
        help="pip inspect output from the same image; lock markers are evaluated "
        "against its `environment` object",
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="PACKAGE",
        help="package name (any case/separator) tolerated as image-only, e.g. the "
        "editable workspace packages or pip's own bootstrap package; repeatable",
    )
    args = parser.parse_args()

    allowed_image_only = {normalize_name(p) for p in args.allow}

    try:
        image_env = load_image_environment(args.image_inspect)
    except ValueError as exc:
        print(f"IMAGE ENVIRONMENT UNREADABLE: {exc}")
        return 1

    lock_pins = load_pins(args.lock_export)
    image_pins = {name: version for name, version, _marker in load_pins(args.image_installed)}

    # The versions the lock pins for the image's environment, per package.
    pinned_for_image: dict[str, set[str]] = {}
    invalid: list[str] = []
    for name, version, marker in lock_pins:
        if marker is not None:
            try:
                applies = Marker(marker).evaluate(image_env)
            except (InvalidMarker, UndefinedComparison, UndefinedEnvironmentName):
                invalid.append(f"{name}=={version} ; {marker}")
                continue
            if not applies:
                continue
        pinned_for_image.setdefault(name, set()).add(version)

    lock_names = {name for name, _version, _marker in lock_pins}
    image_names = set(image_pins)
    applicable = set(pinned_for_image)

    ambiguous = sorted(name for name in applicable if len(pinned_for_image[name]) > 1)
    single = {name: next(iter(v)) for name, v in pinned_for_image.items() if len(v) == 1}

    # Version mismatches: the image holds a version other than the one the lock
    # pins for its environment. This is the exact class of bug issue #593
    # exists to prevent (an image resolving a newer release than the lock).
    mismatched = sorted(
        name for name in set(single) & image_names if single[name] != image_pins[name]
    )

    # Missing: pinned for the image (no marker, or a marker true for it) yet
    # absent. A package whose every marker is false for the image is expected
    # to be absent and is not listed.
    lock_only = sorted(applicable - image_names)

    # Image-only: installed although the lock pins no version of it for the
    # image's environment, and not explicitly allowed (the editable workspace
    # members and pip's bootstrap package).
    image_only = sorted((image_names - applicable) - allowed_image_only)

    ok = True

    if invalid:
        ok = False
        print("INVALID MARKER (lock pin whose marker packaging cannot parse or evaluate):")
        for line in invalid:
            print(f"  {line}")

    if ambiguous:
        ok = False
        print("AMBIGUOUS LOCK PINS (several pinned versions have markers true for the image):")
        for name in ambiguous:
            print(f"  {name}: lock={','.join(sorted(pinned_for_image[name]))}")

    if mismatched:
        ok = False
        print("VERSION MISMATCH (image installs a different version than uv.lock pins for it):")
        for name in mismatched:
            print(f"  {name}: lock={single[name]} image={image_pins[name]}")

    if lock_only:
        ok = False
        print("MISSING FROM IMAGE (lock pins it for the image, image did not install it):")
        for name in lock_only:
            print(f"  {name}=={','.join(sorted(pinned_for_image[name]))}")

    if image_only:
        ok = False
        print("UNEXPECTED IN IMAGE (not pinned for the image's environment, not in --allow):")
        for name in image_only:
            print(f"  {name}=={image_pins[name]}")

    if ok:
        print(
            f"OK: image matches uv.lock ({len(lock_names)} pinned packages checked, "
            f"{len(applicable)} pinned for the image's environment)"
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
