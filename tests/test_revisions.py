"""Reading one revision of a note: the key and the row id together."""

import subprocess

import pytest

from agent_memory import store
from agent_memory.core import forget, recall, remember

KEY = "sample-data-shop/ingest/dedup"
NOT_HELD = "is not held at"
UNKNOWN_NOTE = "No note has key"


@pytest.fixture
def save(git_repo):
    """Save a note in git_repo's project. Returns its id."""

    def call(key=KEY, title="A title", body="A body.", **more):
        args = {"cwd": git_repo, "kind": "decision", **more}
        return remember(key=key, title=title, body=body, **args)["id"]

    return call


def test_every_revision_resolves(save, git_repo):
    ids = [save(title=f"Version {n}", body=f"Body {n}.") for n in (1, 2, 3)]
    entries = [recall(git_repo, id=entry_id, key=KEY) for entry_id in ids]
    assert [(entry["id"], entry["body"], entry["status"]) for entry in entries] == [
        (ids[0], "Body 1.", "superseded"),
        (ids[1], "Body 2.", "superseded"),
        (ids[2], "Body 3.", "active"),
    ]


def test_revision_not_held(save, git_repo):
    never_minted = save() + 98
    with pytest.raises(store.StoreError) as error:
        recall(git_repo, id=never_minted, key=KEY)
    assert str(error.value) == f"Revision {never_minted} {NOT_HELD} {KEY}."
    assert UNKNOWN_NOTE not in str(error.value)


def test_retired_resolves_known_divergence_from_3_4(save, git_repo):
    """Not conformance. This records a known divergence from section 3.4 of the protocol: forget
    keeps the history here, so a retired note still resolves by row id."""
    entry_id = save()
    forget(git_repo, entry_id, "no longer applies")
    entry = recall(git_repo, id=entry_id, key=KEY)
    assert (entry["id"], entry["body"], entry["status"]) == (entry_id, "A body.", "retired")


def test_other_project_is_unknown_note(save, tmp_path):
    other_repo = tmp_path / "other"
    subprocess.run(["git", "init", str(other_repo)], check=True, capture_output=True)
    mine = save()
    with pytest.raises(store.StoreError) as error:
        recall(other_repo, id=mine, key=KEY)
    assert str(error.value) == f"{UNKNOWN_NOTE} {KEY} in this project or the global notes."
    assert NOT_HELD not in str(error.value)
