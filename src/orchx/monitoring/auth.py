"""Authentication helpers for the OrchX monitor."""

from __future__ import annotations

from urllib.parse import parse_qs


def is_loopback_host(host: str) -> bool:
    value = str(host or "").strip().lower()
    return value in {"127.0.0.1", "localhost", "::1"}

def monitor_auth_required(host: str, mode: str) -> bool:
    value = str(mode or "auto").strip().lower()
    if value in {"always", "true", "1", "yes", "on"}:
        return True
    if value in {"never", "false", "0", "no", "off"}:
        return False
    return not is_loopback_host(host)

def request_token(headers: object, parsed) -> str:
    header_token = ""
    try:
        header_token = str(headers.get("X-OrchX-Token") or "").strip()
        authorization = str(headers.get("Authorization") or "").strip()
    except AttributeError:
        authorization = ""
    if header_token:
        return header_token
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    query = parse_qs(parsed.query or "")
    return str((query.get("token") or [""])[0]).strip()
