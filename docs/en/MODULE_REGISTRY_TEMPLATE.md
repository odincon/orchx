# OrchX Module Registry Template

[← Back to README](../../README.md) · **English** | [简体中文](../zh/MODULE_REGISTRY_TEMPLATE.md) | [日本語](../ja/MODULE_REGISTRY_TEMPLATE.md)

A module registry serves as the capability map for a large project. It can live inside a profile, the target project's docs, or task context; the OrchX core consumes only structured task cards and never hardcodes any specific business project's modules.

## Registry Record

```yaml
module_id: "<stable-id>"
display_name: "<human name>"
owner_lane: "<lane name>"
status: "draft | active | stable | deprecated"
responsibility: "<one sentence>"
public_contracts:
  - "<contract doc or schema>"
owned_state:
  - "<state source of truth>"
commands:
  - "<mutation command>"
queries:
  - "<read/query API>"
events:
  publishes:
    - "<event>"
  subscribes:
    - "<event>"
indexes:
  - "<derived index/shadow table>"
permissions:
  - "<capability or consent scope>"
audit:
  - "<audit record>"
adapters:
  - "<provider/runtime/storage adapter>"
allowed_dependencies:
  - "<module_id>"
forbidden_dependencies:
  - "<module_id or internal path>"
high_fan_in_files:
  - "<public index/facade/barrel>"
test_gate:
  - "<command or smoke>"
notes:
  - "<risk or migration note>"
```

## Example Starter Registry

Below is a minimal example for a generic full-stack project, illustrating how module boundaries pair with OrchX's `write_scope` and dependency guards.

### core-contracts

- owner_lane: Contracts Lane
- responsibility: Own shared schemas, API DTOs, and public error envelopes.
- public_contracts: OpenAPI / JSON Schema / typed SDK interfaces.
- owned_state: Contract version metadata only.
- allowed_dependencies: none.
- forbidden_dependencies: concrete adapters, UI components, persistence internals.
- high_fan_in_files: contract barrel / index files.
- test_gate: schema validation, contract compatibility tests.

### storage

- owner_lane: Storage Lane
- responsibility: Own durable domain persistence, file artifacts, and transactional migrations.
- public_contracts: repository interfaces, migration scripts.
- owned_state: primary database tables and blob storage layout.
- allowed_dependencies: core-contracts, identity, audit.
- forbidden_dependencies: UI state, external provider internals.
- test_gate: migration round-trip, path traversal regression, transaction rollback tests.

### runtime

- owner_lane: Runtime Lane
- responsibility: Provide execution gateway for background jobs, builds, and sandboxed tasks.
- public_contracts: job submission, status query, cancellation, execution receipts.
- owned_state: execution session status and receipts.
- allowed_dependencies: core-contracts, storage, audit.
- forbidden_dependencies: direct UI coupling, leaking host credentials.
- test_gate: isolated execution smoke, timeout/cancel cleanup test.

### observability

- owner_lane: Observability Lane
- responsibility: Expose read-only health, metrics, audit logs, and operator views.
- public_contracts: read-only status and audit APIs.
- owned_state: operator UI preferences only.
- allowed_dependencies: core-contracts, audit read models.
- forbidden_dependencies: direct mutation of domain tables, exposing raw secrets.
- test_gate: redaction regression, read-only authorization check.
