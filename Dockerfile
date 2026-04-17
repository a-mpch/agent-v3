FROM python:3.12-slim

# System deps for asyncpg (libpq-dev) and uv.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates libpq-dev \
    && rm -rf /var/lib/apt/lists/* \
    && curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv

WORKDIR /app

# Copy manifest first so uv sync caches independently of source edits.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# Source + migrations + config + upstream fixture schemas (needed by
# `audit-agents migrate --target all` to bootstrap chilecompra /
# ministries / dipres DDL when their data volumes are empty).
COPY src/ ./src/
COPY migrations/ ./migrations/
COPY config/ ./config/
COPY tests/fixtures/schema/ ./tests/fixtures/schema/

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1

EXPOSE 9100

ENTRYPOINT ["audit-agents"]
CMD ["--help"]
