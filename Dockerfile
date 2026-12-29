FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ARG GIT_SHA=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app:/app/src \
    PORT=8000 \
    GIT_SHA=${GIT_SHA} \
    FLIPCHECK_EXIT_ON_TIMEOUT=1 \
    FLIPCHECK_EXIT_ON_RSS=1

WORKDIR /app

COPY requirements.lock /app/requirements.lock

RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /app/requirements.lock \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

COPY --chown=appuser:appuser pyproject.toml requirements.in requirements.lock LICENSE ACKNOWLEDGMENTS.md /app/
COPY --chown=appuser:appuser contracts /app/contracts
COPY --chown=appuser:appuser db /app/db
COPY --chown=appuser:appuser src /app/src
COPY --chown=appuser:appuser data/presets /app/data/presets
COPY --chown=appuser:appuser scripts/seed_cache.py /app/scripts/seed_cache.py

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn flipcheck_api.app:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1"]
