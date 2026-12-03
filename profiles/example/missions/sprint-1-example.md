# Sprint 1: Example Contract Baseline

This file demonstrates the structured mission card format consumed by OrchX (`orchx.planning.mission_registration`).

## Task DAG

### `example-s1-contract-baseline`

Task kind: `audit`
Owner domain: `documentation`
Module owner: `example-owner`
Lane: `audit`

Write scope:
- `docs/EXAMPLE_AUDIT.md`

Read scope:
- `README.md`
- `config.toml`

Forbidden scope:
- `src/**`
- `scripts/**`

Goal:
- Produce a minimal baseline audit artifact (`docs/EXAMPLE_AUDIT.md`) summarizing module boundaries and test entrypoints without modifying source code.

Acceptance:
- `docs/EXAMPLE_AUDIT.md` exists and is non-empty.
- No files outside `write_scope` are modified.
