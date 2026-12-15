"""MCP boolean arguments must be real JSON booleans.

``bool(args.get(...))`` turned the string ``"false"`` into True, so
``{"reindex": "false"}`` re-embedded vectors. Non-boolean values are now
rejected with an error result, and nothing is called on the engine.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memorius.mcp_server import McpServer, _bool_arg


def _server() -> McpServer:
    server = McpServer.__new__(McpServer)
    server._engine = MagicMock()
    return server


@pytest.mark.parametrize(
    "value, expected", [(True, True), (False, False), (None, "default")]
)
def test_bool_arg_accepts_booleans_and_missing(value, expected):
    assert _bool_arg({"flag": value}, "flag", True) is (
        True if expected == "default" else expected
    )
    assert _bool_arg({}, "flag", False) is False


@pytest.mark.parametrize("value", ["false", "true", "", 0, 1, "0", [], {}])
def test_bool_arg_rejects_non_booleans(value):
    with pytest.raises(ValueError, match="flag must be true or false"):
        _bool_arg({"flag": value}, "flag", False)


@pytest.mark.parametrize("key", ["reindex", "dry_run", "remove_orphans"])
def test_repair_rejects_string_booleans(key):
    server = _server()
    result = server.tool_memorius_repair({key: "false"})
    assert result == {"error": f"{key} must be true or false"}
    server._engine.repair.assert_not_called()


def test_repair_passes_real_booleans():
    server = _server()
    server.tool_memorius_repair(
        {"reindex": True, "dry_run": True, "remove_orphans": False}
    )
    server._engine.repair.assert_called_once_with(
        vault=None,
        reindex=True,
        dry_run=True,
        remove_orphans=False,
    )


def test_repair_defaults():
    server = _server()
    server.tool_memorius_repair({})
    server._engine.repair.assert_called_once_with(
        vault=None,
        reindex=False,
        dry_run=False,
        remove_orphans=False,
    )


@pytest.mark.parametrize("key", ["dry_run", "archive"])
def test_prune_rejects_string_booleans(key):
    server = _server()
    assert server.tool_memorius_prune({key: "false"}) == {
        "error": f"{key} must be true or false"
    }
    server._engine.prune.assert_not_called()


def test_prune_defaults_stay_safe():
    server = _server()
    server.tool_memorius_prune({})
    server._engine.prune.assert_called_once_with(
        threshold=0.1, dry_run=True, archive=True
    )


@pytest.mark.parametrize("key", ["expand_graph", "rerank"])
def test_search_rejects_string_booleans(key):
    server = _server()
    assert server.tool_memorius_search({"query": "x", key: "false"}) == {
        "error": f"{key} must be true or false"
    }
    server._engine.search.assert_not_called()


def test_search_rejects_string_redact_evidence():
    server = _server()
    result = server.tool_memorius_search({"query": "q", "redact_evidence": "false"})
    assert result == {"error": "redact_evidence must be true or false"}
    server._engine.search.assert_not_called()


def test_get_rejects_string_redact_evidence():
    server = _server()
    result = server.tool_memorius_get(
        {"memory_id": "00000000-0000-0000-0000-000000000000", "redact_evidence": "true"}
    )
    assert result == {"error": "redact_evidence must be true or false"}
    server._engine.get_memory.assert_not_called()


def test_get_passes_real_redact_evidence():
    server = _server()
    mem = server._engine.get_memory.return_value
    mem.to_dict.return_value = {"id": "x", "vector": [0.1]}
    out = server.tool_memorius_get(
        {"memory_id": "00000000-0000-0000-0000-000000000000", "redact_evidence": True}
    )
    mem.to_dict.assert_called_once_with(redact_evidence=True)
    assert out == {"id": "x"}
