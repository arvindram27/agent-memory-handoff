"""The audit tests. Section 19 of build-plan.md.

What a green run does not show:
- An audit hook is a regression guard, not proof. It covers this Python, on this platform, for the
  calls made here.
- SQLite opens its files in C, where the hook sees only the connection. The folder is compared
  before and after as well, which catches new files but not reads.
- The hook does not follow git into its own process.
- This covers core.py. The server and the MCP SDK arrive in G7 and need their own audit.
- The installer writes config files by design and has its own test.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parent.parent / "src"
GIT = "git rev-parse --path-format=absolute --git-common-dir"
TOOL_CALLS = 4

RUNNER = """
import json, os, sys

def plain(value):
    if isinstance(value, (str, int, type(None))):
        return value
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return os.fspath(value) if isinstance(value, os.PathLike) else type(value).__name__

def hook(name, args):
    if name == "sqlite3.connect":
        args = [os.fsdecode(args[0])]  # bytes on Python 3.10
    events.append((name, plain(args)))

events = []
sys.addaudithook(hook)

from agent_memory import core

repo, outside = sys.argv[1:3]
core.remember(repo, "proj/mod/topic", "decision", "A title", "A body.")
core.recall(repo)
core.recall(repo, id=1)
core.forget(repo, 1, "A reason.")

if outside != "-":
    import socket, subprocess
    open(outside).close()
    open(outside + ".new", "w").close()
    os.chmod(outside, 0o600)
    socket.socket().close()
    subprocess.run(["git", "--version"], capture_output=True)

done = list(events)
print(json.dumps(done))
"""

FORBIDDEN = ("socket.", "urllib.", "http.", "ftplib.", "smtplib.", "ctypes.")
SHELL = ("os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile", "os.fork")
CHANGES = ("os.remove", "os.rename", "os.rmdir", "os.link", "os.symlink", "os.truncate", "shutil.")
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def real(path):
    return os.path.normcase(os.path.realpath(path))


def own_chmod(args, db):
    """The store may be made private, and nothing else may be touched."""
    return args[1] == 0o600 and real(args[0]) in {real(f"{db}{end}") for end in ("", "-wal", "-shm")}


def violations(events, db):
    """Everything the process did that the rules do not allow, as (kind, detail) pairs."""
    readable = [real(root) + os.sep for root in (sys.prefix, sys.base_prefix, SOURCE)]
    found = []
    for name, args in events:
        if name.startswith(FORBIDDEN + SHELL):
            found.append(("forbidden", name))
        elif name.startswith(CHANGES):
            found.append(("file", f"{name} {args}"))
        elif name == "os.chmod" and not own_chmod(args, db):
            found.append(("file", f"os.chmod {args[0]}"))
        elif name == "open":
            path, _, flags = args
            if isinstance(path, int) or path == os.devnull:  # a pipe to git, or its stdin
                continue
            if flags & WRITE or not real(path).startswith(tuple(readable)):
                found.append(("file", f"open {path}"))
        elif name == "sqlite3.connect" and real(args[0]) != real(db):
            found.append(("file", f"sqlite3.connect {args[0]}"))
        elif name == "os.mkdir" and real(args[0]) != real(db.parent):
            found.append(("file", f"os.mkdir {args[0]}"))
        elif name == "subprocess.Popen":
            command = args[1] if isinstance(args[1], str) else " ".join(args[1])
            if command != GIT:
                found.append(("process", command))
    return found


@pytest.fixture
def audit(git_repo, tmp_path):
    """Run one full tool cycle in its own process. Returns its events, the database and new files."""

    def call(outside="-"):
        db = tmp_path / "store" / "memory.db"
        runner = tmp_path / "runner.py"
        runner.write_text(RUNNER, encoding="utf-8")
        before = set(tmp_path.rglob("*"))
        result = subprocess.run(
            [sys.executable, "-B", str(runner), str(git_repo), str(outside)],
            env={**os.environ, "AGENT_MEMORY_DB": str(db), "PYTHONPATH": str(SOURCE)},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout), db, set(tmp_path.rglob("*")) - before

    return call


def of_kind(kind, found):
    return [detail for found_kind, detail in found if found_kind == kind]


def test_audit_no_socket(audit):
    events, db, _ = audit()
    assert len(events) > 50  # the hook was recording
    assert of_kind("forbidden", violations(events, db)) == []


def test_audit_files(audit):
    events, db, new_files = audit()
    assert of_kind("file", violations(events, db)) == []
    assert [name for name, _ in events].count("sqlite3.connect") == TOOL_CALLS
    allowed = {db.parent, *(db.with_name(db.name + end) for end in ("", "-wal", "-shm"))}
    assert db in new_files and new_files <= allowed


def test_audit_subprocess(audit):
    events, db, _ = audit()
    assert of_kind("process", violations(events, db)) == []
    # One scope lookup per tool call.
    assert [name for name, _ in events].count("subprocess.Popen") == TOOL_CALLS


def test_audit_positive_control(audit, tmp_path):
    outside = tmp_path / "should-not-open.txt"
    outside.write_text("private", encoding="utf-8")
    events, db, new_files = audit(outside)
    found = violations(events, db)
    message = "checker did not detect a deliberate violation"
    assert of_kind("file", found) == [
        f"open {outside}", f"open {outside}.new", f"os.chmod {outside}"
    ], message
    assert "socket.__new__" in of_kind("forbidden", found), message
    assert of_kind("process", found) == ["git --version"], message
    assert Path(f"{outside}.new") in new_files, message
