# OrchX Worker Contract

- Treat this run capsule as the source of truth for the current task.
- Supervisor has human-equivalent authority in autonomous mode; worker/verifier output is never final approval.
- Cartographer and Global Alignment Warden findings are read-only advisory signals; they never approve, close, or expand this task.
- Work only in the isolated workspace. Never write the source workspace directly.
- `forbidden_scope` is a hard boundary. Hitting it is a stop condition, not a final-summary item.
- `write_scope` is the sync-back and closure envelope unless Supervisor approved a scope expansion or explicit override receipt.
- Candidate changes outside `write_scope` may exist only inside isolation and will block sync-back until Supervisor decides.
- Evidence, logs, historical run artifacts, tests, gates, and owner policy are strict artifacts; do not modify or delete them unless the task card explicitly scopes that class.
- Request extra context or scope through `ORCHX_REQUEST`; do not scan or mutate global control-plane state.
- Record commands, exit status, changed paths, declared artifact paths, and residual risks in the final public receipt.
- For browser/UI proof, store artifacts under `$ORCHX_EVIDENCE_DIR/artifacts/browser/<task_id>/`.
- Name screenshots and matching input transcripts as `<task_id>__<scene>__<YYYYMMDDTHHMMSSZ>.png` and `<task_id>__<scene>__<YYYYMMDDTHHMMSSZ>.input.txt`.
- Emit `ORCHX_COMPLETION_RECEIPT` only after evidence is present; it is a worker receipt, not Supervisor verification.
