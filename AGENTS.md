# OrchX AGENTS.md

You are maintaining `OrchX` itself, not an auxiliary script directory tied to any single business repository.

## Project Positioning

OrchX is a standalone multi-agent orchestration and zero-trust governance control plane responsible for:

- Structured task cards and deterministic scheduling state
- Strict role boundaries for Architect / Executor / Verifier / Integrator / Supervisor
- Durable runtime state, receipts, and audit trails
- Live monitoring APIs and frontend dashboard

`profiles/example/` and `[workspace]` in `config.toml` are strictly neutral examples and can be replaced with any target repository.

## Modification Principles

1. Never couple scripts or core logic back to a fixed business directory.
2. Route any new paths, workspaces, or runtime roots through `config.toml`.
3. The monitoring UI must consume only structured state and never bind to business-specific semantics.
4. Task completion is judged exclusively by `status + verify_status + evidence`, never by natural-language self-reports.

## Directory Boundaries

### `src/orchx/`

- Monitoring backend, state normalization, execution isolation, supervision, and data models.
- Keep zero or minimal third-party dependencies.

### `web/`

- Live monitoring frontend.
- Must gracefully handle empty state, partial state, and live SSE updates.

### `scripts/`

- Minimal shell orchestration runtime entrypoints.
- Shell scripts should read configuration via `scripts/lib.sh` rather than hardcoding paths.

### `profiles/`

- Workspace profile data directory.
- Profiles may include `missions/`, `context.md`, and prompt helpers, but OrchX core must never couple to a specific profile.

### `missions/`

- Kept only as a compatibility notice; project missions belong under `profiles/<profile-id>/missions/`.

## Core Monitoring API Contract

The monitoring frontend consumes:

- `GET /api/overview`
- `GET /api/tasks`
- `GET /api/events`
- `GET /api/stream`

When changing these endpoints, update `web/` and README documentation in sync.

## Collaboration Rules

- **Architect**: decompose work, define DAGs, write verifiable acceptance criteria.
- **Executor**: implement strictly inside `write_scope` and supply reproducible evidence.
- **Verifier**: default-check for fake completions, unwired paths, out-of-scope writes, and missing verification.
