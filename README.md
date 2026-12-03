# OrchX

**English** | [简体中文](README.zh-CN.md) | [日本語](README.ja.md)

> **Execution is probabilistic. Governance must be deterministic. Trust evidence, not agents.**
>
> **Archived / Stable Snapshot**
>
> OrchX is a deterministic multi-agent orchestration and zero-trust governance control plane that served me through months of intensive development. Born in an era when LLMs suffered heavily from hallucinations and erratic engineering reliability, it turned untrusted AI coding into controlled, auditable, deterministic transactions via physical isolation, write-scope boundaries, task fences, and structured evidence gates.
>
> With the substantial leap in capabilities of newer models, I no longer use it day to day and have no plans to evolve or rewrite it. This release is published as an **as-is historical snapshot** of a long-running, battle-tested tool—shared for developers interested in multi-agent boundary enforcement, isolated sync-back, and zero-trust supervision.
>
> **Status**: Frozen / No active development planned. Licensed under Apache-2.0.

---

## Core Philosophy

OrchX's design philosophy comes down to three ideas:

1. **Light scheduler, strong supervisor**: The scheduler only handles deterministic work (contract validation, dependency checks, isolated dispatch, conflict blocking); supervision and approval rely solely on structured state and external evidence, never on an executor's natural-language self-report.
2. **Boundaries before parallelism**: No task may be dispatched without declaring contract fields such as `write_scope`, `forbidden_scope`, and `acceptance`. Workers run exclusively inside isolated workspaces (dedicated `git worktree` checkouts or copied directories). On completion, changes sync back under file-by-file baseline-hash checks; out-of-scope edits are blocked by default and turned into scope expansion requests.
3. **Quality isn't reviewed in—these boundary mechanisms make low-quality changes physically impossible to land.**

For the story behind OrchX, its runtime internals, field data, and the 17-invariant checklist, see:

- [docs/en/STORY.md](docs/en/STORY.md) — Origin story, five months in the trenches, the 36-hour all-green run, and why it is being archived as-is
- [docs/en/INVARIANTS.md](docs/en/INVARIANTS.md) — One-page checklist of runtime invariants (R1–R8) and methodology invariants (M1–M9)
- [docs/en/RUNTIME_MECHANICS.md](docs/en/RUNTIME_MECHANICS.md) — Code map, three orthogonal state machines, execution & sync-back pipeline, and real-world failure attribution
- [docs/en/SCHEDULING_AND_SUPERVISION.md](docs/en/SCHEDULING_AND_SUPERVISION.md) — Role boundaries, task card model, and supervision design principles
- [docs/en/MODULE_REGISTRY_TEMPLATE.md](docs/en/MODULE_REGISTRY_TEMPLATE.md) — Module registry template for large projects

---

## Key Capabilities

- **Structured task cards & contract gates** (`src/orchx/planning/`)
  - Declares task DAGs, owner domains, `write_scope` / `forbidden_scope`, input/output contracts, and acceptance criteria from mission Markdown; tasks missing required fields cannot be dispatched.
- **Three orthogonal state machines** (`src/orchx/state/statuses.py`)
  - Separates `TaskStatus` (workflow progression), `VerifyStatus` (verification results and control-plane blocks), and `LifecycleStatus` (process startup, permissions, prompt acceptance, and exit) to distinguish "the AI got it wrong" from "the platform/process never ran."
- **Isolated workspaces & controlled sync-back** (`src/orchx/execution/isolated_workspace.py`)
  - Executes inside `git worktree` or copy-isolated workspaces; validates task fences before sync-back, compares baseline hashes file-by-file, detects out-of-scope writes, blocks deletion of strict artifacts (tests, gates, evidence), and emits signed receipts.
- **Zero-trust approval & auditing** (`src/orchx/policy/`, `src/orchx/supervision/`)
  - Decouples `status`, `verify_status`, and `evidence`; supports scope expansion requests (`scope request/decide`), live interventions (`intervention`), built-in read-only audits (`audit`), independent Auditor advisory records, bounded unattended waves (`autopilot`), and a sequenced, hash-chained append-only event ledger.
- **Provider neutrality & log redaction** (`src/orchx/execution/worker_provider.py`, `src/orchx/shared/redaction.py`)
  - Abstracts CLI worker adapters such as Codex and Claude with risk- and role-based routing and no silent fallback on failure; uniformly redacts persisted logs, traces, receipts, and monitoring API/SSE streams.
- **Real-time monitoring console** (`src/orchx/monitoring/`, `web/`)
  - Zero-dependency Python HTTP + SSE monitoring server paired with a React frontend board under `web/` displaying task lanes, active workers, live logs, and controlled actions; supports LAN token authentication.
- **Testable harness** (`src/orchx/tools/mock_agent.py`, `tests/`)
  - Includes deterministic mock-agent scenarios and 485 automated tests to verify state transitions, isolated sync-back, and monitoring contracts without consuming real model calls.

---

## Directory Layout

```text
orchx/
├── AGENTS.md                           # OrchX repository collaboration & boundary conventions
├── LICENSE                             # Apache License 2.0
├── README.md                           # English README (default)
├── README.zh-CN.md                     # 简体中文 README
├── README.ja.md                        # 日本語 README
├── config.toml                         # Standalone example config (pointing to profiles/example)
├── pyproject.toml                      # Python package definition (stdlib only, Python >= 3.11)
├── src/orchx/                          # Core runtime, state store, supervision, and monitoring backend
│   ├── cli/                            # CLI command surface
│   ├── config/                         # Config loading and schema validation
│   ├── domains/                        # Domain contracts and event models
│   ├── execution/                      # Isolated workspaces, dispatch, preflight, sync-back, provider adapters
│   ├── knowledge/                      # Shadow dependency index, context refs, knowledge retrieval
│   ├── monitoring/                     # HTTP/SSE server, board read model, controlled LAN operations
│   ├── planning/                       # Task card parsing, registration, wave/lane planning, rule-template architect
│   ├── policy/                         # Approval gates, module ownership & dependency policies, strict-artifact guards
│   ├── prompts/                        # Versioned prompt templates and marker contracts
│   ├── runtime/                        # Worker trace tee and event stream persistence
│   ├── shared/                         # Shared utilities and log/API redaction
│   ├── state/                          # Task, event, and intervention persistence & repositories
│   ├── supervision/                    # Autopilot, audit, checkpoints, process cleanup, global review
│   └── tools/                          # Advisory provider registry and deterministic mock agent
├── web/                                # React + Vite real-time monitoring frontend
├── scripts/                            # Shell runtime entrypoints (launch-team / run-worker / dashboard)
├── agents/                             # Architect / Executor / Verifier / Click-Verifier role definitions
├── templates/                          # Generic prompt and architect rule templates
├── policies/                           # OrchX's own module ownership and dependency policies
├── config/module-registry.json         # OrchX's own module registry
├── profiles/example/                   # Minimal neutral example profile and mission task cards
├── missions/                           # Legacy compatibility notice directory
├── docs/                               # Multilingual documentation (en / zh / ja)
└── tests/                              # 485 unit and integration regression tests
```

---

## Quick Start

### Prerequisites

- Python `>= 3.11` (core backend has zero third-party dependencies; `pytest` is required to run tests)
- Node.js `>= 20` (only needed to build or develop the `web/` frontend console)
- `git` (required for `git_worktree` isolation mode)
- Optional: `tmux`, `codex`, or `claude` CLI (required when running real external workers)

### 1. Run Tests to Verify the Baseline

```bash
PYTHONPATH=src pytest -q
```

### 2. Inspect Config & Example Task Cards

The repository ships with a minimal neutral config [config.toml](config.toml) and example profile [profiles/example/](profiles/example/):

```bash
# Inspect current configuration and validation results
PYTHONPATH=src python -m orchx.cli config

# Inspect task cards and lane status
PYTHONPATH=src python -m orchx.cli status
PYTHONPATH=src python -m orchx.cli lanes --sprint 1 --parallel 1

# Dry-run mission registration (no writes to disk)
PYTHONPATH=src python -m orchx.cli register --sprint 1 --dry-run
```

To connect your own project, copy `profiles/example/` to a new `profiles/<your-profile>/` and update `[profile]`, `[workspace]`, `[worker]`, and `[sprint_modules]` in `config.toml`.

### 3. Start the Real-Time Monitoring Console

Build the static frontend assets before first use:

```bash
cd web && npm install && npm run build && cd ..
```

Then start the monitoring server (listens on `http://127.0.0.1:38765` by default):

```bash
# Foreground
bash scripts/serve-monitor.sh

# Or start / stop in the background
bash scripts/start-dashboard.sh
bash scripts/stop-dashboard.sh
```

Core monitoring API:

- `GET /health` — Health check
- `GET /api/overview` — Full state snapshot (tasks, workers, alerts, events, log summaries)
- `GET /api/board` / `GET /api/board/stream` — Lightweight operations-board view and live SSE stream
- `GET /api/tasks` / `GET /api/events` / `GET /api/stream` — Task cards, event stream, and snapshot SSE
- `GET /api/workers/<worker_id>/timeline` / `stream` — Per-worker lifecycle and live progress stream

> To bind on a LAN address, explicitly set `[monitor].host` in `config.toml` and provide the `ORCHX_MONITOR_TOKEN` environment variable; under `auth_required = "auto"`, non-loopback bindings enforce token authentication.

### 4. Common CLI Commands

```bash
# Environment checks and pre-execution hard gates
PYTHONPATH=src python -m orchx.cli doctor --strict
PYTHONPATH=src python -m orchx.cli preflight --mode sandbox --json

# Dependency index and task black-box boundary bundle
PYTHONPATH=src python -m orchx.cli shadow build
PYTHONPATH=src python -m orchx.cli prep <task-id> --role executor --json

# Dispatch, unattended waves, and audit adjudication
PYTHONPATH=src python -m orchx.cli dispatch --sprint 1 --dry-run
PYTHONPATH=src python -m orchx.cli autopilot run --sprint 1 --max-waves 1 --dry-run
PYTHONPATH=src python -m orchx.cli audit <task-id> --json
PYTHONPATH=src python -m orchx.cli task <task-id> approve --evidence "pytest passed"

# Scope expansion requests and live interventions
PYTHONPATH=src python -m orchx.cli scope request <task-id> --path tests/test_demo.py --reason "add regression test"
PYTHONPATH=src python -m orchx.cli scope decide <task-id> 1 approve --rationale "inside acceptance slice"
PYTHONPATH=src python -m orchx.cli intervention send <task-id> --message "verify edge case" --response-required
```

---

## Known Boundaries & Archival Notes

As a historical snapshot, OrchX intentionally preserves the following trade-offs (no changes planned):

- **Task cards require strict structure**: `architect draft` uses rule templates rather than LLM planning; mission Markdown must explicitly specify boundary and acceptance fields before registration succeeds.
- **Supervision code outweighs execution code**: `supervision + monitoring` contains roughly 70% more code than `execution`, actual runtime consumption is around 5–6× standard single-threaded development, and wide-`write_scope` tasks are prone to long-tail retries and historical state growth. These are real trade-offs made to buy determinism with extra cost.
- **Engineering-layer zero-trust boundary**: Isolated worktrees and sync-back guards are engineering control-plane constraints, not an OS- or kernel-level hard sandbox; effective isolation strength depends on `execution_mode`, dependency mount settings, and host permissions.
- **No upstream model-adapter maintenance**: CLI worker adapters were written against historical CLI interfaces; if third-party CLI flags change, users will need to adjust them or simply adopt the core invariants.

---

## License

Copyright 2026 OrchX Authors. Licensed under the [Apache License, Version 2.0](LICENSE).
