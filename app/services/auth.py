"""Password hashing (argon2) and JWT tokens.

Two kinds of token, both stateless (nothing is stored):
- refresh token: long-lived (REFRESH_EXPIRE_DAYS), returned by POST /auth/login,
  only accepted by POST /auth/refresh. Signed with JWT_REFRESH_SECRET.
- access token: short-lived (JWT_EXPIRE_MINUTES), returned by POST /auth/refresh,
  sent as "Authorization: Bearer <token>" on every protected call. Signed with JWT_SECRET.

Each token also carries a `type` claim, so one kind can never be used as the other.
"""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
from pwdlib import PasswordHash
from pwdlib.exceptions import PwdlibError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import User

_hasher = PasswordHash.recommended()  # argon2id

ACCESS = "access"
REFRESH = "refresh"


class InvalidToken(Exception):
    pass


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password, password_hash)
    except (PwdlibError, ValueError):
        return False  # e.g. "!" placeholder for migrated users that have no password yet


# ---------------------------------------------------------------- tokens
def _secret(kind: str) -> str:
    return settings.JWT_REFRESH_SECRET if kind == REFRESH else settings.JWT_SECRET


def _encode(user_id: uuid.UUID, kind: str, lifetime: timedelta) -> str:
    now = datetime.now(UTC)
    payload = {"sub": str(user_id), "type": kind, "iat": now, "exp": now + lifetime}
    return jwt.encode(payload, _secret(kind), algorithm=settings.JWT_ALGORITHM)


def _decode(token: str, kind: str) -> uuid.UUID:
    try:
        payload = jwt.decode(
            token,
            _secret(kind),
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["sub", "exp", "type"]},
        )
        if payload["type"] != kind:
            raise InvalidToken(f"expected a {kind} token")
        return uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidToken(str(exc)) from exc


def create_access_token(user_id: uuid.UUID, *, expires_in: timedelta | None = None) -> str:
    return _encode(user_id, ACCESS, expires_in or timedelta(minutes=settings.JWT_EXPIRE_MINUTES))


def create_refresh_token(user_id: uuid.UUID, *, expires_in: timedelta | None = None) -> str:
    return _encode(user_id, REFRESH, expires_in or timedelta(days=settings.REFRESH_EXPIRE_DAYS))


def decode_access_token(token: str) -> uuid.UUID:
    return _decode(token, ACCESS)


def decode_refresh_token(token: str) -> uuid.UUID:
    return _decode(token, REFRESH)


# ---------------------------------------------------------------- users
def normalise(value: str) -> str:
    return value.strip().lower()


async def authenticate(session: AsyncSession, login: str, password: str) -> User | None:
    """`login` may be the username or the email."""
    key = normalise(login)
    user = await session.scalar(select(User).where(or_(User.username == key, User.email == key)))
    if user is None:
        verify_password(password, _DUMMY_HASH)  # same timing whether or not the user exists
        return None
    if not verify_password(password, user.password):
        return None
    return user


_DUMMY_HASH = _hasher.hash("timing-equaliser")
