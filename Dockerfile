FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Without this the container runs UTC and an expense logged after 7pm PKT is dated
# to the previous day. Override TZ for a different local time.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Karachi \
    EXPENSE_TRACKER_DB=/data/expenses.db \
    EXPENSE_TRACKER_BACKUP_DIR=/backups \
    EXPENSE_TRACKER_TRANSPORT=http \
    EXPENSE_TRACKER_HOST=0.0.0.0 \
    EXPENSE_TRACKER_PORT=8000

EXPOSE 8000

WORKDIR /app

# Dependencies in their own layer so editing source doesn't re-resolve them.
RUN uv pip install --system --no-cache "mcp>=2.0.0"

COPY pyproject.toml README.md ./
COPY expense_tracker ./expense_tracker
RUN uv pip install --system --no-cache --no-deps .

RUN useradd --uid 10001 --create-home app \
    && mkdir -p /data /backups \
    && chown -R app:app /data /backups /app
USER app

ENTRYPOINT ["expense-tracker"]
