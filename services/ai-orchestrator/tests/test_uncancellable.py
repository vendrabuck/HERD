"""`uncancellable`: work that ends whatever happens to whoever waits for it."""

import asyncio

import pytest
from app.services.uncancellable import uncancellable


async def _work(done: list, seconds: float = 0.05) -> None:
    await asyncio.sleep(seconds)
    done.append(True)


async def test_the_work_ends_through_every_cancellation_which_is_raised_after_it():
    done: list = []
    waiter = asyncio.create_task(uncancellable(asyncio.ensure_future(_work(done))))
    for _ in range(3):
        await asyncio.sleep(0.01)
        waiter.cancel()
    assert done == []
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert done == [True]


async def test_without_a_cancellation_nothing_is_raised():
    done: list = []
    await uncancellable(asyncio.ensure_future(_work(done)))
    assert done == [True]


async def test_the_works_own_error_is_raised():
    async def broken() -> None:
        raise ValueError("odd")

    with pytest.raises(ValueError, match="^odd$"):
        await uncancellable(asyncio.ensure_future(broken()))
