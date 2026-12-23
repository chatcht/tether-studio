"""Single-tenant operator auth and role gates.

Supported deployment: one host, shared secrets in env (not SSO / multi-tenant).
Roles:
- viewer: read pages and GET APIs
- operator: mutations, uploads, publish, WebDAV writes
"""
from __future__ import annotations

import hmac
import os
from dataclasses import dataclass


ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
_ROLE_RANK = {ROLE_VIEWER: 1, ROLE_OPERATOR: 2}

# Paths anyone may hit without a token (health only).
PUBLIC_PATHS = frozenset({"/api/health"})

# Mutations that change Shopify or local shoot state require operator.
OPERATOR_PREFIXES = (
    "/api/",
    "/dav",
)
OPERATOR_METHODS = frozenset({"POST", "PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK"})


@dataclass(frozen=True)
class Principal:
    role: str
    subject: str


def deploy_mode() -> str:
    return (_env_value("TETHER_DEPLOY_MODE") or "local").strip().lower() or "local"


def auth_enabled() -> bool:
    """Auth is mandatory in production; optional locally when tokens are unset."""
    if deploy_mode() == "production":
        # TETHER_AUTH_DISABLED cannot bypass production.
        return True
    if (os.environ.get("TETHER_AUTH_DISABLED") or "").strip() in {"1", "true", "yes"}:
        return False
    return bool(operator_token() or viewer_token())


def production_auth_ready() -> bool:
    """Production single-tenant hosts must set an operator token."""
    if deploy_mode() != "production":
        return True
    return bool(operator_token())


def _env_value(key: str) -> str:
    value = (os.environ.get(key) or "").strip()
    if value:
        return value
    try:
        from .http_util import load_env_file
        from .config import ENV_PATH

        return (load_env_file(ENV_PATH).get(key) or "").strip()
    except Exception:
        return ""


def operator_token() -> str:
    return _env_value("TETHER_OPERATOR_TOKEN")


def viewer_token() -> str:
    return _env_value("TETHER_VIEWER_TOKEN")


def _tokens_from_authorization(header_value: str | None) -> list[str]:
    raw = (header_value or "").strip()
    if not raw:
        return []
    lower = raw.lower()
    if lower.startswith("bearer "):
        return [raw[7:].strip()]
    if lower.startswith("basic "):
        import base64

        try:
            decoded = base64.b64decode(raw[6:].strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return []
        if ":" not in decoded:
            return [decoded]
        user, password = decoded.split(":", 1)
        # Accept password as the token; username may be role hint or ignored.
        return [password.strip(), user.strip()]
    return [raw]


def resolve_principal(authorization: str | None, token_header: str | None = None) -> Principal | None:
    """Map Authorization / X-Tether-Token to a principal."""
    candidates = [item for item in _tokens_from_authorization(authorization) if item]
    header_token = (token_header or "").strip()
    if header_token:
        candidates.append(header_token)
    if not candidates:
        return None
    op = operator_token()
    view = viewer_token()
    for token in candidates:
        if op and hmac.compare_digest(token, op):
            return Principal(role=ROLE_OPERATOR, subject="operator")
        if view and hmac.compare_digest(token, view):
            return Principal(role=ROLE_VIEWER, subject="viewer")
    return None


def role_allows(role: str, needed: str) -> bool:
    return _ROLE_RANK.get(role, 0) >= _ROLE_RANK.get(needed, 99)


def required_role(method: str, path: str) -> str | None:
    """Return the role required for this request, or None when public."""
    if path in PUBLIC_PATHS:
        return None
    method = (method or "GET").upper()
    if method in OPERATOR_METHODS and path.startswith(OPERATOR_PREFIXES):
        # WebDAV writes and every /api POST-like call need operator.
        if method == "GET" or method == "HEAD" or method == "OPTIONS" or method == "PROPFIND":
            return ROLE_VIEWER
        return ROLE_OPERATOR
    if path.startswith("/api/") or path.startswith("/dav"):
        return ROLE_VIEWER
    # HTML pages and static assets: viewer when auth is on.
    return ROLE_VIEWER


def authorize(method: str, path: str, authorization: str | None, token_header: str | None = None) -> tuple[Principal | None, str | None]:
    """
    Returns (principal, error).
    error is None when allowed; otherwise a short reason for 401/403.
    """
    if not auth_enabled():
        return Principal(role=ROLE_OPERATOR, subject="auth-disabled"), None
    needed = required_role(method, path)
    if needed is None:
        return Principal(role=ROLE_VIEWER, subject="public"), None
    principal = resolve_principal(authorization, token_header)
    if principal is None:
        return None, "Sign in with a Tether token."
    if not role_allows(principal.role, needed):
        return principal, "Operator role required for this action."
    return principal, None


def data_root_is_isolated(data_path: str, repo_root: str) -> bool:
    """True when runtime data is outside the git checkout (preferred for production)."""
    data = os.path.realpath(data_path)
    root = os.path.realpath(repo_root)
    try:
        common = os.path.commonpath([data, root])
    except ValueError:
        return True
    return common != root
