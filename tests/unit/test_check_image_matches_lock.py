"""Unit tests for scripts/check_image_matches_lock.py (issue #593).

The script lives under scripts/, not inside a package, so it is loaded by
path rather than imported. No image build or stack is needed: `load_pins` reads
plain requirements-style text files that the tests write to `tmp_path`, and
`main` is driven end to end through `sys.argv` with those files, a `pip inspect`
shaped JSON file holding the image's marker environment, plus captured stdout,
pinning the exact drift messages an image-vs-lock mismatch prints.

The image environments below are written out in full. `EXOTIC` holds, for each
of the eleven PEP 508 variables, a value no host running this suite has, and
`test_main_reads_every_marker_variable_from_the_image` puts a marker on each
variable that is true only for that value, so a pass proves every variable was
read from the image's environment, not the host's.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "check_image_matches_lock.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("check_image_matches_lock", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_image_matches_lock"] = module
    spec.loader.exec_module(module)
    return module


# --- normalize_name: PEP 503 equivalence ------------------------------------


def test_normalize_name_folds_case(script):
    assert script.normalize_name("Foo_Bar") == script.normalize_name("foo-bar")


def test_normalize_name_treats_dot_underscore_dash_as_equivalent(script):
    assert script.normalize_name("pdfminer.six") == script.normalize_name("pdfminer-six")
    assert script.normalize_name("pdfminer_six") == script.normalize_name("pdfminer-six")


def test_normalize_name_collapses_runs_of_separators(script):
    # PEP 503 treats any run of -, _, . as a single separator.
    assert script.normalize_name("foo__bar..baz") == "foo-bar-baz"


def test_normalize_name_exact_value(script):
    assert script.normalize_name("Foo_Bar") == "foo-bar"


# --- parse_requirement_line ---------------------------------------------


def test_parse_requirement_line_simple_pin(script):
    assert script.parse_requirement_line("httpx==0.28.1") == ("httpx", "0.28.1", None)


def test_parse_requirement_line_with_marker(script):
    parsed = script.parse_requirement_line("colorama==0.4.6 ; sys_platform == 'win32'")
    assert parsed == ("colorama", "0.4.6", "sys_platform == 'win32'")


def test_parse_requirement_line_normalizes_name(script):
    name, version, marker = script.parse_requirement_line("Foo_Bar==1.2.3")
    assert name == "foo-bar"
    assert version == "1.2.3"
    assert marker is None


def test_parse_requirement_line_blank_returns_none(script):
    assert script.parse_requirement_line("") is None
    assert script.parse_requirement_line("   ") is None


def test_parse_requirement_line_comment_returns_none(script):
    assert script.parse_requirement_line("# this is a comment") is None


def test_parse_requirement_line_no_pin_returns_none(script):
    # A line with no "==" (e.g. a bare package name or a VCS url) is not a pin.
    assert script.parse_requirement_line("some-package") is None


# --- load_pins ---------------------------------------------------------


def test_load_pins_returns_every_pin_with_its_marker_in_file_order(script, tmp_path):
    reqs = tmp_path / "reqs.txt"
    reqs.write_text(
        "httpx==0.28.1\n# a comment\n\ncolorama==0.4.6 ; sys_platform == 'win32'\nFoo_Bar==1.2.3\n"
    )
    assert script.load_pins(reqs) == [
        ("httpx", "0.28.1", None),
        ("colorama", "0.4.6", "sys_platform == 'win32'"),
        ("foo-bar", "1.2.3", None),
    ]


def test_load_pins_keeps_both_pins_of_a_package_forked_by_marker(script, tmp_path):
    # The defect this keeps fixed: a name-keyed dict kept only the last fork.
    reqs = tmp_path / "reqs.txt"
    reqs.write_text(
        "cffi==2.0.0 ; python_full_version < '3.15'\ncffi==2.1.1 ; python_full_version >= '3.15'\n"
    )
    assert script.load_pins(reqs) == [
        ("cffi", "2.0.0", "python_full_version < '3.15'"),
        ("cffi", "2.1.1", "python_full_version >= '3.15'"),
    ]


# --- main(): end-to-end drift detection ---------------------------------


def _write(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n")
    return path


# The marker environment of the python:3.12-slim based ai-orchestrator image on
# x86_64, every PEP 508 variable written out.
LINUX_312 = {
    "implementation_name": "cpython",
    "implementation_version": "3.12.16",
    "os_name": "posix",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "platform_release": "6.8.0-111-generic",
    "platform_system": "Linux",
    "platform_version": "#111-Ubuntu SMP PREEMPT_DYNAMIC",
    "python_full_version": "3.12.16",
    "python_version": "3.12",
    "sys_platform": "linux",
}


# The eleven PEP 508 marker variables, written out rather than read from
# packaging, so a variable the script stops reading from the image shows here.
PEP_508_VARIABLES = (
    "implementation_name",
    "implementation_version",
    "os_name",
    "platform_machine",
    "platform_python_implementation",
    "platform_release",
    "platform_system",
    "platform_version",
    "python_full_version",
    "python_version",
    "sys_platform",
)

# An image environment no host running this suite has, variable by variable.
EXOTIC = {
    "implementation_name": "graalpy",
    "implementation_version": "9.9.9",
    "os_name": "java",
    "platform_machine": "riscv64",
    "platform_python_implementation": "GraalVM",
    "platform_release": "0.0-exotic",
    "platform_system": "Haiku",
    "platform_version": "exotic-build-1",
    "python_full_version": "3.99.1",
    "python_version": "3.99",
    "sys_platform": "haiku",
}


def test_fixture_environments_cover_exactly_the_pep_508_variables():
    assert set(LINUX_312) == set(EXOTIC) == set(PEP_508_VARIABLES)
    assert len(PEP_508_VARIABLES) == 11


def _py(full_version):
    """LINUX_312 at another interpreter version."""
    return {
        **LINUX_312,
        "implementation_version": full_version,
        "python_full_version": full_version,
        "python_version": ".".join(full_version.split(".")[:2]),
    }


def _inspect(tmp_path, environment):
    """A `pip inspect` shaped dump whose `environment` object is the given one."""
    path = tmp_path / "inspect.json"
    path.write_text(
        json.dumps(
            {"version": "1", "pip_version": "25.0", "installed": [], "environment": environment}
        )
    )
    return path


def _ok(checked, pinned_for_image):
    return (
        f"OK: image matches uv.lock ({checked} pinned packages checked, "
        f"{pinned_for_image} pinned for the image's environment)"
    )


def _run_main(script, monkeypatch, argv, environment=None):
    """Run main() with argv; unless argv names --image-inspect, add one holding
    `environment` (LINUX_312 by default), written next to the first input file."""
    if "--image-inspect" not in argv:
        inspect = _inspect(Path(argv[0]).parent, environment or LINUX_312)
        argv = [*argv, "--image-inspect", str(inspect)]
    monkeypatch.setattr(sys, "argv", ["check_image_matches_lock.py", *argv])
    return script.main()


def test_main_matching_sets_pass(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", "pyjwt==2.13.0"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1", "pyjwt==2.13.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert _ok(2, 2) in out


def test_main_normalizes_names_across_sides(script, tmp_path, monkeypatch, capsys):
    # Lock pins the dotted spelling, image reports the hyphenated one (a real
    # pip-vs-uv rendering difference cited in the script's own docstring).
    lock = _write(tmp_path, "lock.txt", ["pdfminer.six==20251230"])
    image = _write(tmp_path, "image.txt", ["pdfminer-six==20251230"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "OK" in out


def test_main_version_mismatch_fails_with_exact_message(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.27.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "VERSION MISMATCH (image installs a different version than uv.lock pins for it):" in out
    assert "  httpx: lock=0.28.1 image=0.27.0" in out


def test_main_missing_from_image_fails_with_exact_message(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", "pyjwt==2.13.0"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "MISSING FROM IMAGE (lock pins it for the image, image did not install it):" in out
    assert "  pyjwt==2.13.0" in out


def test_main_unexpected_in_image_fails_with_exact_message(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1", "requests==2.32.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "UNEXPECTED IN IMAGE (not pinned for the image's environment, not in --allow):" in out
    assert "  requests==2.32.0" in out


def test_main_allow_tolerates_editable_and_pip_packages(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(
        tmp_path,
        "image.txt",
        ["httpx==0.28.1", "herd-acl==0.3.0.dev0", "herd-common==0.3.0.dev0", "pip==24.0"],
    )

    exit_code = _run_main(
        script,
        monkeypatch,
        [
            str(lock),
            str(image),
            "--allow",
            "herd-acl",
            "--allow",
            "herd-common",
            "--allow",
            "pip",
        ],
    )

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "OK" in out


def test_main_allow_normalizes_name_before_matching(script, tmp_path, monkeypatch, capsys):
    # --allow is matched through the same PEP 503 normalization as everything
    # else, so an underscored --allow value still tolerates a hyphenated
    # image-only package name.
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1", "herd-acl==0.3.0.dev0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image), "--allow", "herd_acl"])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "OK" in out


def test_main_marker_excluded_package_is_not_expected_in_image(
    script, tmp_path, monkeypatch, capsys
):
    # colorama is win32-only in the lock export; a Linux image legitimately
    # lacks it, and that must not be reported as MISSING FROM IMAGE.
    lock = _write(
        tmp_path,
        "lock.txt",
        ["httpx==0.28.1", "colorama==0.4.6 ; sys_platform == 'win32'"],
    )
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert _ok(2, 1) in out
    assert "colorama" not in out


def test_main_marker_free_lock_only_package_still_fails(script, tmp_path, monkeypatch, capsys):
    # Without a marker, a lock-only package is unexplained drift, not an
    # expected platform exclusion, and must still fail.
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", "pyjwt==2.13.0"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "MISSING FROM IMAGE (lock pins it for the image, image did not install it):" in out
    assert "  pyjwt==2.13.0" in out


def test_main_reports_multiple_drift_categories_together(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", "pyjwt==2.13.0"])
    image = _write(tmp_path, "image.txt", ["httpx==0.27.0", "requests==2.32.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "VERSION MISMATCH" in out
    assert "MISSING FROM IMAGE" in out
    assert "UNEXPECTED IN IMAGE" in out


# --- main(): pins forked by environment marker ------------------------------
#
# The lock may pin one package at several versions under disjoint markers; the
# image must hold exactly the version whose marker is true for the image's
# environment, read from its `pip inspect` dump.

_CFFI_FORKS = [
    "cffi==2.0.0 ; python_full_version < '3.15' and platform_python_implementation != 'PyPy'",
    "cffi==2.1.1 ; python_full_version >= '3.15' and platform_python_implementation != 'PyPy'",
]


@pytest.mark.parametrize(
    ("environment", "installed"),
    [(LINUX_312, "2.0.0"), (_py("3.15.0"), "2.1.1")],
    ids=["below-fork", "above-fork"],
)
def test_main_two_forks_pass_when_image_holds_its_own_fork(
    script, tmp_path, monkeypatch, capsys, environment, installed
):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", *_CFFI_FORKS])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1", f"cffi=={installed}"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)], environment)

    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert _ok(2, 2) in out


@pytest.mark.parametrize(
    ("environment", "installed", "expected"),
    [
        (LINUX_312, "2.1.1", "2.0.0"),
        (_py("3.15.0"), "2.0.0", "2.1.1"),
        (LINUX_312, "2.0.5", "2.0.0"),
        (_py("3.15.0"), "2.0.5", "2.1.1"),
    ],
    ids=["false-fork-below", "false-fork-above", "neither-below", "neither-above"],
)
def test_main_two_forks_fail_when_image_holds_another_version(
    script, tmp_path, monkeypatch, capsys, environment, installed, expected
):
    # Holding the version of the fork whose marker is FALSE for the image is
    # drift as much as holding a version the lock never names.
    lock = _write(tmp_path, "lock.txt", _CFFI_FORKS)
    image = _write(tmp_path, "image.txt", [f"cffi=={installed}"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)], environment)

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "VERSION MISMATCH (image installs a different version than uv.lock pins for it):",
        f"  cffi: lock={expected} image={installed}",
    ]


_THREE_FORKS = [
    "numpy==1.26.4 ; python_full_version < '3.12'",
    "numpy==2.2.6 ; python_full_version >= '3.12' and python_full_version < '3.13'",
    "numpy==2.3.5 ; python_full_version >= '3.13'",
]
_THREE_FORK_ENVS = {"1.26.4": "3.11.9", "2.2.6": "3.12.16", "2.3.5": "3.13.1"}


@pytest.mark.parametrize(
    ("pinned", "installed"),
    [(p, i) for p in _THREE_FORK_ENVS for i in _THREE_FORK_ENVS],
)
def test_main_three_forks_pass_only_on_the_image_fork(
    script, tmp_path, monkeypatch, capsys, pinned, installed
):
    lock = _write(tmp_path, "lock.txt", _THREE_FORKS)
    image = _write(tmp_path, "image.txt", [f"numpy=={installed}"])

    exit_code = _run_main(
        script, monkeypatch, [str(lock), str(image)], _py(_THREE_FORK_ENVS[pinned])
    )

    out = capsys.readouterr().out
    if installed == pinned:
        assert exit_code == 0, out
        assert out.startswith("OK: ")
    else:
        assert exit_code == 1
        assert f"  numpy: lock={pinned} image={installed}" in out.splitlines()


def test_main_forked_package_absent_from_image_fails(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", *_CFFI_FORKS])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "MISSING FROM IMAGE (lock pins it for the image, image did not install it):",
        "  cffi==2.0.0",
    ]


def test_main_marker_true_for_image_package_absent_fails(script, tmp_path, monkeypatch, capsys):
    # Stricter than before marker evaluation: a marker that is true for the image
    # no longer excuses the package's absence.
    lock = _write(
        tmp_path,
        "lock.txt",
        ["httpx==0.28.1", "uvloop==0.22.1 ; sys_platform != 'win32' and sys_platform != 'cygwin'"],
    )
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "MISSING FROM IMAGE (lock pins it for the image, image did not install it):",
        "  uvloop==0.22.1",
    ]


def test_main_marker_false_for_image_package_present_fails(script, tmp_path, monkeypatch, capsys):
    # The lock names colorama, but only for win32: a Linux image holding it
    # installed something the lock does not pin for it.
    lock = _write(tmp_path, "lock.txt", ["colorama==0.4.6 ; sys_platform == 'win32'"])
    image = _write(tmp_path, "image.txt", ["colorama==0.4.6"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "UNEXPECTED IN IMAGE (not pinned for the image's environment, not in --allow):",
        "  colorama==0.4.6",
    ]


def test_main_evaluates_markers_against_the_image_not_the_host(
    script, tmp_path, monkeypatch, capsys
):
    # A win32 image: colorama is pinned for it and uvloop is not, the reverse of
    # any Linux host this suite runs on.
    lock = _write(
        tmp_path,
        "lock.txt",
        [
            "colorama==0.4.6 ; sys_platform == 'win32'",
            "uvloop==0.22.1 ; sys_platform != 'win32' and sys_platform != 'cygwin'",
        ],
    )
    image = _write(tmp_path, "image.txt", ["colorama==0.4.6"])
    windows = {**LINUX_312, "os_name": "nt", "platform_system": "Windows", "sys_platform": "win32"}

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)], windows)

    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert _ok(2, 1) in out


@pytest.mark.parametrize("variable", PEP_508_VARIABLES)
def test_main_reads_every_marker_variable_from_the_image(
    script, tmp_path, monkeypatch, capsys, variable
):
    # The marker is true only for EXOTIC's value of the variable, which no host
    # has: if the script took this one variable from the host, the pin would not
    # apply and the installed package would be reported UNEXPECTED.
    lock = _write(tmp_path, "lock.txt", [f"probe==1.0 ; {variable} == '{EXOTIC[variable]}'"])
    image = _write(tmp_path, "image.txt", ["probe==1.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)], EXOTIC)

    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert out.splitlines() == [_ok(1, 1)]


@pytest.mark.parametrize(
    "lines",
    [
        ["cffi==2.0.0", "cffi==2.1.1 ; sys_platform == 'linux'"],
        ["cffi==2.1.1 ; sys_platform == 'linux'", "cffi==2.0.0"],
    ],
    ids=["unmarked-first", "marked-first"],
)
def test_main_unmarked_pin_beside_a_true_marked_pin_is_ambiguous(
    script, tmp_path, monkeypatch, capsys, lines
):
    lock = _write(tmp_path, "lock.txt", lines)
    image = _write(tmp_path, "image.txt", ["cffi==2.0.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "AMBIGUOUS LOCK PINS (several pinned versions have markers true for the image):",
        "  cffi: lock=2.0.0,2.1.1",
    ]


def test_main_one_version_under_two_true_markers_is_one_pin(script, tmp_path, monkeypatch, capsys):
    lock = _write(
        tmp_path,
        "lock.txt",
        ["cffi==2.0.0 ; sys_platform == 'linux'", "cffi==2.0.0 ; os_name == 'posix'"],
    )
    image = _write(tmp_path, "image.txt", ["cffi==2.0.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert out.splitlines() == [_ok(1, 1)]


def test_main_overlapping_markers_at_two_versions_fail_as_ambiguous(
    script, tmp_path, monkeypatch, capsys
):
    lock = _write(
        tmp_path,
        "lock.txt",
        ["cffi==2.0.0 ; python_full_version < '3.15'", "cffi==2.1.1 ; sys_platform == 'linux'"],
    )
    image = _write(tmp_path, "image.txt", ["cffi==2.0.0"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "AMBIGUOUS LOCK PINS (several pinned versions have markers true for the image):",
        "  cffi: lock=2.0.0,2.1.1",
    ]


@pytest.mark.parametrize(
    "marker",
    [
        "python_full_version < '3.15' and",
        "bogus_variable == 'x'",
        "extras == 'x'",
        "os_name ~= 'posix'",
    ],
    ids=[
        "unparsable",
        "unknown-variable-parse-error",
        "undefined-variable-at-evaluation",
        "undefined-comparison",
    ],
)
def test_main_invalid_marker_fails_closed_with_a_message(
    script, tmp_path, monkeypatch, capsys, marker
):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1", f"cffi==2.0.0 ; {marker}"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image)])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "INVALID MARKER (lock pin whose marker packaging cannot parse or evaluate):",
        f"  cffi==2.0.0 ; {marker}",
    ]


# --- main(): the image environment file -------------------------------------


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json", "is not JSON (Expecting value)"),
        (json.dumps({"installed": []}), "has no `environment` object"),
        (json.dumps(["environment"]), "has no `environment` object"),
        (json.dumps({"environment": "linux"}), "has no `environment` object"),
    ],
    ids=["not-json", "no-environment", "top-level-not-an-object", "environment-not-an-object"],
)
def test_main_unreadable_image_environment_fails_before_comparing(
    script, tmp_path, monkeypatch, capsys, content, message
):
    # A missing variable would be filled from the host by packaging, judging the
    # image by the host's platform, so the check refuses to run on it.
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])
    inspect = tmp_path / "inspect.json"
    inspect.write_text(content)

    exit_code = _run_main(
        script, monkeypatch, [str(lock), str(image), "--image-inspect", str(inspect)]
    )

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [f"IMAGE ENVIRONMENT UNREADABLE: {inspect} {message}"]


@pytest.mark.parametrize("variable", PEP_508_VARIABLES)
@pytest.mark.parametrize(
    "spoil",
    [
        ("missing", lambda env, v: {k: x for k, x in env.items() if k != v}),
        ("null", lambda env, v: {**env, v: None}),
        ("number", lambda env, v: {**env, v: 3}),
    ],
    ids=lambda s: s[0],
)
def test_main_environment_missing_or_non_string_variable_fails(
    script, tmp_path, monkeypatch, capsys, variable, spoil
):
    # Each of the eleven: packaging would fill a missing one from the host.
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])
    inspect = tmp_path / "inspect.json"
    inspect.write_text(json.dumps({"environment": spoil[1](LINUX_312, variable)}))

    exit_code = _run_main(
        script, monkeypatch, [str(lock), str(image), "--image-inspect", str(inspect)]
    )

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        f"IMAGE ENVIRONMENT UNREADABLE: {inspect} `environment` lacks string values for: {variable}"
    ]


def test_main_requires_the_image_inspect_file(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", ["httpx==0.28.1"])
    image = _write(tmp_path, "image.txt", ["httpx==0.28.1"])
    monkeypatch.setattr(sys, "argv", ["check_image_matches_lock.py", str(lock), str(image)])

    with pytest.raises(SystemExit) as exc:
        script.main()

    assert exc.value.code == 2
    assert "the following arguments are required: --image-inspect" in capsys.readouterr().err


# --- main(): the real export that surfaced the forked-pin defect --------------

# Every marked line of `uv export --package herd-ai-orchestrator` for the lock of
# Dependabot's cryptography 51.0.0 bump, with two unmarked neighbours.
_REAL_EXPORT = [
    "cffi==2.0.0 ; python_full_version < '3.15' and platform_python_implementation != 'PyPy'",
    "cffi==2.1.1 ; python_full_version >= '3.15' and platform_python_implementation != 'PyPy'",
    "colorama==0.4.6 ; sys_platform == 'win32'",
    "cryptography==51.0.0",
    "httpcore2==2.17.0 ; sys_platform != 'emscripten'",
    "httpx2-jsfetch==1.0 ; sys_platform == 'emscripten'",
    "pycparser==3.0 ; implementation_name != 'PyPy' and platform_python_implementation != 'PyPy'",
    "truststore==0.10.4 ; sys_platform != 'emscripten'",
    "uvloop==0.22.1 ; platform_python_implementation != 'PyPy' and sys_platform != 'cygwin'"
    " and sys_platform != 'win32'",
    "zipp==3.23.0",
]
# What a CPython 3.12 Linux image installs from it.
_REAL_IMAGE = [
    "cffi==2.0.0",
    "cryptography==51.0.0",
    "httpcore2==2.17.0",
    "pip==25.0",
    "pycparser==3.0",
    "truststore==0.10.4",
    "uvloop==0.22.1",
    "zipp==3.23.0",
]


def test_main_real_forked_export_passes_on_a_312_linux_image(script, tmp_path, monkeypatch, capsys):
    lock = _write(tmp_path, "lock.txt", _REAL_EXPORT)
    image = _write(tmp_path, "image.txt", _REAL_IMAGE)

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image), "--allow", "pip"])

    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert out.splitlines() == [_ok(9, 7)]


def test_main_real_forked_export_fails_on_the_false_cffi_fork(
    script, tmp_path, monkeypatch, capsys
):
    lock = _write(tmp_path, "lock.txt", _REAL_EXPORT)
    image = _write(
        tmp_path, "image.txt", ["cffi==2.1.1" if p == "cffi==2.0.0" else p for p in _REAL_IMAGE]
    )

    exit_code = _run_main(script, monkeypatch, [str(lock), str(image), "--allow", "pip"])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert out.splitlines() == [
        "VERSION MISMATCH (image installs a different version than uv.lock pins for it):",
        "  cffi: lock=2.0.0 image=2.1.1",
    ]
