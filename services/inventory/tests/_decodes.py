"""Which thread decoded each JSON text of one request (issue #2627)."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def decodes_of(*texts: str) -> Iterator[dict[str, list[str]]]:
    """While the block runs, one entry per decode of each of `texts` by the standard
    library: "loop" when the thread that entered the block made it, "worker" when another
    one did.

    A decode is a request's own when its text is. The decoder belongs to the whole
    process, so a count of its calls also counts those of any other thread, and those of
    SQLAlchemy, which decodes every stored row a request reads, on the event loop. A text
    that the database would also store for its value is refused, because the read of that
    row would be counted: write it with other spaces.

    Seen: each call that reaches `JSONDecoder.raw_decode` with the text, which `json.loads`
    (given the text or its UTF-8 bytes, and however it was imported), `json.load`, and a
    `JSONDecoder` used directly all do. Not seen: another library's decoder, and a
    `raw_decode` method taken off a decoder before the block. A decode moved to one of
    those leaves its text with no entry; one made there beside these is not noticed."""
    for text in texts:
        assert text not in _as_stored(text), f"a stored row can hold {text!r}: respace it"
    here, real = threading.get_ident(), json.JSONDecoder.raw_decode
    seen: dict[str, list[str]] = {text: [] for text in texts}

    def recorded(decoder, text, *args, **kwargs):
        if text in seen:
            seen[text].append("loop" if threading.get_ident() == here else "worker")
        return real(decoder, text, *args, **kwargs)

    with patch.object(json.JSONDecoder, "raw_decode", recorded):
        yield seen


def _as_stored(text: str) -> list[str]:
    """The text SQLAlchemy writes to a JSON column for the value of `text`, if it has one."""
    try:
        return [json.dumps(json.loads(text))]
    except ValueError:
        return []
