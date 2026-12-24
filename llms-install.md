# Install agent-memory

You are installing a local MCP server called agent-memory. It gives this machine a shared
memory store for coding agents. It is local, stdio only, and makes no network calls of its own.
`uvx` downloads the package and its dependencies from PyPI the first time.

1. Check that uvx exists: `uvx --version`. If it does not, install uv with
   `winget install --id=astral-sh.uv -e` on Windows, or the install script from astral.sh.
   Then open a new terminal.
2. Run `uvx --from agent-memory-handoff==0.2.0 agent-memory install`.
   Add `--dry-run` to see the changes without making them.
   **If a script starts OpenCode, read this.** OpenCode trusts the `PWD` environment variable over
   the folder it is really in. A script that changes folder and leaves the old `PWD` sends notes to
   the wrong project with no error. Pass `--dir <project folder>` to `opencode run`, or clear `PWD`
   before starting OpenCode.
3. Run `uvx --from agent-memory-handoff==0.2.0 agent-memory doctor` and check that each client you use
   shows the entry as present.
4. Tell the user to quit and reopen the clients, because they read their config at startup.
5. Report the doctor output to the user.

Do not edit any client config by hand. The installer refuses rather than guesses, and a
refusal tells you what to run next. Exit code 0 is a clean install, 2 is a refusal and 1 is an
unexpected error.
