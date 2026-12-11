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
        from memorius.provenance import provenance_for_output

        d = {
            "id": self.id,
            "vault": self.vault,
            "shelf": self.shelf,
            "folder": self.folder,
            "note": self.note,
            "content": self.content,
            "metadata": self.metadata,
            "provenance": provenance_for_output(
                self.metadata, redact_evidence=redact_evidence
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
