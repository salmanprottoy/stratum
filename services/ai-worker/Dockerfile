# Build context is the repository root.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app
COPY services/ai-worker/pyproject.toml services/ai-worker/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY services/ai-worker/src ./src
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
RUN useradd --uid 10001 --create-home stratum
WORKDIR /app
COPY --from=build --chown=stratum:stratum /app /app
USER stratum
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
EXPOSE 9090
CMD ["python", "-m", "stratum_worker"]
