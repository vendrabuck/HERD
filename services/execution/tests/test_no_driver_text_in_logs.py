"""No log record of the service holds a driver's text, and each failure is still told
(CFG-SBX-13).

`tests/_driver_text_cases.py` puts a marker in every place a driver's text can come back.
Each test here runs those drivers, or packages that cannot be loaded, through one of the
service's own paths with the real sandbox and reads every record of every logger: the
marker is in none, and a failure is told by the run, the device, the method, the class of
the failure, and the length of the text. What the run stores is as it was.

The functional level, through the routes and on PostgreSQL, is
`test_no_driver_text_in_logs_live_pg.py`; the log calls themselves are read by
`tests/unit/test_driver_text_in_logs.py`.
"""

import ast
import base64
import hashlib
import io
import json
import logging
import tarfile
import uuid
import warnings
import zipfile
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.config import settings
from app.models.execution_run import ExecutionRun
from app.services import execution_service as ex_service
from app.services import nats_consumer
from app.services.driver_loader import extract_config_schema_json, validate_driver
from app.services.driver_text import failure_told, length_told, returned_failure_told
from app.services.execution_service import run_driver_action
from app.services.nats_consumer import (
    _handle_provision_requested,
    _run_driver_with_retry,
    _run_recipe_step,
    process_reservation_message,
)
from app.services.package_validator import validate_package
from sqlalchemy import select

from tests._driver_text_cases import MARKER, SHORT_TIMEOUT_SECONDS, TEXT_CASES, ServiceLog
from tests.test_dynamic_instance_edges import _real_load_patches
from tests.test_nats_consumer_dynamic import (  # noqa: F401 (the autouse fixtures)
    CREATE_OK,
    HYPERVISOR_ID,
    REQUEST_ID,
    RES_ID,
    TEMPLATE_DATA,
    USER_ID,
    TestSessionLocal,
    _compensate,
    _db_session_factory,
    _event,
    _recipe_execute,
    _upstream,
    reservation_status,
    setup_db,
)

pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("private_temp_root")]

by_case = pytest.mark.parametrize("case", TEXT_CASES, ids=lambda case: case.name)


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    for name in (
        "execution_timeout_seconds",
        "status_check_timeout_seconds",
        "recipe_timeout_seconds",
    ):
        monkeypatch.setattr(settings, name, SHORT_TIMEOUT_SECONDS)
    monkeypatch.setattr(nats_consumer, "WIRING_DRIVER_INITIAL_DELAY", 0)


@pytest.fixture
def driver_dir(tmp_path, case):
    (tmp_path / "driver.py").write_text(case.source)
    return str(tmp_path)


def _device() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "template_id": str(uuid.uuid4()),
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "abc",
        "driver_filename": "d.zip",
        "connection_type": "Management",
        "field_data": {},
        "name": "edge-1",
    }


def _assert_told(log: ServiceLog, case, run_id: str, *call: str) -> None:
    """An ERROR line says what `case.told` says and names the `call`, its device and its
    method; an ERROR line names the run with them, the same line but for an answer that was
    not read, whose own line is the sandbox's, which knows no run."""
    lines = log.telling(*case.told.split("|"), *call, level=logging.ERROR)
    assert lines, [log.line(r) for r in log.records]
    assert log.telling(run_id, *call, level=logging.ERROR)
    assert "an answer that is not JSON (" in case.told or run_id in lines[0]


# --- the capture itself ------------------------------------------------------------------


def _chained(how: str) -> Exception:
    try:
        try:
            raise ValueError(MARKER)
        except ValueError as exc:
            raise RuntimeError("other") from (exc if how == "cause" else None)
    except RuntimeError as raised:
        if how == "context":
            raised.__suppress_context__ = False
        return raised


@pytest.mark.parametrize(
    "write",
    [
        lambda log: log.debug(MARKER),
        lambda log: log.info("%s", MARKER),
        lambda log: log.info("%.3s", MARKER),
        lambda log: log.info("x", extra={"note": {"inner": [MARKER]}}),
        lambda log: log.info("x", extra={"note": ValueError(MARKER)}),
        lambda log: log.error("x", exc_info=ValueError(MARKER)),
        lambda log: log.error("x", exc_info=_chained("cause")),
        lambda log: log.error("x", exc_info=_chained("context")),
        lambda log: log.error("%s", UnicodeDecodeError("utf-8", MARKER.encode(), 0, 1, "x")),
    ],
    ids=[
        "message",
        "argument",
        "cut-argument",
        "extra",
        "extra-object",
        "exception",
        "cause",
        "context",
        "exception-object",
    ],
)
@pytest.mark.parametrize(
    "name", ["app.services.nats_consumer", "herd_common.jetstream", "uvicorn.error", "other"]
)
def test_the_capture_sees_a_marker_that_is_logged(name, write):
    """The other direction of every `log.holding(MARKER) == []` below: a marker that a
    record does hold is found, in each part of it and under any logger."""
    with ServiceLog() as log:
        logging.getLogger(name).error("before")
        assert log.holding(MARKER) == []
        level = logging.getLogger(name).getEffectiveLevel()
        write(logging.getLogger(name))
    written = len(log.records) == 2
    assert written is (level < logging.WARNING or "error" in write.__code__.co_names)
    assert len(log.holding(MARKER)) == written


# --- each place a text comes back, through each path that calls a driver ---------------


@by_case
async def test_a_run_is_told_by_class_and_length_and_stored_as_before(
    monkeypatch, driver_dir, case
):
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=driver_dir))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    device = _device()
    with ServiceLog() as log:
        async with TestSessionLocal() as db:
            run = await run_driver_action(
                db, device, {"sections": []}, "login", uuid.uuid4(), initiator="user"
            )
    assert (run.status, run.error) == (case.status, case.error)
    assert log.holding(MARKER) == []
    if case.raises:
        assert log.telling(str(run.id), case.raises, case.told, level=logging.ERROR)
        return
    assert log.telling("Driver execution completed", str(run.id), case.status)
    if case.told:
        _assert_told(log, case, str(run.id), device["id"], '"driver_action": "login"')


@by_case
async def test_a_recipe_step_is_told_without_its_text(driver_dir, case):
    template = {"driver_id": str(uuid.uuid4()), "driver_sha256": "sha", "sections": []}
    with ServiceLog() as log:
        async with TestSessionLocal() as db:
            step = _run_recipe_step(
                db,
                uuid.UUID(HYPERVISOR_ID),
                template,
                "create_instance",
                uuid.UUID(USER_ID),
                {},
                uuid.UUID(RES_ID),
                driver_dir,
                {},
                set(),
            )
            if case.raises:
                with pytest.raises(UnicodeDecodeError) as raised:
                    await step
                assert (raised.value.object, raised.value.__context__) == (b"", None)
            else:
                await step
        async with TestSessionLocal() as db:
            [run] = (await db.execute(select(ExecutionRun))).scalars().all()
    stored = f"driver raised {case.raises}" if case.raises else case.error
    assert (run.status, run.error) == (case.status.replace("TIMEOUT", "FAILED"), stored)
    assert log.holding(MARKER) == []
    if case.raises:
        assert log.telling(str(run.id), case.raises, case.told, "driver_sandbox.py")


@by_case
async def test_a_wiring_call_is_told_without_its_text(driver_dir, case):
    device_id = uuid.uuid4()
    with ServiceLog() as log:
        ok, _attempts, error, _result = await _run_driver_with_retry(
            driver_dir, "login", {}, set(), device_id=device_id
        )
    assert ok is (case.status == "SUCCESS")
    assert error == (f"driver raised {case.raises}" if case.raises else case.error)
    assert log.holding(MARKER) == []
    told = log.telling("login", str(device_id), level=logging.WARNING)
    assert len(told) == (0 if ok else nats_consumer.WIRING_DRIVER_ATTEMPTS)


@by_case
def test_a_config_schema_read_is_told_without_its_text(tmp_path, driver_dir, case):
    with ServiceLog() as log:
        extract_config_schema_json(tmp_path, driver_id=uuid.uuid4())
    assert log.holding(MARKER) == []
    unread = case.raises or (case.status != "SUCCESS" and case.error != MARKER)
    if unread and case.init == "pass":
        assert log.telling(driver_dir, level=logging.WARNING)


# --- a package that cannot be read ------------------------------------------------------


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        for name, data in files.items():
            package.writestr(name, data)
    return buffer.getvalue()


def _tar(name: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as package:
        package.addfile(tarfile.TarInfo(name), io.BytesIO(b""))
    return buffer.getvalue()


def _damaged(package: bytes) -> bytes:
    """The package with one byte of its member's data changed, past its checksum."""
    return package.replace(b"DATA-OF-THE-MEMBER", b"DATA-OF-THE-MEMBEr", 1)


_METADATA = json.dumps({"supports_dry_run": True}).encode()
_RECIPE = TEXT_CASES[0].source.encode()

# name: (the archive, its file name, the class the load is told by, or None when the load
# reads the package as far as the sandbox).
_PACKAGES = {
    "a_damaged_member": (
        _damaged(_zip({f"{MARKER}.py": b"DATA-OF-THE-MEMBER"})),
        "recipe.zip",
        "BadZipFile",
    ),
    "a_member_outside_the_package": (
        _tar(f"../{MARKER}"),
        "recipe.tar.gz",
        "OutsideDestinationError",
    ),
    "a_file_name_of_no_known_kind": (
        _zip({"driver.py": _RECIPE}),
        f"{MARKER}.rar",
        "(ValueError, 44 characters)",
    ),
    "a_driver_that_does_not_parse": (
        _zip({"driver.py": f"# coding: {MARKER}\n".encode(), "driver_metadata.json": _METADATA}),
        "recipe.zip",
        "SyntaxError",
    ),
    "a_driver_too_deep_to_parse": (
        _zip({"driver.py": f"x = '{MARKER}'\n".encode() + b"y = " + b"-" * 200000 + b"1"}),
        "recipe.zip",
        ("RecursionError", "MemoryError"),
    ),
    "a_second_file_that_cannot_be_read": (
        _zip(
            {
                "driver.py": _RECIPE,
                f"{MARKER}.py": b"y = " + b"-" * 200000 + b"1",
                "driver_metadata.json": _METADATA,
            }
        ),
        "recipe.zip",
        None,
    ),
    "a_metadata_file_that_is_not_utf8": (
        _zip({"driver.py": _RECIPE, "driver_metadata.json": f'"{MARKER} '.encode() + b'\xff"'}),
        "recipe.zip",
        None,
    ),
}
by_package = pytest.mark.parametrize(
    "package, filename, told", list(_PACKAGES.values()), ids=list(_PACKAGES)
)


def _tells_one_of(log: ServiceLog, told) -> bool:
    names = (told,) if isinstance(told, str) else told
    return any(log.telling(name, level=logging.WARNING) for name in names)


def _message(event: dict, delivered: int = 1) -> MagicMock:
    msg = MagicMock()
    msg.data = json.dumps(event).encode()
    msg.metadata.num_delivered = delivered
    msg.ack, msg.nak = AsyncMock(), AsyncMock()
    return msg


@by_package
async def test_an_event_whose_recipe_cannot_load_is_told_without_the_packages_text(
    package, filename, told, tmp_path
):
    """Through the consumer, whose dead-letter line prints the traceback."""
    template = {
        **TEMPLATE_DATA,
        "driver_filename": filename,
        "driver_sha256": hashlib.sha256(package).hexdigest(),
    }

    async def handler(event, session_factory, _dedupe_key):
        reader = _upstream(template=template)
        await _handle_provision_requested(event, session_factory, reader=reader)

    js = MagicMock()
    js.publish = AsyncMock()
    _calls, execute = _recipe_execute({"create_instance": CREATE_OK})
    with ServiceLog() as log, ExitStack() as stack:
        for p in _real_load_patches(execute, package, tmp_path):
            stack.enter_context(p)
        outcome = await process_reservation_message(
            _message(_event()), js, handler, _db_session_factory()
        )
    assert outcome == ("dlq" if told else "ack")
    assert log.holding(MARKER) == []
    if told:
        assert _tells_one_of(log, told)
        assert log.telling("nats_dlq_permanent", "recipe package cannot load", REQUEST_ID)


@by_package
def test_a_package_under_validation_is_told_without_its_text(package, filename, told):
    with ServiceLog() as log:
        report = validate_package(base64.b64encode(package).decode(), filename, "Hypervisor")
    assert report["valid"] is False
    assert log.holding(MARKER) == []
    if told != "SyntaxError":
        # A syntax error is the report's own sentence and has no line of the log.
        assert log.telling("under validation", level=logging.WARNING)
    if told is None and "metadata" not in str(report["policy"]["errors"]):
        assert log.telling(".py file 1 of 2 in the package")


@by_case
def test_a_driver_under_validation_is_told_without_its_text(monkeypatch, case):
    monkeypatch.setattr(settings, "validate_dry_run_timeout_seconds", SHORT_TIMEOUT_SECONDS)
    package = _zip({"driver.py": case.source.encode(), "driver_metadata.json": _METADATA})
    call = (base64.b64encode(package).decode(), "recipe.zip", "Hypervisor")
    with ServiceLog() as log:
        if case.raises:
            with pytest.raises(UnicodeDecodeError) as raised:
                validate_package(*call)
            assert raised.value.object == b""
        else:
            report = validate_package(*call)
            assert report["structural"]["passed"] and report["policy"]["passed"]
            assert [m["action"] for m in report["dry_run"]["methods"]][0] == "login"
    assert log.holding(MARKER) == []


def test_a_warning_of_the_parser_is_written_nowhere(tmp_path):
    """Python writes a parser's warning to stderr and not to the log, so it is looked for
    where `warnings` hands it over. The first call proves that this sees one."""
    source = f'NOTE = "\\{MARKER}"\n'.encode() + TEXT_CASES[0].source.encode()
    package = _zip({"driver.py": source, f"{MARKER}.py": source, "driver_metadata.json": _METADATA})
    (tmp_path / "driver.py").write_bytes(source)
    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        ast.parse(source, filename="driver.py")
        assert [str(w.message) for w in shown] == ["invalid escape sequence '\\M'"]
        shown.clear()
        assert validate_driver(tmp_path, "Hypervisor") == []
        report = validate_package(base64.b64encode(package).decode(), "recipe.zip", "Hypervisor")
    assert report["structural"]["passed"] and report["policy"]["passed"]
    assert shown == []


# --- what a recipe returned, in the consumer's own lines ---------------------------------


@pytest.mark.parametrize(
    "field_data, told",
    [
        ({MARKER: float("nan")}, "a value in field_data is a number that is not finite"),
        ({"note": MARKER + "\ud800"}, "a value in field_data holds a surrogate code point"),
        ({MARKER + "\ud800": 1}, "a key in field_data holds a surrogate code point"),
        ([MARKER], "field_data is an array, not an object"),
    ],
    ids=["number", "value", "key", "array"],
)
async def test_a_field_data_that_cannot_be_sent_is_told_by_its_kind(field_data, told):
    output = {"success": True, "instance_ref": MARKER, "field_data": field_data}
    create = {"success": True, "output": output, "error": None, "duration_ms": 1}
    _calls, execute = _recipe_execute({"create_instance": create})

    async def handler(event, session_factory, _dedupe_key):
        await _handle_provision_requested(event, session_factory, reader=_upstream())

    js = MagicMock()
    js.publish = AsyncMock()
    with (
        ServiceLog() as log,
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/recipe")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute),
        patch("app.services.nats_consumer._post_provision_result", new=AsyncMock()),
    ):
        outcome = await process_reservation_message(
            _message(_event()), js, handler, _db_session_factory()
        )
    assert outcome == "dlq"
    assert log.holding(MARKER) == []
    assert log.telling(told, REQUEST_ID, "dynamic_instance_create_field_data_refused")
    assert log.telling(told, "nats_dlq_permanent", "RecipeResultRefused")


async def test_a_device_create_that_cannot_be_encoded_is_told_by_class():
    """The backstop behind `field_data_problem`, through the line that prints a traceback."""
    import httpx

    async def handler(*_args):
        async with httpx.AsyncClient() as client:
            await nats_consumer._create_dynamic_device(
                client, str(uuid.uuid4()), RES_ID, {"note": MARKER + "\ud800"}, REQUEST_ID
            )

    js = MagicMock()
    js.publish = AsyncMock()
    with (
        ServiceLog() as log,
        patch("app.services.nats_consumer._post_provision_result", new=AsyncMock()),
    ):
        await process_reservation_message(_message(_event()), js, handler, _db_session_factory())
    assert log.holding(MARKER) == []
    assert log.telling("nats_dlq_permanent", "cannot be encoded (UnicodeEncodeError)")


@pytest.mark.parametrize("destroyed", [True, False])
async def test_a_compensating_destroy_is_told_by_its_request(destroyed):
    destroy = {"success": True, "output": {"success": destroyed}, "error": None, "duration_ms": 1}
    _calls, execute = _recipe_execute({"destroy_instance": destroy})
    with ServiceLog() as log:
        await _compensate(execute, MARKER)
    assert log.holding(MARKER) == []
    assert log.telling(REQUEST_ID, "by its instance_ref", "dynamic_instance_compensat")
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    assert any(MARKER in json.dumps(run.input_params) for run in runs)


# --- the words -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, told",
    [
        (None, "no text"),
        ("", "no text"),
        ({"a": 1}, "no text"),
        ("x", "1 character"),
        ("x" * 5049, "5049 characters"),
    ],
)
def test_a_length_is_told_in_characters(text, told):
    assert length_told(text) == told


class _NoMessage(Exception):
    def __str__(self):
        raise RuntimeError(MARKER)


def _syntax_error(source: str) -> SyntaxError:
    try:
        compile(source, "driver.py", "exec")
    except SyntaxError as exc:
        return exc
    raise AssertionError("it compiles")


@pytest.mark.parametrize(
    "exc, told",
    [
        (ValueError(MARKER), "ValueError, 12 characters"),
        (ValueError(), "ValueError, no text"),
        (_NoMessage(), "_NoMessage, no text"),
        (OSError(28, "full", MARKER), "OSError ENOSPC, 31 characters"),
        (OSError(MARKER), "OSError, 12 characters"),
        (OSError(MARKER, "x"), "OSError, 22 characters"),
        (_syntax_error(f"a = 1\n{MARKER} = ="), "SyntaxError on line 2, 47 characters"),
        (SyntaxError(MARKER), "SyntaxError, 12 characters"),
    ],
)
def test_a_failure_is_told_by_class_length_and_the_numbers_it_carries(exc, told):
    assert failure_told(exc) == told


@pytest.mark.parametrize(
    "result, error, told",
    [
        (None, "driver raised OSError", "driver raised OSError"),
        ({"success": False, "output": None}, "driver raised OSError", "driver raised OSError"),
        ({"success": False, "output": {"error": MARKER}}, "driver raised OSError", None),
        ({"success": True, "output": {"success": False}}, "driver reported failure", None),
        ({"success": True, "output": [MARKER]}, "driver reported failure", None),
        (
            {"success": True, "output": {"success": False, "error": MARKER}},
            MARKER,
            "driver reported failure, its error has 12 characters",
        ),
        (
            {"success": True, "output": {"success": False, "error": {"note": MARKER}}},
            json.dumps({"note": MARKER}),
            "driver reported failure, its error has 24 characters",
        ),
    ],
    ids=[
        "raised",
        "ended",
        "ended-beside-an-output",
        "no-error",
        "not-an-object",
        "its-own-error",
        "its-own-error-an-object",
    ],
)
def test_a_returned_failure_is_told_by_length_and_the_services_own_text_is_kept(
    result, error, told
):
    assert returned_failure_told(result, error) == (told or error)
