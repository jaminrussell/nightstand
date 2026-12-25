FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim

ADD --checksum=sha256:d66472624f07902b06cbf5ea6d92f23901171010586574ff11a58ba0436a0337 \
    --chmod=0755 \
    https://github.com/pgaskin/kepubify/releases/download/v5.1.0/kepubify-linux-64bit \
    /usr/local/bin/kepubify

WORKDIR /srv

COPY backend/pyproject.toml ./
COPY backend/app ./app
RUN pip install --no-cache-dir .

COPY --from=web /web/dist ./static

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data /drop \
    && chown -R app:app /srv /data /drop

USER app

ENV DATA_DIR=/data \
    DROP_DIR=/drop \
    STATIC_DIR=/srv/static \
    KEPUBIFY_PATH=/usr/local/bin/kepubify

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8787/api/health', timeout=4)"

# An open page keeps an event stream open. The time limit lets the server stop anyway.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8787", "--workers", "1", "--no-access-log", "--timeout-graceful-shutdown", "5"]
