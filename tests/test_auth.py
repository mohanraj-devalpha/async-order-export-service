from datetime import timedelta

from sqlalchemy import delete, func, select

from app.models import User
from app.services.auth import create_access_token, create_refresh_token
from tests.conftest import TEST_PASSWORD, headers, uid


async def _login(client, username: str, password: str = TEST_PASSWORD):
    return await client.post("/auth/login", json={"username": username, "password": password})


async def _refresh(client, refresh_token: str):
    return await client.post("/auth/refresh", json={"refresh_token": refresh_token})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- register
async def test_register(client):
    r = await client.post(
        "/auth/register",
        json={"username": "New_User", "email": "New.Person@Example.com", "password": "s3cret-pass"},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["username"] == "new_user"  # stored lowercase
    assert body["email"] == "new.person@example.com"
    assert set(body) == {"id", "username", "email", "created_at", "updated_at"}  # no password


async def test_password_is_hashed(client, sessionmaker):
    await client.post(
        "/auth/register",
        json={"username": "hashme", "email": "h@example.com", "password": "plaintext1"},
    )
    async with sessionmaker() as s:
        stored = await s.scalar(select(User.password).where(User.username == "hashme"))
    assert stored != "plaintext1"
    assert stored.startswith("$argon2id$")


async def test_duplicate_username_or_email_is_409(client, sessionmaker):
    ok = {"username": "dup", "email": "dup@example.com", "password": "password1"}
    assert (await client.post("/auth/register", json=ok)).status_code == 201

    same_name = {**ok, "email": "fresh@example.com", "username": "DUP"}
    r = await client.post("/auth/register", json=same_name)
    assert r.status_code == 409 and r.json()["detail"] == "username already registered"

    same_email = {**ok, "username": "someone_new", "email": "DUP@example.com"}
    r = await client.post("/auth/register", json=same_email)
    assert r.status_code == 409 and r.json()["detail"] == "email already registered"

    both = {**ok, "username": "dup", "email": "dup@example.com"}  # both taken -> username wins
    r = await client.post("/auth/register", json=both)
    assert r.json()["detail"] == "username already registered"

    async with sessionmaker() as s:
        n = await s.scalar(select(func.count()).select_from(User).where(User.username == "dup"))
    assert n == 1


async def test_register_validation(client):
    bad = [
        {"username": "ok_name", "email": "not-an-email", "password": "password1"},
        {"username": "ok_name", "email": "a@example.com", "password": "short"},
        {"username": "ab", "email": "a@example.com", "password": "password1"},  # too short
        {"username": "has space", "email": "a@example.com", "password": "password1"},
        {"email": "a@example.com", "password": "password1"},  # no username
    ]
    for body in bad:
        assert (await client.post("/auth/register", json=body)).status_code == 422, body


# ---------------------------------------------------------------- login -> refresh -> access
async def test_full_flow_login_refresh_access(client, seed_orders):
    r = await _login(client, "u1")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"refresh_token", "token_type", "expires_in"}  # refresh only
    assert body["expires_in"] == 7 * 24 * 3600

    r = await _refresh(client, body["refresh_token"])
    assert r.status_code == 200
    access = r.json()
    assert set(access) == {"access_token", "token_type", "expires_in"}
    assert access["expires_in"] == 15 * 60

    me = await client.get("/auth/me", headers=_bearer(access["access_token"]))
    assert me.status_code == 200 and me.json()["username"] == "u1"

    await seed_orders(10_001)
    r = await client.post(
        "/exports", json={"format": "csv"}, headers=_bearer(access["access_token"])
    )
    assert r.status_code == 202


async def test_login_with_email_also_works(client):
    assert (await _login(client, "u1@example.com")).status_code == 200
    assert (await _login(client, "U1")).status_code == 200  # case-insensitive


async def test_wrong_password_and_unknown_user(client):
    r = await _login(client, "u1", "wrong-password")
    assert r.status_code == 401 and r.json()["detail"] == "wrong username or password"
    r = await _login(client, "nobody")
    assert r.status_code == 401 and r.json()["detail"] == "wrong username or password"


async def test_refresh_token_can_be_used_many_times(client):
    refresh = (await _login(client, "u1")).json()["refresh_token"]
    a1 = (await _refresh(client, refresh)).json()["access_token"]
    a2 = (await _refresh(client, refresh)).json()["access_token"]
    for a in (a1, a2):
        assert (await client.get("/auth/me", headers=_bearer(a))).status_code == 200


# ---------------------------------------------------------------- token misuse
async def test_tokens_cannot_be_swapped(client):
    refresh = (await _login(client, "u1")).json()["refresh_token"]
    access = (await _refresh(client, refresh)).json()["access_token"]
    # refresh token as an access token
    assert (await client.get("/auth/me", headers=_bearer(refresh))).status_code == 401
    # access token as a refresh token
    assert (await _refresh(client, access)).status_code == 401


async def test_bad_and_expired_refresh_tokens(client):
    assert (await _refresh(client, "not.a.jwt")).status_code == 401
    expired = create_refresh_token(uid("u1"), expires_in=timedelta(seconds=-1))
    assert (await _refresh(client, expired)).status_code == 401
    good = create_refresh_token(uid("u1"))
    assert (await _refresh(client, good[:-3] + "abc")).status_code == 401  # tampered


async def test_refresh_for_deleted_user_is_rejected(client, sessionmaker):
    refresh = (await _login(client, "u2")).json()["refresh_token"]
    async with sessionmaker() as s, s.begin():
        await s.execute(delete(User).where(User.id == uid("u2")))
    assert (await _refresh(client, refresh)).status_code == 401


async def test_protected_endpoints_need_an_access_token(client):
    assert (await client.get("/auth/me")).status_code == 401
    assert (await client.post("/exports", json={"format": "csv"})).status_code == 401
    r = await client.get("/exports/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


async def test_bad_and_expired_access_tokens(client):
    assert (await client.get("/auth/me", headers=_bearer("not.a.jwt"))).status_code == 401
    expired = create_access_token(uid("u1"), expires_in=timedelta(seconds=-1))
    assert (await client.get("/auth/me", headers=_bearer(expired))).status_code == 401
    tampered = headers("u1")["Authorization"][:-3] + "abc"
    assert (await client.get("/auth/me", headers={"Authorization": tampered})).status_code == 401
    ghost = create_access_token(uid("nobody-anymore"))
    assert (await client.get("/auth/me", headers=_bearer(ghost))).status_code == 401


async def test_users_cannot_see_each_others_jobs(client, make_job):
    job = await make_job("alice")
    assert (await client.get(f"/exports/{job.id}", headers=headers("alice"))).status_code == 200
    assert (await client.get(f"/exports/{job.id}", headers=headers("bob"))).status_code == 404
