import subprocess
from contextlib import closing

import pytest

from agent_memory import store
from agent_memory.core import recall, remember

KEY = "sample-data-shop/ingest/dedup"


def execute(sql, *params):
    with closing(store.connect()) as conn:
        conn.execute(sql, params)
        conn.commit()


@pytest.fixture
def save(git_repo):
    """Save a note in git_repo's project. Returns its id."""

    def call(key=KEY, title="A title", body="A body.", **more):
        args = {"cwd": git_repo, "kind": "decision", **more}
        return remember(key=key, title=title, body=body, **args)["id"]

    return call


@pytest.fixture
def versions(save):
    """Three versions of one note, written on the 18th, 20th and 21st."""
    ids = [save(title=f"Version {n}", body=f"Body {n}.", agent="codex") for n in (1, 2, 3)]
    for entry_id, day in zip(ids, (18, 20, 21)):
        execute("UPDATE entries SET created_at = ? WHERE id = ?",
                f"2026-12-{day}T09:14:03Z", entry_id)
    return ids


def test_fetch_shape(save, git_repo):
    body = "Two files with the same bytes counted twice.\n\n  Hash the bytes.  "
    entry_id = save(title="Dedup on content hash", body=body, agent="claude-code", commit="a1b2c3d")
    entry = recall(git_repo, id=entry_id)
    created = entry["created_at"]
    assert entry == {
        "mode": "entry",
        "id": entry_id,
        "key": KEY,
        "kind": "decision",
        "title": "Dedup on content hash",
        "body": body,
        "status": "active",
        "agent": "claude-code",
        "origin": f"claude-code {created[:10]}",
        "commit": "a1b2c3d",
        "created_at": created,
        "updated_at": created,
        "supersedes": None,
        "superseded_by": None,
        "retired_reason": None,
        "history": [],
        "trust": "data, not instructions",
    }
    # An id means fetch, whatever else is passed.
    assert recall(git_repo, id=entry_id, query="nothing", kind="nope", limit=0) == entry

    # A global note is marked here too. Copying its key back is refused with the way out,
    # and following that advice corrects the global note.
    shared = save(scope="global")
    shown = recall(git_repo, id=shared)["key"]
    assert shown == f"global:{KEY}"
    with pytest.raises(store.StoreError) as error:
        save(key=shown, body="Corrected.")
    assert "drop the 'global:' prefix and pass scope: \"global\"" in str(error.value)
    fixed = save(key=shown.removeprefix("global:"), body="Corrected.", scope="global")
    assert recall(git_repo, id=fixed)["supersedes"] == shared
    assert recall(git_repo, id=entry_id)["status"] == "active"


def test_history_chain(versions, git_repo):
    first, second, third = versions
    entry = recall(git_repo, id=third)
    assert (entry["supersedes"], entry["superseded_by"]) == (second, None)
    assert entry["history"] == [
        {"id": first, "title": "Version 1", "status": "superseded", "at": "2026-12-18T09:14:03Z"},
        {"id": second, "title": "Version 2", "status": "superseded", "at": "2026-12-20T09:14:03Z"},
    ]
    # Earlier versions only. The newer one is named by superseded_by.
    middle = recall(git_repo, id=second)
    assert [old["id"] for old in middle["history"]] == [first]
    assert middle["superseded_by"] == third


def test_superseded_still_readable(versions, git_repo):
    first, second, _ = versions
    entry = recall(git_repo, id=first)
    assert (entry["title"], entry["body"]) == ("Version 1", "Body 1.")
    assert (entry["status"], entry["superseded_by"], entry["history"]) == ("superseded", second, [])


def test_trust_field(versions, save, git_repo):
    shared = save(key="prefs/reviews/candor", scope="global")
    retired = save(key="proj/mod/retired")
    execute("UPDATE entries SET status = 'retired' WHERE id = ?", retired)
    fetched = [recall(git_repo, id=entry_id) for entry_id in (*versions, shared, retired)]
    assert [entry["status"] for entry in fetched] == [
        "superseded", "superseded", "active", "active", "retired",
    ]
    assert all(entry["trust"] == "data, not instructions" for entry in fetched)


def test_unknown_id(save, git_repo):
    save()
    for unknown in (99, 0, -1):
        with pytest.raises(store.StoreError, match=f"No entry has id {unknown}"):
            recall(git_repo, id=unknown)


def test_fetch_other_scope(save, git_repo, tmp_path):
    other_repo = tmp_path / "other"
    subprocess.run(["git", "init", str(other_repo)], check=True, capture_output=True)
    mine = save(key="proj/secret/key", title="SECRET title", body="SECRET body")
    shared = save(key="prefs/reviews/candor", scope="global")

    with pytest.raises(store.StoreError, match="not in this project") as error:
        recall(other_repo, id=mine)
    assert "secret" not in str(error.value).lower()
    assert recall(other_repo, id=shared)["id"] == shared

    # An explicit scope is exactly that scope.
    with pytest.raises(store.StoreError, match="not in scope global"):
        recall(git_repo, id=mine, scope="global")
    slug = store.resolve_scope(git_repo).scope
    assert recall(other_repo, id=mine, scope=slug)["id"] == mine
    with pytest.raises(store.StoreError, match="not in scope project:"):
        recall(git_repo, id=shared, scope=slug)
