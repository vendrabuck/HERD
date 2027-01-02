"""Tests for the recipe-package validator and its internal endpoint (issue #28 phase 1).

Covers the AST-based structural section (the validator never imports the
package in-process), the stricter generated-recipe policy contract
(supports_dry_run required, stdlib-only, no inline credentials, no _deps or
requirements.txt), the sandboxed dry-run lifecycle including instance_ref
threading, the keyed destroy step (issue #937), and driver-level failure
verdicts, decode errors and the size cap,
temp-dir cleanup, the real drivers/mock_hypervisor package end to end, and
the internal route (auth wording, unsupported connection type, report shape).
"""

import ast
import base64
import io
import json
import tarfile
import tempfile
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from app.config import settings
from app.main import app
from app.services import driver_structure
from app.services.driver_sandbox import ANSWER_UNPARSABLE_ERROR
from app.services.package_validator import (
    KEYED_DESTROY_STEP,
    PackageDecodeError,
    validate_package,
)
from app.services.recipe_result import (
    FIELD_DATA_MAX_DEPTH,
    REPORT_MAX_DEPTH,
    field_data_problem,
    output_shape_problem,
    transcript_object_rows,
)
from httpx import ASGITransport, AsyncClient

GOOD_METADATA = {
    "name": "test-recipe",
    "version": "1.0.0",
    "connection_type": "Hypervisor",
    "supports_dry_run": True,
}

GOOD_DRIVER = '''
"""A well-behaved generated recipe used as the validator's known-good input."""


class Driver:
    def __init__(self, context):
        self.context = context
        self.dry_run = bool(context.get("dry_run", False))

    @classmethod
    def config_schema(cls):
        return {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "additionalProperties": False,
        }

    def login(self):
        return {"success": True, "simulated": self.dry_run}

    def logout(self):
        return {"success": True}

    def create_instance(self, **_):
        ref = "sim-" + str(self.context.get("HERD_request_id", ""))[:8]
        return {
            "success": True,
            "instance_ref": ref,
            "field_data": {"management_ip": "192.0.2.10"},
        }

    def status(self):
        return {"success": True, "state": "simulated"}

    def destroy_instance(self, instance_ref=None, **_):
        return {"success": True, "received_ref": instance_ref}
'''


def make_package_b64(files: dict[str, str]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return base64.b64encode(buf.getvalue()).decode()


def good_package_b64(**overrides) -> str:
    files = {
        "driver.py": GOOD_DRIVER,
        "driver_metadata.json": json.dumps(GOOD_METADATA),
    }
    files.update(overrides)
    return make_package_b64(files)


def run(package_b64: str, connection_type: str = "Hypervisor") -> dict:
    return validate_package(package_b64, "package.zip", connection_type)


# --- happy path ---


def test_good_package_is_valid_across_all_sections():
    report = run(good_package_b64())
    assert report["structural"] == {"passed": True, "errors": []}
    assert report["policy"] == {"passed": True, "errors": []}
    assert report["schema"]["present"] is True
    assert report["schema"]["schema"]["additionalProperties"] is False
    assert report["dry_run"]["passed"] is True
    assert report["valid"] is True

    actions = [m["action"] for m in report["dry_run"]["methods"]]
    assert actions == [
        "login",
        "create_instance",
        "status",
        "destroy_instance",
        "destroy_instance (no instance_ref)",
        "logout",
    ]
    assert KEYED_DESTROY_STEP == "destroy_instance (no instance_ref)"
    assert all(m["passed"] for m in report["dry_run"]["methods"])


def test_dry_run_threads_instance_ref_from_create_to_destroy():
    report = run(good_package_b64())
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    ref = by_action["create_instance"]["output"]["instance_ref"]
    assert ref.startswith("sim-")
    assert by_action["destroy_instance"]["output"]["received_ref"] == ref
    # The keyed step passes instance_ref=None explicitly, the consumer's shape.
    assert by_action[KEYED_DESTROY_STEP]["output"]["received_ref"] is None


def test_schema_is_optional_and_does_not_gate_validity():
    driver_no_schema = GOOD_DRIVER.replace("@classmethod", "@staticmethod").replace(
        "def config_schema(cls):", "def _not_a_schema():"
    )
    report = run(good_package_b64(**{"driver.py": driver_no_schema}))
    assert report["schema"]["present"] is False
    assert report["valid"] is True


def test_repo_mock_hypervisor_package_validates():
    mock_dir = Path(__file__).parents[3] / "drivers" / "mock_hypervisor"
    files = {p.name: p.read_text() for p in mock_dir.iterdir() if p.is_file()}
    report = run(make_package_b64(files))
    assert report["structural"]["errors"] == []
    assert report["policy"]["errors"] == []
    assert report["valid"] is True, report["dry_run"]
    # The mock's keyed destroy names the same instance its create named.
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    keyed = by_action[KEYED_DESTROY_STEP]["output"]
    assert keyed["keyed"] is True
    assert keyed["instance_ref"] == by_action["create_instance"]["output"]["instance_ref"]


# --- structural section (AST only, never imported) ---


def test_missing_driver_py_fails_structural():
    report = run(make_package_b64({"driver_metadata.json": json.dumps(GOOD_METADATA)}))
    assert report["valid"] is False
    assert report["structural"]["errors"] == ["Missing driver.py at package root"]
    assert report["dry_run"]["error"] == "not run"


def test_missing_required_method_fails_structural():
    broken = GOOD_DRIVER.replace("def destroy_instance", "def destroy_instance_typo")
    report = run(good_package_b64(**{"driver.py": broken}))
    assert report["valid"] is False
    assert report["structural"]["errors"] == [
        "Driver class is missing required method: destroy_instance"
    ]


def test_unparseable_driver_py_fails_structural():
    report = run(good_package_b64(**{"driver.py": "class Driver(:\n    pass"}))
    assert report["valid"] is False
    assert len(report["structural"]["errors"]) == 1
    assert report["structural"]["errors"][0].startswith("driver.py failed to parse")


def test_missing_driver_class_fails_structural():
    report = run(good_package_b64(**{"driver.py": "class NotADriver:\n    pass"}))
    assert report["structural"]["errors"] == ["driver.py must define a class named Driver"]


def test_driver_not_bound_by_a_top_level_class_fails_structural():
    """The load path's rule, through the one shared check (issue #1114)."""
    driver = GOOD_DRIVER.replace("class Driver:", "class _Impl:") + "\nDriver = _Impl\n"
    report = run(good_package_b64(**{"driver.py": driver}))
    assert report["structural"]["errors"] == [
        "driver.py must define Driver with a plain top-level class statement"
    ]


def test_methods_inherited_from_a_base_in_driver_py_pass_structural():
    """A Driver inheriting the required methods from a top-level base class in
    driver.py passes the shared check (the import-based load check always
    accepted it; the validator's own copy used to refuse it) and runs green."""
    driver = GOOD_DRIVER.replace("class Driver:", "class _Base:") + (
        "\n\nclass Driver(_Base):\n    pass\n"
    )
    report = run(good_package_b64(**{"driver.py": driver}))
    assert report["structural"] == {"passed": True, "errors": []}
    assert report["valid"] is True


def test_structural_failure_never_executes_the_package(tmp_path):
    # A package whose import would create a sentinel file. The validator is
    # AST-only and must skip the sandbox for a structurally broken package,
    # so the sentinel must not exist afterward.
    sentinel = tmp_path / "executed.flag"
    trojan = f'open(r"{sentinel}", "w").write("ran")\nclass NotADriver:\n    pass\n'
    report = run(good_package_b64(**{"driver.py": trojan}))
    assert report["valid"] is False
    assert not sentinel.exists()


# --- policy section (the stricter generated-recipe contract) ---


def test_missing_metadata_fails_policy():
    report = run(make_package_b64({"driver.py": GOOD_DRIVER}))
    assert "driver_metadata.json is required for generated recipes" in report["policy"]["errors"]
    assert report["valid"] is False


def test_metadata_the_json_parser_refuses_reports_the_parser_message():
    """The parse position is the drafting loop's repair signal, so a JSON syntax error
    keeps the parser's message."""
    report = run(good_package_b64(**{"driver_metadata.json": "{not json"}))
    assert report["policy"]["errors"] == [
        "driver_metadata.json failed to parse: "
        "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    ]
    assert report["valid"] is False


# A metadata file that is not UTF-8, one nested deeper than the JSON parser allows
# (built as a string, so the test never builds the deep object), and a directory in
# the file's place: each is reported by class name, with the exception's text in the
# log message and not in the report. The deep case's text is the part every supported
# interpreter shares: 3.12 says `maximum recursion depth exceeded while decoding a JSON
# array ...`, 3.14 says `Stack overflow (used <n> kB) while decoding a JSON array ...`.
_UNREADABLE_METADATA = [
    pytest.param(
        {"driver_metadata.json": b"\xff\xfe{}"},
        "UnicodeDecodeError",
        "codec can't decode",
        id="not_utf8",
    ),
    pytest.param(
        {"driver_metadata.json": "[" * 100_000 + "]" * 100_000},
        "RecursionError",
        "while decoding a JSON array",
        id="nested_too_deep",
    ),
    pytest.param(
        {"driver_metadata.json/": ""},
        "IsADirectoryError",
        "Is a directory",
        id="a_directory",
    ),
]


def _package_with(files: dict[str, str | bytes]) -> str:
    return make_package_b64({"driver.py": GOOD_DRIVER, **files})


@pytest.mark.parametrize("files, class_name, text", _UNREADABLE_METADATA)
def test_metadata_that_cannot_be_read_is_reported_by_class_name(files, class_name, text, caplog):
    with caplog.at_level("WARNING", logger="app.services.package_validator"):
        report = run(_package_with(files))

    assert report["valid"] is False
    assert report["structural"] == {"passed": True, "errors": []}
    assert report["policy"]["errors"] == [f"driver_metadata.json failed to parse: {class_name}"]
    assert report["dry_run"]["error"] == "not run"
    serialized = json.dumps(report)
    assert text not in serialized
    assert tempfile.gettempdir() not in serialized
    (logged,) = [r.getMessage() for r in caplog.records if class_name in r.getMessage()]
    assert logged.endswith(" characters)") and text not in logged


@pytest.mark.parametrize(
    "files, structural, policy",
    [
        pytest.param(
            {"driver.py": GOOD_DRIVER, "helper.py/": ""},
            [],
            ["helper.py: failed to parse: IsADirectoryError"],
            id="helper_py",
        ),
        pytest.param(
            {"driver.py/": ""},
            ["driver.py failed to parse: IsADirectoryError"],
            ["driver.py: failed to parse: IsADirectoryError"],
            id="driver_py",
        ),
    ],
)
def test_a_python_file_that_cannot_be_read_is_reported_by_class_name(
    files, structural, policy, caplog
):
    """A `.py` path that is a directory fails its read with an OSError: both sections
    report the class name, and one log line per file tells the failure by class and errno."""
    package = make_package_b64({**files, "driver_metadata.json": json.dumps(GOOD_METADATA)})
    with caplog.at_level("WARNING", logger="app.services.package_validator"):
        report = run(package)

    assert report["valid"] is False
    assert report["structural"]["errors"] == structural
    assert report["policy"]["errors"] == policy
    serialized = json.dumps(report)
    assert "Is a directory" not in serialized
    assert tempfile.gettempdir() not in serialized
    (logged,) = [r.getMessage() for r in caplog.records if "IsADirectoryError" in r.getMessage()]
    assert ".py file " in logged and "(IsADirectoryError EISDIR, " in logged
    assert "Is a directory" not in logged


def test_supports_dry_run_false_fails_policy():
    meta = dict(GOOD_METADATA, supports_dry_run=False)
    report = run(good_package_b64(**{"driver_metadata.json": json.dumps(meta)}))
    assert any("supports_dry_run: true" in e for e in report["policy"]["errors"])
    assert report["valid"] is False


def test_non_stdlib_import_fails_policy():
    driver = "import requests\n" + GOOD_DRIVER
    report = run(good_package_b64(**{"driver.py": driver}))
    assert any(
        "'requests' is neither standard library nor package-local" in e
        for e in report["policy"]["errors"]
    )
    assert report["valid"] is False


def test_package_local_import_is_allowed():
    driver = "import helpers\n" + GOOD_DRIVER
    report = run(good_package_b64(**{"driver.py": driver, "helpers.py": "VALUE = 1\n"}))
    assert report["policy"]["errors"] == []
    assert report["valid"] is True


def test_deps_dir_and_requirements_fail_policy():
    report = run(
        good_package_b64(**{"_deps/vendored.py": "x = 1\n", "requirements.txt": "requests\n"})
    )
    errors = report["policy"]["errors"]
    assert any("_deps/ vendoring is not allowed" in e for e in errors)
    assert any("requirements.txt is not allowed" in e for e in errors)


@pytest.mark.parametrize(
    "snippet",
    [
        'password = "hunter2"',
        'self.api_token = "abc123"',
        'creds = {"password": "hunter2"}',
        'connect(secret="abc123")',
    ],
)
def test_inline_credential_literal_fails_policy(snippet):
    driver = GOOD_DRIVER + f"\n\ndef _helper():\n    {snippet}\n"
    report = run(good_package_b64(**{"driver.py": driver}))
    assert any("credential-like name" in e for e in report["policy"]["errors"]), (
        snippet,
        report["policy"]["errors"],
    )


@pytest.mark.parametrize(
    "snippet",
    [
        'password = ""',
        'password = context.get("HERD_password")',
        'token = "Bearer " + value',
    ],
)
def test_non_literal_or_empty_credentials_are_allowed(snippet):
    driver = GOOD_DRIVER + f"\n\ndef _helper(context, value):\n    {snippet}\n"
    report = run(good_package_b64(**{"driver.py": driver}))
    assert report["policy"]["errors"] == [], report["policy"]["errors"]


# --- dry-run section ---


def test_method_exception_fails_dry_run():
    broken = GOOD_DRIVER.replace(
        'return {"success": True, "state": "simulated"}',
        'raise RuntimeError("boom")',
    )
    report = run(good_package_b64(**{"driver.py": broken}))
    assert report["structural"]["passed"] is True
    assert report["policy"]["passed"] is True
    assert report["dry_run"]["passed"] is False
    assert report["valid"] is False
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["status"]["passed"] is False
    assert by_action["login"]["passed"] is True
    # The report keeps the exception MESSAGE, not only its class: it is the
    # repair signal the recipe-authoring loop feeds back to the model, and
    # validation runs against a synthetic context with nothing real to leak.
    # The execute path deliberately stores the class name alone (issue #840).
    assert by_action["status"]["error"] == "RuntimeError: boom"


def test_driver_level_failure_verdict_fails_dry_run():
    # Sandbox-level success with an explicit driver-level failure verdict:
    # run-row status is sandbox-level, the driver verdict lives in the output
    # JSON, and validation requires both to agree.
    broken = GOOD_DRIVER.replace(
        'return {"success": True, "state": "simulated"}',
        'return {"success": False, "error": "simulated failure"}',
    )
    report = run(good_package_b64(**{"driver.py": broken}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["status"]["success"] is True
    assert by_action["status"]["passed"] is False
    assert report["valid"] is False


# A recipe written to the pre-#937 contract: destroy assumes it always gets a
# ref. The by-ref step passes; the keyed step must fail validation.
_LEGACY_DESTROY_RAISES = """
    def destroy_instance(self, instance_ref=None, **_):
        return {"success": True, "received_ref": instance_ref.upper()}
"""
_LEGACY_DESTROY_REQUIRED_ARG = """
    def destroy_instance(self, instance_ref):
        if instance_ref is None:
            return {"success": False, "error": "instance_ref is required"}
        return {"success": True, "received_ref": instance_ref}
"""


def _with_destroy(body: str) -> str:
    original = """
    def destroy_instance(self, instance_ref=None, **_):
        return {"success": True, "received_ref": instance_ref}
"""
    assert original in GOOD_DRIVER
    return GOOD_DRIVER.replace(original, body)


@pytest.mark.parametrize(
    "destroy_body, expected_error",
    [
        (_LEGACY_DESTROY_RAISES, "AttributeError: 'NoneType' object has no attribute 'upper'"),
        (
            _LEGACY_DESTROY_REQUIRED_ARG,
            'destroy_instance must return "success": true; the execution consumer '
            "treats a missing or false success as a failed destroy",
        ),
    ],
)
def test_recipe_that_cannot_destroy_without_instance_ref_fails_validation(
    destroy_body, expected_error
):
    report = run(good_package_b64(**{"driver.py": _with_destroy(destroy_body)}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["destroy_instance"]["passed"] is True
    assert by_action[KEYED_DESTROY_STEP]["passed"] is False
    assert by_action[KEYED_DESTROY_STEP]["error"] == expected_error
    assert report["dry_run"]["passed"] is False
    assert report["valid"] is False


# --- every lifecycle step calls the sandbox with the exact arguments (CFG-VAL-6) ---


# The made-up context every step receives, written out but for its per-validation
# request id.
VALIDATION_CONTEXT = {
    "HERD_endpoint": "https://hypervisor.invalid:8006",
    "HERD_username": "herd-validation",
    "HERD_password": "herd-validation-credential",
    "HERD_name": "herd-validation-instance",
    "HERD_image": "validation-image",
    "HERD_cpu": 1,
    "HERD_memory_mb": 512,
}


@pytest.mark.parametrize("failing", [None, "status"], ids=["all_pass", "status_fails"])
def test_every_lifecycle_step_runs_as_a_dry_run_with_the_step_timeout_and_password_keys(
    monkeypatch, failing
):
    """Each of the six steps reaches the sandbox with exactly these keywords: one
    package path for every step, dry_run true, the VALIDATE_DRY_RUN_TIMEOUT_SECONDS
    setting as its timeout (set here to a value no other timeout has), the package's
    metadata, the made-up context with one request id for the whole validation, its
    password as a password key, the step's instance_ref argument, no ports, and the
    sandbox's own dependency install left on. A step the sandbox fails is reported
    failed with the sandbox's error, the report is invalid, and the remaining steps
    still run with the same keywords."""
    import inspect

    from app.services import package_validator
    from app.services.driver_sandbox import execute_driver_method

    monkeypatch.setattr(settings, "validate_dry_run_timeout_seconds", 7)
    signature = inspect.signature(execute_driver_method)
    calls = []

    def spy(*args, **kwargs):
        # Every parameter with its default applied, so a dropped keyword shows up.
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append(dict(bound.arguments))
        if bound.arguments["action"] == failing:
            return {
                "success": False,
                "output": None,
                "error": "status refused by the sandbox",
                "duration_ms": 5,
            }
        return execute_driver_method(*args, **kwargs)

    with patch.object(package_validator, "execute_driver_method", side_effect=spy):
        report = run(good_package_b64())

    methods = {m["action"]: m for m in report["dry_run"]["methods"]}
    ref = methods["create_instance"]["output"]["instance_ref"]
    assert [(c["action"], c["method_kwargs"]) for c in calls] == [
        ("login", None),
        ("create_instance", None),
        ("status", None),
        ("destroy_instance", {"instance_ref": ref}),
        ("destroy_instance", {"instance_ref": None}),
        ("logout", None),
    ]
    driver_path = calls[0]["driver_path"]
    request_id = calls[0]["context"]["HERD_request_id"]
    assert isinstance(driver_path, str) and str(uuid.UUID(request_id)) == request_id
    for c in calls:
        assert c == {
            "driver_path": driver_path,
            "action": c["action"],
            "context": {**VALIDATION_CONTEXT, "HERD_request_id": request_id},
            "port_a": None,
            "port_b": None,
            "method_kwargs": c["method_kwargs"],
            "timeout": 7,
            "dry_run": True,
            "driver_metadata": GOOD_METADATA,
            "password_keys": {"HERD_password"},
            "install_dependencies": True,
        }
    if failing is None:
        assert report["valid"] is True
        assert all(m["passed"] for m in report["dry_run"]["methods"])
    else:
        assert report["valid"] is False
        assert report["dry_run"]["passed"] is False
        assert (methods["status"]["passed"], methods["status"]["error"]) == (
            False,
            "status refused by the sandbox",
        )
        assert [m["action"] for m in report["dry_run"]["methods"] if not m["passed"]] == ["status"]


# --- the validator judges by the consumer's rule (issue #937 review) ---


def test_validator_shares_the_consumer_predicates():
    """One rule, not a copy: the validator and the consumer import the same
    functions, so they cannot drift."""
    from app.services import nats_consumer, package_validator

    assert package_validator.recipe_reported_success is nats_consumer._recipe_reported_success
    assert package_validator.created_instance_ref is nats_consumer._created_instance_ref
    assert package_validator.recipe_session_succeeded is nats_consumer._recipe_session_succeeded
    assert package_validator.field_data_problem is nats_consumer.field_data_problem


_CREATE_RULE_TEXT = (
    'create_instance must return "success": true and a non-empty string "instance_ref"; '
    "the execution consumer treats anything else as a failed create"
)


@pytest.mark.parametrize(
    "create_return",
    [
        # No success key: _method_passed used to call this a pass.
        '{"instance_ref": "sim-1", "field_data": {}}',
        # Success without a usable handle.
        '{"success": True, "field_data": {}}',
        '{"success": True, "instance_ref": "", "field_data": {}}',
        '{"success": True, "instance_ref": 4711, "field_data": {}}',
    ],
)
def test_create_that_the_consumer_would_reject_fails_validation(create_return):
    original = """        return {
            "success": True,
            "instance_ref": ref,
            "field_data": {"management_ip": "192.0.2.10"},
        }"""
    assert original in GOOD_DRIVER
    driver = GOOD_DRIVER.replace(original, f"        return {create_return}")
    report = run(good_package_b64(**{"driver.py": driver}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["create_instance"]["passed"] is False
    assert by_action["create_instance"]["error"] == _CREATE_RULE_TEXT
    assert report["valid"] is False


_FIELD_DATA_RULE_TEXT = (
    'create_instance must return "field_data" as an object, or leave it out or return a '
    'falsy value (null, false, 0, "", or []), which is sent as an empty object; in the '
    "object, nesting may go at most 63 levels deep, no key or string may hold a surrogate "
    "code point, and every number must be finite: it is sent to inventory as UTF-8 JSON, "
    "which can carry neither a surrogate nor a number that is not finite, and inventory "
    "refuses a deeper one; the execution consumer treats anything else as a failed create"
)


@pytest.mark.parametrize(
    ("field_data", "problem"),
    [
        (
            '{"load": float("nan")}',
            'field_data["load"] is a number that is not finite (NaN or Infinity)',
        ),
        (
            '{"load": float("inf")}',
            'field_data["load"] is a number that is not finite (NaN or Infinity)',
        ),
        (
            '{"m": [{"x": float("-inf")}]}',
            'field_data["m"][0]["x"] is a number that is not finite (NaN or Infinity)',
        ),
        ('{"name": "a" + chr(0xD800)}', 'field_data["name"] holds a surrogate code point'),
        ('{"k" + chr(0xD800): "v"}', 'the key field_data["k\\ud800"] holds a surrogate code point'),
        ('{"name": "a" + chr(0xDCFF)}', 'field_data["name"] holds a surrogate code point'),
        ('{"k" + chr(0xDCFF): "v"}', 'the key field_data["k\\udcff"] holds a surrogate code point'),
        (
            # 63 arrays in the object: the 64th level, one past the bound.
            '{"d": ' + "[" * 63 + "1" + "]" * 63 + "}",
            'field_data["d"]' + "[0]" * 7 + "..." + "[0]" * 8 + " is nested deeper than 63 levels",
        ),
        ('["192.0.2.10"]', "field_data is an array, not an object"),
        ('"192.0.2.10"', "field_data is a string, not an object"),
    ],
    ids=[
        "nan",
        "infinity",
        "negative-infinity-nested",
        "surrogate-value",
        "surrogate-key",
        "low-surrogate-value",
        "low-surrogate-key",
        "nested-past-the-bound",
        "array",
        "string",
    ],
)
def test_create_whose_field_data_cannot_be_sent_fails_validation(field_data, problem):
    """DYN-RESULT-5 in the validator (issue #1835): the consumer refuses such a create
    on its first delivery, so a real driver child returning it fails validation with
    the problem named, never quoting the value."""
    original = '"field_data": {"management_ip": "192.0.2.10"},'
    assert original in GOOD_DRIVER
    driver = GOOD_DRIVER.replace(original, f'"field_data": {field_data},')
    report = run(good_package_b64(**{"driver.py": driver}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    expected = f"{problem}; {_FIELD_DATA_RULE_TEXT}"
    if problem.endswith("is nested deeper than 63 levels"):
        # The create's output holds that field_data one level down, so the output is past
        # the report's own bound as well, and is left out.
        expected += (
            "; create_instance returned a value nested deeper than 64 levels; a driver "
            "method must return an object nested at most 64 levels deep"
        )
    assert by_action["create_instance"]["passed"] is False
    assert by_action["create_instance"]["error"] == expected
    assert "192.0.2.10" not in by_action["create_instance"]["error"]
    assert report["valid"] is False
    # The ref was usable, so the destroy still gets it.
    assert by_action["destroy_instance"]["output"]["received_ref"].startswith("sim-")


@pytest.mark.parametrize(
    "field_data",
    [
        '{"name": "a" + chr(0) + "b", "n": 2**63}',
        # 62 arrays in the object: 63 levels, the bound, and the output 64, the report's.
        '{"d": ' + "[" * 62 + "1" + "]" * 62 + "}",
        "None",
        "[]",
    ],
    ids=["nul-and-wide-integer", "nested-to-the-bound", "null", "empty-array"],
)
def test_create_whose_field_data_can_be_sent_passes_validation(field_data):
    original = '"field_data": {"management_ip": "192.0.2.10"},'
    driver = GOOD_DRIVER.replace(original, f'"field_data": {field_data},')
    report = run(good_package_b64(**{"driver.py": driver}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["create_instance"]["passed"] is True
    assert report["valid"] is True


def test_destroy_without_a_success_key_fails_validation():
    report = run(
        good_package_b64(
            **{
                "driver.py": _with_destroy(
                    """
    def destroy_instance(self, instance_ref=None, **_):
        return {"received_ref": instance_ref}
"""
                )
            }
        )
    )
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["destroy_instance"]["passed"] is False
    assert by_action[KEYED_DESTROY_STEP]["passed"] is False
    assert report["valid"] is False


@pytest.mark.parametrize(
    "login_return, passed",
    [
        # A present, falsy success is a failed login for the consumer (issue
        # #1027); _method_passed only refused a literal False.
        ('{"success": 0}', False),
        ('{"success": None}', False),
        ('{"success": False, "error": "auth denied"}', False),
        # A missing key stays a pass on both sides, so a recipe the validator
        # approves is never refused by the consumer on a missing key.
        ('{"session": "abc"}', True),
    ],
)
def test_login_is_judged_by_the_consumer_session_rule(login_return, passed):
    original = """    def login(self):
        return {"success": True, "simulated": self.dry_run}"""
    assert original in GOOD_DRIVER
    driver = GOOD_DRIVER.replace(original, f"    def login(self):\n        return {login_return}")
    report = run(good_package_b64(**{"driver.py": driver}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["login"]["passed"] is passed
    assert report["valid"] is passed


def test_keyed_destroy_step_runs_with_request_id_in_context():
    """The keyed step's only handle is HERD_request_id; a recipe that derives
    its name from it (as create_instance must) passes."""
    body = """
    def destroy_instance(self, instance_ref=None, **_):
        if instance_ref is None:
            request_id = self.context["HERD_request_id"]
            return {"success": True, "keyed_name": "sim-" + request_id[:8]}
        return {"success": True, "received_ref": instance_ref}
"""
    report = run(good_package_b64(**{"driver.py": _with_destroy(body)}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert report["valid"] is True
    assert (
        by_action[KEYED_DESTROY_STEP]["output"]["keyed_name"]
        == by_action["create_instance"]["output"]["instance_ref"]
    )


def test_import_time_failure_surfaces_in_sandbox_not_in_process():
    # Top-level code that raises at import: structurally fine (AST parses,
    # class exists), so it reaches the sandbox, where every method run fails
    # in the subprocess. This process never imports the package.
    driver = 'raise RuntimeError("import bomb")\n' + GOOD_DRIVER
    report = run(good_package_b64(**{"driver.py": driver}))
    assert report["structural"]["passed"] is True
    assert report["dry_run"]["passed"] is False
    assert report["valid"] is False


# --- decode errors, size cap, cleanup ---


def test_invalid_base64_raises_decode_error():
    with pytest.raises(PackageDecodeError, match="package_b64 is not valid base64"):
        run("not base64!!")


def test_size_cap_raises_decode_error(monkeypatch):
    monkeypatch.setattr(settings, "validate_package_max_bytes", 10)
    with pytest.raises(PackageDecodeError, match="exceeds the 10 byte validation limit"):
        run(good_package_b64())


def test_corrupt_archive_reports_extraction_failure():
    garbage = base64.b64encode(b"this is not a zip archive").decode()
    report = run(garbage)
    assert report["valid"] is False
    assert report["structural"]["errors"] == ["Failed to extract package: BadZipFile"]


def test_extraction_failure_reports_the_class_name_only(caplog):
    """A tar filter error's text carries a path on the execution host; the
    report keeps only the class name and the log line adds the text's length (issue #1180).
    Before, the report read `Failed to extract package: '../escape.py' would be
    extracted to '/tmp/escape.py', which is outside the destination`."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"x = 1\n"
        info = tarfile.TarInfo("../escape.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    package_b64 = base64.b64encode(buf.getvalue()).decode()

    with caplog.at_level("WARNING"):
        report = validate_package(package_b64, "package.tar.gz", "Hypervisor")

    assert report["valid"] is False
    assert report["structural"]["errors"] == ["Failed to extract package: OutsideDestinationError"]
    serialized = json.dumps(report)
    assert tempfile.gettempdir() not in serialized
    assert "escape.py" not in serialized
    (logged,) = [r.getMessage() for r in caplog.records]
    assert "(OutsideDestinationError, " in logged and "escape.py" not in logged


def test_no_temp_dirs_left_behind():
    tmp_root = Path(tempfile.gettempdir())
    before = set(tmp_root.glob("herd_validate_*"))
    run(good_package_b64())
    run(make_package_b64({"driver.py": "class Driver(:\n"}))
    after = set(tmp_root.glob("herd_validate_*"))
    assert after == before


# --- the internal route ---


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "test-internal-token")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


HEADERS = {"X-Internal-Token": "test-internal-token"}


@pytest.mark.asyncio
async def test_route_requires_internal_token(client):
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": good_package_b64()},
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Invalid internal token"


@pytest.mark.asyncio
async def test_route_500_when_token_unconfigured(client, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": good_package_b64()},
        headers=HEADERS,
    )
    assert resp.status_code == 500
    assert resp.json()["detail"] == "Internal API token not configured"


@pytest.mark.asyncio
async def test_route_rejects_unsupported_connection_type(client):
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": good_package_b64(), "connection_type": "Layer 1 Switch"},
        headers=HEADERS,
    )
    assert resp.status_code == 422
    assert (
        resp.json()["detail"]
        == "Only the Hypervisor connection type is supported for package validation"
    )


@pytest.mark.asyncio
async def test_route_rejects_invalid_base64(client):
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": "not base64!!"},
        headers=HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "package_b64 is not valid base64"


@pytest.mark.asyncio
async def test_route_happy_path_report_shape(client):
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": good_package_b64()},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["structural"] == {"passed": True, "errors": []}
    assert data["policy"] == {"passed": True, "errors": []}
    # The schema section serializes under the wire name "schema".
    assert data["schema"]["present"] is True
    assert [m["action"] for m in data["dry_run"]["methods"]] == [
        "login",
        "create_instance",
        "status",
        "destroy_instance",
        "destroy_instance (no instance_ref)",
        "logout",
    ]


@pytest.mark.asyncio
async def test_route_returns_red_report_not_error_for_broken_package(client):
    broken = GOOD_DRIVER.replace("def create_instance", "def create_instance_typo")
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": make_package_b64({"driver.py": broken})},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert (
        "Driver class is missing required method: create_instance" in (data["structural"]["errors"])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("files, class_name, text", _UNREADABLE_METADATA[:2])
async def test_route_returns_red_report_for_metadata_that_cannot_be_decoded(
    client, files, class_name, text
):
    """Metadata the validator cannot decode answers the ordinary failing report."""
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": _package_with(files)},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["policy"] == {
        "passed": False,
        "errors": [f"driver_metadata.json failed to parse: {class_name}"],
    }
    assert text not in resp.text


# --- driver.py is read once, as bytes, and both sections judge that one parse (#1179) ---

LATIN1_DRIVER = ("# -*- coding: latin-1 -*-\nLABEL = '\xe9'\n" + GOOD_DRIVER).encode("latin-1")


def _package_with_driver_bytes(driver_bytes: bytes) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", driver_bytes)
        zf.writestr("driver_metadata.json", json.dumps(GOOD_METADATA))
    return base64.b64encode(buf.getvalue()).decode()


def test_a_coding_cookie_is_honored_by_both_sections():
    """Before #1179 the structural section read bytes (cookie honored) while the
    policy section read UTF-8 text, so this package passed structural and failed
    policy with `driver.py: failed to parse: 'utf-8' codec can't decode`."""
    report = run(_package_with_driver_bytes(LATIN1_DRIVER))
    assert report["structural"] == {"passed": True, "errors": []}
    assert report["policy"] == {"passed": True, "errors": []}


def test_a_non_utf8_byte_without_a_cookie_fails_both_sections():
    report = run(_package_with_driver_bytes(LATIN1_DRIVER.replace(b"latin-1", b"utf-8")))
    assert report["valid"] is False
    assert len(report["structural"]["errors"]) == 1
    assert report["structural"]["errors"][0].startswith("driver.py failed to parse:")
    assert len(report["policy"]["errors"]) == 1
    assert report["policy"]["errors"][0].startswith("driver.py: failed to parse:")


def test_driver_py_is_parsed_once_per_validation():
    parsed_names: list[str] = []
    real_parse = driver_structure._parse_source

    def counting_parse(source, filename):
        parsed_names.append(filename)
        return real_parse(source, filename)

    with patch.object(driver_structure, "_parse_source", side_effect=counting_parse):
        report = run(good_package_b64(**{"helper.py": "VALUE = 1\n"}))
    assert report["valid"] is True
    assert sorted(parsed_names) == ["driver.py", "helper.py"]


# --- driver text in the report is always sendable (issue #1804, CFG-VAL-9) ---

# A driver whose schema, output, transcript, and raised error each carry DRIVER_TEXT,
# and whose transcript file also holds a line with a byte that is not UTF-8.
_DRIVER_TEXT_DRIVER = """
import os

from driver_transcript import record_command

DRIVER_TEXT = {expression}


class Driver:
    def __init__(self, context):
        self.dry_run = bool(context.get("dry_run", False))

    @classmethod
    def config_schema(cls):
        return {{"type": "object", "description": "d" + DRIVER_TEXT}}

    def login(self):
        return {{"success": True, "text": "t" + DRIVER_TEXT, "k" + DRIVER_TEXT: "key"}}

    def logout(self):
        return {{"success": True}}

    def create_instance(self, **_):
        return {{"success": True, "instance_ref": "sim-1"}}

    def status(self):
        record_command("show " + DRIVER_TEXT, response="r" + DRIVER_TEXT)
        with open(os.environ["HERD_TRANSCRIPT_PATH"], "ab") as f:
            f.write(b'{{"command": "raw \\xff"}}\\n')
        raise RuntimeError("device said " + DRIVER_TEXT)

    def destroy_instance(self, instance_ref=None, **_):
        return {{"success": True}}
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "escaped"),
    [
        ("chr(0)", "\\u0000"),
        ("chr(0xD800)", "\\ud800"),
        ("bytes([0xFF]).decode('utf-8', 'surrogateescape')", "\\udcff"),
    ],
    ids=["nul", "lone-surrogate", "non-utf8-byte"],
)
async def test_driver_text_in_the_report_carries_the_escapes_a_run_stores(
    client, expression, escaped
):
    """A NUL, a lone surrogate, or a byte that is not UTF-8 (read as a surrogate) in a
    driver's output, transcript, raised error, or schema reaches the report as its JSON
    escape, as a run stores it (CFG-EXEC-15), never cut. Before issue #1804 a surrogate
    in any of them answered 500, since no response can encode one, and a NUL went out
    raw."""
    package = good_package_b64(**{"driver.py": _DRIVER_TEXT_DRIVER.format(expression=expression)})
    resp = await client.post(
        "/internal/validate-package", json={"package_b64": package}, headers=HEADERS
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["schema"] == {
        "present": True,
        "schema": {"type": "object", "description": "d" + escaped},
        "error": None,
    }
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["login"]["output"] == {
        "success": True,
        "text": "t" + escaped,
        "k" + escaped: "key",
    }
    status = by_action["status"]
    assert status["error"] == "RuntimeError: device said " + escaped
    assert status["transcript"] == [
        {
            "command": "show " + escaped,
            "response": "r" + escaped,
            "duration_ms": None,
            "exit_status": "ok",
        },
        {"command": "raw \\udcff"},
    ]
    assert (status["passed"], report["valid"]) == (False, False)


@pytest.mark.parametrize(
    ("expression", "escaped"),
    [
        ("chr(0)", "\\u0000"),
        ("chr(0xD800)", "\\ud800"),
        ("bytes([0xFF]).decode('utf-8', 'surrogateescape')", "\\udcff"),
    ],
    ids=["nul", "lone-surrogate", "non-utf8-byte"],
)
def test_a_schema_error_carries_the_escapes_a_run_stores(expression, escaped):
    raising = GOOD_DRIVER.replace(
        "    @classmethod\n    def config_schema(cls):\n",
        f"    @classmethod\n    def config_schema(cls):\n"
        f"        raise RuntimeError('schema ' + {expression})\n",
    )
    report = run(good_package_b64(**{"driver.py": raising}))
    assert report["schema"] == {
        "present": False,
        "schema": None,
        "error": "RuntimeError: schema " + escaped,
    }
    json.dumps(report, ensure_ascii=False).encode("utf-8")


def test_a_driver_exit_reports_its_stderr_with_the_escapes_a_run_stores():
    """A step whose driver exits with no answer reports the sandbox's error and the
    child's stderr, which is driver text: a NUL in it is its JSON escape (stderr is
    decoded with replacement characters, so it holds no surrogate)."""
    exiting = GOOD_DRIVER.replace(
        '        return {"success": True, "state": "simulated"}',
        "        import sys\n"
        "        sys.stderr.write('device said ' + chr(0) + ' then left')\n"
        "        sys.stderr.flush()\n"
        "        import os\n"
        "        os._exit(3)",
    )
    report = run(good_package_b64(**{"driver.py": exiting}))
    by_action = {m["action"]: m for m in report["dry_run"]["methods"]}
    assert by_action["status"]["error"] == (
        "driver process exited with status 3: device said \\u0000 then left"
    )


# --- a value of the wrong shape is the step's failure, never a 500 (issue #1836) ---


# (id, the Python expression a driver returns or writes, its JSON type name)
_JSON_VALUE_CLASSES = [
    ("object", '{"k": 1}', "an object"),
    ("array", "[1, 2]", "an array"),
    ("string", '"up"', "a string"),
    ("number", "7", "a number"),
    ("float", "1.5", "a number"),
    ("boolean", "True", "a boolean"),
    ("null", "None", "null"),
]
_NOT_AN_OBJECT = [case for case in _JSON_VALUE_CLASSES if case[0] not in ("object", "null")]


@pytest.mark.parametrize(
    ("expression", "type_name"),
    [case[1:] for case in _JSON_VALUE_CLASSES],
    ids=[case[0] for case in _JSON_VALUE_CLASSES],
)
def test_an_output_that_is_not_an_object_is_named_by_its_json_type(expression, type_name):
    output = json.loads(json.dumps(ast.literal_eval(expression)))
    problem = output_shape_problem("status", {"success": True, "output": output})
    if type_name in ("an object", "null"):
        assert problem is None
    else:
        assert problem == f"status returned {type_name}; a driver method must return an object"


@pytest.mark.parametrize(
    ("expression", "type_name"),
    [case[1:] for case in _JSON_VALUE_CLASSES],
    ids=[case[0] for case in _JSON_VALUE_CLASSES],
)
def test_a_transcript_row_that_is_not_an_object_is_left_out_and_named(expression, type_name):
    row = json.loads(json.dumps(ast.literal_eval(expression)))
    first = {"command": "show version"}
    rows, problem = transcript_object_rows("login", {"transcript": [first, row, first]})
    if type_name == "an object":
        assert (rows, problem) == ([first, row, first], None)
    else:
        assert rows == [first, first]
        assert problem == (
            f"transcript row 2 of login is {type_name}, not an object; a transcript row "
            "must be an object nested at most 64 levels deep, and rows that are not are "
            "left out of this report"
        )


def test_every_row_that_is_not_an_object_is_counted():
    rows, problem = transcript_object_rows("logout", {"transcript": ["a", {"c": 1}, 2, None]})
    assert rows == [{"c": 1}]
    assert problem == (
        "transcript row 1 of logout is a string, not an object, and 2 more rows cannot be "
        "reported; a transcript row must be an object nested at most 64 levels deep, and "
        "rows that are not are left out of this report"
    )
    one_more = transcript_object_rows("logout", {"transcript": ["a", 2]})[1]
    assert ", and 1 more row cannot be reported;" in one_more
    assert transcript_object_rows("logout", {"transcript": []}) == ([], None)
    assert transcript_object_rows("logout", {}) == ([], None)


_STATUS = '        return {"success": True, "state": "simulated"}'


def _status_driver(body: str) -> str:
    assert _STATUS in GOOD_DRIVER
    return GOOD_DRIVER.replace(_STATUS, body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "type_name"),
    [case[1:] for case in _JSON_VALUE_CLASSES],
    ids=[case[0] for case in _JSON_VALUE_CLASSES],
)
async def test_any_value_a_method_returns_answers_a_report(client, expression, type_name):
    """CFG-VAL-9: a real driver child whose status returns each JSON type. The route
    answers 200 every time; an array, a string, a number, or a boolean is the step's
    failure named by type, with no output (the model carries an object or null).
    Before #1836 each of those answered 500."""
    package = good_package_b64(**{"driver.py": _status_driver(f"        return {expression}")})
    resp = await client.post(
        "/internal/validate-package", json={"package_b64": package}, headers=HEADERS
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    status = {m["action"]: m for m in report["dry_run"]["methods"]}["status"]
    if type_name in ("an object", "null"):
        assert (status["passed"], status["error"], report["valid"]) == (True, None, True)
        assert status["output"] == json.loads(json.dumps(ast.literal_eval(expression)))
    else:
        assert (status["passed"], status["output"], report["valid"]) == (False, None, False)
        assert status["error"] == (
            f"status returned {type_name}; a driver method must return an object"
        )
        assert status["success"] is True


@pytest.mark.asyncio
async def test_a_create_that_is_not_an_object_reports_both_rules(client):
    package = good_package_b64(
        **{
            "driver.py": GOOD_DRIVER.replace(
                """        return {
            "success": True,
            "instance_ref": ref,
            "field_data": {"management_ip": "192.0.2.10"},
        }""",
                "        return [True, ref]",
            )
        }
    )
    resp = await client.post(
        "/internal/validate-package", json={"package_b64": package}, headers=HEADERS
    )
    assert resp.status_code == 200, resp.text
    create = {m["action"]: m for m in resp.json()["dry_run"]["methods"]}["create_instance"]
    assert (create["passed"], create["output"]) == (False, None)
    assert create["error"] == (
        f"{_CREATE_RULE_TEXT}; create_instance returned an array; a driver method must "
        "return an object"
    )


# A transcript file holding one line of each JSON type, the object first.
_TRANSCRIPT_LINES = '{"command": "show"}\\n[1]\\n"text"\\n7\\ntrue\\nnull\\nNaN\\n'


@pytest.mark.asyncio
async def test_any_transcript_row_a_driver_writes_answers_a_report(client):
    """CFG-VAL-9: a real driver child that writes its transcript file itself, one line
    of every JSON type (and NaN, which the parent's reader takes as a number). The
    route answers 200; the object row is kept, the others are left out and named by
    the first one's place and type and their count."""
    body = (
        "        import os\n"
        "        with open(os.environ['HERD_TRANSCRIPT_PATH'], 'a') as f:\n"
        f"            f.write('{_TRANSCRIPT_LINES}')\n"
        '        return {"success": True, "state": "simulated"}'
    )
    package = good_package_b64(**{"driver.py": _status_driver(body)})
    resp = await client.post(
        "/internal/validate-package", json={"package_b64": package}, headers=HEADERS
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    status = {m["action"]: m for m in report["dry_run"]["methods"]}["status"]
    assert status["transcript"] == [{"command": "show"}]
    assert status["output"] == {"success": True, "state": "simulated"}
    assert (status["passed"], report["valid"]) == (False, False)
    assert status["error"] == (
        "transcript row 2 of status is an array, not an object, and 5 more rows cannot be "
        "reported; a transcript row must be an object nested at most 64 levels deep, and "
        "rows that are not are left out of this report"
    )


@pytest.mark.asyncio
async def test_a_raise_and_a_row_that_is_not_an_object_report_both(client):
    body = (
        "        import os\n"
        "        with open(os.environ['HERD_TRANSCRIPT_PATH'], 'a') as f:\n"
        "            f.write('\"loose\"\\n')\n"
        "        raise RuntimeError('device said no')"
    )
    package = good_package_b64(**{"driver.py": _status_driver(body)})
    resp = await client.post(
        "/internal/validate-package", json={"package_b64": package}, headers=HEADERS
    )
    assert resp.status_code == 200, resp.text
    status = {m["action"]: m for m in resp.json()["dry_run"]["methods"]}["status"]
    assert status["error"] == (
        "RuntimeError: device said no; transcript row 1 of status is a string, not an "
        "object; a transcript row must be an object nested at most 64 levels deep, and "
        "rows that are not are left out of this report"
    )
    assert status["transcript"] == []


def _tar_package_b64(files: dict[str, str]) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "error"),
    [
        (
            "import requests\n",
            "h\\udcffx.py: import 'requests' is neither standard library nor package-local "
            "(generated recipes are stdlib only in v1)",
        ),
        ("def broken(:\n", "h\\udcffx.py: failed to parse: invalid syntax (h\\udcffx.py, line 1)"),
    ],
    ids=["policy-import", "syntax-error"],
)
async def test_a_package_file_name_that_is_not_utf8_answers_a_report(client, content, error):
    """CFG-VAL-9: a tar member name with a byte that is not UTF-8 is read with a
    surrogate in it, and the policy section quotes the file name. Before #1836 that
    report answered 500 (the response could not be encoded); now the surrogate is its
    JSON escape."""
    name = b"h\xffx.py".decode("utf-8", "surrogateescape")
    package = _tar_package_b64(
        {"driver.py": GOOD_DRIVER, "driver_metadata.json": json.dumps(GOOD_METADATA), name: content}
    )
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": package, "filename": "package.tar.gz"},
        headers=HEADERS,
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["policy"] == {"passed": False, "errors": [error]}
    assert report["structural"] == {"passed": True, "errors": []}


# --- a value nested past the report's bound is the step's failure (issue #1836 review) ---


def _nested(depth: int) -> dict:
    """An object `depth` levels deep: the object, then `depth` - 1 nested arrays."""
    value: object = 1
    for _ in range(depth - 1):
        value = [value]
    return {"v": value}


_OUTPUT_TOO_DEEP = (
    "status returned a value nested deeper than 64 levels; a driver method must return an "
    "object nested at most 64 levels deep"
)
_ROW_TOO_DEEP = (
    "transcript row 1 of status is an object nested deeper than 64 levels; a transcript "
    "row must be an object nested at most 64 levels deep, and rows that are not are left "
    "out of this report"
)


def test_an_output_is_reported_up_to_the_depth_bound():
    assert REPORT_MAX_DEPTH == 64
    assert output_shape_problem("status", {"output": _nested(64)}) is None
    assert output_shape_problem("status", {"output": {"a": {}, "b": _nested(63)}}) is None
    assert output_shape_problem("status", {"output": _nested(65)}) == _OUTPUT_TOO_DEEP
    # An empty container counts as a level of its own.
    assert output_shape_problem("status", {"output": {"a": _nested(63)["v"] + [[]]}}) is None
    too_deep = _nested(64)
    leaf = too_deep["v"]
    while isinstance(leaf[0], list):
        leaf = leaf[0]
    leaf[0] = {}
    assert output_shape_problem("status", {"output": too_deep}) == _OUTPUT_TOO_DEEP


def test_a_create_whose_field_data_is_accepted_always_fits_the_report():
    """The two bounds agree: the deepest field_data the consumer accepts, inside the
    create output that holds it, is an output the report carries, so the validator never
    fails a create the consumer would send for its depth alone."""
    deepest = _nested(FIELD_DATA_MAX_DEPTH)
    result = {
        "success": True,
        "output": {"success": True, "instance_ref": "sim-1", "field_data": deepest},
    }
    assert field_data_problem(result) is None
    assert output_shape_problem("create_instance", result) is None
    deeper = {
        **result,
        "output": {**result["output"], "field_data": _nested(FIELD_DATA_MAX_DEPTH + 1)},
    }
    assert field_data_problem(deeper) is not None


def test_a_transcript_row_is_reported_up_to_the_depth_bound():
    rows, problem = transcript_object_rows("status", {"transcript": [_nested(64)]})
    assert (rows, problem) == ([_nested(64)], None)
    rows, problem = transcript_object_rows(
        "status", {"transcript": [_nested(65), {"c": 1}, "x", _nested(300)]}
    )
    assert rows == [{"c": 1}]
    assert problem == _ROW_TOO_DEEP.replace(
        "64 levels;", "64 levels, and 2 more rows cannot be reported;", 1
    )


def _status_returning_depth(depth: int) -> str:
    return _status_driver(
        "        v = 1\n"
        f"        for _ in range({depth - 1}):\n"
        "            v = [v]\n"
        '        return {"success": True, "v": v}'
    )


def _status_writing_a_row_of_depth(depth: int) -> str:
    return _status_driver(
        "        import os\n"
        "        with open(os.environ['HERD_TRANSCRIPT_PATH'], 'a') as f:\n"
        f"            n = {depth - 1}\n"
        "            f.write('{\"v\": ' + '[' * n + '1' + ']' * n + '}\\n')\n"
        '        return {"success": True, "state": "simulated"}'
    )


_SCHEMA_BODY = """        return {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "additionalProperties": False,
        }"""


def _schema_of_depth(depth: int) -> str:
    assert _SCHEMA_BODY in GOOD_DRIVER
    return GOOD_DRIVER.replace(
        _SCHEMA_BODY,
        "        v = 1\n"
        f"        for _ in range({depth - 1}):\n"
        "            v = [v]\n"
        '        return {"type": "object", "v": v}',
    )


async def _validate(client, driver: str) -> dict:
    resp = await client.post(
        "/internal/validate-package",
        json={"package_b64": good_package_b64(**{"driver.py": driver})},
        headers=HEADERS,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [64, 65, 300])
async def test_an_output_of_any_depth_answers_a_report(client, depth):
    """CFG-VAL-9 through a real driver child: an output at the bound is reported as it
    is; one level deeper, or 300 deep (pydantic-core refuses past 255, which answered
    500), is the step's failure with no output."""
    report = await _validate(client, _status_returning_depth(depth))
    status = {m["action"]: m for m in report["dry_run"]["methods"]}["status"]
    if depth <= 64:
        assert (status["passed"], status["error"], report["valid"]) == (True, None, True)
        assert status["output"] == {"success": True, "v": _nested(depth)["v"]}
    else:
        assert (status["passed"], status["output"], report["valid"]) == (False, None, False)
        assert status["error"] == _OUTPUT_TOO_DEEP


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [64, 65, 300])
async def test_a_transcript_row_of_any_depth_answers_a_report(client, depth):
    report = await _validate(client, _status_writing_a_row_of_depth(depth))
    status = {m["action"]: m for m in report["dry_run"]["methods"]}["status"]
    if depth <= 64:
        assert (status["passed"], status["error"], report["valid"]) == (True, None, True)
        assert status["transcript"] == [_nested(depth)]
    else:
        assert (status["passed"], status["transcript"], report["valid"]) == (False, [], False)
        assert status["error"] == _ROW_TOO_DEEP
        assert status["output"] == {"success": True, "state": "simulated"}


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [64, 65, 300])
async def test_a_config_schema_of_any_depth_answers_a_report(client, depth):
    """A published schema never gates validity, so a schema past the bound is left out
    and named in the schema section, and the package stays valid."""
    report = await _validate(client, _schema_of_depth(depth))
    assert report["valid"] is True
    if depth <= 64:
        assert report["schema"] == {
            "present": True,
            "schema": {"type": "object", "v": _nested(depth)["v"]},
            "error": None,
        }
    else:
        assert report["schema"] == {
            "present": False,
            "schema": None,
            "error": "config_schema() returned a value nested deeper than 64 levels",
        }


def _schema_with(expression: str) -> str:
    return GOOD_DRIVER.replace(_SCHEMA_BODY, f"        return {expression}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "expected", "error"),
    [
        (
            '{"type": "object", "x-note": "a" * 1024}',
            {"type": "object", "x-note": "a" * 1024},
            None,
        ),
        (
            '{"type": "object", "x-note": "a" * 1025}',
            None,
            "published schema holds a string longer than 1024 characters",
        ),
        (
            '{"type": "object", "x-objects": [{} for _ in range(199)]}',
            {"type": "object", "x-objects": [{}] * 199},
            None,
        ),
        (
            '{"type": "object", "x-objects": [{} for _ in range(200)]}',
            None,
            "published schema holds more than 200 JSON objects",
        ),
    ],
    ids=["string-at-the-bound", "string-past-it", "objects-at-the-bound", "objects-past-it"],
)
async def test_a_config_schema_is_reported_only_within_the_structural_bounds(
    client, expression, expected, error
):
    """CFG-VAL-9 and CFG-SCHEMA-16: the report shows a published schema exactly when a
    load would store it. One past a structural bound is left out and named by that
    bound's fixed text, and still does not gate validity."""
    report = await _validate(client, _schema_with(expression))
    assert report["valid"] is True
    if error is None:
        assert report["schema"] == {"present": True, "schema": expected, "error": None}
    else:
        assert report["schema"] == {"present": False, "schema": None, "error": error}


@pytest.mark.asyncio
async def test_an_integer_the_parent_cannot_read_answers_a_report(client):
    """A driver that lifts its own digit limit and returns 10**5000: the parent's
    json.loads refuses the answer (ValueError), which used to escape the sandbox and
    answer 500. It is the fixed `not JSON` failure of that step."""
    report = await _validate(
        client,
        _status_driver(
            "        import sys\n"
            "        sys.set_int_max_str_digits(0)\n"
            '        return {"success": True, "n": 10**5000}'
        ),
    )
    status = {m["action"]: m for m in report["dry_run"]["methods"]}["status"]
    assert (status["passed"], status["success"], status["output"]) == (False, False, None)
    assert status["error"] == ANSWER_UNPARSABLE_ERROR
    assert report["valid"] is False


def test_a_create_that_breaks_both_rules_reports_the_success_and_ref_rule():
    """The order of the create rules (issue #1835 review): the success and ref rule is
    judged first, as the consumer judges it, so a create with no ref and a field_data
    that cannot be sent reports the success and ref rule alone."""
    original = """        return {
            "success": True,
            "instance_ref": ref,
            "field_data": {"management_ip": "192.0.2.10"},
        }"""
    assert original in GOOD_DRIVER
    driver = GOOD_DRIVER.replace(
        original, '        return {"success": True, "field_data": {"load": float("nan")}}'
    )
    report = run(good_package_b64(**{"driver.py": driver}))
    create = {m["action"]: m for m in report["dry_run"]["methods"]}["create_instance"]
    assert (create["passed"], create["error"]) == (False, _CREATE_RULE_TEXT)
