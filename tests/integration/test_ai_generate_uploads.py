"""POST /api/ai/generate with uploads, through the gateway, on the AI mock stack (issue #1408).

Before the AI mock, every stack that decides a result configured no AI provider, so
the route answered 503 before it read a byte of an upload: the multipart read, the
per-file and count caps, and the capped PDF reader child (issue #1202) had run only
in unit tests with the route's dependencies stubbed. Here the multipart read, the
caps, and the capped PDF child run in the built ai-orchestrator image, against the
real inventory and cabling, with the mock answering the model call at once; the
container memory limit itself is never reached, and the tests assert the container
did not restart:

- an honest PDF and an honest tgz are read in the container and their text reaches
  the provider: the mock's `notes` names each file and echoes the `HERDMARK-...`
  token written into it, and `file_summaries` carries what the reader extracted;
- a hostile PDF (a predictor row of a thousand million bytes) ends with the reader's
  memory refusal, and a hostile tgz (one member past the entry ceiling) with its
  entry refusal, each the fixed 400 detail;
- since issue #1409 every tgz is read in its own capped child, which imports the
  shared tar reader from the image's installed packages under an isolated
  interpreter: an honest tgz reads, a tgz past each other kind of code ceiling (a
  sparse member, the pax global headers, the decompressed bytes) and one that is not
  gzip each come back from the child with their fixed detail, and an honest tar.gz
  reads after them;
- a tgz member of four-byte characters longer than the character budget is cut at
  the budget's characters exactly and marked truncated (issue #1648);
- one file at the per-file cap is read, one byte more is refused before it is
  buffered, and a file past the count cap is refused before any is read. The
  aggregate cap (count cap times per-file cap) cannot be passed through this route
  without passing one of those two first, so no test here reaches it; the unit
  suite drives it with lowered settings;
- the ai-orchestrator container neither restarted nor was replaced across any of
  the refusals (same container id, restart count, and start time).

Runs only on the AI mock stack (_ai_helpers.require_ai_mock): on a stack with a real
provider the answers are a model's, and on one with none the route is a 503.

What the proposal holds depends on the inventory only through one fact: the mock
proposes one device of the first template, in sorted order, with an available device,
whatever earlier tests left behind. The tests assert that the proposal resolves to a
device, not which template it names, and the generator resolves a template with the
same inventory read (AVAILABLE, DUT only) the mock's count came from, so leftovers
cannot change the outcome. A test that expects a proposal takes `fresh_device`, so at
least one template has an available device; with none the route would answer 409
before calling the mock. The expected `notes` come from the mock's own
`topology_notes`, so the format is written once.
"""

from __future__ import annotations

import gzip
import io
import os
import subprocess
import tarfile
import uuid
import zlib

import httpx
import pytest
from _ai_helpers import ai_mock_module, require_ai_mock

pytestmark = pytest.mark.asyncio

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The route's caps, as the stack was started with them (compose defaults unless the
# environment or .env, which conftest loads, sets them).
MAX_FILE_BYTES = int(os.getenv("UPLOAD_MAX_FILE_BYTES") or 5 * 1024 * 1024)
MAX_FILES = int(os.getenv("UPLOAD_MAX_FILES") or 5)
MAX_EXTRACTED_CHARS = int(os.getenv("UPLOAD_MAX_EXTRACTED_CHARS") or 80_000)

# Fixed refusal details, hand-mirrored from
# services/ai-orchestrator/app/services/extractor.py and app/routes/generate.py.
PDF_MEMORY_DETAIL = (
    "The PDF needs more memory to read than the reader allows; nothing was extracted"
)
TGZ_ENTRY_LIMIT_DETAIL = "The tgz archive has more than 10000 entries; nothing was extracted"
MAX_TGZ_ENTRIES = 10_000
TGZ_SPARSE_DETAIL = (
    "The tgz archive has a sparse member, which is not supported; nothing was extracted"
)
TGZ_GLOBAL_HEADER_DETAIL = (
    "The tgz archive has more than 4096 bytes of pax global headers; nothing was extracted"
)
TGZ_BYTES_DETAIL = (
    "The tgz archive extends past 104857600 bytes uncompressed; nothing was extracted"
)
TGZ_UNREADABLE_DETAIL = "Failed to read tgz archive (ReadError)"


# --- Building the uploads ------------------------------------------------------------


def _pdf(objects: list[bytes]) -> bytes:
    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    out += b"startxref\n%d\n%%%%EOF\n" % table
    return bytes(out)


def _stream(dict_body: bytes, data: bytes) -> bytes:
    return b"<<" + dict_body + b" /Length %d>>\nstream\n" % len(data) + data + b"\nendstream"


def _one_page_pdf(content: bytes) -> bytes:
    """Catalog, page tree, Helvetica, the content stream, and the page."""
    return _pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            content,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font "
            b"<< /F1 3 0 R >> >> /Contents 4 0 R >>",
        ]
    )


def honest_pdf(marker: str) -> bytes:
    text = b"BT /F1 12 Tf 72 720 Td (" + marker.encode() + b") Tj ET"
    return _one_page_pdf(_stream(b"/Filter /FlateDecode", zlib.compress(text)))


def hostile_pdf() -> bytes:
    """The unit table's `png-predictor-huge-columns` shape (services/ai-orchestrator/
    tests/_pdf_builders.py): a PNG predictor row of 10^9 bytes, refused for memory."""
    return _one_page_pdf(
        _stream(
            b"/Filter /FlateDecode /DecodeParms << /Predictor 12 /Columns 1000000000 >>",
            zlib.compress(bytes(10)),
        )
    )


def _tgz(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def honest_tgz(marker: str) -> bytes:
    return _tgz([("show-tech/version.txt", f"uptime 3 days\n{marker}\n".encode())])


def hostile_tgz() -> bytes:
    return _tgz([(f"empty-{i}.txt", b"") for i in range(MAX_TGZ_ENTRIES + 1)])


def _tar_record(name: str, data: bytes, type_: bytes = tarfile.REGTYPE, size=None) -> bytes:
    """One raw tar record: a GNU header declaring `size` (default: the data's length),
    then the data padded to a block."""
    info = tarfile.TarInfo(name)
    info.type = type_
    info.size = len(data) if size is None else size
    return info.tobuf(format=tarfile.GNU_FORMAT) + data + b"\0" * (-len(data) % 512)


_TGZ_NOTES = _tar_record("notes.txt", b"hello")

# One small upload past each kind of the tgz walk's code ceilings other than the entry
# ceiling (tested above), and one that is not gzip at all; each detail is fixed.
TGZ_REFUSALS = {
    "sparse-member": (
        gzip.compress(_tar_record("s.bin", b"", tarfile.GNUTYPE_SPARSE) + _TGZ_NOTES + bytes(1024)),
        TGZ_SPARSE_DETAIL,
    ),
    "global-headers": (
        gzip.compress(
            _tar_record("pax_global_header", b"5000 comment=" + b"c" * 4986 + b"\n", b"g")
            + _TGZ_NOTES
            + bytes(1024)
        ),
        TGZ_GLOBAL_HEADER_DETAIL,
    ),
    "decompressed-bytes": (
        gzip.compress(_tar_record("big.bin", b"", size=1024 * 1024 * 1024) + bytes(1024)),
        TGZ_BYTES_DETAIL,
    ),
    "not-gzip": (b"not a real tgz", TGZ_UNREADABLE_DETAIL),
}


def _marker() -> str:
    return f"HERDMARK-{uuid.uuid4().hex[:12].upper()}"


# --- The container ---------------------------------------------------------------------


def _orchestrator_state() -> str:
    """`<container id> <restart count> <start time>` of the stack's ai-orchestrator.

    Bare `docker compose`, so COMPOSE_FILE and COMPOSE_PROJECT_NAME from the
    environment pick the stack, as for every other compose call the tests make."""
    try:
        cid = subprocess.run(
            ["docker", "compose", "ps", "-q", "ai-orchestrator"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        state = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}} {{.RestartCount}} {{.State.StartedAt}}", cid],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        pytest.fail(f"cannot read the ai-orchestrator container through docker: {exc}")
    assert cid and state.returncode == 0, (cid, state.stderr)
    return state.stdout.strip()


@pytest.fixture
def orchestrator_unchanged():
    """The ai-orchestrator container is the same one, never restarted, after the test."""
    before = _orchestrator_state()
    yield
    after = _orchestrator_state()
    assert after == before, f"ai-orchestrator restarted or was replaced: {before} then {after}"


@pytest.fixture
def on_the_mock():
    require_ai_mock()


# --- The requests ----------------------------------------------------------------------


async def _generate(
    base_url, admin_token, files: list[tuple[str, bytes, str]], prompt="herd-ai-mock upload test"
):
    async with httpx.AsyncClient(verify=False, timeout=60.0) as client:
        return await client.post(
            f"{base_url}/ai/generate",
            data={"prompt": prompt},
            files=[("files", f) for f in files],
            headers={"Authorization": f"Bearer {admin_token}"},
        )


def _assert_scripted_proposal(resp: httpx.Response, files: list[str], markers: list[str]) -> dict:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["purpose"] == "herd-ai-mock topology"
    assert body["edges"] == [] and body["elements"] == []
    [device] = body["devices"]
    assert device["role"] == "mock-device-1"
    assert device["device"] and device["device"]["id"], "the proposal was not resolved"
    assert body["notes"] == ai_mock_module().topology_notes(files, markers)
    assert [s["filename"] for s in body["file_summaries"]] == files
    return body


async def test_an_honest_pdf_is_read_in_the_container_and_reaches_the_provider(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    marker = _marker()
    resp = await _generate(
        base_url, admin_token, [("honest.pdf", honest_pdf(marker), "application/pdf")]
    )
    body = _assert_scripted_proposal(resp, ["honest.pdf"], [marker])
    [summary] = body["file_summaries"]
    assert summary["chars"] >= len(marker) and summary["truncated"] is False


async def test_an_honest_tgz_and_a_text_file_are_read_and_reach_the_provider(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    tgz_marker, txt_marker = _marker(), _marker()
    resp = await _generate(
        base_url,
        admin_token,
        [
            ("bundle.tgz", honest_tgz(tgz_marker), "application/gzip"),
            ("notes.txt", f"see {txt_marker}".encode(), "text/plain"),
        ],
    )
    body = _assert_scripted_proposal(resp, ["bundle.tgz", "notes.txt"], [tgz_marker, txt_marker])
    assert all(s["chars"] > 0 and s["truncated"] is False for s in body["file_summaries"])


async def test_a_generate_without_files_gets_the_scripted_proposal(
    on_the_mock, base_url, admin_token, fresh_device
):
    resp = await _generate(base_url, admin_token, [])
    body = _assert_scripted_proposal(resp, [], [])
    assert body["file_summaries"] == []


async def test_a_generate_on_a_model_that_refuses_a_forced_choice_gets_the_proposal(
    on_the_mock, base_url, admin_token, fresh_device
):
    """Issue #1950 (AI-PROV-21): the prompt asks the mock to refuse the forced tool
    choice with the 400 Anthropic documents for Claude Opus 5.5 and its siblings; the
    service asks again under a tool choice of auto and answers the same proposal."""
    resp = await _generate(
        base_url, admin_token, [], prompt="herd-ai-mock upload test herd-ai-mock:refuse-forced"
    )
    body = _assert_scripted_proposal(resp, [], [])
    assert body["file_summaries"] == []


async def test_a_hostile_pdf_ends_with_the_memory_refusal_and_the_service_stays_up(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    resp = await _generate(
        base_url, admin_token, [("hostile.pdf", hostile_pdf(), "application/pdf")]
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": PDF_MEMORY_DETAIL}
    # The reader slot came back and the service answers the next read.
    marker = _marker()
    again = await _generate(
        base_url, admin_token, [("after.pdf", honest_pdf(marker), "application/pdf")]
    )
    _assert_scripted_proposal(again, ["after.pdf"], [marker])


async def test_a_tgz_past_the_entry_ceiling_is_refused(
    on_the_mock, base_url, admin_token, orchestrator_unchanged
):
    resp = await _generate(base_url, admin_token, [("many.tgz", hostile_tgz(), "application/gzip")])
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": TGZ_ENTRY_LIMIT_DETAIL}


@pytest.mark.parametrize(("data", "detail"), TGZ_REFUSALS.values(), ids=TGZ_REFUSALS)
async def test_each_kind_of_tgz_refusal_comes_back_from_the_reader_child(
    on_the_mock, base_url, admin_token, data, detail, orchestrator_unchanged
):
    resp = await _generate(base_url, admin_token, [("refused.tgz", data, "application/gzip")])
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": detail}


async def test_an_honest_tar_gz_reads_after_the_tgz_refusals(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    """Every refused tgz gave its reader slot back: a tar.gz reads, its text exactly
    what the walk yields for its one member."""
    for data, _detail in TGZ_REFUSALS.values():
        await _generate(base_url, admin_token, [("refused.tgz", data, "application/gzip")])
    marker = _marker()
    resp = await _generate(
        base_url, admin_token, [("bundle.tar.gz", honest_tgz(marker), "application/gzip")]
    )
    body = _assert_scripted_proposal(resp, ["bundle.tar.gz"], [marker])
    [summary] = body["file_summaries"]
    expected = f"--- show-tech/version.txt ---\nuptime 3 days\n{marker}\n"
    assert summary["chars"] == len(expected) and summary["truncated"] is False


async def test_a_tgz_of_wide_characters_is_cut_at_the_character_budget(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    """Issue #1648: a member of 1,200,000 four-byte characters, then a short text
    member, in the built image's tgz child. The member is read by characters, so the
    file is the budget's characters exactly and marked truncated; before, it was read to
    a byte count and came back a quarter of the budget, not truncated."""
    assert MAX_EXTRACTED_CHARS < 1_200_000, "the wide member must pass the budget"
    marker = _marker()
    wide = f"{marker}\n".encode() + "\U0001f600".encode() * 1_200_000
    data = _tgz([("logs/wide.log", wide), ("logs/notes.txt", b"after the wide log\n")])
    assert len(data) < MAX_FILE_BYTES

    resp = await _generate(base_url, admin_token, [("wide.tgz", data, "application/gzip")])

    body = _assert_scripted_proposal(resp, ["wide.tgz"], [marker])
    assert body["file_summaries"] == [
        {"filename": "wide.tgz", "chars": MAX_EXTRACTED_CHARS, "truncated": True}
    ]


async def test_a_file_at_the_per_file_cap_is_read_and_one_byte_more_is_refused(
    on_the_mock, base_url, admin_token, fresh_device, orchestrator_unchanged
):
    marker = _marker()
    at_cap = (marker + " ").encode().ljust(MAX_FILE_BYTES, b"x")
    resp = await _generate(base_url, admin_token, [("at-cap.txt", at_cap, "text/plain")])
    body = _assert_scripted_proposal(resp, ["at-cap.txt"], [marker])
    assert body["file_summaries"][0]["truncated"] is True

    over = await _generate(base_url, admin_token, [("over.txt", at_cap + b"x", "text/plain")])
    assert over.status_code == 400, over.text
    assert over.json() == {"detail": f"File 'over.txt' exceeds limit of {MAX_FILE_BYTES} bytes"}


async def test_files_past_the_count_cap_are_refused(
    on_the_mock, base_url, admin_token, orchestrator_unchanged
):
    files = [(f"f{i}.txt", b"x", "text/plain") for i in range(MAX_FILES + 1)]
    resp = await _generate(base_url, admin_token, files)
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": f"Too many files: limit is {MAX_FILES}, got {MAX_FILES + 1}"}
