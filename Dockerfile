FROM python:3.13-alpine

ARG APP_VERSION=1.1.0
LABEL org.opencontainers.image.title="Plex Jellyfin Watch Sync" \
      org.opencontainers.image.description="Stateful bidirectional Plex and Jellyfin watched-state synchronization" \
      org.opencontainers.image.version="${APP_VERSION}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_PATH=/config/plex-jellyfin-sync.conf

RUN addgroup -S -g 1000 app \
    && adduser -S -D -u 1000 -G app -h /app app

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --requirement requirements.txt

COPY --chown=app:app sync.py ./
RUN chmod 0555 /app/sync.py && mkdir -p /config && chown app:app /config

USER app

ENTRYPOINT ["python", "/app/sync.py"]
