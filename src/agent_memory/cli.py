"""The agent-memory command."""

import argparse
import json
import sys
from contextlib import closing

from agent_memory import __version__, install, store

# What this tool supports of the Open Memory Protocol. It is the same with or without a store.
CAPABILITIES = {
    "protocol_version": "0.6",
    "runtime": {
        "calls": {
            "remember": True,
            "recall": True,
            "lookup": True,
            "forget": True,
            "observe": False,
            "decorate": False,
        },
        "lookup": {"past_revisions": "all"},
    },
}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-memory")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="run the MCP server over stdio (the default)")
    commands.add_parser("doctor", help="show the store and each client's entry")
    installer = commands.add_parser("install", help="add the server to the three clients")
    installer.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    info = commands.add_parser("info", help="show the Open Memory Protocol capabilities")
    info.add_argument("--json", action="store_true", help="print them as JSON")
    args = parser.parse_args(argv)
    if args.command in ("doctor", "install"):
        # A path the console cannot show must not stop either of them, and a preview keeps the
        # line endings of the file it is for.
        sys.stdout.reconfigure(errors="backslashreplace", newline="")
    if args.command == "install":
        return install.install(args.dry_run)
    if args.command == "doctor":
        return doctor()
    if args.command == "info":
        print(json.dumps(CAPABILITIES, indent=2) if args.json else _capabilities_text())
        return 0
    from agent_memory.server import build_server  # slow to import, and doctor does not need it

    build_server().run()


def _capabilities_text():
    runtime = CAPABILITIES["runtime"]
    calls = runtime["calls"]
    return "\n".join(
        [
            f"protocol version {CAPABILITIES['protocol_version']}",
            f"calls supported: {', '.join(name for name in calls if calls[name])}",
            f"calls not supported: {', '.join(name for name in calls if not calls[name])}",
            f"lookup.past_revisions: {runtime['lookup']['past_revisions']}",
            "This is a declaration, not a conformance claim.",
        ]
    )


def doctor():
    store_code = _show_store()
    lines, readable = install.client_status()
    print("\n".join(lines))
    return store_code or (0 if readable else 1)


def _show_store():
    path = store.db_path()
    print(f"database: {path}")
    if not path.is_file():
        print("status: not created yet, the first call to a tool creates it")
        return 0
    try:
        with closing(store.connect()) as conn:
            (version,) = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            counts = dict(conn.execute("SELECT status, count(*) FROM entries GROUP BY status"))
            exposed = store.open_to_others(path)
    except store.StoreError as error:
        print(f"problem: {error}", file=sys.stderr)
        return 1
    print(f"schema version: {version}")
    for status in ("active", "superseded", "retired"):
        print(f"{status}: {counts.get(status, 0)}")
    if exposed:
        names = ", ".join(file.name for file in exposed)
        print(f"warning: other accounts on this computer may be able to read the notes ({names})")
    return 0
