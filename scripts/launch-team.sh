#!/usr/bin/env bash
# OrchX — Worker CLI 并行编排启动器
# 用法: ./launch-team.sh [sprint_number] [worker_count]

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$SCRIPT_DIR/lib.sh"

ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
WORKSPACE_ROOT="$(orchx_workspace_root)"
TARGET_DIR="$(orchx_workspace_target)"
SESSION_NAME="$(orchx_session_name)"

# ── 配置 ───────────────────────────────────────────────
SPRINT="${1:-1}"
WORKERS="${2:-3}"
STATE_DIR="$(orchx_state_dir)"
LOG_DIR="$(orchx_logging_dir)"

# ── 颜色 ───────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log()  { echo -e "${GREEN}[OrchX]${NC} $*"; }
warn() { echo -e "${YELLOW}[OrchX]${NC} $*"; }
err()  { echo -e "${RED}[OrchX]${NC} $*" >&2; }

# ── 前置检查 ───────────────────────────────────────────
check_deps() {
    local missing=0
    for cmd in tmux git python3; do
        if ! command -v "$cmd" &>/dev/null; then
            err "缺少依赖: $cmd"
            missing=1
        fi
    done
    if [[ $missing -eq 1 ]]; then
        exit 1
    fi
}

# ── Sprint 到任务映射 ──────────────────────────────────
get_sprint_modules() {
    orchx_sprint_modules "$SPRINT" || {
        err "无效 Sprint: $SPRINT (1-7)"
        exit 1
    }
}

get_sprint_mission() {
    orchx_mission_file "$SPRINT"
}

# ── 初始化状态目录 ─────────────────────────────────────
init_state() {
    mkdir -p "$STATE_DIR/locks" "$STATE_DIR/mailbox" "$LOG_DIR"
    # 初始化任务跟踪
    if [[ ! -f "$STATE_DIR/tasks.json" ]]; then
        echo '{"sprint": '"$SPRINT"', "started_at": "'"$(date -Iseconds)"'", "tasks": {}}' > "$STATE_DIR/tasks.json"
    fi
    log "状态目录就绪: $STATE_DIR"
}

# ── 创建 worker 分支 ──────────────────────────────────
setup_branches() {
    local git_root
    git_root="$(
        git -C "$TARGET_DIR" rev-parse --show-toplevel 2>/dev/null \
        || git -C "$WORKSPACE_ROOT" rev-parse --show-toplevel 2>/dev/null \
        || true
    )"

    if [[ -z "$git_root" ]]; then
        warn "未检测到 git 仓库，跳过分支创建"
        return
    fi

    cd "$git_root"
    local base_branch
    base_branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || orchx_branch_base)
    
    local modules
    modules=$(get_sprint_modules)
    local i=0
    for mod in $modules; do
        local branch
        branch="$(orchx_branch_name "$mod")"
        if git rev-parse --verify "$branch" &>/dev/null; then
            warn "分支已存在: $branch (跳过创建)"
        else
            git branch "$branch" "$base_branch" 2>/dev/null || true
            log "创建分支: $branch (基于 $base_branch)"
        fi
        i=$((i + 1))
    done
}

# ── 启动 tmux 会话 ────────────────────────────────────
launch_tmux() {
    # 如果已有会话，先关闭
    tmux kill-session -t "$SESSION_NAME" 2>/dev/null || true
    
    local modules
    modules=$(get_sprint_modules)
    local mod_array=($modules)
    local count=${#mod_array[@]}
    
    # 创建会话 + 第一个 worker
    local first_mod="${mod_array[0]}"
    tmux new-session -d -s "$SESSION_NAME" -n "worker-${first_mod}" \
        "$SCRIPT_DIR/run-worker.sh $SPRINT $first_mod"
    
    # 添加更多 worker 窗口
    for ((i=1; i<count; i++)); do
        local mod="${mod_array[$i]}"
        tmux new-window -t "$SESSION_NAME" -n "worker-${mod}" \
            "$SCRIPT_DIR/run-worker.sh $SPRINT $mod"
    done
    
    # 添加 verifier 窗口
    tmux new-window -t "$SESSION_NAME" -n "verifier" \
        "$SCRIPT_DIR/verify-loop.sh $SPRINT"
    
    # 添加 status 窗口
    tmux new-window -t "$SESSION_NAME" -n "status" \
        "watch -n 5 $SCRIPT_DIR/status.sh $SPRINT"
    
    log "tmux 会话已启动: $SESSION_NAME"
    log "窗口: ${mod_array[*]} | verifier | status"
}

# ── 主流程 ─────────────────────────────────────────────
main() {
    echo ""
    echo -e "${BLUE}╔══════════════════════════════════════╗${NC}"
    echo -e "${BLUE}║         OrchX — 编排启动器           ║${NC}"
    echo -e "${BLUE}║  Worker CLI Parallel Orchestrator    ║${NC}"
    echo -e "${BLUE}╚══════════════════════════════════════╝${NC}"
    echo ""
    
    log "Sprint: $SPRINT | Workers: $(get_sprint_modules | wc -w)"
    log "Mission: $(get_sprint_mission)"
    log "Workspace: $TARGET_DIR"
    echo ""
    
    check_deps
    init_state
    setup_branches
    launch_tmux
    
    echo ""
    log "✅ 全部启动完成！"
    echo ""
    echo -e "  ${GREEN}进入编排会话:${NC}  tmux attach -t $SESSION_NAME"
    echo -e "  ${GREEN}查看状态:${NC}      $SCRIPT_DIR/status.sh $SPRINT"
    echo -e "  ${GREEN}查看日志:${NC}      tail -f $LOG_DIR/*.log"
    echo -e "  ${GREEN}停止所有:${NC}      tmux kill-session -t $SESSION_NAME"
    echo ""
}

main "$@"
