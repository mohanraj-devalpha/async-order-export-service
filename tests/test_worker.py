import os
from datetime import UTC, datetime, timedelta

import openpyxl
import pytest
from arq import Retry

from app.models import JobStatus
from app.services import jobs
from app.services.tokens import sign_download_token
from tests.conftest import headers, past
from worker import tasks


@pytest.fixture
def broken_writer(monkeypatch):
    def _boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(tasks, "make_writer", _boom)


async def _get(sessionmaker, job_id):
    return await jobs.get_job(sessionmaker, str(job_id))


async def test_failure_on_first_try_raises_retry(ctx, make_job, broken_writer, sessionmaker):
    job = await make_job()
    with pytest.raises(Retry) as ei:
        await tasks.run_export(ctx, str(job.id))
    assert ei.value.defer_score == 5_000  # 5s backoff
    j = await _get(sessionmaker, job.id)
    assert j.status != JobStatus.failed
    assert j.attempts == 1
    assert "disk full" in j.error
    assert ctx["notifier"].sent == []


async def test_backoff_doubles(ctx, make_job, broken_writer):
    job = await make_job()
    for try_no, ms in [(2, 10_000), (3, 20_000)]:
        ctx["job_try"] = try_no
        with pytest.raises(Retry) as ei:
            await tasks.run_export(ctx, str(job.id))
        assert ei.value.defer_score == ms


async def test_final_try_marks_failed_and_notifies(ctx, make_job, broken_writer, sessionmaker):
    job = await make_job()
    ctx["job_try"] = 4
    with pytest.raises(OSError):
        await tasks.run_export(ctx, str(job.id))
    j = await _get(sessionmaker, job.id)
    assert j.status == JobStatus.failed
    assert j.error == "disk full"
    assert len(ctx["notifier"].sent) == 1
    assert ctx["notifier"].sent[0]["subject"] == "Your export failed"


async def test_happy_path_csv(ctx, make_job, seed_orders, sessionmaker, client):
    await seed_orders(12_345)
    job = await make_job(total_rows=12_345)
    await tasks.run_export(ctx, str(job.id))

    j = await _get(sessionmaker, job.id)
    assert j.status == JobStatus.completed
    assert j.processed_rows == 12_345
    assert os.path.exists(j.file_path)
    assert not os.path.exists(j.file_path + ".tmp")
    with open(j.file_path) as fh:
        assert sum(1 for _ in fh) == 12_346
    assert abs(j.expires_at - (datetime.now(UTC) + timedelta(hours=24))) < timedelta(minutes=1)

    sent = ctx["notifier"].sent
    assert len(sent) == 1
    assert sent[0]["subject"] == "Your export is ready"
    assert sent[0]["to"] == "u1@example.com"
    assert f"/exports/{job.id}/download?token=" in sent[0]["body"]

    status = (await client.get(f"/exports/{job.id}", headers=headers())).json()
    assert status["status"] == "completed"
    assert status["progress"] == 100
    assert status["download_url"]

    r = await client.get(f"/exports/{job.id}/download", headers=headers())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")


async def test_happy_path_xlsx(ctx, make_job, seed_orders, sessionmaker):
    await seed_orders(11_000)
    job = await make_job(fmt="xlsx", total_rows=11_000)
    await tasks.run_export(ctx, str(job.id))
    j = await _get(sessionmaker, job.id)
    wb = openpyxl.load_workbook(j.file_path, read_only=True)
    assert sum(1 for _ in wb.active.iter_rows()) == 11_001


async def test_completed_job_is_noop(ctx, make_job, seed_orders, sessionmaker):
    await seed_orders(10)
    job = await make_job(total_rows=10)
    await tasks.run_export(ctx, str(job.id))
    await tasks.run_export(ctx, str(job.id))  # e.g. redelivered after a crash
    j = await _get(sessionmaker, job.id)
    assert j.attempts == 1
    assert len(ctx["notifier"].sent) == 1


async def test_retry_resets_progress_and_file(ctx, make_job, seed_orders, sessionmaker, storage):
    await seed_orders(10)
    job = await make_job(total_rows=10)
    with storage.open_tmp(str(job.id), "csv") as fh:  # leftover from a crashed attempt
        fh.write(b"garbage")
    ctx["job_try"] = 2
    await tasks.run_export(ctx, str(job.id))
    j = await _get(sessionmaker, job.id)
    with open(j.file_path) as fh:
        assert "garbage" not in fh.read()


async def test_progress_is_bounded(client, make_job):
    job = await make_job(status=JobStatus.processing, total_rows=0)
    r = await client.get(f"/exports/{job.id}", headers=headers())
    assert r.json()["progress"] == 0
    job = await make_job(status=JobStatus.processing, total_rows=10, processed_rows=50)
    r = await client.get(f"/exports/{job.id}", headers=headers())
    assert r.json()["progress"] == 100


async def test_expired_download_is_410(client, make_job, tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("id\n")
    job = await make_job(status=JobStatus.completed, file_path=str(f), expires_at=past())
    r = await client.get(f"/exports/{job.id}/download", headers=headers())
    assert r.status_code == 410
    s = (await client.get(f"/exports/{job.id}", headers=headers())).json()
    assert s["status"] == "failed"
    assert s["error"] == "download link expired"
    assert s["download_url"] is None


async def test_download_access_rules(client, make_job, tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("id\n1\n")
    exp = datetime.now(UTC) + timedelta(hours=1)
    job = await make_job(status=JobStatus.completed, file_path=str(f), expires_at=exp)
    url = f"/exports/{job.id}/download"

    assert (await client.get(url, headers=headers("other"))).status_code == 404
    assert (await client.get(url)).status_code == 404
    good = sign_download_token(str(job.id), exp)
    assert (await client.get(url, params={"token": good})).status_code == 200
    assert (await client.get(url, params={"token": good[:-2] + "xx"})).status_code == 404
    stale = sign_download_token(str(job.id), past())
    assert (await client.get(url, params={"token": stale})).status_code == 410
    assert (await client.get(f"/exports/{job.id}", headers=headers("other"))).status_code == 404


async def test_download_not_ready_is_409(client, make_job):
    job = await make_job(status=JobStatus.processing)
    r = await client.get(f"/exports/{job.id}/download", headers=headers())
    assert r.status_code == 409


async def test_purge_expired(ctx, make_job, sessionmaker, storage):
    path = storage.path("dead", "csv")
    with open(path, "w") as fh:
        fh.write("id\n")
    old = await make_job(status=JobStatus.completed, file_path=path, expires_at=past())
    fresh = await make_job(
        status=JobStatus.completed, expires_at=datetime.now(UTC) + timedelta(hours=1)
    )
    assert await tasks.purge_expired(ctx) == 1
    assert (await _get(sessionmaker, old.id)).status == JobStatus.expired
    assert (await _get(sessionmaker, fresh.id)).status == JobStatus.completed
    assert not os.path.exists(path)
