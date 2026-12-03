#!/usr/bin/env bash
# OrchX — 状态查看器
# 用法: ./status.sh

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$SCRIPT_DIR/lib.sh"

ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
STATE_DIR="$(orchx_state_dir)"

# ── 颜色 ───────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

# ── 主函数 ─────────────────────────────────────────────
main() {
    if [[ -t 1 ]] && command -v clear &>/dev/null; then
        clear
    fi
    echo ""
    echo -e "${BLUE}${BOLD}╔══════════════════════════════════════════════════════╗${NC}"
    echo -e "${BLUE}${BOLD}║                OrchX Status Console                 ║${NC}"
    echo -e "${BLUE}${BOLD}║              $(date '+%Y-%m-%d %H:%M:%S')                 ║${NC}"
    echo -e "${BLUE}${BOLD}╚══════════════════════════════════════════════════════╝${NC}"
    echo ""

    echo -e "${BOLD}📋 任务卡${NC}"
    echo -e "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    if [[ -f "$STATE_DIR/tasks.json" ]]; then
        python3 - "$STATE_DIR/tasks.json" <<'PY'
import json
import sys

path = sys.argv[1]
with open(path, "r", encoding="utf-8") as handle:
    data = json.load(handle)

tasks = data.get("tasks", {})
if isinstance(tasks, dict):
    rows = [{"id": task_id, **payload} for task_id, payload in tasks.items()]
else:
    rows = list(tasks)

print("  {:<28} {:<18} {:<12} {:<10} {:<6}".format("任务", "Owner", "状态", "验证", "Mail"))
print("  " + "─" * 82)
for row in rows:
    task_id = str(row.get("id") or row.get("task_id") or "unknown")
    owner = str(row.get("owner") or row.get("worker") or "-")
    status = str(row.get("status", "draft"))
    verify = str(row.get("verify_status", "-"))
    mail = row.get("mailbox_count", 0)
    print("  {:<28} {:<18} {:<12} {:<10} {:<6}".format(task_id[:28], owner[:18], status[:12], verify[:10], str(mail)))
PY
    else
        echo "  尚未创建 state/tasks.json"
    fi

    echo ""

    echo -e "${BOLD}🔒 Locks${NC}"
    echo -e "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    if compgen -G "$STATE_DIR/locks/*.lock" > /dev/null; then
        for lockfile in "$STATE_DIR"/locks/*.lock; do
            [[ -f "$lockfile" ]] || continue
            printf "  %-24s pid=%s\n" "$(basename "$lockfile" .lock)" "$(cat "$lockfile" 2>/dev/null || echo '?')"
        done
    else
        echo "  无活跃 lock"
    fi

    echo ""

    echo -e "${BOLD}📬 修复请求${NC}"
    echo -e "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    if [[ -d "$STATE_DIR/mailbox" ]]; then
        local fix_count=0
        for mailbox in "$STATE_DIR"/mailbox/*; do
            [[ -d "$mailbox" ]] || continue
            local count
            count=$(find "$mailbox" -maxdepth 1 -name 'fix-*.md' | wc -l)
            if [[ "$count" -gt 0 ]]; then
                echo -e "  ${YELLOW}📮${NC} $(basename "$mailbox"): $count 个待处理"
                ((fix_count+=count))
            fi
        done
        if [[ "$fix_count" -eq 0 ]]; then
            echo -e "  ${GREEN}无待处理修复请求 ✨${NC}"
        fi
    else
        echo "  mailbox/ 尚未创建"
    fi

    echo ""

    # ── 日志尾部 ──────────────────────────────────────────
    echo -e "${BOLD}📄 最新日志${NC}"
    echo -e "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    if [[ -d "$STATE_DIR/logs" ]]; then
        for logfile in "$STATE_DIR"/logs/*.log; do
            if [[ -f "$logfile" ]]; then
                echo -e "  ${CYAN}$(basename "$logfile"):${NC}"
                tail -2 "$logfile" 2>/dev/null | sed 's/^/    /'
            fi
        done
    else
        echo "  logs/ 尚未创建"
    fi

    echo ""
    echo -e "${BLUE}─── 自动刷新 (5s) ───${NC}"
}

main
