# Goal: Memory Integrity — provenance, conflict visibility, and supersession

- **Version**: 1.0.0
- **Mode**: Feature epic for existing application (memorius v0.9.11)
- **Trigger**: Public post comment (Mas Boy) on shared memory and provenance:
  1. When two agents write conflicting memories about the same fact, does the next reader see both provenances or only the winner?
  2. Is there a superseded state (true → replaced → readable as replaced-with-reason), or does replacement erase the earlier record?
- **Zero-Tolerance Invariant**: zero regressions in the existing 570-test suite; every new behavior lands behind a failing test first (RED → GREEN); no destructive schema change without a migration + rollback test.
- **Related issues**: created from this spec as epics A–E with step sub-issues.

---

## Ground truth at v0.9.11

| Concern | Current behavior | Evidence |
|---|---|---|
| Per-record provenance | Not implemented. No writer/source columns; free-form `metadata` only. Hooks pass `agent_name` only to diary summaries. | `memorius/meta_store.py:307-321`, `memorius/store_module.py:52-140`, `memorius/hooks/engine.py:383-399` |
| Per-agent key | Not implemented. | — |
| Conflicting writes | Each `store()` mints a new UUID. Near-duplicates (>0.92 cosine) get a `duplicate_of` tag only. No fact key, no conflict group. | `memorius/store_module.py:84-129` |
| Conflicts on read | Ranked top-N only. Contradictions surfaced only by on-demand `factcheck`, which persists a `contradicts` edge. | `memorius/search_module.py:41-80`, `memorius/factcheck.py:167-185` |
| Superseded state | Does not exist. `update()` overwrites in place; `delete()` hard-deletes. Soft `archived` flag exists but has no `replaced_by`/reason. | `memorius/store_module.py:195-308` |
| `supersedes` relation | Constant defined, never emitted. | `memorius/graph.py:27` |
| Archived in search | Semantic search does not filter `archived`. | `memorius/search_module.py` (no archived check) |
| Immutable history | No audit log, no revision chain. | — |

---

## Epic A — Provenance on every record

### Goal: Every memory carries writer, source, method, and evidence

#### Objective
Attach verifiable provenance (who wrote it, from where, by what method, with what evidence) to every memory at the point of creation and surface it on read.

#### Context
The comment's failure mode — an agent retrying on a stale memory because the claim traveled without its evidence — cannot be fixed without per-record provenance. Today the core store records identity only if the caller volunteers it.

#### Deliverables
- [ ] `provenance` object persisted in `metadata`: `writer`, `writer_key`, `source{type,session_id,transcript,url}`, `method`, `evidence{quote,span,url,captured_at,confidence}`.
- [ ] Auto-capture at all entry points: CLI (`agent` config), hooks (`event.agent_name`), MCP (`clientInfo`), REST (auth identity / `X-Agent-*`).
- [ ] Provenance included in `search`, `get`, MCP tool results, and REST responses.
- [ ] `memorius doctor`/`verify` provenance-coverage check + optional backfill for legacy rows.
- [ ] Tests: round-trip per entry point; legacy record without provenance does not crash consumers.

#### Definition of Done
- [ ] A memory stored via CLI, hook, MCP and REST each carries non-empty `writer` and `source.type`.
- [ ] `memorius search --json` includes provenance without breaking existing keys.
- [ ] `memorius doctor` reports provenance coverage as a percentage.
- [ ] Full suite passes on Python 3.11/3.12/3.13.

#### Verification Steps
1. `pytest tests/test_provenance.py -v` (new file, RED first).
2. `memorius store "probe" --vault ci && memorius search "probe" --json | jq '.results[0].metadata.provenance.writer'` returns a non-empty string.
3. `memorius doctor` shows the provenance-coverage metric.
4. `pytest -q` full suite green.

#### Anti-Drift Rules
- Do not change the public `Memory` shape beyond an additive `provenance` metadata key.
- Do not enforce/authorize on `writer_key` in this epic; attribution only.
- Do not backfill destructively; any backfill is opt-in and idempotent.

#### Estimated Effort
2–3 dev-days.

---

## Epic B — Conflict visibility

### Goal: Conflicting memories about the same fact are presented together with both provenances

#### Objective
Make write-time conflicts detectable via an optional claim identity, and present conflicts on read instead of silently returning the retrieval winner.

#### Context
Answers question 1. Both records already survive today, but the reader is not told they disagree. The goal is explicit conflict, not a hidden ranking outcome.

#### Deliverables
- [ ] Optional `claim_key` / `claim_value` in metadata; no forced schema for free-form memories.
- [ ] Write-time detection: same `claim_key` + same value → confirm; same key + different value → conflict group + `contradicts` edge with both provenances.
- [ ] Read-time grouping: `search` returns conflict groups annotated with `conflict_with` and both provenance blocks; CLI `--show-conflicts`; MCP `conflicts` block.
- [ ] `memorius conflicts [--open|--resolved]` and `memorius resolve --winner <id> --reason "..."` (loser becomes `superseded`, stays readable).
- [ ] Tests: two writers same claim → both exposed; resolve → loser marked and still fetchable.

#### Definition of Done
- [ ] Storing `claim_key=project.frontend.framework, claim_value=React` then `...=Vue` produces a conflict pair, not a silent sibling.
- [ ] `memorius conflicts` lists the pair with both writer identities.
- [ ] `memorius resolve --winner <react-id> --reason "design decision"` marks the Vue record `superseded`, keeps it retrievable, and emits a `supersedes` edge.
- [ ] Default search surfaces the conflict annotation when both match the query.

#### Verification Steps
1. `pytest tests/test_conflict_visibility.py -v` (RED first).
2. Store two conflicting claims; run `memorius conflicts`; assert both ids and both writers.
3. Resolve; run `memorius get <loser>`; assert `status=superseded`, `supersede_reason` set.
4. `pytest -q` green.

#### Anti-Drift Rules
- `claim_key` is opt-in; do not retro-detect claims across legacy data.
- Do not auto-pick a winner. Resolution is always explicit.
- Do not reuse `duplicate_of` for conflicts; it means near-duplicate, not disagreement.

#### Estimated Effort
3–4 dev-days.

---

## Epic C — First-class supersession and history

### Goal: A replaced memory stays readable as replaced, with a reason and a link to its replacement

#### Objective
Introduce an explicit memory status (`active | superseded | retracted | archived`), a replacement link, a reason, and a revision/audit history so replacement never erases the earlier record.

#### Context
Answers question 2. Today `update()` overwrites content in place and `delete()` erases; the only trace is consolidation's `consolidated_from` metadata.

#### Deliverables
- [ ] Schema migration: `status`, `superseded_by`, `supersede_reason`, `revision_of` on `memory_meta` (+ index), backward compatible.
- [ ] `update()` becomes revision-safe (new revision or `memory_revisions` row); `memorius history <id>` prints the chain.
- [ ] `delete` defaults to soft (archive/supersede); `--hard` explicit and guarded.
- [ ] Search excludes inactive memories by default; `--include-inactive` shows them labeled.
- [ ] Consolidation marks originals `superseded` with `superseded_by=<insight>` and `reason="consolidated"`, emits `supersedes` edges.
- [ ] Append-only `memory_events` audit log (actor, action, before/after hash, timestamp).
- [ ] Tests: supersede chain, history order, search exclusion, hard-delete guard.

#### Definition of Done
- [ ] `update` keeps the previous content retrievable via `memorius history`.
- [ ] `memorius get <old-id>` shows `status=superseded` and `superseded_by`.
- [ ] Default search never returns `archived`/`superseded`/`retracted`; `--include-inactive` does, with labels.
- [ ] Consolidation run leaves originals readable and marked.
- [ ] `memory_events` has one row per mutation with a non-null actor.

#### Verification Steps
1. `pytest tests/test_supersession.py tests/test_memory_history.py -v` (RED first).
2. Store, update, then `memorius history <id>` shows two revisions.
3. `memorius search "old text"` excludes the superseded record; add `--include-inactive` to see it.
4. `pytest -q` green.

#### Anti-Drift Rules
- Migration must be reversible or snapshot-backed; prove rollback in a test.
- Do not change default search semantics beyond excluding inactive records (the documented fix).
- Do not delete legacy rows during migration.

#### Estimated Effort
4–5 dev-days.

---

## Epic D — Durable and idempotent writes

#### Goal: Vector and metadata stores stay consistent, and mutations are safe to retry

#### Objective
Prevent vector/meta drift and duplicate work by making cross-store writes transactional or outbox-backed, and consolidation idempotent with mandatory snapshots.

#### Context
Repair exists as a remedy but drift should not be the normal failure mode. Non-idempotent consolidation risks duplicate insights on retry.

#### Deliverables
- [ ] Cross-store write path with rollback/outbox and a compensating repair.
- [ ] Consolidation idempotency key + job-state table; always snapshot before mutation.
- [ ] `doctor`/`repair` checks for provenance, conflicts and inactive consistency.
- [ ] Metrics: `memorius_provenance_coverage`, `memorius_conflicts_open`, `memorius_superseded_total`.

#### Definition of Done
- [ ] A forced vector-store failure leaves meta and vector consistent after the compensating step.
- [ ] Running consolidation twice with the same input produces one insight (idempotent).
- [ ] Snapshot exists for every consolidation that mutates.
- [ ] Metrics are exposed on `/metrics`.

#### Verification Steps
1. `pytest tests/test_store_transaction.py tests/test_consolidation_idempotency.py -v` (RED first).
2. Inject a vector failure; assert `doctor` reports in-sync after recovery.
3. Run consolidation twice; assert identical insight count.
4. `curl -s localhost:8912/metrics | grep memorius_provenance_coverage`.

#### Anti-Drift Rules
- Do not introduce a new datastore; outbox lives in SQLite.
- Do not make repair automatic by default; keep it explicit.

#### Estimated Effort
3–4 dev-days.

---

## Epic E — Release and ops debt

### Goal: Close the supply-chain and operational gaps that surround the integrity work

#### Objective
Add SBOM/signing/scanning, a coverage gate, MCP rate limiting, log redaction, and MCP idempotency parity so the integrity features ship on a hardened base.

#### Deliverables
- [ ] `release.yml`: SBOM generation, Cosign image signing, Trivy scan.
- [ ] CI coverage threshold gate.
- [ ] MCP rate limiting mirroring REST.
- [ ] Secret redaction in JSON logs.
- [ ] MCP/CLI idempotency parity for mutating tools.

#### Definition of Done
- [ ] Release workflow produces and attaches an SBOM and a signature.
- [ ] CI fails below the coverage threshold.
- [ ] MCP rate limiter rejects over-limit calls with a structured error.
- [ ] A log-capture test proves `Authorization` and API keys are redacted.
- [ ] Retrying an MCP mutation with the same idempotency key is a no-op.

#### Verification Steps
1. `pytest tests/test_mcp_rate_limit.py tests/test_log_redaction.py -v`.
2. `act`/CI dry run of `release.yml` shows SBOM + signing steps.
3. `pytest --cov` fails below threshold in a negative-control test.
4. Inspect MCP idempotency replay test output.

#### Anti-Drift Rules
- Supply-chain changes must not break the existing release contract tests.
- Rate limiting must not affect loopback health checks.

#### Estimated Effort
2–3 dev-days.

---

## Issue mapping

| Epic | Issue | Steps | Priority |
|---|---|---|---|
| A. Provenance | #124 | #125 capture · #126 surface + redaction · #127 doctor coverage | high |
| B. Conflict visibility | #128 | #129 claim identity + write detection · #130 read grouping · #131 conflicts/resolve CLI · #132 tests | high |
| C. Supersession + history | #133 | #134 status schema · #135 revision-safe update + history · #136 search exclude inactive · #137 consolidation supersede · #138 audit log | high |
| D. Durability | #139 | #140 cross-store outbox · #141 consolidation idempotency · #142 verify checks · #143 metrics | medium |
| E. Ops | #144 | #145 SBOM/Cosign/Trivy · #146 coverage gate · #147 MCP rate limit · #148 log redaction · #149 MCP idempotency | medium |

## Execution order

1. A1 → A2 → B1 → B2 → B3 (answers the comment first).
2. C1 → C3 → C2 → C4 → C5 (supersession + the archived-search fix).
3. D1 → D2 → D3 → D4.
4. E1 → E3 → E4 → E2 → E5.

Every step: goal-writer spec → RED test → GREEN → full suite → PR `Closes #N` → CI green → squash merge. Independent `goal-met` audit before "done".
