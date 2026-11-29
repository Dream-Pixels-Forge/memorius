"""Copy legacy Chroma collections into the length-prefixed naming scheme.

Legacy names (``f"{vault}_{shelf}"``, lowercased, ``-`` -> ``_``) are
ambiguous, so one collection can hold several vaults; every record is placed
by its own metadata.

Guarantees:

* Originals are never modified or deleted.
* Existing records in the new collections are never overwritten.
* Deleted memories never come back. A record is copied only if the metadata
  store still lists it, or if it was never tracked there (pre-v0.2) and its
  new collection did not exist when migration first ran. Untracked IDs are
  saved up front; they cannot be deleted through the engine.
* A collection is marked complete only after every expected ID is confirmed,
  so a failed or interrupted run resumes on the next start.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger("memorius.vector")

BATCH_SIZE = 500
LOCK_TIMEOUT_SECONDS = 60.0
_STATE_FILE = "legacy_migration.json"
_LOCK_FILE = "legacy_migration.lock"
_NEW_SCHEME_RE = re.compile(r"^v(\d{3})_(.+)_s(\d{3})_(.+)$")

# Given memory IDs, return those the metadata store still lists.
TrackedIds = Callable[[list[str]], set[str]]
Place = tuple[str, str]


def is_legacy(col: Any) -> bool:
    """True iff *col* predates the length-prefixed naming scheme."""
    if "memorius_vault" in (col.metadata or {}):
        return False
    match = _NEW_SCHEME_RE.match(col.name)
    return not (
        match
        and int(match[1]) == len(match[2])
        and int(match[3]) == len(match[4])
    )


@contextlib.contextmanager
def _migration_lock(path: Path) -> Iterator[None]:
    """Cross-process lock; SQLite releases it if the holder crashes."""
    conn = sqlite3.connect(
        str(path / _LOCK_FILE), timeout=LOCK_TIMEOUT_SECONDS, isolation_level=None
    )
    try:
        conn.execute("BEGIN EXCLUSIVE")
        yield
    finally:
        conn.close()


def _load_state(path: Path) -> dict[str, Any]:
    state_file = path / _STATE_FILE
    if not state_file.exists():
        return {}
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_state(path: Path, state: dict[str, Any]) -> None:
    """Replace the state file atomically so a crash cannot truncate it."""
    tmp = path / f"{_STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path / _STATE_FILE)


def _batches(ids: list[str]) -> Iterator[list[str]]:
    for start in range(0, len(ids), BATCH_SIZE):
        yield ids[start:start + BATCH_SIZE]


def _group_by_place(col: Any) -> tuple[dict[Place, list[str]], int]:
    """Group record IDs by (vault, shelf); also count unplaceable records."""
    groups: dict[Place, list[str]] = {}
    unplaceable = 0
    for batch in _batches(col.get(include=[])["ids"]):
        res = col.get(ids=batch, include=["metadatas"])
        for mid, meta in zip(res["ids"], res["metadatas"]):
            vault, shelf = (meta or {}).get("vault"), (meta or {}).get("shelf")
            if vault and shelf:
                groups.setdefault((vault, shelf), []).append(mid)
            else:
                unplaceable += 1
    return groups, unplaceable


def _copy_batch(source: Any, target: Any, ids: list[str]) -> None:
    """Copy the records in *ids* that *target* does not already hold."""
    present = set(target.get(ids=ids, include=[])["ids"])
    wanted = [mid for mid in ids if mid not in present]
    if not wanted:
        return
    res = source.get(ids=wanted, include=["embeddings", "documents", "metadatas"])
    target.add(
        ids=res["ids"],
        embeddings=res["embeddings"],
        documents=[doc or "" for doc in res["documents"]],
        metadatas=res["metadatas"],
    )


def _migrate_collection(
    source: Any,
    existing: set[str],
    state: dict[str, Any],
    save: Callable[[], None],
    tracked_ids: TrackedIds,
    name_for: Callable[[str, str], str],
    open_target: Callable[[str, str], Any],
) -> None:
    groups, unplaceable = _group_by_place(source)

    key = str(source.id)
    if key not in state:
        untracked: list[str] = []
        for (vault, shelf), ids in groups.items():
            if name_for(vault, shelf) in existing:
                continue
            for batch in _batches(ids):
                tracked = tracked_ids(batch)
                untracked.extend(mid for mid in batch if mid not in tracked)
        state[key] = {"name": source.name, "untracked": untracked, "complete": False}
        save()  # must be durable before any target is created
    untracked_ids = set(state[key]["untracked"])

    skipped = 0
    unconfirmed = 0
    for (vault, shelf), ids in groups.items():
        target = open_target(vault, shelf)
        for batch in _batches(ids):
            # Checked per batch so deletions made since the last run count.
            allowed = tracked_ids(batch) | untracked_ids
            wanted = [mid for mid in batch if mid in allowed]
            skipped += len(batch) - len(wanted)
            if not wanted:
                continue
            _copy_batch(source, target, wanted)
            found = set(target.get(ids=wanted, include=[])["ids"])
            unconfirmed += sum(mid not in found for mid in wanted)

    if skipped:
        logger.warning(
            "Legacy collection %s: %d record(s) not in the metadata store were "
            "not copied (deleted or unknown); they remain in the original",
            source.name, skipped,
        )
    if unplaceable or unconfirmed:
        logger.warning(
            "Legacy collection %s is not fully migrated: %d record(s) without a "
            "vault/shelf, %d not confirmed. The original stays searchable and "
            "migration will be retried on the next start",
            source.name, unplaceable, unconfirmed,
        )
        return
    state[key]["complete"] = True
    save()
    logger.info("Migrated legacy collection %s (original kept)", source.name)


def migrate(
    client: Any,
    path: Path,
    tracked_ids: TrackedIds,
    name_for: Callable[[str, str], str],
    open_target: Callable[[str, str], Any],
) -> set[str]:
    """Migrate every legacy collection.

    Never raises: failures are logged as warnings and retried on next start.

    Returns:
        Names of fully migrated originals, which must be hidden from search.
    """
    legacy = [col for col in client.list_collections() if is_legacy(col)]
    if not legacy:
        return set()

    def completed(state: dict[str, Any]) -> set[str]:
        return {
            col.name for col in legacy
            if state.get(str(col.id), {}).get("complete")
        }

    state: dict[str, Any] = {}
    try:
        state = _load_state(path)
        if len(completed(state)) == len(legacy):
            return completed(state)
        with _migration_lock(path):
            state = _load_state(path)  # another process may have finished
            for col in legacy:
                if col.name in completed(state):
                    continue
                try:
                    existing = {c.name for c in client.list_collections()}
                    _migrate_collection(
                        col, existing, state, lambda: _save_state(path, state),
                        tracked_ids, name_for, open_target,
                    )
                except Exception as exc:  # one bad collection must not block the rest  # noqa: BLE001
                    logger.warning(
                        "Legacy collection %s could not be migrated: %s. The "
                        "original is unchanged; migration will be retried on "
                        "the next start", col.name, exc,
                    )
    except Exception as exc:  # startup must survive an unreadable state file or busy lock  # noqa: BLE001
        logger.warning(
            "Legacy migration skipped (%s: %s, migration lock or state "
            "unavailable); it will be retried on the next start",
            type(exc).__name__, exc,
        )
    return completed(state)
