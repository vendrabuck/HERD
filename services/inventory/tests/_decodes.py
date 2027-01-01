"""Which thread decoded each JSON text of one request (issue #2627)."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def decodes_of(*texts: str) -> Iterator[dict[str, list[str]]]:
    """While the block runs, one entry per `json.loads` of each of `texts`: "loop" when
    the thread that entered the block made the call, "worker" when another one did.

    A decode is a request's own when its text is. `json.loads` belongs to the whole
    process, so a count of its calls also counts those of any other thread, and those of
    SQLAlchemy, which takes the function when an engine first reads a JSON column and
    keeps it: a request that is the first of its file to read a row decodes every stored
    row, on the event loop, through whatever stands there. A text that the database would
    also store for its value is refused, because the read of that row would be counted:
    write it with other spaces.

    Seen: each call that looks `loads` up in the `json` module, from any module, with the
    text as `str` or as its UTF-8 bytes; `json.load` is one. Not seen: a `loads` imported
    by name, a `JSONDecoder` used directly, another library's decoder. A decode moved to
    one of those leaves its text with no entry."""
    for text in texts:
        assert text not in _as_stored(text), f"a stored row can hold {text!r}: respace it"
    here, real = threading.get_ident(), json.loads
    seen: dict[str, list[str]] = {text: [] for text in texts}

    def recorded(raw, *args, **kwargs):
        is_bytes = isinstance(raw, (bytes, bytearray))
        text = raw.decode("utf-8-sig", "replace") if is_bytes else raw
        if text in seen:
            seen[text].append("loop" if threading.get_ident() == here else "worker")
        return real(raw, *args, **kwargs)

    with patch.object(json, "loads", recorded):
        yield seen


def _as_stored(text: str) -> list[str]:
    """The text SQLAlchemy writes to a JSON column for the value of `text`, if it has one."""
    try:
        return [json.dumps(json.loads(text))]
    except ValueError:
        return []
