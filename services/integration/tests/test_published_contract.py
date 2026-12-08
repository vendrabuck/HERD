"""The published /api/v1 contract matches the running service (INTEG-VERSION-4).

`docs/api/v1-openapi.json` is the document external clients read; the service
generates its own from its routes. Every machine-readable part of each operation
(operation id, tags, parameters, request body, every response with its status code
and schema, security) and every component schema must be equal in the two, so a
route that answers another status, drops its response model, or changes a schema
cannot ship while the published document still promises the old shape. Only the
prose is left out: the operations' `description` (the published one is shortened)
and `info.title` and `info.description`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.main import app

_PUBLISHED = Path(__file__).resolve().parents[3] / "docs" / "api" / "v1-openapi.json"
_PROSE_KEYS = {"description"}
_METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}


def _machine_readable(document: dict) -> dict:
    """Every operation without its prose, keyed by (path, method)."""
    return {
        (path, method): {k: v for k, v in operation.items() if k not in _PROSE_KEYS}
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if method in _METHODS
    }


@pytest.fixture(scope="module")
def documents() -> tuple[dict, dict]:
    return app.openapi(), json.loads(_PUBLISHED.read_text(encoding="utf-8"))


def test_both_documents_hold_the_same_operations(documents):
    generated, published = documents
    assert sorted(_machine_readable(generated)) == sorted(_machine_readable(published))
    # A guard over two empty documents would prove nothing: the facade and the
    # webhook routes are all there.
    assert len(_machine_readable(generated)) == 13


def test_every_operation_is_published_exactly_as_the_service_serves_it(documents):
    generated, published = (_machine_readable(d) for d in documents)
    differing = sorted(key for key in generated if generated[key] != published.get(key))
    assert differing == [], (
        "these operations differ from docs/api/v1-openapi.json beyond their description: "
        f"{differing}"
    )


@pytest.mark.parametrize(
    "path,method,status",
    [
        ("/reservations", "post", "201"),
        ("/reservations", "get", "200"),
        ("/reservations/{reservation_id}", "get", "200"),
        ("/reservations/{reservation_id}", "delete", "204"),
        ("/reservations/{reservation_id}/release", "put", "200"),
        ("/webhooks", "post", "201"),
        ("/webhooks", "get", "200"),
        ("/webhooks/{webhook_id}", "get", "200"),
        ("/webhooks/{webhook_id}", "patch", "200"),
        ("/webhooks/{webhook_id}", "delete", "204"),
        ("/webhooks/{webhook_id}/deliveries", "get", "200"),
    ],
)
def test_each_operation_promises_its_success_status_and_shape(documents, path, method, status):
    """The success answer each operation documents: a 204 promises no body, every
    other a schema (the route's response model), never the empty one FastAPI
    documents for a route that declares none."""
    generated, _ = documents
    responses = generated["paths"][path][method]["responses"]
    success = [code for code in responses if code.startswith("2")]
    assert success == [status]
    content = responses[status].get("content")
    if status == "204":
        assert content is None
    else:
        assert content["application/json"]["schema"] != {}


def test_every_component_schema_is_published(documents):
    generated, published = documents
    assert generated["components"] == published["components"]
