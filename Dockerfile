# One image for every service (web, scheduler, recorder, worker, publisher, notifier).
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai DATA_DIR=/data STATIC_DIR=/app/frontend MASTER_KEY_FILE=/run/secrets/master_key

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-noto-cjk tini curl ca-certificates tzdata procps \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10001 app && useradd -u 10001 -g app -m -d /home/app -s /usr/sbin/nologin app

WORKDIR /app/backend
COPY backend/requirements.txt backend/requirements.lock* ./
# the lock pins tested versions; requirements.txt then adds anything new since the lock was made
RUN if [ -s requirements.lock ]; then pip install -r requirements.lock; fi && pip install -r requirements.txt

COPY backend/app ./app
COPY backend/migrations ./migrations
COPY backend/alembic.ini ./alembic.ini
COPY frontend /app/frontend
RUN rm -rf /app/frontend/tests && mkdir -p /data && chown -R app:app /data /app

USER app
EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "app.run"]
CMD ["web"]
