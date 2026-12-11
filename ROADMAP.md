# Roadmap

Memorius is a local-first memory vault. This page tracks the work that turns
"memory" into **memory you can trust**: every record knows where it came from,
disagreements are visible, and a replaced memory stays readable.

## Shipped today (v0.9.11)

- Hierarchical vault, semantic search, hybrid BM25 + vector retrieval, reranking.
- Knowledge graph with typed, temporal edges (`t1 valid`, `t invalid`).
- `factcheck` contradiction detection with persisted `contradicts` edges.
- Consolidation with `consolidated_from` / `source_ids` provenance on the new record.
- Soft `archived` flag, TTL expiry, decay and reinforcement.
- Loopback-only REST + MCP, optional API key, MCP destructive-tool token.

## Not shipped yet — and we are saying so

Two questions came up in public review, and the honest answer today is:

1. **Conflicting writes.** Both records survive, but there is no fact key and no
   conflict group. The reader gets retrieval ranking, not "here are both claims
   with both provenances". A conflict is only labelled when you explicitly run
   `factcheck`.
2. **Supersession.** There is no first-class `superseded` state. `update()`
   overwrites in place, `delete()` is a hard delete, and the soft `archived`
   flag has no `replaced_by` or reason. The `supersedes` graph relation is
   declared but never emitted.

Likewise, **per-agent keys and automatic per-record provenance are not in the
core store today** — writer identity exists only when the caller supplies it in
metadata.

## Planned: Memory Integrity epic

| Epic | Outcome |
|---|---|
| A. Provenance | Every record carries writer, source, method and evidence; surfaced on read. |
| B. Conflict visibility | Optional `claim_key`; conflicting claims are grouped and shown with both provenances; explicit `resolve --winner --reason`. |
| C. Supersession + history | `active / superseded / retracted / archived`, `superseded_by`, reason, revision chain, append-only audit log. Inactive records excluded from default search. |
| D. Durability | Cross-store outbox, idempotent consolidation, integrity checks and metrics. |
| E. Ops | SBOM + Cosign + Trivy, coverage gate, MCP rate limiting, log redaction, MCP idempotency. |

Full specification and TDD acceptance criteria:
[`dev-notes/GOAL-memory-integrity.md`](dev-notes/GOAL-memory-integrity.md).

## Design commitments

- **No silent winner.** A conflict is never resolved by ranking.
- **No erased evidence.** Replacement marks the old record, it does not delete it.
- **No claim without provenance.** New records carry who/where/how by default.

Track progress in the repository issues labelled `memory-integrity`.
