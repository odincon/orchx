# OrchX Domain Boundaries

OrchX is moving from large orchestration files toward explicit domains.  The
goal is not a cosmetic folder shuffle; each domain owns a stable contract and
exports behavior through that contract.

## Domains

- `planning`: macro goal analysis, task-card proposal, risk classification.
- `supervision`: autopilot decisions, gates, mission outcome checks, stop summaries.
- `execution`: worker lifecycle, dispatch, recovery, run packets.
- `monitoring`: board/read models, SSE streams, LAN-safe actions.
- `state`: task/event/request persistence and repository contracts.
- `knowledge`: shadow indexes, context references, and retrieval helpers.
- `prompts`: versioned prompt templates and structured marker contracts.
- `tools`: tool registry and mock harness utilities.
- `shared`: low-level helpers that do not own OrchX state.

## Boundary Rule

Cross-domain code should pass dictionaries/dataclasses matching the contract
types, not reach into another domain's internal storage or private helpers.

Root-level modules such as `orchx.autopilot` and `orchx.monitor_server` are
compatibility aliases only. New implementation code should live in the domain
packages above.
