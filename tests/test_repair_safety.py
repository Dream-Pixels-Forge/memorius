"""Repair must never delete valid data, on either backend or store."""

from __future__ import annotations

import hashlib
import json
import uuid
from argparse import Namespace
from unittest.mock import MagicMock

import pytest

from memorius.embeddings import EmbeddingFactory, EmbeddingProvider
from memorius.models import Memory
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
def engine(request, tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    eng = VaultEngine({"storage": {"path": str(tmp_path), "type": request.param}})
    yield eng
    eng.close()


def _add_orphan(vector, vault):
    mid = str(uuid.uuid4())
    vector.add(Memory(id=mid, vault=vault, shelf="s", folder="f", note="n",
                      content="orphan", metadata={}))
    return mid


@pytest.mark.parametrize("remove_orphans", [False, True])
def test_vault_repair_leaves_other_vaults_alone(engine, remove_orphans):
    for vault in ("a", "b"):
        engine.store(f"fact {vault}", vault=vault)
        engine.mine(f"mined {vault}", vault=vault)
    other = _add_orphan(engine._vector_semantic, "b")

    report = engine.repair(vault="a", reindex=True, remove_orphans=remove_orphans)

    assert (report["orphans_found"], report["orphans_removed"]) == (0, 0)
    assert (report["meta_count"], report["vector_count"]) == (2, 2)
    assert report["in_sync"] is True
    assert engine._vector_semantic.count("b") == 2
    assert engine._vector_episodic.count("b") == 1
    assert engine._vector_semantic.get_by_ids([other], "b", "s")


def test_default_repair_only_reports_orphans(engine):
    mid = _add_orphan(engine._vector_semantic, "a")
    report = engine.repair()
    assert (report["orphans_found"], report["orphans_removed"]) == (1, 0)
    assert report["in_sync"] is False
    assert [(o["id"], o["vault"], o["shelf"]) for o in report["orphans"]] == [
        (mid, "a", "s")
    ]
    assert engine._vector_semantic.get_by_ids([mid], "a", "s")


def test_remove_orphans_covers_both_stores_but_only_the_chosen_vault(engine):
    keep = engine.store("keep", vault="a")
    for vector in (engine._vector_semantic, engine._vector_episodic):
        _add_orphan(vector, "a")
        _add_orphan(vector, "b")

    preview = engine.repair(vault="a", remove_orphans=True, dry_run=True)
    assert (preview["orphans_found"], preview["orphans_removed"]) == (2, 0)

    report = engine.repair(vault="a", remove_orphans=True)
    assert (report["orphans_found"], report["orphans_removed"]) == (2, 2)
    assert report["in_sync"] is True
    assert engine.get_memory(keep.id) is not None
    for vector in (engine._vector_semantic, engine._vector_episodic):
        assert vector.count("b") == 1


def test_memory_finished_while_repair_runs_is_not_deleted(engine, monkeypatch):
    """store() writes the vector first, so metadata can appear mid-repair."""
    mid = _add_orphan(engine._vector_semantic, "a")
    meta = engine._meta_semantic
    real = meta.list_memory_meta

    def list_then_finish_store(*args, **kwargs):
        rows = real(*args, **kwargs)
        meta.track_memory(mid, "a", "s", "f", "n", "orphan")
        return rows

    monkeypatch.setattr(meta, "list_memory_meta", list_then_finish_store)
    assert engine.repair(remove_orphans=True)["orphans_removed"] == 0
    assert engine._vector_semantic.get_by_ids([mid], "a", "s")


def test_reindex_restores_metadata_in_both_stores(engine):
    fact = engine.store("fact", vault="a", metadata={"k": "v", "n": 1})
    stored_metadata = engine.get_memory(fact.id).metadata
    (mined,) = engine.mine("mined", vault="a")
    for vector, mem in (
        (engine._vector_semantic, fact), (engine._vector_episodic, mined),
    ):
        vector.delete(mem.id, mem.vault, mem.shelf)

    report = engine.repair(vault="a", reindex=True)

    assert (report["missing_found"], report["missing_reindexed"]) == (2, 2)
    assert report["in_sync"] is True
    restored = engine.get_memory(fact.id)
    assert restored.content == "fact"
    # Every stored field comes back unchanged, provenance included.
    assert restored.metadata == stored_metadata
    assert {"k": "v", "n": 1}.items() <= restored.metadata.items()
    assert restored.created_at == fact.created_at
    assert engine.get_memory(mined.id).content == "mined"


def test_unreadable_metadata_is_not_replaced_with_empty(engine):
    mem = engine.store("fact", vault="a", metadata={"k": "v"})
    engine._vector_semantic.delete(mem.id, mem.vault, mem.shelf)
    engine._meta_semantic.execute(
        "UPDATE memory_meta SET metadata = '{broken' WHERE id = ?", (mem.id,)
    )
    report = engine.repair(reindex=True)
    assert (report["missing_found"], report["missing_reindexed"]) == (1, 0)
    assert report["in_sync"] is False


def test_legacy_originals_are_never_touched(tmp_path, monkeypatch):
    """Old-style collections may be the only copy of a user's memories."""
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    eng = VaultEngine({"storage": {"path": str(tmp_path), "type": "chroma"}})
    eng.store("live", vault="a")
    # Created after startup, so no migration runs on it.
    legacy = eng._vector_semantic._lazy_client().create_collection("main_default")
    legacy.add(ids=["old"], documents=["old"],
               embeddings=_FakeEmbeddings().embed(["old"]))

    report = eng.repair(remove_orphans=True)

    assert (report["orphans_found"], report["vector_count"]) == (0, 1)
    assert legacy.count() == 1
    eng.close()


# ── Collections that mix vaults ─────────────────────────────────────────────
# Old names merged e.g. Work/work, and an old migration labelled the whole
# collection with its first record's vault.


@pytest.fixture
def chroma(tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    eng = VaultEngine({"storage": {"path": str(tmp_path), "type": "chroma"}})
    yield eng
    eng.close()


def _put(engine, collection, record, content):
    """Add a record whose own place may differ from its collection's label."""
    mid = str(uuid.uuid4())
    engine._vector_semantic._collection(*collection).add(
        ids=[mid], documents=[content],
        embeddings=_FakeEmbeddings().embed([content]),
        metadatas=[{"vault": record[0], "shelf": record[1]} if record else {"k": "v"}],
    )
    return mid


def _ids(engine, collection):
    return set(engine._vector_semantic._collection(*collection).get(include=[])["ids"])


MIXED = [
    (("Work", "notes"), ("work", "notes")),
    (("my-v", "x"), ("my_v", "x")),
    (("a", "b_c"), ("a_b", "c")),
    (("a", "B"), ("a", "b")),
]


def test_plain_vault_repair_leaves_other_vaults_alone(engine):
    """Uses no new options, so it shows the original bug on old code."""
    engine.store("one", vault="a")
    engine.store("two", vault="b")
    engine.repair(vault="a")
    assert engine._vector_semantic.count("b") == 1


@pytest.mark.parametrize(("label", "other"), MIXED)
def test_mixed_collection_never_loses_the_other_places_records(chroma, label, other):
    own = _put(chroma, label, label, "own orphan")
    foreign = _put(chroma, label, other, "someone else's only copy")
    bare = _put(chroma, label, None, "no vault or shelf")

    for vault in {label[0], other[0]}:
        preview = chroma.repair(vault=vault, dry_run=True)
        expected = [own] if vault == label[0] else []
        assert [o["id"] for o in preview["orphans"]] == expected
        assert preview["vector_count"] == len(expected)
        assert preview["conflicts"] == []

    report = chroma.repair(dry_run=True)
    assert [o["id"] for o in report["orphans"]] == [own]
    assert report["conflicts_found"] == 2
    by_id = {c["id"]: c for c in report["conflicts"]}
    assert (by_id[foreign]["vault"], by_id[foreign]["shelf"]) == label
    assert (by_id[foreign]["record_vault"], by_id[foreign]["record_shelf"]) == other
    assert (by_id[bare]["record_vault"], by_id[bare]["record_shelf"]) == (None, None)

    for vault in (label[0], other[0], None):
        chroma.repair(vault=vault, remove_orphans=True, reindex=True)
    assert _ids(chroma, label) == {foreign, bare}


def test_tracked_record_in_another_vaults_collection_is_missing(chroma):
    """The engine can't load it from there, so its vault isn't in sync."""
    mid = _put(chroma, ("my-v", "x"), ("my_v", "x"), "text")
    chroma._meta_semantic.track_memory(mid, "my_v", "x", "f", "n", "text", {"k": 1})

    other = chroma.repair(vault="my-v")
    assert (other["meta_count"], other["vector_count"]) == (0, 0)
    assert other["in_sync"] is True
    mine = chroma.repair(vault="my_v")
    assert (mine["meta_count"], mine["vector_count"], mine["missing_found"]) == (1, 0, 1)
    assert mine["in_sync"] is False

    fixed = chroma.repair(vault="my_v", reindex=True, remove_orphans=True)
    assert (fixed["vector_count"], fixed["in_sync"]) == (1, True)
    assert chroma.get_memory(mid).metadata == {"k": 1}
    assert _ids(chroma, ("my-v", "x")) == {mid}  # other collection unchanged


def test_user_metadata_cannot_change_a_records_vault(chroma):
    tracked = chroma.store("t", vault="real", metadata={"vault": "spoof", "shelf": "s"})
    untracked = _put(chroma, ("real", "default"), ("spoof", "s"), "u")
    chroma.store("s", vault="spoof")

    for vault in ("real", "spoof", None):
        report = chroma.repair(vault=vault, remove_orphans=True, reindex=True)
        assert (report["orphans_found"], report["missing_found"]) == (0, 0)
        assert report["in_sync"] is True
    assert _ids(chroma, ("real", "default")) == {tracked.id, untracked}


@pytest.mark.parametrize("bad", ["null", "[]", '"text"'])
def test_non_object_metadata_is_not_replaced_with_empty(engine, bad):
    mem = engine.store("fact", metadata={"k": "v"})
    engine._vector_semantic.delete(mem.id, mem.vault, mem.shelf)
    engine._meta_semantic.execute(
        "UPDATE memory_meta SET metadata = ? WHERE id = ?", (bad, mem.id)
    )
    report = engine.repair(reindex=True)
    assert (report["missing_found"], report["missing_reindexed"]) == (1, 0)


def test_cli_explains_failed_reindex_and_conflicts(capsys):
    from memorius.cli.main import cmd_repair

    engine = MagicMock()
    engine.repair.return_value = {
        "meta_count": 1, "vector_count": 0, "orphans_found": 0, "orphans_removed": 0,
        "missing_found": 1, "missing_reindexed": 0, "conflicts_found": 2,
        "in_sync": False, "dry_run": False,
    }
    cmd_repair(engine, Namespace(vault=None, reindex=True, dry_run=False,
                                 remove_orphans=False, output_json=False), {})
    out = capsys.readouterr().out
    assert "use --reindex" not in out
    assert "warnings" in out
    assert "conflicts found:   2" in out
    assert "never deleted" in out


@pytest.mark.parametrize(("value", "expected"), [(True, True), (False, False)])
def test_mcp_requires_literal_true_to_remove_orphans(value, expected):
    from memorius.mcp_server import McpServer

    server = McpServer(MagicMock())
    server.tool_memorius_repair({"remove_orphans": value})
    assert server._engine.repair.call_args.kwargs["remove_orphans"] is expected


@pytest.mark.parametrize("value", ["false", "true", 1])
def test_mcp_rejects_non_boolean_remove_orphans(value):
    from memorius.mcp_server import McpServer

    server = McpServer(MagicMock())
    result = server.tool_memorius_repair({"remove_orphans": value})
    assert result == {"error": "remove_orphans must be true or false"}
    server._engine.repair.assert_not_called()


def test_mcp_token_required_only_to_remove_orphans(monkeypatch):
    from memorius.mcp_server import McpServer

    monkeypatch.setenv("MEMORIUS_MCP_TOKEN", "secret-for-test")
    server = McpServer(MagicMock())
    check = server._check_mcp_auth
    assert check("memorius_repair", {"dry_run": True}) is None
    assert check("memorius_repair", {"remove_orphans": True})
    assert check(
        "memorius_repair", {"remove_orphans": True, "mcp_token": "secret-for-test"}
    ) is None


@pytest.mark.parametrize("flag", [False, True])
def test_cli_passes_remove_orphans(capsys, flag):
    from memorius.cli.main import cmd_repair

    engine = MagicMock()
    engine.repair.return_value = {"orphans_found": 0}
    cmd_repair(engine, Namespace(vault="a", reindex=False, dry_run=False,
                                 remove_orphans=flag, output_json=True), {})
    assert engine.repair.call_args.kwargs["remove_orphans"] is flag
    assert json.loads(capsys.readouterr().out) == {"orphans_found": 0}


# ── Large collections and misplaced rows ────────────────────────────────────


def test_repair_works_above_sqlite_variable_limit(chroma):
    """Reading all metadata in one call fails above 32,766 records."""
    total = 32_800
    ids = [f"id-{i}" for i in range(total)]
    col = chroma._vector_semantic._collection("big", "s")
    for start in range(0, total, 5000):
        batch = ids[start:start + 5000]
        col.add(ids=batch, embeddings=[[1.0] * 32] * len(batch),
                metadatas=[{"vault": "big", "shelf": "s"}] * len(batch))
    mem = chroma.store("small", vault="small")
    chroma._vector_semantic.delete(mem.id, mem.vault, mem.shelf)

    assert chroma.repair(vault="small", reindex=True)["in_sync"] is True
    report = chroma.repair()
    assert (report["orphans_found"], report["vector_count"]) == (total, total + 1)
    assert {o["id"] for o in report["orphans"]} == set(ids)


def test_error_on_a_later_page_stops_repair_before_changes(chroma, monkeypatch):
    from chromadb.api.models.Collection import Collection

    from memorius import vector_store

    for i in range(3):
        _put(chroma, ("a", "s"), ("a", "s"), f"orphan {i}")
    monkeypatch.setattr(vector_store, "_LIST_PAGE_SIZE", 2)
    real, pages = Collection.get, []

    def flaky(self, *args, **kwargs):
        if kwargs.get("include") == ["metadatas"]:
            pages.append(1)
            if len(pages) == 2:
                raise RuntimeError("unreadable page")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Collection, "get", flaky)
        with pytest.raises(RuntimeError, match="unreadable page"):
            chroma.repair(remove_orphans=True, reindex=True)
    assert len(_ids(chroma, ("a", "s"))) == 3


def test_record_whose_details_vanish_mid_listing_is_never_deleted(chroma, monkeypatch):
    from chromadb.api.models.Collection import Collection

    mid = _put(chroma, ("a", "s"), ("a", "s"), "x")
    real = Collection.get

    def no_details(self, *args, **kwargs):
        if kwargs.get("include") == ["metadatas"]:
            return {"ids": [], "metadatas": []}
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Collection, "get", no_details)
        report = chroma.repair(remove_orphans=True)
    assert (report["orphans_found"], report["conflicts_found"]) == (0, 1)
    assert _ids(chroma, ("a", "s")) == {mid}


@pytest.mark.parametrize("place", [("y", "default"), ("x", "other")])
@pytest.mark.parametrize("has_vector", [True, False])
def test_sqlite_reindex_never_replaces_a_row_stored_elsewhere(
    tmp_path, monkeypatch, caplog, place, has_vector,
):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    eng = VaultEngine({"storage": {"path": str(tmp_path), "type": "sqlite-vec"}})
    mem = eng.store("tracked text", vault="x")
    conn = eng._vector_semantic._lazy_conn()
    conn.execute("UPDATE memories SET vault = ?, shelf = ?, content = 'only copy'", place)
    if not has_vector:
        conn.execute("UPDATE memories SET vector = NULL")
    conn.commit()
    before = [tuple(r) for r in conn.execute("SELECT * FROM memories")]

    report = eng.repair(vault="x", reindex=True, remove_orphans=True)

    assert [tuple(r) for r in conn.execute("SELECT * FROM memories")] == before
    assert (report["missing_found"], report["missing_reindexed"]) == (1, 0)
    assert report["in_sync"] is False
    assert mem.id in caplog.text
    eng.close()


def test_sqlite_reindex_rebuilds_null_vector_in_its_own_place(tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingFactory, "create", staticmethod(lambda config: _FakeEmbeddings())
    )
    eng = VaultEngine({"storage": {"path": str(tmp_path), "type": "sqlite-vec"}})
    eng.store("text", vault="x")
    conn = eng._vector_semantic._lazy_conn()
    conn.execute("UPDATE memories SET vector = NULL")
    conn.commit()
    report = eng.repair(vault="x", reindex=True)
    assert (report["missing_reindexed"], report["in_sync"]) == (1, True)
    eng.close()


# ── Other processes writing while repair runs ───────────────────────────────


def _after_vector_listing(engine, monkeypatch, action):
    """Run *action* once, after the first vector listing, before metadata."""
    vector = engine._vector_episodic  # listed last
    real, calls = vector.list_records, []

    def listing():
        records = real()
        calls.append(1)
        if len(calls) == 1:
            action()
        return records

    monkeypatch.setattr(vector, "list_records", listing)


@pytest.mark.parametrize("reindex", [False, True])
def test_memory_stored_during_listing_is_not_missing(engine, monkeypatch, reindex):
    engine.store("old", vault="a")
    _after_vector_listing(
        engine, monkeypatch, lambda: engine.store("new", vault="a"))
    adds = []
    real_add = engine._vector_semantic.add
    monkeypatch.setattr(engine._vector_semantic, "add",
                        lambda m: (adds.append(m.content), real_add(m)))

    report = engine.repair(vault="a", reindex=reindex)

    assert adds == ["new"]  # only store()'s own write
    assert (report["missing_found"], report["missing_reindexed"]) == (0, 0)
    assert (report["meta_count"], report["vector_count"]) == (2, 2)
    assert report["in_sync"] is True


def test_memory_stored_between_pages_is_not_missing(chroma, monkeypatch):
    from chromadb.api.models.Collection import Collection

    from memorius import vector_store

    for i in range(3):
        chroma.store(f"m{i}", vault="a")
    monkeypatch.setattr(vector_store, "_LIST_PAGE_SIZE", 2)
    real, stored = Collection.get, []

    def get(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if kwargs.get("include") == ["metadatas"] and not stored:
            stored.append(1)
            chroma.store("new", vault="a")
        return result

    monkeypatch.setattr(Collection, "get", get)
    report = chroma.repair(reindex=True)
    assert (report["meta_count"], report["vector_count"]) == (4, 4)
    assert (report["missing_found"], report["missing_reindexed"]) == (0, 0)
    assert report["in_sync"] is True


def test_memory_deleted_after_metadata_listing_is_not_missing(engine, monkeypatch):
    mem = engine.store("gone", vault="a")
    engine._vector_semantic.delete(mem.id, mem.vault, mem.shelf)
    meta = engine._meta_semantic
    real = meta.list_memory_meta

    def list_then_delete(*args, **kwargs):
        rows = real(*args, **kwargs)
        meta.delete_memory(mem.id)
        return rows

    monkeypatch.setattr(meta, "list_memory_meta", list_then_delete)
    report = engine.repair(reindex=True)
    assert (report["meta_count"], report["vector_count"]) == (0, 0)
    assert (report["missing_found"], report["in_sync"]) == (0, True)
    assert engine._vector_semantic.count() == 0


def _during_reindex_embedding(engine, monkeypatch, action):
    """Run *action* while reindex is embedding (the slow step)."""
    real, calls = engine._embed.embed, []

    def embed(texts):
        calls.append(1)
        if len(calls) == 1:
            action()
        return real(texts)

    monkeypatch.setattr(engine._embed, "embed", embed)


def _missing(engine, content):
    mem = engine.store(content, vault="a")
    engine._vector_semantic.delete(mem.id, mem.vault, mem.shelf)
    return mem


def test_edit_during_reindex_is_not_overwritten(engine, monkeypatch):
    mem = _missing(engine, "v1")
    _during_reindex_embedding(
        engine, monkeypatch, lambda: engine.update_memory(mem.id, content="v2"))
    report = engine.repair(reindex=True)
    assert engine.get_memory(mem.id).content == "v2"
    assert (report["missing_found"], report["missing_reindexed"]) == (0, 0)
    assert (report["vector_count"], report["in_sync"]) == (1, True)


def test_delete_during_reindex_is_not_undone(engine, monkeypatch):
    mem = _missing(engine, "v1")
    _during_reindex_embedding(
        engine, monkeypatch, lambda: engine.delete(mem.id))
    report = engine.repair(reindex=True)
    assert engine._vector_semantic.count() == 0
    assert (report["meta_count"], report["vector_count"]) == (0, 0)
    assert (report["missing_found"], report["in_sync"]) == (0, True)


def test_half_finished_edit_during_reindex_is_not_overwritten(
    engine, monkeypatch, caplog,
):
    """update() writes metadata first; its vector write is still to come."""
    mem = _missing(engine, "v1")
    _during_reindex_embedding(
        engine, monkeypatch,
        lambda: engine._meta_semantic.update_memory_meta(mem.id, content="v2"))
    report = engine.repair(reindex=True)
    assert engine._vector_semantic.count() == 0
    assert (report["missing_found"], report["missing_reindexed"]) == (1, 0)
    assert report["in_sync"] is False
    assert mem.id in caplog.text


def test_has_vector_raises_instead_of_reporting_missing(chroma, monkeypatch):
    mem = chroma.store("x", vault="a")
    vector = chroma._vector_semantic
    assert vector.has_vector(mem.id, "a", "default") is True
    assert vector.has_vector(mem.id, "a", "nope") is False
    vector._collections.clear()

    def broken(name):
        raise RuntimeError("cannot open")

    monkeypatch.setattr(vector._lazy_client(), "get_collection", broken)
    with pytest.raises(RuntimeError, match="cannot open"):
        vector.has_vector(mem.id, "a", "default")
