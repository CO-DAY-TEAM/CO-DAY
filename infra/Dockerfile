FROM node:24-slim AS frontend
WORKDIR /frontend
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN corepack pnpm install --frozen-lockfile
COPY frontend/ ./
RUN corepack pnpm build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.12 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY backend/pyproject.toml backend/alembic.ini backend/
COPY backend/coday/ backend/coday/
COPY backend/alembic/ backend/alembic/
RUN uv sync --frozen --no-dev
COPY --from=frontend /frontend/dist frontend/dist
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "coday.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
