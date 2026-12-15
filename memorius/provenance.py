"""Provenance for memories — who wrote it, from where, how, with what evidence.

Provenance is additive: it lives under the ``provenance`` key of a memory's
metadata and never replaces caller-supplied metadata. Attribution only — this
module does not authorize anything.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

PROVENANCE_KEY = "provenance"


def get_provenance(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Read the provenance block from metadata.

    Provenance is stored as a JSON string because ChromaDB rejects nested
    dict metadata values. A legacy dict is also accepted.
    """
    value = (metadata or {}).get(PROVENANCE_KEY)
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def redact_provenance(
    provenance: dict[str, Any] | None, *, redact_evidence: bool = False
) -> dict[str, Any]:
    """Return a copy of a provenance block, optionally stripping evidence.

    When ``redact_evidence`` is true, ``evidence.quote`` and ``evidence.url``
    are removed (other evidence keys such as ``span`` are kept). ``writer``,
    ``method``, ``source`` and ``captured_at`` are always preserved.
    """
    block = dict(provenance or {})
    if not redact_evidence:
        return block
    evidence = block.get("evidence")
    if isinstance(evidence, dict):
        cleaned = {k: v for k, v in evidence.items() if k not in ("quote", "url")}
        if cleaned:
            block["evidence"] = cleaned
        else:
            block.pop("evidence", None)
    return block


def provenance_for_output(
    metadata: dict[str, Any] | None, *, redact_evidence: bool = False
) -> dict[str, Any]:
    """Parsed provenance for read surfaces (CLI/MCP/REST), with redaction."""
    return redact_provenance(
        get_provenance(metadata), redact_evidence=redact_evidence
    )


def _parse_metadata(value: Any) -> dict[str, Any]:
    """Parse a metadata value that may be a dict or a JSON string."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def provenance_coverage(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Report how many memory_meta records carry a non-empty provenance block.

    ``records`` are meta-store rows (``metadata`` may be a JSON string).
    """
    total = len(records)
    with_provenance = 0
    for record in records:
        if get_provenance(_parse_metadata(record.get("metadata"))):
            with_provenance += 1
    missing = total - with_provenance
    percentage = 100.0 if total == 0 else round(with_provenance / total * 100, 1)
    return {
        "total": total,
        "with_provenance": with_provenance,
        "missing": missing,
        "percentage": percentage,
    }


def legacy_provenance(
    metadata: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a provenance block made complete for a legacy record.

    Returns ``None`` when the existing block already has ``method`` and
    ``source`` (nothing to do). A record without provenance gets
    ``method=legacy`` and ``source.type=legacy`` but **never** a fabricated
    ``writer``. A partial block only has its missing fields filled.
    """
    prov = get_provenance(_parse_metadata(metadata))
    if not prov:
        return {
            "method": "legacy",
            "source": {"type": "legacy"},
            "captured_at": datetime.now(UTC).isoformat(),
        }
    changed = False
    if not prov.get("method"):
        prov["method"] = "legacy"
        changed = True
    if not prov.get("source"):
        prov["source"] = {"type": "legacy"}
        changed = True
    return prov if changed else None


def resolve_writer(explicit: str | None = None, config: dict[str, Any] | None = None) -> str:
    """Resolve the writer identity.

    Order: explicit argument, config ``agent.name``, ``MEMORIUS_AGENT`` /
    ``MEMORIUS_WRITER`` env vars, then ``"unknown"``.
    """
    if explicit:
        return str(explicit)

    agent = (config or {}).get("agent")
    if isinstance(agent, dict) and agent.get("name"):
        return str(agent["name"])
    if isinstance(agent, str) and agent:
        return agent

    for var in ("MEMORIUS_AGENT", "MEMORIUS_WRITER"):
        value = os.environ.get(var)
        if value:
            return value
    return "unknown"


def build_provenance(
    *,
    writer: str | None = None,
    writer_key: str | None = None,
    method: str = "store",
    source: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a provenance block. Only known keys are emitted."""
    source_block = dict(source) if isinstance(source, dict) else {}
    if not source_block.get("type"):
        source_block["type"] = "unknown"

    provenance: dict[str, Any] = {
        "writer": resolve_writer(writer, config),
        "method": str(method or "store"),
        "source": source_block,
        "captured_at": datetime.now(UTC).isoformat(),
    }
    if writer_key:
        provenance["writer_key"] = str(writer_key)
    if isinstance(evidence, dict) and evidence:
        provenance["evidence"] = dict(evidence)
    return provenance


def ensure_provenance(
    metadata: dict[str, Any] | None,
    *,
    writer: str | None = None,
    writer_key: str | None = None,
    method: str = "store",
    source: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a metadata copy with ``provenance`` present.

    An explicit, non-empty provenance provided by the caller is preserved
    unchanged. Everything else gets a freshly built block.
    """
    merged = dict(metadata or {})
    existing = merged.get(PROVENANCE_KEY)
    if isinstance(existing, dict) and existing:
        merged[PROVENANCE_KEY] = json.dumps(existing, sort_keys=True)
        return merged
    if isinstance(existing, str) and existing:
        return merged
    merged[PROVENANCE_KEY] = json.dumps(
        build_provenance(
            writer=writer,
            writer_key=writer_key,
            method=method,
            source=source,
            evidence=evidence,
            config=config,
        ),
        sort_keys=True,
    )
    return merged
