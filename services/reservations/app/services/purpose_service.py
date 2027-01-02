"""Lab purpose classification: taxonomy validation (phase 1) and AI suggestion
review, backfill, and the terminal-transition marker (phase 2, ADR 0013 points
8-11).

The taxonomy is a plain configured string list (`settings.purpose_categories`),
not a Postgres enum and not a categories table: a row keeps whatever value it
was written with even if that value is later dropped from the configured list
(decision recorded for ADR 0013). `validate_purpose_category` is the one
validation rule every write path (reservation create, the PATCH
purpose-category endpoint, and this module's own accept_purpose_suggestion)
applies.

Phase 2 adds the suggestion lifecycle. The three states reporting and the
admin review surface use are derived, never stored as a separate column:

- unclassified: purpose_category null and no suggestion;
- ai_suggested: purpose_category null and a suggestion present;
- confirmed: purpose_category not null (set by owner or admin).

A reservation becomes eligible for the background classifier the moment
`purpose_classify_requested_at` is non-null; `stamp_purpose_classify_requested`
(called from every terminal-transition site) and
`backfill_purpose_classification` (the admin endpoint) are the only two that set
it from null, and both are idempotent. `send_to_back_of_queue` moves it forward.

`classify_purpose_one` (issue #646 phase 2; issue #706 amendment; moved here
from app/tasks/expiration.py by issue #808) is the single-row classifier
call: it opens its own short-lived sessions rather than taking a caller's
AsyncSession, since it runs a read, an HTTP call to the AI orchestrator, and
a write as separate transactions, and it never raises (every outcome, from a
stored suggestion to a transport error, is returned as a string; see its own
docstring for the full outcome taxonomy). It has two callers: the sweep
reconciler (app/tasks/expiration.py's _run_purpose_classify_reconcile, which
enforces purpose_classify_max_attempts in its own SELECT before calling this
function at all) and the admin on-demand trigger
(POST /admin/purpose-review/{id}/classify, issue #808), which calls it
directly for one reservation and therefore does not go through that cap.
"""

import logging
import math
import uuid
from datetime import datetime, timezone

import httpx
from herd_common.error_details import unknown_value_detail
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.json_depth import nested_deeper_than
from herd_common.pagination import paginate
from herd_common.purpose_refusal import PurposeRefusal
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.reservation import Reservation, ReservationDynamicRequest, ReservationStatus
from app.services.upstream_failure import traceback_for

logger = logging.getLogger(__name__)

# The same three terminal statuses the fork-archive best-effort call and the
# expiration sweep's archive reconciler use (app/tasks/expiration.py's
# TERMINAL_STATUSES). Duplicated here, not imported, to avoid a cycle:
# app/tasks/expiration.py already imports from app/services/reservation_service.py,
# which imports this module.
TERMINAL_STATUSES = (
    ReservationStatus.COMPLETED,
    ReservationStatus.CANCELLED,
    ReservationStatus.FAILED,
)


def validate_purpose_category(value: str | None) -> str | None:
    """Return `value` unchanged if it is None or in the configured taxonomy.

    Raises ValueError with a pinned message otherwise, mirroring the rest of
    this service's business-rule layer (create_reservation and friends raise
    ValueError for a caller-fixable 422; the router maps it to
    HTTPException(422, detail=str(exc))). The message names the field and the
    allowed values, never the submitted value (issue #1459): it echoed the value,
    of any length, and a lone surrogate in it made the 422 a 500.
    """
    if value is None:
        return None
    allowed = settings.purpose_categories
    if value not in allowed:
        raise ValueError(unknown_value_detail("purpose_category", allowed))
    return value


def stamp_purpose_classify_requested(reservation: Reservation) -> None:
    """Mark `reservation` eligible for background purpose classification.

    Sets purpose_classify_requested_at = now() only if it is still null, so
    calling this more than once on the same row (a re-fetch, a defensive
    double-call) is a no-op the second time. Called at every transition into
    COMPLETED, CANCELLED, or FAILED, in the SAME transaction as the status
    change. The seven sites are cancel_reservation, release_reservation, the
    provision-result failure branch (apply_provision_result), and the create
    path's inventory-flip failure (_fail_create_after_its_flip, issue #996) in
    app/services/reservation_service.py, plus the auto-complete
    (_complete_expired_rows), elapsed-window failure (issue #898), and
    dynamic-timeout failure of the expiration task (app/tasks/expiration.py).
    tests/test_purpose_classify_marker.py enumerates every terminal status
    compare-and-swap in app/ and fails when one has no matching stamp. This is
    the ONLY
    way a row becomes eligible for the sweep reconciler, so end-of-reservation
    classification and admin backfill (backfill_purpose_classification below)
    share one mechanism.
    """
    if reservation.purpose_classify_requested_at is None:
        reservation.purpose_classify_requested_at = datetime.now(timezone.utc)


# The statuses an orchestrator refusal can carry for a reservation's own reason or for a
# reason no reservation has a part in. The word beside the detail says which, never the
# status. With no word (an orchestrator of before issue #2648, or a gateway in front of it)
# or one this table does not hold, the refusal is "transient": a row is not charged for what
# is not known to be its own, at the price that a row whose own answer it was is asked again,
# behind the others, until the orchestrator is upgraded. The orchestrator itself sends no 5xx
# but 500, 502, and 503, so any other comes from something in between that did not get its
# answer. A 500 is not here: it is the orchestrator's own error after it asked a model (one
# before that has its word, FAILED_BEFORE_ASKING), and only the attempts bound what it costs.
_STATUSES_WITH_A_REASON = frozenset({429, *range(501, 600)})
_OUTCOME_OF_REASON = {
    PurposeRefusal.ANSWER_UNUSABLE: "unusable",
    PurposeRefusal.ANSWER_CUT: "unusable",
    PurposeRefusal.MODEL_TIMEOUT: "model_timeout",
    PurposeRefusal.OWNER_QUOTA: "owner_quota",
    PurposeRefusal.REQUEST_REFUSED: "request_refused",
    PurposeRefusal.FAILED_BEFORE_ASKING: "transient",
    PurposeRefusal.NOT_CONFIGURED: "transient",
    PurposeRefusal.PROVIDER_UNREACHABLE: "transient",
    PurposeRefusal.PROVIDER_ERROR: "transient",
}
# The structured 403 marker the orchestrator's flag refusal carries (issue
# #706): only this detail shape (or, for a pre-fix orchestrator image, the
# exact legacy plain-string detail below) means "the feature is off there".
# Any other 403 (an internal-token mismatch, most likely) is a different
# problem and must not be logged or treated as feature-off.
_PURPOSE_CLASSIFICATION_DISABLED_MARKER = "purpose_classification_disabled"
_LEGACY_PURPOSE_CLASSIFICATION_DISABLED_DETAIL = "Purpose classification is disabled"


def _dynamic_requests_classify_payload(
    dynamic_requests: list[ReservationDynamicRequest],
) -> list[dict] | None:
    """Group a reservation's dynamic request rows into {template_id, count}.

    Each ReservationDynamicRequest row is one requested instance (issue #32
    deliberately has no per-row count, so N rows of the same template_id means
    N instances); the classify-purpose contract wants one entry per distinct
    template with its count. None (not an empty list) for a physical-only
    reservation, matching the contract's `[...] | null`.
    """
    if not dynamic_requests:
        return None
    counts: dict[str, int] = {}
    order: list[str] = []
    for dr in dynamic_requests:
        tid = str(dr.template_id)
        if tid not in counts:
            order.append(tid)
        counts[tid] = counts.get(tid, 0) + 1
    return [{"template_id": tid, "count": counts[tid]} for tid in order]


# The outcomes that belong to the row: each counts an attempt of that row, and the sweep
# goes on to the next one. Every other outcome but "ok", OWNER_QUOTA_SPENT, and
# REQUEST_REFUSED does not say that it is the row's, so it ends the tick and counts no attempt.
# This one set decides both.
PURPOSE_CLASSIFY_ROW_OUTCOMES = frozenset({"timeout", "failed", "unusable", "model_timeout"})

# The outcome that belongs to the row's owner: refused before any model is asked, and over by
# itself when the day ends. It counts no attempt, and the sweep goes on with the rows of other
# owners (issues #706 and #2648).
OWNER_QUOTA_SPENT = "owner_quota"

# The provider refused the request for this row (a 400, 413, or 422). The sweep goes on, and
# whose refusal it was is decided when the tick ends, by whether the provider answered for
# another row of it (`settle_refused_requests`): a setting the endpoint does not take, and an
# account it does not serve, can be a 400 for every row, and must not use up their attempts.
REQUEST_REFUSED = "request_refused"
# The outcomes in which the provider answered a request of the row, here or for another writer.
PROVIDER_ANSWERED_OUTCOMES = frozenset({"ok", "unusable"})

# The outcomes Classify now answers by another word. To the admin who asks for one reservation,
# the first two are a request the orchestrator could not take right now; the last is one its
# log explains, and a later try alone does not help.
_ANSWERED_AS = {
    "model_timeout": "transient",
    OWNER_QUOTA_SPENT: "transient",
    REQUEST_REFUSED: "failed",
}


def outcome_for_classify_now(outcome: str) -> str:
    """The word Classify now answers for an outcome of `classify_purpose_one`."""
    return _ANSWERED_AS.get(outcome, outcome)


async def _bump_purpose_classify_attempts(reservation_id: uuid.UUID) -> None:
    """Count one attempt of one row, in its own transaction and in the database, so two
    that end together (the sweep and Classify now) are two."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id == reservation_id)
            .values(purpose_classify_attempts=Reservation.purpose_classify_attempts + 1)
            .execution_options(synchronize_session=False)
        )
        await db.commit()


async def send_to_back_of_queue(ids: list[uuid.UUID]) -> None:
    """Put rows behind every waiting one, in their own transaction, with no attempt counted.
    Nothing a user could see changes, so `updated_at` stays.

    The sweep calls it for the row on which a tick ended before the provider had answered for
    any row: an outage, or that row's own ending at every tick, and nothing in it says which.
    Asked again behind the others, it costs them one tick and never the queue."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id.in_(ids))
            .values(
                purpose_classify_requested_at=datetime.now(timezone.utc),
                updated_at=Reservation.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()


async def settle_refused_requests(
    ids: list[uuid.UUID], *, provider_answered: bool, tick_was_full: bool
) -> None:
    """Whose the refused requests of one sweep tick were, in its own transaction.

    When the provider answered for another row of the tick, each refusal was its row's own and
    counts an attempt. When it answered for none, nothing says so, and no attempt is counted;
    after a tick with no place left the rows then go to the back of the queue, so that as many
    of them as a tick takes never stand before the others."""
    if not ids or not (provider_answered or tick_was_full):
        return
    if provider_answered:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(Reservation)
                .where(Reservation.id.in_(ids))
                .values(purpose_classify_attempts=Reservation.purpose_classify_attempts + 1)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
    else:
        await send_to_back_of_queue(ids)
    logger.warning(
        "Purpose classify reconcile: the provider refused the request for %s reservation(s); %s",
        len(ids),
        "it answered for another one, so this counts an attempt of each"
        if provider_answered
        else "it answered for none, so no attempt is counted and they go to the back of the queue",
        extra={
            "action": "purpose_classify_requests_settled",
            "reservation_ids": [str(rid) for rid in ids],
            "counted": provider_answered,
        },
    )


# The deepest nesting a stored suggestion may have (issue #1543). The orchestrator's
# answer (`PurposeClassification`) nests three levels; a body that parses can still
# be too deep for the JSON encoder that serializes the column on store, whose limit
# depends on the interpreter and on how deep the call stack already is, so a fixed
# bound far below every interpreter's limit is the only depth that is safe to store.
_PURPOSE_SUGGESTION_MAX_DEPTH = 32


def _read_classify_body(resp) -> tuple[object, str | None]:
    """Parse an orchestrator answer's body: (value, None), or (None, reason) when it
    does not parse.

    The reason is a fixed code, never body text: "not_json" for a body that is not
    JSON or not UTF-8 (both `ValueError`), "too_deep" for one nested past the
    decoder's recursion limit (`RecursionError`, which is a `RuntimeError`, not a
    `ValueError`; issue #1577). No exception is chained or logged here. The parse
    is the shared `herd_common.upstream_body.read_json_body`, whose reason codes
    these are; any parsed value is returned, and the caller judges its shape.
    """
    try:
        return read_json_body(resp, expect=object), None
    except UpstreamBodyUnusable as exc:
        return None, exc.reason


def _unstorable_text(text: str) -> bool:
    """True for a string that would break a reader once stored (issue #1543 review):
    one holding a NUL, which Postgres's `json` operators (`->`, `->>`) refuse to
    de-escape, or an unpaired surrogate, which those operators and the response
    models' JSON encoder both refuse. A surrogate pair in the body decodes to one
    code point, so it is not unpaired and passes."""
    if "\x00" in text:
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _suggestion_refusal(body: object) -> str | None:
    """None when a parsed 200 body is a usable suggestion; otherwise the fixed reason
    it is not (issue #1543).

    The invariant: nothing is stored that the store, Postgres's `json` operators, or
    the response models refuse later. Usable means a JSON object whose `top_category`
    is a string (the owner's decision on #1543), nested no deeper than
    `_PURPOSE_SUGGESTION_MAX_DEPTH` (the encoder that serializes the column, and the
    response models past about 255 levels, refuse deeper nesting), holding no
    non-finite number (`NaN`, `Infinity`, or a literal such as `1e400` that Python
    reads as infinity: none is JSON, and Postgres refuses the stored text), and
    holding no string, dict keys included, that `_unstorable_text` refuses.
    Reasons: "wrong_shape", "too_deep", "not_json", "bad_text", judged in that order:
    the depth is measured first, with the ONE depth walk
    (`herd_common.json_depth.nested_deeper_than`, issue #1906), so a body that is too
    deep is "too_deep" whatever else it holds; the text and number checks then walk a
    body no deeper than the bound. Both walks are iterative, pushing only containers,
    so neither can hit a recursion limit.
    """
    if not isinstance(body, dict) or not isinstance(body.get("top_category"), str):
        return "wrong_shape"
    if nested_deeper_than(body, _PURPOSE_SUGGESTION_MAX_DEPTH):
        return "too_deep"
    pending: list[dict | list] = [body]
    while pending:
        container = pending.pop()
        if isinstance(container, dict):
            if any(_unstorable_text(key) for key in container):
                return "bad_text"
            children = container.values()
        else:
            children = container
        for child in children:
            if isinstance(child, (dict, list)):
                pending.append(child)
            elif isinstance(child, str):
                if _unstorable_text(child):
                    return "bad_text"
            elif isinstance(child, float) and not math.isfinite(child):
                return "not_json"
    return None


def _purpose_classify_403_is_feature_off(resp) -> tuple[bool, object]:
    """Decide whether a 403 from the orchestrator means "the feature is off
    there" (issue #706), and return the detail either way (the caller logs its
    JSON type, never its text).

    A 403 on this route is reachable two ways: the flag-off refusal, and an
    internal-token mismatch (see docs/AI_PURPOSE_CLASSIFICATION.md and
    services/ai-orchestrator/app/routes/purpose_classification.py). Only the
    flag-off refusal is "not available yet"; a bad token is a configuration
    problem on THIS side (an out-of-sync INTERNAL_API_TOKEN) that will not
    resolve itself on a later tick or a later row. The flag-off refusal is
    the structured detail ``{"error": "purpose_classification_disabled",
    ...}``; a pre-fix orchestrator image instead answers the exact legacy
    plain-string detail, which is accepted as a fallback so a mixed-version
    deployment still reads it as feature-off rather than burning attempts.

    A body that does not parse (not JSON, not UTF-8, or nested past the decoder's
    recursion limit, issue #1577) carries no marker: (False, None).
    """
    body, unreadable = _read_classify_body(resp)
    if unreadable is not None:
        return False, None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("error") == _PURPOSE_CLASSIFICATION_DISABLED_MARKER:
        return True, detail
    if detail == _LEGACY_PURPOSE_CLASSIFICATION_DISABLED_DETAIL:
        return True, detail
    return False, detail


async def _classify_payload(reservation_id: uuid.UUID) -> dict | None:
    """The orchestrator's request body for one row, or None when there is nothing to ask:
    the row is gone, or a concurrent writer (another instance's sweep tick, or an admin
    action) resolved it since it was selected for the batch."""
    async with AsyncSessionLocal() as db:
        res = await db.get(Reservation, reservation_id)
        if res is None or res.purpose_suggestion is not None:
            return None
        return {
            "reservation_id": str(res.id),
            "categories": list(settings.purpose_categories),
            "purpose": res.purpose,
            "user_id": str(res.user_id),
            "device_ids": [str(d) for d in res.device_ids],
            "topology_id": str(res.topology_id) if res.topology_id else None,
            "dynamic_requests": _dynamic_requests_classify_payload(res.dynamic_requests),
            "start_time": res.start_time.isoformat(),
            "end_time": res.end_time.isoformat(),
            "status": res.status.value,
        }


# What the log line of a refusal says of it, by outcome: the action, and what follows.
_ROW_REFUSED = (
    "purpose_classify_row_refused",
    "this counts an attempt of this row and the reconciler continues to the next row",
)
_WHAT_FOLLOWS = {
    "unusable": _ROW_REFUSED,
    "model_timeout": _ROW_REFUSED,
    OWNER_QUOTA_SPENT: (
        "purpose_classify_owner_waits",
        "the owner's daily quota is spent, no attempt counted, and the reconciler continues "
        "with the rows of other owners",
    ),
    REQUEST_REFUSED: (
        "purpose_classify_request_refused",
        "the provider refused the request for this row, and the reconciler continues; an "
        "attempt is counted at the end of the tick if the provider answered for another row",
    ),
    "transient": (
        "purpose_classify_transient",
        "treating this as transient for this tick, no attempt counted",
    ),
}


def _refusal_reason(resp: httpx.Response) -> PurposeRefusal | None:
    """The word a refusal carries, or None when it carries none of ours."""
    body, _unreadable = _read_classify_body(resp)
    word = body.get("reason") if isinstance(body, dict) else None
    try:
        return PurposeRefusal(word)
    except ValueError:
        return None


def _outcome_of_refusal(reservation_id: uuid.UUID, resp: httpx.Response) -> str:
    """The outcome of an answer that is not a 200, logged once."""
    if resp.status_code in _STATUSES_WITH_A_REASON:
        reason = _refusal_reason(resp)
        outcome = _OUTCOME_OF_REASON[reason] if reason else "transient"
        action, what_follows = _WHAT_FOLLOWS[outcome]
        logger.warning(
            "Purpose classify reconcile: orchestrator returned %s for %s (%s); %s",
            resp.status_code,
            reservation_id,
            reason or "no reason given",
            what_follows,
            extra={
                "action": action,
                "reservation_id": str(reservation_id),
                "status_code": resp.status_code,
                "reason": reason,
            },
        )
        return outcome

    if resp.status_code == 403:
        is_feature_off, detail = _purpose_classify_403_is_feature_off(resp)
        if is_feature_off:
            logger.info(
                "Purpose classify reconcile: the orchestrator answered 403 for %s "
                "(AI_PURPOSE_CLASSIFICATION_ENABLED is off there); treating this as "
                "feature-off for this tick",
                reservation_id,
                extra={
                    "action": "purpose_classify_feature_off",
                    "reservation_id": str(reservation_id),
                    "status_code": 403,
                },
            )
            return "feature_off"
        # The detail's JSON type only, never its text (it is the orchestrator's).
        logger.warning(
            "Purpose classify reconcile: orchestrator returned 403 for %s that is "
            "NOT the feature-off marker (a detail of type %s); this looks like an "
            "internal-token mismatch, not the flag being off; ending this tick, "
            "no attempt counted",
            reservation_id,
            type(detail).__name__,
            extra={
                "action": "purpose_classify_forbidden",
                "reservation_id": str(reservation_id),
                "status_code": 403,
            },
        )
        return "forbidden"

    if resp.status_code == 404:
        # The running orchestrator image predates this endpoint entirely (a
        # mixed-version deployment mid-upgrade, or a stack where only
        # reservations was updated). "Not available yet", not a per-row
        # failure, so no attempt is counted; kept distinguishable from the 403
        # case in the log message so an operator can tell a flag flip from a
        # stale image.
        logger.info(
            "Purpose classify reconcile: the orchestrator answered 404 for %s "
            "(it does not expose POST /internal/classify-purpose yet); treating "
            "this as feature-off for this tick",
            reservation_id,
            extra={
                "action": "purpose_classify_feature_off",
                "reservation_id": str(reservation_id),
                "status_code": 404,
            },
        )
        return "feature_off"

    logger.warning(
        "Purpose classify reconcile: orchestrator returned %s for %s",
        resp.status_code,
        reservation_id,
        extra={
            "action": "purpose_classify_bad_status",
            "reservation_id": str(reservation_id),
            "status_code": resp.status_code,
        },
    )
    return "failed"


async def _ask_for_suggestion(reservation_id: uuid.UUID, payload: dict) -> tuple[str, object]:
    """Ask the orchestrator once: (`ok`, the suggestion to store), or (the outcome that
    says why there is none, None). Writes nothing."""
    try:
        resp = await call_service(
            settings.ai_orchestrator_service_url,
            "POST",
            "/internal/classify-purpose",
            json_body=payload,
            timeout=settings.purpose_classify_timeout_seconds,
            auth=InternalTokenAuth(token=settings.internal_api_token),
        )
    except httpx.ReadTimeout:
        # The one timeout that says the orchestrator had the whole request. In the others (no
        # connection made, none free, the request not sent whole) nothing was asked.
        logger.warning(
            "Purpose classify reconcile: call to the orchestrator timed out for "
            "%s after %s seconds; a timeout is per-row evidence, not a "
            "provider-wide outage, so it counts against this row's attempt cap "
            "and the reconciler continues to the next row",
            reservation_id,
            settings.purpose_classify_timeout_seconds,
            extra={
                "action": "purpose_classify_timeout",
                "reservation_id": str(reservation_id),
                "timeout_seconds": settings.purpose_classify_timeout_seconds,
            },
        )
        return "timeout", None
    except Exception as exc:
        logger.warning(
            "Purpose classify reconcile: call to the orchestrator failed for %s "
            "(not reached, or the connection was lost before its answer); treating "
            "this as transient for this tick, no attempt counted",
            reservation_id,
            exc_info=traceback_for(exc),
            extra={
                "action": "purpose_classify_transient",
                "reservation_id": str(reservation_id),
                "status_code": None,
            },
        )
        return "transient", None

    if resp.status_code != 200:
        return _outcome_of_refusal(reservation_id, resp), None

    suggestion, refusal = _read_classify_body(resp)
    # The parsed top-level type's name (None when the body did not parse).
    body_type = None
    if refusal is None:
        body_type = type(suggestion).__name__
        refusal = _suggestion_refusal(suggestion)
    if refusal is not None:
        # Issue #1543 and the classify part of #1577: every 200 that is not a usable
        # suggestion is the same per-row failure. Nothing from the body reaches the
        # row or this line: the reason is a fixed code and body_type a type name.
        logger.warning(
            "Purpose classify reconcile: unusable 200 body for %s",
            reservation_id,
            extra={
                "action": "purpose_classify_bad_body",
                "reservation_id": str(reservation_id),
                "reason": refusal,
                "body_type": body_type,
            },
        )
        return "failed", None
    return "ok", suggestion


async def _store_suggestion(reservation_id: uuid.UUID, suggestion: object) -> None:
    async with AsyncSessionLocal() as db:
        res = await db.get(Reservation, reservation_id)
        if res is None:
            return
        res.purpose_suggestion = suggestion
        res.purpose_suggested_at = datetime.now(timezone.utc)
        await db.commit()
    logger.info(
        "Purpose classify reconcile: stored a suggestion for %s",
        reservation_id,
        extra={"action": "purpose_classify_stored", "reservation_id": str(reservation_id)},
    )


async def classify_purpose_one(reservation_id: uuid.UUID) -> str:
    """Classify one reservation's purpose via the AI orchestrator; never raises.

    Returns one of:

    - "ok": a suggestion was stored, or the row was already resolved by a
      concurrent writer.
    - "feature_off": the orchestrator answered 403 carrying the
      purpose-classification-disabled marker (or, for a pre-fix orchestrator
      image, the legacy plain-string detail), meaning
      AI_PURPOSE_CLASSIFICATION_ENABLED is off there; or answered 404,
      meaning the running orchestrator image predates POST
      /internal/classify-purpose (a mixed-version deployment where only
      reservations has been upgraded). Either way the row is left untouched
      and no attempt is counted.
    - "forbidden" (issue #706): the orchestrator answered 403 WITHOUT the
      feature-off marker, most likely an internal-token mismatch on this
      side. Not "not available yet" and not a per-row rejection either: the
      row is left untouched, no attempt counted, but this is logged at
      WARNING (not the feature_off case's INFO) since it is a configuration
      problem an operator needs to see and fix.
    - "timeout" (2026-09-05 amendment, issue #706 follow-up): the call raised
      httpx.ReadTimeout: the orchestrator had the request and did not answer in
      time. That is per-row evidence, not
      provider-wide evidence: it costs the provider up to
      purpose_classify_timeout_seconds trying to answer THIS row, so it
      counts against the row's own attempt cap (purpose_classify_attempts is
      incremented) and the reconciler loop CONTINUES to the next row rather
      than ending the tick. A row that never finishes in time stops being
      retried once purpose_classify_attempts reaches
      purpose_classify_max_attempts; the admin backfill endpoint resets a
      row's attempts to give it another try. Trade-off, stated honestly: a
      provider that is uniformly slower than the timeout burns every eligible
      row's attempts before ever finishing one, which the backfill endpoint
      recovers from; the alternative (the pre-fix behavior, treating a
      timeout as tick-ending) instead let one slow row stall the whole queue
      behind it forever, which is worse.
    - "unusable", "model_timeout" (issue #2648): the orchestrator answered 502 or 503 with
      a `reason` that makes the refusal this row's own (_OUTCOME_OF_REASON): the model
      answered and the answer cannot be used, or its request ran out of time. Each can
      come back at every tick, so each counts an attempt, as a timeout does.
    - "owner_quota" (issues #706 and #2648): the owner's daily quota is spent. The refusal
      comes before any model is asked and ends with the day, so no attempt is counted:
      the row waits, and the sweep goes on with the rows of other owners.
    - "request_refused" (issue #2648): the provider refused the request itself. This counts
      no attempt: whose refusal it was, the sweep's tick decides (settle_refused_requests).
    - "transient" (issue #706): the orchestrator answered 429 or a 5xx other than 500
      with any other `reason` or none (the provider's own error or rate limit, an
      outage, no provider configured, an orchestrator that failed before it asked a
      model, something in between that did not reach it), or
      the call raised anything but httpx.ReadTimeout: no connection (refused, no such
      host, httpx.ConnectTimeout), none free (httpx.PoolTimeout), a request not sent
      whole (httpx.WriteTimeout), or a connection lost before the answer, where it
      cannot be known whether the request arrived. The row is left
      untouched and no attempt is counted: a sustained transient condition
      would otherwise burn a row's whole attempt cap before it ever gets a
      real classification try, and a tick ended too early costs one interval.
      It can also be this row's own at every tick, so the sweep may send the row
      to the back of its queue (send_to_back_of_queue).
    - "failed": any other non-200 status, or a 200 whose body is not a usable
      suggestion (issue #1543, and #1577 for the depth): one that does not parse
      (not JSON, not UTF-8, or nested past the decoder's recursion limit), or that
      parses to anything but a JSON object with a string `top_category`, nested no
      deeper than _PURPOSE_SUGGESTION_MAX_DEPTH, holding no non-finite number, and
      holding no string or key with a NUL or an unpaired surrogate
      (_suggestion_refusal). purpose_classify_attempts is incremented and
      nothing is stored, so a JSON `null` counts an attempt like any other.

    Each outcome that mutates the row does so in its own session/commit, so
    one row's failure never affects another row in the same batch.

    Two callers (issue #808): app/tasks/expiration.py's
    _run_purpose_classify_reconcile (the sweep, which enforces
    purpose_classify_max_attempts before calling this at all) and
    routers/purpose_review.py's POST /admin/purpose-review/{id}/classify (the
    on-demand trigger, which does not check that cap: it is the operator's
    way to retry one exhausted row directly). Concurrency between the two is
    accepted, not locked: if the sweep and the trigger classify the same row
    at the same time, both write the same suggestion shape and the last
    commit wins; there is no claim column.
    """
    payload = await _classify_payload(reservation_id)
    if payload is None:
        return "ok"
    outcome, suggestion = await _ask_for_suggestion(reservation_id, payload)
    if outcome == "ok":
        await _store_suggestion(reservation_id, suggestion)
    elif outcome in PURPOSE_CLASSIFY_ROW_OUTCOMES:
        await _bump_purpose_classify_attempts(reservation_id)
    return outcome


async def list_purpose_review_items(
    db: AsyncSession,
    *,
    skip: int,
    limit: int,
    category: str | None = None,
) -> tuple[list[Reservation], int]:
    """Page through reservations with an undismissed suggestion still worth review.

    Rows: purpose_suggestion is not null, purpose_suggestion_dismissed_at is
    null, and either purpose_category is null or it disagrees with the
    suggestion's top_category (a confirmed row that agrees with the AI is
    dropped from the queue; a confirmed row that disagrees stays, since an
    admin may want to overrule the human pick from this page, per ADR 0013
    point 10). `category`, when given, filters on the suggestion's top_category
    via the JSON path (works on both the SQLite test backend and Postgres,
    the two dialects this service runs against).
    """
    top_category = Reservation.purpose_suggestion["top_category"].as_string()
    disagrees_or_unset = (Reservation.purpose_category.is_(None)) | (
        Reservation.purpose_category != top_category
    )
    stmt = (
        select(Reservation)
        .where(
            Reservation.purpose_suggestion.is_not(None),
            Reservation.purpose_suggestion_dismissed_at.is_(None),
            disagrees_or_unset,
        )
        .order_by(Reservation.purpose_suggested_at.desc(), Reservation.id)
    )
    if category is not None:
        stmt = stmt.where(top_category == category)

    return await paginate(db, stmt, skip=skip, limit=limit)


async def accept_purpose_suggestion(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    admin_id: uuid.UUID,
    purpose_category: str | None,
) -> tuple[Reservation | None, bool]:
    """Accept an AI suggestion (or a chosen override) into purpose_category.

    Returns (reservation, has_suggestion). reservation is None for an unknown
    id (the router 404s). has_suggestion is False when the reservation exists
    but carries no suggestion (the router 409s with the pinned "Reservation has
    no suggestion to accept"); a null `purpose_category` then resolves to the
    suggestion's own top_category, while a non-null value is validated against
    the configured taxonomy (ValueError, mapped to 422 by the router) before
    anything is written. set_by is always the accepting admin, mirroring the
    owner-or-admin PATCH endpoint's set_by/set_at pair, even when the accepted
    value equals what the owner had already picked.
    """
    result = await db.execute(select(Reservation).where(Reservation.id == reservation_id))
    reservation = result.scalar_one_or_none()
    if reservation is None:
        return None, True
    if reservation.purpose_suggestion is None:
        return reservation, False

    resolved = purpose_category
    if resolved is None:
        resolved = reservation.purpose_suggestion.get("top_category")
    validate_purpose_category(resolved)

    reservation.purpose_category = resolved
    reservation.purpose_category_set_by = admin_id
    reservation.purpose_category_set_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(reservation)
    return reservation, True


async def dismiss_purpose_suggestion(
    db: AsyncSession,
    reservation_id: uuid.UUID,
) -> tuple[Reservation | None, bool]:
    """Mark a suggestion reviewed-and-declined so it stops appearing on the review page.

    Returns (reservation, has_suggestion), the same contract as
    accept_purpose_suggestion: None for an unknown id (404), False when the
    reservation has no suggestion (409). The row keeps ai_suggested status
    (purpose_category stays whatever it was); only
    purpose_suggestion_dismissed_at is set.
    """
    result = await db.execute(select(Reservation).where(Reservation.id == reservation_id))
    reservation = result.scalar_one_or_none()
    if reservation is None:
        return None, True
    if reservation.purpose_suggestion is None:
        return reservation, False

    reservation.purpose_suggestion_dismissed_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(reservation)
    return reservation, True


async def backfill_purpose_classification(db: AsyncSession) -> int:
    """Mark every terminal reservation with no suggestion yet as eligible, and
    reset any row the sweep has already given up on so it gets another run.

    Two independent updates, both counted into the single returned total:

    1. Sets purpose_classify_requested_at = now() on rows in COMPLETED,
       CANCELLED, or FAILED where it is still null AND purpose_suggestion is
       still null. Idempotent on its own: a second call marks zero of these,
       since every row the first call touched now carries a non-null
       purpose_classify_requested_at (and any row the sweep already
       classified in between now also fails the purpose_suggestion IS NULL
       half).
    2. Resets purpose_classify_attempts to 0 on rows that hit the sweep's
       attempt cap (purpose_classify_attempts >= purpose_classify_max_attempts)
       and still have no suggestion. A capped row already carries a non-null
       purpose_classify_requested_at from whenever it was first picked up, so
       resetting only the attempt counter (not the timestamp) is enough to
       make the reconciler's `attempts < max_attempts` filter select it again,
       and it keeps its place in the oldest-requested-first ordering rather
       than jumping to the back of the queue. This closes the gap where a
       stack running a mismatched orchestrator image (see
       _classify_purpose_one's 403-vs-404 handling) could burn every
       historical row's attempts to the cap within a few sweep ticks, with no
       way to retry them short of a manual database edit.

    The two updates target disjoint rows (the first requires
    purpose_classify_requested_at IS NULL, the second requires attempts at or
    over the cap, which only happens after that column is set), so the
    combined count never double-counts a row. Returns the total rows touched
    by either update; the sweep reconciler picks all of them up on its own
    schedule.
    """
    now = datetime.now(timezone.utc)
    newly_marked = await db.execute(
        update(Reservation)
        .where(
            Reservation.status.in_(TERMINAL_STATUSES),
            Reservation.purpose_classify_requested_at.is_(None),
            Reservation.purpose_suggestion.is_(None),
        )
        .values(purpose_classify_requested_at=now)
        .execution_options(synchronize_session=False)
    )
    reset_capped = await db.execute(
        update(Reservation)
        .where(
            Reservation.status.in_(TERMINAL_STATUSES),
            Reservation.purpose_classify_requested_at.is_not(None),
            Reservation.purpose_suggestion.is_(None),
            Reservation.purpose_classify_attempts >= settings.purpose_classify_max_attempts,
        )
        .values(purpose_classify_attempts=0)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return newly_marked.rowcount + reset_capped.rowcount
