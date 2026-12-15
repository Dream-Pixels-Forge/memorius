"""ChromaDB vector store for memorius.

Handles semantic embedding, storage, and similarity search.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from memorius.embeddings import EmbeddingProvider
from memorius.vector_store_base import StoredRecord, VectorStore

logger = logging.getLogger("memorius.vector")


# Chroma binds one SQL variable per record when it reads metadata, and SQLite
# allows 32,766, so larger collections must be read in pages.
_LIST_PAGE_SIZE = 5000

_ALLOWED_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


def _is_new_scheme(name: str) -> bool:
    """True iff `name` follows the v<N>_<vault>_s<N>_<shelf> scheme."""
    if not name or name[0] != "v":
        return False
    rest = name[1:]
    i = 0
    while i < len(rest) and rest[i].isdigit():
        i += 1
    return not (i == 0 or i >= len(rest) or rest[i] != "_")


# ── Retry helpers ────────────────────────────────────────────────────────────

def _retry(fn, max_retries: int = 3, base_delay: float = 0.1, exceptions: tuple = (Exception,)):
    """Retry a function with exponential backoff."""
    last_exc = None
    for attempt in range(max_retries):
        try:
            return fn()
        except exceptions as e:
            last_exc = e
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                logger.debug("Retry %d/%d after %.1fs: %s", attempt + 1, max_retries, delay, e)
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


class ChromaStore(VectorStore):
    """Vector store backed by ChromaDB."""

    def __init__(self, path: Path, embedding_provider: EmbeddingProvider, config: dict | None = None):
        self._path = path
        self._embed = embedding_provider
        self._config = config or {}
        self._client = None  # lazy
        self._collections: dict[str, Any] = {}

    # Chroma keeps a segment reader (about four descriptors) per collection this
    # process has read or written, and nothing in this class releases them:
    # neither a cache bound, `clear_system_cache()`, nor rebuilding the client
    # (measured — dropping the client while another one is created leaks a System
    # and keeps every descriptor). Chroma 1.x therefore caps descriptors only by
    # restarting the process, which is what `memorius serve` is for. The cache
    # below is bounded for its own sake: it keeps Python object growth flat and
    # gives a defined reopen path.
    MAX_CACHED_COLLECTIONS = 64

    def _cache_collection(self, name: str, col: Any) -> None:
        """Remember an open collection, evicting the least recently added."""
        self._collections.pop(name, None)  # re-insert so insertion order is recency
        self._collections[name] = col
        while len(self._collections) > self.MAX_CACHED_COLLECTIONS:
            del self._collections[next(iter(self._collections))]

    def _open_collection(self, name: str) -> Any | None:
        """Return a cached collection, or open it by name.

        Eviction is only safe because of this reopen: search and count used to
        read the cache directly and skip a collection it did not hold, which
        would have hidden results.
        """
        col = self._collections.get(name)
        if col is not None:
            return col
        try:
            col = self._lazy_client().get_collection(name)
        except Exception:  # best-effort: a missing collection is a skip, not a crash  # noqa: BLE001
            return None
        self._cache_collection(name, col)
        return col

    def _lazy_client(self):
        if self._client is not None:
            return self._client
        import chromadb
        self._path.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(
            path=str(self._path),
        )
        try:
            self._migrate_legacy_collections(self._client)
        except Exception:  # best-effort: legacy migration failure should not block client init  # noqa: BLE001
            logger.debug("Legacy collection migration failed (best-effort)")
        return self._client

    def _collection_name(self, vault: str, shelf: str) -> str:
        """Bijective, length-safe ChromaDB collection name for (vault, shelf)."""
        name = f"v{len(vault):03d}_{vault}_s{len(shelf):03d}_{shelf}"
        if len(name) > 63 or not _ALLOWED_NAME_RE.match(name):
            name = f"ms_{hashlib.sha1(f'{vault}|{shelf}'.encode()).hexdigest()[:20]}"
        return name

    def _collection(self, vault: str, shelf: str, create: bool = True):
        """Get or create a collection."""
        name = self._collection_name(vault, shelf)
        col = self._collections.get(name)
        if col is not None:
            return col
        client = self._lazy_client()
        try:
            col = client.get_collection(name)
        except Exception:  # best-effort: collection doesn't exist — will create below  # noqa: BLE001
            if not create:
                return None
            # Base metadata — identical to the pre-optimization format so
            # collections stay compatible across ChromaDB versions.
            metadata: dict[str, Any] = {
                "hnsw:space": "cosine",
                "memorius_vault": vault,
                "memorius_shelf": shelf,
            }
            # Optional HNSW tuning — emitted only when explicitly enabled,
            # using ChromaDB's documented legacy parameter keys
            # (hnsw:construction_ef / hnsw:M / hnsw:search_ef).
            opt = (self._config or {}).get("vector_optimization", {})
            if opt.get("enable_hnsw_optimization", False):
                if opt.get("hnsw_ef_construction") is not None:
                    metadata["hnsw:construction_ef"] = int(opt["hnsw_ef_construction"])
                if opt.get("hnsw_max_m") is not None:
                    metadata["hnsw:M"] = int(opt["hnsw_max_m"])
                if opt.get("hnsw_ef_search") is not None:
                    metadata["hnsw:search_ef"] = int(opt["hnsw_ef_search"])
            col = client.create_collection(
                name,
                get_or_create=True,
                metadata=metadata,
            )
        self._cache_collection(name, col)
        return col

    def add(self, memory):
        """Add or update a memory in vector storage."""
        collection: Any = self._collection(memory.vault, memory.shelf)
        now = datetime.now(UTC).isoformat()
        if not memory.created_at:
            memory.created_at = now
        memory.updated_at = now

        metadata = {
            "vault": memory.vault,
            "shelf": memory.shelf,
            "folder": memory.folder,
            "note": memory.note,
            "content": memory.content[:500],
            "created_at": memory.created_at,
            "updated_at": memory.updated_at,
            **memory.metadata,
        }

        if memory.vector is None:
            vectors = self._embed.embed([memory.content])
            memory.vector = vectors[0]

        def _upsert():
            collection.upsert(
                ids=[memory.id],
                embeddings=[memory.vector],
                metadatas=[metadata],
                documents=[memory.content],
            )

        _retry(_upsert)

    def delete(self, memory_id: str, vault: str, shelf: str):
        """Delete a memory by ID."""
        collection = self._collection(vault, shelf)
        assert collection is not None
        collection.delete(ids=[memory_id])

    def search(
        self,
        query: str,
        vault: str | None = None,
        shelf: str | None = None,
        n_results: int = 10,
        filter_metadata: dict[str, str] | None = None,
    ) -> list:
        """Search memories by semantic similarity."""
        from memorius.models import Memory

        query_vector = self._embed.embed([query])[0]

        collections_to_search = self._resolve_collections(vault, shelf)
        results: list[Memory] = []
        distances: list[float] = []

        for col_name in collections_to_search:
            col = self._open_collection(col_name)
            if col is None:
                continue
            col_q = col
            try:
                where = filter_metadata or None
                res = _retry(lambda col_q=col_q, where=where: col_q.query(
                    query_embeddings=[query_vector],
                    n_results=n_results,
                    where=where,
                    include=["embeddings", "documents", "metadatas", "distances"],
                ))
            except Exception:  # best-effort: ChromaDB query failure after retries — skip this collection  # noqa: BLE001
                logger.debug("ChromaDB query failed for collection %s after retries, skipping", col_name)
                continue

            if not res["ids"] or not res["ids"][0]:
                continue

            dist_list = (res.get("distances") or [[None] * len(res["ids"][0])])[0]
            for i, doc_id in enumerate(res["ids"][0]):
                meta = (res["metadatas"] or [{}])[0][i] if res.get("metadatas") else {}
                mem = Memory(
                    id=doc_id,
                    vault=meta.get("vault", vault or ""),
                    shelf=meta.get("shelf", shelf or ""),
                    folder=meta.get("folder", ""),
                    note=meta.get("note", ""),
                    content=res["documents"][0][i] if res.get("documents") else "",
                    metadata={k: v for k, v in meta.items() if k not in (
                        "vault", "shelf", "folder", "note", "content",
                        "created_at", "updated_at",
                    )},
                    created_at=meta.get("created_at", ""),
                    updated_at=meta.get("updated_at", ""),
                    vector=res["embeddings"][0][i] if res.get("embeddings") else None,
                )
                raw_dist = dist_list[i] if i < len(dist_list) else None
                if raw_dist is None:
                    raw_dist = 0.0
                mem.metadata["__distance__"] = float(raw_dist)
                results.append(mem)
                distances.append(float(raw_dist))

        if not results:
            return results
        # Merge across collections by ascending cosine distance, then truncate.
        paired = sorted(zip(distances, results), key=lambda x: x[0])
        return [m for _, m in paired[:n_results]]

    def _resolve_collections(self, vault: str | None, shelf: str | None) -> list[str]:
        """Resolve collections to search based on filters."""
        if vault and shelf:
            if self._collection(vault, shelf, create=False) is None:
                return []
            return [self._collection_name(vault, shelf)]

        # Names must come from ChromaDB, not from the cache: the cache is bounded
        # and also only holds collections this process has touched, so reading it
        # here would hide collections written by another process or evicted from
        # the cache.
        try:
            names = [col.name for col in self._lazy_client().list_collections()]
        except Exception:  # best-effort: fall back to whatever is cached  # noqa: BLE001
            logger.debug("Failed to list collections from ChromaDB")
            names = list(self._collections.keys())
        if vault:
            prefix = f"v{len(vault):03d}_{vault}_s"
            return [n for n in names if n.startswith(prefix)]
        return names

    def get_collections(self) -> list[dict[str, str]]:
        """List all collections (vault_shelf combos) with counts."""
        client = self._lazy_client()
        collections = client.list_collections()
        result = []
        for col in collections:
            name = col.name
            count = col.count()
            meta = col.metadata or {}
            vault = meta.get("memorius_vault")
            shelf = meta.get("memorius_shelf")
            if vault is None or shelf is None:
                # Legacy best-effort split for unmigrated collections.
                if "_" in name:
                    vault_part, shelf_part = name.split("_", 1)
                    vault, shelf = vault_part, shelf_part
                else:
                    vault, shelf = name, ""
            result.append({"vault": vault, "shelf": shelf, "count": count})
        return result

    def has_vector(self, memory_id: str, vault: str, shelf: str) -> bool:
        """See base class. Doesn't use ``_collection``/``get_by_ids``, which
        treat read errors as "not found"."""
        name = self._collection_name(vault, shelf)
        client = self._lazy_client()
        if name not in {col.name for col in client.list_collections()}:
            return False
        return bool(client.get_collection(name).get(ids=[memory_id], include=[])["ids"])

    def list_records(self) -> list[StoredRecord]:
        """See base class. Legacy-named collections (no ``memorius_vault``)
        are excluded: they may be a user's only copy of old memories."""
        records: list[StoredRecord] = []
        for col in self._lazy_client().list_collections():
            label = col.metadata or {}
            if "memorius_vault" not in label or "memorius_shelf" not in label:
                continue
            # IDs come from a single read, so writes between pages can't drop
            # a record that was already there. Records added later are not
            # listed; repair re-checks before calling anything missing. A
            # record whose details are gone by its page gets none, so it
            # can't be deleted as an orphan.
            ids = col.get(include=[])["ids"]
            details: dict[str, Any] = {}
            for start in range(0, len(ids), _LIST_PAGE_SIZE):
                res = col.get(
                    ids=ids[start:start + _LIST_PAGE_SIZE], include=["metadatas"],
                )
                details.update(zip(res["ids"], res["metadatas"] or [], strict=True))
            for mid in ids:
                own = cast(dict[str, Any], details.get(mid) or {})
                records.append(StoredRecord(
                    mid,
                    cast(str, label["memorius_vault"]),
                    cast(str, label["memorius_shelf"]),
                    own.get("vault"),
                    own.get("shelf"),
                ))
        return records

    def count(self, vault: str | None = None, shelf: str | None = None) -> int:
        """Count memories."""
        total = 0
        for col_name in self._resolve_collections(vault, shelf):
            col = self._open_collection(col_name)
            if col:
                total += col.count()
        return total

    def get_by_ids(
        self,
        ids: list[str],
        vault: str,
        shelf: str,
        include_vectors: bool = True,
    ) -> list:
        """Fetch memories by id from a specific (vault, shelf) collection."""
        from memorius.models import Memory

        if not ids:
            return []
        col = self._collection(vault, shelf, create=False)
        if col is None:
            return []
        include = ["documents", "metadatas"]
        if include_vectors:
            include.append("embeddings")
        try:
            res = _retry(lambda: col.get(ids=ids, include=cast(Any, include)))
        except Exception:  # best-effort: ChromaDB get failure — return empty list  # noqa: BLE001
            logger.debug("ChromaDB get_by_ids failed for (%s,%s)", vault, shelf)
            return []
        out: list[Memory] = []
        ids_out = res.get("ids") or []
        docs = res.get("documents") or []
        metas = res.get("metadatas") or []
        embs = res.get("embeddings")
        if embs is None:
            embs = []
        for i, doc_id in enumerate(ids_out):
            meta = metas[i] if i < len(metas) else {}
            doc = docs[i] if i < len(docs) else ""
            vec = cast(list[float] | None, embs[i] if (include_vectors and i < len(embs)) else None)
            out.append(Memory(
                id=doc_id,
                vault=cast(str, meta.get("vault", vault)),
                shelf=cast(str, meta.get("shelf", shelf)),
                folder=cast(str, meta.get("folder", "")),
                note=cast(str, meta.get("note", "")),
                content=doc,
                metadata={k: v for k, v in meta.items() if k not in (
                    "vault", "shelf", "folder", "note", "content",
                    "created_at", "updated_at",
                )},
                created_at=cast(str, meta.get("created_at", "")),
                updated_at=cast(str, meta.get("updated_at", "")),
                vector=vec,
            ))
        return out

    def _migrate_legacy_collections(self, client):
        """One-time, idempotent migration of legacy collection names to the
        new length-safe scheme.

        Recovers (vault, shelf) from the first record's metadata when
        possible; leaves unrecoverable legacy collections untouched.
        On every startup this is a no-op for collections already using the
        new naming scheme (or carrying the ``memorius_vault`` metadata key).
        """
        migrated = 0
        skipped = 0
        for col in list(client.list_collections()):
            name = col.name
            meta = col.metadata or {}
            if _is_new_scheme(name) or "memorius_vault" in meta:
                continue
            try:
                count = col.count()
            except Exception:  # best-effort: collection count unreadable — skip  # noqa: BLE001
                skipped += 1
                continue
            probe = self._probe_collection_meta(col)
            if probe is None:
                skipped += 1
                continue
            vault, shelf = probe
            new_name = self._collection_name(vault, shelf)
            if new_name == name:
                continue
            try:
                client.get_collection(new_name)
                skipped += 1
                continue
            except Exception:  # best-effort: target collection already exists — skip this one  # noqa: BLE001, S110
                pass
            if self._migrate_single_collection(client, col, new_name, vault, shelf, count):
                self._try_delete_old_collection(client, name)
                self._cache_collection(
                    new_name,
                    self._collections.pop(name, None) or client.get_collection(new_name),
                )
                migrated += 1
            else:
                skipped += 1
        if migrated or skipped:
            logger.debug(
                "Legacy collection migration: %d migrated, %d skipped",
                migrated, skipped,
            )

    def _probe_collection_meta(self, col) -> tuple[str, str] | None:
        """Extract (vault, shelf) from the first record in *col*.

        Returns ``None`` when the metadata is missing or unreadable.
        """
        try:
            probe = col.get(limit=1, include=["metadatas"])
            probe_metas = probe.get("metadatas") or []
            if not probe_metas:
                return None
            first_meta = probe_metas[0] or {}
            vault = first_meta.get("vault")
            shelf = first_meta.get("shelf")
            if not vault or not shelf:
                return None
            return vault, shelf
        except Exception:  # best-effort: metadata probe failed — cannot recover vault/shelf  # noqa: BLE001
            return None

    def _migrate_single_collection(
        self, client, col, new_name: str, vault: str, shelf: str, count: int,
    ) -> bool:
        """Copy all records from *col* into a new-collection named *new_name*.

        Returns ``True`` on success, ``False`` on failure (logged at DEBUG).
        """
        try:
            new_col = client.create_collection(
                new_name,
                get_or_create=True,
                metadata={
                    "hnsw:space": "cosine",
                    "memorius_vault": vault,
                    "memorius_shelf": shelf,
                },
            )
            payload = _retry(lambda: col.get(
                limit=count,
                include=["embeddings", "documents", "metadatas"],
            ))
            ids = payload.get("ids") or []
            if not ids:
                return False
            embs_in = payload.get("embeddings") or []
            docs_in = payload.get("documents") or []
            metas_in = payload.get("metadatas") or []
            new_col.upsert(
                ids=ids,
                embeddings=embs_in,
                documents=docs_in,
                metadatas=metas_in,
            )
            return True
        except Exception as e:  # best-effort: single collection migration failure — skip, continue  # noqa: BLE001
            logger.debug("Legacy collection migration failed for %s: %s", col.name, e)
            return False

    def _try_delete_old_collection(self, client, name: str) -> None:
        """Best-effort deletion of a legacy collection after migration."""
        try:
            client.delete_collection(name)
        except Exception:  # best-effort: old collection deletion failure — non-critical  # noqa: BLE001, S110
            pass
