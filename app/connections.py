"""First-run onboarding and credential recovery (single-tenant).

Redacted connection status for the operator UI. Secrets never appear in
responses, URLs, or logs. Only explicitly configured credentials are used. Supports offline/mock continuation when providers are unavailable.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from .auth import ROLE_OPERATOR, deploy_mode
from .config import ENV_PATH
from .http_util import load_env_file, openrouter_key, shopify_config
from .shopify_mock import mock_enabled, shopify_mode

# Shopify same-org client credentials (not third-party store OAuth):
# https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant

SHOPIFY_STATES = (
    "ok",
    "unconfigured",
    "reauthorize",
    "reinstall",
    "missing_scope",
    "temporary_outage",
    "writes_disabled",
    "mock",
)

OPENROUTER_STATES = (
    "ok",
    "unconfigured",
    "bad_key",
    "revoked",
    "credits",
    "rate_limited",
    "temporary_outage",
    "offline",
)

_ENV_KEYS = {
    "OPENROUTER_API_KEY",
    "SHOPIFY_STORE",
    "SHOPIFY_ADMIN_STORE",
    "SHOPIFY_CLIENT_ID",
    "SHOPIFY_CLIENT_SECRET",
    "SHOPIFY_API_VERSION",
    "TETHER_SHOPIFY_MODE",
    "TETHER_SHOPIFY_WRITES",
    "TETHER_DEPLOY_MODE",
}

_SECRET_KEYS = {
    "OPENROUTER_API_KEY",
    "SHOPIFY_CLIENT_SECRET",
    "TETHER_OPERATOR_TOKEN",
    "TETHER_VIEWER_TOKEN",
}


class ProviderError(RuntimeError):
    def __init__(self, provider: str, code: str, message: str):
        super().__init__(message)
        self.provider = provider
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "code": self.code, "error": self.message}


def _env(key: str, default: str = "") -> str:
    value = (os.environ.get(key) or "").strip()
    if value:
        return value
    return (load_env_file(ENV_PATH).get(key) or default).strip()


def redact_secret(value: str) -> dict[str, Any]:
    text = (value or "").strip()
    if not text:
        return {"configured": False, "hint": ""}
    if len(text) <= 4:
        hint = "****"
    else:
        hint = f"…{text[-4:]}"
    return {"configured": True, "hint": hint}


def redact_store(store: str) -> str:
    text = (store or "").strip()
    if not text:
        return ""
    # Hostname only; never include credentials.
    return text.split("@")[-1]


def shopify_writes_allowed() -> bool:
    """Live Shopify catalog writes. Off by default in production."""
    if mock_enabled():
        return False  # mock path is not a live write
    flag = _env("TETHER_SHOPIFY_WRITES", "").lower()
    return flag in {"1", "true", "yes", "enabled"}


def classify_shopify_token_failure(status: int, body: Any) -> str:
    text = ""
    if isinstance(body, dict):
        text = str(body.get("error_description") or body.get("error") or body.get("message") or "")
    else:
        text = str(body or "")
    lower = text.lower()
    if "shop_not_permitted" in lower:
        return "reinstall"
    if "invalid_client" in lower or "unauthorized" in lower or status in {401, 403}:
        return "reauthorize"
    if status in {502, 503, 504} or status == 0:
        return "temporary_outage"
    if status >= 500:
        return "temporary_outage"
    return "reauthorize"


def classify_shopify_graphql_failure(status: int, body: Any) -> str:
    text = ""
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list):
        parts = []
        for item in errors:
            if isinstance(item, dict):
                parts.append(str(item.get("message") or ""))
                ext = item.get("extensions") if isinstance(item.get("extensions"), dict) else {}
                parts.append(str(ext.get("code") or ""))
        text = " ".join(parts)
    lower = text.lower()
    if "access denied" in lower or "access_denied" in lower or "permission" in lower or "scope" in lower:
        return "missing_scope"
    if status in {401, 403}:
        return "reauthorize"
    if status in {0, 502, 503, 504} or status >= 500:
        return "temporary_outage"
    return "temporary_outage"


def classify_openrouter_failure(status: int, body: Any) -> str:
    text = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("code") or "")
        else:
            text = str(err or body.get("message") or "")
    else:
        text = str(body or "")
    lower = text.lower()
    if status in {401, 403} or "invalid api key" in lower or "user not found" in lower:
        if "revok" in lower:
            return "revoked"
        return "bad_key"
    if status == 402 or "credit" in lower or "quota" in lower or "billing" in lower:
        return "credits"
    if status == 429 or "rate" in lower:
        return "rate_limited"
    if status in {0, 502, 503, 504} or status >= 500:
        return "temporary_outage"
    return "temporary_outage"


def shopify_configured(cfg: dict[str, str] | None = None) -> bool:
    data = cfg if cfg is not None else shopify_config()
    return bool(data.get("SHOPIFY_STORE") and data.get("SHOPIFY_CLIENT_ID") and data.get("SHOPIFY_CLIENT_SECRET"))


def connection_status(*, probe: bool = False, synthetic: dict | None = None) -> dict[str, Any]:
    """Redacted status for UI/API. Never includes secret values."""
    cfg = shopify_config()
    or_key = openrouter_key()
    mode = shopify_mode()
    shopify: dict[str, Any] = {
        "state": "unconfigured",
        "store": redact_store(cfg.get("SHOPIFY_STORE", "")),
        "adminStore": (cfg.get("SHOPIFY_ADMIN_STORE") or "").strip() or None,
        "clientId": redact_secret(cfg.get("SHOPIFY_CLIENT_ID", "")),
        "clientSecret": redact_secret(cfg.get("SHOPIFY_CLIENT_SECRET", "")),
        "writesAllowed": shopify_writes_allowed(),
        "mode": mode,
        "grant": "client_credentials",
        "grantDoc": "https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant",
        "note": "Same-organization client credentials only — not third-party-store OAuth.",
    }
    if mock_enabled():
        shopify["state"] = "mock"
        shopify["available"] = True
        shopify["blocksWrites"] = False
        shopify["offlineOk"] = True
    elif not shopify_configured(cfg):
        shopify["state"] = "unconfigured"
        shopify["available"] = False
        shopify["blocksWrites"] = True
        shopify["offlineOk"] = True
    elif not shopify_writes_allowed() and deploy_mode() == "production":
        shopify["state"] = "writes_disabled"
        shopify["available"] = True  # reads may still work once token ok
        shopify["blocksWrites"] = True
        shopify["offlineOk"] = True
    else:
        shopify["state"] = "ok"
        shopify["available"] = True
        shopify["blocksWrites"] = not shopify_writes_allowed()
        shopify["offlineOk"] = True

    openrouter: dict[str, Any] = {
        "state": "ok" if or_key else "unconfigured",
        "key": redact_secret(or_key),
        "available": bool(or_key),
        "offlineOk": True,
    }
    if not or_key:
        openrouter["state"] = "unconfigured"
        openrouter["available"] = False

    if probe:
        shopify, openrouter = _apply_probes(shopify, openrouter, synthetic or {})

    return {
        "deployMode": deploy_mode(),
        "envFile": str(ENV_PATH),
        "shopify": shopify,
        "openrouter": openrouter,
        "continuation": {
            "mockShopify": mock_enabled() or shopify["state"] in {"unconfigured", "temporary_outage", "reauthorize", "reinstall", "missing_scope"},
            "preserveJobs": True,
            "preserveOriginals": True,
        },
    }


def _apply_probes(shopify: dict, openrouter: dict, synthetic: dict) -> tuple[dict, dict]:
    """Probe providers. Synthetic dict forces outcomes for tests (no live calls)."""
    syn_shop = synthetic.get("shopify")
    syn_or = synthetic.get("openrouter")
    if syn_shop is not None:
        shopify = dict(shopify)
        shopify["state"] = str(syn_shop.get("state") or shopify["state"])
        shopify["available"] = shopify["state"] in {"ok", "mock", "writes_disabled"}
        shopify["probed"] = True
        if shopify["state"] not in {"ok", "mock", "writes_disabled"}:
            shopify["blocksWrites"] = True
    elif mock_enabled():
        shopify = dict(shopify)
        shopify["probed"] = True
        shopify["state"] = "mock"
        shopify["available"] = True
    # else: skip live probe by default in this module; shopify.py does real auth when used

    if syn_or is not None:
        openrouter = dict(openrouter)
        openrouter["state"] = str(syn_or.get("state") or openrouter["state"])
        openrouter["available"] = openrouter["state"] == "ok"
        openrouter["probed"] = True
    return shopify, openrouter


def upsert_env(updates: dict[str, str]) -> list[str]:
    """Write non-empty updates into .env. Returns changed keys (names only)."""
    cleaned: dict[str, str] = {}
    for key, value in updates.items():
        if key not in _ENV_KEYS:
            raise ValueError(f"Unsupported setting: {key}")
        text = str(value).strip()
        if text == "":
            continue
        if "\n" in text or "\r" in text:
            raise ValueError("Settings cannot contain line breaks.")
        cleaned[key] = text
    if not cleaned:
        return []

    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = ENV_PATH.read_text() if ENV_PATH.is_file() else ""
    lines = existing.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in cleaned:
            out.append(f"{key}={cleaned[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in cleaned.items():
        if key not in seen:
            out.append(f"{key}={value}")
    text = "\n".join(out).rstrip() + "\n"
    ENV_PATH.write_text(text)
    # Refresh process env for keys we own (secrets stay out of logs).
    for key, value in cleaned.items():
        os.environ[key] = value
    return sorted(cleaned.keys())


def save_shopify_credentials(body: dict) -> dict[str, Any]:
    store = str(body.get("store") or body.get("SHOPIFY_STORE") or "").strip()
    admin = str(body.get("adminStore") or body.get("SHOPIFY_ADMIN_STORE") or "").strip()
    client_id = str(body.get("clientId") or body.get("SHOPIFY_CLIENT_ID") or "").strip()
    client_secret = str(body.get("clientSecret") or body.get("SHOPIFY_CLIENT_SECRET") or "").strip()
    api_version = str(body.get("apiVersion") or body.get("SHOPIFY_API_VERSION") or "").strip()
    updates = {}
    if store:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]+\.[A-Za-z0-9.-]+", store) and not store.endswith(".myshopify.com"):
            # allow bare myshopify hostnames and simple hostnames
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*(\.[A-Za-z0-9-]+)+", store):
                raise ValueError("Store hostname looks invalid.")
        updates["SHOPIFY_STORE"] = store
    if admin:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", admin):
            raise ValueError("Admin store slug looks invalid.")
        updates["SHOPIFY_ADMIN_STORE"] = admin
    if client_id:
        updates["SHOPIFY_CLIENT_ID"] = client_id
    if client_secret:
        updates["SHOPIFY_CLIENT_SECRET"] = client_secret
    if api_version:
        updates["SHOPIFY_API_VERSION"] = api_version
    changed = upsert_env(updates)
    return {"saved": changed, "status": connection_status(probe=False)}


def save_openrouter_key(body: dict) -> dict[str, Any]:
    key = str(body.get("apiKey") or body.get("OPENROUTER_API_KEY") or "").strip()
    if not key:
        raise ValueError("Paste an OpenRouter API key.")
    if not re.fullmatch(r"[A-Za-z0-9_\-./+]{20,}", key):
        raise ValueError("That OpenRouter key does not look valid.")
    changed = upsert_env({"OPENROUTER_API_KEY": key})
    return {"saved": changed, "status": connection_status(probe=False)}


def set_shopify_mode(body: dict) -> dict[str, Any]:
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in {"mock", "live", "dry-run", "synthetic"}:
        raise ValueError("Choose mock or live.")
    writes = str(body.get("writes") or "").strip().lower()
    updates = {"TETHER_SHOPIFY_MODE": mode}
    if writes in {"0", "1", "true", "false", "yes", "no", "enabled", "disabled"}:
        updates["TETHER_SHOPIFY_WRITES"] = writes
    changed = upsert_env(updates)
    return {"saved": changed, "status": connection_status(probe=False)}


def require_operator(principal) -> None:
    if principal is not None and getattr(principal, "subject", "") == "auth-disabled":
        return
    if principal is not None and getattr(principal, "role", None) == ROLE_OPERATOR:
        return
    raise PermissionError("Operator role required for setup.")


def provider_block_message(provider: str, state: str) -> str:
    if provider == "shopify":
        mapping = {
            "unconfigured": "Shopify is not configured. Use Setup or continue in mock mode.",
            "reauthorize": "Shopify needs reauthorization (client credentials rejected).",
            "reinstall": "Shopify app must be reinstalled on this same-organization store.",
            "missing_scope": "Shopify token is missing a required Admin API scope.",
            "temporary_outage": "Shopify is temporarily unavailable. Jobs and originals are preserved.",
            "writes_disabled": "Live Shopify writes are disabled. Enable TETHER_SHOPIFY_WRITES or use mock.",
        }
        return mapping.get(state, "Shopify is unavailable.")
    mapping = {
        "unconfigured": "OpenRouter key is missing. Use Setup or continue offline for non-model work.",
        "bad_key": "OpenRouter key was rejected.",
        "revoked": "OpenRouter key was revoked.",
        "credits": "OpenRouter credits are exhausted.",
        "rate_limited": "OpenRouter rate limit hit. Retry shortly.",
        "temporary_outage": "OpenRouter is temporarily unavailable.",
        "offline": "OpenRouter offline mode — model calls are blocked.",
    }
    return mapping.get(state, "OpenRouter is unavailable.")
