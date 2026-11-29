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
    (mined,) = engine.mine("mined", vault="a")
    for vector, mem in (
        (engine._vector_semantic, fact), (engine._vector_episodic, mined),
    ):
        vector.delete(mem.id, mem.vault, mem.shelf)

    report = engine.repair(vault="a", reindex=True)

    assert (report["missing_found"], report["missing_reindexed"]) == (2, 2)
    assert report["in_sync"] is True
    restored = engine.get_memory(fact.id)
    assert (restored.content, restored.metadata) == ("fact", {"k": "v", "n": 1})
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


@pytest.mark.parametrize(
    ("value", "expected"), [(True, True), (False, False), ("false", False), (1, False)]
)
def test_mcp_requires_literal_true_to_remove_orphans(value, expected):
    from memorius.mcp_server import McpServer

    server = McpServer(MagicMock())
    server.tool_memorius_repair({"remove_orphans": value})
    assert server._engine.repair.call_args.kwargs["remove_orphans"] is expected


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
