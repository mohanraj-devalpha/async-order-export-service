"""Auth flow (stateless, nothing stored except the user):

1. POST /auth/register  {username, email, password}         -> the new user
2. POST /auth/login     {username (or email), password}      -> refresh_token (long-lived)
3. POST /auth/refresh   {refresh_token}                      -> access_token  (short-lived)
4. Protected endpoints: header  Authorization: Bearer <access_token>
   When the access token expires (401), call /auth/refresh again.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import db
from app.api.deps import current_user
from app.config import settings
from app.models import User
from app.schemas import (
    AccessTokenOut,
    LoginIn,
    RefreshIn,
    RefreshTokenOut,
    RegisterIn,
    UserOut,
)
from app.services.auth import (
    InvalidToken,
    authenticate,
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    hash_password,
    normalise,
)

router = APIRouter(prefix="/auth", tags=["auth"])

_BAD_LOGIN = HTTPException(
    status_code=401, detail="wrong username or password", headers={"WWW-Authenticate": "Bearer"}
)
_BAD_REFRESH = HTTPException(
    status_code=401,
    detail="invalid or expired refresh token",
    headers={"WWW-Authenticate": "Bearer"},
)


@router.post("/register", status_code=201, response_model=UserOut, responses={409: {}})
async def register(
    body: RegisterIn, session: Annotated[AsyncSession, Depends(db.get_session)]
) -> User:
    username, email = normalise(body.username), normalise(body.email)
    clashes = (
        await session.execute(
            select(User.username, User.email).where(
                or_(User.username == username, User.email == email)
            )
        )
    ).all()
    if any(row.username == username for row in clashes):
        raise HTTPException(status_code=409, detail="username already registered")
    if clashes:
        raise HTTPException(status_code=409, detail="email already registered")

    user = User(
        id=uuid.uuid4(), username=username, email=email, password=hash_password(body.password)
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:  # two registrations raced
        await session.rollback()
        raise HTTPException(
            status_code=409, detail="username or email already registered"
        ) from None
    await session.refresh(user)
    return user


@router.post("/login", response_model=RefreshTokenOut, responses={401: {}})
async def login(
    body: LoginIn, session: Annotated[AsyncSession, Depends(db.get_session)]
) -> RefreshTokenOut:
    """Username (or email) + password -> a long-lived **refresh token**.
    Use it at `POST /auth/refresh` to get an access token."""
    user = await authenticate(session, body.username, body.password)
    if user is None:
        raise _BAD_LOGIN
    return RefreshTokenOut(
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.REFRESH_EXPIRE_DAYS * 24 * 3600,
    )


@router.post("/refresh", response_model=AccessTokenOut, responses={401: {}})
async def refresh(
    body: RefreshIn, session: Annotated[AsyncSession, Depends(db.get_session)]
) -> AccessTokenOut:
    """Refresh token -> a short-lived **access token**. Then click **Authorize** in Swagger
    and paste it (or send `Authorization: Bearer <access_token>`)."""
    try:
        user_id = decode_refresh_token(body.refresh_token)
    except InvalidToken:
        raise _BAD_REFRESH from None
    if await session.get(User, user_id) is None:  # user deleted since login
        raise _BAD_REFRESH
    return AccessTokenOut(
        access_token=create_access_token(user_id),
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
    )


@router.get("/me", response_model=UserOut)
async def me(user: Annotated[User, Depends(current_user)]) -> User:
    return user
