"""Legacy-named Chroma collections migrate safely, resumably and non-destructively.

Legacy names were ``f"{vault}_{shelf}"`` lowercased with ``-`` mapped to
``_``, so one legacy collection can hold records from several vaults.
"""

from __future__ import annotations

import hashlib
import logging
import uuid

import chromadb
import pytest

from memorius import legacy_migration
from memorius.embeddings import EmbeddingFactory, EmbeddingProvider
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


class _Vault:
    def __init__(self, path):
        self.path = path
        self.engines = []

    def open(self):
        engine = VaultEngine({"storage": {"path": str(self.path), "type": "chroma"}})
        self.engines.append(engine)
        return engine

    def client(self):
        return chromadb.PersistentClient(path=str(self.path / "vectors"))

    def seed(self, name, records, tracked=True):
        """Write (content, vault, shelf) records as an old release would."""
        col = self.client().get_or_create_collection(
            name, metadata={"hnsw:space": "cosine"}
        )
        ids = [str(uuid.uuid4()) for _ in records]
        contents = [r[0] for r in records]
        col.add(
            ids=ids,
            documents=contents,
            embeddings=_FakeEmbeddings().embed(contents),
            metadatas=[
                {"vault": v, "shelf": s, "folder": "f", "note": "n", "k": "kept"}
                if v else {"k": "unplaceable"}
                for _, v, s in records
            ],
        )
        if tracked:
            engine = self.open()
            for mid, (content, v, s) in zip(ids, records):
                engine._meta.track_memory(mid, v or "main", s or "default", "f", "n", content)
        return ids

    def make_empty_target(self, vault, shelf):
        """Leave behind what the old failed migration did."""
        name = f"v{len(vault):03d}_{vault}_s{len(shelf):03d}_{shelf}"
        return self.client().create_collection(
            name,
            metadata={
                "hnsw:space": "cosine",
                "memorius_vault": vault,
                "memorius_shelf": shelf,
            },
        )


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    v = _Vault(tmp_path)
    yield v
    for engine in v.engines:
        engine.close()


def _contents(memories):
    return sorted(m.content for m in memories)


def test_migrates_keeps_original_and_hides_it(vault):
    ids = vault.seed("main_default", [("a", "main", "default"), ("b", "main", "default")])

    for _ in range(2):  # second open must be a no-op
        engine = vault.open()
        assert _contents(engine.search("a", vault="main", shelf="default")) == ["a", "b"]
        assert _contents(engine.search("a", vault="main")) == ["a", "b"]
        assert _contents(engine.search("a")) == ["a", "b"]
        assert engine.status()["memories"] == 2
        assert sum(c["count"] for c in engine.vector.get_collections()) == 2
        assert engine.get_memory(ids[0]).metadata["k"] == "kept"
        assert vault.client().get_collection("main_default").count() == 2


def test_untracked_records_migrate_when_target_is_new(vault):
    """Releases before v0.2 had no memory_meta table."""
    vault.seed("main_default", [("a", "main", "default")], tracked=False)
    assert _contents(vault.open().search("a", vault="main")) == ["a"]


def test_mixed_collection_is_split_by_record(vault):
    vault.seed("my_vault_x", [("a", "My-Vault", "x"), ("b", "my_vault", "x")])
    engine = vault.open()
    assert _contents(engine.search("a", vault="My-Vault")) == ["a"]
    assert _contents(engine.search("a", vault="my_vault")) == ["b"]
    assert engine.status()["memories"] == 2


def test_vault_named_like_the_new_scheme_is_still_migrated(vault):
    vault.seed("v1_default", [("a", "v1", "default")])
    assert _contents(vault.open().search("a", vault="v1")) == ["a"]


def test_recovers_vault_left_with_empty_target(vault):
    vault.seed("main_default", [("a", "main", "default"), ("b", "main", "default")])
    vault.make_empty_target("main", "default")
    engine = vault.open()
    assert _contents(engine.search("a", vault="main")) == ["a", "b"]
    assert engine.status()["memories"] == 2


def test_recovery_keeps_newer_copy_and_skips_deleted(vault):
    newer, deleted, missing = vault.seed(
        "main_default",
        [(c, "main", "default") for c in ("old text", "deleted", "missing")],
    )
    target = vault.make_empty_target("main", "default")
    target.add(
        ids=[newer],
        documents=["new text"],
        embeddings=_FakeEmbeddings().embed(["new text"]),
        metadatas=[{"vault": "main", "shelf": "default"}],
    )
    vault.engines[-1]._meta.delete_memory(deleted)

    engine = vault.open()
    assert _contents(engine.search("x")) == ["missing", "new text"]
    assert engine.get_memory(missing).content == "missing"


def test_deleting_after_migration_stays_deleted(vault):
    (mid, _) = vault.seed(
        "main_default", [("a", "main", "default"), ("b", "main", "default")]
    )
    vault.open().delete(mid)
    assert _contents(vault.open().search("a")) == ["b"]


def _fail_on_second_batch(monkeypatch):
    real = legacy_migration._copy_batch
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(legacy_migration, "BATCH_SIZE", 2)
    monkeypatch.setattr(legacy_migration, "_copy_batch", flaky)


@pytest.mark.parametrize("tracked", [True, False])
def test_failure_warns_then_resumes(vault, monkeypatch, caplog, tracked):
    names = ["a", "b", "c", "d", "e"]
    vault.seed("main_default", [(n, "main", "default") for n in names], tracked=tracked)

    with monkeypatch.context() as patch:
        _fail_on_second_batch(patch)
        with caplog.at_level(logging.WARNING, logger="memorius"):
            broken = vault.open()
            # Still searchable from the original, and nothing appears twice.
            assert _contents(broken.search("a")) == names
        assert "main_default" in caplog.text and "disk full" in caplog.text

    engine = vault.open()
    assert _contents(engine.search("a", vault="main")) == names
    assert engine.status()["memories"] == 5


def test_delete_between_failure_and_resume_is_not_undone(vault, monkeypatch):
    names = ["a", "b", "c", "d", "e"]
    ids = vault.seed("main_default", [(n, "main", "default") for n in names])
    with monkeypatch.context() as patch:
        _fail_on_second_batch(patch)
        broken = vault.open()
        broken.search("a")
        broken.delete(ids[0])  # already copied
        broken.delete(ids[4])  # not copied yet

    assert _contents(vault.open().search("a")) == ["b", "c", "d"]


def test_incomplete_copy_is_not_marked_complete(vault, monkeypatch, caplog):
    vault.seed("main_default", [("a", "main", "default")])
    with monkeypatch.context() as patch:
        patch.setattr(legacy_migration, "_copy_batch", lambda *a, **k: None)
        with caplog.at_level(logging.WARNING, logger="memorius"):
            vault.open().search("a")
        assert "main_default" in caplog.text
    assert _contents(vault.open().search("a", vault="main")) == ["a"]


def test_unplaceable_records_stay_searchable(vault, caplog):
    vault.seed("odd_name", [("a", "main", "default"), ("lost", None, None)])
    with caplog.at_level(logging.WARNING, logger="memorius"):
        engine = vault.open()
        assert _contents(engine.search("a")) == ["a", "lost"]
    assert "odd_name" in caplog.text


def test_repair_and_doctor_ignore_originals(vault):
    from memorius.doctor import run_checks

    mid, _ = vault.seed(
        "main_default", [("a", "main", "default"), ("b", "main", "default")]
    )
    engine = vault.open()
    checks = {c["name"]: c for c in run_checks(engine)["checks"]}
    assert checks["vector_count_match"]["status"] == "ok"

    engine.delete(mid)  # now an orphan, but only in the original
    report = engine.repair()
    assert (report["orphans_found"], report["vector_count"]) == (0, 1)
    assert vault.client().get_collection("main_default").count() == 2

    # A vector that exists only in the original really is missing.
    survivor = engine.search("b")[0].id
    engine.vector.delete(survivor, "main", "default")
    assert engine.repair(reindex=True)["missing_reindexed"] == 1


def test_no_migration_files_without_legacy_collections(vault):
    vault.open().store("a")
    vault.open().search("a")
    assert not list((vault.path / "vectors").glob("legacy_migration*"))


def test_waits_for_lock_held_by_another_process(vault, monkeypatch, caplog):
    vault.seed("main_default", [("a", "main", "default")])
    monkeypatch.setattr(legacy_migration, "LOCK_TIMEOUT_SECONDS", 0.1)
    with legacy_migration._migration_lock(vault.path / "vectors"):
        with caplog.at_level(logging.WARNING, logger="memorius"):
            assert _contents(vault.open().search("a")) == ["a"]
        assert "lock" in caplog.text
        assert vault.client().list_collections()[0].name == "main_default"
    assert _contents(vault.open().search("a", vault="main")) == ["a"]
