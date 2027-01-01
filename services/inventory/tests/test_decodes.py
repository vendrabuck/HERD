"""`decodes_of` counts the decodes of the texts it is given and no others (issue #2627)."""

import asyncio
import io
import json
import threading
from json import loads as imported_loads

import pytest
from sqlalchemy import JSON, Column, Integer, MetaData, Table, insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from tests._decodes import decodes_of

OWN = '{"ip":"192.0.2.1"}'
STORED = json.dumps(json.loads(OWN))


async def test_each_decode_of_a_text_is_an_entry_that_names_its_thread():
    with decodes_of(OWN, "[1,2]", "[nope") as seen:
        assert json.loads(OWN) == {"ip": "192.0.2.1"}
        assert await asyncio.to_thread(json.loads, b"\xef\xbb\xbf" + OWN.encode())
        assert await asyncio.to_thread(json.load, io.StringIO("[1,2]")) == [1, 2]
    assert seen == {OWN: ["loop", "worker"], "[1,2]": ["worker"], "[nope": []}


@pytest.mark.parametrize(
    "decode",
    [imported_loads, json.JSONDecoder().decode, lambda text: json.JSONDecoder().raw_decode(text)],
    ids=["loads imported by name", "decode", "raw_decode"],
)
async def test_a_decode_that_does_not_look_up_json_loads_is_an_entry(decode):
    with decodes_of(OWN) as seen:
        decode(OWN)
        await asyncio.to_thread(decode, OWN)
    assert seen == {OWN: ["loop", "worker"]}


async def test_a_decode_that_fails_is_an_entry_and_raises_as_it_would():
    with decodes_of("[nope") as seen, pytest.raises(json.JSONDecodeError):
        await asyncio.to_thread(json.loads, "[nope")
    assert seen == {"[nope": ["worker"]}


async def test_the_decodes_of_another_thread_are_not_counted():
    """The other thread decodes from before the block until after it."""
    ended, decoded = threading.Event(), threading.Event()

    def decode_on():
        while not ended.is_set():
            json.loads(STORED)
            decoded.set()

    other = threading.Thread(target=decode_on)
    other.start()
    try:
        with decodes_of(OWN) as seen:
            for _ in range(3):  # the last two decodes waited for began in the block
                decoded.clear()
                assert await asyncio.to_thread(decoded.wait, 10)
            await asyncio.to_thread(json.loads, OWN)
    finally:
        ended.set()
        other.join(10)
    assert seen == {OWN: ["worker"]}


async def test_the_first_row_an_engine_reads_is_not_counted():
    """It is decoded on the thread of the block, by the same decoder."""
    table = Table("t", MetaData(), Column("id", Integer, primary_key=True), Column("j", JSON))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(table.metadata.create_all)
            await conn.execute(insert(table).values(j=json.loads(OWN)))
            with decodes_of(OWN) as seen:
                assert (await conn.execute(select(table.c.j))).scalar_one() == json.loads(STORED)
    finally:
        await engine.dispose()
    assert seen == {OWN: []}


def test_a_text_a_stored_row_can_hold_is_refused():
    with pytest.raises(AssertionError, match="a stored row can hold"), decodes_of(STORED):
        pass


def test_the_decoder_of_the_process_is_put_back():
    real = json.JSONDecoder.raw_decode
    with pytest.raises(KeyError), decodes_of(OWN):
        assert json.JSONDecoder.raw_decode is not real
        raise KeyError
    assert json.JSONDecoder.raw_decode is real
