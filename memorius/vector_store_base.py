"""Abstract base class for vector stores.

Defines the interface that ChromaStore and SqliteVecStore both implement.
This enables swappable backends with a single API surface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, NamedTuple


class StoredRecord(NamedTuple):
    """One stored copy of a memory.

    ``vault``/``shelf`` say where the copy is stored. ``record_vault`` and
    ``record_shelf`` come from the record itself. They can disagree: an old
    migration put several vaults in one collection, and user metadata can
    overwrite the record's values. Neither side can be trusted alone.
    """

    id: str
    vault: str
    shelf: str
    record_vault: str | None
    record_shelf: str | None

    @property
    def place(self) -> tuple[str, str]:
        return (self.vault, self.shelf)

    @property
    def is_consistent(self) -> bool:
        return self.place == (self.record_vault, self.record_shelf)


class VectorStore(ABC):
    """Abstract vector store — all backends must implement these methods."""

    @abstractmethod
    def add(self, memory: Any) -> None:
        """Add or update a memory in vector storage."""
        ...

    @abstractmethod
    def delete(self, memory_id: str, vault: str, shelf: str) -> None:
        """Delete a memory by ID within a vault/shelf."""
        ...

    @abstractmethod
    def search(
        self,
        query: str,
        vault: str | None = None,
        shelf: str | None = None,
        n_results: int = 10,
        filter_metadata: dict[str, str] | None = None,
    ) -> list:
        """Search memories by semantic similarity. Returns list of Memory objects."""
        ...

    @abstractmethod
    def get_collections(self) -> list[dict[str, str]]:
        """List all vault/shelf combos with counts."""
        ...

    def list_records(self) -> list[StoredRecord]:
        """List every stored copy of every memory, for repair.

        Passing a copy's ``id``, ``vault`` and ``shelf`` to ``delete`` must
        remove exactly that copy. Must raise, not skip, on unreadable data: a
        partial listing would make healthy memories look missing.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support repair")

    def has_vector(self, memory_id: str, vault: str, shelf: str) -> bool:
        """True if this ID has a vector at exactly (vault, shelf).

        Must raise on read errors: repair treats False as missing.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support repair")

    def add_would_replace_elsewhere(self, memory_id: str, vault: str, shelf: str) -> bool:
        """True if adding this ID at (vault, shelf) would overwrite a copy
        stored somewhere else. Only backends with one row per ID can."""
        return False

    @abstractmethod
    def count(self, vault: str | None = None, shelf: str | None = None) -> int:
        """Count memories."""
        ...

    @abstractmethod
    def get_by_ids(
        self,
        ids: list[str],
        vault: str,
        shelf: str,
        include_vectors: bool = True,
    ) -> list:
        """Fetch memories by id from a specific (vault, shelf) collection."""
        ...
