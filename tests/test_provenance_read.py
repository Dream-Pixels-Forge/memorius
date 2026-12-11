"""Issue #126 — surface provenance on read.

Provenance is captured on every write (#125). This suite pins the read side:

* ``Memory.to_dict()`` carries a parsed top-level ``provenance`` block.
* CLI ``search --json`` / ``get --json`` include it.
* MCP ``memorius_search`` / ``memorius_get`` include it.
* REST ``/search`` / ``/memory/{id}`` include it.
* An opt-in redaction switch removes ``evidence.quote`` and ``evidence.url``
  while keeping ``writer`` / ``method``. Records without provenance read as
  an empty block, never an error.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

API_KEY = "test-key-0123456789abcdef"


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


def _plain(memory):
    return json.dumps(memory.to_dict())


def _redacted(memory):
    return json.dumps(memory.to_dict(redact_evidence=True))


def _store_with_evidence(engine, text="provenance read probe"):
    return engine.store(
        text,
        vault="p",
        metadata={
            "provenance": {
                "writer": "read-agent",
                "method": "store",
                "source": {"type": "cli"},
                "evidence": {
                    "quote": "the exact sentence",
                    "url": "https://example.test/evidence",
                    "span": "12-34",
                },
                "captured_at": "2026-01-01T00:00:00+00:00",
            }
        },
    )


def _run_cli(argv, capsys):
    from memorius.cli.main import main

    sys.argv = ["memorius"] + argv
    main()
    return capsys.readouterr().out


# ── Memory.to_dict ────────────────────────────────────────────────────────────


def test_to_dict_exposes_parsed_provenance(engine):
    memory = _store_with_evidence(engine)
    d = memory.to_dict()
    assert d["provenance"]["writer"] == "read-agent"
    assert d["provenance"]["method"] == "store"
    assert d["provenance"]["evidence"]["quote"] == "the exact sentence"
    # Default output still carries full evidence, including the raw metadata.
    payload = _plain(memory)
    assert "the exact sentence" in payload
    assert "https://example.test/evidence" in payload


def test_to_dict_redacts_evidence_on_request(engine):
    memory = _store_with_evidence(engine)
    d = memory.to_dict(redact_evidence=True)
    prov = d["provenance"]
    assert prov["writer"] == "read-agent"
    assert prov["method"] == "store"
    assert "quote" not in prov.get("evidence", {})
    assert "url" not in prov.get("evidence", {})
    assert prov["evidence"]["span"] == "12-34"
    # The whole payload must be clean, not just the convenience block.
    payload = _redacted(memory)
    assert "the exact sentence" not in payload
    assert "https://example.test/evidence" not in payload
    # Redaction must not mutate the live memory.
    assert memory.metadata["provenance"]
    assert "the exact sentence" in memory.metadata["provenance"]


def test_to_dict_without_provenance_is_empty_not_error(engine):
    from memorius.models import Memory

    memory = Memory(
        id="00000000-0000-4000-8000-000000000000",
        vault="p",
        shelf="default",
        folder="default",
        note="default",
        content="legacy",
        metadata={"legacy": True},
    )
    assert memory.to_dict()["provenance"] == {}
    assert memory.to_dict(redact_evidence=True)["provenance"] == {}


# ── CLI ───────────────────────────────────────────────────────────────────────


def test_cli_search_json_includes_provenance(engine, capsys):
    _store_with_evidence(engine)
    out = _run_cli(["search", "provenance read probe", "--json"], capsys)
    data = json.loads(out)
    assert data["count"] >= 1
    prov = data["results"][0]["provenance"]
    assert prov["writer"] == "read-agent"
    assert prov["evidence"]["quote"] == "the exact sentence"


def test_cli_get_json_includes_provenance(engine, capsys):
    memory = _store_with_evidence(engine)
    out = _run_cli(["get", memory.id, "--json"], capsys)
    data = json.loads(out)
    assert data["provenance"]["writer"] == "read-agent"


def test_cli_search_json_redacts_evidence(engine, capsys):
    _store_with_evidence(engine)
    out = _run_cli(
        ["search", "provenance read probe", "--json", "--redact-evidence"], capsys
    )
    prov = json.loads(out)["results"][0]["provenance"]
    assert prov["writer"] == "read-agent"
    assert "quote" not in prov.get("evidence", {})
    assert "url" not in prov.get("evidence", {})
    assert prov["evidence"]["span"] == "12-34"
    # Full CLI payload carries no evidence secrets.
    assert "the exact sentence" not in out
    assert "https://example.test/evidence" not in out


def test_cli_get_json_redacts_evidence(engine, capsys):
    memory = _store_with_evidence(engine)
    out = _run_cli(["get", memory.id, "--json", "--redact-evidence"], capsys)
    prov = json.loads(out)["provenance"]
    assert prov["writer"] == "read-agent"
    assert "quote" not in prov.get("evidence", {})
    assert "the exact sentence" not in out
    assert "https://example.test/evidence" not in out


# ── MCP ───────────────────────────────────────────────────────────────────────


def test_mcp_search_includes_provenance(engine):
    from memorius.mcp_server import McpServer

    _store_with_evidence(engine)
    server = McpServer(engine)
    result = server.tool_memorius_search({"query": "provenance read probe", "vault": "p"})
    assert result["count"] >= 1
    assert result["results"][0]["provenance"]["writer"] == "read-agent"

    redacted = server.tool_memorius_search(
        {"query": "provenance read probe", "vault": "p", "redact_evidence": True}
    )
    payload = json.dumps(redacted)
    assert "the exact sentence" not in payload
    assert "https://example.test/evidence" not in payload
    assert redacted["results"][0]["provenance"]["writer"] == "read-agent"


def test_mcp_get_includes_provenance_and_redacts(engine):
    from memorius.mcp_server import McpServer

    memory = _store_with_evidence(engine)
    server = McpServer(engine)

    plain = server.tool_memorius_get({"memory_id": memory.id})
    assert plain["provenance"]["evidence"]["quote"] == "the exact sentence"

    redacted = server.tool_memorius_get(
        {"memory_id": memory.id, "redact_evidence": True}
    )
    prov = redacted["provenance"]
    assert prov["writer"] == "read-agent"
    assert "quote" not in prov.get("evidence", {})
    assert "url" not in prov.get("evidence", {})
    assert prov["evidence"]["span"] == "12-34"
    payload = json.dumps(redacted)
    assert "the exact sentence" not in payload
    assert "https://example.test/evidence" not in payload


# ── REST ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def rest_client(engine):
    from fastapi.testclient import TestClient

    from memorius.rest_server import MemoriusAPI

    os.environ["MEMORIUS_API_KEY"] = API_KEY
    try:
        client = TestClient(MemoriusAPI(engine).create_app())
        client.headers.update({"Authorization": f"Bearer {API_KEY}"})
        yield client
    finally:
        os.environ.pop("MEMORIUS_API_KEY", None)


def test_rest_search_includes_provenance_and_redacts(engine, rest_client):
    _store_with_evidence(engine)

    plain = rest_client.post(
        "/search", json={"query": "provenance read probe", "vault": "p"}
    )
    assert plain.status_code == 200, plain.text
    assert plain.json()["results"][0]["provenance"]["writer"] == "read-agent"

    redacted = rest_client.post(
        "/search",
        json={
            "query": "provenance read probe",
            "vault": "p",
            "redact_evidence": True,
        },
    )
    assert redacted.status_code == 200, redacted.text
    prov = redacted.json()["results"][0]["provenance"]
    assert prov["writer"] == "read-agent"
    assert "quote" not in prov.get("evidence", {})
    assert "url" not in prov.get("evidence", {})
    assert prov["evidence"]["span"] == "12-34"
    assert "the exact sentence" not in redacted.text
    assert "https://example.test/evidence" not in redacted.text


def test_rest_get_includes_provenance_and_redacts(engine, rest_client):
    memory = _store_with_evidence(engine)

    plain = rest_client.get(f"/memory/{memory.id}")
    assert plain.status_code == 200, plain.text
    assert plain.json()["provenance"]["evidence"]["quote"] == "the exact sentence"

    redacted = rest_client.get(
        f"/memory/{memory.id}", params={"redact_evidence": "true"}
    )
    assert redacted.status_code == 200, redacted.text
    prov = redacted.json()["provenance"]
    assert prov["writer"] == "read-agent"
    assert "quote" not in prov.get("evidence", {})
    assert "the exact sentence" not in redacted.text
    assert "https://example.test/evidence" not in redacted.text
