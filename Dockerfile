FROM node:22-bookworm-slim AS opencode
ARG OPENCODE_VERSION=2.1.4
RUN npm install -g @opencode/cli@${OPENCODE_VERSION}

FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend/src \
    VIRTUAL_ENV=/app/.venv \
    PATH=/app/.venv/bin:$PATH

COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /uvx /bin/
COPY --from=opencode /usr/local/bin/ /usr/local/bin/
COPY --from=opencode /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates libstdc++6 libatomic1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock README.md alembic.ini ./
RUN uv sync --frozen --no-dev --no-install-project

COPY backend ./backend
COPY migrations ./migrations
RUN uv sync --frozen --no-dev
RUN useradd --uid 1000 --create-home runner \
 && mkdir -p /app/data \
 && chown runner:runner /app/data

USER runner

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
