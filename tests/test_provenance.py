"""Issue #125 — provenance capture on every memory.

RED suite: every entry point (direct API, CLI, MCP, REST, mine) must stamp a
`provenance` block with a non-empty writer and source type, while an explicit
provenance supplied by the caller is preserved unchanged.
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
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


def _prov(memory):
    from memorius.provenance import get_provenance

    return get_provenance(memory.metadata)


def test_store_captures_default_provenance(engine):
    m = engine.store("provenance probe for direct store", vault="p")
    prov = _prov(m)
    assert isinstance(prov, dict), f"missing provenance: {m.metadata}"
    assert prov.get("writer"), "writer must be non-empty"
    assert prov.get("source", {}).get("type"), "source.type must be non-empty"
    assert prov.get("method") == "store"
    assert prov.get("captured_at")


def test_store_preserves_explicit_provenance(engine):
    explicit = {
        "writer": "custom-agent",
        "method": "manual",
        "source": {"type": "import", "url": "https://example.test/x"},
        "evidence": {"quote": "hello"},
        "captured_at": "2026-01-01T00:00:00+00:00",
    }
    m = engine.store(
        "explicit provenance probe", vault="p", metadata={"provenance": explicit}
    )
    assert _prov(m) == explicit


def test_cli_store_records_writer(engine, capsys):
    from memorius.cli.main import cmd_store

    args = argparse.Namespace(
        content="cli provenance probe",
        vault="p",
        shelf="default",
        folder="default",
        note="default",
        ttl=None,
    )
    cmd_store(engine, args, {})
    results = engine.search("cli provenance probe", vault="p", limit=1)
    assert results, "memory was not stored"
    prov = _prov(results[0])
    assert prov["writer"] == "cli"
    assert prov["source"]["type"] == "cli"


def test_mcp_store_records_client_identity(engine):
    from memorius.mcp_server import McpServer

    server = McpServer(engine)
    server._handle_request(
        {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "test-agent", "version": "9.9"}},
        }
    )
    result = server.tool_memorius_store(
        {"content": "mcp provenance probe", "vault": "p"}
    )
    memory = engine.get_memory(result["id"])
    prov = _prov(memory)
    assert prov["writer"] == "test-agent"
    assert prov["source"]["type"] == "mcp"
    assert prov["source"]["client"] == "test-agent"


def test_rest_store_records_provenance(engine):
    from fastapi.testclient import TestClient

    from memorius.rest_server import MemoriusAPI

    os.environ["MEMORIUS_API_KEY"] = "test-key-0123456789abcdef"
    try:
        client = TestClient(MemoriusAPI(engine).create_app())
        resp = client.post(
            "/store",
            json={"content": "rest provenance probe", "vault": "p"},
            headers={"Authorization": "Bearer test-key-0123456789abcdef"},
        )
    finally:
        os.environ.pop("MEMORIUS_API_KEY", None)
    assert resp.status_code == 200, resp.text
    from memorius.provenance import get_provenance

    prov = get_provenance(resp.json().get("metadata"))
    assert prov, "REST store did not attach provenance"
    assert prov["writer"] == "rest"
    assert prov["source"]["type"] == "rest"


def test_mine_records_source(engine):
    memories = engine.mine(
        "first mined chunk about provenance\n\nsecond mined chunk about evidence",
        vault="p",
        writer="hook:pi",
        source={"type": "hook", "session_id": "sess-1"},
    )
    assert memories
    for m in memories:
        prov = _prov(m)
        assert prov["writer"] == "hook:pi"
        assert prov["source"]["type"] == "hook"
        assert prov["method"] == "mine"
