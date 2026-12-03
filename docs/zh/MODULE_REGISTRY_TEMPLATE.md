# OrchX Module Registry Template

[← 返回 README](../../README.zh-CN.md) · [English](../en/MODULE_REGISTRY_TEMPLATE.md) | **简体中文** | [日本語](../ja/MODULE_REGISTRY_TEMPLATE.md)

模块登记表是大型项目的能力地图。它可以放在 profile、目标项目文档或任务上下文里；OrchX 核心只消费结构化任务卡，不把某个业务项目的模块写死。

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

以下为一个通用全栈项目的最小示例，仅展示如何用模块边界配合 OrchX 的 `write_scope` 与依赖守卫。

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
