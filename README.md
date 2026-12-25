<img src="assets/icon.svg" width="64" height="64" alt="">

# Nightstand

Find a book, tap once, read it on your Kobo.

Nightstand is a self-hosted web app for a small household. It helps you discover books, fetches an EPUB from the sources you configure, validates and converts it to KEPUB with `kepubify`, and delivers it wirelessly to a stock Kobo through the normal **Sync** button — no Kobo firmware hacks required.

- **Discover:** trending shelves, search, series pages, authors, and recommendations (Apple Books + Open Library out of the box, optional Google Books & Hardcover enrichment).
- **Acquire:** Project Gutenberg, Standard Ebooks, optional Shelfmark sidecar, optional Prowlarr + TorBox, direct EPUB upload, or a watched drop folder. Any unconfigured source stays off.
- **Read:** native Kobo wireless sync (books, covers, reading progress, and Kobo Store passthrough), OPDS for other e-readers, or direct EPUB/KEPUB download.
- **Household-ready:** per-person profiles with Argon2id PIN sign-in, installable mobile-first PWA, and a single lightweight Docker container.

---

## Deploy with an AI Agent

Nightstand includes an [AGENTS.md](AGENTS.md) tailored for AI coding and ops agents (Claude Code, OpenAI Codex, Gemini, Cursor, etc.). Clone the repo and give your agent a prompt like:

> Read `AGENTS.md` and `docs/DEPLOY.md` in this repo, then deploy Nightstand to my server using Docker Compose. Ask me for my `PUBLIC_BASE_URL`, reverse proxy details, and any optional book source keys I want to enable. Keep all secrets in `.env` (`chmod 600`), never commit `.env`, verify `/api/health`, and give me the first-run setup code and Kobo pairing steps.

What the agent will handle automatically using [AGENTS.md](AGENTS.md):
- Preparing UID `1000` local storage directories and `.env` from [.env.example](.env.example)
- Starting the core container (and optional `--profile shelfmark` sidecar if requested)
- Configuring reverse proxy headers, upload size limits, `TRUSTED_PROXIES`, and log-token redaction for `/kobo/*` and `/opds/*`
- Ensuring Cloudflare Access / Bot Fight rules bypass `/kobo/*` and `/opds/*`
- Running the health check and walking you through Kobo USB pairing (including the one-time post-pairing reboot so Kobo covers initialize cleanly)

---

## Quick Start (Docker)

```bash
cp .env.example .env      # set PUBLIC_BASE_URL and any optional source keys
chmod 600 .env
mkdir -p data drop && sudo chown 1000:1000 data drop   # container runs as UID 1000
docker compose up -d --build
docker logs nightstand 2>&1 | grep -i "setup code"
```

Open `PUBLIC_BASE_URL` in your browser, enter the one-time setup code, and create the first profile. `PUBLIC_BASE_URL` must match the exact URL in the browser: the server rejects state-changing requests from other origins and builds all Kobo sync URLs from it.

To include the optional Shelfmark sidecar:

```bash
docker compose --profile shelfmark up -d --build
```

For full reverse proxy configs (Nginx, Caddy, Cloudflare Tunnel), Shelfmark setup, and Kobo pairing steps, see **[docs/DEPLOY.md](docs/DEPLOY.md)**.

**Back up `DATA_DIR`.** It holds the SQLite database, books, covers, and Kobo tokens. Keep `.env` private and never commit it.

---

## Architecture

One container runs one FastAPI process — no external database, queue, or cache service.

```
phone / computer ──▶ /             web app (React PWA)
                 ──▶ /api          JSON API, uploads, live events (SSE)
Kobo             ──▶ /kobo/<token> sync, covers, downloads ──▶ Kobo Store proxy
other readers    ──▶ /opds/<token> OPDS catalog
                        │
                  FastAPI process: job runner, watchdog, shelf refresh, drop watcher
                        │
                  /data: SQLite (app.db), book files, covers
```

| Path | Contents |
| --- | --- |
| `AGENTS.md` | Instructions for AI agents deploying, configuring, or contributing |
| `backend/app/main.py` | `create_app()`, service lifecycle, static PWA hosting |
| `backend/app/routes_*.py` | JSON API: core/auth, metadata/discovery, acquisition |
| `backend/app/metadata/` | Apple Books, Open Library, Google Books, Hardcover, shelves |
| `backend/app/acquire/` | Book sources, scoring/gates, watchdog job runner |
| `backend/app/artifacts/` | EPUB validation, `kepubify` conversion, content-addressed store |
| `backend/app/kobo/`, `opds.py` | Native Kobo sync protocol, store proxy, OPDS feed |
| `backend/app/migrations/` | SQLite schema migrations |
| `frontend/src/` | React + TypeScript PWA (`api/schemas.ts`, `api/adapters.ts`) |

Full design specifications are in [docs/SPEC-BACKEND.md](docs/SPEC-BACKEND.md) and [docs/SPEC-UI.md](docs/SPEC-UI.md).

---

## Run Locally (Development)

Requirements: Python 3.12+, Node 22.12+, and [kepubify 5.1.0](https://github.com/pgaskin/kepubify/releases/tag/v5.1.0).

```bash
# Terminal 1: backend on http://127.0.0.1:8787
cd backend
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
export KEPUBIFY_PATH=/path/to/kepubify
export DEV_ORIGINS=http://localhost:5173
.venv/bin/uvicorn app.main:app --port 8787 --workers 1

# Terminal 2: frontend on http://localhost:5173
cd frontend
npm ci
npm run dev
```

The first-run setup code prints in Terminal 1. After `npm run build`, FastAPI serves `frontend/dist` directly. Always run `--workers 1`: the job runner and SSE event bus live in-process.

Additional environment variables for local development (see [.env.example](.env.example) for production settings):

| Variable | Purpose |
| --- | --- |
| `DATA_DIR`, `DROP_DIR` | Data and drop folders (default: `/data` & `/drop`, or `./data` & `./data/drop`) |
| `STATIC_DIR` | Built frontend directory (default: `/srv/static`, or `frontend/dist`) |
| `KEPUBIFY_PATH` | Path to `kepubify` binary (default: `/usr/local/bin/kepubify`) |
| `DEV_ORIGINS` | Extra allowed CSRF origins for Vite dev server (leave empty in production) |
| `NIGHTSTAND_BACKEND` | Backend target for Vite proxy (default: `http://127.0.0.1:8787`) |

---

## Test

```bash
cd backend && .venv/bin/pytest && .venv/bin/ruff check app tests
cd frontend && npm run typecheck && npm test && npm run build
```

All tests run offline with no network access. Set `KEPUBIFY_PATH` so the Kobo conversion tests run instead of skipping.

`frontend/src/api/backend.contract.test.ts` validates the frontend Zod schemas against captured real backend responses. After changing an API response shape, regenerate the fixture:

```bash
cd backend
NIGHTSTAND_CAPTURE=../frontend/tests/fixtures/backend-answers.json .venv/bin/pytest tests/integration/test_full_app.py
```

---

## Disclaimer

Nightstand does not host, index, or distribute copyrighted books, nor does it bypass DRM. You are responsible for configuring your own legal book sources and complying with copyright laws in your jurisdiction.

## License

MIT — see [LICENSE](LICENSE).

Created in [T3 Code](https://t3.codes).
