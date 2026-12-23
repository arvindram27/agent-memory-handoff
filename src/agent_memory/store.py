"""The SQLite file and the scope rules. Sections 5 and 6 of build-plan.md."""

import hashlib
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager, suppress
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

SCHEMA_VERSION = 3
BUSY_SECONDS = 5
SCHEMA = Path(__file__).with_name("schema.sql")


class StoreError(Exception):
    """A refusal whose message is written for the calling agent."""


class Scope(NamedTuple):
    scope: str
    project_path: str | None


def db_path():
    override = os.environ.get("AGENT_MEMORY_DB")
    return Path(override) if override else Path.home() / ".agent-memory" / "memory.db"


def connect():
    path = db_path()
    # Windows gets a plain folder. What Python does with a mode there depends on its version.
    path.parent.mkdir(mode=0o777 if os.name == "nt" else 0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        _keep_private(path)
        _prepare(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _store_files(path):
    return [Path(f"{path}{end}") for end in ("", "-wal", "-shm")]


def _keep_private(path):
    """Close the store to other accounts, before a note is written. Windows has no mode bits."""
    if os.name == "nt":
        return
    wanted = [(file, 0o600) for file in _store_files(path)]
    if not os.environ.get("AGENT_MEMORY_DB"):  # a folder the user chose may hold other files
        wanted.append((path.parent, 0o700))
    for target, mode in wanted:
        # Refused, or not there. The notes still work, and doctor reports what is left open.
        with suppress(OSError):
            if target.stat().st_mode & 0o077:
                os.chmod(target, mode)


def open_to_others(path):
    """The store's files that other accounts have some access to. Always empty on Windows, where
    this cannot tell."""
    if os.name == "nt":
        return []
    return [file for file in _store_files(path) if file.exists() and file.stat().st_mode & 0o077]


def _prepare(conn):
    conn.execute(f"PRAGMA busy_timeout = {BUSY_SECONDS * 1000}")
    _require_fts5(conn)
    deadline = time.monotonic() + BUSY_SECONDS
    while True:
        try:
            # Before schema.sql, so a newer store is refused without being written to.
            migrate(conn)
            conn.executescript(SCHEMA.read_text(encoding="utf-8"))
            return
        except sqlite3.OperationalError as error:
            # Two agents creating the store at once: the switch to WAL fails without waiting
            # for busy_timeout. Every statement in schema.sql is safe to run again.
            if "locked" not in str(error) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


@contextmanager
def transaction(conn):
    """Take the write lock up front, then commit everything or nothing."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _require_fts5(conn):
    """Refuse before anything is written. Without FTS5 the triggers would fail every save."""
    try:
        conn.execute("SELECT fts5_source_id()")
    except sqlite3.OperationalError as error:
        if "no such function" not in str(error):
            raise
        raise StoreError(
            "This Python has an SQLite without FTS5, which agent-memory needs for search. "
            "Nothing was changed. Use another Python. Older uv builds for Linux lack it, so if uv "
            "installed this one, update uv and reinstall its Python."
        ) from None


def migrate(conn):
    """Refuse a store written by a newer version, and bring an older one up to date."""
    version = _version(conn)
    if version is None or version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise StoreError(
            f"The memory store has schema version {version}, but this agent-memory only "
            f"supports up to {SCHEMA_VERSION}. Upgrade agent-memory."
        )
    with transaction(conn):
        # Read it again under the lock. Another process may have migrated the store by now.
        for step in (_migrate_to_2, _migrate_to_3)[_version(conn) - 1 :]:
            step(conn)


def _version(conn):
    """The version of the store, or None when there is nothing in it yet."""
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
    row = None
    if "meta" in tables:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row:
        return int(row[0])
    # schema.sql writes the version last, so a first start cut short leaves tables without one.
    return 1 if "entries" in tables else None


def _migrate_to_2(conn):
    """Version 1 kept one active note per key and kind. Version 2 keeps one per key."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    conn.execute("DROP INDEX IF EXISTS one_active_per_key")
    conflicts = conn.execute(
        "SELECT scope, key FROM entries WHERE status = 'active'"
        " GROUP BY scope, key HAVING count(*) > 1"
    ).fetchall()
    for scope, key in conflicts:
        # The active notes and all their older versions become one chain, oldest first, which is
        # what saving them one after another gives under the new rule. The newest stays active.
        chain = conn.execute(
            "WITH RECURSIVE chain(id) AS ("
            " SELECT id FROM entries WHERE scope = ? AND key = ? AND status = 'active'"
            " UNION SELECT e.supersedes FROM entries e JOIN chain ON e.id = chain.id"
            " WHERE e.supersedes IS NOT NULL)"
            " SELECT id, status FROM entries WHERE id IN (SELECT id FROM chain) ORDER BY id",
            (scope, key),
        ).fetchall()
        for (older, status), (newer, _) in pairwise(chain):
            conn.execute("UPDATE entries SET superseded_by = ? WHERE id = ?", (newer, older))
            conn.execute("UPDATE entries SET supersedes = ? WHERE id = ?", (older, newer))
            if status == "active":
                conn.execute(
                    "UPDATE entries SET status = 'superseded', updated_at = ? WHERE id = ?",
                    (now, older),
                )
                conn.execute(
                    "INSERT INTO entry_events (entry_id, action, actor, reason, at)"
                    " VALUES (?, 'superseded', 'agent-memory',"
                    " 'schema 2: one active note per key', ?)",
                    (older, now),
                )
    # Here and not only in schema.sql, so that it commits together with the rows above.
    conn.execute(
        "CREATE UNIQUE INDEX one_active_per_key\n"
        "  ON entries(scope, key) WHERE status = 'active'"
    )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '2')")


def _migrate_to_3(conn):
    """Version 3 adds the search index. The same objects as in schema.sql, then the old notes."""
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
          title, body, content='entries', content_rowid='id',
          tokenize="porter unicode61 remove_diacritics 2 categories 'L* N* Co M*'"
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS entries_fts_insert
        AFTER INSERT ON entries
        BEGIN
          INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS entries_fts_update
        AFTER UPDATE OF title, body ON entries
        BEGIN
          INSERT INTO entries_fts(entries_fts, rowid, title, body)
            VALUES ('delete', old.id, old.title, old.body);
          INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
        END
        """
    )
    conn.execute("INSERT INTO entries_fts(entries_fts) VALUES ('rebuild')")
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '3')")


def resolve_scope(cwd, requested="auto"):
    """Return the scope for a call made from cwd. Never falls back to global."""
    if requested == "global" or re.fullmatch(r"project:[0-9a-f]{12}", requested):
        return Scope(requested, None)
    if requested != "auto":
        raise StoreError(
            f"Unknown scope {requested!r}. Use 'auto', 'global' or 'project:<slug>', "
            "where the slug is 12 hex characters."
        )
    common_dir = _git_common_dir(cwd)
    normalised = str(common_dir).rstrip("/\\")
    if os.name == "nt":
        normalised = normalised.lower()
    slug = hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:12]
    return Scope(f"project:{slug}", str(common_dir))


def _git_common_dir(cwd):
    # Popen raises the same error for a missing folder and a missing git.
    if not Path(cwd).is_dir():
        raise StoreError(f"The working folder does not exist: {cwd}")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,  # stdin carries the MCP protocol
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise StoreError(
            "git was not found on PATH, so the project scope cannot be resolved. "
            "Install git or add it to PATH."
        ) from None
    if result.returncode != 0:
        raise StoreError(
            f"Could not resolve a git repo from {cwd}. "
            'Pass scope: "global", or run inside a git repo. '
            f"git said: {result.stderr.strip()}"
        )
    return Path(result.stdout.rstrip("\r\n")).resolve()
