"""A topology CSV that is not well formed is refused whole, through the real routes, and
what is stored stays as it was (issue #2611).

Before it was refused, the file was read as other lines than it holds: after a quotation mark
left open, or a carriage return inside a cell, an import answered `update` and stored the
topology without its later lines. Every refusal here compares every stored column of every
topology and version, for a dry run and a commit."""

import contextlib
import copy
import csv
import io
import random
import uuid

import pytest
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.models.connection import Connection
from app.services.bulk_service import TOPOLOGY_CSV_COLUMNS
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _topology_round_trip as lab

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

OPEN = "a quotation mark is opened and not closed"
SPACE = "a space or a tab stands before the quotation mark that opens a cell"
BROKEN = "a carriage return inside it breaks it in two"
LONG = "it has text in more cells than the header line has"


def _after(line: int) -> str:
    return (
        f"text follows a closing quotation mark on line {line}, "
        "so a mark is missing or in the wrong place"
    )


def _detail(line: int, why: str) -> dict:
    return {
        "detail": f"Invalid CSV: the row that begins on line {line} could not be read: {why}. "
        "Nothing was imported; fix the file and retry"
    }


async def _get_db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def _database():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@contextlib.asynccontextmanager
async def _client():
    app.dependency_overrides[get_current_user_payload] = lambda: lab.ONE
    app.dependency_overrides[get_db] = _get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            with lab.lab_services():
                yield ac
    finally:
        app.dependency_overrides.clear()


async def _post(client, body: bytes, dry_run: bool):
    return await client.post(
        "/topologies/import",
        params={"format": "csv", "dry_run": "true" if dry_run else "false"},
        files={"file": ("x.csv", io.BytesIO(body), "text/csv")},
    )


async def _assert_refused(client, text: str, line: int, why: str) -> None:
    before = await lab.stored(SessionLocal)
    for dry_run in (True, False):
        resp = await _post(client, text.encode(), dry_run)
        assert (resp.status_code, resp.json()) == (422, _detail(line, why)), text
        assert await lab.stored(SessionLocal) == before, text


async def _store_lab_and_next() -> None:
    """`Lab` with three lines and `Next` with one, as in the issue."""
    await lab.cable_every_pair(SessionLocal)
    three = lab.pair_canvas("sw-a", "sw-b")
    three["edges"] += [lab.edge("e2", "n1", "n2", ("p ", "p ")), lab.edge("e3", "n2", "n1")]
    await lab.store(SessionLocal, "Lab", lab.ONE, three)
    await lab.store(SessionLocal, "Next", lab.ONE, lab.pair_canvas("led", "sw-a"))


async def _exported_lines(client, ids: bool) -> list[list[str]]:
    text = (await lab.export_file(client, "csv")).decode()
    assert '"' not in text
    lines = [line.split(",") for line in text.splitlines()]
    return lines if ids else [line[:-1] for line in lines]


def _text(lines: list[list[str]]) -> str:
    return "".join(",".join(line) + "\r\n" for line in lines)


# What was typed into one cell of an export, and the reason the file is refused with.
SLIPS = {
    "a mark left open": (lambda cell: '"' + cell, lambda line: OPEN),
    "text after a mark": (lambda cell: f'"{cell}"x', _after),
    "a space before a mark": (lambda cell: f' "{cell}"', lambda line: SPACE),
    "a carriage return": (lambda cell: f"{cell}\r1", lambda line: BROKEN),
    "a comma": (lambda cell: f"{cell},1", lambda line: LONG),
}


@pytest.mark.parametrize("ids", [True, False], ids=["ids", "no_ids"])
@pytest.mark.parametrize("slip", SLIPS)
async def test_one_slip_in_any_cell_of_an_export_is_refused_and_every_topology_kept(slip, ids):
    """Each cell of the header, of the first, a middle, and the last line of `Lab`, and of the
    last line of the file in turn."""
    await _store_lab_and_next()
    typed, why = SLIPS[slip]
    async with _client() as client:
        exported = await _exported_lines(client, ids)
        assert [line[0] for line in exported] == ["topology_name", "Lab", "Lab", "Lab", "Next"]
        for at, line in enumerate(exported):
            if at == 0 and slip in ("a carriage return", "a comma"):
                continue  # A header line says itself how many cells it has.
            for column in range(len(line)):
                broken = copy.deepcopy(exported)
                broken[at][column] = typed(line[column])
                await _assert_refused(client, _text(broken), at + 1, why(at + 1))


async def test_a_quoted_cell_after_an_open_mark_names_both_lines():
    """The next mark of the file closes the open one's cell, and what it was to quote follows."""
    await _store_lab_and_next()
    async with _client() as client:
        lines = await _exported_lines(client, True)
        lines[1][2] = '"p'
        lines[3][5] = '"L1"'
        await _assert_refused(client, _text(lines), 2, _after(4))


async def test_a_good_file_of_the_same_lines_still_updates_its_topology():
    """The refusals above are of the slip and of nothing else in the file."""
    await _store_lab_and_next()
    async with _client() as client:
        lines = await _exported_lines(client, True)
        lines[1][5] = '"L2"'
        report = (await _post(client, _text(lines).encode(), False)).json()
    assert [(row["action"], row["identity"]) for row in report["rows"]] == [
        ("update", "Lab"),
        ("update", "Next"),
    ]
    stored = {t["name"]: t for t in (await lab.stored(SessionLocal)).values()}
    layers = [edge["data"]["layer"] for edge in stored["Lab"]["canvas_data"]["edges"]]
    assert (layers, len(stored["Lab"]["versions"])) == (["L2", "L1", "L1"], 2)
    assert len(stored["Next"]["versions"]) == 1


async def _cable(device_a: str, port_a: str, device_b: str, port_b: str) -> None:
    ends = {"device_a_id": uuid.UUID(device_a), "device_b_id": uuid.UUID(device_b)}
    async with SessionLocal() as db:
        db.add(Connection(**ends, port_a=port_a, port_b=port_b, created_by="seed"))
        await db.commit()


LETTERS = "ab1 ,\"'\n\r\t;=-\u00e9\u2028\U0001f5a7"


@pytest.mark.parametrize("seed", range(4))
async def test_an_export_of_any_names_is_read_back_as_it_was(monkeypatch, seed):
    """Names, ports, and layers of any of the characters that mean something to CSV. The
    export as it is, with a byte order mark, without its last line end, and with its cells
    written anew under each line end and quoting: nothing stored changes."""
    chosen = random.Random(f"topologies {seed}")

    def text(n: object) -> str:
        return f"{chosen.choice(LETTERS)}{n}{''.join(chosen.choices(LETTERS, k=5))}"

    devices = {text(n): str(uuid.uuid4()) for n in range(6)}
    monkeypatch.setattr(lab, "DEVICES", devices)
    for n in range(12):
        first, second = chosen.sample(sorted(devices), 2)
        ports = [text("p"), text("p"), text("p"), ""]
        canvas = lab.pair_canvas(first, second, x=n, ports=ports[:2])
        canvas["edges"].append(lab.edge("e2", "n2", "n1", ports[2:], text("L").strip()))
        await _cable(devices[first], ports[0], devices[second], ports[1])
        await _cable(devices[second], ports[2], devices[first], "any")
        await lab.store(SessionLocal, text(n), lab.ONE, canvas)
    before = await lab.stored(SessionLocal)
    async with _client() as client:
        rows = await lab.assert_round_trip_changes_nothing(client, SessionLocal, "csv")
        assert [(row["action"], row["reason"]) for row in rows] == [("update", None)] * 12
        exported = await lab.export_file(client, "csv")
        table = list(csv.reader(io.StringIO(exported.decode(), newline="")))
        assert table[0] == TOPOLOGY_CSV_COLUMNS
        files = [b"\xef\xbb\xbf" + exported, exported.removesuffix(b"\r\n")]
        for ending in ("\r\n", "\n", "\r"):
            for quoting in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL):
                out = io.StringIO(newline="")
                csv.writer(out, lineterminator=ending, quoting=quoting).writerows(table)
                files.append(out.getvalue().encode())
        for content in files:
            assert await lab.import_file(client, content, "csv", False) == rows
            assert await lab.stored(SessionLocal) == before
