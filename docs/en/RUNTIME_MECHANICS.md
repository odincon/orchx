# OrchX Runtime Mechanics and Invariants

[← Back to README](../../README.md) · **English** | [简体中文](../zh/RUNTIME_MECHANICS.md) | [日本語](../ja/RUNTIME_MECHANICS.md)

> Note: This document is compiled from a full reading of `src/orchx` alongside complete execution measurements across 892 historical task cards from a real-world large full-stack project (project identifiers redacted).
> Scope: Explains **how OrchX actually operates**, **which mechanisms are non-negotiable invariants**, and **the real costs and bottlenecks observed over long-running production use**.

---

## 1. Code Map

The `src/orchx` core backend comprises roughly 40,000+ lines of pure Python standard library code, organized into the following subsystems:

| Subsystem | Responsibility |
|---|---|
| `supervision` | Supervision, phase audits, landing audits, global review, change-request remediation, autopilot, process cleanup |
| `execution` | Workspace isolation, dispatch, controlled sync-back, failure packets, preflight, provider adapters, intervention delivery |
| `monitoring` | Runtime observability, HTTP/SSE monitoring server, board view-model |
| `state` | Task/worker/event state repositories and read-only indexes |
| `cli` | CLI command surface and output formatting |
| `planning` | Task card parsing, registration, lane planning, rule-template architect, module ownership |
| `domains` | Domain contracts, events, and acceptance check models |
| `policy` | Approval gates, permissions, scope guards, module dependency & ownership policies |
| `knowledge` | Shadow dependency index, context refs, knowledge retrieval |
| `runtime` | Worker trace tee and event stream persistence |
| `tools` | Advisory tool registry and deterministic mock agent harness |
| `prompts` | Worker prompt templates and marker contracts |
| `config` | Configuration loading and schema validation |
| `shared` | Shared utilities and log/API redaction |

**Structural fact**: `supervision` + `monitoring` contains roughly **70%** more code than `execution`.
More than half of OrchX is dedicated to **supervising execution** rather than execution itself. That is deliberate—and the direct reason it is "heavy on constraints, yet steady."

---

## 2. Core Abstractions

### 2.1 Task Card Contract

Defined in `src/orchx/planning/task_contract.py`:

```python
DISPATCH_TASK_CONTRACT_FIELDS = [
    "task_kind", "owner_domain", "module_owner",   # ownership
    "goal",                                        # objective
    "write_scope", "forbidden_scope",              # boundaries ← foundation of the parallel model
    "input_contracts", "output_contracts",         # interfaces
    "affected_tests", "acceptance",                # verification
]
```

Missing fields → `task_contract_status()` returns `contract_fields_missing` → task cannot be dispatched.
Exception: tasks flagged `legacy_readonly` bypass write-contract validation (`task_is_legacy_readonly`).

`write_scope` / `forbidden_scope` turn "which files is this worker allowed to touch" into a machine-checkable assertion. **Every downstream isolation and sync-back mechanism rests on these two fields.**

### 2.2 Three Orthogonal State Machines

Defined in `src/orchx/state/statuses.py`:

```text
TaskStatus       draft → pending → ready → claimed → in_progress → running
                 → review → verified → merged
                 ↘ blocked / failed / rejected / superseded

VerifyStatus     unknown → pending → changes_requested → verified / pass / fail
                 ↘ control_plane_blocked          ← separates "code bug" from "platform failure"

LifecycleStatus  spawning → trust_required → tool_permission_required
                 → ready_for_prompt → prompt_sent → prompt_accepted
                 → running → finished / stale_finish / failed
```

`LifecycleStatus` is the most consequential of the three: it breaks "did the model process start," "did it get tool permission," and "was the prompt accepted" into separate states, allowing OrchX to distinguish **"the AI got it wrong"** from **"the AI never actually ran."**

Field data backs up the value of this design: out of 496 failure packets, genuine `worker_provider_exit_nonzero` events accounted for only **3 (0.6%)**.

### 2.3 Provider Neutrality

`src/orchx/execution/worker_provider.py` abstracts external CLI model providers (such as Codex, Claude, local models, etc.). Swapping models requires no orchestration changes, failures remain attributable to a specific provider, and approval/completion logic never depends on any model vendor.

---

## 3. Execution and Controlled Sync-Back Pipeline

```text
Task Card contract validation
        ↓
capture_task_fence            isolated_workspace.py       snapshot task fence
        ↓
prepare_workspace             isolated_workspace.py       acquire source workspace lock
  └─ materialize_git_worktree isolated_workspace.py       materialize git worktree
  └─ apply_dependency_mounts  isolated_workspace.py       optional mounts (node_modules/.venv, etc.)
        ↓
build_base_hashes             isolated_workspace.py       baseline hashes inside write_scope
        ↓
boundary tiering              boundary.py                 four-tier sandbox strength
        ↓
Provider execution                                        worker operates inside isolated workspace
        ↓
validate_task_fence           isolated_workspace.py       check whether fence is stale
        ↓
isolated_scope_violations     isolated_workspace.py       out-of-scope detection
        ├─ violation → scope_expansion_request_for_violations  request scope expansion; never auto-approve
        └─ clean ↓
sync_back                     isolated_workspace.py       controlled sync-back (checked against base_hashes)
        ↓
finalize_sync_back            isolated_workspace.py
write_sync_back_receipt       isolated_workspace.py       signed receipt
```

**At the heart is the `prepare_workspace` → `sync_back` pair**: workers never edit the main working tree, operating instead inside a dedicated `git worktree` (or copied directory). On completion, changes sync back under file-by-file `base_hashes` verification, and any out-of-scope modification lands in `violations` rather than on disk.

This is a **physical guarantee** that parallel tasks will not clobber one another—with zero reliance on worker discipline.

### 3.1 Boundary Tiers

`src/orchx/execution/boundary.py`:

```python
HARD_JAIL = "hard_jail"
SOFT_ISOLATED = "soft_isolated"
ADVISORY = "advisory"
SOFT_ISOLATED_REVIEW_ONLY = "soft_isolated_review_only"
```

`SOFT_ISOLATED_REVIEW_ONLY` physically forbids sync-back for read-only review tasks, recording `boundary_review_only_no_sync_back` in evidence.

### 3.2 Parallelism Gate

`src/orchx/supervision/parallel_safety.py`:

```python
def effective_worker_parallel(config, requested):
    if requested <= 1 or shared_worktree_parallel_allowed(config):
        return requested
    return 1        # isolation disabled → silently degrade to serial
```

Design intent: **degrade to serial execution rather than ever allow concurrent writes on a shared working tree.** If parallelism isn't taking effect, check the `reason` field emitted by `parallel_safety_record()`.

---

## 4. Path Classification and Strict Artifacts

`src/orchx/policy/scope_guard.py`:

```text
classify_path(p) → "evidence" | "test" | "gate" | "docs" | "config" | "source"
```

Of these, `evidence`, `test`, and `gate` are **strict artifacts** with additional protection:

- `is_strict_artifact_path()` — classification check
- `strict_artifact_delete_changes()` — **blocks deletion**
- `split_strict_artifact_violations()` — splits violations into strict vs. ordinary

**Design intent**: Prevent workers from turning gates green by deleting tests, deleting evidence, or altering tests/CI configs.

**Known cost**: The evidence directory grows monotonically and historical artifacts are never auto-pruned. This is a deliberate trade-off, not a bug.

---

## 5. Historical Production Data (892 Real Task Cards)

The measurements below come from complete state records accumulated while OrchX continuously drove a large full-stack project (snapshot as of 2026-07):

### 5.1 Task Volume and Status Distribution

Sample total: **892 tasks**:

| Status | Count | Share |
|---|---:|---:|
| `verified` | 569 | 64% |
| `superseded` | 125 | 14% |
| `ready` | 83 | 9% |
| `blocked` | 73 | 8% |
| `review` | 41 | 5% |
| `rejected` | 1 | 0.1% |

### 5.2 Retry Cost

817 tasks recorded `attempts`, totaling **1,433 executions**—about 70% (575) of executed tasks ran only once (note: a single execution does not equal first-pass verification), while a small tail entered heavy retry loops (up to 35 attempts); 23 tasks with ≥7 retries consumed 287 executions combined. Overall, the combined resource cost of strong constraints and multi-role verification ran roughly 5–6× that of ordinary single-threaded development.

### 5.3 Impact of Task Granularity on Retry Multiplier

| Period | Executions | Tasks Touched | Retry Multiplier |
|---|---:|---:|---:|
| Month 1 (fine-grained tasks) | 643 | 364 | 1.77x |
| Month 2 (fine-grained tasks) | 701 | 445 | 1.58x |
| Month 3 (coarse-grained tasks) | 89 | 9 | **9.89x** |

Month 3 advanced only 9 tasks while burning 89 executions—more than 6× the earlier retry multiplier. The variable wasn't architecture, it was **task granularity**: as `write_scope` widens and single-task duration stretches, the probability of parallel workers colliding on the same file and triggering baseline hash conflicts rises non-linearly.

### 5.4 Failure Breakdown

Distribution across 496 structured failure packets:

| reason | Count | Share |
|---|---:|---:|
| `isolated_write_scope_violation` | 199 | 40% |
| `isolated_workspace_sync_back_blocked` | 151 | 30% |
| `hash_conflict` | 60 | 12% |
| `strict_artifact_scope_violation` | 24 | 5% |
| `strict_artifact_delete_guard` | 24 | 5% |
| `immutable_evidence_path_violation` | 16 | 3% |
| `sync_back_delete_guard` | 11 | 2% |
| `stale_task_attempt` | 6 | 1% |
| `worker_provider_exit_nonzero` | **3** | **0.6%** |
| `source_guard_blocked` | 2 | 0.4% |

**Failure packets classified under boundary controls totaled 97.8% (485), while non-zero provider process exits accounted for 0.6% (3).**
> Measurement caveat: This is a structured failure-attribution breakdown from real operational logs, not a controlled benchmark of model capability—97.8% boundary-control blocks does not imply zero model involvement in those errors, nor does 0.6% non-zero exits equate to 99.4% code correctness.

Even read conservatively, the data makes clear that in tightly constrained multi-agent workflows, the vast majority of observable blocks stem from write-scope violations, runtime artifact pollution, concurrent hash conflicts, and evidence guards. Properly maintaining `isolated_workspace_exclude` alone cut false-positive scope violations by over 90%.

### 5.5 Single-File State Size Characteristics

Over extended operation, the single file `state/tasks.json` grew to 67.3 MB, of which **87% consisted of historical failure records (`attempts`, `failure_packets`, `evidence*`)**, while active task contracts made up under 2%. Any long-running orchestration system evolving further should shard historical attempt logs separately from hot-path task contracts.

---

## 6. Invariants Summary

The following 8 mechanisms anchor OrchX's runtime correctness guarantees (see [INVARIANTS.md](INVARIANTS.md) for the full checklist):

| # | Invariant | Implementation | Failure Mode Prevented | Consequence if Violated |
|---|---|---|---|---|
| 1 | Workers operate only in isolated worktrees | `prepare_workspace` (`isolated_workspace.py`) | Workers overwriting each other | Main working tree corruption under parallelism |
| 2 | Compare baseline hashes file-by-file before sync-back | `build_base_hashes` + `sync_back` | Silently overwriting another task's changes | Loss of work from parallel branches |
| 3 | Out-of-scope edits are never auto-approved | `isolated_scope_violations` | Workers editing unrelated modules without authorization | Boundary collapse and runaway module coupling |
| 4 | Strict artifacts cannot be deleted | `strict_artifact_delete_changes` (`scope_guard.py`) | Deleting tests or evidence to pass gates | Gates become bypassable by workers themselves |
| 5 | Task fences block stale sync-backs | `capture_task_fence` / `validate_task_fence` | Superseded task finishing late and writing back stale results | Rollback of already-completed work |
| 6 | Workspace metadata is signed | `sign_metadata` / `metadata_signature_status` | Tampering with metadata to forge success | Broken audit chain |
| 7 | Source workspace materialization is locked | `source_workspace_lock` | Concurrent `git worktree add` collisions | Git index corruption |
| 8 | Parallelism degrades to 1 when isolation is disabled | `effective_worker_parallel` (`parallel_safety.py`) | Concurrent writes on a shared working tree | Same as #1 |

---

## 7. Summary

> OrchX turns "having AI do work" into a **controlled transaction with contracts, boundaries, fences, signed receipts, and attributable failures**.
> It does not assume the AI will get it right—it assumes the AI will eventually drift out of scope, run stale, or fail to start altogether, and prepares a structured landing for every failure mode.

The price is heavy supervision code, higher task-card maintenance overhead, and append-only evidence growth; the payoff is preserving high determinism across parallel multi-stream changes even when underlying models are not yet reliable enough on their own:

**Quality isn't reviewed in—these boundary mechanisms make low-quality changes physically impossible to land.**
