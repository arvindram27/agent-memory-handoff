"""Who can read the store. Linux and macOS keep it to its owner. Windows has no mode bits, so there
these tests show the opposite: the tool changes nothing, and does not say that it does."""

import os
import sqlite3
import stat
import subprocess
from contextlib import closing

import pytest

from agent_memory.cli import main
from agent_memory.core import recall, remember
from agent_memory.store import connect

WINDOWS = os.name == "nt"
FILES = ("memory.db", "memory.db-wal", "memory.db-shm")


def access(path):
    """The mode bits, or on Windows the access rules."""
    if not WINDOWS:
        return stat.S_IMODE(path.stat().st_mode)
    result = subprocess.run(["icacls", str(path)], capture_output=True, check=True)
    lines = result.stdout.decode(errors="replace").replace(str(path), "").splitlines()
    rules = sorted(line.strip() for line in lines if ":(" in line)
    assert rules
    return rules


def access_all(folder):
    return [access(folder), *(access(folder / name) for name in FILES)]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder of its own, the default store path, and the loosest default permissions."""
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("AGENT_MEMORY_DB", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    before = os.umask(0)
    yield tmp_path
    os.umask(before)


def old_store(folder):
    """A store as 0.1.0 left it, still open in another app."""
    os.umask(0o022)
    folder.mkdir()
    conn = sqlite3.connect(folder / "memory.db")
    conn.executescript("PRAGMA journal_mode = WAL; CREATE TABLE other (a);")
    os.umask(0)
    return conn


def test_new_store(home):
    plain = home / "plain"
    plain.mkdir()
    (plain / "file").touch()
    with closing(connect()):
        found = access_all(home / ".agent-memory")
    if WINDOWS:  # the same as any other folder and file made here
        assert found == [access(plain)] + [access(plain / "file")] * 3
    else:
        assert found == [0o700, 0o600, 0o600, 0o600]


def test_existing_store(home):
    folder = home / ".agent-memory"
    with closing(old_store(folder)):
        before = access_all(folder)
        with closing(connect()):
            after = access_all(folder)
    if WINDOWS:
        assert after == before
    else:
        assert before == [0o755, 0o644, 0o644, 0o644]
        assert after == [0o700, 0o600, 0o600, 0o600]


def test_custom_folder(home, monkeypatch):
    # The folder may hold other people's files, so only the store's own files change.
    folder = home / "shared"
    monkeypatch.setenv("AGENT_MEMORY_DB", str(folder / "memory.db"))
    with closing(old_store(folder)):
        before = access_all(folder)
        with closing(connect()):
            after = access_all(folder)
    assert after == (before if WINDOWS else [0o755, 0o600, 0o600, 0o600])


def test_change_refused(home, monkeypatch, capsys):
    calls = []

    def refuse(path, mode, **kwargs):
        calls.append(str(path))
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(os, "chmod", refuse)
    remember(home, "prefs/mod/topic", "fact", "Still saved", "b", scope="global")
    assert "Still saved" in str(recall(home, scope="global"))
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    if WINDOWS:
        assert calls == [] and "active: 1" in out
        assert not any(word in out for word in ("warning", "permission", "private", "accounts"))
    else:
        assert str(home / ".agent-memory" / "memory.db") in calls
        assert "warning: other accounts on this computer may be able to read" in out


def test_private_store_is_quiet(home, capsys):
    connect().close()
    assert main(["doctor"]) == 0
    assert "warning" not in capsys.readouterr().out
