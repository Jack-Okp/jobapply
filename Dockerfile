# JobApply hosted image: app + headless Chromium. Persistent data lives in /data (mount a volume there).
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOSTED=1 \
    IN_DOCKER=1 \
    HEADLESS=1 \
    DATA_DIR=/data \
    PORT=8000

# fonts: needed so CV PDFs keep accents and bullets; curl: healthcheck; tini: clean shutdown of the browser processes
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core fonts-liberation curl tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY app ./app
COPY static ./static

# run as an unprivileged user
RUN useradd --create-home --uid 10001 app \
 && mkdir -p /data \
 && chown -R app:app /data /app \
 && chmod -R a+rX /ms-playwright
USER app

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT}/healthz" || exit 1

ENTRYPOINT ["tini", "--"]
# One worker on purpose: searches and applications run as background tasks inside this process and the
# database is SQLite. Behind a proxy (Render, Railway, Caddy...) forwarded headers are trusted.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
