# OrchX Scheduling and Supervision Design

[← Back to README](../../README.md) · **English** | [简体中文](../zh/SCHEDULING_AND_SUPERVISION.md) | [日本語](../ja/SCHEDULING_AND_SUPERVISION.md)

> Goal: Make OrchX more than "launching multiple coding agents in parallel"—make it a controllable, auditable, and revertible multi-agent orchestration system.

---

## One-Line Takeaway

`OrchX should pair light scheduling with strong supervision.`

That means:

- The scheduler only does deterministic work
- The supervision system looks only at evidence, never at self-reports
- No single agent is allowed to hold "design + implement + self-certify" all at once

OrchX's core value isn't "spinning up lots of workers at once"—it's whether the system can:

- Break tasks down into explicit boundaries
- Prevent out-of-scope file writes
- Catch false completions ("wrote the code, never wired it into the system")
- Keep the codebase consistent while multiple workers run in parallel

---

## Design Principles

### Principle 1: Keep Business Logic Out of the Scheduler

The scheduler is responsible only for:

- Task splitting
- Dependency ordering
- Owner assignment
- Concurrency control
- Timeouts / retries / cancellation

The scheduler is not responsible for:

- Judging whether an implementation is genuinely correct
- Judging whether tests are deceptive
- Detecting architectural drift

Those belong to `architect / verifier / integrator`.

### Principle 2: Parallelism Without Boundaries Manufactures Conflicts

Before any task enters the parallel queue, it must define:

- `write_scope`
- `read_scope`
- `acceptance`
- `risk`

Without these fields, no worker is allowed to claim it.

### Principle 3: Evidence First

A worker's "done" is never determined by natural-language narration—it is determined by `evidence`.

Evidence must include at least:

- List of modified files
- Verification commands actually executed
- Key test results
- Residual risks or uncovered items

### Principle 4: Supervision Distrusts Implementers by Default

Verifiers and integrators should check by default:

- Whether an adapter was written without being wired in
- Whether unit tests cover only isolated components instead of real call paths
- Whether stubs are masquerading as real capabilities
- Whether partial commits, state drift, or broken permission chains exist

---

## Role Responsibilities

### Architect

Owns:

- Task decomposition
- Dependency graph generation
- Contract and boundary review
- Defining acceptance criteria

Does not own:

- Directly implementing business code
- Final sign-off on its own design

Outputs:

- Mission DAG
- Task cards
- Owner proposals
- Acceptance checklists

### Executor

Owns:

- Implementing code within explicit boundaries
- Editing only its assigned write scope
- Running minimal verification
- Submitting evidence

Does not own:

- Modifying unauthorized directories
- Declaring system-level completion directly
- Judging whether another worker's output is correct

### Verifier

Owns:

- Verifying against task `acceptance` criteria
- Finding broken links, regressions, and false completions
- Producing failure reports and remediation guidance

Does not own:

- Rewriting implementations directly without authorization

### Integrator

Owns:

- Controlling merge ordering
- Resolving conflicts
- Running cross-module regression verification
- Deciding whether a task transitions to `merged`

Does not own:

- Redesigning the overall solution

---

## Task Card Model

OrchX's fundamental scheduling unit should not be a "natural-language task description"—it should be a structured task card.

Recommended structure:

```yaml
id: runtime-consent-bridge
title: Wire SafeExecutor to the consent bridge
goal: Route tools with requires_consent through the real confirmation flow
owner: executor-consent
depends_on: []
priority: P0
write_scope:
  - runtime/capabilities/executor.py
  - runtime/consent/confirmation.py
  - tests/unit/runtime/capabilities/test_executor.py
read_scope:
  - runtime/consent/evaluator.py
  - runtime/capabilities/registry.py
acceptance:
  - ask-class actions enter the confirmation flow
  - requires_consent is no longer passive metadata
  - relevant regression tests pass
risk:
  - must not break existing shell tool execution
evidence: []
status: ready
```

### Key Fields Explained

#### `write_scope`

This is the most critical field. It defines:

- Which files the worker is allowed to edit
- Which files conflict with other tasks
- Which tasks can run in parallel

If two tasks have overlapping `write_scope` paths, they cannot run in parallel by default.

#### `acceptance`

Criteria must be verifiable—never vague platitudes.

Bad examples:

- "More complete functionality"
- "Aligned with architecture"

Good examples:

- "`apps.list` appears in the tool registry"
- "Builtin capability schemas are visible after default kernel startup"
- "Batch mutation failures return a partial result or perform an atomic rollback"

#### `evidence`

Upon finishing a task, the worker must supply:

- Modified files
- Test commands
- Test results
- Remaining risks

---

## State Machine

Task states should go well beyond `todo / doing / done`. Core workflow states include:

- `draft`: Task has just been proposed and is not yet eligible for parallel execution
- `ready`: Task card structure is complete and claimable by a worker
- `claimed`: A worker has claimed the task but has not yet produced output
- `in_progress`: Worker is actively modifying code
- `blocked`: Blocked by an external dependency, conflict, environment issue, or incomplete upstream task (must record `blocked_reason` / `blocking_task_ids`)
- `review`: Worker believes the task is complete and awaits verifier/supervisor review
- `verified`: Passed acceptance and evidence checks, not yet merged to main
- `merged`: Passed integration verification and landed on main
- `rejected` / `superseded`: Sent back or closed after being replaced

---

## Parallel Scheduling Rules

### Tasks Eligible for Parallelism

Parallel execution is allowed only when all of the following hold:

- `depends_on` tasks are complete
- Their `write_scope` paths do not overlap
- No shared global state mutations
- Acceptance criteria are independent of one another

### Tasks That Must Run Serially

Serialize tasks whenever they:

- Edit the same core file concurrently
- Affect the same public contract
- Trigger broad regressions
- Require the second task's design to depend on the first task's implementation result

---

## Supervision Mechanism

OrchX supervision isn't about "checking whether a task finished"—it's about "checking whether the finish is trustworthy."

### Verifier Checklist

For every task, check at least:

1. Did the task edit any files outside its scope?
2. Are the `acceptance` criteria genuinely satisfied?
3. Do the tests exercise the real execution path?
4. Are any default wiring paths left unconnected?
5. Are there any signs of false completion?

### Common False-Completion Patterns

1. **Files written, never wired in**: Adapter and schema exist, but were never registered into the main execution path.
2. **Tests only cover mocks, not system paths**: Unit tests instantiate local objects directly without traversing the real call chain.
3. **Stub data treated as a completed capability**: A query endpoint always returns an empty list, while schema and unit tests both pass green.
4. **Partial success reported as full success or vague failure**: Half a batch write lands on disk while the second half fails, with no partial-result or rollback reporting.

---

## Three-Layer Standalone Project Architecture

1. **Core Runtime** (`src/orchx/`, `scripts/`, `state/`): Handles task card schema, state transitions, isolated sync-back, and role constraints.
2. **Workspace Profile** (`profiles/<profile-id>/`, `templates/`, `config.toml`): Injects a target project's missions, directory mappings, and context—completely decoupled from core.
3. **Monitor Surface** (`src/orchx/monitoring/`, `web/`): Consumes only structured state and event streams, answering "who is working on what, where things are stuck, which tasks claim completion without evidence, and whether risk is rising."

Reference role definitions:

- [AGENTS.md](../../AGENTS.md)
- [agents/architect.md](../../agents/architect.md)
- [agents/executor.md](../../agents/executor.md)
- [agents/verifier.md](../../agents/verifier.md)
- [agents/click-verifier.md](../../agents/click-verifier.md)

---

## Generic Advisory Provider Boundary

External code-analysis or retrieval helpers must integrate strictly as read-only advisory providers and never pierce Supervisor authority:

- Inputs come from OrchX's generic state: task cards, write scopes, changed files, evidence, audit findings, and shadow context.
- Outputs are advisory reports: risk hints, candidate files, impact surfaces, and verification suggestions.
- Providers cannot edit the target project directly, cannot expand `write_scope`, and cannot approve tasks on the Supervisor's behalf.

```text
OrchX task/evidence/diff/shadow
  -> advisory provider
  -> supervisor judgment
  -> task card / retry / verify / wait
```
