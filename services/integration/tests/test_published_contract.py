"""The published /api/v1 contract matches the running service (INTEG-VERSION-4).

`docs/api/v1-openapi.json` is the document external clients read; the service
generates its own from its routes. The two must be equal in everything but three
pieces of prose: each operation's `description` (the published one is shortened),
`info.title`, and `info.description`. Everything else is compared: the `openapi`
release, `info.version`, every operation (operation id, summary, tags, parameters,
request body, every response with its status code, description, and schema,
security), and every component, field descriptions and FastAPI's own validation
error schemas included. So a route that answers another status, drops its response
model, or changes a schema cannot ship while the published document still promises
the old shape.

Refresh: with `HERD_UPDATE_OPENAPI_SNAPSHOTS=1` (the variable the contract suite's
snapshot refresh reads) the module's fixture first rewrites the published file from
the generated document, keeping the published operation descriptions, `info.title`,
and `info.description` (an operation the file does not hold yet takes its generated
description), and the tests then compare as usual. Review the diff before
committing it. Every assertion that compares the two documents names the command.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest
from app.main import app

_PUBLISHED = Path(__file__).resolve().parents[3] / "docs" / "api" / "v1-openapi.json"
_METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}
_INFO_PROSE = ("title", "description")
UPDATE = os.getenv("HERD_UPDATE_OPENAPI_SNAPSHOTS") == "1"
REFRESH_COMMAND = (
    "cd services/integration && "
    "HERD_UPDATE_OPENAPI_SNAPSHOTS=1 uv run pytest tests/test_published_contract.py"
)
STALE = (
    "docs/api/v1-openapi.json does not match the service's generated document "
    "(INTEG-VERSION-4). If the API change is intended, refresh the file with "
    f"`{REFRESH_COMMAND}` and review the diff"
)


def _operations(document: dict) -> dict[tuple[str, str], dict]:
    """Every operation of the document, keyed by (path, method)."""
    return {
        (path, method): operation
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if method in _METHODS
    }


def _without_prose(document: dict) -> dict:
    """The document without the three pieces of prose the comparison leaves out."""
    stripped = copy.deepcopy(document)
    for key in _INFO_PROSE:
        stripped["info"].pop(key, None)
    for operation in _operations(stripped).values():
        operation.pop("description", None)
    return stripped


def refreshed(generated: dict, published: dict) -> dict:
    """The generated document with the published prose put back: each operation the
    published file holds keeps its published `description` (or its lack of one),
    and `info.title` and `info.description` stay the published ones."""
    document = copy.deepcopy(generated)
    for key in _INFO_PROSE:
        document["info"].pop(key, None)
        if key in published["info"]:
            document["info"][key] = published["info"][key]
    kept = _operations(published)
    for key, operation in _operations(document).items():
        if key not in kept:
            continue
        operation.pop("description", None)
        if "description" in kept[key]:
            operation["description"] = kept[key]["description"]
    return document


def serialized(document: dict) -> str:
    """The published file's own form: two-space indent, sorted keys, final newline."""
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


@pytest.fixture(scope="module")
def documents() -> tuple[dict, dict]:
    generated = app.openapi()
    if UPDATE:
        published = json.loads(_PUBLISHED.read_text(encoding="utf-8"))
        _PUBLISHED.write_text(serialized(refreshed(generated, published)), encoding="utf-8")
    return generated, json.loads(_PUBLISHED.read_text(encoding="utf-8"))


def test_the_published_document_differs_from_the_generated_one_only_in_its_prose(documents):
    generated, published = documents
    assert _without_prose(generated) == _without_prose(published), STALE


def test_the_published_document_names_the_served_openapi_release_and_contract_version(
    documents,
):
    generated, published = documents
    assert published["openapi"] == generated["openapi"], STALE
    assert published["info"]["version"] == generated["info"]["version"], STALE


def test_both_documents_hold_the_same_operations(documents):
    generated, published = documents
    assert sorted(_operations(generated)) == sorted(_operations(published)), STALE
    # A guard over two empty documents would prove nothing: the facade and the
    # webhook routes are all there.
    assert len(_operations(generated)) == 13, (
        "the service no longer serves the 13 /api/v1 operations this test was written "
        "for; a refresh does not change this count, update it with the routes"
    )


def test_every_operation_is_published_exactly_as_the_service_serves_it(documents):
    generated, published = (_operations(_without_prose(d)) for d in documents)
    differing = sorted(key for key in generated if generated[key] != published.get(key))
    assert differing == [], f"{STALE}; these operations differ: {differing}"


def test_every_component_schema_is_published(documents):
    generated, published = documents
    assert generated["components"] == published["components"], STALE


def test_the_published_file_is_in_the_form_a_refresh_writes(documents):
    """A refresh of an up-to-date file changes no byte, so the diff a refresh leaves
    is only what drifted."""
    generated, published = documents
    assert serialized(refreshed(generated, published)) == _PUBLISHED.read_text(encoding="utf-8"), (
        STALE
    )


def test_a_refresh_keeps_the_published_prose_and_takes_everything_else_from_the_service():
    """Each case of the refresh: an operation with a published description keeps it,
    one published without a description stays without, a new operation takes its
    generated one, an operation the service dropped is dropped, and every other key
    (the version, a schema, a status) is the generated one."""

    def _op(description: str | None, status: str) -> dict:
        op = {"operationId": "op", "responses": {status: {"description": "OK"}}}
        if description is not None:
            op["description"] = description
        return op

    generated = {
        "openapi": "3.1.0",
        "info": {"title": "Generated", "description": "Generated text", "version": "1.1.0"},
        "paths": {
            "/a": {"get": _op("long generated a", "200"), "parameters": []},
            "/b": {"post": _op("long generated b", "201")},
            "/new": {"get": _op("generated new", "200")},
        },
        "components": {"schemas": {"S": {"type": "object"}}},
    }
    published = {
        "openapi": "3.0.0",
        "info": {"title": "Published", "description": "Published text", "version": "1.0.0"},
        "paths": {
            "/a": {"get": _op("short a", "200"), "parameters": []},
            "/b": {"post": _op(None, "200")},
            "/gone": {"delete": _op("short gone", "204")},
        },
        "components": {"schemas": {"S": {"type": "string"}}},
    }

    result = refreshed(generated, published)

    assert result == {
        "openapi": "3.1.0",
        "info": {"title": "Published", "description": "Published text", "version": "1.1.0"},
        "paths": {
            "/a": {"get": _op("short a", "200"), "parameters": []},
            "/b": {"post": _op(None, "201")},
            "/new": {"get": _op("generated new", "200")},
        },
        "components": {"schemas": {"S": {"type": "object"}}},
    }
    assert refreshed(generated, result) == result
    assert generated["paths"]["/a"]["get"]["description"] == "long generated a"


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
    documents for a route that declares none. This reads the generated document
    only, so a refresh does not change it: the route itself must."""
    generated, _ = documents
    responses = generated["paths"][path][method]["responses"]
    success = [code for code in responses if code.startswith("2")]
    assert success == [status], f"{method.upper()} {path} documents {success}"
    content = responses[status].get("content")
    if status == "204":
        assert content is None, f"{method.upper()} {path} documents a body for its 204"
    else:
        assert content["application/json"]["schema"] != {}, (
            f"{method.upper()} {path} documents no response model"
        )
