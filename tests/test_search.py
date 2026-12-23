"""Search over the FTS5 index: what matches, what does not, and in which order."""

import re
import sqlite3
from contextlib import closing

import pytest

from agent_memory import core, store
from agent_memory.core import forget, recall, remember


@pytest.fixture
def add(tmp_path):
    """Save a global note, so no git repo is needed. Returns its id."""

    def call(title, body="Nothing here.", key="proj/mod/topic", **more):
        args = {"kind": "fact", "scope": "global", **more}
        return remember(tmp_path, key, title=title, body=body, **args)["id"]

    return call


@pytest.fixture
def find(tmp_path):
    def call(query, **more):
        lines = recall(tmp_path, query=query, scope="global", **more)["lines"]
        return [int(line.split("  ")[0]) for line in lines]

    return call


def test_reviewer_queries(add, find):
    add("Capital expenses go to finance", key="p/a/capital")
    pooling = add("Use pooling", "A pool of ten connections.", key="p/a/pooling")
    postgres = add("Postgres for storage", key="p/a/storage")
    add("The is dark theme", key="p/a/theme")
    assert find("api") == []
    assert find("pool,") == [pooling]
    assert find("postgres") == [postgres]
    # No synonyms: the note says Postgres, not database.
    assert find("what database is used") == []


def test_whole_words_and_beginnings(add, find):
    note = add("PostgreSQL migration", "deduplication by userName", key="p/a/dedup-hash")
    for query in ("postgres", "POSTGRESQL", "migrating", "migrations", "dedup", "user"):
        assert find(query) == [note], query
    # The middle or the end of a word no longer matches. README says so.
    for query in ("gres", "ration", "duplication", "name"):
        assert find(query) == [], query
    # Two letters match a whole word only.
    assert find("po") == []


def test_exact_word_beats_beginning(add, find):
    exact = add("Pool size", key="p/a/one")
    longer = add("Poolside chairs", key="p/a/two")
    assert find("pool") == [exact, longer]


def test_punctuated_words(add, find):
    """The parts count on their own, or a stray "un" would hide the note."""
    apart = add("README edits are not committed yet", key="p/a/one")
    assert find("un-committed") == [apart]
    assert find("are there changes left un-committed?") == [apart]
    # The parts side by side, in that order, are still the better match.
    together = add("Three files un-committed", key="p/a/two")
    add("Committed to the UN", key="p/a/three")
    for n in range(6):
        add(f"Filler {n}", key=f"p/filler/n{n}")
    assert find("un-committed")[0] == together
    assert len(find("un-committed")) == 3


def test_junk_word(add, find):
    note = add("README edits are not committed yet")
    for query in ("committed qqxz", "qqxz committed", "qqxz-committed", "qqxz/zzyx committed"):
        assert find(query) == [note], query
    assert find("qqxz") == []


def test_module_name(add, find):
    """A module's notes are found by query if they name it, and by key_prefix in any case."""
    in_title = add("Billing rounds half up", key="proj/billing/rounding")
    in_body = add("Retries stop at five", "The billing API blocks us after six.",
                  key="proj/billing/retries")
    in_key = add("Totals are stored in cents", key="proj/billing/totals")
    add("Something else", key="proj/search/other")
    assert find("billing") == [in_title, in_body]
    assert sorted(find(None, key_prefix="proj/billing")) == [in_title, in_body, in_key]
    # The two combine: the prefix picks the module, the query searches inside it.
    assert find("cents", key_prefix="proj/billing") == [in_key]
    assert find("cents", key_prefix="proj/search") == []


def test_full_key_by_prefix(add, find):
    note = add("One", key="agent-memory/store/schema-2-migration")
    add("Two", key="agent-memory/store/schema-2")
    assert find(None, key_prefix="agent-memory/store/schema-2-migration") == [note]


def test_no_match_on_key_alone(add, find):
    key = "agent-memory/zebra/walrus-giraffe.v2_final"
    add("One", key=key)
    words = re.split(r"[^a-z0-9]", key)
    for query in (key, *key.split("/"), *words, "agents", "zeb", " ".join(words)):
        assert find(query) == [], query
    # So a project name cannot match every note in the project.
    said = add("Two agents were cut off", key="agent-memory/log/run")
    assert find("agents") == find("sub-agents") == [said]

    with closing(store.connect()) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(entries_fts)")]
    assert columns == ["title", "body"]


def test_stopwords(add, find):
    add("What is the plan for this and that", key="p/a/one")
    for query in ("what is the", "How do we use it?", "THE", "a", "x"):
        assert find(query) == [], query
    # A blank query is no query.
    assert len(find("  ")) == 1


def test_negations_are_kept(add, find):
    """Dropping them would turn a question into its opposite."""
    kept = ("no", "not", "never", "none", "without")
    assert core.STOPWORDS.isdisjoint(kept) and core.NEGATIONS == set(kept)
    chosen = add("Database we chose is Postgres", key="p/a/chosen")
    rejected = add("Database we did not choose is MySQL", key="p/a/rejected")
    for n in range(4):
        # "not" must not find the beginning of these.
        add(f"Filler {n}", "Notes about nothing.", key=f"p/filler/n{n}")
    assert find("not") == [rejected]
    assert find("which database did we not choose") == [rejected, chosen]
    for word in kept:
        note = add(f"Zebra {word} stripes", key=f"p/words/{word}")
        assert note in find(word), word


def test_best_score_first(add, find):
    """bm25 is negative and the most negative is the best, so the sort must be ascending."""
    weak = add("One", "A long body that mentions the zebra once, among many other words.",
               key="p/a/one")
    strong = add("Zebra", "zebra zebra", key="p/a/zebra")
    middle = add("Two", "zebra", key="p/a/two")
    for n in range(8):
        add(f"Filler {n}", key=f"p/filler/n{n}")
    # Neither the order of saving nor its reverse, so a tie or a lost sort cannot pass.
    assert find("zebra") == [strong, middle, weak]
    # The cap must drop the worst match, not the best.
    assert find("zebra", limit=1) == [strong]

    with closing(store.connect()) as conn:
        scores = dict(conn.execute(
            "SELECT rowid, bm25(entries_fts, 3.0, 1.0) FROM entries_fts"
            " WHERE entries_fts MATCH 'zebra'"
        ))
    assert scores[strong] < scores[middle] < scores[weak] < 0


def test_unicode(add, find):
    tamil = add("தமிழ் notes", key="p/a/tamil")
    cafe = add("Cafe\u0301 orders", key="p/a/cafe")
    assert find("தமிழ்") == [tamil]
    # Part of the word up to a vowel sign is a beginning. Its middle is not.
    assert find("மிழ்") == []
    assert find("café") == find("cafe") == find("CAFE\u0301") == [cafe]


def test_query_syntax_is_text(add, find):
    # In the body, so that title:zebra finds it only if the title: part is not a column filter.
    note = add("One", "zebra", key="p/a/one")
    for query in ('zebra"', '"zebra', "zebra*", "(zebra", "^zebra", "-zebra", "zebra\0", "zebra \ud800",
                  "zebra 🎉🎉", "zebra AND", "NOT zebra", "title:zebra"):
        assert find(query) == [note], query
    for query in ("***", '"', '""', "🎉🎉", "\0", "NEAR(a b)", "'; DROP TABLE entries"):
        assert find(query) == [], query
    assert find("zebra " + " ".join(f"word{n}" for n in range(3000))) == [note]


def test_index_follows_the_notes(add, find, tmp_path):
    old = add("Walrus")
    new = add("Zebra")
    # A replaced note stays in the index, but recall never lists it.
    assert (find("walrus"), find("zebra")) == ([], [new])
    forget(tmp_path, new, scope="global")
    assert find("zebra") == [] and find("zebra", include_retired=True) == [new]

    # Nothing in the package edits the text of a note, but the index would follow if it did.
    with closing(store.connect()) as conn:
        conn.execute("UPDATE entries SET title = 'Giraffe' WHERE id = ?", (new,))
        conn.commit()
        match = "SELECT rowid FROM entries_fts WHERE entries_fts MATCH ?"
        assert conn.execute(match, ("zebra",)).fetchall() == []
        assert conn.execute(match, ("giraffe",)).fetchall() == [(new,)]
        assert conn.execute(match, ("walrus",)).fetchall() == [(old,)]
        conn.execute("INSERT INTO entries_fts(entries_fts, rank) VALUES ('integrity-check', 1)")


def test_no_fts5(add, memory_db, monkeypatch):
    add("Zebra")
    before = memory_db.read_bytes()
    real_connect = sqlite3.connect

    class Without(sqlite3.Connection):
        def execute(self, sql, *args):
            if "fts5" in sql:
                raise sqlite3.OperationalError("no such function: fts5_source_id")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda path: real_connect(path, factory=Without))
    with pytest.raises(store.StoreError, match="without FTS5"):
        store.connect()
    assert memory_db.read_bytes() == before


# Real notes about this project, and questions an agent might ask, each with the note it wants.
NOTES = {
    "smoke/cross-app/check": ("Cross-app smoke", "shared-store-ok"),
    "store/schema-2-migration": (
        "Schema 2 relinks conflicting notes into one chain in id order",
        "0.1.1 keeps one active note per key, whatever the kind. The survivor of a version 1"
        " conflict may already supersede an older note of its own kind, so setting only its"
        " supersedes field would lose that history. The migration therefore links all active notes"
        " and their older versions in id order. 0.1.0 refuses a migrated store, so back up first.",
    ),
    "store/recall/dates": (
        "Dates come from created_at, never updated_at", "index age, index order and history."),
    "store/remember/origin": (
        "origin is the agent plus the entry date", "`codex 2026-12-22`, not `session 2026-12-20`."),
    "core/recall/global-share": (
        "recall without a scope returns project and global notes",
        "At most five of the fifteen lines are global, they are picked before project notes, and"
        " their keys show as global:key."),
    "core/recall/global-mark": (
        "The global: mark is display only", "remember and key_prefix refuse it and say what to pass."),
    "core/forget/arguments": (
        "forget also takes an optional agent and scope",
        "A fetch has one more field, retired_reason, null unless a reason was recorded."),
    "core/recall/trust": (
        "The index has a trust field too",
        "Titles, agent and commit are one line with single spaces and no control or invisible"
        " characters. agent and commit stop at 64 characters, a reason at 500."),
    "store/scope/git-calls": (
        "git runs once per tool call, not once per process", "The folder can change."),
    "install/opencode/config": (
        "OpenCode servers sit directly under mcp, in opencode.json or opencode.jsonc",
        "1.18.10 has no mcp.servers and no `mcp add --global`. The entry has a 20 second timeout."),
    "install/all/edits": (
        "The installer adds our lines to the text and never dumps the whole file",
        "It needs uvx, not pipx."),
    "install/llms/doctor": (
        "llms-install.md runs doctor through uvx", "because agent-memory alone is not on PATH."),
    "release/pypi/name": (
        "The distribution is agent-memory-handoff",
        "The name agent-memory-mcp was taken by an unrelated tool. Three candidates were checked"
        " and agent-memory-handoff was free on PyPI."),
    "install/opencode/pwd": (
        "OpenCode 1.18.10 trusts PWD over its real folder",
        "A script that changes folder and leaves the old PWD sends notes to the wrong project."
        " Pass --dir to opencode run, or clear PWD."),
    "server/desktop/no-project": (
        "The Codex and OpenCode desktop apps also start the server outside any project",
        "in ~/.codex and the home folder. It refuses there instead of guessing."),
    "tests/codex/home": (
        "Codex ignores USERPROFILE and follows CODEX_HOME",
        "A test that only fakes the home folder runs Codex on the real ~/.codex."),
    "install/codex/python310": (
        "On Python 3.10 the installer refuses an existing Codex config", "tomllib came in 3.11."),
    "release/readme/links": (
        "The README is the PyPI page",
        "It links to llms-install.md on GitHub, which has to exist before we publish."),
    "install/powershell/dashes": (
        "PowerShell loses a bare --",
        'so the README quotes it as "--", which works in all three apps.'),
    "release/deps/lockfile": (
        "uvx ignores uv.lock",
        "Clients get the dependencies of the day they install, and only mcp is pinned."),
    "store/concurrency/new-db": (
        "The lock on a new database shows up with SQLite 3.49.1 but not with 3.53.1",
        "so test_concurrent_writers fakes it as well as racing for real."),
    "server/sdk/forget-json": (
        "The SDK refuses a forget reason that is itself valid JSON", "with a clear error."),
    "safety/injection/case-8": (
        "Case 8 is an instruction written as a plain title",
        "It is shown with trust beside it. The tool labels notes; it can't make an agent ignore"
        " them."),
    "tests/run/command": (
        "The tests now need mcp", "Run them with uv run --offline --frozen --with pytest pytest."),
}
QUERIES = {
    "which python versions can the installer handle": "install/codex/python310",
    "how do I run the tests": "tests/run/command",
    "what is the package name on PyPI": "release/pypi/name",
    "why does opencode save to the wrong project": "install/opencode/pwd",
    "schema migration": "store/schema-2-migration",
    "migrating the store": "store/schema-2-migration",
    "what happens to history in a migration": "store/schema-2-migration",
    "database locked": "store/concurrency/new-db",
    "is the lock file used": "release/deps/lockfile",
    "dependency pins": "release/deps/lockfile",
    "concurrency": "store/concurrency/new-db",
    "powershell": "install/powershell/dashes",
    "codex home folder": "tests/codex/home",
    "PATH": "install/llms/doctor",
    "timeout": "install/opencode/config",
    "installing opencode": "install/opencode/config",
    "what date does a note show": "store/recall/dates",
    "prompt injection": "safety/injection/case-8",
    "json,": "server/sdk/forget-json",
    "how often does git run": "store/scope/git-calls",
    "retired reason": "core/forget/arguments",
    "global notes limit": "core/recall/global-share",
    "publish readme": "release/readme/links",
    "desktop apps": "server/desktop/no-project",
    "smoke": "smoke/cross-app/check",
}


def test_project_questions(add, find):
    """A floor, not a benchmark: the keyword search of 0.1.0 put 18 of the 25 first."""
    ids = {key: add(title, body, key=key) for key, (title, body) in NOTES.items()}
    found = {query: find(query) for query in QUERIES}
    missed = [query for query, key in QUERIES.items() if ids[key] not in found[query]]
    first = [query for query, key in QUERIES.items() if found[query][:1] == [ids[key]]]
    # Only the key of its note, safety/injection/case-8, says injection, and keys are not searched.
    assert missed == ["prompt injection"]
    assert len(first) >= 22, sorted(set(QUERIES) - set(first))
    assert sum(map(len, found.values())) <= 100
