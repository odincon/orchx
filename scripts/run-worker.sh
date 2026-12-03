#!/usr/bin/env bash
# OrchX — 单个 Worker 启动脚本
# 用法: ./run-worker.sh <sprint> <module_name>

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$SCRIPT_DIR/lib.sh"

ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
HEARTBEAT_INTERVAL="${ORCHX_HEARTBEAT_INTERVAL:-30}"
SOURCE_GUARD_INTERVAL="${ORCHX_SOURCE_GUARD_INTERVAL:-10}"
HEARTBEAT_PID=""
SOURCE_GUARD_PID=""
WORKER_CLI_PID=""
RAW_PROMPT_FILE=""

SPRINT="$1"
MODULE="$2"
SAFE_MODULE="${MODULE//[^A-Za-z0-9._-]/_}"
OWNER="worker-${MODULE}"
STATE_DIR="$(orchx_state_dir)"
LOG_DIR="$(orchx_logging_dir)"
LOCK_FILE="$STATE_DIR/locks/${MODULE}.lock"
WORKER_LOG="$LOG_DIR/worker-${SAFE_MODULE}.latest.log"
SOURCE_DRIFT_FILE="$STATE_DIR/source-drift-${SAFE_MODULE}.json"
ORCHX_LAST_SYNC_BACK_OUTPUT=""

export ORCHX_SPRINT_ID="$SPRINT"
export ORCHX_TASK_ID="$MODULE"
export ORCHX_MODULE="$MODULE"
export ORCHX_TASK_SAFE_ID="$SAFE_MODULE"
if [[ -z "${ORCHX_TRACE_REDACT_PATTERNS:-}" ]]; then
    export ORCHX_TRACE_REDACT_PATTERNS
    ORCHX_TRACE_REDACT_PATTERNS="$(orchx_config_get_list "trace.redact_patterns")"
fi

# ── 颜色 ───────────────────────────────────────────────
GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
log()  { echo -e "${GREEN}[Worker:${MODULE}]${NC} $(date +%H:%M:%S) $*"; }
warn() { echo -e "${YELLOW}[Worker:${MODULE}]${NC} $(date +%H:%M:%S) $*"; }
err()  { echo -e "${RED}[Worker:${MODULE}]${NC} $(date +%H:%M:%S) $*" >&2; }

prepare_isolated_workspace() {
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local exports
    if ! command -v python3 &>/dev/null; then
        return
    fi
    if ! exports="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.isolated_workspace --root "$ORCHX_DIR" prepare --task-id "$MODULE" --shell 2>&1)"; then
        err "isolated workspace prepare failed"
        err "$exports"
        exit 1
    fi
    if [[ -n "$exports" ]]; then
        eval "$exports"
        log "Isolated workspace ready: strategy=${ORCHX_ISOLATED_WORKSPACE_STRATEGY:-unknown} target=${ORCHX_EFFECTIVE_WORKSPACE_TARGET:-}"
        if [[ -n "${ORCHX_DEPENDENCY_MOUNT_COUNT:-}" ]]; then
            log "Dependency mounts: mode=${ORCHX_DEPENDENCY_MOUNT_MODE:-unknown} mounted=${ORCHX_DEPENDENCY_MOUNT_COUNT}"
        fi
    fi
}

prepare_isolated_workspace

WORKSPACE_NAME="$(orchx_workspace_name)"
WORKSPACE_ROOT="$(orchx_workspace_root)"
TARGET_DIR="$(orchx_workspace_target)"
CONTRACTS_DIR="$(orchx_contracts_dir)"
REFERENCE_DIR="$(orchx_reference_dir)"
RUNTIME_ROOT="$(orchx_runtime_root)"
PROFILE_ID="$(orchx_profile_id)"
PROFILE_NAME="$(orchx_profile_name)"
BRANCH="$(orchx_branch_name "$MODULE")"
MISSION_FILE="$(orchx_mission_file "$SPRINT" || true)"
TEMPLATE_FILE="$(orchx_template_file "fill-module.md")"
PROFILE_CONTEXT_FILE="$(orchx_profile_context_file)"
GIT_ROOT="$(
    git -C "$TARGET_DIR" rev-parse --show-toplevel 2>/dev/null \
    || git -C "$WORKSPACE_ROOT" rev-parse --show-toplevel 2>/dev/null \
    || true
)"

absolute_path() {
    local path="$1"
    if [[ -z "$path" ]]; then
        return 1
    fi
    (cd "$path" 2>/dev/null && pwd -P)
}

assert_worker_root_preflight() {
    local pwd_now expected_root actual_root branch status_short target_resolved
    pwd_now="$(pwd -P)"
    actual_root="$GIT_ROOT"
    expected_root="${ORCHX_ASSIGNED_WORKTREE_ROOT:-${ORCHX_EFFECTIVE_WORKSPACE_ROOT:-$actual_root}}"
    expected_root="$(absolute_path "$expected_root" || true)"
    target_resolved="$(absolute_path "$TARGET_DIR" || true)"

    if [[ "${ORCHX_ISOLATED_WORKSPACE_STRATEGY:-}" == "copy" ]]; then
        log "Root preflight: pwd=${pwd_now}"
        log "Root preflight: copy target=${target_resolved:-missing}"
        if [[ -z "$target_resolved" || ! -d "$target_resolved" ]]; then
            err "Root preflight failed: copy target is missing: ${TARGET_DIR}"
            exit 1
        fi
        if [[ -n "$expected_root" && "$target_resolved" != "$expected_root" && "$target_resolved" != "$expected_root/"* ]]; then
            err "Root preflight failed: copy target=${target_resolved} escapes isolated root=${expected_root}"
            exit 1
        fi
        return
    fi

    actual_root="$(absolute_path "$actual_root" || true)"
    branch="$(git -C "$TARGET_DIR" branch --show-current 2>/dev/null || true)"
    status_short="$(git -C "$TARGET_DIR" status --short 2>/dev/null || true)"

    log "Root preflight: pwd=${pwd_now}"
    log "Root preflight: branch=${branch:-detached}"
    log "Root preflight: toplevel=${actual_root:-missing}"
    if [[ -n "$status_short" ]]; then
        warn "Root preflight: status has local changes:"
        printf '%s\n' "$status_short" | sed 's/^/  /'
    else
        log "Root preflight: status clean"
    fi

    if [[ -z "$actual_root" ]]; then
        err "Root preflight failed: git toplevel is missing for target=${TARGET_DIR}"
        exit 1
    fi
    if [[ -n "$expected_root" && "$actual_root" != "$expected_root" ]]; then
        err "Root preflight failed: assigned worktree root=${expected_root}, actual git root=${actual_root}"
        exit 1
    fi
}

assert_worker_root_preflight

resolve_worker_provider() {
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local output
    if ! output="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.worker_provider resolve-shell --root "$ORCHX_DIR" --task-id "$MODULE" --override "${ORCHX_WORKER_PROVIDER:-}" 2>&1)"; then
        err "worker provider resolution failed"
        err "$output"
        exit 1
    fi
    eval "$output"
}

resolve_worker_provider

prepare_run_capsule() {
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local exports
    if ! command -v python3 &>/dev/null; then
        err "python3 不存在，无法创建 worker run capsule"
        exit 1
    fi
    if ! exports="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.run_capsule --root "$ORCHX_DIR" prepare --task-id "$MODULE" --provider "${ORCHX_RESOLVED_WORKER_PROVIDER:-}" --workspace "$TARGET_DIR" --shell 2>&1)"; then
        err "worker run capsule prepare failed"
        err "$exports"
        exit 1
    fi
    eval "$exports"
    local safe_run_id="${ORCHX_RUN_ID:-standalone}"
    safe_run_id="${safe_run_id//[^A-Za-z0-9._-]/_}"
    WORKER_LOG="${ORCHX_WORKER_LOG_PATH:-$STATE_DIR/runs/$safe_run_id/$SAFE_MODULE/${ORCHX_ATTEMPT:-1}/worker.log}"
    mkdir -p "$(dirname "$WORKER_LOG")"
    touch "$WORKER_LOG"
    mkdir -p "$LOG_DIR"
    ln -sfn "$WORKER_LOG" "$LOG_DIR/worker-${SAFE_MODULE}.latest.log"
    log "Boundary: grade=${ORCHX_BOUNDARY_GRADE:-unknown} jail=${ORCHX_JAIL_ENABLED:-0} sync_back=${ORCHX_CAN_SYNC_BACK:-1} reason=${ORCHX_BOUNDARY_REASON:-}"
    log "Run capsule: ${ORCHX_CAPSULE_DIR:-} receipt=${ORCHX_RUN_RECEIPT:-} log=${WORKER_LOG}"
}

record_run_receipt() {
    local status="$1"
    local exit_code="${2:-}"
    local reason="${3:-}"
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local args=(--root "$ORCHX_DIR" finish --task-id "$MODULE" --status "$status" --log-path "$WORKER_LOG")
    if [[ -n "$exit_code" ]]; then
        args+=(--exit-code "$exit_code")
    fi
    if [[ -n "${STATE_DIR:-}" ]]; then
        args+=(--trace-path "$STATE_DIR/traces/$SAFE_MODULE")
    fi
    if [[ -n "$reason" ]]; then
        args+=(--blocked-reason "$reason")
    fi
    PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.run_capsule "${args[@]}" >/dev/null 2>&1 || true
}

record_bugfix_receipt() {
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.worker_receipts \
        --root "$ORCHX_DIR" persist --task-id "$MODULE" --log-path "$WORKER_LOG" >/dev/null 2>&1 || true
}

build_provider_launch() {
    local -n out_ref="$1"
    shift
    local provider_command_name="${1:-}"
    out_ref=()
    if [[ "${ORCHX_JAIL_ENABLED:-0}" == "1" ]]; then
        local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
        local exports
        local provider_executable=""
        provider_executable="$(command -v "$provider_command_name" 2>/dev/null || true)"
        local boundary_args=(--root "$ORCHX_DIR" bwrap-prefix --workspace "$TARGET_DIR" --provider-home "${ORCHX_PROVIDER_HOME:-}" --shell-array ORCHX_BWRAP_PREFIX)
        if [[ -n "$provider_executable" ]]; then
            boundary_args+=(--executable "$provider_executable")
        fi
        if ! exports="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.boundary "${boundary_args[@]}" 2>&1)"; then
            err "worker jail command build failed"
            err "$exports"
            record_run_receipt "blocked" "" "jail_command_build_failed"
            update_task_status "failed"
            exit 1
        fi
        eval "$exports"
        out_ref=("${ORCHX_BWRAP_PREFIX[@]}")
    fi
    out_ref+=("$@")
}

# ── 获取 Sprint mission 文件 ──────────────────────────
get_mission_file() {
    echo "$MISSION_FILE"
}

# ── 构建 worker prompt ───────────────────────────────
build_prompt() {
    orchx_build_worker_prompt "$SPRINT" "$MODULE" "fill-module.md" "executor"
}

stage_write_scope_changes() {
    if [[ -z "$GIT_ROOT" ]]; then
        return
    fi
    local tasks_file="$STATE_DIR/tasks.json"
    if [[ ! -f "$tasks_file" ]]; then
        warn "找不到任务状态文件，无法按 write_scope 暂存变更: $tasks_file"
        return
    fi

    local staged=0
    while IFS= read -r -d '' rel_path; do
        if git add -- "$rel_path" 2>/dev/null; then
            staged=1
        else
            warn "无法暂存 write_scope 路径: $rel_path"
        fi
    done < <(
        python3 - "$tasks_file" "$MODULE" "$GIT_ROOT" "$TARGET_DIR" <<'PY'
import glob
import json
import sys
from pathlib import Path

tasks_file = Path(sys.argv[1])
module = sys.argv[2]
git_root = Path(sys.argv[3]).resolve()
target_dir = Path(sys.argv[4]).resolve()

try:
    payload = json.loads(tasks_file.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)

task = (payload.get("tasks") or {}).get(module) or {}
scope = task.get("write_scope") or []
if isinstance(scope, str):
    scope = [scope]

seen = set()

def emit(path: Path) -> None:
    try:
        resolved = path.resolve(strict=False)
        rel = resolved.relative_to(git_root)
    except Exception:
        return
    value = rel.as_posix()
    if value in seen:
        return
    seen.add(value)
    sys.stdout.write(value)
    sys.stdout.write("\0")

for raw in scope:
    text = str(raw or "").strip()
    if not text or text in {"-", "—"} or text.lower() in {"none", "null"}:
        continue
    if text.startswith("<") and text.endswith(">"):
        continue
    base = Path(text) if Path(text).is_absolute() else target_dir / text
    if any(char in text for char in "*?["):
        for match in glob.glob(str(base), recursive=True):
            emit(Path(match))
    else:
        emit(base)
PY
    )
    if [[ "$staged" == "0" ]]; then
        warn "write_scope 没有可暂存路径: $MODULE"
    fi
}

capture_isolated_task_fence() {
    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" != "1" ]]; then
        return 0
    fi
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local output
    if ! output="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.isolated_workspace --root "$ORCHX_DIR" capture-fence --task-id "$MODULE" 2>&1)"; then
        err "isolated workspace task fence capture failed"
        err "$output"
        return 1
    fi
    log "isolated workspace task fence: $output"
    if echo "$output" | grep -q '"status": "blocked"'; then
        err "isolated workspace task fence capture blocked"
        return 1
    fi
    return 0
}

sync_back_isolated_workspace() {
    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" != "1" ]]; then
        return 0
    fi
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local output
    if ! output="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.isolated_workspace --root "$ORCHX_DIR" sync-back --task-id "$MODULE" 2>&1)"; then
        err "isolated workspace sync-back failed"
        err "$output"
        return 1
    fi
    ORCHX_LAST_SYNC_BACK_OUTPUT="$output"
    log "isolated workspace sync-back: $output"
    if echo "$output" | grep -q '"status": "partial_ok"'; then
        warn "isolated workspace sync-back partially landed declared write_scope; kept overflow for scope review"
        return 3
    fi
    if echo "$output" | grep -q '"status": "blocked"'; then
        if echo "$output" | grep -q '"reason": "stale_task_attempt"'; then
            warn "isolated workspace sync-back skipped: stale task attempt"
            return 2
        fi
        err "isolated workspace sync-back blocked"
        return 1
    fi
    return 0
}

cleanup_isolated_workspace_success() {
    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" != "1" ]]; then
        return 0
    fi
    local outcome="${1:-success}"
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.isolated_workspace --root "$ORCHX_DIR" cleanup --task-id "$MODULE" --outcome "$outcome" >/dev/null 2>&1 || true
}

# ── 获取锁 ─────────────────────────────────────────────
acquire_lock() {
    mkdir -p "$(dirname "$LOCK_FILE")"
    if [[ -f "$LOCK_FILE" ]]; then
        local pid
        pid=$(cat "$LOCK_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            err "模块 ${MODULE} 已被 PID $pid 锁定"
            exit 1
        fi
        warn "清理过期锁 (PID $pid 已不存在)"
    fi
    echo $$ > "$LOCK_FILE"
    log "已获取锁: $LOCK_FILE"
}

release_lock() {
    rm -f "$LOCK_FILE"
    log "已释放锁"
}

start_heartbeat() {
    if [[ "${HEARTBEAT_INTERVAL}" == "0" ]]; then
        return
    fi
    (
        while true; do
            read -r -t "$HEARTBEAT_INTERVAL" </dev/null || true
            update_task_status "heartbeat" >/dev/null 2>&1 || true
        done
    ) &
    HEARTBEAT_PID="$!"
    log "Heartbeat 已启动: interval=${HEARTBEAT_INTERVAL}s pid=${HEARTBEAT_PID}"
}

stop_heartbeat() {
    if [[ -n "${HEARTBEAT_PID:-}" ]] && kill -0 "$HEARTBEAT_PID" 2>/dev/null; then
        kill "$HEARTBEAT_PID" 2>/dev/null || true
        wait "$HEARTBEAT_PID" 2>/dev/null || true
        log "Heartbeat 已停止: pid=${HEARTBEAT_PID}"
    fi
    HEARTBEAT_PID=""
}

check_source_workspace_clean() {
    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" != "1" ]]; then
        return 0
    fi
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local output
    if output="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.isolated_workspace --root "$ORCHX_DIR" source-status --task-id "$MODULE" 2>&1)"; then
        return 0
    fi
    printf '%s\n' "$output" > "$SOURCE_DRIFT_FILE"
    err "source workspace changed while isolated worker was active"
    err "$output"
    return 1
}

source_guard_blocks() {
    # Direct writes to the source workspace invalidate the isolation
    # provenance.  This is never advisory, regardless of governance mode.
    return 0
}

start_source_guard() {
    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" != "1" ]]; then
        return
    fi
    rm -f "$SOURCE_DRIFT_FILE"
    (
        while true; do
            read -r -t "$SOURCE_GUARD_INTERVAL" </dev/null || true
            if ! check_source_workspace_clean >/dev/null 2>&1; then
                echo "ORCHX_EVENT {\"kind\":\"blocked\",\"phase\":\"source_guard\",\"summary\":\"source workspace mutation detected for ${MODULE}\"}"
                if [[ -n "${WORKER_CLI_PID:-}" ]]; then
                    pkill -TERM -P "$WORKER_CLI_PID" >/dev/null 2>&1 || true
                    kill -TERM "$WORKER_CLI_PID" >/dev/null 2>&1 || true
                fi
                exit 2
            fi
        done
    ) &
    SOURCE_GUARD_PID="$!"
    log "Source write guard 已启动: interval=${SOURCE_GUARD_INTERVAL}s pid=${SOURCE_GUARD_PID}"
}

stop_source_guard() {
    if [[ -n "${SOURCE_GUARD_PID:-}" ]] && kill -0 "$SOURCE_GUARD_PID" 2>/dev/null; then
        kill "$SOURCE_GUARD_PID" 2>/dev/null || true
        wait "$SOURCE_GUARD_PID" 2>/dev/null || true
        log "Source write guard 已停止: pid=${SOURCE_GUARD_PID}"
    fi
    SOURCE_GUARD_PID=""
}

cleanup() {
    if [[ -n "${RAW_PROMPT_FILE:-}" ]]; then
        rm -f -- "$RAW_PROMPT_FILE"
        RAW_PROMPT_FILE=""
    fi
    stop_source_guard
    stop_heartbeat
    release_lock
}
trap cleanup EXIT

# ── 检查邮箱（verifier 的修复请求）──────────────────
check_mailbox() {
    local mailbox="$STATE_DIR/mailbox/${MODULE}"
    if [[ -d "$mailbox" ]] && ls "$mailbox"/fix-*.md &>/dev/null; then
        warn "发现修复请求:"
        for fix in "$mailbox"/fix-*.md; do
            echo "  📬 $(basename "$fix")"
            cat "$fix"
            echo "---"
        done
        # 把修复请求合并到 prompt
        return 0
    fi
    return 1
}

# ── 更新任务状态 ──────────────────────────────────────
run_task_action() {
    local action="$1"
    shift
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    local output

    if ! command -v python3 &>/dev/null; then
        err "python3 不存在，无法更新 OrchX task 状态"
        return 1
    fi

    if ! output="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.cli --root "$ORCHX_DIR" task "$MODULE" "$action" "$@" --json 2>&1)"; then
        err "任务状态更新失败: action=${action}"
        if [[ -n "$output" ]]; then
            err "$output"
        fi
        return 1
    fi
    return 0
}

record_worker_event() {
    local status="$1"
    local detail="${2:-}"
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    if ! command -v python3 &>/dev/null; then
        return 0
    fi
    PYTHONPATH="$orchx_pythonpath" python3 -m orchx.cli --root "$ORCHX_DIR" worker event "$OWNER" \
        --status "$status" \
        --task-id "$MODULE" \
        --kind "launcher" \
        --detail "$detail" \
        --command "${ORCHX_RESOLVED_WORKER_COMMAND_LABEL:-worker}" \
        --cwd "$TARGET_DIR" \
        --pid "$$" \
        --log "$WORKER_LOG" \
        --provider "${ORCHX_RESOLVED_WORKER_PROVIDER:-}" \
        --adapter "${ORCHX_RESOLVED_WORKER_ADAPTER:-}" \
        --model "${ORCHX_RESOLVED_WORKER_MODEL:-}" \
        --local-provider "${ORCHX_RESOLVED_WORKER_LOCAL_PROVIDER:-}" \
        --provider-role "${ORCHX_RESOLVED_WORKER_ROLE:-}" \
        --boundary-grade "${ORCHX_BOUNDARY_GRADE:-}" \
        --jail-enabled "${ORCHX_JAIL_ENABLED:-}" \
        --run-id "${ORCHX_RUN_ID:-}" \
        --claim-id "${ORCHX_CLAIM_ID:-}" \
        --attempt "${ORCHX_ATTEMPT:-}" \
        --run-receipt "${ORCHX_RUN_RECEIPT:-}" \
        --artifact-manifest "${ORCHX_CAPSULE_ARTIFACT_MANIFEST:-}" \
        --json >/dev/null 2>&1 || true
}

update_task_status() {
    local phase="$1"

    case "$phase" in
        running|in_progress)
            run_task_action claim --owner "$OWNER"
            run_task_action start
            ;;
        completed|review)
            local closure_payload="${ORCHX_LAST_SYNC_BACK_OUTPUT:-{\"status\":\"shared_workspace\",\"transfer_status\":\"none\",\"changed\":[],\"changed_count\":0,\"target_hash_verified\":false,\"verified_target_hashes\":[]}}"
            run_task_action review \
                --evidence "ORCHX_CLOSURE_EVIDENCE ${closure_payload}" \
                --evidence-from-log "$WORKER_LOG" \
                --evidence "local worker completed; structured run receipt recorded at ${ORCHX_RUN_RECEIPT:-unknown}"
            ;;
        heartbeat)
            run_task_action heartbeat >/dev/null 2>&1 || true
            ;;
        failed|error)
            # A worker reports an outcome; only a supervisor may mutate the
            # task into a blocked terminal state.
            record_worker_event "failed" "worker outcome failed; supervisor decision required"
            ;;
        *)
            warn "未知任务状态阶段: $phase"
            ;;
    esac
}

# ── 主流程 ─────────────────────────────────────────────
main() {
    log "═══ OrchX Worker 启动 ═══"
    log "Sprint: $SPRINT | Module: $MODULE | Branch: $BRANCH"
    log "Provider: ${ORCHX_RESOLVED_WORKER_PROVIDER:-codex} | adapter=${ORCHX_RESOLVED_WORKER_ADAPTER:-codex} | model=${ORCHX_RESOLVED_WORKER_MODEL:-default}"
    if [[ -n "${ORCHX_RESOLVED_WORKER_EXECUTION_MODE:-}" ]]; then
        log "Provider execution: ${ORCHX_RESOLVED_WORKER_EXECUTION_MODE}"
    fi
    if [[ -n "${ORCHX_RESOLVED_WORKER_PERMISSION_MODE:-}" ]]; then
        log "Provider permission_mode: ${ORCHX_RESOLVED_WORKER_PERMISSION_MODE}"
    fi
    log "PID: $$ | 时间: $(date -Iseconds)"
    echo ""

    mkdir -p "$LOG_DIR"
    record_worker_event "spawning" "local worker launcher started"

    if [[ "${ORCHX_RESOLVED_WORKER_ENABLED:-1}" != "1" ]]; then
        err "worker provider disabled: ${ORCHX_RESOLVED_WORKER_PROVIDER:-unknown} reason=${ORCHX_RESOLVED_WORKER_DISABLED_REASON:-provider_disabled}"
        record_worker_event "blocked" "worker provider disabled before launch"
        record_run_receipt "blocked" "" "${ORCHX_RESOLVED_WORKER_DISABLED_REASON:-provider_disabled}"
        update_task_status "failed"
        exit 1
    fi

    if [[ -z "$MISSION_FILE" || ! -f "$MISSION_FILE" ]]; then
        err "缺少 Sprint mission 文件: $(orchx_missions_dir)/sprint-${SPRINT}-*.md"
        record_worker_event "failed" "missing sprint mission file"
        update_task_status "failed"
        exit 1
    fi
    
    acquire_lock
    update_task_status "running"
    prepare_run_capsule
    record_worker_event "running" "worker run capsule prepared"
    if ! capture_isolated_task_fence; then
        record_worker_event "failed" "isolated task fence capture failed"
        record_run_receipt "blocked" "" "isolated_task_fence_capture_failed"
        update_task_status "failed"
        exit 1
    fi
    start_heartbeat

    if [[ "${ORCHX_ISOLATED_WORKSPACE_STRATEGY:-}" == "copy" ]]; then
        cd "$TARGET_DIR"
        log "copy-isolated workspace: 跳过 git branch 切换"
    elif [[ -n "$GIT_ROOT" ]]; then
        cd "$GIT_ROOT"
        log "切换到分支: $BRANCH"
        git checkout "$BRANCH" 2>/dev/null || {
            warn "分支不存在，从当前分支创建"
            git checkout -b "$BRANCH" 2>/dev/null || true
        }
    else
        warn "未检测到 git 仓库，跳过 branch 切换"
        cd "$WORKSPACE_ROOT"
    fi
    
    # 构建 prompt
    local prompt
    prompt=$(build_prompt)
    
    # Provider receives the ephemeral raw prompt.  The durable debug copy is
    # redacted with the same policy used by logs, traces, receipts, and API.
    local prompt_file="$STATE_DIR/prompts/worker-${MODULE}.md"
    mkdir -p "$(dirname "$prompt_file")"
    RAW_PROMPT_FILE="$(mktemp "$TARGET_DIR/.orchx-worker-prompt.XXXXXX")"
    chmod 600 "$RAW_PROMPT_FILE"
    printf '%s\n' "$prompt" > "$RAW_PROMPT_FILE"
    printf '%s\n' "$prompt" \
        | PYTHONPATH="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}" python3 -m orchx.shared.redaction \
        > "$prompt_file"
    log "脱敏 Prompt 已保存: $prompt_file"
    record_worker_event "prompt_sent" "worker prompt saved and ready for provider CLI"
    
    # 调用 worker provider CLI
    log "🚀 启动 worker provider CLI..."
    echo ""
    record_worker_event "prompt_accepted" "worker provider process invoked with prompt file"
    
    local provider_command="${ORCHX_RESOLVED_WORKER_COMMAND:-}"
    local provider_adapter="${ORCHX_RESOLVED_WORKER_ADAPTER:-codex}"
    local provider_args=()
    case "$provider_adapter" in
        codex)
            provider_args=(exec --skip-git-repo-check --cd "$TARGET_DIR")
            case "${ORCHX_RESOLVED_WORKER_EXECUTION_MODE:-sandbox}" in
                no-sandbox|nosandbox|danger-full-access)
                    provider_args+=(--dangerously-bypass-approvals-and-sandbox)
                    ;;
                sandbox|full-auto|"")
                    provider_args+=(--full-auto)
                    ;;
                *)
                    err "未知 codex execution mode: ${ORCHX_RESOLVED_WORKER_EXECUTION_MODE}"
                    record_run_receipt "blocked" "" "unsupported_codex_execution_mode"
                    update_task_status "failed"
                    exit 1
                    ;;
            esac
            if [[ -n "${ORCHX_RESOLVED_WORKER_MODEL:-}" ]]; then
                provider_args+=(-m "$ORCHX_RESOLVED_WORKER_MODEL")
            fi
            if [[ "${ORCHX_RESOLVED_WORKER_OSS:-0}" == "1" ]]; then
                provider_args+=(--oss)
            fi
            if [[ -n "${ORCHX_RESOLVED_WORKER_LOCAL_PROVIDER:-}" ]]; then
                provider_args+=(--local-provider "$ORCHX_RESOLVED_WORKER_LOCAL_PROVIDER")
            fi
            if [[ -n "${ORCHX_RESOLVED_WORKER_REASONING_EFFORT:-}" ]]; then
                provider_args+=(-c "model_reasoning_effort=\"$ORCHX_RESOLVED_WORKER_REASONING_EFFORT\"")
            fi
            if [[ -n "${ORCHX_RESOLVED_WORKER_REASONING_SUMMARY:-}" ]]; then
                provider_args+=(-c "model_reasoning_summary=\"$ORCHX_RESOLVED_WORKER_REASONING_SUMMARY\"")
            fi
            ;;
        claude)
            provider_args=(-p --output-format stream-json --verbose --input-format text --permission-mode "${ORCHX_RESOLVED_WORKER_PERMISSION_MODE:-bypassPermissions}" --add-dir "$TARGET_DIR")
            if [[ -n "${ORCHX_RESOLVED_WORKER_MODEL:-}" ]]; then
                provider_args+=(--model "$ORCHX_RESOLVED_WORKER_MODEL")
            fi
            ;;
        *)
            err "未知 worker provider adapter: $provider_adapter"
            record_run_receipt "blocked" "" "unsupported_worker_provider_adapter"
            update_task_status "failed"
            exit 1
            ;;
    esac
    local provider_launch=()
    build_provider_launch provider_launch "$provider_command" "${provider_args[@]}"

    # ── Optional trace capture (opt-in via ORCHX_TRACE_LEVEL) ──
    # Codex uses its dedicated tee. Other adapters use the tolerant generic
    # worker tee so schema drift does not break worker logs. Claude hidden
    # thinking is redacted by default; ORCHX_TRACE_HIDDEN_THINKING=raw is an
    # explicit local audit override.
    local trace_level
    trace_level="$(orchx_config_get_env_first ORCHX_TRACE_LEVEL "trace.level" "off")"
    trace_level="${trace_level,,}"
    local trace_record_raw
    trace_record_raw="$(orchx_config_get_env_first ORCHX_TRACE_RECORD_RAW_EVENTS "trace.record_raw_events" "false")"
    local trace_hidden_thinking
    trace_hidden_thinking="$(orchx_config_get_env_first ORCHX_TRACE_HIDDEN_THINKING "trace.hidden_thinking" "redact")"
    if [[ "$provider_adapter" == "codex" ]]; then
        if [[ "$trace_level" =~ ^(full|on|1|true)$ ]]; then
            log "🔍 Trace capture enabled (level=$trace_level)"
        fi
        local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
        if [[ "${ORCHX_OUTPUT_CAPTURED:-0}" == "1" ]]; then
            "${provider_launch[@]}" --json - < "$RAW_PROMPT_FILE" 2>&1 \
                | ORCHX_STATE_DIR="$STATE_DIR" ORCHX_TRACE_RECORD_RAW_EVENTS="$trace_record_raw" PYTHONPATH="$orchx_pythonpath" \
                  python3 -m orchx.runtime.codex_tee \
                      --worker-id "$SAFE_MODULE" \
                      --turn-id "${ORCHX_TASK_SAFE_ID}-${SPRINT}" &
        else
            "${provider_launch[@]}" --json - < "$RAW_PROMPT_FILE" 2>&1 \
                | ORCHX_STATE_DIR="$STATE_DIR" ORCHX_TRACE_RECORD_RAW_EVENTS="$trace_record_raw" PYTHONPATH="$orchx_pythonpath" \
                  python3 -m orchx.runtime.codex_tee \
                      --worker-id "$SAFE_MODULE" \
                      --turn-id "${ORCHX_TASK_SAFE_ID}-${SPRINT}" \
                | tee -a "$WORKER_LOG" &
        fi
        WORKER_CLI_PID="$!"
    elif [[ "$provider_adapter" == "claude" ]]; then
        local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
        if [[ "${ORCHX_OUTPUT_CAPTURED:-0}" == "1" ]]; then
            "${provider_launch[@]}" < "$RAW_PROMPT_FILE" 2>&1 \
                | ORCHX_STATE_DIR="$STATE_DIR" ORCHX_TRACE_RECORD_RAW_EVENTS="$trace_record_raw" ORCHX_TRACE_HIDDEN_THINKING="$trace_hidden_thinking" PYTHONPATH="$orchx_pythonpath" \
                  python3 -m orchx.runtime.worker_tee \
                      --adapter "$provider_adapter" \
                      --worker-id "$SAFE_MODULE" \
                      --turn-id "${ORCHX_TASK_SAFE_ID}-${SPRINT}" &
        else
            "${provider_launch[@]}" < "$RAW_PROMPT_FILE" 2>&1 \
                | ORCHX_STATE_DIR="$STATE_DIR" ORCHX_TRACE_RECORD_RAW_EVENTS="$trace_record_raw" ORCHX_TRACE_HIDDEN_THINKING="$trace_hidden_thinking" PYTHONPATH="$orchx_pythonpath" \
                  python3 -m orchx.runtime.worker_tee \
                      --adapter "$provider_adapter" \
                      --worker-id "$SAFE_MODULE" \
                      --turn-id "${ORCHX_TASK_SAFE_ID}-${SPRINT}" \
                | tee -a "$WORKER_LOG" &
        fi
        WORKER_CLI_PID="$!"
    else
        if [[ "${ORCHX_OUTPUT_CAPTURED:-0}" == "1" ]]; then
            "${provider_launch[@]}" - < "$RAW_PROMPT_FILE" &
        else
            "${provider_launch[@]}" - < "$RAW_PROMPT_FILE" 2>&1 | tee -a "$WORKER_LOG" &
        fi
        WORKER_CLI_PID="$!"
    fi
    start_source_guard
    set +e
    wait "$WORKER_CLI_PID"
    local exit_code=$?
    set -e
    WORKER_CLI_PID=""
    rm -f -- "$RAW_PROMPT_FILE"
    RAW_PROMPT_FILE=""
    stop_source_guard
    record_bugfix_receipt

    if [[ -s "$SOURCE_DRIFT_FILE" ]]; then
        err "Source write guard detected source workspace mutation"
        cat "$SOURCE_DRIFT_FILE" >&2 || true
        stop_heartbeat
        record_worker_event "failed" "source workspace mutation detected during isolated worker run"
        record_run_receipt "blocked" "$exit_code" "source_guard_blocked"
        update_task_status "failed"
        exit 1
    fi

    if [[ "$exit_code" != "0" ]]; then
        err "Worker provider CLI 退出码: $exit_code"
        stop_heartbeat
        record_worker_event "failed" "worker provider CLI failed with exit_code=${exit_code}"
        record_run_receipt "failed" "$exit_code" "worker_provider_exit_nonzero"
        update_task_status "failed"
        exit $exit_code
    fi

    local intervention_output
    if ! intervention_output="$(
        PYTHONPATH="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}" python3 -m orchx.execution.intervention_delivery \
            --root "$ORCHX_DIR" deliver-after-turn \
            --task-id "$MODULE" \
            --workspace "$TARGET_DIR" \
            --provider "${ORCHX_RESOLVED_WORKER_PROVIDER:-}" 2>&1
    )"; then
        err "Response-required intervention was not delivered and acknowledged"
        err "$intervention_output"
        stop_heartbeat
        record_worker_event "blocked" "response-required intervention delivery/ack failed"
        record_run_receipt "blocked" "$exit_code" "response_required_intervention_unacknowledged"
        update_task_status "failed"
        exit 1
    fi
    if [[ -n "$intervention_output" ]]; then
        log "Intervention delivery: $intervention_output"
    fi

    if [[ "${ORCHX_CAN_SYNC_BACK:-1}" != "1" ]]; then
        stop_heartbeat
        record_worker_event "blocked" "boundary review-only; sync-back disabled"
        record_run_receipt "blocked" "$exit_code" "boundary_review_only_no_sync_back"
        update_task_status "failed"
        exit 1
    fi
    
    if ! check_source_workspace_clean; then
        stop_heartbeat
        record_worker_event "failed" "source workspace mutation detected before isolated sync-back"
        record_run_receipt "blocked" "$exit_code" "source_workspace_mutation_before_sync_back"
        update_task_status "failed"
        exit 1
    fi

    set +e
    sync_back_isolated_workspace
    local sync_status=$?
    set -e
    if [[ "$sync_status" != "0" && "$sync_status" != "3" ]]; then
        stop_heartbeat
        if [[ "$sync_status" == "2" ]]; then
            record_worker_event "stale_finish" "isolated workspace sync-back skipped because task attempt changed or was sent back"
            record_run_receipt "blocked" "$exit_code" "stale_task_attempt"
            warn "Worker result is stale for current task attempt; kept isolated workspace and skipped review"
            exit 0
        fi
        record_worker_event "failed" "isolated workspace sync-back failed or blocked"
        record_run_receipt "blocked" "$exit_code" "isolated_workspace_sync_back_blocked"
        update_task_status "failed"
        exit 1
    fi

    # Worker completion is an outcome receipt, not a Supervisor mutation.
    # Autopilot reconciles a current-attempt successful receipt into review.
    stop_heartbeat
    record_run_receipt "succeeded" "$exit_code" ""
    if [[ "$sync_status" == "3" ]]; then
        record_worker_event "finished" "local worker succeeded with partial transfer; supervisor review required"
    else
        record_worker_event "finished" "local worker succeeded; supervisor review required"
    fi

    if [[ "${ORCHX_ISOLATED_WORKSPACE_ENABLED:-}" == "1" ]]; then
        if [[ "$sync_status" == "3" ]]; then
            cleanup_isolated_workspace_success "partial"
        else
            cleanup_isolated_workspace_success "success"
        fi
    elif [[ -n "$GIT_ROOT" ]]; then
        log "提交变更..."
        cd "$GIT_ROOT"
        stage_write_scope_changes
        git commit -m "orchx: sprint-${SPRINT} fill ${RUNTIME_ROOT}/${MODULE}/" 2>/dev/null || {
            warn "没有变更需要提交（可能文件未修改）"
        }
    fi
    
    log "✅ Worker 完成！模块: ${MODULE}"
    echo ""
    
    # 检查邮箱看是否有修复请求
    if check_mailbox; then
        log "发现修复请求，重新运行 worker provider 修复..."
        # TODO: 构建修复 prompt 并重新运行
    fi
}

main "$@"
