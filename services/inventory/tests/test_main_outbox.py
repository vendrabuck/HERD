"""Inventory's outbox producer at startup and shutdown (issue #1945, OPS-NATS-19).

The lifespan connects through `connect_nats`, declares HERD_INVENTORY on
`herd.inventory.*` with the stream max age, starts the outbox relay with the service's
settings, logs a relay crash the moment it happens, and at shutdown cancels the relay,
awaits it through `await_stopped_task`, and closes the connection. A broker down at
boot and a failed stream declaration are logged apart, by the exception's class name
only, never its text or the broker URL.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app import main
from app.config import settings
from app.models.outbox import OutboxEvent
from herd_common.background_tasks import TASK_CRASHED_ACTION, TASK_FAILED_AT_SHUTDOWN_ACTION

BROKER_SENTINEL = "brokerpw-sentinel-5e1b"
BROKER_USER = "brokeruser-sentinel-c3d9"
BROKER_URL_WITH_USERINFO = f"nats://{BROKER_USER}:{BROKER_SENTINEL}@127.0.0.1:1"


def _startup_stubs(stack: ExitStack) -> None:
    """Everything the lifespan does before the broker, stood in for."""
    stack.enter_context(patch.object(main, "create_all_and_stamp", AsyncMock()))
    stack.enter_context(patch.object(main, "_seed_no_pool", AsyncMock()))
    stack.enter_context(patch.object(main, "report_stored_field_keys", AsyncMock()))
    stack.enter_context(patch.object(main, "init_storage", lambda: None))
    stack.enter_context(patch.object(main, "shutdown_storage_executor", lambda: None))
    stack.enter_context(patch.object(main.settings, "apply_scheduler_enabled", False))


def _assert_no_broker_text(caplog) -> None:
    for text in [caplog.text] + [str(vars(r)) for r in caplog.records]:
        assert BROKER_SENTINEL not in text
        assert BROKER_USER not in text


def _broker() -> MagicMock:
    nc = MagicMock()
    nc.close = AsyncMock()
    return nc


async def test_startup_declares_herd_inventory_and_runs_the_relay_with_the_settings(caplog):
    nc = _broker()
    relay_calls: list[tuple] = []
    relay_running = asyncio.Event()
    relay_cancelled = asyncio.Event()

    async def fake_relay(*args, **kwargs):
        relay_calls.append((args, kwargs))
        relay_running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            relay_cancelled.set()
            raise

    ensure = AsyncMock()
    app = MagicMock()
    caplog.set_level(logging.INFO)
    with ExitStack() as stack:
        _startup_stubs(stack)
        stack.enter_context(patch.object(main, "connect_nats", AsyncMock(return_value=nc)))
        stack.enter_context(patch.object(main, "ensure_stream", ensure))
        stack.enter_context(patch.object(main, "run_outbox_relay", fake_relay))
        async with main.lifespan(app):
            await asyncio.wait_for(relay_running.wait(), timeout=5)
            assert app.state.nats is nc
            ensure.assert_awaited_once_with(
                nc.jetstream.return_value,
                name="HERD_INVENTORY",
                subjects=["herd.inventory.*"],
                max_age_seconds=settings.nats_stream_max_age_seconds,
            )
            ((args, kwargs),) = relay_calls
            assert args[0] is main.AsyncSessionLocal
            assert args[1]() is nc
            assert args[2] is OutboxEvent
            assert kwargs == {
                "name": "inventory-outbox",
                "tick_seconds": settings.outbox_relay_tick_seconds,
                "batch_size": settings.outbox_batch_size,
                "retention_seconds": settings.outbox_retention_seconds,
                "engine": main.engine,
                "wake_on_write": settings.outbox_wake_on_write,
            }
    assert relay_cancelled.is_set()
    nc.close.assert_awaited_once()
    assert "JetStream stream HERD_INVENTORY ready" in caplog.text


async def test_a_broker_down_at_boot_leaves_the_events_in_the_outbox(monkeypatch, caplog):
    """The REAL client against a refused port: the bounded first connect raises,
    startup finishes, `app.state.nats` stays None, and the line says the events wait
    in the outbox until a restart, naming the error's class only."""
    import herd_common.jetstream as jetstream

    monkeypatch.setattr(jetstream, "NATS_INITIAL_CONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(jetstream, "NATS_RECONNECT_TIME_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(settings, "nats_url", BROKER_URL_WITH_USERINFO)
    ensure = AsyncMock()
    app = MagicMock()
    caplog.set_level(logging.DEBUG)

    async def _run():
        with ExitStack() as stack:
            _startup_stubs(stack)
            stack.enter_context(patch.object(main, "ensure_stream", ensure))
            stack.enter_context(patch.object(main, "run_outbox_relay", AsyncMock()))
            async with main.lifespan(app):
                assert app.state.nats is None

    await asyncio.wait_for(_run(), timeout=10)
    assert (
        "NATS unavailable (NoServersError); events wait in the outbox until the service "
        "is restarted with the broker reachable"
    ) in caplog.text
    ensure.assert_not_awaited()
    assert "could not be created or updated" not in caplog.text
    _assert_no_broker_text(caplog)


async def test_a_failed_stream_declaration_keeps_the_connection(monkeypatch, caplog):
    monkeypatch.setattr(settings, "nats_url", BROKER_URL_WITH_USERINFO)
    nc = _broker()
    app = MagicMock()
    caplog.set_level(logging.DEBUG)
    with ExitStack() as stack:
        _startup_stubs(stack)
        stack.enter_context(patch.object(main, "connect_nats", AsyncMock(return_value=nc)))
        stack.enter_context(
            patch.object(
                main,
                "ensure_stream",
                AsyncMock(side_effect=RuntimeError(f"{BROKER_SENTINEL} refused")),
            )
        )
        stack.enter_context(patch.object(main, "run_outbox_relay", AsyncMock()))
        async with main.lifespan(app):
            assert app.state.nats is nc
    assert (
        "JetStream stream HERD_INVENTORY could not be created or updated (RuntimeError); "
        "the connection is kept; while the stream is missing, the outbox relay stops at "
        "the oldest unpublished event and retries it every tick, and every later event "
        "waits behind it"
    ) in caplog.text
    assert "NATS unavailable" not in caplog.text
    nc.close.assert_awaited_once()
    _assert_no_broker_text(caplog)


async def test_a_relay_that_dies_is_logged_at_once_and_shutdown_still_closes_the_broker(
    caplog,
):
    nc = _broker()
    died = asyncio.Event()

    async def dying_relay(*args, **kwargs):
        died.set()
        raise RuntimeError(f"{BROKER_SENTINEL} relay text")

    app = MagicMock()
    caplog.set_level(logging.INFO)
    with ExitStack() as stack:
        _startup_stubs(stack)
        stack.enter_context(patch.object(main, "connect_nats", AsyncMock(return_value=nc)))
        stack.enter_context(patch.object(main, "ensure_stream", AsyncMock()))
        stack.enter_context(patch.object(main, "run_outbox_relay", dying_relay))
        async with main.lifespan(app):
            await asyncio.wait_for(died.wait(), timeout=5)
            for _ in range(5):
                await asyncio.sleep(0)
            crashed = [
                r for r in caplog.records if getattr(r, "action", None) == TASK_CRASHED_ACTION
            ]
            assert [(r.task_name, r.error_class) for r in crashed] == [
                ("outbox_relay", "RuntimeError")
            ]
    at_shutdown = [
        r for r in caplog.records if getattr(r, "action", None) == TASK_FAILED_AT_SHUTDOWN_ACTION
    ]
    assert [(r.task_name, r.error_class) for r in at_shutdown] == [("outbox_relay", "RuntimeError")]
    nc.close.assert_awaited_once()
    _assert_no_broker_text(caplog)


@pytest.mark.parametrize("closing", ["fails", "succeeds"])
async def test_shutdown_cancels_the_relay_and_survives_a_failed_close(caplog, closing):
    nc = _broker()
    if closing == "fails":
        nc.close = AsyncMock(side_effect=RuntimeError(f"{BROKER_SENTINEL} close"))
    storage_shut = []
    app = MagicMock()
    caplog.set_level(logging.WARNING)
    with ExitStack() as stack:
        _startup_stubs(stack)
        stack.enter_context(
            patch.object(main, "shutdown_storage_executor", lambda: storage_shut.append(1))
        )
        stack.enter_context(patch.object(main, "connect_nats", AsyncMock(return_value=nc)))
        stack.enter_context(patch.object(main, "ensure_stream", AsyncMock()))
        stack.enter_context(
            patch.object(main, "run_outbox_relay", lambda *a, **k: asyncio.Event().wait())
        )
        async with main.lifespan(app):
            pass
    assert storage_shut == [1]
    nc.close.assert_awaited_once()
    if closing == "fails":
        assert "Error closing NATS connection (RuntimeError)" in caplog.text
    _assert_no_broker_text(caplog)
