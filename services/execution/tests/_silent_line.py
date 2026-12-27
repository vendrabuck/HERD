"""A TCP line to the database a live suite was given, which a test can make go silent.

A server that ends a connection is heard at once. A line that goes silent (a cable, a
firewall that forgot it) is not: whoever waits for an answer on it waits until they give up.
"""

import asyncio
from contextlib import asynccontextmanager

from sqlalchemy.engine import URL, make_url


class SilentLine:
    """Once `cut_at` is set, the first connection that sends it hears nothing more, though
    the database hears it, and hears the connection close after; `cut_at` is None again from
    then on. A line silent both ways, where the server keeps the transaction, is not this."""

    def __init__(self, dsn: str):
        self._to = make_url(dsn)
        self.cut_at: bytes | None = None
        self.dsn: URL | None = None

    async def _carry(self, reader, writer):
        from_db, to_db = await asyncio.open_connection(self._to.host, self._to.port or 5432)
        silent = False

        async def there():
            nonlocal silent
            while data := await reader.read(65536):
                if self.cut_at and self.cut_at in data:
                    silent, self.cut_at = True, None
                to_db.write(data)
            to_db.close()

        async def back():
            while data := await from_db.read(65536):
                if not silent:
                    writer.write(data)
            writer.close()

        await asyncio.gather(there(), back(), return_exceptions=True)


@asynccontextmanager
async def silent_line(dsn: str):
    """Yields a SilentLine whose `dsn` names the same database through it."""
    line = SilentLine(dsn)
    server = await asyncio.start_server(line._carry, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()
    line.dsn = line._to.set(host=host, port=port)
    try:
        yield line
    finally:
        server.close()
