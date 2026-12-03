"""Write-scope expansion hint heuristics for agent packets."""

from __future__ import annotations


EXPANSION_HINT_KEYWORDS = {
    "adapter",
    "adapters",
    "api",
    "barrel",
    "client",
    "clients",
    "facade",
    "facades",
    "gateway",
    "index",
    "registry",
    "registries",
    "service",
    "services",
    "sdk",
}


def scope_expansion_candidate_hints(
    task_id: str,
    *,
    read_scope: list[str],
    write_scope: list[str],
    forbidden_scope: list[str],
    limit: int = 8,
) -> list[dict[str, str]]:
    """Suggest likely shared-surface paths that may need supervisor expansion."""

    hints: list[dict[str, str]] = []
    for path in read_scope:
        text = str(path or "").strip()
        if not text or scope_is_covered_by(text, write_scope):
            continue
        if any(scopes_overlap(text, forbidden) for forbidden in forbidden_scope):
            continue
        if not looks_like_code_or_script_scope(text) or looks_like_control_plane_path(text):
            continue
        if looks_like_test_path(text):
            continue
        if not looks_like_shared_surface(text):
            continue
        hints.append(
            {
                "path": text,
                "reason": (
                    "read_scope includes a likely shared facade/client/adapter/API/registry path; "
                    "inspect it for reuse and request write_scope expansion before editing."
                ),
                "request_command": (
                    "python -m orchx.cli scope request "
                    f"{task_id} --path {shell_quote_hint(text)} --reason "
                    "\"shared surface change required by implementation\""
                ),
            }
        )
        if len(hints) >= max(1, int(limit)):
            break
    return hints

def looks_like_shared_surface(path: str) -> bool:
    parts = path.replace("\\", "/").replace(".", "/").replace("-", "/").replace("_", "/").lower().split("/")
    return any(part in EXPANSION_HINT_KEYWORDS for part in parts if part)

def looks_like_code_or_script_scope(path: str) -> bool:
    text = path.replace("\\", "/").lower().rstrip("/")
    if text.endswith("/**"):
        text = text[:-3]
    suffixes = (
        ".cjs",
        ".go",
        ".java",
        ".js",
        ".jsx",
        ".mjs",
        ".py",
        ".rs",
        ".sh",
        ".ts",
        ".tsx",
    )
    if text.endswith(suffixes):
        return True
    return any(part in {"src", "scripts", "application", "contracts", "interface", "runtime"} for part in text.split("/"))

def looks_like_control_plane_path(path: str) -> bool:
    parts = path.replace("\\", "/").lower().split("/")
    return bool(parts and parts[0] in {"profiles", "missions", "state", "templates", "docs"})

def looks_like_test_command(value: str) -> bool:
    text = value.strip().lower()
    return any(
        token in text
        for token in (
            "pytest",
            "npm run",
            "npx",
            "pnpm",
            "go test",
            "cargo test",
            "ruff",
            "mypy",
        )
    )

def looks_like_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").lower().split("/")
    filename = parts[-1] if parts else ""
    return (
        "tests" in parts
        or "__tests__" in parts
        or filename.startswith("test_")
        or filename.endswith(".test.ts")
        or filename.endswith(".test.tsx")
        or filename.endswith(".spec.ts")
        or filename.endswith(".spec.tsx")
    )

def scope_is_covered_by(path: str, scopes: list[str]) -> bool:
    return any(scope_covers(scope, path) for scope in scopes)

def scopes_overlap(left: str, right: str) -> bool:
    left_prefix = normalized_scope_prefix(left)
    right_prefix = normalized_scope_prefix(right)
    if not left_prefix or not right_prefix:
        return False
    return (
        left_prefix == right_prefix
        or left_prefix.startswith(right_prefix + "/")
        or right_prefix.startswith(left_prefix + "/")
    )

def scope_covers(scope: str, path: str) -> bool:
    scope_prefix = normalized_scope_prefix(scope)
    path_prefix = normalized_scope_prefix(path)
    if not scope_prefix or not path_prefix:
        return False
    return path_prefix == scope_prefix or path_prefix.startswith(scope_prefix + "/")

def normalized_scope_prefix(value: str) -> str:
    text = str(value or "").replace("\\", "/").strip().lstrip("./")
    if not text:
        return ""
    wildcard_index = min((index for marker in ("**", "*") if (index := text.find(marker)) >= 0), default=-1)
    if wildcard_index >= 0:
        text = text[:wildcard_index]
    return text.rstrip("/")

def shell_quote_hint(value: str) -> str:
    if not value:
        return "''"
    if all(char.isalnum() or char in "/._+-=:" for char in value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"
