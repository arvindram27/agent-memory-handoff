"""Opening an older store. Version 1, from 0.1.0, kept one active note per kind.
Version 2 was never published. It had one note per key, but no search index.
"""

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from agent_memory import core, store

NOW = "2026-12-22T00:00:00Z"
KEY = "proj/mod/topic"
OTHER = "project:4f2a9c1b7e30"

# A frozen copy of what 0.1.0 created. Never update it to match schema.sql.
SCHEMA_V1 = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE entries (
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
CREATE UNIQUE INDEX one_active_per_key
  ON entries(scope, key, kind) WHERE status = 'active';
CREATE INDEX by_scope_updated ON entries(scope, updated_at DESC);
CREATE TABLE entry_events (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  entry_id INTEGER NOT NULL REFERENCES entries(id),
  action   TEXT    NOT NULL
           CHECK (action IN ('created','superseded','retired')),
  actor    TEXT    NOT NULL,
  reason   TEXT,
  at       TEXT    NOT NULL
);
CREATE TRIGGER entries_no_delete BEFORE DELETE ON entries
BEGIN SELECT RAISE(ABORT, 'entries are retired, never deleted'); END;
CREATE TRIGGER entry_events_no_delete BEFORE DELETE ON entry_events
BEGIN SELECT RAISE(ABORT, 'history is append only'); END;
INSERT INTO meta(key, value) VALUES ('schema_version', '1');
"""
SCHEMA_V2 = SCHEMA_V1.replace("(scope, key, kind)", "(scope, key)").replace("'1'", "'2'")


def save_v1(conn, kind, key=KEY, scope="global"):
    """What remember did in 0.1.0: only a note of the same kind steps down."""
    old = conn.execute(
        "SELECT id FROM entries WHERE scope = ? AND key = ? AND kind = ? AND status = 'active'",
        (scope, key, kind),
    ).fetchone()
    old_id = old[0] if old else None
    conn.execute("UPDATE entries SET status = 'superseded' WHERE id = ?", (old_id,))
    (count,) = conn.execute("SELECT count(*) FROM entries").fetchone()
    title = body = f"Note {count + 1}"
    new_id = conn.execute(
        "INSERT INTO entries (scope, key, kind, title, body, body_hash, supersedes, agent,"
        " origin, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'codex', ?, ?, ?)",
        (scope, key, kind, title, body, core._hash_body(body), old_id, f"codex {NOW[:10]}",
         NOW, NOW),
    ).lastrowid
    if old_id:
        conn.execute("UPDATE entries SET superseded_by = ? WHERE id = ?", (new_id, old_id))
        core._add_event(conn, old_id, "superseded", "codex", NOW)
    core._add_event(conn, new_id, "created", "codex", NOW)
    return new_id


@pytest.fixture
def old_store(memory_db):
    """Fill an old store by calling fill(conn). Nothing opens it with the new code yet."""

    def make(fill, path=memory_db, schema=SCHEMA_V1):
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("PRAGMA journal_mode = WAL;" + schema)
            fill(conn)
            conn.commit()

    return make


def rows(sql, path=None):
    """Read without going through store.connect, which would migrate."""
    with closing(sqlite3.connect(path or store.db_path())) as conn:
        return conn.execute(sql).fetchall()


def index_sql(path=None):
    ((sql,),) = rows("SELECT sql FROM sqlite_master WHERE name = 'one_active_per_key'", path)
    return " ".join(sql.split())


def entries():
    return rows("SELECT id, status, supersedes, superseded_by FROM entries ORDER BY id")


def test_no_conflict(old_store):
    def fill(conn):
        save_v1(conn, "fact")
        save_v1(conn, "fact")
        save_v1(conn, "fact", key="proj/mod/other")

    old_store(fill)
    contents = "SELECT * FROM entries", "SELECT * FROM entry_events"
    before = [rows(sql) for sql in contents]
    store.connect().close()
    assert [rows(sql) for sql in contents] == before
    assert rows("SELECT * FROM meta") == [("schema_version", "3")]


@pytest.mark.parametrize(
    "kinds",
    [
        ["decision", "fact"],
        ["decision", "gotcha", "fact"],
        # The survivor, 4, already supersedes 2, and 3 already supersedes 1.
        ["decision", "fact", "decision", "fact"],
        ["decision", "decision", "fact", "gotcha", "fact", "decision", "failure"],
    ],
    ids=len,
)
def test_same_as_normal_saves(old_store, tmp_path, monkeypatch, kinds):
    def everything():
        # First, so that this is what opens the old store.
        index = core.recall(tmp_path, scope="global")
        ids = range(1, len(kinds) + 1)
        return index, {n: core.recall(tmp_path, id=n, scope="global") for n in ids}

    old_store(lambda conn: [save_v1(conn, kind) for kind in kinds])
    active = rows("SELECT count(*) FROM entries WHERE status = 'active'")
    assert active == [(len(set(kinds)),)]
    migrated_index, migrated = everything()

    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "normal.db"))
    monkeypatch.setattr(core, "_timestamp", lambda: NOW)
    for n, kind in enumerate(kinds, 1):
        core.remember(tmp_path, KEY, kind, f"Note {n}", f"Note {n}", agent="codex", scope="global")
    normal_index, normal = everything()

    # The survivor matches in every field, with every older note in its history.
    last = len(kinds)
    assert migrated_index == normal_index and migrated_index["active_total"] == 1
    assert migrated[last] == normal[last]
    assert [old["id"] for old in migrated[last]["history"]] == list(range(1, last))
    # So do the others, except that a replaced note is dated by when it was replaced.
    for entry in (*migrated.values(), *normal.values()):
        del entry["updated_at"]
    assert migrated == normal


def test_events(old_store):
    old_store(lambda conn: [save_v1(conn, kind) for kind in ("decision", "gotcha", "fact")])
    before = rows("SELECT * FROM entry_events")
    store.connect().close()
    after = rows("SELECT * FROM entry_events")
    assert after[: len(before)] == before
    reason = "schema 2: one active note per key"
    assert [event[1:5] for event in after[len(before):]] == [
        (1, "superseded", "agent-memory", reason), (2, "superseded", "agent-memory", reason),
    ]
    stamps = rows("SELECT updated_at FROM entries WHERE id < 3")
    assert stamps == [event[5:] for event in after[len(before):]]
    core.datetime.strptime(stamps[0][0], core.TIME_FORMAT)


def test_leaves_the_rest_alone(old_store):
    def fill(conn):
        retired = save_v1(conn, "decision")
        conn.execute("UPDATE entries SET status = 'retired' WHERE id = ?", (retired,))
        save_v1(conn, "gotcha")
        save_v1(conn, "fact")
        save_v1(conn, "decision", scope=OTHER)
        save_v1(conn, "decision", key="proj/mod/other")

    old_store(fill)
    store.connect().close()
    assert entries() == [
        (1, "retired", None, None),
        (2, "superseded", None, 3),
        (3, "active", 2, None),
        (4, "active", None, None),
        (5, "active", None, None),
    ]


def test_index_is_partial(old_store, tmp_path, monkeypatch):
    old_store(lambda conn: [save_v1(conn, kind) for kind in ("decision", "fact")])
    store.connect().close()
    expected = (
        "CREATE UNIQUE INDEX one_active_per_key ON entries(scope, key) WHERE status = 'active'"
    )
    assert index_sql() == expected
    # A new store gets its index from schema.sql, and the two must not drift apart.
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "new.db"))
    store.connect().close()
    assert index_sql() == expected


@pytest.mark.parametrize("schema", [SCHEMA_V1, SCHEMA_V2], ids=["1 to 3", "2 to 3"])
def test_old_notes_become_searchable(old_store, tmp_path, monkeypatch, schema):
    def fill(conn):
        save_v1(conn, "fact")
        save_v1(conn, "fact")
        save_v1(conn, "fact", key="proj/mod/other")

    def objects():
        found = rows("SELECT name, sql FROM sqlite_master WHERE name LIKE 'entries_fts%'")
        return {name: " ".join(sql.split()) for name, sql in found}

    old_store(fill, schema=schema)
    before = rows("SELECT * FROM entries")
    with closing(store.connect()) as conn:
        match = "SELECT rowid FROM entries_fts WHERE entries_fts MATCH ? ORDER BY rowid"
        assert conn.execute(match, ("note",)).fetchall() == [(1,), (2,), (3,)]
        assert conn.execute(match, ("other",)).fetchall() == []  # only in a key
        conn.execute("INSERT INTO entries_fts(entries_fts, rank) VALUES ('integrity-check', 1)")
    assert rows("SELECT * FROM entries") == before
    assert rows("SELECT * FROM meta") == [("schema_version", "3")]
    # A note saved after the migration is found as well.
    core.remember(tmp_path, "proj/mod/new", "fact", "Zebra", "b", scope="global")
    assert core.recall(tmp_path, query="zebra", scope="global")["count"] == 1

    # The table and the triggers must not drift apart from those of a new store.
    migrated = objects()
    monkeypatch.setenv("AGENT_MEMORY_DB", str(tmp_path / "new.db"))
    store.connect().close()
    assert migrated == objects() and "entries_fts_insert" in migrated


def test_late_failure_changes_nothing(old_store):
    """The search index is the last step, so version 1 must come back whole."""

    def fill(conn):
        for kind in ("decision", "fact"):
            save_v1(conn, kind)
        conn.execute("CREATE TABLE entries_fts (title)")  # in the way, so indexing fails

    old_store(fill)
    contents = "SELECT * FROM entries", "SELECT * FROM entry_events", "SELECT * FROM sqlite_master"
    before = [rows(sql) for sql in contents]
    with pytest.raises(sqlite3.OperationalError):
        store.connect()
    assert [rows(sql) for sql in contents] == before
    assert rows("SELECT * FROM meta") == [("schema_version", "1")]


def test_runs_once(old_store):
    old_store(lambda conn: [save_v1(conn, kind) for kind in ("decision", "fact")])

    def dump():
        with closing(store.connect()) as conn:
            return list(conn.iterdump())

    assert dump() == dump()


def test_no_version_row(old_store):
    """0.1.0 wrote the version last, so a first start cut short leaves the old index without one."""

    def fill(conn):
        save_v1(conn, "decision")
        conn.execute("DELETE FROM meta")

    old_store(fill)
    store.connect().close()
    assert "(scope, key)" in index_sql()
    assert rows("SELECT * FROM meta") == [("schema_version", "3")]


def test_failure_changes_nothing(old_store):
    def fill(conn):
        for kind in ("decision", "gotcha", "fact"):
            save_v1(conn, kind)
        # Fail on the second note, after the first has been written.
        conn.execute(
            "CREATE TRIGGER boom BEFORE INSERT ON entry_events WHEN NEW.entry_id = 2"
            " BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )

    old_store(fill)

    def dump():
        with closing(sqlite3.connect(store.db_path())) as conn:
            return list(conn.iterdump())

    before = dump()
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        store.connect()
    assert dump() == before
    assert "(scope, key, kind)" in index_sql()
    assert rows("SELECT * FROM meta") == [("schema_version", "1")]


OPENER = """
import sys, time
from agent_memory import store
while time.time() < float(sys.argv[1]):
    pass
store.connect().close()
"""


def test_two_processes(old_store, tmp_path):
    paths = [tmp_path / f"race{n}.db" for n in range(6)]
    for path in paths:
        old_store(lambda conn: [save_v1(conn, kind) for kind in ("decision", "fact")], path)
    for path in paths:
        start = str(time.time() + 0.8)
        openers = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", OPENER, start],
                env={**os.environ, "AGENT_MEMORY_DB": str(path)}, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(2)
        ]
        assert [process.communicate()[1] for process in openers] == ["", ""]
        assert rows("SELECT id, status FROM entries", path) == [(1, "superseded"), (2, "active")]
        assert rows("SELECT count(*) FROM entry_events", path) == [(3,)]
        assert rows("SELECT * FROM meta", path) == [("schema_version", "3")]
