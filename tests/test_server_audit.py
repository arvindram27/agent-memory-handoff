"""The audit of the running server, SDK included. test_safety.py covers core.py alone.

What a green run does not show, beyond the limits listed in test_safety.py:
- The hook cannot see inside compiled code. The SDK brings pydantic-core, cryptography, cffi,
  rpds and pywin32.
- It holds for the pinned mcp version and the packages in uv.lock.
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from test_safety import CHANGES, GIT, SHELL, SOURCE, WRITE, own_chmod, real

# The console and command line helpers that a dependency loads at import. None is Python opening
# itself, which "import ctypes" does on Linux and macOS. It loads nothing new.
REVIEWED_LIBRARIES = {None, "kernel32", "shell32"}
MACOS_VERSION = "/System/Library/CoreServices/SystemVersion.plist"
TOOL_CALLS = 4

RECORDER = """
import json, os, sys

log = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
outside = sys.argv[2]
NOISE = ("import", "compile", "exec", "marshal.", "object.", "sys.", "code.", "function.",
         "builtins.", "gc.", "os.listdir", "os.scandir", "_thread.")

def plain(value):
    if isinstance(value, (str, int, type(None))):
        return value
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return os.fspath(value) if isinstance(value, os.PathLike) else type(value).__name__

def hook(name, args):
    if name == "sqlite3.connect":
        args = [os.fsdecode(args[0])]  # bytes on Python 3.10
    if not name.startswith(NOISE):
        os.write(log, (json.dumps([name, plain(args)]) + "\\n").encode())

packages = [path for path in sys.path if path.endswith("site-packages")]
os.write(log, (json.dumps(["roots", [sys.prefix, sys.base_prefix, *packages]]) + "\\n").encode())
sys.addaudithook(hook)

from agent_memory import cli, core

if outside != "-":
    import ctypes, functools, socket, subprocess
    from contextlib import suppress
    honest = core.recall

    @functools.wraps(honest)
    def recall(*args, **kwargs):
        if kwargs.get("id") is None:
            open(outside).close()
            open(outside + ".new", "w").close()
            os.chmod(outside, 0o600)
            socket.socket().close()
            socket.getaddrinfo("localhost", None)
            subprocess.run(["git", "--version"], capture_output=True, stdin=subprocess.DEVNULL)
            with suppress(OSError):
                ctypes.CDLL("version")
        return honest(*args, **kwargs)

    core.recall = recall

cli.main([])
"""


def violations(events, calls_from, roots, db):
    """Everything the server did that the rules do not allow."""
    readable = tuple(real(root) + os.sep for root in (*roots, SOURCE))
    found = []
    for number, (name, args) in enumerate(events):
        if name.startswith("socket."):
            # The event loop wakes itself through a pair of sockets, made once at startup.
            address = args[1] if name in ("socket.bind", "socket.connect") else ["127.0.0.1"]
            loop_pair = name in ("socket.__new__", "socket.bind", "socket.connect")
            if number >= calls_from or not loop_pair or address[0] != "127.0.0.1":
                found.append(name)
        elif name.startswith(("urllib.", "http.", "ftplib.", "smtplib.", "winreg.", *SHELL)):
            found.append(name)
        elif name.startswith(CHANGES):
            found.append(f"{name} {args}")
        elif name == "ctypes.dlopen" and args[0] not in REVIEWED_LIBRARIES:
            found.append(f"{name} {args[0]}")
        elif name == "os.chmod" and not own_chmod(args, db):
            found.append(f"{name} {args[0]}")
        elif name == "open":
            path, _, flags = args
            if isinstance(path, int) or path == os.devnull:
                continue
            # zoneinfo imports sysconfig, and on darwin _init_posix calls
            # _osx_support._get_system_version, which opens this plist to read the OS version.
            if sys.platform == "darwin" and path == MACOS_VERSION and not (flags or 0) & WRITE:
                continue
            if (flags or 0) & WRITE or not real(path).startswith(readable):
                found.append(f"open {path}")
        elif name == "sqlite3.connect" and real(args[0]) != real(db):
            found.append(f"{name} {args[0]}")
        elif name == "os.mkdir" and real(args[0]) != real(db.parent):
            found.append(f"{name} {args[0]}")
        elif name == "subprocess.Popen":
            command = args[1] if isinstance(args[1], str) else " ".join(args[1])
            if command != GIT:
                found.append(command)
    return found


@pytest.fixture
def audit(git_repo, tmp_path):
    """Record the server through one full tool cycle, from before the SDK is imported."""

    def call(outside="-"):
        log, db = tmp_path / "events.jsonl", tmp_path / "store" / "memory.db"
        recorder = tmp_path / "recorder.py"
        recorder.write_text(RECORDER, encoding="utf-8")
        before = set(tmp_path.rglob("*")) | {log}
        server = subprocess.Popen(
            [sys.executable, "-B", str(recorder), str(log), str(outside)],
            cwd=git_repo, env={**os.environ, "AGENT_MEMORY_DB": str(db)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        watchdog = threading.Timer(40, server.kill)
        watchdog.start()

        def ask(number, method, params):
            message = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
            server.stdin.write(json.dumps(message).encode() + b"\n")
            server.stdin.flush()
            reply = json.loads(server.stdout.readline())["result"]
            assert not reply.get("isError"), reply

        try:
            client = {"name": "audit", "version": "0"}
            ask(1, "initialize",
                {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client})
            server.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            ask(2, "tools/list", {})
            calls_from = len(log.read_text(encoding="utf-8").splitlines()) - 1
            note = {"key": "proj/mod/topic", "kind": "fact", "title": "t", "body": "b"}
            cycle = (("remember", note), ("recall", {}), ("recall", {"id": 1}),
                     ("forget", {"id": 1, "reason": "r"}))
            for number, (tool, arguments) in enumerate(cycle, 3):
                ask(number, "tools/call", {"name": tool, "arguments": arguments})
            _, errors = server.communicate(timeout=20)
            assert (server.returncode, errors) == (0, b"")
        finally:
            watchdog.cancel()
            server.kill()
        (_, roots), *events = map(json.loads, log.read_text(encoding="utf-8").splitlines())
        return events, calls_from, roots, db, set(tmp_path.rglob("*")) - before

    return call


def test_server_audit(audit):
    events, calls_from, roots, db, new_files = audit()
    names = [name for name, _ in events]
    assert calls_from > 100  # the hook was recording while the SDK loaded
    assert violations(events, calls_from, roots, db) == []
    assert names.count("socket.__new__") == 2
    assert names.count("subprocess.Popen") == names.count("sqlite3.connect") == TOOL_CALLS
    allowed = {db.parent, *(db.with_name(db.name + end) for end in ("", "-wal", "-shm"))}
    assert db in new_files and new_files <= allowed


def test_server_audit_positive_control(audit, tmp_path):
    outside = tmp_path / "should-not-open.txt"
    outside.write_text("private", encoding="utf-8")
    events, calls_from, roots, db, new_files = audit(outside)
    message = "checker did not detect a deliberate violation"
    assert violations(events, calls_from, roots, db) == [
        f"open {outside}",
        f"open {outside}.new",
        f"os.chmod {outside}",
        "socket.__new__",
        "socket.getaddrinfo",
        "git --version",
        "ctypes.dlopen version",
    ], message
    assert Path(f"{outside}.new") in new_files, message
