ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
USER root
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir '.[speech]' && (id -u audit >/dev/null 2>&1 || useradd --create-home audit)
RUN mkdir -p /srv/.local/uploads /srv/.local/models && chown -R audit:audit /srv/.local
COPY alembic.ini ./
COPY migrations ./migrations
USER audit
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-graceful-shutdown", "30"]
