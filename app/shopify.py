"""Shopify Admin token and GraphQL (same-org client credentials only).

Docs: https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant

This is not third-party-store OAuth. Tokens are cached with expiry awareness and
renewal is bounded after failures. Live writes must go through publish guards.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from .connections import (
    ProviderError,
    classify_shopify_graphql_failure,
    classify_shopify_token_failure,
    shopify_configured,
)
from .http_util import http_json, shopify_config
from .state import _lock

# Expiry-aware cache + bounded renewal after failures.
_token: dict[str, Any] = {
    "value": None,
    "expires_at": 0.0,
    "scope": "",
    "failures": 0,
    "backoff_until": 0.0,
    "last_error": "",
    "last_code": "",
}

_MAX_FAILURES = 5
_BACKOFF_SECONDS = (5, 15, 45, 120, 300)

# Ambiguous write ledger — never blindly replay.
_WRITE_LOCK = _lock
_pending_writes: dict[str, dict[str, Any]] = {}


def clear_token_cache() -> None:
    with _lock:
        _token["value"] = None
        _token["expires_at"] = 0.0
        _token["scope"] = ""
        _token["failures"] = 0
        _token["backoff_until"] = 0.0
        _token["last_error"] = ""
        _token["last_code"] = ""


def token_status() -> dict[str, Any]:
    with _lock:
        now = time.time()
        return {
            "cached": bool(_token["value"]),
            "expiresInSec": max(0, int(_token["expires_at"] - now)) if _token["value"] else 0,
            "scopeConfigured": bool(_token.get("scope")),
            "failures": int(_token.get("failures") or 0),
            "backingOff": _token["backoff_until"] > now,
            "lastCode": _token.get("last_code") or "",
            # never include token value
        }


def _record_failure(code: str, message: str) -> None:
    with _lock:
        fails = int(_token.get("failures") or 0) + 1
        _token["failures"] = fails
        _token["last_code"] = code
        _token["last_error"] = message[:200]
        idx = min(fails - 1, len(_BACKOFF_SECONDS) - 1)
        _token["backoff_until"] = time.time() + _BACKOFF_SECONDS[idx]
        _token["value"] = None
        _token["expires_at"] = 0.0


def _record_success(token: str, expires_in: float, scope: str) -> str:
    with _lock:
        _token["value"] = token
        _token["expires_at"] = time.time() + max(60.0, float(expires_in))
        _token["scope"] = scope or ""
        _token["failures"] = 0
        _token["backoff_until"] = 0.0
        _token["last_error"] = ""
        _token["last_code"] = ""
        return token


def shopify_token(http_post: Callable | None = None) -> str:
    now = time.time()
    with _lock:
        if _token["value"] and _token["expires_at"] > now + 60:
            return _token["value"]
        if _token["backoff_until"] > now:
            code = _token.get("last_code") or "temporary_outage"
            raise ProviderError("shopify", code, _token.get("last_error") or "Shopify token renewal is backing off.")
        if int(_token.get("failures") or 0) >= _MAX_FAILURES and _token["backoff_until"] > now:
            raise ProviderError("shopify", "temporary_outage", "Shopify credential renewal is temporarily paused.")

    cfg = shopify_config()
    if not shopify_configured(cfg):
        raise ProviderError("shopify", "unconfigured", "Shopify credentials are not configured.")

    store = cfg["SHOPIFY_STORE"]
    poster = http_post or http_json
    status, body = poster(
        f"https://{store}/admin/oauth/access_token",
        form={
            "grant_type": "client_credentials",
            "client_id": cfg["SHOPIFY_CLIENT_ID"],
            "client_secret": cfg["SHOPIFY_CLIENT_SECRET"],
        },
        timeout=30,
    )
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        code = classify_shopify_token_failure(status, body)
        message = "Shopify client-credentials login failed."
        if isinstance(body, dict):
            detail = str(body.get("error_description") or body.get("error") or "").strip()
            if detail:
                # Keep message free of secrets; Shopify error strings are safe.
                message = detail[:240]
        _record_failure(code, message)
        raise ProviderError("shopify", code, message)

    expires = float(body.get("expires_in") or 86399)
    scope = str(body.get("scope") or "")
    token = str(body["access_token"])
    return _record_success(token, expires, scope)


def shopify_graphql(query: str, variables: dict | None = None, http_post: Callable | None = None) -> dict:
    from .connections import shopify_writes_allowed
    if "mutation" in query.lower() and not shopify_writes_allowed():
        raise RuntimeError("Live Shopify writes are disabled.")
    cfg = shopify_config()
    token = shopify_token(http_post=http_post)
    url = f"https://{cfg['SHOPIFY_STORE']}/admin/api/{cfg['SHOPIFY_API_VERSION']}/graphql.json"
    poster = http_post or http_json
    status, body = poster(
        url,
        payload={"query": query, "variables": variables or {}},
        headers={"X-Shopify-Access-Token": token},
        timeout=45,
    )
    if status != 200 or not isinstance(body, dict) or body.get("errors"):
        code = classify_shopify_graphql_failure(status, body)
        message = "Shopify product query failed."
        errors = body.get("errors") if isinstance(body, dict) else None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            detail = str(errors[0].get("message") or "").strip()
            if detail:
                message = detail[:240]
        if code == "reauthorize":
            _record_failure(code, message)
        raise ProviderError("shopify", code, message)
    return body["data"]


def begin_write(intent_id: str, meta: dict[str, Any]) -> None:
    """Record a live write intent. Ambiguous outcomes must not be blindly replayed."""
    if not intent_id:
        raise ValueError("Write intent id is required.")
    with _WRITE_LOCK:
        existing = _pending_writes.get(intent_id)
        if existing and existing.get("state") == "ambiguous":
            raise ProviderError(
                "shopify",
                "ambiguous_write",
                "A previous write for this photo had an ambiguous outcome. Inspect Shopify before retrying.",
            )
        if existing and existing.get("state") == "pending":
            raise ProviderError(
                "shopify",
                "ambiguous_write",
                "A write for this photo is already in flight. Wait or inspect before retrying.",
            )
        _pending_writes[intent_id] = {"state": "pending", "at": time.time(), **meta}


def finish_write(intent_id: str, *, ok: bool, ambiguous: bool = False, result: str = "") -> None:
    with _WRITE_LOCK:
        row = _pending_writes.get(intent_id) or {"at": time.time()}
        if ambiguous:
            row["state"] = "ambiguous"
            row["result"] = result[:200]
        elif ok:
            row["state"] = "done"
            row["result"] = result[:200]
            _pending_writes.pop(intent_id, None)
            return
        else:
            row["state"] = "failed"
            row["result"] = result[:200]
        _pending_writes[intent_id] = row


def write_ledger() -> dict[str, dict[str, Any]]:
    with _WRITE_LOCK:
        # Copy without secrets (meta should never include tokens).
        return {key: dict(value) for key, value in _pending_writes.items()}
