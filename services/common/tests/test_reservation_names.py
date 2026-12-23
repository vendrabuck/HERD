"""A reservation's name: its purpose and owner, who may read them, and the read that
never costs its caller more than the name (issue #2153)."""

import asyncio
import json
import logging
import time
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from herd_common import reservation_names as rn
from pydantic import ValidationError

OWNER, OTHER = uuid.uuid4(), uuid.uuid4()
D1, D2, D3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
BASE = "http://reservations:8000"


@pytest.mark.parametrize(
    ("purpose", "expected"),
    [
        (None, None),
        ("", None),
        (" \t\r\n\u2028\u3000", None),
        ("\x07\x1b", None),
        ("\u200b\u200d", None),
        ("\u200f \u061c\ufeff\u00ad", None),
        ("\u200b" * 130 + "x", None),
        ("\u200bx", "\u200bx"),
        ("Core soak", "Core soak"),
        ("  Core \n\n soak\u2029test\x1fend ", "Core soak test end"),
        ("a\x07b\x9bc", "abc"),
        ("\u202eevil\u202c \u2067x\u2069", "evil x"),
        ('say "hi" <b>&amp;', 'say "hi" <b>&amp;'),
        (
            "\u05e9\u05dc\u05d5\u05dd \U0001f468\u200d\U0001f52c",
            "\u05e9\u05dc\u05d5\u05dd \U0001f468\u200d\U0001f52c",
        ),
        ("p" * 120, "p" * 120),
        ("p" * 121, "p" * 117 + "..."),
        ("p" * 116 + " " + "q" * 20, "p" * 116 + "..."),
        ("\U0001f52c" * 2000, "\U0001f52c" * 117 + "..."),
    ],
)
def test_a_purpose_as_a_name_is_one_bounded_line(purpose, expected):
    assert rn.purpose_as_name(purpose) == expected
    assert rn.PURPOSE_NAME_MAX_LENGTH == 120


ADMIN, REGULAR = True, False


@pytest.mark.parametrize(
    ("caller", "is_admin", "devices", "visible", "may"),
    [
        (OWNER, REGULAR, [D1], set(), True),
        (OTHER, ADMIN, [D1], set(), True),
        (None, ADMIN, [D1], set(), True),
        (OTHER, REGULAR, [D1, D2], {D1, D2, D3}, True),
        (OTHER, REGULAR, [D1, D2], {D1}, False),
        (OTHER, REGULAR, [D1, D2], {D3}, False),
        (OTHER, REGULAR, [D1], set(), False),
        (OTHER, REGULAR, [], {D1}, True),
        (OTHER, REGULAR, [], set(), False),
        (None, REGULAR, [D1], set(), False),
    ],
)
def test_who_may_read_a_reservations_name(caller, is_admin, devices, visible, may):
    assert (
        rn.may_see_reservation(
            owner_id=OWNER,
            device_ids=devices,
            caller_id=caller,
            is_admin=is_admin,
            visible_device_ids=visible,
        )
        is may
    )


@pytest.fixture
def read(monkeypatch):
    stub = AsyncMock()
    monkeypatch.setattr(rn, "call_service", stub)
    return stub


def _row(rid, owner=OWNER, purpose="Core soak", name="alice", devices=(D1,)) -> dict:
    return {
        "id": str(rid),
        "user_id": str(owner),
        "owner_name": name,
        "purpose": purpose,
        "device_ids": [str(d) for d in devices],
    }


def _ok(rows) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(rows))


async def test_one_request_names_the_distinct_ids_up_to_the_bound(read):
    ids = [uuid.uuid4() for _ in range(rn.NAMES_MAX_IDS + 5)]
    read.return_value = _ok([_row(ids[0], purpose="x\ny" * 100)])
    names = await rn.fetch_reservation_names(BASE + "/", "tok", [ids[0], *ids])
    read.assert_awaited_once()
    assert read.call_args.args == (BASE, "POST", "/internal/names")
    assert read.call_args.kwargs["json_body"] == {
        "reservation_ids": [str(i) for i in ids[: rn.NAMES_MAX_IDS]]
    }
    assert read.call_args.kwargs["auth"].token == "tok"
    # A longer purpose is cut on this side too, whatever the other side answers.
    assert list(names) == [ids[0]] and len(names[ids[0]].purpose) == rn.PURPOSE_NAME_MAX_LENGTH


async def test_no_ids_is_no_request(read):
    assert await rn.fetch_reservation_names(BASE, "tok", []) == {}
    read.assert_not_awaited()


RID = uuid.uuid4()


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (httpx.ConnectError("secret-text"), "ConnectError"),
        (httpx.ReadTimeout("secret-text"), "ReadTimeout"),
        (RuntimeError("secret-text"), "RuntimeError"),
        (httpx.Response(403, json={"detail": "secret-text"}), "status 403"),
        (httpx.Response(404, json={"detail": "secret-text"}), "status 404"),
        (httpx.Response(500, text="secret-text"), "status 500"),
        (httpx.Response(200, text="secret-text"), "UpstreamBodyUnusable"),
        (httpx.Response(200, json={"secret-text": 1}), "UpstreamBodyUnusable"),
        (httpx.Response(200, json=["secret-text"]), "ValidationError"),
        (httpx.Response(200, json=[{"id": str(RID), "purpose": "secret-text"}]), "ValidationError"),
    ],
)
async def test_any_failure_is_no_name_one_warning_and_no_second_try(read, caplog, outcome, reason):
    read.side_effect = [outcome, AssertionError("asked twice")]
    with caplog.at_level(logging.DEBUG):
        assert await rn.fetch_reservation_names(BASE, "tok", [RID]) == {}
    assert read.await_count == 1
    (line,) = [r for r in caplog.records if r.name == rn.__name__]
    assert (line.levelname, line.action) == ("WARNING", "reservation_names_unavailable")
    assert line.reason == reason
    assert "secret-text" not in caplog.text and line.exc_info is None


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


NO_ANSWER = [
    httpx.ConnectError("down"),
    httpx.ConnectTimeout("slow"),
    httpx.ReadTimeout("slow"),
    httpx.PoolTimeout("busy"),
    httpx.ReadError("reset"),
    httpx.RemoteProtocolError("closed"),
    TimeoutError(),
]
ANSWERED = [
    httpx.Response(200, json=[]),
    httpx.Response(200, text="not json"),
    httpx.Response(403, json={}),
    httpx.Response(500, text="x"),
    httpx.Response(503, text="x"),
]


@pytest.mark.parametrize("outcome", NO_ANSWER, ids=lambda e: type(e).__name__)
async def test_a_read_with_no_answer_pauses_the_next_ones_then_one_tries_again(
    read, caplog, outcome
):
    clock = _Clock()
    pause = rn.NamesReadPause(clock=clock)

    async def ask() -> dict:
        return await rn.fetch_reservation_names(BASE, "tok", [RID], pause=pause)

    read.side_effect = outcome
    assert await ask() == {}
    # 29.9 seconds later is still inside the pause: no request, and no second warning.
    for _ in range(10):
        clock.now += 2.99
        assert await ask() == {}
    assert read.await_count == 1 and len(caplog.records) == 1
    # At 30 seconds the next one reads, and no answer starts the pause again.
    clock.now = 1000.0 + rn.NAMES_READ_PAUSE_SECONDS
    assert await ask() == {} and await ask() == {}
    assert read.await_count == 2
    clock.now += rn.NAMES_READ_PAUSE_SECONDS
    read.side_effect = None
    read.return_value = _ok([_row(RID)])
    assert (await ask())[RID].purpose == (await ask())[RID].purpose == "Core soak"
    assert read.await_count == 4
    assert rn.NAMES_READ_PAUSE_SECONDS == 30.0


@pytest.mark.parametrize("answer", ANSWERED, ids=lambda r: f"{r.status_code} {r.text}")
async def test_a_read_that_got_an_answer_starts_no_pause(read, answer):
    pause = rn.NamesReadPause(clock=_Clock())
    read.return_value = answer
    for _ in range(3):
        assert await rn.fetch_reservation_names(BASE, "tok", [RID], pause=pause) == {}
    assert read.await_count == 3


async def test_without_a_pause_every_call_reads(read):
    read.side_effect = httpx.ConnectError("down")
    for _ in range(3):
        await rn.fetch_reservation_names(BASE, "tok", [RID])
    assert read.await_count == 3


async def test_a_missing_token_is_no_name():
    assert await rn.fetch_reservation_names(BASE, "", [RID]) == {}


async def test_the_whole_read_has_one_deadline(read, monkeypatch):
    monkeypatch.setattr(rn, "NAMES_READ_DEADLINE_SECONDS", 0.05)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    read.side_effect = hang
    pause = rn.NamesReadPause()
    started = time.monotonic()
    assert await rn.fetch_reservation_names(BASE, "tok", [RID], pause=pause) == {}
    assert time.monotonic() - started < 10
    assert pause.active()


async def test_a_cancelled_caller_is_cancelled(read):
    read.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await rn.fetch_reservation_names(BASE, "tok", [RID])


@pytest.mark.parametrize("ids", [[], [str(uuid.uuid4())] * (rn.NAMES_MAX_IDS + 1), ["r1"]])
def test_the_request_is_bounded_and_typed(ids):
    with pytest.raises(ValidationError):
        rn.ReservationNamesRequest(reservation_ids=ids)


# --- a refusal's rows ----------------------------------------------------------------

MINE, SEEN, HIDDEN = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CALLER = uuid.uuid4()
ROWS = [{"id": str(i), "status": "ACTIVE", "end_time": "t"} for i in (HIDDEN, SEEN, MINE)] + [
    {"id": "r1", "status": "PENDING", "end_time": "t"},
    {"status": "PENDING"},
]
# What a reader who may not see a row is given of it.
STATUS_ONLY = [{"status": r["status"]} for r in ROWS]


def _names() -> httpx.Response:
    return _ok(
        [
            _row(MINE, CALLER, "Mine", "me", (D3,)),
            _row(SEEN, OTHER, "Seen", "bob", (D1,)),
            _row(HIDDEN, OTHER, "Hidden", "eve", (D1, D2)),
        ]
    )


def _add(row: dict, purpose: str, owner: str) -> dict:
    return {**row, "purpose": purpose, "owner_name": owner}


ALL = [_add(ROWS[0], "Hidden", "eve"), _add(ROWS[1], "Seen", "bob"), _add(ROWS[2], "Mine", "me")]


async def _name(is_admin: bool, visible, **more) -> list[dict]:
    return await rn.name_blocking_reservations(
        ROWS,
        base_url=BASE,
        token="tok",
        caller_id=CALLER,
        is_admin=is_admin,
        visible_device_ids=visible,
        **more,
    )


async def test_an_admin_reads_every_name_and_visibility_is_not_asked(read):
    read.return_value = _names()
    visible = AsyncMock()
    assert await _name(True, visible) == [*ALL, *ROWS[3:]]
    visible.assert_not_awaited()


@pytest.mark.parametrize(
    ("visible", "expected"),
    [
        (AsyncMock(return_value={D1}), [STATUS_ONLY[0], ALL[1], ALL[2]]),
        (AsyncMock(return_value={D1, D2}), ALL),
        (AsyncMock(return_value=set()), [*STATUS_ONLY[:2], ALL[2]]),
        (AsyncMock(side_effect=RuntimeError("secret-text")), [*STATUS_ONLY[:2], ALL[2]]),
        (None, [*STATUS_ONLY[:2], ALL[2]]),
    ],
    ids=["sees one", "sees both", "sees nothing", "visibility down", "no visibility given"],
)
async def test_a_regular_user_reads_their_own_and_what_they_may_see(
    read, caplog, visible, expected
):
    read.return_value = _names()
    named = await _name(False, visible)
    assert named == [*expected, *STATUS_ONLY[3:]]
    if visible is not None:
        visible.assert_awaited_once()
    assert "secret-text" not in caplog.text


async def test_only_ones_own_rows_ask_no_visibility(read):
    read.return_value = _ok([_row(MINE, CALLER, "Mine", "me")])
    visible = AsyncMock()
    await _name(False, visible)
    visible.assert_not_awaited()


async def test_unread_names_leave_an_admins_rows_and_ones_own_as_they_were(read):
    """Without the names a non-admin cannot be shown to be allowed to see a row, so it is
    its status only, unless the route already knows it is theirs."""
    read.side_effect = httpx.ConnectError("down")
    visible = AsyncMock()
    assert await _name(True, visible) == ROWS
    assert await _name(False, visible) == STATUS_ONLY
    assert await _name(False, visible, own_ids={str(MINE)}) == [
        *STATUS_ONLY[:2],
        ROWS[2],
        *STATUS_ONLY[3:],
    ]
    visible.assert_not_awaited()
