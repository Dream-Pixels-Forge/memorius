"""Search must survive long sessions and see every persisted collection.

Two regressions: SQLiteStore called a cleanup method that did not exist on
every 100th statement, and ChromaStore treated a partially filled collection
cache as complete, hiding memories written by earlier (or other) processes.
"""

from __future__ import annotations

import hashlib

import pytest

from memorius.embeddings import EmbeddingFactory, EmbeddingProvider
from memorius.meta_store import SQLiteStore
from memorius.vault import VaultEngine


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


@pytest.fixture
def make_engine(tmp_path, monkeypatch):
    """Open engines on one shared storage path, like successive processes."""
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    engines = []

    def make(storage_type="chroma"):
        engine = VaultEngine(
            {"storage": {"path": str(tmp_path), "type": storage_type}}
        )
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.close()


def _contents(memories) -> set[str]:
    return {m.content for m in memories}


@pytest.mark.parametrize("storage_type", ["chroma", "sqlite-vec"])
def test_250_searches_in_one_session(make_engine, storage_type):
    engine = make_engine(storage_type)
    engine.store("alpha")
    for _ in range(250):
        assert _contents(engine.search("alpha")) == {"alpha"}


def _transaction(meta):
    with meta.transaction() as conn:
        conn.execute("SELECT 1")


@pytest.mark.parametrize(
    "operation",
    [
        lambda meta: meta.execute("SELECT 1"),
        lambda meta: meta.execute_many("DELETE FROM vaults WHERE name = ?", [("x",)]),
        lambda meta: meta.executescript("SELECT 1;"),
        lambda meta: meta.fetchone("SELECT 1"),
        lambda meta: meta.fetchall("SELECT 1"),
        _transaction,
    ],
    ids=["execute", "execute_many", "executescript", "fetchone", "fetchall", "transaction"],
)
def test_meta_store_survives_250_operations(tmp_path, operation):
    meta = SQLiteStore(tmp_path)
    try:
        for _ in range(250):
            operation(meta)
    finally:
        meta.close_connection(meta._db_path)


@pytest.mark.parametrize("storage_type", ["chroma", "sqlite-vec"])
def test_store_after_restart_does_not_hide_existing_memories(make_engine, storage_type):
    first = make_engine(storage_type)
    first.store("alpha", shelf="a")
    first.store("beta", shelf="b")
    first.close()

    restarted = make_engine(storage_type)
    restarted.store("gamma", shelf="c")

    everything = {"alpha", "beta", "gamma"}
    # Scoped search first: it must not depend on an earlier full load.
    assert _contents(restarted.search("alpha", vault="main", shelf="a")) == {"alpha"}
    assert _contents(restarted.search("alpha", vault="main")) == everything
    assert _contents(restarted.search("alpha")) == everything
    assert restarted.status()["memories"] == 3


def test_unscoped_search_after_restart_and_store(make_engine):
    first = make_engine()
    first.store("alpha", shelf="a")
    first.close()

    restarted = make_engine()
    restarted.store("gamma", shelf="c")
    assert _contents(restarted.search("alpha")) == {"alpha", "gamma"}


def test_open_engine_sees_collections_created_by_another_engine(make_engine):
    reader = make_engine()
    reader.store("alpha", shelf="a")
    assert _contents(reader.search("alpha")) == {"alpha"}

    make_engine().store("beta", shelf="b")
    assert _contents(reader.search("alpha")) == {"alpha", "beta"}


def test_scoped_search_of_missing_shelf_creates_nothing(make_engine):
    engine = make_engine()
    engine.store("alpha", shelf="a")
    assert engine.search("alpha", vault="main", shelf="missing") == []
    assert {c["shelf"] for c in engine.vector.get_collections()} == {"a"}
