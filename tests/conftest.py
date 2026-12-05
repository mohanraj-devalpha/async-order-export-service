"""Test fixtures. Tests run against a real Postgres (the guarantees live in the DB).

The database is DATABASE_URL with "_test" appended to its name unless it already
ends in "_test" (e.g. exports -> exports_test), so tests never touch dev data."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import db
from app.api.deps import get_arq
from app.config import settings
from app.main import app
from app.models import ALL_ENUMS, Base, ExportJob, JobStatus, User
from app.services.auth import create_access_token, hash_password
from app.services.storage import LocalStorage

# Users that exist in every test (recreated after each truncate).
TEST_USERS = ("u1", "u2", "alice", "bob", "other")
TEST_PASSWORD = "password123"
_PASSWORD_HASH = hash_password(TEST_PASSWORD)  # hash once; argon2 is slow on purpose


def uid(name: str) -> uuid.UUID:
    """Stable user id for a short test name."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"test-user:{name}")


def _test_url() -> str:
    url = make_url(settings.DATABASE_URL)
    if not url.database.endswith("_test"):
        url = url.set(database=f"{url.database}_test")
    return url.render_as_string(hide_password=False)


class FakeArq:
    """Records enqueues; a repeated _job_id returns None, like ARQ."""

    def __init__(self):
        self.enqueued: list[tuple[str, tuple, str | None]] = []
        self._ids: set[str] = set()

    async def enqueue_job(self, name, *args, _job_id=None, **kwargs):
        if _job_id is not None and _job_id in self._ids:
            return None
        if _job_id is not None:
            self._ids.add(_job_id)
        self.enqueued.append((name, args, _job_id))
        return object()


class RecordingNotifier:
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, *, to: str, subject: str, body: str) -> None:
        self.sent.append({"to": to, "subject": subject, "body": body})


@pytest.fixture(scope="session")
async def engine():
    eng = db.init_engine(_test_url())
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        for e in ALL_ENUMS:
            await conn.run_sync(e.drop, checkfirst=True)
        for e in ALL_ENUMS:
            await conn.run_sync(e.create, checkfirst=True)
        await conn.run_sync(Base.metadata.create_all)  # tests only
    yield eng
    await db.dispose_engine()


@pytest.fixture(autouse=True)
async def clean(engine):
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE orders, export_jobs, users RESTART IDENTITY CASCADE"))
    async with async_sessionmaker(engine)() as s, s.begin():
        s.add_all(
            User(id=uid(n), username=n, email=f"{n}@example.com", password=_PASSWORD_HASH)
            for n in TEST_USERS
        )
    yield


@pytest.fixture
def sessionmaker(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def fake_arq():
    return FakeArq()


@pytest.fixture
async def client(engine, fake_arq):
    app.dependency_overrides[get_arq] = lambda: fake_arq
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def notifier():
    return RecordingNotifier()


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(str(tmp_path / "exports"))


@pytest.fixture
def ctx(sessionmaker, storage, notifier):
    return {"sessionmaker": sessionmaker, "storage": storage, "notifier": notifier, "job_try": 1}


@pytest.fixture
def seed_orders(engine):
    async def _seed(n: int, *, status: str = "paid", created_at: datetime | None = None):
        ts = created_at or datetime(2025, 6, 15, 12, 0, tzinfo=UTC)
        records = [(f"customer_{i % 500}", Decimal("10.50"), status, ts) for i in range(n)]
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            await raw.driver_connection.copy_records_to_table(
                "orders",
                records=records,
                columns=["customer", "amount", "status", "created_at"],
            )
            await conn.commit()

    return _seed


@pytest.fixture
def make_job(sessionmaker):
    async def _make(
        user_id: str = "u1",
        *,
        status: JobStatus = JobStatus.pending,
        filters: dict | None = None,
        fmt: str = "csv",
        total_rows: int = 20_000,
        **extra,
    ) -> ExportJob:
        fields = {"processed_rows": 0, "attempts": 0, **extra}
        job = ExportJob(
            id=uuid.uuid4(),
            user_id=uid(user_id),
            idempotency_key=uuid.uuid4().hex,
            filters=filters or {"date_from": None, "date_to": None, "status": None},
            format=fmt,
            status=status,
            total_rows=total_rows,
            **fields,
        )
        async with sessionmaker() as s, s.begin():
            s.add(job)
        return job

    return _make


def headers(user: str = "u1") -> dict[str, str]:
    """Auth header with a real JWT for one of TEST_USERS."""
    return {"Authorization": f"Bearer {create_access_token(uid(user))}"}


def past(hours: int = 1) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)
