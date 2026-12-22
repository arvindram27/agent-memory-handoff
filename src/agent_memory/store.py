"""The SQLite file and the scope rules. Sections 5 and 6 of build-plan.md."""

import hashlib
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

SCHEMA_VERSION = 1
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
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        _prepare(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _prepare(conn):
    conn.execute(f"PRAGMA busy_timeout = {BUSY_SECONDS * 1000}")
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


def migrate(conn):
    """Refuse a store written by a newer version. Version 1 has nothing to migrate from."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone():
        return
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row and int(row[0]) > SCHEMA_VERSION:
        raise StoreError(
            f"The memory store has schema version {row[0]}, but this agent-memory only "
            f"supports up to {SCHEMA_VERSION}. Upgrade agent-memory."
        )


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
