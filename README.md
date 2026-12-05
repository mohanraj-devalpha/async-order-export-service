# Order Export Service

A small service for exporting orders as CSV or Excel. You pick a date range, a status and a format.
If the result is small (10,000 rows or fewer) you get the file back right away. If it's bigger, the
request turns into a background job: you can check its progress, and when it's done you get an
email with a download link that works for 24 hours.

Built with FastAPI (async), SQLAlchemy 2.0 with `AsyncSession` and asyncpg, an ARQ worker on Redis,
Alembic for migrations, and Postgres 16.

## Getting started

You need Docker. From the project folder:

```bash
cp .env.example .env
make up        # starts postgres, redis, the api and the worker
```

Leave that running, and in a second terminal load the sample data:

```bash
make seed      # loads 1 million sample orders (takes under a minute)
```

The API runs on http://localhost:8000 and the Swagger docs are at http://localhost:8000/docs.
Postgres is exposed on port 5434, in case you already have a local Postgres on 5432.

The "emails" are printed in the worker logs:

```bash
docker compose logs -f worker
```

### Trying it out

Every export endpoint needs a login. The flow is: register once, log in to get a refresh token,
then exchange that for an access token.

```bash
curl -X POST localhost:8000/auth/register -H 'Content-Type: application/json' \
  -d '{"username":"alice","email":"alice@example.com","password":"password123"}'

REFRESH=$(curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"password123"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["refresh_token"])')

TOKEN=$(curl -s -X POST localhost:8000/auth/refresh -H 'Content-Type: application/json' \
  -d "{\"refresh_token\":\"$REFRESH\"}" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
```

A small export comes straight back as a file:

```bash
curl -X POST localhost:8000/exports -o small.csv \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"date_from":"2026-06-01","date_to":"2026-06-01","status":"paid","format":"csv"}'
```

A big one returns `202` with a job id:

```bash
curl -i -X POST localhost:8000/exports \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"status":["paid","shipped"],"format":"xlsx"}'
# {"job_id":"3f2c...","status":"pending"}

curl localhost:8000/exports/<job_id> -H "Authorization: Bearer $TOKEN"
# {"status":"processing","progress":42,"total_rows":800618,...}

curl -OJ localhost:8000/exports/<job_id>/download -H "Authorization: Bearer $TOKEN"
```

In Swagger it's the same: call `/auth/login`, paste the refresh token into `/auth/refresh`, then
click Authorize and paste the access token.

### Running without Docker

You'll need Postgres and Redis running locally and [uv](https://docs.astral.sh/uv/) installed.

```bash
uv sync
createdb exports && createdb exports_test
# create a .env with DATABASE_URL=postgresql+asyncpg://<you>@localhost:5432/exports,
# REDIS_URL=redis://localhost:6379/0 and EXPORT_DIR=./exports
uv run alembic upgrade head
uv run python scripts/seed.py --rows 1000000 --truncate
uv run uvicorn app.main:app --port 8000        # one terminal
uv run arq worker.settings.WorkerSettings      # another terminal
```

## Architecture

```mermaid
flowchart LR
    C[Client] -->|POST /exports| API[FastAPI]
    API -->|count / read orders| PG[(Postgres)]
    API -->|small: file in the response| C
    API -->|big: save job, return 202| C
    API -->|enqueue job| R[(Redis)]
    R --> W[ARQ worker]
    W -->|read orders in batches,<br/>update progress| PG
    W -->|write file| F[/exports volume/]
    W -->|email| M[console / SMTP]
    C -->|GET status, download| API
    API -->|send file| F
```

There are four containers: `api`, `worker`, `postgres` and `redis`. The hourly cleanup of
expired files runs as a cron job inside the worker, so there's no separate scheduler.

The code is laid out like this:

```
app/
  api/          routes: auth.py, exports.py, deps.py (current user from the token)
  services/     the actual logic: export decisions, job updates, file writers,
                download tokens, password hashing, email
  models.py     users, orders, export_jobs
  schemas.py    request and response models
worker/
  tasks.py      run_export and the hourly purge
  settings.py   ARQ settings (retries, timeout, cron)
alembic/        migrations
scripts/seed.py loads the sample orders
tests/
```

## API

**Auth**

- `POST /auth/register` with `username`, `email`, `password` creates a user.
- `POST /auth/login` with `username` (or email) and `password` returns a refresh token that lasts 7 days.
- `POST /auth/refresh` with that `refresh_token` returns an access token that lasts 15 minutes.
- `GET /auth/me` returns the logged-in user.

Protected routes expect `Authorization: Bearer <access_token>`. When it expires you get a `401`
and can call `/auth/refresh` again.

**`POST /exports`**

```json
{ "date_from": "2025-01-01", "date_to": "2025-03-31", "status": "paid", "format": "csv" }
```

Only `format` (`csv` or `xlsx`) is required. `status` can be a single value or a list, and dates
are inclusive and treated as UTC.

- 10,000 rows or fewer: `200` with the file.
- More than that: `202` with a `job_id`. If you already have a live job for the exact same request,
  you get that job back instead of a new one.
- If you already have 2 jobs running: `429`.
- Bad input: `422`.

**`GET /exports/{job_id}`** returns the status (`pending`, `processing`, `completed` or `failed`),
progress as a percentage, the number of attempts, and the download link once it's ready. You only
see your own jobs.

**`GET /exports/{job_id}/download`** returns the file. It works if you're the owner, or if you use
the signed link from the email (no login needed). It gives `409` if the job isn't finished yet and
`410` once the 24 hours are up.

## Design decisions

**Why ARQ for the background worker.** The API is fully async, and I wanted the worker to share the
same database code instead of maintaining a second, synchronous version. ARQ runs on asyncio, so the
worker uses the same engine, sessions and queries as the API. It also gives me retries, timeouts,
cron jobs and the ability to set my own job id, all on top of plain Redis. Celery would have needed
a separate sync database setup plus a beat process for scheduled tasks, RQ is sync only, and writing
my own worker would have meant rebuilding retries and crash recovery. The downside is a smaller
community and no built-in dashboard.

**Small vs. large exports.** I count the matching rows first with a plain `count(*)`, which the
indexes on `status` and `created_at` keep fast. That makes the 10,000 cut-off exact and easy to test.
Small CSVs stream row by row. Small Excel files are built in a temp file first, because an `.xlsx` is
really a zip archive and can't be sent until it's complete; the temp file is deleted once it has
been sent.

**Not creating duplicate jobs.** Each request gets a key: a hash of the user id, the filters and the
format. The filters are normalised first, so `"paid"` and `["paid"]`, or the same fields in a
different order, give the same key. A partial unique index in Postgres allows only one live job per
key, so a double click or a client retry returns the existing job. Once a job has failed or expired,
the same request can start a new one.

**The two-jobs-per-user limit.** Checking "how many jobs does this user have?" and then inserting a
new one is a race: two requests arriving at the same moment would both see one job and both insert.
To avoid that, each request first takes a Postgres advisory lock on the user's id
(`pg_advisory_xact_lock`). Requests from the same user then run one after another, while different
users aren't affected. I used an advisory lock rather than a row lock because when a user has no
jobs yet there's no row to lock. The lock is released automatically when the transaction ends.

**Retries.** If an export fails, the worker retries it after 5, 10 and then 20 seconds. After the
fourth failed attempt the job is marked `failed` and the user gets an email saying so. Every attempt
starts the file from scratch, and the file is written under a `.tmp` name and only renamed when it's
finished, so a half-written file is never served. If the worker dies in the middle of a job, ARQ
runs it again.

**Keeping memory low.** Rows are read from Postgres with a server-side cursor, 5,000 at a time, and
written straight to the file. Excel files use openpyxl's write-only mode. In practice the worker
stays at around 21 MB while exporting 800k rows. Progress is saved after every batch, so the status
endpoint is always up to date.

**Download expiry.** When a job finishes it gets an `expires_at` 24 hours ahead. The download link
carries an HMAC-signed token, so it can't be edited by hand, and the API checks `expires_at` on every
download. Once a link has expired it returns `410` straight away. An hourly cron job in the worker
then marks old jobs as expired and deletes their files.

**Files on disk, not in the database.** Export files live on a shared Docker volume. Putting large
files in Postgres would bloat it. Storage sits behind a small interface, so moving to S3 later would
be a contained change.

**Jobs are queued after the database commit.** That way the worker can never pick up a job that
isn't saved yet. If queueing fails (Redis is briefly down, for example), sending the same request
again re-queues the existing job, and ARQ ignores it if it's already queued.

**Email.** By default emails are just printed to the worker log. Setting `NOTIFIER=smtp` sends
real email (there's an optional Mailpit container for this:
`docker compose --profile mail up`, then open http://localhost:8025). If sending an email fails,
it's logged; it never causes the export to run again.

**Auth.** Passwords are hashed with argon2. Login gives a long-lived refresh token, and that's
exchanged for a short-lived access token. Nothing about tokens is stored in the database: both are
signed JWTs, using different secrets and a `type` field, so one can't be used in place of the other.
The trade-off is that a refresh token can't be revoked before it expires. A wrong password and an
unknown username return the same error, so the API doesn't reveal which usernames exist.

## Tests

```bash
make test          # runs in Docker against a separate exports_test database
uv run pytest -q   # or locally
```

The tests use a real Postgres database rather than mocks, since the important guarantees (the
unique index and the advisory lock) live in the database. They cover:

- **Size decision:** exactly 10,000 rows returns the file, 10,001 creates a job, empty results,
  filters and input validation.
- **Idempotency:** the same request returns the same job, equivalent requests match, ten identical
  requests sent at once create just one job, and a failed job allows a new one.
- **Concurrency limit:** the third job is refused, pending jobs count, finished jobs free up a slot,
  five different requests sent at once give exactly two jobs, and other users aren't blocked.
- **Worker:** the retry timings, the final failure and its email, CSV and Excel output, download
  rules, expiry and cleanup.
- **Auth:** register, login, refresh, bad or expired tokens, and users can't see each other's jobs.
