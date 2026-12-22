import subprocess

import pytest


@pytest.fixture(autouse=True)
def memory_db(tmp_path, monkeypatch):
    """Point every test at its own temp database, never the real store."""
    path = tmp_path / "memory.db"
    monkeypatch.setenv("AGENT_MEMORY_DB", str(path))
    return path


@pytest.fixture
def git_repo(tmp_path):
    """A temp git repo with one commit, so tests can add worktrees to it."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("commit", "--allow-empty", "-m", "initial")
    return repo
