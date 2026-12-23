import hashlib
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from agent_memory import store

NOW = "2026-12-22T00:00:00Z"


def add_entry(conn, key="proj/mod/topic", kind="decision", status="active"):
    return conn.execute(
        "INSERT INTO entries (scope, key, kind, title, body, body_hash, status, created_at,"
        " updated_at) VALUES ('global', ?, ?, 'title', 'body', 'hash', ?, ?, ?)",
        (key, kind, status, NOW, NOW),
    ).lastrowid


def test_migrate_twice(tmp_path, monkeypatch):
    path = tmp_path / "missing" / "folder" / "memory.db"
    monkeypatch.setenv("AGENT_MEMORY_DB", str(path))
    with closing(store.connect()) as conn:
        add_entry(conn)
        conn.commit()
    with closing(store.connect()) as conn:
        assert conn.execute("SELECT key FROM entries").fetchall() == [("proj/mod/topic",)]
        assert conn.execute("SELECT key, value FROM meta").fetchall() == [("schema_version", "2")]
    assert path.is_file()

    # Only the path is computed here. The default store is never opened by a test.
    monkeypatch.delenv("AGENT_MEMORY_DB")
    assert store.db_path() == Path.home() / ".agent-memory" / "memory.db"


def test_one_active_per_key():
    with closing(store.connect()) as conn:
        add_entry(conn)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            add_entry(conn)
        # Another kind is no way around it.
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            add_entry(conn, kind="gotcha")
        # The index covers active rows only, so history can pile up at one key.
        add_entry(conn, status="superseded")
        add_entry(conn, status="superseded")
        add_entry(conn, status="retired")
        add_entry(conn, key="proj/mod/other")
        assert conn.execute("SELECT count(*) FROM entries").fetchone() == (5,)


def test_delete_aborts():
    with closing(store.connect()) as conn:
        entry_id = add_entry(conn)
        conn.execute(
            "INSERT INTO entry_events (entry_id, action, actor, at)"
            " VALUES (?, 'created', 'test', ?)",
            (entry_id, NOW),
        )
        with pytest.raises(sqlite3.IntegrityError, match="history is append only"):
            conn.execute("DELETE FROM entry_events")
        # An entry with no events, so only the trigger can stop the delete.
        lone_id = add_entry(conn, key="proj/mod/lone")
        with pytest.raises(sqlite3.IntegrityError, match="retired, never deleted"):
            conn.execute("DELETE FROM entries WHERE id = ?", (lone_id,))
        assert conn.execute("SELECT count(*) FROM entries").fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM entry_events").fetchone() == (1,)


def test_wal_on():
    with closing(store.connect()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)


def test_scope_worktree(git_repo, tmp_path):
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "worktree", "add", str(worktree)], cwd=git_repo, check=True, capture_output=True
    )
    main = store.resolve_scope(git_repo)
    assert store.resolve_scope(worktree) == main

    common_dir = str((git_repo / ".git").resolve())
    normalised = common_dir.lower() if os.name == "nt" else common_dir
    slug = hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:12]
    assert main == (f"project:{slug}", common_dir)


def test_scope_outside_git(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(store.StoreError) as error:
        store.resolve_scope(tmp_path)
    assert 'scope: "global"' in str(error.value)
    assert "run inside a git repo" in str(error.value)
    assert "not a git repository" in str(error.value)

    # Explicit scopes work here, and a bad one is refused rather than guessed at.
    assert store.resolve_scope(tmp_path, "global") == ("global", None)
    assert store.resolve_scope(tmp_path, "project:4f2a9c1b7e30") == ("project:4f2a9c1b7e30", None)
    with pytest.raises(store.StoreError, match="Unknown scope"):
        store.resolve_scope(tmp_path, "project:nope")


def test_scope_no_git_binary(git_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(store.StoreError, match="git was not found on PATH"):
        store.resolve_scope(git_repo)
    # A missing folder raises the same OS error, so it must not be blamed on git.
    with pytest.raises(store.StoreError, match="folder does not exist"):
        store.resolve_scope(tmp_path / "gone")


def test_schema_version_newer(memory_db):
    with closing(sqlite3.connect(memory_db)) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        conn.commit()
    before = memory_db.read_bytes()
    with pytest.raises(store.StoreError, match="schema version 3"):
        store.connect()
    assert memory_db.read_bytes() == before
