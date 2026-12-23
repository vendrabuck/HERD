"""UpstreamReader, open_reader, and the test stub every execution test reads through
(issue #1341 step 1b).

The reader's memoization and error memory are pinned in test_nats_consumer.py
(test_fetch_context_*, test_release_pass_reads_*), over patched fetchers. This file pins
what step 1b added: the read_* seam (each call one request through the fetcher of
app.services.wiring.upstream, nothing remembered), fresh(), open_reader, the entry
points' one reader per pass, and the stub's own contract, so a test that hands the stub
to the code under test cannot pass for a reason the stub invented.
"""

import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services import wiring_retry_service
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON
from app.services.wiring.upstream import (
    ForkIntent,
    PermanentEventError,
    TransientUpstreamError,
    UpstreamReader,
    open_reader,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, UnstubbedRead, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


# Every read_* method and the fetcher of app.services.wiring.upstream it calls.
READS = [
    ("read_device", "_fetch_device"),
    ("read_template", "_fetch_template"),
    ("read_latest_config", "_fetch_latest_config"),
    ("read_hypervisor", "_fetch_hypervisor"),
    ("read_secret_value", "_fetch_secret_value"),
    ("read_fork_intent", "_fetch_fork_intended_wires"),
]


# --- UpstreamReader -----------------------------------------------------------------


@pytest.mark.parametrize(("method", "fetcher"), READS)
async def test_read_methods_request_every_time_through_the_module_fetcher(method, fetcher):
    """Each read_* call is one call of its fetcher with the key and the reader's own
    client, returning the fetcher's answer; a second call of the same key requests
    again (nothing is remembered), and an error propagates as raised."""
    client = object()
    answers = [{"n": 1}, {"n": 2}, TransientUpstreamError("upstream 503")]
    fetch = AsyncMock(side_effect=answers)
    with patch(f"app.services.wiring.upstream.{fetcher}", new=fetch):
        reader = UpstreamReader(client)
        assert await getattr(reader, method)("k") == {"n": 1}
        assert await getattr(reader, method)("k") == {"n": 2}
        with pytest.raises(TransientUpstreamError, match="upstream 503"):
            await getattr(reader, method)("k")
    assert [c.args for c in fetch.await_args_list] == [("k", client)] * 3


@pytest.mark.parametrize(
    ("getter", "seam"),
    [
        ("get_device", "read_device"),
        ("get_template", "read_template"),
        ("get_latest_config", "read_latest_config"),
    ],
)
async def test_get_methods_memoize_over_the_read_seam(getter, seam):
    """get_device, get_template, and get_latest_config read through read_device,
    read_template, and read_latest_config, once per key while the read answers (None
    included), so a stand-in for the seam is reached and its answers are cached."""
    seen: list[str] = []

    class _Reader(UpstreamReader):
        pass

    async def _read(self, key):
        seen.append(key)
        return None if key == "gone" else {"id": key}

    setattr(_Reader, seam, _read)
    reader = _Reader(None)
    assert await getattr(reader, getter)("a") == {"id": "a"}
    assert await getattr(reader, getter)("a") == {"id": "a"}
    assert await getattr(reader, getter)("gone") is None
    assert await getattr(reader, getter)("gone") is None
    assert seen == ["a", "gone"]


async def test_fresh_reader_shares_the_client_and_starts_with_empty_caches():
    """fresh() is a reader of the same class over the same client whose caches are
    empty, and filling either reader's cache leaves the other's alone."""
    client = object()
    fetch = AsyncMock(side_effect=lambda key, c: {"id": key})
    with patch("app.services.wiring.upstream._fetch_device", new=fetch):
        first = UpstreamReader(client)
        await first.get_device("a")
        second = first.fresh()
        assert type(second) is UpstreamReader
        assert second is not first
        assert second.client is client
        await second.get_device("a")
        await second.get_device("b")
        await first.get_device("b")
    assert [c.args[0] for c in fetch.await_args_list] == ["a", "a", "b", "b"]


# --- open_reader ----------------------------------------------------------------------


class _Clients:
    """Stands in for httpx.AsyncClient: records each client opened and whether its
    async context exited."""

    def __init__(self):
        self.opened: list[_Clients.Client] = []

    class Client:
        closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True
            return False

    def __call__(self, *args, **kwargs):
        client = self.Client()
        self.opened.append(client)
        return client


async def test_open_reader_without_a_reader_opens_and_closes_one_client():
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        async with open_reader() as reader:
            assert type(reader) is UpstreamReader
            assert len(clients.opened) == 1
            assert reader.client is clients.opened[0]
            assert not reader.client.closed
    assert clients.opened[0].closed


async def test_open_reader_closes_its_client_when_the_block_raises():
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        with pytest.raises(PermanentEventError):
            async with open_reader(None):
                raise PermanentEventError("boom")
    assert [c.closed for c in clients.opened] == [True]


async def test_open_reader_with_a_reader_yields_a_fresh_copy_and_closes_nothing():
    clients = _Clients()
    given = StubUpstreamReader(devices=always({"id": "d"}), client=object())
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        async with open_reader(given) as reader:
            assert type(reader) is StubUpstreamReader
            assert reader is not given
            assert reader.client is given.client
            await reader.get_device("d")
        async with open_reader(given) as again:
            await again.get_device("d")
    assert clients.opened == [], "no client is opened for a supplied reader"
    assert given.reads_of("device") == ["d", "d"], "each copy reads on its own"


# --- the entry points open one reader per layer's pass (WIRE-ORDER-12) ---------------


def _spy_passes(monkeypatch):
    """Replace the three reattempt passes with spies recording the reader each gets."""
    seen: list[tuple[str, object]] = []

    def _spy(layer):
        async def _pass(rows, get_db_session, claims=None, upstream_skips=None, *, ctx):
            seen.append((layer, ctx))
            return []

        return _pass

    for layer, name in (
        ("l1", "_reattempt_rows"),
        ("l2", "_reattempt_l2_rows"),
        ("l3", "_reattempt_l3_rows"),
    ):
        monkeypatch.setattr(wiring_retry_service, name, _spy(layer))
    return seen


async def _seed_l1_and_l3(*, intended="ACTIVE", last_error="driver timeout", frozen=False):
    """One FAILED L1 row and one FAILED L3 pin of a new reservation, and no L2 row, so
    the L2 pass has nothing to drive."""
    reservation_id = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=reservation_id,
                switch_device_id=uuid.uuid4(),
                port_a="0/0/1",
                port_b="0/0/2",
                status="FAILED",
                intended=intended,
                attempts=1,
                last_error=last_error,
            )
        )
        s.add(
            RouteAssignment(
                reservation_id=reservation_id,
                device_id=uuid.uuid4(),
                routes=[],
                status="FAILED",
                intended=intended,
                attempts=1,
                last_error=last_error,
            )
        )
        if frozen:
            s.add(ReservationWiringState(reservation_id=reservation_id, frozen=True))
        await s.commit()
    return reservation_id


async def test_manual_retry_given_a_reader_gives_each_pass_its_own_copy(monkeypatch):
    """Each layer with rows runs on its own fresh() copy of the supplied reader (same
    client, same record of reads, its own caches); a layer with none opens no reader."""
    seen = _spy_passes(monkeypatch)
    reservation_id = await _seed_l1_and_l3()
    given = StubUpstreamReader(devices=always(None), client=object())
    await wiring_retry_service.reattempt_reservation(
        reservation_id, _db_session_factory(), reader=given
    )
    assert [layer for layer, _ctx in seen] == ["l1", "l3"]
    readers = [ctx for _layer, ctx in seen]
    assert len({id(r) for r in readers}) == 2, "one reader per pass"
    for reader in readers:
        assert type(reader) is StubUpstreamReader and reader is not given
        assert reader.client is given.client
        assert reader.reads is given.reads


async def test_pinned_release_redrive_given_a_reader_gives_each_pass_its_own_copy(monkeypatch):
    seen = _spy_passes(monkeypatch)
    reservation_id = await _seed_l1_and_l3(
        intended="RELEASED",
        last_error=f"{WIRING_UNRESOLVABLE_REASON}: driver load failed: DriverPackageError",
        frozen=True,
    )
    given = StubUpstreamReader(devices=always(None), client=object())
    await wiring_retry_service.redrive_pinned_releases(
        reservation_id, _db_session_factory(), reader=given
    )
    assert [layer for layer, _ctx in seen] == ["l1", "l3"]
    readers = [ctx for _layer, ctx in seen]
    assert len({id(r) for r in readers}) == 2, "one reader per pass"
    assert all(r is not given and r.client is given.client for r in readers)


async def test_manual_retry_with_no_reader_opens_one_client_per_pass(monkeypatch):
    """With no reader each layer with rows gets a new UpstreamReader over a client of
    its own, closed after its pass; a layer with no rows opens no client."""
    seen = _spy_passes(monkeypatch)
    reservation_id = await _seed_l1_and_l3()
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        await wiring_retry_service.reattempt_reservation(reservation_id, _db_session_factory())
    readers = [ctx for _layer, ctx in seen]
    assert [layer for layer, _ctx in seen] == ["l1", "l3"]
    assert [type(r) for r in readers] == [UpstreamReader] * 2
    assert [r.client for r in readers] == clients.opened
    assert len(clients.opened) == 2
    assert all(c.closed for c in clients.opened), "each pass's client is closed after it"


async def test_manual_retry_with_nothing_to_drive_opens_no_client(monkeypatch):
    seen = _spy_passes(monkeypatch)
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        result = await wiring_retry_service.reattempt_reservation(
            uuid.uuid4(), _db_session_factory()
        )
    assert result["results"] == []
    assert seen == [] and clients.opened == []


# --- the retry tick opens one reader per layer's pass too (WIRE-ORDER-12) -------------


def _spy_tick_passes(monkeypatch, *, raise_in=None):
    """Replace the three reattempt passes for a tick: each records the reader it got
    and whether that reader's caches were empty on entry, then reads one device through
    it (filling its device cache, so a reader shared with a later pass would reach that
    pass with a cache already filled), and returns one still_failed outcome; the pass
    named by raise_in raises instead, after recording."""
    seen: list[tuple[str, object, bool]] = []

    def _spy(layer):
        async def _pass(rows, get_db_session, claims=None, upstream_skips=None, *, ctx):
            empty = not (ctx._device_cache or ctx._config_cache or ctx._template_cache)
            seen.append((layer, ctx, empty))
            if layer == raise_in:
                raise RuntimeError(f"{layer} pass blew up")
            if isinstance(ctx, StubUpstreamReader):
                await ctx.get_device(f"{layer}-switch")
            return [{"outcome": "still_failed"} for _row in rows]

        return _pass

    for layer, name in (
        ("l1", "_reattempt_rows"),
        ("l2", "_reattempt_l2_rows"),
        ("l3", "_reattempt_l3_rows"),
    ):
        monkeypatch.setattr(wiring_retry_service, name, _spy(layer))
    return seen


async def _seed_l2():
    """One FAILED, retryable L2 membership row of a new reservation."""
    async with TestSessionLocal() as s:
        s.add(
            L2PortAssignment(
                reservation_id=uuid.uuid4(),
                vlan_assignment_id=uuid.uuid4(),
                switch_device_id=uuid.uuid4(),
                port="Ethernet1",
                status="FAILED",
                intended="ACTIVE",
                attempts=1,
                last_error="driver timeout",
            )
        )
        await s.commit()


async def test_retry_tick_given_a_reader_gives_each_pass_its_own_fresh_copy(monkeypatch):
    """With rows due on all three layers, the tick runs each layer's pass on its own
    fresh() copy of the supplied reader: three distinct readers, none the supplied one,
    each over the supplied client and each starting with empty caches although the pass
    before it filled its own reader's cache."""
    seen = _spy_tick_passes(monkeypatch)
    await _seed_l1_and_l3()
    await _seed_l2()
    given = StubUpstreamReader(devices=always({"id": "sw"}), client=object())
    stats = await wiring_retry_service.run_wiring_retry_tick(_db_session_factory(), reader=given)
    assert [layer for layer, _ctx, _empty in seen] == ["l1", "l2", "l3"]
    readers = [ctx for _layer, ctx, _empty in seen]
    assert len({id(r) for r in readers}) == 3, "one reader per pass"
    for reader in readers:
        assert type(reader) is StubUpstreamReader and reader is not given
        assert reader.client is given.client
    assert [empty for _layer, _ctx, empty in seen] == [True, True, True]
    assert given.reads_of("device") == ["l1-switch", "l2-switch", "l3-switch"]
    assert (stats["l1_rows_retried"], stats["l2_rows_retried"], stats["l3_rows_retried"]) == (
        1,
        1,
        1,
    )


async def test_retry_tick_with_no_reader_opens_one_client_per_pass_and_closes_each(monkeypatch):
    """With no reader (the loop's call) each layer's pass gets a new UpstreamReader over
    a client of its own, closed after the pass. A pass that raises is caught by the tick
    (its rows count no outcome, stay FAILED): its client is closed all the same, and the
    pass after it still runs, on a client of its own."""
    seen = _spy_tick_passes(monkeypatch, raise_in="l2")
    await _seed_l1_and_l3()
    await _seed_l2()
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        stats = await wiring_retry_service.run_wiring_retry_tick(_db_session_factory())
    assert [layer for layer, _ctx, _empty in seen] == ["l1", "l2", "l3"]
    readers = [ctx for _layer, ctx, _empty in seen]
    assert [type(r) for r in readers] == [UpstreamReader] * 3
    assert len(clients.opened) == 3
    assert [r.client for r in readers] == clients.opened, "each pass on its own client"
    assert [c.closed for c in clients.opened] == [True, True, True]
    assert (stats["l1_rows_retried"], stats["l2_rows_retried"], stats["l3_rows_retried"]) == (
        1,
        0,
        1,
    )
    assert stats["rows_due"] == 3


async def test_retry_tick_opens_no_client_for_a_layer_with_no_due_rows(monkeypatch):
    """A layer with no due rows runs no pass and opens no client (as the manual retry
    does): rows on L1 and L3 only open two clients, and a tick with nothing due opens
    none."""
    seen = _spy_tick_passes(monkeypatch)
    clients = _Clients()
    with patch("app.services.wiring.upstream.httpx.AsyncClient", new=clients):
        stats = await wiring_retry_service.run_wiring_retry_tick(_db_session_factory())
        assert stats["rows_due"] == 0
        assert seen == [] and clients.opened == []

        await _seed_l1_and_l3()
        await wiring_retry_service.run_wiring_retry_tick(_db_session_factory())
    assert [layer for layer, _ctx, _empty in seen] == ["l1", "l3"]
    assert len(clients.opened) == 2
    assert all(c.closed for c in clients.opened)


# --- the stub ---------------------------------------------------------------------------


async def test_stub_answers_from_a_mapping_and_refuses_a_key_it_does_not_hold():
    stub = StubUpstreamReader(templates={"t1": {"id": "t1"}, "gone": None})
    assert await stub.read_template("t1") == {"id": "t1"}
    assert await stub.read_template("gone") is None
    with pytest.raises(UnstubbedRead, match="no template 'other'"):
        await stub.read_template("other")
    assert stub.reads_of("template") == ["t1", "gone", "other"]


async def test_stub_answers_from_a_plain_or_async_callable_of_the_key():
    async def _async(key):
        return {"async": key}

    stub = StubUpstreamReader(devices=lambda key: {"sync": key}, hypervisors=_async)
    assert await stub.read_device("d") == {"sync": "d"}
    assert await stub.get_device("d") == {"sync": "d"}
    assert await stub.read_hypervisor("h") == {"async": "h"}


@pytest.mark.parametrize(
    "error", [TransientUpstreamError("upstream 503"), PermanentEventError("gone"), KeyError("k")]
)
async def test_stub_raises_an_exception_answer(error):
    stub = StubUpstreamReader(
        secrets=always(error), fork_intents={"r": error}, latest_configs=always(error)
    )
    for read, key in (
        (stub.read_secret_value, "s"),
        (stub.read_fork_intent, "r"),
        (stub.get_latest_config, "d"),
    ):
        with pytest.raises(type(error)) as raised:
            await read(key)
        assert raised.value is error


async def test_stub_memoizes_through_the_real_get_methods_and_remembers_no_failure():
    answers = iter([TransientUpstreamError("blip"), {"id": "d"}])

    def _device(key):
        return next(answers)

    stub = StubUpstreamReader(devices=_device)
    with pytest.raises(TransientUpstreamError):
        await stub.get_device("d")
    assert await stub.get_device("d") == {"id": "d"}
    assert await stub.get_device("d") == {"id": "d"}
    assert stub.reads_of("device") == ["d", "d"]


async def test_stub_kind_without_a_table_runs_the_real_read_over_its_client():
    """A kind given no table is not stubbed: the real read runs, here the fork read
    over a client on a MockTransport, and is recorded like any other."""
    ends = {"device_a_id": str(uuid.UUID(int=1)), "device_b_id": str(uuid.UUID(int=2))}
    wire = {"layer": "L1", "id": "w", **ends, "port_a": "p1", "port_b": "p2"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/forks/res-1"
        return httpx.Response(200, json={"wires_keyed_by_line": True, "connections": [wire]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stub = StubUpstreamReader(devices=always(None), client=client)
        intent = await stub.read_fork_intent("res-1")
    assert isinstance(intent, ForkIntent)
    assert intent == [wire]
    assert stub.reads == [("fork_intent", "res-1")]


async def test_stub_fresh_and_replace_keep_the_tables_and_say_which_record_is_shared():
    client = object()
    stub = StubUpstreamReader(
        devices=always({"id": "d"}), templates=always({"t": 1}), client=client
    )
    copy = stub.fresh()
    await copy.read_device("x")
    assert stub.reads == [("device", "x")], "fresh() shares the record of reads"

    other = stub.replace(templates=always(None))
    assert await other.read_device("y") == {"id": "d"}
    assert await other.read_template("t") is None
    assert other.client is client
    assert other.reads == [("device", "y"), ("template", "t")]
    assert stub.reads == [("device", "x")], "replace() starts its own record"
    assert stub.replace(client=None).client is None
    with pytest.raises(TypeError, match="no such table"):
        stub.replace(switches=always(None))
