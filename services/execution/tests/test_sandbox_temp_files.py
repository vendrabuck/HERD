"""CFG-SBX-1: the sandbox's own files are removed on every exit path.

`execute_driver_method` writes three files to the temp directory for each call: the
context file (`herd_ctx_*`), the transcript file (`herd_tx_*`), and, when there are
keyword arguments, the arguments file (`herd_kw_*`). Whatever ends the call, none of
them is left afterwards:

- a context or argument value JSON cannot write (nested past the recursion limit, a
  type it does not know, a value that contains itself), which raises while the file
  is half written;
- a later file that cannot be made (a full disk);
- the dependency install raising before the child starts;
- the child refused a start, failing to start, or timing out;
- the call interrupted by a `BaseException` (a cancellation, an interrupt) while it
  waits on the child, and a cancellation of the coroutine that awaits the worker
  thread the call runs on;
- a retry through the route of a stored run whose arguments cannot be written (an
  execute's own arguments are bounded before any run or driver call, CFG-EXEC-18; a
  run stored before that bound holds the arguments it was sent, and its retry hands
  them to the sandbox, CFG-RUN-9);
- every way a real child ends: it answers, the driver raises, it exits with a
  status, it outlives the timeout, the driver removes the files itself (a file
  already gone is not an error);
- and the removal of one file failing, which still removes the others: whatever the
  kind of the refusal (a stubbed `PermissionError` or other `OSError`, or a real
  `IsADirectoryError` when the driver puts a directory where one of the files was),
  and, when two removals are refused, the error for the file removed first is the
  one raised.

The temp directory is the test's own (`private_temp_root`, services/execution/
conftest.py); each test lists it afterwards, keeping only the driver package
directories the test made.
"""

import asyncio
import errno
import itertools
import os
import shutil
import subprocess
import tempfile
import uuid
from unittest.mock import AsyncMock

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import get_current_user_payload
from app.services import driver_sandbox
from app.services import execution_service as ex_service
from app.services.driver_sandbox import (
    SERVICE_LIMIT_REFUSED_ERROR,
    ChildStartRefused,
    execute_driver_method,
)
from herd_common.collector_off import collector_off
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.timeout(60)

# The prefix of the driver package directories the tests make (services/execution/
# conftest.py), the one thing a test may leave in its temp root.
DRIVER_DIR_PREFIX = "herd_test_driver_"

# The prefixes of the files one call makes.
CALL_FILE_PREFIXES = ("herd_ctx_", "herd_tx_", "herd_kw_")

DRIVER = """
import os
import sys
import time

class Driver:
    def __init__(self, context):
        self.context = context

    def configure(self, commands):
        return {"success": True}

    def login(self, commands):
        raise RuntimeError("refused")

    def logout(self, commands):
        sys.exit(3)

    def status(self, commands):
        time.sleep(30)

    def reboot(self, commands):
        # The call's own files, removed by the driver before the call ends.
        for path in (sys.argv[3], sys.argv[4], os.environ["HERD_TRANSCRIPT_PATH"]):
            os.unlink(path)
        return {"success": True}

    def replace_with_a_directory(self, which):
        # One of the call's own files, replaced by a directory that holds a file.
        path = {
            "context": sys.argv[3],
            "transcript": os.environ["HERD_TRANSCRIPT_PATH"],
            "arguments": sys.argv[4],
        }[which]
        os.unlink(path)
        os.mkdir(path)
        open(os.path.join(path, "x"), "w").close()
        return {"success": True}
"""

ARGUMENTS = {"commands": ["hostname r1"]}
CONTEXT = {"HERD_device_name": "r1"}


def _driver_dir() -> str:
    path = tempfile.mkdtemp(prefix=DRIVER_DIR_PREFIX)
    with open(os.path.join(path, "driver.py"), "w") as f:
        f.write(DRIVER)
    return path


def _left_behind(root) -> list[str]:
    return sorted(p.name for p in root.iterdir() if not p.name.startswith(DRIVER_DIR_PREFIX))


def _prefix_of(path: str) -> str:
    """The CALL_FILE_PREFIXES entry the file at `path` was made with."""
    (prefix,) = [p for p in CALL_FILE_PREFIXES if os.path.basename(path).startswith(p)]
    return prefix


def _call_files(root) -> list[str]:
    """The files of a call in progress, by prefix, in CALL_FILE_PREFIXES order."""
    names = _left_behind(root)
    return [prefix for prefix in CALL_FILE_PREFIXES if any(n.startswith(prefix) for n in names)]


def _nested_past_the_recursion_limit():
    value: list = []
    for _ in range(5000):
        value = [value]
    return value


def _contains_itself():
    value: list = []
    value.append(value)
    return value


# --- a value JSON cannot write: the call raises while a file is half written ---

UNWRITABLE = {
    "arguments nested past the recursion limit": (
        "arguments",
        _nested_past_the_recursion_limit,
        RecursionError,
    ),
    "an argument JSON has no form for": ("arguments", object, TypeError),
    "an argument that contains itself": ("arguments", _contains_itself, ValueError),
    "a context nested past the recursion limit": (
        "context",
        _nested_past_the_recursion_limit,
        RecursionError,
    ),
    "a context value JSON has no form for": ("context", object, TypeError),
}


@pytest.mark.parametrize("case", list(UNWRITABLE), ids=list(UNWRITABLE))
def test_a_value_json_cannot_write_leaves_no_file_of_the_call(case, private_temp_root):
    where, make_value, raised = UNWRITABLE[case]
    driver_dir = _driver_dir()
    context = dict(CONTEXT)
    arguments = dict(ARGUMENTS)
    if where == "arguments":
        arguments["commands"] = make_value()
    else:
        context["HERD_banner"] = make_value()

    # Two cases write to the recursion limit; the collector is off for every case (#2036).
    with collector_off(), pytest.raises(raised):
        execute_driver_method(driver_dir, "configure", context, method_kwargs=arguments)

    assert _left_behind(private_temp_root) == []


# --- a raise between the files and the child's end ---


def _child_start_refused():
    try:
        raise OSError(11, "Resource temporarily unavailable")
    except OSError as exc:
        raise ChildStartRefused(11, "the child process could not start") from exc


def _child_cannot_start():
    raise FileNotFoundError(2, "No such file or directory", "python")


def _child_times_out():
    raise subprocess.TimeoutExpired(["python"], 1)


def _cancelled():
    raise asyncio.CancelledError()


def _interrupted():
    raise KeyboardInterrupt()


# Each: where the raise happens, what raises, and what the call does with it (an
# exception class it raises, or the error text it returns).
INTERRUPTED = {
    "the dependency install raises": ("install", _child_cannot_start, FileNotFoundError),
    "the child start is refused": ("child", _child_start_refused, SERVICE_LIMIT_REFUSED_ERROR),
    "the child cannot start": ("child", _child_cannot_start, FileNotFoundError),
    "the child times out": ("child", _child_times_out, "Execution timed out after 5s"),
    "the call is cancelled while the child runs": ("child", _cancelled, asyncio.CancelledError),
    "the call is interrupted while the child runs": ("child", _interrupted, KeyboardInterrupt),
}


@pytest.mark.parametrize("case", list(INTERRUPTED), ids=list(INTERRUPTED))
def test_a_raise_before_the_child_ends_leaves_no_file_of_the_call(
    case, private_temp_root, monkeypatch
):
    where, raise_it, outcome = INTERRUPTED[case]
    driver_dir = _driver_dir()
    seen: list[list[str]] = []

    def _raise(*args, **kwargs):
        # Every file of the call exists when the raise happens, so the test proves
        # they were made and then removed, never that they were not made.
        seen.append(_call_files(private_temp_root))
        raise_it()

    if where == "install":
        monkeypatch.setattr(driver_sandbox, "prepare_driver_dependencies", _raise)
    else:
        monkeypatch.setattr(driver_sandbox, "_run_child", _raise)

    if isinstance(outcome, str):
        result = execute_driver_method(
            driver_dir, "configure", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=5
        )
        assert result["success"] is False
        assert result["error"] == outcome
    else:
        with pytest.raises(outcome):
            execute_driver_method(
                driver_dir, "configure", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=5
            )

    assert seen == [list(CALL_FILE_PREFIXES)]
    assert _left_behind(private_temp_root) == []


# --- every way a real child ends ---

ENDINGS = {
    "the driver answers": ("configure", 10, True, None),
    "the driver raises": ("login", 10, False, "driver raised RuntimeError"),
    "the child exits with a status": ("logout", 10, False, "driver process exited with status 3"),
    "the child outlives the timeout": ("status", 1, False, "Execution timed out after 1s"),
    "the driver removes the files itself": ("reboot", 10, True, None),
}


@pytest.mark.parametrize("case", list(ENDINGS), ids=list(ENDINGS))
def test_every_ending_of_a_real_child_leaves_no_file_of_the_call(case, private_temp_root):
    action, timeout, success, error = ENDINGS[case]

    result = execute_driver_method(
        _driver_dir(), action, dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=timeout
    )

    assert result["success"] is success, result
    assert result["error"] == error
    assert _left_behind(private_temp_root) == []


# --- a file that cannot be made (a full disk) after the ones before it ---


@pytest.mark.parametrize("refused", CALL_FILE_PREFIXES)
def test_a_file_that_cannot_be_made_leaves_none_of_the_ones_before_it(
    refused, private_temp_root, monkeypatch
):
    real_named_temporary_file = tempfile.NamedTemporaryFile
    made: list[str] = []

    def _named_temporary_file(*args, **kwargs):
        if kwargs.get("prefix") == refused:
            made.extend(_call_files(private_temp_root))
            raise OSError(28, "No space left on device")
        return real_named_temporary_file(*args, **kwargs)

    monkeypatch.setattr(driver_sandbox.tempfile, "NamedTemporaryFile", _named_temporary_file)

    with pytest.raises(OSError, match="No space left on device"):
        execute_driver_method(
            _driver_dir(), "configure", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=10
        )

    assert made == list(CALL_FILE_PREFIXES[: CALL_FILE_PREFIXES.index(refused)])
    assert _left_behind(private_temp_root) == []


# --- a cancellation of the coroutine that awaits the worker thread ---


async def test_a_cancelled_awaiting_coroutine_leaves_no_file_once_the_call_ends(
    private_temp_root,
):
    """The callers run the sandbox on a worker thread (`nats_consumer._run_sandbox`,
    `execution_service.run_driver_action`). Cancelling the coroutine that awaits it
    does not stop the thread: the call ends at the timeout, and removes its files."""
    from app.services.nats_consumer import _run_sandbox

    task = asyncio.ensure_future(
        _run_sandbox(_driver_dir(), "status", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=1)
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    while _call_files(private_temp_root) != list(CALL_FILE_PREFIXES):
        assert loop.time() < deadline, _left_behind(private_temp_root)
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    deadline = loop.time() + 10
    while _left_behind(private_temp_root):
        assert loop.time() < deadline, _left_behind(private_temp_root)
        await asyncio.sleep(0.05)


# --- one removal failing still removes the others ---


def _permission_denied(path):
    return PermissionError(errno.EACCES, "Permission denied", path)


def _busy(path):
    return OSError(errno.EBUSY, "Device or resource busy", path)


# Two kinds of refused removal: the `PermissionError` subclass and a plain `OSError`.
REFUSAL_KINDS = {"permission denied": _permission_denied, "busy": _busy}


def _refuse_removals(monkeypatch, refusals: dict) -> list[OSError]:
    """Refuse the first removal of each call file whose prefix is in `refusals`
    with the error its factory makes, and remove every other file as usual.

    Patched under both names a file is removed by (`os.unlink` and `os.remove`),
    so the stub holds whichever one the sandbox calls. Returns the errors raised,
    in the order they were raised; each one's `filename` is the refused path.
    """
    real_unlink = os.unlink
    raised: list[OSError] = []

    def _remove(path, *args, **kwargs):
        name = os.path.basename(path)
        for prefix, make_error in refusals.items():
            if name.startswith(prefix) and all(e.filename != path for e in raised):
                raised.append(make_error(path))
                raise raised[-1]
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", _remove)
    monkeypatch.setattr(os, "remove", _remove)
    return raised


@pytest.mark.parametrize("kind", list(REFUSAL_KINDS))
@pytest.mark.parametrize("refused", CALL_FILE_PREFIXES)
def test_a_file_that_cannot_be_removed_does_not_keep_the_others(
    refused, kind, private_temp_root, monkeypatch
):
    raised = _refuse_removals(monkeypatch, {refused: REFUSAL_KINDS[kind]})

    with pytest.raises(OSError) as excinfo:
        execute_driver_method(
            _driver_dir(), "configure", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=10
        )

    # Only the file whose removal was refused is left (the stub refuses one removal,
    # then removes as the real call does); the test removes it so the fixture's own
    # check sees an empty root.
    assert len(raised) == 1
    assert excinfo.value is raised[0]
    assert _left_behind(private_temp_root) == [os.path.basename(raised[0].filename)]
    os.unlink(raised[0].filename)


# Two refused removals: which file is removed first, which second, and the kind of
# each refusal, in removal order (the call removes its files in CALL_FILE_PREFIXES
# order).
TWO_REFUSALS = {
    f"{first} {first_kind}, then {second} {second_kind}": (
        first,
        first_kind,
        second,
        second_kind,
    )
    for first, second in itertools.combinations(CALL_FILE_PREFIXES, 2)
    for first_kind, second_kind in itertools.permutations(REFUSAL_KINDS, 2)
}


@pytest.mark.parametrize("case", list(TWO_REFUSALS), ids=list(TWO_REFUSALS))
def test_of_two_refused_removals_the_first_is_raised_after_the_last_removal(
    case, private_temp_root, monkeypatch
):
    first, first_kind, second, second_kind = TWO_REFUSALS[case]
    raised = _refuse_removals(
        monkeypatch, {first: REFUSAL_KINDS[first_kind], second: REFUSAL_KINDS[second_kind]}
    )

    with pytest.raises(OSError) as excinfo:
        execute_driver_method(
            _driver_dir(), "configure", dict(CONTEXT), method_kwargs=ARGUMENTS, timeout=10
        )

    # Both removals were tried, in removal order, and the error raised is the one
    # for the file removed first; every file but the two refused ones is gone.
    assert [_prefix_of(e.filename) for e in raised] == [first, second]
    assert excinfo.value is raised[0]
    assert _left_behind(private_temp_root) == sorted(os.path.basename(e.filename) for e in raised)
    for error in raised:
        os.unlink(error.filename)


# --- a real refusal: the driver puts a non-empty directory where a call file was ---

# The driver method below, given the name of one of the call's files, removes that
# file and makes a directory holding one file at its path, so removing the path
# fails with `IsADirectoryError` (no stub: the real removal call is refused).
REPLACED_BY_A_DIRECTORY = {
    "the context file": ("context", "herd_ctx_"),
    "the transcript file": ("transcript", "herd_tx_"),
    "the arguments file": ("arguments", "herd_kw_"),
}


@pytest.mark.parametrize("case", list(REPLACED_BY_A_DIRECTORY), ids=list(REPLACED_BY_A_DIRECTORY))
def test_a_call_file_replaced_by_a_directory_raises_and_leaves_only_that_directory(
    case, private_temp_root
):
    which, prefix = REPLACED_BY_A_DIRECTORY[case]

    with pytest.raises(IsADirectoryError) as excinfo:
        execute_driver_method(
            _driver_dir(),
            "replace_with_a_directory",
            dict(CONTEXT),
            method_kwargs={"which": which},
            timeout=10,
        )

    # The other two files are gone; only the directory is left, and it is the path
    # the raised error names. The test removes it so the fixture's check passes.
    left = _left_behind(private_temp_root)
    assert len(left) == 1 and left[0].startswith(prefix), left
    directory = private_temp_root / left[0]
    assert directory.is_dir()
    assert excinfo.value.filename == str(directory)
    shutil.rmtree(directory)


# --- through the route: a retry of a stored run whose arguments cannot be written ---

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)
ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
DEVICE_ID = str(uuid.uuid4())


@pytest.fixture
async def admin_client():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async def _override_get_db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _seed_failed_run(input_params: dict) -> str:
    """A FAILED run row written through the session, as a run stored before its
    arguments were bounded (CFG-EXEC-18) or masked (CFG-EXEC-8) was."""
    async with TestSessionLocal() as session:
        run = ExecutionRun(
            device_id=uuid.UUID(DEVICE_ID),
            driver_id=uuid.uuid4(),
            driver_sha256="sha",
            action="configure",
            status="FAILED",
            user_id=uuid.UUID(ADMIN_PAYLOAD["sub"]),
            input_params=input_params,
            initiator="user",
        )
        session.add(run)
        await session.commit()
        return str(run.id)


async def _run_ids() -> list[str]:
    async with TestSessionLocal() as session:
        return [str(i) for i in (await session.execute(select(ExecutionRun.id))).scalars()]


async def test_a_retry_of_stored_arguments_that_cannot_be_written_leaves_no_file(
    admin_client, private_temp_root, monkeypatch
):
    """The real retry route, run row, worker thread, and sandbox: only the device and
    template reads and the driver download are stubbed. A request cannot carry
    arguments the sandbox cannot write (`POST /execute` and `/execute/internal`
    refuse them before any run or driver call, CFG-EXEC-18,
    `test_method_kwargs_depth.py`), but a retry hands the driver the arguments a
    stored run holds (CFG-RUN-9), and a run stored before that bound can hold
    arguments nested past what the arguments file's `json.dump` writes. The retry's
    new run fails with the fixed text, and the call leaves no file."""
    run_id = await _seed_failed_run(
        {
            "method_kwargs": {"commands": _nested_past_the_recursion_limit()},
            "method_kwargs_redacted": False,
            "dry_run": False,
        }
    )
    device = {
        "id": DEVICE_ID,
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        ex_router, "fetch_template", AsyncMock(return_value={"id": device["template_id"]})
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=_driver_dir()))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "validate_device_config", lambda *a, **k: None)
    monkeypatch.setattr(ex_service, "validate_device_config_with_schema", lambda *a, **k: None)
    reached: list[str] = []
    real_execute = ex_service.execute_driver_method

    def _execute(*args, **kwargs):
        reached.append("sandbox")
        return real_execute(*args, **kwargs)

    monkeypatch.setattr(ex_service, "execute_driver_method", _execute)

    # The arguments file's write runs to the recursion limit in the worker thread (#2036).
    with collector_off():
        response = await admin_client.post(f"/runs/{run_id}/retry")

    assert response.status_code == 200, response.text
    assert sorted(await _run_ids()) == sorted([run_id, response.json()["id"]])
    assert response.json()["status"] == "FAILED"
    assert response.json()["error"] == "execution failed: RecursionError"
    assert reached == ["sandbox"]
    assert _left_behind(private_temp_root) == []
