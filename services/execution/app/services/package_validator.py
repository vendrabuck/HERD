"""Validator for unapproved recipe packages (ADR 0005, issue #28, phase 1).

Validates a driver package WITHOUT executing it in this process. This
validator exists for AI-drafted packages that nobody has approved yet, so:

- structural checks are AST-based (never imported, never executed here),
  through driver_structure_errors, the one check the load path's
  validate_driver also uses (issue #1114);
- everything that must run the code (config-schema extraction, the dry-run
  lifecycle) runs in the rlimit sandbox subprocess, and only after the
  static sections passed.

The report is additive: every section reports independently so the
drafting loop upstream (ai-orchestrator) can feed precise failures back to
the model, and an admin reviewing a draft sees exactly what was checked.
"""

import ast
import base64
import binascii
import json
import logging
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from herd_common.device_config import published_schema_text
from herd_common.json_depth import nested_deeper_than

from app.config import settings
from app.services.driver_loader import (
    extract_driver_package,
    extraction_failure_told,
    read_driver_metadata,
)
from app.services.driver_sandbox import (
    driver_value_text,
    execute_driver_method,
    extract_config_schema,
    sendable_driver_value,
)
from app.services.driver_structure import (
    DriverSourceError,
    driver_structure_errors,
    parse_python_file,
)
from app.services.driver_text import failure_told
from app.services.recipe_result import (
    FIELD_DATA_RULE,
    REPORT_MAX_DEPTH,
    created_instance_ref,
    field_data_problem,
    output_shape_problem,
    recipe_reported_success,
    recipe_session_succeeded,
    transcript_object_rows,
)

logger = logging.getLogger(__name__)

# v1 validates recipes only (ADR 0005 decision point 8). The dry-run
# lifecycle sequence below is Hypervisor-specific; other connection types
# need their own sequence before this restriction can lift.
SUPPORTED_CONNECTION_TYPES = frozenset({"Hypervisor"})

# The keyed destroy (issue #937): teardown calls destroy_instance with
# instance_ref=None for a ledger row whose create never reported a handle, and
# the recipe must find the instance by the name it derived from HERD_request_id
# (or report success when none exists). The validator runs it as its own step
# after the by-ref destroy, so a recipe that raises or fails without an
# instance_ref fails validation. Under dry-run a compliant recipe returns before
# any lookup, so the step proves the recipe tolerates the call and answers with
# the right shape; it cannot prove the recipe really resolves the instance by
# name. It reports under this label rather than a
# second "destroy_instance" entry, so every report entry keeps a unique action
# (the drivers-page panel keys its rows on it) and the repair feedback names
# exactly which call failed.
KEYED_DESTROY_STEP = "destroy_instance (no instance_ref)"

# (report label, driver method). The order mirrors a real provisioning cycle so
# the transcript an admin reviews reads like the consumer's actual call
# sequence (ADR 0004).
_DRY_RUN_STEPS = (
    ("login", "login"),
    ("create_instance", "create_instance"),
    ("status", "status"),
    ("destroy_instance", "destroy_instance"),
    (KEYED_DESTROY_STEP, "destroy_instance"),
    ("logout", "logout"),
)

# Identifier fragments that mark an inline-credential assignment. Matched
# case-insensitively as substrings of the assigned name or dict key; only a
# non-empty string literal value trips the check, so `password = ""` and
# `password = context.get("HERD_password")` both stay legal.
_CREDENTIAL_NAME_FRAGMENTS = ("password", "passwd", "secret", "token", "api_key", "apikey")

# Modules the sandbox runner provides on sys.path at execution time; they are
# neither stdlib nor package-local but always importable in the subprocess.
# driver_transcript is how record_command transcripts reach the report the
# reviewing admin reads, so generated recipes are encouraged to use it.
_SANDBOX_PROVIDED_MODULES = frozenset({"driver_transcript"})


class PackageDecodeError(ValueError):
    """The request body could not be turned into a package archive."""


def _decode_package(package_b64: str) -> bytes:
    try:
        package_bytes = base64.b64decode(package_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PackageDecodeError("package_b64 is not valid base64") from exc
    max_bytes = settings.validate_package_max_bytes
    if len(package_bytes) > max_bytes:
        raise PackageDecodeError(f"package exceeds the {max_bytes} byte validation limit")
    if not package_bytes:
        raise PackageDecodeError("package is empty")
    return package_bytes


DRIVER_PY = Path("driver.py")


def _parse_python_files(package_dir: Path) -> dict[Path, ast.Module | DriverSourceError]:
    """Parse every .py file in the package once, keyed by its package-relative path.

    Each file goes through ``parse_python_file``, the load path's own reader, so
    it is read as bytes (a PEP 263 coding cookie is honored) and every parse
    failure is the same ``DriverSourceError``. The structural and policy sections
    both judge driver.py from this one result (issue #1179). A failure other than a
    SyntaxError is logged here, once per file, by the file's place among the .py files,
    the failure's class, and its message's length (CFG-SBX-13); the report names the file.
    """
    parsed: dict[Path, ast.Module | DriverSourceError] = {}
    py_files = sorted(package_dir.rglob("*.py"))
    for place, py_file in enumerate(py_files, start=1):
        rel = py_file.relative_to(package_dir)
        try:
            parsed[rel] = parse_python_file(py_file, str(rel))
        except DriverSourceError as exc:
            parsed[rel] = exc
            cause = exc.__cause__
            if not isinstance(cause, SyntaxError):
                logger.warning(
                    ".py file %d of %d in the package under validation could not be read (%s); "
                    "the report names it",
                    place,
                    len(py_files),
                    failure_told(cause),
                )
    return parsed


def _parse_failure_text(error: DriverSourceError) -> str:
    """What the report says after `failed to parse: ` for a .py file.

    A SyntaxError keeps the parser's message (it names the package-relative file and
    the line, the drafting loop's repair signal); any other read or parse failure is
    reported by its class name only, and logged by `_parse_python_files`.
    """
    cause = error.__cause__
    if isinstance(cause, SyntaxError):
        return str(cause)
    return type(cause).__name__


def _structural_errors(
    package_dir: Path,
    connection_type: str,
    parsed: dict[Path, ast.Module | DriverSourceError],
) -> list[str]:
    """AST-only structural validation: driver.py, class Driver, required methods.

    The shared check (driver_structure_errors) never imports the module;
    import-time failures surface from the sandboxed steps instead, where
    arbitrary top-level code cannot touch this process. A syntax error keeps
    the parser's message: it is the repair signal for the drafting loop. Any
    other failure to read or parse driver.py is reported by its class name
    (`_parse_failure_text`).
    """
    try:
        return driver_structure_errors(package_dir, connection_type, parsed=parsed.get(DRIVER_PY))
    except DriverSourceError as exc:
        return [f"driver.py failed to parse: {_parse_failure_text(exc)}"]


def _import_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # relative import, package-local by construction
            if node.module:
                roots.add(node.module.split(".")[0])
    return roots


def _local_module_names(package_dir: Path) -> set[str]:
    names: set[str] = set()
    for entry in package_dir.iterdir():
        if entry.is_file() and entry.suffix == ".py":
            names.add(entry.stem)
        elif entry.is_dir():
            names.add(entry.name)
    return names


def _is_credential_name(name: str) -> bool:
    lowered = name.lower()
    return any(fragment in lowered for fragment in _CREDENTIAL_NAME_FRAGMENTS)


def _is_nonempty_str_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != ""


def _credential_literal_errors(rel: Path, tree: ast.AST) -> list[str]:
    """Flag credential-named targets assigned non-empty string literals.

    Covers plain and annotated assignments, call keywords
    (connect(password="...")), and dict literals ({"password": "..."}).
    Values that are not string constants (context lookups, concatenation)
    never trip this; the check is a narrow inline-secret heuristic, not a
    linter.
    """
    errors: list[str] = []

    def flag(name: str, line: int) -> None:
        errors.append(
            f"{rel}:{line}: credential-like name {name!r} is assigned an inline "
            "string literal; credentials must come from the context (password_keys)"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_nonempty_str_constant(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name) and _is_credential_name(target.id):
                    flag(target.id, node.lineno)
                elif isinstance(target, ast.Attribute) and _is_credential_name(target.attr):
                    flag(target.attr, node.lineno)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and _is_nonempty_str_constant(node.value)
            and isinstance(node.target, ast.Name)
            and _is_credential_name(node.target.id)
        ):
            flag(node.target.id, node.lineno)
        elif isinstance(node, ast.keyword):
            if node.arg and _is_credential_name(node.arg) and _is_nonempty_str_constant(node.value):
                flag(node.arg, node.value.lineno)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and _is_credential_name(key.value)
                    and _is_nonempty_str_constant(value)
                ):
                    flag(key.value, value.lineno)
    return errors


def _policy_errors(
    package_dir: Path, parsed: dict[Path, ast.Module | DriverSourceError]
) -> list[str]:
    """The stricter generated-recipe contract (ADR 0005).

    - driver_metadata.json must exist, parse, and declare supports_dry_run
      true (the dry-run section depends on it, and DryRunRefused is the
      sandbox backstop). JSON the parser refuses is reported with the parser's
      message (the parse position is the repair signal); a file that cannot be
      read, is not UTF-8, or nests deeper than the parser allows is reported by
      its class name.
    - Standard-library imports only in v1: no _deps/ vendoring, no
      requirements.txt, every absolute import resolves to the stdlib or to
      a module shipped inside the package.
    - No inline credential string literals.
    """
    errors: list[str] = []

    metadata_path = package_dir / "driver_metadata.json"
    if not metadata_path.exists():
        errors.append("driver_metadata.json is required for generated recipes")
    else:
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            metadata = None
            errors.append(f"driver_metadata.json failed to parse: {exc}")
        except (ValueError, RecursionError, OSError) as exc:
            # UnicodeDecodeError is the ValueError left once JSONDecodeError is
            # handled above. The class name only in the report; the log line adds the
            # message's length, as for an extraction failure.
            metadata = None
            logger.warning(
                "driver_metadata.json in the package under validation could not be read (%s)",
                failure_told(exc),
            )
            errors.append(f"driver_metadata.json failed to parse: {type(exc).__name__}")
        if isinstance(metadata, dict):
            if metadata.get("supports_dry_run") is not True:
                errors.append(
                    "driver_metadata.json must declare supports_dry_run: true; "
                    "generated recipes are validated through a sandboxed dry-run"
                )
        elif metadata is not None:
            errors.append("driver_metadata.json must be a JSON object")

    if (package_dir / "_deps").exists():
        errors.append("_deps/ vendoring is not allowed in generated recipes (stdlib only in v1)")
    if (package_dir / "requirements.txt").exists():
        errors.append("requirements.txt is not allowed in generated recipes (stdlib only in v1)")

    trees: dict[Path, ast.Module] = {}
    for rel, result in parsed.items():
        if isinstance(result, DriverSourceError):
            errors.append(f"{rel}: failed to parse: {_parse_failure_text(result)}")
        else:
            trees[rel] = result

    local_modules = _local_module_names(package_dir)
    allowed = set(sys.stdlib_module_names) | _SANDBOX_PROVIDED_MODULES
    for rel, tree in trees.items():
        for root in sorted(_import_roots(tree)):
            if root not in allowed and root not in local_modules:
                errors.append(
                    f"{rel}: import {root!r} is neither standard library nor "
                    "package-local (generated recipes are stdlib only in v1)"
                )
        errors.extend(_credential_literal_errors(rel, tree))

    return errors


def _synthetic_context() -> tuple[dict, set[str]]:
    """A representative Hypervisor recipe context with fake credentials.

    The endpoint uses the reserved .invalid TLD so a recipe that ignores
    dry_run and attempts wire I/O fails DNS resolution rather than reaching
    anything real. The password travels under password_keys so the child
    environment never carries it, same as production.
    """
    context = {
        "HERD_endpoint": "https://hypervisor.invalid:8006",
        "HERD_username": "herd-validation",
        "HERD_password": "herd-validation-credential",
        "HERD_request_id": str(uuid.uuid4()),
        "HERD_name": "herd-validation-instance",
        "HERD_image": "validation-image",
        "HERD_cpu": 1,
        "HERD_memory_mb": 512,
    }
    return context, {"HERD_password"}


def _method_passed(result: dict) -> bool:
    """Sandbox success AND no explicit driver-level failure verdict.

    Run-level status is sandbox-level ("the method executed"); the driver's
    own verdict lives in the output JSON (the #32 discipline), so both must
    agree for a validation pass.
    """
    if not result.get("success"):
        return False
    output = result.get("output")
    if isinstance(output, dict) and output.get("success") is False:
        return False
    return True


# What the consumer requires of the two instance methods, worded for the
# report (and so for the recipe-authoring repair prompt).
_CREATE_RULE = (
    'create_instance must return "success": true and a non-empty string '
    '"instance_ref"; the execution consumer treats anything else as a failed create'
)
_DESTROY_RULE = (
    'destroy_instance must return "success": true; the execution consumer treats '
    "a missing or false success as a failed destroy"
)


def _step_verdict(action: str, result: dict) -> tuple[bool, str | None]:
    """Judge one dry-run step by the rule the consumer applies at runtime.

    create_instance and destroy_instance go through the consumer's own
    predicates (app.services.recipe_result), so a recipe that validates green
    cannot fail every real provision on a missing success key or a missing
    instance_ref (issue #937), and login and logout go through the predicate
    the consumer judges a recipe session with (issue #1027). A create that
    passes both is then refused, as the consumer refuses it, when its
    field_data cannot be sent to inventory (`field_data_problem`, issue #1835),
    and the rule text names the problem. status keeps _method_passed. Returns
    (passed, rule text to report when the step failed on the rule alone).
    """
    if action == "create_instance":
        if not (recipe_reported_success(result) and created_instance_ref(result) is not None):
            return False, _CREATE_RULE
        problem = field_data_problem(result)
        if problem is not None:
            return False, f"{problem}; {FIELD_DATA_RULE}"
        return True, None
    if action == "destroy_instance":
        ok = recipe_reported_success(result)
        return ok, None if ok else _DESTROY_RULE
    if action in ("login", "logout"):
        return recipe_session_succeeded(result), None
    return _method_passed(result), None


def _validation_error_text(result: dict) -> str | None:
    """The error text a validation report carries for one sandbox result.

    The sandbox reduces a raised driver exception to its class name (issue
    #840), because on the execute path that text lands on a run row a user can
    read and may carry hosts, paths, or credential-adjacent text. Validation is
    the deliberate exception: it runs an admin's own drafted package against a
    synthetic context with no real host or credential in it, and the exception
    message is the repair signal the recipe-authoring loop feeds back to the
    model (ADR 0005). So rebuild "Class: message" here from the fields the
    sandbox passes alongside the sanitized error.

    The message and stderr are driver text, so that text comes back with each NUL and
    surrogate code point as its JSON escape (`driver_sandbox.driver_value_text`, as a
    run's stored error has them), and the report can always be sent (CFG-VAL-9). The
    sandbox's own `error` is fixed text the service wrote and is returned as it is.
    """
    exception_class = result.get("exception_class")
    if exception_class:
        return driver_value_text(f"{exception_class}: {result.get('exception_message', '')}")
    error = result.get("error")
    if not result.get("success") and error and result.get("stderr"):
        return driver_value_text(f"{error}: {result['stderr'].strip()}")
    return error


def _sendable_errors(errors: list[str]) -> list[str]:
    """`errors` with each NUL and surrogate code point in them as its JSON escape
    (`driver_sandbox.driver_value_text`); the service's own fixed text is unchanged."""
    return [driver_value_text(error) for error in errors]


def _run_dry_run_lifecycle(package_dir: Path) -> dict:
    metadata = read_driver_metadata(package_dir)
    context, password_keys = _synthetic_context()
    methods: list[dict] = []
    passed = True
    instance_ref: str | None = None

    for label, action in _DRY_RUN_STEPS:
        method_kwargs: dict | None = None
        if label == "destroy_instance":
            # The consumer's one call shape: instance_ref always passed.
            method_kwargs = {"instance_ref": instance_ref}
        elif label == KEYED_DESTROY_STEP:
            method_kwargs = {"instance_ref": None}
        result = execute_driver_method(
            str(package_dir),
            action=action,
            context=context,
            method_kwargs=method_kwargs,
            timeout=settings.validate_dry_run_timeout_seconds,
            dry_run=True,
            driver_metadata=metadata,
            password_keys=password_keys,
        )
        ok, rule = _step_verdict(action, result)
        output = result.get("output")
        if action == "create_instance":
            instance_ref = created_instance_ref(result)
        error = _validation_error_text(result)
        if error is None and rule is not None:
            error = rule
        # The report carries an output as an object or null and each transcript row as
        # an object, each nested at most REPORT_MAX_DEPTH levels deep (CFG-VAL-9).
        # Anything else the driver returned or wrote is the step's failure, named by its
        # JSON type or its depth, and is left out (issue #1836).
        output_problem = output_shape_problem(action, result)
        transcript, transcript_problem = transcript_object_rows(action, result)
        shape_problems = [p for p in (output_problem, transcript_problem) if p is not None]
        if shape_problems:
            ok = False
            error = "; ".join(([error] if error else []) + shape_problems)
        passed = passed and ok
        methods.append(
            {
                "action": label,
                "passed": ok,
                "success": bool(result.get("success")),
                "output": None if output_problem else sendable_driver_value(output),
                "error": error,
                "duration_ms": result.get("duration_ms"),
                "transcript": sendable_driver_value(transcript),
            }
        )

    return {"passed": passed, "methods": methods}


def _extract_schema_section(package_dir: Path) -> dict:
    result = extract_config_schema(str(package_dir))
    if not result.get("success"):
        return {"present": False, "schema": None, "error": _validation_error_text(result)}
    output = result.get("output") or {}
    if not output.get("has_schema"):
        return {"present": False, "schema": None, "error": None}
    schema = output.get("schema")
    if not isinstance(schema, dict):
        return {"present": False, "schema": None, "error": "config_schema() returned a non-dict"}
    if nested_deeper_than(schema, REPORT_MAX_DEPTH):
        # The report's model cannot serialize a value much deeper (CFG-VAL-9, issue
        # #1836 review), so a schema past the report's bound is left out and named.
        return {
            "present": False,
            "schema": None,
            "error": f"config_schema() returned a value nested deeper than {REPORT_MAX_DEPTH} "
            "levels",
        }
    # The structural bounds a load holds a captured schema to (CFG-SCHEMA-16): a schema
    # the load would not store is left out and named by the bound's fixed text.
    _, problem = published_schema_text(schema)
    if problem is not None:
        return {"present": False, "schema": None, "error": problem}
    return {"present": True, "schema": sendable_driver_value(schema), "error": None}


def validate_package(package_b64: str, filename: str, connection_type: str) -> dict:
    """Run the full validation pipeline and return the report.

    Blocking (subprocess work); callers on the event loop wrap this in a
    thread. Raises PackageDecodeError for a body that cannot become an
    archive; every package-level defect lands in the report instead.
    """
    package_bytes = _decode_package(package_b64)

    tmp_dir = Path(tempfile.mkdtemp(prefix="herd_validate_"))
    try:
        try:
            extract_driver_package(package_bytes, filename, tmp_dir)
        except Exception as exc:
            # A tar filter error's text carries the temporary directory's path, so
            # the report keeps only the class name, the rule every other foreign
            # exception text in this service follows (issues #840, #1180).
            logger.warning(
                "Failed to extract package under validation (%s)", extraction_failure_told(exc)
            )
            return {
                "valid": False,
                "structural": {
                    "passed": False,
                    "errors": [f"Failed to extract package: {type(exc).__name__}"],
                },
                "policy": {"passed": False, "errors": []},
                "schema": {"present": False, "schema": None, "error": None},
                "dry_run": {"passed": False, "methods": [], "error": "not run"},
            }

        parsed = _parse_python_files(tmp_dir)
        # The errors can quote the package's own file names and parser messages,
        # which are package text: a tar member name holding a byte that is not UTF-8
        # is read with a surrogate in it, so each NUL and surrogate becomes its JSON
        # escape and the report can always be sent (CFG-VAL-9, issue #1836).
        structural = _sendable_errors(_structural_errors(tmp_dir, connection_type, parsed))
        policy = _sendable_errors(_policy_errors(tmp_dir, parsed))

        # Only a statically clean package gets executed, even in the sandbox.
        if structural or policy:
            return {
                "valid": False,
                "structural": {"passed": not structural, "errors": structural},
                "policy": {"passed": not policy, "errors": policy},
                "schema": {"present": False, "schema": None, "error": None},
                "dry_run": {"passed": False, "methods": [], "error": "not run"},
            }

        schema = _extract_schema_section(tmp_dir)
        dry_run = _run_dry_run_lifecycle(tmp_dir)
        dry_run["error"] = None

        # A published schema is optional and never gates validity; the
        # structural and policy sections already passed to get here.
        return {
            "valid": dry_run["passed"],
            "structural": {"passed": True, "errors": []},
            "policy": {"passed": True, "errors": []},
            "schema": schema,
            "dry_run": dry_run,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
