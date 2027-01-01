"""`uncancellable`: work that ends whatever happens to whoever waits for it."""

import asyncio

import pytest
from app.services.uncancellable import uncancellable


async def _work(done: list, let_go: asyncio.Event) -> None:
    await let_go.wait()
    done.append(True)


async def test_the_work_ends_through_every_cancellation_which_is_raised_after_it():
    done, let_go = [], asyncio.Event()
    waiter = asyncio.create_task(uncancellable(asyncio.ensure_future(_work(done, let_go))))
    for _ in range(3):
        for _ in range(3):
            await asyncio.sleep(0)
        waiter.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    assert done == [] and not waiter.done()
    let_go.set()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert done == [True]


async def test_without_a_cancellation_nothing_is_raised():
    done, let_go = [], asyncio.Event()
    asyncio.get_running_loop().call_soon(let_go.set)
    await uncancellable(asyncio.ensure_future(_work(done, let_go)))
    assert done == [True]


async def test_the_works_own_error_is_raised():
    async def broken() -> None:
        raise ValueError("odd")

    with pytest.raises(ValueError, match="^odd$"):
        await uncancellable(asyncio.ensure_future(broken()))
