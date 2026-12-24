"""Resolve a user's contact info (email, username) for outbound channels.

The email and chat dispatchers need to address a message to a human. The auth
service owns user records, so this client calls its internal-token endpoint
GET /internal/users/{id}/contact. Results are cached in-process with a short
TTL to avoid hammering auth from the consumer loop, mirroring the cache shape
of `PreferencesClient`.

A lookup failure (auth unreachable, non-200, a body without a string email and
username, missing user) returns None; the
calling dispatcher logs and skips its channel without blocking the others.
Only a 404 (unknown or deactivated user) is an answer and is cached; every
other failure returns `Uncached(None)`, so the next event asks auth again
instead of skipping that user's email for the whole TTL (issue #1075).
"""

import logging
import uuid
from dataclasses import dataclass

import httpx
from herd_common.internal_client import InternalTokenAuth, call_service
from herd_common.ttl_cache import TTLCache, Uncached
from herd_common.upstream_body import WRONG_FIELD, UpstreamBodyUnusable, read_json_body

from app.config import settings

logger = logging.getLogger(__name__)

# Seconds the contact lookup may take, per phase; kept at its own value (issue
# #1346: only the calls that took 10 seconds read an upstream timeout setting).
CONTACT_FETCH_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class UserContact:
    user_id: uuid.UUID
    email: str
    username: str


class ContactClient:
    def __init__(
        self,
        base_url: str | None = None,
        internal_token: str | None = None,
        ttl_seconds: int | None = None,
    ):
        self._base_url = (base_url or settings.auth_service_url).rstrip("/")
        self._token = internal_token if internal_token is not None else settings.internal_api_token
        self._ttl = (
            ttl_seconds if ttl_seconds is not None else settings.preferences_cache_ttl_seconds
        )
        self._cache: TTLCache[uuid.UUID, UserContact | None] = TTLCache(
            fetch=self._fetch, ttl_seconds=self._ttl
        )

    async def get(self, user_id: uuid.UUID) -> UserContact | None:
        return await self._cache.get(user_id)

    async def _fetch(self, user_id: uuid.UUID) -> UserContact | None | Uncached[None]:
        if not self._token:
            logger.warning(
                "contact_client: INTERNAL_API_TOKEN unset; cannot resolve user contact",
                extra={"action": "contact_fetch_no_token", "user_id": str(user_id)},
            )
            return Uncached(None)
        try:
            resp = await call_service(
                self._base_url,
                "GET",
                f"/internal/users/{user_id}/contact",
                timeout=CONTACT_FETCH_TIMEOUT_SECONDS,
                auth=InternalTokenAuth(token=self._token),
            )
        except httpx.HTTPError:
            logger.warning(
                "Failed to fetch user contact from auth; skipping outbound channel",
                extra={"action": "contact_fetch_failed", "user_id": str(user_id)},
                exc_info=True,
            )
            return Uncached(None)
        if resp.status_code == 404:
            logger.warning(
                "auth has no active user for this id; skipping outbound channel",
                extra={"action": "contact_fetch_not_found", "user_id": str(user_id)},
            )
            return None
        if resp.status_code != 200:
            logger.warning(
                "Non-200 from auth /internal/users/{id}/contact; skipping outbound channel",
                extra={
                    "action": "contact_fetch_non_200",
                    "user_id": str(user_id),
                    "status": resp.status_code,
                },
            )
            return Uncached(None)
        try:
            data = read_json_body(resp, expect=dict)
            email, username = data.get("email"), data.get("username")
            if not isinstance(email, str) or not isinstance(username, str):
                raise UpstreamBodyUnusable(WRONG_FIELD)
        except UpstreamBodyUnusable as exc:
            logger.warning(
                "auth /internal/users/{id}/contact returned an unusable body",
                extra={
                    "action": "contact_fetch_malformed",
                    "user_id": str(user_id),
                    "reason": exc.reason,
                },
            )
            return Uncached(None)
        return UserContact(user_id=user_id, email=email, username=username)

    def invalidate(self, user_id: uuid.UUID) -> None:
        self._cache.invalidate(user_id)


_client: ContactClient | None = None


def get_contact_client() -> ContactClient:
    global _client
    if _client is None:
        _client = ContactClient()
    return _client


def set_contact_client(client: ContactClient | None) -> None:
    """Test seam: swap the module-level singleton."""
    global _client
    _client = client
