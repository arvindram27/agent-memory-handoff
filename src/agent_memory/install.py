"""Put the agent-memory entry into the three clients, or refuse. Section 15 of build-plan.md.

Everything is worked out in memory first. A file is written only when the new text reads back as
exactly the old settings plus our entry.
"""

import copy
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

from agent_memory import __version__

NAME = "agent-memory"
SPEC = f"agent-memory-handoff=={__version__}"
COMMAND = ["uvx", "--from", SPEC, "agent-memory", "serve"]
OURS = re.compile(r"uvx --from agent-memory-handoff==(\S+) agent-memory serve")
CLAUDE_ADD = ["claude", "mcp", "add", "--scope", "user", NAME, "--", *COMMAND]
CLAUDE_REMOVE = ["claude", "mcp", "remove", "--scope", "user", NAME]
CODEX_BLOCK = f"""\
[mcp_servers.{NAME}]
command = "uvx"
args = {json.dumps(COMMAND[1:])}
startup_timeout_sec = 20
"""
# OpenCode waits 5 seconds by default, and the first uvx run may need longer.
OPENCODE_ENTRY = {"type": "local", "command": COMMAND, "timeout": 20000}


class Refused(Exception):
    """Nothing was changed. The message says why and what to run by hand."""


class Failed(Exception):
    """A change went wrong part way. The message says where the backup is."""


class Plan(NamedTuple):
    path: Path
    status: str
    old: bytes | None = None
    new: bytes | None = None
    commands: tuple = ()
    shown: str = ""


def install(dry_run=False):
    """Handle each client on its own. Returns 0, 2 if any refused, 1 on an unexpected error."""
    if not shutil.which("uvx"):
        print("refused: uvx is not on PATH, and every client needs it to start the server.")
        print("Install uv, open a new terminal and run this again:")
        print("  winget install --id=astral-sh.uv -e")
        return 2
    codes = set()
    for label, plan in PLANS.items():
        try:
            print(f"{label}: {_apply(plan(), dry_run)}")
        except Refused as refusal:
            print(f"{label}: refused, nothing changed. {refusal}")
            codes.add(2)
        except (Failed, OSError, subprocess.SubprocessError) as error:
            print(f"{label}: failed. {error}")
            codes.add(1)
    return min(codes, default=0)


def client_status():
    """One line per client for doctor, and whether they could all be read. Never prints env."""
    lines, readable = [], True
    for label, (find, parse, section) in CLIENTS.items():
        try:
            path = find()
            entry = _servers(path, _load(path, parse)[2], section).get(NAME)
        except (Refused, OSError) as error:
            lines.append(f"{label}: problem: {error}")
            readable = False
            continue
        if entry is None:
            lines.append(f"{label}: not present in {path}")
            continue
        command = " ".join(_command(entry)) or "no command"
        note = "" if OURS.fullmatch(command) else " (not ours)"
        if isinstance(entry, dict) and entry.get("enabled") is False:
            note += " (disabled)"
        lines.append(f"{label}: present{note}: {command}")
    return lines, readable


def _apply(plan, dry_run):
    if plan.status == "already installed":
        return f"already installed in {plan.path}"
    if dry_run:
        return f"dry run, would write to {plan.path}:\n{plan.shown}"
    backup = None
    if plan.path.is_file():
        # The apps save to these files too, so do not write over something newer.
        if plan.new is not None and plan.path.read_bytes() != plan.old:
            raise Refused(f"{plan.path} changed while it was being read. Run this again.")
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
        backup = plan.path.with_name(f"{plan.path.name}.agent-memory.bak.{stamp}")
        shutil.copy2(plan.path, backup)
    if plan.new is not None:
        plan.path.parent.mkdir(parents=True, exist_ok=True)
        plan.path.write_bytes(plan.new)
    for command in plan.commands:
        _run_claude(command, backup)
    if plan.commands and _version(_claude_entry(), plan.path) != __version__:
        raise Failed(f"claude did not save the entry in {plan.path}. Backup: {backup}")
    return f"{plan.status} in {plan.path}" + (f"\n  backup: {backup}" if backup else "")


def _run_claude(command, backup):
    result = subprocess.run(
        [shutil.which("claude"), *command[1:]], stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    if result.returncode != 0:
        raise Failed(
            f"`{' '.join(command)}` said: {(result.stderr or result.stdout).strip()}\n"
            f"  backup: {backup}\n  to finish by hand: {' '.join(CLAUDE_ADD)}"
        )


def _plan_claude():
    if not shutil.which("claude"):
        raise Refused(
            "claude is not on PATH, and its config also holds session state, so it is never "
            f"edited by hand. Run this where claude works:\n  {' '.join(CLAUDE_ADD)}"
        )
    path, entry = _claude_path(), _claude_entry()
    commands = (CLAUDE_ADD,)
    if entry is not None:
        if _version(entry, path) == __version__:
            return Plan(path, "already installed")
        extra = {key for key, value in entry.items() if value} - {"type", "command", "args"}
        if extra:
            raise Refused(
                f"The entry in {path} has settings of its own ({', '.join(sorted(extra))}), and "
                f"updating it would drop them. Change its version to {__version__} yourself."
            )
        commands = (CLAUDE_REMOVE, CLAUDE_ADD)
    shown = "\n".join("  " + " ".join(command) for command in commands)
    return Plan(path, "updated" if entry else "installed", commands=commands, shown=shown)


def _plan_codex():
    def append(text, newline):
        gap = "" if not text else newline if text.endswith("\n") else newline * 2
        block = CODEX_BLOCK.replace("\n", newline)
        return text + gap + block, block

    entry = {"command": "uvx", "args": COMMAND[1:], "startup_timeout_sec": 20}
    return _plan_file("Codex", entry, append)


def _plan_opencode():
    def insert(text, newline):
        if not text:
            document = {"$schema": "https://opencode.ai/config.json", "mcp": {NAME: OPENCODE_ENTRY}}
            text = json.dumps(document, indent=2) + "\n"
            return text, text
        top = _skip_space(text, 0)
        members = {key: start for key, start in _members(text, top)}
        first = re.match(r"\{\s*?\n([ \t]+)", text[top:])
        unit = first[1] if first else "  "
        if "mcp" in members:
            return _insert(text, members["mcp"], NAME, OPENCODE_ENTRY, unit, 2, newline)
        return _insert(text, top, "mcp", {NAME: OPENCODE_ENTRY}, unit, 1, newline)

    return _plan_file("OpenCode", OPENCODE_ENTRY, insert)


def _plan_file(label, entry, insert):
    find, parse, section = CLIENTS[label]
    path = find()
    old, text, document = _load(path, parse)
    existing = _servers(path, document, section).get(NAME)
    wanted = copy.deepcopy(document)
    if existing is None:
        status = "installed"
        new, shown = insert(text, "\r\n" if "\r\n" in text else "\n")
        if old is None:  # nothing of anyone else's to protect
            return Plan(path, status, None, new.encode("utf-8"), shown=shown)
        wanted.setdefault(section, {})[NAME] = entry
    else:
        version = _version(existing, path)
        if version == __version__:
            return Plan(path, "already installed")
        status = "updated"
        before, after = f'"agent-memory-handoff=={version}"', f'"{SPEC}"'
        if text.count(before) != 1:
            raise Refused(f"{before} should appear once in {path}. Change it to {after} yourself.")
        new, shown = text.replace(before, after), f"  {before} becomes {after}"
        wanted[section][NAME] = {
            key: [SPEC if item == before[1:-1] else item for item in value]
            if isinstance(value, list) else value
            for key, value in existing.items()
        }
    try:
        safe = parse(new) == wanted
    except ValueError:
        safe = False
    if not safe:
        raise Refused(f"Our entry does not fit into {path} cleanly. {_by_hand(label)}")
    return Plan(path, status, old, new.encode("utf-8"), shown=shown)


def _load(path, parse):
    """The file's bytes, text and settings. A missing file has no settings."""
    if not path.is_file():
        return None, "", {}
    old = path.read_bytes()
    try:
        text = old.decode("utf-8")
        document = parse(text)
    except ValueError as error:
        raise Refused(f"{path} does not parse: {error}. Fix it, then run this again.") from None
    if not isinstance(document, dict):
        raise Refused(f"{path} does not hold a settings object.")
    return old, text, document


def _servers(path, document, section):
    servers = document.get(section, {})
    if not isinstance(servers, dict):
        raise Refused(f"{section} in {path} is not a list of servers.")
    # Newer OpenCode versions nest one level deeper. 1.18.10 does not read that layout.
    nested = servers.get("servers")
    if section == "mcp" and isinstance(nested, dict) and "type" not in nested:
        raise Refused(f"{path} uses the mcp.servers layout. {_by_hand('OpenCode')}")
    return servers


def _command(entry):
    if not isinstance(entry, dict):
        return []
    command, args = entry.get("command") or [], entry.get("args") or []
    return [str(item) for item in ([command, *args] if isinstance(command, str) else command)]


def _version(entry, path):
    command = " ".join(_command(entry))
    ours = OURS.fullmatch(command)
    if not ours:
        raise Refused(
            f"{path} already has an entry named {NAME} that is not ours. It runs: "
            f"{command or 'no command'}\n  Rename or remove it yourself, then run this again."
        )
    return ours[1]


def _by_hand(label):
    if label == "Codex":
        return f"Run this by hand:\n  codex mcp add {NAME} -- {' '.join(COMMAND)}"
    return f'Add this to its servers by hand:\n  "{NAME}": {json.dumps(OPENCODE_ENTRY)}'


def _claude_path():
    folder = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(folder) if folder else Path.home()) / ".claude.json"


def _claude_entry():
    path = _claude_path()
    return _servers(path, _load(path, _parse_json)[2], "mcpServers").get(NAME)


def _codex_path():
    folder = os.environ.get("CODEX_HOME")
    return (Path(folder) if folder else Path.home() / ".codex") / "config.toml"


def _opencode_path():
    base = os.environ.get("XDG_CONFIG_HOME")
    folder = (Path(base) if base else Path.home() / ".config") / "opencode"
    found = [path for path in (folder / "opencode.json", folder / "opencode.jsonc") if path.exists()]
    if len(found) == 2:
        raise Refused(f"{found[0]} and {found[1].name} both exist. {_by_hand('OpenCode')}")
    return found[0] if found else folder / "opencode.json"


def _parse_toml(text):
    if tomllib is None:
        raise Refused(f"Reading a Codex config needs Python 3.11 or newer. {_by_hand('Codex')}")
    return tomllib.loads(text)


def _parse_json(text):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a key appears twice in one object")
        return dict(pairs)

    try:
        return json.loads(text, object_pairs_hook=unique)
    except json.JSONDecodeError as error:
        raise ValueError(f"{error} (comments and trailing commas are not supported)") from None


def _skip_space(text, at):
    return re.compile(r"\s*").match(text, at).end()


def _members(text, at):
    """Each key of the JSON object that opens at text[at], with where its value starts."""
    decoder = json.JSONDecoder()
    at = _skip_space(text, at + 1)
    while text[at] != "}":
        key, at = decoder.raw_decode(text, at)
        start = _skip_space(text, _skip_space(text, at) + 1)
        yield key, start
        at = _skip_space(text, decoder.raw_decode(text, start)[1])
        if text[at] == ",":
            at = _skip_space(text, at + 1)


def _insert(text, at, key, value, unit, depth, newline):
    """Add one member at the top of the JSON object that opens at text[at]."""
    lines = f'"{key}": {json.dumps(value, indent=unit)}'.splitlines()
    shown = newline.join(unit * depth + line for line in lines)
    rest = text[at + 1 :]
    if text[_skip_space(text, at + 1)] == "}":
        rest = newline + unit * (depth - 1) + rest.lstrip()
    else:
        shown += ","
    return text[: at + 1] + newline + shown + rest, shown


# Where each client keeps its servers.
CLIENTS = {
    "Claude Code": (_claude_path, _parse_json, "mcpServers"),
    "Codex": (_codex_path, _parse_toml, "mcp_servers"),
    "OpenCode": (_opencode_path, _parse_json, "mcp"),
}
PLANS = {"Claude Code": _plan_claude, "Codex": _plan_codex, "OpenCode": _plan_opencode}
