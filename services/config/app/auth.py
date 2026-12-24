import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import config_store


def _load_session_secret() -> str:
    """Resolve the config-session signing key.

    An operator MAY pin the secret across replicas by setting
    CONFIG_SESSION_SECRET in the environment. Otherwise a random per-process
    secret is generated at import time. A hardcoded fallback is deliberately
    not shipped: the previous constant let anyone forge a valid session from
    the source-visible value and reach the config write surface. A generated
    secret does not survive a restart, which matches the intended security
    property that config sessions are ephemeral.
    """
    env_secret = os.environ.get("CONFIG_SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret
    return secrets.token_urlsafe(32)


# Signing key for config session tokens. Never a source-visible constant.
_CONFIG_SESSION_SECRET = _load_session_secret()
_ALGORITHM = "HS256"
_EXPIRE_MINUTES = 30

_bearer = HTTPBearer()


SESSION_ENDED_DETAIL = "This session has ended; sign in again"


def _record_mark(auth: dict) -> str | None:
    """What ties a session to the stored password record: a keyed digest of its hash.

    Every stored password has a hash of its own (bcrypt salts each one), so a new
    record never has an earlier one's mark. Keyed with the session secret, so a
    token tells its holder nothing about the hash. None for a record with no hash.
    """
    hashed = auth.get("password_hash")
    if not isinstance(hashed, str):
        return None
    message = b"config-session-record:" + hashed.encode("utf-8", "surrogatepass")
    return hmac.new(_CONFIG_SESSION_SECRET.encode(), message, hashlib.sha256).hexdigest()


def session_holds(session: dict, auth: dict) -> bool:
    """Whether `session` was opened with, or made, the record `auth`."""
    mark = _record_mark(auth)
    held = session.get("rec")
    if mark is None or not isinstance(held, str):
        return False
    return hmac.compare_digest(held.encode("utf-8", "surrogatepass"), mark.encode())


def create_session_token(auth: dict) -> str:
    """A session for the stored record `auth`; it ends when that record is replaced."""
    payload = {
        "sub": "config-admin",
        "rec": _record_mark(auth),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=_EXPIRE_MINUTES),
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, _CONFIG_SESSION_SECRET, algorithm=_ALGORITHM)


def _verify_token(token: str) -> dict:
    try:
        return jwt.decode(token, _CONFIG_SESSION_SECRET, algorithms=[_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session token")


async def require_config_session(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
) -> dict:
    """The session's claims, when its token verifies and its record is the stored one.

    The token is verified first, so nothing without a valid one reaches the file.
    An auth file that cannot be read is a 503 (main.py), never a pass.
    """
    session = _verify_token(credentials.credentials)
    if not session_holds(session, config_store.load_auth()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, SESSION_ENDED_DETAIL)
    return session
