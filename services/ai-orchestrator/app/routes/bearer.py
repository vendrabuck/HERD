"""The caller's bearer token, as the route dependency every router here shares."""

from fastapi import Header, HTTPException, status


async def bearer_token(authorization: str = Header(...)) -> str:
    """The token of an `Authorization: Bearer ...` header, for the calls a route makes to
    other services as the caller; 401 for any other scheme."""
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bearer token required")
    return authorization.split(" ", 1)[1]
