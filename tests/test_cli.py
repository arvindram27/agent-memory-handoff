import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing

from agent_memory.core import forget, remember

COMMAND = shutil.which("agent-memory")


def test_doctor_store(tmp_path, monkeypatch):
    db = tmp_path / "store" / "memory.db"
    monkeypatch.setenv("AGENT_MEMORY_DB", str(db))
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    clients = [
        f"Claude Code: not present in {tmp_path / '.claude.json'}",
        f"Codex: not present in {tmp_path / '.codex' / 'config.toml'}",
        f"OpenCode: not present in {tmp_path / '.config' / 'opencode' / 'opencode.json'}",
    ]
    before = set(os.listdir(tmp_path))

    def doctor():
        result = subprocess.run([COMMAND, "doctor"], capture_output=True, text=True)
        return result.returncode, result.stdout.splitlines(), result.stderr

    # Looking must not create anything.
    assert doctor() == (
        0,
        [f"database: {db}", "status: not created yet, the first call to a tool creates it"]
        + clients,
        "",
    )
    assert set(os.listdir(tmp_path)) == before

    for n in range(3):
        remember(tmp_path, f"prefs/mod/t{n}", "fact", "t", "b", scope="global")
    remember(tmp_path, "prefs/mod/t0", "fact", "t", "new", scope="global")
    forget(tmp_path, 2, scope="global")
    assert doctor() == (
        0,
        [f"database: {db}", "schema version: 3", "active: 2", "superseded: 1", "retired: 1"]
        + clients,
        "",
    )

    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE meta SET value = '4'")
        conn.commit()
    code, _, errors = doctor()
    assert code == 1 and errors.startswith("problem: The memory store has schema version 4")


def test_info_text():
    result = subprocess.run([COMMAND, "info"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "protocol version 0.6" in result.stdout


def test_info_json():
    result = subprocess.run([COMMAND, "info", "--json"], capture_output=True, text=True)
    assert result.returncode == 0
    assert json.loads(result.stdout)["protocol_version"] == "0.6"
