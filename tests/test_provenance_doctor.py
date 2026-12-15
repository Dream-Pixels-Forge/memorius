"""Issue #127 — provenance coverage check and opt-in legacy backfill.

* ``VaultEngine.provenance_coverage()`` reports how many records carry a
  provenance block.
* ``VaultEngine.backfill_provenance(dry_run=...)`` stamps ``method=legacy``
  on records that lack one — it never invents a ``writer`` — and is
  idempotent.
* ``memorius doctor`` reports coverage as a check.
* Backfilled provenance is visible on the read surface (vector metadata too).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def engine():
    tmp = Path(tempfile.mkdtemp())
    os.environ["MEMORIUS_STORAGE_PATH"] = str(tmp)
    os.environ.pop("MEMORIUS_AGENT", None)
    from memorius.config import load_config
    from memorius.vault import VaultEngine

    eng = VaultEngine(load_config())
    yield eng
    eng.close()
    shutil.rmtree(tmp, ignore_errors=True)


def _add_legacy(engine, text: str, metadata: dict | None = None) -> str:
    """Insert a pre-provenance record into both stores (no provenance key)."""
    import json

    from memorius.models import Memory

    mid = str(uuid.uuid4())
    metadata = dict(metadata or {"legacy": True})
    if isinstance(metadata.get("provenance"), dict):
        # ChromaDB rejects nested dict metadata; provenance is JSON-encoded.
        metadata["provenance"] = json.dumps(metadata["provenance"], sort_keys=True)
    vector = engine._embed.embed([text])[0]
    engine._vector_semantic.add(
        Memory(
            id=mid,
            vault="p",
            shelf="default",
            folder="default",
            note="default",
            content=text,
            metadata=dict(metadata),
            vector=vector,
        )
    )
    engine._meta_semantic.track_memory(
        mid, "p", "default", "default", "default", text,
        metadata=dict(metadata),
    )
    return mid


# ── coverage ─────────────────────────────────────────────────────────────────


def test_coverage_reports_missing_records(engine):
    engine.store("modern record with provenance", vault="p")
    _add_legacy(engine, "legacy record one")
    _add_legacy(engine, "legacy record two")

    cov = engine.provenance_coverage()
    assert cov["total"] == 3
    assert cov["with_provenance"] == 1
    assert cov["missing"] == 2
    assert cov["percentage"] == pytest.approx(33.3, abs=0.1)


def test_coverage_on_empty_vault(engine):
    cov = engine.provenance_coverage()
    assert cov["total"] == 0
    assert cov["missing"] == 0
    assert cov["percentage"] == 100.0


# ── backfill ─────────────────────────────────────────────────────────────────


def test_dry_run_reports_without_writing(engine):
    _add_legacy(engine, "dry run legacy")

    result = engine.backfill_provenance(dry_run=True)
    assert result["backfilled"] == 1
    assert result["dry_run"] is True
    assert result["coverage_before"] == 0.0
    assert result["coverage_after"] == 100.0

    # Nothing was written.
    assert engine.provenance_coverage()["missing"] == 1


def test_backfill_stamps_legacy_without_inventing_writer(engine):
    mid = _add_legacy(engine, "backfill me")

    result = engine.backfill_provenance(dry_run=False)
    assert result["backfilled"] == 1

    from memorius.provenance import get_provenance

    mem = engine.get_memory(mid)
    prov = get_provenance(mem.metadata)
    assert prov["method"] == "legacy"
    assert prov["source"]["type"] == "legacy"
    assert "writer" not in prov
    assert engine.provenance_coverage()["percentage"] == 100.0


def test_backfill_fills_missing_method_but_keeps_writer(engine):
    mid = _add_legacy(
        engine,
        "partial provenance",
        metadata={"provenance": {"writer": "someone", "source": {"type": "cli"}}},
    )

    engine.backfill_provenance(dry_run=False)

    from memorius.provenance import get_provenance

    prov = get_provenance(engine.get_memory(mid).metadata)
    assert prov["method"] == "legacy"
    assert prov["writer"] == "someone"
    assert prov["source"]["type"] == "cli"


def test_backfill_leaves_complete_provenance_untouched(engine):
    mid = engine.store("complete record", vault="p").id
    before = engine.get_memory(mid).metadata["provenance"]

    result = engine.backfill_provenance(dry_run=False)
    assert result["backfilled"] == 0
    assert engine.get_memory(mid).metadata["provenance"] == before


def test_backfill_is_idempotent(engine):
    _add_legacy(engine, "idempotent legacy")

    first = engine.backfill_provenance(dry_run=False)
    second = engine.backfill_provenance(dry_run=False)
    assert first["backfilled"] == 1
    assert second["backfilled"] == 0
    assert second["coverage_before"] == 100.0
    assert engine.provenance_coverage()["percentage"] == 100.0


def test_backfill_leaves_other_metadata_intact(engine):
    mid = _add_legacy(engine, "metadata keeper", metadata={"legacy": True, "tag": "x"})
    engine.backfill_provenance(dry_run=False)

    meta = engine.get_memory(mid).metadata
    assert meta["legacy"] is True
    assert meta["tag"] == "x"
    from memorius.provenance import get_provenance

    assert get_provenance(meta)["method"] == "legacy"


def test_cli_repair_backfill_provenance_json(engine, capsys):
    from memorius.cli.main import main

    _add_legacy(engine, "cli backfill legacy")
    sys.argv = ["memorius", "repair", "--backfill-provenance", "--json"]
    main()
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["backfilled"] == 1
    assert result["coverage_after"] == 100.0
    assert engine.provenance_coverage()["percentage"] == 100.0


# ── doctor ───────────────────────────────────────────────────────────────────

def test_doctor_reports_incomplete_coverage(engine):
    engine.store("modern", vault="p")
    _add_legacy(engine, "legacy for doctor")

    from memorius.doctor import run_checks

    check = next(
        c for c in run_checks(engine=engine)["checks"]
        if c["name"] == "provenance_coverage"
    )
    assert check["status"] == "warn"
    assert "50.0%" in check["detail"]


def test_doctor_ok_when_coverage_complete(engine):
    engine.store("modern", vault="p")

    from memorius.doctor import run_checks

    check = next(
        c for c in run_checks(engine=engine)["checks"]
        if c["name"] == "provenance_coverage"
    )
    assert check["status"] == "ok"
