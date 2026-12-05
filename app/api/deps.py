from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import db
from app.models import User
from app.services.auth import InvalidToken, decode_access_token

# Reads "Authorization: Bearer <token>". In Swagger, Authorize shows one box to paste the
# access_token from POST /auth/refresh. auto_error=False so we return our own 401 (and allow
# anonymous download-by-link).
bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    bearerFormat="JWT",
    description="Paste the access_token from POST /auth/refresh (without the word Bearer).",
)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)]

_UNAUTHORIZED = HTTPException(
    status_code=401,
    detail="not authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


async def _load_user(token: str) -> User:
    """Access token -> user. Uses its own short session so the request session
    stays free for the endpoint's own transaction."""
    try:
        user_id = decode_access_token(token)
    except InvalidToken:
        raise _UNAUTHORIZED from None
    async with db.SessionLocal() as s:
        user = await s.get(User, user_id)
    if user is None:
        raise _UNAUTHORIZED
    return user


async def current_user(creds: Credentials) -> User:
    if creds is None or not creds.credentials:
        raise _UNAUTHORIZED
    return await _load_user(creds.credentials)


async def optional_user(creds: Credentials) -> User | None:
    """For the download endpoint: a signed link works without logging in."""
    if creds is None or not creds.credentials:
        return None
    try:
        return await _load_user(creds.credentials)
    except HTTPException:
        return None


async def get_arq(request: Request):
    return request.app.state.arq
