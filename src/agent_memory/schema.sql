PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  scope         TEXT    NOT NULL,
  project_path  TEXT,
  key           TEXT    NOT NULL,
  kind          TEXT    NOT NULL
                CHECK (kind IN ('decision','gotcha','preference','failure','fact')),
  title         TEXT    NOT NULL,
  body          TEXT    NOT NULL,
  body_hash     TEXT    NOT NULL,
  status        TEXT    NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','superseded','retired')),
  supersedes    INTEGER REFERENCES entries(id),
  superseded_by INTEGER REFERENCES entries(id),
  agent         TEXT    NOT NULL DEFAULT 'unknown',
  origin        TEXT,
  commit_sha    TEXT,
  created_at    TEXT    NOT NULL,
  updated_at    TEXT    NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_per_key
  ON entries(scope, key, kind) WHERE status = 'active';

CREATE INDEX IF NOT EXISTS by_scope_updated
  ON entries(scope, updated_at DESC);

CREATE TABLE IF NOT EXISTS entry_events (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  entry_id INTEGER NOT NULL REFERENCES entries(id),
  action   TEXT    NOT NULL
           CHECK (action IN ('created','superseded','retired')),
  actor    TEXT    NOT NULL,
  reason   TEXT,
  at       TEXT    NOT NULL
);

CREATE TRIGGER IF NOT EXISTS entries_no_delete
BEFORE DELETE ON entries
BEGIN
  SELECT RAISE(ABORT, 'entries are retired, never deleted');
END;

CREATE TRIGGER IF NOT EXISTS entry_events_no_delete
BEFORE DELETE ON entry_events
BEGIN
  SELECT RAISE(ABORT, 'history is append only');
END;

INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1');
