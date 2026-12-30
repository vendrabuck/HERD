import asyncio
import json
import logging
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import partial
from itertools import chain, repeat

import httpx
from fastapi import HTTPException
from herd_common.config_redaction import redact_command_text, redact_config
from herd_common.device_config import (
    ConfigValidationError,
    PublishedSchemaError,
    connection_type_supports_configure,
    judge_on_a_worker,
    validate_device_config,
    validate_device_config_with_schema,
)
from herd_common.field_masking import (
    FIELDS_UNKNOWN,
    keys_treated_as_password,
    password_field_keys,
)
from herd_common.read_transaction import end_read_transaction
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.config import settings
from app.models.execution_command import ExecutionCommand
from app.models.execution_run import ExecutionRun, RunInitiator
from app.services import configure_lease
from app.services.activity_events import activity_kind, stage_run_activity
from app.services.driver_loader import (
    DriverPackageError,
    driver_load_failure_text,
    get_driver_config_schema,
    get_driver_metadata,
    load_driver,
)
from app.services.driver_sandbox import (
    DriverContext,
    DryRunRefused,
    PasswordKeys,
    execute_driver_method,
    storable_driver_value,
    withheld_context_keys,
    written_context_keys,
)
from app.services.protected_ports import (
    PORT_ACTIONS,
    PORT_BUILD_ACTIONS,
    REFUSED_PROTECTED,
    REFUSED_UNJUDGEABLE,
    PortClearance,
    ProtectedPorts,
    clear_port_operation,
    named_ports,
)
from app.services.wiring import upstream

logger = logging.getLogger(__name__)


async def create_execution_run(
    db: AsyncSession,
    device_id: uuid.UUID,
    driver_id: uuid.UUID,
    driver_sha256: str,
    action: str,
    user_id: uuid.UUID,
    input_params: dict,
    reservation_id: uuid.UUID | None = None,
    port_a: str | None = None,
    port_b: str | None = None,
    method_kwargs: dict | None = None,
    dedupe_key: str | None = None,
    dry_run: bool = False,
    config_version_id: uuid.UUID | None = None,
    *,
    initiator: RunInitiator,
    retried_by: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
) -> ExecutionRun:
    """Write a run row, PENDING, and return it. `run_id` is its id when given.

    `initiator` is required and has no default (issue #1937, CFG-RUN-10): every writer
    says what started the run, in the same INSERT as the row. A run whose initiator is
    counted (`activity_events.INITIATOR_KINDS`) also stages one `device.activity`
    event in the same transaction, its `occurred_at` the row's `created_at` (issue
    #1944, CFG-RUN-11). A value outside
    `RunInitiator`, and `unknown` (the value only migration 0027 writes), raise
    ValueError before anything is written; a value `INITIATOR_KINDS` does not classify
    raises KeyError before the row is added to the session. `retried_by` is the
    retrying admin's id, given exactly when the initiator is `retry`; anything else
    raises ValueError.

    Every column is given a value here, so the row needs no read after the commit and the
    session is left in no transaction: the caller's next step is usually a driver call
    (issue #2386, CFG-EXEC-24).
    """
    initiator = RunInitiator(initiator)
    if initiator is RunInitiator.UNKNOWN:
        raise ValueError("a run's initiator must name what started it, not 'unknown'")
    if (initiator is RunInitiator.RETRY) != (retried_by is not None):
        raise ValueError("retried_by is given exactly when the initiator is 'retry'")
    # Classified before the row is added to the session: an initiator the table does
    # not name raises KeyError here and leaves no run pending in the caller's session
    # (issue #1944, CFG-RUN-11).
    kind = activity_kind(initiator)
    input_params = dict(input_params)
    # The keyword arguments are kept for queryability in a MASKED form only
    # (herd_common.config_redaction): a `configure` call's arguments are the
    # device configuration, and the run reads return input_params. Whether
    # anything was masked is recorded beside it, so a retry knows the stored
    # copy is not the configuration and must read it back from its config
    # version (retry_run). A row without `method_kwargs_redacted` predates the
    # rule and holds its arguments as sent.
    if method_kwargs:
        stored_kwargs, masked = redact_config(method_kwargs)
        input_params["method_kwargs"] = stored_kwargs
        input_params["method_kwargs_redacted"] = masked
    # The config version a pushed configuration came from, when the caller
    # names one (inventory's two apply paths do): the reference a retry reads
    # the full configuration back from.
    if config_version_id is not None:
        input_params["config_version_id"] = str(config_version_id)
    # Record whether the run is a dry run (issue #1091), so a retry repeats
    # what the original run was: the sandbox receives dry_run only in its own
    # copy of the context, which is never stored. Always written, False
    # included, so a row WITHOUT the key is one that predates the record and
    # its mode is unknown (retry_run refuses those). Callers that never dry-run
    # (the NATS consumer) record False truthfully by default.
    input_params["dry_run"] = bool(dry_run)
    # One clock read is the row's created_at and, for a counted run, its activity
    # event's occurred_at (issue #1944, CFG-RUN-11).
    created_at = datetime.now(timezone.utc)
    run = ExecutionRun(
        id=run_id or uuid.uuid4(),
        device_id=device_id,
        driver_id=driver_id,
        driver_sha256=driver_sha256,
        action=action,
        status="PENDING",
        reservation_id=reservation_id,
        user_id=user_id,
        initiator=initiator.value,
        retried_by=retried_by,
        input_params=input_params,
        port_a=port_a,
        port_b=port_b,
        dedupe_key=dedupe_key,
        created_at=created_at,
        output=None,
        error=None,
        started_at=None,
        completed_at=None,
        duration_ms=None,
    )
    db.add(run)
    # Staged before the commit, so the run row and its event commit together or not
    # at all; a run whose initiator is not counted stages nothing.
    await stage_run_activity(
        db,
        kind=kind,
        device_id=device_id,
        reservation_id=reservation_id,
        occurred_at=created_at,
    )
    await db.commit()
    return run


# The statuses a run can still move from; every write of a run's status is conditional on
# them, so a run that ended keeps its outcome.
UNFINISHED_RUN_STATUSES = ("PENDING", "RUNNING")

# How long a finished driver call's result is tried for. The window alone ends the trying:
# the waits between tries are these, the last one repeated, so tries that fail at once, as
# they do while the database restarts, use the window too. A try that hangs, on a connection
# that went silent, is cut so that another connection gets its turn, and the last one is cut
# where the window ends.
RESULT_WRITE_DELAYS_SECONDS = (0, 0.5, 1, 2, 4, 8)
RESULT_WRITE_TRY_SECONDS = 20
RESULT_WRITE_WINDOW_SECONDS = 60


class RunRowGone(Exception):
    """The run's row does not exist, so nothing can be stored on it."""


def _run_values(
    status: str,
    output: str | None = None,
    error: str | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    duration_ms: int | None = None,
) -> dict:
    """The columns one status write sets: the status and every argument that is not None."""
    given = {
        "output": output,
        "error": error,
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_ms": duration_ms,
    }
    return {"status": status} | {key: value for key, value in given.items() if value is not None}


def _show_on(run: ExecutionRun, values: dict) -> ExecutionRun:
    """Set `values` on the loaded row as already stored, so no later flush writes them."""
    for key, value in values.items():
        set_committed_value(run, key, value)
    return run


async def _move_unfinished(db: AsyncSession, run_id: uuid.UUID, values: dict) -> bool:
    """THE statement that writes a run's status: a compare-and-swap on
    `UNFINISHED_RUN_STATUSES`, committed. False when no unfinished run has this id."""
    moved = await db.execute(
        update(ExecutionRun)
        .where(ExecutionRun.id == run_id, ExecutionRun.status.in_(UNFINISHED_RUN_STATUSES))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return moved.rowcount == 1


async def _read_stored(db: AsyncSession, run_id: uuid.UUID) -> ExecutionRun | None:
    """The run as the database holds it now; the session is left in no transaction."""
    stored = await db.get(ExecutionRun, run_id, populate_existing=True)
    await end_read_transaction(db)
    return stored


async def update_execution_run(
    db: AsyncSession, run: ExecutionRun, status: str, **fields
) -> ExecutionRun:
    """Move an unfinished run to `status`, set the `fields` that are not None (those of
    `_run_values`), and return the run as it is stored.

    One compare-and-swap on `UNFINISHED_RUN_STATUSES`. A run another writer finished
    meanwhile keeps what is stored, which is returned after a WARNING; a row that is gone
    raises RunRowGone. The session is left in no transaction (issue #2386, CFG-EXEC-24).
    """
    run_id = run.id
    values = _run_values(status, **fields)
    if await _move_unfinished(db, run_id, values):
        return _show_on(run, values)
    stored = await _read_stored(db, run_id)
    if stored is None:
        raise RunRowGone(str(run_id))
    logger.warning(
        "Run %s was already %s when it was to be stored as %s; it is left as it is",
        run_id,
        stored.status,
        status,
        extra={"action": "run_already_finished", "run_id": str(run_id)},
    )
    return stored


async def store_run_result(
    db: AsyncSession, run: ExecutionRun, status: str, **fields
) -> ExecutionRun:
    """Store what a driver call that has ended left behind: THE writer of a run's result.

    `update_execution_run`, tried again when it fails or hangs until
    `RESULT_WRITE_WINDOW_SECONDS` are over, each time on a connection taken from the pool
    again. When every try failed, or the row is gone, the result is logged as not stored
    and the run is returned with it all the same: the device did what the driver answered,
    so the caller goes on with that answer, and a lost database never makes a failure of
    it. The row then stays as it was, unfinished, unless a commit landed whose answer was
    lost (issue #2386, CFG-EXEC-25). Never raises an `Exception`.
    """
    error_class = None
    now = asyncio.get_running_loop().time
    over_at = now() + RESULT_WRITE_WINDOW_SECONDS
    for delay in chain(RESULT_WRITE_DELAYS_SECONDS, repeat(RESULT_WRITE_DELAYS_SECONDS[-1])):
        cut_at = min(now() + RESULT_WRITE_TRY_SECONDS, over_at)
        try:
            async with asyncio.timeout_at(cut_at):
                return await update_execution_run(db, run, status, **fields)
        except Exception as exc:
            error_class = type(exc).__name__
            await _forget_failed_write(db, run, cut_at)
            if isinstance(exc, RunRowGone) or now() + delay >= over_at:
                break
        await asyncio.sleep(delay)
    logger.error(
        "The result of run %s (%s) could not be stored (%s); its row may stay unfinished",
        run.id,
        status,
        error_class,
        extra={
            "action": "run_result_not_stored",
            "run_id": str(run.id),
            "error_class": error_class,
        },
    )
    return _show_on(run, _run_values(status, **fields))


async def _forget_failed_write(db: AsyncSession, run: ExecutionRun, cut_at: float) -> None:
    """Make a session usable again after a write on it failed, without losing `run`.

    A rollback expires every row of the session, and reading an expired row needs the
    database, so `run` leaves the session first and keeps what it holds. The rollback is
    part of the try that failed and is cut where that is, at `cut_at` on the loop's clock.
    """
    if run in db:
        db.expunge(run)
    try:
        async with asyncio.timeout_at(cut_at):
            await db.rollback()
    except Exception:
        # The connection cannot even be rolled back: drop it, and the transaction with it.
        await db.invalidate()


async def get_execution_run(db: AsyncSession, run_id: uuid.UUID) -> ExecutionRun | None:
    return await db.get(ExecutionRun, run_id)


async def insert_command_log(
    db: AsyncSession,
    run_id: uuid.UUID,
    rows: list[dict],
) -> int:
    """Insert per-command transcript rows for a run; return how many were stored.

    `rows` comes straight from `driver_sandbox.execute_driver_method`'s return
    dict under the `transcript` key. Each row may have any subset of keys
    {command, response, duration_ms, exit_status}; only `command` is required.
    A row that is not an object, or whose `command` is missing or falsy, is skipped
    with a warning. Each value is made storable in its column by
    `driver_sandbox.storable_driver_value` (CFG-EXEC-15): a missing or falsy
    `exit_status` is `ok`.

    The seq is the row's place among the rows with a command (1-based), kept when a
    row is not stored, so a gap shows where it was. Callers should not rely on this
    ordering reflecting wall-clock time across concurrent runs of the same driver;
    per-run order is preserved.

    The rows are flushed together inside a SAVEPOINT (CFG-EXEC-12). When the
    database refuses that flush, the savepoint alone is rolled back, an INFO line
    says the batch is retried row by row (its row count and the error's class name),
    and each row is flushed again in a savepoint of its own, so a row the database
    refuses costs only itself. A WARNING names the refused rows by count and the
    errors' class names, never a value, and only when at least one row was refused.
    The session's own transaction stays usable either way, so the caller still
    records the run's outcome. A plain rollback would expire the run object, whose
    next attribute read is a load an async session cannot make implicitly.
    """
    if not rows:
        return 0
    values: list[dict] = []
    seq = 0
    for row in rows:
        command = row.get("command") if isinstance(row, dict) else None
        if not command:
            logger.warning(
                "Skipping command-log row with no command",
                extra={"run_id": str(run_id), "row_type": type(row).__name__},
            )
            continue
        seq += 1
        values.append(
            {
                "run_id": run_id,
                "seq": seq,
                "command": storable_driver_value(command, ExecutionCommand.command),
                "response": storable_driver_value(row.get("response"), ExecutionCommand.response),
                "duration_ms": storable_driver_value(
                    row.get("duration_ms"), ExecutionCommand.duration_ms
                ),
                "exit_status": storable_driver_value(
                    row.get("exit_status") or "ok", ExecutionCommand.exit_status
                ),
            }
        )
    if not values:
        return 0
    try:
        async with db.begin_nested():
            db.add_all([ExecutionCommand(**value) for value in values])
        stored = len(values)
    except Exception as exc:
        logger.info(
            "Command-log batch the database refused is retried row by row",
            extra={
                "run_id": str(run_id),
                "row_count": len(values),
                "error_class": type(exc).__name__,
            },
        )
        stored = 0
        refused_classes: list[str] = []
        for value in values:
            try:
                async with db.begin_nested():
                    db.add(ExecutionCommand(**value))
                stored += 1
            except Exception as row_exc:
                refused_classes.append(type(row_exc).__name__)
        if refused_classes:
            logger.warning(
                "Command-log rows the database refused were not stored",
                extra={
                    "run_id": str(run_id),
                    "row_count": len(values),
                    "refused_count": len(refused_classes),
                    "error_classes": sorted(set(refused_classes)),
                },
            )
    await db.commit()
    return stored


async def list_command_log(
    db: AsyncSession,
    run_id: uuid.UUID,
) -> list[ExecutionCommand]:
    result = await db.execute(
        select(ExecutionCommand)
        .where(ExecutionCommand.run_id == run_id)
        .order_by(ExecutionCommand.seq)
    )
    return list(result.scalars().all())


async def list_execution_runs(
    db: AsyncSession,
    device_id: uuid.UUID | None = None,
    reservation_id: uuid.UUID | None = None,
    status_filter: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    skip: int = 0,
    limit: int = 50,
    visible_device_ids: set[uuid.UUID] | None = None,
    initiators: list[RunInitiator] | None = None,
    exclude_initiators: list[RunInitiator] | None = None,
) -> tuple[list[ExecutionRun], int]:
    """Filter, count, and page execution runs, newest first.

    `visible_device_ids` None means no device filter (an admin); a set keeps only
    runs on those devices, an empty set none, so the count and the page agree.
    `initiators` keeps runs whose initiator is any of them and `exclude_initiators`
    drops runs whose initiator is any of them (CFG-RUN-2); None or an empty list is
    no filter. Every filter narrows the visibility filter, never widens it.
    """
    query = select(ExecutionRun)
    if visible_device_ids is not None:
        query = query.where(ExecutionRun.device_id.in_(visible_device_ids))
    if initiators:
        query = query.where(ExecutionRun.initiator.in_([RunInitiator(v).value for v in initiators]))
    if exclude_initiators:
        query = query.where(
            ExecutionRun.initiator.not_in([RunInitiator(v).value for v in exclude_initiators])
        )
    if device_id is not None:
        query = query.where(ExecutionRun.device_id == device_id)
    if reservation_id is not None:
        query = query.where(ExecutionRun.reservation_id == reservation_id)
    if status_filter is not None:
        query = query.where(ExecutionRun.status == status_filter)
    if created_after is not None:
        query = query.where(ExecutionRun.created_at >= created_after)
    if created_before is not None:
        query = query.where(ExecutionRun.created_at < created_before)

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    result = await db.execute(
        # Newest first, then id ascending (issue #1589), so offset pages are disjoint.
        query.order_by(ExecutionRun.created_at.desc(), ExecutionRun.id).offset(skip).limit(limit)
    )
    return list(result.scalars().all()), total


def build_context(
    device_data: dict,
    device_id: uuid.UUID,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID | None = None,
) -> DriverContext:
    """Build the context dict passed to the Driver.__init__().

    All device field_data keys are prefixed with HERD_ to distinguish them
    from user-defined variables in driver code. The device metadata is written
    after them, and the returned context lists the metadata keys it wrote on
    this call as `written` (issue #1785).
    """
    context = {}
    field_data = device_data.get("field_data", {})
    for key, value in field_data.items():
        context[f"HERD_{key}"] = value

    metadata = {
        "HERD_device_id": str(device_id),
        "HERD_device_name": device_data.get("name", ""),
        "HERD_connection_type": device_data.get("connection_type", ""),
        "HERD_reservation_id": str(reservation_id) if reservation_id else None,
        "HERD_user_id": str(user_id),
    }
    context.update(metadata)
    return DriverContext(context, written=metadata)


# What a run record holds in place of a value the password rule covers.
REDACTED_IN_RUN = "***REDACTED***"


def redact_context_for_logging(context: dict, password_keys: set[str]) -> dict:
    """Return a copy of context with password fields redacted.

    password_keys should contain the HERD_-prefixed keys `extract_password_keys`
    names (and a recipe's secret entries). The entries masked are
    `driver_sandbox.withheld_context_keys`: the ones those keys match in any case (a
    `PasswordKeys.exact` member by its own key only), except an entry the context's
    builder wrote (issue #1785).
    """
    withheld = withheld_context_keys(context, password_keys)
    redacted = {}
    for key, value in context.items():
        if key in withheld:
            redacted[key] = REDACTED_IN_RUN
        else:
            redacted[key] = value
    return redacted


def extract_password_keys(template_data: dict, context: dict) -> PasswordKeys:
    """The HERD_-prefixed keys the password exclusion withholds for this template.

    Every field key the template defines as a field that counts as `password`
    (`herd_common.field_masking.password_field_keys`), matched in any case, and every
    field entry of `context` (an entry its builder did not write,
    `DriverContext.written`) whose bare key
    `herd_common.field_masking.keys_treated_as_password` treats as password-typed: on
    a device template, a key the template does not define as a field of a known
    non-password type; on a dynamic template, only such a key that equals a password
    field's key in another case, since a recipe's returned instance attributes are
    stored without a template field (`docs/DRIVERS.md`, "Credentials in returned
    field_data"). An entry the template does not define as a field is matched by its own
    key only (`driver_sandbox.PasswordKeys.exact`), so a field of another type whose
    key differs from it only in case keeps its value.

    When the template does not name its fields (`FIELDS_UNKNOWN`), every field entry of
    `context` is withheld, on every template type. The driver still receives every value
    in its context.
    """
    sections = template_data.get("sections")
    any_case = {f"HERD_{key}" for key in password_field_keys(sections)}
    written = written_context_keys(context)
    entries = {
        key.removeprefix("HERD_"): key
        for key in context
        if key not in written and key.startswith("HERD_")
    }
    treated = keys_treated_as_password(sections, template_data.get("template_type"), entries)
    if treated is FIELDS_UNKNOWN:
        return PasswordKeys(any_case, entries.values())
    return PasswordKeys(any_case, (entries[key] for key in treated))


def stored_run_output(output, recipe_template: dict | None) -> str | None:
    """The text a run stores for what a driver call returned, None for a falsy answer.

    `recipe_template` is the instance's template when the driver is a Hypervisor recipe,
    else None, and the answer of any other driver is stored as it is. A recipe step's is
    stored as `_recipe_output_in_run` says (DYN-CTX-6). `output` itself is never changed:
    the caller goes on with what the recipe returned.
    """
    if not output:
        return None
    if recipe_template is not None:
        output = _recipe_output_in_run(output, recipe_template)
    return json.dumps(output, default=str)


def _recipe_output_in_run(output, template: dict):
    """A copy of a recipe step's answer whose `field_data` follows the template's types.

    `REDACTED_IN_RUN` stands for the value of each `field_data` key that
    `herd_common.field_masking.keys_treated_as_password` names, the keys inventory masks
    for an account that may not see passwords, and for every value when the template does
    not name its fields (`FIELDS_UNKNOWN`). It stands for the whole `field_data` when that
    is not an object, and for the whole answer when that is not one: neither has keys to
    judge. Every other key of the answer is kept.
    """
    if not isinstance(output, dict):
        return REDACTED_IN_RUN
    if "field_data" not in output:
        return output
    field_data = output["field_data"]
    if not isinstance(field_data, dict):
        return {**output, "field_data": REDACTED_IN_RUN}
    treated = keys_treated_as_password(
        template.get("sections"), template.get("template_type"), field_data
    )
    keys = PasswordKeys(exact=field_data if treated is FIELDS_UNKNOWN else treated)
    return {**output, "field_data": redact_context_for_logging(field_data, keys)}


def _inventory_failure_text(exc: Exception) -> str:
    """HERD-authored text for a failed inventory read (issue #1093).

    Never `str(exc)`: an httpx exception carries the internal inventory URL, and
    an upstream body is foreign text. Only the upstream status or the exception
    class is kept, the forms the AI tool errors use.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"upstream service answered HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TransportError):
        return f"upstream service unreachable ({type(exc).__name__})"
    if isinstance(exc, UpstreamBodyUnusable):
        return "upstream service answered with a malformed body"
    return type(exc).__name__


async def _fetch_inventory_internal(path: str, what: str, not_found_detail: str) -> dict:
    """GET an inventory internal route with the internal token and 10 seconds.

    404 is relayed as 404 `not_found_detail`; any other failure, a 200 whose body is
    not a JSON object included, is 503 `Failed to fetch <what>: <HERD-authored text>`
    (fail closed). The full exception text goes to the log message only; an unusable
    body's is fixed text with `read_json_body`'s reason, never the body.
    """
    url = f"{settings.inventory_service_url}{path}"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                url,
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
            if resp.status_code == 404:
                raise HTTPException(status_code=404, detail=not_found_detail)
            resp.raise_for_status()
            return read_json_body(resp, expect=dict)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to fetch %s from inventory (%s): %s", what, type(exc).__name__, exc)
        raise HTTPException(
            status_code=503, detail=f"Failed to fetch {what}: {_inventory_failure_text(exc)}"
        )


# Inventory answers a device whose stored field_data nests deeper than its bound
# without the top-level keys that make it so, and says so in this key (INV-DEV-19,
# issue #1842). A driver given that device's context would run with fields missing.
FIELD_DATA_WITHHELD_KEY = "field_data_withheld"

DEVICE_FIELD_DATA_WITHHELD_ERROR = "device_field_data_withheld"
DEVICE_FIELD_DATA_WITHHELD_MESSAGE = (
    "Inventory answered this device without part of its stored field_data, which is "
    "nested too deeply to answer, so no action can run against it until an admin "
    "replaces its field_data."
)


def device_field_data_withheld(device_data: dict) -> bool:
    """Whether inventory answered `device_data` with part of its stored field_data
    withheld: THE one check of execution's driving paths (`fetch_device` for the
    on-demand routes and the health poll, `nats_consumer.wiring_switch_withheld_reason`
    for wiring). A missing key, as an inventory from before the field answers, reads as
    False; any value but a missing key or False reads as True (fail closed)."""
    return device_data.get(FIELD_DATA_WITHHELD_KEY, False) is not False


async def fetch_device(device_id: uuid.UUID) -> dict:
    """Fetch device details from inventory service.

    Uses the token-guarded /internal route: this is a service-to-service call
    (the health scheduler has no user JWT, and on-demand execution authenticates
    downstream with X-Internal-Token), so it must not hit the Bearer-only
    /devices/{id} route, which returns 401 for a token-only caller.

    A device inventory answered with part of its field_data withheld
    (`device_field_data_withheld`) is refused with 409 `{"error":
    "device_field_data_withheld", "message": DEVICE_FIELD_DATA_WITHHELD_MESSAGE}`,
    before any caller builds a context, writes a run, or loads a driver: a permanent
    condition of the row, which retrying does not change (CFG-EXEC-17).
    """
    device_data = await _fetch_inventory_internal(
        f"/devices/{device_id}/internal", "device", f"Device {device_id} not found"
    )
    if device_field_data_withheld(device_data):
        logger.warning(
            "Device %s was answered with part of its field_data withheld; refused",
            device_id,
            extra={"action": "device_field_data_withheld_refused", "device_id": str(device_id)},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": DEVICE_FIELD_DATA_WITHHELD_ERROR,
                "message": DEVICE_FIELD_DATA_WITHHELD_MESSAGE,
            },
        )
    return device_data


async def fetch_template(template_id: str) -> dict:
    """Fetch template details from inventory service.

    Uses the token-guarded /internal route for the same reason as fetch_device:
    a token-only caller gets 401 from the Bearer-only /templates/{id} route.
    """
    return await _fetch_inventory_internal(
        f"/templates/{template_id}/internal", "template", f"Template {template_id} not found"
    )


def driver_result_failed(result: dict) -> tuple[bool, str | None]:
    """Decide whether a sandboxed driver call failed, returning (failed, error).

    The sandbox's top-level ``result['success']`` is TRANSPORT-level: it is True
    whenever the driver subprocess exits 0, i.e. the method ran without raising.
    A driver method that RETURNS ``{"success": False, ...}`` without raising (the
    mock drivers' HERD_mock_fail_actions convention, and any real driver that
    reports a failure in its return value rather than by raising) is therefore a
    semantic failure the transport flag misses (issue #370). An output with no
    ``success`` key is a bare-data return and counts as success, so a driver
    that returns plain data is unaffected; a PRESENT ``success`` key is judged
    falsy (False, 0, empty string all fail), since the sandbox boundary is
    JSON and a driver is free to violate the ``bool`` contract with a falsy
    sentinel. connect_ports/disconnect_ports follow the
    ``{"success": bool, ...}`` return shape. The Hypervisor recipe path does
    NOT gate through this helper: ``_recipe_reported_success`` layers a
    stricter missing-key-is-failure rule on top of it.

    Returns (True, error) on a sandbox failure (raise/timeout/signal) or a
    driver-result failure, else (False, None). The error a driver returned is a
    driver-produced value that a run row's `error` and a wiring row's `last_error`
    (both text columns) store, so it comes back as text storable there
    (`driver_sandbox.storable_driver_value`, CFG-EXEC-15): a string with each NUL and
    surrogate escaped, any other value as its JSON text. A missing or falsy one (None,
    an empty string, 0, false, an empty list or object) is `driver reported failure`.
    """
    if not result.get("success"):
        return True, result.get("error") or "driver reported failure"
    output = result.get("output")
    if isinstance(output, dict) and "success" in output and not output["success"]:
        error = output.get("error")
        if not error:
            return True, "driver reported failure"
        return True, storable_driver_value(error, ExecutionRun.error)
    return False, None


def vlan_create_reported_created(result: dict | None) -> bool:
    """Whether a successful Layer 2 `create_vlan` run reported that it CREATED the VLAN
    (issue #1769), the one reading of that answer.

    True only when the driver's returned dict carries `created` with the JSON value
    `true` (Python `True`, compared by identity): the VLAN was not on the switch before
    the call. Every other answer means "already present, or the driver cannot tell":
    `created` false, absent (a driver written before the key existed), or any value but
    `True` (`1`, `"true"`, null), and a result or output that is not a dict. HERD
    deletes a VLAN at release only from switches where this returned True, so every
    doubtful answer errs toward leaving the VLAN on the switch. The caller judges
    success first (`driver_result_failed`); this reads nothing else.
    """
    if not isinstance(result, dict):
        return False
    output = result.get("output")
    return isinstance(output, dict) and output.get("created") is True


# The fixed `error` a device verdict carries when a SUCCESS `status` run's
# answer says the device is unreachable (`status_output_says_unreachable`). It
# is HERD-authored text, never the driver's own `error`.
STATUS_UNREACHABLE_ERROR = "device reported unreachable"


def status_output_says_unreachable(output: str | None) -> bool:
    """Whether a `status` run's stored output reports the device unreachable.

    The one reading of a `status` answer's reachability (issues #1694, #1702),
    used by every reader that reports a DEVICE verdict from a `status` run: the
    health poll (`health_scheduler.fire_poll`) and the device check
    (`routers.executions.device_check`). Both apply it only to a run that ended
    `SUCCESS`; a run that failed keeps its own status and error. The run row
    itself is never changed by it: `driver_result_failed` fails a run only on a
    present falsy `success` key, so a `status` that returns
    `{"reachable": False, ...}` ends `SUCCESS` and records what the driver call
    did (CFG-RUNSTATE-4).

    The device is unreachable when the decoded output is a dict with a PRESENT
    `reachable` key whose value is falsy (False, 0, empty string, null, an empty
    list or dict: the same falsy rule `driver_result_failed` applies to
    `success`), or when it carries a dict `output` with such a key, the
    Management shape `{"success": true, "output": {"reachable": false}}` the
    driver guide's example taught before #1694.

    Anything else is not an unreachable answer: no output (`run_driver_action`
    stores None for an empty or falsy return), text that is not JSON, JSON that
    is not an object, or an object with no `reachable` key at either place, so
    a bare-data driver that never reports reachability is unaffected.
    """
    if not output:
        return False
    try:
        decoded = json.loads(output)
    except ValueError:
        return False
    if not isinstance(decoded, dict):
        return False
    if "reachable" in decoded and not decoded["reachable"]:
        return True
    nested = decoded.get("output")
    return isinstance(nested, dict) and "reachable" in nested and not nested["reachable"]


def _assert_action_permitted(device_data: dict, action: str) -> None:
    """Refuse an action before any run row is created or driver loaded (issue #870).

    Execution accepted `configure` for any connection type: inventory's
    `_assert_driver_can_configure` (services/manage_guard.py) gates its own two
    apply routes, but execution's `/execute` and `/execute/internal` (and the AI
    commit path, which POSTs straight to `/execute`) never checked the driver's
    contract at all, so an apply against a driver whose contract has no
    `configure` (anything outside
    herd_common.device_config.CONFIGURE_CONNECTION_TYPES) was accepted and only
    failed at drive time, deep inside the sandbox. Mirrors inventory's 409
    detail shape (error/connection_type/driver/message) so both surfaces read
    the same way to a caller.

    A device with no resolvable driver (`driver_id` missing or null: no driver
    on the device's template) is refused here for EVERY action, not only
    configure, because there is nothing to load; inventory's gate deliberately
    no-ops on this case for apply scheduling, but execution has no scheduling
    row to leave alone, only a driver load about to hit `uuid.UUID(None)`.
    """
    if device_data.get("driver_id") is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "device_has_no_driver",
                "message": (
                    f"Device {device_data.get('name') or device_data.get('id')} has no "
                    "driver assigned, so no action can run against it."
                ),
            },
        )
    if action != "configure":
        return
    connection_type = device_data.get("connection_type")
    if connection_type_supports_configure(connection_type):
        return
    raise HTTPException(
        status_code=409,
        detail={
            "error": "driver_cannot_configure",
            "connection_type": connection_type,
            "driver": device_data.get("driver_name"),
            "message": (
                f"This device's driver implements the {connection_type} "
                "contract, which has no configure method, so a config apply "
                "cannot run. Config versions on this device store intent only."
            ),
        },
    )


# The answers of a manual port action the protected-port check refuses (BB-PROT-3 to
# BB-PROT-5). Fixed text: never a port name or an action the caller sent (issue #1458).
PROTECTED_PORT_BUILD_DETAIL = {
    "error": "port_protected",
    "message": (
        "A port this action names is protected: it is an end of a shared connection, "
        "and HERD never connects it or adds it to a VLAN."
    ),
}
PROTECTED_PORT_UNDO_DETAIL = {
    "error": "port_protected",
    "message": (
        "A port this action names is protected: it is an end of a shared connection, "
        "and HERD removes it from a cross-connect or a VLAN only to undo its own "
        "wiring, never from a manual run or a run retry."
    ),
}
PORT_ARGUMENTS_UNJUDGEABLE_DETAIL = (
    "This device has a protected port, so a port action on it must name its ports only "
    "as port, port_a, or port_b, each a string, beside vlan_id and tag; these arguments "
    "cannot be checked for protected ports, so nothing was run"
)
PROTECTED_PORTS_UNAVAILABLE_DETAIL = (
    "Could not read the device's protected ports from cabling; nothing was run. Retry the request."
)


async def _assert_ports_unprotected(
    device_id: uuid.UUID,
    action: str,
    port_a: str | None,
    port_b: str | None,
    method_kwargs: dict | None,
) -> PortClearance | None:
    """Refuse a manual port action on a protected port before any run row is written or
    driver loaded (BB-PROT-3 to BB-PROT-5); None for an action that is not a port action.

    `POST /execute` and a run retry reach a driver only through `run_driver_action`,
    which calls this first. For `connect_ports`, `disconnect_ports`, `add_to_vlan`, and
    `remove_from_vlan`, the device's protected ports are read from cabling first, once,
    and the ports the call names (`protected_ports.named_ports`) are judged by
    `clear_port_operation` against that read, never as a ledger undo, so a removal is
    refused here too. Names are compared without regard to case or surrounding spaces
    (`fold_names` True; no other caller asks for it): 503
    `PROTECTED_PORTS_UNAVAILABLE_DETAIL` when cabling gives no usable answer
    (`ProtectedPortsUnavailable`, logged by class name); 409
    `PROTECTED_PORT_BUILD_DETAIL` or `PROTECTED_PORT_UNDO_DETAIL` when it names a
    protected port; 422 `PORT_ARGUMENTS_UNJUDGEABLE_DETAIL` when its arguments cannot be
    judged and the device has at least one protected port. On a device with none, any
    arguments pass, as they did before the check existed. Returns the clearance
    otherwise.
    """
    if action not in PORT_ACTIONS:
        return None
    ports = named_ports(port_a, port_b, method_kwargs)
    try:
        protected = ProtectedPorts(await upstream.fetch_protected_ports([device_id]))
    except upstream.TransientUpstreamError as exc:
        logger.warning(
            "Protected-port read for a manual %s on device %s failed (%s)",
            action,
            device_id,
            type(exc).__name__,
            extra={"device_id": str(device_id), "error_class": type(exc).__name__},
        )
        raise HTTPException(status_code=503, detail=PROTECTED_PORTS_UNAVAILABLE_DETAIL)
    decision = clear_port_operation(
        action, device_id, ports, protected=protected, ledger_undo=False, fold_names=True
    )
    if isinstance(decision, PortClearance):
        return decision
    if decision.cause == REFUSED_UNJUDGEABLE:
        raise HTTPException(status_code=422, detail=PORT_ARGUMENTS_UNJUDGEABLE_DETAIL)
    if decision.cause == REFUSED_PROTECTED:
        logger.warning(
            "Manual %s on device %s refused: it names a protected port",
            action,
            device_id,
            extra={"action": "manual_port_action_protected", "device_id": str(device_id)},
        )
        raise HTTPException(
            status_code=409,
            detail=(
                PROTECTED_PORT_BUILD_DETAIL
                if action in PORT_BUILD_ACTIONS
                else PROTECTED_PORT_UNDO_DETAIL
            ),
        )
    raise HTTPException(status_code=503, detail=PROTECTED_PORTS_UNAVAILABLE_DETAIL)


async def run_driver_action(
    db: AsyncSession,
    device_data: dict,
    template_data: dict,
    action: str,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID | None = None,
    port_a: str | None = None,
    port_b: str | None = None,
    method_kwargs: dict | None = None,
    dry_run: bool = False,
    config_version_id: uuid.UUID | None = None,
    *,
    initiator: RunInitiator,
    retried_by: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    start_by: datetime | None = None,
) -> ExecutionRun:
    """Core execution logic: build context, load driver, run in sandbox, record result.

    A run past `start_by` is not started (409, CFG-EXEC-23), and a real `configure` holds
    its device from here to its end, refused with 409 while another one does
    (`configure_lease`, CFG-EXEC-22). Both are decided before the run row is written.

    `initiator` (required, no default) and `retried_by` are written on the run as
    `create_execution_run` takes them (CFG-RUN-10).

    A port action is checked for protected ports (`_assert_ports_unprotected`) right
    after the action check, before any run row is written or driver loaded.
    """
    _assert_action_permitted(device_data, action)
    device_id = uuid.UUID(device_data["id"])
    await _assert_ports_unprotected(device_id, action, port_a, port_b, method_kwargs)
    configure_lease.refuse_late(start_by)
    run_id = run_id or uuid.uuid4()
    changes_device = action == "configure" and not dry_run
    driver_id = uuid.UUID(device_data["driver_id"])
    driver_sha256 = device_data.get("driver_sha256", "unknown")
    driver_filename = device_data.get("driver_filename", "driver.zip")
    connection_type = device_data.get("connection_type", "")

    # Build context
    context = build_context(device_data, device_id, user_id, reservation_id)
    password_keys = extract_password_keys(template_data, context)
    redacted = redact_context_for_logging(context, password_keys)

    logger.info(
        "Starting driver execution",
        extra={
            "device_id": str(device_id),
            "driver_id": str(driver_id),
            "action": action,
            # Not the context dict (issue #905): build_context copies every
            # field_data key as HERD_<key> and redaction masks only template
            # fields typed password, so a text-typed secret under a neutral key
            # (an enable password stored as "notes") would reach the log, where
            # key-name redaction cannot see inside a value. Key names only.
            "context_keys": sorted(redacted),
            "port_a": port_a,
            "port_b": port_b,
            # Not the raw method_kwargs dict: for "configure" this carries
            # the device config verbatim (BGP passwords, SNMP communities,
            # free-text "username ... secret ..." lines), which
            # JSONFormatter's key-name redaction cannot catch because the
            # secret material lives inside a VALUE, not under a
            # credential-shaped key (issue #872 follow-up). Only the key
            # names are queryable context; the values are not logged here at
            # all (the ExecutionRun row stores them masked, see
            # create_execution_run).
            "method_kwarg_keys": sorted(method_kwargs) if method_kwargs else None,
        },
    )

    lease = (
        configure_lease.device_lease(db, device_id, run_id, start_by)
        if changes_device
        else nullcontext()
    )
    async with lease:
        # Create execution run record
        run = await create_execution_run(
            db,
            device_id=device_id,
            driver_id=driver_id,
            driver_sha256=driver_sha256,
            action=action,
            user_id=user_id,
            input_params=redacted,
            reservation_id=reservation_id,
            port_a=port_a,
            port_b=port_b,
            method_kwargs=method_kwargs,
            dry_run=dry_run,
            config_version_id=config_version_id,
            initiator=initiator,
            retried_by=retried_by,
            run_id=run_id,
        )

        # Everything after the row is written runs under one guard (issue #1097): an
        # exception nothing below anticipates (a database error on the driver cache,
        # a bug) must not leave the run PENDING or RUNNING for good, since nothing
        # sweeps such rows. The 422 for a refused configure input is an HTTPException
        # that has already finished the run FAILED, so it passes through.
        try:
            return await _drive_run(
                db,
                run,
                device_data=device_data,
                action=action,
                driver_id=driver_id,
                driver_sha256=driver_sha256,
                driver_filename=driver_filename,
                connection_type=connection_type,
                context=context,
                password_keys=password_keys,
                port_a=port_a,
                port_b=port_b,
                method_kwargs=method_kwargs,
                dry_run=dry_run,
                recipe_template=template_data if connection_type == "Hypervisor" else None,
            )
        except HTTPException:
            raise
        except Exception as exc:
            return await _fail_run_unexpected(db, run_id, exc)


UNEXPECTED_FAILURE_PREFIX = "execution failed"


async def _fail_run_unexpected(db: AsyncSession, run_id: uuid.UUID, exc: Exception) -> ExecutionRun:
    """Finish a run that an unexpected exception interrupted as FAILED.

    The stored error is the fixed `execution failed: <ClassName>` (issue #840's
    class-name-only rule); the exception text goes to the log MESSAGE only. The
    write is a compare-and-swap on PENDING or RUNNING, so a run that already
    reached a final status keeps it. The session is rolled back first, since the
    exception may have left its transaction unusable (an IntegrityError does).
    If the write itself fails, the ORIGINAL exception is re-raised. It is never reached by
    a run whose driver call returned: `store_run_result` raises nothing.
    """
    logger.error(
        "Run %s interrupted by %s: %s",
        run_id,
        type(exc).__name__,
        exc,
        extra={"run_id": str(run_id)},
    )
    try:
        await db.rollback()
        values = _run_values(
            "FAILED",
            error=f"{UNEXPECTED_FAILURE_PREFIX}: {type(exc).__name__}",
            completed_at=datetime.now(timezone.utc),
        )
        await _move_unfinished(db, run_id, values)
        run = await _read_stored(db, run_id)
    except Exception:
        logger.exception("Could not record run %s as FAILED", run_id)
        raise exc
    if run is None:
        raise exc
    return run


async def _store_transcript(db: AsyncSession, run: ExecutionRun, transcript: list[dict]) -> None:
    """Persist a run's per-command transcript. Observational; never fail a run on insert
    errors: insert_command_log flushes its rows in a savepoint, so a refused row
    leaves the session usable for the run's own writes after it (CFG-EXEC-12). It comes
    before the run's result, so one that hangs is cut as a try of that write is. Only
    the class name is logged: a database error's text can quote a value of the row.
    """
    if not transcript:
        return
    try:
        async with asyncio.timeout(RESULT_WRITE_TRY_SECONDS):
            await insert_command_log(db, run.id, transcript)
    except Exception as exc:
        logger.warning(
            "Failed to persist command-log rows",
            extra={
                "run_id": str(run.id),
                "error_class": type(exc).__name__,
                "row_count": len(transcript),
            },
        )


async def _drive_run(
    db: AsyncSession,
    run: ExecutionRun,
    *,
    device_data: dict,
    action: str,
    driver_id: uuid.UUID,
    driver_sha256: str,
    driver_filename: str,
    connection_type: str,
    context: dict,
    password_keys: set[str],
    port_a: str | None,
    port_b: str | None,
    method_kwargs: dict | None,
    dry_run: bool,
    recipe_template: dict | None,
) -> ExecutionRun:
    """Load the driver, run the action in the sandbox, and record the result on an
    already-written run row (the body of run_driver_action after the row exists)."""
    # Load driver
    try:
        driver_path = await load_driver(
            db, driver_id, driver_sha256, driver_filename, connection_type
        )
    except (DriverPackageError, ValueError, RuntimeError) as e:
        # driver_loader.py's own raise sites are already class-name-only
        # (issue #878), but this boundary must not depend on that discipline
        # holding forever: str(e) is never stored on the row or returned by
        # an API (issue #840's rule, extended here to driver LOAD failures,
        # reachable by a non-admin with a manage grant). The stored error is
        # a fixed, HERD-authored string carrying only a class name: the
        # underlying cause's class when e wraps one via __cause__, else e's
        # own class. The full text goes in the log MESSAGE, where an operator
        # reads it, and nowhere that a caller can.
        sanitized_error = driver_load_failure_text(e)
        cause = e.__cause__
        cause_class = type(cause).__name__ if cause is not None else type(e).__name__
        logger.error(
            "Driver load failed on run %s (%s): %s",
            run.id,
            cause_class,
            e,
            extra={"run_id": str(run.id)},
        )
        return await update_execution_run(db, run, status="FAILED", error=sanitized_error)

    # Method-kwargs allowlist: for `configure`, the kwargs ARE the device config
    # and must satisfy the same validation the inventory write path enforces on
    # create_config_version. Prefer a driver-published config schema (issue #23)
    # over the neutral registry schema, so a driver like the FRR Management driver
    # can accept {commands: [...]} that the registry's additionalProperties:False
    # would reject. The published schema is only cached once load_driver has run
    # for the current SHA, so this MUST stay after the load above; reading it
    # before the load would see a cold cache (or a stale row evicted on a SHA
    # change) and silently fall back to the registry.
    if action == "configure":
        try:
            published_schema = await get_driver_config_schema(db, driver_id)
            # A run waiting for its turn to be judged holds no pooled connection.
            await end_read_transaction(db)
            judged = False
            try:
                await judge_on_a_worker(
                    validate_device_config_with_schema,
                    connection_type or None,
                    method_kwargs,
                    schema=published_schema,
                    role=device_data.get("name") or None,
                )
                judged = True
            except PublishedSchemaError as exc:
                # A driver must never break validation by shipping an unsafe or
                # malformed config_schema(); fall back to the registry, matching
                # the inventory write path's posture.
                logger.warning(
                    "Driver-published schema unusable (%s); falling back to registry: %s",
                    type(exc).__name__,
                    exc,
                    extra={"driver_id": str(driver_id), "error_class": type(exc).__name__},
                )
            if not judged:
                # Past the handling of the PublishedSchemaError, as inventory does: a
                # registry refusal carries no published-schema error as its context.
                await judge_on_a_worker(
                    validate_device_config,
                    connection_type or None,
                    method_kwargs,
                    role=device_data.get("name") or None,
                )
        except ConfigValidationError as exc:
            # The refusal names where the config is wrong and which rule it broke,
            # never a value from it (herd_common.device_config, issue #1457). The
            # row is read by the reservation's owner and by the assistant, so the
            # reason is also masked the way CFG-EXEC-8 masks the stored arguments
            # before it is stored; the 422 answers the same text (CFG-EXEC-10).
            # Only the reason: the prefix holds the device's name, free text that
            # can hold a credential keyword (`core key switch`), and masking it
            # would cut the whole refusal off after that word.
            masked_reason, _ = redact_command_text(exc.reason)
            refusal_text = f"{exc.prefix}: {masked_reason}"
            run = await update_execution_run(db, run, status="FAILED", error=refusal_text)
            raise HTTPException(status_code=422, detail=refusal_text) from None

    # Fetch the driver's metadata for the dry-run gate (cheap: cached row read).
    driver_metadata = await get_driver_metadata(db, driver_id)

    # Execute in sandbox. The sandbox blocks on its driver child, so it runs in
    # a worker thread: otherwise a slow driver would stall the event loop,
    # and the health scheduler's bounded-concurrency polls (issue #24) could
    # never actually overlap. The run_tick semaphore bounds the scheduler's
    # polls; other callers of this function (manual executions, provisioning)
    # are bounded only by the shared default thread pool.
    # The write below ends the session's transaction, and no pooled connection is taken
    # again before the call has returned (issue #2386, CFG-EXEC-24).
    started_at = datetime.now(timezone.utc)
    run = await update_execution_run(db, run, status="RUNNING", started_at=started_at)
    if run.status != "RUNNING":
        return run  # finished by another writer since it was written: nothing is driven

    try:
        drive = execute_driver_method
        if action == "configure" and not dry_run:
            latest = await configure_lease.latest_start(db, run.device_id, run.id)
            drive = partial(configure_lease.start_by, latest, execute_driver_method)
        result = await asyncio.to_thread(
            drive,
            driver_path=driver_path,
            action=action,
            context=context,
            port_a=port_a,
            port_b=port_b,
            method_kwargs=method_kwargs,
            dry_run=dry_run,
            driver_metadata=driver_metadata,
            password_keys=password_keys,
        )
    except configure_lease.ConfigureLeaseSpent:
        logger.warning("Run %s not driven: its configure lease was spent", run.id)
        return await update_execution_run(
            db,
            run,
            status="FAILED",
            error=configure_lease.CONFIGURE_LEASE_SPENT_ERROR,
            completed_at=datetime.now(timezone.utc),
        )
    except DryRunRefused as exc:
        run = await update_execution_run(
            db,
            run,
            status="FAILED",
            error=f"dry-run refused: {exc}",
            completed_at=datetime.now(timezone.utc),
        )
        logger.warning(
            "Dry-run refused for driver",
            extra={"run_id": str(run.id), "driver_id": str(driver_id)},
        )
        return run

    await _store_transcript(db, run, result.get("transcript") or [])

    completed_at = datetime.now(timezone.utc)
    result_failed, result_error = driver_result_failed(result)
    if result["success"]:
        # Transport-level success. Whether the run is SUCCESS or FAILED depends
        # on the driver's RETURN VALUE (issue #370); the output payload is
        # persisted either way, on FAILED rows as the debugging evidence.
        run = await store_run_result(
            db,
            run,
            status="FAILED" if result_failed else "SUCCESS",
            output=stored_run_output(result["output"], recipe_template),
            error=result_error if result_failed else result.get("error"),
            completed_at=completed_at,
            duration_ms=result["duration_ms"],
        )
    else:
        error_msg = result.get("error", "Unknown error")
        exception_class = result.get("exception_class")
        if not exception_class and result.get("stderr"):
            # The child failed without a structured line (issue #840): 'error'
            # is a pinned string, and the unstructured output is logged here
            # and goes no further. Logged in the MESSAGE, not `extra`: raw
            # driver output can carry a secret inside a VALUE, which the
            # formatter's key-name redaction cannot see, and a message line is
            # the one place this deliberately-raw text is kept (issue #872).
            logger.error(
                "Driver process failed on run %s (%s): %s", run.id, error_msg, result["stderr"]
            )
        if exception_class:
            # The driver call (or its instantiation, or driver loading inside
            # the sandbox) raised (issue #840). error_msg is already the safe,
            # class-name-only string (driver_sandbox.py builds it); the full
            # exception text is logged here, where run_id is known, and goes
            # no further than this log record: never into the run row or an
            # API response, since it can carry hosts, paths, or
            # credential-adjacent text.
            # The text also goes in the MESSAGE, so the diagnosis reads in one
            # line under any formatter. herd_common's JSONFormatter emits
            # every extra key as well (issue #872), redacting only by key
            # NAME, so it cannot see a secret inside this raw text; this
            # record is the one place the raw text is deliberately kept.
            logger.error(
                "Driver call raised %s on run %s: %s",
                exception_class,
                run.id,
                result.get("exception_message"),
                extra={
                    "run_id": str(run.id),
                    "exception_class": exception_class,
                    "exception_message": result.get("exception_message"),
                },
            )
        is_timeout = "timed out" in (error_msg or "")
        run = await store_run_result(
            db,
            run,
            status="TIMEOUT" if is_timeout else "FAILED",
            error=error_msg,
            completed_at=completed_at,
            duration_ms=result["duration_ms"],
        )

    logger.info(
        "Driver execution completed",
        extra={
            "run_id": str(run.id),
            "status": run.status,
            "duration_ms": run.duration_ms,
        },
    )
    return run
