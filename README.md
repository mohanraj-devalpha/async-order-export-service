# Order Export Service

Export orders (filtered by date range and status) as CSV or XLSX.
Up to 10,000 rows stream straight back in the response; anything larger becomes a background
job. You can poll the job, download the file through a link that expires after 24 hours, and you
get an email (logged to the console by default) when it's done.

Stack: async FastAPI, SQLAlchemy 2.0 `AsyncSession` + asyncpg (API **and** worker), ARQ
(asyncio + Redis) worker, Alembic, Postgres 16, Redis 7.

---

## Quick start (Docker)

```bash
cp .env.example .env
make up                      # api + worker + postgres + redis; api runs `alembic upgrade head` on start
make seed                    # 1,000,000 orders via COPY (~15–60 s)
```

The API is at http://localhost:8000 (OpenAPI docs at `/docs`). Postgres is published on host port
**5434** so it doesn't clash with local installs on 5432/5433.

### curl walkthrough

```bash
# 0. Register, log in (refresh token), refresh (access token)
curl -X POST localhost:8000/auth/register -H 'Content-Type: application/json' \
  -d '{"username":"alice","email":"alice@example.com","password":"password123"}'
REFRESH=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"password123"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["refresh_token"])')
TOKEN=$(curl -s -X POST localhost:8000/auth/refresh -H 'Content-Type: application/json' \
  -d "{\"refresh_token\":\"$REFRESH\"}" | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 1. Small export (≤ 10k rows): the file comes straight back (200)
curl -X POST localhost:8000/exports \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"date_from":"2026-06-01","date_to":"2026-06-01","status":"paid","format":"csv"}' \
  -o small.csv

# 2. Large export: a job is created (202)
curl -i -X POST localhost:8000/exports \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"status":["paid","shipped"],"format":"xlsx"}'
# HTTP/1.1 202 Accepted
# location: /exports/3f2c…
# {"job_id":"3f2c…","status":"pending"}

# 3. Poll
curl localhost:8000/exports/3f2c… -H "Authorization: Bearer $TOKEN"
# {"job_id":"3f2c…","status":"processing","progress":42,"total_rows":800618,…}

# 4. Download (logged-in owner, or the signed download_url from the status/email — no login needed)
curl -OJ localhost:8000/exports/3f2c…/download -H "Authorization: Bearer $TOKEN"
```

Worker logs show the "email":

```bash
docker compose logs -f worker
```

### Running without Docker

You need Postgres and Redis running locally, then:

```bash
uv sync
cat > .env <<'EOF'
DATABASE_URL=postgresql+asyncpg://<user>@localhost:5432/exports
REDIS_URL=redis://localhost:6379/0
EXPORT_DIR=./exports
EOF
createdb exports && createdb exports_test
uv run alembic upgrade head
uv run python scripts/seed.py --rows 1000000 --truncate
uv run uvicorn app.main:app --port 8000          # terminal 1
uv run arq worker.settings.WorkerSettings        # terminal 2
uv run pytest -q                                 # uses <db>_test automatically
```

---

## Architecture

```mermaid
flowchart LR
    C[Client] -->|POST /exports| API[FastAPI<br/>AsyncSession / asyncpg]
    API -->|count + stream rows| PG[(Postgres<br/>orders, export_jobs)]
    API -->|≤10k: StreamingResponse| C
    API -->|>10k: INSERT job, 202| C
    API -->|enqueue_job _job_id=job_id| R[(Redis<br/>ARQ queue)]
    R --> W[ARQ worker<br/>AsyncSession / asyncpg<br/>cron: purge_expired]
    W -->|server-side cursor| PG
    W -->|write chunks| V[/exports-data volume<br/>/data/exports/job_id.csv/]
    W -->|progress %, completed, expires_at| PG
    W -->|email → console| LOG[stdout]
    C -->|GET /exports/id| API
    C -->|GET /exports/id/download| API
    API -->|FileResponse| V
```

Compose services: `api`, `worker`, `postgres`, `redis`, plus `mailpit` (optional, profile `mail`).
There is no separate scheduler: the hourly purge is an ARQ `cron_jobs` entry inside the worker.

```
app/
  main.py            app factory; lifespan creates the engine + ARQ pool
  config.py          pydantic-settings (.env)
  db.py              async engine, SessionLocal, get_session
  models.py          User, Order, ExportJob, enums
  schemas.py         request validation + filter normalisation
  api/auth.py        /auth/register, /auth/login, /auth/refresh, /auth/me
  api/deps.py        current_user (JWT bearer), ARQ pool
  api/exports.py     the three export endpoints + small-export streaming
  services/
    auth.py          argon2 password hashing, refresh + access JWTs
    exports.py       idempotency + concurrency + size decision (one transaction)
    query.py         build_orders_query / build_count_query (shared API + worker)
    jobs.py          job state transitions
    writers.py       CsvWriter / XlsxWriter
    storage.py       Storage protocol + LocalStorage
    tokens.py        HMAC download tokens
    notifier.py      Console / SMTP notifier, safe_notify
worker/
  settings.py        ARQ WorkerSettings (max_tries=4, job_timeout, cron)
  tasks.py           run_export, purge_expired
alembic/versions/0001_initial.py, 0002_users.py, 0003_simple_users.py
scripts/seed.py
tests/
```

---

## API

### Authentication (JWT)

`users` table: `id`, `username`, `email`, `password` (argon2 hash), `created_at`, `updated_at`.

| Step | Endpoint | Body | Result |
|---|---|---|---|
| 1 | `POST /auth/register` | `{"username", "email", "password"}` | `201` the user (no password) · `409` username/email taken · `422` invalid |
| 2 | `POST /auth/login` | `{"username" (or email), "password"}` | `200` `{"refresh_token", "token_type":"bearer", "expires_in": 604800}` (**7 days**) · `401` wrong username/password |
| 3 | `POST /auth/refresh` | `{"refresh_token"}` | `200` `{"access_token", "token_type":"bearer", "expires_in": 900}` (**15 min**) · `401` invalid/expired |
| 4 | any protected endpoint | header `Authorization: Bearer <access_token>` | `401` if missing, invalid or expired: go back to step 3 |

`GET /auth/me` returns the current user. The download endpoint also accepts the signed link from
the email, so that link works without logging in.

In Swagger (`/docs`): login → copy `refresh_token` → refresh → copy `access_token` → click
**Authorize** → paste it into **Value** (without the word `Bearer`).

### `POST /exports`

```json
{ "date_from": "2025-01-01", "date_to": "2025-03-31", "status": "paid", "format": "csv" }
```

- All filters are optional. `format` (`csv` | `xlsx`) is required.
- `status` can be a string or a list: `"paid"` or `["paid","shipped"]`. Allowed values are
  `pending`, `paid`, `shipped`, `cancelled` and `refunded`.
- Dates can be ISO dates or datetimes, in UTC (a datetime without a zone is taken as UTC). Both
  bounds are inclusive, and a date-only `date_to` covers the whole day.

| Outcome | Response |
|---|---|
| ≤ 10,000 rows (including 0) | `200`, the file streamed. `Content-Disposition: attachment; filename="orders.<ext>"` |
| > 10,000 rows, new request | `202` `{"job_id","status":"pending"}` + `Location: /exports/{id}` |
| > 10,000 rows, same request as a live job | `202` with the **existing** job's id and status |
| user already has 2 jobs pending/processing | `429` `{"detail":"max 2 concurrent export jobs"}` |
| invalid body (bad format/status, `date_from > date_to`, unknown field) | `422` |

### `GET /exports/{job_id}`

```json
{
  "job_id": "…", "status": "processing", "progress": 42, "total_rows": 180000,
  "attempts": 1, "error": null, "download_url": null, "expires_at": null
}
```

- `status` is one of `pending | processing | completed | failed`. An expired job shows as `failed`
  with `error: "download link expired"`.
- `progress` is 0 while pending, `processed_rows*100 // total_rows` while processing (capped at
  100), 100 when completed, and the last value when failed.
- `download_url` and `expires_at` are set only when the job is completed and not yet expired.
- `404` if the job doesn't exist or isn't yours.

### `GET /exports/{job_id}/download[?token=…]`

- Allowed for the logged-in owner, or for anyone holding a valid signed link token.
- Returns `200` with the file, `409` if the job isn't completed, `410` if it has expired, and
  `404` if the job is unknown or you are neither the owner nor holding a valid token.

---

## Design decisions

1. **ARQ instead of Celery, RQ or a custom worker.** The brief asks for async FastAPI with
   `AsyncSession`/asyncpg. ARQ is asyncio-native, so the worker uses exactly the same engine,
   session and query code as the API, with one database driver. It also provides retries (`Retry`
   + `max_tries`), job timeouts, cron (so there's no separate beat service), and caller-chosen job
   IDs (`_job_id`) that dedupe the queue. Celery is sync-first, so it would need a second sync
   engine or event-loop plumbing, and it is heavier. RQ is sync-only. A custom worker would have to
   re-implement retries and crash recovery. Trade-offs accepted: a smaller ecosystem, no built-in
   dashboard, and retries have to be explicit (see 9).
2. **Idempotency is enforced in Postgres.** The key is
   `sha256(user_id | canonical filters JSON | format)`. Filters are normalised first (status
   sorted and deduplicated, dates turned into ISO UTC), so key order, `"paid"` vs `["paid"]` and
   `2025-01-01` vs `2025-01-01T00:00:00Z` all give the same key. A **partial unique index**
   `(user_id, idempotency_key) WHERE status NOT IN ('failed','expired')` guarantees one live job
   per request. A completed job is returned until it expires; after failure or expiry, a new job
   is allowed. ARQ's `_job_id` is only a second guard.
3. **The concurrency limit uses `pg_advisory_xact_lock(hashtext(user_id))`.** The idempotency
   lookup, the active-job count, the row count and the INSERT all run in one transaction that is
   serialised per user. That means no table locks and no check-then-insert race: 5 concurrent
   distinct requests produce exactly 2 jobs and three `429`s (this is tested). `pending` counts as
   running. Small exports aren't jobs, so they are never blocked by the limit, and asking again
   for a job you already have returns that job rather than a `429`.
4. **The size decision uses an exact `count(*)`.** It is deterministic (the boundary at
   10,000/10,001 is tested) and backed by the `(status, created_at)` and `(created_at)` indexes.
5. **Files go on a shared volume, not in Postgres.** Storing them as `bytea` would bloat the WAL
   and force buffering. The `Storage` protocol means S3 plus presigned URLs is a drop-in, which
   also removes the shared-volume requirement when scaling across hosts.
6. **Expiry uses three pieces:** an `expires_at` column, an HMAC-signed token, and an hourly cron
   purge. The API treats `expires_at <= now()` as expired straight away, even before the purge
   runs. The purge marks those jobs `expired` and deletes their files.
7. **Memory stays low.** Both paths use server-side cursors (`stream()` + `yield_per=5000`),
   openpyxl runs in write-only mode, downloads are `FileResponse` sent in chunks, and seeding is
   batched with `COPY`. Measured: the worker process sits at about 21 MB RSS after exporting
   800k rows.
8. **Jobs are enqueued after commit,** so the worker never races an uncommitted row. If the
   enqueue itself was lost (for example Redis blipped), sending the same request again re-enqueues
   the pending job; ARQ ignores a `_job_id` it already has.
9. **Retries are explicit.** ARQ only re-runs a job when the task raises `arq.Retry`, or when the
   worker dies or times out. `run_export` catches failures and raises `Retry(defer=5s, 10s, 20s)`
   for tries 1–3. On try 4 it marks the job `failed` and sends a "failed" email, so that's
   1 attempt + 3 retries. Progress resets to 0 on each attempt.
10. **Crash recovery.** ARQ only removes a job from the queue once it finishes, so if the worker
    dies the job runs again after `job_timeout`, and that counts against `max_tries`. The task is
    idempotent: it does nothing if the job is already completed, and the output file is truncated
    on every attempt. Files are written to `<id>.<ext>.tmp` and `os.replace`d into place, so a
    half-written file is never served. The hourly cron also fails jobs stuck in `processing` long
    after ARQ would have given up, so they stop taking up the user's slots.
11. **Progress is written every 5k rows,** which is 200 small UPDATEs for 1M rows. Each one runs in
    its own short transaction, so the poller sees it right away.
12. **CSV streams row by row; XLSX is built on disk first.** An xlsx file is a zip container and
    can't be emitted incrementally. It's generated in write-only mode into a temp file, sent with
    `FileResponse`, and deleted afterwards. Memory stays constant either way.
13. **Blocking work runs off the event loop.** File writes, `wb.save` and `smtplib` go through
    `asyncio.to_thread`, so one job's disk I/O doesn't stall the other jobs the worker is running
    (`max_jobs=10`).
14. **A mail failure never triggers a re-export.** `safe_notify` logs it and carries on.
15. **Stateless JWT auth with a normalised `users` table.** Login checks the password (argon2id
    hash, never stored or returned) and returns a long-lived **refresh token** (7 days). The
    refresh endpoint turns it into a short-lived **access token** (15 min), which every protected
    call sends as `Authorization: Bearer …`. Nothing about tokens is stored: both are signed JWTs
    with **different secrets** and a `type` claim, so a refresh token is never accepted as an
    access token or the other way round. Refresh also checks that the user still exists, and every
    request loads the user from the database, so a deleted user is locked out at once.
    `export_jobs.user_id` is a **foreign key** to `users.id`, and the email lives only in `users`
    (the worker joins to find it). Login gives the same `401` for an unknown user and a wrong
    password, with the same hashing time, so it doesn't reveal which usernames exist. Trade-off of
    staying stateless: a refresh token can't be revoked before it expires; a token table or a
    per-user version number would add that.

---

## Email

`NOTIFIER=console` (the default) logs a boxed email to the worker's stdout. To use real SMTP
through Mailpit:

```bash
# in .env: NOTIFIER=smtp  (SMTP_HOST=mailpit, SMTP_PORT=1025 already set)
docker compose --profile mail up --build
open http://localhost:8025
```

---

## Tests

```bash
make test            # in Docker, against the compose postgres (exports_test database)
uv run pytest -q     # locally; uses DATABASE_URL's database name + "_test"
```

The tests run against **real Postgres**, because the guarantees (partial unique index, advisory
lock) live in the database:

- `test_size_decision.py`: 10,000 rows stream and 10,001 become a job, the xlsx parses, 0 rows
  gives a header-only file, filters are applied, and input is validated.
- `test_idempotency.py`: the same request gives the same job, equivalent bodies give the same key,
  10 concurrent identical POSTs give 1 job and 1 enqueue, and a failed or expired job allows a
  new one.
- `test_concurrency_limit.py`: pending and processing both count, completed frees a slot, 5
  concurrent distinct POSTs give exactly 2 jobs, other users aren't affected, and small exports
  aren't blocked.
- `test_auth.py`: register (lowercase username/email, hashed password, duplicate username or
  email gives 409, validation), the full login → refresh → access flow, login by email,
  wrong password and unknown user both give 401, a refresh token works many times, refresh and
  access tokens can't be swapped, fake/expired/tampered tokens give 401, a deleted user can't
  refresh, protected endpoints need a token, and users can't see each other's jobs.
- `test_worker.py`: `Retry` with 5/10/20 s backoff, failure plus email on the last try, csv and
  xlsx happy paths, a no-op on a completed job, the stale file is truncated, progress is bounded,
  download access rules (owner, token, tampered or expired token), expired gives `410` and
  not-ready gives `409`, and the purge.

---

## Production notes

- **Storage:** an S3 `Storage` implementation plus presigned URLs, with no shared volume.
- **Auth:** refresh tokens, roles, password reset; or delegate to an OIDC provider.
- **Status push:** SSE or WebSocket backed by Postgres `LISTEN/NOTIFY`, instead of polling.
- **Dead letters:** alert on, or reprocess, permanently failed jobs.
- **Metrics:** job duration, queue depth, failures (Prometheus), plus structured logs.
- **Scaling:** run more worker replicas (ARQ shares one Redis queue). The per-user limit is
  already enforced in the database, so it holds across any number of API or worker instances.
- **Large counts:** for very large tables, cache counts or use an estimate above a high threshold.
