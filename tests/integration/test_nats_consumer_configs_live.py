"""Live-NATS proof for issue #895: every durable consumer HERD declares reports its
real ack_wait and no backoff on the server. Since issue #944 the ack_wait is per
service: integration's durables carry the dev/test pin from
docker-compose.override.yml (4s); execution's, notifications', and reservations'
keep 30.

Connects directly to NATS_URL_HOST (mirroring test_dlq_and_idempotency.py and
_nats_helpers.py) and reads `consumer_info` for each durable in `_DURABLES`: execution's
on HERD_RESERVATIONS, notifications' and integration's two each on HERD_RESERVATIONS
and HERD_HEALTH, and reservations' two activity durables on HERD_EXECUTION and
HERD_INVENTORY (issues #1944, #1945, #1997). `tests/unit/test_live_durable_list.py`
holds `_DURABLES` to the durables the services declare and `_EXPECTED_ACK_WAIT` to
the test stack's compose files, so a durable added in code and not here fails there.
This is a read-only proof against whatever consumers are already running against
those streams; it creates nothing and deletes nothing.

Expected to FAIL against a stack still running the pre-#895 code (a durable
provisioned under the old `ConsumerConfig(backoff=[1, 5, 15, 60, 120])` has
`ack_wait=1.0` because JetStream substitutes `backoff[0]`, and `backoff` is
still populated) until every consuming service has been rebuilt/restarted on the
fixed code AND its durables have gone through the create-or-update path
(`herd_common.jetstream.ensure_consumer`) at least once since. This is by design:
the durable-config upgrade path is proven separately, live, against a throwaway
stream (see the issue's PR description / commit messages), not by mutating the
shared durables from a test.
"""

import os

import nats
import pytest

pytestmark = pytest.mark.asyncio

NATS_URL_HOST = os.getenv("NATS_URL_HOST", "nats://localhost:4222")

# Server-side ack_wait per service on the dev/test stack. Integration is pinned
# short by docker-compose.override.yml (NATS_ACK_WAIT_SECONDS) for
# test_webhook_slow_receiver_live.py; the others run the production 30.
_EXPECTED_ACK_WAIT = {"execution": 30, "notifications": 30, "integration": 4, "reservations": 30}

# (stream, service, durable name); see each service's
# app/services/nats_consumer.py, and reservations' app/services/activity_consumer.py.
# Execution has no HERD_HEALTH durable (it only produces to that stream, via the
# health scheduler).
_DURABLES = [
    ("HERD_RESERVATIONS", "execution", "execution-consumer"),
    ("HERD_RESERVATIONS", "notifications", "notifications-consumer"),
    ("HERD_RESERVATIONS", "integration", "integration-webhooks-consumer"),
    ("HERD_HEALTH", "notifications", "notifications-health-consumer"),
    ("HERD_HEALTH", "integration", "integration-webhooks-health-consumer"),
    ("HERD_EXECUTION", "reservations", "reservations-execution-activity"),
    ("HERD_INVENTORY", "reservations", "reservations-inventory-activity"),
]


async def _probe_nats() -> str | None:
    try:
        nc = await nats.connect(NATS_URL_HOST, connect_timeout=5)
        await nc.close()
        return None
    except Exception as exc:  # noqa: BLE001 - host may not reach NATS in some envs
        return str(exc)


async def test_consumers_have_real_ack_wait_and_no_backoff():
    """Every durable in `_DURABLES` reports its service's expected ack_wait and an
    empty/None backoff (issues #895, #944, #1997)."""
    nats_error = await _probe_nats()
    if nats_error is not None:
        pytest.skip(f"NATS unreachable from test host: {nats_error}")

    nc = await nats.connect(NATS_URL_HOST, connect_timeout=5)
    try:
        js = nc.jetstream()
        failures = []
        for stream, service, durable in _DURABLES:
            try:
                info = await js.consumer_info(stream, durable)
            except nats.js.errors.NotFoundError:
                failures.append(f"{service}'s durable {durable!r} does not exist on {stream}")
                continue
            expected = _EXPECTED_ACK_WAIT[service]
            if info.config.ack_wait != expected:
                failures.append(
                    f"{service}'s durable {durable!r} on {stream}: "
                    f"ack_wait={info.config.ack_wait!r}, expected {expected} (issue #895: a "
                    "lingering `backoff` would report 1.0 here, since JetStream "
                    "substitutes backoff[0] for ack_wait)"
                )
            if info.config.backoff:
                failures.append(
                    f"{service}'s durable {durable!r} on {stream}: "
                    f"backoff={info.config.backoff!r}, expected empty/None"
                )
        assert not failures, "\n".join(failures)
    finally:
        await nc.close()
