"""Tests for nats_consumer.py: reservation-event dispatch after ADR 0009 phase 7,
the process_reservation_message DLQ/retry semantics, the fetch helpers, and the
outbox dedupe-key resolution.

Phase 7 retired the legacy device-set wiring resolvers/executors
(_resolve_l1/l2/l3_switch_operations, _execute_switch_operations,
_execute_l2/l3_switch_operations, _assign_vlans_to_operations, the nats_consumer
_derive_vlan_id copy, EVENT_ACTIONS/L2_EVENT_ACTIONS/L3_EVENT_ACTIONS, and
_fetch_connections_for_device), so their tests were deleted. All wiring is now
fork-driven through reservation.wiring_changed; that reconcile is covered by
test_nats_consumer_wiring_changed.py plus the L2/L3 reconcile suites. What remains
here is dispatch (which non-wiring roles reservation.created/updated retain, and
the terminal ledger-driven teardown), plus the surviving process-message, fetch,
and dedupe-key coverage.
"""

import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.services.nats_consumer import (
    NATS_DLQ_SUBJECT,
    NATS_MAX_DELIVER,
    NATS_NAK_BACKOFF_SECONDS,
    handle_reservation_event,
    process_reservation_message,
)
from app.services.wiring.upstream import (
    PermanentEventError,
    StoredConfigRefused,
    TransientUpstreamError,
    _fetch_device,
    _fetch_fork_intended_wires,
    _fetch_hypervisor,
    _fetch_latest_config,
    _fetch_secret_value,
    _fetch_template,
)


@asynccontextmanager
async def _noop_db_session():
    yield AsyncMock()


def _noop_get_db_session():
    """Protocol-correct get_db_session stand-in yielding a mock session.

    The terminal-event teardown and the wiring-state freeze (ADR 0007 Decision 7,
    issue #345) open a session on reservation.cancelled/completed/failed, so
    get_db_session must be a real async context manager (mock-backed) rather than a
    bare AsyncMock, which would leak an un-awaited coroutine.
    """
    return _noop_db_session()


# --- ADR 0009 phase 7: retired-symbol tombstones ---


def test_retired_wiring_symbols_removed():
    """Phase 7 deleted the legacy device-set resolvers/executors and their action
    maps from nats_consumer, plus action_succeeded_for_reservation from
    execution_service. Pin their absence so a reintroduction is caught in review."""
    from app.services import execution_service, nats_consumer

    for name in (
        "EVENT_ACTIONS",
        "L2_EVENT_ACTIONS",
        "L3_EVENT_ACTIONS",
        "_resolve_l1_switch_operations",
        "_resolve_l2_switch_operations",
        "_resolve_l3_switch_operations",
        "_execute_switch_operations",
        "_execute_l2_switch_operations",
        "_execute_l3_switch_operations",
        "_assign_vlans_to_operations",
        "_fetch_connections_for_device",
    ):
        assert not hasattr(nats_consumer, name), f"{name} should be retired from nats_consumer"

    assert not hasattr(execution_service, "action_succeeded_for_reservation")


# --- handle_reservation_event dispatch ---


@pytest.mark.asyncio
async def test_handle_unknown_event():
    """Unknown event types warn and return without touching wiring or health tiers."""
    event_data = {"event": "reservation.unknown", "device_ids": []}
    with patch(
        "app.services.nats_consumer.apply_reservation_event_tiers",
        new_callable=AsyncMock,
    ) as tiers:
        await handle_reservation_event(event_data, _noop_get_db_session)
    tiers.assert_not_awaited()


@pytest.mark.asyncio
async def test_created_drives_only_health_tiers_no_wiring():
    """ADR 0009 phase 7: reservation.created applies the health-tier transition and
    NOTHING else. No fork reconcile, no ledger teardown, no dynamic teardown, and no
    wiring-state freeze (a freshly activated reservation must stay reconcilable);
    initial wiring is provisioned by the activation-staged reservation.wiring_changed."""
    event_data = {
        "event": "reservation.created",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": ["device-1", "device-2"],
    }
    with (
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
        ) as tiers,
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ) as teardown,
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ) as dyn,
        patch(
            "app.services.nats_consumer.handle_wiring_changed",
            new_callable=AsyncMock,
        ) as wiring,
        patch(
            "app.services.l1_assignment_service.freeze_reservation_wiring",
            new_callable=AsyncMock,
        ) as freeze,
    ):
        await handle_reservation_event(event_data, _noop_get_db_session)

    tiers.assert_awaited_once()
    teardown.assert_not_awaited()
    dyn.assert_not_awaited()
    wiring.assert_not_awaited()
    freeze.assert_not_awaited()


@pytest.mark.asyncio
async def test_updated_removed_devices_drive_dynamic_teardown_only():
    """reservation.updated with removed_device_ids drives dynamic-instance teardown for
    exactly those devices plus the health-tier transition, and NO wiring: a departed
    device's physical wiring is released through the fork, not here (Decision 6)."""
    rid = str(uuid.uuid4())
    uid = str(uuid.uuid4())
    removed = [str(uuid.uuid4()), str(uuid.uuid4())]
    event_data = {
        "event": "reservation.updated",
        "reservation_id": rid,
        "user_id": uid,
        "device_ids": ["device-1"],
        "added_device_ids": [],
        "removed_device_ids": removed,
    }
    with (
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
        ) as tiers,
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ) as teardown,
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ) as dyn,
        patch(
            "app.services.nats_consumer.handle_wiring_changed",
            new_callable=AsyncMock,
        ) as wiring,
    ):
        await handle_reservation_event(event_data, _noop_get_db_session)

    tiers.assert_awaited_once()
    dyn.assert_awaited_once()
    assert dyn.await_args.kwargs["removed_device_ids"] == removed
    teardown.assert_not_awaited()
    wiring.assert_not_awaited()


@pytest.mark.asyncio
async def test_updated_added_only_drives_no_teardown_no_wiring():
    """reservation.updated that only ADDS devices drives no dynamic teardown and no
    wiring: an added device wires nothing until a fork save draws its connections.
    Only the health-tier transition runs."""
    event_data = {
        "event": "reservation.updated",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": ["device-1", "device-2"],
        "added_device_ids": ["device-2"],
        "removed_device_ids": [],
    }
    with (
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
        ) as tiers,
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ) as teardown,
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ) as dyn,
        patch(
            "app.services.nats_consumer.handle_wiring_changed",
            new_callable=AsyncMock,
        ) as wiring,
    ):
        await handle_reservation_event(event_data, _noop_get_db_session)

    tiers.assert_awaited_once()
    dyn.assert_not_awaited()
    teardown.assert_not_awaited()
    wiring.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_cancelled_event_dispatches_ledger_teardown():
    """A terminal event (reservation.cancelled) freezes the wiring state FIRST (issue
    #461), then dispatches the ledger-driven teardown, then the dynamic-instance
    teardown. Wiring comes from the three ledgers via _teardown_from_ledgers, never a
    device-set resolver (retired)."""
    rid = str(uuid.uuid4())
    uid = str(uuid.uuid4())
    event_data = {
        "event": "reservation.cancelled",
        "reservation_id": rid,
        "user_id": uid,
        "device_ids": ["device-1"],
    }
    with (
        patch(
            "app.services.nats_consumer._teardown_from_ledgers",
            new_callable=AsyncMock,
        ) as mock_teardown,
        patch(
            "app.services.nats_consumer._execute_dynamic_teardown",
            new_callable=AsyncMock,
        ) as mock_dyn,
        patch(
            "app.services.nats_consumer.handle_wiring_changed",
            new_callable=AsyncMock,
        ) as mock_wiring,
        # Best-effort side-effects on the terminal path (tier flip #24, wiring freeze
        # #345) are not what this dispatch test asserts; patch them out so they do not
        # run real DB code against the mock session.
        patch(
            "app.services.nats_consumer.apply_reservation_event_tiers",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.l1_assignment_service.freeze_reservation_wiring",
            new_callable=AsyncMock,
        ) as mock_freeze,
    ):
        await handle_reservation_event(event_data, _noop_get_db_session)
        mock_teardown.assert_awaited_once()
        assert str(mock_teardown.await_args.args[0]) == rid
        mock_dyn.assert_awaited_once()
        mock_freeze.assert_awaited_once()
        # A terminal event does not drive the fork reconcile.
        mock_wiring.assert_not_awaited()


# --- process_reservation_message: DLQ / retry semantics ---


def _make_msg(payload: bytes, *, num_delivered: int = 1):
    """Build a fake JetStream msg with ack/nak AsyncMocks and metadata."""
    msg = MagicMock()
    msg.data = payload
    msg.metadata = SimpleNamespace(num_delivered=num_delivered)
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


def _make_js():
    js = MagicMock()
    js.publish = AsyncMock()
    return js


@pytest.mark.asyncio
async def test_process_message_happy_path_acks():
    js = _make_js()
    msg = _make_msg(json.dumps({"event": "reservation.created"}).encode())
    handler = AsyncMock()

    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "ack"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    js.publish.assert_not_awaited()
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_message_poison_json_routes_to_dlq_and_acks():
    js = _make_js()
    msg = _make_msg(b"this is not json at all")
    handler = AsyncMock()

    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "dlq"
    handler.assert_not_awaited()
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, b"this is not json at all")
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_transient_error_naks_below_max_deliver():
    js = _make_js()
    msg = _make_msg(json.dumps({"event": "reservation.created"}).encode(), num_delivered=2)
    handler = AsyncMock(side_effect=RuntimeError("transient db blip"))

    result = await process_reservation_message(
        msg, js, handler, session_factory=lambda: None, max_deliver=5
    )

    assert result == "nak"
    # issue #895: the NAK must carry an explicit delay (schedule[num_delivered - 1]),
    # never a bare msg.nak(), which JetStream redelivers immediately.
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[1])
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_transient_error_first_delivery_uses_first_schedule_entry():
    """delivery 1 (num_delivered=1, e.g. missing/None metadata falling back to 1)
    maps to schedule[0], not schedule[1] (issue #895's off-by-one is the whole
    point of the delay mapping, so pin it at both ends)."""
    js = _make_js()
    msg = _make_msg(json.dumps({"event": "reservation.created"}).encode(), num_delivered=1)
    handler = AsyncMock(side_effect=RuntimeError("transient db blip"))

    result = await process_reservation_message(
        msg, js, handler, session_factory=lambda: None, max_deliver=5
    )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[0])


@pytest.mark.asyncio
async def test_process_message_transient_error_third_delivery_uses_third_schedule_entry():
    js = _make_js()
    msg = _make_msg(json.dumps({"event": "reservation.created"}).encode(), num_delivered=3)
    handler = AsyncMock(side_effect=RuntimeError("transient db blip"))

    result = await process_reservation_message(
        msg, js, handler, session_factory=lambda: None, max_deliver=5
    )

    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=NATS_NAK_BACKOFF_SECONDS[2])


@pytest.mark.asyncio
async def test_process_message_at_max_deliver_routes_to_dlq_and_acks():
    js = _make_js()
    payload = json.dumps({"event": "reservation.created"}).encode()
    msg = _make_msg(payload, num_delivered=NATS_MAX_DELIVER)
    handler = AsyncMock(side_effect=RuntimeError("persistent failure"))

    result = await process_reservation_message(
        msg, js, handler, session_factory=lambda: None, max_deliver=NATS_MAX_DELIVER
    )

    assert result == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, payload)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_permanent_error_dlqs_on_first_delivery(caplog):
    """A PermanentEventError (VLAN exhaustion) DLQs on the FIRST delivery (#211).

    Unlike a transient RuntimeError, which NAKs and burns the full max_deliver
    backoff before DLQ'ing, a permanent error is routed straight to the DLQ at
    delivery count 1 with a distinct exhaustion-tagged log phrase. Retrying is
    pointless: the fabric's in-use VLAN set is unchanged between attempts.
    """
    import logging

    js = _make_js()
    payload = json.dumps({"event": "reservation.created"}).encode()
    # num_delivered=1: this is the FIRST delivery, well below max_deliver.
    msg = _make_msg(payload, num_delivered=1)
    handler = AsyncMock(
        side_effect=PermanentEventError("No free VLAN IDs in fabric abc (all 4093 in use)")
    )

    with caplog.at_level(logging.ERROR):
        result = await process_reservation_message(
            msg, js, handler, session_factory=lambda: None, max_deliver=NATS_MAX_DELIVER
        )

    # Routed to DLQ immediately, ACK'd (not NAK'd), without consuming retries.
    assert result == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, payload)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()

    # Distinct permanent-error signal, separate from the generic DLQ-exhausted
    # path. PermanentEventError now covers config errors beyond VLAN exhaustion
    # (e.g. a dynamic recipe's missing template/hypervisor/secret), so the marker
    # is the action tag plus the "permanent error" phrase.
    assert any(
        "permanent error" in rec.getMessage().lower()
        and getattr(rec, "action", None) == "nats_dlq_permanent"
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_process_message_permanent_error_sanitizes_provision_failure_reason(caplog):
    """Issue #870: the reason posted to reservations' provision-result callback
    for a dead-lettered provision_requested is class-name-only. str(exc) can
    carry foreign text (a driver-package path, an httpx error's URL); none of
    it may reach reservations' stored failure detail, even though the full
    text IS still readable in THIS service's own log via exc_info.
    """
    import logging

    js = _make_js()
    payload = json.dumps(
        {"event": "reservation.provision_requested", "reservation_id": "res-1"}
    ).encode()
    msg = _make_msg(payload, num_delivered=1)
    sentinel = "http://secret-internal-host/leak"
    handler = AsyncMock(side_effect=PermanentEventError(f"boom at {sentinel}"))

    posted = AsyncMock()
    with (
        patch("app.services.nats_consumer._post_provision_result", new=posted),
        # provision_requested is corroborated since issue #937; this test is
        # about the DLQ branch, so let the gate pass without an HTTP call.
        patch(
            "app.services.nats_consumer._verify_reservation_event",
            new=AsyncMock(return_value=None),
        ),
        caplog.at_level(logging.ERROR),
    ):
        result = await process_reservation_message(
            msg, js, handler, session_factory=lambda: None, max_deliver=NATS_MAX_DELIVER
        )

    assert result == "dlq"
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["error"] == "provisioning failed: PermanentEventError"
    assert sentinel not in posted.await_args.kwargs["error"]

    # The full text survives in the log: JSONFormatter emits exc_info (unlike
    # `extra`, whose keys off its allowlist are silently dropped).
    from herd_common.logging import JSONFormatter

    permanent_records = [
        r for r in caplog.records if getattr(r, "action", None) == "nats_dlq_permanent"
    ]
    assert len(permanent_records) == 1
    formatted = JSONFormatter("execution").format(permanent_records[0])
    assert sentinel in formatted


@pytest.mark.asyncio
async def test_process_message_max_deliver_sanitizes_provision_failure_reason(caplog):
    """Same sanitizing at the max-deliver-exhausted DLQ branch (issue #870)."""
    import logging

    js = _make_js()
    payload = json.dumps(
        {"event": "reservation.provision_requested", "reservation_id": "res-1"}
    ).encode()
    msg = _make_msg(payload, num_delivered=NATS_MAX_DELIVER)
    sentinel = "connection refused to 10.9.9.9:5432"
    handler = AsyncMock(side_effect=RuntimeError(f"upstream failure: {sentinel}"))

    posted = AsyncMock()
    with (
        patch("app.services.nats_consumer._post_provision_result", new=posted),
        # provision_requested is corroborated since issue #937; this test is
        # about the DLQ branch, so let the gate pass without an HTTP call.
        patch(
            "app.services.nats_consumer._verify_reservation_event",
            new=AsyncMock(return_value=None),
        ),
        caplog.at_level(logging.ERROR),
    ):
        result = await process_reservation_message(
            msg, js, handler, session_factory=lambda: None, max_deliver=NATS_MAX_DELIVER
        )

    assert result == "dlq"
    posted.assert_awaited_once()
    assert posted.await_args.kwargs["error"] == "provisioning failed: RuntimeError"
    assert sentinel not in posted.await_args.kwargs["error"]

    from herd_common.logging import JSONFormatter

    exhausted_records = [
        r for r in caplog.records if getattr(r, "action", None) == "nats_dlq_exhausted"
    ]
    assert len(exhausted_records) == 1
    formatted = JSONFormatter("execution").format(exhausted_records[0])
    assert sentinel in formatted


@pytest.mark.asyncio
async def test_process_message_dlq_publish_failure_does_not_propagate():
    """If the DLQ publish itself fails, we still ack so the loop keeps draining."""
    js = _make_js()
    js.publish.side_effect = RuntimeError("nats down")
    msg = _make_msg(b"{invalid")
    handler = AsyncMock()

    # Should not raise even though publish throws.
    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "dlq"
    msg.ack.assert_awaited_once()


# --- regression (#74): DLQ subject must not match the consumer filter ---

# The consumer subscribes with this filter; see start_nats_consumer's
# js.subscribe("herd.reservations.*", ...). Kept here as a literal so the test
# fails if the subscribe filter and the DLQ subject ever realign.
CONSUMER_FILTER_SUBJECT = "herd.reservations.*"


def _nats_subject_matches(subject: str, filter_subject: str) -> bool:
    """Return whether `subject` matches a NATS `filter_subject`.

    Implements the two NATS wildcards token by token: `*` matches exactly one
    token, `>` matches one or more trailing tokens. Tokens are split on `.`.
    """
    subj_tokens = subject.split(".")
    filt_tokens = filter_subject.split(".")
    for i, ftok in enumerate(filt_tokens):
        if ftok == ">":
            # `>` is only valid as the final token and matches the rest.
            return i < len(subj_tokens)
        if i >= len(subj_tokens):
            return False
        if ftok != "*" and ftok != subj_tokens[i]:
            return False
    # No `>` consumed the tail, so token counts must match exactly.
    return len(subj_tokens) == len(filt_tokens)


def test_nats_subject_matcher_self_check():
    """Sanity-check the matcher against the single-wildcard rule the bug hinges on."""
    # `*` matches exactly one token, so the old 3-token DLQ subject DID match.
    assert _nats_subject_matches("herd.reservations.dlq", "herd.reservations.*")
    # A 4-token subject does NOT match the single-wildcard 3-token filter.
    assert not _nats_subject_matches("herd.reservations.dlq.execution", "herd.reservations.*")
    # Real lifecycle subjects still match (the consumer must keep receiving them).
    assert _nats_subject_matches("herd.reservations.created", "herd.reservations.*")


def test_dlq_subject_not_redelivered_to_consumer():
    """#74: a DLQ'd message must not be redelivered to the execution consumer.

    If NATS_DLQ_SUBJECT matched the consumer's filter, every DLQ publish would
    loop back into the same consumer: a poison message forever, and a
    max_deliver-exhausted message re-running the non-idempotent handler.
    """
    assert not _nats_subject_matches(NATS_DLQ_SUBJECT, CONSUMER_FILTER_SUBJECT)
    # And it is strictly more specific (more tokens) than the wildcard filter,
    # which is what guarantees the single-token `*` cannot reach it.
    assert len(NATS_DLQ_SUBJECT.split(".")) > len(CONSUMER_FILTER_SUBJECT.split("."))


# --- fetch helpers: transient (5xx / transport) vs genuine 404 ---


def _patch_httpx_get(*, status_code=None, raises=None, json_body=None):
    """Patch httpx.AsyncClient so `async with httpx.AsyncClient() as c: c.get(...)`
    returns a response with the given status_code (and optional JSON body), or
    raises `raises` from the .get call to simulate a transport error.
    """
    client = AsyncMock()
    if raises is not None:
        client.get.side_effect = raises
    else:
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = json_body if json_body is not None else {}
        client.get.return_value = resp

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return patch("app.services.nats_consumer.httpx.AsyncClient", return_value=ctx)


@pytest.mark.asyncio
async def test_fetch_device_raises_on_5xx():
    with _patch_httpx_get(status_code=503):
        with pytest.raises(TransientUpstreamError):
            await _fetch_device("dev-1")


@pytest.mark.asyncio
async def test_fetch_device_returns_none_on_404():
    with _patch_httpx_get(status_code=404):
        assert await _fetch_device("dev-1") is None


@pytest.mark.asyncio
async def test_fetch_template_raises_on_5xx():
    with _patch_httpx_get(status_code=500):
        with pytest.raises(TransientUpstreamError):
            await _fetch_template("tpl-1")


@pytest.mark.asyncio
async def test_fetch_template_returns_none_on_404():
    with _patch_httpx_get(status_code=404):
        assert await _fetch_template("tpl-1") is None


# --- issue #1203: the device and template reads return None ONLY on a 404 ---
#
# A None from either read makes the wiring layers pin every pair on the switch as
# `recorded hop unresolvable: switch <id> not found` with no attempt counted, so
# only inventory's "no such row" answer may produce it. Every other non-200 (a 401
# or 403 during an INTERNAL_API_TOKEN rotation, a 409, a 422, a 5xx) and a transport
# error raise TransientUpstreamError so the event NAKs and the row is driven again.
# The tests drive the REAL helpers through a real httpx.AsyncClient on a
# MockTransport, so get_internal and the response judgement both run.

_FETCH_HELPERS = [
    pytest.param(_fetch_device, "dev-1", "/devices/dev-1/internal", "fetch device", id="device"),
    pytest.param(
        _fetch_template, "tpl-1", "/templates/tpl-1/internal", "fetch template", id="template"
    ),
]


def _inventory_client(status_code, body=None, seen=None):
    """A real AsyncClient whose every request is answered with `status_code` (and the
    JSON `body`), recording (path, X-Internal-Token) of each request into `seen`."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("X-Internal-Token")))
        return httpx.Response(status_code, json=body if body is not None else {"detail": "x"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what", _FETCH_HELPERS)
async def test_inventory_read_returns_the_body_on_200(helper, record_id, path, what):
    from app.config import settings

    body = {"id": record_id, "name": "switch-1", "template_id": "tpl-1"}
    seen: list = []
    async with _inventory_client(200, body, seen) as client:
        assert await helper(record_id, client) == body
    assert seen == [(path, settings.internal_api_token)]


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what", _FETCH_HELPERS)
async def test_inventory_read_returns_none_only_on_404(helper, record_id, path, what):
    async with _inventory_client(404, {"detail": "Device not found"}) as client:
        assert await helper(record_id, client) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 409, 422, 500, 502, 503])
@pytest.mark.parametrize("helper,record_id,path,what", _FETCH_HELPERS)
async def test_inventory_read_raises_transient_on_every_other_status(
    helper, record_id, path, what, status
):
    """A 401 or 403 (the INTERNAL_API_TOKEN rotation case) is an answer about an
    EXISTING switch, never "not found": it raises with the status in the message,
    exactly as a 5xx does, so the event NAKs instead of pinning the rows."""
    async with _inventory_client(status) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == f"{what} {record_id}: upstream {status}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,reason",
    [
        (b"null", "wrong_type"),
        (b"[]", "wrong_type"),
        (b'[{"id": "dev-1"}]', "wrong_type"),
        (b"not json", "not_json"),
        (b"[" * 100_000 + b"]" * 100_000, "too_deep"),
    ],
    ids=["null", "empty-list", "list", "unparseable", "too-deep"],
)
@pytest.mark.parametrize("helper,record_id,path,what", _FETCH_HELPERS)
async def test_inventory_read_raises_transient_on_a_malformed_200_body(
    helper, record_id, path, what, content, reason
):
    """A 200 whose body is not a JSON object is not a record: `null` would otherwise be
    a None that pins the switch as not found, and a list would escape later as an
    AttributeError. It raises like any other unusable answer, so 404 stays the only
    not-found answer."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content, headers={"content-type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == (
        f"{what} {record_id}: upstream answered with a malformed body ({reason})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what", _FETCH_HELPERS)
async def test_inventory_read_raises_transient_on_transport_error(helper, record_id, path, what):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == f"{what} {record_id}: transport error: connection refused"


# --- issue #1216: a 401 or 403 on the latest-config, hypervisor, or secret read ---
#
# Inventory and the secrets service answer a wrong X-Internal-Token with 403 "Invalid
# internal token". These three reads deliberately keep reading every other answer
# below 500 that is not a 200 as absent (a misread degrades one connection, not a
# whole desired set), but a token refusal is the INTERNAL_API_TOKEN rotation case:
# read as absent it left an L3 switch's routes uninstalled while the fork version was
# stamped, dead-lettered a dynamic create as a missing config, and left a teardown's
# VM running. A 401 or 403 now raises TransientUpstreamError; every other status keeps
# its old reading, which the table pins too.


def _secret_path(secret_id):
    from app.config import settings

    return httpx.URL(f"{settings.secrets_service_url}/internal/secrets/{secret_id}/value").path


_SIBLING_READS = [
    pytest.param(
        _fetch_latest_config,
        "dev-1",
        "/devices/dev-1/config-versions/latest/internal",
        "fetch latest config for device dev-1",
        id="latest-config",
    ),
    pytest.param(
        _fetch_hypervisor,
        "hv-1",
        "/hypervisors/hv-1/internal",
        "fetch hypervisor hv-1",
        id="hypervisor",
    ),
    pytest.param(
        _fetch_secret_value,
        "sec-1",
        None,
        "fetch secret sec-1",
        id="secret",
    ),
]


def _sibling_client(status_code, body=None, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("X-Internal-Token")))
        return httpx.Response(status_code, json=body if body is not None else {"detail": "x"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what", _SIBLING_READS)
async def test_sibling_read_reads_a_200_as_before(helper, record_id, path, what):
    """A 200 is read exactly as before #1216: the body, or a secret's `data` mapping."""
    from app.config import settings

    body = {"id": record_id, "name": "x", "config": {}, "data": {"username": "root"}}
    seen: list = []
    async with _sibling_client(200, body, seen) as client:
        result = await helper(record_id, client)
    assert result == (body["data"] if helper is _fetch_secret_value else body)
    expected_path = path if path is not None else _secret_path(record_id)
    assert seen == [(expected_path, settings.internal_api_token)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("helper,record_id,path,what", _SIBLING_READS)
async def test_sibling_read_raises_transient_on_a_token_refusal(
    helper, record_id, path, what, status
):
    """A 401 or 403 (the rotation case) raises with the status in the text, exactly
    as a 5xx does, so the event NAKs instead of reading the record as absent."""
    async with _sibling_client(status, {"detail": "Invalid internal token"}) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == f"{what}: upstream {status}"


# The latest-config read's 409 is its own outcome since issue #1842
# (test_fetch_latest_config_raises_stored_config_refused_on_409), so it is the one
# (read, status) pair this table leaves out.
_ABSENT_4XX_CASES = [
    pytest.param(*read.values, status, id=f"{read.id}-{status}")
    for read in _SIBLING_READS
    for status in (404, 409, 422)
    if not (read.values[0] is _fetch_latest_config and status == 409)
]


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what,status", _ABSENT_4XX_CASES)
async def test_sibling_read_keeps_reading_other_4xx_as_absent(
    helper, record_id, path, what, status
):
    """Every other answer below 500 still reads as absent (None): #1216 changes only the
    token-refusal statuses, by decision (the non-200-means-absent idiom stays), and
    #1842 only the latest-config read's 409."""
    async with _sibling_client(status) as client:
        assert await helper(record_id, client) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503])
@pytest.mark.parametrize("helper,record_id,path,what", _SIBLING_READS)
async def test_sibling_read_raises_transient_on_5xx(helper, record_id, path, what, status):
    async with _sibling_client(status) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == f"{what}: upstream {status}"


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,record_id,path,what", _SIBLING_READS)
async def test_sibling_read_raises_transient_on_transport_error(helper, record_id, path, what):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransientUpstreamError) as exc_info:
            await helper(record_id, client)
    assert str(exc_info.value) == f"{what}: transport error: connection refused"


@pytest.mark.asyncio
async def test_fetch_device_returns_json_on_200():
    """The success path: a real 200 is parsed and returned, not mocked away."""
    payload = {"id": "dev-1", "name": "switch-1"}
    with _patch_httpx_get(status_code=200, json_body=payload):
        assert await _fetch_device("dev-1") == payload


@pytest.mark.asyncio
async def test_fetch_template_returns_json_on_200():
    payload = {"id": "tpl-1", "sections": []}
    with _patch_httpx_get(status_code=200, json_body=payload):
        assert await _fetch_template("tpl-1") == payload


@pytest.mark.asyncio
async def test_fetch_latest_config_returns_json_on_200():
    payload = {"config": {"routes": []}}
    with _patch_httpx_get(status_code=200, json_body=payload):
        assert await _fetch_latest_config("dev-1") == payload


@pytest.mark.asyncio
async def test_fetch_latest_config_returns_none_on_404():
    with _patch_httpx_get(status_code=404):
        assert await _fetch_latest_config("dev-1") is None


@pytest.mark.asyncio
async def test_fetch_latest_config_raises_stored_config_refused_on_409():
    """Issue #1842: inventory answers 409 for a latest version stored nested past its
    bound. That is neither "no config" (None) nor a transient failure: the read raises
    StoredConfigRefused, which is not a TransientUpstreamError."""
    async with _sibling_client(409, {"detail": "Stored configuration is nested"}) as client:
        with pytest.raises(StoredConfigRefused) as exc_info:
            await _fetch_latest_config("dev-1", client)
    assert not isinstance(exc_info.value, TransientUpstreamError)
    assert str(exc_info.value) == (
        "fetch latest config for device dev-1: stored config refused (409)"
    )


@pytest.mark.asyncio
async def test_fetch_latest_config_raises_on_5xx():
    with _patch_httpx_get(status_code=502):
        with pytest.raises(TransientUpstreamError):
            await _fetch_latest_config("dev-1")


@pytest.mark.asyncio
async def test_fetch_fork_intended_wires_200_filters_to_l1_and_defaults_layer():
    """The success path: a real 200 is parsed, filtered to L1 rows (a row with no
    `layer` key defaults to L1, a non-L1 row is dropped)."""
    a, b, c, d, e, f = (str(uuid.UUID(int=n)) for n in range(1, 7))
    payload = {
        "wires_keyed_by_line": True,
        "connections": [
            {"device_a_id": a, "port_a": "p1", "device_b_id": b, "port_b": "p2"},
            {
                "device_a_id": c,
                "port_a": "p3",
                "device_b_id": d,
                "port_b": "p4",
                "layer": "L1",
            },
            {
                "device_a_id": e,
                "port_a": "p5",
                "device_b_id": f,
                "port_b": "p6",
                "layer": "L2",
            },
        ],
    }
    with _patch_httpx_get(status_code=200, json_body=payload):
        result = await _fetch_fork_intended_wires("res-1")

    assert [wire["device_a_id"] for wire in result] == [a, c]


@pytest.mark.asyncio
async def test_fetch_device_raises_on_transport_error():
    with _patch_httpx_get(raises=httpx.ConnectError("connection refused")):
        with pytest.raises(TransientUpstreamError):
            await _fetch_device("dev-1")


@pytest.mark.asyncio
async def test_fetch_context_memoizes_device_and_config_fetches():
    """UpstreamReader's per-event memoization contract, re-expressed from the retired
    shared-ctx tests: a device (present or 404-None) and a latest-config are fetched at
    most once per event, and a TransientUpstreamError is NOT cached (a NAK retry should
    refetch)."""
    from app.services.wiring.upstream import UpstreamReader

    device = {"id": "dev-1", "connection_type": "Layer 1 Switch"}
    fetch_device = AsyncMock(side_effect=[device, None])
    fetch_config = AsyncMock(return_value={"config": {}})
    boom = AsyncMock(side_effect=TransientUpstreamError("503"))

    with (
        patch("app.services.wiring.upstream._fetch_device", new=fetch_device),
        patch("app.services.wiring.upstream._fetch_latest_config", new=fetch_config),
    ):
        ctx = UpstreamReader(None)
        assert await ctx.get_device("dev-1") == device
        assert await ctx.get_device("dev-1") == device  # cached, no second fetch
        assert await ctx.get_device("dev-2") is None
        assert await ctx.get_device("dev-2") is None  # not-found is cached too
        assert fetch_device.await_count == 2
        await ctx.get_latest_config("dev-1")
        await ctx.get_latest_config("dev-1")
        assert fetch_config.await_count == 1

    with patch("app.services.wiring.upstream._fetch_device", new=boom):
        ctx = UpstreamReader(None)
        with pytest.raises(TransientUpstreamError):
            await ctx.get_device("dev-3")
        # The error was not cached as a value: a retry attempts the fetch again.
        with pytest.raises(TransientUpstreamError):
            await ctx.get_device("dev-3")
        assert boom.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("getter", "fetcher"),
    [
        ("get_device", "_fetch_device"),
        ("get_latest_config", "_fetch_latest_config"),
        ("get_template", "_fetch_template"),
    ],
)
async def test_fetch_context_caches_answers_and_never_remembers_a_failure(getter, fetcher):
    """The shared context caches a read that answered and remembers no failure
    (issue #1358 review): after a TransientUpstreamError the next read of the same
    record requests it again, on the same context object."""
    from app.services.wiring.upstream import UpstreamReader

    record = {"id": "ok"}
    calls: list[str] = []

    async def _fetch(key, client=None):
        calls.append(key)
        if calls.count(key) == 1:
            raise TransientUpstreamError(f"{fetcher} {key}: upstream 503")
        return record

    with patch(f"app.services.wiring.upstream.{fetcher}", new=AsyncMock(side_effect=_fetch)):
        ctx = UpstreamReader(None)
        with pytest.raises(TransientUpstreamError):
            await getattr(ctx, getter)("k")
        assert await getattr(ctx, getter)("k") == record
        assert await getattr(ctx, getter)("k") == record
    assert calls == ["k", "k"], "refetched after the failure, then cached"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("getter", "fetcher"),
    [("get_device", "_fetch_device"), ("get_template", "_fetch_template")],
)
async def test_release_pass_reads_remember_a_failure_for_that_view_only(getter, fetcher):
    """A ReleasePassReads view (issue #1358): a read that raised TransientUpstreamError
    is requested once through the view, and every later read of it raises a new error
    of the same class with the same arguments, chained to the first. The failure is
    not written to the shared context (its own read requests again) and is not seen
    by a second view over the same context. Answers go through the context's cache."""
    from app.services.wiring.upstream import ReleasePassReads, UpstreamReader

    record = {"id": "ok"}
    calls: list[str] = []

    async def _fetch(key, client=None):
        calls.append(key)
        if key == "down" and calls.count("down") == 1:
            raise TransientUpstreamError(f"{fetcher} {key}: upstream 503")
        return record

    with patch(f"app.services.wiring.upstream.{fetcher}", new=AsyncMock(side_effect=_fetch)):
        ctx = UpstreamReader(None)
        view = ReleasePassReads(ctx)
        with pytest.raises(TransientUpstreamError) as first:
            await getattr(view, getter)("down")
        for _ in range(3):
            with pytest.raises(TransientUpstreamError) as again:
                await getattr(view, getter)("down")
            assert type(again.value) is type(first.value)
            assert again.value.args == first.value.args
            assert again.value is not first.value
            assert again.value.__cause__ is first.value
        assert calls == ["down"], "one request for the failed key in this view"

        assert await getattr(view, getter)("up") == record
        assert await getattr(ctx, getter)("up") == record
        assert calls == ["down", "up"], "an answer through the view fills the context cache"

        second = ReleasePassReads(ctx)
        assert await getattr(second, getter)("down") == record
        assert calls == ["down", "up", "down"], "a new view, same context: read again"
        assert await getattr(ctx, getter)("down") == record
        assert calls == ["down", "up", "down"], "and its answer is cached on the context"


@pytest.mark.asyncio
async def test_release_pass_reads_do_not_remember_other_exceptions():
    """Only TransientUpstreamError is remembered by a release-pass view: any other
    exception from a read is not, so the next read makes a request again."""
    from app.services.wiring.upstream import ReleasePassReads, UpstreamReader

    fetch = AsyncMock(side_effect=[RuntimeError("not an upstream outage"), {"id": "d"}])
    with patch("app.services.wiring.upstream._fetch_device", new=fetch):
        view = ReleasePassReads(UpstreamReader(None))
        with pytest.raises(RuntimeError):
            await view.get_device("d")
        assert await view.get_device("d") == {"id": "d"}
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_fetch_hypervisor_raises_on_5xx():
    with _patch_httpx_get(status_code=502):
        with pytest.raises(TransientUpstreamError):
            await _fetch_hypervisor("hv-1")


@pytest.mark.asyncio
async def test_fetch_hypervisor_returns_none_on_404():
    with _patch_httpx_get(status_code=404):
        assert await _fetch_hypervisor("hv-1") is None


@pytest.mark.asyncio
async def test_fetch_hypervisor_returns_body_on_200():
    body = {"id": "hv-1", "name": "esxi-1"}
    with _patch_httpx_get(status_code=200, json_body=body):
        assert await _fetch_hypervisor("hv-1") == body


@pytest.mark.asyncio
async def test_fetch_secret_value_raises_on_5xx():
    with _patch_httpx_get(status_code=500):
        with pytest.raises(TransientUpstreamError):
            await _fetch_secret_value("sec-1")


@pytest.mark.asyncio
async def test_fetch_secret_value_returns_none_on_404():
    with _patch_httpx_get(status_code=404):
        assert await _fetch_secret_value("sec-1") is None


@pytest.mark.asyncio
async def test_fetch_secret_value_returns_none_on_an_unreadable_secret_409():
    """OPS-SECRET-19: a secret whose stored data cannot be read answers 409 until an
    admin replaces it. That is permanent, like a 404: the message is not NAKed and
    retried until it reaches the DLQ, as the 500 it replaced was."""
    with _patch_httpx_get(status_code=409):
        assert await _fetch_secret_value("sec-1") is None


@pytest.mark.asyncio
async def test_fetch_secret_value_extracts_data_field_on_200():
    with _patch_httpx_get(status_code=200, json_body={"data": {"username": "admin"}}):
        assert await _fetch_secret_value("sec-1") == {"username": "admin"}


@pytest.mark.asyncio
async def test_fetch_secret_value_non_dict_body_raises_transient():
    """A 200 whose body is not an object is no answer about the secret: the message is
    NAKed, as for the hypervisor read (DYN-CREATE-10, issue #2032)."""
    with _patch_httpx_get(status_code=200, json_body=["not", "a", "dict"]):
        with pytest.raises(TransientUpstreamError):
            await _fetch_secret_value("sec-1")


# --- dedupe key switch: payload event_id over stream:sequence (issue #21) ---
#
# process_reservation_message now resolves the handler's idempotency key via
# herd_common.outbox.event_dedupe_key, which prefers the producer-stamped
# payload event_id. The stable id survives an outbox relay republish under a
# new JetStream sequence, so a duplicate delivery still dedupes to one effect;
# pre-outbox events with no event_id fall back to "<stream>:<sequence>".


def _make_msg_with_seq(payload: bytes, *, stream: str = "HERD_RESERVATIONS", seq: int = 1):
    """Fake JetStream msg carrying full metadata (stream + stream sequence)."""
    msg = MagicMock()
    msg.data = payload
    msg.metadata = SimpleNamespace(
        num_delivered=1,
        stream=stream,
        sequence=SimpleNamespace(stream=seq),
    )
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_process_message_keys_on_payload_event_id():
    """When the payload carries event_id, the handler is keyed on it, not the seq."""
    js = _make_js()
    eid = str(uuid.uuid4())
    payload = json.dumps({"event": "reservation.created", "event_id": eid}).encode()
    msg = _make_msg_with_seq(payload, seq=42)
    handler = AsyncMock()

    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "ack"
    # handler(event_data, session_factory, dedupe_key)
    _args, _kwargs = handler.call_args
    assert _args[2] == eid
    assert _args[2] != "HERD_RESERVATIONS:42"


@pytest.mark.asyncio
async def test_process_message_same_event_id_different_sequence_dedupes():
    """Two deliveries with the same event_id but different stream sequence resolve
    to the same key, so a relay republish dedupes to one effect."""
    js = _make_js()
    eid = str(uuid.uuid4())
    payload = json.dumps({"event": "reservation.created", "event_id": eid}).encode()

    keys = []
    handler = AsyncMock(side_effect=lambda *a, **k: keys.append(a[2]))

    await process_reservation_message(
        _make_msg_with_seq(payload, seq=7), js, handler, session_factory=lambda: None
    )
    await process_reservation_message(
        _make_msg_with_seq(payload, seq=99), js, handler, session_factory=lambda: None
    )

    assert keys == [eid, eid]


@pytest.mark.asyncio
async def test_process_message_falls_back_to_stream_sequence_without_event_id():
    """A pre-outbox event with no event_id keys on '<stream>:<sequence>'."""
    js = _make_js()
    payload = json.dumps({"event": "reservation.created"}).encode()
    msg = _make_msg_with_seq(payload, stream="HERD_RESERVATIONS", seq=55)
    handler = AsyncMock()

    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "ack"
    _args, _kwargs = handler.call_args
    assert _args[2] == "HERD_RESERVATIONS:55"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"null", b"5", b"[1]", b'"text"', b"true"])
async def test_process_message_non_object_json_routes_to_dlq_and_acks(body):
    """Issue #1074 (checked in execution too): valid JSON that is not an
    object is poison, routed to the DLQ before the corroboration gate or any
    handler reads it with `.get`."""
    js = _make_js()
    msg = _make_msg(body)
    handler = AsyncMock()

    result = await process_reservation_message(msg, js, handler, session_factory=lambda: None)

    assert result == "dlq"
    handler.assert_not_awaited()
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, body)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
