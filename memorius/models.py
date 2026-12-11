"""Shared data models for memorius."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Memory:
    """A single memory item stored in a note."""
    id: str
    vault: str
    shelf: str
    folder: str
    note: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    vector: list[float] | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self, *, redact_evidence: bool = False) -> dict[str, Any]:
        import json

        from memorius.provenance import provenance_for_output

        metadata = self.metadata
        if redact_evidence:
            # Do not mutate the live memory: redact the convenience block and
            # the raw JSON string echoed under ``metadata``.
            metadata = dict(self.metadata or {})
            if "provenance" in metadata:
                metadata["provenance"] = json.dumps(
                    provenance_for_output(self.metadata, redact_evidence=True),
                    sort_keys=True,
                )
        d = {
            "id": self.id,
            "vault": self.vault,
            "shelf": self.shelf,
            "folder": self.folder,
            "note": self.note,
            "content": self.content,
            "metadata": metadata,
            "provenance": provenance_for_output(
                metadata, redact_evidence=False
            ),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.vector is not None:
            # Convert numpy arrays to plain lists for JSON serialization
            try:
                import numpy as np
                if isinstance(self.vector, np.ndarray):
                    d["vector"] = self.vector.tolist()
                else:
                    d["vector"] = self.vector
            except ImportError:
                d["vector"] = self.vector
        return d
