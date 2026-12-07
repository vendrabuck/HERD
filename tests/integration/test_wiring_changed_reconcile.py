"""Integration coverage for the connection-driven L1 reconcile (ADR 0007, #345 P3b phase 3).

End-to-end over a running HERD stack with the checked-in mock L1 driver:

- The save flow: reserve and activate two DUTs cabled through an L1 switch against a
  WIRED parent topology (activation stages the initial wiring_changed reconcile, so a
  connect_ports fires on activation, ADR 0009 phase 7), then save an emptied fork canvas. The save
  stages reservation.wiring_changed; the execution consumer reconciles the fork's
  now-empty intended set against the ACTIVE cross-connect and drives a
  disconnect_ports on the switch. Asserted through GET /execution/runs, the
  observable proxy for the l1_connection_assignments flip (the per-connection
  wiring-status endpoint is phase 4).
- Ended reservations (Decision 7): after the reservation completes, a
  directly-injected wiring_changed must not reconnect (the corroboration gate drops
  it first; the frozen guard behind it is unit-pinned).
- Replay idempotency (Decision 4): a stale wiring_changed (fork_version at or below
  last-applied), delivered while the ledger disagrees with the intended set, is a
  no-op, driving no switch op. Both read their absence after an ordering anchor.
- The phase-4 per-connection surface (Decision 6): a fork-save build forced to fail via
  HERD_mock_fail_actions lands a FAILED row observable through the NEW user-facing
  GET /reservations/{id}/wiring-status; clearing the knob and hitting
  POST /reservations/{id}/wiring/retry flips that connection ACTIVE. This closes the
  ADR's integration test-plan item on the manual retry path.
- The delta-less wiring HEAL backstop (issue #573): reservations' fault-injection seam
  (HERD_FAULT_INJECTION plus the __herd_fault_stage_wiring__ purpose sentinel) forces
  the activation-time reservation.wiring_changed staging to fail, leaving the
  fork_wiring_ledger un-advanced behind cabling's fork version. The expiration sweep's
  _heal_wiring_staging reconciler (5s interval, dev/test override) notices the gap and
  stages a delta-less heal event (released/built both None), which routes execution's
  consumer to a FULL reconcile against cabling's current intended set. This is the only
  tier that can observe the cross-service invariant: reservations-side unit coverage
  (test_wiring_changed_staging.py) mocks the staging call and cannot see what execution
  does with the resulting event.

The phase-1/3 tests assert the driver's observable execution runs (the wiring-status
endpoint did not exist before phase 4); the phase-4 test asserts the assignment-row
flip directly through the new endpoint. They require a running stack and NATS reachable
from the host; without either they skip or error at connect time, which is expected.
Live-gated at review.
"""

import asyncio
import io
import json
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked
from ._nats_helpers import fetch_events_for_reservation, probe_nats, publish_raw
from ._stale_writer import (
    ARMED_LOGIN_PROOF_SECONDS,
    GIVE_UP,
    STALE_REFIRE_WINDOW,
    WINNER_REFIRE_WINDOW,
    Timeline,
    canary_holds,
    run_winner,
    stale_writer_report,
    task_answer_text,
    wait_until_no_run_in_flight,
    watch_for_armed_login,
    wiring_row,
)
from ._topology_teardown import delete_topology_checked
from ._wiring_retry import poll_wiring_retry, retire_failed_rows_from_the_tick
from .conftest import _psql

pytestmark = pytest.mark.asyncio

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"
_WIRING_CHANGED_SUBJECT = "herd.reservations.wiring_changed"
# Mirrors services/reservations/app/services/reservation_service.py:
# _FAULT_STAGE_WIRING_SENTINEL.
_FAULT_STAGE_WIRING_SENTINEL = "__herd_fault_stage_wiring__"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def _admin_session_client(base_url, admin_token):
    return httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    )


@pytest.fixture(scope="session")
async def l1_driver(base_url, admin_token):
    async with _admin_session_client(base_url, admin_token) as client:
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        data = {
            "name": f"mock-l1-wc-{uuid.uuid4().hex[:8]}",
            "connection_type": "Layer 1 Switch",
            "description": "wiring_changed integration mock L1 switch driver",
        }
        resp = await client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        yield driver
        await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture(scope="session")
async def l1_template(base_url, admin_token, l1_driver):
    async with _admin_session_client(base_url, admin_token) as client:
        payload = {
            "name": f"mock-l1-wc-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": l1_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "MockL1Switch",
            "sections": [
                {
                    "name": "General",
                    "fields": [
                        {"key": "model", "label": "Model", "type": "string"},
                        {
                            "key": "mock_fail_actions",
                            "label": "Mock fail actions",
                            "type": "string",
                        },
                        {
                            "key": "mock_sleep_ms",
                            "label": "Mock per-call sleep ms",
                            "type": "string",
                        },
                    ],
                }
            ],
        }
        resp = await client.post("/inventory/templates", json=payload)
        resp.raise_for_status()
        template = resp.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")


async def _create_switch(client, template_id: str) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": f"mock-l1-sw-{uuid.uuid4().hex[:8]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _connect(client, dut_id: str, switch_id: str, switch_port: str) -> dict:
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": "eth0",
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    resp.raise_for_status()
    return resp.json()


def _canvas_edge(a_id: str, b_id: str) -> dict:
    return {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": a_id}}},
            {"id": "nB", "data": {"device": {"id": b_id}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "nA",
                "target": "nB",
                "data": {"layer": "L1", "isProposal": False},
            }
        ],
    }


async def _create_topology(client, canvas: dict) -> str:
    resp = await client.post("/cabling/topologies", json={"name": f"int-wc-{uuid.uuid4().hex[:8]}"})
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    put = await client.put(f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    put.raise_for_status()
    return topology_id


async def _reserve(
    client, device_ids: list[str], topology_id: str | None = None, purpose: str | None = None
) -> dict:
    now = datetime.now(timezone.utc)
    body: dict = {
        "device_ids": device_ids,
        "purpose": purpose or "wiring_changed integration test",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    if topology_id is not None:
        body["topology_id"] = topology_id
    resp = await client.post("/reservations/", json=body)
    resp.raise_for_status()
    return resp.json()


async def _fork_version(client, reservation_id: str) -> int:
    """The fork's latest version_number, from its versions list (ForkDetailResponse
    has no top-level version_number; the save endpoint does, but that is a different
    response shape)."""
    resp = await client.get(f"/reservations/{reservation_id}/fork")
    resp.raise_for_status()
    versions = resp.json()["versions"]
    return max(v["version_number"] for v in versions)


async def _count_success_runs(client, reservation_id: str, action: str) -> int:
    resp = await client.get(
        "/execution/runs",
        params={"reservation_id": reservation_id, "status": "SUCCESS", "limit": 200},
    )
    if resp.status_code != 200:
        return 0
    return len([r for r in resp.json().get("items", []) if r["action"] == action])


async def _poll_run_count_at_least(
    client, reservation_id: str, action: str, target: int, *, timeout: float = 25.0
) -> int:
    deadline = asyncio.get_event_loop().time() + timeout
    count = 0
    while asyncio.get_event_loop().time() < deadline:
        count = await _count_success_runs(client, reservation_id, action)
        if count >= target:
            return count
        await asyncio.sleep(0.5)
    return count


async def _create_switch_fd(client, template_id: str, field_data: dict) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": f"mock-l1-sw-{uuid.uuid4().hex[:8]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": field_data,
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _wiring_status(client, reservation_id: str) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    resp.raise_for_status()
    return resp.json()


async def _poll_wiring_conn(
    client, reservation_id: str, predicate, *, timeout: float = 15.0, record=None
):
    """The first connection `predicate` accepts on a wiring-status read, or None on
    timeout; `record(status)`, when given, sees every read first."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await _wiring_status(client, reservation_id)
        if record is not None:
            record(status)
        for conn in status.get("connections", []):
            if predicate(conn):
                return conn
        await asyncio.sleep(0.5)
    return None


async def _poll_retry_l1(
    client,
    reservation_id: str,
    outcome: str,
    *,
    failed_row_id: str | None = None,
    timeout: float = 25.0,
):
    """Poll POST wiring/retry until a layer-l1 outcome matches `outcome`.

    Mirrors _poll_retry_l2 in test_l2_reconcile.py / test_ledger_teardown.py. Since
    issue #817, `in_progress` is a legitimate outcome: the background retry tick
    (WIRING_RETRY_INTERVAL_SECONDS) can hold the row's claim at the instant of a manual
    call, so a single POST answering in_progress is not a failure, it means try again.
    The product contract is convergence, not "the first manual call does the work".

    None unless the wanted outcome was seen. With `failed_row_id` (the id of the row
    already seen FAILED on wiring-status) a row the tick converged first, which the
    retry answer no longer names (a 409 on a frozen reservation), is accepted from
    wiring-status by that id instead of polling out the whole timeout; see
    _wiring_retry.poll_wiring_retry (issue #1158)."""
    return await poll_wiring_retry(
        client,
        reservation_id,
        lambda row: row.get("layer") == "l1",
        outcome,
        failed_row_id=failed_row_id,
        timeout=timeout,
    )


async def _poll_active(client, reservation_id: str, *, timeout: float = 12.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


_TERMINAL_RUN_STATUSES = {"SUCCESS", "FAILED"}


async def _in_flight_runs(
    client, reservation_id: str, device_id: str, action: str | None = None
) -> list[dict]:
    """Every execution run for (reservation, device) that has not yet reached a
    terminal status, newest first, optionally restricted to a single `action`.

    GET /execution/runs has no `action` filter, so it is applied client-side,
    mirroring `_count_success_runs` above. "In flight" means not yet SUCCESS/FAILED,
    not a literal RUNNING status: `_apply_one_port_action` and the per-switch login
    step (nats_consumer.py, shared by the reconcile consumer and both retry channels)
    create the run row PENDING and write a terminal status only once the driver call
    returns; there is no separate RUNNING marker on this path (unlike
    execution_service.run_driver_action's ad-hoc driver-execute path, which does set
    RUNNING). Checking "not terminal" rather than hardcoding PENDING keeps this
    honest if that ever changes. A non-200 answer reads as no run.
    """
    resp = await client.get(
        "/execution/runs",
        params={"reservation_id": reservation_id, "device_id": device_id, "limit": 50},
    )
    if resp.status_code != 200:
        return []
    return [
        run
        for run in resp.json().get("items", [])
        if run["status"] not in _TERMINAL_RUN_STATUSES
        and (action is None or run["action"] == action)
    ]


def _fire_stale_retry(
    client, reservation_id: str, row_id: str, writers: list[asyncio.Task], timeline: Timeline
) -> None:
    """Send one stale-writer retry, unawaited, append it to `writers`, and mark its
    sending and (from a done callback) its answer on `timeline` (issue #1754). The
    answer is read with `_stale_writer.task_answer_text`, the same text the re-fire
    decision and the failure report read, and it never raises."""
    loop = asyncio.get_event_loop()
    number = len(writers) + 1

    def _answered(task: asyncio.Task) -> None:
        timeline.mark(
            loop.time(), f"retry-1 call {number} answered: {task_answer_text(task, row_id)}"
        )

    timeline.mark(loop.time(), f"retry-1 call {number} sent")
    task = asyncio.create_task(client.post(f"/reservations/{reservation_id}/wiring/retry"))
    task.add_done_callback(_answered)
    writers.append(task)


async def _poll_login_refiring_stale_retry(
    client,
    reservation_id: str,
    switch_id: str,
    row_id: str,
    writers: list[asyncio.Task],
    timeline: Timeline,
    *,
    login_timeout: float = 6.0,
    refire_window: float = STALE_REFIRE_WINDOW,
    interval: float = 0.25,
    proof_seconds: float = ARMED_LOGIN_PROOF_SECONDS,
) -> dict | None:
    """Poll until an ARMED writer is proven inside its per-switch `login` run,
    re-firing the stale-writer retry while another channel holds the row's claim.
    Returns that login run, or None when step 2 gives up.

    `writers` holds the retry tasks already fired, the first one by the caller; it is
    appended to in place, so the caller can await every task this fired. The poll is
    `_stale_writer.watch_for_armed_login` (each poll read by `LoginWatch` and acted on
    by `stale_step`), unit-tested in `tests/unit/test_stale_writer_steps.py`.

    Issue #817: since the background retry tick can claim a FAILED row's
    `claimed_until` stamp before a concurrent manual retry call does, WHICHEVER
    channel wins the claim is the one that actually enters the driver call and owns
    this run row; the loser's own HTTP call returns "in_progress" almost immediately
    without ever touching the driver. A test that wants to prove a writer is
    genuinely mid-drive must poll the run ledger, not assume the channel it itself
    fired is the one driving.

    Issue #1238: a tick that fetched the switch before the knobs were armed logs in
    instantly, so no login is in flight to see, and once it releases the claim
    nothing drives the row until the next tick, about 60 s later. So on each poll
    with no login in flight, while `refire_window` seconds have not passed since
    this call started and the LATEST task in `writers` answered "in_progress" for
    `row_id`, one more retry is fired, unawaited (a call that does drive holds the
    armed context for seconds), and the login watch restarts: it ends
    `login_timeout` seconds after the last call fired. At most one re-fire is sent
    per `interval`, never while the previous call is unanswered.

    Issue #1754: an in-flight login is not proof of the ARMED writer. That same
    unarmed tick can still be inside its login at the first poll (CI run
    47584451157: the tick read the switch 13 ms before the arming PUT, and its login
    was PENDING when step 2 first polled), and taking it for the armed writer sent
    step 3 in while the tick held the claim. So a login counts only when the same run
    is still in flight on a poll sent at least `proof_seconds` after the poll that
    first saw it: an armed login sleeps 4 s, an unarmed one ends far inside 1 s.
    While a login is in flight but unproven, the poll waits and sends no re-fire; a
    login that ends unproven is forgotten and the #1238 rule applies again. The poll
    returns None no later than `refire_window + login_timeout + proof_seconds`
    seconds after it starts, plus one `interval` and the poll's own request time.

    Re-firing on the "in_progress" answer, rather than waiting for the row's
    `attempts` (the tick's failure write adds to it in the same UPDATE that clears
    the claim; wiring-status does not expose `claimed_until`), uses the manual
    channel's own claim check as the observable: it costs one read-only call that
    drives nothing while the claim is held, and needs no baseline `attempts` read,
    which would race the very write it waits for.
    """
    loop = asyncio.get_event_loop()
    return await watch_for_armed_login(
        lambda: _in_flight_runs(client, reservation_id, switch_id, "login"),
        lambda: task_answer_text(writers[-1], row_id),
        lambda: _fire_stale_retry(client, reservation_id, row_id, writers, timeline),
        clock=loop.time,
        sleep=asyncio.sleep,
        timeline=timeline,
        login_timeout=login_timeout,
        refire_window=refire_window,
        interval=interval,
        proof_seconds=proof_seconds,
    )


async def test_failed_build_surfaces_and_manual_retry_recovers(
    admin_client, l1_template, fresh_devices
):
    """A fork-save build forced to fail lands a FAILED row on the phase-4 wiring-status
    surface; clearing the failure knob and hitting the manual retry endpoint flips that
    connection ACTIVE (ADR 0007 Decision 6, the manual-retry integration test-plan item).

    The switch starts with HERD_mock_fail_actions=connect_ports and the reservation
    activates against an EMPTY fork canvas (so activation drives no connect and the knob
    is inert there). Saving a canvas that wires the two DUTs through the switch makes the
    reconcile BUILD the switch cross-connect, which fails on connect_ports and parks a
    FAILED row. The knob is then cleared and the retry reattempts the same pair."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch_fd(
        admin_client,
        l1_template["id"],
        {"model": "test", "mock_fail_actions": "connect_ports"},
    )
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        # Activate against an empty canvas: no connect fires, so the fail knob is inert
        # at activation and only bites the later save-driven build.
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"

        # Save the wired canvas: the reconcile builds the switch pair, connect_ports fails.
        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": _canvas_edge(dut_a["id"], dut_b["id"])},
        )
        assert saved.status_code == 200, saved.text

        # The FAILED build surfaces through the NEW user-facing wiring-status endpoint.
        failed = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "FAILED"
        )
        assert failed is not None, "the failed build never surfaced as a FAILED wiring-status row"
        assert failed["retryable"] is True, "a driver-failure FAILED row must be retryable"

        # Clear the failure knob so the reattempt can succeed, then manual-retry.
        upd = await admin_client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )
        assert upd.status_code == 200, upd.text

        # Issue #817: a single retry call may answer in_progress if the background tick
        # holds the row's claim at that instant, so poll instead of asserting on one call.
        reconnected = await _poll_retry_l1(
            admin_client, reservation_id, "reconnected", failed_row_id=failed["id"]
        )

        # wiring-status must show the pair ACTIVE, whichever channel (manual retry or the
        # background tick) did the flip. The read-back is mandatory: a reported
        # "reconnected" means the compare-and-swap already ran, so it cannot stand in for
        # the row being there (a row that left FAILED without reaching ACTIVE).
        active = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "ACTIVE"
        )
        assert active is not None, (
            "the retried connection never read back ACTIVE "
            f"(the retry poll returned {reconnected!r}; None means it saw no convergence)"
        )
        remaining = [
            c
            for c in (await _wiring_status(admin_client, reservation_id))["connections"]
            if c["status"] == "FAILED"
        ]
        assert remaining == [], "no FAILED row should remain after a successful retry"
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_cancelled_disconnect_failure_direction_aware_retry(
    admin_client, l1_template, fresh_devices
):
    """Issue #369: a reservation cancelled while its switch fails disconnect_ports
    parks a FAILED row tagged intended RELEASED (not the old build-direction-only
    failure surface), and the direction-aware manual retry reattempts it as a
    disconnect, ending RELEASED.

    As of ADR 0009 phase 6 the terminal teardown is ledger-driven
    (reservation.cancelled -> _teardown_from_ledgers reads the ACTIVE
    l1_connection_assignments rows and drives disconnect_ports), and the observable
    contract is unchanged: a failed disconnect still lands a FAILED intended-RELEASED
    row, still surfaced and retryable, converging RELEASED on retry. As of ADR 0009
    phase 7 initial provisioning is fork-driven: the reservation books a WIRED parent
    topology, so activation stages the initial reconcile that connects the cross-connect
    and writes the ACTIVE l1_connection_assignments rows (record_l1_connect on the gated
    connect success), giving the ledger-driven teardown exactly those rows to release.
    The fail knob targets disconnect_ports only, so the activation connect still succeeds.
    """
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch_fd(
        admin_client,
        l1_template["id"],
        {"model": "test", "mock_fail_actions": "disconnect_ports"},
    )
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        # The knob targets disconnect_ports only, so activation's connect_ports
        # succeeds regardless. The wired parent topology makes activation stage the
        # initial wiring_changed reconcile (ADR 0009 phase 7), which connects the pair.
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"
        assert await _poll_run_count_at_least(admin_client, reservation_id, "connect_ports", 1)

        # Cancel: reservation.cancelled -> disconnect_ports on the switch, which
        # fails (the knob is armed).
        cancelled = await admin_client.delete(f"/reservations/{reservation_id}")
        assert cancelled.status_code == 204, cancelled.text

        failed = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "FAILED", timeout=20.0
        )
        assert failed is not None, "the failed teardown never surfaced a FAILED wiring-status row"
        assert failed["intended"] == "RELEASED", (
            "a failed disconnect must record intended RELEASED, not the build default"
        )
        assert failed["retryable"] is True

        # Clear the knob and manually retry: the row must be retried as a
        # disconnect (issue #369), not the old hard-coded reconnect.
        upd = await admin_client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )
        assert upd.status_code == 200, upd.text

        # Issue #817: a single retry call may answer in_progress if the background tick
        # holds the row's claim at that instant, so poll instead of asserting on one call.
        row_released = await _poll_retry_l1(
            admin_client, reservation_id, "released", failed_row_id=failed["id"]
        )

        # The read-back is mandatory, whichever channel (manual retry or the background
        # tick) did the flip: a reported "released" means the compare-and-swap already
        # ran, so it cannot stand in for the row reading back RELEASED.
        released = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "RELEASED"
        )
        assert released is not None, (
            "the retried connection never read back RELEASED "
            f"(the retry poll returned {row_released!r}; None means it saw no convergence)"
        )
        # RELEASED does not say the driver ran: the supersession guard settles a release
        # with no driver call. The shared apply records the run SUCCESS before it flips
        # the row, on either channel, and no disconnect could succeed while the knob was
        # armed (it was armed from the switch's creation), so this run is the cleared
        # retry's own.
        assert await _poll_run_count_at_least(
            admin_client, reservation_id, "disconnect_ports", 1
        ), "the connection read RELEASED but no disconnect_ports succeeded"
        remaining = [
            c
            for c in (await _wiring_status(admin_client, reservation_id))["connections"]
            if c["status"] == "FAILED"
        ]
        assert remaining == [], "no FAILED row should remain after a successful retry"
    finally:
        if reservation_id:
            # Already CANCELLED; a second cancel is a terminal-status no-op.
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


# Budget (issue #1754): a path that reaches step 2 takes at most about 78 s (setup 3 s,
# step 2 17.3 s, step 3 10.3 s, convergence 10 s, then step 4 20.6 s under the defect,
# 8 s when correct, or the 25 s teardown wait when calls were cut off, plus 12 s of
# checked deletes); a step 1 whose polls run out takes about 87 s (12, 30, and 30 s).
# pytest-timeout runs with its default signal method here (no timeout_method is
# configured): on expiry it raises out of the event loop, the test's own asyncio runner
# then cancels the test's task so the finally still runs, but no report is built.
@pytest.mark.timeout(90)
async def test_stale_wiring_writer_does_not_clobber_concurrent_winner(
    admin_client, l1_template, fresh_devices
):
    """Issue #412: concurrent wiring writers must converge on the winner's ACTIVE row.

    Scope honesty: the write-level race itself (record_l1_failed called with an
    ACTIVE row) is pinned DETERMINISTICALLY by the unit test
    test_failed_record_never_downgrades_active_row; forcing the exact clobber
    interleaving through the black-box API proved unreliable (the system has
    four concurrent wiring writers and the is_pair_active skip absorbs most
    orderings). What THIS test pins live is the convergence contract under real
    overlapping writers:

    1. A fast save with the fail knob armed parks the FAILED row and lets the
       apply complete (version stamped, nothing in flight).
    2. The knobs are re-armed as fail plus HERD_mock_sleep_ms, and retry-1 is
       fired WITHOUT awaiting it: its three in-line connect attempts each
       sleep, so it is a failing writer in flight for roughly fifteen seconds,
       holding the device context it fetched at start (knob armed).
    3. Mid-window the knobs are cleared and retry-2 runs to completion: fresh
       context, instant success, row ACTIVE (the winner).
    4. retry-1 finishes; whatever it records, the end state must be the
       winner's: row ACTIVE, no FAILED residue, attempts not inflated. The
       issue #412 guard is one of the mechanisms this contract rests on.

    Vacuity canary: retry-2 must land while SOME writer is genuinely mid-drive
    on connect_ports, proven through the execution run ledger (a non-terminal,
    i.e. not yet SUCCESS/FAILED, run row), not through `stale_writer.done()`.
    Issue #817: since the background retry tick can claim the same FAILED
    row's `claimed_until` stamp before retry-1's own HTTP call does, retry-1
    is not necessarily the writer that blocks: whichever channel wins the
    claim is the one that actually drives, and the loser answers
    "in_progress" immediately without ever touching the driver. `task.done()`
    on retry-1 alone would misread a tick-driven attempt as vacuity even
    though the race is genuinely being exercised (by the tick instead of
    retry-1). The run ledger check is channel-agnostic. Since issue #1754 it
    requires the login run step 2 proved armed to be still in flight when
    the winner's last call has answered: that writer has not yet reached its
    per-row claim decision, so it decides after the winner's write. Any other
    in-flight run (the same writer's connect_ports or its armed 4 s logout,
    or another writer's run) does not prove that, and the canary fails loudly
    instead of letting the test pass without exercising the race.

    Issue #1238: the tick can also fetch the switch BEFORE step 2's arming
    PUT. It then carries the unarmed, fast context: its login is instant, it
    claims the row and fails its three connect_ports attempts in under a
    second or so, and a retry-1 that lands inside that claim drives nothing
    and answers "in_progress" in milliseconds; nothing else drives the row
    until the next tick, about 60 s later. So step 2 does not fire retry-1
    just once. While no login run is in flight and the latest retry-1 call
    has answered "in_progress" for the FAILED row, it fires retry-1 again,
    unawaited, at most once per 0.25 s poll and only within 10 s of the
    first call; every call restarts the 6 s login watch, so step 2 gives up
    about 17 s after the first call at the latest. The first call after the
    tick's failure write clears the claim is the one that drives, with the
    armed context. Step 4 awaits every retry-1 call, and on an earlier
    failure the finally cancels and awaits any still pending. The login
    check stays the final word: the test still fails there if the claim
    outlasts the 10 s window, if retry-1 answers anything but "in_progress"
    without a login appearing (no re-fire is sent for that), or if no writer
    reaches its login for any other reason.

    Issue #1754: the same early tick can still be inside its fast login when
    step 2 first polls, and step 2 used to take ANY in-flight login for the
    armed writer; the winner then landed while the tick held the claim,
    answered "in_progress" without driving, and nothing drove the row inside
    the 10 s convergence poll. So step 2 takes a login only once the same run
    is still in flight on a poll sent at least 1 s after the poll that first
    saw it (an armed login sleeps 4 s; the tick's whole unarmed pass took
    0.77 s in that run) and otherwise keeps polling under the #1238 rule; and
    step 3 reads the winner's answer for the row and re-fires the winner while
    it answers "in_progress", the documented "try again" (WIRE-RETRY-11), for
    at most 10 s, never once wiring-status shows the row ACTIVE or the winner
    answered anything else. The two loops and their decisions live in
    `_stale_writer.py` (`watch_for_armed_login`, `run_winner`), unit-tested
    stack-free against scripted stacks. Every failure from step 2 on (an
    explicit check, or anything that raises) fails through one helper whose
    message starts with the failure and then gives a timeline of every step
    (loop clock), every retry-1 and winner answer, the row, and the switch's
    runs, oldest first; the report never raises, and a part it cannot read
    is named unreadable with the exception's class. The one exception is a
    pytest-timeout expiry (budget above the test), which prints no report.

    What catches the issue #412 defect (a stale writer's FAILED write over
    the winner's ACTIVE row): the step 4 check that no row is FAILED once
    every retry-1 call has returned, then the check that exactly one
    connect_ports run succeeded for the reservation. A winner re-fire cannot
    hide a clobber: it is sent only after an "in_progress" answer, which a
    call gives only when it drove nothing, and never after the row has been
    seen ACTIVE; and if a clobber fell between two reads and a re-fire drove
    the row ACTIVE again, that drive is a second successful connect_ports
    run, since a row is claimed and driven only while FAILED and no write
    this test causes, other than the defect itself, turns an ACTIVE row
    FAILED.

    Limits, older than issue #1754 and not fixed here: an overwrite by the
    background tick that lands after step 4's final read is not seen, since
    only the retry-1 calls are awaited; and on a failure before step 4 the
    finally cancels only the client side of the pending retry-1 calls. For the
    second, the finally now waits, at most 25 s, until the switch has no run
    in flight for the reservation before it cancels the reservation and
    deletes anything; past that budget teardown goes on, and the server-side
    drive may still be running.
    """
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch_fd(
        admin_client,
        l1_template["id"],
        {"model": "test", "mock_fail_actions": "connect_ports"},
    )
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    # Every retry-1 call step 2 fires (issue #1238), in firing order.
    stale_writers: list[asyncio.Task] = []
    # Issue #1754: every step on the loop clock, and the winner's answers, for the
    # failure messages from step 2 on.
    loop = asyncio.get_event_loop()
    timeline = Timeline()
    winner_answers: list[str] = []
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"

        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": _canvas_edge(dut_a["id"], dut_b["id"])},
        )
        assert saved.status_code == 200, saved.text
        saved_version = saved.json()["version_number"]

        # Step 1: the fast failing apply completes fully: FAILED row parked,
        # version stamped, no writer in flight.
        failed = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "FAILED", timeout=30.0
        )
        assert failed is not None, "the failed build never surfaced a FAILED row"
        stamped = await _poll_wiring_version(admin_client, reservation_id, saved_version)
        assert stamped, "the save-driven apply never stamped its version"

        # Issue #1754: from here on every failure goes through `fail`, so its message
        # starts with the failure and carries the report (`_stale_writer.stale_writer_report`,
        # which never raises); the `except` below routes anything else that raises.
        async def fail(reason: str) -> None:
            pytest.fail(
                await stale_writer_report(
                    reason,
                    admin_client,
                    reservation_id,
                    switch["id"],
                    failed["id"],
                    timeline,
                    stale_writers,
                    winner_answers,
                )
            )

        try:
            # Step 2: re-arm as a SLOW failing writer and launch retry-1 unawaited.
            upd = await admin_client.put(
                f"/inventory/devices/{switch['id']}",
                json={
                    "field_data": {
                        "model": "test",
                        "mock_fail_actions": "connect_ports",
                        "mock_sleep_ms": "4000",
                    }
                },
            )
            if upd.status_code != 200:
                await fail(f"the arming PUT answered {upd.status_code}: {upd.text}")
            timeline.mark(loop.time(), "arming PUT answered")
            _fire_stale_retry(admin_client, reservation_id, failed["id"], stale_writers, timeline)

            # Wait for a writer to actually be mid-drive before the knobs change
            # under it, WITHOUT waiting so long that it has already claimed the
            # connect_ports row: issue #817's claim is taken immediately before
            # the driver call inside the shared apply, and a batch is driven
            # sequentially behind a per-switch login, so the row is still
            # unclaimed while that login is in flight. Watch specifically for the
            # per-switch "login" run (issue #817: this may be retry-1's own call,
            # or the background tick if it wins the race to start first) going
            # non-terminal: that proves a writer is blocked in its login, while
            # leaving the connect_ports row's claim still open for the winner below
            # to take. Issue #1754: only a login still in flight 1 s after it was
            # first seen counts: an armed login (4 s) passes that, an unarmed one
            # (well under 1 s) does not.
            # Issue #1238: while retry-1 keeps answering "in_progress" (a tick
            # holding the claim with the unarmed context), the poll fires retry-1
            # again; see the helper's docstring for the bounds.
            in_flight = await _poll_login_refiring_stale_retry(
                admin_client, reservation_id, switch["id"], failed["id"], stale_writers, timeline
            )
            if in_flight is None:
                await fail(
                    "no writer (retry-1's own call or the background tick, issue #817) "
                    "was proven inside an armed per-switch login before the knobs "
                    "changed; the interleaving never got set up"
                )

            # Step 3: clear the knobs and run the winner to completion mid-window.
            upd = await admin_client.put(
                f"/inventory/devices/{switch['id']}",
                json={"field_data": {"model": "test"}},
            )
            if upd.status_code != 200:
                await fail(f"the clearing PUT answered {upd.status_code}: {upd.text}")
            timeline.mark(loop.time(), "clearing PUT answered")

            # Issue #1754: a winner that lands while another channel holds the row's
            # claim answers "in_progress" and drives nothing (WIRE-RETRY-11: try
            # again). Re-fire it on that answer only, for at most 10 s, and never
            # once the row reads ACTIVE; see `_stale_writer.run_winner`.
            async def row_status() -> str | None:
                row = await wiring_row(admin_client, reservation_id, failed["id"])
                return row.get("status") if row else None

            step, winner_resp = await run_winner(
                lambda: admin_client.post(f"/reservations/{reservation_id}/wiring/retry"),
                row_status,
                failed["id"],
                clock=loop.time,
                sleep=asyncio.sleep,
                timeline=timeline,
                answers=winner_answers,
            )
            if step == GIVE_UP:
                await fail(
                    f"the winner answered in_progress for {WINNER_REFIRE_WINDOW:.0f} s; "
                    "another channel held the row's claim throughout"
                )
            if winner_resp.status_code != 200:
                await fail(f"the winner's retry answered {winner_answers[-1]}")

            # Vacuity canary (issue #817-aware, see the docstring above): the login
            # run step 2 proved armed must STILL be in flight when the winner's last
            # call has answered. A writer still inside its login has not reached its
            # per-row claim decision, so it decides after the winner's write: that
            # is the race. Issue #1754: no other in-flight run proves it. The same
            # writer's connect_ports means it claimed the row first, and its logout
            # (armed, it sleeps 4 s too) follows a decision already made; either one
            # passed the old action-agnostic check without the race being run. A
            # manual retry drives inside its own call, so no run of the winner's is
            # still in flight here. `_stale_writer.canary_holds` is the rule.
            runs_now = await _in_flight_runs(admin_client, reservation_id, switch["id"])
            timeline.mark(
                loop.time(),
                "canary: in flight "
                + (", ".join(f"{run['action']} {run['id']}" for run in runs_now) or "nothing"),
            )
            if not canary_holds(in_flight["id"], runs_now):
                await fail(
                    f"the proven stale writer's login {in_flight['id']} ended before the "
                    "winner's last call answered; the interleaving collapsed and this "
                    "test is not exercising the race"
                )

            def record_poll(status: dict) -> None:
                for conn in status.get("connections", []):
                    if str(conn.get("id")) == str(failed["id"]):
                        timeline.mark(
                            loop.time(),
                            f"convergence poll: {conn.get('status')} "
                            f"attempts {conn.get('attempts')}",
                        )

            won = await _poll_wiring_conn(
                admin_client,
                reservation_id,
                lambda c: c["status"] == "ACTIVE",
                timeout=10.0,
                record=record_poll,
            )
            if won is None:
                await fail(
                    "the winning retry never flipped the row ACTIVE; the winner's last "
                    f"answer: {winner_answers[-1]} after {len(winner_answers)} call(s)"
                )
            attempts_after_win = won["attempts"]

            # Step 4: every retry-1 call completes; whatever each reports (a real
            # "still_failed" outcome if it won the claim, or an immediate
            # "in_progress" if the tick did, issue #817) is dropped in favor of
            # the winner's ACTIVE row below. All of them are awaited, so none is
            # left pending (issue #1238); `asyncio.wait` never raises a call's own
            # error, which is read from its answer text instead.
            await asyncio.wait(stale_writers)
            for number, task in enumerate(stale_writers, start=1):
                answer = task_answer_text(task, failed["id"])
                timeline.mark(loop.time(), f"step 4: retry-1 call {number} returned {answer}")
                if not answer.startswith("200 "):
                    await fail(f"retry-1 call {number} answered {answer}")

            final = await _wiring_status(admin_client, reservation_id)
            rows = final["connections"]
            if not (rows and all(c["status"] != "FAILED" for c in rows)):
                await fail(f"stale writer clobbered the winner's ACTIVE row (issue #412): {rows}")
            survivor = next((c for c in rows if c["status"] == "ACTIVE"), None)
            if survivor is None:
                await fail(f"no row is ACTIVE after every retry-1 call returned: {rows}")
            if survivor["attempts"] != attempts_after_win:
                await fail(
                    "stale writer inflated attempts on the ACTIVE row (issue #412): "
                    f"{attempts_after_win} when it converged, {survivor['attempts']} now"
                )
            # Issue #1754: the row was driven to ACTIVE exactly once. Every connect
            # before step 3 ran with the fail knob armed, and a row is claimed and
            # driven only while FAILED, so a second successful connect_ports means
            # the row went back to FAILED after converging and was driven again:
            # a clobber that a later drive covered up.
            connects = await _count_success_runs(admin_client, reservation_id, "connect_ports")
            if connects != 1:
                await fail(
                    f"expected exactly one successful connect_ports run, found {connects}; "
                    "a second one means the row left ACTIVE after converging and was "
                    "driven again (issue #412)"
                )
        except Exception as exc:
            # Anything else that raised from step 2 on (a read that failed, a body
            # that did not parse) still fails with the report. `pytest.fail` raises
            # a BaseException, so `fail`'s own exit is not caught here.
            await fail(f"step 2 to 4 raised {type(exc).__name__}: {exc}")
    finally:
        # Issue #1238: on a failure before step 4, no retry-1 call outlives the
        # test on the client side. Cancelling a finished task does nothing.
        cut_off = [task for task in stale_writers if not task.done()]
        for task in stale_writers:
            task.cancel()
        await asyncio.gather(*stale_writers, return_exceptions=True)
        if cut_off and reservation_id:
            # Issue #1754: a cancelled call stops only the client. Server-side the
            # armed retry keeps driving (4 s login, three 4 s connect attempts, a
            # 4 s logout), so wait until the switch has no run in flight for this
            # reservation, at most TEARDOWN_DRIVE_WAIT seconds, before the cancel
            # and the deletes; past that the teardown goes on regardless.
            await wait_until_no_run_in_flight(
                lambda: _in_flight_runs(admin_client, reservation_id, switch["id"]),
                clock=loop.time,
                sleep=asyncio.sleep,
            )
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _poll_wiring_version(client, reservation_id: str, version: int, timeout: float = 30.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await _wiring_status(client, reservation_id)
        if status.get("last_applied_fork_version") == version:
            return True
        await asyncio.sleep(0.5)
    return False


async def _book_ordering_anchor(
    client, switch_id: str, fresh_devices, ports: tuple[str, str], cleanup: dict
) -> None:
    """Book a later wired reservation on the same switch and wait for its
    activation connect_ports (issue #1147). The execution consumer handles the
    reservations stream one message at a time, in order, so once this later
    activation has been applied, every event published before it has been
    consumed: an absence read after this is a fact, not a hope. Everything it
    creates is appended to `cleanup` for the caller's finally block."""
    dut_c, dut_d = await fresh_devices(2)
    cleanup["connections"].append(await _connect(client, dut_c["id"], switch_id, ports[0]))
    cleanup["connections"].append(await _connect(client, dut_d["id"], switch_id, ports[1]))
    topology_id = await _create_topology(client, _canvas_edge(dut_c["id"], dut_d["id"]))
    cleanup["topologies"].append(topology_id)
    anchor = await _reserve(client, [dut_c["id"], dut_d["id"]], topology_id)
    cleanup["reservations"].append(anchor["id"])
    assert await _poll_run_count_at_least(client, anchor["id"], "connect_ports", 1), (
        "the ordering anchor reservation never connected; cannot prove the injected "
        "event was consumed"
    )


async def _release_anchor(client, cleanup: dict) -> None:
    for reservation_id in cleanup["reservations"]:
        await client.delete(f"/reservations/{reservation_id}")
    for topology_id in cleanup["topologies"]:
        await delete_topology_checked(client, topology_id)
    for conn in cleanup["connections"]:
        await client.delete(f"/cabling/connections/{conn['id']}")


async def test_fork_save_release_drives_disconnect(admin_client, l1_template, fresh_devices):
    """Emptying and saving the fork releases the ACTIVE cross-connect: the consumer
    reconciles the now-empty intended set and drives disconnect_ports on the switch."""
    switch = await _create_switch(admin_client, l1_template["id"])
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]

        # Activation drives the initial connect_ports.
        assert await _poll_run_count_at_least(admin_client, reservation_id, "connect_ports", 1), (
            "activation never connected the ports"
        )

        # Save an emptied fork canvas: cabling releases the wire and stages
        # reservation.wiring_changed; the consumer reconciles to an empty set.
        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": {"nodes": [], "edges": []}},
        )
        assert saved.status_code == 200, saved.text

        # The reconcile drives a disconnect_ports on the switch for the freed pair.
        disconnects = await _poll_run_count_at_least(
            admin_client, reservation_id, "disconnect_ports", 1
        )
        assert disconnects >= 1, "wiring_changed reconcile did not disconnect the released pair"
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


@pytest.mark.timeout(90)
async def test_wiring_changed_for_completed_reservation_does_not_reconnect(
    admin_client, l1_template, fresh_devices
):
    """After the reservation completes, an injected wiring_changed asking to rebuild
    the pair does not reconnect it.

    What this proves live (issue #1147): a wiring_changed for an ended reservation is
    dropped before any driver call. Two guards stand in the way, in this order: the
    corroboration gate (_verify_reservation_event requires ACTIVE for wiring_changed,
    so a COMPLETED row is acked as nats_event_unverified without running the handler)
    and, behind it, the frozen guard in handle_wiring_changed (ADR 0007 Decision 7).
    Live, the gate always answers first, so the frozen guard alone is pinned at unit
    level by test_nats_consumer_wiring_changed.py
    (test_frozen_reservation_is_noop_zero_driver_calls).

    The absence is read after an ordering anchor (a later wired reservation on the same
    switch), never after a sleep.
    """
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch(admin_client, l1_template["id"])
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    anchor = {"reservations": [], "topologies": [], "connections": []}
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]

        assert await _poll_run_count_at_least(admin_client, reservation_id, "connect_ports", 1)

        # Complete the reservation: teardown disconnects and freezes the wiring state.
        released = await admin_client.put(f"/reservations/{reservation_id}/release")
        assert released.status_code == 200, released.text
        assert released.json()["status"] == "COMPLETED", released.json()
        assert await _poll_run_count_at_least(admin_client, reservation_id, "disconnect_ports", 1)

        connect_before = await _count_success_runs(admin_client, reservation_id, "connect_ports")

        # Inject a wiring_changed asking to rebuild the pair.
        payload = {
            "event": "reservation.wiring_changed",
            "reservation_id": reservation_id,
            "fork_version": 99,
            "released": [],
            "built": [
                {
                    "device_a_id": dut_a["id"],
                    "port_a": "eth0",
                    "device_b_id": switch["id"],
                    "port_b": "p1",
                    "layer": "L1",
                    "physical_connection_id": None,
                },
                {
                    "device_a_id": switch["id"],
                    "port_a": "p2",
                    "device_b_id": dut_b["id"],
                    "port_b": "eth0",
                    "layer": "L1",
                    "physical_connection_id": None,
                },
            ],
            "event_id": str(uuid.uuid4()),
        }
        await publish_raw(_WIRING_CHANGED_SUBJECT, json.dumps(payload).encode())

        await _book_ordering_anchor(admin_client, switch["id"], fresh_devices, ("p3", "p4"), anchor)

        connect_after = await _count_success_runs(admin_client, reservation_id, "connect_ports")
        assert connect_after == connect_before, "an ended reservation must not reconnect"
        status = await _wiring_status(admin_client, reservation_id)
        assert [c for c in status["connections"] if c["status"] == "ACTIVE"] == [], status
    finally:
        await _release_anchor(admin_client, anchor)
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


@pytest.mark.timeout(90)
async def test_wiring_changed_stale_replay_no_double_apply(
    admin_client, l1_template, fresh_devices
):
    """A stale wiring_changed (fork_version at or below last-applied) is a no-op: the
    last-applied guard skips it before any reconcile (ADR 0007 Decision 4).

    On a converged reservation the guard is unobservable, because a full reconcile of
    an intended set that already matches the ledger drives nothing either (and
    last_applied_fork_version never lowers, so reading it proves nothing). So the
    replay is delivered while the ledger and the intended set DISAGREE (issue #1147):
    after activation is applied, this reservation's L1 ledger rows are deleted
    directly in Postgres, leaving cabling's intended pair with no ledger row. A
    delta-less replay at the applied version must still be skipped; without the guard
    it would full-reconcile and drive a second connect_ports to rebuild the pair. No
    FAILED row is involved, so the background wiring retry tick has nothing to drive.
    The absence is read after an ordering anchor, never after a sleep. Unit pin:
    test_nats_consumer_wiring_changed.py (test_replay_after_success_is_noop).
    """
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch(admin_client, l1_template["id"])
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    anchor = {"reservations": [], "topologies": [], "connections": []}
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]

        assert await _poll_run_count_at_least(admin_client, reservation_id, "connect_ports", 1)
        applied_version = await _fork_version(admin_client, reservation_id)
        assert await _poll_wiring_version(admin_client, reservation_id, applied_version), (
            "execution never stamped the activation's fork version"
        )
        assert await _count_success_runs(admin_client, reservation_id, "connect_ports") == 1

        # Make the ledger disagree with the intended set: the pair stays intended in
        # cabling's fork, but execution's ledger no longer records it.
        deleted = _psql(
            "DELETE FROM execution.l1_connection_assignments "
            f"WHERE reservation_id = '{reservation_id}'"
        )
        assert deleted.returncode == 0 and "DELETE 1" in deleted.stdout, (
            deleted.stdout,
            deleted.stderr,
        )

        # Replay at the applied version, delta-less so that, past the guard, the
        # handler would take the full-reconcile path against the intended set.
        payload = {
            "event": "reservation.wiring_changed",
            "reservation_id": reservation_id,
            "fork_version": applied_version,
            "released": None,
            "built": None,
            "event_id": str(uuid.uuid4()),
        }
        await publish_raw(_WIRING_CHANGED_SUBJECT, json.dumps(payload).encode())

        await _book_ordering_anchor(admin_client, switch["id"], fresh_devices, ("p3", "p4"), anchor)

        connect_after = await _count_success_runs(admin_client, reservation_id, "connect_ports")
        assert connect_after == 1, "the stale replay must not rebuild the pair"
        status = await _wiring_status(admin_client, reservation_id)
        assert [c for c in status["connections"] if c["layer"] == "l1"] == [], (
            f"the stale replay must leave the ledger untouched: {status}"
        )
        assert status["last_applied_fork_version"] == applied_version, status
    finally:
        await _release_anchor(admin_client, anchor)
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_delta_less_heal_converges_after_initial_staging_failure(
    admin_client, l1_template, fresh_devices
):
    """Issue #573: force the activation-time wiring_changed staging to fail via
    reservations' fault-injection seam, then poll until the sweep's delta-less heal
    stages the reconcile and execution converges the intended L1 cross-connect to
    ACTIVE, then prove the seam actually fired by reading the wiring_changed events
    JetStream recorded for this reservation (vacuity guard).

    The reservation's purpose carries __herd_fault_stage_wiring__, so with
    HERD_FAULT_INJECTION set (dev/test compose override) reservations'
    _create_reservation_fork_best_effort raises before staging. The router's
    existing except-and-log path swallows it (ADR 0009 phase 7): the reservation
    still lands ACTIVE, the fork is created cabling-side (fork creation happens
    before the staging call and is unaffected by the seam), but the
    fork_wiring_ledger is never advanced and execution never sees a reconcile
    event. Only the expiration sweep's _heal_wiring_staging (5s interval here)
    notices cabling's fork version has outrun the ledger and stages the
    delta-less (released/built both None) heal that execution full-reconciles.

    The vacuity guard used to sleep 1.0s and assert execution's wiring status showed
    no ACTIVE rows and no last_applied_fork_version, reasoning that gave the
    (unfired) activation staging every chance to have landed before the check. That
    reasoning broke with issue #682: the expiration sweep also runs on a 5s interval,
    so the sleep window (or the time spent polling for activation before it) could
    itself contain a sweep tick. Once the outbox relay started delivering in
    milliseconds instead of after the old ~5s tick, a sweep tick landing inside the
    guard's window converged the heal before the assertion ran, and CI run
    33924512021 failed with "the initial wiring_changed staging was NOT actually
    blocked by the fault seam" even though the seam DID fire correctly; the guard was
    racing a periodic background process, not observing a fact about the seam.
    Any assertion timed to run "before the heal" has the same flaw for as long as a
    sweep runs on a fixed interval, so the fix does not tighten the sleep: it removes
    the before/after ordering dependency entirely. Instead, after convergence (once
    the outcome is already final), read every reservation.wiring_changed event
    JetStream actually recorded for this reservation. If the seam had NOT fired, the
    activation-time staging would have produced one event carrying the built wires
    directly; because the seam DID fire, the only event on the stream is the sweep's
    delta-less heal (released and built both None). That is a fact about what was
    published, not about what has happened by a given moment, so it holds regardless
    of how many sweep ticks ran, or how fast the outbox relay delivers.
    """
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    switch = await _create_switch(admin_client, l1_template["id"])
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))

        suffix = uuid.uuid4().hex[:8]
        purpose = f"int-heal-{_FAULT_STAGE_WIRING_SENTINEL}-{suffix}"
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id, purpose)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"

        fork_version = await _fork_version(admin_client, reservation_id)
        assert fork_version >= 1, "fork was never created"

        # Poll until the 5s sweep's _heal_wiring_staging notices the ledger is
        # behind cabling's fork version, stages the delta-less heal event, and
        # execution's consumer full-reconciles: the L1 cross-connect converges to
        # ACTIVE with last_applied_fork_version catching up to the fork.
        active = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "ACTIVE", timeout=25.0
        )
        assert active is not None, "the delta-less heal never converged the wiring to ACTIVE"

        # The ACTIVE L1 row and the last_applied_fork_version stamp are two
        # separate commits in handle_wiring_changed: _apply_wiring_pairs commits
        # the L1 row first, then the L2/L3 passes run, then stamp_last_applied
        # commits last (stamp-after-apply is load-bearing for crash safety). A
        # single unpolled read can land in that window and see the ACTIVE row
        # with last_applied_fork_version still None, which is what happened in
        # nightly run 33755501217 (2026-09-03): the ACTIVE row landed at
        # 12:40:38.003, the ACTIVE poll above read it at 12:40:38.014, but the
        # stamp did not commit until 12:40:38.034, 31 ms later. Poll the ledger
        # stamp independently rather than reading it once.
        version_caught_up = await _poll_wiring_version(
            admin_client, reservation_id, fork_version, timeout=10.0
        )
        assert version_caught_up, (
            "execution's ledger did not catch up to the fork version within the timeout: "
            f"{await _wiring_status(admin_client, reservation_id)}"
        )

        post_heal_status = await _wiring_status(admin_client, reservation_id)
        active_rows = [c for c in post_heal_status["connections"] if c["status"] == "ACTIVE"]
        assert len(active_rows) == 1, (
            f"expected exactly one converged L1 cross-connect, got: {active_rows}"
        )

        # --- Vacuity guard (deterministic) ------------------------------------
        # Now that the outcome is final, prove the fault seam actually fired by
        # reading what reservations published, rather than by timing an
        # assertion to land before some background process ran (see the
        # docstring for why the old sleep-then-assert-absence version raced the
        # 5s expiration sweep and broke under #682). If the seam had NOT fired,
        # the activation-time staging would have gone through cleanly and put a
        # SECOND event on the stream carrying the built wires directly; the
        # sweep's heal would then be a redundant no-op delta-less event on top
        # of it. Since the seam DID fire, the stream must carry exactly the
        # sweep's one delta-less heal.
        wiring_events = await fetch_events_for_reservation(reservation_id, _WIRING_CHANGED_SUBJECT)
        assert len(wiring_events) == 1, (
            "expected exactly one reservation.wiring_changed event for this "
            "reservation (the sweep's delta-less heal); an unblocked "
            "activation-time staging would have published a second event "
            f"carrying the built wires directly: {wiring_events}"
        )
        heal_event = wiring_events[0]
        assert heal_event.get("released") is None and heal_event.get("built") is None, (
            "the recorded wiring_changed event was not delta-less: the "
            "activation-time staging was NOT actually blocked by the fault seam "
            f"(it published built wires directly instead of the sweep healing "
            f"with released/built both None): {heal_event}"
        )
        # --- end vacuity guard -------------------------------------------------
    finally:
        # Restore baseline: cancel the reservation and confirm the terminal
        # transition landed.
        if reservation_id:
            cancelled = await admin_client.delete(f"/reservations/{reservation_id}")
            assert cancelled.status_code in (204, 404), cancelled.text
            final = await admin_client.get(f"/reservations/{reservation_id}")
            if final.status_code == 200:
                assert final.json()["status"] in ("CANCELLED", "COMPLETED", "FAILED")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_heal_seam_purpose_sentinel_does_not_affect_unrelated_reservation(
    admin_client, l1_template, fresh_devices
):
    """Negative control alongside the fault-seam test above: a reservation with NO
    sentinel in its purpose wires on normal activation without waiting for the
    sweep heal, pinning that the seam's exact-substring gate does not misfire
    on an unrelated reservation sharing the stack during the same run. The seam
    being inert with HERD_FAULT_INJECTION unset entirely is covered by the
    reservations unit suite (test_reservation_service_unit.py), which
    monkeypatches the env var directly; this stack has the var set stack-wide.
    """
    switch = await _create_switch(admin_client, l1_template["id"])
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))

        reservation = await _reserve(
            admin_client,
            [dut_a["id"], dut_b["id"]],
            topology_id,
            f"int-heal-control-{uuid.uuid4().hex[:8]}",
        )
        reservation_id = reservation["id"]
        # The container clock right after the create returned (the time anchor below).
        clock = _psql("SELECT now()", tuples_only=True)
        assert clock.returncode == 0 and clock.stdout.strip(), clock.stderr
        created_by = clock.stdout.strip()
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"

        active = await _poll_wiring_conn(
            admin_client, reservation_id, lambda c: c["status"] == "ACTIVE", timeout=15.0
        )
        assert active is not None, (
            "a reservation with no fault sentinel must wire on normal activation, "
            "without waiting for the sweep heal"
        )

        # ACTIVE alone cannot tell activation staging from the 5 s sweep heal, which
        # would also converge a blocked staging inside the window (issue #1147), and
        # the stream cannot either: activation stages its wiring_changed delta-less,
        # exactly as a heal does. Time can: the initial staging runs inside the
        # create request, so its outbox row was written no later than the container
        # clock read right after the POST returned, while a heal only stages on a
        # later sweep tick (EXPIRATION_INTERVAL_SECONDS=5 on this stack).
        first_staged = _psql(
            "SELECT min(created_at) <= "
            f"'{created_by}'::timestamptz FROM reservations.outbox "
            f"WHERE subject = '{_WIRING_CHANGED_SUBJECT}' "
            f"AND payload->>'reservation_id' = '{reservation_id}'",
            tuples_only=True,
        )
        assert first_staged.returncode == 0, first_staged.stderr
        assert first_staged.stdout.strip() == "t", (
            "the first wiring_changed outbox row for an unrelated reservation was written "
            f"after its create returned (at {created_by}): the fault seam misfired and a "
            f"sweep heal staged it ({first_staged.stdout.strip()!r})"
        )
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


def _canvas_edges(edges: list[tuple[str, str]]) -> dict:
    """A committed canvas wiring each (a_id, b_id) pair (React Flow shape)."""
    node_ids: dict[str, str] = {}
    nodes = []
    for a_id, b_id in edges:
        for device_id in (a_id, b_id):
            if device_id not in node_ids:
                node_ids[device_id] = f"n{len(node_ids)}"
                nodes.append({"id": node_ids[device_id], "data": {"device": {"id": device_id}}})
    return {
        "nodes": nodes,
        "edges": [
            {
                "id": f"e{i}",
                "source": node_ids[a_id],
                "target": node_ids[b_id],
                "data": {"layer": "L1", "isProposal": False},
            }
            for i, (a_id, b_id) in enumerate(edges, start=1)
        ],
    }


async def _switch_runs(client, reservation_id: str, switch_id: str, action: str) -> list[dict]:
    resp = await client.get(
        "/execution/runs", params={"reservation_id": reservation_id, "limit": 200}
    )
    resp.raise_for_status()
    return [
        r
        for r in resp.json().get("items", [])
        if r["action"] == action and str(r["device_id"]) == switch_id
    ]


async def _settled_switch_runs(
    client,
    reservation_id: str,
    switch_id: str,
    action: str,
    *,
    settle: float = 5.0,
    timeout: float = 60.0,
) -> list[dict]:
    """Every run of `action` on one switch for the reservation, once there is at least
    one, none is PENDING or RUNNING, and the same set of run ids reads again `settle`
    seconds later. Returns the last read (possibly empty on timeout; callers assert)."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    runs: list[dict] = []
    while loop.time() < deadline:
        runs = await _switch_runs(client, reservation_id, switch_id, action)
        if runs and all(r["status"] not in ("PENDING", "RUNNING") for r in runs):
            await asyncio.sleep(settle)
            again = await _switch_runs(client, reservation_id, switch_id, action)
            if {r["id"] for r in again} == {r["id"] for r in runs} and all(
                r["status"] not in ("PENDING", "RUNNING") for r in again
            ):
                return again
            continue
        await asyncio.sleep(0.5)
    return runs


@pytest.mark.timeout(300)
async def test_a_removed_failed_build_on_a_two_switch_reservation_is_disconnected_once(
    admin_client, l1_template, fresh_devices
):
    """Issue #1823, WIRE-STALE-1 end to end. A reservation wires two pairs through two
    switches; the build on the broken switch fails (`mock_fail_actions=connect_ports`)
    and lands a FAILED row, while the healthy switch's pair is ACTIVE. Manual retries
    then push that row past the tick's attempts cap, so the background tick never
    selects it (the cap is the seam `_wiring_retry.retire_failed_rows_from_the_tick`
    gives the teardown tests). A fork save removes the broken switch's wire; that save
    is applied as a carried delta, whose release gate does not admit a FAILED build, so
    nothing is disconnected yet (checked once the save's version is applied). A
    delta-less wiring_changed at the next version (the stale-replay test's seam) then
    makes execution full-reconcile against the fork, which settles the stale build:
    the reconcile parks it at its own step on its switch (after the healthy switch, or
    before it) and disconnects it. So the broken switch sees exactly one
    disconnect_ports run, a SUCCESS (the stateless mock acknowledges a disconnect of a
    pair it never connected), once the runs stop changing; the row leaves FAILED; and
    the healthy switch's pair is not disconnected.

    What this cannot show: the tick racing the reconcile's removal (the double drive
    #1823 fixed). With the row past the cap the tick is kept off it on purpose, and the
    reconcile's drive takes milliseconds on the mock; the race is staged directly by
    `test_a_retry_inside_the_reconciles_removal_of_a_stale_row_drives_nothing` in
    services/execution/tests/test_wiring_retry_claim_race_live_pg.py."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(f"NATS not reachable from host: {nats_err}")

    sw_ok = await _create_switch(admin_client, l1_template["id"])
    sw_broken = await _create_switch_fd(
        admin_client,
        l1_template["id"],
        {"model": "test", "mock_fail_actions": "connect_ports"},
    )
    dut_a, dut_b, dut_c, dut_d = await fresh_devices(4)
    connections = []
    reservation_id = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], sw_ok["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], sw_ok["id"], "p2"))
        connections.append(await _connect(admin_client, dut_c["id"], sw_broken["id"], "p1"))
        connections.append(await _connect(admin_client, dut_d["id"], sw_broken["id"], "p2"))
        # Activate against an empty canvas, then save both wires: the broken switch's
        # connect fails on the save-driven build.
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        device_ids = [dut_a["id"], dut_b["id"], dut_c["id"], dut_d["id"]]
        reservation = await _reserve(admin_client, device_ids, topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"

        both = _canvas_edges([(dut_a["id"], dut_b["id"]), (dut_c["id"], dut_d["id"])])
        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save", json={"canvas_data": both}
        )
        assert saved.status_code == 200, saved.text
        failed = await _poll_wiring_conn(
            admin_client,
            reservation_id,
            lambda c: c["status"] == "FAILED" and str(c.get("switch_device_id")) == sw_broken["id"],
            timeout=60.0,
        )
        assert failed is not None, "the broken switch's build never surfaced FAILED"
        assert await _poll_wiring_conn(
            admin_client,
            reservation_id,
            lambda c: c["status"] == "ACTIVE" and str(c.get("switch_device_id")) == sw_ok["id"],
            timeout=60.0,
        ), "the healthy switch's pair never read back ACTIVE"

        # Keep the background tick off the failed build for the rest of the test.
        retired = await retire_failed_rows_from_the_tick(admin_client, reservation_id)
        assert retired is not None, "the failed build never reached the tick's cap"

        # Remove the broken switch's wire; keep the healthy one. The save's carried
        # delta drives nothing for the FAILED build.
        only_ok = _canvas_edges([(dut_a["id"], dut_b["id"])])
        saved = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save", json={"canvas_data": only_ok}
        )
        assert saved.status_code == 200, saved.text
        save_version = await _fork_version(admin_client, reservation_id)
        assert await _poll_wiring_version(
            admin_client, reservation_id, save_version, timeout=60.0
        ), "execution never applied the removing save"
        assert (
            await _switch_runs(admin_client, reservation_id, sw_broken["id"], "disconnect_ports")
            == []
        ), "the carried delta must leave the failed build to the full reconcile"

        # A delta-less event at the next version: execution full-reconciles.
        payload = {
            "event": "reservation.wiring_changed",
            "reservation_id": reservation_id,
            "fork_version": save_version + 1,
            "released": None,
            "built": None,
            "event_id": str(uuid.uuid4()),
        }
        await publish_raw(_WIRING_CHANGED_SUBJECT, json.dumps(payload).encode())

        disconnects = await _settled_switch_runs(
            admin_client, reservation_id, sw_broken["id"], "disconnect_ports", timeout=60.0
        )
        assert len(disconnects) == 1, (
            "the removed failed build must be disconnected exactly once (a second run "
            f"means two passes drove the same removal): {disconnects}"
        )
        assert disconnects[0]["status"] == "SUCCESS", disconnects
        assert await _poll_wiring_version(
            admin_client, reservation_id, save_version + 1, timeout=60.0
        ), "execution never applied the delta-less event"
        status = await _wiring_status(admin_client, reservation_id)
        assert not [
            c
            for c in status["connections"]
            if c["status"] == "FAILED" and str(c.get("switch_device_id")) == sw_broken["id"]
        ], f"the settled build must leave FAILED: {status}"
        assert (
            await _switch_runs(admin_client, reservation_id, sw_ok["id"], "disconnect_ports") == []
        )
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_ok["id"])
        await delete_device_checked(admin_client, sw_broken["id"])
