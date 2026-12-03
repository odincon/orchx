# OrchX Invariants Checklist

[← Back to README](../../README.md) · **English** | [简体中文](../zh/INVARIANTS.md) | [日本語](../ja/INVARIANTS.md)

> Purpose: Core acceptance criteria for OrchX as a deterministic multi-agent orchestration harness. Any implementation aiming to borrow from or rebuild a similar constraint system can audit itself against these invariants row by row.
> Usage: For every row below, only one of three answers is accepted: **where it lives** (the concrete file or mechanism), **why it isn't needed** (proof that the failure mode cannot occur in the target system), or **not yet covered** (explicitly logged as technical debt). Silent skipping is not permitted.
> Empirical backing: Across runtime logs of 892 historical task cards from a real-world large full-stack project, 97.8% of 496 structured failure packets were classified as boundary/sync-back/evidence blocks and 0.6% as non-zero provider exits; the system supported a full-stack refactoring removing 34,080 net lines on the frontend and adding 32,218 net lines on the backend without breaking user interactions (see [RUNTIME_MECHANICS.md](RUNTIME_MECHANICS.md)).

## A. Runtime Invariants (R1–R8)

| # | Invariant | Failure Mode Prevented | Consequence if Violated | OrchX Implementation |
|---|---|---|---|---|
| R1 | Executors only operate inside isolated workspaces | Multiple executors overwriting each other | Main working tree corruption under parallelism | `isolated_workspace.prepare_workspace` |
| R2 | Compare baseline hashes file-by-file before sync-back | Silently overwriting another task's changes | Loss of work from parallel branches | `build_base_hashes` + `sync_back` |
| R3 | Out-of-scope edits are never auto-approved | Unauthorized edits to unrelated modules | Boundary collapse and runaway coupling | `isolated_scope_violations` |
| R4 | Strict artifacts cannot be deleted | Deleting tests or evidence to pass gates | Gates become bypassable by the executor itself | `strict_artifact_delete_changes` |
| R5 | Task fences block stale sync-backs | Superseded task finishing late and writing back stale results | Rollback of already-completed work | `capture_task_fence` / `validate_task_fence` |
| R6 | Workspace metadata is signed | Tampering with metadata to forge success | Broken audit chain | `sign_metadata` |
| R7 | Source workspace materialization is locked | Concurrent `git worktree add` collisions | Git index corruption | `source_workspace_lock` |
| R8 | Parallelism degrades to 1 when isolation is disabled | Concurrent writes on a shared working tree | Same as R1 | `effective_worker_parallel` |

## B. Methodology Invariants (M1–M9)

| # | Invariant | Failure Mode Prevented | Consequence if Violated |
|---|---|---|---|
| M1 | **Self-reports are not evidence**: Separate `status`, `verify_status`, and `evidence`, with evidence produced outside the executor | False completion | Low-quality changes land in the codebase |
| M2 | **Contracts before dispatch**: Tasks missing boundary or acceptance fields cannot be dispatched | Unattributable failures and unsafe parallelism | Conflicts and rework |
| M3 | **Structured landing for every failure**: Typed failure reasons, scope-expansion request objects, fences, and signatures | Failures explained away in natural language | Same root causes recur endlessly |
| M4 | **Stop rules & circuit breakers**: Stop on critical convergence, same-cause circuit breaking, time budgets, and retry caps | Scope creep and infinite loops | Budget and time burned out |
| M5 | **Separate read-only review from binding decisions**: Reviewers never modify code; findings do not become task cards without explicit adjudication | Reviewers self-editing; findings turning directly into tasks | Dual systems and unauthorized action |
| M6 | **Deliverable policy**: Docs-only changes do not count as complete; behavioral evidence is required | Governance spinning with zero product output | Multiple cycles with no user-visible progress |
| M7 | **Reuse before creating, positioning docs to prevent drift, role-scoped context packaging** | Duplicate implementations and autopilot drifting off vision | Parallel implementations and architectural drift |
| M8 | **Testable harness**: Deterministic mock executors, `preflight`, `doctor`, startup evidence, and ready handshakes | Only being able to test protocols by burning real model quota | Protocol bugs surface in production |
| M9 | **Append-only event chain & explicit decisions**: Sequenced, hash-chained ledger with one record per adjudication | Rewritten history and untraceable decisions | Audits cannot be replayed |

## C. One-Sentence Summary

Quality isn't reviewed in—these boundary mechanisms make low-quality changes physically impossible to land.
