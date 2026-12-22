"""The protocol by hand, so that an SDK client cannot paper over a framing bug."""

import json
import shutil
import subprocess
import threading

from agent_memory import __version__

COMMAND = shutil.which("agent-memory")


def test_handshake_raw(git_repo):
    # No subcommand: serve is the default.
    server = subprocess.Popen(
        [COMMAND], cwd=git_repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    watchdog = threading.Timer(30, server.kill)
    watchdog.start()

    def send(message):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        server.stdin.flush()

    def ask(number, method, params):
        send({"id": number, "method": method, "params": params})
        reply = json.loads(server.stdout.readline())
        assert (reply["jsonrpc"], reply["id"]) == ("2.0", number)
        return reply

    try:
        reply = ask(1, "initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "by-hand", "version": "0"},
        })["result"]
        assert reply["protocolVersion"] == "2025-06-18"
        assert reply["serverInfo"]["name"] == "agent-memory"
        assert reply["serverInfo"]["version"] == __version__
        send({"method": "notifications/initialized"})
        tools = ask(2, "tools/list", {})["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["remember", "recall", "forget"]
        reply = ask(3, "tools/call", {"name": "recall", "arguments": {}})["result"]
        assert json.loads(reply["content"][0]["text"])["lines"] == []
        assert "error" in ask(4, "no/such/method", {})
        # Closing stdin stops the server, with nothing left over on either stream.
        rest, errors = server.communicate(timeout=20)
        assert (rest, errors, server.returncode) == (b"", b"", 0)
    finally:
        watchdog.cancel()
        server.kill()
