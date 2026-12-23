"""Tests for the inventory summary fetcher."""

import logging

import httpx
import pytest
from app.services.inventory_client import (
    InventorySummary,
    InventoryUnavailableError,
    fetch_inventory_summary,
)

TPL_1 = "11111111-1111-1111-1111-111111111111"
TPL_2 = "22222222-2222-2222-2222-222222222222"


def test_summary_prompt_block_sorted():
    s = InventorySummary({"Bravo": 2, "Alpha": 5})
    block = s.to_prompt_block()
    assert block.splitlines() == [
        "- Alpha: 5 available",
        "- Bravo: 2 available",
    ]


def test_summary_prompt_block_empty():
    s = InventorySummary({})
    assert s.to_prompt_block() == "(no templates available)"


def test_summary_template_names():
    s = InventorySummary({"Alpha": 1, "Bravo": 0})
    assert s.template_names == {"Alpha", "Bravo"}


def test_summary_prompt_block_includes_vendor_model_when_known():
    s = InventorySummary(
        template_counts={"EX4300 Series": 3, "Generic": 1},
        template_identity={
            "EX4300 Series": ("Juniper Networks", "EX4300"),
            "Generic": ("unknown", "unknown"),
        },
    )
    block = s.to_prompt_block()
    assert "- EX4300 Series (Juniper Networks EX4300): 3 available" in block
    # Generic falls through to the bare format because vendor/model are unknown
    assert "- Generic: 1 available" in block


@pytest.mark.asyncio
async def test_fetch_inventory_summary_aggregates_counts(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/templates"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": TPL_1,
                            "name": "EX3400",
                            "vendor": "Juniper Networks",
                            "model": "EX3400",
                        },
                        {
                            "id": TPL_2,
                            "name": "Ubuntu Client",
                            "vendor": "Canonical",
                            "model": "Ubuntu",
                        },
                    ],
                    "total": 2,
                    "skip": 0,
                    "limit": 500,
                },
            )
        if request.url.path.endswith("/devices"):
            tid = request.url.params.get("template_id")
            total = 5 if tid == TPL_1 else 2
            return httpx.Response(
                200,
                json={"items": [], "total": total, "skip": 0, "limit": 1},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    real_client = httpx.AsyncClient

    class PatchedAsync(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.inventory_client.httpx.AsyncClient", PatchedAsync)

    summary = await fetch_inventory_summary("test-token")
    assert summary.template_counts == {"EX3400": 5, "Ubuntu Client": 2}
    assert summary.template_identity == {
        "EX3400": ("Juniper Networks", "EX3400"),
        "Ubuntu Client": ("Canonical", "Ubuntu"),
    }


def _patch_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    class PatchedAsync(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.inventory_client.httpx.AsyncClient", PatchedAsync)


@pytest.mark.asyncio
async def test_fetch_inventory_summary_raises_on_templates_5xx(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/templates"):
            return httpx.Response(503, json={"detail": "inventory down"})
        return httpx.Response(404)

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_inventory_summary("token")
    assert exc.value.operation == "summary"
    assert exc.value.error_class == "HTTPStatusError"
    assert exc.value.status_code in (500, 503)
    # Issue #1036: the error never carries the internal URL.
    assert "inventory:8000" not in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_inventory_summary_raises_on_devices_5xx(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/templates"):
            return httpx.Response(
                200,
                json={
                    "items": [{"id": TPL_1, "name": "PA"}],
                    "total": 1,
                    "skip": 0,
                    "limit": 500,
                },
            )
        if request.url.path.endswith("/devices"):
            return httpx.Response(500, json={"detail": "db blip"})
        return httpx.Response(404)

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_inventory_summary("token")
    assert exc.value.operation == "summary"
    assert exc.value.error_class == "HTTPStatusError"
    assert exc.value.status_code in (500, 503)
    # Issue #1036: the error never carries the internal URL.
    assert "inventory:8000" not in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_inventory_summary_raises_on_auth_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token"})

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_inventory_summary("bad-token")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_fetch_available_devices_short_circuits_on_zero_count():
    from app.services.inventory_client import fetch_available_devices

    assert await fetch_available_devices("token", TPL_1, 0) == []
    assert await fetch_available_devices("token", TPL_1, -5) == []


@pytest.mark.asyncio
async def test_fetch_available_devices_raises_on_5xx(monkeypatch):
    from app.services.inventory_client import fetch_available_devices

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_available_devices("token", TPL_1, 2)
    assert exc.value.operation == "candidates"
    assert exc.value.status_code == 503
    assert "inventory:8000" not in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_available_devices_transport_error_is_inventory_unavailable(monkeypatch):
    """Issue #1035: a transport failure is the same typed error (status None),
    not a raw httpx exception that would surface as a 500."""
    from app.services.inventory_client import fetch_available_devices

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused to http://inventory:8000", request=request)

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_available_devices("token", TPL_1, 2)
    assert exc.value.error_class == "ConnectError"
    assert exc.value.status_code is None
    assert "inventory:8000" not in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_inventory_summary_non_json_body_is_inventory_unavailable(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>proxy error</html>")

    _patch_transport(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_inventory_summary("token")
    assert exc.value.error_class == "UpstreamBodyUnusable"


@pytest.mark.asyncio
async def test_fetch_inventory_summary_forwards_bearer_header(monkeypatch):
    seen_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization", ""))
        if request.url.path.endswith("/templates"):
            return httpx.Response(
                200,
                json={"items": [], "total": 0, "skip": 0, "limit": 500},
            )
        return httpx.Response(404)

    _patch_transport(monkeypatch, handler)
    await fetch_inventory_summary("abc.def.ghi")
    assert seen_headers == ["Bearer abc.def.ghi"]


def _summary_handler(devices_answer):
    """Inventory with one template whose `/devices` read answers `devices_answer`."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/templates"):
            return httpx.Response(
                200,
                json={
                    "items": [{"id": TPL_1, "name": "PA"}],
                    "total": 1,
                    "skip": 0,
                    "limit": 500,
                },
            )
        if request.url.path.endswith("/devices"):
            return devices_answer
        return httpx.Response(404)

    return handler


# `/devices` answers whose `total` is not a JSON integer at or above 0
# (`is_page_total`): before issue #1990, `int()` made 1 of `true`, 5 of `"5"` and of
# `5.9`, kept `-1`, and made 0 of an absent `total`.
_UNUSABLE_DEVICE_COUNTS = {
    "true": {"json": {"items": [], "total": True}},
    "false": {"json": {"items": [], "total": False}},
    "string": {"json": {"items": [], "total": "5"}},
    "float": {"json": {"items": [], "total": 5.0}},
    "fraction": {"json": {"items": [], "total": 5.9}},
    "negative": {"json": {"items": [], "total": -1}},
    "null": {"json": {"items": [], "total": None}},
    "absent": {"json": {"items": []}},
    "not-json": {"text": "<html>upstream-marker-1990</html>"},
    "not-an-object": {"json": [3]},
    "nan": {"content": b'{"total": NaN}'},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_UNUSABLE_DEVICE_COUNTS))
async def test_a_device_count_that_is_not_a_json_integer_at_or_above_zero_is_unavailable(
    monkeypatch, caplog, case
):
    """AI-GEN-3, issue #1990: the summary uses a template's `total` only when
    `is_page_total` holds; any other answer raises `InventoryUnavailableError`
    (class `UpstreamBodyUnusable`, no status), never a count in the prompt."""
    caplog.set_level("DEBUG")
    answer = httpx.Response(200, **_UNUSABLE_DEVICE_COUNTS[case])
    _patch_transport(monkeypatch, _summary_handler(answer))
    with pytest.raises(InventoryUnavailableError) as exc:
        await fetch_inventory_summary("token")
    assert (exc.value.operation, exc.value.error_class, exc.value.status_code) == (
        "summary",
        "UpstreamBodyUnusable",
        None,
    )
    assert "upstream-marker-1990" not in str(exc.value)
    assert "upstream-marker-1990" not in caplog.text
    (record,) = [r for r in caplog.records if r.getMessage() == "inventory_unavailable"]
    assert (record.levelno, record.error_class) == (logging.WARNING, "UpstreamBodyUnusable")


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [0, 3])
async def test_a_device_count_at_or_above_zero_is_the_templates_count(monkeypatch, total):
    """The other side of the boundary: 0 and a positive JSON integer are kept."""
    answer = httpx.Response(200, json={"items": [], "total": total, "skip": 0, "limit": 1})
    _patch_transport(monkeypatch, _summary_handler(answer))
    summary = await fetch_inventory_summary("token")
    assert summary.template_counts == {"PA": total}
