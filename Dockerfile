FROM python:3.12-slim
RUN pip install --no-cache-dir uv
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
COPY pyproject.toml uv.lock ./
# dev deps included so `make test` / `make lint` can run inside the api container
RUN uv sync --frozen
COPY . .
RUN chmod +x entrypoint.sh && mkdir -p /data/exports
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
