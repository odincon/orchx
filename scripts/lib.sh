#!/usr/bin/env bash
# OrchX — shared shell helpers

set -euo pipefail

ORCHX_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORCHX_DIR="$(dirname "$ORCHX_SCRIPT_DIR")"
ORCHX_CONFIG="$ORCHX_DIR/config.toml"

orchx_resolve_path() {
    local base="$1"
    local value="$2"
    python3 - "$base" "$value" <<'PY'
from pathlib import Path
import sys

base = Path(sys.argv[1])
value = sys.argv[2]
path = Path(value)
if not path.is_absolute():
    path = base / path
print(path.resolve())
PY
}

orchx_resolve_from_orchx() {
    local value="$1"
    if [[ -z "$value" ]]; then
        printf '%s\n' "$ORCHX_DIR"
    elif [[ "$value" = /* ]]; then
        printf '%s\n' "$value"
    else
        orchx_resolve_path "$ORCHX_DIR" "$value"
    fi
}

orchx_config_get() {
    local key="$1"
    python3 - "$ORCHX_CONFIG" "$key" <<'PY'
import pathlib
import sys
import tomllib

config_path = pathlib.Path(sys.argv[1])
key = sys.argv[2].split(".")

if not config_path.exists():
    print("")
    raise SystemExit(0)

with config_path.open("rb") as handle:
    data = tomllib.load(handle)

current = data
for part in key:
    if not isinstance(current, dict):
        current = ""
        break
    current = current.get(part, "")

if isinstance(current, bool):
    print("true" if current else "false")
elif isinstance(current, (int, float, str)):
    print(current)
else:
    print("")
PY
}

orchx_config_get_list() {
    local key="$1"
    python3 - "$ORCHX_CONFIG" "$key" <<'PY'
import pathlib
import sys
import tomllib

config_path = pathlib.Path(sys.argv[1])
key = sys.argv[2].split(".")

if not config_path.exists():
    raise SystemExit(0)

with config_path.open("rb") as handle:
    data = tomllib.load(handle)

current = data
for part in key:
    if not isinstance(current, dict):
        current = []
        break
    current = current.get(part, [])

if isinstance(current, list):
    for item in current:
        print(item)
PY
}

orchx_config_get_env_first() {
    local env_name="$1"
    local config_key="$2"
    local default_value="${3:-}"
    local value="${!env_name:-}"

    if [[ -z "$value" ]]; then
        value="$(orchx_config_get "$config_key")"
    fi
    if [[ -z "$value" ]]; then
        value="$default_value"
    fi
    printf '%s\n' "$value"
}

orchx_workspace_root() {
    if [[ -n "${ORCHX_EFFECTIVE_WORKSPACE_ROOT:-}" ]]; then
        printf '%s\n' "$ORCHX_EFFECTIVE_WORKSPACE_ROOT"
        return
    fi
    local value
    value="$(orchx_config_get "workspace.root")"
    if [[ -z "$value" ]]; then
        printf '%s\n' "$(dirname "$ORCHX_DIR")"
    elif [[ "$value" = /* ]]; then
        printf '%s\n' "$value"
    else
        orchx_resolve_path "$ORCHX_DIR" "$value"
    fi
}

orchx_workspace_name() {
    local value
    value="$(orchx_config_get "workspace.name")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "standalone"
    fi
}

orchx_workspace_target() {
    if [[ -n "${ORCHX_EFFECTIVE_WORKSPACE_TARGET:-}" ]]; then
        printf '%s\n' "$ORCHX_EFFECTIVE_WORKSPACE_TARGET"
        return
    fi
    local value
    value="$(orchx_config_get "workspace.target")"
    if [[ -z "$value" ]]; then
        printf '%s\n' "$(orchx_workspace_root)"
    elif [[ "$value" = /* ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "$(orchx_workspace_root)/$value"
    fi
}

orchx_contracts_dir() {
    local value
    value="$(orchx_config_get "workspace.contracts")"
    if [[ -z "$value" ]]; then
        printf '%s\n' "$(orchx_workspace_target)/contracts"
    elif [[ "$value" = /* ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "$(orchx_workspace_root)/$value"
    fi
}

orchx_reference_dir() {
    local value
    value="$(orchx_config_get "workspace.reference")"
    if [[ -n "$value" && "$value" != /* ]]; then
        printf '%s\n' "$(orchx_workspace_root)/$value"
        return
    fi
    printf '%s\n' "$value"
}

orchx_runtime_root() {
    local value
    value="$(orchx_config_get "workspace.runtime_root")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "runtime"
    fi
}

orchx_state_dir() {
    local value
    value="$(orchx_config_get "orchx.state_dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        orchx_resolve_from_orchx "state"
    fi
}

orchx_profile_id() {
    local value
    value="$(orchx_config_get "profile.id")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "default"
    fi
}

orchx_profile_name() {
    local value
    value="$(orchx_config_get "profile.name")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "默认执行画像"
    fi
}

orchx_profile_dir() {
    local value
    value="$(orchx_config_get "profile.dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        printf '%s\n' "$(dirname "$(orchx_missions_dir)")"
    fi
}

orchx_profile_context_file() {
    local profile_dir
    profile_dir="$(orchx_profile_dir)"
    local value
    value="$(orchx_config_get "profile.prompt_context_file")"
    if [[ -n "$value" ]]; then
        if [[ "$value" = /* ]]; then
            printf '%s\n' "$value"
        else
            printf '%s\n' "$profile_dir/$value"
        fi
    else
        printf '%s\n' ""
    fi
}

orchx_missions_dir() {
    local value
    value="$(orchx_config_get "orchx.missions_dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        orchx_resolve_from_orchx "missions"
    fi
}

orchx_templates_dir() {
    local value
    value="$(orchx_config_get "orchx.templates_dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        orchx_resolve_from_orchx "templates"
    fi
}

orchx_template_file() {
    local name="${1:-fill-module.md}"
    printf '%s\n' "$(orchx_templates_dir)/$name"
}

orchx_web_dir() {
    local value
    value="$(orchx_config_get "orchx.web_dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        orchx_resolve_from_orchx "web"
    fi
}

orchx_session_name() {
    local value
    value="$(orchx_config_get "team.session_name")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "orchx"
    fi
}

orchx_verify_interval() {
    local value
    value="$(orchx_config_get "team.verify_interval")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "60"
    fi
}

orchx_branch_base() {
    local value
    value="$(orchx_config_get "branches.base")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "main"
    fi
}

orchx_monitor_host() {
    local value
    value="$(orchx_config_get "monitor.host")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "127.0.0.1"
    fi
}

orchx_monitor_port() {
    local value
    value="$(orchx_config_get "monitor.port")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "38765"
    fi
}

orchx_monitor_refresh_seconds() {
    local value
    value="$(orchx_config_get "monitor.refresh_seconds")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "2"
    fi
}

orchx_logging_dir() {
    local value
    value="$(orchx_config_get "logging.dir")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        printf '%s\n' "$(orchx_state_dir)/logs"
    fi
}

orchx_shadow_root() {
    local value
    value="$(orchx_config_get "shadow.root")"
    if [[ -n "$value" ]]; then
        orchx_resolve_from_orchx "$value"
    else
        orchx_resolve_from_orchx "state/shadow"
    fi
}

orchx_shadow_index_file() {
    local value
    value="$(orchx_config_get "shadow.index_file")"
    if [[ -n "$value" ]]; then
        if [[ "$value" = /* ]]; then
            printf '%s\n' "$value"
        else
            printf '%s\n' "$(orchx_shadow_root)/$value"
        fi
    else
        printf '%s\n' "$(orchx_shadow_root)/index.json"
    fi
}

orchx_codex_model() {
    orchx_config_get_env_first "ORCHX_CODEX_MODEL" "codex.model"
}

orchx_codex_reasoning_effort() {
    orchx_config_get_env_first "ORCHX_CODEX_REASONING_EFFORT" "codex.reasoning_effort"
}

orchx_codex_reasoning_summary() {
    orchx_config_get_env_first "ORCHX_CODEX_REASONING_SUMMARY" "codex.reasoning_summary"
}

orchx_codex_execution_mode() {
    orchx_config_get_env_first "ORCHX_CODEX_EXECUTION_MODE" "codex.execution_mode" "sandbox"
}

orchx_remote_host() {
    orchx_config_get_env_first "ORCHX_REMOTE_HOST" "remote.host"
}

orchx_remote_workdir() {
    orchx_config_get_env_first "ORCHX_REMOTE_WORKDIR" "remote.workdir" "$(orchx_workspace_root)"
}

orchx_remote_codex_bin() {
    orchx_config_get_env_first "ORCHX_REMOTE_CODEX_BIN" "remote.codex_bin" "codex"
}

orchx_remote_ssh_opts() {
    orchx_config_get_env_first "ORCHX_REMOTE_SSH_OPTS" "remote.ssh_opts"
}

orchx_branch_pattern() {
    local value
    value="$(orchx_config_get "branches.pattern")"
    if [[ -n "$value" ]]; then
        printf '%s\n' "$value"
    else
        printf '%s\n' "orchx/worker-{name}"
    fi
}

orchx_branch_name() {
    local name="$1"
    local pattern
    pattern="$(orchx_branch_pattern)"
    printf '%s\n' "${pattern//\{name\}/$name}"
}

orchx_mission_file() {
    local sprint="$1"
    local missions_dir
    missions_dir="$(orchx_missions_dir)"
    local candidate
    candidate="$(find "$missions_dir" -maxdepth 1 -type f -name "sprint-${sprint}-*.md" | sort | head -1)"
    if [[ -n "$candidate" ]]; then
        printf '%s\n' "$candidate"
        return
    fi
    return 1
}

orchx_sprint_modules() {
    local sprint="$1"
    local key="sprint_modules.sprint_${sprint}"
    local modules
    modules="$(orchx_config_get_list "$key" | tr '\n' ' ' | xargs)"
    if [[ -n "$modules" ]]; then
        printf '%s\n' "$modules"
        return
    fi
    return 1
}

orchx_build_worker_prompt() {
    local sprint="$1"
    local module="$2"
    local template_name="${3:-fill-module.md}"
    local role="${4:-executor}"

    # template_name is kept for compatibility; provider-facing prompts are rendered by the Python registry.
    _="$template_name"
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"
    PYTHONPATH="$orchx_pythonpath" python3 -m orchx.prompts.renderer worker-launcher \
        --root "$ORCHX_DIR" \
        --sprint "$sprint" \
        --task-id "$module" \
        --role "$role"
}

orchx_build_shadow_context() {
    local module="$1"
    local role="${2:-executor}"
    local index_file
    index_file="$(orchx_shadow_index_file)"
    local orchx_pythonpath="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}"

    if [[ "$role" == "executor" ]]; then
        local context_json
        if [[ -n "${ORCHX_CAPSULE_CONTEXT_PACK:-}" && -f "${ORCHX_CAPSULE_CONTEXT_PACK:-}" ]]; then
            context_json="$(cat "${ORCHX_CAPSULE_CONTEXT_PACK}")"
        elif context_json="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.execution.context_broker --root "$ORCHX_DIR" pack --task-id "$module" --role "$role" --json 2>/dev/null)"; then
            :
        else
            context_json=""
        fi
        if [[ -n "$context_json" ]]; then
            cat <<EOF
Use this bounded worker context pack to choose what to read, what to write, and what to verify. It is generated by OrchX and intentionally excludes full task history, provider memory, and raw control-plane state.

\`\`\`json
$context_json
\`\`\`
EOF
            return 0
        fi
    fi

    if [[ ! -f "$index_file" ]]; then
        cat <<EOF
Shadow index unavailable.

- Expected index: $index_file
- To generate it: PYTHONPATH=src python -m orchx.cli shadow build
- This is advisory context only; source files, task cards, tests, and evidence remain authoritative.
EOF
        return 0
    fi

    local context_json
    if context_json="$(PYTHONPATH="$orchx_pythonpath" python3 -m orchx.cli --root "$ORCHX_DIR" prep "$module" --role "$role" --json 2>/dev/null)"; then
        cat <<EOF
Use this contract-bounded prep packet to choose what to read, what to write, and what to verify. Do not treat it as a replacement for source code or tests.

\`\`\`json
$context_json
\`\`\`
EOF
        return 0
    fi

    cat <<EOF
Shadow context query failed.

- Index: $index_file
- Task: $module
- Role: $role
- Rebuild with: PYTHONPATH=src python -m orchx.cli shadow build
- Continue conservatively with the task card write_scope and mission acceptance criteria.
EOF
}
