"""Backups must cover the episodic and semantic stores (schema v2)."""

from __future__ import annotations

import hashlib
import json

import pytest

from memorius.backup import export_json, export_markdown, import_json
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


@pytest.fixture(params=["chroma", "sqlite-vec"])
def make_engine(request, tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    engines = []

    def make(name):
        engine = VaultEngine(
            {"storage": {"path": str(tmp_path / name), "type": request.param}}
        )
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.close()


def _populate(engine):
    fact = engine.store("fact", metadata={"k": "v"})
    old = engine.store("old fact")
    mined, old_mined = engine.mine("mined\n\nold mined")
    engine._meta_semantic.archive_memories([old.id])
    engine._meta_episodic.archive_memories([old_mined.id])
    for meta, a, b in (
        (engine._meta_semantic, fact, old),
        (engine._meta_episodic, mined, old_mined),
    ):
        meta.init_graph()
        meta.link_memories(a.id, b.id, 0.7, "references")
    engine.write_diary(session_id="s1", title="diary")
    return fact, old, mined, old_mined


def _rows(meta):
    return {
        r["id"]: (r["content"], r["archived"], json.loads(r["metadata"]))
        for r in meta.fetchall("SELECT * FROM memory_meta")
    }


def _edges(meta):
    return {
        (e["source_id"], e["target_id"], e["weight"], e["relation"])
        for e in meta.export_graph_edges()
    }


def test_export_labels_store_and_archived(make_engine, tmp_path):
    engine = make_engine("src")
    fact, old, mined, old_mined = _populate(engine)
    data = json.loads(export_json(engine, tmp_path / "b.json").read_text())

    assert data["schema_version"] == 2
    assert {m["id"]: (m["store"], m["archived"]) for m in data["memories"]} == {
        fact.id: ("semantic", 0),
        old.id: ("semantic", 1),
        mined.id: ("episodic", 0),
        old_mined.id: ("episodic", 1),
    }


def test_round_trip_restores_both_stores(make_engine, tmp_path):
    src = make_engine("src")
    fact, _, mined, _ = _populate(src)
    path = export_json(src, tmp_path / "b.json")

    dst = make_engine("dst")
    stats = import_json(dst, path)

    assert stats["memories_imported"] == 4
    for name in ("_meta_semantic", "_meta_episodic"):
        before, after = getattr(src, name), getattr(dst, name)
        assert _rows(after) == _rows(before)
        assert _edges(after) == _edges(before) != set()
        assert after.get_hierarchy("main") == before.get_hierarchy("main")
    assert dst._vector_semantic.count() == 2
    assert dst._vector_episodic.count() == 2
    assert {fact.id, mined.id} <= {m.id for m in dst.search("mined")}
    assert [d["title"] for d in dst.list_diaries()] == ["diary"]

    again = import_json(dst, path)
    assert (again["memories_imported"], again["memories_skipped"]) == (0, 4)


def test_replace_restores_archived_flag(make_engine, tmp_path):
    engine = make_engine("src")
    _, old, _, old_mined = _populate(engine)
    path = export_json(engine, tmp_path / "b.json")
    for meta in (engine._meta_semantic, engine._meta_episodic):
        meta.execute("UPDATE memory_meta SET archived = 0")

    import_json(engine, path, merge=False)

    assert engine._meta_semantic.get_memory_meta(old.id)["archived"] == 1
    assert engine._meta_episodic.get_memory_meta(old_mined.id)["archived"] == 1


def _as_v1(path):
    """Rewrite a v2 export as the v1 format: semantic rows, no new fields."""
    data = json.loads(path.read_text())
    data["schema_version"] = 1
    for key in ("vaults", "shelves", "folders", "notes", "memories", "graph_edges"):
        data[key] = [r for r in data[key] if r.pop("store", "semantic") == "semantic"]
    for memory in data["memories"]:
        memory.pop("archived", None)
    path.write_text(json.dumps(data))


def test_v1_backup_imports_into_semantic_store(make_engine, tmp_path):
    src = make_engine("src")
    fact, old, _, _ = _populate(src)
    path = export_json(src, tmp_path / "b.json")
    _as_v1(path)

    dst = make_engine("dst")
    import_json(dst, path)
    rows = _rows(dst._meta_semantic)
    assert set(rows) == {fact.id, old.id}
    assert all(archived == 0 for _, archived, _ in rows.values())
    assert _rows(dst._meta_episodic) == {}

    # v1 says nothing about archiving, so replacing must not un-archive.
    import_json(src, path, merge=False)
    assert src._meta_semantic.get_memory_meta(old.id)["archived"] == 1


@pytest.mark.parametrize("section", ["notes", "memories", "graph_edges"])
def test_unknown_store_is_rejected_before_any_write(make_engine, tmp_path, section):
    src = make_engine("src")
    _populate(src)
    path = export_json(src, tmp_path / "b.json")
    data = json.loads(path.read_text())
    data[section][-1]["store"] = "bogus"
    path.write_text(json.dumps(data))

    dst = make_engine("dst")
    with pytest.raises(ValueError, match="store"):
        import_json(dst, path)
    for meta in (dst._meta_semantic, dst._meta_episodic):
        assert meta.list_vaults() == []
        assert _rows(meta) == {}


def test_markdown_exports_both_stores(make_engine, tmp_path):
    engine = make_engine("src")
    _, _, mined, old_mined = _populate(engine)
    dest = export_markdown(engine, tmp_path / "md")

    files = {p.stem: p.read_text() for p in dest.rglob("*.md")}
    assert len(files) == 4
    assert "store: episodic\narchived: false\n" in files[mined.id]
    assert "store: episodic\narchived: true\n" in files[old_mined.id]
    assert f"target: {old_mined.id}" in files[mined.id]
