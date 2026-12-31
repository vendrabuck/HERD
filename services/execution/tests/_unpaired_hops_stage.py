"""One reservation's saves through the real event handler, with Layer 1 hops that cannot be
paired, on either database (WIRE-RETRY-33, issue #2294). Shared by
test_an_ended_reservation_owes_nothing.py (SQLite) and
test_an_ended_reservation_owes_nothing_live_pg.py (PostgreSQL 16).

`Lines` applies the saves. `a_save_cut_at_every_step` ends the process of one save before each
of its statements, its commits, and its driver calls in turn, goes on as `THEN` says, ends the
reservation, and lets one tick settle what is left. After every step of it:

- a hop's row is settled as undriven only when no call that names its key was sent;
- a hop's row that stays FAILED has a run of its key, so one that never had a call is settled;
- a pair that is on the switch has a row that is not RELEASED, where it had one when it was
  connected (a connect with no row before it is issue #2619).

`a_save_that_outlives_its_reservation` is a save whose reservation ends, and is ticked, before
the save asks for the pair, and whose process ends before it records a connect.
`a_save_that_lost_its_slot` is a save that a newer one overtook during its Layer 1 apply.
"""

import asyncio
import uuid
from collections import Counter
from contextlib import contextmanager, suppress
from unittest.mock import patch

import pytest
from app.models.execution_run import ExecutionRun
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services import l1_assignment_service, nats_consumer, owes_nothing
from app.services.nats_consumer import handle_reservation_event
from sqlalchemy import delete, event, select, update

from tests import _l1_line as l1
from tests._ended_stage import LONG_AGO, Cut, EndedStage
from tests._upstream_stub import StubUpstreamReader, always

UNTAGGED = [
    l1._wire(l1.DUT1, "eth0", l1.SWITCH_ID, "0/0/1"),
    l1._wire(l1.SWITCH_ID, "0/0/2", l1.DUT2, "eth0"),
    l1._wire(l1.DUT3, "eth0", l1.SWITCH_ID, "0/0/3"),
    l1._wire(l1.SWITCH_ID, "0/0/4", l1.DUT4, "eth0"),
]


def tagged(wires: list[dict]) -> list[dict]:
    """The same hops with their lines' ids, so that they pair."""
    return [{**w, "edge_key": f"edge-{n // 2}"} for n, w in enumerate(wires)]


TAGGED = tagged(UNTAGGED)
# The second end of the first line's last hop is a port named as the switch's first port, so
# that hop and the switch's port pair have one key.
SAME_KEY = [UNTAGGED[0], l1._wire(l1.SWITCH_ID, "0/0/2", l1.DUT2, "0/0/1"), *UNTAGGED[2:]]
SAME_KEY_TAGGED = tagged(SAME_KEY)
PAIR = frozenset({"0/0/1", "0/0/2"})


class Lines:
    """One reservation's saves, applied by the event handler on the stage's ledger."""

    def __init__(self, stage: EndedStage):
        self.stage, self.version = stage, 0
        self.calls: list[tuple] = []
        self.fail_pairs: set = set()
        stage.a = l1.RES_ID

    def _switch(self):
        execute, self.calls = l1._sandbox_recorder(fail_pairs=self.fail_pairs)
        return execute

    async def _handle(self, message: dict, wires: list[dict], **devices) -> None:
        reader = StubUpstreamReader(
            devices=l1._device_lookup(**devices),
            templates=always(l1.TEMPLATE_DATA),
            fork_intents=always(wires),
        )
        patches = l1._patches(self._switch())
        for p in patches:
            p.start()
        try:
            await handle_reservation_event(message, self.stage.factory(), reader=reader)
        finally:
            for p in reversed(patches):
                p.stop()

    async def save(self, wires: list[dict], **devices) -> None:
        self.version += 1
        await self._handle(l1._event(self.version, released=[], built=wires), wires, **devices)

    async def end(self) -> None:
        message = {"event": "reservation.completed", "reservation_id": l1.RES_ID, "device_ids": []}
        await self._handle(message, [])

    async def failed(self) -> list[str]:
        rows = await self.stage.l1_rows()
        return [error for status, _, error in rows if status == "FAILED"]

    async def active(self) -> int:
        return sum(status == "ACTIVE" for status, *_ in await self.stage.l1_rows())


# scene: (the saves before, the save that is cut off)
SCENES = {
    "pair_connected": ([SAME_KEY], SAME_KEY_TAGGED),
    "line_dropped": ([SAME_KEY], []),
    "hop_kept": ([SAME_KEY], SAME_KEY),
    "pair_taken_apart": ([SAME_KEY_TAGGED], SAME_KEY),
    "hop_after_a_pair": ([SAME_KEY_TAGGED, []], SAME_KEY),
    "first_save": ([], SAME_KEY_TAGGED),
}
# The saves between the cut and the end; None is the cut save's own event, delivered again.
THEN = {"ended": [], "dropped": [[]], "unpaired": [SAME_KEY], "delivered_again": [None]}
# The scenes the suite runs, on both databases: a pair connected on the hop's own row, and a
# hop recorded on the key of a connect that left no row.
CUT_SCENES = [
    ("pair_connected", "ended"),
    ("pair_connected", "dropped"),
    ("first_save", "unpaired"),
]


class CutLines(Lines):
    """`Lines` that knows what is on the switch, and can end a save's process at its n-th step."""

    def __init__(self, stage: EndedStage):
        super().__init__(stage)
        self.sent: list[tuple[str, frozenset]] = []
        self.on_switch: dict[frozenset, bool] = {}
        self.judged: set[uuid.UUID] = set()
        self.steps, self.cut_at = 0, None

    def _step(self, *_args) -> None:
        self.steps += 1
        if self.cut_at is not None and self.steps >= self.cut_at:
            raise Cut

    def _switch(self):
        execute = super()._switch()

        def _call(driver_path, action, context, **kwargs):
            self._step()
            answer = execute(driver_path, action, context, **kwargs)
            ports = kwargs.get("method_kwargs") or {}
            pair = frozenset(ports.values())
            if action in owes_nothing.PAIR_ACTIONS:
                self.sent.append((action, pair))
            if action == "connect_ports":
                # Also where the switch's answer says it failed: it may have landed.
                self.on_switch[pair] = True
            if action == "disconnect_ports" and answer["success"]:
                self.on_switch.pop(pair, None)
            return answer

        return _call

    @contextmanager
    def cut(self, at: int | None):
        """End the process before step `at`; every later statement of it is refused too."""
        engine = self.stage.sessions.kw["bind"].sync_engine
        self.steps, self.cut_at = 0, at
        for name in ("before_cursor_execute", "commit"):
            event.listen(engine, name, self._step)
        try:
            yield
        except Cut:
            assert at is not None
        finally:
            for name in ("before_cursor_execute", "commit"):
                event.remove(engine, name, self._step)
            self.cut_at = None

    async def clean(self) -> None:
        mine = uuid.UUID(self.stage.a)
        async with self.stage.sessions() as s:
            for model in (L1ConnectionAssignment, ExecutionRun, ReservationWiringState):
                await s.execute(delete(model).where(model.reservation_id == mine))
            await s.commit()

    async def claims_end(self) -> None:
        model = L1ConnectionAssignment
        mine = (model.reservation_id == uuid.UUID(self.stage.a), model.claimed_until.is_not(None))
        async with self.stage.sessions() as s:
            await s.execute(update(model).where(*mine).values(claimed_until=LONG_AGO))
            await s.commit()

    async def rows(self) -> list[L1ConnectionAssignment]:
        """The rows of the key that a hop and the pair share."""
        model = L1ConnectionAssignment
        async with self.stage.sessions() as s:
            rows = await s.scalars(
                select(model).where(
                    model.reservation_id == uuid.UUID(self.stage.a),
                    model.switch_device_id == uuid.UUID(l1.SWITCH_ID),
                )
            )
            return [row for row in rows if {row.port_a, row.port_b} == PAIR]

    async def judge(self) -> None:
        """No row settled since the last call of this had a call sent for its key."""
        for row in await self.rows():
            if (row.last_error or "").startswith("settled: ") and row.id not in self.judged:
                assert PAIR not in {pair for _, pair in self.sent}, "written off after a call"
                self.judged.add(row.id)

    async def has_a_run(self) -> bool:
        async with self.stage.sessions() as s:
            mine = ExecutionRun.reservation_id == uuid.UUID(self.stage.a)
            runs = await s.scalars(select(ExecutionRun).where(mine))
            return any({run.port_a, run.port_b} == PAIR for run in runs)


async def _one_cut(stage, scene: str, then: str, at: int, claims_over: bool, fails: bool):
    """Answers whether the cut was reached, and what became of the key's hop row."""
    before, wires = SCENES[scene]
    lines = CutLines(stage)
    await lines.clean()
    for earlier in before:
        await lines.save(earlier)
        await lines.judge()
    had_a_row = any(row.status != "RELEASED" for row in await lines.rows())
    lines.fail_pairs = {PAIR} if fails else set()
    with lines.cut(at):
        await lines.save(wires)
    reached = lines.steps >= at
    lines.fail_pairs = set()
    await lines.judge()
    if claims_over:
        await lines.claims_end()
    for later in THEN[then]:
        if later is None:
            lines.version -= 1
        await lines.save(wires if later is None else later)
        await lines.judge()
    await lines.end()
    await lines.judge()
    await lines.claims_end()
    await owes_nothing.settle_ended_reservations(stage.factory(), 50)
    await lines.judge()

    rows = await lines.rows()
    # A row whose reason is still the hop's own, and no switch's answer.
    left = [r for r in rows if r.status == "FAILED" and r.last_error in owes_nothing._hop_reasons()]
    assert not left or await lines.has_a_run(), "a hop no driver was asked for was not settled"
    if PAIR in lines.on_switch and had_a_row:
        assert any(row.status != "RELEASED" for row in rows), "on the switch, and no row says so"
    return reached, "left" if left else "settled" if lines.judged else "neither"


async def a_save_cut_at_every_step(
    stage, scene: str, then: str, *, claims_over: bool = True, fails: bool = False
) -> Counter:
    """Every cut of one scene, and how many of them ended in each way."""
    ends: Counter = Counter()
    for at in range(1, 500):
        try:
            with patch.object(nats_consumer, "WIRING_DRIVER_INITIAL_DELAY", 0):
                reached, end = await _one_cut(stage, scene, then, at, claims_over, fails)
        except AssertionError as exc:
            pytest.fail(f"{scene}, {then}, cut before step {at}: {exc}")
        if not reached:
            return ends
        ends[end] += 1
    raise AssertionError("the save never ran to its end")


async def a_save_that_lost_its_slot(stage, lose) -> None:
    """A save that drops every line is overtaken: `lose()` takes its pass slot after its Layer 1
    apply, and a newer save, as of another process, records four hops it cannot pair. The older
    one stops at its next question and settles none of them."""
    real, overtaken = nats_consumer._apply_wiring_pairs, []

    async def _then_overtaken(*args, **kwargs):
        await real(*args, **kwargs)
        if overtaken:
            return
        overtaken.append(True)
        await lose()
        with patch.object(nats_consumer, "_wiring_pass_lock", lambda _res: asyncio.Lock()):
            newer = Lines(stage)
            newer.version = 1
            await newer.save(UNTAGGED)

    older = Lines(stage)
    with (
        patch.object(nats_consumer, "_apply_wiring_pairs", _then_overtaken),
        pytest.raises(nats_consumer.WiringPassLockLost),
    ):
        await older.save([])
    assert await older.failed() == [nats_consumer.WIRING_NOT_SIMPLE_CHAIN_REASON] * 4


# Where the save stands when its reservation ends: before it takes the pair's row, and between
# that and the run of its connect, for longer than its claim.
BEFORE_THE_CONNECT = ("hold_l1_build", "is_pair_active")


@contextmanager
def _cut_before_the_record():
    """End the process after the switch has answered the pair's connect, before its record."""
    recorded = l1_assignment_service.record_l1_connect

    async def _cut(db, res, switch, port_a, port_b, *args, **kwargs):
        if {port_a, port_b} == PAIR:
            raise Cut
        return await recorded(db, res, switch, port_a, port_b, *args, **kwargs)

    with patch.object(l1_assignment_service, "record_l1_connect", _cut), suppress(Cut):
        yield


async def a_save_that_outlives_its_reservation(stage, step: str) -> None:
    """The hop's row is settled as undriven while the save runs, so the save sends no connect of
    its key afterwards: ended before the record, that connect would have no row."""
    lines = CutLines(stage)
    await lines.save(SAME_KEY)
    asked, ended = getattr(l1_assignment_service, step), []

    async def _the_end_comes_first(db, res, switch, port_a, port_b, *args):
        if {port_a, port_b} == PAIR and step == "hold_l1_build":
            await _ends(db)
        answer = await asked(db, res, switch, port_a, port_b, *args)
        if {port_a, port_b} == PAIR and step != "hold_l1_build":
            await _ends(db)
        return answer

    async def _ends(db) -> None:
        if not ended:
            ended.append(True)
            await db.commit()
            await lines.end()
            await lines.claims_end()
            await owes_nothing.settle_ended_reservations(stage.factory(), 50)
            await lines.judge()

    with (
        patch.object(l1_assignment_service, step, _the_end_comes_first),
        _cut_before_the_record(),
    ):
        await lines.save(SAME_KEY_TAGGED)
    assert ended and lines.judged, "the hop's row was not settled while the save ran"
    assert PAIR not in lines.on_switch, "connected after its row was settled as undriven"


async def a_connect_whose_save_outlives_its_reservation(stage, step: str, earlier: str) -> None:
    """The other direction: an `earlier` connect of the pair failed, or was cut off on a hop's
    row before its record, so it may have landed. The teardown leaves the row to the save that
    holds it, and the save drives it on, so the pair is disconnected in the end."""
    lines = CutLines(stage)
    if earlier == "failed":
        lines.fail_pairs = {PAIR}
        await lines.save(SAME_KEY_TAGGED)
    else:
        await lines.save(SAME_KEY)
        with _cut_before_the_record():
            await lines.save(SAME_KEY_TAGGED)
        await lines.claims_end()
        lines.version -= 1
    assert PAIR in lines.on_switch
    asked, ended = getattr(l1_assignment_service, step), []

    async def _then_the_end(db, res, switch, port_a, port_b, *args):
        answer = await asked(db, res, switch, port_a, port_b, *args)
        if {port_a, port_b} == PAIR and not ended:
            ended.append(True)
            await db.commit()
            await lines.end()
        return answer

    with patch.object(l1_assignment_service, step, _then_the_end):
        await lines.save(SAME_KEY_TAGGED)
    lines.fail_pairs = set()
    assert ended
    owed = [row.intended for row in await lines.rows() if row.status == "FAILED"]
    assert owed == ["RELEASED"], "nothing drives the disconnect of a connect that may have landed"


# What the pair went through before the save that is running at the end, and has no live row from:
# (the saves before, whether the last connect of the pair was cut off before its record).
WITH_NO_LIVE_ROW = {
    "cut_off_on_its_first_save": ([], True),
    "cut_off_after_it_was_taken_apart": ([SAME_KEY_TAGGED, []], True),
    "taken_apart": ([SAME_KEY_TAGGED, []], False),
}


async def a_pair_with_no_live_row_when_its_reservation_ends(stage, step: str, before: str) -> None:
    """The run history says what no row does. A connect that was cut off before its record may
    have landed, so the save drives it on, and it is disconnected in the end. A pair that was
    taken apart since its last connect is off the switch, and is not connected again."""
    lines = CutLines(stage)
    saves, cut_off = WITH_NO_LIVE_ROW[before]
    for wires in saves:
        await lines.save(wires)
    if cut_off:
        with _cut_before_the_record():
            await lines.save(SAME_KEY_TAGGED)
        lines.version -= 1
    assert (PAIR in lines.on_switch) is cut_off
    assert not [row for row in await lines.rows() if row.status != "RELEASED"]
    asked, ended = getattr(l1_assignment_service, step), []

    async def _then_the_end(db, res, switch, port_a, port_b, *args):
        answer = await asked(db, res, switch, port_a, port_b, *args)
        if {port_a, port_b} == PAIR and not ended:
            ended.append(True)
            await db.commit()
            await lines.end()
        return answer

    with patch.object(l1_assignment_service, step, _then_the_end):
        await lines.save(SAME_KEY_TAGGED)
    assert ended
    owed = [row.intended for row in await lines.rows() if row.status != "RELEASED"]
    if cut_off:
        assert owed == ["RELEASED"], (
            "nothing drives the disconnect of a connect that may have landed"
        )
    else:
        assert owed == [] and PAIR not in lines.on_switch, "connected after its reservation ended"
