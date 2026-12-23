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
  ON entries(scope, key) WHERE status = 'active';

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

-- The search index. It holds no text of its own, only where each word is. Porter stemming lets
-- migrating find migration. Keys are left out: each one starts with the project name, so a word
-- from that name would match every note. key_prefix looks up keys. The M* category keeps the
-- vowel signs of Tamil inside a word.
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
  title, body, content='entries', content_rowid='id',
  tokenize="porter unicode61 remove_diacritics 2 categories 'L* N* Co M*'"
);

CREATE TRIGGER IF NOT EXISTS entries_fts_insert
AFTER INSERT ON entries
BEGIN
  INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

-- Nothing edits the text of a note today. This is here so that the index cannot go stale.
CREATE TRIGGER IF NOT EXISTS entries_fts_update
AFTER UPDATE OF title, body ON entries
BEGIN
  INSERT INTO entries_fts(entries_fts, rowid, title, body)
    VALUES ('delete', old.id, old.title, old.body);
  INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '3');
