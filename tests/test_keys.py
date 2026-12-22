import pytest

from agent_memory.core import normalise_key
from agent_memory.store import StoreError

GOOD = {
    "sample-data-shop/ingest/dedup": "sample-data-shop/ingest/dedup",
    "  Prefs / Reviews /\t CANDOR ": "prefs/reviews/candor",
    "prefs/candor_v1.2": "prefs/candor_v1.2",
    "a/" + "b" * 118: "a/" + "b" * 118,
}
BAD = {
    "   ": "empty",
    "/ingest/dedup": "empty segment",
    "proj//dedup": "empty segment",
    "dedup": "two segments",
    "a/" + "b" * 119: "longer than 120",
    r"C:\proj\x": "Use project/module/topic",
}


def test_key_normalise():
    for raw, expected in GOOD.items():
        assert normalise_key(raw) == expected
    for raw, message in BAD.items():
        with pytest.raises(StoreError, match=message):
            normalise_key(raw)
