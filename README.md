# Order Export Service

This service lets a user export their orders as a CSV or Excel file.

You send a filter (a date range, one or more statuses, and the format you want). If the result is
small, up to 10,000 rows, the file comes back in the same response. If it's bigger, the API creates
a background job instead and replies right away with a job id. You can check how far along the job
is, and once it's finished you get an email with a download link. The link stays valid for 24 hours.

A few rules the service sticks to:

- Sending the same request twice doesn't create two jobs. You get the first one back.
- A user can't have more than 2 jobs running at the same time.
- A failed job is retried up to 3 times before it's marked as failed.
- Memory use stays low even for a million-row export.

**Stack:** FastAPI (async), SQLAlchemy 2.0 with `AsyncSession` and asyncpg, ARQ for the background
worker, Redis, Postgres 16, Alembic, Docker Compose.

## Setup

You only need Docker installed.

**1. Create a `.env` file** in the project root. These values work as-is for local use:

```
DATABASE_URL=postgresql+asyncpg://app:app@postgres:5432/exports
REDIS_URL=redis://redis:6379/0
EXPORT_DIR=/data/exports
PUBLIC_BASE_URL=http://localhost:8000
SECRET_KEY=change-me
JWT_SECRET=change-me-to-a-long-random-string
JWT_REFRESH_SECRET=change-me-to-another-long-random-string
JWT_EXPIRE_MINUTES=15
REFRESH_EXPIRE_DAYS=7
SYNC_EXPORT_MAX_ROWS=10000
MAX_ACTIVE_JOBS_PER_USER=2
DOWNLOAD_TTL_HOURS=24
NOTIFIER=console
```

**2. Start everything:**

```bash
docker compose up -d --build
```

This starts four containers: Postgres, Redis, the API and the worker. The API applies the database
migrations by itself when it starts.

**3. Load the sample data** (1 million orders, takes under a minute):

```bash
make seed
```

That's it. The API is now at http://localhost:8000, and the interactive docs are at
http://localhost:8000/docs.

Postgres is published on port **5434** rather than 5432, so it won't clash with a Postgres you
might already have running locally.

### Trying it out

The quickest way is the Swagger page at `/docs`:

1. `POST /auth/register` to create a user.
2. `POST /auth/login` with that username and password. It returns a `refresh_token`.
3. `POST /auth/refresh` with the refresh token. It returns an `access_token`.
4. Click **Authorize** at the top of the page and paste the access token.
5. `POST /exports` with a body like `{"status": "paid", "format": "csv"}`.
6. If you got a `job_id` back, use `GET /exports/{job_id}` to follow the progress and
   `GET /exports/{job_id}/download` once it says `completed`.

Emails aren't really sent by default. They're printed in the worker's log:

```bash
docker compose logs -f worker
```

### Running the tests

```bash
make test
```

The tests run inside Docker against a separate `exports_test` database, so they never touch the
data you seeded.

### Useful commands

| Command | What it does |
|---|---|
| `make up` | build and start everything (in the foreground) |
| `make down` | stop everything |
| `make seed` | load 1M sample orders |
| `make test` | run the test suite |
| `make lint` | check code style with ruff |

## Architecture

```mermaid
flowchart LR
    U[User] -->|request export| API[FastAPI]
    API -->|count and read orders| DB[(Postgres)]
    API -->|small: file in the response| U
    API -->|big: save job, reply 202| U
    API -->|queue the job| Q[(Redis)]
    Q --> W[ARQ worker]
    W -->|read orders in batches,<br/>save progress| DB
    W -->|write the file| F[(Export files)]
    W -->|send email| E[Email / console]
    U -->|check status, download| API
    API -->|read the file| F
```

What happens for a large export:

1. The API checks the user's token and works out how many rows the filter matches.
2. Over 10,000 rows, it saves a new job in Postgres with status `pending` and puts the job id on
   the Redis queue.
3. The worker picks it up, reads the orders 5,000 at a time, writes them to a file and updates the
   job's progress after each batch.
4. When it's done, the job is marked `completed`, gets an expiry time 24 hours later, and the user
   gets an email with a signed download link.
5. Once an hour, the worker removes files whose links have expired.

The code is split like this:

```
app/
  api/         the HTTP routes (auth and exports)
  services/    the logic: deciding what to do with an export, updating jobs,
               writing CSV/Excel, signing download links, hashing passwords, email
  models.py    database tables: users, orders, export_jobs
worker/        the ARQ worker: running exports, retries, hourly cleanup
alembic/       database migrations
scripts/       the seed script
tests/
```

## Design decisions

### Why ARQ

The API is fully async, and I wanted the worker to reuse the same database code rather than keep a
second, synchronous version of it. ARQ runs on asyncio, so the worker uses the same engine,
sessions and queries as the API. It also gives me retries, timeouts, scheduled jobs and custom job
ids, and all it needs is Redis.

I looked at the alternatives too. Celery is built around synchronous code, so it would have needed
its own database setup plus a separate "beat" process for the hourly cleanup. RQ is synchronous
only.

### Why async FastAPI with AsyncSession

Most of the time spent on a request is waiting on the database. With async, one process can serve
many users while those queries run, instead of tying up a thread per request. asyncpg is also the
fastest Postgres driver for Python, and its server-side cursors let me stream rows instead of
loading them all into memory.

### Small vs. large exports

Before anything else, the API runs a `count(*)` with the same filters. It's exact, so the
10,000-row cut-off behaves the same every time, and the indexes on `status` and `created_at` keep
it quick.

Small CSV exports are streamed row by row as they're read. Small Excel exports are built in a
temporary file first and then sent. An `.xlsx` file is really a zip archive, and it isn't valid
until the last byte is written, so it can't be streamed the same way. The temporary file is
deleted once it's been sent.

### Not creating the same job twice

Every request gets a key: a hash of the user id, the filters and the format. The filters are
cleaned up before hashing, so `"paid"` and `["paid"]`, or the same fields in a different order,
produce the same key. If the user already has a live job with that key, the API returns it instead
of creating a new one.

On top of that, a unique index in Postgres allows only one live job per key, so even if two
requests slipped through at the same instant, the database would refuse the second one. Once a job
has failed or expired, the same request is allowed to start a fresh job.

### Max 2 running jobs per user

The obvious approach is to count the user's running jobs and insert a new one if there are fewer
than two. The catch is that two requests arriving at the same moment can both count "1" and both
insert, leaving the user with three.

To prevent that, each request first takes a Postgres advisory lock tied to the user's id. Requests
from the same user then go through one at a time, while other users aren't held up at all. I chose
an advisory lock over locking rows because a user with no jobs yet has no rows to lock, and the
lock is released automatically when the transaction finishes. Jobs that are `pending` count
towards the limit as well as `processing` ones.

### Retries

If an export fails, the worker tries again after 5 seconds, then 10, then 20. If the fourth
attempt also fails, the job is marked `failed` and the user gets an email saying so. Each attempt
starts the file from scratch.

Files are written under a temporary name and only renamed when they're complete, so nobody can
download a half-written file. If the worker crashes in the middle of a job, ARQ runs it again.

### Low memory

Rows are read with a server-side cursor 5,000 at a time and written straight to the file, so
memory use doesn't grow with the size of the export. Excel files are written with openpyxl's
write-only mode for the same reason. In practice the worker stayed around 21 MB while exporting
800,000 rows.

### Download links that expire after 24 hours

When a job finishes, it gets an `expires_at` time 24 hours ahead. The download link includes a
token signed with a secret key, so nobody can change the job id or the expiry in the URL. Every
download checks the expiry, and after 24 hours it returns `410 Gone`. The hourly cleanup then marks
those jobs as expired and deletes their files so the disk doesn't fill up.

### Files on disk, not in the database

Export files are stored on a Docker volume shared by the API and the worker. Putting files of
that size into Postgres would bloat the database for no real benefit. File access goes through a
small storage interface, so switching to S3 later would be a contained change.

### Authentication

Passwords are hashed with argon2 and never returned by the API. Logging in gives a refresh token
that lasts 7 days; that is exchanged for an access token that lasts 15 minutes, which is what the
export endpoints accept. Neither token is stored in the database. They're signed JWTs using two
different secrets, so a refresh token can't be used as an access token or the other way round.

The trade-off of keeping this stateless is that a refresh token can't be cancelled before it
expires. Adding a token table, or a version number on the user, would fix that if it were needed.

### Email

By default the "email" is just printed to the worker log, which is enough for local use. Setting
`NOTIFIER=smtp` sends real email through the SMTP settings. If sending fails, it's logged and the
job is left as it is. A mail problem never makes the export run again.

## Tests

The tests run against a real Postgres database rather than mocks, because the important
guarantees (the unique index and the advisory lock) only exist inside the database.

- **Size decision:** exactly 10,000 rows returns the file, 10,001 creates a job, empty results
  give a file with just the header, and filters and validation behave correctly.
- **Idempotency:** the same request returns the same job, equivalent requests match, and ten
  identical requests sent at once still create only one job.
- **Concurrency limit:** a third job is refused with `429`, pending jobs count, finished jobs free
  a slot, five different requests sent at once produce exactly two jobs, and other users aren't
  affected.
- **Worker:** the retry delays, the final failure and its email, CSV and Excel output, download
  permissions, expiry and the cleanup.
- **Auth:** registering, logging in, refreshing, and rejecting expired or tampered tokens.
