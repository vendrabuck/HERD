"""Shared fixtures for the integration service's unit tests.

Webhook registration and delivery resolve the destination host
(app/services/destination.py). Unit tests never touch DNS: this autouse fixture
replaces the resolver with one that answers a fixed public address for every
host, and clears WEBHOOK_ALLOWED_HOSTS. A test that needs another answer
replaces `destination.resolver` itself.

Webhook signing keys live in the secrets service (issue #1106). Unit tests never
reach it: the autouse `fake_secrets` fixture installs FakeSecretsService in place
of the transport app/services/signing_keys.py calls, so every request the module
builds is answered in memory, and a test reads or breaks the fake through the
fixture. tests/test_webhook_signing_keys.py checks the module against the real
transport.
"""

import uuid

import httpx
import pytest
from app.config import settings
from app.services import destination, signing_keys
from herd_common.internal_client import InternalTokenAuth

PUBLIC_TEST_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def _public_destination_resolver(monkeypatch):
    monkeypatch.setattr(destination, "resolver", lambda _host: [PUBLIC_TEST_ADDRESS])
    monkeypatch.setattr(settings, "webhook_allowed_hosts", "")


class FakeSecretsService:
    """An in-memory stand-in for the secrets service's three internal routes that
    app/services/signing_keys.py calls (issues #1106 and #1650), installed in place
    of `signing_keys.call_service` for every test. It keeps the real service's
    answers, each 403 without the configured internal token: `POST
    /internal/secrets` (201 with the new id, 409 on a taken name, 422 unless
    `managed_by` is `integration` and the secret has that manager's shape: a name
    starting with `webhook-signing-key-`, type `token`, data with exactly the key
    `hmac_key`), `GET /internal/secrets/{id}/value` (404 `Secret not found` for an
    unknown id, else `{id, name, data, managed_by}`), and `DELETE
    /internal/secrets/{id}` (422 unless the `managed_by` parameter is
    `integration`, 404 `Secret not found` for an unknown id, 409 `secret_in_use`
    for a key named in `in_use`, 409 not-managed for a key named in `unmanaged`,
    else 204).

    `down` names methods that raise `httpx.ConnectError`; `answer` maps a method to
    a status code (and optional raw body) answered instead; `failing_reads` names
    key ids whose read answers 503; `in_use` names key ids whose delete answers
    409 `secret_in_use` in the real service's shape, with the ids and names of the
    hypervisors in `in_use_hypervisors` (one by default), as it does while a
    hypervisor references the secret (OPS-SECRET-13); `unmanaged` names key ids the
    real service would hold as not managed by integration. `calls` records each
    call as (method, path, auth), and `params` the query parameters and `timeouts`
    the timeout of each, in the same order.
    `put(value, subscription_id)` stores a key under that subscription's key name
    (the name a registration gives it, which every read checks) and returns its id.
    """

    def __init__(self) -> None:
        self.data: dict[uuid.UUID, dict] = {}
        self.names: dict[uuid.UUID, str] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.down: set[str] = set()
        self.answer: dict[str, tuple[int, bytes | None]] = {}
        self.failing_reads: set[uuid.UUID] = set()
        self.in_use: set[uuid.UUID] = set()
        self.in_use_hypervisors: list[tuple[str, str]] = [("h-1", "pve-01")]
        self.unmanaged: set[uuid.UUID] = set()
        self.params: list[dict | None] = []
        self.timeouts: list[float] = []

    def put(self, value: str, subscription_id: uuid.UUID, *, name: str | None = None) -> uuid.UUID:
        key_id = uuid.uuid4()
        self.data[key_id] = {signing_keys.SIGNING_KEY_FIELD: value}
        self.names[key_id] = name or signing_keys.signing_key_name(subscription_id)
        return key_id

    async def __call__(self, base_url, method, path, *, json_body=None, params=None, timeout, auth):
        assert base_url == settings.secrets_service_url
        self.calls.append((method, path, auth))
        self.params.append(params)
        self.timeouts.append(timeout)
        request = httpx.Request(method, f"{base_url}{path}")
        if method in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if method in self.answer:
            code, raw = self.answer[method]
            return httpx.Response(code, content=raw or b"{}", request=request)
        if not path.startswith("/internal/secrets"):
            raise AssertionError(f"unexpected secrets call {method} {path}")
        if not isinstance(auth, InternalTokenAuth) or auth.token != settings.internal_api_token:
            return httpx.Response(403, json={"detail": "Invalid internal token"}, request=request)
        if method == "POST" and path == "/internal/secrets":
            shaped = (
                json_body.get("managed_by") == "integration"
                and json_body.get("name", "").startswith("webhook-signing-key-")
                and json_body.get("type") == "token"
                and set(json_body.get("data", {})) == {"hmac_key"}
            )
            if not shaped:
                return httpx.Response(422, json={"detail": []}, request=request)
            if json_body["name"] in self.names.values():
                return httpx.Response(409, json={"detail": "taken"}, request=request)
            key_id = uuid.uuid4()
            self.data[key_id] = dict(json_body["data"])
            self.names[key_id] = json_body["name"]
            return httpx.Response(
                201, json={"id": str(key_id), "name": json_body["name"]}, request=request
            )
        if method == "GET" and path.startswith("/internal/secrets/"):
            key_id = uuid.UUID(path.split("/")[3])
            if key_id in self.failing_reads:
                return httpx.Response(503, json={"detail": "unavailable"}, request=request)
            if key_id not in self.data:
                return httpx.Response(404, json={"detail": "Secret not found"}, request=request)
            body = {
                "id": str(key_id),
                "name": self.names[key_id],
                "data": self.data[key_id],
                "managed_by": None if key_id in self.unmanaged else "integration",
            }
            return httpx.Response(200, json=body, request=request)
        if method == "DELETE" and path.startswith("/internal/secrets/"):
            if params != {"managed_by": "integration"}:
                return httpx.Response(422, json={"detail": []}, request=request)
            key_id = uuid.UUID(path.split("/")[3])
            if key_id not in self.data:
                return httpx.Response(404, json={"detail": "Secret not found"}, request=request)
            if key_id in self.unmanaged:
                return httpx.Response(
                    409,
                    json={"detail": "This secret is not managed by the calling service"},
                    request=request,
                )
            if key_id in self.in_use:
                return httpx.Response(
                    409,
                    json={
                        "detail": {
                            "error": "secret_in_use",
                            "hypervisor_ids": [h_id for h_id, _ in self.in_use_hypervisors],
                            "hypervisor_names": [name for _, name in self.in_use_hypervisors],
                        }
                    },
                    request=request,
                )
            self.data.pop(key_id)
            self.names.pop(key_id, None)
            return httpx.Response(204, request=request)
        raise AssertionError(f"unexpected secrets call {method} {path}")


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch) -> FakeSecretsService:
    fake = FakeSecretsService()
    monkeypatch.setattr(signing_keys, "call_service", fake)
    return fake
