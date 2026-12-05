.PHONY: up down seed migrate test lint fmt

up:
	docker compose up --build

down:
	docker compose down

seed:
	docker compose run --rm api python scripts/seed.py --rows 1000000 --truncate

migrate:
	docker compose run --rm api alembic upgrade head

test:
	docker compose run --rm --entrypoint "" \
		-e DATABASE_URL=postgresql+asyncpg://app:app@postgres:5432/exports_test \
		api pytest -q

lint:
	docker compose run --rm --no-deps --entrypoint "" api sh -c "ruff check . && ruff format --check ."

fmt:
	uv run ruff check --fix . && uv run ruff format .
