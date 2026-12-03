# Example Profile Context

This profile is a minimal, project-neutral example showing how OrchX separates orchestration rules from target repository missions.

## Rules

- Keep target repository missions under `profiles/<profile-id>/missions/`.
- Every task card must declare explicit `write_scope`, `forbidden_scope`, `acceptance`, and runnable verification commands.
- Task completion is determined by structured `status + verify_status + evidence`, never by worker self-report.
