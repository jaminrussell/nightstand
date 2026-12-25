-- docs/SPEC-BACKEND.md, section 4. Lines marked "+" are additions that sections 3, 5 and 6 need.
-- Times are UTC Unix milliseconds, except the device strings, which stay verbatim.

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
  damaged_at INTEGER,                         -- + the stored file is missing or has the wrong size
  kobo_changed_at INTEGER NOT NULL,           -- + last file, on_kobo or resend change; API ready_at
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
  bytes_done INTEGER, bytes_total INTEGER, state_changed_at INTEGER NOT NULL, progress_at INTEGER,
  deadline_at INTEGER, keep_looking_until INTEGER,
  title TEXT,                                 -- + Job.title when there is no work (upload, drop folder)
  mode TEXT NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto','pick')),   -- + POST /api/jobs {mode}
  allow_mismatch INTEGER NOT NULL DEFAULT 0,  -- + the user chose "use anyway"
  providers TEXT NOT NULL DEFAULT '[]',       -- + Job.providers: [{name, result, message}]
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  CHECK (state NOT IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING') OR deadline_at IS NOT NULL),
  CHECK (state NOT IN ('NEEDS_PICK','FAILED') OR (reason_code IS NOT NULL AND reason IS NOT NULL)));
CREATE UNIQUE INDEX jobs_one_active ON jobs(user_id, work_id)
  WHERE work_id IS NOT NULL AND state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','NEEDS_PICK');
CREATE INDEX jobs_state ON jobs(state, deadline_at);
CREATE INDEX jobs_item ON jobs(library_item_id);
CREATE TABLE candidates (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  provider TEXT NOT NULL, provider_ref TEXT NOT NULL, title TEXT NOT NULL, author TEXT, format TEXT NOT NULL,
  size_bytes INTEGER, language TEXT, source_label TEXT NOT NULL, score INTEGER NOT NULL,
  warnings TEXT NOT NULL DEFAULT '[]', rejected_reason TEXT, payload TEXT NOT NULL,
  attempted_at INTEGER, failure TEXT,         -- + why this copy did not work, so it is not tried again
  UNIQUE (job_id, provider, provider_ref));
CREATE TABLE job_events (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  at INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL);
CREATE INDEX job_events_at ON job_events(at);

-- Kobo
CREATE TABLE devices (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, device_hash TEXT NOT NULL,
  model TEXT, firmware TEXT, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, last_sync_at INTEGER, last_sync_ok INTEGER,
  last_contact_at INTEGER GENERATED ALWAYS AS (last_seen) VIRTUAL,     -- + the API name
  UNIQUE (user_id, device_hash));
CREATE TABLE sync_snapshots (
  id TEXT PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE,
  parent_id TEXT, content BLOB NOT NULL, store_token TEXT, created_at INTEGER NOT NULL, acked_at INTEGER);
CREATE INDEX snapshots_device ON sync_snapshots(device_id, created_at);
CREATE TABLE deliveries (
  device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE, kobo_uuid TEXT NOT NULL,
  sha256 TEXT NOT NULL, fingerprint TEXT, ranges TEXT NOT NULL DEFAULT '[]',
  proven TEXT,                                -- + fingerprint that a finished download proves
  partial TEXT NOT NULL DEFAULT '[]',         -- + parts of aborted transfers, not proof until resumed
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
  applied INTEGER NOT NULL DEFAULT 1,         -- + 0 = older than the stored state, so ignored
  suspected_reset INTEGER NOT NULL DEFAULT 0);
CREATE INDEX history_book ON reading_history(user_id, kobo_uuid, id);
-- + Kobo IDs that no live row holds: a replaced file, a purged book, a deleted collection.
CREATE TABLE kobo_tombstones (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('book','tag')), title TEXT NOT NULL, at INTEGER NOT NULL);
