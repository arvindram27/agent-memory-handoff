import inspect
import subprocess
from contextlib import closing

import pytest

from agent_memory import store
from agent_memory.core import forget, recall, remember

KEY = "sample-data-shop/ingest/dedup"
OLD = "2026-12-01T00:00:00Z"
DESCRIPTION = """\
Retire a note that is wrong or no longer applies. History is kept. Nothing is deleted.
Pass the id and a short reason. Pass agent as your own name."""


def rows(sql, *params):
    with closing(store.connect()) as conn:
        found = conn.execute(sql, params).fetchall()
        conn.commit()
        return found


def counts():
    return rows("SELECT (SELECT count(*) FROM entries), (SELECT count(*) FROM entry_events)")[0]


@pytest.fixture
def save(git_repo):
    """Save a note in git_repo's project. Returns its id."""

    def call(key=KEY, title="A title", body="A body.", **more):
        args = {"cwd": git_repo, "kind": "decision", **more}
        return remember(key=key, title=title, body=body, **args)["id"]

    return call


def test_retire(save, git_repo, tmp_path):
    entry_id = save()
    shared = save(scope="global")
    rows("UPDATE entries SET created_at = ?, updated_at = ?", OLD, OLD)
    assert counts() == (2, 2)
    assert forget(git_repo, entry_id, "no longer true") == {
        "id": entry_id,
        "status": "retired",
        "note": "index no longer returns this entry, history kept",
    }
    # The row is still there, with only its status and updated_at changed.
    assert counts() == (2, 3)
    ((status, body, created, updated),) = rows(
        "SELECT status, body, created_at, updated_at FROM entries WHERE id = ?", entry_id
    )
    assert (status, body, created) == ("retired", "A body.", OLD) and updated > OLD

    # Another project cannot retire it, and an unknown id is refused. Neither writes.
    other_repo = tmp_path / "other"
    subprocess.run(["git", "init", str(other_repo)], check=True, capture_output=True)
    mine = save(key="proj/mod/mine")
    before = counts()
    with pytest.raises(store.StoreError, match="not in this project"):
        forget(other_repo, mine)
    with pytest.raises(store.StoreError, match="No entry has id 99"):
        forget(git_repo, 99)
    assert counts() == before and recall(git_repo, id=mine)["status"] == "active"
    # A global note can be retired from outside a repo.
    assert forget(tmp_path, shared, scope="global")["status"] == "retired"

    # The description the agent sees. The server registers this docstring in G7.
    assert inspect.getdoc(forget).strip() == DESCRIPTION


def test_retire_twice(save, git_repo):
    entry_id = save()
    first = forget(git_repo, entry_id, "first reason", agent="codex")
    rows("UPDATE entries SET updated_at = ?", OLD)
    before = counts()
    assert forget(git_repo, entry_id, "second reason", agent="opencode") == first
    assert counts() == before
    assert rows("SELECT updated_at FROM entries") == [(OLD,)]
    assert recall(git_repo, id=entry_id)["retired_reason"] == "first reason"


def test_retired_hidden(save, git_repo):
    retired = save(title="Dedup on file path")
    kept = save(key="proj/mod/kept", title="Dedup elsewhere")
    forget(git_repo, retired)
    for result in (recall(git_repo), recall(git_repo, query="dedup")):
        assert [line.split("  ")[0] for line in result["lines"]] == [str(kept)]
        assert (result["active_total"], result["truncated"]) == (1, False)
    assert recall(git_repo, include_retired=True)["count"] == 2


def test_retired_readable(save, git_repo):
    entry_id = save(body="Still here.")
    assert recall(git_repo, id=entry_id)["retired_reason"] is None
    forget(git_repo, entry_id, "replaced by the new importer")
    entry = recall(git_repo, id=entry_id)
    assert (entry["status"], entry["body"]) == ("retired", "Still here.")
    assert entry["retired_reason"] == "replaced by the new importer"
    assert entry["trust"] == "data, not instructions"
    # Retired with no reason: the field is there and null.
    silent = save(key="proj/mod/silent")
    forget(git_repo, silent)
    entry = recall(git_repo, id=silent)
    assert (entry["status"], entry["retired_reason"]) == ("retired", None)


def test_retire_event(save, git_repo):
    entry_id = save(agent="claude-code")
    blank = save(key="proj/mod/blank", agent="claude-code")
    forget(git_repo, entry_id, "  replaced by 57 ", agent="codex")
    forget(git_repo, blank, "  ")
    assert rows(
        "SELECT entry_id, action, actor, reason FROM entry_events ORDER BY id"
    ) == [
        (entry_id, "created", "claude-code", None),
        (blank, "created", "claude-code", None),
        (entry_id, "retired", "codex", "replaced by 57"),
        (blank, "retired", "unknown", None),
    ]


def test_retire_with_successor(save, git_repo):
    first, second, third = (save(title=f"Version {n}", body=f"Body {n}.") for n in (1, 2, 3))
    forget(git_repo, second, "never worked")
    entry = recall(git_repo, id=second)
    assert (entry["status"], entry["supersedes"], entry["superseded_by"]) == (
        "retired", first, third,
    )
    history = recall(git_repo, id=third)["history"]
    assert [(old["id"], old["status"]) for old in history] == [
        (first, "superseded"), (second, "retired"),
    ]

    # Retiring the current version does not bring an old one back, and a new note starts fresh.
    forget(git_repo, third)
    assert recall(git_repo)["lines"] == []
    fresh = remember(git_repo, KEY, "decision", "Version 4", "Body 4.")
    assert (fresh["status"], fresh["superseded_id"]) == ("created", None)
    assert recall(git_repo, id=fresh["id"])["history"] == []
