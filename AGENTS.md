# Nightstand — AI Agent Guide

This file is written for AI agents (Claude Code, OpenAI Codex, Gemini, Cursor, etc.) deploying, configuring, troubleshooting, or modifying **Nightstand**.

## What Nightstand Is

Nightstand is a single-container, single-process self-hosted web app (FastAPI + SQLite + React PWA + pinned `kepubify v5.1.0`) for discovering books, acquiring EPUBs, converting them to KEPUB, and syncing wirelessly to stock Kobo e-readers over Kobo's native sync protocol.

Read [README.md](README.md) and [docs/DEPLOY.md](docs/DEPLOY.md) for deployment details, and [docs/SPEC-BACKEND.md](docs/SPEC-BACKEND.md) / [docs/SPEC-UI.md](docs/SPEC-UI.md) for full architecture contracts.

---

## Non-Negotiable Invariants

1. **Single process only (`--workers 1`):** The job runner, watchdog, drop-folder watcher, and SSE event bus live in-process. Never scale uvicorn to multiple workers.
2. **Local POSIX storage for `DATA_DIR`:** SQLite runs in WAL mode. Do not mount `DATA_DIR` on network shares (NFS/SMB) or broken symlink paths. The container runs as UID/GID `1000` (`chown -R 1000:1000`).
3. **Never leak secrets or tokens:**
   - Never commit `.env` or print API keys, PINs, or Kobo/OPDS tokens in logs or chat replies.
   - Disable reverse-proxy access logs (`access_log off`) on `/kobo/*` and `/opds/*` so per-user sync tokens are not written to disk.
4. **Exact `PUBLIC_BASE_URL`:** Every Kobo sync URL and CSRF `Origin` check depends on `PUBLIC_BASE_URL`. Opening the app at a different origin causes `403 BAD_ORIGIN`.
5. **Preserve Kobo sync safety:**
   - Never overwrite `reading_services_host` or emit `x-kobo-sync` headers in the Kobo store proxy.
   - Removals use `ChangedEntitlement` with `IsRemoved: true` (not `DeletedEntitlement`).
   - Replacing a book file must create a new `kobo_uuid` (never mutate an existing file in place).
   - Never send a device's own reading position back to it, and drop page-1 positions on finished books.
6. **Clean-room licensing:** Never copy GPL-3 code from Calibre-Web or similar projects into this MIT repository.

---

## Deploying Nightstand for a User

When asked to deploy Nightstand on a user's machine or server, follow this sequence:

1. **Ask only for missing decisions:**
   - Public HTTPS URL (`PUBLIC_BASE_URL`, e.g. `https://books.example.com`)
   - Reverse proxy / tunnel setup (Nginx, NPM, Caddy, Traefik, Cloudflare Tunnel, or LAN-only)
   - Which optional acquisition sources they want enabled (Project Gutenberg, EPUB upload, and drop folder work with zero keys; Shelfmark, Prowlarr + TorBox, Standard Ebooks, Google Books, and Hardcover are optional)
2. **Create `.env` from [.env.example](.env.example)** with `chmod 600 .env`:
   - Set `PUBLIC_BASE_URL`, `APP_BIND`, `APP_PORT`, `TZ`, `DATA_DIR`, `DROP_DIR`, `STORE_COUNTRY`, `LANGUAGES`.
   - Set `TRUSTED_PROXIES` to include the reverse proxy IP(s), tunnel host IP (if any), and Docker bridge CIDR (`172.16.0.0/12`) so failed PIN rate limits track real visitor IPs rather than the proxy IP.
   - If using the optional Shelfmark sidecar, generate `SHELFMARK_API_KEY` with `openssl rand -hex 32`, set `SHELFMARK_URL=http://shelfmark:8084`, and keep `SHELFMARK_SOURCES=auto`.
3. **Prepare storage and start Docker Compose:**
   ```bash
   mkdir -p data drop shelfmark/books shelfmark/config
   sudo chown -R 1000:1000 data drop shelfmark
   docker compose up -d --build                      # core only
   # or:
   docker compose --profile shelfmark up -d --build  # with optional Shelfmark sidecar
   ```
4. **Configure reverse proxy / Cloudflare:**
   - Forward `PUBLIC_BASE_URL` to `http://<host>:<APP_PORT>`.
   - Allow `100m` uploads, disable buffering on `/kobo/*` and `/opds/*`, and turn off access logs on `/kobo/*` and `/opds/*`.
   - If Cloudflare Access or Bot Fight is active, **bypass `/kobo/*` and `/opds/*`**.
5. **Verify before handing off:**
   - `curl -fsS http://127.0.0.1:<APP_PORT>/api/health` returns `{"status":"ok"}`.
   - `curl -fsS <PUBLIC_BASE_URL>/api/health` returns `{"status":"ok"}`.
   - Extract the first-run setup code via `docker logs nightstand 2>&1 | grep -i "setup code"` (only show it to the user, never store it in repo files).
6. **Guide Kobo USB pairing:**
   - Have the user create their profile, open **Activity → Settings → Set up Kobo**, and copy their `api_endpoint=...` line.
   - Always back up `.kobo/Kobo/Kobo eReader.conf` before editing `[OneStoreServices]`.
   - Remind the user to **power off and restart the Kobo once** after ejecting so Nickel calls `/v1/initialization` and loads cover-art URL templates cleanly.

---

## Developing & Testing

Run all checks after code changes:

```bash
# Backend (offline; set KEPUBIFY_PATH to run real conversion tests)
cd backend
.venv/bin/ruff check app tests
KEPUBIFY_PATH=/path/to/kepubify .venv/bin/pytest -q

# Frontend
cd frontend
npm run typecheck
npm test
npm run build
```

- If you change any backend JSON response shape, refresh the contract fixture and re-run `npm test`:
  ```bash
  cd backend
  NIGHTSTAND_CAPTURE=../frontend/tests/fixtures/backend-answers.json .venv/bin/pytest tests/integration/test_full_app.py
  ```
- Never weaken or edit existing tests to force a failing change to pass.
- Keep `app/acquire/scoring.py` and `app/artifacts/validate.py` free of quadratic regexes and bounded against malformed EPUBs.
