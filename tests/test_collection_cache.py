"""The collection cache must never hide a collection.

`ChromaStore` resolved collection names from its in-memory cache, so a collection
it had not opened — one written by another process, or evicted once the cache is
bounded — disappeared from unfiltered search and `count()`. Names now come from
ChromaDB and an evicted collection is reopened on use, so bounding the cache
cannot change results.

(Chroma itself keeps a segment reader, about four descriptors, per collection a
process touches. Nothing here releases them — not `clear_system_cache()`, not
rebuilding the client — so a long-lived server still needs a restart to shrink
its descriptor count. That is why `serve` grew the SIGUSR1 dump instead.)
"""

from __future__ import annotations

import hashlib

from memorius.embeddings import EmbeddingProvider
from memorius.models import Memory
from memorius.vector_store import ChromaStore


class _FakeEmbeddings(EmbeddingProvider):
    """Deterministic, offline embeddings."""

    @property
    def dimension(self) -> int:
        return 32

    def embed(self, texts):
        return [
            [byte / 255 for byte in hashlib.sha256(text.encode()).digest()]
            for text in texts
        ]

    @classmethod
    def from_config(cls, config):
        return cls()


def _memory(content: str, vault: str = "main", shelf: str = "default") -> Memory:
    return Memory(
        id=f"mem-{hashlib.sha1(content.encode()).hexdigest()[:12]}",
        vault=vault,
        shelf=shelf,
        folder="default",
        note="default",
        content=content,
    )


def _store(tmp_path, cap: int) -> ChromaStore:
    store = ChromaStore(tmp_path / "chroma", _FakeEmbeddings(), config={})
    store.MAX_CACHED_COLLECTIONS = cap
    return store


def test_cache_stays_bounded_and_collections_persist(tmp_path):
    store = _store(tmp_path, cap=4)
    for index in range(10):
        store._collection(f"vault{index}", "default")

    assert len(store._collections) <= 4
    # Bounded cache, nothing lost on disk.
    assert len(store.get_collections()) == 10


def test_evicted_collection_is_still_searchable(tmp_path):
    store = _store(tmp_path, cap=1)
    memory = _memory("needle in the haystack")
    store.add(memory)

    store._collection("other", "default")  # evicts main/default
    assert store._collection_name("main", "default") not in store._collections

    hits = store.search("needle in the haystack", n_results=1)
    assert [hit.id for hit in hits] == [memory.id]


def test_unfiltered_search_spans_collections_beyond_the_cache(tmp_path):
    store = _store(tmp_path, cap=1)
    first = _memory("alpha strategy note", vault="alpha")
    second = _memory("beta strategy note", vault="beta")
    store.add(first)
    store.add(second)

    assert len(store._collections) <= 1
    found = {
        hit.id
        for hit in store.search("strategy note", n_results=10)
    }
    assert found == {first.id, second.id}


def test_count_includes_evicted_collections(tmp_path):
    store = _store(tmp_path, cap=1)
    store.add(_memory("one", vault="alpha"))
    store.add(_memory("two", vault="beta"))

    assert store.count() == 2
