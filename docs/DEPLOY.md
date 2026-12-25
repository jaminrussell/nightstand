# Deploying Nightstand

This guide covers deploying Nightstand in Docker behind a reverse proxy and pairing a stock Kobo e-reader.

## 1. Prepare Storage and `.env`

Nightstand runs as UID/GID `1000` inside the container. Store `DATA_DIR` on local non-symlink storage (SQLite WAL requires a local POSIX filesystem).

```bash
mkdir -p data drop shelfmark/books shelfmark/config
sudo chown -R 1000:1000 data drop shelfmark
cp .env.example .env
chmod 600 .env
```

Edit `.env` and set at minimum:

- `PUBLIC_BASE_URL=https://books.example.com` — the exact HTTPS URL you open in your browser. All Kobo sync URLs and CSRF origin checks use this value.
- `APP_BIND=127.0.0.1` (or `0.0.0.0` if your reverse proxy runs on another host) and `APP_PORT=8088`.
- `TRUSTED_PROXIES` — comma-separated CIDRs of your reverse proxy / tunnel host and Docker bridge (for example `172.16.0.0/12`). This ensures failed PIN lockouts track real client IPs instead of locking out every visitor behind the proxy.
- `STORE_COUNTRY` and `LANGUAGES` — your storefront country (for example `US`, `CA`, `GB`) and preferred ebook languages (`en`).

Optional book sources (any source left unset stays disabled):

- **Shelfmark sidecar (optional):** generate a key with `openssl rand -hex 32` and set `SHELFMARK_API_KEY`, `SHELFMARK_URL=http://shelfmark:8084`, and `SHELFMARK_SOURCES=auto`.
- **Direct Prowlarr + TorBox (optional):** set `PROWLARR_URL`, `PROWLARR_API_KEY`, and `TORBOX_API_KEY`.
- **Standard Ebooks (optional):** set `STANDARD_EBOOKS_EMAIL` (Patrons Circle).
- **Project Gutenberg, EPUB uploads, and the drop folder** work out of the box with no keys.

---

## 2. Start Containers

Core app only (discovery, Project Gutenberg, EPUB upload, drop folder, Kobo sync):

```bash
docker compose up -d --build
```

With the optional Shelfmark sidecar:

```bash
docker compose --profile shelfmark up -d --build
```

Verify health and read the one-time setup code from logs:

```bash
curl -fsS http://127.0.0.1:8088/api/health
docker logs nightstand 2>&1 | grep -i "setup code"
```

If you enabled Shelfmark, its admin UI binds to `127.0.0.1:8084` only. Configure it over an SSH tunnel:

```bash
ssh -L 8084:127.0.0.1:8084 your-server
# Open http://127.0.0.1:8084, create an admin user, and enable your preferred ebook sources.
```

---

## 3. Reverse Proxy & Tunnel Rules

Forward `https://books.example.com` to `http://<host>:8088`.

### Nginx / Nginx Proxy Manager

Add these directives so large EPUB uploads, SSE live updates, and Kobo sync work reliably without logging private sync tokens:

```nginx
client_max_body_size 100m;
proxy_buffer_size 16k;
proxy_buffers 8 16k;
proxy_read_timeout 300s;

location ~ ^/(kobo|opds)/ {
  access_log off;
  error_log /dev/null crit;
  proxy_pass http://127.0.0.1:8088;
  proxy_set_header Host $host;
  proxy_set_header X-Real-IP $remote_addr;
  proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  proxy_set_header X-Forwarded-Proto $scheme;
  proxy_buffering off;
}
```

### Caddy

```caddy
books.example.com {
    reverse_proxy 127.0.0.1:8088
}
```

### Cloudflare / Tunnel Users (Critical for Kobo)

- If you enable **Cloudflare Access**, create a **Bypass** policy for `/kobo/*` and `/opds/*` — a Kobo e-reader cannot complete interactive browser authentication.
- Disable **Bot Fight Mode / JS Challenge** and edge caching on `/kobo/*` and `/opds/*`.
- Never expose `/kobo/<token>` or `/opds/<token>` in proxy access logs.

---

## 4. First-Run Setup & Kobo Pairing

1. Open `https://books.example.com`, enter the one-time setup code from `docker logs nightstand`, and create the first profile and 6+ digit PIN.
2. Open **Activity → Settings → Set up Kobo** to copy your personal `api_endpoint=...` line.
3. Plug your Kobo into a computer via USB:
   - **Back up** `.kobo/Kobo/Kobo eReader.conf` first.
   - Replace the `api_endpoint=` line under `[OneStoreServices]` with the copied line.
   - Safely eject and unplug the Kobo.
4. **Power off and restart the Kobo once** after ejecting. Stock Nickel caches cover-art URL templates until reboot; restarting triggers `/v1/initialization` so book covers display cleanly in My Books and on the sleep screen.
5. Send one test book (for example, a Free Classic) in Nightstand, then tap **Sync** on your Kobo.

### Verification Checklist

- [ ] First sync completes cleanly over HTTPS with no sync error
- [ ] Cover art renders in My Books and on the sleep screen
- [ ] Reading progress syncs back to Nightstand and reopening the book does not reset to page 1
- [ ] Removing a book from My Kobo removes it from the device on the next sync while keeping it in your Nightstand library
- [ ] Existing Kobo Store purchases and firmware checks still work with `KOBO_STORE_PROXY=true`
- [ ] App installs to a phone home screen (PWA) and uploads an EPUB cleanly

---

## 5. Backups & Security

- **Back up `DATA_DIR`** regularly — it holds `app.db` (users, reading states, Kobo sync tokens), EPUB/KEPUB files, and covers.
- **Keep `.env` mode `0600`** and never commit it.
- **Keep `--workers 1`** — the acquisition job runner, watchdog, and SSE event bus run in-process.
