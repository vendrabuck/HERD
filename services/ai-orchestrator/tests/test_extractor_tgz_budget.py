"""The tgz walk cuts a file's text only at the character budget (issue #1648).

Before the fix a text member was read to a byte count, the budget left plus 1024 bytes,
while the budget counts characters: a member of multi-byte characters came back shorter
than the budget left, the file was not marked truncated, and the next member followed
the cut one. The invariant pinned here, for every tgz: the file's text is the budget's
prefix of the text every member read whole gives (the "full walk", the walk with a
budget no archive reaches), and ``truncated`` is True exactly when the full walk is
longer than the budget. So either the text holds every text member whole and is not
truncated, or it holds exactly the budget of characters and is; no member is cut while
budget remains, and no member follows a cut one.

The space: members of one-, two-, three-, and four-byte characters and a mix of them,
crossed with budgets that end inside a member header, at its end, inside the member
(in its first chunk and in a later one), one character before its end, exactly at its
end, one past it, inside the next member's header and data, and at and past the end of
the whole text. Each case goes through ``extract_files`` (the capped child) and through
the walk in this process. Then the exact fits, the reproduction from the issue, chunk
boundaries that fall inside a character, the Latin-1 fallback when the invalid bytes are
in a later chunk, in the last chunk read but past the budget, and past the last chunk
read, and the memory the read holds.
"""

import io
import tarfile
import tracemalloc

import pytest
from app import config as config_module
from app.services import _tgz_child, extractor

from tests._tgz_helpers import read_both_ways, walk

_CHUNK = _tgz_child._MEMBER_READ_CHUNK_BYTES

# A budget no archive here reaches: the walk with it reads every member whole.
_WHOLE = 10**9

_UNITS = {
    "1-byte": "a",
    "2-byte": "é",
    "3-byte": "日",
    "4-byte": "\U0001f600",
    "mixed": "aé日\U0001f600",
}


def _tgz(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in members:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _full_walk(data: bytes) -> str:
    return walk(data, _WHOLE)


async def _extract(data: bytes, budget: int, monkeypatch):
    monkeypatch.setattr(config_module.settings, "upload_max_extracted_chars", budget)
    (got,) = await extractor.extract_files([("bundle.tgz", data)])
    return got


async def _assert_cut_only_at_the_budget(data: bytes, budget: int, monkeypatch) -> None:
    """The invariant, through the child and through the walk in this process."""
    full = _full_walk(data)
    got = await _extract(data, budget, monkeypatch)
    assert got.text == full[:budget]
    assert got.truncated is (len(full) > budget)
    walked = walk(data, budget)
    assert walked[: budget + 1] == full[: budget + 1]
    assert (len(walked) > budget) is (len(full) > budget)


# --- The invariant over character widths and budget positions ---

_FIRST_HEADER = "--- first.log ---\n"
_SECOND_HEADER = "\n\n--- second.txt ---\n"


def _two_member_archive(unit: str) -> tuple[bytes, str, str]:
    """A first member of over two chunks of `unit`, after one `a` so that chunk ends
    fall inside characters; a member with no text extension, which the walk passes
    over; and a short second text member."""
    first = "a" + unit * (2 * _CHUNK // len(unit.encode()) + 3)
    second = unit * 40
    data = _tgz(
        [
            ("first.log", first.encode()),
            ("skipped.bin", b"\x00\x01 not text"),
            ("second.txt", second.encode()),
        ]
    )
    return data, first, second


def _positions(first: str, second: str) -> dict[str, int]:
    first_end = len(_FIRST_HEADER) + len(first)
    second_start = first_end + len(_SECOND_HEADER)
    total = second_start + len(second)
    first_chunk_chars = len(_FIRST_HEADER) + 1000
    return {
        "inside-first-header": 5,
        "end-of-first-header": len(_FIRST_HEADER),
        "inside-first-member-first-chunk": first_chunk_chars,
        "inside-first-member-later-chunk": first_end - 1000,
        "one-before-first-member-end": first_end - 1,
        "exactly-at-first-member-end": first_end,
        "one-past-first-member-end": first_end + 1,
        "inside-second-header": first_end + 5,
        "inside-second-member": second_start + 7,
        "one-before-the-end": total - 1,
        "exactly-at-the-end": total,
        "one-past-the-end": total + 1,
    }


_POSITION_NAMES = list(_positions("x" * 10, "y" * 10))


@pytest.mark.parametrize("position", _POSITION_NAMES)
@pytest.mark.parametrize("unit", _UNITS.values(), ids=_UNITS)
async def test_the_text_is_cut_only_at_the_character_budget(unit, position, monkeypatch):
    data, first, second = _two_member_archive(unit)
    full = _full_walk(data)
    assert full == _FIRST_HEADER + first + _SECOND_HEADER + second
    budget = _positions(first, second)[position]

    await _assert_cut_only_at_the_budget(data, budget, monkeypatch)


@pytest.mark.parametrize("into_data", [0, 1, 25, 49], ids=lambda n: f"into-data-{n}")
def test_the_walk_keeps_one_character_past_the_budget_after_several_members(into_data):
    """The budget is spent on the text so far, the separators between members included:
    with three members, a budget ending in the third member's data leaves the walk
    exactly one character past it, not two more for each separator before it."""
    members = [(f"m{k}.txt", ("日" * 50).encode()) for k in range(3)]
    data = _tgz(members)
    full = _full_walk(data)
    third = full.index("\n\n--- m2.txt ---\n") + len("\n\n--- m2.txt ---\n")
    budget = third + into_data
    assert budget < len(full)

    walked = walk(data, budget)

    assert walked == full[: budget + 1]


# --- Exact fits ---


async def test_a_member_that_ends_exactly_at_the_budget_is_not_truncated(monkeypatch):
    """The last text member ends at the budget, and only a member with no text
    extension follows: nothing was cut."""
    text = "\U0001f600" * 5000
    data = _tgz([("a.log", text.encode()), ("b.bin", b"\x00 not text")])
    budget = len("--- a.log ---\n") + len(text)

    got = await _extract(data, budget, monkeypatch)

    assert got.text == "--- a.log ---\n" + text
    assert got.truncated is False


async def test_a_text_member_after_an_exact_fit_marks_the_file_truncated(monkeypatch):
    """The first member ends exactly at the budget, and a text member follows it: the
    file's text is the budget's characters, the second member left out, and the file
    is marked truncated. Before the fix the walk ended at the second member without
    reading it, and the file was not marked."""
    text = "\U0001f600" * 5000
    data = _tgz([("a.log", text.encode()), ("b.txt", b"hello")])
    budget = len("--- a.log ---\n") + len(text)

    got = await _extract(data, budget, monkeypatch)

    assert got.text == "--- a.log ---\n" + text
    assert got.truncated is True
    walked = walk(data, budget)
    assert walked.startswith("--- a.log ---\n" + text + "\n\n--- b.txt ---\n")


# --- The reproduction from the issue ---


async def test_a_wide_member_cut_by_the_default_budget_is_marked_truncated(monkeypatch):
    """1,200,000 four-byte characters, then `notes.txt`: before the fix the file's text
    was 20,298 characters, not truncated, with `notes.txt` after the cut member."""
    data = _tgz([("wide.log", "\U0001f600".encode() * 1_200_000), ("notes.txt", b"hello")])

    got = await _extract(data, 80_000, monkeypatch)

    assert len(got.text) == 80_000
    assert got.text == "--- wide.log ---\n" + "\U0001f600" * (80_000 - 17)
    assert got.truncated is True
    assert "notes.txt" not in got.text


# --- Chunk boundaries inside a character ---


@pytest.mark.parametrize("unit", ["é", "日", "\U0001f600"], ids=["2", "3", "4"])
def test_a_chunk_boundary_at_every_byte_of_a_character_reads_the_same_text(unit):
    """The read crosses two chunk boundaries before it stops, each falling at every
    byte of a character in turn: the decoder carries the partial character into the
    next chunk, and the text is the full walk's prefix."""
    encoded = unit.encode()
    for lead in range(len(encoded)):
        content = b"a" * lead + encoded * (3 * _CHUNK // len(encoded))
        data = _tgz([("u.log", content)])
        full = _full_walk(data)
        budget = len("--- u.log ---\n") + (2 * _CHUNK + 1000) // len(encoded)

        walked = read_both_ways(data, budget)

        assert walked[: budget + 1] == full[: budget + 1]
        assert len(walked) == budget + 1


# --- The Latin-1 fallback ---


async def test_an_invalid_byte_in_a_later_chunk_makes_the_whole_member_latin1(monkeypatch):
    """The first chunk decodes as UTF-8, ends inside a character (the decoder holds its
    first byte), and holds fewer characters than the budget needs; the second holds a
    byte that is not UTF-8. The member is Latin-1 from its first byte, the held byte in
    its place, as the full walk decodes it."""
    content = b"a" + "é".encode() * 40_000 + b"\xff" + "é".encode() * 10
    assert content[_CHUNK - 1 : _CHUNK + 1] == "é".encode()
    data = _tgz([("l.log", content), ("after.txt", b"hello")])
    header = "--- l.log ---\n"
    assert _full_walk(data).startswith(header + content.decode("latin-1"))
    budget = len(header) + 50_000
    assert budget - len(header) > _CHUNK // 2  # more characters than the first chunk

    got = await _extract(data, budget, monkeypatch)

    assert got.text == header + content[: budget - len(header)].decode("latin-1")
    assert got.text.startswith(header + "aÃ©")
    assert got.truncated is True
    await _assert_cut_only_at_the_budget(data, budget, monkeypatch)


async def test_a_member_found_not_utf8_is_read_on_to_the_budget_as_latin1(monkeypatch):
    """The first byte is not UTF-8 and the budget needs more bytes than the chunk that
    showed it: the Latin-1 text is read on, chunk by chunk, to the budget."""
    content = b"\xff" + "é".encode() * 80_000
    data = _tgz([("l.log", content)])
    header = "--- l.log ---\n"
    budget = len(header) + 2 * _CHUNK + 500

    got = await _extract(data, budget, monkeypatch)

    assert got.text == header + content[: budget - len(header)].decode("latin-1")
    assert got.truncated is True
    assert len(walk(data, budget)) == budget + 1
    await _assert_cut_only_at_the_budget(data, budget, monkeypatch)


async def test_an_invalid_byte_in_the_last_chunk_read_makes_the_member_latin1(monkeypatch):
    """The read stops inside its first chunk, which also holds a byte that is not
    UTF-8 past the characters kept: the member is Latin-1, as it is read whole."""
    content = "é".encode() * 20_000 + b"\xff" + "é".encode() * 20_000
    assert len(content) > _CHUNK and content.index(b"\xff") < _CHUNK
    data = _tgz([("l.log", content)])
    header = "--- l.log ---\n"
    budget = 1000

    got = await _extract(data, budget, monkeypatch)

    assert got.text == header + content[: budget - len(header)].decode("latin-1")
    assert got.truncated is True
    await _assert_cut_only_at_the_budget(data, budget, monkeypatch)


async def test_an_invalid_byte_past_the_last_chunk_read_leaves_the_text_utf8(monkeypatch):
    """The one place the cut text is not the full walk's prefix, by design: bytes past
    the last chunk read are never seen, so a byte that is not UTF-8 only there leaves
    the member UTF-8, while the full walk, which reads it, decodes the member as
    Latin-1. The cut and the flag are still exact."""
    content = "é".encode() * 40_000 + b"\xff"
    assert content.index(b"\xff") >= _CHUNK
    data = _tgz([("l.log", content)])
    header = "--- l.log ---\n"
    budget = 1000

    got = await _extract(data, budget, monkeypatch)

    assert got.text == header + "é" * (budget - len(header))
    assert got.truncated is True
    assert _full_walk(data) == header + content.decode("latin-1")


async def test_a_held_lead_byte_at_the_end_of_the_last_chunk_read_leaves_the_text_utf8(
    monkeypatch,
):
    """The straddling case of the exception above: the last byte of the first chunk is
    0xE6, a lead byte that can begin a character, which the decoder holds back, and the
    bytes after it (`zz`) make it invalid. The read stops in that chunk and never sees
    them, so the cut text is UTF-8 up to the held byte, which is dropped; the full walk
    reads the whole member and decodes it as Latin-1. The cut and the flag are exact."""
    content = "é".encode() * 32767 + b"a" + b"\xe6" + b"zz"
    assert content[_CHUNK - 1] == 0xE6
    data = _tgz([("l.log", content)])
    header = "--- l.log ---\n"
    budget = 100

    got = await _extract(data, budget, monkeypatch)

    assert got.text == header + "é" * (budget - len(header))
    assert got.truncated is True
    assert _full_walk(data) == header + content.decode("latin-1")


def test_a_short_stream_ends_the_read_and_keeps_the_held_bytes():
    """tarfile raises on a member shorter than its header says, so the walk never reaches
    this path; the guard is there so a short read ends instead of spinning. A stream
    that ends inside a character, with the member's size still unread: a held tail that
    can begin no character is read as Latin-1 (a CESU-8 lead and its first byte), one
    that can is dropped."""
    assert _tgz_child._read_member(io.BytesIO(b"a\xed\xa0"), 10, 100) == "a\u00ed\u00a0"
    assert _tgz_child._read_member(io.BytesIO(b"a\xe6"), 10, 100) == "a"


# --- What the read holds ---


def test_a_member_cut_by_the_budget_is_read_in_memory_bounded_by_the_budget():
    """A member of 4.8 MB of four-byte characters, cut by the default budget: the walk
    holds the budget's characters and a chunk or two, not the member."""
    data = _tgz([("wide.log", "\U0001f600".encode() * 1_200_000)])

    tracemalloc.start()
    try:
        text = walk(data, 80_000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(text) == 80_001
    # The 80,001 characters take 320 KB as a str, and the text is copied once or twice
    # on the way out; the member read whole would take over 9 MB.
    assert peak < 2 * 1024 * 1024
