"""The fake identity provider's transport, for the suites that put one on the
`oidc_service.transport` seam.

`oidc_service` reads every provider body as a stream (`client.stream` and
`aiter_raw`, issue #1396), the way a real connection delivers it. A plain
`httpx.MockTransport` hands back a `Response(content=...)` that httpx has already
read in full, whose stream then refuses to be iterated, so the suites use
`StreamingMockTransport`: the handler answers as with `MockTransport`, and a body
given as bytes is re-served as a stream of raw chunks of at most `chunk_size` bytes
(64 KiB by default, the most httpcore reads from a socket at once), with the
handler's headers kept exactly as given, a `Content-Length` included. A response
whose body is already a stream (an async generator, for a stall or a lying length)
is passed through unchanged.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx

TRANSPORT_READ_BYTES = 64 * 1024


class _RawChunks(httpx.AsyncByteStream):
    def __init__(self, raw: bytes, chunk_size: int) -> None:
        self._raw = raw
        self._chunk_size = chunk_size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._raw), self._chunk_size):
            yield self._raw[start : start + self._chunk_size]


class StreamingMockTransport(httpx.MockTransport):
    def __init__(self, handler, chunk_size: int = TRANSPORT_READ_BYTES) -> None:
        super().__init__(handler)
        self.chunk_size = chunk_size

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if not isinstance(response.stream, httpx.ByteStream):
            return response
        raw = b"".join(response.stream)  # the bytes as given, never decoded
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_RawChunks(raw, self.chunk_size),
            request=request,
        )
