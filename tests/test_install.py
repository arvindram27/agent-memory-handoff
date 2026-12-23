"""The installer, always against a fake home with a fake claude on PATH."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_memory import __version__, install
from agent_memory.cli import main

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

PROGRAM = shutil.which("agent-memory")
ROOT = Path(__file__).resolve().parent.parent
PIN = f"agent-memory-handoff=={__version__}"
ENTRY = f"uvx --from {PIN} agent-memory serve"
OLD = "agent-memory-handoff==0.1.0"  # the release before this one

FAKE_CLAUDE = """
import json, os, sys
from pathlib import Path
path = Path(os.environ["HOME"], ".claude.json")
doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
servers, args = doc.setdefault("mcpServers", {}), sys.argv[1:]
assert args[0] == "mcp" and args[2:5] == ["--scope", "user", "agent-memory"], args
if args[1] == "add":
    assert "agent-memory" not in servers and args[5] == "--", args
    servers["agent-memory"] = {"type": "stdio", "command": args[6], "args": args[7:], "env": {}}
else:
    assert args[1] == "remove", args
    del servers["agent-memory"]
doc["calls"] = doc.get("calls", 0) + 1
path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
"""

CODEX = """\
# my own notes
model = "x" # keep this

[mcp_servers.other]
command = "node"
env = { KEY = "secret-value" }
"""
OPENCODE = """\
{
  "mcp": {
    "other": { "type": "local", "command": ["node"], "environment": { "KEY": "secret-value" } }
  },
  "provider": {}
}""".replace("\n", "\r\n")
CLAUDE = json.dumps({"projects": {"x": 1}, "mcpServers": {"other": {"command": "node"}}})


@pytest.fixture
def fake(tmp_path, monkeypatch, capsys):
    home, programs = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    programs.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    script = programs / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    for name in ("claude", "uvx"):
        if os.name == "nt":
            text = f'@"{sys.executable}" -B "{script}" %*\n'
            (programs / f"{name}.cmd").write_text(text, encoding="utf-8")
        else:
            (programs / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{script}" "$@"\n')
            (programs / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(programs))
    # So that Python 3.10 runs these too. What it does without a TOML reader has its own checks.
    monkeypatch.setattr(install, "tomllib", tomllib)
    if tomllib.__name__ == "tomli":  # and the same for the command in its own process
        (programs / "tomllib.py").write_text("from tomli import *\n")
        monkeypatch.setenv("PYTHONPATH", str(programs))
    paths = SimpleNamespace(
        home=home, programs=programs, claude=home / ".claude.json",
        codex=home / ".codex" / "config.toml",
        opencode=home / ".config" / "opencode" / "opencode.jsonc",
    )

    def fill(claude=CLAUDE, codex=CODEX, opencode=OPENCODE):
        for path, text in ((paths.claude, claude), (paths.codex, codex), (paths.opencode, opencode)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))

    def run(*args):
        code = main(args or ["install"])
        return code, capsys.readouterr().out

    def files():
        return {p.relative_to(home).as_posix(): p.read_bytes() for p in home.rglob("*") if p.is_file()}

    paths.fill, paths.run, paths.files = fill, run, files
    return paths


def commands(fake, opencode):
    claude = json.loads(fake.claude.read_bytes())["mcpServers"]["agent-memory"]
    codex = tomllib.loads(fake.codex.read_text(encoding="utf-8"))["mcp_servers"]["agent-memory"]
    entry = json.loads(opencode.read_bytes())["mcp"]["agent-memory"]
    assert (codex["startup_timeout_sec"], entry["type"], entry["timeout"]) == (20, "local", 20000)
    return [
        " ".join([claude["command"], *claude["args"]]),
        " ".join([codex["command"], *codex["args"]]),
        " ".join(entry["command"]),
    ]


def test_one_version_everywhere():
    """A release that misses a pin would install the version before it."""
    for name in ("README.md", "llms-install.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert set(re.findall(r"agent-memory-handoff==([\w.]+)", text)) == {__version__}, name
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'\nversion = "{__version__}"\n' in project


def test_install_cold(fake, monkeypatch):
    code, out = fake.run()
    assert code == 0 and out.count("installed in") == 3
    assert commands(fake, fake.opencode.with_suffix(".json")) == [ENTRY] * 3
    # Python 3.10 has no tomllib, and a new file does not need it.
    written = fake.codex.read_bytes()
    fake.codex.unlink()
    monkeypatch.setattr(install, "tomllib", None)
    assert fake.run()[0] == 0 and fake.codex.read_bytes() == written


def test_install_twice(fake):
    fake.fill()
    assert fake.run()[0] == 0
    before = fake.files()
    code, out = fake.run()
    assert code == 0 and out.count("already installed") == 3
    assert fake.files() == before


def test_refuse_unparsable(fake, monkeypatch):
    inline = 'mcp_servers = { other = { command = "node" } }\n'  # parses, but cannot be added to
    nested = '{"mcp": {"servers": {"other": {"type": "local", "command": ["node"]}}}}'
    for claude, codex, opencode in (
        ("{", CODEX + "[broken", '{"mcp": {}, // a comment\n}'),
        ('{"a": 1, "a": 2}', inline, nested),
        ("[]", "\ufeff" + CODEX, '{"mcp": []}'),
    ):
        fake.fill(claude, codex, opencode)
        before = fake.files()
        code, out = fake.run()
        assert (code, out.count("refused, nothing changed")) == (2, 3), out
        assert all(str(path) in out for path in (fake.claude, fake.codex, fake.opencode))
        assert fake.files() == before
    # Two OpenCode files at once: which one wins is not ours to guess.
    fake.fill()
    fake.opencode.with_suffix(".json").write_text("{}", encoding="utf-8")
    code, out = fake.run()
    assert code == 2 and "both exist" in out and out.count("installed in") == 2
    assert fake.opencode.read_bytes() == OPENCODE.encode()
    # Python 3.10 cannot read an existing Codex config, so it is left alone.
    fake.fill()
    monkeypatch.setattr(install, "tomllib", None)
    code, out = fake.run()
    assert code == 2 and "needs Python 3.11" in out and f"codex mcp add agent-memory -- {ENTRY}" in out
    assert fake.codex.read_bytes() == CODEX.encode()


def test_refuse_foreign_entry(fake):
    theirs = ["uvx", "--from", PIN, "agent-memory", "serve", "--theirs"]
    claude = {"mcpServers": {"agent-memory": {"command": "npx", "args": ["their-memory"]}}}
    codex = '[mcp_servers.agent-memory]\ncommand = "their-server"\nenv = { KEY = "secret-value" }\n'
    fake.fill(
        json.dumps(claude), codex, json.dumps({"mcp": {"agent-memory": {"command": theirs}}})
    )
    before = fake.files()
    code, out = fake.run()
    assert (code, out.count("refused, nothing changed")) == (2, 3)
    assert "npx their-memory" in out and "their-server" in out and "serve --theirs" in out
    assert "secret-value" not in out
    assert fake.files() == before


def test_update_ours(fake):
    fake.fill()
    fake.run()
    new = fake.codex.read_bytes(), fake.opencode.read_bytes()
    for path in (fake.claude, fake.codex, fake.opencode):
        path.write_bytes(path.read_bytes().replace(PIN.encode(), OLD.encode()))
    code, out = fake.run()
    assert code == 0 and out.count("updated in") == 3
    # Only the version moved: comments, order and line endings are as they were.
    assert (fake.codex.read_bytes(), fake.opencode.read_bytes()) == new
    assert new[0].startswith(CODEX.encode()) and b"\n" not in new[1].replace(b"\r\n", b"")
    assert commands(fake, fake.opencode) == [ENTRY] * 3
    claude = json.loads(fake.claude.read_bytes())
    assert claude["projects"] == {"x": 1} and claude["mcpServers"]["other"] == {"command": "node"}
    # Claude entries are replaced whole, so one with settings of its own is refused.
    claude["mcpServers"]["agent-memory"] = {
        "command": "uvx", "args": ["--from", OLD, "agent-memory", "serve"], "env": {"A": "b"},
    }
    fake.claude.write_text(json.dumps(claude), encoding="utf-8")
    before = fake.files()
    code, out = fake.run()
    assert code == 2 and "settings of its own (env)" in out
    assert fake.files() == before


def test_backup_written(fake):
    fake.fill()
    before = fake.files()
    code, out = fake.run()
    after = fake.files()
    for name, content in before.items():
        (backup,) = [n for n in after if re.fullmatch(re.escape(name) + r"\.agent-memory\.bak\.\w+", n)]
        assert after[backup] == content and after[name] != content
        assert str(fake.home / backup) in out
    assert code == 0


def test_dry_run(fake):
    def preview():
        # The real command, because only its raw output shows the line endings.
        result = subprocess.run([PROGRAM, "install", "--dry-run"], capture_output=True)
        assert (result.returncode, result.stderr) == (0, b"")
        parts = re.split(rb"^[^\r\n]*: dry run, would write to [^\r\n]*:\n", result.stdout, flags=re.M)
        assert parts[0] == b"" and all(part.endswith(b"\n") for part in parts[1:])
        return [part[:-1] for part in parts[1:]]  # print adds one newline to each

    # With no configs yet, the preview is the whole file.
    _, codex, opencode = preview()
    assert fake.files() == {}
    assert fake.run()[0] == 0
    assert fake.codex.read_bytes() == codex
    assert fake.opencode.with_suffix(".json").read_bytes() == opencode
    fake.opencode.with_suffix(".json").unlink()

    for newline in ("\r\n", "\n"):
        texts = [text.replace("\r\n", "\n").replace("\n", newline) for text in (CODEX, OPENCODE)]
        fake.fill(CLAUDE, *texts)
        before = fake.files()
        claude, codex, opencode = preview()
        assert fake.files() == before
        assert claude == f"  claude mcp add --scope user agent-memory -- {ENTRY}".encode()
        assert fake.run()[0] == 0
        # Byte for byte: taking the preview out of the written file leaves the original.
        ending = newline.encode()
        for shown, path, text in ((codex, fake.codex, texts[0]), (opencode, fake.opencode, texts[1])):
            written = path.read_bytes()
            assert shown.count(b"\n") == shown.count(ending) > 2
            assert written.count(ending + shown) == 1
            assert written.replace(ending + shown, b"") == text.encode()


def test_missing_cli_refuses(fake):
    fake.fill()
    before = fake.files()
    for program in fake.programs.glob("claude*"):
        program.unlink()
    code, out = fake.run()
    assert code == 2 and f"claude mcp add --scope user agent-memory -- {ENTRY}" in out
    # Only Claude Code is refused.
    assert fake.claude.read_bytes() == before[".claude.json"] and out.count("installed in") == 2
    for program in fake.programs.glob("uvx*"):
        program.unlink()
    before = fake.files()
    code, out = fake.run()
    assert code == 2 and "winget install --id=astral-sh.uv -e" in out
    assert fake.files() == before


def test_only_expected_files(fake, tmp_path):
    outside = {p for p in tmp_path.rglob("*") if fake.home not in p.parents}
    fake.run()
    assert set(fake.files()) == {
        ".claude.json", ".codex/config.toml", ".config/opencode/opencode.json",
    }
    assert {p for p in tmp_path.rglob("*") if fake.home not in p.parents} == outside


def test_doctor_output(fake):
    def clients():
        code, out = fake.run("doctor")
        assert "secret-value" not in out
        return code, out.splitlines()[-3:]

    fake.fill()
    before = fake.files()
    assert clients() == (0, [
        f"Claude Code: not present in {fake.claude}",
        f"Codex: not present in {fake.codex}",
        f"OpenCode: not present in {fake.opencode}",
    ])
    assert fake.files() == before
    fake.run()
    labels = list(install.CLIENTS)
    assert clients() == (0, [f"{label}: present: {ENTRY}" for label in labels])

    fake.fill(
        "{",
        '[mcp_servers.agent-memory]\ncommand = "their-server"\nenv = { KEY = "secret-value" }\n',
        json.dumps({"mcp": {"agent-memory": {"command": ENTRY.split(), "enabled": False}}}),
    )
    code, lines = clients()
    assert code == 1 and lines[0].startswith(f"Claude Code: problem: {fake.claude} does not parse")
    assert lines[1:] == [
        "Codex: present (not ours): their-server", f"OpenCode: present (disabled): {ENTRY}",
    ]
