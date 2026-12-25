# Backend Specification: Discovery, Acquisition, Kobo Sync

Status: reference specification. Target: one container (x86_64/arm64) behind a reverse proxy. Reference device: Kobo Libra Colour, Nickel `4.46.23852`.

Evidence tags: **[V]** checked on 2026-12-25 (live API call, source code, or a local run). **[P]** taken from the prior production patch or Komga source; seen on real Kobos by those projects, not by us. **[H]** must be confirmed on the real device.

## 0. Rules that override everything else

1. **No silent waiting.** Every active job has a deadline in the database. When it expires, the job moves to `NEEDS_PICK` or `FAILED` with a reason that a person can act on.
2. **Bytes never change after import.** Convert once, store by SHA-256, serve the file as it is.
3. **Never overwrite `reading_services_host`.** It stays `https://readingservices.kobo.com`.
4. **Never send the device a reading position that it did not need.** See section 5.5.
5. **Never send `x-kobo-sync: continue`.** Firmware then keeps its old token and requests the same page forever **[P]**.
6. **Validate content, not status codes.** A Standard Ebooks "EPUB" URL returned an HTML page with HTTP 200 **[V]**.

## 1. Stack

| Part | Choice | Reason |
|---|---|---|
| API | Python 3.13, FastAPI, Pydantic v2, `httpx` | Good EPUB, XML and async I/O support. One language for the whole backend. |
| Process | One `uvicorn` process, **one worker** | The job runner lives in the same process. No broker, no second service. |
| Database | SQLite, WAL, FTS5, plain SQL migrations | One file to back up. Enough for one household. |
| Conversion | `kepubify` v5.1.0, checksum-pinned | Static binary. Two runs of the same EPUB gave the same SHA-256 **[V]**. |
| Frontend | React/Vite build, served by FastAPI | Same origin, so no CORS. |
| Optional | Shelfmark sidecar | It already owns source search and download clients. |

The app must be fully usable with no sidecar: search, Gutenberg, upload, drop folder, and Kobo sync.

```
backend/app/
  main.py config.py db.py auth.py events.py opds.py migrations/*.sql
  metadata/  apple.py openlibrary.py googlebooks.py hardcover.py fusion.py series.py discovery.py recommend.py http_cache.py
  acquire/   base.py gutenberg.py standardebooks.py shelfmark.py prowlarr.py upload.py dropfolder.py scoring.py jobs.py
  artifacts/ validate.py convert.py store.py
  kobo/      routes.py resources.py sync.py state.py covers.py download.py store_proxy.py
backend/tests/ unit/ integration/ live/ fixtures/
```

### 1.1 Container

```dockerfile
FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim
ADD --checksum=sha256:d66472624f07902b06cbf5ea6d92f23901171010586574ff11a58ba0436a0337 --chmod=0755 \
  https://github.com/pgaskin/kepubify/releases/download/v5.1.0/kepubify-linux-64bit /usr/local/bin/kepubify
WORKDIR /srv
COPY backend/ ./
RUN pip install --no-cache-dir .
COPY --from=web /web/dist ./static
RUN useradd -u 1000 app && mkdir /data /drop && chown app /data /drop
USER app
HEALTHCHECK CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8787/api/health')"
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8787","--workers","1","--no-access-log"]
```

```yaml
services:
  kobo:
    build: .
    restart: unless-stopped
    env_file: .env
    ports: ["${APP_BIND:-127.0.0.1}:8787:8787"]
    volumes: ["./data:/data", "./drop:/drop"]
    networks: [default, shelf]
  shelfmark:
    profiles: [shelfmark]
    image: ghcr.io/calibrain/shelfmark-lite:${SHELFMARK_TAG:?pin a release}
    restart: unless-stopped
    environment: { PUID: 1000, PGID: 1000, INGEST_DIR: /books, SUPPORTED_FORMATS: epub }
    ports: ["127.0.0.1:8084:8084"]     # admin UI, through an SSH tunnel only
    volumes: ["./shelfmark/books:/books", "./shelfmark/config:/config"]
    networks: [shelf]
networks: { shelf: {} }
```

### 1.2 Configuration

| Variable | Default | Use |
|---|---|---|
| `PUBLIC_BASE_URL` | required | For example `https://books.example.com`. **All** Kobo URLs use this value. Never build them from `Host` or `X-Forwarded-*`. |
| `AUTH_MODE` | `pin` | `pin`, `proxy`, or `none` (section 6.2) |
| `TRUSTED_PROXIES` | empty | CIDRs whose forwarded headers are trusted |
| `STORE_COUNTRY`, `LANGUAGES` | `CA`, `en` | Apple storefront and language filter |
| `CONTACT_EMAIL` | empty | Sent to Open Library in `User-Agent` only when set |
| `GOOGLE_BOOKS_KEY`, `HARDCOVER_TOKEN` | empty | Optional providers |
| `STANDARD_EBOOKS_EMAIL` | empty | Patrons Circle login for the OPDS feed |
| `SHELFMARK_URL`, `SHELFMARK_API_KEY` | empty | Enables the Shelfmark provider |
| `PROWLARR_URL`, `PROWLARR_API_KEY`, `TORBOX_API_KEY` | empty | Phase 2 adapter |
| `KOBO_STORE_PROXY` | `true` | Forward unknown requests to Kobo |
| `KEPUBIFY_PATH` | `/usr/local/bin/kepubify` | If missing, serve EPUB and show a warning |

Secrets are write-only in the API and never appear in logs.

## 2. Metadata and discovery

### 2.1 Providers

| Provider | Endpoint | Used for | Limits and findings |
|---|---|---|---|
| Apple Books | `itunes.apple.com/search?entity=ebook`, `/lookup?isbn=`, `/lookup?id=<artistId>&entity=ebook` | Covers, blurbs, ratings, genres, author list | No key **[V]**. Budget 20 calls/min. |
| Apple charts | `itunes.apple.com/{cc}/rss/toppaidebooks/genre={id}/limit=100/json` | Genre shelves | No key **[V]** |
| Open Library | `/search.json`, `/trending/weekly.json`, `/authors/{id}.json`, `/works/{id}.json` | Series, subjects, works, ISBNs, authors, trending | No key **[V]**. 1 request/s; 3 times more when `User-Agent` has a contact **[V]**. |
| Google Books | `/books/v1/volumes` | Extra descriptions and ISBNs | **Unkeyed calls returned 429, quota used up [V].** Disabled until a key is set. |
| Hardcover | `api.hardcover.app/v1/graphql` | Best series data | Needs a token. Optional. |

Always send `fields=` to Open Library, or the series fields are missing:
`key,title,subtitle,author_name,author_key,first_publish_year,isbn,cover_i,language,subject,series_key,series_name,series_position,ratings_average,ratings_count,readinglog_count,edition_count`.

**Covers.** Replace the last path segment of Apple's `artworkUrl100` with `1200x1200bb.jpg` for grids and details (800x1200 result **[V]**) or `3000x3000bb.jpg` for the stored Kobo cover (1600x2400 **[V]**). Fallback order: Open Library `covers.openlibrary.org/b/id/{cover_i}-L.jpg?default=false`, Google, then a generated typographic cover. The browser gets covers only from `/api/covers/...`.

### 2.2 Search flow

1. Normalize the query: NFKC, trim, collapse spaces, drop format words (`epub`, `ebook`, `kindle`). A valid ISBN-10 or ISBN-13 goes to exact lookup (convert ISBN-10 to ISBN-13).
2. Call Apple and Open Library in parallel. Return after both answer or after **1.5 s**. If a provider is late, return `partial: true`; it finishes in the background and the client asks again after 1 s.
3. Fuse, filter, rank, save, and return. The result cache makes repeat searches local.

**Rank** = 0.55 x text match (`rapidfuzz` on title and author) + 0.25 x log popularity (rating counts, reading-log count) + 0.15 x provider rank + 0.05 x cover present. Multiply by 0.3 for box sets, summaries, study guides, and foreign-language editions. Do not hide them in search.

### 2.3 Fusion

```
title_key  = NFKD, remove accents, casefold, "&"->"and", remove (...) and [...], remove text after ":" or " - ",
             remove leading the/a/an, keep [a-z0-9 ]
author_key = last name + first initial of the first author
```

Two records are the same work when, in this order:
1. they share an ISBN-13 and `title_key` similarity is at least 80; or
2. `title_key` and `author_key` are equal; or
3. title similarity is at least 92, author similarity is at least 85, and neither title has a different volume number.

Never merge when exactly one is a graphic novel, box set, audiobook, or translation. Real example: a search for "Fourth Wing" returns the novel, a French version, a graphic novel, and a special edition **[V]**. Compare the *full* title for these markers, because `title_key` removes them.

`work_id = "w_" + sha256(title_key|author_key)[:16]`. When two works merge later, `work_aliases` keeps old links valid.

| Field | Order of preference |
|---|---|
| Cover | Apple, Open Library, Google, generated |
| Description | Apple, Google, Open Library (sanitized to `p, br, b, i, em, strong`) |
| Rating | The source with the most ratings. Show the source. Do not average. |
| Series | Hardcover, Open Library, title pattern |
| First published | Open Library. Apple's date is the edition date. |

### 2.4 Series and authors

- **Series:** Open Library `series_key`, `series_name`, `series_position`. Reading order: `search.json?q=series_key:{key}` returns all books with positions **[V]**. Sort by position as a decimal, so that 1.5 sits between 1 and 2.
- **Fallback:** match titles such as `(The Empyrean, #1)`, `Book 2 of ...`. Mark it `confidence: "inferred"`. Never invent a position; use `null`.
- **Author page:** start from the Apple artist lookup (clean list with covers), then join Open Library for series and first year. Open Library alone is not usable here: a live query for one author returned foreign-language editions, "Untitled Empyrean", and a "3 Books Collection Set" **[V]**.
- Drop untitled placeholders, summaries, and study guides. Put box sets and foreign editions in `collections`. Group the rest by series, then standalones, newest first.

### 2.5 Discovery shelves

| Key | Source (Apple genre IDs **[V]**) |
|---|---|
| `trending` | Open Library weekly trending + Apple 9031 |
| `romantasy` | Open Library `subject:romantasy&sort=trending`, plus books in Apple 10044 or 10058 that have both a fantasy and a romance genre or subject |
| `fantasy` | 10044, 11002 |
| `romance` | 9003, 10057, 10059 |
| `mystery-thriller` | 9032 |
| `sci-fi` | 10063, 10064 |
| `literary` | 9031, minus genre titles |
| `new-releases` | All charts above with a release date in the last 90 days |
| `free-classics` | Gutenberg index + the open Standard Ebooks new-release feed |
| `next-in-series`, `for-you` | Local (below) |

Interleave sources by rank and remove duplicates. Keep erotica charts (10043, 10056) off mixed shelves. A scheduler refreshes one shelf at a time every 6 hours, inside the rate limits. Pages read only from SQLite. An empty shelf is left out of the response.

**Recommendations** are local and always give a reason. `next-in-series`: the lowest unread position after the last book finished. `for-you`: 0.4 x subject overlap (TF-IDF) + 0.3 x same author + 0.2 x popularity + 0.1 x recency, from finished, in-progress, and liked books. Remove books already owned or dismissed. With no history, use trending.

### 2.6 Cache and failure rules

| Data | Fresh | Serve stale up to |
|---|---|---|
| Search | 24 h | 30 d |
| Work, author, series | 7 d | 180 d |
| Shelves | 6 h | 30 d |
| "Not found" | 6 h | none |

- Stale data is returned at once, then refreshed in the background.
- Share one in-flight call for identical requests. Use a token bucket per provider.
- After 5 failures in a row, stop calling the provider for 5 minutes. Obey `Retry-After`.
- Timeouts: 2 s connect, 6 s total. A provider failure never returns a 5xx while other data exists.

## 3. Acquisition

### 3.1 Provider interface

```python
@dataclass(frozen=True)
class Candidate:
    provider: str; provider_ref: str        # opaque, unique within the provider
    title: str; author: str | None; format: Literal["epub", "kepub"]
    size_bytes: int | None; language: str | None; source_label: str
    score: int; warnings: list[str]; payload: dict      # payload stays on the server

class AcquisitionProvider(Protocol):
    name: str
    async def health(self) -> Health: ...
    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]: ...
    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path: ...

class ProviderUnavailable(Exception): ...   # source is down; this is NOT "no copies found"
```

Search all enabled providers in parallel. Save **every** candidate and every provider error on the job, so the UI can say "Shelfmark was offline; Gutenberg had nothing".

### 3.2 Gates and score

Reject a candidate, and record why, when any of these is true:
- the format is not EPUB or KEPUB;
- it looks like audio: category 3000-3999, a word match on `audiobook|unabridged|narrated|m4b|mp3|aax`, or a duration;
- the language is known and not in `LANGUAGES`;
- the size is below 20 KB or above 200 MB;
- title similarity is below 70.

Score (0-100) = title 45 + author 25 + language 10 + format 5 + size between 200 KB and 30 MB 5 + provider trust 10. Subtract 30 for `summary|sample|excerpt|box set|graphic novel` when the wanted title does not have that word.

**Auto-pick** when the best score is at least 80. If the file fails, try the next candidate at 80 or above, up to **3** attempts. Otherwise `NEEDS_PICK`.

### 3.3 Job states

```
QUEUED -> SEARCHING -> DOWNLOADING -> CONVERTING -> READY_TO_SYNC -> SYNCED_TO_KOBO
             |  ^           |             |
             v  |           v             v
         NEEDS_PICK <-- (next candidate, or stop) --> FAILED        any active state -> CANCELLED
```

| State | Limit | When it expires |
|---|---|---|
| `QUEUED` | 5 min | `FAILED / WORKER_STALLED`; health turns red |
| `SEARCHING` | 90 s | Use the candidates found so far; otherwise `FAILED` |
| `DOWNLOADING` | 5 min with no progress, 45 min total | Next candidate |
| `CONVERTING` | 3 min | Serve the validated EPUB with a warning |

- A database `CHECK` makes an active job without a deadline impossible. A watchdog runs every 15 s.
- At startup, each in-flight job goes back to `QUEUED`. All steps are safe to repeat. After 3 restarts: `FAILED / INTERRUPTED`.
- `READY_TO_SYNC` books are safe on the server. They may wait for days, so this state has no deadline. The UI says "Tap Sync on your Kobo".

| Reason code | Message | Actions |
|---|---|---|
| `NO_COPIES` | No EPUB found in {n} sources. | `retry`, `upload` |
| `LOW_CONFIDENCE` | We found copies but are not sure they match. | `pick` |
| `SOURCE_DOWN` | {source} did not respond. | `retry`, `upload` |
| `BAD_FILE` | The file was damaged or was not a book. | `pick`, `retry`, `upload` |
| `DRM` | This copy is locked. | `pick`, `upload` |
| `WRONG_BOOK` | The file is "{title}" by {author}. | `use_anyway`, `pick` |
| `DOWNLOAD_STALLED` | The download stopped. | `pick`, `retry` |
| `DISK_FULL`, `WORKER_STALLED`, `INTERRUPTED` | Server problem. | `retry` |

Before `NO_COPIES`, also search with the title without subtitle, then title only. Optional "keep looking": retry once a day for 30 days. The job stays visibly `FAILED` between tries.

### 3.4 Providers

**Gutenberg (built in, on by default).** Do not use Gutendex: search and filter calls timed out in three of three tries (20-25 s) **[V]**. Download `https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz` weekly (5.6 MB, about 79,800 rows) and build an FTS5 index. The build took 0.42 s and a search 0.2 ms **[V]**. Fetch `https://www.gutenberg.org/ebooks/{id}.epub3.images` (follows one redirect to a real EPUB **[V]**). Do not call `/ebooks/search`; `robots.txt` disallows it **[V]**. Show "Public domain in the US; check the rules in your country."

**Standard Ebooks.** Plain download URLs return an HTML interstitial **[V]**, and the OPDS feed returns 401 without a Patrons Circle login **[V]**. So: with `STANDARD_EBOOKS_EMAIL`, use the OPDS feed (Basic auth, email as user, empty password). Without it, show a link to the book page and accept the file by upload. Do not automate the interstitial or crawl the site; it has a honeypot that bans IPs.

**Shelfmark (optional).** Contract read from v1.9.1 source **[V]**. The operator chooses the sources in Shelfmark and is responsible for the right to download from them. This app contains no scraper and no CAPTCHA code.

| Step | Call |
|---|---|
| Health | `GET /api/health` (no key) |
| Search | `GET /api/releases?provider=manual&book_id={work_id}&title=..&author=..&languages=en&content_type=ebook`, header `X-Api-Key` |
| Queue | `POST /api/releases/download` with the chosen release object, unchanged. Returns `{"status":"queued"}`. |
| Track | `GET /api/status` every 3 s. Shape: `{state: {task_id: task}}`; `task_id` equals the release `source_id`. |
| Collect | `GET /api/localdownload?id={task_id}` |
| Cancel | `DELETE /api/download/{task_id}/cancel` |

- Task states: `queued, resolving, locating, downloading, complete, error, cancelled`. Use `progress` and `status_message` for the UI.
- A 503 with no releases means a source failed. Map it to `SOURCE_DOWN`, never to `NO_COPIES`. A 200 can also carry `errors[]`; save them.
- If the task is missing from `/api/status` for 60 s after queueing, treat it as failed.
- **Collect over HTTP, not from a shared folder.** This removes partial-file races, path mapping, and permission faults. If a download made several files, the endpoint returns a ZIP; take the one EPUB inside, or fail with `BAD_FILE`. A read-only shared mount can be added later as a fallback, but never point the drop-folder watcher at it.
- The API key has admin rights in Shelfmark. Keep the service on the private network.

**Prowlarr + TorBox / qBittorrent.** Shelfmark v1.9.1 already includes Prowlarr search and TorBox and qBittorrent clients **[V]**. Configure them there first. Build a direct adapter only if that proves unreliable (phase 2):
`GET {prowlarr}/api/v1/search?query=..&type=book&categories=7020` (`X-Api-Key`), then TorBox `POST /v1/api/torrents/createtorrent`, `GET /v1/api/torrents/mylist?id=`, `GET /v1/api/torrents/requestdl?token=&torrent_id=&file_id=`. Apply the gates to the release **and** to its file list. Take only one `.epub` or `.kepub.epub` file.

**Upload.** `POST /api/uploads`, streamed to disk, 95 MB limit (Cloudflare's usual limit is 100 MB). It goes straight to `CONVERTING`.

**Drop folder.** Poll `/drop` every 10 s (inotify is not reliable on network mounts). Import when size and mtime do not change across two polls. Then move the file to `/drop/.done` or `/drop/.rejected` with a `.txt` reason.

### 3.5 Validation

Run in this order. Parse XML with `defusedxml`. Never extract to disk.

1. Starts with `PK`, opens as ZIP, and passes the CRC check of every entry.
2. Limits: 10,000 entries, 1 GB uncompressed, no absolute paths or `..`.
3. `mimetype` is `application/epub+zip`. If it is missing, compressed, not first, or has spaces, **repair once** by rewriting the ZIP container before hashing.
4. `META-INF/container.xml` points to an OPF that parses. All spine items exist. At least one has text.
5. DRM: `rights.xml` (Adobe), `sinf.xml` (Apple), or an `encryption.xml` entry that is not a font-obfuscation algorithm. Result: `DRM`. The app does not remove DRM.
6. Identity: compare the OPF title and author with the wanted work. Title similarity below 60, or a different author, gives `WRONG_BOOK`. Skip this for uploads without a target.
7. Text under 15,000 characters adds the warning "This may be a sample".

### 3.6 Conversion and storage

```
/data/app.db   /data/incoming/<job>/   /data/covers/   /data/trash/ (30 days)
/data/files/<sha256[:2]>/<sha256>.epub | .kepub.epub        (mode 0444)
```

1. Hash and store the validated EPUB (`original`).
2. If `rendition:layout` is `pre-paginated`, do not convert. Serve the original as `EPUB3FL`.
3. Otherwise run `kepubify -o <new path>.kepub.epub <input>` with a 120 s timeout. An existing KEPUB is copied unchanged by v5.
4. Validate the output again. Write to a temp file, `fsync`, hash, then rename.
5. In one transaction, save the artifact (exact size, SHA-256, tool version), the library item, and the job state.

If conversion fails or the binary is missing, serve the original as `EPUB3` with a warning. **Never convert that item again in the background**; a new file is a new artifact and a new Kobo UUID (section 5.3).

A nightly task checks size and SHA-256 of each stored file, and makes a database backup with the SQLite backup API (keep 14).

## 4. SQLite schema

Set per connection: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`, `synchronous=NORMAL`. Times are UTC Unix milliseconds, except the device strings, which stay verbatim. Use `BEGIN IMMEDIATE` for writes.

```sql
CREATE TABLE users (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, is_admin INTEGER NOT NULL DEFAULT 0,
  pin_hash TEXT, proxy_identity TEXT UNIQUE,
  kobo_token TEXT NOT NULL UNIQUE, opds_token TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE auth_failures (ip TEXT PRIMARY KEY, count INTEGER NOT NULL, locked_until INTEGER);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Metadata
CREATE TABLE authors (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, apple_id TEXT UNIQUE, openlibrary_id TEXT UNIQUE,
  bio TEXT, photo_url TEXT, refreshed_at INTEGER);
CREATE TABLE series (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, openlibrary_key TEXT UNIQUE, refreshed_at INTEGER);
CREATE TABLE works (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, subtitle TEXT, title_key TEXT NOT NULL, author_key TEXT NOT NULL,
  description TEXT, language TEXT, first_published INTEGER, release_date TEXT, cover_url TEXT,
  rating REAL, rating_count INTEGER, rating_source TEXT, popularity REAL NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'book' CHECK (kind IN ('book','collection','graphic','companion')),
  genres TEXT NOT NULL DEFAULT '[]', subjects TEXT NOT NULL DEFAULT '[]', refreshed_at INTEGER NOT NULL);
CREATE INDEX works_key ON works(title_key, author_key);
CREATE TABLE work_aliases (alias_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works);
CREATE TABLE work_authors (
  work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, author_id TEXT NOT NULL REFERENCES authors,
  position INTEGER NOT NULL, PRIMARY KEY (work_id, author_id));
CREATE TABLE work_series (
  work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, series_id TEXT NOT NULL REFERENCES series,
  position REAL, confidence TEXT NOT NULL CHECK (confidence IN ('provider','inferred')),
  PRIMARY KEY (work_id, series_id));
CREATE TABLE work_identifiers (
  scheme TEXT NOT NULL CHECK (scheme IN ('isbn13','apple','openlibrary','google','hardcover','gutenberg')),
  value TEXT NOT NULL, work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, PRIMARY KEY (scheme, value));
CREATE TABLE http_cache (
  key TEXT PRIMARY KEY, provider TEXT NOT NULL, status INTEGER NOT NULL, body BLOB,
  fetched_at INTEGER NOT NULL, fresh_until INTEGER NOT NULL, stale_until INTEGER NOT NULL);
CREATE TABLE shelf_items (
  shelf TEXT NOT NULL, rank INTEGER NOT NULL, work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE,
  refreshed_at INTEGER NOT NULL, PRIMARY KEY (shelf, rank));
CREATE TABLE work_feedback (
  user_id INTEGER NOT NULL REFERENCES users, work_id TEXT NOT NULL REFERENCES works,
  value TEXT NOT NULL CHECK (value IN ('like','dismiss')), PRIMARY KEY (user_id, work_id));
CREATE VIRTUAL TABLE gutenberg_fts USING fts5(gid UNINDEXED, title, authors, language UNINDEXED);

-- Files and library
CREATE TABLE artifacts (
  sha256 TEXT PRIMARY KEY, format TEXT NOT NULL CHECK (format IN ('epub','kepub')),
  fixed_layout INTEGER NOT NULL DEFAULT 0, size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
  path TEXT NOT NULL UNIQUE, converter TEXT, verified_at INTEGER, created_at INTEGER NOT NULL);
CREATE TABLE library_items (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, work_id TEXT REFERENCES works,
  title TEXT NOT NULL, author TEXT NOT NULL, description TEXT, language TEXT NOT NULL DEFAULT 'en',
  publisher TEXT, published TEXT, series_name TEXT, series_position REAL,
  original_sha TEXT NOT NULL REFERENCES artifacts, kobo_sha TEXT NOT NULL REFERENCES artifacts,
  kobo_uuid TEXT NOT NULL UNIQUE, file_generation INTEGER NOT NULL DEFAULT 1,
  cover_path TEXT, cover_rev INTEGER NOT NULL DEFAULT 1,
  on_kobo INTEGER NOT NULL DEFAULT 1, resend_seq INTEGER NOT NULL DEFAULT 0,
  warning TEXT, metadata_updated_at INTEGER NOT NULL, created_at INTEGER NOT NULL, deleted_at INTEGER);
CREATE UNIQUE INDEX library_one_live ON library_items(user_id, work_id) WHERE deleted_at IS NULL AND work_id IS NOT NULL;
CREATE TABLE collections (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, name TEXT NOT NULL,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE (user_id, name));
CREATE TABLE collection_items (
  collection_id TEXT NOT NULL REFERENCES collections ON DELETE CASCADE,
  item_id INTEGER NOT NULL REFERENCES library_items ON DELETE CASCADE,
  added_at INTEGER NOT NULL, PRIMARY KEY (collection_id, item_id));

-- Acquisition
CREATE TABLE jobs (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, work_id TEXT REFERENCES works,
  origin TEXT NOT NULL CHECK (origin IN ('request','upload','drop')),
  state TEXT NOT NULL CHECK (state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','READY_TO_SYNC',
                                       'SYNCED_TO_KOBO','NEEDS_PICK','FAILED','CANCELLED')),
  reason_code TEXT, reason TEXT, progress REAL, status_text TEXT,
  candidate_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0, restarts INTEGER NOT NULL DEFAULT 0,
  library_item_id INTEGER REFERENCES library_items, replaces_item_id INTEGER REFERENCES library_items,
  bytes_done INTEGER, bytes_total INTEGER, state_changed_at INTEGER NOT NULL, progress_at INTEGER, deadline_at INTEGER, keep_looking_until INTEGER,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  CHECK (state NOT IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING') OR deadline_at IS NOT NULL),
  CHECK (state NOT IN ('NEEDS_PICK','FAILED') OR (reason_code IS NOT NULL AND reason IS NOT NULL)));
CREATE UNIQUE INDEX jobs_one_active ON jobs(user_id, work_id)
  WHERE work_id IS NOT NULL AND state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','NEEDS_PICK');
CREATE TABLE candidates (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  provider TEXT NOT NULL, provider_ref TEXT NOT NULL, title TEXT NOT NULL, author TEXT, format TEXT NOT NULL,
  size_bytes INTEGER, language TEXT, source_label TEXT NOT NULL, score INTEGER NOT NULL,
  warnings TEXT NOT NULL DEFAULT '[]', rejected_reason TEXT, payload TEXT NOT NULL,
  UNIQUE (job_id, provider, provider_ref));
CREATE TABLE job_events (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  at INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL);

-- Kobo
CREATE TABLE devices (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, device_hash TEXT NOT NULL,
  model TEXT, firmware TEXT, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, last_sync_at INTEGER, last_sync_ok INTEGER,
  UNIQUE (user_id, device_hash));
CREATE TABLE sync_snapshots (
  id TEXT PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE,
  parent_id TEXT, content BLOB NOT NULL, store_token TEXT, created_at INTEGER NOT NULL, acked_at INTEGER);
CREATE INDEX snapshots_device ON sync_snapshots(device_id, created_at);
CREATE TABLE deliveries (
  device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE, kobo_uuid TEXT NOT NULL,
  sha256 TEXT NOT NULL, fingerprint TEXT, ranges TEXT NOT NULL DEFAULT '[]',
  completed_at INTEGER, confirmed_at INTEGER, PRIMARY KEY (device_id, kobo_uuid, sha256));
CREATE TABLE reading_states (
  user_id INTEGER NOT NULL REFERENCES users, kobo_uuid TEXT NOT NULL, rev INTEGER NOT NULL DEFAULT 1,
  origin_device_id INTEGER REFERENCES devices ON DELETE SET NULL,
  status TEXT NOT NULL CHECK (status IN ('ReadyToRead','Reading','Finished')),
  progress REAL, chapter_progress REAL, location_value TEXT, location_type TEXT, location_source TEXT,
  minutes_read INTEGER, minutes_left INTEGER, times_started INTEGER NOT NULL DEFAULT 0,
  device_modified TEXT NOT NULL, device_modified_ms INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, kobo_uuid));
CREATE TABLE reading_history (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, kobo_uuid TEXT NOT NULL, device_id INTEGER,
  status TEXT, progress REAL, location TEXT, device_modified TEXT, received_at INTEGER NOT NULL,
  suspected_reset INTEGER NOT NULL DEFAULT 0);
```

`settings` also holds the last good Kobo `Resources` object. Keep the newest acknowledged snapshot per device, **every** snapshot after it, and 20 before it. Store only a keyed hash of the device ID.

## 5. Kobo sync

Setup, once, over USB: in `.kobo/Kobo/Kobo eReader.conf`, section `[OneStoreServices]`, set
`api_endpoint=https://books.example.com/kobo/<token>`. Keep a copy of the old file.

The Calibre-Web and NextGen code is GPL-3. Implement from this contract; do not copy its code.

### 5.1 Routes (all under `/kobo/{token}`)

| Method and path | Behavior |
|---|---|
| `GET /v1/initialization` | Section 5.2 |
| `GET /v1/library/sync` | Section 5.3 |
| `GET /v1/library/{uuid}/metadata` | `[BookMetadata]` |
| `GET`, `PUT /v1/library/{uuid}/state` | Section 5.5 |
| `DELETE /v1/library/{uuid}` | Set `on_kobo=0`, return 204. Never delete the server file. |
| `GET`, `HEAD /v1/books/{uuid}/download/{format}` | Section 5.6 |
| `GET /images/{image_id}/{w}/{h}/{grey}/image.jpg` and `/{w}/{h}/{quality}/{grey}/image.jpg` | Section 5.7 |
| `POST /v1/library/tags` | Create a collection; 201 with the ID as a JSON string |
| `PUT`, `DELETE /v1/library/tags/{id}` | Rename or delete; 200 |
| `POST /v1/library/tags/{id}/items`, `/items/delete` | Add (201) or remove (200). Ignore items that are not ours. |
| `POST /v1/auth/device`, `/v1/auth/refresh` | Proxy on: forward. Proxy off or failed: local dummy tokens. |
| `/oauth/*` | Proxy off only: local dummy tokens |
| `GET /v1/user/loyalty/benefits` | Proxy off: `{"Benefits": {}}` |
| `/v1/analytics/gettests` | Proxy off: `{"Result":"Success","TestKey":"","Tests":{}}` |
| Anything else | Section 5.8 |

- An unknown collection ID gets 200, not 404. A 404 makes the device retry on every sync **[P]**.
- An unknown book UUID goes to section 5.8, because it can be a store book.
- JSON responses use `application/json; charset=utf-8`. Timestamps are `YYYY-MM-DDTHH:MM:SSZ`.
- Read `x-kobo-deviceid`, `x-kobo-devicemodel`, `x-kobo-appversion` to register the device.

### 5.2 Initialization

1. `Resources` source order: live Kobo response, last good saved response, bundled baseline (our own capture).
2. If Kobo returns `ResponseStatus.ErrorCode = ExpiredToken`, return that response unchanged. The device needs it to sign in again **[P]**.
3. Change **only** these keys (`B` = `PUBLIC_BASE_URL/kobo/{token}`):

```
library_sync               = B/v1/library/sync
image_host                 = PUBLIC_BASE_URL
image_url_template         = B/images/{ImageId}/{Width}/{Height}/false/image.jpg
image_url_quality_template = B/images/{ImageId}/{Width}/{Height}/{Quality}/{IsGreyscale}/image.jpg
oauth_host                 = B/oauth          (only when KOBO_STORE_PROXY is false)
```

4. If `reading_services_host` is missing, add `https://readingservices.kobo.com`. If it is present, do not touch it. A unit test enforces this.
5. Response: `{"Resources": {...}}` with header `x-kobo-apitoken: e30=`.

### 5.3 Library sync

The prior stack compared timestamps and needed many patches for loops, skipped books, and replays. This design compares **snapshots** instead: what the device is known to have against what it should have.

**UUID:** `uuid5(NAMESPACE, "{library_item_id}:{file_generation}")`, stored when created. `NAMESPACE` is a random UUID made at install time and saved in `settings`. Metadata edits keep the UUID. Replacing the file increases the generation, so the device sees a removed book and a new book. It never sees changed bytes under a known ID.

**Token:** base64 of `{"v":1,"app":"kobo","s":"<snapshot id>"}`. It is short and has no `.`. The Kobo Store token stays in the snapshot row, so response headers stay small.

**Snapshot content** (JSON, zlib): `{"books":{uuid: fingerprint}, "states":{uuid: rev}, "tags":{id: fingerprint}, "unsure":[ids]}`.

**Step 1. Find the baseline `B`:**

| `x-kobo-synctoken` | Baseline |
|---|---|
| Missing or empty | Empty. First sync or factory reset; send everything. |
| Ours, snapshot found for this device | That snapshot. Set its `acked_at`. |
| Ours but unknown, or damaged | Newest acknowledged snapshot of this device; otherwise empty. Log a warning. |
| Contains `.` (Kobo Store) | Empty; keep the value as `store_token`. |
| Old NextGen token (`z1:` or base64 JSON) | Empty; recover `raw_kobo_store_token` (limit 64 KB after decompression). |

**Unsure IDs.** The device can apply a page and then fail to save the new token. The server cannot know which happened. So build the set `U`:
- the `unsure` list of the baseline snapshot, plus
- each ID that differs between the baseline and any **later** snapshot of this device (with its `unsure` list), plus
- for a missing token only: the IDs of the newest acknowledged snapshot.

Without `U`, a book that was applied and then removed on the server stays on the Kobo forever. A simulation with random edits, lost responses, and lost tokens failed to converge in 84 of 300 runs without `U`, and in 0 of 4,500 runs with it, at page sizes 5, 20, and 100 **[V]**. The simulation covered books only, not collections, store merge, or the delivery rule below.

If the token was ours, add to `B`, and remove from `U`, each book whose current fingerprint was already sent and whose download this device completed. A replayed entitlement can make the device drop a downloaded file **[P]**. Do not do this for a missing token: after a factory reset the device needs every book.

**Step 2. Build the desired state `D`:** items with `on_kobo=1` and not deleted. If the stored file is missing or has the wrong size, do not send it as new, but do **not** remove it either: keep its entry from `B` and mark the item damaged. If any query fails, return 503. Never treat an error as "no books", because that would remove books from the device.

**Step 3. Emit the difference,** at most 100 objects, in this order:

| Condition | Object |
|---|---|
| In `B` or `U`, not in `D` | `ChangedEntitlement` with `IsRemoved: true` and full metadata |
| In `D`, not in `B` | `NewEntitlement` |
| In both; fingerprint differs, or the ID is in `U` | `ChangedEntitlement` |
| Reading state allowed by section 5.5 | `ChangedReadingState` |
| Collection new / changed / gone | `NewTag` / `ChangedTag` / `DeletedTag` |

- **Removal uses `ChangedEntitlement`, not `DeletedEntitlement`.** The bare `DeletedEntitlement` clears store records but can leave the book in My Books **[P]**. For a book deleted from the server, or an old UUID after a file replacement, also set `IsHiddenFromArchive: true` and `DownloadUrls: []`. Only the UUID is needed: use it as `Title` when no metadata is left.
- Collections use the same `B`, `U`, and `D` rules.
- A collection lists only books that the device has after this page.
- `fingerprint` = SHA-256 of the canonical entitlement and metadata without `DownloadUrls[].Url`, plus `resend_seq`. "Send again" increases `resend_seq` for that book. Token rotation increases it for every book not yet delivered, because their URLs changed.
- No value may depend on the current time. All timestamps come from the database.

**Step 4. Save and answer.** `N = B + emitted objects`, with `N.unsure = U - emitted IDs`. Commit `N`, then respond with its token. If nothing changed, return the same token and `[]`. If the response is lost, the device sends the old token and gets the same difference again.

If more than 100 objects remain, the next sync sends them. The UI shows "12 more books will arrive on the next sync".

**Step 5. Store merge** (proxy on): call the store with the saved `store_token`, append its results, and save the new token. Copy `x-kobo-sync-mode` and `x-kobo-recent-reads`. Drop `x-kobo-sync: continue`. If the store fails, send only our results and keep the old store token.

Take a lock per device, so two syncs at once cannot fork the snapshot chain.

### 5.4 Payloads

```json
{"NewEntitlement": {
  "BookEntitlement": {
    "Accessibility": "Full", "ActivePeriod": {"From": "2026-12-25T18:00:00Z"},
    "Created": "2026-12-25T18:00:00Z", "LastModified": "2026-12-25T18:00:00Z",
    "CrossRevisionId": "<uuid>", "Id": "<uuid>", "RevisionId": "<uuid>",
    "IsRemoved": false, "IsHiddenFromArchive": false, "IsLocked": false,
    "OriginCategory": "Imported", "Status": "Active"},
  "BookMetadata": {
    "Categories": ["00000000-0000-0000-0000-000000000001"],
    "Genre": "00000000-0000-0000-0000-000000000001",
    "ContributorRoles": [{"Name": "Jane Austen"}], "Contributors": ["Jane Austen"],
    "CoverImageId": "<uuid>-1", "CrossRevisionId": "<uuid>", "EntitlementId": "<uuid>",
    "RevisionId": "<uuid>", "WorkId": "<uuid>",
    "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
    "CurrentLoveDisplayPrice": {"TotalAmount": 0},
    "Description": "<p>...</p>",
    "DownloadUrls": [{"Format": "KEPUB", "Size": 640715, "Platform": "Generic", "DrmType": "None",
                      "Url": "https://books.example.com/kobo/<token>/v1/books/<uuid>/download/kepub"}],
    "ExternalIds": [], "IsEligibleForKoboLove": false, "IsInternetArchive": false,
    "IsPreOrder": false, "IsSocialEnabled": true, "Language": "en", "PhoneticPronunciations": {},
    "PublicationDate": "1813-01-28T00:00:00Z", "Publisher": {"Imprint": "", "Name": "Project Gutenberg"},
    "Title": "Pride and Prejudice", "Subtitle": "",
    "Series": {"Name": "The Empyrean", "Number": "1", "NumberFloat": 1.0, "Id": "<uuid3(DNS, name)>"}}}}
```

- `Series` is `{}` when there is none.
- `DownloadUrls`: one `KEPUB` entry; or one `EPUB3FL` entry for fixed layout; or `EPUB3` and `EPUB` with the same URL when there is no KEPUB. `Size` is always the exact stored size. A missing size showed as 0 on hardware **[P]**.

```json
{"NewTag": {"Tag": {"Id": "<id>", "Name": "Romantasy", "Type": "UserTag",
  "Created": "...", "LastModified": "...",
  "Items": [{"RevisionId": "<uuid>", "Type": "ProductRevisionTagItem"}]}}}
{"DeletedTag": {"Tag": {"Id": "<id>", "LastModified": "..."}}}
{"ChangedReadingState": {"ReadingState": {
  "EntitlementId": "<uuid>", "Created": "...", "LastModified": "...", "PriorityTimestamp": "...",
  "StatusInfo": {"Status": "Reading", "LastModified": "...", "TimesStartedReading": 1},
  "Statistics": {"LastModified": "...", "SpentReadingMinutes": 42, "RemainingTimeMinutes": 180},
  "CurrentBookmark": {"LastModified": "...", "ProgressPercent": 37, "ContentSourceProgressPercent": 12,
    "Location": {"Value": "kobo.12.3", "Type": "KoboSpan", "Source": "OEBPS/ch05.xhtml"}}}}}
```

### 5.5 Reading state and the page-1 reset

A reset has four likely causes: the server sends an empty state, sends an older state, changes the KEPUB so its `koboSpan` IDs move, or repeats a "Finished" position. When a book is finished, Kobo reports the **first** resource as the location **[P]**.

**PUT rules**
1. Accept `LastModified` with or without fractional seconds. A Libra Colour sends milliseconds **[P]**. Save the string and return it unchanged.
2. Add each update to `reading_history`, including ignored ones.
3. If `LastModified` is older than the stored value, ignore it but answer `Success`.
4. Update only the sections that are present. A bookmark without `Location` keeps the old location.
5. If progress falls from 5% or more to 1% or less, accept it (it can be a re-read), but set `suspected_reset`. The UI offers "Restore to 43%".
6. Answer `Success` only after the commit. If the commit fails, return 500 so the device tries again.
7. A missing `ReadingStates` array gives 400.

```json
{"RequestResult": "Success", "UpdateResults": [{"EntitlementId": "<uuid>",
  "CurrentBookmarkResult": {"Result": "Success"}, "StatisticsResult": {"Result": "Success"},
  "StatusInfoResult": {"Result": "Success"}}]}
```

**GET rules.** Return `[ReadingState]`. With no saved state: `ReadyToRead`, `TimesStartedReading: 0`, a bookmark with only `LastModified`, and all timestamps set to the book's **creation** time, never now. GET never writes.

**Sync rules**
1. A new book has **no** `ReadingState` key.
2. Never send a state back to the device that created it. Just record its `rev` in the snapshot. With one Kobo, normal syncs therefore send no positions at all.
3. Send a state only when: (a) another device created it, (b) the baseline is empty (factory reset), or (c) the user pressed Restore, which sets `origin_device_id = NULL` and a new timestamp.
4. Never send `ReadyToRead` or a `Reading` state without a location.
5. For `Finished`, send the status but no `Location` and no percentages.
6. In a restore, put the state inside `NewEntitlement`. For a known book use a separate `ChangedReadingState`; Kobo ignores a state nested in `ChangedEntitlement` **[P]**.

### 5.6 Download

- Look up the UUID, check that the file size matches the database, then stream it. If it does not match, return 503, mark the item damaged, and never send the bytes.
- Support `GET`, `HEAD`, one byte range (`206` + `Content-Range`), `If-Range`, and `416`. Ignore multi-range requests and return `200`.

```
Content-Type: application/epub+zip       Content-Length: <exact>      Accept-Ranges: bytes
ETag: "<sha256>"                         Cache-Control: private, no-transform
Content-Disposition: attachment; filename="book.kepub.epub"; filename*=UTF-8''<title>.kepub.epub
```

- No gzip and no metadata embedding on this route.
- Merge the byte ranges that were sent completely. When they cover the file, set `completed_at` and move the job to `SYNCED_TO_KOBO`. `HEAD` and aborted transfers do not count.
- This proves that the proxy received the file, not that the device saved it. Set `confirmed_at` when the device later sends a reading state for the book, or syncs with a newer token. The API gives both times.

### 5.7 Covers

`image_id` is `<uuid>-<cover_rev>`, so a new cover gets a new cache key **[P]**. Remove the suffix for lookup. Return a baseline RGB JPEG at quality 85, fitted inside the requested size, without enlarging, limited to 2000 px, and cached on disk. Return grayscale when `grey` is `true`. For an unknown ID: proxy on, 307 to `https://cdn.kobo.com/book-images/{id}/{w}/{h}/false/image.jpg`; proxy off, 404.

### 5.8 Store proxy

- The host is the constant `https://storeapi.kobo.com`. Allow only paths under `/v1/`, `/v2/`, and `/api/`. Reject `..` and encoded slashes.
- `GET`: 307 redirect. Other methods: forward from the server, because Kobo changes a redirected POST to GET **[P]**.
- Timeouts: 2 s connect, 10 s total. Body limit 1 MB. Do not follow redirects.
- Do not forward `Host`, `Cookie`, `CF-*`, `X-Forwarded-*`, `X-Real-IP`, or hop-by-hop headers. Remove `Content-Encoding`, `Content-Length`, `Transfer-Encoding`, `Connection`, and `Set-Cookie` from the answer.
- On a timeout or a network error, return `200 {}`, so that a store outage does not break library sync. Pass real 401 responses through.
- Proxy off: return `200 {}`.

### 5.9 Fallbacks

- **OPDS 1.2:** `/opds/{opds_token}` with navigation, recent, all, series, authors, and OpenSearch. Links use `application/epub+zip`. Basic auth is also accepted on `/opds`.
- **Direct download:** `GET /api/library/{id}/download?format=kepub|epub`. The same stored bytes. It works in the Kobo browser and for USB copy.

## 6. REST API

### 6.1 Rules

JSON, `snake_case`, ISO 8601 UTC. Lists: `{"items": [...], "next_cursor": string|null}`. Job, activity, and Kobo responses also have `now` (server time). Series positions are strings such as `"1.5"`; the server sorts by the numeric value. Errors always have this shape:

```json
{"error": {"code": "NO_COPIES", "message": "No EPUB found in 2 sources.", "retryable": true, "details": {}}}
```

### 6.2 Auth and security

- **`pin`** (default): choose a person, enter a PIN of 6 or more digits. Argon2id hash. Five failures from an IP or for a user lock it for 1 minute, then double up to 1 hour. Session cookie `HttpOnly; Secure; SameSite=Lax`, 180 days, hashed in the database.
- **`proxy`**: use the identity header only when the direct peer is in `TRUSTED_PROXIES`. For Cloudflare Access, verify the signed `Cf-Access-Jwt-Assertion`.
- **`none`**: startup fails if `PUBLIC_BASE_URL` is not a private address.
- First run: the server log prints a one-time setup code. `POST /api/setup` needs it.
- State-changing `/api` calls must have an `Origin` equal to `PUBLIC_BASE_URL`.
- The Kobo token is 32 random bytes in hex. A wrong token gets 404, with a rate limit per IP. It gives access only to `/kobo/{token}`. It can be rotated.
- Logs replace the token in `/kobo/...` and `/opds/...` with `***`. They never contain `Authorization`, `x-kobo-userkey`, or sync tokens.
- Outbound image requests are limited to the known cover hosts.

**Edge settings:** Cloudflare Access must not cover `/kobo/*` and `/opds/*`, because the Kobo cannot sign in. Turn off bot challenges and caching for them. In NPM: `access_log off` for these paths (the token is in the URL), `client_max_body_size 100m`, `proxy_buffer_size 16k`, `proxy_read_timeout 300s`.

### 6.3 Types

```ts
type JobState = "QUEUED"|"SEARCHING"|"DOWNLOADING"|"CONVERTING"|"READY_TO_SYNC"|"SYNCED_TO_KOBO"
              | "NEEDS_PICK"|"FAILED"|"CANCELLED";
type JobAction = "retry"|"pick"|"upload"|"use_anyway"|"cancel";
type Ref = { id: string; name: string };
type SeriesRef = Ref & { position: string|null; total: number|null; confidence: "provider"|"inferred" };

interface WorkCard {
  id: string; title: string; subtitle: string|null; authors: Ref[]; cover_url: string;
  year: number|null; series: SeriesRef|null; genres: string[]; kind: "book"|"collection"|"graphic"|"companion";
  rating: { value: number; count: number; source: string }|null;
  instant: boolean;                           // free classic, available without a search
  library: LibraryItem|null; job: Job|null;   // newest job, without its nested work
  reason: string|null;                        // "Next after Fourth Wing"
}
interface WorkDetail extends WorkCard {
  description_html: string|null; subjects: string[]; language: string|null; release_date: string|null;
  isbn13: string[]; series_books: WorkCard[]; more_by_author: WorkCard[]; feedback: "like"|"dismiss"|null;
}
interface Shelf { key: string; title: string; items: WorkCard[]; updated_at: string }
interface Author { id: string; name: string; bio: string|null; photo_url: string|null;
  series: { series: Ref; items: WorkCard[] }[]; standalone: WorkCard[]; collections: WorkCard[] }
interface Series { id: string; name: string; items: WorkCard[]; owned: number; next_unread_id: string|null }

interface Candidate { id: number; provider: string; source_label: string; title: string; author: string|null;
  format: "epub"|"kepub"; size_bytes: number|null; language: string|null; score: number;
  recommended: boolean;
  warnings: ("box_set"|"graphic"|"sample"|"language"|"author_mismatch"|"tiny_file")[] }
interface Job {
  id: string; origin: "request"|"upload"|"drop"; work: WorkCard|null; title: string; state: JobState;
  progress: number|null;                      // 0..1, null when unknown
  bytes_done: number|null; bytes_total: number|null; state_changed_at: string; progress_at: string|null;
  status_text: string; reason_code: string|null; reason: string|null; actions: JobAction[];
  candidate_count: number; replaces_item_id: number|null; library_item_id: number|null;
  providers: { name: string; result: "ok"|"empty"|"unavailable"; message: string|null }[];
  keep_looking_until: string|null; created_at: string; updated_at: string;
}
interface LibraryItem {
  id: number; work_id: string|null; title: string; author: string; cover_url: string;
  series_name: string|null; series_position: string|null; format: "epub"|"kepub"; size_bytes: number;
  on_kobo: boolean; kobo_status: "off"|"waiting"|"sent"|"confirmed"|"removing"; warning: string|null;
  ready_at: string; downloaded_by_kobo_at: string|null; confirmed_at: string|null;
  reading: { status: "ReadyToRead"|"Reading"|"Finished"; progress: number|null; minutes_left: number|null;
             updated_at: string; restore_to: number|null }|null;
  collections: string[]; added_at: string;
}
interface KoboStatus {
  api_endpoint: string; conf_line: string; store_proxy: boolean; waiting_count: number;
  devices: { id: number; model: string|null; firmware: string|null; 
             last_contact_at: string; last_sync_at: string|null; last_sync_ok: boolean|null }[];
}
```

### 6.4 Endpoints

| Endpoint | Body | Response |
|---|---|---|
| `GET /api/health` (public) | | `{status:"ok"\|"degraded"}` |
| `POST /api/setup` | `{setup_code, name, pin}` | `Session` |
| `GET /api/session` | | `{user:{id,name,is_admin}\|null, auth_mode, people:Ref[]}` (`people` only in PIN mode) |
| `POST /api/session`, `DELETE /api/session` | `{user_id, pin}` | `Session`, 204 |
| `GET /api/home` | | `{shelves: Shelf[]}` (20 items each) |
| `GET /api/shelves/{key}?cursor=` | | list of `WorkCard` |
| `GET /api/search?q=&cursor=` | | `{items: WorkCard[], authors: Ref[], series: Ref[], corrected_query, partial, next_cursor}` |
| `GET /api/works/{id}` | | `WorkDetail` |
| `GET /api/works/{id}/similar` | | `{items: WorkCard[]}` |
| `PUT /api/works/{id}/feedback` | `{value:"like"\|"dismiss"\|null}` | 204 |
| `GET /api/authors/{id}`, `/api/series/{id}` | | `Author`, `Series` |
| `GET /api/covers/{work_id}?w=160\|320\|640\|1200` | | image, `immutable` with `&v=` |
| `POST /api/jobs` | `{work_id, mode:"auto"\|"pick"}` | 201 `Job`; 200 with the existing job if one is active |
| `GET /api/jobs?active=true&cursor=`, `GET /api/jobs/{id}` | | list of `Job`, `Job` |
| `GET /api/jobs/{id}/candidates` | | `{items: Candidate[], hidden: {title, reason}[]}` |
| `POST /api/jobs/{id}/pick` | `{candidate_id}` | `Job` |
| `POST /api/jobs/{id}/retry`, `/use-anyway`, `/cancel` | | `Job`; 409 if the state does not allow it |
| `PUT /api/jobs/{id}/keep-looking` | `{enabled}` | `Job` |
| `GET /api/activity` | | `{now, active: Job[], events: {at, job_id, title, state, message}[]}` (30 days) |
| `POST /api/library/{id}/replace` | `{mode:"pick"}` or multipart `file` | 202 `Job`. The old file stays in use until the new one is ready. |
| `POST /api/uploads` | multipart `file`, optional `work_id` | 202 `Job` |
| `GET /api/library?filter=all\|on_kobo\|reading\|finished&q=&sort=added\|title\|author\|series&cursor=` | | list of `LibraryItem` |
| `GET /api/library/{id}` | | `LibraryItem` |
| `PATCH /api/library/{id}` | `{title?, author?, series_name?, series_position?, description?}` | `LibraryItem` |
| `PUT /api/library/{id}/kobo` | `{on_kobo}` | `LibraryItem` |
| `POST /api/library/{id}/resend`, `/restore-progress` | | `LibraryItem` |
| `POST /api/library/{id}/cover` | multipart `file` | `LibraryItem` |
| `DELETE /api/library/{id}` | | 204; moves the file to trash for 30 days |
| `POST /api/library/{id}/undelete` | | `LibraryItem` |
| `GET /api/library/{id}/download?format=kepub\|epub` | | file |
| `GET`, `POST /api/collections`; `PATCH`, `DELETE /api/collections/{id}` | `{name}` | `{id,name,item_ids}` |
| `PUT`, `DELETE /api/collections/{id}/items/{item_id}` | | 204 |
| `GET /api/kobo` | | `KoboStatus` |
| `POST /api/kobo/rotate-token` | | `KoboStatus` |
| `GET /api/system` (admin) | | providers, `kepubify` version, disk, last backup, recent errors |
| `POST /api/system/check` (admin) | | runs all provider health checks now |
| `PATCH /api/system/settings` (admin) | partial settings | settings, secrets shown as `{set: bool}` |
| `GET /api/events` | | Server-Sent Events |

SSE events: `job` (a full `Job`), `library` (a full `LibraryItem`), `kobo` (`KoboStatus`), and a heartbeat every 20 s. There is no replay; on reconnect the client loads `/api/jobs?active=true` again. If SSE fails, poll every 5 s.

`kobo_status`: `off` = not selected; `waiting` = not downloaded yet; `sent` = `completed_at`; `confirmed` = `confirmed_at`; `removing` = removal not yet synced.

## 7. Tests

| Layer | Must prove |
|---|---|
| Unit: metadata | Recorded Apple and Open Library responses. "Fourth Wing" gives one novel, with the graphic novel and French edition separate. The Empyrean sorts 1, 2, 3. Google 429 does not break search. |
| Unit: gates | Audiobook, MOBI, wrong-language, sample, and 0-byte candidates are rejected with a reason. |
| Unit: validation | Good EPUB; HTML with a 200 status; truncated ZIP; bad CRC; missing OPF; compressed `mimetype` (repaired); DRM; font obfuscation (accepted); path traversal; ZIP bomb; KEPUB input. |
| Unit: jobs | A fake clock expires each active state. **Property test: from any state, with any provider failing or hanging, every job reaches a settled state inside its limit.** Kill and restart in each state. |
| Unit: Kobo | `reading_services_host` is never changed. No response has `x-kobo-sync: continue`. The same state gives identical payload bytes. |
| Integration | Real ASGI app, temp SQLite, real `kepubify`, fake Shelfmark (built from the contract in 3.4) and fake Kobo Store. |
| Simulated Nickel | Below |
| Live, opt-in (`pytest -m live`) | Apple, Open Library, and one real Gutenberg EPUB: download, validate, convert twice, same SHA-256. Not in CI. |

Standard Ebooks files are CC0. Download one by hand and save it as a fixture; do not fetch it in tests.

**`FakeNickel`** keeps its own state (token, books, files, positions) as the device does: it saves only the returned token, downloads each new `KEPUB`, checks `Size` against the received bytes, and applies `IsRemoved`. Scenarios:

1. First sync: `initialization`, `auth/device`, `library/sync`, covers, download, `PUT state`, second sync returns `[]`.
2. A dropped sync response; the old token is sent again; no book is lost and no downloaded book is sent again. Also run the random test: edits, lost responses, and lost tokens at page sizes 5, 20, and 100. After the faults stop, the device must equal the server.
3. A download aborted at 40% and resumed with `Range`; the SHA-256 matches; the job reaches `SYNCED_TO_KOBO` only at the end.
4. Read to 43%, sync five times; the server sends no reading state.
5. Factory reset at 43%; all books return with the position. A finished book does not return to page 1.
6. An older `PUT` after a newer one changes nothing. A `PUT` with milliseconds is accepted.
7. Remove a book, then add it again. Replace a file: the old UUID is removed and the new one appears.
8. 250 books: three syncs, no duplicates, no gaps, no loop.
9. Collections: create on the server, rename on the device, delete on both sides.
10. A store timeout, a store 500, and `ExpiredToken`.
11. A first request with a Kobo Store token, and with a NextGen `z1:` token.
12. A database error during sync returns 503 and removes nothing. A damaged server file does not remove the book from the device.
13. Two syncs at the same time from one device.

**On the real Libra Colour, before we call it done [H]:** first sync through Cloudflare; cover on the shelf and on the sleep screen; highlight sync; read, sync, and reopen at the same page; remove a book; restart; sync with the store proxy on and off. Save a redacted request log as a new fixture.

## 8. Build order

Each step is usable and tested before the next.

1. Database, auth, artifact store, upload, validation, `kepubify`, direct download.
2. Kobo sync and `FakeNickel`. **Then test on the real device.** This is the largest risk, so do it before discovery work.
3. Jobs, Gutenberg, drop folder, SSE.
4. Metadata, fusion, search, series, authors.
5. Shelves, recommendations, covers.
6. Shelfmark, OPDS, store merge, backups, deployment.

## 9. Open points

| Point | Default until decided |
|---|---|
| Moving the Kobo from NextGen | Old books stay on the device but this app does not manage them **[H]**. Adding the same book again gives a second copy. Test with one book first, and keep the old `.conf` file. |
| Fixed-layout EPUB served without conversion | As in 3.6 **[H]** |
| `CONTACT_EMAIL` | Empty. Open Library asks frequent users to identify themselves. The owner decides whether to share an address. |
| Shelfmark image | `shelfmark-lite:v1.9.1`. The tag exists **[V]**, but it is one day old. Pin the digest and test before use. |
