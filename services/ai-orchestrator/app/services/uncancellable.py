"""Work that ends whatever happens to whoever waits for it."""

import asyncio


async def uncancellable(awaitable: asyncio.Future) -> None:
    """Await `awaitable` to its end whatever cancellations arrive meanwhile, then
    raise CancelledError if any did."""
    cancelled = False
    while not awaitable.done():
        try:
            await asyncio.shield(awaitable)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
