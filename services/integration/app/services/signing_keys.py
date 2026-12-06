"""Webhook signing keys, kept in the secrets service (issue #1106, ADR 0003).

A webhook subscription row holds only `signing_key_id`, the id of a secret in the
secrets service whose data is `{"hmac_key": <key>}`. The integration service never
writes the key to its schema, a log line, or an exception message, and no answer of
this service but the show-once creation response carries it (the secrets service's
own reveal routes return it, see below).

- `store_signing_key` writes the key through the secrets service's internal route
  `POST /internal/secrets` with `INTERNAL_API_TOKEN`, under the name
  `webhook-signing-key-<subscription id>`, as a secret the integration service
  manages (`managed_by` `integration`, issue #1650). No admin token reaches the
  secrets service.
- `fetch_signing_key` reads it for one delivery through
  `GET /internal/secrets/{id}/value` with `INTERNAL_API_TOKEN`, and uses it only
  when the secret's name is this subscription's key name. Nothing caches
  it: every delivery reads the key afresh, as execution reads a hypervisor
  credential for each recipe run, so a key replaced or deleted in the secrets
  service binds at the next delivery and the cleartext lives only in memory
  while one delivery is signed.
- `delete_signing_key` removes it through `DELETE /internal/secrets/{id}` with
  `INTERNAL_API_TOKEN` and `managed_by=integration`. A 404 counts as removed only when
  its body is the secrets service's own answer for an unknown id, `{"detail": "Secret
  not found"}` (OPS-SECRET-23); any other 404 (a secrets service that has no such
  route answers the framework's `Not Found`) is SigningKeyStoreError, so the
  subscription is never deleted while its key may still exist. A 409 whose detail is
  `secret_in_use` (a hypervisor references the key, OPS-SECRET-13: one pointed at it
  before it was marked managed, by an older inventory during that upgrade, while an
  older release ran after a downgrade, or by a row changed by hand) is
  SigningKeyInUse; any other 409 (the secret is not managed by this
  service) is SigningKeyStoreError.

The stored key is a managed secret: an admin sees it in the secrets service's list,
with its `managed_by`, but its admin reveal, replace, and delete answer 409, and
inventory refuses it as a hypervisor credential. Only this service changes or
removes it, and a caller with the internal token can read it (OPS-SECRET-9).

Every call goes through `herd_common.internal_client.call_service` and every body
is read through `herd_common.upstream_body.read_json_body`. Each failure is one of
three exceptions whose message is a fixed reason code; each is raised outside the
`except` block that caught the transport error, so neither its `__cause__` nor its
`__context__` holds an httpx exception (whose request carries the key on a store).
"""

import uuid

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body

from app.config import settings

# The one field of the stored secret's data that holds the key.
SIGNING_KEY_FIELD = "hmac_key"
SIGNING_KEY_NAME_PREFIX = "webhook-signing-key-"
# The name this service manages its secrets under (issue #1650): one of the
# secrets service's fixed `ManagedBy` names.
MANAGED_BY = "integration"
# The secrets service's detail for an id it does not hold (OPS-SECRET-23): the one 404
# a delete takes as "already removed".
SECRET_NOT_FOUND_DETAIL = "Secret not found"
KEY_STORE_UNAVAILABLE_DETAIL = "Secrets service unavailable"
MISSING_TOKEN_MESSAGE = "INTERNAL_API_TOKEN is not configured"


def signing_key_name(subscription_id: uuid.UUID) -> str:
    """The name the key is stored under in the secrets service."""
    return f"{SIGNING_KEY_NAME_PREFIX}{subscription_id}"


class _ReasonError(Exception):
    """An exception whose message is only a fixed reason code."""

    summary = "signing key operation failed"

    def __init__(self, reason: str) -> None:
        super().__init__(f"{self.summary} ({reason})")
        self.reason = reason


class SigningKeyStoreError(_ReasonError):
    """Storing or removing a key in the secrets service failed."""

    summary = "signing key store failed"


class SigningKeyInUse(SigningKeyStoreError):
    """The secrets service refused to remove the key with 409 `secret_in_use`: a
    hypervisor references the secret (OPS-SECRET-13). Only the detail's `error` code
    is read; the hypervisor names it carries are not."""


class SigningKeyUnavailable(_ReasonError):
    """The key could not be read now: the secrets service was unreachable, timed
    out, refused the internal token, answered 5xx or another unexpected status, or
    answered a body that could not be read. Retryable."""

    summary = "signing key unavailable"


class SigningKeyMissing(_ReasonError):
    """The key is gone or holds no usable value: no key id on the row, a 404 or 409
    (stored data unreadable, OPS-SECRET-19) from the secrets service, a secret
    whose name is not this subscription's key name, or a value that is missing,
    not text, or empty. Not retried."""

    summary = "signing key missing"


def _transport_reason(exc: Exception) -> str:
    return f"unreachable, {type(exc).__name__}"


def _internal_auth() -> InternalTokenAuth:
    return InternalTokenAuth(
        token=settings.internal_api_token, missing_token_message=MISSING_TOKEN_MESSAGE
    )


async def fetch_signing_key(key_id: uuid.UUID | None, subscription_id: uuid.UUID) -> str:
    """Return the key stored under `key_id` for the subscription `subscription_id`,
    or raise SigningKeyUnavailable or SigningKeyMissing. Never returns an empty
    string. A secret whose name is not `signing_key_name(subscription_id)` is not
    this subscription's key (the id was pointed at another secret), so it counts
    as missing and is never used to sign."""
    if key_id is None:
        raise SigningKeyMissing("no key id")
    failure: _ReasonError | None = None
    try:
        resp = await call_service(
            settings.secrets_service_url,
            "GET",
            f"/internal/secrets/{key_id}/value",
            timeout=settings.secrets_timeout_seconds,
            auth=_internal_auth(),
        )
    except RuntimeError:
        failure = SigningKeyUnavailable("internal token not configured")
    except httpx.HTTPError as exc:
        failure = SigningKeyUnavailable(_transport_reason(exc))
    if failure is not None:
        raise failure
    if resp.status_code in (404, 409):
        raise SigningKeyMissing(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise SigningKeyUnavailable(f"HTTP {resp.status_code}")
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        failure = SigningKeyUnavailable(exc.reason)
    if failure is not None:
        raise failure
    if body.get("name") != signing_key_name(subscription_id):
        raise SigningKeyMissing("name mismatch")
    data = body.get("data")
    value = data.get(SIGNING_KEY_FIELD) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        raise SigningKeyMissing("no usable value")
    return value


async def store_signing_key(subscription_id: uuid.UUID, key: str) -> uuid.UUID:
    """Store `key` in the secrets service as a secret this service manages and
    return the new secret's id, or raise SigningKeyStoreError."""
    failure: SigningKeyStoreError | None = None
    try:
        resp = await call_service(
            settings.secrets_service_url,
            "POST",
            "/internal/secrets",
            json_body={
                "name": signing_key_name(subscription_id),
                "type": "token",
                "description": (
                    f"HMAC signing key of webhook subscription {subscription_id}, "
                    "managed by the integration service; removed when the "
                    "subscription is deleted"
                ),
                "data": {SIGNING_KEY_FIELD: key},
                "managed_by": MANAGED_BY,
            },
            timeout=settings.secrets_timeout_seconds,
            auth=_internal_auth(),
        )
    except RuntimeError:
        failure = SigningKeyStoreError("internal token not configured")
    except httpx.HTTPError as exc:
        failure = SigningKeyStoreError(_transport_reason(exc))
    if failure is not None:
        raise failure
    if resp.status_code != 201:
        raise SigningKeyStoreError(f"HTTP {resp.status_code}")
    try:
        created = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        failure = SigningKeyStoreError(exc.reason)
    if failure is not None:
        raise failure
    try:
        return uuid.UUID(str(created.get("id")))
    except ValueError:
        failure = SigningKeyStoreError("no usable id")
    raise failure


def _is_secret_not_found(resp: httpx.Response) -> bool:
    """Whether a 404 is the secrets service's own answer for an unknown id."""
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable:
        return False
    return body.get("detail") == SECRET_NOT_FOUND_DETAIL


def _is_in_use_refusal(resp: httpx.Response) -> bool:
    """Whether a 409 is the reference check's `secret_in_use` (OPS-SECRET-13)."""
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable:
        return False
    detail = body.get("detail")
    return isinstance(detail, dict) and detail.get("error") == "secret_in_use"


async def delete_signing_key(key_id: uuid.UUID) -> None:
    """Remove the key from the secrets service as the service that manages it.
    A 204, or a 404 whose detail is `Secret not found` (already gone), returns; a
    409 `secret_in_use` raises SigningKeyInUse; anything else, another 404 or 409
    included, raises SigningKeyStoreError."""
    failure: SigningKeyStoreError | None = None
    try:
        resp = await call_service(
            settings.secrets_service_url,
            "DELETE",
            f"/internal/secrets/{key_id}",
            params={"managed_by": MANAGED_BY},
            timeout=settings.secrets_timeout_seconds,
            auth=_internal_auth(),
        )
    except RuntimeError:
        failure = SigningKeyStoreError("internal token not configured")
    except httpx.HTTPError as exc:
        failure = SigningKeyStoreError(_transport_reason(exc))
    if failure is not None:
        raise failure
    if resp.status_code == 409:
        if _is_in_use_refusal(resp):
            raise SigningKeyInUse("HTTP 409")
        raise SigningKeyStoreError("HTTP 409, not managed here")
    if resp.status_code == 404:
        if _is_secret_not_found(resp):
            return
        raise SigningKeyStoreError("HTTP 404, not the secrets not-found answer")
    if resp.status_code != 204:
        raise SigningKeyStoreError(f"HTTP {resp.status_code}")
